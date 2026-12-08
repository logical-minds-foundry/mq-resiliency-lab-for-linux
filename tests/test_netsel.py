from __future__ import annotations

from typing import TYPE_CHECKING

from mqlab.netsel import lab_net_names, parse_net_states, resolve_nets, select_nets

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

NAMES = ["net-data-a", "net-data-b", "net-hb-a", "net-wan"]


def test_select_all_returns_every_name() -> None:
    assert select_nets("all", NAMES) == NAMES


def test_select_regex_matches_subset() -> None:
    assert select_nets("data", NAMES) == ["net-data-a", "net-data-b"]


def test_select_exact_name_matches_only_itself() -> None:
    assert select_nets("net-wan", NAMES) == ["net-wan"]


def test_select_no_match_returns_empty() -> None:
    assert select_nets("nope", NAMES) == []


def test_lab_net_names_reads_xml_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    nets = tmp_path / "lab" / "networks"
    nets.mkdir(parents=True)
    (nets / "net-wan.xml").write_text("<network/>")
    (nets / "net-data-a.xml").write_text("<network/>")
    (nets / "other.txt").write_text("x")  # ignored: not net-*.xml
    assert lab_net_names() == ["net-data-a", "net-wan"]


def test_resolve_filters_lab_net_names(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    nets = tmp_path / "lab" / "networks"
    nets.mkdir(parents=True)
    for name in ("net-hb-a", "net-hb-b", "net-wan"):
        (nets / f"{name}.xml").write_text("<network/>")
    assert resolve_nets("hb") == ["net-hb-a", "net-hb-b"]


def test_parse_net_states_extracts_name_and_state() -> None:
    text = (
        " Name         State      Autostart   Persistent\n"
        "------------------------------------------------------\n"
        " net-data-a   active     yes         yes\n"
        " net-wan      inactive   no          yes\n"
    )
    assert parse_net_states(text) == {"net-data-a": "active", "net-wan": "inactive"}


def test_parse_net_states_skips_header_rule_and_short_lines() -> None:
    assert parse_net_states("\n   \nName State Autostart\n------\n bad\n") == {}
