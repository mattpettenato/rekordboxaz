"""`restore_swap`: undoing a completed swap, and recovering from a killed one.

What is asserted here is the claim the README makes — reversible file
replacement: the original bytes come back at the original path, the manifest and
the export come back to their prior content, a swap whose journal says it never
completed can be undone later, and anything that changed underneath is a refusal
rather than a guess.
"""

from __future__ import annotations

import hashlib
import json

import pytest
from test_swap_engine import NEW_AUDIO, OLD_AUDIO, library, m4a, snapshot, stub_rebuild, swap

from rekordboxaz import cli, swap_engine
from rekordboxaz.swap_engine import SWAP_STEPS, list_swaps, restore_swap

PRIOR_XML = b"<DJ_PLAYLISTS><COLLECTION><TRACK Location='file://localhost/prior.m4a'/></COLLECTION></DJ_PLAYLISTS>"


class Killed(BaseException):
    """Stands in for a SIGKILL."""


def simulate_kill(monkeypatch, step):
    """Leave the library as a hard kill at `step` would leave it.

    A killed process runs no rollback, so both the checkpoint and the rollback
    raise: the journal stays `pending` and the files stay mid-swap. That is
    exactly the state SIGKILL leaves, because every file the swap writes is
    written to a temp file, fsynced and renamed, so none can be half-written.
    """

    def kill(current: str) -> None:
        if current == step:
            raise Killed(step)

    monkeypatch.setattr(swap_engine, "_checkpoint", kill)
    monkeypatch.setattr(swap_engine, "_undo", lambda record, **kw: (_ for _ in ()).throw(Killed("no rollback")))


def only_swap_id(root):
    swaps = list_swaps(root)
    assert len(swaps) == 1, swaps
    return swaps[0]["swap_id"]


def with_prior_xml(root):
    (root / "master.xml").write_bytes(PRIOR_XML)


# ── restoring a completed swap ──────────────────────────────────────────────


def test_restore_round_trip_is_byte_identical(tmp_path):
    root, base, old, manifest, staged = library(tmp_path)
    with_prior_xml(root)
    before = snapshot(root)
    before_sha = hashlib.sha256(old.read_bytes()).hexdigest()

    result = swap(root, base, old, staged)
    assert result.ok, result.reason
    assert hashlib.sha256(old.read_bytes()).hexdigest() != before_sha  # the swap really happened

    restored = restore_swap(root, result.swap_id)

    assert restored.ok, restored.reason
    assert "restored" in restored.reason
    assert hashlib.sha256(old.read_bytes()).hexdigest() == before_sha
    assert snapshot(root) == before  # manifest and master.xml back to their prior content


def test_restore_of_a_differing_path_swap_puts_the_entry_back(tmp_path):
    name = "orbit7x - Lightgrid (Extended Mix).m4a"
    root, base, old, manifest, staged = library(tmp_path, filename=name)
    with_prior_xml(root)
    before = snapshot(root)

    result = swap(root, base, old, staged, filename=name)
    assert result.ok, result.reason

    assert restore_swap(root, result.swap_id).ok
    assert not old.with_name(name).exists()  # the replacement left organized/
    assert (result.quarantine_dir / "replaced_by" / name).read_bytes() == m4a(NEW_AUDIO)  # kept, not deleted
    assert snapshot(root) == before


def test_restore_keeps_the_replacement_instead_of_deleting_it(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    result = swap(root, base, old, staged)

    assert restore_swap(root, result.swap_id).ok
    kept = result.quarantine_dir / "replaced_by" / old.name
    assert kept.read_bytes() == m4a(NEW_AUDIO)


def test_restore_restores_the_analysis_sidecars(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    sidecar = old.with_name(f"{old.name}.analysis.v2.json")
    sidecar.write_text('{"beatgrid": 1}', encoding="utf-8")
    before = snapshot(root)

    result = swap(root, base, old, staged)
    assert not sidecar.exists()

    assert restore_swap(root, result.swap_id).ok
    assert sidecar.read_text(encoding="utf-8") == '{"beatgrid": 1}'
    assert snapshot(root) == before


def test_restore_shelves_a_sidecar_rekordbox_wrote_after_the_swap(tmp_path):
    """Re-analyzing after a swap leaves a sidecar for the NEW audio; it is not lost."""
    root, base, old, _manifest, staged = library(tmp_path)
    sidecar = old.with_name(f"{old.name}.analysis.v2.json")
    sidecar.write_text('{"beatgrid": "old"}', encoding="utf-8")
    result = swap(root, base, old, staged)
    sidecar.write_text('{"beatgrid": "re-analyzed after the swap"}', encoding="utf-8")

    assert restore_swap(root, result.swap_id).ok
    assert sidecar.read_text(encoding="utf-8") == '{"beatgrid": "old"}'
    shelved = result.quarantine_dir / "replaced_by" / sidecar.name
    assert shelved.read_text(encoding="utf-8") == '{"beatgrid": "re-analyzed after the swap"}'


def test_restore_dry_run_changes_nothing(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    result = swap(root, base, old, staged)
    after_swap = snapshot(root)

    planned = restore_swap(root, result.swap_id, dry_run=True)

    assert planned.ok and "would restore" in planned.reason
    assert planned.notes  # it says what it would do
    assert snapshot(root) == after_swap
    record = json.loads((result.quarantine_dir / "restore.json").read_text(encoding="utf-8"))
    assert record["status"] == "complete"  # not marked restored


def test_restore_is_safe_to_re_run(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    with_prior_xml(root)
    before = snapshot(root)
    result = swap(root, base, old, staged)

    assert restore_swap(root, result.swap_id).ok
    second = restore_swap(root, result.swap_id)

    assert second.ok, second.reason
    assert any("already in place" in note for note in second.notes)
    assert snapshot(root) == before


def test_restore_refuses_when_the_library_file_changed(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    result = swap(root, base, old, staged)
    old.write_bytes(m4a(b"SOMETHING-ELSE-ENTIRELY"))  # user re-tagged or replaced it
    after = snapshot(root)

    restored = restore_swap(root, result.swap_id)

    assert not restored.ok
    assert "did not put there" in restored.reason
    assert str(result.quarantine_dir / old.name) in restored.reason  # says where the original is
    assert snapshot(root) == after  # refused, changed nothing
    assert (result.quarantine_dir / old.name).read_bytes() == m4a(OLD_AUDIO)


def test_restore_refuses_when_the_quarantined_original_changed(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    result = swap(root, base, old, staged)
    (result.quarantine_dir / old.name).write_bytes(m4a(b"NOT-THE-ORIGINAL"))
    after = snapshot(root)

    restored = restore_swap(root, result.swap_id)

    assert not restored.ok and "SHA-256 differs" in restored.reason
    assert snapshot(root) == after


def test_restore_reports_a_missing_quarantined_original(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    result = swap(root, base, old, staged)
    (result.quarantine_dir / old.name).unlink()

    restored = restore_swap(root, result.swap_id)

    assert not restored.ok
    assert "INCOMPLETE" in restored.reason and "cannot be restored" in restored.reason


def test_restore_leaves_an_export_changed_since_the_swap_alone(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    with_prior_xml(root)
    result = swap(root, base, old, staged)
    (root / "master.xml").write_bytes(b"<DJ_PLAYLISTS><TRACK Location='x'/></DJ_PLAYLISTS>")  # a later swap

    restored = restore_swap(root, result.swap_id)

    assert restored.ok, restored.reason
    assert (root / "master.xml").read_bytes() == b"<DJ_PLAYLISTS><TRACK Location='x'/></DJ_PLAYLISTS>"
    assert any("changed since the swap" in note for note in restored.notes)
    assert old.read_bytes() == m4a(OLD_AUDIO)  # the audio was still restored


def test_restore_reports_a_manifest_that_is_gone(tmp_path):
    name = "orbit7x - Lightgrid (Extended Mix).m4a"
    root, base, old, manifest, staged = library(tmp_path, filename=name)
    result = swap(root, base, old, staged, filename=name)
    manifest.unlink()

    restored = restore_swap(root, result.swap_id)

    assert not restored.ok and "its track list was not restored" in restored.reason
    assert old.read_bytes() == m4a(OLD_AUDIO)  # the file itself still came back
    assert not manifest.exists()  # and no manifest was invented


def test_restore_refuses_an_unknown_id(tmp_path):
    root, _base, _old, _manifest, _staged = library(tmp_path)
    result = restore_swap(root, "2026-06-25-031500-deadbeef")
    assert not result.ok and "no swap with id" in result.reason


def test_restore_refuses_while_another_swap_holds_the_lock(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    result = swap(root, base, old, staged)
    after = snapshot(root)

    with swap_engine.library_lock(root):
        restored = restore_swap(root, result.swap_id)

    assert not restored.ok and "another swap is running" in restored.reason
    assert snapshot(root) == after


def test_an_unreadable_record_is_listed_and_refused(tmp_path):
    root, base, old, _manifest, staged = library(tmp_path)
    result = swap(root, base, old, staged)
    (result.quarantine_dir / "restore.json").write_text("{not json", encoding="utf-8")

    listed = list_swaps(root)
    assert [record["status"] for record in listed] == ["unreadable"]
    assert not restore_swap(root, listed[0]["swap_id"]).ok


# ── recovering from a killed swap ───────────────────────────────────────────


@pytest.mark.parametrize("step", SWAP_STEPS)
@pytest.mark.parametrize("same_filename", [True, False], ids=["same-filename", "new-filename"])
def test_restore_undoes_a_swap_that_was_killed_at_any_step(tmp_path, monkeypatch, step, same_filename):
    name = "orbit7x - Lightgrid.m4a" if same_filename else "orbit7x - Lightgrid (Extended Mix).m4a"
    root, base, old, manifest, staged = library(tmp_path, filename=name)
    with_prior_xml(root)
    before = snapshot(root)

    simulate_kill(monkeypatch, step)
    with pytest.raises(Killed):
        swap(root, base, old, staged, filename=None if same_filename else name)
    monkeypatch.undo()

    record = list_swaps(root)[0]
    assert record["status"] == "pending"  # the journal survived, and says it never finished

    restored = restore_swap(root, record["swap_id"])

    assert restored.ok, restored.reason
    assert "rolled back" in restored.reason and "never completed" in restored.reason
    assert snapshot(root) == before
    assert list_swaps(root)[0]["status"] == "rolled_back"


def test_a_killed_swap_is_listed_as_pending_and_can_be_dry_run_first(tmp_path, monkeypatch):
    root, base, old, _manifest, staged = library(tmp_path)
    simulate_kill(monkeypatch, "write-new")
    with pytest.raises(Killed):
        swap(root, base, old, staged)
    monkeypatch.undo()

    mid = snapshot(root)
    assert not old.exists()  # killed between quarantining the original and writing the new file

    swap_id = only_swap_id(root)
    assert restore_swap(root, swap_id, dry_run=True).ok
    assert snapshot(root) == mid  # the dry run really changed nothing
    assert restore_swap(root, swap_id).ok
    assert old.read_bytes() == m4a(OLD_AUDIO)


def test_a_second_swap_can_run_after_a_kill(tmp_path, monkeypatch):
    """The lock must not outlive the process that took it (it is released on the way out)."""
    root, base, old, _manifest, staged = library(tmp_path)
    simulate_kill(monkeypatch, "manifest")
    with pytest.raises(Killed):
        swap(root, base, old, staged)
    monkeypatch.undo()

    assert not (root / swap_engine.LOCK_NAME).exists()
    assert restore_swap(root, only_swap_id(root)).ok
    assert swap(root, base, old, staged, timestamp=("2026-06-26", "101500")).ok


# ── the CLI surface ─────────────────────────────────────────────────────────


def test_cli_restore_lists_then_undoes_a_swap(tmp_path, capsys):
    root, base, old, _manifest, staged = library(tmp_path)
    result = swap(root, base, old, staged)
    after_swap = snapshot(root)

    assert cli.main(["--root", str(root), "extended", "restore", "--list"]) == 0
    out = capsys.readouterr().out
    assert result.swap_id in out and "[complete]" in out

    assert cli.main(["--root", str(root), "extended", "restore", result.swap_id, "--dry-run"]) == 0
    assert "would restore" in capsys.readouterr().out
    assert snapshot(root) == after_swap

    assert cli.main(["--root", str(root), "extended", "restore", result.swap_id]) == 0
    assert "restored" in capsys.readouterr().out
    assert old.read_bytes() == m4a(OLD_AUDIO)


def test_cli_restore_with_no_id_lists_and_says_how(tmp_path, capsys):
    root, base, old, _manifest, staged = library(tmp_path)
    swap(root, base, old, staged)
    assert cli.main(["--root", str(root), "extended", "restore"]) == 0
    assert "extended restore <swap-id>" in capsys.readouterr().out


def test_cli_restore_reports_an_empty_library_and_a_bad_id(tmp_path, capsys):
    root, _base, _old, _manifest, _staged = library(tmp_path)
    assert cli.main(["--root", str(root), "extended", "restore", "--list"]) == 0
    assert "No swaps recorded" in capsys.readouterr().out

    assert cli.main(["--root", str(root), "extended", "restore", "nope"]) == 1
    assert "no swap with id" in capsys.readouterr().out


def test_cli_apply_requires_the_renamed_acknowledgement(tmp_path, capsys):
    root, _base, _old, _manifest, _staged = library(tmp_path)
    assert cli.main(["--root", str(root), "extended", "apply", "--force"]) == 2
    assert "--i-understand-this-replaces-audio" in capsys.readouterr().out


def test_stub_rebuild_matches_what_the_engine_validates(tmp_path):
    """Guard for the stub the other tests lean on: it must look like a real export."""
    root, base, old, _manifest, _staged = library(tmp_path)
    out = root / "x.xml"
    stub_rebuild(root, out)
    assert swap_engine._validate_master_xml(out, old) == []


def test_swap_does_not_quarantine_another_song_as_analysis(tmp_path):
    root, base, old, _, staged = library(tmp_path)
    other = old.with_name(old.name + ".analysis.final.mp3")
    other.write_bytes(b"another recording")
    result = swap(root, base, old, staged)
    assert result.ok
    assert other.read_bytes() == b"another recording"
    assert not list_swaps(root)[0]["quarantined_sidecars"]


def test_swap_refuses_a_redirected_quarantine(tmp_path):
    root, base, old, _, staged = library(tmp_path)
    outside = tmp_path / "external"
    outside.mkdir()
    (base / "_replaced").symlink_to(outside, target_is_directory=True)
    before = snapshot(root)
    assert not swap(root, base, old, staged).ok
    assert snapshot(root) == before
    assert not list(outside.iterdir())


def test_restore_refuses_a_redirected_replacement_folder(tmp_path):
    root, base, old, _, staged = library(tmp_path)
    result = swap(root, base, old, staged)
    outside = tmp_path / "external"
    outside.mkdir()
    (result.quarantine_dir / "replaced_by").symlink_to(outside, target_is_directory=True)
    before = snapshot(root)
    assert not restore_swap(root, result.swap_id).ok
    assert snapshot(root) == before
    assert not list(outside.iterdir())
