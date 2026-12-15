"""The swap against real audio, the real XML builder and the real gates.

The unit tests stub the XML rebuild and the gate functions; this file runs the
pieces the production path actually uses — ffmpeg-made m4a files,
`rekordbox_xml.build_master_xml`, `audio_quality.quality_gate` and the
fingerprint identity gate — so the "rebuilds the real master.xml" and
"a swap needs a fingerprint" claims are tested end to end. Needs ffmpeg.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree

import pytest

from rekordboxaz import audio_identity, extended, swap_engine
from rekordboxaz.library import rekordbox_location
from rekordboxaz.swap_engine import execute_swap, restore_swap

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def _locations(xml_path: Path) -> list[str]:
    return [unquote(track.get("Location") or "") for track in ElementTree.parse(xml_path).iter("TRACK")]


def _playlist(root: Path, name: str, make_m4a, *, title: str, seconds: int = 2) -> Path:
    track = root / name / "organized" / "Tech House" / "orbit7x" / f"orbit7x - {title}.m4a"
    make_m4a(track, artist="orbit7x", title=title, genre="Tech House", seconds=seconds)
    manifest = root / name / "playlist.json"
    manifest.write_text(json.dumps({"name": name, "tracks": [str(track)]}, indent=2), encoding="utf-8")
    return track


def test_a_swap_rebuilds_the_library_root_master_xml(tmp_path, make_m4a, capsys):
    """Not a stray <playlist>/master.xml: the real one, still covering every playlist."""
    root = tmp_path / "library"
    swapped = _playlist(root, "PlaylistA", make_m4a, title="Lightgrid", seconds=2)
    untouched = _playlist(root, "PlaylistB", make_m4a, title="Dotfield", seconds=2)
    staged = tmp_path / "staged" / "orbit7x - Lightgrid.m4a"
    make_m4a(staged, artist="orbit7x", title="Lightgrid (Extended Mix)", seconds=6)

    result = execute_swap(
        base_dir=root / "PlaylistA",
        old_path=swapped,
        staged_file=staged,
        new_filename=swapped.name,
        genre="Tech House",
        artist="orbit7x",
        reason="radio-edit -> extended",
        candidate_url="local:lightgrid.m4a",
        library_root=root,
    )
    capsys.readouterr()

    assert result.ok, result.reason
    master = root / "master.xml"
    assert master.exists()
    assert not (root / "PlaylistA" / "master.xml").exists()
    locations = _locations(master)
    assert any(loc.endswith(rekordbox_location(swapped)) for loc in locations)
    assert any(loc.endswith(rekordbox_location(untouched)) for loc in locations)  # the other playlist survived
    assert swapped.stat().st_size == staged.stat().st_size  # the longer file is in place

    # No master.xml existed before the swap, so restoring removes the one it created.
    restored = restore_swap(root, result.swap_id)
    assert restored.ok, restored.reason
    assert not master.exists()
    assert swapped.stat().st_size != staged.stat().st_size


def test_a_swap_refuses_mismatched_real_audio(tmp_path, make_m4a, capsys):
    """A real mp3 may not land in a path named .m4a, whatever the gates said."""
    root = tmp_path / "library"
    track = _playlist(root, "PlaylistA", make_m4a, title="Lightgrid")
    staged = tmp_path / "staged" / "candidate.m4a"
    staged.parent.mkdir(parents=True)
    import subprocess

    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
         "-c:a", "libmp3lame", "-f", "mp3", str(staged)],
        check=True,
    )  # fmt: skip
    before = track.read_bytes()

    result = execute_swap(
        base_dir=root / "PlaylistA",
        old_path=track,
        staged_file=staged,
        new_filename=track.name,
        genre="Tech House",
        artist="orbit7x",
        reason="x",
        candidate_url="y",
        library_root=root,
    )
    capsys.readouterr()

    assert not result.ok and "holds mp3 data" in result.reason
    assert track.read_bytes() == before
    assert not (root / "PlaylistA" / "_replaced").exists()


def _approved_row(db, track: Path, staged: Path) -> dict:
    extended.enqueue_suspect(
        db,
        extended.Suspect(str(track), "orbit7x", "Lightgrid (Radio Edit)", "Radio Edit", 2_000, "token", "high"),
    )
    extended.set_status(db, str(track), "approved")
    row = dict(extended.list_queue(db)[0])
    row.update(
        tier="A",
        lineage_ok=1,
        candidate_ms=6_000,
        evidence=json.dumps({"staged_path": str(staged), "url": "local:candidate.m4a"}),
    )
    return row


def test_without_fpcalc_an_approved_row_refuses_until_forced(tmp_path, make_m4a, monkeypatch, capsys):
    root = tmp_path / "library"
    track = _playlist(root, "PlaylistA", make_m4a, title="Lightgrid (Radio Edit)", seconds=2)
    staged = extended.staging_dir_for(root) / "candidate.m4a"
    make_m4a(staged, artist="orbit7x", title="Lightgrid (Extended Mix)", seconds=6)
    before = track.read_bytes()

    # No fpcalc on PATH: there is no fingerprint verdict to be had, which is not the
    # same as a passing one. Quality and the swap itself stay real.
    monkeypatch.setattr(audio_identity.shutil, "which", lambda tool: None if tool == "fpcalc" else "/usr/bin/" + tool)

    db = extended.get_db(root / "library_ops.db")
    try:
        row = _approved_row(db, track, staged)
        refused = extended.apply_row(db, row, library_root=root)
        assert not refused.swapped
        assert "refused" in refused.message and "fpcalc is not installed" in refused.message
        assert track.read_bytes() == before
        assert extended.list_queue(db)[0]["status"] == "approved"  # not marked applied

        forced = extended.apply_row(db, row, force=True, library_root=root)
        capsys.readouterr()
        assert forced.swapped, forced.message
        assert "FORCED past" in forced.message and "identity not-fingerprinted" in forced.message
        assert track.read_bytes() != before
        assert extended.list_queue(db)[0]["status"] == "applied"
    finally:
        db.close()

    # ...and the forced swap is still reversible.
    swap_id = swap_engine.list_swaps(root)[0]["swap_id"]
    assert restore_swap(root, swap_id).ok
    assert track.read_bytes() == before


@pytest.mark.skipif(not shutil.which("fpcalc"), reason="needs fpcalc")
def test_a_borderline_fingerprint_a_human_approved_swaps_and_can_be_undone(tmp_path, make_m4a, monkeypatch, capsys):
    """The review-by-ear path, through the real gate: fpcalc runs on both files.

    Only the threshold decision is forced to "uncertain" — a genuinely borderline
    alignment cannot be generated deterministically from synthetic audio — so the
    fingerprints themselves, the quality gate and the swap are all real.
    """
    root = tmp_path / "library"
    track = _playlist(root, "PlaylistA", make_m4a, title="Lightgrid (Radio Edit)", seconds=6)
    staged = extended.staging_dir_for(root) / "candidate.m4a"
    make_m4a(staged, artist="orbit7x", title="Lightgrid (Extended Mix)", seconds=15)
    before = track.read_bytes()

    fingerprinted: list[str] = []
    real_fingerprint = audio_identity.raw_fingerprint

    def recording_fingerprint(path, normalize=False):
        result = real_fingerprint(path, normalize=normalize)
        assert result is not None, path  # a real comparison really ran
        fingerprinted.append(str(path))
        return result

    monkeypatch.setattr(audio_identity, "raw_fingerprint", recording_fingerprint)
    monkeypatch.setattr(
        audio_identity,
        "classify_structural",
        lambda *a, **k: audio_identity.Verdict("uncertain", "borderline alignment 0.61"),
    )

    db = extended.get_db(root / "library_ops.db")
    try:
        row = _approved_row(db, track, staged)  # status=approved: a human said yes by ear
        outcome = extended.apply_row(db, row, library_root=root)
    finally:
        db.close()
    capsys.readouterr()

    assert len(fingerprinted) >= 2
    assert outcome.swapped, outcome.message
    assert "FORCED past" not in outcome.message  # no override was needed
    assert track.read_bytes() != before

    assert restore_swap(root, swap_engine.list_swaps(root)[0]["swap_id"]).ok
    assert track.read_bytes() == before


def test_apply_rebuilds_the_real_master_xml_from_the_queue_database(tmp_path, make_m4a, capsys):
    """apply_row takes the library root from the queue database when not told one.

    Identity is stubbed confirmed here (a 2s sine is too short to fingerprint);
    the fingerprint requirement itself is covered above.
    """
    root = tmp_path / "library"
    track = _playlist(root, "PlaylistA", make_m4a, title="Lightgrid (Radio Edit)", seconds=2)
    staged = extended.staging_dir_for(root) / "candidate.m4a"
    make_m4a(staged, artist="orbit7x", title="Lightgrid (Extended Mix)", seconds=6)

    db = extended.get_db(root / "library_ops.db")  # where the CLI and the review UI keep it
    try:
        outcome = extended.apply_row(
            db,
            _approved_row(db, track, staged),
            identity_fn=lambda old, cand: audio_identity.Verdict("confirmed", "aligns"),
        )
    finally:
        db.close()
    capsys.readouterr()

    assert outcome.swapped, outcome.message
    assert (root / "master.xml").exists() and not (root / "PlaylistA" / "master.xml").exists()
    assert any(loc.endswith(rekordbox_location(track)) for loc in _locations(root / "master.xml"))
