"""The one tag reader.

Everything that needs artist / title / genre / duration / bitrate for a file on
disk goes through `read_tags`. Embedded tags win; when a tag is missing the
filename (`<Artist> - <Title>`, optionally with a trailing `[123s]`) and then
the organized folder layout supply the value.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mutagen import File as MutagenFile
from mutagen import MutagenError

from .library import genre_from_organized_path

_DURATION_SUFFIX = re.compile(r"\s*\[\d+s\]$")
_ISRC_KEYS = ("TSRC", "isrc", "ISRC", "----:com.apple.iTunes:ISRC")


@dataclass(frozen=True)
class TrackTags:
    path: Path
    artist: str
    title: str
    genre: str
    duration_ms: int
    bitrate_kbps: int


def _first(tags: Any, key: str) -> str:
    try:
        value = tags.get(key)
    # A missing key is None, but a key whose stored frame does not parse (a malformed
    # ID3 date, say) raises out of the container rather than reading as absent.
    except (KeyError, ValueError):
        return ""
    if not value:
        return ""
    if isinstance(value, (list, tuple)):
        return str(value[0]) if value else ""
    return str(value)


def _from_filename(path: Path) -> tuple[str, str]:
    """(artist, title) parsed from the filename, falling back to the parent folder."""
    stem = _DURATION_SUFFIX.sub("", path.stem)
    artist, _, title = stem.partition(" - ")
    if title:
        return artist.strip(), title.strip()
    return path.parent.name, stem.strip()


def read_tags(path: Path) -> TrackTags:
    """Read one file's metadata.

    A file that is missing, unreadable or not audio at all comes back with empty
    tags and a zero duration rather than raising, so one bad file cannot stop a
    scan of the whole library.
    """
    path = Path(path)
    try:
        audio = MutagenFile(str(path), easy=True)
    except MutagenError:  # mutagen wraps its own parse errors AND the OS errors in this
        audio = None

    tags = (audio.tags or {}) if audio is not None else {}
    artist = _first(tags, "artist")
    title = _first(tags, "title")
    genre = _first(tags, "genre")

    info = getattr(audio, "info", None)
    duration_ms = int(getattr(info, "length", 0) * 1000)
    bitrate_kbps = int(getattr(info, "bitrate", 0) // 1000)

    if not artist or not title:
        file_artist, file_title = _from_filename(path)
        artist = artist or file_artist
        title = title or file_title
    if not genre:
        genre = genre_from_organized_path(path)

    return TrackTags(
        path=path,
        artist=artist,
        title=title,
        genre=genre,
        duration_ms=duration_ms,
        bitrate_kbps=bitrate_kbps,
    )


def read_isrc(path: Path) -> str | None:
    """Embedded ISRC (ID3 TSRC / MP4 freeform / Vorbis `isrc`), or None."""
    try:
        audio = MutagenFile(str(path))
    except MutagenError:
        return None
    tags = getattr(audio, "tags", None) or {}
    for key in _ISRC_KEYS:
        if key not in tags:
            continue
        value = tags[key]
        if hasattr(value, "text"):
            value = value.text[0]
        elif isinstance(value, (list, tuple)):
            value = value[0] if value else ""
        if isinstance(value, bytes):
            value = value.decode("utf-8", "ignore")
        text = str(value).strip()
        if text:
            return text
    return None


def write_genre(path: Path, genre: str) -> None:
    """Set the genre tag on one file.

    Raises:
        ValueError: when the file is not a format mutagen can tag.
        mutagen.MutagenError: when it cannot be read or written.
    """
    audio = MutagenFile(str(path), easy=True)
    if audio is None:
        raise ValueError(f"unsupported audio file: {path}")
    if audio.tags is None:
        audio.add_tags()
    audio["genre"] = genre
    audio.save()
