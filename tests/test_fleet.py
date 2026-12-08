from __future__ import annotations

from typing import TYPE_CHECKING

from mqlab.fleet import fleet_rows, lab_guests, parse_domain_states
from mqlab.versions import load_catalog

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

VIRSH = """\
 Id   Name             State
---------------------------------
 -    lab_rdqm-a1      shut off
 49   lab_nha-ubuntu-b1 running
"""


def test_parse_domain_states_extracts_name_and_multiword_state() -> None:
    assert parse_domain_states(VIRSH) == {"lab_rdqm-a1": "shut off", "lab_nha-ubuntu-b1": "running"}


def test_parse_domain_states_skips_chrome_and_short_lines() -> None:
    assert parse_domain_states("\n   \nId Name State\n----\n bad\n") == {}


def test_lab_guests_maps_each_guest_to_its_generated_box(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """guest -> box through the version layer: a stack node gets its role on its stack's
    OS, a shared node its role on the infra OS."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    (tmp_path / "lab").mkdir(parents=True)
    (tmp_path / "lab" / "topology.yaml").write_text(
        "nodes:\n  rdqm-a1: { box: mq-rdqm }\n  obs: { box: obs }\n  infra-svc: { box: infra }\n"
        "groups:\n  rdqm_a: [rdqm-a1]\n"
        "stacks:\n  rdqm-rhel: { os_family: rhel, groups: [rdqm_a] }\n"
    )
    cat = load_catalog()
    assert lab_guests() == {
        "rdqm-a1": cat.box("mq-rdqm", cat.default_os("rdqm-rhel")).name,
        "obs": cat.box("obs", cat.infra).name,
        "infra-svc": cat.box("infra", cat.infra).name,
    }


def test_fleet_rows_joins_state_and_stacks_and_sorts_by_columns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    (tmp_path / "lab").mkdir(parents=True)
    (tmp_path / "lab" / "topology.yaml").write_text(
        "groups:\n  nha_ubuntu_a: [nha-ubuntu-a1]\n  nha_ubuntu_b: [nha-ubuntu-b1]\n"
        "  rdqm_a: [rdqm-a1]\n"
        "stacks:\n  nativeha-ubuntu:\n    groups: [nha_ubuntu_a, nha_ubuntu_b]\n"
        "  rdqm-rhel:\n    groups: [rdqm_a]\n"
    )
    boxes = {
        "rdqm-a1": "mq-rdqm-rhel9",
        "nha-ubuntu-a1": "mq-nativeha-ubuntu24",
        "nha-ubuntu-b1": "mq-nativeha-ubuntu24",
    }
    states = {"lab_nha-ubuntu-a1": "running"}
    rows = fleet_rows(boxes, states)
    by_guest = {r.guest: r for r in rows}
    assert by_guest["rdqm-a1"].state == "not created"
    assert by_guest["rdqm-a1"].stacks == "rdqm-rhel"
    assert by_guest["nha-ubuntu-b1"].stacks == "nativeha-ubuntu"
    assert by_guest["nha-ubuntu-a1"].state == "running"
    # sorted by column left-to-right (guest first): plain alphabetical by guest
    assert [r.guest for r in rows] == ["nha-ubuntu-a1", "nha-ubuntu-b1", "rdqm-a1"]
