"""Unit tests for the extended-mix feature: flagging logic + queue DB.

Pure flag logic (is_radio_edit / is_noise / evaluate_track) and the SQLite
queue are exercised here. Tag-reading from real files and the full audit/find/
apply orchestration live in test_extended_integration.py.
"""

from __future__ import annotations

import json

import pytest

from rekordboxaz.audio_identity import Verdict
from rekordboxaz.audio_quality import QualityResult
from rekordboxaz.beatport import VersionInfo
from rekordboxaz.extended import (
    ApplyOutcome,
    TrackMeta,
    _canonical_ms_from_versions,
    _local_candidate,
    apply_row,
    candidate_tier,
    classify_candidate,
    enqueue_suspect,
    evaluate_track,
    find_candidate,
    get_db,
    is_noise,
    is_radio_edit,
    list_queue,
    resolve_local,
    scan_suspects,
    set_status,
)
from rekordboxaz.normalize import normalize_track


@pytest.fixture
def db(tmp_path):
    conn = get_db(tmp_path / "library_ops.db")
    yield conn
    conn.close()


# ── radio-edit token detection ──────────────────────────────────────────────


def test_is_radio_edit_reliable_tokens():
    assert is_radio_edit("Radio Edit")
    assert is_radio_edit("Radio Mix")
    assert is_radio_edit("Radio Version")
    assert is_radio_edit('7" Edit')
    assert is_radio_edit("Short Edit")


def test_is_radio_edit_ignores_ambiguous_and_full():
    # these are often the full commercial cut -> never flag on them alone
    assert not is_radio_edit("Single Version")
    assert not is_radio_edit("Album Version")
    assert not is_radio_edit("Original Mix")
    assert not is_radio_edit("Extended Mix")
    assert not is_radio_edit(None)


def test_is_noise_excludes_non_singles():
    assert is_noise("Tavi live at Room Nine")
    assert is_noise("Studio Nine DJ set")
    assert is_noise("Lightgrid (Nightcore)")
    assert is_noise("Some Track (Mashup)")
    assert is_noise("Track - slowed + reverb")


def test_is_noise_keeps_real_mixes():
    # "Extended Mix" / "Original Mix" contain "mix" but are NOT continuous-mix noise
    assert not is_noise("Lightgrid (Extended Mix)")
    assert not is_noise("Lightgrid (Original Mix)")


# ── evaluate_track (the flag decision) ──────────────────────────────────────


def _meta(title="Lightgrid", tag=None, dur=200_000):
    return TrackMeta(path="/x/Lightgrid.m4a", artist="orbit7x", title=title, version_tag=tag, duration_ms=dur)


def test_flag_on_radio_edit_token_high_confidence():
    s = evaluate_track(_meta(tag="Radio Edit"))
    assert s is not None
    assert s.confidence == "high"
    assert "title token" in s.reason.lower()


def test_flag_on_canonical_relative_shortness():
    # the file is 3:18 but Beatport's full version is 6:42 -> a short version
    s = evaluate_track(_meta(dur=198_000), canonical_ms=402_000)
    assert s is not None
    assert "shorter than the beatport full length" in s.reason.lower()


def test_no_flag_when_close_to_canonical():
    assert evaluate_track(_meta(dur=390_000), canonical_ms=402_000) is None


def test_no_flag_on_bare_duration_without_canonical():
    # short but no canonical reference -> NOT flagged (avoid genre-blind cutoff)
    assert evaluate_track(_meta(dur=150_000)) is None


def test_noise_is_never_flagged():
    assert evaluate_track(_meta(title="Tavi live at Room Nine", tag="Radio Edit")) is None


def test_scan_suspects_filters_to_flagged():
    metas = [_meta(tag="Radio Edit"), _meta(title="Original Mix", tag="Original Mix")]
    suspects = scan_suspects(metas)
    assert len(suspects) == 1


# ── local owned-files resolver ─────────────────────────────────────


def _lm(title, dur, artist="orbit7x", path=None):
    return TrackMeta(path=path or f"/p/{title}.flac", artist=artist, title=title, version_tag=None, duration_ms=dur)


def test_local_candidate_matches_norm_key_and_extended_length():
    want = normalize_track("orbit7x", "Lightgrid").norm_key
    metas = [
        _lm("Lightgrid (Radio Edit)", 334_000),  # right song, but RADIO length -> rejected
        _lm("Lightgrid (Extended Mix)", 634_000),  # right song + extended length -> match
    ]
    hit = _local_candidate(metas, want, target_ms=634_000)
    assert hit is not None and hit.duration_ms == 634_000


def test_local_candidate_rejects_wrong_song():
    want = normalize_track("orbit7x", "Lightgrid").norm_key
    assert _local_candidate([_lm("Orbiting Dots", 634_000)], want, target_ms=634_000) is None


def test_resolve_local_none_without_candidates_dir(tmp_path):
    target = VersionInfo("Extended Mix", 634_000, "X", True, None)
    assert resolve_local("orbit7x", "Lightgrid", target, None, tmp_path / "staging") is None
    missing = tmp_path / "nope"
    assert resolve_local("orbit7x", "Lightgrid", target, missing, tmp_path / "staging") is None


def test_canonical_ms_from_versions_picks_longest_in_lineage():
    # by-duration detection: canonical = longest non-radio in-lineage version
    versions = [
        VersionInfo("Radio Edit", 180_000, "A", False, None),
        VersionInfo("Original Mix", 360_000, "B", False, None),
        VersionInfo("Extended Mix", 420_000, "C", True, None),
    ]
    assert _canonical_ms_from_versions(versions, "Radio Edit") == 420_000  # excludes the radio edit itself
    assert _canonical_ms_from_versions([], None) == 0  # nothing on Beatport -> no canonical


# ── queue DB ────────────────────────────────────────────────────────────────


def test_queue_roundtrip(db):
    s = evaluate_track(_meta(tag="Radio Edit"))
    enqueue_suspect(db, s)
    rows = list_queue(db)
    assert len(rows) == 1
    assert rows[0]["status"] == "pending"
    assert rows[0]["title"] == "Lightgrid"


def test_enqueue_is_idempotent_by_path(db):
    s = evaluate_track(_meta(tag="Radio Edit"))
    enqueue_suspect(db, s)
    enqueue_suspect(db, s)  # same path again
    assert len(list_queue(db)) == 1


def test_set_status_filters(db):
    enqueue_suspect(db, evaluate_track(_meta(tag="Radio Edit")))
    set_status(db, "/x/Lightgrid.m4a", "rejected")
    assert list_queue(db, status="pending") == []
    assert len(list_queue(db, status="rejected")) == 1


# ── candidate tier + routing ────────────────────────────────────────────────


def test_tier_a_within_tolerance():
    assert candidate_tier(634_000, 636_000, has_beatport_anchor=True) == "A"


def test_tier_b_outside_tolerance():
    assert candidate_tier(620_000, 640_000, has_beatport_anchor=True) == "B"


def test_no_beatport_anchor_is_never_tier_a():
    assert candidate_tier(634_000, 634_000, has_beatport_anchor=False) == "B"


def test_routing_all_pass_is_auto():
    v, _ = classify_candidate(identity="confirmed", quality_ok=True, quality_downgrade=False, lineage_ok=True, tier="A")
    assert v == "auto"


def test_routing_identity_rejected():
    v, _ = classify_candidate(identity="rejected", quality_ok=True, quality_downgrade=False, lineage_ok=True, tier="A")
    assert v == "rejected"


def test_routing_no_lineage_is_review():
    v, _ = classify_candidate(
        identity="confirmed", quality_ok=True, quality_downgrade=False, lineage_ok=False, tier="A"
    )
    assert v == "review"


def test_routing_uncertain_identity_is_review():
    v, _ = classify_candidate(identity="uncertain", quality_ok=True, quality_downgrade=False, lineage_ok=True, tier="A")
    assert v == "review"


def test_routing_an_unfingerprinted_candidate_is_review_and_says_why():
    v, note = classify_candidate(
        identity="not-fingerprinted", quality_ok=True, quality_downgrade=False, lineage_ok=True, tier="A"
    )
    assert v == "review"  # never "auto": only a confirmed comparison gets there
    assert "no fingerprint comparison ran" in note


def test_routing_downgrade_is_review():
    v, _ = classify_candidate(identity="confirmed", quality_ok=False, quality_downgrade=True, lineage_ok=True, tier="A")
    assert v == "review"


def test_routing_quality_fail_is_rejected():
    v, _ = classify_candidate(
        identity="confirmed", quality_ok=False, quality_downgrade=False, lineage_ok=True, tier="A"
    )
    assert v == "rejected"


def test_routing_tier_b_confirmed_is_review_not_auto():
    v, _ = classify_candidate(identity="confirmed", quality_ok=True, quality_downgrade=False, lineage_ok=True, tier="B")
    assert v == "review"


def test_routing_no_candidate_is_none():
    v, _ = classify_candidate(
        identity="uncertain", quality_ok=False, quality_downgrade=False, lineage_ok=False, tier="D"
    )
    assert v == "none"


# ── find_candidate orchestration (stubbed I/O) ──────────────────────────────


def _row(db, **over):
    enqueue_suspect(db, evaluate_track(_meta(tag="Radio Edit")))
    base = {
        "path": "/x/Lightgrid.m4a",
        "artist": "orbit7x",
        "title": "Lightgrid",
        "version_tag": "Radio Edit",
        "duration_ms": 198_000,
    }
    base.update(over)
    return base


def test_find_confirmed_extended_is_found(db):
    row = _row(db)
    verdict = find_candidate(
        db,
        row,
        versions_fn=lambda a, t, i: [VersionInfo("Extended Mix", 634_000, "US2", True, None)],
        resolve_many_fn=lambda a, t, target: [("/tmp/staged.m4a", 634_000, "local:staged.m4a")],
        quality_fn=lambda c, cur: QualityResult(True, "ok"),
        identity_fn=lambda old, cand: Verdict("confirmed", "aligns"),
    )
    assert verdict == "auto"
    assert list_queue(db, status="found")[0]["tier"] == "A"


def test_find_looped_candidate_is_rejected(db):
    row = _row(db)
    verdict = find_candidate(
        db,
        row,
        versions_fn=lambda a, t, i: [VersionInfo("Extended Mix", 634_000, "US2", True, None)],
        resolve_many_fn=lambda a, t, target: [("/tmp/staged.m4a", 634_000, "local:staged.m4a")],
        quality_fn=lambda c, cur: QualityResult(True, "ok"),
        identity_fn=lambda old, cand: Verdict("rejected", "looped candidate"),
    )
    assert verdict == "rejected"


def test_find_no_extended_is_none(db):
    row = _row(db)
    verdict = find_candidate(db, row, versions_fn=lambda a, t, i: [], resolve_many_fn=lambda *a: [])
    assert verdict == "none"
    assert list_queue(db, status="rejected")[0]["tier"] == "D"


def test_find_ambiguous_lineage_is_review(db):
    # two distinct in-lineage extendeds -> lineage not positively single -> review
    row = _row(db)
    verdict = find_candidate(
        db,
        row,
        versions_fn=lambda a, t, i: [
            VersionInfo("Extended Mix", 634_000, "US2", True, None),
            VersionInfo("Extended Club Mix", 700_000, "US5", True, None),
        ],
        resolve_many_fn=lambda a, t, target: [("/tmp/staged.m4a", 700_000, "local:staged.m4a")],
        quality_fn=lambda c, cur: QualityResult(True, "ok"),
        identity_fn=lambda old, cand: Verdict("confirmed", "aligns"),
    )
    assert verdict == "review"


def test_find_multicandidate_early_exit(db):
    # first candidate fails identity, second confirms -> auto, and we STOP (don't try 3rd)
    row = _row(db)
    seen = []

    def ident(old, cand):
        seen.append(cand)
        return Verdict("rejected", "wrong recording") if cand == "/tmp/a.m4a" else Verdict("confirmed", "aligns")

    verdict = find_candidate(
        db,
        row,
        versions_fn=lambda a, t, i: [VersionInfo("Extended Mix", 634_000, "US2", True, None)],
        resolve_many_fn=lambda a, t, target: [
            ("/tmp/a.m4a", 634_000, "local:a.m4a"),
            ("/tmp/b.m4a", 634_000, "local:b.m4a"),
            ("/tmp/c.m4a", 634_000, "local:c.m4a"),
        ],
        quality_fn=lambda c, cur: QualityResult(True, "ok"),
        identity_fn=ident,
    )
    assert verdict == "auto"
    assert seen == ["/tmp/a.m4a", "/tmp/b.m4a"]  # stopped at first confirmed; never tried c


def test_find_isrc_veto_skips_gates(db, monkeypatch):
    # a candidate whose ISRC differs from Beatport's is rejected WITHOUT fingerprinting
    from rekordboxaz import extended

    monkeypatch.setattr(extended, "read_isrc", lambda p: "ZZ_WRONG_ISRC")
    row = _row(db)
    ran = []

    verdict = find_candidate(
        db,
        row,
        versions_fn=lambda a, t, i: [VersionInfo("Extended Mix", 634_000, "US_RIGHT", True, None)],
        resolve_many_fn=lambda a, t, target: [("/tmp/a.m4a", 634_000, "local:a.m4a")],
        quality_fn=lambda c, cur: ran.append("q") or QualityResult(True, "ok"),
        identity_fn=lambda o, c: ran.append("i") or Verdict("confirmed", "x"),
    )
    assert verdict == "rejected"
    assert ran == []  # vetoed before the gates ran
    assert "isrc" in list_queue(db, status="rejected")[0]["quality"].lower()


# ── apply_row safety (stubbed swap) ─────────────────────────────────────────


class _SwapSpy:
    def __init__(self):
        self.called = False
        self.kw = None

    def __call__(self, **kw):
        self.called = True
        self.kw = kw
        from rekordboxaz.swap_engine import SwapResult

        return SwapResult(True, "swapped", new_path=kw["staged_file"])


def _apply_setup(db, tmp_path, status="approved"):
    base = tmp_path / "PL"
    old = base / "organized" / "Tech House" / "orbit7x" / "orbit7x - Lightgrid [198s].m4a"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"OLD")
    staged = tmp_path / "library_ops_staging" / "staged.m4a"
    staged.parent.mkdir()
    staged.write_bytes(b"NEW")
    enqueue_suspect(db, evaluate_track(TrackMeta(str(old), "orbit7x", "Lightgrid", "Radio Edit", 198_000)))
    set_status(db, str(old), status)
    row = dict(list_queue(db)[0])
    row.update(
        {
            "tier": "A",
            "lineage_ok": 1,
            "candidate_ms": 634_000,
            "status": status,
            "evidence": json.dumps({"staged_path": str(staged), "url": "local:staged.m4a", "mix_name": "Extended Mix"}),
        }
    )
    return row, old


def test_apply_confirmed_approved_swaps(db, tmp_path):
    row, old = _apply_setup(db, tmp_path)
    spy = _SwapSpy()
    outcome = apply_row(
        db,
        row,
        quality_fn=lambda c, cur: QualityResult(True, "ok"),
        identity_fn=lambda o, c: Verdict("confirmed", "ok"),
        swap_fn=spy,
    )
    assert spy.called
    assert outcome == ApplyOutcome(swapped=True, message="swapped")
    assert list_queue(db)[0]["status"] == "applied"
    # filename-stable: keep the ORIGINAL name so an existing Rekordbox library never
    # loses the reference (only the audio bytes change, radio -> extended)
    assert spy.kw["new_filename"] == "orbit7x - Lightgrid [198s].m4a"


def test_apply_refuses_rejected_identity_even_when_approved(db, tmp_path):
    # identity gate actively says WRONG -> hard refuse even on an approved row
    row, old = _apply_setup(db, tmp_path)  # status=approved
    spy = _SwapSpy()
    outcome = apply_row(
        db,
        row,
        quality_fn=lambda c, cur: QualityResult(True, "ok"),
        identity_fn=lambda o, c: Verdict("rejected", "looped candidate"),
        swap_fn=spy,
    )
    assert not spy.called
    assert not outcome.swapped
    assert "refused" in outcome.message and "identity" in outcome.message


def test_apply_swaps_a_borderline_fingerprint_a_human_approved(db, tmp_path):
    # What the review UI is for: a real comparison came out borderline and the
    # operator settled it by ear. That approval is allowed to stand.
    row, old = _apply_setup(db, tmp_path, status="approved")
    spy = _SwapSpy()
    outcome = apply_row(
        db,
        row,
        quality_fn=lambda c, cur: QualityResult(True, "ok"),
        identity_fn=lambda o, c: Verdict("uncertain", "borderline alignment 0.62"),
        swap_fn=spy,
    )
    assert spy.called
    assert outcome == ApplyOutcome(swapped=True, message="swapped")


def test_apply_skips_a_borderline_fingerprint_nobody_approved(db, tmp_path):
    row, old = _apply_setup(db, tmp_path, status="found")
    spy = _SwapSpy()
    outcome = apply_row(
        db,
        row,
        auto=True,  # --auto only ever swaps a confirmed verdict
        quality_fn=lambda c, cur: QualityResult(True, "ok"),
        identity_fn=lambda o, c: Verdict("uncertain", "borderline"),
        swap_fn=spy,
    )
    assert not spy.called
    assert not outcome.swapped
    assert "skipped" in outcome.message and "approve it by ear" in outcome.message


@pytest.mark.parametrize("status", ["found", "approved"])
def test_apply_refuses_a_row_no_fingerprint_comparison_ran_on(db, tmp_path, status):
    # An approval by ear can settle a borderline comparison; it cannot stand in for
    # one that never happened, so this refuses even on an approved row.
    row, old = _apply_setup(db, tmp_path, status=status)
    spy = _SwapSpy()
    outcome = apply_row(
        db,
        row,
        auto=True,
        quality_fn=lambda c, cur: QualityResult(True, "ok"),
        identity_fn=lambda o, c: Verdict("not-fingerprinted", "fpcalc is not installed"),
        swap_fn=spy,
    )
    assert not spy.called
    assert not outcome.swapped
    assert (
        "refused" in outcome.message
        and "no fingerprint comparison ran" in outcome.message
        and "install fpcalc" in outcome.message
    )


def test_apply_force_overrides_an_unconfirmed_fingerprint_and_says_what_it_overrode(db, tmp_path):
    row, old = _apply_setup(db, tmp_path, status="approved")
    spy = _SwapSpy()
    outcome = apply_row(
        db,
        row,
        force=True,
        quality_fn=lambda c, cur: QualityResult(False, "likely upscale", downgrade=False),
        identity_fn=lambda o, c: Verdict("not-fingerprinted", "fpcalc is not installed"),
        swap_fn=spy,
    )
    assert spy.called
    assert outcome.swapped
    assert outcome.message.startswith("swapped")
    assert (
        "FORCED past" in outcome.message
        and "identity not-fingerprinted" in outcome.message
        and "likely upscale" in outcome.message
    )


def test_apply_refuses_quality_fail_even_when_approved(db, tmp_path):
    # an approved row whose quality re-check now HARD-fails must be blocked (not
    # silently swapped). Identity confirmed so the identity guard doesn't mask it.
    row, old = _apply_setup(db, tmp_path)
    spy = _SwapSpy()
    outcome = apply_row(
        db,
        row,
        quality_fn=lambda c, cur: QualityResult(False, "likely upscale", downgrade=False),
        identity_fn=lambda o, c: Verdict("confirmed", "ok"),
        swap_fn=spy,
    )
    assert not spy.called
    assert not outcome.swapped
    assert "refused" in outcome.message and "quality" in outcome.message


def test_apply_found_not_eligible_without_auto(db, tmp_path):
    row, old = _apply_setup(db, tmp_path, status="found")
    spy = _SwapSpy()
    outcome = apply_row(
        db,
        row,
        auto=False,
        quality_fn=lambda c, cur: QualityResult(True, "ok"),
        identity_fn=lambda o, c: Verdict("confirmed", "ok"),
        swap_fn=spy,
    )
    assert not spy.called
    assert not outcome.swapped
    assert "not eligible" in outcome.message


def test_same_name_candidates_keep_their_own_bytes(tmp_path, monkeypatch):
    from pathlib import Path

    from rekordboxaz import extended

    paths = []
    for name in ("One", "Two"):
        folder = tmp_path / "sources" / name
        folder.mkdir(parents=True)
        (folder / "01.mp3").write_text(name)
    monkeypatch.setattr(extended, "read_track_meta", lambda path: _lm(path.parent.name, 300_000, path=str(path)))
    target = VersionInfo("Extended Mix", 300_000, None, True, None)
    for name in ("One", "Two"):
        path, _, _ = resolve_local("orbit7x", name, target, tmp_path / "sources", tmp_path / "staging")
        paths.append(Path(path))
    assert [p.read_text() for p in paths] == ["One", "Two"]


@pytest.mark.parametrize("outside", ["original", "candidate", "linked candidate"])
def test_apply_never_follows_queue_paths_outside_library(db, tmp_path, outside):
    root = tmp_path / "library"
    row, old = _apply_setup(db, tmp_path if outside == "original" else root)
    stage = root / "library_ops_staging"
    stage.mkdir(parents=True, exist_ok=True)
    staged = stage / "candidate.m4a"
    other = tmp_path / "external.m4a"
    other.write_bytes(b"EXTERNAL")
    if outside == "original":
        staged.write_bytes(b"NEW")
    elif outside == "candidate":
        staged = other
    else:
        staged.symlink_to(other)
    row["evidence"] = json.dumps({"staged_path": str(staged)})
    spy = _SwapSpy()
    outcome = apply_row(
        db,
        row,
        library_root=root,
        force=True,
        swap_fn=spy,
        quality_fn=lambda *a: QualityResult(True, "ok"),
        identity_fn=lambda *a: Verdict("confirmed", "ok"),
    )
    assert not spy.called and not outcome.swapped
    assert old.read_bytes() == b"OLD" and other.read_bytes() == b"EXTERNAL"


def test_staging_folder_cannot_redirect_writes(tmp_path):
    from rekordboxaz.extended import staging_dir_for

    root = tmp_path / "library"
    root.mkdir()
    (root / "library_ops_staging").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        staging_dir_for(root)


def test_apply_refuses_a_different_file_at_the_approved_path(db, tmp_path):
    from rekordboxaz.extended import staging_dir_for

    row, old = _apply_setup(db, tmp_path)
    staged = staging_dir_for(tmp_path) / "candidate.m4a"
    staged.parent.mkdir(exist_ok=True)
    staged.write_bytes(b"first")
    find_candidate(
        db,
        row,
        versions_fn=lambda *a: [VersionInfo("Extended Mix", 634_000, None, True, None)],
        resolve_many_fn=lambda *a: [(str(staged), 634_000, "local:candidate.m4a")],
        quality_fn=lambda *a: QualityResult(True, "ok"),
        identity_fn=lambda *a: Verdict("confirmed", "ok"),
    )
    set_status(db, str(old), "approved")
    staged.write_bytes(b"second")
    spy = _SwapSpy()
    outcome = apply_row(
        db,
        list_queue(db)[0],
        swap_fn=spy,
        quality_fn=lambda *a: QualityResult(True, "ok"),
        identity_fn=lambda *a: Verdict("confirmed", "ok"),
    )
    assert not spy.called and "changed" in outcome.message
