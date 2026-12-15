"""Real-audio integration tests for the structural identity gate.

Generates spectrally-rich noise sequences with ffmpeg, fingerprints them with
the real fpcalc binary, and checks the gate's verdicts. Skipped entirely when
ffmpeg or fpcalc is unavailable, so the offline suite is unaffected. The pure
logic is covered exhaustively in test_audio_identity.py; this proves the real
fingerprint stream behaves as the algorithm assumes.

Noise (not sine tones) is used deliberately: pure tones fingerprint nearly
identically regardless of pitch (chroma folds octaves), so they cannot exercise
the novelty/coverage logic. Broadband noise with distinct seeds gives the
distinct-yet-reproducible fingerprints real music has.
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from rekordboxaz.audio_identity import classify_structural, have_fpcalc, raw_fingerprint

pytestmark = pytest.mark.skipif(
    not (have_fpcalc() and shutil.which("ffmpeg")),
    reason="needs ffmpeg + fpcalc binaries",
)


def _build(path, parts: list[tuple[str, int, float]]) -> None:
    """Write a wav concatenating noise segments (color, seed, seconds).

    Reusing a (color, seed, seconds) tuple reproduces the SAME audio, so a
    segment can be embedded identically inside a candidate.
    """
    inputs: list[str] = []
    for color, seed, dur in parts:
        inputs += ["-f", "lavfi", "-i", f"anoisesrc=color={color}:seed={seed}:duration={dur}:amplitude=0.5"]
    n = len(parts)
    filt = "".join(f"[{i}:a]" for i in range(n)) + f"concat=n={n}:v=0:a=1[out]"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", *inputs, "-filter_complex", filt, "-map", "[out]", str(path)],
        check=True,
    )


def _fp(path):
    fp = raw_fingerprint(path)
    assert fp is not None, "fpcalc returned no fingerprint"
    frames, dur = fp
    return frames, int(dur * 1000)


_RADIO = [("pink", 11, 4.0), ("brown", 22, 4.0), ("white", 33, 4.0)]  # ~12s


def test_real_extended_confirmed(tmp_path):
    _build(tmp_path / "radio.wav", _RADIO)
    # novel intro + radio + novel outro, total ~24s (2.0x radio, under the cap)
    _build(
        tmp_path / "ext.wav", [("pink", 91, 3.0), ("brown", 92, 3.0)] + _RADIO + [("white", 93, 3.0), ("pink", 94, 3.0)]
    )

    r_fp, r_ms = _fp(tmp_path / "radio.wav")
    c_fp, c_ms = _fp(tmp_path / "ext.wav")
    v = classify_structural(r_fp, c_fp, radio_ms=r_ms, candidate_ms=c_ms, extra_min_ms=3_000, novelty_min_ms=5_000)
    assert v.result == "confirmed", v
    assert v.disjoint_matches == 1
    assert v.align_score >= 0.70


def test_real_full_loop_rejected(tmp_path):
    _build(tmp_path / "radio.wav", _RADIO)
    _build(tmp_path / "loop.wav", _RADIO + _RADIO)  # radio looped to ~2x

    r_fp, r_ms = _fp(tmp_path / "radio.wav")
    c_fp, c_ms = _fp(tmp_path / "loop.wav")
    v = classify_structural(r_fp, c_fp, radio_ms=r_ms, candidate_ms=c_ms, extra_min_ms=3_000, novelty_min_ms=5_000)
    assert v.result == "rejected", v


def test_real_partial_loop_rejected(tmp_path):
    # radio + first 2/3 of radio again -- the ~1.6x partial loop a full-alignment check misses
    _build(tmp_path / "radio.wav", _RADIO)
    _build(tmp_path / "partial.wav", _RADIO + _RADIO[:2])

    r_fp, r_ms = _fp(tmp_path / "radio.wav")
    c_fp, c_ms = _fp(tmp_path / "partial.wav")
    v = classify_structural(r_fp, c_fp, radio_ms=r_ms, candidate_ms=c_ms, extra_min_ms=3_000, novelty_min_ms=5_000)
    assert v.result == "rejected", v


def test_real_long_track_not_truncated(tmp_path):
    """Regression: fpcalc defaults to -length 120, which truncated every real
    track's fingerprint to the first 120s and made genuine radio->extended pairs
    align ~0.00 ("different recording"). raw_fingerprint must fingerprint the WHOLE
    file. Here the radio's audio sits at 2:01-3:26 in the extended — entirely past
    the old 120s cap — so this only confirms with whole-file fingerprinting.
    """
    radio = [("pink", 301, 30.0), ("brown", 302, 30.0), ("white", 303, 25.0)]  # ~85s
    _build(tmp_path / "radio.wav", radio)
    # 121s novel intro (pushes the radio past the old 120s cap) + radio + short outro
    _build(tmp_path / "ext.wav", [("pink", 311, 61.0), ("brown", 312, 60.0)] + radio + [("white", 313, 5.0)])

    r_fp, r_ms = _fp(tmp_path / "radio.wav")
    c_fp, c_ms = _fp(tmp_path / "ext.wav")
    assert c_ms > 200_000, "candidate fingerprint truncated (fpcalc -length cap not lifted)"
    v = classify_structural(r_fp, c_fp, radio_ms=r_ms, candidate_ms=c_ms)
    assert v.result == "confirmed", v
    assert v.align_score >= 0.70


def test_loudnorm_preserves_genuine_match(tmp_path):
    """Loudness-normalized fingerprinting must NOT break a real match —
    a genuine radio-inside-extended still confirms after normalization."""
    _build(tmp_path / "radio.wav", _RADIO)
    _build(
        tmp_path / "ext.wav", [("pink", 91, 3.0), ("brown", 92, 3.0)] + _RADIO + [("white", 93, 3.0), ("pink", 94, 3.0)]
    )
    rf = raw_fingerprint(tmp_path / "radio.wav", normalize=True)
    cf = raw_fingerprint(tmp_path / "ext.wav", normalize=True)
    assert rf and cf
    v = classify_structural(
        rf[0],
        cf[0],
        radio_ms=int(rf[1] * 1000),
        candidate_ms=int(cf[1] * 1000),
        extra_min_ms=3_000,
        novelty_min_ms=5_000,
    )
    assert v.result == "confirmed", v


def test_loudnorm_keeps_wrong_recording_rejected(tmp_path):
    """Loudnorm must NOT lift a different recording over the reject
    floor — normalization changes loudness/EQ, never melody, so a wrong song stays rejected."""
    _build(tmp_path / "radio.wav", _RADIO)
    _build(tmp_path / "other.wav", [("white", 70, 4.0), ("pink", 71, 4.0), ("brown", 72, 4.0), ("white", 73, 4.0)])
    rf = raw_fingerprint(tmp_path / "radio.wav", normalize=True)
    cf = raw_fingerprint(tmp_path / "other.wav", normalize=True)
    assert rf and cf
    v = classify_structural(
        rf[0],
        cf[0],
        radio_ms=int(rf[1] * 1000),
        candidate_ms=int(cf[1] * 1000),
        extra_min_ms=3_000,
        novelty_min_ms=5_000,
    )
    assert v.result == "rejected", v


def test_real_wrong_recording_rejected(tmp_path):
    _build(tmp_path / "radio.wav", _RADIO)
    _build(tmp_path / "other.wav", [("white", 70, 4.0), ("pink", 71, 4.0), ("brown", 72, 4.0), ("white", 73, 4.0)])

    r_fp, r_ms = _fp(tmp_path / "radio.wav")
    c_fp, c_ms = _fp(tmp_path / "other.wav")
    v = classify_structural(r_fp, c_fp, radio_ms=r_ms, candidate_ms=c_ms, extra_min_ms=3_000, novelty_min_ms=5_000)
    assert v.result == "rejected", v
