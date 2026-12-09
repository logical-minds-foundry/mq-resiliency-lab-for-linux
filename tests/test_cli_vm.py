from __future__ import annotations

import io
from typing import TYPE_CHECKING, Any

import pytest
import typer
from rich.console import Console
from typer.testing import CliRunner

from mqlab import cli
from mqlab.cli import _ensure_local_boxes as _real_ensure_local_boxes  # captured before the stub
from mqlab.render import Renderer
from mqlab.transcript import Transcript, transcript_path
from tests.fakes import RecordingRunner, ScriptedResult

if TYPE_CHECKING:
    from pathlib import Path

    from mqlab.orchestrator import Pauser
    from mqlab.runner import CommandRunner

_VIRSH = ["virsh", "-c", "qemu:///system"]


class _NoPause:
    def wait(self) -> None:
        return None


def _deps(runner: CommandRunner, pauser: Pauser) -> cli.Deps:
    return cli.Deps(
        runner=runner,
        renderer=Renderer(Console(file=io.StringIO(), force_terminal=False, width=80)),
        transcript=Transcript(transcript_path("vm", "20260609T000000Z")),
        pauser=pauser,
    )


# --- vm inventory / roster: render the static maps from topology (stacks) ---


def test_vm_inventory_writes_and_echoes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    (tmp_path / "lab").mkdir(parents=True)
    (tmp_path / "lab" / "topology.yaml").write_text(
        "nodes:\n  rdqm-a1: {nics: {net-mgmt: 10.50.0.31}}\n"
        "groups:\n  rdqm_a: [rdqm-a1]\n"
        "stacks:\n  rdqm-rhel: {short: RDQM, groups: [rdqm_a]}\n"
    )
    runner = RecordingRunner(results=[])
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(runner, _NoPause()))
    result = CliRunner().invoke(cli.app, ["vm", "inventory"])
    assert result.exit_code == 0
    written = (tmp_path / "build" / "work" / "inventory.ini").read_text()
    assert "[rdqm_a]" in written
    assert "rdqm-a1 ansible_host=10.50.0.31" in written
    assert "[rdqm_rhel:children]" in written


def test_vm_roster_writes_and_echoes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    (tmp_path / "lab").mkdir(parents=True)
    (tmp_path / "lab" / "topology.yaml").write_text(
        "nodes:\n  rdqm-a1: {nics: {net-mgmt: 10.50.0.31}}\n"
        "groups:\n  rdqm_a: [rdqm-a1]\n"
        "stacks:\n  rdqm-rhel: {short: RDQM, groups: [rdqm_a]}\n"
    )
    runner = RecordingRunner(results=[])
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(runner, _NoPause()))
    result = CliRunner().invoke(cli.app, ["vm", "roster"])
    assert result.exit_code == 0
    written = (tmp_path / "build" / "work" / "salt" / "roster").read_text()
    assert "rdqm-a1:" in written
    assert "host: 10.50.0.31" in written
    assert "roster_groups:\n      - rdqm_a" in written
    assert "roster_stacks:\n      - rdqm-rhel" in written


# --- vm ssh: TTY passthrough; runs from lab/ against the shared dotfile (#355) ---


def test_vm_ssh_execs_vagrant_in_lab(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    (tmp_path / "lab").mkdir(parents=True)
    chdirs: list[str] = []
    execs: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(cli.os, "chdir", lambda p: chdirs.append(str(p)))
    monkeypatch.setattr(cli.os, "execvp", lambda f, a: execs.append((f, a)))
    result = CliRunner().invoke(cli.app, ["vm", "ssh", "node-a1"])
    assert result.exit_code == 0
    assert execs == [("vagrant", ["vagrant", "ssh", "node-a1"])]
    assert chdirs and chdirs[0].endswith("/lab")
    # vagrant ssh points at the shared dotfile so it finds a lab this checkout didn't create (#355)
    assert cli.os.environ["VAGRANT_DOTFILE_PATH"].endswith("build/state/vagrant")


def test_fetch_mq_tarball_delegates_to_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # the manifest fetch callback now auto-downloads (no-auth CDN) instead of raising (#276)
    calls = {}
    monkeypatch.setattr(
        cli, "download_mq_tarball", lambda name, dest: calls.update(name=name, dest=dest)
    )
    name = "9.4.5.0-IBM-MQ-Advanced-for-Developers-UbuntuLinuxARM64.tar.gz"
    cli._fetch_mq_tarball(name, tmp_path / "t")
    assert calls == {"name": name, "dest": tmp_path / "t"}


# --- local box auto-build (#276/#291): build/register the RHEL box on a fresh box ---
def test_parse_box_list() -> None:
    txt = "rhel/9-x86_64          (libvirt, 0, (arm64))\ncloud-image/ubuntu-24.04 (libvirt, 1)\n"
    assert cli.parse_box_list(txt) == {
        "rhel/9-x86_64": "(libvirt, 0, (arm64))",
        "cloud-image/ubuntu-24.04": "(libvirt, 1)",
    }


def test_parse_box_list_no_boxes() -> None:
    assert cli.parse_box_list("There are no installed boxes!\n") == {}


def _seed_resolved(tmp_path: Path, body: str) -> None:
    (tmp_path / "build" / "work" / "lab").mkdir(parents=True)
    (tmp_path / "build" / "work" / "lab" / "topology.resolved.yaml").write_text(body)


# The builder argv (box._build_steps / builder_args) is covered in tests/test_box_build.py:
# every input comes from the catalog (epic .github#280, #1274).


# --- ensure_local_boxes now delegates box building to box.build_boxes (#91, T2),
#     keeping the DVD staging step inline. Bootstrap + `mqlab box build` share one core.
def test_ensure_local_boxes_delegates_to_build_core(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed_resolved(tmp_path, "nodes:\n  rdqm-a1: {box: rhel/9-x86_64}\n")
    calls: dict[str, Any] = {}
    monkeypatch.setattr(
        cli.box, "build_boxes", lambda names, *, force: calls.update(names=names, force=force)
    )
    _real_ensure_local_boxes(["rdqm-a1"])
    assert calls == {"names": ["rhel/9-x86_64"], "force": False}


def test_ensure_local_boxes_noop_when_no_local_box(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed_resolved(tmp_path, "nodes:\n  obs: {box: cloud-image/ubuntu-24.04}\n")
    built: list[list[str]] = []
    monkeypatch.setattr(cli.box, "build_boxes", lambda names, *, force: built.append(names))
    _real_ensure_local_boxes(["obs"])  # no local box + no dvd -> no build, no staging
    assert built == []


def test_guests_dvds(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed_resolved(
        tmp_path,
        "nodes:\n  rdqm-a1: {box: rhel/9-x86_64, dvd: /pool/rhel.iso}\n"
        "  obs: {box: cloud-image/ubuntu-24.04}\n",
    )
    assert cli._guests_dvds(["rdqm-a1", "obs"]) == ["rhel.iso"]
    assert cli._guests_dvds(["obs"]) == []


def test_ensure_local_boxes_stages_dvd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed_resolved(tmp_path, "nodes:\n  rdqm-a1: {box: rhel/9-x86_64, dvd: /pool/rhel.iso}\n")
    # box building is delegated away; only the DVD staging remains inline here
    monkeypatch.setattr(cli.box, "build_boxes", lambda names, *, force: None)
    runner = RecordingRunner(results=[ScriptedResult([])])
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(runner, _NoPause()))
    _real_ensure_local_boxes(["rdqm-a1"])
    assert [c.argv for c in runner.recorded] == [
        ["bash", str(tmp_path / "lab/scripts/stage-rhel-iso.sh"), "--iso", "rhel.iso"]
    ]


def test_ensure_local_boxes_dvd_only_skips_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    # a (hypothetical) cloud box with a dvd -> no local box to build, but the dvd is staged
    _seed_resolved(tmp_path, "nodes:\n  n1: {box: cloud-image/ubuntu-24.04, dvd: /pool/x.iso}\n")
    built: list[list[str]] = []
    monkeypatch.setattr(cli.box, "build_boxes", lambda names, *, force: built.append(names))
    runner = RecordingRunner(results=[ScriptedResult([])])
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(runner, _NoPause()))
    _real_ensure_local_boxes(["n1"])
    assert built == []
    assert [c.argv for c in runner.recorded] == [
        ["bash", str(tmp_path / "lab/scripts/stage-rhel-iso.sh"), "--iso", "x.iso"]
    ]


def test_ensure_local_boxes_dvd_stage_failure_exits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed_resolved(tmp_path, "nodes:\n  rdqm-a1: {box: rhel/9-x86_64, dvd: /pool/rhel.iso}\n")
    monkeypatch.setattr(cli.box, "build_boxes", lambda names, *, force: None)
    runner = RecordingRunner(results=[ScriptedResult([], exit_code=1)])
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(runner, _NoPause()))
    with pytest.raises(typer.Exit):
        _real_ensure_local_boxes(["rdqm-a1"])
