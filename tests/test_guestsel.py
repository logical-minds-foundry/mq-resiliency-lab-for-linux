from __future__ import annotations

from typing import TYPE_CHECKING

from mqlab.guestsel import lab_guest_names, resolve_guests, select_guests

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

NAMES = ["node-a1", "node-a2", "nha-ubuntu-a1", "rdqm-a1"]


def test_select_all_returns_every_name() -> None:
    assert select_guests("all", NAMES) == NAMES


def test_select_regex_matches_subset() -> None:
    assert select_guests("nha", NAMES) == ["nha-ubuntu-a1"]


def test_select_exact_name_matches_only_itself() -> None:
    assert select_guests("node-a1", NAMES) == ["node-a1"]


def test_select_no_match_returns_empty() -> None:
    assert select_guests("zzz", NAMES) == []


def test_lab_guest_names_reads_topology(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    (tmp_path / "lab").mkdir(parents=True)
    (tmp_path / "lab" / "topology.yaml").write_text("nodes:\n  rdqm-a1: {}\n  node-a1: {}\n")
    assert lab_guest_names() == ["node-a1", "rdqm-a1"]


def test_resolve_filters_lab_guest_names(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    (tmp_path / "lab").mkdir(parents=True)
    (tmp_path / "lab" / "topology.yaml").write_text(
        "nodes:\n  nha-ubuntu-a1: {}\n  nha-ubuntu-b1: {}\n  node-a1: {}\n"
    )
    assert resolve_guests("nha") == ["nha-ubuntu-a1", "nha-ubuntu-b1"]


def test_resolve_guests_resolves_a_stack_name_to_members_in_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    (tmp_path / "lab").mkdir(parents=True)
    (tmp_path / "lab" / "topology.yaml").write_text(
        "nodes:\n  rdqm-a1: {}\n  rdqm-b1: {}\n  rdqm-b2: {}\n"
        "groups:\n  rdqm_a: [rdqm-a1]\n  rdqm_b: [rdqm-b1, rdqm-b2]\n"
        "stacks:\n  rdqm-rhel:\n    short: RDQM\n    groups: [rdqm_a, rdqm_b]\n"
    )
    # a stack name wins over regex, and returns members in declared (bring-up) order
    assert resolve_guests("rdqm-rhel") == ["rdqm-a1", "rdqm-b1", "rdqm-b2"]
