from __future__ import annotations

import io
import json
from typing import TYPE_CHECKING

from rich.console import Console
from typer.testing import CliRunner

from mqlab import cli, relay
from mqlab.render import Renderer
from mqlab.transcript import Transcript, transcript_path
from tests.fakes import RecordingRunner, ScriptedResult

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

    from mqlab.runner import CommandRunner


class _NoPause:
    def wait(self) -> None:
        return None


def _deps(runner: CommandRunner) -> cli.Deps:
    return cli.Deps(
        runner=runner,
        renderer=Renderer(Console(file=io.StringIO(), force_terminal=False, width=80)),
        transcript=Transcript(transcript_path("obs", "20260610T000000Z")),
        pauser=_NoPause(),
    )


def _seed_monitoring(tmp_path: Path) -> None:
    # The surviving obs render commands (targets/dashboard/net-state/reach-peers)
    # read nodes:/groups: straight from topology — no setups:/stacks: needed. Every
    # group host also needs a node with a net-mgmt IP: render_inventory / lab_dashboard
    # raise on a group that references an undefined host. dashboard.ROWS references
    # rdqm_a/rdqm_b/app/svc/obs_box/probe, so all are seeded; nha_ubuntu_a gives a
    # no-VIP Native HA stack its cluster_group hosts.
    (tmp_path / "lab").mkdir(parents=True, exist_ok=True)
    (tmp_path / "lab" / "topology.yaml").write_text(
        "nodes:\n"
        "  nha-ubuntu-a1: {box: mq-nativeha, nics: {net-mgmt: 10.50.0.11}}\n"
        "  rdqm-a1: {box: mq-rdqm, nics: {net-mgmt: 10.50.0.31}}\n"
        "  rdqm-b1: {box: mq-rdqm, nics: {net-mgmt: 10.50.0.41}}\n"
        "  svc-sim: {box: mq-client, nics: {net-mgmt: 10.50.0.50}}\n"
        "  app-client: {box: mq-client, nics: {net-mgmt: 10.50.0.60}}\n"
        "  obs: {box: obs, nics: {net-mgmt: 10.50.0.2}}\n"
        "  mon-probe: {box: mq-client, nics: {net-mgmt: 10.50.0.3}}\n"
        "groups:\n"
        "  nha_ubuntu_a: [nha-ubuntu-a1]\n"
        "  rdqm_a: [rdqm-a1]\n  rdqm_b: [rdqm-b1]\n"
        "  svc: [svc-sim]\n  app: [app-client]\n"
        "  obs_box: [obs]\n  probe: [mon-probe]\n"
        "svc: { short: SVC, conn: 10.60.0.50, exporter_port: 9158 }\n"
    )


# --- targets: renders the file_sd JSON under build/ from topology ---


def test_obs_targets_writes_file_from_topology(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed_monitoring(tmp_path)
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(RecordingRunner()))

    result = CliRunner().invoke(cli.app, ["obs", "targets"])

    assert result.exit_code == 0
    written = tmp_path / "build" / "work" / "prometheus" / "targets" / "node.json"
    hosts = {e["labels"]["host"] for e in json.loads(written.read_text())}
    assert {"obs", "mon-probe"} <= hosts


def test_obs_targets_also_writes_mq_exporters_deployment_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # `obs targets` also renders the per-stack mq-exporter deployment list that
    # site-obs.yml loops over. The observe phase runs this render step, then passes
    # the file to site-obs.yml as `-e @<file>`; #423 wired that only into `obs up`,
    # so the observe phase failed on an undefined `mq_exporters` (#434). Rendering it
    # here pins both call sites to the same file.
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed_monitoring(tmp_path)
    # add an observable stack so the deployment list is non-empty (app + svc instance)
    topo = tmp_path / "lab" / "topology.yaml"
    stack_yaml = (
        "stacks:\n"
        "  rdqm-rhel:\n"
        "    short: RDQM\n"
        "    qm: {vip: 10.10.1.100}\n"
        "    alloc: {exporter_app_port: 9159}\n"
    )
    topo.write_text(topo.read_text() + stack_yaml)
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(RecordingRunner()))

    result = CliRunner().invoke(cli.app, ["obs", "targets"])

    assert result.exit_code == 0
    written = tmp_path / "build" / "work" / "obs" / "mq-exporters.json"
    instances = json.loads(written.read_text())["mq_exporters"]
    assert {i["role"] for i in instances} == {"app", "svc"}
    assert {i["port"] for i in instances} == {9159, 9158}


def test_obs_targets_stack_scopes_only_the_exporter_deployment_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # #503: --stack scopes the mq-exporter DEPLOYMENT list to that stack (+ the shared
    # svc), so observing one stack never deploys another stack's crash-looping exporter
    # unit — while the ibmmq SCRAPE targets stay full-topology (a down target is benign).
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed_monitoring(tmp_path)
    topo = tmp_path / "lab" / "topology.yaml"
    stacks_yaml = (
        "stacks:\n"
        "  nativeha-ubuntu:\n"
        "    short: NHAU\n"
        "    cluster_group: nha_ubuntu_a\n"
        "    alloc: {exporter_app_port: 9163}\n"
        "  rdqm-rhel:\n"
        "    short: RDQM\n"
        "    qm: {vip: 10.10.1.201}\n"
        "    alloc: {exporter_app_port: 9159}\n"
    )
    topo.write_text(topo.read_text() + stacks_yaml)
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(RecordingRunner()))

    result = CliRunner().invoke(cli.app, ["obs", "targets", "--stack", "nativeha-ubuntu"])

    assert result.exit_code == 0
    # deployment list: only nativeha-ubuntu's app + the shared svc (commons), NOT rdqm-rhel
    deploy = json.loads((tmp_path / "build" / "work" / "obs" / "mq-exporters.json").read_text())
    assert {i["stack"] for i in deploy["mq_exporters"]} == {"nativeha-ubuntu", "commons"}
    # the ibmmq scrape targets stay full-topology (both stacks + svc)
    ibmmq = json.loads(
        (tmp_path / "build" / "work" / "prometheus" / "targets" / "ibmmq.json").read_text()
    )
    stacks = {e["labels"]["stack"] for e in ibmmq}
    assert stacks == {"nativeha-ubuntu", "rdqm-rhel", "commons"}


# --- dashboard: renders the fleet board + the cluster cockpit boards from topology ---


def test_obs_dashboard_writes_file_from_topology(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed_monitoring(tmp_path)
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(RecordingRunner()))

    result = CliRunner().invoke(cli.app, ["obs", "dashboard"])

    assert result.exit_code == 0
    written = tmp_path / "build" / "work" / "grafana" / "dashboards" / "lab-status.json"
    assert json.loads(written.read_text())["uid"] == "lab-fleet-node"


def test_obs_dashboard_also_renders_the_rdqm_board(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Cockpits render one per provisioned stack (#59), each under its per-stack folder,
    # with uid == filename stem == lab-<stack>-cluster.
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed_monitoring(tmp_path)
    topo = tmp_path / "lab" / "topology.yaml"
    topo.write_text(
        topo.read_text() + "stacks:\n"
        "  rdqm-rhel:\n"
        "    mechanism: rdqm\n"
        "    os_family: rhel\n"
        "    short: RDQM\n"
        "    qm: {vip: 10.10.1.100}\n"
        "    provision: ansible/site-rdqm.yml\n"
    )
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(RecordingRunner()))

    result = CliRunner().invoke(cli.app, ["obs", "dashboard"])

    assert result.exit_code == 0
    dashboards = tmp_path / "build" / "work" / "grafana" / "dashboards"
    board = dashboards / "RDQM (RHEL)" / "lab-rdqm-rhel-cluster.json"
    assert json.loads(board.read_text())["uid"] == "lab-rdqm-rhel-cluster"


def test_obs_dashboard_also_renders_the_per_qm_boards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # #489: one lab-qm-<short>.json per provisioned app QM, alongside the messaging boards.
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed_monitoring(tmp_path)
    topo = tmp_path / "lab" / "topology.yaml"
    topo.write_text(
        topo.read_text() + "stacks:\n"
        "  nativeha-ubuntu:\n"
        "    mechanism: native-ha\n"
        "    os_family: ubuntu\n"
        "    short: NHAU\n"
        "    qm: {}\n"
        "    provision: ansible/site-nativeha-ubuntu.yml\n"
    )
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(RecordingRunner()))

    result = CliRunner().invoke(cli.app, ["obs", "dashboard"])

    assert result.exit_code == 0
    dashboards = tmp_path / "build" / "work" / "grafana" / "dashboards"
    board = dashboards / "Native HA (Ubuntu)" / "lab-qm-nhau.json"
    assert json.loads(board.read_text())["uid"] == "lab-qm-nhau"


def test_obs_dashboard_portable_renders_work_edition_boards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # #963: `obs dashboard --portable` also renders the datasource-portable work-edition
    # boards under build/work/grafana/work-edition/. The rendered JSON must carry no
    # hardcoded datasource uid and no lab QM/queue/channel name (the portability contract).
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed_monitoring(tmp_path)
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(RecordingRunner()))

    result = CliRunner().invoke(cli.app, ["obs", "dashboard", "--portable"])

    assert result.exit_code == 0
    work_edition = tmp_path / "build" / "work" / "grafana" / "work-edition"
    boards = list(work_edition.glob("*.json"))
    assert boards, "expected at least one portable work-edition board"
    for board_path in boards:
        board = json.loads(board_path.read_text())
        blob = json.dumps(board)
        assert "${datasource}" in blob  # datasource is a template variable
        for leaked in ("NHAUAPP", "SVCQM", "APP.REPLY", "APP.SVRCONN"):
            assert leaked not in blob


def test_obs_dashboard_without_portable_skips_work_edition(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # the default render leaves the work-edition tree untouched (portable is opt-in).
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed_monitoring(tmp_path)
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(RecordingRunner()))

    result = CliRunner().invoke(cli.app, ["obs", "dashboard"])

    assert result.exit_code == 0
    assert not (tmp_path / "build" / "work" / "grafana" / "work-edition").exists()


def test_obs_dashboard_also_renders_the_watcher_board(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The Watcher (#488) — the lab-state front-door board — renders alongside the
    # other cockpits when `obs dashboard` runs.
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed_monitoring(tmp_path)
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(RecordingRunner()))

    result = CliRunner().invoke(cli.app, ["obs", "dashboard"])

    assert result.exit_code == 0
    board = tmp_path / "build" / "work" / "grafana" / "dashboards" / "lab-watcher.json"
    assert json.loads(board.read_text())["uid"] == "lab-watcher"


# --- open: prints the workstation URL and explains the automatic forward ---


def test_obs_open_prints_workstation_url_and_automatic_forward() -> None:
    result = CliRunner().invoke(cli.app, ["obs", "open"])
    assert result.exit_code == 0
    # the workstation browses plain localhost:3000 (auto-forwarded), plus the
    # in-VM direct URL for reference. The Watcher (#488) is the front door;
    # the predecessor Fleet — Node Health board is still reachable.
    assert "http://localhost:3000/d/lab-watcher" in result.stdout
    assert "http://10.50.0.2:3000/d/lab-watcher" in result.stdout
    assert "http://localhost:3000/d/lab-fleet-node" in result.stdout
    assert "/explore" in result.stdout
    assert "mq-app-requester" in result.stdout
    # the forward is automatic and anonymous now — the stale manual-tunnel /
    # admin-login guidance must be gone (#264, #258)
    assert "automatic" in result.stdout
    # the discovered relay unit and the heal verb are named (#1450)
    assert "vergil-portforward-3000.service" in result.stdout
    assert "mqlab obs relay-heal" in result.stdout
    # the cloud VM is reached directly on its external IP, not through a tunnel (#1592)
    assert "<external-ip>:3000" in result.stdout
    assert "vrg-vm list" in result.stdout
    assert "tunnel-through-iap" not in result.stdout
    assert "ssh -L" not in result.stdout


_ANONYMOUS_RELAY = (
    "vergil-portforward-3001.service loaded active running "
    "Vergil port-forward relay (:3001 -> 10.50.0.2:3000)\n"
)


def test_obs_open_follows_the_profiles_relay_port(monkeypatch: pytest.MonkeyPatch) -> None:
    # [vm.anonymous] forwards 3001 -> obs Grafana: the workstation URL follows (#1450)
    monkeypatch.setattr(relay, "list_relay_units", lambda: _ANONYMOUS_RELAY)
    result = CliRunner().invoke(cli.app, ["obs", "open"])
    assert result.exit_code == 0
    assert "http://localhost:3001/d/lab-watcher" in result.stdout
    assert "<external-ip>:3001" in result.stdout
    assert "localhost:3000" not in result.stdout


def test_obs_open_without_a_grafana_relay_fails_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(relay, "list_relay_units", lambda: "")
    result = CliRunner().invoke(cli.app, ["obs", "open"])
    assert result.exit_code == 1
    assert "no vergil port-forward relay" in result.stderr
    assert "mqlab obs relay-heal" in result.stderr


# --- relay-heal: restart the DISCOVERED relay unit, then verify its forward (#1450) ---


def test_obs_relay_heal_restarts_discovered_unit_and_verifies_its_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(relay, "list_relay_units", lambda: _ANONYMOUS_RELAY)
    runner = RecordingRunner(results=[ScriptedResult([]), ScriptedResult([])])
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(runner))

    result = CliRunner().invoke(cli.app, ["obs", "relay-heal"])

    assert result.exit_code == 0
    # glass-box: the discovery command and what it found are printed
    assert "systemctl list-units --all" in result.stdout
    assert "vergil-portforward-3001.service  (:3001 -> 10.50.0.2:3000)" in result.stdout
    restart, verify = (c.argv for c in runner.recorded)
    assert restart == ["sudo", "systemctl", "restart", "vergil-portforward-3001.service"]
    assert verify[0] == "curl"
    assert verify[-1] == "http://localhost:3001/api/health"
    # retries on connection-refused to wait out the relay's re-bind (#1067)
    assert "--retry-connrefused" in verify


def test_obs_relay_heal_verifies_every_grafana_relay(monkeypatch: pytest.MonkeyPatch) -> None:
    both = _ANONYMOUS_RELAY + _ANONYMOUS_RELAY.replace("3001", "3000", 2)
    monkeypatch.setattr(relay, "list_relay_units", lambda: both)
    runner = RecordingRunner(results=[ScriptedResult([]) for _ in range(3)])
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(runner))

    result = CliRunner().invoke(cli.app, ["obs", "relay-heal"])

    assert result.exit_code == 0
    argvs = [c.argv for c in runner.recorded]
    assert argvs[0][3:] == ["vergil-portforward-3000.service", "vergil-portforward-3001.service"]
    assert [a[-1] for a in argvs[1:]] == [
        "http://localhost:3000/api/health",
        "http://localhost:3001/api/health",
    ]


def test_obs_relay_heal_without_a_grafana_relay_fails_loud_and_runs_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(relay, "list_relay_units", lambda: "")
    runner = RecordingRunner()
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(runner))

    result = CliRunner().invoke(cli.app, ["obs", "relay-heal"])

    assert result.exit_code == 1
    assert "port_forwards" in result.stderr
    assert runner.recorded == []


def test_obs_relay_heal_propagates_a_failed_verify(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = RecordingRunner(results=[ScriptedResult([]), ScriptedResult([], exit_code=7)])
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(runner))

    result = CliRunner().invoke(cli.app, ["obs", "relay-heal"])

    assert result.exit_code == 7
    assert "ssh -F" not in result.stdout
    assert "-L 3000:" not in result.stdout
    assert "admin / admin" not in result.stdout


# --- net-state: emit lab_network_state textfile metrics from virsh net-list ---


def test_obs_net_state_emits_textfile_metrics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    (tmp_path / "lab" / "networks").mkdir(parents=True)
    (tmp_path / "lab" / "networks" / "net-hb-a.xml").write_text("<network/>")
    runner = RecordingRunner(
        results=[
            ScriptedResult(
                [
                    " Name      State    Autostart   Persistent",
                    "----------------------------------------------",
                    " net-hb-a   active   yes         yes",
                ]
            )
        ]
    )
    monkeypatch.setattr(cli, "_virsh_runner", lambda: runner)

    result = CliRunner().invoke(cli.app, ["obs", "net-state"])

    assert result.exit_code == 0
    assert 'lab_network_state{network="net-hb-a"} 2' in result.stdout
    assert runner.recorded[0].argv == [*cli._VIRSH, "net-list", "--all"]
    assert not (tmp_path / "build").exists()  # build-free: no transcript under build/ (#1261)


def test_obs_net_state_fails_loud_when_virsh_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A failed virsh must not masquerade as every net absent (0) (#1261).
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    runner = RecordingRunner(
        results=[ScriptedResult(["error: failed to connect to the hypervisor"], exit_code=1)]
    )
    monkeypatch.setattr(cli, "_virsh_runner", lambda: runner)

    result = CliRunner().invoke(cli.app, ["obs", "net-state"])

    assert result.exit_code == 1
    assert "virsh net-list failed (exit 1):" in result.stderr
    assert "failed to connect to the hypervisor" in result.stderr
    assert "lab_network_state" not in result.stdout


def test_virsh_runner_seam_is_a_subprocess_runner() -> None:
    assert isinstance(cli._virsh_runner(), cli.SubprocessRunner)


# --- reach-peers: render the host -> net -> peers map under build/ from topology ---


def test_obs_reach_peers_writes_build_json(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    (tmp_path / "lab").mkdir()
    (tmp_path / "lab" / "topology.yaml").write_text(
        "nodes:\n"
        "  nha-ubuntu-a1: {box: mq-nativeha, nics: {net-hb-a: 172.16.1.11}}\n"
        "  nha-ubuntu-a2: {box: mq-nativeha, nics: {net-hb-a: 172.16.1.12}}\n"
    )
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(RecordingRunner()))

    result = CliRunner().invoke(cli.app, ["obs", "reach-peers"])

    assert result.exit_code == 0
    data = json.loads((tmp_path / "build" / "work" / "obs" / "reach-peers.json").read_text())
    assert data["nha-ubuntu-a1"]["net-hb-a"][0]["peer"] == "nha-ubuntu-a2"
