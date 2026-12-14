"""Find Rekordbox analysis sidecars whose audio file is gone.

Rekordbox writes `<audio>.analysis.v2.json` next to each analysed track. Renaming
or removing the audio leaves the sidecar behind: harmless, but it accumulates.
"""

from __future__ import annotations

from pathlib import Path

MARKER = ".analysis."


def find_orphans(root: Path) -> list[Path]:
    """Sidecars whose base audio file no longer exists.

    `X.m4a.analysis.v2.json` is an orphan when `X.m4a` is absent.
    """
    orphans: list[Path] = []
    for path in Path(root).rglob(f"*{MARKER}*"):
        if not path.is_file():
            continue
        audio = path.with_name(path.name[: path.name.find(MARKER)])
        if audio.suffix and not audio.exists():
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
