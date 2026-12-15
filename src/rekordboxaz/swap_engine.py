"""Replace the audio at a library path, journal-first and reversibly.

`execute_swap` is the only destructive action in the tool, so it is built to be
undone: `restore_swap` puts the original bytes back at the original path, and
`list_swaps` lists what can be undone.

A swap, in order:

1. **Refuse** outright, before touching anything, when: the staged file is
   missing; its container does not match the destination extension; a different
   file already occupies the destination; the playlist manifest exists but
   cannot be read; or another swap holds the library lock.
2. **Journal** the intent to `<base>/_replaced/<date>/<HHMMSS-uuid8>/
   restore.json` — both files' SHA-256 included — and fsync it. This happens
   before the first destructive step.
3. Copy the current master.xml next to the journal, move the original file and
   its Rekordbox `.analysis.*` sidecars into that quarantine directory, write
   the replacement, rewrite the manifest entry, rebuild the library-root
   master.xml.
4. Mark the journal `complete`.

What this guarantees
* Every file written here is written to a temporary file in the destination
  directory, fsynced, then `os.replace`d: a reader sees the whole old file or
  the whole new one, never a partial or truncated one.
* No destructive step runs before the journal describing it is on disk. An
  interrupted swap is therefore always listed by `list_swaps` with
  `status="pending"` and can be undone with `restore_swap`, which is the same
  code path as an ordinary restore.
* `KeyboardInterrupt` (or any other `BaseException`) rolls back and re-raises;
  an ordinary `Exception` rolls back and comes back as `SwapResult(ok=False)`.
* Rollback reports what it could NOT do. An incomplete rollback returns
  `ok=False` with the exact state it left behind and where the original file
  is. It never claims success it did not achieve.
* `restore_swap` is idempotent, and refuses rather than guesses when a file
  changed underneath it (SHA-256 compared against the journal). A repeat
  restore leaves the journal as the first one wrote it.
* `restore_swap` acts only inside the library it is run on. A journal holds
  absolute paths, so one in a copied or moved library still names the files of
  the library it was written in; a journal naming any path outside the given
  root (symlinks followed), or a quarantined file outside its own directory, is
  refused before anything changes.
* No audio file is deleted. The original goes to quarantine; a replacement that
  restore displaces goes to `<quarantine>/replaced_by/`. The one file this
  module ever removes is a master.xml the swap itself created, since that is
  derived data (`rekordboxaz xml master` rebuilds it).
* The journal stays after a restore or a rollback, with its outcome recorded,
  so a swap is still auditable once it has been undone.

What this does NOT guarantee
* Durability against power loss on a filesystem or device that ignores fsync
  (write-caching drives without barriers, some network and virtualised
  filesystems). fsync is requested for every file and, on POSIX, for the
  containing directory; if the hardware lies, a journal write or a rename can
  still be lost, and the library can come back in the intermediate state with
  no record of it.
* Atomicity ACROSS steps. A swap is a sequence of individually atomic steps,
  not one transaction: an interruption leaves a recorded, reversible
  intermediate state, not an invisible one.
* Isolation from anything but another `rekordboxaz` swap. The lock excludes
  concurrent swaps on one library root; it does not stop Rekordbox, Finder or
  the user from editing the same files mid-swap.
* Cross-filesystem atomicity. `os.replace` is atomic only within a filesystem,
  which is why the quarantine lives inside the playlist directory; a staged
  file on another volume is copied, not renamed.
* Rekordbox's own analysis. Rekordbox keys beatgrid, cues and waveform on a
  track's Location, so after a same-path swap that analysis describes audio
  that is gone. The `.analysis.*` sidecars move into quarantine (so Rekordbox
  re-analyzes, and so restore is exact), but cues held in Rekordbox's own
  database are not touched by this tool and have to be redone by hand. The
  result says so.

This module prints in two places — the `--dry-run` plan, and the rollback
summary on a `KeyboardInterrupt`, where the message would otherwise be lost
with the re-raised exception. Everything else is returned, not printed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import IO, Any
from urllib.parse import unquote
from xml.etree import ElementTree

from .config import MANIFEST_NAME, MASTER_XML_NAME, ORGANIZED_DIRNAME
from .library import rekordbox_location
from .rekordbox_xml import build_master_xml
from .sidecars import sidecars_of

#: Builds a master.xml for a library root at a given path. `build_master_xml`,
#: or a stand-in in tests.
RebuildFn = Callable[[Path, Path], object]
#: `_undo`'s step runner: label the step, run it, say whether it worked.
_DoFn = Callable[[str, Callable[[], None]], bool]

QUARANTINE_DIRNAME = "_replaced"
RECORD_NAME = "restore.json"
PRIOR_XML_NAME = "master.xml.prior"
REPLACED_BY_DIRNAME = "replaced_by"
LOCK_NAME = ".rekordboxaz-swap.lock"
STALE_LOCK_SECONDS = 3600
#: Journal statuses that already record a finished undo; a repeat undo leaves them as written.
_UNDONE = ("restored", "rolled_back")
#: What a successful restore did, by the journal status it started from.
_RESTORE_VERBS = {
    "complete": "restored",
    "pending": "rolled back",
    "rollback_incomplete": "rolled back",
    "restored": "already restored",
    "rolled_back": "already rolled back",
}
_CHUNK = 1 << 20

# The destructive steps, in the order execute_swap runs them. Named so a test can
# inject a failure at an exact point (see _checkpoint).
SWAP_STEPS = ("prior-xml", "quarantine-old", "write-new", "manifest", "master-xml", "complete")

# Container family per supported extension. The swap refuses to write bytes of one
# family into a filename of another.
_EXTENSION_FAMILIES = {
    ".m4a": "mp4",
    ".mp4": "mp4",
    ".aac": "adts",
    ".mp3": "mp3",
    ".flac": "flac",
    ".fla": "flac",
    ".wav": "wav",
    ".aif": "aiff",
    ".aiff": "aiff",
}


@dataclass
class SwapResult:
    ok: bool
    reason: str
    new_path: Path | None = None
    quarantine_dir: Path | None = None
    swap_id: str | None = None
    notes: list[str] = field(default_factory=list)


def _checkpoint(step: str) -> None:
    """Run before each step of a swap. A no-op in production.

    Tests replace this to inject a failure — or a simulated hard kill — at an
    exact point.
    """


# ── bytes, hashes, durable writes ───────────────────────────────────────────


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_dir(path: Path) -> None:
    """fsync a directory so a create/rename inside it is durable.

    A no-op where the platform does not allow opening a directory (Windows):
    there the rename's own ordering is all we get.
    """
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:  # some filesystems refuse fsync on a directory; nothing to do
        pass
    finally:
        os.close(fd)


def _replace_atomic(fill: Callable[[IO[bytes]], None], dest: Path) -> None:
    """Write `dest` via a temp file in its own directory: fill, fsync, os.replace."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fill(fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink()
    _fsync_dir(dest.parent)


def _write_bytes_atomic(dest: Path, data: bytes) -> None:
    def _fill(fh: IO[bytes]) -> None:
        fh.write(data)

    _replace_atomic(_fill, dest)


def _copy_atomic(src: Path, dest: Path) -> None:
    def _fill(fh: IO[bytes]) -> None:
        with open(src, "rb") as source:
            shutil.copyfileobj(source, fh, _CHUNK)

    _replace_atomic(_fill, dest)


def _write_json_atomic(dest: Path, payload: dict[str, Any]) -> None:
    _write_bytes_atomic(dest, json.dumps(payload, indent=2).encode("utf-8"))


def _move(src: Path, dest: Path) -> None:
    """Move `src` to `dest`, preferring the atomic same-filesystem rename."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(src, dest)
    except OSError:
        shutil.move(str(src), str(dest))
    _fsync_dir(dest.parent)


# ── container sniffing ──────────────────────────────────────────────────────


def sniff_container(head: bytes) -> str | None:
    """The container family of a file's first bytes, or None if unrecognized."""
    if head[4:8] == b"ftyp":
        return "mp4"
    if head[:4] == b"fLaC":
        return "flac"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"
    if head[:3] == b"ID3":
        return "mp3"
    if head[:4] == b"OggS":
        return "ogg"
    if len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0:
        # MPEG audio frame sync. Layer bits 00 are ADTS/AAC; 01/10/11 are MPEG layers.
        return "adts" if ((head[1] >> 1) & 0x03) == 0 else "mp3"
    return None


def container_mismatch(path: Path, suffix: str) -> str | None:
    """Why `path`'s bytes may not be written under `suffix`, or None if they may.

    Unrecognized bytes are a refusal, not a pass: the point of the check is that
    the extension never lies about what is in the file.
    """
    want = _EXTENSION_FAMILIES.get(suffix.lower())
    if want is None:
        return f"unsupported destination extension '{suffix}'"
    with open(path, "rb") as fh:
        head = fh.read(16)
    found = sniff_container(head)
    if found is None:
        return f"could not identify the container of {path.name} (the destination needs {want})"
    if found != want:
        return f"{path.name} holds {found} data but the destination '{suffix}' means {want}"
    return None


# ── library lock ────────────────────────────────────────────────────────────


class SwapLockBusy(RuntimeError):
    """The library lock is held by another swap, or cannot be taken at all."""


@contextmanager
def library_lock(root: Path) -> Iterator[Path]:
    """Exclude other swaps on one library root for the duration of the block.

    One lock for the whole root rather than per playlist: two swaps running at
    once, each quarantining what the other just wrote, is the race this exists
    to stop. A lock left behind by a killed process is taken over once it is
    `STALE_LOCK_SECONDS` old. Staleness is judged by age, not pid liveness:
    `os.kill(pid, 0)` terminates the process on Windows.
    """
    path = Path(root) / LOCK_NAME
    fd = None
    for _attempt in (1, 2):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except FileExistsError:
            try:
                age = time.time() - path.stat().st_mtime
            except OSError:
                continue  # it vanished between the open and the stat; try again
            if age < STALE_LOCK_SECONDS:
                raise SwapLockBusy(
                    f"another swap is running (lock held {int(age)}s: {path}); delete that file if no swap is running"
                ) from None
            try:
                os.unlink(path)
            except OSError:  # another process took the stale lock over first
                pass
        except OSError as exc:  # a root that is missing or not writable: no swap can run there
            raise SwapLockBusy(f"could not take the swap lock {path}: {exc}") from exc
    if fd is None:
        raise SwapLockBusy(f"could not take the swap lock {path}")
    try:
        try:
            os.write(fd, json.dumps({"pid": os.getpid(), "started": time.time()}).encode("utf-8"))
            os.fsync(fd)
        except OSError as exc:
            raise SwapLockBusy(f"could not write the swap lock {path}: {exc}") from exc
        finally:
            os.close(fd)
        yield path
    finally:
        try:
            os.unlink(path)
        except OSError:  # already gone: a stale-lock takeover removed it
            pass


# ── manifest ────────────────────────────────────────────────────────────────


def _load_tracks(manifest_path: Path) -> list[str] | None:
    """The manifest's track list, or None when the playlist has no manifest.

    None is not an empty list: a playlist without `playlist.json` must not get
    one from a swap (a fabricated one-track manifest makes the next master build
    show a one-track playlist), so the manifest step is skipped entirely.
    """
    if not manifest_path.exists():
        return None
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    return list(data.get("tracks", []))


def _write_tracks(manifest_path: Path, tracks: list[str]) -> None:
    """Rewrite only the manifest's track list, durably (temp + fsync + replace)."""
    data = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    data["tracks"] = tracks
    _write_bytes_atomic(manifest_path, json.dumps(data, indent=2).encode("utf-8"))


def _replace_entry(tracks: list[str], old_path: Path, new_path: Path) -> list[str]:
    """`tracks` with the entry for `old_path` pointing at `new_path` instead.

    Matched by resolved path. A manifest that does not list `old_path` comes
    back unchanged: a swap never invents an entry for a track the playlist did
    not hold.
    """
    old_r = old_path.resolve()
    return [str(new_path) if Path(p).resolve() == old_r else p for p in tracks]


# ── swap records ────────────────────────────────────────────────────────────


def list_swaps(root: str | Path) -> list[dict[str, Any]]:
    """Every swap journal under `root`, newest first.

    Each entry is the record as written plus `record_path`. Records that cannot
    be parsed are reported with `status="unreadable"` rather than hidden.
    """
    out: list[dict[str, Any]] = []
    for path in Path(root).rglob(RECORD_NAME):
        if QUARANTINE_DIRNAME not in path.parts:
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(record, dict):
                raise ValueError("not a swap record")
        except (OSError, ValueError) as exc:
            out.append(
                {"swap_id": path.parent.name, "status": "unreadable", "note": str(exc), "record_path": str(path)}
            )
            continue
        record["record_path"] = str(path)
        record.setdefault("swap_id", path.parent.name)
        record.setdefault("status", "complete")  # written by a version before the journal existed
        out.append(record)
    return sorted(out, key=lambda r: r.get("swapped_at", ""), reverse=True)


# ── undo (shared by rollback and restore) ───────────────────────────────────


def _undo(record: dict[str, Any], *, dry_run: bool) -> tuple[list[str], list[str]]:
    """Put the library back as it was before `record`'s swap.

    Returns (actions, problems). `problems` is empty only when every step the
    record calls for either succeeded or was already in place; a non-empty
    `problems` is the truth about what is still changed. Safe to re-run: every
    step checks the state it would create before creating it.
    """
    actions: list[str] = []
    problems: list[str] = []

    def do(label: str, fn: Callable[[], None]) -> bool:
        actions.append(label)
        if dry_run:
            return True
        try:
            fn()
            return True
        except OSError as exc:
            problems.append(f"{label}: {exc}")
            return False

    qdir = Path(record["record_path"]).parent
    old_path = Path(record["old_path"])
    new_path = Path(record["new_path"])
    old_sha, new_sha = record.get("old_sha256"), record.get("new_sha256")
    quarantined = Path(record["quarantined_file"]) if record.get("quarantined_file") else None

    def shelve(path: Path, label: str) -> bool:
        """Move a replacement file out of the way, never delete it."""
        return do(f"move {label} {path} -> {qdir / REPLACED_BY_DIRNAME / path.name}",
                  lambda: _move(path, qdir / REPLACED_BY_DIRNAME / path.name))  # fmt: skip

    original_in_place = old_path.exists() and bool(old_sha) and sha256_file(old_path) == old_sha
    if original_in_place:
        actions.append(f"original already in place at {old_path}")
    else:
        if quarantined is None or not quarantined.exists():
            problems.append(f"the quarantined original is missing ({quarantined}); {old_path} cannot be restored")
            return actions, problems
        if old_sha and sha256_file(quarantined) != old_sha:
            problems.append(
                f"{quarantined} is not the file this swap quarantined (SHA-256 differs); refusing to use it"
            )
            return actions, problems
        if old_path.exists():
            if new_sha and sha256_file(old_path) == new_sha:
                if not shelve(old_path, "the replacement"):
                    return actions, problems
            else:
                problems.append(
                    f"{old_path} holds a file this swap did not put there (SHA-256 matches neither the original "
                    f"nor the replacement); refusing to overwrite it. The original is at {quarantined}"
                )
                return actions, problems
        if not do(f"restore {old_path} from {quarantined}", lambda: _move(quarantined, old_path)):
            return actions, problems

    # The differing-path case leaves the replacement at its own path.
    if new_path != old_path and new_path.exists():
        if new_sha and sha256_file(new_path) == new_sha:
            shelve(new_path, "the replacement")
        else:
            actions.append(f"{new_path} changed since the swap; left alone")

    for entry in record.get("quarantined_sidecars", []):
        source, dest = Path(entry["quarantined"]), Path(entry["original"])
        if not source.exists():
            if dest.exists():
                actions.append(f"analysis sidecar already in place at {dest}")
            else:
                problems.append(f"analysis sidecar {source} is missing; {dest} was not restored")
            continue
        if dest.exists() and not shelve(dest, "the replacement's analysis sidecar"):
            continue
        # partial, not a lambda: `source` and `dest` must bind now, not at call time.
        do(f"restore analysis sidecar {dest}", partial(_move, source, dest))

    manifest_path = Path(record["manifest_path"]) if record.get("manifest_path") else None
    if manifest_path is not None and record.get("manifest_updated"):
        if not manifest_path.exists():
            problems.append(f"{manifest_path} is gone; its track list was not restored")
        else:
            try:
                current = _load_tracks(manifest_path) or []
            except (OSError, ValueError) as exc:
                problems.append(f"{manifest_path} is unreadable ({exc}); its track list was not restored")
            else:
                reverted = _replace_entry(current, new_path, old_path)
                if reverted == current:
                    actions.append(f"{manifest_path} already lists {old_path.name}")
                else:
                    do(f"restore the manifest entry in {manifest_path}", lambda: _write_tracks(manifest_path, reverted))

    actions.extend(_undo_master_xml(record, qdir, do))

    if not problems and not dry_run and record.get("status") not in _UNDONE:
        record["status"] = "restored" if record.get("status") == "complete" else "rolled_back"
        record["restored_at"] = datetime.now().strftime("%Y-%m-%d %H%M%S")
        record_file = Path(record["record_path"])
        payload = {k: v for k, v in record.items() if k != "record_path"} | {"record_path": str(record_file)}
        try:
            _write_json_atomic(record_file, payload)
        except OSError as exc:
            problems.append(f"could not update {record_file}: {exc}")
    return actions, problems


def _undo_master_xml(record: dict[str, Any], qdir: Path, do: _DoFn) -> list[str]:
    """Put master.xml back, or explain why it was left alone."""
    raw = record.get("master_xml_path")
    if not raw:
        return ["this swap did not rebuild a master.xml"]
    xml_path = Path(raw)
    prior = qdir / PRIOR_XML_NAME
    after_sha = record.get("master_xml_sha256_after")
    if after_sha and xml_path.exists() and sha256_file(xml_path) != after_sha:
        return [f"{xml_path} changed since the swap; left alone (rebuild it with: rekordboxaz xml master)"]
    if record.get("master_xml_existed_before") and prior.exists():
        do(f"restore {xml_path} from {prior.name}", lambda: _copy_atomic(prior, xml_path))
        return []
    if not record.get("master_xml_existed_before") and after_sha and xml_path.exists():
        do(f"remove {xml_path} (this swap created it)", xml_path.unlink)
        return []
    return [f"{xml_path} was not changed by this swap"]


def _scope_violations(record: dict[str, Any], root: Path) -> list[str]:
    """The journal fields a restore from `root` must not act on, as `field=value`.

    Every library path must sit in a directory that resolves, symlinks
    followed, inside `root`, and every quarantined file in the journal's own
    directory. The directory is what is checked because each restore step
    renames or replaces a directory entry and never writes through one.
    """
    root_r = root.resolve()
    qdir_r = Path(record["record_path"]).parent.resolve()
    if (qdir_r / REPLACED_BY_DIRNAME).is_symlink():
        return [f"redirected replacement folder in {qdir_r}"]
    sidecars = record.get("quarantined_sidecars", [])
    if not isinstance(sidecars, list) or not all(isinstance(entry, dict) for entry in sidecars):
        return [f"quarantined_sidecars={sidecars!r}"]
    fields = [  # (field, value, required, belongs in the journal's own directory)
        ("old_path", record.get("old_path"), True, False),
        ("new_path", record.get("new_path"), True, False),
        ("manifest_path", record.get("manifest_path"), False, False),
        ("master_xml_path", record.get("master_xml_path"), False, False),
        ("quarantined_file", record.get("quarantined_file"), False, True),
    ]
    for entry in sidecars:
        fields.append(("sidecar original", entry.get("original"), True, False))
        fields.append(("sidecar quarantined", entry.get("quarantined"), True, True))

    bad = [] if qdir_r.is_relative_to(root_r) else [f"record_path={record['record_path']!r}"]
    for name, value, required, in_journal_dir in fields:
        if value is None and not required:
            continue
        path = Path(value) if isinstance(value, str) else None
        if path is None or not path.is_absolute() or path.name in ("", "..") or path.is_symlink():
            bad.append(f"{name}={value!r}")
            continue
        try:
            parent = path.parent.resolve()
        except (OSError, RuntimeError):  # a symlink loop (RuntimeError before Python 3.13)
            bad.append(f"{name}={value!r}")
            continue
        if not (parent == qdir_r if in_journal_dir else parent.is_relative_to(root_r)):
            bad.append(f"{name}={value!r}")
    return bad


def restore_swap(root: str | Path, swap_id: str, *, dry_run: bool = False) -> SwapResult:
    """Undo the swap with id `swap_id`, found by scanning `root`.

    Works on a swap that completed and on one whose journal says it never did
    (an interrupted swap is rolled back). Byte-exact: the original file is moved
    back from quarantine, so the bytes are the same bytes. Idempotent — running
    it twice reports the second run as already restored and leaves the journal
    as the first run wrote it. Refuses, changing nothing, when a file does not
    match its recorded SHA-256, or when the journal names a path outside `root`
    or a quarantined file outside the journal's own directory.
    """
    root = Path(root)
    matches = [r for r in list_swaps(root) if r.get("swap_id") == swap_id]
    if not matches:
        return SwapResult(
            False, f"no swap with id {swap_id} under {root} (list them: rekordboxaz extended restore --list)"
        )
    if len(matches) > 1:
        return SwapResult(False, f"{len(matches)} swaps share the id {swap_id}; records: " +
                                 ", ".join(m["record_path"] for m in matches))  # fmt: skip
    record = matches[0]
    if record.get("status") == "unreadable":
        return SwapResult(False, f"refused: {record['record_path']} is unreadable: {record.get('note')}")
    outside = _scope_violations(record, root)
    if outside:
        return SwapResult(
            False,
            f"refused: {record['record_path']} names paths outside {root} (symlinks followed) or outside its own "
            f"quarantine directory: {', '.join(outside)}. A copied or moved library keeps the paths of the library "
            f"it came from; restore it from there. Nothing was changed.",
        )

    was = record["status"]
    if not isinstance(was, str) or was not in _RESTORE_VERBS:
        return SwapResult(False, f"refused: invalid swap status in {record['record_path']}")
    try:
        with library_lock(root):
            actions, problems = _undo(record, dry_run=dry_run)
    except SwapLockBusy as exc:
        return SwapResult(False, f"refused: {exc}")

    qdir = Path(record["record_path"]).parent
    if problems:
        return SwapResult(
            False,
            f"restore of {swap_id} is INCOMPLETE — the library is NOT back as it was: " + "; ".join(problems),
            quarantine_dir=qdir,
            swap_id=swap_id,
            notes=actions,
        )
    verb = "would restore" if dry_run else _RESTORE_VERBS[was]
    note = " (this swap had never completed)" if was == "pending" else ""
    return SwapResult(True, f"{verb} {swap_id}{note}", new_path=Path(record["old_path"]),
                      quarantine_dir=qdir, swap_id=swap_id, notes=actions)  # fmt: skip


# ── master.xml rebuild ──────────────────────────────────────────────────────


def _rebuild_master_xml(root: Path, dest: Path, rebuild: RebuildFn, must_reference: Path) -> list[str]:
    """Rebuild the library-root master.xml durably. Returns notes; raises on failure.

    Built to a temp file beside the real one, checked (it parses, it holds
    tracks), fsynced, then `os.replace`d, so a failed rebuild cannot leave a
    half-written export.
    """
    tmp = dest.with_name(f".{dest.name}.rebuild.tmp")
    try:
        rebuild(root, tmp)
        if not tmp.exists() or tmp.stat().st_size == 0:
            raise RuntimeError("master.xml rebuild produced no output")
        notes = _validate_master_xml(tmp, must_reference)
        with open(tmp, "rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
        _fsync_dir(dest.parent)
        return notes
    finally:
        if tmp.exists():
            tmp.unlink()


def _validate_master_xml(path: Path, must_reference: Path) -> list[str]:
    """Check a freshly built XML. Raises when it is not usable; notes oddities.

    Cheap but real: it has to parse and hold at least one TRACK. Not listing the
    swapped-in path is a note, not a failure — curation can cull a track, and a
    manifest that never listed it stays that way.
    """
    locations = [unquote(track.get("Location") or "") for track in ElementTree.parse(path).iter("TRACK")]
    if not locations:
        raise RuntimeError(f"master.xml rebuild produced no tracks ({path})")
    want = os.path.normcase(rekordbox_location(must_reference))
    if not any(os.path.normcase(loc).endswith(want) for loc in locations):
        return [f"the rebuilt master.xml does not list {must_reference} (culled in curation, or not in any manifest)"]
    return []


# ── the swap ────────────────────────────────────────────────────────────────


def execute_swap(
    *,
    base_dir: str | Path,
    old_path: str | Path,
    staged_file: str | Path,
    new_filename: str,
    genre: str,
    artist: str,
    reason: str,
    candidate_url: str,
    dry_run: bool = False,
    rebuild: RebuildFn = build_master_xml,
    timestamp: tuple[str, str] | None = None,
    library_root: str | Path | None = None,
) -> SwapResult:
    """Replace `old_path` with the already-staged, already-gated `staged_file`.

    `base_dir` is the playlist directory (the parent of `organized/`).
    `library_root` is the root whose `master.xml` covers the whole library; when
    it is None the export is left alone and the result says it is now stale,
    because rebuilding `<base_dir>/master.xml` would only write a stray
    one-playlist file. The lock is taken on `library_root` too, so without one
    the exclusion is per playlist rather than per library.
    `timestamp` (date, HHMMSS) is injectable so tests get a
    deterministic quarantine path; otherwise one clock read is used, so the date
    and time cannot straddle midnight.

    Returns `SwapResult`; raises nothing for an ordinary `Exception` (the
    caller's gating relies on that), but a `BaseException` such as
    `KeyboardInterrupt` rolls back and is re-raised. Quality, identity and
    lineage gating happen upstream — this module assumes an approved candidate.
    """
    base = Path(base_dir)
    old_path = Path(old_path)
    staged_file = Path(staged_file)
    new_path = base / ORGANIZED_DIRNAME / genre / artist / new_filename
    manifest_path = base / MANIFEST_NAME
    lib_root = Path(library_root) if library_root else None
    master_xml = lib_root / MASTER_XML_NAME if lib_root else None
    try:
        scope = (lib_root or base).resolve()
        if not all(p.resolve().is_relative_to(scope) for p in (base, old_path, new_path, manifest_path)):
            return SwapResult(False, "refused: swap paths outside the selected library")
        if (base / QUARANTINE_DIRNAME).is_symlink() or old_path.is_symlink() or new_path.is_symlink():
            return SwapResult(False, "refused: redirected track or quarantine")
        same_path = new_path.resolve() == old_path.resolve()
        if not staged_file.is_file():
            return SwapResult(False, f"refused: staged file missing: {staged_file}")
        if not old_path.is_file():
            return SwapResult(False, f"refused: nothing to replace at {old_path}")
        mismatch = container_mismatch(staged_file, new_path.suffix)
        if mismatch:
            return SwapResult(
                False,
                f"refused: {mismatch}. Remux or transcode the candidate to match, or rename the destination — a "
                f"swap never writes bytes the filename contradicts. (Renaming changes the Location Rekordbox keys "
                f"its analysis and cues on, so the file would be re-analyzed.)",
            )
        if not same_path and new_path.exists():
            return SwapResult(
                False,
                f"refused: {new_path} already exists and is not the file being replaced; "
                f"move it aside first (nothing is overwritten here)",
            )
    except OSError as exc:  # unreadable or inaccessible: nothing has been touched yet
        return SwapResult(False, f"refused: {exc}")
    try:
        prior_tracks = _load_tracks(manifest_path)
    except (OSError, ValueError) as exc:
        return SwapResult(False, f"refused: unreadable manifest {manifest_path}: {exc}")

    new_tracks = _replace_entry(prior_tracks, old_path, new_path) if prior_tracks is not None else []
    # "listed" and "changed" are different: a same-path swap keeps the entry it
    # already has (nothing to rewrite), while a manifest that never listed the track
    # must not have an entry invented for it.
    listed = prior_tracks is not None and any(Path(p).resolve() == old_path.resolve() for p in prior_tracks)
    manifest_change = listed and new_tracks != prior_tracks

    if dry_run:
        print(f"[dry-run] would quarantine {old_path} under {base / QUARANTINE_DIRNAME}")
        print(f"[dry-run] would write      {new_path} from {staged_file}")
        if manifest_change:
            print(f"[dry-run] would update     {manifest_path}")
        elif prior_tracks is None:
            print(f"[dry-run] no {MANIFEST_NAME} in {base}; none would be created")
        elif not listed:
            print(f"[dry-run] {manifest_path} does not list {old_path.name}; it would be left unchanged")
        else:
            print(f"[dry-run] {manifest_path} already lists {new_path.name}; no change needed")
        print(f"[dry-run] would rebuild    {master_xml}" if master_xml else "[dry-run] master.xml would be left stale")
        return SwapResult(True, "dry-run", new_path=new_path)

    if timestamp:
        date_s, time_s = timestamp
    else:
        now = datetime.now()
        date_s, time_s = now.strftime("%Y-%m-%d"), now.strftime("%H%M%S")
    token = uuid.uuid4().hex[:8]
    swap_id = f"{date_s}-{time_s}-{token}"
    qdir = base / QUARANTINE_DIRNAME / date_s / f"{time_s}-{token}"

    try:
        with library_lock(lib_root or base):
            return _swap_locked(
                base=base,
                old_path=old_path,
                staged_file=staged_file,
                new_path=new_path,
                same_path=same_path,
                manifest_path=manifest_path,
                prior_tracks=prior_tracks,
                new_tracks=new_tracks,
                manifest_change=manifest_change,
                manifest_lists_track=listed,
                lib_root=lib_root,
                master_xml=master_xml,
                rebuild=rebuild,
                qdir=qdir,
                swap_id=swap_id,
                stamped=f"{date_s} {time_s}",
                reason=reason,
                candidate_url=candidate_url,
            )
    except SwapLockBusy as exc:
        return SwapResult(False, f"refused: {exc}")


def _swap_locked(
    *,
    base: Path,
    old_path: Path,
    staged_file: Path,
    new_path: Path,
    same_path: bool,
    manifest_path: Path,
    prior_tracks: list[str] | None,
    new_tracks: list[str],
    manifest_change: bool,
    manifest_lists_track: bool,
    lib_root: Path | None,
    master_xml: Path | None,
    rebuild: RebuildFn,
    qdir: Path,
    swap_id: str,
    stamped: str,
    reason: str,
    candidate_url: str,
) -> SwapResult:
    """The journalled, destructive part of a swap. Runs under the library lock."""
    notes: list[str] = []
    try:
        sidecars = sidecars_of(old_path)
        record = {
            "swap_id": swap_id,
            "status": "pending",
            "swapped_at": stamped,
            "old_path": str(old_path),
            "new_path": str(new_path),
            "same_path": same_path,
            "quarantined_file": str(qdir / old_path.name),
            "quarantined_sidecars": [{"original": str(p), "quarantined": str(qdir / p.name)} for p in sidecars],
            "old_sha256": sha256_file(old_path),
            "new_sha256": sha256_file(staged_file),
            "staged_file": str(staged_file),
            "manifest_path": str(manifest_path) if prior_tracks is not None else None,
            "manifest_updated": manifest_change,
            "prior_tracks": prior_tracks,
            "master_xml_path": str(master_xml) if master_xml else None,
            "master_xml_existed_before": bool(master_xml and master_xml.exists()),
            "master_xml_sha256_after": None,
            "stale_analysis": same_path,
            "reason": reason,
            "candidate_url": candidate_url,
            "record_path": str(qdir / RECORD_NAME),
        }
        if qdir.resolve() != qdir.absolute():
            return SwapResult(False, "refused: redirected quarantine")
        qdir.mkdir(parents=True, exist_ok=False)
        _write_json_atomic(qdir / RECORD_NAME, record)  # the journal, before anything destructive
    except OSError as exc:  # nothing has moved yet: a refusal, not a rollback
        return SwapResult(False, f"refused: {exc}")
    _fsync_dir(qdir.parent)

    def quarantine_old() -> None:
        for sidecar in sidecars:
            _move(sidecar, qdir / sidecar.name)
        _move(old_path, qdir / old_path.name)

    try:
        _checkpoint("prior-xml")
        if master_xml and master_xml.exists():
            _copy_atomic(master_xml, qdir / PRIOR_XML_NAME)

        # A same-path swap has to quarantine first or the write would clobber the
        # original; a differing path writes first so the track is never missing.
        if same_path:
            _checkpoint("quarantine-old")
            quarantine_old()
            _checkpoint("write-new")
            _copy_atomic(staged_file, new_path)
        else:
            _checkpoint("write-new")
            _copy_atomic(staged_file, new_path)
            _checkpoint("quarantine-old")
            quarantine_old()

        _checkpoint("manifest")
        if manifest_change:
            _write_tracks(manifest_path, new_tracks)
        elif prior_tracks is None:
            notes.append(f"no {MANIFEST_NAME} in {base}; none was created — run: rekordboxaz manifests")
        elif not manifest_lists_track:
            notes.append(f"{manifest_path} does not list {old_path.name}; left unchanged")

        _checkpoint("master-xml")
        if master_xml and lib_root:
            notes.extend(_rebuild_master_xml(lib_root, master_xml, rebuild, new_path))
            record["master_xml_sha256_after"] = sha256_file(master_xml)
        else:
            notes.append("master.xml not rebuilt (no library root given) — run: rekordboxaz xml master")

        _checkpoint("complete")
        record["status"] = "complete"
        record["notes"] = notes
        _write_json_atomic(qdir / RECORD_NAME, record)
    except BaseException as exc:
        actions, problems = _undo(record, dry_run=False)
        record["rollback_actions"], record["rollback_problems"] = actions, problems
        record["status"] = "rolled_back" if not problems else "rollback_incomplete"
        try:
            _write_json_atomic(qdir / RECORD_NAME, record)
        except OSError as write_exc:
            problems.append(f"could not record the rollback in {qdir / RECORD_NAME}: {write_exc}")
        if problems:
            message = (
                f"swap failed ({exc!r}) and ROLLBACK IS INCOMPLETE: " + "; ".join(problems) + ". "
                f"The original file is at {record['quarantined_file']}, the record at {qdir / RECORD_NAME}; "
                f"finish with: rekordboxaz extended restore {swap_id}"
            )
        else:
            message = f"swap failed and was rolled back: {exc!r}"
        if not isinstance(exc, Exception):  # KeyboardInterrupt, SystemExit: report, then re-raise
            print(f"\n{message}")
            raise
        return SwapResult(False, message, quarantine_dir=qdir, swap_id=swap_id, notes=problems)

    if same_path:
        if sidecars:
            notes.append(f"Moved analysis sidecars into {qdir}.")
        notes.append(
            "The file location is unchanged. Please re-analyze the track in Rekordbox. Existing cues are unchanged."
        )
    return SwapResult(
        True,
        f"swapped (undo with: rekordboxaz extended restore {swap_id})",
        new_path=new_path,
        quarantine_dir=qdir,
        swap_id=swap_id,
        notes=notes,
    )
