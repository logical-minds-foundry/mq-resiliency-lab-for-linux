"""Topology coverage for the Native HA stacks — nativeha-rhel-crr (#246, #267, #350) and
its OS-as-only-variable peer nativeha-ubuntu (#417).

Each stack is ONE consolidated full-HADR stack (not the older _ha/_dr triple), and —
unlike RDQM — Native HA has no floating VIP, so the QM must parse without one.
The two arms share the mqmonitor@ verbs/mechanism; only OS, groups, QM names, and the
provision playbook differ.
"""

import pathlib
from typing import Any

import yaml

from mqlab.stacks import lab_stacks, stack_dr_hosts, stack_members, stack_members_effective
from mqlab.versions import load_catalog


def _topology() -> dict[str, Any]:
    return yaml.safe_load(pathlib.Path("lab/topology.yaml").read_text())


def test_nativeha_rhel_stack_uses_mqmonitor_verbs() -> None:
    stack = lab_stacks()["nativeha-rhel-crr"]
    assert stack.mechanism == "native-ha"
    # lifecycle is the mqmonitor@ systemd unit, NOT endmqm/strmqm/pcs
    assert "mqmonitor@" in stack.verbs["qm-up"]["cmd"]
    assert "mqmonitor@" in stack.verbs["qm-down"]["cmd"]
    # CRR / DR verbs (Phase 3): planned cross-site switchover
    assert stack.verbs["dr-cutover"]["playbook"] == "site-nativeha-switchover.yml"
    assert stack.verbs["dr-failback"]["playbook"] == "site-nativeha-switchover.yml"
    # diagnostics capture (runmqras, read-only)
    assert "runmqras" in stack.verbs["diagnostics"]["cmd"]


def test_nativeha_rhel_declares_its_dr_groups() -> None:
    # #188: the dr_groups marker names the DR (site-B) group `bootstrap --no-dr` skips.
    # Its presence is the signal that this stack supports HA-only bring-up.
    assert lab_stacks()["nativeha-rhel-crr"].dr_groups == ["nha_rhel_crr_b"]


def test_nativeha_rhel_dr_hosts_are_site_b() -> None:
    # #188: the dr_groups marker resolves to exactly the three site-B guests.
    assert stack_dr_hosts("nativeha-rhel-crr") == [
        "nha-rhel-crr-b1",
        "nha-rhel-crr-b2",
        "nha-rhel-crr-b3",
    ]


def test_nativeha_rhel_effective_members_drop_site_b_under_no_dr() -> None:
    # #188: --no-dr brings up the site-A members only; a full bootstrap is unchanged.
    full = stack_members("nativeha-rhel-crr")
    assert full is not None
    effective = stack_members_effective("nativeha-rhel-crr", no_dr=True)
    assert effective is not None
    assert effective == [m for m in full if not m.startswith("nha-rhel-crr-b")]
    assert "nha-rhel-crr-b1" not in effective
    assert stack_members_effective("nativeha-rhel-crr", no_dr=False) == full


def test_one_consolidated_full_hadr_stack() -> None:
    stacks = lab_stacks()
    s = stacks["nativeha-rhel-crr"]
    # the keystone: both sites (HA + DR) in one stack (#267); commons (svc/app) are
    # shared and provisioned separately, so they are NOT in the stack's groups (#350)
    assert set(s.groups) == {"nha_rhel_crr_a", "nha_rhel_crr_b"}
    # no partial throwaway stacks
    assert "nativeha_ha" not in stacks
    assert "nativeha_dr" not in stacks


def test_platform_qualified_node_groups() -> None:
    g = _topology()["groups"]
    assert set(g["nha_rhel_crr_a"]) == {"nha-rhel-crr-a1", "nha-rhel-crr-a2", "nha-rhel-crr-a3"}
    assert set(g["nha_rhel_crr_b"]) == {"nha-rhel-crr-b1", "nha-rhel-crr-b2", "nha-rhel-crr-b3"}


def test_nativeha_rhel_nodes_boot_the_baked_fat_box() -> None:
    # #88/#668: the six nha-rhel-* nodes boot the baked mq-nativeha-rhel9 fat box
    # (not the bare rhel9-x86_64), so a bootstrap skips the MQ install. No kernel pin
    # and no extra_disk — Native HA replicates in MQ's raft log, not DRBD.
    nodes = _topology()["nodes"]
    for h in (
        "nha-rhel-crr-a1",
        "nha-rhel-crr-a2",
        "nha-rhel-crr-a3",
        "nha-rhel-crr-b1",
        "nha-rhel-crr-b2",
        "nha-rhel-crr-b3",
    ):
        assert nodes[h]["box"] == "mq-nativeha"
        assert "extra_disk" not in nodes[h]


def test_stack_parses_without_a_vip() -> None:
    # Native HA has no floating VIP (multi-instance CONNAME list instead);
    # QmConfig.vip must be optional for the stack to parse.
    s = lab_stacks()["nativeha-rhel-crr"]
    assert s.qm.qm_app == "NHARCAPP"  # short-derived (#351)
    assert s.qm.qm_svc == "SVCQM"  # single shared counterparty (#446)
    assert s.qm.req_queue == "NHARC.SVC.REQUEST"
    assert s.qm.vip == ""


# --- nativeha-ubuntu (#417): the Ubuntu peer arm. Same mechanism/verbs as RHEL,
# only the OS, groups, QM names, and provision playbook differ. ---


def test_nativeha_ubuntu_stack_uses_mqmonitor_verbs() -> None:
    stack = lab_stacks()["nativeha-ubuntu"]
    assert stack.mechanism == "native-ha"
    assert stack.os_family == "ubuntu"
    # same lifecycle as the RHEL arm: the mqmonitor@ systemd unit
    assert "mqmonitor@" in stack.verbs["qm-up"]["cmd"]
    assert "mqmonitor@" in stack.verbs["qm-down"]["cmd"]
    # CRR / DR verbs route to the Ubuntu switchover playbook
    assert stack.verbs["dr-cutover"]["playbook"] == "site-nativeha-ubuntu-switchover.yml"
    assert stack.verbs["dr-failback"]["playbook"] == "site-nativeha-ubuntu-switchover.yml"
    assert "runmqras" in stack.verbs["diagnostics"]["cmd"]


def test_nativeha_ubuntu_one_consolidated_full_hadr_stack() -> None:
    stacks = lab_stacks()
    s = stacks["nativeha-ubuntu"]
    # both sites (HA + DR) in one stack (#267); commons (svc/app) are shared (#350)
    assert set(s.groups) == {"nha_ubuntu_a", "nha_ubuntu_b"}
    assert s.cluster_group == "nha_ubuntu_a"
    assert s.provision == "ansible/site-nativeha-ubuntu.yml"


def test_nativeha_ubuntu_declares_its_dr_groups() -> None:
    # #188: the dr_groups marker names the DR (site-B) group `bootstrap --no-dr` skips.
    # Its presence is the signal that this stack supports HA-only bring-up.
    assert lab_stacks()["nativeha-ubuntu"].dr_groups == ["nha_ubuntu_b"]


def test_nativeha_ubuntu_dr_hosts_are_site_b() -> None:
    # #188: the dr_groups marker resolves to exactly the three site-B guests.
    assert stack_dr_hosts("nativeha-ubuntu") == ["nha-ubuntu-b1", "nha-ubuntu-b2", "nha-ubuntu-b3"]


def test_nativeha_ubuntu_effective_members_drop_site_b_under_no_dr() -> None:
    # #188: --no-dr brings up the site-A members only; a full bootstrap is unchanged.
    full = stack_members("nativeha-ubuntu")
    assert full is not None
    effective = stack_members_effective("nativeha-ubuntu", no_dr=True)
    assert effective is not None
    assert effective == [m for m in full if not m.startswith("nha-ubuntu-b")]
    assert "nha-ubuntu-b1" not in effective
    assert stack_members_effective("nativeha-ubuntu", no_dr=False) == full


def test_nativeha_ubuntu_node_groups_and_host_resolved_platform() -> None:
    topo = _topology()
    g = topo["groups"]
    assert set(g["nha_ubuntu_a"]) == {"nha-ubuntu-a1", "nha-ubuntu-a2", "nha-ubuntu-a3"}
    assert set(g["nha_ubuntu_b"]) == {"nha-ubuntu-b1", "nha-ubuntu-b2", "nha-ubuntu-b3"}
    # The nodes boot the baked Ubuntu mq-nativeha box (#103 T6), but host-arch resolution
    # is PRESERVED — it lives at the box layer: unlike the x86-pinned RHEL entry, the
    # Ubuntu catalog entry carries NO arch pin, so the box tracks the host arch (native
    # arm64 on the Mac).
    cat = load_catalog()
    assert cat.oses[cat.default_os("nativeha-ubuntu")].arch_pin is None


def test_nativeha_ubuntu_nodes_boot_the_baked_fat_box() -> None:
    # #103 T6: the six nha-ubuntu-* nodes boot the baked, host-resolved mq-nativeha-ubuntu24
    # fat box (not the bare host-resolved Ubuntu base), so a bootstrap skips the MQ install.
    # No extra_disk — Native HA replicates in MQ's raft log, not DRBD (mirrors the RHEL arm).
    nodes = _topology()["nodes"]
    for h in (
        "nha-ubuntu-a1",
        "nha-ubuntu-a2",
        "nha-ubuntu-a3",
        "nha-ubuntu-b1",
        "nha-ubuntu-b2",
        "nha-ubuntu-b3",
    ):
        assert nodes[h]["box"] == "mq-nativeha"
        assert "extra_disk" not in nodes[h]


def test_nativeha_ubuntu_stack_parses_without_a_vip() -> None:
    s = lab_stacks()["nativeha-ubuntu"]
    assert s.qm.qm_app == "NHAUAPP"  # short-derived (#351)
    assert s.qm.qm_svc == "SVCQM"  # single shared counterparty (#446)
    assert s.qm.req_queue == "NHAU.SVC.REQUEST"
    assert s.qm.vip == ""


def test_nativeha_arms_use_collision_free_resources() -> None:
    """The two coexisting stacks must not share exporter ports, app_unit, or node IPs."""
    stacks = lab_stacks()
    rhel, ubuntu = stacks["nativeha-rhel-crr"], stacks["nativeha-ubuntu"]
    # distinct app exporter ports + scrape unit so both can run at once (#417). The
    # svc exporter is now a single shared SVCQM target (#446), so there is no per-stack
    # svc port to collide on.
    assert ubuntu.alloc["exporter_app_port"] != rhel.alloc["exporter_app_port"]
    assert "exporter_svc_port" not in ubuntu.alloc and "exporter_svc_port" not in rhel.alloc
    assert ubuntu.alloc["app_unit"] != rhel.alloc["app_unit"]
    # no IP collision across ALL node NICs in the topology (the other arms run too)
    topo = _topology()
    nodes = topo["nodes"]
    ubuntu_hosts = set(topo["groups"]["nha_ubuntu_a"]) | set(topo["groups"]["nha_ubuntu_b"])
    ubuntu_ips: set[str] = set()
    other_ips: set[str] = set()
    for host, spec in nodes.items():
        for ip in (spec.get("nics") or {}).values():
            (ubuntu_ips if host in ubuntu_hosts else other_ips).add(ip)
    assert ubuntu_ips.isdisjoint(other_ips)
