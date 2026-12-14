"""Real-audio integration tests for the quality gate.

Proves the ffprobe/ffmpeg/numpy measurement path: probing, the clean-file pass,
and crucially a REAL upscale — audio encoded at a low bitrate (low spectral
ceiling) then re-encoded to a high bitrate, so the reported bitrate lies but the
rolloff exposes it. Skipped when ffmpeg/ffprobe are unavailable.
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from rekordboxaz.audio_quality import measure_rolloff_hz, probe_quality, quality_gate

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="needs ffmpeg + ffprobe",
)


def _noise_wav(path, dur=6.0):
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"anoisesrc=color=white:seed=5:duration={dur}:amplitude=0.5",
            "-ar",
            "44100",
            str(path),
        ],
        check=True,
    )


def _encode(src, dst, bitrate):
    # libmp3lame honors CBR -b:a (native aac is VBR-ish and won't hit the target
    # on noise), so reported bitrate is reliable -- and 128k->320k mp3 is the
    # real-world upscale scenario anyway.
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-i", str(src), "-c:a", "libmp3lame", "-b:a", bitrate, str(dst)],
        check=True,
    )


def test_probe_reads_stream(tmp_path):
    wav = tmp_path / "a.wav"
    _noise_wav(wav)
    q = probe_quality(wav)
    assert q is not None
    assert q.sample_rate == 44_100
    assert q.lossless  # wav/pcm


def test_clean_lossless_passes(tmp_path):
    wav = tmp_path / "a.wav"
    _noise_wav(wav)
    res = quality_gate(wav)
    assert res.ok, res


def test_real_upscale_is_rejected(tmp_path):
    # full-band noise -> encode at a low bitrate (cuts highs) -> re-encode high.
    # Reported bitrate is now high, but the spectral ceiling stays low.
    wav = tmp_path / "src.wav"
    _noise_wav(wav)
    low = tmp_path / "low.mp3"
    upscaled = tmp_path / "upscaled.mp3"
    _encode(wav, low, "32k")
    _encode(low, upscaled, "256k")

    rolloff = measure_rolloff_hz(upscaled)
    assert rolloff is not None and rolloff < 16_000, f"expected low ceiling, got {rolloff}"
    res = quality_gate(upscaled)
    assert not res.ok
    assert "upscale" in res.reason.lower()


def test_downgrade_routes_to_review(tmp_path):
    wav = tmp_path / "src.wav"
    _noise_wav(wav)
    hi = tmp_path / "hi.mp3"
    lo = tmp_path / "lo.mp3"
    _encode(wav, hi, "320k")
    _encode(wav, lo, "256k")

    # candidate (256k) vs current (320k): meaningful drop -> downgrade, not auto
    res = quality_gate(lo, current_path=hi)
    assert not res.ok
    assert res.downgrade
