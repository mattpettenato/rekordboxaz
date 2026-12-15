"""Unit tests for the quality gate — pure logic, no audio.

Covers the quality floor, the relative-downgrade guard (don't trade a clean
320k radio edit for a 128k extended), the spectral-rolloff math, and the
upscale heuristic (a file *claiming* high bitrate but with a low spectral
ceiling is a lossy upscale). ffprobe/ffmpeg-backed measurement is exercised in
test_audio_quality_integration.py.
"""

from __future__ import annotations

import numpy as np

from rekordboxaz.audio_quality import (
    QualityInfo,
    is_downgrade,
    looks_upscaled,
    meets_floor,
    spectral_rolloff_hz,
)


def _q(codec="aac", bitrate=320_000, sr=44_100, dur=200.0, lossless=False):
    return QualityInfo(codec=codec, bitrate_bps=bitrate, sample_rate=sr, duration_s=dur, lossless=lossless)


# ── quality floor ───────────────────────────────────────────────────────────


def test_floor_passes_good_lossy():
    ok, _ = meets_floor(_q(bitrate=256_000))
    assert ok


def test_floor_passes_lossless_regardless_of_bitrate_field():
    ok, _ = meets_floor(_q(codec="flac", bitrate=0, lossless=True))
    assert ok


def test_floor_rejects_low_bitrate():
    ok, reason = meets_floor(_q(bitrate=128_000))
    assert not ok
    assert "bitrate" in reason.lower()


def test_floor_rejects_low_sample_rate():
    ok, reason = meets_floor(_q(sr=22_050))
    assert not ok
    assert "sample" in reason.lower()


def test_floor_relative_mode_allows_low_bitrate():
    # swap path: bitrate floor disabled (judged relative via downgrade instead)
    ok, _ = meets_floor(_q(bitrate=128_000), enforce_bitrate=False)
    assert ok


def test_floor_relative_mode_still_enforces_sample_rate():
    # only the BITRATE floor is relaxed; a sub-44.1k file is still rejected
    ok, reason = meets_floor(_q(sr=22_050, bitrate=128_000), enforce_bitrate=False)
    assert not ok
    assert "sample" in reason.lower()


# ── relative downgrade ──────────────────────────────────────────────────────


def test_lossless_to_lossy_is_downgrade():
    assert is_downgrade(_q(codec="flac", lossless=True), _q(codec="aac", bitrate=320_000))


def test_bitrate_drop_is_downgrade():
    assert is_downgrade(_q(bitrate=320_000), _q(bitrate=160_000))


def test_small_bitrate_change_is_not_downgrade():
    # 320 -> 300 is within tolerance, not a meaningful downgrade
    assert not is_downgrade(_q(bitrate=320_000), _q(bitrate=300_000))


def test_lossy_to_lossless_is_not_downgrade():
    assert not is_downgrade(_q(codec="aac", bitrate=256_000), _q(codec="flac", lossless=True))


def test_sample_rate_drop_is_downgrade():
    assert is_downgrade(_q(sr=48_000), _q(sr=44_100))


# ── spectral rolloff + upscale heuristic ────────────────────────────────────


def test_rolloff_of_low_tone_is_low():
    sr = 44_100
    t = np.arange(sr) / sr
    sig = np.sin(2 * np.pi * 1_000 * t)
    assert spectral_rolloff_hz(sig, sr) < 3_000


def test_rolloff_of_high_tone_is_high():
    sr = 44_100
    t = np.arange(sr) / sr
    sig = np.sin(2 * np.pi * 18_000 * t)
    assert spectral_rolloff_hz(sig, sr) > 16_000


def test_looks_upscaled_when_high_bitrate_but_low_ceiling():
    # claims 320k but rolls off at 14kHz -> low-bitrate audio re-encoded at 320k
    assert looks_upscaled(_q(bitrate=320_000), 14_000)


def test_not_upscaled_when_full_bandwidth():
    assert not looks_upscaled(_q(bitrate=320_000), 20_000)


def test_unknown_rolloff_is_not_flagged():
    assert not looks_upscaled(_q(bitrate=320_000), None)


def test_quality_gate_routes_to_review_when_spectrum_unmeasurable(monkeypatch):
    # ffmpeg present but rolloff can't be measured (truncated pipe/decode error):
    # must NOT pass silently (fail-open) -> route to review (downgrade), never auto.
    from rekordboxaz import audio_quality as aq

    monkeypatch.setattr(aq, "probe_quality", lambda p: _q(bitrate=320_000))
    monkeypatch.setattr(aq, "decodes_cleanly", lambda p: (True, "ok"))
    monkeypatch.setattr(aq, "measure_rolloff_hz", lambda *a, **k: None)
    monkeypatch.setattr(aq, "_have", lambda t: True)

    res = aq.quality_gate("whatever.m4a")
    assert not res.ok
    assert res.downgrade  # -> review, not a hard reject, not auto


def test_an_ffmpeg_that_vanished_after_the_check_is_an_unmeasurable_spectrum(monkeypatch):
    """`_have` only says ffmpeg was there a moment ago.

    If it is gone by the time the measurement runs, that is "cannot measure" (None,
    which the gate routes to review) — not an exception out of the quality gate.
    """
    from rekordboxaz import audio_quality as aq

    def gone(*_args, **_kwargs):
        raise FileNotFoundError(2, "No such file or directory", "ffmpeg")

    monkeypatch.setattr(aq, "_have", lambda t: True)
    monkeypatch.setattr(aq.subprocess, "run", gone)

    assert aq.measure_rolloff_hz("whatever.m4a") is None


def test_missing_ffmpeg_cannot_pass_automatic_quality_check(monkeypatch):
    from rekordboxaz import audio_quality as aq

    monkeypatch.setattr(aq, "probe_quality", lambda p: _q(bitrate=320_000))
    monkeypatch.setattr(aq, "_have", lambda tool: tool != "ffmpeg")
    result = aq.quality_gate("candidate.m4a", "original.m4a", enforce_bitrate_floor=False)
    assert not result.ok and "ffmpeg" in result.reason
    assert not aq.decodes_cleanly("candidate.m4a")[0]
