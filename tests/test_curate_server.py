"""The triage UI's HTTP surface: request guards, validation and file serving.

Every test boots the real server on an ephemeral port against a temporary
library and database. Audio bytes here are filler — nothing in the server
decodes them, and the tests that matter are about which files it agrees to read
at all.
"""

from __future__ import annotations

import re
import sqlite3
from urllib.parse import urlencode

import pytest
from _ui_client import call, running, same_origin

from rekordboxaz import curate_server, curation_db, local_server

AUDIO = bytes(range(256)) * 4  # 1024 bytes, enough to ask for a range of
#: The fixture track, named the way the page names it: its key and the playlist on show.
TRACK = {"norm_key": "artist|title", "playlist": "pl"}


def _add_track(
    db_path, norm_key: str, path, *, artist: str = "Artist", title: str = "Title", playlist: str = "pl"
) -> None:
    conn = curation_db.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tracks (norm_key, artist, title, path, updated_at) VALUES (?,?,?,?,?)",
            (norm_key, artist, title, str(path), "2024-01-01T00:00:00+00:00"),
        )
        conn.execute("INSERT INTO memberships (norm_key, playlist) VALUES (?,?)", (norm_key, playlist))
        conn.commit()
    finally:
        conn.close()


def _verdict_of(db_path, norm_key: str) -> tuple:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT verdict, energy, moods, slot, genre FROM tracks WHERE norm_key=?", (norm_key,)
        ).fetchone()
    finally:
        conn.close()


@pytest.fixture
def library(tmp_path):
    """A root holding one organized track, and the curation database for it."""
    audio = tmp_path / "pl/organized/House/Artist/Artist - Title.m4a"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(AUDIO)
    db_path = tmp_path / "curation.db"
    _add_track(db_path, "artist|title", audio)
    return tmp_path, db_path


@pytest.fixture
def server(library):
    root, db_path = library
    with running(curate_server.Handler, curate_server._State(root, db_path)) as srv:
        yield srv


@pytest.fixture
def two_playlists(tmp_path):
    """Two playlists with one track each, whose bytes say which one was served."""
    db_path = tmp_path / "curation.db"
    for name in ("A", "B"):
        audio = tmp_path / f"{name}/organized/House/{name}/{name}.m4a"
        audio.parent.mkdir(parents=True)
        audio.write_bytes(name.encode() * 64)
        _add_track(db_path, f"{name.lower()}|track", audio, playlist=name)
    return tmp_path, db_path


def _audio(srv, norm_key: str, playlist: str = "", **kwargs):
    """What the page's waveform asks for: one track, in the playlist the page is showing."""
    return call(srv, "/audio?" + urlencode({"norm_key": norm_key, "playlist": playlist}), **kwargs)


# ── the page and its assets ─────────────────────────────────────────────────


def test_the_page_and_its_waveform_come_from_this_server(server):
    page = call(server, "/")
    assert page.status == 200
    assert page.headers["content-type"] == "text/html; charset=utf-8"
    assert "/static/waveform.js" in page.text
    assert "unpkg.com" not in page.text and "wavesurfer" not in page.text.lower()

    script = call(server, "/static/waveform.js")
    assert script.status == 200
    assert script.headers["content-type"].startswith("text/javascript")
    assert "window.Waveform" in script.text


def test_responses_carry_the_security_headers(server):
    for path in ("/", "/api/stats"):
        response = call(server, path)
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["cache-control"] == "no-store"
        assert "default-src 'none'" in response.headers["content-security-policy"]
        assert "access-control-allow-origin" not in response.headers


# ── cross-site request forgery and DNS rebinding ────────────────────────────


def test_a_foreign_origin_is_refused(server, library):
    response = call(
        server,
        "/api/verdict",
        method="POST",
        origin="http://evil.example",
        json_body={**TRACK, "verdict": "cull"},
    )
    assert response.status == 403
    assert "cross-origin" in response.json()["error"]
    assert _verdict_of(library[1], "artist|title")[0] is None


def test_a_rebound_host_is_refused_on_reads_too(server):
    port = server.server_address[1]
    assert call(server, "/", host=f"evil.example:{port}").status == 403
    assert call(server, "/api/stats", host=f"library.test:{port}").status == 403
    # The right name on the wrong port is still wrong.
    assert call(server, "/", host="127.0.0.1:1").status == 403


def test_a_post_without_the_json_content_type_is_refused(server, library):
    response = call(
        server,
        "/api/verdict",
        method="POST",
        body='{"norm_key": "artist|title", "verdict": "cull"}',
        headers={"Content-Type": "text/plain"},
    )
    assert response.status == 403
    assert _verdict_of(library[1], "artist|title")[0] is None


def test_a_preflight_is_never_answered_with_cors(server):
    response = call(server, "/api/verdict", method="OPTIONS", origin="http://evil.example")
    assert response.status == 405
    assert "access-control-allow-origin" not in response.headers
    assert "access-control-allow-methods" not in response.headers


# ── the write endpoints ─────────────────────────────────────────────────────


def test_a_same_origin_json_post_records_the_verdict(server, library):
    response = call(
        server,
        "/api/verdict",
        method="POST",
        origin=same_origin(server),
        json_body={**TRACK, "verdict": "cull"},
    )
    assert response.status == 200 and response.json() == {"ok": True}
    assert _verdict_of(library[1], "artist|title")[0] == "cull"


def test_vibe_and_genre_round_trip(server, library):
    assert (
        call(
            server,
            "/api/vibe",
            method="POST",
            json_body={**TRACK, "energy": 7, "moods": ["dark", "rolling"], "slot": "peak"},
        ).status
        == 200
    )
    assert call(server, "/api/genre", method="POST", json_body={**TRACK, "genre": "Tech House"}).status == 200
    _verdict, energy, moods, slot, genre = _verdict_of(library[1], "artist|title")
    assert (energy, slot, genre) == (7, "peak", "Tech House")
    assert "dark" in moods


@pytest.mark.parametrize(
    ("path", "body", "status"),
    [
        ("/api/verdict", {"playlist": "pl", "verdict": "cull"}, 400),  # no norm_key
        ("/api/verdict", {"norm_key": 7, "playlist": "pl", "verdict": "cull"}, 400),  # wrong type
        ("/api/verdict", {"norm_key": "artist|title", "verdict": "cull"}, 400),  # no playlist
        ("/api/verdict", {**TRACK, "playlist": 7, "verdict": "cull"}, 400),
        ("/api/verdict", {**TRACK, "playlist": "p" * 201, "verdict": "cull"}, 400),
        ("/api/verdict", {**TRACK, "verdict": "burn"}, 400),  # not a verdict
        ("/api/verdict", TRACK, 400),  # no verdict
        ("/api/verdict", {**TRACK, "norm_key": "nobody", "verdict": "cull"}, 404),  # unknown track
        ("/api/verdict", {**TRACK, "playlist": "elsewhere", "verdict": "cull"}, 404),  # not in that playlist
        ("/api/vibe", {**TRACK, "energy": 99}, 400),
        ("/api/vibe", {**TRACK, "energy": "7"}, 400),
        ("/api/vibe", {**TRACK, "energy": True}, 400),
        ("/api/vibe", {**TRACK, "energy": 5, "moods": "dark"}, 400),
        ("/api/vibe", {**TRACK, "energy": 5, "moods": ["spicy"]}, 400),
        ("/api/vibe", {**TRACK, "energy": 5, "slot": "encore"}, 400),
        ("/api/genre", {**TRACK, "genre": ["x"]}, 400),
        ("/api/genre", {**TRACK, "genre": "g" * 200}, 400),
        ("/api/nope", TRACK, 404),
    ],
)
def test_bad_input_is_a_4xx_with_a_json_error(server, path, body, status):
    response = call(server, path, method="POST", json_body=body)
    assert response.status == status
    assert response.headers["content-type"] == "application/json"
    assert response.json()["error"]


@pytest.mark.parametrize("body", ["{", "[1,2]", '"text"', "\xff"])
def test_a_body_that_is_not_a_json_object_is_rejected(server, body):
    response = call(
        server, "/api/verdict", method="POST", body=body.encode("latin-1"), headers={"Content-Type": "application/json"}
    )
    assert response.status == 400
    assert response.json()["error"]


def test_an_oversized_body_is_refused_before_it_is_parsed(server):
    blob = "x" * (local_server.MAX_BODY_BYTES + 1)
    response = call(server, "/api/verdict", method="POST", body=blob, headers={"Content-Type": "application/json"})
    assert response.status == 413
    assert response.json()["error"]


def test_unknown_routes_and_methods_answer_with_json(server):
    missing = call(server, "/api/nope")
    assert missing.status == 404 and missing.json()["error"]

    refused = call(server, "/api/verdict", method="DELETE")
    assert refused.status == 405 and refused.json()["error"]


# ── the read endpoints ──────────────────────────────────────────────────────


def test_the_queue_payload_keeps_file_paths_to_itself(server):
    payload = call(server, "/api/queue?mode=triage&limit=10").json()
    assert [row["norm_key"] for row in payload["queue"]] == ["artist|title"]
    assert all("path" not in row for row in payload["queue"])
    assert payload["remaining"] == 1 and payload["tallies"]["keep"] == 0

    vibe = call(server, "/api/queue?mode=vibe").json()
    assert vibe["moods"] and vibe["slots"] and "genres" in vibe


@pytest.mark.parametrize("query", ["mode=sideways", "mode=triage&limit=soon", "playlist=" + "p" * 201])
def test_queue_parameters_are_validated(server, query):
    response = call(server, f"/api/queue?{query}")
    assert response.status == 400 and response.json()["error"]


def test_playlists_and_stats_are_served(server):
    assert call(server, "/api/playlists").json()[0]["playlist"] == "pl"
    assert call(server, "/api/stats").json()["total"] == 1


# ── audio ───────────────────────────────────────────────────────────────────


def test_audio_is_served_by_track_and_playlist(server):
    response = _audio(server, "artist|title", "pl")
    assert response.status == 200
    assert response.body == AUDIO
    assert response.headers["content-type"] == "audio/mp4"
    assert response.headers["accept-ranges"] == "bytes"


def test_a_range_request_returns_just_that_span(server):
    partial = _audio(server, "artist|title", "pl", headers={"Range": "bytes=10-19"})
    assert partial.status == 206
    assert partial.body == AUDIO[10:20]
    assert partial.headers["content-range"] == f"bytes 10-19/{len(AUDIO)}"

    tail = _audio(server, "artist|title", "pl", headers={"Range": "bytes=-8"})
    assert tail.status == 206 and tail.body == AUDIO[-8:]

    unsatisfiable = _audio(server, "artist|title", "pl", headers={"Range": f"bytes={len(AUDIO) + 5}-"})
    assert unsatisfiable.status == 416
    assert unsatisfiable.headers["content-range"] == f"bytes */{len(AUDIO)}"

    nonsense = _audio(server, "artist|title", "pl", headers={"Range": "furlongs=1-2"})
    assert nonsense.status == 200 and nonsense.body == AUDIO


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/audio", 400),  # no track named
        ("/audio?norm_key=", 400),
        ("/audio?norm_key=" + "k" * 501, 400),
        ("/audio?norm_key=artist%7Ctitle&playlist=" + "p" * 201, 400),
        ("/audio?norm_key=nobody&playlist=pl", 404),
        ("/audio?norm_key=artist%7Ctitle&playlist=elsewhere", 404),  # not in that playlist
        ("/audio/0", 404),  # queue positions are not addresses
    ],
)
def test_an_audio_request_must_name_a_track_in_its_playlist(server, path, status):
    response = call(server, path)
    assert response.status == status and response.json()["error"]


def test_two_tabs_on_different_playlists_each_hear_and_tag_their_own_card(two_playlists):
    root, db_path = two_playlists
    with running(curate_server.Handler, curate_server._State(root, db_path)) as srv:
        card_a = call(srv, "/api/queue?mode=triage&limit=20&playlist=A").json()["queue"][0]
        card_b = call(srv, "/api/queue?mode=triage&limit=20&playlist=B").json()["queue"][0]  # B loads after A

        assert _audio(srv, card_a["norm_key"], "A").body == b"A" * 64
        assert _audio(srv, card_b["norm_key"], "B").body == b"B" * 64
        verdict = {"norm_key": card_a["norm_key"], "playlist": "A", "verdict": "cull"}
        assert call(srv, "/api/verdict", method="POST", json_body=verdict).status == 200

    assert _verdict_of(db_path, "a|track")[0] == "cull"
    assert _verdict_of(db_path, "b|track")[0] is None


def test_a_track_outside_the_named_playlist_is_neither_played_nor_tagged(two_playlists):
    root, db_path = two_playlists
    with running(curate_server.Handler, curate_server._State(root, db_path)) as srv:
        assert _audio(srv, "b|track", "A").status == 404
        assert _audio(srv, "b|track", "").body == b"B" * 64  # "" is the whole library
        vibe = {"norm_key": "b|track", "playlist": "A", "energy": 7}
        assert call(srv, "/api/vibe", method="POST", json_body=vibe).status == 404

    assert _verdict_of(db_path, "b|track") == (None, None, None, None, None)


def test_a_database_row_pointing_outside_the_library_serves_nothing(tmp_path):
    root = tmp_path / "library"
    (root / "pl/organized").mkdir(parents=True)
    secret = tmp_path / "secret.m4a"
    secret.write_bytes(b"PRIVATE")
    db_path = root / "curation.db"
    _add_track(db_path, "escape|row", secret)

    with running(curate_server.Handler, curate_server._State(root, db_path)) as srv:
        response = _audio(srv, "escape|row")
        assert response.status == 403
        assert b"PRIVATE" not in response.body


def test_a_traversing_or_symlinked_row_serves_nothing(tmp_path):
    root = tmp_path / "library"
    organized = root / "pl/organized/House/Artist"
    organized.mkdir(parents=True)
    secret = tmp_path / "secret.m4a"
    secret.write_bytes(b"PRIVATE")
    link = organized / "link.m4a"
    link.symlink_to(secret)

    db_path = root / "curation.db"
    _add_track(db_path, "dots|row", root / "pl/organized/../../../secret.m4a")
    _add_track(db_path, "link|row", link)

    with running(curate_server.Handler, curate_server._State(root, db_path)) as srv:
        for norm_key in ("dots|row", "link|row"):
            response = _audio(srv, norm_key)
            assert response.status == 403, response.body
            assert b"PRIVATE" not in response.body


def test_a_row_with_an_unplayable_extension_is_refused(tmp_path):
    root = tmp_path / "library"
    notes = root / "pl/organized/House/Artist/notes.txt"
    notes.parent.mkdir(parents=True)
    notes.write_text("not audio", encoding="utf-8")
    db_path = root / "curation.db"
    _add_track(db_path, "text|row", notes)

    with running(curate_server.Handler, curate_server._State(root, db_path)) as srv:
        response = _audio(srv, "text|row")
        assert response.status == 415
        assert b"not audio" not in response.body


def test_a_row_whose_file_is_gone_is_a_404(tmp_path):
    root = tmp_path / "library"
    (root / "pl/organized").mkdir(parents=True)
    db_path = root / "curation.db"
    _add_track(db_path, "gone|row", root / "pl/organized/House/A/gone.m4a")

    with running(curate_server.Handler, curate_server._State(root, db_path)) as srv:
        assert _audio(srv, "gone|row").status == 404


# ── untrusted metadata ──────────────────────────────────────────────────────


def test_track_metadata_never_reaches_the_html(tmp_path):
    """Tags are untrusted, so the server renders none of them into the page."""
    root = tmp_path / "library"
    audio = root / "pl/organized/House/Artist/x.m4a"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(AUDIO)
    nasty = '</script><script>alert("xss")</script>'
    db_path = root / "curation.db"
    _add_track(db_path, "nasty|row", audio, artist=nasty, title=nasty)

    with running(curate_server.Handler, curate_server._State(root, db_path)) as srv:
        page = call(srv, "/")
        assert page.status == 200
        assert "alert(" not in page.text
        assert page.text == local_server.asset("curate.html")

        payload = call(srv, "/api/queue").json()
        assert payload["queue"][0]["artist"] == nasty  # carried as data, not markup


def test_an_unexpected_failure_is_a_500_that_leaks_nothing(server, monkeypatch, caplog):
    def explode(_conn):
        raise sqlite3.OperationalError("no such column: secret_column_name")

    monkeypatch.setattr(curation_db, "compute_stats", explode)
    with caplog.at_level("ERROR"):
        response = call(server, "/api/stats")

    assert response.status == 500
    assert response.json() == {"error": "internal server error"}
    assert b"secret_column_name" not in response.body and b"Traceback" not in response.body
    assert "GET /api/stats failed" in caplog.text  # logged in full, server-side only


# ── starting and stopping ───────────────────────────────────────────────────


def test_a_port_already_in_use_is_reported_not_raised_as_an_oserror(server):
    with pytest.raises(ValueError, match="cannot serve on port"):
        local_server.make_server(curate_server.Handler, server.server_address[1])


def test_ctrl_c_closes_the_socket(monkeypatch, capsys):
    server = local_server.make_server(curate_server.Handler, 0)

    def interrupt() -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(server, "serve_forever", interrupt)
    local_server.run(server)

    assert "stopped" in capsys.readouterr().out
    assert server.socket.fileno() == -1


def test_the_page_escapes_quotes_as_well_as_angle_brackets():
    """The page builds attributes out of that metadata, so esc() must cover quotes."""
    for name in ("curate.html", "review.html"):
        page = local_server.asset(name)
        escaped = re.search(r"function esc\(s\)\{.*?replace\(/\[([^\]]+)\]/g", page)
        assert escaped, name
        assert set(escaped.group(1)) >= set("&<>\"'"), name
