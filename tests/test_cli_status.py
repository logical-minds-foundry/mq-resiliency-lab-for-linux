"""Tests for the #350 stack-wide `status` command (Task 7).

`status [<stack>]` shows per-phase satisfied/unsatisfied (✓/✗) for one stack
or all non-reserved stacks. Reuses `_probe_all` (the live state-gathering seam)
and `PHASES[i].satisfied(stack, states)`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from typer.testing import CliRunner

from mqlab import cli, instances
from mqlab.instances import InstanceRecord
from mqlab.phases import build_states
from mqlab.versions import OsRef

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

    from mqlab.stacks import Stack

# Topology mirroring test_cli_bootstrap.py: two stacks, one reserved.
# commons includes svc+app so all_vms covers the shared distributed-path VMs.
TOPO = (
    "nodes:\n"
    "  nha-ubuntu-a1: { box: mq-nativeha }\n"
    "  nha-ubuntu-a2: { box: mq-nativeha }\n"
    "  nha-ubuntu-a3: { box: mq-nativeha }\n"
    "  nha-ubuntu-b1: { box: mq-nativeha }\n"
    "  obs: { box: obs }\n"
    "  mon-probe: { box: mq-client }\n"
    "  svc-sim: { box: mq-client }\n"
    "  app-client: { box: mq-client }\n"
    "groups:\n"
    "  nha_ubuntu_a: [nha-ubuntu-a1, nha-ubuntu-a2, nha-ubuntu-a3]\n"
    "  nha_ubuntu_b: [nha-ubuntu-b1]\n"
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
    "  nativeha-rhel-crr:\n"
    "    mechanism: native-ha\n"
    "    os_family: rhel\n"
    "    short: NHARC\n"
    "    cluster_group: null\n"
    "    groups: []\n"
    "    provision: null\n"
    "    secrets: []\n"
    "    qm: {}\n"
    "    alloc: {}\n"
    "    verbs: {}\n"
    "svc: { short: SVC, conn: 10.60.0.50, exporter_port: 9158 }\n"
    "commons:\n"
    "  groups: [obs_box, probe, svc, app]\n"
    "  provision: ansible/site-obs.yml\n"
)

NET_XML = "<network><name>{name}</name></network>\n"


def _seed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    lab = tmp_path / "lab"
    nets = lab / "networks"
    nets.mkdir(parents=True)
    (lab / "topology.yaml").write_text(TOPO)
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
        "obs",
        "mon-probe",
        "svc-sim",
        "app-client",
    ]
    domains = {f"lab_{g}": "running" for g in guests} if vms else {}
    return build_states(nets=nets, domains=domains, qm_up=provision, observe=observe)


# --------------------------------------------------------------------------- #
# single-stack: phase completion rendering
# --------------------------------------------------------------------------- #


def test_status_shows_phase_completion(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The brief's canonical test: provision unsatisfied → ✗ in output."""
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli,
        "_probe_all",
        lambda deps, stack: _states(net=True, vms=True, provision=False, observe=False),
    )
    result = CliRunner().invoke(cli.app, ["status", "nativeha-ubuntu"])
    assert result.exit_code == 0
    assert "provision" in result.output and "✗" in result.output


def test_status_shows_check_for_satisfied_phases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Phases satisfied → ✓ appears; unsatisfied → ✗."""
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli,
        "_probe_all",
        lambda deps, stack: _states(net=True, vms=True, provision=False, observe=False),
    )
    result = CliRunner().invoke(cli.app, ["status", "nativeha-ubuntu"])
    assert result.exit_code == 0
    # net + vms satisfied → ✓ present
    assert "✓" in result.output
    # provision + observe unsatisfied → ✗ present
    assert "✗" in result.output
    # all four phases named
    for phase_name in ("net", "vms", "provision", "observe"):
        assert phase_name in result.output


def test_status_all_satisfied_shows_only_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When all phases are satisfied every row is ✓."""
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli,
        "_probe_all",
        lambda deps, stack: _states(net=True, vms=True, provision=True, observe=True),
    )
    result = CliRunner().invoke(cli.app, ["status", "nativeha-ubuntu"])
    assert result.exit_code == 0
    assert "✓" in result.output
    assert "✗" not in result.output


def test_status_none_satisfied_shows_only_crosses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When nothing is satisfied every row is ✗."""
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli,
        "_probe_all",
        lambda deps, stack: _states(net=False, vms=False, provision=False, observe=False),
    )
    result = CliRunner().invoke(cli.app, ["status", "nativeha-ubuntu"])
    assert result.exit_code == 0
    assert "✗" in result.output
    assert "✓" not in result.output


def test_status_probes_once_per_stack(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """_probe_all must be called exactly once for a single-stack invocation."""
    _seed(monkeypatch, tmp_path)
    probe_calls: list[str] = []

    def _counting_probe(deps: cli.Deps, stack: Stack) -> dict[str, Any]:
        probe_calls.append(stack.name)
        return _states(net=True, vms=True, provision=False, observe=False)

    monkeypatch.setattr(cli, "_probe_all", _counting_probe)
    result = CliRunner().invoke(cli.app, ["status", "nativeha-ubuntu"])
    assert result.exit_code == 0
    assert probe_calls == ["nativeha-ubuntu"]


# --------------------------------------------------------------------------- #
# single-stack: unknown name exits 2
# --------------------------------------------------------------------------- #


def test_status_unknown_stack_exits_2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _seed(monkeypatch, tmp_path)
    result = CliRunner().invoke(cli.app, ["status", "no-such-stack"])
    assert result.exit_code == 2
    assert "no-such-stack" in result.output


# --------------------------------------------------------------------------- #
# all-stacks view (no argument)
# --------------------------------------------------------------------------- #


def test_status_no_arg_shows_all_non_reserved_stacks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without a stack arg, status iterates all non-reserved stacks."""
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli,
        "_probe_all",
        lambda deps, stack: _states(net=True, vms=True, provision=False, observe=False),
    )
    result = CliRunner().invoke(cli.app, ["status"])
    assert result.exit_code == 0
    # the non-reserved stack is shown
    assert "nativeha-ubuntu" in result.output
    # phase names appear
    assert "provision" in result.output


def test_status_no_arg_skips_reserved_stack(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reserved stacks (cluster_group=None) must not appear in the all-stacks view."""
    _seed(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli,
        "_probe_all",
        lambda deps, stack: _states(net=True, vms=True, provision=False, observe=False),
    )
    result = CliRunner().invoke(cli.app, ["status"])
    assert result.exit_code == 0
    # nativeha-rhel-crr is reserved → must not appear in the all-stacks output
    assert "nativeha-rhel-crr" not in result.output


def test_status_no_arg_probes_each_non_reserved_stack_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """_probe_all must be called once per non-reserved stack in all-stacks mode."""
    _seed(monkeypatch, tmp_path)
    probe_calls: list[str] = []

    def _counting_probe(deps: cli.Deps, stack: Stack) -> dict[str, Any]:
        probe_calls.append(stack.name)
        return _states()

    monkeypatch.setattr(cli, "_probe_all", _counting_probe)
    result = CliRunner().invoke(cli.app, ["status"])
    assert result.exit_code == 0
    # only the non-reserved stack is probed
    assert probe_calls == ["nativeha-ubuntu"]


# --------------------------------------------------------------------------- #
# reserved-stack handling when named explicitly
# --------------------------------------------------------------------------- #


def test_status_reserved_stack_named_explicitly_does_not_crash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Naming a reserved stack by name must not crash — show a reserved note."""
    _seed(monkeypatch, tmp_path)
    # _probe_all should NOT be called for a reserved stack (no provision, no qm-status).
    # The command should detect cluster_group=None and short-circuit gracefully.
    probe_calls: list[str] = []
    monkeypatch.setattr(
        cli,
        "_probe_all",
        lambda deps, stack: probe_calls.append(stack.name) or _states(),
    )
    result = CliRunner().invoke(cli.app, ["status", "nativeha-rhel-crr"])
    assert result.exit_code == 0
    # Must not traceback; must emit something about "reserved"
    assert "reserved" in result.output.lower()
    # Should NOT probe a reserved stack
    assert "nativeha-rhel-crr" not in probe_calls


# --------------------------------------------------------------------------- #
# the stack's OS from its instance record (epic .github#280, T3)
# --------------------------------------------------------------------------- #


def _probe_counting(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(
        cli, "_probe_all", lambda deps, stack: calls.append(stack.name) or _states()
    )
    return calls


def test_status_shows_the_recorded_os(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _seed(monkeypatch, tmp_path)
    _probe_counting(monkeypatch)
    monkeypatch.setattr(cli, "_stack_live", lambda name: True)
    instances.write_record(InstanceRecord("nativeha-ubuntu", OsRef("ubuntu", 24), None, "t"))
    result = CliRunner().invoke(cli.app, ["status", "nativeha-ubuntu"])
    assert result.exit_code == 0, result.output
    assert "nativeha-ubuntu: OS Ubuntu 24 (ubuntu:24, instance record)" in result.output


def test_status_unrecorded_stopped_stack_says_not_bootstrapped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No record and not live: say so — never print the catalog default as its OS."""
    _seed(monkeypatch, tmp_path)
    _probe_counting(monkeypatch)
    result = CliRunner().invoke(cli.app, ["status", "nativeha-ubuntu"])
    assert result.exit_code == 0, result.output
    assert "nativeha-ubuntu: OS — not bootstrapped (no instance record)" in result.output
    assert "ubuntu:24" not in result.output


def test_status_live_stack_without_record_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    calls = _probe_counting(monkeypatch)
    monkeypatch.setattr(cli, "_stack_live", lambda name: True)
    result = CliRunner().invoke(cli.app, ["status", "nativeha-ubuntu"])
    assert result.exit_code == 2
    assert (
        "nativeha-ubuntu is running without a version record; run `mqlab teardown nativeha-ubuntu` "
        "and re-bootstrap"
    ) in result.stderr
    assert calls == []  # refused before any phase probe


def test_status_all_stacks_view_is_gated_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path)
    calls = _probe_counting(monkeypatch)
    monkeypatch.setattr(cli, "_stack_live", lambda name: True)
    result = CliRunner().invoke(cli.app, ["status"])
    assert result.exit_code == 2
    assert "run `mqlab teardown nativeha-ubuntu`" in result.stderr
    assert calls == []
