"""_ensure_prereqs_for_commons — the single place that ensures the commons (obs)
fresh-volume prerequisites (MQ tarball + galaxy collections + PKI), in dependency
order (#343/#350)."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING

from rich.console import Console

from mqlab import cli
from mqlab.render import Renderer
from mqlab.transcript import Transcript, transcript_path
from mqlab.versions import load_catalog
from tests.fakes import RecordingRunner, ScriptedResult

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


class _NoPause:
    def wait(self) -> None:
        return None


def _deps(runner: RecordingRunner) -> cli.Deps:
    return cli.Deps(
        runner=runner,
        renderer=Renderer(Console(file=io.StringIO(), force_terminal=False, width=80)),
        transcript=Transcript(transcript_path("prereqs", "20260610T000000Z")),
        pauser=_NoPause(),
    )


def _seed(tmp_path: Path) -> None:
    (tmp_path / "lab").mkdir(parents=True)
    (tmp_path / "lab" / "topology.yaml").write_text(
        "nodes:\n"
        "  obs: {box: obs, nics: {net-mgmt: 10.50.0.2}}\n"
        "  mon-probe: {box: mq-client, nics: {net-mgmt: 10.50.0.3}}\n"
        "groups:\n  obs_box: [obs]\n  probe: [mon-probe]\n"
        "commons:\n  groups: [obs_box, probe]\n  provision: ansible/site-obs.yml\n"
    )


def test_ensure_prereqs_for_commons_runs_mq_then_galaxy_then_pki(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed(tmp_path)
    ensured: list[tuple[set[str], str]] = []
    monkeypatch.setattr(
        cli,
        "ensure_mq_tarballs_for_boxes",
        lambda boxes, version, *a, **k: ensured.append(({b.name for b in boxes}, version)),
    )
    runner = RecordingRunner(results=[ScriptedResult([]), ScriptedResult([])])  # galaxy, pki
    monkeypatch.setattr(cli, "build_deps", lambda verb, ts: _deps(runner))

    cli._ensure_prereqs_for_commons()

    # MQ tarball ensured for the MQ-bearing commons box (its shared OS) at the repo-default
    # version; obs carries no MQ (#1584), so it drives no tarball ensure.
    cat = load_catalog()
    commons = {cat.box("mq-client", cat.infra_mq).name}
    assert ensured == [(commons, cli.DEFAULT_MQ_VERSION)]
    argvs = [c.argv for c in runner.recorded]
    # galaxy collections installed before the PKI play (which needs community.crypto)
    assert argvs[0][:3] == ["ansible-galaxy", "collection", "install"]
    assert "site-pki.yml" in argvs[1]
