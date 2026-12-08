"""Tests for the Stack model (mqlab.stacks) introduced in #350 Task 1a.

The seeded topology mirrors the real stacks: block but is self-contained
so the tests run without a real lab checkout.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from mqlab.hostfacts import AARCH64, X86_64, HostFacts
from mqlab.stacks import (
    QmConfig,
    _svc_identity,
    dashboard_folder_for,
    lab_stacks,
    rhel_stack_unsupported_reason,
    stack_dr_hosts,
    stack_members,
    stack_members_effective,
)

if TYPE_CHECKING:
    from pathlib import Path

# Host-facts fixtures for the arch-capability predicate (#847). Only `arch` is
# load-bearing here; kvm/distro/vergil are irrelevant to the RHEL-on-aarch64 rule.
ARM = HostFacts(arch=AARCH64, kvm=True, distro_family="apt", in_vergil=False, x86_64_v3=False)
X86 = HostFacts(arch=X86_64, kvm=True, distro_family="dnf", in_vergil=False, x86_64_v3=True)


def test_qmconfig_derives_app_svc_and_channel_pair() -> None:
    # svc is the single shared counterparty (SVCQM), not a per-stack {short}SVC (#446)
    qm = QmConfig(name="RDQMAPP", short="RDQM", vip="10.10.1.100", svc="SVCQM")
    assert qm.qm_app == "RDQMAPP"
    assert qm.qm_svc == "SVCQM"
    assert qm.chl_to_svc == "RDQMAPP.SVCQM"
    assert qm.chl_to_app == "SVCQM.RDQMAPP"


def test_qmconfig_svc_defaults_empty() -> None:
    qm = QmConfig(name="RDQMAPP")
    assert qm.svc == ""  # no retired-name default
    assert qm.qm_svc == ""


def test_qmconfig_req_queue_derives_from_short() -> None:
    qm = QmConfig(name="RDQMAPP", short="RDQM", svc="SVCQM", svc_conn="10.60.0.50")
    assert qm.req_queue == "RDQM.SVC.REQUEST"  # this stack's own queue on SVCQM (1b)


def test_qmconfig_req_queue_empty_without_short() -> None:
    assert QmConfig(name="RDQMAPP").req_queue == ""


def test_svc_identity_reads_the_svc_block() -> None:
    topo = {"svc": {"short": "SVC", "conn": "10.60.0.50"}}
    assert _svc_identity(topo) == ("SVCQM", "10.60.0.50")


def test_svc_identity_fail_loud_when_incomplete() -> None:
    with pytest.raises(ValueError, match="svc"):
        _svc_identity({"svc": {"short": "SVC"}})  # no conn


# Minimal seeded topology covering all 3 stacks + the groups they reference.
TOPO = (
    "nodes:\n"
    "  rdqm-a1: { box: mq-rdqm }\n"
    "  rdqm-a2: { box: mq-rdqm }\n"
    "  rdqm-a3: { box: mq-rdqm }\n"
    "  rdqm-b1: { box: mq-rdqm }\n"
    "  rdqm-b2: { box: mq-rdqm }\n"
    "  rdqm-b3: { box: mq-rdqm }\n"
    "  nha-rhel-crr-a1: { box: mq-nativeha }\n"
    "  nha-rhel-crr-a2: { box: mq-nativeha }\n"
    "  nha-rhel-crr-a3: { box: mq-nativeha }\n"
    "  nha-rhel-crr-b1: { box: mq-nativeha }\n"
    "  nha-rhel-crr-b2: { box: mq-nativeha }\n"
    "  nha-rhel-crr-b3: { box: mq-nativeha }\n"
    "groups:\n"
    "  rdqm_a:     [rdqm-a1, rdqm-a2, rdqm-a3]\n"
    "  rdqm_b:     [rdqm-b1, rdqm-b2, rdqm-b3]\n"
    "  nha_rhel_crr_a: [nha-rhel-crr-a1, nha-rhel-crr-a2, nha-rhel-crr-a3]\n"
    "  nha_rhel_crr_b: [nha-rhel-crr-b1, nha-rhel-crr-b2, nha-rhel-crr-b3]\n"
    "stacks:\n"
    "  rdqm-rhel:\n"
    "    mechanism: rdqm\n"
    "    os_family: rhel\n"
    "    short: RDQM\n"
    "    cluster_group: rdqm_a\n"
    "    groups: [rdqm_a, rdqm_b]\n"
    "    provision: ansible/site-rdqm.yml\n"
    "    secrets: [mqweb_admin_password]\n"
    "    qm: { vip: 10.10.1.100, svc_conn: 10.60.0.50 }\n"
    "    alloc:\n"
    "      exporter_app_port: 9159\n"
    "      exporter_svc_port: 9160\n"
    "      app_unit: app-rdqm\n"
    "      svc_port: 1414\n"
    "    verbs:\n"
    "      qm-create: { script: rdqm-qm-create.sh }\n"
    "      qm-status: { cmd: '/opt/mqm/bin/rdqmstatus -m {qm}' }\n"
    "      qm-up:     { cmd: \"su mqm -c '/opt/mqm/bin/strmqm {qm}'\" }\n"
    "      qm-down:   { cmd: \"su mqm -c '/opt/mqm/bin/endmqm -w {qm}'\" }\n"
    "  nativeha-rhel-crr:\n"
    "    mechanism: native-ha\n"
    "    os_family: rhel\n"
    "    short: NHARC\n"
    "    cluster_group: nha_rhel_crr_a\n"
    "    groups: [nha_rhel_crr_a, nha_rhel_crr_b]\n"
    "    provision: ansible/site-nativeha.yml\n"
    "    secrets: [mqweb_admin_password]\n"
    "    qm: { svc_conn: 10.60.0.50 }\n"
    "    alloc:\n"
    "      exporter_app_port: 9161\n"
    "      exporter_svc_port: 9162\n"
    "      app_unit: app-nhar-crr\n"
    "      svc_port: 1414\n"
    "    verbs:\n"
    "      qm-create:   { playbook: site-nativeha.yml }\n"
    "      qm-status:   { cmd: \"su - mqm -c '/opt/mqm/bin/dspmq -m {qm} -o nativeha -x'\" }\n"
    "      qm-up:       { cmd: 'systemctl start mqmonitor@{qm}' }\n"
    "      qm-down:     { cmd: 'systemctl stop mqmonitor@{qm}' }\n"
    "      dr-cutover:  { playbook: site-nativeha-switchover.yml }\n"
    "      dr-failback: { playbook: site-nativeha-switchover.yml }\n"
    "      diagnostics: { cmd: \"su - mqm -c '/opt/mqm/bin/runmqras -qmlist {qm}'\" }\n"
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
    "svc: { short: SVC, conn: 10.60.0.50, listener_port: 1414, exporter_port: 9158 }\n"
)


def _seed(tmp_path: Path) -> None:
    (tmp_path / "lab").mkdir(parents=True)
    (tmp_path / "lab" / "topology.yaml").write_text(TOPO)


def test_three_canonical_stacks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed(tmp_path)
    stacks = lab_stacks()
    assert set(stacks) == {"rdqm-rhel", "nativeha-rhel-crr", "nativeha-ubuntu"}
    rr = stacks["rdqm-rhel"]
    assert rr.mechanism == "rdqm"
    assert rr.os_family == "rhel"
    assert rr.short == "RDQM"
    assert rr.qm.qm_app == "RDQMAPP"  # name derives from short (#351)
    assert "rdqm_a" in rr.groups and "rdqm_b" in rr.groups  # full HADR shape


def test_stack_members_flattens_groups(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed(tmp_path)
    members = stack_members("rdqm-rhel")
    assert members is not None
    assert "rdqm-a1" in members
    assert "rdqm-b1" in members  # site B in canonical shape


def test_stack_members_unknown_returns_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed(tmp_path)
    assert stack_members("no-such-stack") is None


def test_stack_members_skips_unknown_group(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A group name in stacks: that is not in groups: is silently skipped (returns [])."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    # Topology with a stack that references a group not in groups: block.
    topo = (
        "nodes:\n"
        "  h1: {}\n"
        "groups:\n"
        "  real_group: [h1]\n"
        "stacks:\n"
        "  my-stack:\n"
        "    mechanism: rdqm\n"
        "    os_family: rhel\n"
        "    short: TEST\n"
        "    groups: [real_group, phantom_group]\n"
        "    provision: null\n"
        "    secrets: []\n"
        "    qm: {}\n"
        "    alloc: {}\n"
        "    verbs: {}\n"
    )
    (tmp_path / "lab").mkdir(parents=True)
    (tmp_path / "lab" / "topology.yaml").write_text(topo)
    members = stack_members("my-stack")
    # phantom_group absent from groups: — only real_group's hosts appear
    assert members == ["h1"]


def test_stack_members_dedupes_host_in_multiple_groups(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A host appearing in more than one of a stack's groups is listed only once."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    topo = (
        "nodes:\n"
        "  h1: {}\n"
        "  h2: {}\n"
        "groups:\n"
        "  grp_a: [h1, h2]\n"
        "  grp_b: [h1]\n"
        "stacks:\n"
        "  my-stack:\n"
        "    mechanism: rdqm\n"
        "    os_family: rhel\n"
        "    short: TEST\n"
        "    groups: [grp_a, grp_b]\n"
        "    provision: null\n"
        "    secrets: []\n"
        "    qm: {}\n"
        "    alloc: {}\n"
        "    verbs: {}\n"
    )
    (tmp_path / "lab").mkdir(parents=True)
    (tmp_path / "lab" / "topology.yaml").write_text(topo)
    members = stack_members("my-stack")
    assert members == ["h1", "h2"]  # h1 appears in both grp_a and grp_b — listed once


# --------------------------------------------------------------------------- #
# dr_groups marker + effective-member helpers (#188)
# --------------------------------------------------------------------------- #
def test_stack_dr_hosts_empty_when_stack_declares_no_dr_groups(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The seeded stacks carry no dr_groups, so a stack that declares none has no DR
    hosts — the marker's absence is what makes `--no-dr` inapplicable (#188)."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed(tmp_path)
    assert stack_dr_hosts("rdqm-rhel") == []


def test_stack_dr_hosts_unknown_stack_is_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed(tmp_path)
    assert stack_dr_hosts("no-such-stack") == []


def test_stack_dr_hosts_flattens_and_dedupes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """dr_groups flatten in declared order and a host in two DR groups lists once —
    the same pure-membership read as stack_members."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    topo = (
        "nodes:\n"
        "  a1: {}\n"
        "  b1: {}\n"
        "  b2: {}\n"
        "groups:\n"
        "  grp_a:  [a1]\n"
        "  grp_b1: [b1, b2]\n"
        "  grp_b2: [b2]\n"
        "stacks:\n"
        "  my-stack:\n"
        "    mechanism: native-ha\n"
        "    os_family: ubuntu\n"
        "    short: TEST\n"
        "    groups: [grp_a, grp_b1, grp_b2]\n"
        "    dr_groups: [grp_b1, grp_b2]\n"
        "    provision: null\n"
        "    secrets: []\n"
        "    qm: {}\n"
        "    alloc: {}\n"
        "    verbs: {}\n"
        "svc: { short: SVC, conn: 10.60.0.50, exporter_port: 9158 }\n"
    )
    (tmp_path / "lab").mkdir(parents=True)
    (tmp_path / "lab" / "topology.yaml").write_text(topo)
    # b2 is in both grp_b1 and grp_b2 — listed once, in first-seen order.
    assert stack_dr_hosts("my-stack") == ["b1", "b2"]
    # and the effective members subtract exactly those DR hosts.
    assert stack_members_effective("my-stack", no_dr=True) == ["a1"]
    assert stack_members_effective("my-stack", no_dr=False) == ["a1", "b1", "b2"]


def test_stack_members_effective_full_when_not_no_dr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed(tmp_path)
    assert stack_members_effective("rdqm-rhel", no_dr=False) == stack_members("rdqm-rhel")


def test_stack_members_effective_unknown_stack_is_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed(tmp_path)
    assert stack_members_effective("no-such-stack", no_dr=True) is None


def test_cluster_group_populated_for_real_stacks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """cluster_group is set to the cluster node group."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed(tmp_path)
    stacks = lab_stacks()
    assert stacks["rdqm-rhel"].cluster_group == "rdqm_a"
    assert stacks["nativeha-rhel-crr"].cluster_group == "nha_rhel_crr_a"


def test_nativeha_ubuntu_is_reserved(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """nativeha-ubuntu is reserved: groups=[], provision=None, cluster_group=None."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed(tmp_path)
    stacks = lab_stacks()
    nhu = stacks["nativeha-ubuntu"]
    assert nhu.groups == []
    assert nhu.provision is None
    # Reserved stack has no cluster_group — omitting the key from topology yields None.
    assert nhu.cluster_group is None


def test_crr_stack_names(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The CRR Native HA stack is keyed nativeha-rhel-crr with short NHARC (#227 Task 2):
    the QM derives as NHARCAPP and the groups are the renamed nha_rhel_crr_a/b."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed(tmp_path)  # TOPO keys the stack 'nativeha-rhel-crr', short 'NHARC'
    stacks = lab_stacks()
    assert "nativeha-rhel-crr" in stacks
    assert stacks["nativeha-rhel-crr"].short == "NHARC"
    assert stacks["nativeha-rhel-crr"].qm.qm_app == "NHARCAPP"
    assert stacks["nativeha-rhel-crr"].groups == ["nha_rhel_crr_a", "nha_rhel_crr_b"]


def test_qm_names_derive_from_short(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Each stack's app QM derives from short (#351); the svc QM is the single shared
    SVCQM for every stack (#446)."""
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed(tmp_path)
    stacks = lab_stacks()
    assert stacks["rdqm-rhel"].qm.qm_app == "RDQMAPP"
    assert stacks["nativeha-rhel-crr"].qm.qm_app == "NHARCAPP"
    assert stacks["nativeha-ubuntu"].qm.qm_app == "NHAUAPP"
    # svc is shared across all stacks
    assert {s.qm.qm_svc for s in stacks.values()} == {"SVCQM"}
    # each stack still owns a distinct request queue on that shared SVCQM
    assert stacks["rdqm-rhel"].qm.req_queue == "RDQM.SVC.REQUEST"
    assert stacks["nativeha-rhel-crr"].qm.req_queue == "NHARC.SVC.REQUEST"


def test_dashboard_folder_derives_from_mechanism_and_os(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Each stack folders under a "<Mechanism> (<OS>)" label derived from mechanism+os,
    # so a new stack needs no separate folder literal (#59).
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed(tmp_path)
    stacks = lab_stacks()
    assert stacks["rdqm-rhel"].dashboard_folder == "RDQM (RHEL)"
    assert stacks["nativeha-rhel-crr"].dashboard_folder == "Native HA (RHEL)"
    assert stacks["nativeha-ubuntu"].dashboard_folder == "Native HA (Ubuntu)"


def test_dashboard_folder_for_fails_loud_on_unlabelled_mechanism_or_os() -> None:
    # A mechanism or OS with no folder label is a loud error, never a silent mis-folder.
    with pytest.raises(ValueError, match="mechanism"):
        dashboard_folder_for("no-such-mechanism", "ubuntu")
    with pytest.raises(ValueError, match="os"):
        dashboard_folder_for("native-ha", "no-such-os")


# --------------------------------------------------------------------------- #
# RHEL-stack host-arch capability (#847): the RHEL arms require an x86_64 host;
# on aarch64 only the Ubuntu stacks run (no cross-arch emulation — #103 D11).
# --------------------------------------------------------------------------- #
def test_rhel_stack_on_aarch64_is_unsupported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed(tmp_path)
    stacks = lab_stacks()
    for name in ("rdqm-rhel", "nativeha-rhel-crr"):
        reason = rhel_stack_unsupported_reason(stacks[name], ARM)
        assert reason is not None
        assert name in reason  # names the offending stack
        # actionable: names the arch required and the arch present
        assert "x86_64" in reason and "aarch64" in reason


def test_rhel_stack_on_x86_is_supported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed(tmp_path)
    stacks = lab_stacks()
    assert rhel_stack_unsupported_reason(stacks["rdqm-rhel"], X86) is None
    assert rhel_stack_unsupported_reason(stacks["nativeha-rhel-crr"], X86) is None


def test_ubuntu_stack_is_supported_on_either_arch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MQLAB_REPO_ROOT", str(tmp_path))
    _seed(tmp_path)
    stacks = lab_stacks()
    assert rhel_stack_unsupported_reason(stacks["nativeha-ubuntu"], ARM) is None
    assert rhel_stack_unsupported_reason(stacks["nativeha-ubuntu"], X86) is None
