"""Repository hygiene guard: refuse to track what must never be published.

Run over every tracked file. Three rules: no generated, credential, database,
XML or audio artifact; nothing larger than the size cap; and no file that looks
like it contains a secret.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

FORBIDDEN_EXACT_NAMES = {
    ".env",
    ".spotify_cache",
    "master.xml",
    "extended_mixes_by_genre.xml",
    "rekordbox_import.xml",
    "playlist.json",
}

FORBIDDEN_SUFFIXES = {
    ".aac",
    ".analysis.json",
    ".analysis.v2.json",
    ".aif",
    ".aiff",
    ".db",
    ".flac",
    ".m4a",
    ".mp3",
    ".ogg",
    ".sqlite",
    ".sqlite3",
    ".wav",
    ".xml",
}

SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"SPOTIFY_CLIENT_SECRET=(?!your_|$)(\S+)"),
    re.compile(r"BEATPORT_ACCESS_TOKEN=(?!your_|$)(\S+)"),
    re.compile(r"(?i)\b(AWS_SECRET_ACCESS_KEY|GITHUB_TOKEN|OPENAI_API_KEY)\s*=\s*[A-Za-z0-9_\-]{16,}"),
]

MAX_TRACKED_FILE_BYTES = 5 * 1024 * 1024

# This file defines the secret patterns above as literals, so a naive scan
# matches itself. Skip the secret scan for the guard's own source (name and
# size checks still apply). Derive the path from __file__ so the skip stays
# correct if the guard is ever moved or renamed.
SELF_PATH = Path(__file__).resolve()


def tracked_files() -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        check=True,
        capture_output=True,
        text=False,
    )
    return [Path(p.decode("utf-8")) for p in result.stdout.split(b"\0") if p]


def has_forbidden_suffix(path: Path) -> bool:
    text = path.as_posix().lower()
    return any(text.endswith(suffix) for suffix in FORBIDDEN_SUFFIXES)


def is_binary(data: bytes) -> bool:
    return b"\0" in data[:4096]


def scan_text(path: Path, failures: list[str]) -> None:
    data = path.read_bytes()
    if is_binary(data):
        return
    text = data.decode("utf-8", errors="ignore")
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            failures.append(f"{path}: looks like it contains a secret")
            break


def main() -> int:
    failures: list[str] = []
    for path in tracked_files():
        name = path.name
        lower_name = name.lower()
        if lower_name in FORBIDDEN_EXACT_NAMES or has_forbidden_suffix(path):
            if path.as_posix() != ".env.example":
                failures.append(f"{path}: generated, credential, database, XML, or audio artifact is tracked")

        if path.exists() and path.is_file():
            size = path.stat().st_size
            if size > MAX_TRACKED_FILE_BYTES:
                failures.append(f"{path}: tracked file is too large ({size} bytes)")
            if path.resolve() != SELF_PATH:
                scan_text(path, failures)

    if failures:
        print("Repository hygiene guard failed:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1
    print("Repository hygiene guard passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
