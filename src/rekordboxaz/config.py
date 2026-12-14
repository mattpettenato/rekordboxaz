"""Where the tool looks for things.

Every path a command needs comes from a CLI option, then an environment
variable, then a documented default. Nothing is derived from the location of
this source tree, so the package can be installed anywhere.

`load_env()` is called by the CLI entry point only — importing this module
never reads a `.env` file.
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT_ENV = "REKORDBOXAZ_ROOT"
CANDIDATES_DIR_ENV = "REKORDBOXAZ_CANDIDATES_DIR"

MASTER_XML_NAME = "master.xml"
PLAYLIST_XML_NAME = "rekordbox_import.xml"
MANIFEST_NAME = "playlist.json"
ORGANIZED_DIRNAME = "organized"
STAGING_DIRNAME = "library_ops_staging"
QUEUE_DB_NAME = "library_ops.db"
CURATION_DB_NAME = "curation.db"
SPOTIFY_CACHE_NAME = ".spotify_cache"


def load_env(path: str | os.PathLike[str] | None = None) -> None:
    """Load a `.env` file into the environment (CLI entry point only).

    Reads `<cwd>/.env` unless another path is given. Missing files are ignored.
    """
    from dotenv import load_dotenv

    load_dotenv(Path(path) if path is not None else Path.cwd() / ".env")


def resolve_root(cli_root: str | os.PathLike[str] | None = None) -> Path:
    """Library root: `--root`, else `$REKORDBOXAZ_ROOT`, else the current directory."""
    raw = cli_root or os.environ.get(ROOT_ENV) or Path.cwd()
    return Path(raw).expanduser().resolve()


def resolve_candidates_dir(cli_dir: str | os.PathLike[str] | None = None) -> Path | None:
    """Folder of candidate replacement files, or None when unset.

    From `--candidates-dir`, else `$REKORDBOXAZ_CANDIDATES_DIR`. The extended-mix
    commands look here for a fuller version of a track that is already in the
    library; files are copied out of it, never moved or modified.
    """
    raw = cli_dir or os.environ.get(CANDIDATES_DIR_ENV)
    if not raw:
        return None
    return Path(raw).expanduser().resolve()
