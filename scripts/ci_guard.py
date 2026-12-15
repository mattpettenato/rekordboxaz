"""Repository hygiene guard: refuse to track what must never be published.

Run over every tracked file. Three rules: no generated, credential, database,
XML or unapproved audio artifact; nothing larger than the size cap; and no file that looks
like it contains a secret.
"""

from __future__ import annotations

import hashlib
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

# Only these exact, metadata-reviewed copies belong in the static demo.
DEMO_AUDIO = {
    "site/audio/move-with-me.mp3": "0f3300fa126ba74ac5c0a57ab4a32d779b738aad5d9b6d00f416321f26c0a520",
    "site/audio/stay-for-the-rhythm.mp3": "cd923108d200c9a7c98159946170ad6cb7bde99739814e45e8f4fce733e678b9",
    "site/audio/stay-in-motion.mp3": "227c848fda2688460fc6d3bcbf5625a053c11ae4da1f0605512dff7477e0f8ef",
}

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
    tracked = tracked_files()
    for missing in DEMO_AUDIO.keys() - {path.as_posix() for path in tracked}:
        failures.append(f"{missing}: demo recording is missing from git")
    for path in tracked:
        name = path.name
        lower_name = name.lower()
        digest = DEMO_AUDIO.get(path.as_posix())
        if digest:
            if (
                path.is_symlink()
                or not path.is_file()
                or path.stat().st_size > MAX_TRACKED_FILE_BYTES
                or hashlib.sha256(path.read_bytes()).hexdigest() != digest
            ):
                failures.append(f"{path}: missing or unverified demo recording")
            continue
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
