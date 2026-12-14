"""Shared fixtures.

`make_m4a` writes a real, tagged audio file, so tests exercise the tag reader
rather than a stub. It needs ffmpeg; tests that use it should skip without one.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def make_m4a():
    def _make(path: Path, *, artist: str, title: str, genre: str = "", seconds: int = 1) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi",
             "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "aac", str(path)],
            check=True,
        )  # fmt: skip
        from mutagen.mp4 import MP4

        tags = MP4(str(path))
        tags["\xa9ART"] = [artist]
        tags["\xa9nam"] = [title]
        if genre:
            tags["\xa9gen"] = [genre]
        tags.save()
        return path

    return _make
