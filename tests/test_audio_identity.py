"""Unit tests for the structural identity gate.

These exercise the PURE fingerprint-alignment logic with synthetic uint32
frame arrays -- no audio, no fpcalc binary required. The whole safety story
of the destructive swap rests on these: a looped candidate (built from
the radio edit's own audio) MUST be rejected, while a real extended (radio
content present once, plus novel material) MUST be confirmed.
"""

from __future__ import annotations

import hashlib

from rekordboxaz.audio_identity import (
    Verdict,
    best_alignment,
    classify_structural,
    disjoint_alignment_count,
    frame_distance,
    frames_match,
    novel_frame_count,
)


def _frames(tag: str, n: int) -> list[int]:
    """Deterministic, well-spread distinct uint32 frames for a logical segment.

    Different tags produce acoustically-unrelated frames (cross bit-distance
    ~16/32, i.e. no spurious match); identical (tag, i) reproduce the same
    frame so a segment can be embedded contiguously in a candidate.
    """
    out: list[int] = []
    for i in range(n):
        h = hashlib.sha256(f"{tag}:{i}".encode()).digest()
        out.append(int.from_bytes(h[:4], "big"))
    return out


# ── primitives ────────────────────────────────────────────────────────────


def test_frame_distance_and_match():
    assert frame_distance(0, 0) == 0
    assert frame_distance(0b1010, 0b0101) == 4
    assert frames_match(123456, 123456)
    # all 32 bits differ -> not a match
    assert not frames_match(0x00000000, 0xFFFFFFFF)


def test_best_alignment_finds_embedded_segment():
    radio = _frames("song", 50)
    cand = _frames("intro", 30) + radio + _frames("outro", 40)
    offset, score = best_alignment(radio, cand)
    assert offset == 30
    assert score == 1.0


def test_best_alignment_rejects_when_candidate_shorter():
    radio = _frames("song", 80)
    cand = _frames("song", 40)
    offset, score = best_alignment(radio, cand)
    assert offset == -1
    assert score == 0.0


def test_disjoint_count_one_for_real_extended():
    radio = _frames("song", 50)
    cand = _frames("intro", 30) + radio + _frames("outro", 40)
    assert disjoint_alignment_count(radio, cand, min_score=0.70) == 1


def test_disjoint_count_two_for_looped_candidate():
    radio = _frames("song", 50)
    cand = radio + radio  # the radio edit repeated in full
    assert disjoint_alignment_count(radio, cand, min_score=0.70) == 2


def test_novelty_zero_for_full_loop():
    radio = _frames("song", 50)
    cand = radio + radio
    assert novel_frame_count(radio, cand) == 0


def test_novelty_zero_for_partial_loop():
    # radio + first-60%-of-radio-again: the ~1.5x partial loop that defeats a
    # second-FULL-alignment check. Coverage marks the partial tail as reused.
    radio = _frames("song", 50)
    cand = radio + radio[:30]
    assert novel_frame_count(radio, cand) == 0


def test_novelty_counts_real_extra():
    radio = _frames("song", 50)
    cand = _frames("intro", 40) + radio + _frames("outro", 40)
    # the 80 intro/outro frames are genuinely novel; the radio span is covered
    assert novel_frame_count(radio, cand) == 80


def test_novelty_zero_for_multi_partial_loop():
    # A candidate assembled from a full copy and two
    # PARTIAL reused fragments (100% reused audio, zero novelty). The old
    # fraction+min_overlap coverage skipped the short fragments and counted them
    # novel, leading to false confirmations. Contiguous-run coverage marks them all reused.
    radio = _frames("song", 60)
    cand = radio + radio[:40] + radio[:25]
    assert novel_frame_count(radio, cand) == 0


def test_novelty_zero_for_reordered_reuse():
    # reordered radio chunks are still 100% reused audio -> zero novelty
    radio = _frames("song", 60)
    cand = radio[20:60] + radio[0:20]
    assert novel_frame_count(radio, cand) == 0


# ── the verdict logic (the wall) ────────────────────────────────────────────


def test_real_extended_is_confirmed():
    radio = _frames("song", 50)
    cand = _frames("intro", 60) + radio + _frames("outro", 60)
    v = classify_structural(radio, cand, radio_ms=180_000, candidate_ms=360_000)
    assert v.result == "confirmed"


def test_real_extended_with_heavy_reuse_is_confirmed():
    # extended = full radio body bookended by novel intro/outro (very common)
    radio = _frames("song", 60)
    cand = _frames("dj-intro", 70) + radio + _frames("dj-outro", 50)
    v = classify_structural(radio, cand, radio_ms=180_000, candidate_ms=360_000)
    assert v.result == "confirmed"


def test_looped_candidate_is_rejected():
    radio = _frames("song", 60)
    cand = radio + radio  # same audio, looped to ~2x
    v = classify_structural(radio, cand, radio_ms=180_000, candidate_ms=360_000)
    assert v.result == "rejected"
    assert "loop" in v.reason.lower()


def test_partial_loop_is_rejected():
    # radio + 60%-of-radio (~1.5x). Defeats the second-FULL-alignment check
    # (the partial copy scores <0.70 as a full window) but is caught by novelty.
    radio = _frames("song", 60)
    cand = radio + radio[:36]
    v = classify_structural(radio, cand, radio_ms=180_000, candidate_ms=270_000)
    assert v.result == "rejected"
    assert "novel" in v.reason.lower() or "loop" in v.reason.lower()


def test_multi_partial_loop_is_rejected():
    # End-to-end: a 100%-reused multi-partial-loop candidate (the adversarial-review
    # exploit) must be REJECTED, never confirmed into a destructive swap.
    radio = _frames("song", 60)
    cand = radio + radio[:40] + radio[:25]  # ~2.08x, all reused audio
    v = classify_structural(radio, cand, radio_ms=180_000, candidate_ms=375_000)
    assert v.result == "rejected"
    assert "novel" in v.reason.lower() or "loop" in v.reason.lower()


def test_too_long_candidate_is_rejected():
    # candidate > 2.5x radio -> likely a DJ mix or full album with the track buried
    radio = _frames("song", 50)
    cand = _frames("intro", 50) + radio + _frames("outro", 300)
    v = classify_structural(radio, cand, radio_ms=180_000, candidate_ms=500_000)
    assert v.result == "rejected"
    assert "too long" in v.reason.lower()


def test_wrong_recording_is_rejected():
    radio = _frames("song", 60)
    cand = _frames("totally-different", 200)
    v = classify_structural(radio, cand, radio_ms=180_000, candidate_ms=360_000)
    assert v.result == "rejected"


def test_not_substantially_longer_is_rejected():
    radio = _frames("song", 60)
    cand = _frames("intro", 5) + radio + _frames("outro", 5)
    # only ~6s longer by duration -> below the 60s extra floor
    v = classify_structural(radio, cand, radio_ms=180_000, candidate_ms=186_000)
    assert v.result == "rejected"


def test_a_fingerprint_too_short_to_compare_is_not_a_weak_verdict():
    # "not-fingerprinted" is kept apart from "uncertain" because a human can approve
    # a borderline comparison by ear, but not one that never ran.
    v = classify_structural([], [], radio_ms=180_000, candidate_ms=360_000)
    assert v.result == "not-fingerprinted"
    assert "too short or missing" in v.reason


def test_verdict_is_dataclass_with_evidence():
    radio = _frames("song", 50)
    cand = _frames("intro", 60) + radio + _frames("outro", 60)
    v = classify_structural(radio, cand, radio_ms=180_000, candidate_ms=360_000)
    assert isinstance(v, Verdict)
    assert 0.0 <= v.align_score <= 1.0
    assert v.extra_ms == 180_000
    assert v.novel_ms > 0
