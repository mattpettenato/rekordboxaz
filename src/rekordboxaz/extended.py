"""Replace short versions in the library with fuller ones.

Five stages, each a separate command:

1. **audit** — scan the library for files that look like a short version: a
   reliable title token ("Radio Edit", '7" Edit'), or, with `--by-duration`,
   meaningfully shorter than the full length Beatport lists for that track.
   Suspects go into a queue database.
2. **find** — for each suspect, ask Beatport which fuller versions exist in the
   same lineage, look for one of them in the candidates folder, and run the
   quality and identity gates over it. The result is a verdict per suspect.
3. **review** — list the queue and approve or reject rows by hand.
4. **apply** — re-run the gates and, for eligible rows, swap the file via
   `swap_engine`. `apply` swaps the rows a human approved; `--auto` also swaps
   rows where every gate passed, which always means a confirmed fingerprint. A
   swap needs a real fingerprint verdict: confirmed, or borderline
   ("uncertain") on a row a human approved by ear. A rejected verdict, or a row
   nothing could be fingerprinted on ("not-fingerprinted": no `fpcalc`, fpcalc
   failed, fingerprint too short), is refused unless `--force`.
5. **restore** — undo a swap, by its id, from the record the swap left behind
   (`swap_engine.restore_swap`).

Candidates come only from the local candidates folder
(`REKORDBOXAZ_CANDIDATES_DIR`): a file the user put there is copied into a
staging directory and then has to pass the same gates as anything else. A local
file is a candidate, not a bypass.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict, cast

# The two gates are called through their modules, not imported by name: both shell
# out to ffmpeg/fpcalc, and a test substitutes them where they are defined.
from . import audio_identity, audio_quality
from .audio_identity import NOT_FINGERPRINTED, Verdict
from .audio_quality import QualityResult
from .beatport import (
    DEFAULT_WORKERS,
    VersionInfo,
    access_token,
    extended_versions_for_lineage,
    lookup_track_versions,
)
from .config import STAGING_DIRNAME
from .library import genre_from_organized_path, iter_audio_files, iter_organized_audio_files
from .normalize import normalize_track
from .swap_engine import SwapResult, execute_swap, sha256_file
from .tags import read_isrc, read_tags

log = logging.getLogger(__name__)

SHORT_RATIO = 0.80  # a file shorter than this x a known full length is a suspect
TIER_A_TOLERANCE_MS = 8_000  # within this of the Beatport full length = tier A
MAX_CANDIDATES = 3  # gates run on at most this many candidates per suspect

# Reliably-short version tokens. Deliberately not "Single Version"/"Album Version"
# (often the full cut), and never "Original"/"Extended".
_SHORT_TOKENS = re.compile(r"\b(radio\s+(edit|mix|version)|7[\"”]?\s*edit|short\s+edit)\b", re.IGNORECASE)

# Not a single at all, so never a suspect. Phrased to avoid matching the legitimate
# "Extended Mix" / "Original Mix" (a bare "mix" is deliberately excluded).
_NOISE_TOKENS = re.compile(
    r"\b(live\s+at|live|dj\s+set|dj\s+mix|megamix|continuous\s+mix|mashup|bootleg|"
    r"acapella|instrumental|nightcore|slowed|sped\s*up|lyrics?|remaster(ed)?|"
    r"podcast|boiler\s+room|essential\s+mix)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TrackMeta:
    path: str
    artist: str
    title: str
    version_tag: str | None
    duration_ms: int


@dataclass(frozen=True)
class Suspect:
    path: str
    artist: str
    title: str
    version_tag: str | None
    duration_ms: int
    reason: str
    confidence: str  # "high" | "low"


def is_radio_edit(text: str | None) -> bool:
    return bool(_SHORT_TOKENS.search(text or ""))


def is_noise(text: str | None) -> bool:
    return bool(_NOISE_TOKENS.search(text or ""))


def evaluate_track(meta: TrackMeta, canonical_ms: int | None = None) -> Suspect | None:
    """Whether one library track is a short-version suspect.

    Flags a reliable short-version title token, or being meaningfully shorter
    than a KNOWN full length. A bare duration with no reference length is never
    flagged, since track lengths vary by genre. Noise is excluded.
    """
    text = f"{meta.version_tag or ''} {meta.title or ''}"
    if is_noise(text):
        return None
    if is_radio_edit(meta.version_tag) or is_radio_edit(meta.title):
        return _suspect(meta, "short-version title token", "high")
    if canonical_ms and meta.duration_ms and meta.duration_ms <= canonical_ms * SHORT_RATIO:
        reason = f"shorter than the Beatport full length ({meta.duration_ms // 1000}s vs {canonical_ms // 1000}s)"
        return _suspect(meta, reason, "high")
    return None


def _suspect(meta: TrackMeta, reason: str, confidence: str) -> Suspect:
    return Suspect(meta.path, meta.artist, meta.title, meta.version_tag, meta.duration_ms, reason, confidence)


def scan_suspects(metas: list[TrackMeta], canonicals: dict[str, int] | None = None) -> list[Suspect]:
    """Evaluate many tracks and keep only the suspects."""
    canonicals = canonicals or {}
    return [s for s in (evaluate_track(m, canonicals.get(m.path)) for m in metas) if s is not None]


# ── queue database ──────────────────────────────────────────────────────────

_SCHEMA = """
CREATE TABLE IF NOT EXISTS queue (
    path           TEXT PRIMARY KEY,
    artist         TEXT,
    title          TEXT,
    version_tag    TEXT,
    duration_ms    INTEGER,
    reason         TEXT,
    confidence     TEXT,
    status         TEXT DEFAULT 'pending',
    tier           TEXT,
    candidate_ms   INTEGER,
    identity       TEXT,
    quality        TEXT,
    lineage_ok     INTEGER,
    evidence       TEXT,
    updated_at     REAL
);
"""


class QueueRow(TypedDict):
    """One row of the queue table, as `list_queue` hands it on.

    Everything after `status` is filled in by `find` and so is None until then.
    `evidence` is the JSON blob `find` stored: the candidate's staged path, its
    source label, the Beatport target length and mix name, and the routing note.
    """

    path: str
    artist: str
    title: str
    version_tag: str | None
    duration_ms: int
    reason: str
    confidence: str
    status: str
    tier: str | None
    candidate_ms: int | None
    identity: str | None
    quality: str | None
    lineage_ok: int | None
    evidence: str | None
    updated_at: float


def get_db(path: str | Path) -> sqlite3.Connection:
    db = sqlite3.connect(str(path))
    db.row_factory = sqlite3.Row
    db.executescript(_SCHEMA)
    db.commit()
    return db


def enqueue_suspect(db: sqlite3.Connection, suspect: Suspect) -> None:
    """Insert a suspect as pending. Idempotent on path, so re-auditing is safe."""
    db.execute(
        """INSERT INTO queue (path, artist, title, version_tag, duration_ms, reason, confidence, status, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
           ON CONFLICT(path) DO UPDATE SET
             reason=excluded.reason, confidence=excluded.confidence, updated_at=excluded.updated_at""",
        (
            suspect.path,
            suspect.artist,
            suspect.title,
            suspect.version_tag,
            suspect.duration_ms,
            suspect.reason,
            suspect.confidence,
            time.time(),
        ),
    )
    db.commit()


def list_queue(db: sqlite3.Connection, status: str | None = None) -> list[QueueRow]:
    """The queue, or just the rows with one status, highest-confidence first."""
    if status is None:
        rows = db.execute("SELECT * FROM queue ORDER BY confidence DESC, title").fetchall()
    else:
        rows = db.execute("SELECT * FROM queue WHERE status = ? ORDER BY confidence DESC, title", (status,)).fetchall()
    # sqlite hands back untyped rows; the table above is the shape QueueRow describes.
    return [cast(QueueRow, dict(row)) for row in rows]


def set_status(db: sqlite3.Connection, path: str, status: str) -> None:
    cursor = db.execute("UPDATE queue SET status = ?, updated_at = ? WHERE path = ?", (status, time.time(), path))
    db.commit()
    if not cursor.rowcount:
        raise ValueError(f"no queue entry for {path}")


# ── candidate routing ───────────────────────────────────────────────────────
# The decision that gates the destructive swap. Auto-eligible only when ALL of:
# tier A length, identity confirmed, quality pass with no downgrade, and lineage
# confirmed. Anything short of that goes to manual review; nothing is dropped
# silently.


def candidate_tier(candidate_ms: int, target_ms: int, *, has_beatport_anchor: bool) -> str:
    """ "A" within tolerance of the Beatport full length, otherwise "B".

    Without a Beatport anchor there is no length to judge against, so the result
    is always "B" — review only, never automatic.
    """
    if not has_beatport_anchor:
        return "B"
    return "A" if abs(candidate_ms - target_ms) <= TIER_A_TOLERANCE_MS else "B"


def classify_candidate(
    *, identity: str, quality_ok: bool, quality_downgrade: bool, lineage_ok: bool, tier: str
) -> tuple[str, str]:
    """Map gate results to a verdict: "auto" | "review" | "rejected" | "none".

    Order matters: hard rejections first, then the reasons a row must go to a
    human, then the all-clear. "auto" means eligible for `--auto`; such a row
    still waits in the queue unless `--auto` is passed.
    """
    if tier == "D":
        return "none", "no fuller counterpart found"
    if identity == "rejected":
        return "rejected", "identity gate rejected (wrong recording / loop)"
    if not quality_ok and not quality_downgrade:
        return "rejected", "quality gate failed (floor/upscale/integrity)"
    if not lineage_ok:
        return "review", "lineage not positively confirmed"
    if identity == NOT_FINGERPRINTED:
        return "review", "no fingerprint comparison ran (fpcalc missing or failed)"
    if identity == "uncertain":
        return "review", "identity uncertain (borderline alignment) — settle it by ear"
    if quality_downgrade:
        return "review", "quality downgrade vs current file"
    if tier == "A" and identity == "confirmed" and quality_ok and lineage_ok:
        return "auto", "all gates pass (tier A)"
    return "review", "tier B or incomplete evidence"


# ── library metadata ────────────────────────────────────────────────────────


def read_track_meta(path: str | Path) -> TrackMeta:
    """Artist / title / version / duration for one file."""
    meta = read_tags(Path(path))
    version_tag = normalize_track(meta.artist, meta.title).version_tag
    return TrackMeta(
        path=str(meta.path),
        artist=meta.artist,
        title=meta.title,
        version_tag=version_tag,
        duration_ms=meta.duration_ms,
    )


def _canonical_ms_from_versions(versions: list[VersionInfo], version_tag: str | None) -> int:
    """The track's full length: the longest in-lineage non-short version, or 0."""
    in_lineage = extended_versions_for_lineage(versions, version_tag, include_non_extended=True)
    return max((v.length_ms for v in in_lineage), default=0)


def beatport_canonicals(metas: list[TrackMeta], workers: int = DEFAULT_WORKERS) -> dict[str, int]:
    """{path: full length in ms} from Beatport, in parallel.

    Lets the audit flag UNLABELLED short versions — a modern streaming cut
    titled just "Track Name" — by comparing the file's length to the full
    length. Hits the network; misses are skipped.
    """
    token = access_token()

    def one(meta: TrackMeta) -> int:
        base = normalize_track(meta.artist, meta.title).base_title or meta.title
        return _canonical_ms_from_versions(lookup_track_versions(meta.artist, base, None, token), meta.version_tag)

    out: dict[str, int] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(one, meta): meta for meta in metas}
        for future in as_completed(futures):
            try:
                length_ms = future.result()
            # Boundary: one lookup of many. A track Beatport cannot answer for is
            # simply not flagged by duration, so log it and keep the rest.
            except Exception:
                log.warning("Beatport length lookup failed for %s", futures[future].path, exc_info=True)
                length_ms = 0
            if length_ms:
                out[futures[future].path] = length_ms
    return out


def audit_library(
    db: sqlite3.Connection, root: str | Path, canonicals: dict[str, int] | None = None, by_duration: bool = False
) -> int:
    """Flag short-version suspects under `root` and queue them. Returns the count.

    `by_duration` additionally fetches each track's full length from Beatport and
    flags files meaningfully shorter than it, catching unlabelled short versions
    the title-token pass misses. Slower, and needs a Beatport token.
    """
    metas = [read_track_meta(path) for path in iter_organized_audio_files(Path(root))]
    if by_duration and canonicals is None:
        canonicals = beatport_canonicals(metas)
    suspects = scan_suspects(metas, canonicals)
    for suspect in suspects:
        enqueue_suspect(db, suspect)
    return len(suspects)


# ── gate wiring ─────────────────────────────────────────────────────────────


def _store_candidate(
    db: sqlite3.Connection,
    path: str,
    *,
    tier: str,
    status: str,
    candidate_ms: int | None,
    identity: str,
    quality: str,
    lineage_ok: bool,
    evidence: dict[str, Any],
) -> None:
    db.execute(
        """UPDATE queue SET tier=?, status=?, candidate_ms=?, identity=?, quality=?,
               lineage_ok=?, evidence=?, updated_at=? WHERE path=?""",
        (tier, status, candidate_ms, identity, quality, int(lineage_ok), json.dumps(evidence), time.time(), path),
    )
    db.commit()


_VERDICT_TO_STATUS = {"auto": "found", "review": "review", "rejected": "rejected", "none": "rejected"}
_VERDICT_RANK = {"none": 0, "rejected": 1, "review": 2, "auto": 3}


#: Injection points. `find_candidate` and `apply_row` take these so a test can run
#: the routing rules without Beatport, ffmpeg or fpcalc.
VersionsFn = Callable[[str, str, str | None], list[VersionInfo]]
QualityFn = Callable[[str | Path, str | Path], QualityResult]
IdentityFn = Callable[[str | Path, str | Path], Verdict]
SwapFn = Callable[..., SwapResult]
#: Yields (staged path, candidate duration ms, source label) per candidate found.
ResolveManyFn = Callable[[str, str, VersionInfo], Iterator[tuple[str, int, str]]]


def _default_versions_fn(artist: str, title: str, isrc: str | None) -> list[VersionInfo]:
    return lookup_track_versions(artist, title, isrc)


def _default_quality_fn(candidate_path: str | Path, current_path: str | Path) -> QualityResult:
    # Judge bitrate relative to the file being replaced rather than against an
    # absolute floor: a 128k fuller version still beats a 128k short version.
    return audio_quality.quality_gate(candidate_path, current_path, enforce_bitrate_floor=False)


def _default_identity_fn(old_path: str | Path, candidate_path: str | Path) -> Verdict:
    """The structural fingerprint verdict for one candidate.

    Durations come from fpcalc's own decoded-stream length, NOT a
    silence-trimmed measurement: leading or trailing silence therefore counts
    towards the length comparison. The novelty check measures reuse across
    fingerprint frames. When no comparison can be run at all the verdict is
    "not-fingerprinted", which a swap refuses without --force — as opposed to
    "uncertain", which a human may settle by ear.
    """
    if not audio_identity.have_fpcalc():
        return Verdict(NOT_FINGERPRINTED, "fpcalc is not installed")
    old_fp = audio_identity.raw_fingerprint(old_path)
    cand_fp = audio_identity.raw_fingerprint(candidate_path)
    if old_fp is None or cand_fp is None:
        return Verdict(NOT_FINGERPRINTED, "fpcalc could not fingerprint one of the files")
    verdict = audio_identity.classify_structural(
        old_fp[0], cand_fp[0], radio_ms=int(old_fp[1] * 1000), candidate_ms=int(cand_fp[1] * 1000)
    )
    # A genuine fuller version on a different master/EQ correlates weakly on raw
    # fingerprints (-> uncertain). Retry on loudness-normalized fingerprints, which strip
    # the master difference. Apply the same thresholds to the normalized pair.
    if verdict.result == "uncertain":
        old_norm = audio_identity.raw_fingerprint(old_path, normalize=True)
        cand_norm = audio_identity.raw_fingerprint(candidate_path, normalize=True)
        if old_norm and cand_norm:
            retry = audio_identity.classify_structural(
                old_norm[0],
                cand_norm[0],
                radio_ms=int(old_norm[1] * 1000),
                candidate_ms=int(cand_norm[1] * 1000),
            )
            if retry.result == "confirmed":
                retry.reason = f"confirmed after loudness-normalization ({retry.reason})"
                return retry
    return verdict


@dataclass(frozen=True)
class GateVerdict:
    """What the two file-level gates say about one (current file, candidate) pair."""

    quality: QualityResult
    identity: Verdict


def gate_pair(current_path: str | Path, candidate_path: str | Path) -> GateVerdict:
    """Run the quality and acoustic-identity gates on one pair of files.

    Both checks run so the caller can inspect each result. Only find_candidate
    checks the Beatport lineage.
    """
    return GateVerdict(
        quality=_default_quality_fn(candidate_path, current_path),
        identity=_default_identity_fn(current_path, candidate_path),
    )


# ── candidates folder ───────────────────────────────────────────────────────


def _local_candidate(
    metas: list[TrackMeta], want_norm_key: str, target_ms: int, tol_ms: int = TIER_A_TOLERANCE_MS
) -> TrackMeta | None:
    """First meta matching `want_norm_key` whose duration is within tolerance of `target_ms`.

    Requiring the full length, not just the title, is what keeps this from
    matching a short version sitting next to the one we want.
    """
    for meta in metas:
        if normalize_track(meta.artist, meta.title).norm_key != want_norm_key:
            continue
        if meta.duration_ms and target_ms and abs(meta.duration_ms - target_ms) <= tol_ms:
            return meta
    return None


def resolve_local(
    artist: str, title: str, target: VersionInfo, candidates_dir: Path | None, staging_dir: Path
) -> tuple[str, int, str] | None:
    """Look for `target` in the candidates folder.

    Returns (staged path, candidate duration ms, source label), or None when the
    folder is unset, missing, or holds nothing that matches. The file is COPIED
    into `staging_dir`; the candidates folder is never modified.
    """
    if candidates_dir is None or not Path(candidates_dir).is_dir():
        return None
    want = normalize_track(artist, title).norm_key
    metas: list[TrackMeta] = []
    paths: dict[str, Path] = {}
    for path in iter_audio_files(Path(candidates_dir)):
        meta = read_track_meta(path)
        metas.append(meta)
        paths[meta.path] = path
    hit = _local_candidate(metas, want, target.length_ms)
    if hit is None:
        return None
    source = paths[hit.path]
    staging_dir = Path(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=staging_dir, prefix="local_", suffix=source.suffix, delete=False) as dest:
        staged = Path(dest.name)
        try:
            with source.open("rb") as audio:
                shutil.copyfileobj(audio, dest)
        except OSError:
            dest.close()
            staged.unlink(missing_ok=True)
            raise
    return (str(staged), hit.duration_ms, f"local:{source.name}")


def local_candidate_resolver(candidates_dir: Path | None, staging_dir: Path) -> ResolveManyFn:
    """A `resolve_many_fn` that offers the candidates folder's match, if any."""

    def resolve(artist: str, title: str, target: VersionInfo) -> Iterator[tuple[str, int, str]]:
        hit = resolve_local(artist, title, target, candidates_dir, staging_dir)
        if hit:
            yield hit

    return resolve


def staging_dir_for(root: Path) -> Path:
    staging = Path(root).resolve() / STAGING_DIRNAME
    if staging.resolve() != staging:
        raise ValueError(f"staging directory must not be redirected: {staging}")
    return staging


# ── find + apply ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _GatedCandidate:
    """One candidate file after the gates ran, as `find_candidate` ranks them."""

    tier: str
    candidate_ms: int
    lineage_ok: bool
    url: str  # where the file came from, e.g. "local:<filename>"
    staged_path: str
    staged_sha256: str | None
    target_ms: int  # the Beatport full length this was judged against
    mix_name: str
    verdict: str
    identity: str
    identity_reason: str
    quality: str
    note: str


def _playlist_base(path: Path) -> Path | None:
    for parent in path.parents:
        if parent.name == "organized":
            return parent.parent
    return None


def find_candidate(
    db: sqlite3.Connection,
    row: QueueRow,
    *,
    resolve_many_fn: ResolveManyFn,
    versions_fn: VersionsFn = _default_versions_fn,
    quality_fn: QualityFn = _default_quality_fn,
    identity_fn: IdentityFn = _default_identity_fn,
) -> str:
    """Resolve and gate fuller counterparts for one suspect; store the best verdict.

    Runs the gates on up to `MAX_CANDIDATES` candidates, stopping at the first
    that passes everything and keeping the best verdict seen otherwise. A
    candidate whose embedded ISRC differs from Beatport's is vetoed without
    fingerprinting. The identity gate itself is untouched: more candidates give
    it more chances, never a lower bar.
    """
    artist, title, version_tag = row["artist"], row["title"], row["version_tag"]
    # Beatport's name filter matches the base track name, not "Title (Radio Edit)",
    # so query with the version-stripped title or every lookup misses.
    base_title = normalize_track(artist, title).base_title or title
    versions = versions_fn(artist, base_title, None)
    # Accept the fullest in-lineage version even when it is not literally named
    # "Extended": house and techno full versions are often "Original Mix" or
    # "<X> Remix". The gates below are the backstop.
    in_lineage = extended_versions_for_lineage(versions, version_tag, include_non_extended=True)
    if not in_lineage:
        _store_candidate(
            db,
            row["path"],
            tier="D",
            status="rejected",
            candidate_ms=None,
            identity="",
            quality="",
            lineage_ok=False,
            evidence={"note": "no fuller counterpart"},
        )
        return "none"

    ambiguous = len(in_lineage) > 1  # more than one plausible full version -> review
    target = max(in_lineage, key=lambda v: v.length_ms)  # the longest is the fullest
    lineage_ok = not ambiguous

    best: _GatedCandidate | None = None
    checked = 0
    for staged, candidate_ms, source in resolve_many_fn(artist, base_title, target):
        checked += 1
        tier = candidate_tier(candidate_ms, target.length_ms, has_beatport_anchor=True)
        # A candidate whose ISRC differs from Beatport's is the wrong recording;
        # reject it without fingerprinting. Only fires when both are present.
        digest = sha256_file(staged) if Path(staged).is_file() else None
        candidate_isrc = read_isrc(Path(staged))
        if target.isrc and candidate_isrc and candidate_isrc.upper() != target.isrc.upper():
            verdict, note = "rejected", "ISRC mismatch vs Beatport"
            identity_result, identity_reason, quality_text = "", "", "isrc mismatch"
        else:
            quality = quality_fn(staged, row["path"])
            identity = identity_fn(row["path"], staged)
            verdict, note = classify_candidate(
                identity=identity.result,
                quality_ok=quality.ok,
                quality_downgrade=quality.downgrade,
                lineage_ok=lineage_ok,
                tier=tier,
            )
            if quality.downgrade and verdict == "review":
                note = quality.reason
            identity_result, identity_reason = identity.result, identity.reason
            quality_text = "ok" if quality.ok else quality.reason
        candidate = _GatedCandidate(
            tier=tier,
            candidate_ms=candidate_ms,
            lineage_ok=lineage_ok,
            url=source,
            staged_path=staged,
            staged_sha256=digest,
            target_ms=target.length_ms,
            mix_name=target.mix_name,
            verdict=verdict,
            identity=identity_result,
            identity_reason=identity_reason,
            quality=quality_text,
            note=note,
        )
        if best is None or _VERDICT_RANK[candidate.verdict] > _VERDICT_RANK[best.verdict]:
            best = candidate
        if candidate.verdict == "auto" or checked >= MAX_CANDIDATES:
            break

    if best is None:
        _store_candidate(
            db,
            row["path"],
            tier="D",
            status="rejected",
            candidate_ms=None,
            identity="",
            quality="",
            lineage_ok=lineage_ok,
            evidence={
                "note": "no candidate file available",
                "mix_name": target.mix_name,
                "target_ms": target.length_ms,
            },
        )
        return "none"

    _store_candidate(
        db,
        row["path"],
        tier=best.tier,
        status=_VERDICT_TO_STATUS[best.verdict],
        candidate_ms=best.candidate_ms,
        identity=best.identity,
        quality=best.quality,
        lineage_ok=best.lineage_ok,
        evidence={
            "url": best.url,
            "staged_path": best.staged_path,
            "staged_sha256": best.staged_sha256,
            "target_ms": best.target_ms,
            "mix_name": best.mix_name,
            "note": best.note,
            "identity_reason": best.identity_reason,
        },
    )
    return best.verdict


def _library_root_from_db(db: sqlite3.Connection) -> Path | None:
    """The library root the queue database sits in, or None for an in-memory db.

    The CLI and the review UI both keep the queue database at the library root,
    so a caller that cannot pass `library_root` (the review UI calls
    `apply_row(db, row)`) still gets the REAL master.xml rebuilt instead of a
    stray one-playlist file.
    """
    for _seq, name, filename in db.execute("PRAGMA database_list"):
        if name == "main" and filename:
            return Path(filename).resolve().parent
    return None


@dataclass(frozen=True)
class ApplyOutcome:
    """What `apply_row` did: whether the audio was replaced, and why or why not.

    `swapped` is the fact a caller counts on (the review UI tallies replacements);
    `message` is the line the CLI prints. A dry run reports `swapped=False`,
    because nothing was replaced.
    """

    swapped: bool
    message: str
    planned: bool = False


def apply_row(
    db: sqlite3.Connection,
    row: QueueRow,
    *,
    auto: bool = False,
    force: bool = False,
    dry_run: bool = False,
    quality_fn: QualityFn = _default_quality_fn,
    identity_fn: IdentityFn = _default_identity_fn,
    swap_fn: SwapFn = execute_swap,
    library_root: str | Path | None = None,
) -> ApplyOutcome:
    """Re-run the gates at apply time and, if eligible, swap.

    The outcome says whether the audio was replaced and carries the line to show
    for this row.

    A swap needs a real fingerprint verdict. Without `--force` it goes ahead
    only when identity is "confirmed", or when identity is "uncertain" — a real
    comparison that came out borderline — AND a human explicitly approved the
    row (the review UI, or `extended review --approve`). A "rejected" verdict,
    and any row where no comparison ran at all ("not-fingerprinted": no fpcalc,
    fpcalc failed, fingerprint too short), is refused however the row was
    approved. `--auto` only ever swaps "confirmed" rows. `--force` overrides all
    of this and says what it overrode. `library_root` is the root whose
    master.xml the swap rebuilds; without it the root is taken from the queue
    database's location.
    """
    root = Path(library_root).resolve() if library_root else _library_root_from_db(db)
    if root is None:
        return ApplyOutcome(False, "refused: no library root for this queue")
    evidence = json.loads(row["evidence"] or "{}")
    staged = evidence.get("staged_path")
    if not staged:
        return ApplyOutcome(False, "skipped: staged file missing (re-run find)")

    old = Path(row["path"])
    base = _playlist_base(old)
    if base is None or (base != root and base.parent != root) or old.resolve() != old:
        return ApplyOutcome(False, f"refused: {old} is not in this library's organized tree")
    candidate = Path(staged)
    if candidate.parent != staging_dir_for(root) or candidate.resolve() != candidate:
        return ApplyOutcome(False, "refused: candidate outside this library's staging directory")
    if not candidate.is_file():
        return ApplyOutcome(False, "skipped: staged file missing (re-run find)")
    if evidence.get("staged_sha256") and sha256_file(candidate) != evidence["staged_sha256"]:
        return ApplyOutcome(False, "refused: staged file changed since find")

    quality = quality_fn(staged, row["path"])
    identity = identity_fn(row["path"], staged)
    tier = row["tier"] or "B"
    lineage_ok = bool(row["lineage_ok"])
    verdict, _ = classify_candidate(
        identity=identity.result,
        quality_ok=quality.ok,
        quality_downgrade=quality.downgrade,
        lineage_ok=lineage_ok,
        tier=tier,
    )

    approved = row["status"] == "approved"

    # Identity is the wall before a destructive action. A "rejected" verdict, and a
    # row no fingerprint comparison ever ran on, are hard refusals however the row was
    # approved: an approval by ear can settle a borderline comparison, but it cannot
    # stand in for one that never happened. A measured quality DOWNGRADE is a soft
    # reason an operator may knowingly accept (length over fidelity), so it is not a
    # hard refusal.
    if not force:
        if identity.result == "rejected":
            return ApplyOutcome(False, f"refused: identity rejected ({identity.reason}) (--force overrides)")
        if identity.result == NOT_FINGERPRINTED:
            return ApplyOutcome(
                False,
                f"refused: no fingerprint comparison ran ({identity.reason}); install fpcalc and re-run "
                f"'rekordboxaz extended find', or --force to swap unverified",
            )
        if identity.result != "confirmed" and not approved:
            return ApplyOutcome(
                False,
                f"skipped: identity uncertain ({identity.reason}) — approve it by ear in the review UI "
                f"or with 'rekordboxaz extended review --approve' (verdict={verdict})",
            )
    if not quality.ok and not quality.downgrade and not force:
        return ApplyOutcome(False, f"refused: quality gate failed ({quality.reason}) (--force overrides)")

    eligible = (auto and verdict == "auto") or approved or force
    if not eligible:
        return ApplyOutcome(False, f"skipped: not eligible (verdict={verdict}, status={row['status']})")

    forced: list[str] = []
    if force:
        if identity.result != "confirmed":
            forced.append(f"identity {identity.result or 'unknown'} ({identity.reason})")
        if not quality.ok:
            forced.append(f"quality {quality.reason}")
        if not approved and not (auto and verdict == "auto"):
            forced.append(f"row never approved (status={row['status']}, verdict={verdict})")

    # Derive genre and artist from the organized layout rather than a fixed depth,
    # so deeper nesting cannot mislabel them.
    rel_parts = old.relative_to(base / "organized").parts
    genre = rel_parts[0] if len(rel_parts) >= 3 else (genre_from_organized_path(old) or old.parent.parent.name)
    artist = rel_parts[1] if len(rel_parts) >= 3 else old.parent.name

    # Keep the original filename: the Location never changes, so an existing Rekordbox
    # library still finds the track. Only the audio bytes change — which is why the
    # swap moves the stale .analysis sidecars aside and says to re-analyze.
    result = swap_fn(
        base_dir=base,
        old_path=old,
        staged_file=staged,
        new_filename=old.name,
        genre=genre,
        artist=artist,
        reason=row["reason"] or "fuller-version swap",
        candidate_url=evidence.get("url", ""),
        dry_run=dry_run,
        library_root=root,
    )
    swapped = result.ok and not dry_run
    if swapped:
        set_status(db, row["path"], "applied")
    parts = [result.reason]
    if forced and result.ok:
        parts.append("FORCED past: " + "; ".join(forced))
    parts.extend(result.notes)
    return ApplyOutcome(swapped, " | ".join(parts), planned=result.ok and dry_run)


#: A rejected queue row with its stored evidence, for `report`.
_RejectedRow = tuple[QueueRow, dict[str, Any]]


def report(db: sqlite3.Connection) -> tuple[list[_RejectedRow], list[_RejectedRow]]:
    """Split rejected rows into (known target, no counterpart).

    The first list is actionable: Beatport lists a fuller version of that track,
    but the candidates folder has no file matching it.
    """
    wanted: list[_RejectedRow] = []
    no_counterpart: list[_RejectedRow] = []
    for row in list_queue(db, status="rejected"):
        evidence = json.loads(row["evidence"] or "{}")
        if evidence.get("mix_name") and evidence.get("target_ms"):
            wanted.append((row, evidence))
        else:
            no_counterpart.append((row, evidence))
    return wanted, no_counterpart
