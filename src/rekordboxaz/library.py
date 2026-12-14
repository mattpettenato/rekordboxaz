"""Filesystem rules for an organized library.

Layout the whole tool assumes:

    <root>/<Playlist>/organized/<Genre>/<Artist>/<file>

A root may hold many playlist folders, and `<root>/organized/` is also treated
as one. Everything here is path- and directory-level; tag reading lives in
`tags.py`.
"""

from __future__ import annotations

import platform
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path

from .config import ORGANIZED_DIRNAME
from .normalize import fuzzy_match, normalize_track

IS_WINDOWS = platform.system() == "Windows"

# Extensions an XDJ-AZ / Rekordbox USB export can read.
SUPPORTED_AUDIO_EXTENSIONS = (
    ".mp3",
    ".m4a",
    ".aac",
    ".mp4",
    ".wav",
    ".aif",
    ".aiff",
    ".flac",
    ".fla",
)


def is_supported_audio(path: Path) -> bool:
    return path.suffix.lower() in SUPPORTED_AUDIO_EXTENSIONS


def iter_audio_files(root: Path) -> Iterator[Path]:
    for path in root.rglob("*"):
        if path.is_file() and is_supported_audio(path):
            yield path


def organized_dirs(root: Path) -> list[Path]:
    """Every `organized/` directory at or below `root`, each listed once."""
    root = Path(root).resolve()
    dirs: set[Path] = set()
    legacy = root / ORGANIZED_DIRNAME
    if legacy.is_dir():
        dirs.add(legacy.resolve())
    for path in root.rglob(ORGANIZED_DIRNAME):
        if path.is_dir():
            dirs.add(path.resolve())
    return sorted(dirs)


def iter_organized_audio_files(root: Path) -> Iterator[Path]:
    for org_dir in organized_dirs(root):
        yield from iter_audio_files(org_dir)


def genre_from_organized_path(path: Path) -> str:
    """The `<Genre>` component of an organized path, or "" if there isn't one."""
    for parent in path.parents:
        if parent.name == ORGANIZED_DIRNAME:
            rel = path.relative_to(parent)
            return rel.parts[0] if len(rel.parts) > 1 else ""
    return ""


def organized_root_of(path: Path) -> Path | None:
    """The `organized/` directory a file lives under, or None."""
    for parent in path.parents:
        if parent.name == ORGANIZED_DIRNAME:
            return parent
    return None


def sanitize_folder_name(name: str) -> str:
    """Make `name` safe as a single path component.

    Filesystem-reserved characters become underscores and non-ASCII characters
    are dropped, so folders survive a FAT32 USB export.
    """
    for ch in '<>:"/\\|?*':
        name = name.replace(ch, "_")
    name = "".join(ch for ch in name if ord(ch) < 128)
    return name.strip(". ") or "Unknown"


def rekordbox_location(path: Path) -> str:
    """The `Location` value pyrekordbox expects for an absolute path.

    pyrekordbox prefixes "file://localhost/" unconditionally, so on POSIX the
    leading slash is stripped to avoid "file://localhost//Users/...".
    """
    absolute = str(Path(path).resolve())
    return absolute if IS_WINDOWS else absolute.lstrip("/")


def index_by_norm_key(root: Path) -> dict[str, list[Path]]:
    """Index every organized audio file under `root` by normalized identity.

    Identity comes from each file's own tags (filename and folder as fallback),
    so the index describes the library as it is on disk.
    """
    from .tags import read_tags

    index: dict[str, list[Path]] = defaultdict(list)
    for path in iter_organized_audio_files(root):
        meta = read_tags(path)
        index[normalize_track(meta.artist, meta.title).norm_key].append(path)
    return dict(index)


def find_in_index(index: dict[str, list[Path]], artist: str, title: str) -> Path | None:
    """Best library file for `artist`/`title`: exact norm_key, else a fuzzy key."""
    key = normalize_track(artist, title).norm_key
    exact = index.get(key)
    if exact:
        return sorted(exact)[0]
    for candidate_key in sorted(index):
        if fuzzy_match(key, candidate_key):
            return sorted(index[candidate_key])[0]
    return None
