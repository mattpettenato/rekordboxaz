"""`rekordboxaz` — the command line entry point.

This is the only layer that reads a `.env` file, configures logging, or exits
with a status code. Command output goes to stdout; the library's log lines go to
stderr. Other modules return or raise rather than print, with two documented
exceptions: `swap_engine` prints its `--dry-run` plan and, on a Ctrl-C mid-swap,
its rollback summary, which would otherwise be lost with the re-raised
exception; and the two local servers (`curate`, `review`) print the address to
open and a line when they stop, since they are the whole output of their own
command. `--help` on any command exits without touching the library or the
network.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Callable
from pathlib import Path

from . import (
    config,
    curate_server,
    dedup,
    extended,
    genres,
    manifests,
    organize,
    rekordbox_xml,
    review_server,
    sidecars,
    spotify,
    swap_engine,
)
from .beatport import BeatportAuthError
from .config import CURATION_DB_NAME, MANIFEST_NAME, PLAYLIST_XML_NAME, QUEUE_DB_NAME
from .library import index_by_norm_key, sanitize_folder_name
from .spotify import SpotifyCredentialsError

PROG = "rekordboxaz"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Organize DJ tracks, verify replacements by fingerprint, and export Rekordbox playlists.",
    )
    parser.add_argument(
        "--root",
        default=None,
        help=f"library root (default: ${config.ROOT_ENV}, else the current directory)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_playlist = sub.add_parser(
        "playlist", help="match a Spotify playlist or album against the library and write its XML"
    )
    p_playlist.add_argument("url", help="Spotify playlist or album URL")
    p_playlist.add_argument("--name", default=None, help="output folder name (default: the Spotify name)")
    p_playlist.add_argument("--limit", type=int, default=None, help="keep only the N most recently added tracks")

    p_organize = sub.add_parser("organize", help="file every track into organized/<Genre>/<Artist>/ from its own tags")
    p_organize.add_argument("--dry-run", action="store_true", help="print the moves and change nothing")

    p_extended = sub.add_parser("extended", help="find and swap in fuller versions of short-version files")
    p_extended.add_argument("--db", default=None, help=f"queue database (default: <root>/{QUEUE_DB_NAME})")
    p_extended.add_argument(
        "--candidates-dir",
        default=None,
        help=f"folder of candidate replacement files (default: ${config.CANDIDATES_DIR_ENV})",
    )
    ext_sub = p_extended.add_subparsers(dest="extended_command", required=True)
    p_audit = ext_sub.add_parser("audit", help="scan the library and queue short-version suspects")
    p_audit.add_argument(
        "--by-duration",
        action="store_true",
        dest="by_duration",
        help="also flag tracks shorter than their Beatport full length (needs a Beatport token)",
    )
    ext_sub.add_parser("find", help="check local candidates against Beatport versions (needs a Beatport token)")
    p_review = ext_sub.add_parser("review", help="list the queue, or approve/reject one row by path")
    p_review.add_argument("--approve", metavar="PATH")
    p_review.add_argument("--reject", metavar="PATH")
    p_apply = ext_sub.add_parser(
        "apply",
        help="replace approved rows' audio with the fuller version (and all-pass rows with --auto)",
        description=(
            "Replace the audio at a library path with the staged fuller version. The original is moved to "
            f"<playlist>/_replaced/ and the swap can be undone with '{PROG} extended restore <swap-id>'. "
            "A swap needs a real fingerprint verdict: a confirmed match, or a borderline one on a row you "
            "approved by ear. A rejected verdict, or no fingerprint at all (fpcalc missing or failed), is "
            "refused unless --force."
        ),
    )
    p_apply.add_argument(
        "--auto", action="store_true", help="also swap rows where every gate passed (confirmed fingerprint only)"
    )
    p_apply.add_argument(
        "--force",
        action="store_true",
        help="swap even when a gate refuses (rejected or missing fingerprint, failed quality) or the row "
        "was never approved",
    )
    p_apply.add_argument(
        "--i-understand-this-replaces-audio",
        action="store_true",
        dest="confirm",
        help="required acknowledgement for --auto or --force (nothing is deleted; the original is quarantined)",
    )
    p_apply.add_argument("--dry-run", action="store_true", help="print the planned swaps and change nothing")
    p_restore = ext_sub.add_parser(
        "restore",
        help="undo a swap: put the original file, manifest entry and master.xml back",
        description=(
            "Undo one swap from the record it left in <playlist>/_replaced/. Works on a swap that completed and "
            "on one that was interrupted. Refuses, changing nothing, if a file changed since the swap."
        ),
    )
    p_restore.add_argument("swap_id", nargs="?", help="the swap to undo (see --list)")
    p_restore.add_argument(
        "--list", action="store_true", dest="list_swaps", help="list the swaps that can be undone and exit"
    )
    p_restore.add_argument("--dry-run", action="store_true", help="print what would be undone and change nothing")
    ext_sub.add_parser("report", help="list rejected rows and what is missing for each")

    p_xml = sub.add_parser("xml", help="build Rekordbox XML")
    xml_sub = p_xml.add_subparsers(dest="xml_command", required=True)
    xml_sub.add_parser("master", help="one XML covering every playlist in the library")
    p_quality = xml_sub.add_parser("quality", help='write a "Best Quality" playlist manifest')
    p_quality.add_argument("--min-bitrate", type=int, default=rekordbox_xml.MIN_BITRATE_KBPS, help="in kbps")
    p_quality.add_argument("--min-duration", type=int, default=rekordbox_xml.MIN_DURATION_S, help="in seconds")
    p_quality.add_argument("--report", action="store_true", help="also write a detailed JSON report")
    xml_sub.add_parser("extended", help="one playlist per genre of the tracks the swap engine replaced")

    p_dedup = sub.add_parser("dedup", help="report tracks the library holds more than one copy of")
    p_dedup.add_argument("--min", type=int, default=2, dest="min_copies", help="only groups with at least N copies")
    p_dedup.add_argument(
        "--by-version",
        action="store_true",
        dest="by_version",
        help="keep versions apart, so a short and a long edit are not copies of each other",
    )

    p_sidecars = sub.add_parser("sidecars", help="report (or delete) analysis sidecars whose audio file is gone")
    p_sidecars.add_argument("--delete", action="store_true", help="delete them (default: report only)")
    p_sidecars.add_argument("--dry-run", action="store_true", help="report only, even with --delete")

    p_manifests = sub.add_parser("manifests", help="rebuild playlist.json manifests from the files on disk")
    p_manifests.add_argument("--dry-run", action="store_true", help="print what would change and change nothing")

    p_genres = sub.add_parser("genres", help="tag tracks with their Beatport genre and re-file them")
    p_genres.add_argument("--dry-run", action="store_true", help="print the moves and change nothing")

    p_curate = sub.add_parser("curate", help="serve the local keep/cull/vibe triage UI")
    p_curate.add_argument("--db", default=None, help=f"curation database (default: <root>/{CURATION_DB_NAME})")
    p_curate.add_argument("--port", type=int, default=curate_server.DEFAULT_PORT)

    p_review_ui = sub.add_parser("review", help="serve the local UI for reviewing uncertain version candidates")
    p_review_ui.add_argument("--db", default=None, help=f"queue database (default: <root>/{QUEUE_DB_NAME})")
    p_review_ui.add_argument("--port", type=int, default=review_server.DEFAULT_PORT)

    p_mcp = sub.add_parser(
        "mcp",
        help="serve the read-only MCP tools over stdio (needs the 'mcp' extra)",
        description=(
            "Expose the library to an MCP client over stdio: inspect what is on disk, run the quality and "
            "identity gates on a pair of files, and preview a replacement or an undo. Every tool is read-only; "
            f"performing a replacement stays a separate step ({PROG} extended apply)."
        ),
    )
    p_mcp.add_argument(
        "--candidates-dir",
        default=None,
        help=f"folder of candidate replacement files (default: ${config.CANDIDATES_DIR_ENV})",
    )

    return parser


# ── commands ────────────────────────────────────────────────────────────────


def _cmd_playlist(args: argparse.Namespace, root: Path) -> int:
    client = spotify.make_client(root)
    name, tracks = spotify.fetch_tracks(client, args.url, limit=args.limit)
    print(f"Spotify '{name}': {len(tracks)} track(s)")
    if not tracks:
        print("Nothing to match.")
        return 1

    print(f"Indexing library at {root} ...")
    index = index_by_norm_key(root)
    matched, unmatched = spotify.match_against_library(tracks, index)
    print(f"Matched {len(matched)}/{len(tracks)} track(s) to files already in the library")

    if not matched:
        print("No track in this playlist is in the library yet.")
        return 1

    out_dir = root / sanitize_folder_name(args.name or name)
    xml_path = out_dir / PLAYLIST_XML_NAME
    paths = [path for _track, path in matched]
    rekordbox_xml.write_manifest(out_dir / MANIFEST_NAME, name, paths, spotify_url=args.url)
    rekordbox_xml.write_playlist_xml(root, xml_path, name, paths)
    print(f"Manifest: {out_dir / MANIFEST_NAME}")
    print(f"XML:      {xml_path}")

    if unmatched:
        print(f"\nNot in the library ({len(unmatched)}):")
        for track in unmatched:
            print(f"  {track.artist} - {track.title}")
    return 0


def _cmd_organize(args: argparse.Namespace, root: Path) -> int:
    moves = organize.organize(root, dry_run=args.dry_run)
    prefix = "[dry-run] would move" if args.dry_run else "moved"
    for move in moves:
        print(f"  {prefix} {move.src.name} -> {move.dest}")
    print(f"{len(moves)} file(s) {'to move' if args.dry_run else 'moved'}; library root {root}")
    return 0


def _cmd_restore(args: argparse.Namespace, root: Path) -> int:
    """`extended restore`: list undoable swaps, or undo one."""
    if args.list_swaps or not args.swap_id:
        swaps = swap_engine.list_swaps(root)
        if not swaps:
            print(f"No swaps recorded under {root}.")
            return 0
        print(f"{len(swaps)} swap(s) under {root}:")
        for record in swaps:
            name = Path(record.get("old_path", "?")).name
            print(f"  {record['swap_id']}  [{record.get('status')}]  {record.get('swapped_at', '')}  {name}")
        if not args.swap_id:
            print(f"Undo one with: {PROG} extended restore <swap-id>")
        return 0

    result = swap_engine.restore_swap(root, args.swap_id, dry_run=args.dry_run)
    print(result.reason)
    for note in result.notes:
        print(f"  {'[dry-run] ' if args.dry_run else ''}{note}")
    return 0 if result.ok else 1


def _cmd_extended(args: argparse.Namespace, root: Path) -> int:
    if args.extended_command == "restore":  # reads the swap records, not the queue database
        return _cmd_restore(args, root)
    db_path = Path(args.db) if args.db else root / QUEUE_DB_NAME
    db = extended.get_db(db_path)
    try:
        if args.extended_command == "audit":
            count = extended.audit_library(db, root, by_duration=args.by_duration)
            print(f"Flagged {count} suspect(s). Review with: {PROG} extended review")
        elif args.extended_command == "find":
            resolver = extended.local_candidate_resolver(
                config.resolve_candidates_dir(args.candidates_dir), extended.staging_dir_for(root)
            )
            rows = extended.list_queue(db, status="pending")
            for row in rows:
                print(f"  {row['title']}: {extended.find_candidate(db, row, resolve_many_fn=resolver)}")
            print(f"Checked {len(rows)} suspect(s).")
        elif args.extended_command == "review":
            if args.approve:
                extended.set_status(db, args.approve, "approved")
                print(f"approved {args.approve}")
            elif args.reject:
                extended.set_status(db, args.reject, "rejected")
                print(f"rejected {args.reject}")
            else:
                for row in extended.list_queue(db):
                    note = json.loads(row["evidence"] or "{}").get("note", row["reason"])
                    print(f"[{row['status']}] tier={row['tier']} {row['title']} — {note}\n  {row['path']}")
        elif args.extended_command == "apply":
            # Batch auto-swap and gate-overriding --force both replace audio without a
            # per-row decision, so either needs the loud acknowledgement. Applying rows a
            # human approved one by one needs neither.
            if (args.auto or args.force) and not args.confirm and not args.dry_run:
                print("--auto/--force require --i-understand-this-replaces-audio")
                return 2
            if args.force:
                print("--force: swapping even where the fingerprint, quality or approval gates say no")
            statuses = ("found", "approved") if args.auto else ("approved",)
            checked = failed = 0
            for status in statuses:
                for row in extended.list_queue(db, status=status):
                    outcome = extended.apply_row(
                        db, row, auto=args.auto, force=args.force, dry_run=args.dry_run, library_root=root
                    )
                    checked += 1
                    if not (outcome.swapped or outcome.planned):
                        failed += 1
                    print(f"  {row['title']}: {outcome.message}")
            if not checked:
                print("No eligible rows to apply.")
            return 1 if failed else 0
        elif args.extended_command == "report":
            wanted, no_counterpart = extended.report(db)
            candidates_dir = config.resolve_candidates_dir(args.candidates_dir)
            where = candidates_dir or f"(unset — set ${config.CANDIDATES_DIR_ENV})"
            print(f"Beatport lists a fuller version; no matching file in {where} ({len(wanted)}):")
            for row, evidence in wanted:
                seconds = int((evidence["target_ms"] or 0) / 1000)
                print(f"  {row['artist']} - {row['title']} ({evidence['mix_name']}) [{seconds}s]")
            print(f"\nNo fuller counterpart on Beatport ({len(no_counterpart)}):")
            for row, evidence in no_counterpart:
                print(f"  {row['title']} — {evidence.get('note', row['reason'])}")
    finally:
        db.close()
    return 0


def _report_xml_build(build: rekordbox_xml.XmlBuild, label: str) -> None:
    """Print what a whole-library XML build wrote."""
    for warning in build.warnings:
        print(f"  WARN: {warning}")
    for skipped in build.skipped:
        print(f"  WARN: skip {skipped}")
    print(f"\n{label}: {build.output}")
    print(f"  {build.unique_tracks} unique tracks across {len(build.playlists)} playlists:")
    for entry in build.playlists:
        print(f"    - {entry.name}: {len(entry.tracks)} tracks")
    if build.extended_tracks:
        print(f"    - {rekordbox_xml.EXTENDED_FOLDER_NAME}: {build.extended_tracks} tracks")


def _cmd_xml(args: argparse.Namespace, root: Path) -> int:
    if args.xml_command == "master":
        _report_xml_build(rekordbox_xml.build_master_xml(root), "Master XML")
    elif args.xml_command == "quality":
        tracks, suspects, manifest_path = rekordbox_xml.build_quality_manifest(
            root, args.min_bitrate, args.min_duration, write_report=args.report
        )
        bitrates = [t["bitrate"] for t in tracks]
        print(f"\n{rekordbox_xml.QUALITY_PLAYLIST_NAME}: {len(tracks)} tracks")
        print(f"  Bitrate range: {min(bitrates)}-{max(bitrates)} kbps (avg {sum(bitrates) / len(bitrates):.0f})")
        if suspects:
            print(f"  Suspect files: {len(suspects)}")
            for suspect in suspects[:10]:
                print(f"    {suspect['reason']}: {Path(suspect['path']).name}")
            if len(suspects) > 10:
                print(f"    ... and {len(suspects) - 10} more")
        print(f"  Manifest: {manifest_path}")
        print(f"  Next: {PROG} xml master")
    elif args.xml_command == "extended":
        _report_xml_build(rekordbox_xml.build_extended_xml(root), "Extended-mix playlists")
    return 0


def _cmd_dedup(args: argparse.Namespace, root: Path) -> int:
    groups = dedup.find_duplicates(root, by_version=args.by_version, min_copies=args.min_copies)
    redundant = sum(len(g.paths) - 1 for g in groups)
    reclaimable = sum(g.reclaimable_bytes for g in groups)
    files = sum(len(g.paths) for g in groups)
    print(
        f"{len(groups)} duplicate set(s), {files} files ({redundant} redundant copies), "
        f"~{reclaimable / 1024 / 1024:.0f} MB reclaimable\n"
    )
    for group in groups:
        print(f"  [{len(group.paths)}x] {group.key}")
        for path in group.paths:
            print(f"        {path}")
    return 0


def _cmd_sidecars(args: argparse.Namespace, root: Path) -> int:
    if args.delete and not args.dry_run:
        deleted, failures = sidecars.delete_orphans(root)
        for failure in failures:
            print(f"  WARN: {failure}")
        print(f"deleted {deleted} orphaned analysis sidecar(s)")
        return 0
    orphans = sidecars.find_orphans(root)
    print(f"{len(orphans)} orphaned analysis sidecar(s) (report only; --delete to remove)")
    for path in orphans:
        print(f"  {path}")
    return 0


def _cmd_manifests(args: argparse.Namespace, root: Path) -> int:
    plans = manifests.rebuild(root, dry_run=args.dry_run)
    for plan in plans:
        print(f"  {plan.name}: {plan.before} -> {plan.after} tracks")
    verb = "would rebuild" if args.dry_run else "rebuilt"
    print(f"{verb} {len(plans)} manifest(s)")
    if not args.dry_run and plans:
        print(f"Next: {PROG} xml master")
    return 0


def _cmd_genres(args: argparse.Namespace, root: Path) -> int:
    found, moved, failures = genres.backfill(root, dry_run=args.dry_run)
    for failure in failures:
        print(f"  WARN: could not tag {failure}")
    verb = "would move" if args.dry_run else "moved"
    print(f"Beatport knows {found} track(s); {verb} {moved} file(s)")
    return 0


def _cmd_curate(args: argparse.Namespace, root: Path) -> int:
    curate_server.serve(root, Path(args.db) if args.db else root / CURATION_DB_NAME, port=args.port)
    return 0


def _cmd_review(args: argparse.Namespace, root: Path) -> int:
    review_server.serve(Path(args.db) if args.db else root / QUEUE_DB_NAME, root, port=args.port)
    return 0


def _cmd_mcp(args: argparse.Namespace, root: Path) -> int:
    """Serve the read-only MCP tools. The SDK is optional, so check before importing."""
    import importlib.util

    if importlib.util.find_spec("mcp") is None:
        print('ERROR: the mcp subcommand needs the MCP SDK: pip install "rekordboxaz[mcp]"', file=sys.stderr)
        return 2
    from .mcp_server import serve

    serve(root, config.resolve_candidates_dir(args.candidates_dir))
    return 0


_COMMANDS: dict[str, Callable[[argparse.Namespace, Path], int]] = {
    "playlist": _cmd_playlist,
    "organize": _cmd_organize,
    "extended": _cmd_extended,
    "xml": _cmd_xml,
    "dedup": _cmd_dedup,
    "sidecars": _cmd_sidecars,
    "manifests": _cmd_manifests,
    "genres": _cmd_genres,
    "curate": _cmd_curate,
    "review": _cmd_review,
    "mcp": _cmd_mcp,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # Logging is configured once, here, so library and server log.info lines are
    # visible; stderr keeps them out of the command output on stdout.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    config.load_env()
    root = config.resolve_root(args.root)
    if not root.is_dir():
        print(f"ERROR: library root does not exist: {root}", file=sys.stderr)
        return 2
    try:
        return _COMMANDS[args.command](args, root)
    except (BeatportAuthError, SpotifyCredentialsError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print()
        return 130


if __name__ == "__main__":
    sys.exit(main())
