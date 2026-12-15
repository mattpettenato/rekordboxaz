"""Rekordbox XML builders.

Four outputs over one shared collection format:

* `write_playlist_xml` — a single playlist, written next to its manifest.
* `build_master_xml` — every playlist in the library in one file, sharing one
  collection deduped by location.
* `build_quality_manifest` — a "Best Quality" playlist manifest, which
  `build_master_xml` then picks up like any other playlist.
* `build_extended_xml` — the fuller versions the swap engine put in place, one
  playlist per genre.

Tracks carry location, name, artist, album, genre and year only: Rekordbox runs
its own analysis on import (BPM, beatgrid, key, phrase cues), so anything
written here would be replaced. Track metadata always comes from the file's own
tags. Curation data (energy colour, mood comments, genre override, culls) is
applied when a curation database exists next to the library root.

The two whole-library builders report what they wrote as an `XmlBuild`, so the
caller decides what to show; nothing here prints.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypedDict

from pyrekordbox import RekordboxXml

from .config import CURATION_DB_NAME, MANIFEST_NAME, MASTER_XML_NAME, ORGANIZED_DIRNAME
from .curation_db import Curation
from .library import (
    genre_from_organized_path,
    iter_audio_files,
    iter_organized_audio_files,
    rekordbox_location,
    sanitize_folder_name,
)
from .normalize import normalize_track
from .tags import read_tags

XML_PRODUCT = "rekordboxaz"
XML_VERSION = "6.0.0"
QUALITY_PLAYLIST_NAME = "Best Quality"
EXTENDED_FOLDER_NAME = "Extended Mixes"
EXTENDED_XML_NAME = "extended_mixes_by_genre.xml"
MIN_BITRATE_KBPS = 256
MIN_DURATION_S = 60


@dataclass(frozen=True)
class PlaylistEntry:
    """One playlist to write: a name and its tracks in order."""

    name: str
    tracks: list[Path]
    group_by_genre: bool = False


@dataclass(frozen=True)
class XmlBuild:
    """What a whole-library build wrote, for the caller to report."""

    output: Path
    unique_tracks: int
    playlists: list[PlaylistEntry]
    #: Tracks pyrekordbox refused, with its reason for each.
    skipped: list[str] = field(default_factory=list)
    #: Manifests that could not be read, so their playlist is missing.
    warnings: list[str] = field(default_factory=list)
    #: Tracks in the extra "Extended Mixes" folder, which is not one of `playlists`.
    extended_tracks: int = 0


class QualityTrack(TypedDict):
    """One track in the "Best Quality" scan."""

    path: str
    bitrate: int
    duration: float
    artist: str
    title: str
    genre: str


class QualitySuspect(TypedDict):
    """A file worth a look: unreadable, or too short to be a full track."""

    path: str
    reason: str
    bitrate: int


@dataclass
class _Collection:
    """Accumulates tracks in one XML collection, deduped by location."""

    xml: RekordboxXml
    curation: Curation
    by_location: dict[str, str] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)

    def track_id_for(self, path: Path) -> str | None:
        """Add `path` to the collection and return its TrackID.

        None when the track was culled during curation (the file stays on disk)
        or when pyrekordbox refuses the entry.
        """
        meta = read_tags(path)
        norm_key = normalize_track(meta.artist, meta.title).norm_key
        if self.curation.is_culled(norm_key):
            return None
        location = rekordbox_location(path)
        existing = self.by_location.get(location)
        if existing is not None:
            return existing
        attrs = {
            "Name": meta.title,
            "Artist": meta.artist,
            "Album": "",
            "Genre": self.curation.genre_for(norm_key) or meta.genre or genre_from_organized_path(path),
            **self.curation.vibe_attrs(norm_key),
        }
        try:
            track = self.xml.add_track(location, **attrs)
        # Boundary: pyrekordbox raises bare exceptions for anything it will not
        # accept (a location it cannot encode, a duplicate). One such track must not
        # abandon the export, so it is recorded in `skipped` and reported.
        except Exception as exc:
            self.skipped.append(f"{path.name}: {exc}")
            return None
        track_id: str | None = track.get("TrackID")
        if track_id is None:  # pyrekordbox always sets one; treat its absence like a refusal
            self.skipped.append(f"{path.name}: the XML writer returned no TrackID")
            return None
        self.by_location[location] = track_id
        return track_id

    def add_playlist(self, entry: PlaylistEntry, parent: Any = None) -> None:
        """Write one playlist, split into per-genre sub-playlists when asked."""
        target = parent if parent is not None else self.xml
        genres = {self._genre_of(path) for path in entry.tracks}
        if entry.group_by_genre and len(genres) >= 2:
            folder = target.add_playlist_folder(sanitize_folder_name(entry.name))
            for genre, paths in sorted(self.by_genre(entry.tracks).items()):
                self._fill(folder.add_playlist(sanitize_folder_name(genre)), paths)
            return
        self._fill(target.add_playlist(sanitize_folder_name(entry.name)), entry.tracks)

    def _fill(self, playlist: Any, paths: list[Path]) -> None:
        for path in paths:
            track_id = self.track_id_for(path)
            if track_id:
                playlist.add_track(track_id)

    def _genre_of(self, path: Path) -> str:
        return genre_from_organized_path(path) or read_tags(path).genre or "Unknown"

    def by_genre(self, paths: list[Path]) -> dict[str, list[Path]]:
        grouped: dict[str, list[Path]] = defaultdict(list)
        for path in paths:
            grouped[self._genre_of(path)].append(path)
        return grouped

    def save(self, output: Path) -> None:
        self.xml.save(str(output))


def _new_collection(root: Path, product: str = XML_PRODUCT) -> _Collection:
    xml = RekordboxXml(name=product, version=XML_VERSION, company=XML_PRODUCT)
    return _Collection(xml=xml, curation=Curation.load(root / CURATION_DB_NAME))


# ── per-playlist XML ────────────────────────────────────────────────────────


def write_playlist_xml(root: Path, output: Path, playlist_name: str, tracks: list[Path]) -> int:
    """Write a one-playlist XML listing `tracks` in order. Returns the track count."""
    collection = _new_collection(root)
    collection.add_playlist(PlaylistEntry(playlist_name, list(tracks)))
    output.parent.mkdir(parents=True, exist_ok=True)
    collection.save(output)
    return len(collection.by_location)


def write_manifest(path: Path, name: str, tracks: list[Path], **extra: object) -> None:
    """Write a `playlist.json` manifest of absolute track paths."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"name": name, **extra, "tracks": [str(Path(t).resolve()) for t in tracks]}
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


# ── master XML ──────────────────────────────────────────────────────────────


def discover_playlists(root: Path) -> tuple[list[PlaylistEntry], list[str]]:
    """Every playlist in the library, plus a warning per manifest it could not read.

    Sources, in order: a `<root>/organized/` tree (named after the root folder),
    each `<root>/*/playlist.json` manifest, and each `<root>/*/organized/` tree
    that has no manifest. An unreadable manifest is returned as a warning rather
    than printed, because both the CLI and the MCP server report it their own way.
    """
    root = Path(root)
    playlists: list[PlaylistEntry] = []
    warnings: list[str] = []

    root_tree = root / ORGANIZED_DIRNAME
    if root_tree.is_dir():
        tracks = sorted(iter_audio_files(root_tree))
        if tracks:
            playlists.append(PlaylistEntry(root.resolve().name, tracks))

    for manifest_path in sorted(root.glob(f"*/{MANIFEST_NAME}")):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            warnings.append(f"failed to read {manifest_path}: {exc}")
            continue
        tracks = [Path(p) for p in manifest.get("tracks", []) if Path(p).exists()]
        if tracks:
            playlists.append(
                PlaylistEntry(
                    name=manifest.get("name") or manifest_path.parent.name,
                    tracks=tracks,
                    group_by_genre=bool(manifest.get("group_by_genre", False)),
                )
            )

    for subdir in sorted(p for p in root.iterdir() if p.is_dir()):
        if subdir.name in (".venv", ORGANIZED_DIRNAME) or (subdir / MANIFEST_NAME).exists():
            continue
        tree = subdir / ORGANIZED_DIRNAME
        if tree.is_dir():
            tracks = sorted(iter_audio_files(tree))
            if tracks:
                playlists.append(PlaylistEntry(subdir.name, tracks))

    return playlists, warnings


def build_master_xml(root: Path, output: Path | None = None) -> XmlBuild:
    """Write one XML covering every playlist.

    Raises:
        FileNotFoundError: when the library root holds no playlists.
    """
    root = Path(root).resolve()
    output = output or root / MASTER_XML_NAME
    playlists, warnings = discover_playlists(root)
    if not playlists:
        # Say why when the reason is known: an unreadable manifest can be the whole
        # explanation, and the error is all the caller gets to see.
        detail = f" ({'; '.join(warnings)})" if warnings else ""
        raise FileNotFoundError(f"no playlists found under {root}{detail}")

    collection = _new_collection(root)
    for entry in playlists:
        collection.add_playlist(entry)

    extended_paths = collect_extended_paths(root)
    if extended_paths:
        folder = collection.xml.add_playlist_folder(EXTENDED_FOLDER_NAME)
        for genre, paths in sorted(collection.by_genre(extended_paths).items()):
            collection.add_playlist(PlaylistEntry(f"Extended - {genre}", paths), parent=folder)

    collection.save(output)
    return XmlBuild(
        output,
        len(collection.by_location),
        playlists,
        collection.skipped,
        warnings,
        extended_tracks=len(extended_paths),
    )


# ── "Best Quality" manifest ─────────────────────────────────────────────────


def scan_quality(
    root: Path, min_bitrate_kbps: int = MIN_BITRATE_KBPS, min_duration_s: int = MIN_DURATION_S
) -> tuple[list[QualityTrack], list[QualitySuspect]]:
    """Split the library into tracks meeting a quality bar and suspect files.

    Suspects are files that are unreadable or shorter than `min_duration_s` —
    worth a look, as opposed to merely low-bitrate.
    """
    keepers: list[QualityTrack] = []
    suspects: list[QualitySuspect] = []
    seen: set[Path] = set()

    for path in sorted(iter_organized_audio_files(root)):
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        meta = read_tags(path)
        if not meta.duration_ms:
            suspects.append({"path": str(resolved), "reason": "unreadable", "bitrate": meta.bitrate_kbps})
            continue
        duration_s = meta.duration_ms / 1000
        if duration_s < min_duration_s:
            suspects.append(
                {"path": str(resolved), "reason": f"short ({duration_s:.0f}s)", "bitrate": meta.bitrate_kbps}
            )
            continue
        if meta.bitrate_kbps < min_bitrate_kbps:
            continue
        keepers.append(
            {
                "path": str(resolved),
                "bitrate": meta.bitrate_kbps,
                "duration": round(duration_s, 1),
                "artist": meta.artist,
                "title": meta.title,
                "genre": meta.genre,
            }
        )

    keepers.sort(key=lambda t: -t["bitrate"])
    return keepers, suspects


def build_quality_manifest(
    root: Path,
    min_bitrate_kbps: int = MIN_BITRATE_KBPS,
    min_duration_s: int = MIN_DURATION_S,
    write_report: bool = False,
) -> tuple[list[QualityTrack], list[QualitySuspect], Path]:
    """Write the "Best Quality" manifest. Returns (tracks, suspects, manifest path).

    Raises:
        FileNotFoundError: when no track meets the bar.
    """
    tracks, suspects = scan_quality(root, min_bitrate_kbps, min_duration_s)
    if not tracks:
        raise FileNotFoundError(f"no track in {root} meets {min_bitrate_kbps}k / {min_duration_s}s")

    out_dir = root / QUALITY_PLAYLIST_NAME
    manifest_path = out_dir / MANIFEST_NAME
    write_manifest(manifest_path, QUALITY_PLAYLIST_NAME, [Path(t["path"]) for t in tracks])
    if write_report:
        (out_dir / "quality_report.json").write_text(
            json.dumps(
                {
                    "threshold": {"min_bitrate_kbps": min_bitrate_kbps, "min_duration_s": min_duration_s},
                    "tracks": tracks,
                    "suspects": suspects,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    return tracks, suspects, manifest_path


# ── extended-mix XML ────────────────────────────────────────────────────────


def collect_extended_paths(root: Path) -> list[Path]:
    """Swapped-in files still in effect, from every `_replaced/**/restore.json`.

    Only a completed swap counts: once a swap is restored or rolled back, its
    `new_path` holds the original again, or nothing. A journal with no status
    predates statuses, and only a completed swap wrote one. A file that resolves
    outside `root` is skipped, since a copied or moved library keeps journals
    naming the library it came from and a symlink can lead anywhere. Deduped by
    filename, so a track swapped in several playlists appears once.
    """
    root = Path(root)
    inside = root.resolve()
    found: dict[str, Path] = {}
    for restore in root.rglob("restore.json"):
        if "_replaced" not in restore.parts:
            continue
        try:
            record = json.loads(restore.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # unreadable, not UTF-8, or not JSON
            continue
        if not isinstance(record, dict) or record.get("status", "complete") != "complete":
            continue
        raw = record.get("new_path")
        if not isinstance(raw, str):
            continue
        new_path = Path(raw)
        if new_path.is_file() and new_path.resolve().is_relative_to(inside):
            found.setdefault(new_path.name, new_path)
    return sorted(found.values())


def build_extended_xml(root: Path, output: Path | None = None) -> XmlBuild:
    """Write one playlist per genre of swapped-in tracks.

    Raises:
        FileNotFoundError: when the swap engine has not replaced anything yet.
    """
    root = Path(root).resolve()
    output = output or root / EXTENDED_XML_NAME
    paths = collect_extended_paths(root)
    if not paths:
        raise FileNotFoundError(f"no replaced tracks recorded under {root}")

    collection = _new_collection(root, product=f"{XML_PRODUCT} extended")
    grouped = collection.by_genre(paths)
    entries = [PlaylistEntry(f"Extended - {genre}", grouped[genre]) for genre in sorted(grouped)]
    for entry in entries:
        collection.add_playlist(entry)
    collection.save(output)
    return XmlBuild(output, len(paths), entries, collection.skipped)
