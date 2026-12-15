"""Rebuild `playlist.json` manifests from what is on disk.

Manifests hold absolute paths, so they stop resolving after the library is
copied to another machine or to a different folder. Rebuilding replaces each
manifest's track list with the files actually present in that playlist's
`organized/` tree, leaving the rest of the manifest untouched.

Playlist ORDER is lost by a rebuild: the files are listed in path order, not the
order the manifest had.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from .config import MANIFEST_NAME, ORGANIZED_DIRNAME
from .library import iter_audio_files

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Rebuild:
    manifest: Path
    name: str
    before: int
    after: int


def plan_rebuild(root: Path) -> list[Rebuild]:
    """What rebuilding every manifest under `root` would change."""
    plans: list[Rebuild] = []
    for manifest_path in sorted(Path(root).glob(f"*/{MANIFEST_NAME}")):
        tree = manifest_path.parent / ORGANIZED_DIRNAME
        if not tree.is_dir():
            continue
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("skipping %s, which could not be read: %s", manifest_path, exc)
            continue
        plans.append(
            Rebuild(
                manifest=manifest_path,
                name=data.get("name", manifest_path.parent.name),
                before=len(data.get("tracks", [])),
                after=len(list(iter_audio_files(tree))),
            )
        )
    return plans


def rebuild(root: Path, dry_run: bool = False) -> list[Rebuild]:
    """Rewrite every manifest under `root` from its `organized/` tree."""
    plans = plan_rebuild(root)
    if dry_run:
        return plans
    for plan in plans:
        tree = plan.manifest.parent / ORGANIZED_DIRNAME
        data = json.loads(plan.manifest.read_text(encoding="utf-8"))
        data["tracks"] = sorted(str(path.resolve()) for path in iter_audio_files(tree))
        plan.manifest.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return plans
