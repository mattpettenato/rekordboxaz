"""`curation.db`: per-track verdicts and vibe tags.

Two tables. `tracks` holds one row per unique normalized track — a keep / cull /
skip verdict, an energy rating, moods, a set slot and an optional genre
override. `memberships` records which playlist folders a track appears in.

A cull marks a track for exclusion from the exported XML; nothing on disk is
ever deleted here. `Curation` is the read-only view the XML builders use.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TypedDict

from .library import genre_from_organized_path, iter_organized_audio_files
from .normalize import normalize_track
from .tags import read_tags

VALID_VERDICTS = ("keep", "cull", "skip")
MOODS = ("dark", "euphoric", "rolling", "peak-time", "chill", "uplifting", "minimal", "funky")
SLOTS = ("warm-up", "builder", "peak", "closer")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
  norm_key   TEXT PRIMARY KEY,
  artist     TEXT,
  title      TEXT,
  path       TEXT,
  verdict    TEXT,
  energy     INTEGER,
  moods      TEXT,
  slot       TEXT,
  genre      TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS memberships (
  norm_key TEXT,
  playlist TEXT,
  PRIMARY KEY (norm_key, playlist)
);
"""

# Energy band -> one of Rekordbox's eight canonical colour hexes.
_ENERGY_COLOUR = {
    1: "0x0000FF",
    2: "0x0000FF",  # Blue (low)
    3: "0x25FDE9",  # Aqua
    4: "0x00FF00",  # Green
    5: "0xFFFF00",  # Yellow
    6: "0xFFA500",  # Orange
    7: "0xFF0000",  # Red
    8: "0xFF007F",  # Pink
    9: "0x660099",
    10: "0x660099",  # Purple (peak)
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def playlist_of(path: Path, root: Path) -> str:
    """The playlist folder a track lives in.

    `<root>/<Playlist>/organized/...` gives "<Playlist>"; a root-level
    `<root>/organized/...` gives the root folder's own name.
    """
    try:
        parts = Path(path).resolve().relative_to(Path(root).resolve()).parts
    except ValueError:
        parts = Path(path).parts
    if "organized" in parts:
        index = parts.index("organized")
        return parts[index - 1] if index > 0 else Path(root).resolve().name
    return parts[0] if parts else "library"


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open (creating if needed) a curation database."""
    conn = sqlite3.connect(str(db_path))
    conn.executescript(_SCHEMA)
    # Databases created before the genre-override column existed.
    if "genre" not in {row[1] for row in conn.execute("PRAGMA table_info(tracks)")}:
        conn.execute("ALTER TABLE tracks ADD COLUMN genre TEXT")
    conn.commit()
    return conn


def scan_into_db(conn: sqlite3.Connection, root: Path) -> int:
    """Insert one row per unique track found under `root`. Returns new-row count.

    Existing verdicts and tags are never overwritten; only a representative path
    that no longer exists is repaired.
    """
    now = _now()
    new = 0
    for audio in iter_organized_audio_files(Path(root)):
        meta = read_tags(audio)
        artist, title = meta.artist, meta.title
        norm_key = normalize_track(artist, title).norm_key
        conn.execute(
            "INSERT OR IGNORE INTO memberships (norm_key, playlist) VALUES (?,?)",
            (norm_key, playlist_of(audio, Path(root))),
        )
        cursor = conn.execute(
            "INSERT OR IGNORE INTO tracks (norm_key, artist, title, path, updated_at) VALUES (?,?,?,?,?)",
            (norm_key, artist, title, str(audio), now),
        )
        if cursor.rowcount:
            new += 1
            continue
        row = conn.execute("SELECT path FROM tracks WHERE norm_key=?", (norm_key,)).fetchone()
        if row and not Path(row[0]).exists():
            conn.execute("UPDATE tracks SET path=? WHERE norm_key=?", (str(audio), norm_key))
    conn.commit()
    return new


def set_verdict(conn: sqlite3.Connection, norm_key: str, verdict: str) -> None:
    if verdict not in VALID_VERDICTS:
        raise ValueError(f"verdict must be one of {VALID_VERDICTS}: {verdict!r}")
    conn.execute("UPDATE tracks SET verdict=?, updated_at=? WHERE norm_key=?", (verdict, _now(), norm_key))
    conn.commit()


def energy_to_colour(energy: int) -> str:
    try:
        return _ENERGY_COLOUR[energy]
    except KeyError:
        raise ValueError(f"energy out of range 1-10: {energy!r}") from None


def build_comment(energy: int, moods: list[str] | None, slot: str | None) -> str:
    """The hashtag comment Rekordbox shows for a tagged track."""
    parts = [f"#E{energy}"] + [f"#{mood}" for mood in (moods or [])]
    if slot:
        parts.append(f"#{slot}")
    return " ".join(parts)


def set_vibe(conn: sqlite3.Connection, norm_key: str, energy: int, moods: list[str], slot: str | None) -> None:
    if not 1 <= energy <= 10:
        raise ValueError(f"energy out of range 1-10: {energy!r}")
    conn.execute(
        "UPDATE tracks SET energy=?, moods=?, slot=?, updated_at=? WHERE norm_key=?",
        (energy, json.dumps(moods or []), slot, _now(), norm_key),
    )
    conn.commit()


def set_genre(conn: sqlite3.Connection, norm_key: str, genre: str | None) -> None:
    """Override a track's genre; a blank value reverts to the folder-derived genre."""
    conn.execute("UPDATE tracks SET genre=?, updated_at=? WHERE norm_key=?", (genre or None, _now(), norm_key))
    conn.commit()


def _rows_to_queue(rows: Iterable[tuple[str, str, str, str, str | None]]) -> list[dict[str, str]]:
    return [
        {"norm_key": nk, "artist": a, "title": t, "genre": g or genre_from_organized_path(Path(p)), "path": p}
        for nk, a, t, p, g in rows
    ]


def _queue(conn: sqlite3.Connection, condition: str, limit: int | None, playlist: str | None) -> list[dict[str, str]]:
    """Rows matching `condition`, which is one of this module's own SQL literals.

    `condition` is interpolated, so it must never carry caller data; the two
    callers below pass constants. Every value — playlist, limit — is a parameter.
    """
    # RANDOM() so a batch isn't one artist in alphabetical order.
    select = "SELECT t.norm_key, t.artist, t.title, t.path, t.genre FROM tracks t"
    if playlist:
        sql = f"{select} JOIN memberships m ON m.norm_key=t.norm_key WHERE m.playlist=? AND {condition}"
        params: list = [playlist]
    else:
        sql = f"{select} WHERE {condition}"
        params = []
    sql += " ORDER BY RANDOM()"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return _rows_to_queue(conn.execute(sql, params).fetchall())


def queue(conn: sqlite3.Connection, limit: int | None = None, playlist: str | None = None) -> list[dict[str, str]]:
    """Tracks still awaiting a keep / cull / skip verdict."""
    return _queue(conn, "t.verdict IS NULL", limit, playlist)


def vibe_queue(conn: sqlite3.Connection, limit: int | None = None, playlist: str | None = None) -> list[dict[str, str]]:
    """Kept tracks that have no energy rating yet."""
    return _queue(conn, "t.verdict='keep' AND t.energy IS NULL", limit, playlist)


def tallies(conn: sqlite3.Connection) -> dict[str, int]:
    counts = dict.fromkeys(VALID_VERDICTS, 0)
    for verdict, count in conn.execute(
        "SELECT verdict, COUNT(*) FROM tracks WHERE verdict IS NOT NULL GROUP BY verdict"
    ):
        if verdict in counts:
            counts[verdict] = count
    return counts


def pending_count(conn: sqlite3.Connection, mode: str = "triage", playlist: str | None = None) -> int:
    """How many tracks still await a decision in `mode` ("triage" or "vibe")."""
    # `mode` picks between two fixed conditions rather than reaching the SQL itself.
    condition = "t.verdict='keep' AND t.energy IS NULL" if mode == "vibe" else "t.verdict IS NULL"
    if playlist:
        sql = (
            "SELECT COUNT(*) FROM tracks t JOIN memberships m ON m.norm_key=t.norm_key "
            f"WHERE m.playlist=? AND {condition}"
        )
        return int(conn.execute(sql, (playlist,)).fetchone()[0])
    return int(conn.execute(f"SELECT COUNT(*) FROM tracks t WHERE {condition}").fetchone()[0])


def playlists_overview(conn: sqlite3.Connection) -> list[dict[str, object]]:
    """Per-playlist progress: total tracks, still to triage, kept but untagged."""
    rows = conn.execute(
        "SELECT m.playlist, COUNT(*) AS total, "
        "SUM(CASE WHEN t.verdict IS NULL THEN 1 ELSE 0 END) AS pending, "
        "SUM(CASE WHEN t.verdict='keep' AND t.energy IS NULL THEN 1 ELSE 0 END) AS untagged "
        "FROM memberships m JOIN tracks t ON t.norm_key=m.norm_key GROUP BY m.playlist ORDER BY m.playlist"
    ).fetchall()
    return [
        {"playlist": playlist, "total": total, "pending": pending, "untagged": untagged}
        for playlist, total, pending, untagged in rows
    ]


def genres_available(conn: sqlite3.Connection) -> list[str]:
    """Distinct genres present in the library (override if set, else folder genre)."""
    genres = set()
    for path, genre in conn.execute("SELECT path, genre FROM tracks"):
        genres.add(genre or genre_from_organized_path(Path(path)) or "Unknown")
    return sorted(genres)


def compute_stats(conn: sqlite3.Connection) -> dict[str, object]:
    """Aggregate the database into the dashboard payload. Safe on an empty database."""
    rows = conn.execute("SELECT verdict, energy, moods, slot, path, artist, updated_at FROM tracks").fetchall()
    keep = cull = skip = untouched = tagged = energy_sum = 0
    energy_hist = [0] * 11  # index 0 unused; energies run 1..10
    moods: Counter = Counter()
    slots: Counter = Counter()
    artists: Counter = Counter()
    activity: Counter = Counter()
    genres: dict[str, dict[str, int]] = {}

    for verdict, energy, moods_json, slot, path, artist, updated in rows:
        if verdict == "keep":
            keep += 1
        elif verdict == "cull":
            cull += 1
        elif verdict == "skip":
            skip += 1
        else:
            untouched += 1
        if energy:
            tagged += 1
            energy_hist[energy] += 1
            energy_sum += energy
            for mood in json.loads(moods_json or "[]"):
                moods[mood] += 1
            if slot:
                slots[slot] += 1
        genre = genre_from_organized_path(Path(path)) or "Unknown"
        bucket = genres.setdefault(genre, {"total": 0, "keep": 0, "cull": 0})
        bucket["total"] += 1
        if verdict in ("keep", "cull"):
            bucket[verdict] += 1
        if artist:
            artists[artist] += 1
        if verdict and updated:
            activity[updated[:10]] += 1

    decided = keep + cull
    return {
        "total": len(rows),
        "keep": keep,
        "cull": cull,
        "skip": skip,
        "untouched": untouched,
        "judged": keep + cull + skip,
        "tagged": tagged,
        "keep_untagged": keep - tagged if keep > tagged else 0,
        "keep_rate": round(keep / decided * 100) if decided else 0,
        "avg_energy": round(energy_sum / tagged, 1) if tagged else 0,
        "energy_hist": energy_hist[1:],
        "moods": moods.most_common(12),
        "slots": [[slot, slots.get(slot, 0)] for slot in SLOTS],
        "genres": [
            {"genre": name, **counts} for name, counts in sorted(genres.items(), key=lambda kv: -kv[1]["total"])[:8]
        ],
        "artists": artists.most_common(8),
        "activity": sorted(activity.items())[-14:],  # last 14 active days
    }


# ── read-only view for the XML builders ─────────────────────────────────────


class Vibe(TypedDict):
    """One track's vibe tags, as the XML builders consume them."""

    energy: int
    moods: list[str]
    slot: str | None


@dataclass(frozen=True)
class Curation:
    """Everything the XML builders need from a curation database."""

    vibes: dict[str, Vibe] = field(default_factory=dict)
    culled: frozenset[str] = frozenset()
    genre_overrides: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, db_path: str | Path) -> Curation:
        """Read a curation database, or return an empty view when it doesn't exist."""
        if not Path(db_path).exists():
            return cls()
        conn = sqlite3.connect(str(db_path))
        try:
            vibe_rows = conn.execute(
                "SELECT norm_key, energy, moods, slot FROM tracks WHERE energy IS NOT NULL"
            ).fetchall()
            culled = conn.execute("SELECT norm_key FROM tracks WHERE verdict='cull'").fetchall()
            overrides = conn.execute(
                "SELECT norm_key, genre FROM tracks WHERE genre IS NOT NULL AND genre<>''"
            ).fetchall()
        except sqlite3.DatabaseError:
            return cls()
        finally:
            conn.close()
        return cls(
            vibes={
                nk: {"energy": energy, "moods": json.loads(moods or "[]"), "slot": slot}
                for nk, energy, moods, slot in vibe_rows
            },
            culled=frozenset(nk for (nk,) in culled),
            genre_overrides=dict(overrides),
        )

    def is_culled(self, norm_key: str) -> bool:
        return norm_key in self.culled

    def genre_for(self, norm_key: str) -> str | None:
        return self.genre_overrides.get(norm_key)

    def vibe_attrs(self, norm_key: str) -> dict[str, str]:
        """{} or {"Colour": hex, "Comments": hashtags} for a tagged track."""
        vibe = self.vibes.get(norm_key)
        if not vibe:
            return {}
        return {
            "Colour": energy_to_colour(vibe["energy"]),
            "Comments": build_comment(vibe["energy"], vibe["moods"], vibe["slot"]),
        }
