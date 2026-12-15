"""The swap: refusals, crash safety, truthful rollback, and the library lock.

The swap is the only destructive action in the tool, so these cover the claims
the module makes: it refuses rather than guess; a failure at ANY step leaves the
library byte-identical; Ctrl-C rolls back and re-raises; a rollback that could
not finish says so instead of reporting success; two swaps cannot run at once.

Most tests use a stub XML rebuilder that emits a real (parseable) collection, so
the rebuild validation is exercised without pyrekordbox; the real
`build_master_xml` is driven in `test_swap_engine_integration.py`. Restore and
crash recovery live in `test_swap_restore.py`.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from urllib.parse import quote

import pytest

from rekordboxaz import swap_engine
from rekordboxaz.library import iter_organized_audio_files, rekordbox_location
from rekordboxaz.swap_engine import SWAP_STEPS, execute_swap, library_lock

OLD_AUDIO = b"OLD-RADIO-EDIT"
NEW_AUDIO = b"NEW-EXTENDED-MIX-LONGER"


def m4a(payload: bytes) -> bytes:
    """Bytes an MP4 container sniffer accepts: a real `ftyp` box, synthetic payload."""
    return b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00" + payload


def mp3(payload: bytes) -> bytes:
    return b"ID3\x03\x00\x00\x00\x00\x00\x00" + payload


def stub_rebuild(root, output):
    """Stand-in for build_master_xml: a parseable collection of every organized file."""
    tracks = "".join(
        f'<TRACK Location="file://localhost/{quote(rekordbox_location(p))}"/>'
        for p in sorted(iter_organized_audio_files(root))
    )
    output.write_text(f"<DJ_PLAYLISTS><COLLECTION>{tracks}</COLLECTION></DJ_PLAYLISTS>", encoding="utf-8")


def library(tmp_path, *, filename: str = "orbit7x - Lightgrid.m4a", manifest: bool = True):
    """A library root holding one playlist with one organized track, plus a staged file."""
    root = tmp_path / "library"
    base = root / "MyPlaylist"
    old = base / "organized" / "Tech House" / "orbit7x" / "orbit7x - Lightgrid.m4a"
    old.parent.mkdir(parents=True)
    old.write_bytes(m4a(OLD_AUDIO))
    manifest_path = base / "playlist.json"
    if manifest:
        manifest_path.write_text(json.dumps({"name": "MyPlaylist", "tracks": [str(old)]}, indent=2), encoding="utf-8")
    staged = tmp_path / "staged" / filename
    staged.parent.mkdir(parents=True)
    staged.write_bytes(m4a(NEW_AUDIO))
    return root, base, old, manifest_path, staged


def swap(root, base, old, staged, *, filename: str | None = None, **kw):
    kw.setdefault("rebuild", stub_rebuild)
    kw.setdefault("library_root", root)
    kw.setdefault("timestamp", ("2026-06-25", "031500"))
    return execute_swap(
        base_dir=base,
        old_path=old,
        staged_file=staged,
        new_filename=filename or old.name,
        genre="Tech House",
        artist="orbit7x",
        reason="radio-edit -> extended",
        candidate_url="local:lightgrid.m4a",
        **kw,
    )


def snapshot(root):
    """Every file a library scan or export would read, by SHA-256.

    The quarantine is excluded on purpose: it is the audit trail a swap leaves
    behind, so it is expected to differ after a rolled-back swap.
    """
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file() and swap_engine.QUARANTINE_DIRNAME not in path.parts
    }


# ── the happy path ──────────────────────────────────────────────────────────


def test_same_filename_swap_replaces_the_audio_in_place(tmp_path):
    """The path production always takes: the filename (and so the Location) is kept."""
    root, base, old, manifest, staged = library(tmp_path)
    result = swap(root, base, old, staged)

    assert result.ok, result.reason
    assert "swapped" in result.reason and result.swap_id in result.reason
    assert old.read_bytes() == m4a(NEW_AUDIO)  # same path, new bytes
    assert json.loads(manifest.read_text(encoding="utf-8"))["tracks"] == [str(old)]
    assert (root / "master.xml").exists()
    assert not (base / "master.xml").exists()  # the REAL master, not a stray per-playlist one
    quarantined = list((base / "_replaced").rglob("*.m4a"))
    assert [p.read_bytes() for p in quarantined] == [m4a(OLD_AUDIO)]
    assert any("re-analyze" in note for note in result.notes)


def test_differing_filename_swap_moves_the_manifest_entry(tmp_path):
    root, base, old, manifest, staged = library(tmp_path, filename="orbit7x - Lightgrid (Extended Mix).m4a")
    result = swap(root, base, old, staged, filename="orbit7x - Lightgrid (Extended Mix).m4a")

    assert result.ok, result.reason
    new_path = old.with_name("orbit7x - Lightgrid (Extended Mix).m4a")
    assert new_path.read_bytes() == m4a(NEW_AUDIO)
    assert not old.exists()
    assert json.loads(manifest.read_text(encoding="utf-8"))["tracks"] == [str(new_path)]


def test_quarantine_is_outside_organized_and_collision_guarded(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    swap(root, base, old, staged)

    second = old.with_name("orbit7x - Dotfield.m4a")
    second.write_bytes(m4a(b"OLD2"))
    staged2 = staged.with_name("orbit7x - Dotfield.m4a")
    staged2.write_bytes(m4a(b"NEW2"))
    execute_swap(
        base_dir=base,
        old_path=second,
        staged_file=staged2,
        new_filename=second.name,
        genre="Tech House",
        artist="orbit7x",
        reason="x",
        candidate_url="y",
        rebuild=stub_rebuild,
        library_root=root,
        timestamp=("2026-06-25", "031500"),  # same second as the first swap
    )

    quarantined = sorted(p.read_bytes() for p in (base / "_replaced").rglob("*.m4a"))
    assert quarantined == sorted([m4a(OLD_AUDIO), m4a(b"OLD2")])  # neither overwrote the other
    assert "orbit7x - Lightgrid.m4a" in [p.name for p in iter_organized_audio_files(base)]
    assert not [p for p in iter_organized_audio_files(base) if "_replaced" in p.parts]


def test_analysis_sidecars_move_into_quarantine(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    sidecar = old.with_name(f"{old.name}.analysis.v2.json")
    sidecar.write_text('{"beatgrid": "of the OLD audio"}', encoding="utf-8")

    result = swap(root, base, old, staged)

    assert result.ok, result.reason
    assert not sidecar.exists()  # stale: it describes audio that is gone
    assert (result.quarantine_dir / sidecar.name).read_text(encoding="utf-8").startswith('{"beatgrid"')
    record = json.loads((result.quarantine_dir / "restore.json").read_text(encoding="utf-8"))
    assert record["stale_analysis"] is True
    assert [entry["original"] for entry in record["quarantined_sidecars"]] == [str(sidecar)]


def test_dry_run_changes_nothing(tmp_path, capsys):
    root, base, old, _manifest, staged = library(tmp_path)
    before = snapshot(root)

    result = swap(root, base, old, staged, dry_run=True)

    assert result.ok and result.reason == "dry-run"
    assert snapshot(root) == before
    assert not (base / "_replaced").exists()
    assert "[dry-run] would quarantine" in capsys.readouterr().out


def test_journal_records_the_intent_before_anything_destructive(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    result = swap(root, base, old, staged)
    record = json.loads((result.quarantine_dir / "restore.json").read_text(encoding="utf-8"))

    assert record["status"] == "complete"
    assert record["old_sha256"] == hashlib.sha256(m4a(OLD_AUDIO)).hexdigest()
    assert record["new_sha256"] == hashlib.sha256(m4a(NEW_AUDIO)).hexdigest()
    assert record["swap_id"] == result.swap_id
    assert record["master_xml_path"] == str(root / "master.xml")


# ── refusals ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (mp3(b"x"), "holds mp3 data"),
        (b"RIFF\x24\x00\x00\x00WAVEfmt ", "holds wav data"),
        (b"not audio at all", "could not identify the container"),
    ],
)
def test_refuses_a_container_the_filename_contradicts(tmp_path, payload, expected):
    root, base, old, _manifest, staged = library(tmp_path)
    staged.write_bytes(payload)
    before = snapshot(root)

    result = swap(root, base, old, staged)

    assert not result.ok
    assert expected in result.reason and "refused" in result.reason
    assert snapshot(root) == before


def test_refuses_when_the_destination_is_occupied(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    occupied = old.with_name("orbit7x - Lightgrid (Extended Mix).m4a")
    occupied.write_bytes(m4a(b"SOMEONE-ELSES-TRACK"))
    before = snapshot(root)

    result = swap(root, base, old, staged, filename=occupied.name)

    assert not result.ok and "already exists" in result.reason
    assert occupied.read_bytes() == m4a(b"SOMEONE-ELSES-TRACK")  # not overwritten
    assert snapshot(root) == before


def test_a_playlist_without_a_manifest_does_not_get_one(tmp_path):
    root, base, old, manifest, staged = library(tmp_path, manifest=False)

    result = swap(root, base, old, staged)

    assert result.ok, result.reason
    assert not manifest.exists()  # a one-track manifest would misreport the playlist
    assert any("none was created" in note for note in result.notes)


def test_a_manifest_that_never_listed_the_track_is_left_alone(tmp_path):
    root, base, old, manifest, staged = library(tmp_path)
    other = str(old.with_name("orbit7x - Dotfield.m4a"))
    manifest.write_text(json.dumps({"name": "MyPlaylist", "tracks": [other]}, indent=2), encoding="utf-8")
    before = manifest.read_text(encoding="utf-8")

    result = swap(root, base, old, staged)

    assert result.ok, result.reason
    assert manifest.read_text(encoding="utf-8") == before  # no entry invented
    assert any("does not list" in note for note in result.notes)


def test_refuses_a_missing_staged_file_or_missing_original(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    staged.unlink()
    assert "staged file missing" in swap(root, base, old, staged).reason

    staged.write_bytes(m4a(NEW_AUDIO))
    old.unlink()
    assert "nothing to replace" in swap(root, base, old, staged).reason


def test_an_unreadable_manifest_aborts_before_anything_moves(tmp_path):
    root, base, old, manifest, staged = library(tmp_path)
    (root / "master.xml").write_bytes(b"<EXISTING_EXPORT/>")
    manifest.write_text('{"tracks": [', encoding="utf-8")  # truncated JSON
    before = snapshot(root)

    result = swap(root, base, old, staged)

    assert not result.ok and "unreadable manifest" in result.reason
    assert snapshot(root) == before  # including the untouched existing export


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions that bind this user")
@pytest.mark.parametrize(
    ("locked", "mode"),
    [("staged", 0o000), ("original", 0o000), ("library root", 0o555), ("playlist directory", 0o555)],
)
def test_a_permission_error_before_the_journal_is_a_refusal(tmp_path, locked, mode):
    """`execute_swap` returns a refusal for an ordinary error; it does not raise one."""
    root, base, old, _manifest, staged = library(tmp_path)
    before = snapshot(root)
    target = {"staged": staged, "original": old, "library root": root, "playlist directory": base}[locked]
    saved = target.stat().st_mode
    target.chmod(mode)
    try:
        result = swap(root, base, old, staged)
    finally:
        target.chmod(saved)

    assert not result.ok and result.reason.startswith("refused"), result.reason
    assert "Permission denied" in result.reason
    assert snapshot(root) == before
    assert swap_engine.list_swaps(root) == []  # no journal: nothing was started


def test_without_a_library_root_the_export_is_left_stale(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    result = swap(root, base, old, staged, library_root=None)

    assert result.ok, result.reason
    assert not (base / "master.xml").exists() and not (root / "master.xml").exists()
    assert any("master.xml not rebuilt" in note for note in result.notes)


# ── crash safety ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("step", SWAP_STEPS)
@pytest.mark.parametrize("same_filename", [True, False], ids=["same-filename", "new-filename"])
def test_a_failure_at_any_step_leaves_the_library_byte_identical(tmp_path, monkeypatch, step, same_filename):
    filename = None if same_filename else "orbit7x - Lightgrid (Extended Mix).m4a"
    root, base, old, manifest, staged = library(tmp_path, filename=filename or "orbit7x - Lightgrid.m4a")
    (root / "master.xml").write_bytes(b"<OLD_XML/>")
    before = snapshot(root)

    monkeypatch.setattr(
        swap_engine, "_checkpoint", lambda s: (_ for _ in ()).throw(RuntimeError(f"boom at {s}")) if s == step else None
    )
    result = swap(root, base, old, staged, filename=filename)

    assert not result.ok
    assert "rolled back" in result.reason and step in result.reason
    assert snapshot(root) == before


def test_keyboard_interrupt_rolls_back_and_re_raises(tmp_path, monkeypatch, capsys):
    root, base, old, manifest, staged = library(tmp_path)
    before = snapshot(root)

    def interrupt(step):
        if step == "manifest":
            raise KeyboardInterrupt

    monkeypatch.setattr(swap_engine, "_checkpoint", interrupt)
    with pytest.raises(KeyboardInterrupt):
        swap(root, base, old, staged)

    assert snapshot(root) == before
    assert "rolled back" in capsys.readouterr().out
    record = next(r for r in swap_engine.list_swaps(root))
    assert record["status"] == "rolled_back"


def test_a_rollback_that_cannot_finish_says_so(tmp_path, monkeypatch):
    """Rollback must not swallow its own failures and report success anyway."""
    root, base, old, _manifest, staged = library(tmp_path)
    real_move = swap_engine._move

    def move(src, dest):
        if dest == old:  # fail exactly the step that puts the original back
            raise OSError("read-only filesystem")
        return real_move(src, dest)

    monkeypatch.setattr(swap_engine, "_move", move)
    monkeypatch.setattr(
        swap_engine, "_checkpoint", lambda s: (_ for _ in ()).throw(RuntimeError("boom")) if s == "manifest" else None
    )
    result = swap(root, base, old, staged)

    assert not result.ok
    assert "ROLLBACK IS INCOMPLETE" in result.reason
    assert "read-only filesystem" in result.reason
    assert str(result.quarantine_dir / old.name) in result.reason  # where the original is
    assert f"restore {result.swap_id}" in result.reason
    record = json.loads((result.quarantine_dir / "restore.json").read_text(encoding="utf-8"))
    assert record["status"] == "rollback_incomplete"
    assert record["rollback_problems"]


def test_a_failed_rebuild_never_leaves_a_half_written_export(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    (root / "master.xml").write_bytes(b"<OLD_XML/>")

    def half_write(_root, output):
        output.write_text("<DJ_PLAYLISTS><COLLECTION><TRACK Loc", encoding="utf-8")  # truncated

    result = swap(root, base, old, staged, rebuild=half_write)

    assert not result.ok and "rolled back" in result.reason
    assert (root / "master.xml").read_bytes() == b"<OLD_XML/>"
    assert not list(root.glob(".master.xml*"))  # no temp file left behind
    assert old.read_bytes() == m4a(OLD_AUDIO)


def test_a_rebuild_that_drops_every_track_is_a_failure(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    result = swap(root, base, old, staged, rebuild=lambda _r, out: out.write_text("<DJ_PLAYLISTS/>", encoding="utf-8"))

    assert not result.ok and "no tracks" in result.reason
    assert old.read_bytes() == m4a(OLD_AUDIO)


def test_a_rebuild_that_omits_the_new_track_is_a_note_not_a_failure(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)

    def without_it(_root, output):
        output.write_text('<DJ_PLAYLISTS><TRACK Location="file://localhost/elsewhere.m4a"/></DJ_PLAYLISTS>', "utf-8")

    result = swap(root, base, old, staged, rebuild=without_it)

    assert result.ok, result.reason
    assert any("does not list" in note for note in result.notes)


# ── the library lock ────────────────────────────────────────────────────────


def test_a_second_swap_refuses_while_one_holds_the_lock(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    with library_lock(root):
        result = swap(root, base, old, staged)

    assert not result.ok and "another swap is running" in result.reason
    assert old.read_bytes() == m4a(OLD_AUDIO)
    assert not (base / "_replaced").exists()  # not even a journal


def test_the_lock_is_released_after_a_swap_and_after_a_failure(tmp_path, monkeypatch):
    root, base, old, _manifest, staged = library(tmp_path)
    assert swap(root, base, old, staged).ok
    assert not (root / swap_engine.LOCK_NAME).exists()

    monkeypatch.setattr(swap_engine, "_checkpoint", lambda s: (_ for _ in ()).throw(RuntimeError("boom")))
    swap(root, base, old, staged)
    assert not (root / swap_engine.LOCK_NAME).exists()


def test_a_lock_left_behind_by_a_killed_process_is_taken_over(tmp_path, monkeypatch):
    root, base, old, _manifest, staged = library(tmp_path)
    lock = root / swap_engine.LOCK_NAME
    lock.write_text('{"pid": 999999}', encoding="utf-8")
    stale = time.time() - swap_engine.STALE_LOCK_SECONDS - 60
    monkeypatch.setattr(swap_engine, "STALE_LOCK_SECONDS", 1)
    os.utime(lock, (stale, stale))

    result = swap(root, base, old, staged)

    assert result.ok, result.reason
    assert not lock.exists()


def test_nested_locks_on_one_root_are_refused(tmp_path):
    root = tmp_path
    with library_lock(root), pytest.raises(swap_engine.SwapLockBusy):
        with library_lock(root):
            pass
