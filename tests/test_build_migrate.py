"""`mqlab build migrate` — per-host box-cache rename to the arch-suffixed scheme
(#103 D5, T4).

The pre-#103 cache keyed boxes purely by name (`<box>.box`); the arch-native
scheme keys them `<box>-<arch>.box`. Because the cache is per-host single-arch and
every legacy fat box was x86_64-pinned, the migration maps each legacy name to its
`-x86_64` form (the `.box` and its `.manifest-hash`), idempotently. These tests
seed a tmp boxes/ dir directly — no real cache is touched.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from mqlab import box

if TYPE_CHECKING:
    import pytest

_LEGACY_BOX = "mq-client-ubuntu26.box"
_LEGACY_HASH = "mq-client-ubuntu26.manifest-hash"
_NEW_BOX = "mq-client-ubuntu26-x86_64.box"
_NEW_HASH = "mq-client-ubuntu26-x86_64.manifest-hash"


def test_migrate_renames_legacy_box_and_hash(tmp_path: Path) -> None:
    (tmp_path / _LEGACY_BOX).write_text("b")
    (tmp_path / _LEGACY_HASH).write_text("h")
    renamed = box.migrate_box_cache(tmp_path)
    assert not (tmp_path / _LEGACY_BOX).exists()
    assert not (tmp_path / _LEGACY_HASH).exists()
    assert (tmp_path / _NEW_BOX).read_text() == "b"
    assert (tmp_path / _NEW_HASH).read_text() == "h"
    pairs = {(Path(s).name, Path(d).name) for s, d in renamed}
    assert (_LEGACY_BOX, _NEW_BOX) in pairs
    assert (_LEGACY_HASH, _NEW_HASH) in pairs


def test_migrate_is_idempotent(tmp_path: Path) -> None:
    (tmp_path / _LEGACY_BOX).write_text("b")
    (tmp_path / _LEGACY_HASH).write_text("h")
    box.migrate_box_cache(tmp_path)
    assert box.migrate_box_cache(tmp_path) == []  # second run: nothing left to move


def test_migrate_dry_run_plans_without_renaming(tmp_path: Path) -> None:
    (tmp_path / _LEGACY_BOX).write_text("b")
    planned = box.migrate_box_cache(tmp_path, dry_run=True)
    assert (tmp_path / _LEGACY_BOX).exists()  # left in place
    assert not (tmp_path / _NEW_BOX).exists()
    assert any(Path(s).name == _LEGACY_BOX for s, _ in planned)


def test_migrate_skips_when_target_already_present(tmp_path: Path) -> None:
    # Mixed old/new cache: the arch-suffixed target already exists. Leave the legacy
    # file untouched (no clobber, no error) — a hand-resolvable state, not a rename.
    (tmp_path / _LEGACY_BOX).write_text("legacy")
    (tmp_path / _NEW_BOX).write_text("new")
    renamed = box.migrate_box_cache(tmp_path)
    assert (tmp_path / _LEGACY_BOX).read_text() == "legacy"
    assert (tmp_path / _NEW_BOX).read_text() == "new"
    assert all(Path(s).name != _LEGACY_BOX for s, _ in renamed)


def test_migrate_ignores_base_box_and_empty_dir(tmp_path: Path) -> None:
    # Only the current base box artifact (no manifest-hash, nothing legacy) is present:
    # migrate leaves it alone and reports nothing. Covers the base-box skip and the
    # no-legacy-file branches.
    (tmp_path / "rhel-9-x86_64.box").write_text("x")
    assert box.migrate_box_cache(tmp_path) == []
    assert (tmp_path / "rhel-9-x86_64.box").exists()


def test_migrate_renames_the_retired_rhel_base_box_cache(tmp_path: Path) -> None:
    # The <role>-<os><major> rename (#1274) retired the base box's old name. Its cache is a
    # good image (no manifest hash), so migrate RENAMES it to the new base-box artifact
    # instead of leaving it orphaned and forcing a rebuild from the DVD.
    (tmp_path / "rhel-9.6-x86_64-libvirt.box").write_text("base")
    renamed = box.migrate_box_cache(tmp_path)
    assert renamed == [
        (str(tmp_path / "rhel-9.6-x86_64-libvirt.box"), str(tmp_path / "rhel-9-x86_64.box"))
    ]
    assert (tmp_path / "rhel-9-x86_64.box").read_text() == "base"
    assert not (tmp_path / "rhel-9.6-x86_64-libvirt.box").exists()
    assert box.migrate_box_cache(tmp_path) == []  # idempotent


def test_migrate_never_clobbers_a_new_base_box_cache(tmp_path: Path) -> None:
    (tmp_path / "rhel-9.6-x86_64-libvirt.box").write_text("old")
    (tmp_path / "rhel-9-x86_64.box").write_text("new")
    assert box.migrate_box_cache(tmp_path) == []
    assert (tmp_path / "rhel-9-x86_64.box").read_text() == "new"


def test_migrate_defaults_to_the_boxes_cache_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # With no dir argument it targets the durable box cache dir (build/state/boxes).
    monkeypatch.setattr(box, "_boxes_cache_dir", lambda: tmp_path)
    (tmp_path / _LEGACY_BOX).write_text("b")
    renamed = box.migrate_box_cache()
    assert (tmp_path / _NEW_BOX).exists()
    assert any(Path(d).name == _NEW_BOX for _, d in renamed)
