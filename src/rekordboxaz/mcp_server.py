"""A read-only MCP server over one local library.

Started by `rekordboxaz --root <dir> mcp`. It speaks the Model Context Protocol
over **stdio only** — there is no listener, no port and no network call in any
tool — and it is a thin layer over functions that already exist elsewhere in
this package. Nothing here moves, writes, re-tags or deletes a library file,
writes a database, or talks to Spotify or Beatport.

What that means tool by tool:

* The three inspection tools (`library_summary`, `search_tracks`,
  `verify_pair`) only read. `verify_pair` shells out to ffprobe/ffmpeg/fpcalc,
  which read the audio and write only their own temporary files.
* `preview_swap` and `preview_restore` are previews. They call the same
  `dry_run=True` code paths the CLI's `--dry-run` uses, which return their plan
  before the first destructive step. Applying a swap or a restore stays a
  deliberate CLI action (`rekordboxaz extended apply` / `extended restore`).
  One caveat, stated because it is a real write: `restore_swap` takes the
  library lock even for a dry run, so `preview_restore` creates
  `<root>/.rekordboxaz-swap.lock` and removes it again. No other file is
  touched, and the tree is byte-identical afterwards.

Safety rules this module enforces itself:

* **Fixed root.** The library root is chosen once, at server start, by the same
  `config.resolve_root` the rest of the CLI uses. No tool can change it.
* **Every client path is untrusted.** A path argument is resolved (symlinks
  included) and must land inside the library root — or inside the configured
  candidates folder, for a candidate file. Anything else is a tool error, so
  `../`, an absolute path elsewhere, and a symlink pointing out of the tree are
  all refused.
* **Bounded results.** Every list is paginated with a default of
  `DEFAULT_LIMIT` and a hard ceiling of `MAX_LIMIT`, so a large library cannot
  produce an unbounded response.
* **stdout belongs to the protocol.** Under stdio the transport owns stdout.
  The SDK serves the wire from a private duplicate of fd 1 and points fd 1
  itself at stderr while the server runs, so a stray `print` cannot corrupt the
  stream; logging is sent to stderr too. On top of that, `preview_swap` captures
  the swap engine's printed dry-run plan and returns it as data rather than
  letting it reach stdout at all.

Tools are annotated `read_only_hint=True`; those are hints to the client, not
the enforcement — the enforcement is that no write path is reachable from here.
"""

from __future__ import annotations

import contextlib
import io
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, TypeVar

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import extended, library, rekordbox_xml, swap_engine
from .audio_identity import NOT_FINGERPRINTED
from .config import ORGANIZED_DIRNAME
from .tags import read_tags

SERVER_NAME = "rekordboxaz"

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
#: Fixed ceiling on the grouped counts `library_summary` returns.
MAX_SUMMARY_ROWS = 100

_READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)

_Limit = Annotated[int, Field(ge=1, le=MAX_LIMIT, description=f"Rows to return (1-{MAX_LIMIT}).")]
_Offset = Annotated[int, Field(ge=0, description="Rows to skip before the first returned row.")]


# ── output shapes ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PlaylistSummary:
    name: str
    track_count: int


@dataclass(frozen=True)
class LibrarySummary:
    library_root: str
    track_count: int
    playlist_count: int
    playlists: list[PlaylistSummary]
    tracks_by_genre: dict[str, int]
    tracks_by_format: dict[str, int]
    notes: list[str]


@dataclass(frozen=True)
class Track:
    path: str
    artist: str
    title: str
    genre: str
    duration_ms: int
    bitrate_kbps: int
    format: str


@dataclass(frozen=True)
class TrackPage:
    tracks: list[Track]
    offset: int
    limit: int
    has_more: bool


@dataclass(frozen=True)
class QualityReport:
    passed: bool
    reason: str
    codec: str = ""
    bitrate_bps: int = 0
    sample_rate: int = 0
    duration_s: float = 0.0
    lossless: bool = False
    rolloff_hz: float | None = None
    is_downgrade: bool = False


@dataclass(frozen=True)
class IdentityReport:
    result: str
    reason: str
    align_score: float
    align_offset: int
    disjoint_matches: int
    extra_ms: int
    novel_ms: int


@dataclass(frozen=True)
class PairVerdict:
    library_path: str
    candidate_path: str
    quality: QualityReport
    identity: IdentityReport
    routing: str
    routing_reason: str
    lineage_checked: bool
    notes: list[str]


@dataclass(frozen=True)
class SwapPreview:
    library_path: str
    candidate_path: str
    would_proceed: bool
    reason: str
    playlist_dir: str
    planned_path: str | None
    planned_steps: list[str]


@dataclass(frozen=True)
class SwapRecord:
    swap_id: str
    status: str
    swapped_at: str
    original_path: str
    replacement_path: str
    record_path: str
    note: str = ""


@dataclass(frozen=True)
class SwapRecordPage:
    swaps: list[SwapRecord]
    offset: int
    limit: int
    has_more: bool


@dataclass(frozen=True)
class RestorePreview:
    swap_id: str
    would_succeed: bool
    reason: str
    planned_steps: list[str]
    notes: list[str] = field(default_factory=list)


# ── path handling (every client string is untrusted) ────────────────────────


def _describe(roots: tuple[Path, ...]) -> str:
    return " or ".join(str(r) for r in roots)


def _resolve_inside(raw: str, roots: tuple[Path, ...], what: str) -> Path:
    """Resolve one client-supplied path and require it to stay inside `roots`.

    A relative path is taken against each root in turn, and the first one that
    exists wins (so a candidate filename may be given relative to either the
    library root or the candidates folder); with no hit it is reported against
    the first root. Resolution follows symlinks, so a link pointing out of the
    tree is refused exactly like a literal `../` would be.
    """
    text = (raw or "").strip()
    if not text:
        raise ToolError(f"{what} is required")
    if "\x00" in text:
        raise ToolError(f"{what} contains a null byte")
    given = Path(text)
    tries = [given] if given.is_absolute() else [root / given for root in roots]
    try:
        resolved = next((p.resolve() for p in tries if p.exists()), tries[0].resolve())
    except OSError as exc:
        raise ToolError(f"{what} could not be resolved: {exc}") from exc
    if not any(resolved == root or resolved.is_relative_to(root) for root in roots):
        raise ToolError(f"{what} is outside {_describe(roots)}: {raw}")
    return resolved


def _require_audio_file(path: Path, what: str) -> Path:
    if not path.exists():
        raise ToolError(f"{what} does not exist: {path}")
    if not path.is_file():
        raise ToolError(f"{what} is not a file: {path}")
    if not library.is_supported_audio(path):
        raise ToolError(f"{what} is not a supported audio file ({path.suffix or 'no extension'}): {path}")
    return path


def _rel(path: Path | str, root: Path) -> str:
    """`path` relative to the library root when it is inside it, else absolute."""
    resolved = Path(path)
    try:
        return str(resolved.resolve().relative_to(root))
    except (OSError, ValueError):
        return str(resolved)


_Row = TypeVar("_Row")


def _page(rows: list[_Row], offset: int, limit: int) -> tuple[list[_Row], bool]:
    window = rows[offset : offset + limit]
    return window, len(rows) > offset + len(window)


# ── server ─────────────────────────────────────────────────────────────────


def build_server(root: Path, candidates_dir: Path | None = None) -> MCPServer:
    """An MCP server whose tools can only read the library under `root`.

    `candidates_dir` is the folder of candidate replacement files (the same one
    `rekordboxaz extended --candidates-dir` names); when it is set, a candidate
    path may also point inside it. Both are fixed here and cannot be changed by
    a client.
    """
    root = Path(root).resolve()
    candidate_roots: tuple[Path, ...] = (root,) if candidates_dir is None else (root, Path(candidates_dir).resolve())

    mcp = MCPServer(
        SERVER_NAME,
        title="rekordboxaz library (read-only)",
        instructions=(
            f"Read-only access to the DJ library at {root}. Tools inspect what is on disk and preview the "
            "replace/undo operations without performing them; applying either stays a manual CLI step."
        ),
    )

    @mcp.tool(title="Library summary", annotations=_READ_ONLY)
    def library_summary() -> LibrarySummary:
        """Count the organized library: tracks per genre, tracks per file format, and the playlists found.

        Genre comes from each file's place in the `organized/<Genre>/<Artist>/`
        tree, which is how this library files tracks, not from re-reading tags.
        Grouped counts and the playlist list are each capped at the top 100
        rows by count; `notes` says when something was left out, and when a
        playlist's manifest could not be read.
        """
        by_genre: dict[str, int] = {}
        by_format: dict[str, int] = {}
        total = 0
        for path in library.iter_organized_audio_files(root):
            total += 1
            genre = library.genre_from_organized_path(path) or "(no genre folder)"
            by_genre[genre] = by_genre.get(genre, 0) + 1
            fmt = path.suffix.lower().lstrip(".")
            by_format[fmt] = by_format.get(fmt, 0) + 1

        entries, notes = rekordbox_xml.discover_playlists(root)
        playlists = sorted(
            (PlaylistSummary(e.name, len(e.tracks)) for e in entries),
            key=lambda p: (-p.track_count, p.name),
        )

        if len(playlists) > MAX_SUMMARY_ROWS:
            notes.append(f"{len(playlists) - MAX_SUMMARY_ROWS} further playlist(s) not listed")
        if len(by_genre) > MAX_SUMMARY_ROWS:
            notes.append(f"{len(by_genre) - MAX_SUMMARY_ROWS} further genre(s) not counted")
        return LibrarySummary(
            library_root=str(root),
            track_count=total,
            playlist_count=len(playlists),
            playlists=playlists[:MAX_SUMMARY_ROWS],
            tracks_by_genre=dict(sorted(by_genre.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_SUMMARY_ROWS]),
            tracks_by_format=dict(sorted(by_format.items(), key=lambda kv: (-kv[1], kv[0]))),
            notes=notes,
        )

    @mcp.tool(title="Search tracks", annotations=_READ_ONLY)
    def search_tracks(
        artist: Annotated[str, Field(description="Case-insensitive substring of the artist.")] = "",
        title: Annotated[str, Field(description="Case-insensitive substring of the title.")] = "",
        genre: Annotated[str, Field(description="Case-insensitive substring of the genre.")] = "",
        limit: _Limit = DEFAULT_LIMIT,
        offset: _Offset = 0,
    ) -> TrackPage:
        """List organized tracks whose tags match the given substrings, a page at a time.

        With no filter it lists the whole library. Each row gives the path
        relative to the library root plus the tags read from the file. Rows come
        in path order, so a given `offset` means the same row from one call to
        the next.
        """
        needles = (artist.strip().casefold(), title.strip().casefold(), genre.strip().casefold())
        wanted = offset + limit + 1  # one extra row answers has_more without a full scan
        matches: list[Track] = []
        # Sorted: the filesystem's own order would make `offset` mean something
        # different on every call. Only the paths are sorted; tags — the
        # expensive part — are still read lazily until the page is full.
        for path in sorted(library.iter_organized_audio_files(root)):
            meta = read_tags(path)
            fields = (meta.artist.casefold(), meta.title.casefold(), meta.genre.casefold())
            if any(needle and needle not in value for needle, value in zip(needles, fields, strict=True)):
                continue
            matches.append(
                Track(
                    path=_rel(path, root),
                    artist=meta.artist,
                    title=meta.title,
                    genre=meta.genre,
                    duration_ms=meta.duration_ms,
                    bitrate_kbps=meta.bitrate_kbps,
                    format=path.suffix.lower().lstrip("."),
                )
            )
            if len(matches) >= wanted:
                break
        window, has_more = _page(matches, offset, limit)
        return TrackPage(tracks=window, offset=offset, limit=limit, has_more=has_more)

    @mcp.tool(title="Verify a candidate against a library file", annotations=_READ_ONLY)
    def verify_pair(
        library_path: Annotated[str, Field(description="File in the library, relative to the library root.")],
        candidate_path: Annotated[
            str, Field(description="Candidate replacement file, in the library or the candidates folder.")
        ],
    ) -> PairVerdict:
        """Run the quality and acoustic-identity gates on one (library file, candidate) pair and report the verdict.

        This is the same pair of gates a swap runs, with the measured values and
        the rule that decided each one. It reads both files and changes nothing.

        Identity needs the `fpcalc` binary. Without it the identity result is
        `not-fingerprinted` — a stated absence of evidence, not an error, and
        not the same as a weak match. The Beatport lineage check the full
        pipeline also applies is a network call, so it is not run here;
        `lineage_checked` is therefore always false and `routing` can be
        `review` at best, never `auto`.
        """
        old = _require_audio_file(_resolve_inside(library_path, (root,), "library_path"), "library_path")
        cand = _require_audio_file(_resolve_inside(candidate_path, candidate_roots, "candidate_path"), "candidate_path")

        gates = extended.gate_pair(old, cand)
        quality, identity = gates.quality, gates.identity
        routing, routing_reason = extended.classify_candidate(
            identity=identity.result,
            quality_ok=quality.ok,
            quality_downgrade=quality.downgrade,
            lineage_ok=False,
            tier="B",
        )

        info = quality.info
        notes = ["lineage was not checked (that needs a Beatport lookup), so routing cannot reach 'auto'"]
        if identity.result == NOT_FINGERPRINTED:
            notes.append(f"identity not established: {identity.reason}")
        return PairVerdict(
            library_path=_rel(old, root),
            candidate_path=_rel(cand, root),
            quality=QualityReport(
                passed=quality.ok,
                reason=quality.reason,
                codec=getattr(info, "codec", "") or "",
                bitrate_bps=getattr(info, "bitrate_bps", 0) or 0,
                sample_rate=getattr(info, "sample_rate", 0) or 0,
                duration_s=getattr(info, "duration_s", 0.0) or 0.0,
                lossless=bool(getattr(info, "lossless", False)),
                rolloff_hz=quality.rolloff_hz,
                is_downgrade=quality.downgrade,
            ),
            identity=IdentityReport(
                result=identity.result,
                reason=identity.reason,
                align_score=identity.align_score,
                align_offset=identity.align_offset,
                disjoint_matches=identity.disjoint_matches,
                extra_ms=identity.extra_ms,
                novel_ms=identity.novel_ms,
            ),
            routing=routing,
            routing_reason=routing_reason,
            lineage_checked=False,
            notes=notes,
        )

    @mcp.tool(title="Preview a replacement", annotations=_READ_ONLY)
    def preview_swap(
        library_path: Annotated[str, Field(description="Library file that would be replaced.")],
        candidate_path: Annotated[
            str, Field(description="Prepared replacement file, in the library or the candidates folder.")
        ],
    ) -> SwapPreview:
        """Plan the replacement of a library file's audio with a candidate, without performing it.

        Calls the engine's own dry run, which returns its plan before the first
        step that would change anything, and reports the steps as structured
        data. `would_proceed` is false when the engine refuses outright — a
        container that contradicts the destination extension, an occupied
        destination, an unreadable manifest — and `reason` says which.

        The gates are not re-run here; use `verify_pair` for those. Performing a
        replacement is a separate manual step (`rekordboxaz extended apply`).
        """
        old = _require_audio_file(_resolve_inside(library_path, (root,), "library_path"), "library_path")
        cand = _require_audio_file(_resolve_inside(candidate_path, candidate_roots, "candidate_path"), "candidate_path")

        organized = library.organized_root_of(old)
        if organized is None:
            raise ToolError(f"library_path is not inside an {ORGANIZED_DIRNAME}/ tree: {_rel(old, root)}")
        base = organized.parent
        rel_parts = old.relative_to(organized).parts
        genre = rel_parts[0] if len(rel_parts) >= 3 else (library.genre_from_organized_path(old) or "")
        artist = rel_parts[1] if len(rel_parts) >= 3 else old.parent.name

        # execute_swap prints its dry-run plan; capture it rather than let it
        # reach stdout, and hand the lines back as the planned steps.
        plan = io.StringIO()
        with contextlib.redirect_stdout(plan):
            result = swap_engine.execute_swap(
                base_dir=base,
                old_path=old,
                staged_file=cand,
                new_filename=old.name,
                genre=genre,
                artist=artist,
                reason="preview requested over MCP",
                candidate_url="",
                dry_run=True,
                library_root=root,
            )
        steps = [line.strip() for line in plan.getvalue().splitlines() if line.strip()]
        return SwapPreview(
            library_path=_rel(old, root),
            candidate_path=_rel(cand, root),
            would_proceed=result.ok,
            reason=result.reason,
            playlist_dir=_rel(base, root),
            planned_path=_rel(result.new_path, root) if result.new_path else None,
            planned_steps=steps,
        )

    @mcp.tool(title="List reversible replacements", annotations=_READ_ONLY)
    def list_reversible_swaps(limit: _Limit = DEFAULT_LIMIT, offset: _Offset = 0) -> SwapRecordPage:
        """List the replacements recorded under the library root that can still be undone, newest first.

        Reads the journal each replacement left in `<playlist>/_replaced/`. A
        record that cannot be parsed is listed with `status="unreadable"` rather
        than hidden.
        """
        records = swap_engine.list_swaps(root)
        window, has_more = _page(records, offset, limit)
        return SwapRecordPage(
            swaps=[
                SwapRecord(
                    swap_id=str(r.get("swap_id", "")),
                    status=str(r.get("status", "")),
                    swapped_at=str(r.get("swapped_at", "")),
                    original_path=_rel(r.get("old_path", ""), root) if r.get("old_path") else "",
                    replacement_path=_rel(r.get("new_path", ""), root) if r.get("new_path") else "",
                    record_path=_rel(r.get("record_path", ""), root) if r.get("record_path") else "",
                    note=str(r.get("note", "")),
                )
                for r in window
            ],
            offset=offset,
            limit=limit,
            has_more=has_more,
        )

    @mcp.tool(title="Preview an undo", annotations=_READ_ONLY)
    def preview_restore(
        swap_id: Annotated[
            str,
            Field(max_length=200, description="Id from list_reversible_swaps, e.g. 2026-01-02-113000-ab12cd34."),
        ],
    ) -> RestorePreview:
        """Plan the undo of one recorded replacement, without performing it.

        Calls the restore path's own dry run: it checks the journal and each
        file's recorded SHA-256 and reports the steps it would take, or why it
        would refuse, without moving anything. `would_succeed` false means a
        real undo would refuse and leave the library as it is.

        One write does happen: the restore path takes the library lock even for
        a dry run, so `<root>/.rekordboxaz-swap.lock` is created and removed
        again. Nothing else on disk is touched.
        """
        result = swap_engine.restore_swap(root, swap_id.strip(), dry_run=True)
        return RestorePreview(
            swap_id=result.swap_id or swap_id.strip(),
            would_succeed=result.ok,
            reason=result.reason,
            planned_steps=list(result.notes),
            notes=[f"quarantine directory: {_rel(result.quarantine_dir, root)}"] if result.quarantine_dir else [],
        )

    return mcp


def serve(root: Path, candidates_dir: Path | None = None) -> None:
    """Serve the read-only tools over stdio until the client disconnects.

    Logging is pinned to stderr because stdout carries the protocol. stdout
    itself is left alone deliberately: the SDK's stdio transport serves the wire
    from a private duplicate of fd 1 and points fd 1 at stderr for the lifetime
    of the server, so stray output misses the wire. Redirecting `sys.stdout`
    here instead would defeat that — the transport would find stdout no longer
    backed by fd 1 and write the protocol to stderr.
    """
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    build_server(root, candidates_dir).run(transport="stdio")
