"""Check whether a longer recording contains the radio edit and new material.

A repeated radio edit can match the original fingerprint perfectly. To catch
that case, align the raw Chromaprint frames, then look for sections of the
candidate that cannot be explained by any contiguous run of the radio edit.
This also catches partial repeats and reordered sections. A periodic beat
alone is common in dance music and does not establish reuse.

At a Hamming distance of six bits per frame, the test recordings separate
cleanly. At eight bits even unrelated recordings can align well. Isolated
frame matches are common, so only runs of at least MIN_REUSE_RUN frames
count as reuse. That leaves a blind spot. Shuffled fragments shorter than
about 2.5 seconds can appear novel and pass this check.

The caller checks version lineage separately. Automatic replacement is off
by default. The comparison functions take frame sequences so unit tests can
exercise the decision logic without audio files or an fpcalc installation.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import numpy as np

# ── tunable thresholds (empirically calibrated; see module docstring) ────────
FP_BIT_THRESH = 6  # per-frame Hamming distance (of 32) to call a match
FP_ALIGN_CONFIRM = 0.70  # fraction of radio frames that must contiguously align
FP_ALIGN_REJECT = 0.45  # below this best alignment => different recording
EXTRA_MIN_MS = 60_000  # candidate must be at least this much longer (absolute)
EXTRA_MIN_FRAC = 0.20  # ...and at least this fraction of the radio length longer
EXTRA_MAX_RATIO = 2.5  # candidate longer than this x radio => likely a DJ mix or full album
NOVELTY_MIN_MS = 45_000  # candidate must contain at least this much novel content
MIN_REUSE_RUN = 20  # >= this many CONTIGUOUS matching frames (~2.5s) => reused radio
MIN_FRAMES = 16  # fewer frames than this => fingerprint too short to trust

# 16-bit popcount lookup -> vectorized 32-bit popcount over numpy uint32 arrays.
_POPCOUNT16 = np.array([bin(i).count("1") for i in range(1 << 16)], dtype=np.uint16)

#: A fingerprint: fpcalc's per-frame uint32 values, as a list or a numpy array.
Frames = Iterable[int] | np.ndarray


def _arr(frames: Frames) -> np.ndarray:
    return np.asarray(list(frames), dtype=np.uint32)


def _popcount32(x: np.ndarray) -> np.ndarray:
    x = x.astype(np.uint32)
    return np.asarray(_POPCOUNT16[x & 0xFFFF] + _POPCOUNT16[(x >> 16) & 0xFFFF], dtype=np.int32)


def popcount(x: int) -> int:
    return (x & 0xFFFFFFFF).bit_count()


def frame_distance(a: int, b: int) -> int:
    """Hamming distance between two 32-bit fingerprint frames."""
    return popcount(a ^ b)


def frames_match(a: int, b: int, bit_thresh: int = FP_BIT_THRESH) -> bool:
    return frame_distance(a, b) <= bit_thresh


def best_alignment(radio: Frames, cand: Frames, bit_thresh: int = FP_BIT_THRESH) -> tuple[int, float]:
    """Best contiguous placement of `radio` within `cand`. (-1, 0.0) if not containable."""
    r, c = _arr(radio), _arr(cand)
    n = len(r)
    if n == 0 or n > len(c):
        return -1, 0.0
    best_off, best = -1, 0.0
    for off in range(0, len(c) - n + 1):
        dist = _popcount32(r ^ c[off : off + n])
        s = float(np.count_nonzero(dist <= bit_thresh) / n)
        if s > best:
            best, best_off = s, off
    return best_off, best


def disjoint_alignment_count(radio: Frames, cand: Frames, min_score: float, bit_thresh: int = FP_BIT_THRESH) -> int:
    """Count NON-overlapping full placements of `radio` in `cand` scoring >= min_score.

    Cheap secondary loop check: a repeated radio edit aligns
    at >= 2 disjoint offsets. (The primary reuse check is novelty, below.)
    """
    r, c = _arr(radio), _arr(cand)
    n = len(r)
    if n == 0 or n > len(c):
        return 0
    count, last = 0, -(10**9)
    for off in range(0, len(c) - n + 1):
        dist = _popcount32(r ^ c[off : off + n])
        if (np.count_nonzero(dist <= bit_thresh) / n) >= min_score:
            if off - last >= n:  # non-overlapping with the last counted region
                count += 1
                last = off
    return count


def novel_frame_count(
    radio: Frames, cand: Frames, bit_thresh: int = FP_BIT_THRESH, min_run: int = MIN_REUSE_RUN
) -> int:
    """Count `cand` frames that are NOT reused radio audio.

    A candidate frame is "reused" iff it sits inside a CONTIGUOUS run of >= min_run
    frames that match a contiguous run of `radio` (i.e. a diagonal run in the
    radio×candidate match grid). This detects reused fragments of ANY length down
    to min_run — full loops, partial-loop tails, and reordered chunks.
    Requiring contiguous runs avoids isolated matches in the dense fingerprint
    space, where individual frames often match by chance. A long match is rare
    between unrelated recordings.

    Frames left uncovered are genuinely novel material; a repeated edit has almost none.
    Computed per diagonal so memory stays O(overlap), not O(n·m).
    """
    r, c = _arr(radio), _arr(cand)
    n, m = len(r), len(c)
    if n == 0 or m == 0:
        return m
    covered = np.zeros(m, dtype=bool)
    for off in range(-(n - 1), m):
        a, b = max(0, off), min(m, off + n)
        if b - a < min_run:
            continue
        match = (_popcount32(r[a - off : b - off] ^ c[a:b]) <= bit_thresh).astype(np.int8)
        if not match.any():
            continue
        # mark every contiguous matching run of length >= min_run as reused
        padded = np.concatenate(([0], match, [0]))
        diff = np.diff(padded)
        starts = np.flatnonzero(diff == 1)
        ends = np.flatnonzero(diff == -1)
        for s, e in zip(starts, ends, strict=False):
            if e - s >= min_run:
                covered[a + s : a + e] = True
    return int(np.count_nonzero(~covered))


NOT_FINGERPRINTED = "not-fingerprinted"  # no usable comparison ran — not the same as a weak one


@dataclass
class Verdict:
    """Result of the structural identity gate.

    `result` is one of "confirmed", "rejected", "uncertain" (a real comparison
    ran and was inconclusive — a human can settle it by ear) or
    "not-fingerprinted" (no usable comparison ran at all: no fpcalc, fpcalc
    failed, or the fingerprint was too short to compare). The two are kept apart
    because only the first can be approved by ear.
    """

    result: str  # "confirmed" | "rejected" | "uncertain" | "not-fingerprinted"
    reason: str
    align_score: float = 0.0
    align_offset: int = -1
    disjoint_matches: int = 0
    extra_ms: int = 0
    novel_ms: int = 0


def classify_structural(
    radio_fp: Frames,
    cand_fp: Frames,
    *,
    radio_ms: int,
    candidate_ms: int,
    bit_thresh: int = FP_BIT_THRESH,
    align_confirm: float = FP_ALIGN_CONFIRM,
    align_reject: float = FP_ALIGN_REJECT,
    extra_min_ms: int = EXTRA_MIN_MS,
    extra_min_frac: float = EXTRA_MIN_FRAC,
    extra_max_ratio: float = EXTRA_MAX_RATIO,
    novelty_min_ms: int = NOVELTY_MIN_MS,
) -> Verdict:
    """Decide whether `cand_fp` is a genuine extended of `radio_fp`.

    Durations are milliseconds of DECODED audio as the caller measured it; every
    caller in this package passes fpcalc's own reported stream duration, which
    is not silence-trimmed, so leading or trailing silence counts towards the
    length comparison.
    Novel content is estimated as the novel-frame FRACTION scaled by candidate_ms, so
    it tracks real wall-clock duration rather than the (ramp-up-skewed) frame
    count. Lineage is gated separately, upstream — this is corroboration.
    """
    if len(_arr(radio_fp)) < MIN_FRAMES or len(_arr(cand_fp)) < MIN_FRAMES:
        # Too few frames to compare at all: no verdict, rather than a weak one.
        return Verdict(NOT_FINGERPRINTED, "fingerprint too short or missing")
    if len(_arr(radio_fp)) > len(_arr(cand_fp)):
        return Verdict("rejected", "candidate shorter than target")

    offset, score = best_alignment(radio_fp, cand_fp, bit_thresh)
    n_disjoint = disjoint_alignment_count(radio_fp, cand_fp, align_confirm, bit_thresh)
    extra_ms = candidate_ms - radio_ms
    novel_frac = novel_frame_count(radio_fp, cand_fp, bit_thresh) / len(_arr(cand_fp))
    novel_ms = int(novel_frac * candidate_ms)
    relative_floor = max(extra_min_ms, int(extra_min_frac * radio_ms))
    upper_ms = int(extra_max_ratio * radio_ms)

    v = Verdict(
        result="uncertain",
        reason="",
        align_score=score,
        align_offset=offset,
        disjoint_matches=n_disjoint,
        extra_ms=extra_ms,
        novel_ms=novel_ms,
    )

    if score < align_reject:
        v.result, v.reason = "rejected", f"different recording (align {score:.2f} < {align_reject})"
    elif candidate_ms > upper_ms:
        v.result, v.reason = (
            "rejected",
            f"too long ({candidate_ms} ms > {extra_max_ratio}x radio) — likely DJ mix or full album",
        )
    elif extra_ms < relative_floor:
        v.result, v.reason = "rejected", f"not substantially longer (+{extra_ms} ms < {relative_floor})"
    elif n_disjoint >= 2:
        v.result, v.reason = "rejected", f"looped candidate ({n_disjoint} disjoint alignments)"
    elif novel_ms < novelty_min_ms:
        v.result, v.reason = "rejected", f"insufficient novel content (~{novel_ms} ms < {novelty_min_ms}) — loop/pad"
    elif score >= align_confirm:
        v.result, v.reason = "confirmed", f"radio aligns ({score:.2f}), ~{novel_ms} ms novel content"
    else:
        v.result, v.reason = "uncertain", f"borderline alignment {score:.2f}"
    return v


# ── fpcalc wrapper (thin, skip-if-missing) ──────────────────────────────────


def have_fpcalc() -> bool:
    return shutil.which("fpcalc") is not None


def _loudnorm_wav(path: str | Path) -> str | None:
    """Decode `path` to a loudness-normalized mono 44.1k WAV (EBU R128). Temp file path
    or None. Strips master/EQ/loudness differences so two MASTERS of the same recording
    fingerprint closer — without altering pitch/melody, so different songs still mismatch."""
    if shutil.which("ffmpeg") is None:
        return None
    fd, out = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(path),
             "-af", "loudnorm=I=-16:TP=-1.5:LRA=11", "-ar", "44100", "-ac", "1", out],
            capture_output=True,
            timeout=180,
            check=True,
        )  # fmt: skip
        return out
    # OSError too: ffmpeg was on PATH a moment ago, but may not be by now.
    except (subprocess.SubprocessError, OSError):
        try:
            os.unlink(out)
        except OSError:  # best effort: the temp file is this function's own litter
            pass
        return None


def raw_fingerprint(path: str | Path, normalize: bool = False) -> tuple[list[int], float] | None:
    """Return (raw uint32 fingerprint frames, fpcalc-reported duration secs).

    None when fpcalc is unavailable or fails. Callers treat None as "not
    fingerprinted" -> review queue, and a swap refuses such a row without
    --force. With normalize=True, loudness-normalizes the audio first
    (cross-master rescue).
    """
    if not have_fpcalc():
        return None
    src = str(path)
    tmp = None
    if normalize:
        tmp = _loudnorm_wav(path)
        if tmp is None:
            return None
        src = tmp
    try:
        # -length 0 = fingerprint the WHOLE file. fpcalc defaults to the first 120s,
        # which silently truncates every real track (a 7-min extended -> 120s of
        # frames) so a radio excerpt past 0:120 can't align -> false "different
        # recording". The whole-stream fingerprint is the entire premise of the gate.
        out = subprocess.run(
            ["fpcalc", "-raw", "-json", "-length", "0", src],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=True,
        ).stdout
        data = json.loads(out)
        return [int(x) for x in data["fingerprint"]], float(data["duration"])
    except (subprocess.SubprocessError, json.JSONDecodeError, KeyError, ValueError, OSError):
        return None
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:  # best effort: a leftover temp WAV is the OS's to reap
                pass
