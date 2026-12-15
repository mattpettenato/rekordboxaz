"""Integration tests: real tag reading + the audit/review CLI end to end.

Generates a real .m4a, writes tags with mutagen, and runs the audit against the
organized-library scanner so read_track_meta + audit_library + the CLI are
exercised on disk. Skipped when ffmpeg is unavailable.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from rekordboxaz import cli
from rekordboxaz.extended import audit_library, get_db, list_queue, read_track_meta

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def _make_m4a(path, title, artist="orbit7x", seconds=3):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={seconds}",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
    )
    from mutagen.mp4 import MP4

    f = MP4(str(path))
    f["\xa9nam"] = [title]
    f["\xa9ART"] = [artist]
    f.save()


def test_read_track_meta_from_tags(tmp_path):
    p = tmp_path / "x.m4a"
    _make_m4a(p, "Lightgrid (Radio Edit)")
    meta = read_track_meta(p)
    assert meta.title == "Lightgrid (Radio Edit)"
    assert meta.artist == "orbit7x"
    assert meta.duration_ms > 0


def test_audit_flags_radio_edit_on_disk(tmp_path):
    base = tmp_path / "PL"
    _make_m4a(base / "organized" / "Tech House" / "orbit7x" / "radio.m4a", "Lightgrid (Radio Edit)")
    _make_m4a(base / "organized" / "Tech House" / "orbit7x" / "ext.m4a", "Dotfield (Extended Mix)")

    db = get_db(tmp_path / "library_ops.db")
    n = audit_library(db, base)
    db.close()
    assert n == 1  # only the radio edit is flagged; the extended is not


def test_cli_audit_and_review(tmp_path, capsys):
    base = tmp_path / "PL"
    _make_m4a(base / "organized" / "House" / "orbit7x" / "radio.m4a", "Lightgrid (Radio Edit)")
    dbp = tmp_path / "library_ops.db"
    common = ["--root", str(base), "extended", "--db", str(dbp)]

    assert cli.main([*common, "audit"]) == 0
    assert "Flagged 1" in capsys.readouterr().out

    assert cli.main([*common, "review"]) == 0
    assert "Lightgrid" in capsys.readouterr().out

    db = get_db(dbp)
    assert len(list_queue(db, status="pending")) == 1
    db.close()


def test_find_stages_a_candidate_from_the_candidates_folder(tmp_path):
    """The local resolver is the only candidate source: no folder, no candidate."""
    from rekordboxaz.audio_identity import Verdict
    from rekordboxaz.audio_quality import QualityResult
    from rekordboxaz.beatport import VersionInfo
    from rekordboxaz.extended import enqueue_suspect, evaluate_track, find_candidate, local_candidate_resolver

    base = tmp_path / "PL"
    current = base / "organized" / "House" / "orbit7x" / "orbit7x - Lightgrid (Radio Edit).m4a"
    _make_m4a(current, "Lightgrid (Radio Edit)", seconds=2)

    candidates = tmp_path / "candidates"
    _make_m4a(candidates / "orbit7x - Lightgrid (Extended Mix).m4a", "Lightgrid (Extended Mix)", seconds=10)

    staging = tmp_path / "staging"
    db = get_db(tmp_path / "library_ops.db")
    try:
        enqueue_suspect(db, evaluate_track(read_track_meta(current)))
        row = list_queue(db, status="pending")[0]
        verdict = find_candidate(
            db,
            row,
            resolve_many_fn=local_candidate_resolver(candidates, staging),
            versions_fn=lambda a, t, i: [VersionInfo("Extended Mix", 10_000, None, True, None)],
            quality_fn=lambda c, cur: QualityResult(True, "ok"),
            identity_fn=lambda old, cand: Verdict("confirmed", "aligns"),
        )
        assert verdict == "auto"
        stored = list_queue(db, status="found")[0]
        evidence = json.loads(stored["evidence"])
        assert evidence["url"].startswith("local:")
        assert Path(evidence["staged_path"]).exists()
        # The candidates folder is read-only to us: the original is still there.
        assert (candidates / "orbit7x - Lightgrid (Extended Mix).m4a").exists()

        # With no candidates folder there is nothing to gate.
        assert (
            find_candidate(
                db,
                row,
                resolve_many_fn=local_candidate_resolver(None, staging),
                versions_fn=lambda a, t, i: [VersionInfo("Extended Mix", 10_000, None, True, None)],
            )
            == "none"
        )
    finally:
        db.close()


def test_local_candidate_ignores_a_short_version_in_the_candidates_folder(tmp_path):
    from rekordboxaz.beatport import VersionInfo
    from rekordboxaz.extended import resolve_local

    candidates = tmp_path / "candidates"
    _make_m4a(candidates / "orbit7x - Lightgrid (Radio Edit).m4a", "Lightgrid (Radio Edit)", seconds=2)

    # The only file there is 2s long; the full version Beatport names is 60s, which is
    # well outside the tolerance, so it is not a match.
    target = VersionInfo("Extended Mix", 60_000, None, True, None)
    assert resolve_local("orbit7x", "Lightgrid", target, candidates, tmp_path / "staging") is None
