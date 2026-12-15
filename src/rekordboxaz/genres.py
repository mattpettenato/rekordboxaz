"""Fill in genres from Beatport and re-file the library.

For every organized track, ask Beatport for the genre of that artist and title.
Tracks Beatport knows get the genre written to their tag, then `organize` moves
them into the matching `organized/<Genre>/<Artist>/` folder. Tracks Beatport
does not know are left exactly as they are.

Needs `BEATPORT_ACCESS_TOKEN`; see `beatport.py`.
"""

from __future__ import annotations

from pathlib import Path

from mutagen import MutagenError

from . import organize as organize_module
from .beatport import DEFAULT_WORKERS, lookup_genres
from .library import iter_organized_audio_files
from .tags import read_tags, write_genre


def resolve_genres(root: Path, workers: int = DEFAULT_WORKERS) -> dict[Path, str]:
    """{path: Beatport genre} for every organized track Beatport recognizes."""
    by_path = {path: read_tags(path) for path in iter_organized_audio_files(Path(root))}
    pairs = {(meta.artist, meta.title) for meta in by_path.values() if meta.artist and meta.title}
    genres = lookup_genres(sorted(pairs), workers=workers)
    return {
        path: genres[(meta.artist, meta.title)] for path, meta in by_path.items() if (meta.artist, meta.title) in genres
    }


def backfill(root: Path, dry_run: bool = False, workers: int = DEFAULT_WORKERS) -> tuple[int, int, list[str]]:
    """Tag and re-file every track Beatport has a genre for.

    Returns (tracks with a genre found, files moved, tag-write failures).
    """
    root = Path(root)
    found = resolve_genres(root, workers=workers)
    failures: list[str] = []
    if not dry_run:
        for path, genre in found.items():
            try:
                write_genre(path, genre)
            # One untaggable file must not abandon the rest of the library; the
            # caller reports every failure.
            except (MutagenError, ValueError) as exc:
                failures.append(f"{path.name}: {exc}")
    moves = organize_module.organize(root, genre_override=found, dry_run=dry_run)
    return len(found), len(moves), failures
