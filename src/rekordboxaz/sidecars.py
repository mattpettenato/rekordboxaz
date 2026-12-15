"""Rekordbox analysis sidecars: which files are sidecars, and which are orphaned.

Rekordbox writes `<audio>.analysis.v2.json` next to each analysed track. Renaming
or removing the audio leaves the sidecar behind: harmless, but it accumulates.
"""

from __future__ import annotations

import re
from pathlib import Path

from .library import is_supported_audio

# `<audio>.analysis.json` or `<audio>.analysis.<tag>.json`. The greedy `audio`
# group runs to the last `.analysis`, so an audio name that contains
# `.analysis` itself still parses.
_SIDECAR_NAME = re.compile(r"(?P<audio>.+)\.analysis(?:\..+)?\.json")


def audio_name_of(name: str) -> str | None:
    """The audio file name the sidecar called `name` belongs to, or None.

    Only a `.json` named for a supported audio file is a sidecar, so a
    playable `Mix.v2.analysis.final.mp3` never is.
    """
    match = _SIDECAR_NAME.fullmatch(name)
    if match and is_supported_audio(Path(match["audio"])):
        return match["audio"]
    return None


def sidecars_of(audio: Path) -> list[Path]:
    """The sidecars beside `audio` that belong to it, matched by literal name."""
    return sorted(p for p in audio.parent.iterdir() if audio_name_of(p.name) == audio.name and p.is_file())


def find_orphans(root: Path) -> list[Path]:
    """Sidecars whose audio file no longer exists.

    `X.m4a.analysis.v2.json` is an orphan when `X.m4a` is absent.
    """
    orphans: list[Path] = []
    for path in Path(root).rglob("*.json"):
        audio = audio_name_of(path.name)
        if audio and path.is_file() and not path.with_name(audio).exists():
            orphans.append(path)
    return sorted(orphans)


def delete_orphans(root: Path) -> tuple[int, list[str]]:
    """Delete every orphaned sidecar. Returns (deleted count, failure messages)."""
    deleted = 0
    failures: list[str] = []
    for path in find_orphans(root):
        try:
            path.unlink()
            deleted += 1
        except OSError as exc:
            failures.append(f"{path}: {exc}")
    return deleted, failures
