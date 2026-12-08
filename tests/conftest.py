from __future__ import annotations

from pathlib import Path

import pytest

from mqlab import cli, instances, perfrun, relay, topology, versions
from tests.boxfleet import REAL_CATALOG, REAL_COMPONENTS, X86_FACTS, x86_fleet
from tests.fakes import FakeSampleSource

# The catalog-derived fleet as an x86_64 host sees it, built once per session.
_X86_FLEET = x86_fleet()


@pytest.fixture(autouse=True)
def prepare_lab_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Neutralise cli._prepare_lab in every test.

    _prepare_lab does real host I/O (probe) and enforces the native-KVM requirement
    + renders build/lab/topology.resolved.yaml (#276). That must not run in unit tests
    or on a no-KVM CI runner. The fixture records calls so a test can assert whether a
    verb gated (positive) or not (negative).
    """
    calls: list[str] = []
    monkeypatch.setattr(cli, "_prepare_lab", lambda: calls.append("prepare"))
    return calls


@pytest.fixture(autouse=True)
def _clear_mqlab_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the suite hermetic against the developer's shell: an exported MQLAB_ENV
    (#1202) would apply a per-environment profile to every topology load. Tests that
    exercise a profile set it explicitly."""
    monkeypatch.delenv("MQLAB_ENV", raising=False)


@pytest.fixture(autouse=True)
def _unknown_platform(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Make platform auto-detection (#1245) deterministically INCONCLUSIVE in every
    test, so the suite never picks up the host's real platform (the macOS dev VM would
    otherwise detect `macos` and apply its profile to every topology load). DMI points
    at a fake dir naming an unknown product, and systemd-detect-virt is stubbed out.
    Tests that exercise detection set their own DMI dir / stub; the real
    run_detect_virt is tested via the import captured before this stub."""
    dmi = tmp_path_factory.mktemp("dmi-unknown")  # not tmp_path: tests list their own
    (dmi / "product_name").write_text("Unknown Test Platform\n")
    (dmi / "sys_vendor").write_text("Test Vendor\n")
    monkeypatch.setattr(topology, "DMI_ROOT", dmi)
    monkeypatch.setattr(
        topology, "run_detect_virt", lambda: (None, "systemd-detect-virt stubbed in tests")
    )


@pytest.fixture(autouse=True)
def _neutralize_stack_host_arch_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralise cli._gate_stack_host_arch in every test — it calls probe() (real
    host I/O) to abort a RHEL stack on aarch64 before any box bake (#847). Unit
    tests must not read the live host; the gate is tested directly via the import
    captured before this stub (mirrors the _prepare_lab pattern)."""
    monkeypatch.setattr(cli, "_gate_stack_host_arch", lambda stack: None)


@pytest.fixture(autouse=True)
def _neutralize_ensure_local_boxes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralise cli._ensure_local_boxes in every test — it reads the rendered
    resolved topology and shells `vagrant box list` / build-box.sh, which must not
    run in unit tests (#276). The real function is tested directly via the import
    captured before this stub."""
    monkeypatch.setattr(cli, "_ensure_local_boxes", lambda guests: None)


@pytest.fixture(autouse=True)
def _neutralize_reconcile_box_meta(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralise cli._reconcile_box_meta in every test — it reads the rendered
    resolved topology (via _resolved_nodes) to detect a box repoint before the vms
    phase's `vagrant up` (#858), which unit tests do not render. The real function
    and its pure planner are tested directly via the import captured before this
    stub (mirrors the _neutralize_ensure_local_boxes pattern)."""
    monkeypatch.setattr(cli, "_reconcile_box_meta", lambda guests, *, step: None)


@pytest.fixture(autouse=True)
def _isolated_build_root(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Point mqlab.paths.build_root at a throwaway dir in every test (#1569).

    Tests build real Transcripts (transcript_path -> build/state/runs/), and the suite
    runs in a container that mounts only the checkout, where a worktree's state/ symlink
    to the main checkout cannot resolve. Unredirected, that mkdir created a REAL
    build/state in the worktree — a forked state bucket that `mqlab build ensure` then
    refuses to wire. Every bucket helper (state/cache/work/temp_dir) resolves through
    paths.build_root, so redirecting the checkout's own build/ keeps the suite out of it.
    A test that points MQLAB_REPO_ROOT at its own tmp tree keeps that tree's build/; a
    test of the real layout opts out with @pytest.mark.real_build_root."""
    if request.node.get_closest_marker("real_build_root"):
        return
    from mqlab import paths

    real_build_root = paths.build_root
    checkout_build = (Path(__file__).resolve().parents[1] / "build").resolve()
    isolated = tmp_path_factory.mktemp("build-root") / "build"

    def build_root() -> Path:
        actual = real_build_root()
        return isolated if actual.resolve() == checkout_build else actual

    monkeypatch.setattr(paths, "build_root", build_root)


@pytest.fixture(autouse=True)
def _clear_bucket_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the suite hermetic against the bucket env (#1569): an mqlab verb exports
    MQLAB_<BUCKET>_DIR, so a developer shell (or a test that runs the real
    cli._build_ensure) must not leak those into other tests. setenv-then-delenv
    registers the original value, so monkeypatch restores it (or removes a value a
    test set) on teardown."""
    from mqlab.buildenv import BUCKET_ENV

    for var in BUCKET_ENV.values():
        monkeypatch.setenv(var, "")
        monkeypatch.delenv(var)


@pytest.fixture(autouse=True)
def _neutralize_build_ensure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralise cli._build_ensure in every test — it shells git + makes symlinks
    (#286), which must not run in unit tests. The build commands test it via their own
    seams; _prepare_lab's call is covered with this stub in place."""
    monkeypatch.setattr(cli, "_build_ensure", lambda: None)


@pytest.fixture(autouse=True)
def _neutralize_venv_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralise venvsync.ensure_venv_current in every test — the lab-lifecycle
    verbs (bootstrap/teardown/box build) call it up front and it shells `uv sync`
    (#776), which must not run in unit tests. Patching the module attribute covers
    every call site (cli + box reference the same module object). The helper's own
    behaviour is tested directly in tests/test_venvsync.py."""
    monkeypatch.setattr(cli.venvsync, "ensure_venv_current", lambda: None)


@pytest.fixture(autouse=True)
def _host_independent_fleet(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin box.FLEET to the x86_64 fleet in every test. The live FLEET is derived from
    the catalog for the host running the suite, and Catalog.all_boxes skips RHEL on an
    aarch64 host (epic .github#280), so without this the fleet would differ between the
    arm64 dev VM and x86 CI. Tests of the derivation itself call box._build_fleet with
    injected facts."""
    monkeypatch.setattr(cli.box, "FLEET", dict(_X86_FLEET))


@pytest.fixture(autouse=True)
def _neutralize_box_gc(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralise the box base-image GC hook in every test — after a bake or a
    teardown it shells `virsh vol-list`/`vol-delete` against the libvirt pool (#759),
    which must not run in unit tests. Dedicated tests override this stub to cover the
    GC logic (box.gc_orphaned_images) and the hooks firing."""
    monkeypatch.setattr(cli.box, "gc_orphaned_images_best_effort", lambda: None)


@pytest.fixture(autouse=True)
def _empty_vagrant_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Point VAGRANT_HOME at an empty dir in every test, so the box GC's "which base
    volume is current" read (#1248, box._current_box_volumes) never sees the developer's
    real registered boxes. Tests that need registered boxes populate their own dir."""
    monkeypatch.setenv("VAGRANT_HOME", str(tmp_path_factory.mktemp("vagrant-home")))


@pytest.fixture(autouse=True)
def fake_perf_source(monkeypatch: pytest.MonkeyPatch) -> FakeSampleSource:
    """Replace the bootstrap perf sampler's lab source (#1205) in every test — the real
    one shells `virsh` + ssh into guests, which must not run in unit tests. Returns the
    fake so a test can assert which guests were probed."""
    source = FakeSampleSource()
    monkeypatch.setattr(perfrun, "default_source", lambda topo: source)
    return source


@pytest.fixture(autouse=True)
def tmp_state(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Point the per-stack instance records (epic .github#280) at an empty per-test dir,
    so no test reads or writes the developer's real build/state/instances. Returns the
    dir. paths.instances_dir itself is tested directly in tests/test_paths.py."""
    root = tmp_path_factory.mktemp("instances")
    monkeypatch.setattr(instances, "instances_dir", lambda: root)
    return root


@pytest.fixture(autouse=True)
def _stack_not_live(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralise cli._stack_live in every test — it shells `virsh list --all` to decide
    whether a stack has live domains (the instance-record gate, epic .github#280). Every
    stack reads as not live, so the record gate passes; tests of the gate override this,
    and the real probe is tested via the import captured before this stub."""
    monkeypatch.setattr(cli, "_stack_live", lambda stack_name: False)


# What `systemctl list-units … 'vergil-portforward-*.service'` prints on a vergil-user VM
# (port_forwards = ["3000|10.50.0.2:3000"]), captured from a live box (#1450).
VERGIL_USER_RELAY_LISTING = (
    "vergil-portforward-3000.service loaded active running "
    "Vergil port-forward relay (:3000 -> 10.50.0.2:3000)\n"
)


@pytest.fixture(autouse=True)
def _vergil_user_relay_units(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralise relay.list_relay_units in every test — it shells `systemctl` to
    discover the installed port-forward relays (#1450). Tests see the vergil-user
    profile's single :3000 Grafana relay; the real function is tested directly via the
    import captured before this stub."""
    monkeypatch.setattr(relay, "list_relay_units", lambda: VERGIL_USER_RELAY_LISTING)


@pytest.fixture(autouse=True)
def _x86_host_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralise cli._host_facts in every test — it probes the live host (arch, KVM,
    os-release). The version resolver at bootstrap sees an x86_64 host, so RHEL stacks
    resolve the same on the arm64 dev VM and x86 CI; aarch64 tests override this."""
    monkeypatch.setattr(cli, "_host_facts", lambda: X86_FACTS)


@pytest.fixture(autouse=True)
def _committed_versions_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve the version layer against the COMMITTED lab/versions.yaml in every test
    (epic .github#280), even when a test re-roots the repo (MQLAB_REPO_ROOT) to seed its
    own topology: a seeded topology fakes the lab shape, never the OS catalog. A test
    exercising a different catalog passes its path to load_catalog explicitly.

    The catalog's ``roles.<role>.components`` names are checked against the COMMITTED
    components/ for the same reason (epic .github#294): a re-rooted test fakes the lab
    shape, never the component set. A test exercising other components patches
    ``versions.components_dir`` itself."""
    monkeypatch.setattr(versions, "versions_catalog_path", lambda: REAL_CATALOG)
    monkeypatch.setattr(versions, "components_dir", lambda: REAL_COMPONENTS)
