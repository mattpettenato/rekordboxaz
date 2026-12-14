"""Report tracks the library holds more than one copy of.

A library that keeps a separate copy of each track per playlist ends up with the
same recording in several `<playlist>/organized/...` folders, which inflates the
Rekordbox collection. Files are grouped by their loose `norm_key`, and every
group with more than one file is reported along with the space the redundant
copies take.

Read-only: nothing is moved or deleted.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .library import iter_organized_audio_files
from .normalize import normalize_track
from .tags import read_tags


@dataclass(frozen=True)
class DuplicateGroup:
    key: str
    paths: list[Path]

    @property
    def reclaimable_bytes(self) -> int:
        """Total size of every copy past the largest one."""
        sizes = sorted((p.stat().st_size for p in self.paths if p.exists()), reverse=True)
        return sum(sizes[1:])


def find_duplicates(root: Path, by_version: bool = False, min_copies: int = 2) -> list[DuplicateGroup]:
    """Groups of files that normalize to the same track.

    `by_version` keeps versions apart, so a Radio Edit and an Extended Mix of
    one song are not reported as copies of each other.
    """
    groups: dict[str, list[Path]] = defaultdict(list)
    for path in iter_organized_audio_files(Path(root)):
        meta = read_tags(path)
        normalized = normalize_track(meta.artist, meta.title)
        key = normalized.norm_key
        if by_version and normalized.version_tag:
            key = f"{key} :: {normalized.version_tag}"
        groups[key].append(path)
    return sorted(
        (DuplicateGroup(key, sorted(paths)) for key, paths in groups.items() if len(paths) >= min_copies),
        key=lambda g: (-len(g.paths), g.key),
    )
