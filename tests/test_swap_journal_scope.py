"""A restore acts only on the library it is run on, and records its outcome once.

A swap journal holds absolute paths. A library that was copied or moved still
carries journals naming the files of the library they were written in, and a
journal can be edited by hand or point through a symlink. Restoring from such a
journal must refuse before anything changes, in either library. The Extended
Mixes playlist reads the same journals, so it must list only swaps that are
still in effect, inside the library being exported.
"""

from __future__ import annotations

import hashlib
import json
import shutil

import pytest
from test_swap_engine import OLD_AUDIO, library, m4a, snapshot, swap

from rekordboxaz.rekordbox_xml import collect_extended_paths
from rekordboxaz.swap_engine import list_swaps, restore_swap


def every_file(root):
    """Every file under `root` by SHA-256, the quarantine and its journals included."""
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def journal_of(result):
    return result.quarantine_dir / "restore.json"


def edit_journal(result, **changes):
    path = journal_of(result)
    record = json.loads(path.read_text(encoding="utf-8"))
    record.update(changes)
    path.write_text(json.dumps(record, indent=2), encoding="utf-8")


# ── a copied library ────────────────────────────────────────────────────────


def test_restore_in_a_copied_library_refuses_and_changes_neither_library(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    result = swap(root, base, old, staged)
    copy = tmp_path / "library-copy"
    shutil.copytree(root, copy, symlinks=True)
    original_before, copy_before = every_file(root), every_file(copy)

    restored = restore_swap(copy, result.swap_id)

    assert not restored.ok
    assert "outside" in restored.reason and str(copy) in restored.reason
    assert every_file(root) == original_before  # the library the journal was written in
    assert every_file(copy) == copy_before  # including the copy's own journal
    assert restore_swap(root, result.swap_id).ok  # the original still restores from its own journal
    assert old.read_bytes() == m4a(OLD_AUDIO)


def test_extended_mixes_in_a_copied_library_do_not_name_the_original_files(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    assert swap(root, base, old, staged).ok
    copy = tmp_path / "library-copy"
    shutil.copytree(root, copy, symlinks=True)

    assert collect_extended_paths(root) == [old]
    assert collect_extended_paths(copy) == []


# ── a journal that names paths it must not touch ────────────────────────────


def _through_a_symlink(tmp_path, root, base, old, result):
    outside = tmp_path / "outside"
    outside.mkdir()
    escape = base / "organized" / "Escape"
    escape.symlink_to(outside, target_is_directory=True)
    edit_journal(result, old_path=str(escape / old.name))


def _quarantine_elsewhere_in_the_library(tmp_path, root, base, old, result):
    """Point the restore source at another playlist's file with the same bytes."""
    other = root / "Other" / "organized" / "House" / "x" / old.name
    other.parent.mkdir(parents=True)
    shutil.copyfile(result.quarantine_dir / old.name, other)
    edit_journal(result, quarantined_file=str(other))


def _relative_path(tmp_path, root, base, old, result):
    edit_journal(result, old_path=old.name)


def _missing_old_path(tmp_path, root, base, old, result):
    path = journal_of(result)
    record = json.loads(path.read_text(encoding="utf-8"))
    del record["old_path"]
    path.write_text(json.dumps(record), encoding="utf-8")


def _malformed_sidecars(tmp_path, root, base, old, result):
    edit_journal(result, quarantined_sidecars="not a list")


@pytest.mark.parametrize(
    "tamper",
    [_through_a_symlink, _quarantine_elsewhere_in_the_library, _relative_path, _missing_old_path, _malformed_sidecars],
    ids=lambda fn: fn.__name__.strip("_"),
)
def test_restore_refuses_a_journal_naming_paths_outside_its_scope(tmp_path, monkeypatch, tamper):
    monkeypatch.chdir(tmp_path)  # a relative path resolves here, so any stray write is seen below
    root, base, old, _manifest, staged = library(tmp_path)
    result = swap(root, base, old, staged)
    tamper(tmp_path, root, base, old, result)
    before = every_file(tmp_path)

    restored = restore_swap(root, result.swap_id)

    assert not restored.ok and restored.reason.startswith("refused")
    assert every_file(tmp_path) == before  # nothing moved, inside the library or out


@pytest.mark.parametrize("status", [None, ["complete"], "unknown"])
def test_invalid_status_refuses_restore_before_moving_files(tmp_path, status):
    root, base, old, _manifest, staged = library(tmp_path)
    result = swap(root, base, old, staged)
    edit_journal(result, status=status)
    before = every_file(root)

    restored = restore_swap(root, result.swap_id)

    assert not restored.ok and "status" in restored.reason
    assert every_file(root) == before


# ── restoring twice ─────────────────────────────────────────────────────────


def test_a_second_restore_keeps_the_journal_the_first_one_wrote(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    result = swap(root, base, old, staged)
    assert restore_swap(root, result.swap_id).ok
    first = journal_of(result).read_bytes()
    assert json.loads(first)["status"] == "restored"
    after_first = snapshot(root)

    again = restore_swap(root, result.swap_id)

    assert again.ok, again.reason
    assert "already restored" in again.reason
    assert journal_of(result).read_bytes() == first  # status and restored_at untouched
    assert snapshot(root) == after_first


def test_a_restored_swap_leaves_the_extended_mixes(tmp_path):
    """After a same-path restore the file at new_path is the original again."""
    root, base, old, _manifest, staged = library(tmp_path)
    result = swap(root, base, old, staged)
    assert collect_extended_paths(root) == [old]

    assert restore_swap(root, result.swap_id).ok

    assert old.read_bytes() == m4a(OLD_AUDIO)
    assert collect_extended_paths(root) == []
    assert [r["status"] for r in list_swaps(root)] == ["restored"]
