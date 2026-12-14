"""Local web UI for triaging the library by ear: keep / cull / skip each track.

Scans every `organized/` tree under the library root, dedupes by normalized
identity so each unique track gets one card, and records the verdict in
`curation.db`. A cull is a mark only — nothing on disk is deleted; the XML
builders leave culled tracks out of the export.

A second mode tags kept tracks with an energy rating, moods and a set slot,
which the XML builders turn into Rekordbox track colours and comments.

The page, its waveform renderer and the audio all come from this server, so the
whole UI works with the network unplugged. It serves on 127.0.0.1 only, and
`local_server.LocalHandler` holds the request guards and response headers that
keep another page in the same browser from using it. Audio is addressed by
position in the queue the page is showing, and every path out of the database is
re-checked against the library root before a byte is read.
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from . import curation_db, local_server
from .curation_db import MOODS, SLOTS, VALID_VERDICTS
from .local_server import HttpError, LocalHandler

DEFAULT_PORT = 8770

MODES = ("triage", "vibe")
#: A batch is 10-50 cards in the UI; the cap is only here to bound the query.
MAX_LIMIT = 500
MAX_PLAYLIST_CHARS = 200
MAX_GENRE_CHARS = 120
#: norm_key is derived from tags, so it is bounded but not short.
MAX_KEY_CHARS = 500

log = logging.getLogger(__name__)


@dataclass
class _State:
    """Everything a request needs; set once by `serve`."""

    root: Path
    db_path: Path
    #: The queue the page is showing. `/audio/<i>` indexes it, so it is replaced
    #: whenever the page asks for a new batch.
    queue: list[dict[str, str]] = field(default_factory=list)


def _one(params: dict[str, list[str]], name: str, default: str = "") -> str:
    values = params.get(name) or []
    return values[0] if values else default


def _public(row: dict[str, str]) -> dict[str, str]:
    """A queue row without its absolute path — the page addresses audio by index."""
    return {key: value for key, value in row.items() if key != "path"}


def _slot_of(body: dict[str, Any]) -> str | None:
    return None if body.get("slot") is None else local_server.require_choice(body, "slot", SLOTS)


def _write_verdict(conn: sqlite3.Connection, norm_key: str, body: dict[str, Any]) -> None:
    curation_db.set_verdict(conn, norm_key, local_server.require_choice(body, "verdict", VALID_VERDICTS))


def _write_vibe(conn: sqlite3.Connection, norm_key: str, body: dict[str, Any]) -> None:
    curation_db.set_vibe(
        conn,
        norm_key,
        local_server.require_int(body, "energy", 1, 10),
        local_server.optional_choices(body, "moods", MOODS),
        _slot_of(body),
    )


def _write_genre(conn: sqlite3.Connection, norm_key: str, body: dict[str, Any]) -> None:
    genre = local_server.require_str(body, "genre", max_length=MAX_GENRE_CHARS, allow_empty=True)
    curation_db.set_genre(conn, norm_key, genre or None)


#: One writer per endpoint. Each validates its own fields and raises HttpError.
_WRITERS = {
    "/api/verdict": _write_verdict,
    "/api/vibe": _write_vibe,
    "/api/genre": _write_genre,
}


class Handler(LocalHandler):
    """Routes for the triage UI. Guards and error handling live in LocalHandler."""

    assets = {
        "/": ("curate.html", "text/html; charset=utf-8"),
        "/static/waveform.js": ("waveform.js", "text/javascript; charset=utf-8"),
    }

    @property
    def state(self) -> _State:
        # make_server() is called with this handler and this state; the server holds
        # it as Any because it serves both UIs.
        return cast(_State, self.server.state)

    def _db(self) -> sqlite3.Connection:
        return curation_db.connect(self.state.db_path)

    def handle_get(self, path: str, params: dict[str, list[str]]) -> None:
        if path == "/api/queue":
            return self.send_json(200, self._queue_payload(params))
        if path == "/api/playlists":
            with closing(self._db()) as conn:
                return self.send_json(200, curation_db.playlists_overview(conn))
        if path == "/api/stats":
            with closing(self._db()) as conn:
                return self.send_json(200, curation_db.compute_stats(conn))
        if path.startswith("/audio/"):
            index = local_server.require_index(path[len("/audio/") :], len(self.state.queue))
            return self.send_audio(self.state.queue[index]["path"], [self.state.root])
        raise HttpError(404, "no such endpoint")

    def handle_post(self, path: str, body: dict[str, Any]) -> None:
        write = _WRITERS.get(path)
        if write is None:
            raise HttpError(404, "no such endpoint")
        norm_key = local_server.require_str(body, "norm_key", max_length=MAX_KEY_CHARS)
        with closing(self._db()) as conn:
            if not conn.execute("SELECT 1 FROM tracks WHERE norm_key=?", (norm_key,)).fetchone():
                raise HttpError(404, "unknown track")
            write(conn, norm_key, body)
        self.send_json(200, {"ok": True})

    def _queue_payload(self, params: dict[str, list[str]]) -> dict[str, object]:
        mode = _one(params, "mode", "triage")
        if mode not in MODES:
            raise HttpError(400, f"mode must be one of {', '.join(MODES)}")
        raw_limit = _one(params, "limit")
        if raw_limit and not raw_limit.isdigit():
            raise HttpError(400, "limit must be a positive integer")
        limit = min(int(raw_limit), MAX_LIMIT) if raw_limit and int(raw_limit) > 0 else None
        playlist = _one(params, "playlist")[:MAX_PLAYLIST_CHARS] or None  # None = every playlist
        with closing(self._db()) as conn:
            extra: dict[str, object]
            if mode == "vibe":
                self.state.queue = curation_db.vibe_queue(conn, limit, playlist)
                extra = {
                    "moods": list(MOODS),
                    "slots": list(SLOTS),
                    "genres": curation_db.genres_available(conn),
                }
            else:
                self.state.queue = curation_db.queue(conn, limit, playlist)
                extra = {"tallies": curation_db.tallies(conn)}
            return {
                "queue": [_public(row) for row in self.state.queue],
                "remaining": curation_db.pending_count(conn, mode, playlist),
                **extra,
            }


def serve(root: Path, db_path: Path, port: int = DEFAULT_PORT) -> None:
    """Scan `root` into `db_path`, then serve the triage UI until interrupted."""
    server = local_server.make_server(Handler, port, _State(Path(root).resolve(), Path(db_path)))
    with closing(curation_db.connect(db_path)) as conn:
        new = curation_db.scan_into_db(conn, root)
        pending = curation_db.pending_count(conn, "triage")
    print(f"scanned {root}: {new} new unique track(s); {pending} pending triage.")
    print(f"Open http://127.0.0.1:{server.server_address[1]}   (Ctrl+C to stop)")
    local_server.run(server)
