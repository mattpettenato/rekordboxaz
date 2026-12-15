"""Quality gate — runs BEFORE the identity fingerprint.

A too-degraded source yields a misleading fingerprint, so quality is checked
first. Four concerns:

* **Floor** — reject sources below a minimum (lossy < 256 kbps, or sub-44.1 kHz).
* **Upscale detection** — reported bitrate is a bad proxy: a lossy file
  re-encoded to a higher bitrate still has a low spectral ceiling. We measure
  the actual spectral rolloff (numpy FFT over decoded audio) and reject a file
  that *claims* high quality but rolls off well below ~16 kHz.
* **Integrity** — the file decodes from end to end with no ffmpeg errors, so a
  truncated or corrupt candidate fails. Verified before the old file is ever
  quarantined. Silence is NOT checked: a file of pure silence that decodes
  cleanly passes this gate (the identity fingerprint is what catches it).
* **Relative downgrade** — never silently trade a clean 320k/lossless radio edit
  for a lower-quality extended. A measured downgrade routes to review (a DJ may
  accept length-over-fidelity, but only explicitly), never auto.

Pure logic (floor / downgrade / rolloff / upscale heuristic) is unit-testable
without audio; ffprobe/ffmpeg measurement degrades to None when the binaries or
a stream are unreadable, which the caller treats as "cannot confirm" → review.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import numpy as np

MIN_BITRATE = 256_000  # lossy floor (bits/sec)
MIN_SAMPLE_RATE = 44_100
SPECTRAL_MIN_HZ = 16_000  # a high-bitrate file rolling off below this is suspect
DOWNGRADE_BITRATE_TOL = 0.90  # candidate below this x current bitrate = downgrade
ROLLOFF_ENERGY = 0.985  # cumulative-energy fraction defining the rolloff frequency
ROLLOFF_SECONDS = 30  # how much audio to analyse for the rolloff

LOSSLESS_CODECS = {"flac", "alac", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le", "wav"}


@dataclass
class QualityInfo:
    codec: str
    bitrate_bps: int
    sample_rate: int
    duration_s: float
    lossless: bool


@dataclass
class QualityResult:
    ok: bool
    reason: str
    info: QualityInfo | None = None
    rolloff_hz: float | None = None
    downgrade: bool = False


# ── pure logic ──────────────────────────────────────────────────────────────


def meets_floor(q: QualityInfo, enforce_bitrate: bool = True) -> tuple[bool, str]:
    if q.sample_rate < MIN_SAMPLE_RATE:
        return False, f"sample rate {q.sample_rate} < {MIN_SAMPLE_RATE}"
    # enforce_bitrate=False: the swap path judges quality RELATIVE to the file being
    # replaced (is_downgrade), not an absolute floor, so a 128k candidate may replace a
    # 128k short version while a 320k -> 128k swap still routes to review. The
    # sample-rate floor, upscale detection and downgrade guard still apply.
    if enforce_bitrate and not q.lossless and q.bitrate_bps < MIN_BITRATE:
        return False, f"bitrate {q.bitrate_bps} < {MIN_BITRATE}"
    return True, "ok"


def is_downgrade(current: QualityInfo, candidate: QualityInfo) -> bool:
    """True if `candidate` is meaningfully lower quality than `current`."""
    if current.lossless and not candidate.lossless:
        return True
    if candidate.sample_rate < current.sample_rate:
        return True
    if not current.lossless and not candidate.lossless:
        return candidate.bitrate_bps < current.bitrate_bps * DOWNGRADE_BITRATE_TOL
    return False


def spectral_rolloff_hz(
    samples: Iterable[float] | np.ndarray, sample_rate: int, energy: float = ROLLOFF_ENERGY
) -> float:
    """Frequency below which `energy` fraction of the spectral power lies."""
    s = np.asarray(samples, dtype=np.float64)
    if s.size < 2:
        return 0.0
    spectrum = np.abs(np.fft.rfft(s * np.hanning(s.size)))
    power = spectrum**2
    total = float(power.sum())
    if total <= 0:
        return 0.0
    cumulative = np.cumsum(power)
    idx = int(np.searchsorted(cumulative, energy * total))
    freqs = np.fft.rfftfreq(s.size, d=1.0 / sample_rate)
    return float(freqs[min(idx, len(freqs) - 1)])


def looks_upscaled(q: QualityInfo, rolloff_hz: float | None) -> bool:
    """Flag a high reported bitrate paired with a low spectral ceiling."""
    if rolloff_hz is None:
        return False
    claims_high = q.lossless or q.bitrate_bps >= MIN_BITRATE
    return claims_high and rolloff_hz < SPECTRAL_MIN_HZ


# ── ffprobe / ffmpeg measurement (skip-if-missing) ──────────────────────────


def _have(tool: str) -> bool:
    return shutil.which(tool) is not None


def probe_quality(path: str | Path) -> QualityInfo | None:
    if not _have("ffprobe"):
        return None
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(path)],
            capture_output=True,
            encoding="utf-8",  # Windows default (cp1252) raises UnicodeDecodeError on unicode tags
            errors="replace",
            timeout=60,
            check=True,
        ).stdout
        data = json.loads(out)
        astream = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)
        if astream is None:
            return None
        codec = (astream.get("codec_name") or "").lower()
        sample_rate = int(astream.get("sample_rate") or 0)
        duration_s = float(data.get("format", {}).get("duration") or astream.get("duration") or 0.0)
        bitrate = astream.get("bit_rate") or data.get("format", {}).get("bit_rate") or 0
        bitrate_bps = int(bitrate)
        lossless = codec in LOSSLESS_CODECS
        return QualityInfo(codec, bitrate_bps, sample_rate, duration_s, lossless)
    except (subprocess.SubprocessError, json.JSONDecodeError, KeyError, ValueError, StopIteration, OSError):
        return None


def measure_rolloff_hz(
    path: str | Path, seconds: int = ROLLOFF_SECONDS, sample_rate: int = 44_100, start_s: float = 0.0
) -> float | None:
    """Decode `seconds` of mono audio (from `start_s`) and measure the spectral
    rolloff. Seeking into the track avoids judging a genuine extended mix by a
    quiet/ambient intro, which would otherwise look like a low-bandwidth upscale."""
    if not _have("ffmpeg"):
        return None
    try:
        seek = ["-ss", str(start_s)] if start_s > 0 else []
        raw = subprocess.run(
            [
                "ffmpeg",
                "-loglevel",
                "error",
                *seek,
                "-i",
                str(path),
                "-t",
                str(seconds),
                "-ac",
                "1",
                "-ar",
                str(sample_rate),
                "-f",
                "f32le",
                "-",
            ],
            capture_output=True,
            timeout=120,
            check=True,
        ).stdout
        samples = np.frombuffer(raw, dtype=np.float32)
        if samples.size < sample_rate:  # need at least ~1s
            return None
        return spectral_rolloff_hz(samples, sample_rate)
    # OSError too: `_have` checked a moment ago, so ffmpeg can still be gone by the
    # time this runs. An unmeasurable spectrum is None, which the gate routes to review.
    except (subprocess.SubprocessError, ValueError, OSError):
        return None


def decodes_cleanly(path: str | Path) -> tuple[bool, str]:
    """Verify the file decodes from end to end without ffmpeg errors.

    An integrity check only — it says nothing about the content, silence
    included. Missing ffmpeg means integrity cannot be verified.
    """
    if not _have("ffmpeg"):
        return False, "ffmpeg unavailable"
    try:
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(path), "-f", "null", "-"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        if proc.returncode != 0 or proc.stderr.strip():
            return False, f"decode errors: {proc.stderr.strip()[:200]}"
        return True, "ok"
    except (subprocess.SubprocessError, OSError) as e:
        return False, f"decode failed: {e}"


def quality_gate(
    candidate_path: str | Path, current_path: str | Path | None = None, *, enforce_bitrate_floor: bool = True
) -> QualityResult:
    """Full quality gate for a candidate file, optionally against the current file.

    enforce_bitrate_floor=False (the swap path): drop the absolute bitrate floor and
    judge bitrate RELATIVE to current_path via the downgrade guard, so a 128k extended
    can replace a 128k short version (a length win at equal fidelity) while a
    320k -> 128k swap still routes to review. Sample-rate floor, integrity and upscale
    detection are unaffected.
    """
    qc = probe_quality(candidate_path)
    if qc is None:
        return QualityResult(False, "could not probe candidate")

    ok, reason = meets_floor(qc, enforce_bitrate=enforce_bitrate_floor)
    if not ok:
        return QualityResult(False, f"below quality floor: {reason}", info=qc)

    if not _have("ffmpeg"):
        return QualityResult(False, "ffmpeg unavailable (review)", info=qc, downgrade=True)
    clean, creason = decodes_cleanly(candidate_path)
    if not clean:
        return QualityResult(False, f"integrity: {creason}", info=qc)

    # Analyse a mid-section (~35% in), not the (possibly quiet/ambient) intro of
    # an extended; ffmpeg simply reads fewer seconds if that runs near the end.
    start_s = max(0.0, qc.duration_s * 0.35) if qc.duration_s else 0.0
    rolloff = measure_rolloff_hz(candidate_path, start_s=start_s)
    # Fail SAFE: if we have ffmpeg but couldn't measure the spectrum (truncated
    # pipe, decode error), we can't confirm the file isn't an upscale -> route to
    # review (never auto), per the module's None -> review contract.
    if rolloff is None:
        return QualityResult(False, "could not measure spectrum (review)", info=qc, downgrade=True)
    if looks_upscaled(qc, rolloff):
        return QualityResult(
            False, f"likely upscale: rolloff {rolloff:.0f} Hz < {SPECTRAL_MIN_HZ}", info=qc, rolloff_hz=rolloff
        )

    if current_path is not None:
        qcur = probe_quality(current_path)
        if qcur is None:
            return QualityResult(False, "could not probe current file (review)", info=qc, downgrade=True)
        if is_downgrade(qcur, qc):
            return QualityResult(
                False, "quality downgrade vs current file", info=qc, rolloff_hz=rolloff, downgrade=True
            )

    return QualityResult(True, "ok", info=qc, rolloff_hz=rolloff)
