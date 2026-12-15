"""File a library into `organized/<Genre>/<Artist>/`.

Each file's destination comes from its own genre and artist tags, so organizing
is idempotent: a file already in the right place is left alone. A file moves
within the `organized/` tree it is already in, so per-playlist folders stay
separate.

Analysis sidecars (`<audio>.analysis[.<tag>].json`) follow their audio file,
affected `playlist.json` manifests are rewritten to the new paths, and emptied
genre and artist directories are removed. Nothing is overwritten: a taken
destination gets a `_dup` name instead.
"""

from __future__ import annotations

import itertools
import json
import os
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .config import MANIFEST_NAME
from .library import (
    iter_organized_audio_files,
    organized_dirs,
    organized_root_of,
    sanitize_folder_name,
)
from .sidecars import sidecars_of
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
    for path in sorted(iter_organized_audio_files(Path(root))):
        tree = organized_root_of(path)
        if tree is None:
            continue
        meta = read_tags(path)
        genre = overrides.get(path.resolve()) or meta.genre or UNKNOWN_GENRE
        dest = tree / sanitize_folder_name(genre) / sanitize_folder_name(meta.artist) / path.name
        if dest != path:
            moves.append(Move(src=path, dest=dest))
    return moves


def apply_moves(root: Path, moves: list[Move], dry_run: bool = False) -> list[Move]:
    """Carry out `moves`, then repair manifests and prune empty directories.

    Returns the moves made, each with the destination it got. A dry run
    returns the same list and changes nothing. When the audio or any of its
    sidecars would land on a name that is taken, on disk or by an earlier move,
    the next free `_dup` name is used. A move that a symlinked folder would
    carry out of its `organized/` tree is skipped.
    """
    planned = _reserve(moves)
    if dry_run:
        return planned

    done: list[Move] = []
    for move in planned:
        renames = [(move.src, move.dest), *_sidecar_renames(move.src, move.dest)]
        # ponytail: check-then-rename leaves a race with other processes; FAT and
        # exFAT USB drives have no no-replace rename to close it.
        if any(os.path.lexists(target) for _, target in renames):
            continue
        move.dest.parent.mkdir(parents=True, exist_ok=True)
        for src, target in renames:
            src.replace(target)
        done.append(move)

    _rewrite_manifests(Path(root), {m.src.resolve(): m.dest for m in done})
    _prune_empty_dirs(Path(root))
    return done


def _reserve(moves: list[Move]) -> list[Move]:
    """The moves that can happen, each given a destination no file holds or will hold.

    Walks the batch in order, so a path an earlier move vacates is free again
    and a path an earlier move fills is not.
    """
    claimed: set[str] = set()
    vacated: set[Path] = set()

    def is_free(path: Path) -> bool:
        return _claim_key(path) not in claimed and (path in vacated or not os.path.lexists(path))

    planned: list[Move] = []
    for move in moves:
        if move.src in vacated or not move.src.exists() or _leaves_tree(move):
            continue
        for dest in _dup_names(move.dest):
            renames = [(move.src, dest), *_sidecar_renames(move.src, dest)]
            if all(is_free(target) for _, target in renames):
                break
        claimed.update(_claim_key(target) for _, target in renames)
        vacated.update(src for src, _ in renames)
        planned.append(Move(src=move.src, dest=dest))
    return planned


def _claim_key(path: Path) -> str:
    """Case- and normalization-blind, so names that collide on macOS or FAT also collide here."""
    return unicodedata.normalize("NFC", str(path)).casefold()


def _dup_names(dest: Path) -> Iterator[Path]:
    """`dest`, then `<stem>_dup<suffix>`, `<stem>_dup2<suffix>`, and so on."""
    yield dest
    yield dest.with_name(f"{dest.stem}_dup{dest.suffix}")
    for n in itertools.count(2):
        yield dest.with_name(f"{dest.stem}_dup{n}{dest.suffix}")


def _sidecar_renames(src: Path, dest: Path) -> list[tuple[Path, Path]]:
    """Each sidecar of `src`, paired with its name beside `dest`."""
    return [(sidecar, dest.with_name(dest.name + sidecar.name[len(src.name) :])) for sidecar in sidecars_of(src)]


def _leaves_tree(move: Move) -> bool:
    """True when a symlinked folder would carry `move.dest` out of `move.src`'s organized tree."""
    tree = organized_root_of(move.src)
    return tree is None or not move.dest.parent.resolve().is_relative_to(tree.resolve())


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
