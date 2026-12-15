"""Local web UI for reviewing the uncertain fuller-version candidates by ear.

For each row the identity gate could not settle, the page shows the current
library file next to the candidate as waveforms, plays either on a keypress, and
records a vote: yes marks the row approved, no marks it rejected. "Apply
approved" then runs the real swap on everything approved, through the same gates
as the CLI.

Because that last step moves files, the request guards in
`local_server.LocalHandler` matter here more than anywhere: `POST /api/apply`
is reachable only from this server's own page. The page, its waveform renderer
and the audio are all served locally, so nothing needs the network, and both
sides of a comparison are addressed by queue position — a path out of the
database is re-checked against the library root before a byte is read.
"""

from __future__ import annotations

import json
import logging
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypedDict, cast

from . import extended, local_server
from .local_server import HttpError, LocalHandler

DEFAULT_PORT = 8765

log = logging.getLogger(__name__)


class ReviewRow(TypedDict):
    """One comparison the page shows: the library file against its candidate."""

    idx: int
    path: str  # the library file
    staged: str  # the candidate, staged for the swap
    title: str
    artist: str
    mix: str  # the Beatport mix name the candidate was matched to
    cand_secs: int
    cur_secs: int


@dataclass
class _State:
    """Everything a request needs; set once by `serve`."""

    db_path: Path
    #: Containment roots for audio: the library and the staging dir candidates
    #: are copied into (which normally sits inside the library).
    roots: list[Path]
    queue: list[ReviewRow] = field(default_factory=list)
    #: The library root whose master.xml a swap from this UI must rebuild. None
    #: falls back to the queue database's own directory, which is where the CLI
    #: and this server both keep it.
    library_root: Path | None = None


def load_queue(db_path: str | Path) -> list[ReviewRow]:
    """The reviewable rows: uncertain identity, with both files still present."""
    db = extended.get_db(db_path)
    try:
        rows = extended.list_queue(db, status="review")
    finally:
        db.close()

    queue: list[ReviewRow] = []
    for row in rows:
        if row["identity"] != "uncertain":
            continue
        evidence = json.loads(row["evidence"] or "{}")
        staged = evidence.get("staged_path")
        if not staged or not Path(staged).exists() or not Path(row["path"]).exists():
            continue
        queue.append(
            {
                "idx": len(queue),
                "path": row["path"],
                "staged": staged,
                "title": row["title"],
                "artist": row["artist"],
                "mix": evidence.get("mix_name", ""),
                "cand_secs": int((row["candidate_ms"] or 0) / 1000),
                "cur_secs": int((row["duration_ms"] or 0) / 1000),
            }
        )
    return queue


def _public(row: ReviewRow) -> dict[str, object]:
    """A queue row without the two absolute paths the page has no use for."""
    return {key: value for key, value in row.items() if key not in ("path", "staged")}


class Handler(LocalHandler):
    """Routes for the review UI. Guards and error handling live in LocalHandler."""

    assets = {
        "/": ("review.html", "text/html; charset=utf-8"),
        "/static/waveform.js": ("waveform.js", "text/javascript; charset=utf-8"),
    }

    @property
    def state(self) -> _State:
        # make_server() is called with this handler and this state; the server holds
        # it as Any because it serves both UIs.
        return cast(_State, self.server.state)

    def handle_get(self, path: str, params: dict[str, list[str]]) -> None:
        if path == "/api/queue":
            return self.send_json(200, [_public(row) for row in self.state.queue])
        if path.startswith("/audio/"):
            parts = path.split("/")
            if len(parts) != 4 or parts[2] not in ("current", "candidate"):
                raise HttpError(404, "no such endpoint")
            index = local_server.require_index(parts[3], len(self.state.queue))
            row = self.state.queue[index]
            return self.send_audio(row["staged"] if parts[2] == "candidate" else row["path"], self.state.roots)
        raise HttpError(404, "no such endpoint")

    def handle_post(self, path: str, body: dict[str, Any]) -> None:
        if path == "/api/vote":
            index = local_server.require_index(body.get("idx"), len(self.state.queue))
            vote = local_server.require_choice(body, "vote", ("yes", "no"))
            with closing(extended.get_db(self.state.db_path)) as db:
                extended.set_status(db, self.state.queue[index]["path"], "approved" if vote == "yes" else "rejected")
            return self.send_json(200, {"ok": True})
        if path == "/api/apply":
            return self.send_json(200, {"swapped": self._apply()})
        raise HttpError(404, "no such endpoint")

    def _apply(self) -> int:
        """Swap every approved row, through the same gates as the CLI."""
        swapped = 0
        with closing(extended.get_db(self.state.db_path)) as db:
            for row in extended.list_queue(db, status="approved"):
                outcome = extended.apply_row(db, row, library_root=self.state.library_root)
                log.info("apply %s: %s", row["path"], outcome.message)
                if outcome.swapped:
                    swapped += 1
        return swapped


def serve(db_path: Path, root: Path, port: int = DEFAULT_PORT) -> None:
    """Load the review queue from `db_path` and serve the UI until interrupted."""
    roots = [Path(root).resolve(), extended.staging_dir_for(Path(root)).resolve()]
    state = _State(Path(db_path), roots, load_queue(db_path), library_root=Path(root).resolve())
    server = local_server.make_server(Handler, port, state)
    print(f"{len(server.state.queue)} uncertain candidate(s) to review.")
    print(f"Open http://127.0.0.1:{server.server_address[1]}   (Ctrl+C to stop)")
    local_server.run(server)
