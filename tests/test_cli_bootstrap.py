"""Tests for the #350 stack-based `bootstrap` phase sequencer (Task 4).

`bootstrap <stack>` runs the four bring-up phases (net -> vms -> provision ->
observe) from the first unsatisfied one, so a re-run resumes. These tests MOCK
`cli._probe_all` (the live state-gathering seam) and drive the sequencer with a
RecordingRunner; a separate block unit-tests `_probe_all` itself by scripting the
runner that probes virsh / the qm-status verb / Prometheus.
"""

from __future__ import annotations

import dataclasses
import io
import json
import os
from typing import TYPE_CHECKING, Any

import pytest
import typer
import yaml
from rich.console import Console
from typer.testing import CliRunner

from mqlab import cli, instances, paths, versions
from mqlab import perfrun as cli_perfrun
from mqlab.cli import _gate_stack_host_arch as _real_gate  # captured before the autouse stub
from mqlab.cli import _host_facts as _real_host_facts  # captured before the autouse stub
from mqlab.cli import _reconcile_box_meta as _real_reconcile_box_meta  # captured before stub
from mqlab.cli import _stack_live as _real_stack_live  # captured before the autouse stub
from mqlab.hostfacts import AARCH64, X86_64, HostFacts
from mqlab.instances import InstanceRecord
from mqlab.phases import PHASES, Phase, build_states
from mqlab.render import Renderer
from mqlab.transcript import Transcript, transcript_path
from mqlab.versions import OsRef, load_catalog
from tests.boxfleet import REAL_CATALOG
from tests.fakes import FakeSampleSource, RecordingRunner, ScriptedResult

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from typer.testing import Result

    from mqlab.orchestrator import CommandStep, Pauser
    from mqlab.runner import Command, CommandRunner
    from mqlab.stacks import Stack

# Host-facts fixtures for the #847 RHEL-on-aarch64 preflight gate.
ARM = HostFacts(arch=AARCH64, kvm=True, distro_family="apt", in_vergil=False, x86_64_v3=False)
X86 = HostFacts(arch=X86_64, kvm=True, distro_family="dnf", in_vergil=False, x86_64_v3=True)

# A seeded topology mirroring tests/test_phases.py: nodes + groups + a stacks:
# block + commons + two lab networks (for the net phase to enumerate).
# commons includes svc+app so all_vms covers the shared distributed-path VMs.
TOPO = (
    # nodes carry a net-mgmt IP so lab_inventory() renders ansible_host (the
    # bootstrap now refreshes the inventory — #377).
    "nodes:\n"
    "  nha-ubuntu-a1: {box: mq-nativeha, nics: {net-mgmt: 10.50.0.11}}\n"
    "  nha-ubuntu-a2: {box: mq-nativeha, nics: {net-mgmt: 10.50.0.12}}\n"
    "  nha-ubuntu-a3: {box: mq-nativeha, nics: {net-mgmt: 10.50.0.13}}\n"
    "  nha-ubuntu-b1: {box: mq-nativeha, nics: {net-mgmt: 10.50.0.14}}\n"
    "  nha-ubuntu-b2: {box: mq-nativeha, nics: {net-mgmt: 10.50.0.15}}\n"
    "  obs: {box: obs, nics: {net-mgmt: 10.50.0.2}}\n"
    "  mon-probe: {box: mq-client, nics: {net-mgmt: 10.50.0.3}}\n"
    "  svc-sim: {box: mq-client, nics: {net-mgmt: 10.50.0.50}}\n"
    "  app-client: {box: mq-client, nics: {net-mgmt: 10.50.0.40}}\n"
    "groups:\n"
    "  nha_ubuntu_a: [nha-ubuntu-a1, nha-ubuntu-a2, nha-ubuntu-a3]\n"
    "  nha_ubuntu_b: [nha-ubuntu-b1, nha-ubuntu-b2]\n"
    "  obs_box: [obs]\n"
    "  probe:   [mon-probe]\n"
    "  svc:     [svc-sim]\n"
    "  app:     [app-client]\n"
    "stacks:\n"
    "  nativeha-ubuntu:\n"
    "    mechanism: native-ha\n"
    "    os_family: ubuntu\n"
    "    short: NHAU\n"
    "    cluster_group: nha_ubuntu_a\n"
    "    groups: [nha_ubuntu_a, nha_ubuntu_b]\n"
    "    dr_groups: [nha_ubuntu_b]\n"
    "    provision: ansible/site-nativeha-ubuntu.yml\n"
    "    secrets: [mqweb_aes_passphrase, mqweb_admin_password]\n"
    "    qm: { svc_conn: 10.60.0.50 }\n"
    "    alloc:\n"
    "      exporter_app_port: 9157\n"
    "      exporter_svc_port: 9158\n"
    "      app_unit: app-nhau\n"
    "      svc_port: 1414\n"
    "    verbs:\n"
    "      qm-status:  { cmd: 'dspmq -m {qm}' }\n"
    "svc: { short: SVC, conn: 10.60.0.50, listener_port: 1414, exporter_port: 9158 }\n"
    "commons:\n"
    "  groups: [obs_box, probe, svc, app]\n"
    "  provision: ansible/site-obs.yml\n"
)

NET_XML = "<network><name>{name}</name></network>\n"


def _seed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, topo: str = TOPO) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    lab = tmp_path / "lab"
    nets = lab / "networks"
    nets.mkdir(parents=True)
    (lab / "topology.yaml").write_text(topo)
    for n in ("net-mgmt", "net-data-a"):
        (nets / f"{n}.xml").write_text(NET_XML.format(name=n))


def _states(
    *, net: bool = True, vms: bool = True, provision: bool = False, observe: bool = False
) -> dict[str, Any]:
    nets = {"net-mgmt": "active", "net-data-a": "active"} if net else {}
    guests = [
        "nha-ubuntu-a1",
        "nha-ubuntu-a2",
        "nha-ubuntu-a3",
        "nha-ubuntu-b1",
        "nha-ubuntu-b2",
        "obs",
        "mon-probe",
        "svc-sim",
        "app-client",
    ]
    domains = {f"lab_{g}": "running" for g in guests} if vms else {}
    return build_states(nets=nets, domains=domains, qm_up=provision, observe=observe)


def _deps(runner: CommandRunner) -> cli.Deps:
    return cli.Deps(
        runner=runner,
        renderer=Renderer(Console(file=io.StringIO(), force_terminal=False, width=80)),
        transcript=Transcript(transcript_path("bootstrap", "20260627T000000Z")),
        pauser=_NoPause(),
    )


class _NoPause:
    def wait(self) -> None:
        return None


class _FailPause:
    def wait(self) -> None:
        from mqlab.pauser import NoTTYError

        raise NoTTYError("no tty for --step")


def _deps_pauser(runner: CommandRunner, pauser: Pauser) -> cli.Deps:
    return cli.Deps(
        runner=runner,
        renderer=Renderer(Console(file=io.StringIO(), force_terminal=False, width=80)),
        transcript=Transcript(transcript_path("bootstrap", "20260627T000000Z")),
        pauser=pauser,
    )


def _recorded_steps(runner: RecordingRunner) -> list[Command]:
    """The CommandSteps the sequencer ran, reconstructed from recorded commands.

    RecordingRunner records Command objects; run_steps labels them. We expose the
    labels the sequencer attached by tracking the step labels it built — but since
    the runner only sees Commands, the bootstrap tests assert on the per-phase
    label set the sequencer emits, captured here from the recorded command argv.
    """
    return runner.recorded


# --------------------------------------------------------------------------- #
# sequencer selection
# --------------------------------------------------------------------------- #
def test_bootstrap_runs_from_first_unsatisfied(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    # net+vms satisfied -> bootstrap runs provision then observe (4 steps: 1
    # provision + 3 observe). Script enough empty results for every step.
    monkeypatch.setattr(
        cli,
        "_probe_all",
        lambda deps, stack: _states(net=True, vms=True, provision=False, observe=False),
    )
    runner = RecordingRunner(results=[ScriptedResult([]) for _ in range(16)])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    _stub_ensure(monkeypatch)  # selection test: prereq-ensure is a separate concern
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu"])
    assert result.exit_code == 0
    argv0s = [c.argv[0] for c in runner.recorded]
    # net phase (virsh net-*) skipped; provision + observe ran
    assert "ansible-playbook" in argv0s  # provision + observe playbooks
    assert "mqlab" in argv0s  # observe render steps
    assert not any(a == "virsh" for a in argv0s)  # net phase satisfied -> skipped


def test_bootstrap_observe_provisions_the_consolidated_logsearch_tier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The log-search tier is a CORE observability layer (#1018) and was consolidated onto obs
    # (#1179): its configure is folded into site-obs.yml and its snapshot-restore seam
    # (opensearch_snapshot_state_dir) is threaded into the observe phase's site-obs.yml call,
    # so a bootstrap brings metrics + logs up on obs in one sequence. --only observe isolates it.
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli,
        "_probe_all",
        lambda deps, stack: _states(net=True, vms=True, provision=True, observe=False),
    )
    runner = RecordingRunner(results=[ScriptedResult([]) for _ in range(24)])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    _stub_ensure(monkeypatch)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--only", "observe"])
    assert result.exit_code == 0
    argv = [" ".join(c.argv) for c in runner.recorded]
    # site-obs.yml (now carrying the folded log-stack configure) runs, threading the
    # log-search snapshot-restore seam — proof the tier comes up as part of obs's observe.
    assert any("site-obs.yml" in a and "opensearch_snapshot_state_dir=" in a for a in argv)
    # No standalone site-logsearch.yml play survives the consolidation.
    assert not any("site-logsearch.yml" in a for a in argv)


def test_no_dr_on_stack_without_dr_groups_fails_loud(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # rdqm-rhel (INFRA_TOPO) declares no dr_groups, so --no-dr has no DR site to skip:
    # the guard fails loud (spec §3.5) before any lab I/O rather than mis-provisioning.
    _seed_infra(monkeypatch, tmp_path)
    result = CliRunner().invoke(cli.app, ["bootstrap", "rdqm-rhel", "--no-dr"])
    assert result.exit_code == 2
    assert "declares no DR site" in result.output


def test_no_dr_threads_into_phases_excluding_site_b(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # End-to-end: --no-dr on a dr_groups-bearing stack threads no_dr into the phase
    # builders, so the vms phase brings up the site-A guests only (nha-ubuntu-b1 skipped).
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_probe_all", lambda deps, stack: _states(net=True, vms=False))
    runner = RecordingRunner(results=[ScriptedResult([]) for _ in range(24)])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    _stub_ensure(monkeypatch)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--no-dr"])
    assert result.exit_code == 0
    up = [a for c in runner.recorded if c.argv[:2] == ["vagrant", "up"] for a in c.argv]
    assert "nha-ubuntu-a1" in up  # HA site guest comes up
    assert "nha-ubuntu-b1" not in up  # DR guest skipped end-to-end


def test_bootstrap_only_runs_one_phase(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_probe_all", lambda deps, stack: _states())
    runner = RecordingRunner(results=[ScriptedResult([]) for _ in range(4)])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    _stub_ensure(monkeypatch)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--only", "provision"])
    assert result.exit_code == 0
    argv0s = [c.argv[0] for c in runner.recorded]
    # exactly the provision phase: render DNS, serve+point (site-dns), then the stack (#478)
    assert argv0s == ["mqlab", "ansible-playbook", "ansible-playbook"]


def test_bootstrap_from_runs_phase_onward(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_probe_all", lambda deps, stack: _states())
    runner = RecordingRunner(results=[ScriptedResult([]) for _ in range(16)])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    _stub_ensure(monkeypatch)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--from", "provision"])
    assert result.exit_code == 0
    argv0s = [c.argv[0] for c in runner.recorded]
    assert "ansible-playbook" in argv0s  # provision + observe
    assert "mqlab" in argv0s  # observe renders
    assert "virsh" not in argv0s and "vagrant" not in argv0s  # net+vms skipped


def test_bootstrap_all_satisfied_is_a_noop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli,
        "_probe_all",
        lambda deps, stack: _states(net=True, vms=True, provision=True, observe=True),
    )
    runner = RecordingRunner(results=[])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu"])
    assert result.exit_code == 0
    assert runner.recorded == []  # nothing to do


# --------------------------------------------------------------------------- #
# per-phase prerequisite ensures (#350 Task 5)
#
# Each selected phase ensures its declared prerequisites BEFORE its steps run.
# We mock the cli-level ensure (cli._ensure_prereqs_for_stack) — phases.py stays
# pure — and assert it is invoked once per selected phase, with that phase, and
# only for phases actually selected this run.
# --------------------------------------------------------------------------- #
def _stub_ensure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralize the per-phase prereq-ensure AND the provision secret-sourcing so a
    sequencer-selection test stays focused on phase selection (each is covered by its
    own tests below)."""
    monkeypatch.setattr(cli, "_ensure_prereqs_for_stack", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_source_secret", lambda deps, name: f"secret-{name}")
    monkeypatch.setattr(cli, "_render_inventory", lambda deps: None)


def _record_ensures(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    ensured: list[str] = []
    monkeypatch.setattr(
        cli,
        "_ensure_prereqs_for_stack",
        lambda stack, phase, *, step, **_: ensured.append(phase.name),
    )
    monkeypatch.setattr(cli, "_source_secret", lambda deps, name: f"secret-{name}")
    monkeypatch.setattr(cli, "_render_inventory", lambda deps: None)
    return ensured


def test_bootstrap_ensures_prereqs_per_selected_phase(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli,
        "_probe_all",
        lambda deps, stack: _states(net=True, vms=True, provision=False, observe=False),
    )
    runner = RecordingRunner(results=[ScriptedResult([]) for _ in range(16)])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    ensured = _record_ensures(monkeypatch)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu"])
    assert result.exit_code == 0
    # net+vms satisfied -> only provision + observe selected -> ensured for each
    assert ensured == ["provision", "observe"]


def test_bootstrap_only_observe_ensures_only_observe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_probe_all", lambda deps, stack: _states())
    runner = RecordingRunner(results=[ScriptedResult([]) for _ in range(16)])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    ensured = _record_ensures(monkeypatch)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--only", "observe"])
    assert result.exit_code == 0
    assert ensured == ["observe"]


def _recording_step(calls: list[str], label: str) -> Callable[..., CommandStep]:
    """A stub step builder that records the call, then fails loud if it is ever built."""

    def stub(**_: object) -> CommandStep:
        calls.append(label)
        pytest.fail(f"{label} step must not be built in this phase")

    return stub


def test_bootstrap_only_net_ensures_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_probe_all", lambda deps, stack: _states(net=False))
    runner = RecordingRunner(results=[ScriptedResult([]) for _ in range(16)])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    calls: list[str] = []
    # The net phase declares no prereqs, so dispatch must run no per-kind helper.
    monkeypatch.setattr(cli, "_ensure_mq_artifacts_for_stack", lambda s: calls.append("mq"))
    monkeypatch.setattr(cli, "_ensure_local_boxes", lambda g: calls.append("boxes"))
    monkeypatch.setattr(cli, "_galaxy_install_step", _recording_step(calls, "galaxy"))
    monkeypatch.setattr(cli, "_pki_ensure_step", _recording_step(calls, "pki"))
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--only", "net"])
    assert result.exit_code == 0
    assert calls == []  # net phase has no prerequisites


def test_provision_dispatch_runs_mq_galaxy_and_pki_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(cli, "_ensure_mq_artifacts_for_stack", lambda s: calls.append("mq"))
    monkeypatch.setattr(cli, "_galaxy_install_step", lambda **_: "galaxy-step")
    monkeypatch.setattr(cli, "_pki_ensure_step", lambda **_: "pki-step")
    monkeypatch.setattr(cli, "_execute", lambda *a, **k: calls.append("execute"))
    monkeypatch.setattr(cli, "_verify_galaxy_collections", lambda: calls.append("verify-galaxy"))
    provision = next(p for p in PHASES if p.name == "provision")
    cli._ensure_prereqs_for_stack(cli.lab_stacks()["nativeha-ubuntu"], provision, step=False)
    assert calls == ["mq", "execute", "verify-galaxy"]


# --------------------------------------------------------------------------- #
# provision secret injection (#373: the #350 cutover dropped it -> the stack's
# secrets came up empty on the cluster nodes)
#
# The provision playbook's roles read secrets from the environment (e.g.
# MQWEB_AES_PASSPHRASE via lookup('env', ...)). The sequencer resolves
# stack.secrets via lab-secret.sh and exports them (uppercased) before provision.
# --------------------------------------------------------------------------- #
def test_provision_injects_stack_secrets(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _seed(monkeypatch, tmp_path)
    sourced: list[str] = []

    def fake_source(deps: cli.Deps, name: str) -> str:
        sourced.append(name)
        return f"v-{name}"

    monkeypatch.setattr(cli, "_source_secret", fake_source)
    monkeypatch.setattr(cli, "_ensure_prereqs_for_stack", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_probe_all", lambda deps, stack: _states())
    runner = RecordingRunner(results=[ScriptedResult([]) for _ in range(4)])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--only", "provision"])
    assert result.exit_code == 0
    # both of the stack's secrets are sourced, in order, and exported uppercased
    assert sourced == ["mqweb_aes_passphrase", "mqweb_admin_password"]
    for name in sourced:  # exported under the uppercased name with the sourced value
        assert os.environ[name.upper()] == f"v-{name}"
        monkeypatch.delenv(name.upper(), raising=False)


def test_provision_exports_the_mqweb_state_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # mqweb encode-once store (epic .github#341 spec §2.2, #1500): the mqweb role reads
    # MQWEB_STATE_DIR to persist the AES key and the encoded passwords, so a re-provision
    # renders mqwebuser.xml byte-identically. It must be the shared state bucket's
    # mqweb dir, resolved through mqlab.paths — never a hardcoded build/ path.
    _seed(monkeypatch, tmp_path)
    # setenv (not delenv) so monkeypatch restores the variable's absence afterwards.
    monkeypatch.setenv("MQWEB_STATE_DIR", "stale-sentinel")
    monkeypatch.setattr(cli, "_source_secret", lambda deps, name: f"v-{name}")
    monkeypatch.setattr(cli, "_ensure_prereqs_for_stack", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_probe_all", lambda deps, stack: _states())
    runner = RecordingRunner(results=[ScriptedResult([]) for _ in range(4)])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--only", "provision"])
    assert result.exit_code == 0
    assert os.environ["MQWEB_STATE_DIR"] == str(paths.state("mqweb"))
    assert os.environ["MQWEB_STATE_DIR"] == str(tmp_path / "build" / "state" / "mqweb")
    for name in ("mqweb_aes_passphrase", "mqweb_admin_password"):
        monkeypatch.delenv(name.upper(), raising=False)


def test_non_provision_phase_exports_no_mqweb_state_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    monkeypatch.setenv("MQWEB_STATE_DIR", "untouched")
    monkeypatch.setattr(cli, "_source_secret", lambda deps, name: "x")
    monkeypatch.setattr(cli, "_ensure_prereqs_for_stack", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_probe_all", lambda deps, stack: _states())
    runner = RecordingRunner(results=[ScriptedResult([]) for _ in range(16)])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--only", "observe"])
    assert result.exit_code == 0
    assert os.environ["MQWEB_STATE_DIR"] == "untouched"


def test_non_provision_phase_sources_no_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    sourced: list[str] = []
    monkeypatch.setattr(cli, "_source_secret", lambda deps, name: sourced.append(name) or "x")
    monkeypatch.setattr(cli, "_ensure_prereqs_for_stack", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_probe_all", lambda deps, stack: _states())
    runner = RecordingRunner(results=[ScriptedResult([]) for _ in range(16)])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--only", "observe"])
    assert result.exit_code == 0
    assert sourced == []  # observe doesn't touch the cluster/QM secrets


def test_source_secret_returns_trimmed_value(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    runner = RecordingRunner(results=[ScriptedResult(["  topsecret  "])])
    value = cli._source_secret(_deps(runner), "mqweb_aes_passphrase")
    assert value == "topsecret"
    assert runner.recorded[0].argv[-1] == "mqweb_aes_passphrase"  # lab-secret.sh <name>


def test_source_secret_exits_loud_on_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    runner = RecordingRunner(results=[ScriptedResult(["boom"], exit_code=1)])
    with pytest.raises(typer.Exit):
        cli._source_secret(_deps(runner), "mqweb_aes_passphrase")


# --------------------------------------------------------------------------- #
# inventory refresh (#377: provision ran against a STALE inventory missing the
# #350 stack-aggregate groups -> hosts: nativeha_ubuntu plays silently no-op'd)
# --------------------------------------------------------------------------- #
def test_bootstrap_renders_inventory_with_aggregate_group(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from mqlab.inventory import inventory_path

    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_probe_all", lambda deps, stack: _states())
    monkeypatch.setattr(cli, "_ensure_prereqs_for_stack", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_source_secret", lambda deps, name: f"secret-{name}")
    runner = RecordingRunner(results=[ScriptedResult([]) for _ in range(4)])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--only", "provision"])
    assert result.exit_code == 0
    # the bootstrap must (re)render a fresh inventory carrying the stack-aggregate
    # group the cutover playbooks target (the stale-inventory bug fixed by #377)
    assert "[nativeha_ubuntu:children]" in inventory_path().read_text()


# --------------------------------------------------------------------------- #
# _ensure_prereqs_for_stack dispatch — which prereq kinds each phase pulls in
# --------------------------------------------------------------------------- #
def _phase(name: str) -> Phase:
    return next(p for p in PHASES if p.name == name)


def test_ensure_for_stack_vms_pulls_boxes_and_mq(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    calls: list[str] = []
    monkeypatch.setattr(cli, "_ensure_mq_artifacts_for_stack", lambda s: calls.append("mq"))
    monkeypatch.setattr(cli, "_ensure_local_boxes", lambda g: calls.append("boxes"))
    monkeypatch.setattr(cli, "_galaxy_install_step", lambda **_: pytest.fail("galaxy not for vms"))
    monkeypatch.setattr(cli, "_pki_ensure_step", lambda **_: pytest.fail("pki not for vms"))
    cli._ensure_prereqs_for_stack(stack, _phase("vms"), step=False)
    assert sorted(calls) == ["boxes", "mq"]


def _capture_execute(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Capture the step labels the dispatch passes to _execute (the step-runner seam)."""
    labels: list[str] = []
    monkeypatch.setattr(
        cli,
        "_execute",
        lambda verb, steps, *, step_mode, **_: labels.extend(s.label for s in steps),
    )
    return labels


def test_ensure_for_stack_provision_pulls_galaxy_mq_pki(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    mq: list[str] = []
    monkeypatch.setattr(cli, "_ensure_mq_artifacts_for_stack", lambda s: mq.append("mq"))
    monkeypatch.setattr(cli, "_render_pki_entities", lambda: tmp_path / "pki.json")
    # the real filesystem check is covered by its own tests below
    monkeypatch.setattr(cli, "_verify_galaxy_collections", lambda: None)
    labels = _capture_execute(monkeypatch)
    cli._ensure_prereqs_for_stack(stack, _phase("provision"), step=False)
    assert mq == ["mq"]
    # galaxy + PKI run through the step runner, galaxy before PKI (PKI needs crypto)
    assert labels == ["ansible collections", "pki ensure"]


def _write_requirements(tmp_path: Path, *names: str) -> None:
    (tmp_path / "ansible").mkdir(parents=True, exist_ok=True)
    body = "collections:\n" + "".join(f"  - name: {n}\n" for n in names)
    (tmp_path / "ansible" / "requirements.yml").write_text(body)


def test_verify_galaxy_collections_passes_when_all_present(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _write_requirements(tmp_path, "community.crypto", "ansible.posix")
    acol = tmp_path / "build" / "cache" / "ansible_collections"
    for ns, nm in (("community", "crypto"), ("ansible", "posix")):
        (acol / ns / nm).mkdir(parents=True)
    cli._verify_galaxy_collections()  # no raise


def test_verify_galaxy_collections_hard_fails_when_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _write_requirements(tmp_path, "community.crypto", "ansible.posix")
    acol = tmp_path / "build" / "cache" / "ansible_collections"
    (acol / "community" / "crypto").mkdir(parents=True)  # ansible.posix absent
    with pytest.raises(cli.StepFailedError) as exc:
        cli._verify_galaxy_collections()
    assert "ansible.posix" in str(exc.value)


def test_ensure_for_stack_observe_pulls_only_pki(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    monkeypatch.setattr(
        cli, "_ensure_mq_artifacts_for_stack", lambda s: pytest.fail("no mq for observe")
    )
    monkeypatch.setattr(
        cli, "_galaxy_install_step", lambda **_: pytest.fail("no galaxy for observe")
    )
    monkeypatch.setattr(cli, "_render_pki_entities", lambda: tmp_path / "pki.json")
    labels = _capture_execute(monkeypatch)
    cli._ensure_prereqs_for_stack(stack, _phase("observe"), step=False)
    assert labels == ["pki ensure"]  # exporter PKI only


def test_ensure_for_stack_net_pulls_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    monkeypatch.setattr(cli, "_execute", lambda *a, **k: pytest.fail("net runs no ensure steps"))
    monkeypatch.setattr(
        cli, "_ensure_mq_artifacts_for_stack", lambda s: pytest.fail("net runs no mq ensure")
    )
    monkeypatch.setattr(cli, "_ensure_local_boxes", lambda g: pytest.fail("net runs no box ensure"))
    cli._ensure_prereqs_for_stack(stack, _phase("net"), step=False)  # no-op, no failures


# --------------------------------------------------------------------------- #
# #858: before the vms phase's `vagrant up`, forget any guest whose cached
# box_meta names a box the topology has since REPOINTED away from — otherwise
# the stale box_meta wins over the Vagrantfile and boots the OLD box. This is
# the #636 class, but on the repoint-then-bootstrap-without-teardown path.
# --------------------------------------------------------------------------- #
def _make_box_meta(tmp_path: Path, guest: str, box_name: str) -> Path:
    """Create a fake Vagrant per-machine box_meta naming `box_name` for `guest`."""
    d = tmp_path / "build" / "state" / "vagrant" / "machines" / guest / "libvirt"
    d.mkdir(parents=True)
    (d / "box_meta").write_text(json.dumps({"name": box_name, "version": "0"}))
    return d


def test_cached_box_name_reads_the_box_meta_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """_cached_box_name returns the `name` Vagrant cached in the guest's box_meta."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _make_box_meta(tmp_path, "nha-rhel-crr-a1", "rhel/9-x86_64")
    assert cli._cached_box_name("nha-rhel-crr-a1") == "rhel/9-x86_64"


def test_cached_box_name_none_when_never_created(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A guest Vagrant has never created has no box_meta -> None (nothing to reconcile)."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    assert cli._cached_box_name("nha-rhel-crr-a1") is None


def test_cached_box_name_none_when_name_key_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A box_meta object without a `name` yields None (treated as no usable cache)."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    d = tmp_path / "build" / "state" / "vagrant" / "machines" / "nha-rhel-crr-a1" / "libvirt"
    d.mkdir(parents=True)
    (d / "box_meta").write_text('{"version":"0"}')
    assert cli._cached_box_name("nha-rhel-crr-a1") is None


def test_cached_box_name_raises_on_malformed_box_meta(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A present-but-corrupt box_meta is a real anomaly and surfaces (no silent swallow)."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    d = tmp_path / "build" / "state" / "vagrant" / "machines" / "nha-rhel-crr-a1" / "libvirt"
    d.mkdir(parents=True)
    (d / "box_meta").write_text("{ not json")
    with pytest.raises(json.JSONDecodeError):
        cli._cached_box_name("nha-rhel-crr-a1")


def test_plan_reconcile_forgets_repointed_guest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The bug scenario: cached box_meta names the OLD box, topology now assigns a
    new one -> forget the machine dir + emit a repoint note."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(
        cli, "_resolved_nodes", lambda: {"nha-rhel-crr-a1": {"box": "mq-nativeha-rhel9"}}
    )
    _make_box_meta(tmp_path, "nha-rhel-crr-a1", "rhel/9-x86_64")  # pre-repoint base box
    steps, notes = cli._plan_reconcile_box_meta(["nha-rhel-crr-a1"])
    assert [s.label for s in steps] == ["nha-rhel-crr-a1 forget vagrant machine"]
    assert notes == [
        "nha-rhel-crr-a1: box repointed rhel/9-x86_64 -> mq-nativeha-rhel9; "
        "forgetting stale vagrant metadata (#858)"
    ]


def test_plan_reconcile_leaves_matching_guest_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Cached box already matches the resolved box -> no forget, no note (quiet path)."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(
        cli, "_resolved_nodes", lambda: {"nha-rhel-crr-a1": {"box": "mq-nativeha-rhel9"}}
    )
    _make_box_meta(tmp_path, "nha-rhel-crr-a1", "mq-nativeha-rhel9")
    steps, notes = cli._plan_reconcile_box_meta(["nha-rhel-crr-a1"])
    assert steps == []
    assert notes == []


def test_plan_reconcile_leaves_never_created_guest_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A guest with no cached box_meta is brand-new to Vagrant -> nothing to forget."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(
        cli, "_resolved_nodes", lambda: {"nha-rhel-crr-a1": {"box": "mq-nativeha-rhel9"}}
    )
    steps, notes = cli._plan_reconcile_box_meta(["nha-rhel-crr-a1"])
    assert steps == [] and notes == []


def test_plan_reconcile_forgets_only_the_repointed_guests(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Across a stack's VMs, only the repointed guests are forgotten; matches + fresh
    guests are left alone."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(
        cli,
        "_resolved_nodes",
        lambda: {
            "nha-rhel-crr-a1": {"box": "mq-nativeha-rhel9"},  # repointed
            "nha-rhel-crr-a2": {"box": "mq-nativeha-rhel9"},  # already matches
            "obs": {"box": "obs-ubuntu24"},  # never created
        },
    )
    _make_box_meta(tmp_path, "nha-rhel-crr-a1", "rhel/9-x86_64")  # stale
    _make_box_meta(tmp_path, "nha-rhel-crr-a2", "mq-nativeha-rhel9")  # current
    steps, notes = cli._plan_reconcile_box_meta(["nha-rhel-crr-a1", "nha-rhel-crr-a2", "obs"])
    assert [s.label for s in steps] == ["nha-rhel-crr-a1 forget vagrant machine"]
    assert len(notes) == 1 and notes[0].startswith("nha-rhel-crr-a1: box repointed")


def test_reconcile_box_meta_runs_forget_and_notes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The real _reconcile_box_meta echoes the repoint note and drives the forget step
    through the _execute step-runner seam."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(
        cli, "_resolved_nodes", lambda: {"nha-rhel-crr-a1": {"box": "mq-nativeha-rhel9"}}
    )
    _make_box_meta(tmp_path, "nha-rhel-crr-a1", "rhel/9-x86_64")
    labels = _capture_execute(monkeypatch)
    _real_reconcile_box_meta(["nha-rhel-crr-a1"], step=False)
    assert labels == ["nha-rhel-crr-a1 forget vagrant machine"]
    assert "box repointed rhel/9-x86_64 -> mq-nativeha-rhel9" in capsys.readouterr().out


def test_reconcile_box_meta_noop_when_nothing_repointed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No repoint -> _reconcile_box_meta never touches the _execute step-runner seam."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(
        cli, "_resolved_nodes", lambda: {"nha-rhel-crr-a1": {"box": "mq-nativeha-rhel9"}}
    )
    _make_box_meta(tmp_path, "nha-rhel-crr-a1", "mq-nativeha-rhel9")  # already current
    monkeypatch.setattr(cli, "_execute", lambda *a, **k: pytest.fail("no forget on a match"))
    _real_reconcile_box_meta(["nha-rhel-crr-a1"], step=False)  # no-op, no failure


def test_reconcile_forgets_retired_box_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Review Focus 4 (#1274): a guest whose cached box_meta names a RETIRED box
    (mq-nativeha-ubuntu, renamed mq-nativeha-ubuntu24) is reconciled before `vagrant up`,
    so the old box never boots."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(
        cli, "_resolved_nodes", lambda: {"nha-ubuntu-a1": {"box": "mq-nativeha-ubuntu24"}}
    )
    _make_box_meta(tmp_path, "nha-ubuntu-a1", "mq-nativeha-ubuntu")
    assert cli._stale_box_meta_guests(["nha-ubuntu-a1"]) == ["nha-ubuntu-a1"]
    steps, notes = cli._plan_reconcile_box_meta(["nha-ubuntu-a1"])
    assert [s.label for s in steps] == ["nha-ubuntu-a1 forget vagrant machine"]
    assert notes == [
        "nha-ubuntu-a1: cached box mq-nativeha-ubuntu is a retired box name (renamed, #1274); "
        "forgetting stale vagrant metadata"
    ]


def test_reconcile_forgets_a_retired_box_even_without_a_resolved_box(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A retired name is stale whatever the guest resolves to — even when the resolved
    topology has no box for it (the plain repoint check needs one to compare against)."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(cli, "_resolved_nodes", dict)
    _make_box_meta(tmp_path, "nha-ubuntu-a1", "mq-nativeha-ubuntu")
    # a current name, nothing to compare
    _make_box_meta(tmp_path, "nha-ubuntu-a2", "mq-nativeha-ubuntu24")
    guests = ["nha-ubuntu-a1", "nha-ubuntu-a2", "nha-ubuntu-a3"]
    assert cli._stale_box_meta_guests(guests) == ["nha-ubuntu-a1"]


def test_stack_mq_boxes_resolves_cluster_node_boxes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    # The nativeha-ubuntu cluster nodes resolve to the stack's mq-nativeha box (catalog
    # default).
    cat = load_catalog()
    names = {b.name for b in cli._stack_mq_boxes(stack)}
    assert cat.box("mq-nativeha", cat.default_os("nativeha-ubuntu")).name in names
    assert all(b.os.ref.family == "ubuntu" for b in cli._stack_mq_boxes(stack))


def test_stack_mq_boxes_includes_commons_svc_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The stack's provision installs MQ on the commons svc/app too (every provision
    playbook imports site-distributed-shared.yml → mq-install on svc/app), so their
    box's tarball must be ensured even when no cluster node shares it. Regression
    for the cold-cache miss on svc-sim's UbuntuLinuxX64 tarball (#407)."""
    _seed(monkeypatch, tmp_path)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    # A box no cluster node uses — only the commons set contributes it.
    cat = load_catalog()
    commons_only = cat.box("obs", cat.infra)
    monkeypatch.setattr(cli, "_commons_mq_boxes", lambda: {commons_only})
    assert commons_only in cli._stack_mq_boxes(stack)


def test_ensure_mq_artifacts_for_stack_delegates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    captured: dict[str, object] = {}
    cat = load_catalog()
    boxes = {cat.box("mq-nativeha", cat.infra)}
    monkeypatch.setattr(cli, "_stack_mq_boxes", lambda s: boxes)
    monkeypatch.setattr(cli, "mq_cache_dir", lambda: tmp_path / "mqcache")
    monkeypatch.setattr(
        cli,
        "ensure_mq_tarballs_for_boxes",
        lambda got, version, build_dir, *, fetch: captured.update(
            boxes=got, version=version, build_dir=build_dir, fetch=fetch
        ),
    )
    cli._ensure_mq_artifacts_for_stack(stack)
    assert captured["boxes"] == boxes
    assert captured["version"] == cli.DEFAULT_MQ_VERSION
    assert captured["build_dir"] == tmp_path / "mqcache"
    assert captured["fetch"] is cli._fetch_mq_tarball


# --------------------------------------------------------------------------- #
# #634: the infra commons group runs no MQ and must be excluded from the MQ-media
# (tarball) enumeration: its nodes boot the infra box (#606), which carries no MQ.
# --------------------------------------------------------------------------- #
# A topology where the infra commons group's hosts boot the infra role (post-#606),
# alongside a stack whose provision installs MQ on obs/svc/app/probe.
INFRA_TOPO = (
    "nodes:\n"
    "  rdqm-a1: {box: mq-rdqm, nics: {net-mgmt: 10.50.0.71}}\n"
    "  rdqm-a2: {box: mq-rdqm, nics: {net-mgmt: 10.50.0.72}}\n"
    "  rdqm-a3: {box: mq-rdqm, nics: {net-mgmt: 10.50.0.73}}\n"
    "  obs: {box: obs, nics: {net-mgmt: 10.50.0.2}}\n"
    "  mon-probe: {box: mq-client, nics: {net-mgmt: 10.50.0.3}}\n"
    "  svc-sim: {box: mq-client, nics: {net-mgmt: 10.50.0.50}}\n"
    "  app-client: {box: mq-client, nics: {net-mgmt: 10.50.0.40}}\n"
    "  infra-client: {box: infra, nics: {net-mgmt: 10.50.0.4}}\n"
    "  infra-svc: {box: infra, nics: {net-mgmt: 10.50.0.5}}\n"
    "groups:\n"
    "  rdqm_a:  [rdqm-a1, rdqm-a2, rdqm-a3]\n"
    "  obs_box: [obs]\n"
    "  probe:   [mon-probe]\n"
    "  svc:     [svc-sim]\n"
    "  app:     [app-client]\n"
    "  infra:   [infra-client, infra-svc]\n"
    "stacks:\n"
    "  rdqm-rhel:\n"
    "    mechanism: rdqm\n"
    "    os_family: rhel\n"
    "    short: RDQM\n"
    "    cluster_group: rdqm_a\n"
    "    groups: [rdqm_a]\n"
    "    provision: ansible/site-rdqm.yml\n"
    "    qm: { vip: 10.10.1.201, svc_conn: 10.60.0.50 }\n"
    "    alloc:\n"
    "      exporter_app_port: 9159\n"
    "      exporter_svc_port: 9158\n"
    "      app_unit: app-rdqm\n"
    "      svc_port: 1414\n"
    "svc: { short: SVC, conn: 10.60.0.50, listener_port: 1414, exporter_port: 9158 }\n"
    "commons:\n"
    "  groups: [obs_box, probe, svc, app, infra]\n"
    "  provision: ansible/site-obs.yml\n"
)


def _seed_infra(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    (tmp_path / "lab").mkdir(parents=True)
    (tmp_path / "lab" / "topology.yaml").write_text(INFRA_TOPO)


def test_commons_mq_boxes_excludes_infra(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The infra commons group is infrastructure-only (DNS/core services): its infra
    box is excluded from the MQ-media enumeration, and so is the obs box, which carries
    no MQ (#1584). The MQ-bearing commons (svc/app/probe) box is still included."""
    _seed_infra(monkeypatch, tmp_path)
    roles = {b.role for b in cli._commons_mq_boxes()}
    assert roles == {"mq-client"}


def test_stack_mq_boxes_excludes_infra(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """_stack_mq_boxes unions the commons enumeration, so excluding infra there fixes
    the stack enumeration too (rdqm-rhel's media prereq never sees the infra box)."""
    _seed_infra(monkeypatch, tmp_path)
    stack = cli._lookup_stack_or_exit("rdqm-rhel")
    roles = {b.role for b in cli._stack_mq_boxes(stack)}
    assert "infra" not in roles
    assert {"mq-rdqm", "mq-client"} <= roles


# --------------------------------------------------------------------------- #
# cold-boot staleness nudge in the preflight (epic .github#91 T6)
# --------------------------------------------------------------------------- #
def test_bootstrap_surfaces_cold_boot_notice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli,
        "_probe_all",
        lambda deps, stack: _states(net=True, vms=True, provision=True, observe=True),
    )
    runner = RecordingRunner(results=[])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    monkeypatch.setattr(cli.coldboot, "nudge", lambda: "NOTICE: this box is 40 days old.")
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu"])
    assert result.exit_code == 0  # advisory — an old stamp never blocks the run
    assert "NOTICE: this box is 40 days old." in result.output


def test_bootstrap_silent_when_no_cold_boot_nudge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli,
        "_probe_all",
        lambda deps, stack: _states(net=True, vms=True, provision=True, observe=True),
    )
    runner = RecordingRunner(results=[])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    monkeypatch.setattr(cli.coldboot, "nudge", lambda: None)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu"])
    assert result.exit_code == 0
    assert "NOTICE" not in result.output


# --------------------------------------------------------------------------- #
# failure -> resume hint
# --------------------------------------------------------------------------- #
def test_bootstrap_failure_prints_resume_hint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_probe_all", lambda deps, stack: _states())
    # The single provision step fails (exit 2).
    runner = RecordingRunner(results=[ScriptedResult([], exit_code=2)])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    _stub_ensure(monkeypatch)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--only", "provision"])
    assert result.exit_code == 2
    assert "mqlab bootstrap nativeha-ubuntu --from provision" in result.output
    # A full-HADR run's hint must NOT carry --no-dr — resuming it would wrongly skip
    # the DR site the original run built (#1163).
    assert "--no-dr" not in result.output


def test_bootstrap_no_dr_failure_hint_carries_no_dr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Clean re-entry (#1163): a --no-dr run that fails mid-phase must hint a resume that
    # ALSO carries --no-dr. Without it the operator's resume re-enters in full-HADR mode
    # and each phase re-targets the site-B guests this run never booted, failing
    # UNREACHABLE (#188) — the exact VAL-A path is `bootstrap nativeha-ubuntu --no-dr`.
    # nativeha-ubuntu declares dr_groups: [nha_ubuntu_b], so --no-dr has a DR site to
    # skip.
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_probe_all", lambda deps, stack: _states())
    # First provision step (render dns zones) fails (exit 2).
    runner = RecordingRunner(results=[ScriptedResult([], exit_code=2)])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    _stub_ensure(monkeypatch)
    result = CliRunner().invoke(
        cli.app, ["bootstrap", "nativeha-ubuntu", "--only", "provision", "--no-dr"]
    )
    assert result.exit_code == 2
    assert "mqlab bootstrap nativeha-ubuntu --from provision --no-dr" in result.output


def test_bootstrap_no_tty_under_step_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_probe_all", lambda deps, stack: _states())
    # observe phase has 3 steps; --step pauses between them and the pauser has no TTY.
    runner = RecordingRunner(results=[ScriptedResult([]) for _ in range(16)])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps_pauser(runner, _FailPause()))
    _stub_ensure(monkeypatch)
    result = CliRunner().invoke(
        cli.app, ["bootstrap", "nativeha-ubuntu", "--only", "observe", "--step"]
    )
    assert result.exit_code == 2


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# #847: RHEL-stack bring-up on an aarch64 host aborts at a fast preflight, before
# any box bake or VM boot (no cross-arch emulation — #103 D11). The autouse
# conftest stub neutralises the gate for every other test; these re-enable the
# real gate (captured at import) to prove it fires.
# --------------------------------------------------------------------------- #
def test_bootstrap_aborts_rhel_stack_on_aarch64(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed_infra(monkeypatch, tmp_path)  # INFRA_TOPO carries an rdqm-rhel (os_family: rhel) stack
    monkeypatch.setattr(cli, "_gate_stack_host_arch", _real_gate)  # un-neutralise the real gate
    monkeypatch.setattr(cli, "probe", lambda: ARM)
    # Must abort before any phase runs: build_deps/_probe_all would blow up if reached.
    monkeypatch.setattr(cli, "build_deps", lambda v, t: pytest.fail("must abort before phases"))
    result = CliRunner().invoke(cli.app, ["bootstrap", "rdqm-rhel"])
    assert result.exit_code == 2
    assert "rdqm-rhel" in result.output
    assert "x86_64" in result.output  # actionable: the arch the RHEL arms require


def test_gate_allows_rhel_stack_on_x86(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _seed_infra(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "probe", lambda: X86)
    _real_gate(cli._lookup_stack_or_exit("rdqm-rhel"))  # no raise on a native x86 host


def test_gate_allows_ubuntu_stack_on_aarch64(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)  # this seed's stack is nativeha-ubuntu (os_family: ubuntu)
    monkeypatch.setattr(cli, "probe", lambda: ARM)
    _real_gate(cli._lookup_stack_or_exit("nativeha-ubuntu"))  # Ubuntu runs on aarch64 — no raise


def test_bootstrap_unknown_stack_exits_2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _seed(monkeypatch, tmp_path)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nope"])
    assert result.exit_code == 2
    assert "nope" in result.output


def test_bootstrap_unknown_from_phase_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--from", "bogus"])
    assert result.exit_code == 2
    assert "bogus" in result.output


def test_bootstrap_unknown_only_phase_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--only", "bogus"])
    assert result.exit_code == 2
    assert "bogus" in result.output


def test_lookup_stack_or_exit_returns_stack(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    assert stack.name == "nativeha-ubuntu"


def test_lookup_stack_or_exit_unknown(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _seed(monkeypatch, tmp_path)
    with pytest.raises(typer.Exit) as exc:
        cli._lookup_stack_or_exit("nope")
    assert exc.value.exit_code == 2


# --------------------------------------------------------------------------- #
# _probe_all — the live state-gathering seam (mock the runner / probe inputs)
# --------------------------------------------------------------------------- #
def _net_listing(states: dict[str, str]) -> ScriptedResult:
    lines = [" Name        State", "----------------------"]
    lines += [f" {n}   {st}" for n, st in states.items()]
    return ScriptedResult(lines)


def _dom_listing(states: dict[str, str]) -> ScriptedResult:
    lines = [" Id   Name              State", "------------------------------------"]
    lines += [f" -    lab_{g}    {st}" for g, st in states.items()]
    return ScriptedResult(lines)


def _targets_json(port: int, health: str = "up") -> ScriptedResult:
    """A Prometheus /api/v1/targets response with one active target on `port`."""
    target = {"scrapeUrl": f"http://x:{port}/metrics", "health": health}
    return ScriptedResult([json.dumps({"data": {"activeTargets": [target]}})])


def test_probe_all_builds_states_dict(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _seed(monkeypatch, tmp_path)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    # 1: net-list, 2: list --all, 3: qm-status probe, 4: prometheus targets probe
    runner = RecordingRunner(
        results=[
            _net_listing({"net-mgmt": "active", "net-data-a": "active"}),
            _dom_listing(
                dict.fromkeys(
                    [
                        "nha-ubuntu-a1",
                        "nha-ubuntu-a2",
                        "nha-ubuntu-a3",
                        "nha-ubuntu-b1",
                        "nha-ubuntu-b2",
                        "obs",
                        "mon-probe",
                    ],
                    "running",
                )
            ),
            # qm-status succeeds (emits a line, exercising the sink-less tee path) -> qm_up
            ScriptedResult(["nha-ubuntu-a1 | CHANGED | rc=0 >>", "QMNAME(NHAUAPP)"], exit_code=0),
            _targets_json(9157),  # this stack's exporter is a healthy target
        ]
    )
    deps = _deps(runner)
    states = cli._probe_all(deps, stack)
    assert states["nets"]["net-mgmt"] == "active"
    assert states["domains"]["lab_nha-ubuntu-a1"] == "running"
    assert states["qm_up"] is True
    assert states["observe"] is True
    # The qm-status probe targets the stack's cluster node group (nha_ubuntu_a).
    qm_probe_cmd = runner.recorded[2]  # command 3 is the ansible qm-status call
    assert "nha_ubuntu_a[0]" in qm_probe_cmd.argv, (
        f"qm-status probe must target nha_ubuntu_a[0] (cluster group); got argv={qm_probe_cmd.argv}"
    )


# The probe targets (#1212 gate): nha_ubuntu_a[0] for qm-status, obs_box for Prometheus.
_PROBE_TARGETS_UP = {"nha-ubuntu-a1": "running", "obs": "running"}


def test_probe_all_qm_down_when_status_nonzero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    runner = RecordingRunner(
        results=[
            _net_listing({}),
            _dom_listing(_PROBE_TARGETS_UP),
            ScriptedResult([], exit_code=1),  # qm-status fails -> not provisioned
            ScriptedResult([], exit_code=1),  # prometheus unreachable -> observe False
        ]
    )
    states = cli._probe_all(_deps(runner), stack)
    assert states["qm_up"] is False
    assert states["observe"] is False


def test_probe_all_observe_false_when_port_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    runner = RecordingRunner(
        results=[
            _net_listing({}),
            _dom_listing(_PROBE_TARGETS_UP),
            ScriptedResult([], exit_code=0),
            # targets respond but this stack's exporter port (9157) is not present
            _targets_json(9999),
        ]
    )
    states = cli._probe_all(_deps(runner), stack)
    assert states["observe"] is False


def _deps_console(runner: CommandRunner) -> tuple[cli.Deps, io.StringIO]:
    """_deps, plus the renderer's captured console text (to assert skip notes)."""
    buf = io.StringIO()
    deps = cli.Deps(
        runner=runner,
        renderer=Renderer(Console(file=buf, force_terminal=False, width=200)),
        transcript=Transcript(transcript_path("bootstrap", "20260627T000000Z")),
        pauser=_NoPause(),
    )
    return deps, buf


def test_probe_all_skips_ssh_and_http_when_domains_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # #1212: a cold lab (no domains) must not SSH to a missing cluster node (the
    # load-tuned connect budget cost ~4 min) nor curl a missing Prometheus. Only the
    # two virsh probes run; both states are unsatisfied; each skip is logged.
    _seed(monkeypatch, tmp_path)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    runner = RecordingRunner(results=[_net_listing({}), _dom_listing({})])
    deps, buf = _deps_console(runner)
    states = cli._probe_all(deps, stack)
    assert states["qm_up"] is False
    assert states["observe"] is False
    assert len(runner.recorded) == 2
    assert not any(c.argv[0] in ("ansible", "curl") for c in runner.recorded)
    out = buf.getvalue()
    assert "qm-status probe skipped: domain(s) not running: nha-ubuntu-a1" in out
    assert "observe probe skipped: domain(s) not running: obs" in out
    log = deps.transcript.path.read_text()
    assert "qm-status probe skipped: domain(s) not running: nha-ubuntu-a1" in log
    assert "observe probe skipped: domain(s) not running: obs" in log


def test_probe_all_skips_only_the_probe_whose_target_is_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Cluster node running, obs shut off: qm-status still runs and decides; the
    # observe probe is skipped (a "shut off" domain is not RUNNING).
    _seed(monkeypatch, tmp_path)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    runner = RecordingRunner(
        results=[
            _net_listing({}),
            _dom_listing({"nha-ubuntu-a1": "running", "obs": "shut off"}),
            ScriptedResult([], exit_code=0),  # qm-status runs -> up
        ]
    )
    states = cli._probe_all(_deps(runner), stack)
    assert states["qm_up"] is True
    assert states["observe"] is False
    assert [c.argv[0] for c in runner.recorded][2:] == ["ansible"]


def test_probe_all_skips_qm_status_when_cluster_group_has_no_hosts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A cluster_group absent from topology has no target guest: nothing to SSH to,
    # so the probe is skipped with a logged reason rather than run against nothing.
    topo = TOPO.replace("cluster_group: nha_ubuntu_a", "cluster_group: ghost")
    _seed(monkeypatch, tmp_path, topo=topo)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    runner = RecordingRunner(
        results=[_net_listing({}), _dom_listing(_PROBE_TARGETS_UP), _targets_json(9157)]
    )
    deps, buf = _deps_console(runner)
    states = cli._probe_all(deps, stack)
    assert states["qm_up"] is False
    assert states["observe"] is True
    assert [c.argv[0] for c in runner.recorded][2:] == ["curl"]
    assert "qm-status probe skipped: no target hosts" in buf.getvalue()


def test_probe_all_qm_down_when_no_status_verb(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A stack with no qm-status verb (reserved) cannot be probed -> qm_up False,
    # and with no exporter port -> observe False, with no extra runner calls.
    topo = (
        "nodes: {}\n"
        "groups: {}\n"
        "stacks:\n"
        "  nativeha-ubuntu:\n"
        "    mechanism: native-ha\n"
        "    os_family: ubuntu\n"
        "    short: NHAU\n"
        "    groups: []\n"
        "    provision: null\n"
        "    secrets: []\n"
        "    qm: {}\n"
        "    alloc: {}\n"
        "    verbs: {}\n"
        "svc: { short: SVC, conn: 10.60.0.50, exporter_port: 9158 }\n"
    )
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    lab = tmp_path / "lab"
    (lab / "networks").mkdir(parents=True)
    (lab / "topology.yaml").write_text(topo)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    runner = RecordingRunner(results=[_net_listing({}), _dom_listing({})])
    states = cli._probe_all(_deps(runner), stack)
    assert states["qm_up"] is False
    assert states["observe"] is False
    # only the two virsh probes ran — no qm-status / prometheus probe
    assert len(runner.recorded) == 2


def test_probe_all_qm_down_when_status_verb_but_no_cluster_group(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A stack that declares a qm-status verb but omits cluster_group (the second
    # early-return guard in _probe_qm_up) returns False with no runner call for
    # the qm-status step. This exercises the `if not stack.cluster_group` branch.
    topo = (
        "nodes: {}\n"
        "groups: {}\n"
        "stacks:\n"
        "  edge-stack:\n"
        "    mechanism: native-ha\n"
        "    os_family: ubuntu\n"
        "    short: EDGE\n"
        "    groups: []\n"
        "    provision: null\n"
        "    secrets: []\n"
        "    qm: {}\n"
        "    alloc: {}\n"
        "    verbs:\n"
        "      qm-status: { cmd: 'dspmq -m {qm}' }\n"
        "svc: { short: SVC, conn: 10.60.0.50, exporter_port: 9158 }\n"
    )
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    lab = tmp_path / "lab"
    (lab / "networks").mkdir(parents=True)
    (lab / "topology.yaml").write_text(topo)
    stack = cli._lookup_stack_or_exit("edge-stack")
    assert stack.cluster_group is None  # no cluster_group declared
    runner = RecordingRunner(results=[_net_listing({}), _dom_listing({})])
    states = cli._probe_all(_deps(runner), stack)
    assert states["qm_up"] is False
    # only the two virsh probes ran — cluster_group guard prevents the ansible call
    assert len(runner.recorded) == 2


# --------------------------------------------------------------------------- #
# perf capture (#1205): report written per bootstrap, even on failure; non-fatal
# --------------------------------------------------------------------------- #
_OS_WAIT = "opensearch : wait for the OpenSearch cluster to accept requests"
_PROFILE_TASKS_LINES = [
    f"TASK [{_OS_WAIT}] *********",
    "Wednesday 23 September 2026  08:21:34 -0400 (0:00:15.853)       0:00:54.556 ***** ",
    "ok: [obs]",
    "TASKS RECAP ********************************************************************",
    "Wednesday 23 September 2026  08:42:15 -0400 (0:20:41.136)       0:21:35.693 ***** ",
]


class _SiteObsRunner(RecordingRunner):
    """Replays the ansible profile_tasks output on the site-obs.yml step; an optional
    `fail_on` argv token makes that step exit non-zero."""

    def __init__(self, fail_on: str | None = None) -> None:
        super().__init__()
        self.fail_on = fail_on

    def run(self, command: Command, on_line: Callable[[str], None]) -> int:
        self.recorded.append(command)
        if "site-obs.yml" in command.argv:
            for line in _PROFILE_TASKS_LINES:
                on_line(line)
        return 3 if self.fail_on is not None and self.fail_on in command.argv else 0


def _perf_deps(runner: CommandRunner) -> tuple[cli.Deps, io.StringIO]:
    buf = io.StringIO()
    deps = cli.Deps(
        runner=runner,
        renderer=Renderer(Console(file=buf, force_terminal=False, width=200)),
        transcript=Transcript(transcript_path("bootstrap", "20260627T000000Z")),
        pauser=_NoPause(),
    )
    return deps, buf


def _perf_reports(tmp_path: Path) -> list[Path]:
    return sorted((tmp_path / "build" / "state" / "runs").glob("perf-*.json"))


def _run_perf_bootstrap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runner: CommandRunner, *args: str
) -> tuple[Result, io.StringIO]:
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_probe_all", lambda deps, stack: _states(net=False, vms=False))
    deps, buf = _perf_deps(runner)
    monkeypatch.setattr(cli, "build_deps", lambda v, t: deps)
    _stub_ensure(monkeypatch)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", *args])
    return result, buf


def test_bootstrap_writes_a_perf_report_grouped_by_the_four_phases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_perf_source: FakeSampleSource
) -> None:
    result, buf = _run_perf_bootstrap(monkeypatch, tmp_path, _SiteObsRunner())
    assert result.exit_code == 0, result.output
    (path,) = _perf_reports(tmp_path)
    report = json.loads(path.read_text())
    assert report["stack"] == "nativeha-ubuntu"
    # #1215: the pre-flight is on the perf clock, as its own phase ahead of the four.
    assert list(report["phases"]) == ["preflight", "net", "vms", "provision", "observe"]
    assert [s["label"] for s in report["phases"]["preflight"]["steps"]] == [
        "render inventory",
        "probe lab state",
    ]
    assert report["samples"][0]["host"]["self_busy"] == 20.0  # the Vergil VM's own reading
    ms = report["milestones"]
    # 9 VMs in batches of 4: site A + nha-ubuntu-b1 in batch 1, app-client alone in batch 3.
    assert ms["boot:nha-ubuntu-a1"] == ms["boot:nha-ubuntu-b1"]
    assert ms["boot_retries:app-client"] == 0
    assert ms["opensearch_green"] == pytest.approx(1241.136)
    assert "bootstrap completed" in report["notes"]
    assert report["samples"], "the sampler took at least its immediate sample"
    # the sampler covers every VM the stack brings up (members + commons)
    assert set(fake_perf_source.probed) == {
        "nha-ubuntu-a1",
        "nha-ubuntu-a2",
        "nha-ubuntu-a3",
        "nha-ubuntu-b1",
        "nha-ubuntu-b2",
        "obs",
        "mon-probe",
        "svc-sim",
        "app-client",
    }
    out = buf.getvalue()
    assert "Perf summary — nativeha-ubuntu" in out
    assert f"perf report -> {path}" in out


def test_bootstrap_writes_the_perf_report_even_when_it_fails_partway(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = _SiteObsRunner(fail_on="site-dns.yml")  # the provision phase's dns step
    result, _ = _run_perf_bootstrap(monkeypatch, tmp_path, runner, "--no-dr")
    assert result.exit_code == 3  # the bootstrap's own exit status, unchanged by perf
    (path,) = _perf_reports(tmp_path)
    report = json.loads(path.read_text())
    assert list(report["phases"]) == ["preflight", "net", "vms", "provision"]
    # #1215: the failing step is recorded (ok=false) and counted in its phase.
    provision = report["phases"]["provision"]
    assert provision["failed"] == 1
    assert [s["ok"] for s in provision["steps"]][-1] is False
    assert "bootstrap FAILED in phase provision (exit 3)" in report["notes"]
    assert "boot:nha-ubuntu-b1" not in report["milestones"]  # --no-dr: site-B never booted


def test_a_perf_failure_never_fails_or_changes_the_bootstrap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def unwritable(ts: str) -> None:
        raise PermissionError("runs dir is read-only")

    monkeypatch.setattr(cli_perfrun, "report_path", unwritable)
    result, buf = _run_perf_bootstrap(monkeypatch, tmp_path, _SiteObsRunner())
    assert result.exit_code == 0
    assert _perf_reports(tmp_path) == []
    out = buf.getvalue()
    assert "perf: WARNING" in out
    assert "runs dir is read-only" in out


def test_an_already_satisfied_bootstrap_still_reports_its_preflight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#1215: the pre-flight probe is timed even when it finds nothing to do."""
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli,
        "_probe_all",
        lambda deps, stack: _states(net=True, vms=True, provision=True, observe=True),
    )
    deps, _ = _perf_deps(RecordingRunner())
    monkeypatch.setattr(cli, "build_deps", lambda v, t: deps)
    _stub_ensure(monkeypatch)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu"])
    assert result.exit_code == 0, result.output
    (path,) = _perf_reports(tmp_path)
    report = json.loads(path.read_text())
    assert list(report["phases"]) == ["preflight"]
    assert report["phases"]["preflight"]["failed"] == 0
    assert "bootstrap: already satisfied — nothing to do" in report["notes"]


def test_a_failing_preflight_probe_is_timed_and_still_fails_the_bootstrap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#1215: a probe that raises is recorded (ok=false) and its error propagates."""
    _seed(monkeypatch, tmp_path)

    def broken_probe(deps: cli.Deps, stack: Stack) -> None:
        raise RuntimeError("virsh unreachable")

    monkeypatch.setattr(cli, "_probe_all", broken_probe)
    deps, _ = _perf_deps(RecordingRunner())
    monkeypatch.setattr(cli, "build_deps", lambda v, t: deps)
    _stub_ensure(monkeypatch)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu"])
    assert isinstance(result.exception, RuntimeError)
    assert "virsh unreachable" in str(result.exception)
    (path,) = _perf_reports(tmp_path)
    report = json.loads(path.read_text())
    steps = report["phases"]["preflight"]["steps"]
    assert [(s["label"], s["ok"]) for s in steps] == [
        ("render inventory", True),
        ("probe lab state", False),
    ]
    assert "bootstrap did not complete (stopped outside a step; see transcript)" in report["notes"]


# --------------------------------------------------------------------------- #
# #1248: prereq ensures are on the perf clock (`prereq:<phase>`), and the PKI play
# runs once per bootstrap run even though provision and observe both declare it.
# --------------------------------------------------------------------------- #
def _stub_prereq_helpers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, calls: list[str]) -> None:
    """Stub the per-kind I/O under the REAL _ensure_prereqs_for_stack; galaxy + PKI
    still go through the real _execute (and so the runner + perf sink)."""
    monkeypatch.setattr(cli, "_ensure_mq_artifacts_for_stack", lambda s: calls.append("mq"))
    monkeypatch.setattr(cli, "_ensure_local_boxes", lambda g: calls.append("boxes"))
    monkeypatch.setattr(cli, "_render_pki_entities", lambda: tmp_path / "pki.json")
    monkeypatch.setattr(cli, "_verify_galaxy_collections", lambda: calls.append("verify"))
    monkeypatch.setattr(cli, "_source_secret", lambda deps, name: f"secret-{name}")
    monkeypatch.setattr(cli, "_render_inventory", lambda deps: None)


def test_bootstrap_reports_prereq_phases_and_runs_pki_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_probe_all", lambda deps, stack: _states(net=False, vms=False))
    runner = _SiteObsRunner()
    deps, _ = _perf_deps(runner)
    # _execute closes its own transcript, so the prerequisites verb gets fresh deps.
    monkeypatch.setattr(
        cli, "build_deps", lambda v, t: deps if v == "bootstrap" else _perf_deps(runner)[0]
    )
    calls: list[str] = []
    _stub_prereq_helpers(monkeypatch, tmp_path, calls)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu"])
    assert result.exit_code == 0, result.output
    (path,) = _perf_reports(tmp_path)
    report = json.loads(path.read_text())
    # Each prereq group is a report phase right before the phase it serves; observe's
    # only prereq (pki) was already ensured, so it has no steps and no phase.
    assert list(report["phases"]) == [
        "preflight",
        "net",
        "prereq:vms",
        "vms",
        "prereq:provision",
        "provision",
        "observe",
    ]
    labels = {
        name: [s["label"] for s in body["steps"]]
        for name, body in report["phases"].items()
        if name.startswith("prereq:")
    }
    assert labels == {
        "prereq:vms": ["reconcile box meta", "box ensure", "mq artifacts"],
        "prereq:provision": ["mq artifacts", "ansible collections", "pki ensure"],
    }
    pki_runs = [c for c in runner.recorded if "site-pki.yml" in c.argv]
    assert len(pki_runs) == 1  # the observe phase did not run the PKI play again
    assert any("observe prerequisites: pki already ensured" in n for n in report["notes"])
    assert calls.count("verify") == 1
    assert "pki already ensured earlier in this run" in result.output


def test_a_failing_prereq_is_timed_and_named_in_the_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_probe_all", lambda deps, stack: _states(net=True, vms=False))
    deps, _ = _perf_deps(_SiteObsRunner())
    monkeypatch.setattr(cli, "build_deps", lambda v, t: deps)
    _stub_prereq_helpers(monkeypatch, tmp_path, [])

    def box_build_fails(guests: list[str]) -> None:
        raise typer.Exit(code=5)

    monkeypatch.setattr(cli, "_ensure_local_boxes", box_build_fails)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu"])
    assert result.exit_code == 5
    (path,) = _perf_reports(tmp_path)
    report = json.loads(path.read_text())
    steps = report["phases"]["prereq:vms"]["steps"]
    assert [(s["label"], s["ok"]) for s in steps] == [
        ("reconcile box meta", True),
        ("box ensure", False),
    ]
    assert report["phases"]["prereq:vms"]["failed"] == 1
    assert "bootstrap FAILED in phase prereq:vms (exit 5)" in report["notes"]


def test_ensure_once_per_run_kinds_skip_when_already_ensured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    monkeypatch.setattr(cli, "_ensure_mq_artifacts_for_stack", lambda s: None)
    monkeypatch.setattr(cli, "_render_pki_entities", lambda: tmp_path / "pki.json")
    monkeypatch.setattr(cli, "_verify_galaxy_collections", lambda: None)
    labels = _capture_execute(monkeypatch)
    ensured: set[str] = set()
    cli._ensure_prereqs_for_stack(stack, _phase("provision"), step=False, ensured=ensured)
    assert ensured == {"galaxy", "pki"}
    cli._ensure_prereqs_for_stack(stack, _phase("observe"), step=False, ensured=ensured)
    assert labels == ["ansible collections", "pki ensure"]  # observe added nothing


def test_ensure_records_a_kind_only_after_it_succeeded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    monkeypatch.setattr(cli, "_render_pki_entities", lambda: tmp_path / "pki.json")

    def failing_execute(verb: str, steps: list[CommandStep], **_: object) -> None:
        raise typer.Exit(code=4)

    monkeypatch.setattr(cli, "_execute", failing_execute)
    ensured: set[str] = set()
    with pytest.raises(typer.Exit):
        cli._ensure_prereqs_for_stack(stack, _phase("observe"), step=False, ensured=ensured)
    assert ensured == set()  # a failed PKI play is retried by the next phase/run


def test_ensure_stamps_the_prereq_phase_on_runner_steps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    stack = cli._lookup_stack_or_exit("nativeha-ubuntu")
    monkeypatch.setattr(cli, "_render_pki_entities", lambda: tmp_path / "pki.json")
    seen: list[tuple[str, str, object]] = []
    monkeypatch.setattr(
        cli,
        "_execute",
        lambda verb, steps, *, step_mode, perf=None: seen.extend(
            (s.label, s.phase, perf) for s in steps
        ),
    )
    record = cli_perfrun.PerfRecord("nativeha-ubuntu", 0.0)
    perf = cli_perfrun.BootstrapPerf(record, _renderer_only())
    cli._ensure_prereqs_for_stack(stack, _phase("observe"), step=False, perf=perf)
    assert seen == [("pki ensure", "prereq:observe", perf.record)]


def _renderer_only() -> Renderer:
    return Renderer(Console(file=io.StringIO(), force_terminal=False, width=200))


# --------------------------------------------------------------------------- #
# --config build files + per-stack instance records (epic .github#280, T3)
# --------------------------------------------------------------------------- #
U24 = OsRef("ubuntu", 24)
U26 = OsRef("ubuntu", 26)


def _catalog_24_26(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, unsupported_26: bool = False
) -> None:
    """Resolve the CLI's catalog against the committed one with a bare ubuntu:26 (no
    lab decision), offered to nativeha-ubuntu; its default and infra_mq on 24."""
    data = yaml.safe_load(REAL_CATALOG.read_text())
    entry: dict[str, object] = {"base_box": "cloud-image/ubuntu-26.04"}
    if unsupported_26:
        entry["ibm_support"] = {"status": "unsupported", "source": "spcr-row-pending"}
    data["os"]["ubuntu"][26] = entry
    data["stacks"]["nativeha-ubuntu"]["default"] = "ubuntu:24"
    data["infra_mq"] = "ubuntu:24"
    path = tmp_path / "versions-24-26.yaml"
    path.write_text(yaml.safe_dump(data))
    monkeypatch.setattr(versions, "versions_catalog_path", lambda: path)


def _recorded_os(stack: str) -> OsRef:
    rec = instances.read_record(stack)
    assert rec is not None
    return rec.os


def _build_file(tmp_path: Path, text: str, name: str = "b.yaml") -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


def _resume_harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, live: bool = False
) -> RecordingRunner:
    """A seeded nativeha-ubuntu bootstrap whose only remaining phase is observe."""
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_stack_live", lambda name: live)
    monkeypatch.setattr(
        cli,
        "_probe_all",
        lambda deps, stack: _states(net=True, vms=True, provision=True, observe=False),
    )
    runner = RecordingRunner(results=[ScriptedResult([]) for _ in range(24)])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    _stub_ensure(monkeypatch)
    return runner


def test_bootstrap_config_refused_before_any_lab_io(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, prepare_lab_calls: list[str]
) -> None:
    runner = RecordingRunner(results=[])
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(runner))
    probed: list[str] = []
    monkeypatch.setattr(cli, "_stack_live", lambda name: probed.append(name) or False)
    cfg = _build_file(tmp_path, "os: ubuntu:24\n")
    result = CliRunner().invoke(cli.app, ["bootstrap", "rdqm-rhel", "--config", str(cfg)])
    assert result.exit_code == 2
    assert (
        "rdqm-rhel is a rhel stack and supports [rhel:9, rhel:10]; got ubuntu:24" in result.stderr
    )
    assert runner.recorded == [] and probed == [] and prepare_lab_calls == []
    assert instances.read_record("rdqm-rhel") is None


def test_bootstrap_bad_build_file_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, prepare_lab_calls: list[str]
) -> None:
    cfg = _build_file(tmp_path, "os: ubuntu:24\nmq: 9\n")
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--config", str(cfg)])
    assert result.exit_code == 2
    assert "unknown key 'mq'" in result.stderr
    assert prepare_lab_calls == []


def test_first_bootstrap_writes_the_record_before_the_render(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _resume_harness(monkeypatch, tmp_path)
    seen: list[InstanceRecord | None] = []

    def prepare() -> None:
        seen.append(instances.read_record("nativeha-ubuntu"))

    monkeypatch.setattr(cli, "_prepare_lab", prepare)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu"])
    assert result.exit_code == 0, result.output
    [rec] = seen  # the record existed when _prepare_lab rendered
    assert rec is not None
    assert (rec.stack, rec.os, rec.build_file) == ("nativeha-ubuntu", U26, None)
    assert "nativeha-ubuntu: OS ubuntu:26 (instance record " in result.output


def test_first_bootstrap_with_config_records_the_selected_os(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _resume_harness(monkeypatch, tmp_path)
    _catalog_24_26(monkeypatch, tmp_path)
    cfg = _build_file(tmp_path, "os: ubuntu:26\n")
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--config", str(cfg)])
    assert result.exit_code == 0, result.output
    rec = instances.read_record("nativeha-ubuntu")
    assert rec is not None
    assert (rec.os, rec.build_file) == (U26, str(cfg))


def test_bootstrap_config_matching_record_accepted_on_resume(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Review Focus 2 through the CLI: `bootstrap s --from provision --config same.yaml`
    on a live stack whose record matches is accepted."""
    _resume_harness(monkeypatch, tmp_path, live=True)
    _catalog_24_26(monkeypatch, tmp_path)
    cfg = _build_file(tmp_path, "os: ubuntu:26\n", "same.yaml")
    instances.write_record(InstanceRecord("nativeha-ubuntu", U26, str(cfg), "t"))
    argv = ["bootstrap", "nativeha-ubuntu", "--from", "observe", "--config", str(cfg)]
    result = CliRunner().invoke(cli.app, argv)
    assert result.exit_code == 0, result.output
    expected = InstanceRecord("nativeha-ubuntu", U26, str(cfg), "t")
    assert instances.read_record("nativeha-ubuntu") == expected


def test_bootstrap_config_conflicting_record_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, prepare_lab_calls: list[str]
) -> None:
    """Review Focus 2 through the CLI: a different build file is refused, naming
    `mqlab teardown s`, before the render and without probing liveness."""
    runner = _resume_harness(monkeypatch, tmp_path, live=True)
    _catalog_24_26(monkeypatch, tmp_path)
    probed: list[str] = []
    monkeypatch.setattr(cli, "_stack_live", lambda name: probed.append(name) or True)
    instances.write_record(InstanceRecord("nativeha-ubuntu", U24, None, "t"))
    cfg = _build_file(tmp_path, "os: ubuntu:26\n")
    argv = ["bootstrap", "nativeha-ubuntu", "--from", "provision", "--config", str(cfg)]
    result = CliRunner().invoke(cli.app, argv)
    assert result.exit_code == 2
    assert (
        "nativeha-ubuntu is running ubuntu:24; requested ubuntu:26; "
        "run `mqlab teardown nativeha-ubuntu` first"
    ) in result.stderr
    assert runner.recorded == [] and probed == [] and prepare_lab_calls == []
    assert _recorded_os("nativeha-ubuntu") == U24


def test_bootstrap_resume_without_config_keeps_the_recorded_os(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """On resume without --config the record's OS is used — never the stack default
    (ubuntu:24 here), which would refuse as a conflict or mislabel the stack."""
    _resume_harness(monkeypatch, tmp_path, live=True)
    _catalog_24_26(monkeypatch, tmp_path)
    instances.write_record(InstanceRecord("nativeha-ubuntu", U26, "b.yaml", "t"))
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu"])
    assert result.exit_code == 0, result.output
    expected = InstanceRecord("nativeha-ubuntu", U26, "b.yaml", "t")
    assert instances.read_record("nativeha-ubuntu") == expected
    assert "nativeha-ubuntu: OS ubuntu:26" in result.output


@pytest.mark.parametrize(
    "flags",
    [[], ["--from", "provision"], ["--only", "observe"]],
    ids=["resume", "from", "only"],
)
def test_bootstrap_live_stack_without_record_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, prepare_lab_calls: list[str], flags: list[str]
) -> None:
    runner = _resume_harness(monkeypatch, tmp_path, live=True)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", *flags])
    assert result.exit_code == 2
    assert (
        "nativeha-ubuntu is running without a version record; run `mqlab teardown nativeha-ubuntu` "
        "and re-bootstrap"
    ) in result.stderr
    assert runner.recorded == [] and prepare_lab_calls == []
    assert instances.read_record("nativeha-ubuntu") is None


def test_bootstrap_warns_on_an_ibm_unsupported_os(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _resume_harness(monkeypatch, tmp_path)
    _catalog_24_26(monkeypatch, tmp_path, unsupported_26=True)
    cfg = _build_file(tmp_path, "os: ubuntu:26\n")
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--config", str(cfg)])
    assert result.exit_code == 0, result.output
    assert (
        "WARNING: IBM does not support MQ on ubuntu:26 (spcr-row-pending); it is selectable "
        "for lab use only"
    ) in result.stderr


def test_bootstrap_warns_on_the_ibm_unsupported_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The committed Ubuntu default is ubuntu:26 by a recorded lab decision (#1285); IBM
    still does not list it, so a default bootstrap still prints the warning, naming the
    decision."""
    _resume_harness(monkeypatch, tmp_path)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu"])
    assert result.exit_code == 0, result.output
    assert result.stderr.startswith("WARNING: IBM does not support MQ on ubuntu:26 (")
    assert (
        "it is selectable for lab use only, and is a lab default by recorded decision "
        "(logical-minds-foundry/mq-resiliency-lab-for-linux#1285, decided 2026-10-14)"
    ) in result.stderr


def test_bootstrap_supported_os_prints_no_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Stack OS and infra_mq both supported (ubuntu:24): no warning at all."""
    _resume_harness(monkeypatch, tmp_path)
    _catalog_24_26(monkeypatch, tmp_path, unsupported_26=True)
    cfg = _build_file(tmp_path, "os: ubuntu:24\n")
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--config", str(cfg)])
    assert result.exit_code == 0, result.output
    assert "WARNING" not in result.stderr


_INFRA_MQ_WARNING = (
    "WARNING: the shared MQ nodes (infra_mq) run ubuntu:26, which IBM does not support for MQ ("
)
_DECISION_SUFFIX = (
    "a lab default by recorded decision "
    "(logical-minds-foundry/mq-resiliency-lab-for-linux#1285, decided 2026-10-14)"
)


def test_bootstrap_supported_stack_os_warns_for_infra_mq_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A stack on a supported OS (ubuntu:24) under the committed infra_mq (ubuntu:26 by
    #1285's decision): exactly one warning, the infra_mq one (#1508)."""
    _resume_harness(monkeypatch, tmp_path)
    cfg = _build_file(tmp_path, "os: ubuntu:24\n")
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--config", str(cfg)])
    assert result.exit_code == 0, result.output
    warnings = [line for line in result.stderr.splitlines() if line.startswith("WARNING")]
    [only] = warnings
    assert only.startswith(_INFRA_MQ_WARNING)
    assert only.endswith(f"; {_DECISION_SUFFIX}")


def test_bootstrap_unsupported_stack_os_and_infra_mq_warn_once_each(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The default Ubuntu stack (26) and infra_mq (26): the stack warning, then the
    infra_mq one, each printed once (#1508)."""
    _resume_harness(monkeypatch, tmp_path)
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu"])
    assert result.exit_code == 0, result.output
    warnings = [line for line in result.stderr.splitlines() if line.startswith("WARNING")]
    assert len(warnings) == 2
    assert warnings[0].startswith("WARNING: IBM does not support MQ on ubuntu:26 (")
    assert warnings[1].startswith(_INFRA_MQ_WARNING)


def test_bootstrap_warns_for_infra_mq_with_commons_already_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Already-running commons still warn (#1508): the warning reports the MQ estate the
    stack runs in, not whether this run boots the shared nodes — so it prints even when
    every phase is satisfied and the run has nothing to do."""
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_stack_live", lambda name: False)
    monkeypatch.setattr(
        cli,
        "_probe_all",
        lambda deps, stack: _states(net=True, vms=True, provision=True, observe=True),
    )
    monkeypatch.setattr(cli, "build_deps", lambda v, t: _deps(RecordingRunner(results=[])))
    _stub_ensure(monkeypatch)
    cfg = _build_file(tmp_path, "os: ubuntu:24\n")
    result = CliRunner().invoke(cli.app, ["bootstrap", "nativeha-ubuntu", "--config", str(cfg)])
    assert result.exit_code == 0, result.output
    assert result.stderr.count(_INFRA_MQ_WARNING) == 1


def test_bootstrap_host_gate_refuses_rhel_on_aarch64(
    monkeypatch: pytest.MonkeyPatch, prepare_lab_calls: list[str]
) -> None:
    monkeypatch.setattr(cli, "_host_facts", lambda: ARM)
    result = CliRunner().invoke(cli.app, ["bootstrap", "rdqm-rhel"])
    assert result.exit_code == 2
    assert "RHEL needs an x86_64 host; this host is aarch64" in result.stderr
    assert prepare_lab_calls == []


@pytest.mark.parametrize("stack", ["nativeha-rhel-crr", "rdqm-rhel"])
def test_bootstrap_default_rhel10_refused_without_v3(
    monkeypatch: pytest.MonkeyPatch, prepare_lab_calls: list[str], stack: str
) -> None:
    """Both RHEL stacks default to rhel:10 (T11, #1473). On a host without x86-64-v3 a
    DEFAULT bootstrap fails loud before any lab I/O and names os: rhel:9 via a build
    file — it never silently falls back to RHEL 9 (spec §4.3)."""
    v2 = dataclasses.replace(X86, x86_64_v3=False, x86_64_v3_missing=("avx2", "fma"))
    monkeypatch.setattr(cli, "_host_facts", lambda: v2)
    result = CliRunner().invoke(cli.app, ["bootstrap", stack])
    assert result.exit_code == 2
    assert (
        "rhel:10 needs an x86-64-v3 CPU; this host's CPU lacks avx2, fma — use os: rhel:9 "
        f"in your --config file (mqlab bootstrap {stack} --config <file>)"
    ) in result.stderr
    assert prepare_lab_calls == []
    assert instances.read_record(stack) is None


# --- the liveness probe + record gate helpers -------------------------------------------


def _virsh_list(lines: list[str]) -> RecordingRunner:
    return RecordingRunner(results=[ScriptedResult([" Id   Name   State", "----", *lines])])


def test_stack_live_true_when_a_member_domain_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    runner = _virsh_list([" 3    lab_nha-ubuntu-a2    running", " -    lab_obs    running"])
    monkeypatch.setattr(cli, "_virsh_runner", lambda: runner)
    assert _real_stack_live("nativeha-ubuntu") is True
    assert runner.recorded[0].argv == ["virsh", "-c", "qemu:///system", "list", "--all"]


def test_stack_live_false_when_only_commons_or_shut_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    runner = _virsh_list([" -    lab_nha-ubuntu-a1    shut off", " 4    lab_obs    running"])
    monkeypatch.setattr(cli, "_virsh_runner", lambda: runner)
    assert _real_stack_live("nativeha-ubuntu") is False


def test_stack_live_false_without_probing_for_a_memberless_stack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = RecordingRunner(results=[])
    monkeypatch.setattr(cli, "_virsh_runner", lambda: runner)
    assert _real_stack_live("no-such-stack") is False
    assert runner.recorded == []


def test_stack_live_fails_loud_when_virsh_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed(monkeypatch, tmp_path)
    runner = RecordingRunner(results=[ScriptedResult(["error: no connection"], exit_code=1)])
    monkeypatch.setattr(cli, "_virsh_runner", lambda: runner)
    with pytest.raises(typer.Exit) as exc:
        _real_stack_live("nativeha-ubuntu")
    assert exc.value.exit_code == 1
    err = capsys.readouterr().err
    assert "virsh list failed (exit 1):" in err and "error: no connection" in err


def test_host_facts_probes_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "probe", lambda: X86)
    assert _real_host_facts() is X86
