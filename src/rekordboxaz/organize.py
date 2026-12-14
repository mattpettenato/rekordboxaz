"""File a library into `organized/<Genre>/<Artist>/`.

Each file's destination comes from its own genre and artist tags, so organizing
is idempotent: a file already in the right place is left alone. A file moves
within the `organized/` tree it is already in, so per-playlist folders stay
separate.

Analysis sidecars (`<audio>.analysis*.json`) follow their audio file, affected
`playlist.json` manifests are rewritten to the new paths, and emptied genre and
artist directories are removed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .config import MANIFEST_NAME
from .library import (
    iter_organized_audio_files,
    organized_dirs,
    organized_root_of,
    sanitize_folder_name,
)
from .tags import read_tags

UNKNOWN_GENRE = "Unknown"


@dataclass(frozen=True)
class Move:
    src: Path
    dest: Path


def plan_moves(root: Path, genre_override: dict[Path, str] | None = None) -> list[Move]:
    """Every file whose tags put it somewhere other than where it is.

    `genre_override` maps a file path to a genre to use instead of its tag, for
    callers that resolve genres elsewhere.
    """
    overrides = {Path(p).resolve(): g for p, g in (genre_override or {}).items()}
    moves: list[Move] = []
    for path in iter_organized_audio_files(Path(root)):
        tree = organized_root_of(path)
        if tree is None:
            continue
        meta = read_tags(path)
        genre = overrides.get(path.resolve()) or meta.genre or UNKNOWN_GENRE
        dest = tree / sanitize_folder_name(genre) / sanitize_folder_name(meta.artist) / path.name
        if dest != path:
            moves.append(Move(src=path, dest=dest))
    return moves


def _sidecars(path: Path) -> list[Path]:
    return sorted(path.parent.glob(f"{path.name}.analysis*.json"))


def apply_moves(root: Path, moves: list[Move], dry_run: bool = False) -> list[Move]:
    """Carry out `moves`, then repair manifests and prune empty directories.

    Returns the moves that were made (all of them, when `dry_run` is set).
    A destination that is already taken gets a `_dup` suffix rather than being
    overwritten.
    """
    if dry_run:
        return list(moves)

    done: list[Move] = []
    for move in moves:
        if not move.src.exists():
            continue
        dest = move.dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest = dest.with_name(f"{dest.stem}_dup{dest.suffix}")
        move.src.replace(dest)
        for sidecar in _sidecars(move.src):
            sidecar.replace(dest.parent / sidecar.name.replace(move.src.name, dest.name, 1))
        done.append(Move(src=move.src, dest=dest))

    _rewrite_manifests(Path(root), {m.src.resolve(): m.dest for m in done})
    _prune_empty_dirs(Path(root))
    return done


def _rewrite_manifests(root: Path, moved: dict[Path, Path]) -> None:
    """Point every manifest entry at its file's new path."""
    if not moved:
        return
    for manifest_path in sorted(root.glob(f"*/{MANIFEST_NAME}")):
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        tracks = [str(moved.get(Path(p).resolve(), Path(p))) for p in data.get("tracks", [])]
        if tracks == data.get("tracks"):
            continue
        data["tracks"] = tracks
        manifest_path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _prune_empty_dirs(root: Path) -> int:
    """Remove now-empty artist and genre directories inside each organized tree."""
    removed = 0
    for tree in organized_dirs(root):
        for path in sorted(tree.rglob("*"), key=lambda p: -len(p.parts)):
            if not path.is_dir():
                continue
            try:
                path.rmdir()
                removed += 1
            except OSError:
                pass  # not empty
    return removed


def organize(root: Path, genre_override: dict[Path, str] | None = None, dry_run: bool = False) -> list[Move]:
    """Plan and (unless `dry_run`) carry out every move the library needs."""
    return apply_moves(root, plan_moves(root, genre_override), dry_run=dry_run)
