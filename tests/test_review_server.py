"""The review queue, and the HTTP surface the local UI serves it over.

The swap this UI can trigger is destructive, so the request guards are tested
with the swap itself faked out: no test here moves a file.
"""

from __future__ import annotations

import json
import sqlite3
import time

import pytest
from _ui_client import call, running, same_origin

from rekordboxaz import extended, local_server, review_server

AUDIO = bytes(range(256)) * 4


def _queue_row(db, path: str, *, identity: str, staged: str, status: str = "review") -> None:
    db.execute(
        """INSERT INTO queue (path, artist, title, duration_ms, status, identity,
                              candidate_ms, evidence, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            path,
            "orbit7x",
            "Lightgrid",
            198_000,
            status,
            identity,
            634_000,
            json.dumps({"staged_path": staged, "mix_name": "Extended Mix"}),
            time.time(),
        ),
    )
    db.commit()


def test_queue_holds_only_reviewable_rows(tmp_path):
    current = tmp_path / "current.m4a"
    staged = tmp_path / "staged.m4a"
    for path in (current, staged):
        path.write_bytes(b"x")

    db_path = tmp_path / "library_ops.db"
    db = extended.get_db(db_path)
    try:
        _queue_row(db, str(current), identity="uncertain", staged=str(staged))
        # Confirmed identity is not for review.
        _queue_row(db, str(tmp_path / "other.m4a"), identity="confirmed", staged=str(staged))
        # Uncertain, but the staged file is gone.
        _queue_row(db, str(current) + "2", identity="uncertain", staged=str(tmp_path / "missing.m4a"))
        # Uncertain and staged, but not awaiting review.
        _queue_row(db, str(current) + "3", identity="uncertain", staged=str(staged), status="applied")
    finally:
        db.close()

    queue = review_server.load_queue(db_path)

    assert [row["path"] for row in queue] == [str(current)]
    assert queue[0] == {
        "idx": 0,
        "path": str(current),
        "staged": str(staged),
        "title": "Lightgrid",
        "artist": "orbit7x",
        "mix": "Extended Mix",
        "cand_secs": 634,
        "cur_secs": 198,
    }


def test_queue_is_empty_for_a_fresh_database(tmp_path):
    assert review_server.load_queue(tmp_path / "library_ops.db") == []


# ── the served UI ───────────────────────────────────────────────────────────


def _status_of(db_path, path: str) -> str:
    db = sqlite3.connect(str(db_path))
    try:
        return db.execute("SELECT status FROM queue WHERE path=?", (path,)).fetchone()[0]
    finally:
        db.close()


@pytest.fixture
def reviewable(tmp_path):
    """A library root with one reviewable row: current file plus staged candidate."""
    root = tmp_path / "library"
    current = root / "pl/organized/House/orbit7x/orbit7x - Lightgrid.m4a"
    staged = extended.staging_dir_for(root) / "orbit7x - Lightgrid (Extended Mix).m4a"
    for path in (current, staged):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(AUDIO)

    db_path = root / "library_ops.db"
    db = extended.get_db(db_path)
    try:
        _queue_row(db, str(current), identity="uncertain", staged=str(staged))
    finally:
        db.close()
    return root, db_path, str(current)


@pytest.fixture
def server(reviewable):
    root, db_path, _current = reviewable
    state = review_server._State(
        db_path, [root, extended.staging_dir_for(root)], review_server.load_queue(db_path), library_root=root
    )
    with running(review_server.Handler, state) as srv:
        yield srv


def test_the_page_and_its_waveform_come_from_this_server(server):
    page = call(server, "/")
    assert page.status == 200
    assert "/static/waveform.js" in page.text
    assert "unpkg.com" not in page.text and "wavesurfer" not in page.text.lower()
    assert page.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'none'" in page.headers["content-security-policy"]
    assert call(server, "/static/waveform.js").status == 200


def test_the_queue_payload_keeps_file_paths_to_itself(server):
    rows = call(server, "/api/queue").json()
    assert [row["title"] for row in rows] == ["Lightgrid"]
    assert "path" not in rows[0] and "staged" not in rows[0]
    assert rows[0]["idx"] == 0


def test_a_foreign_page_cannot_trigger_a_swap(server, monkeypatch):
    calls = []
    monkeypatch.setattr(
        extended, "apply_row", lambda *a, **k: calls.append(a) or extended.ApplyOutcome(True, "swapped")
    )

    assert call(server, "/api/apply", method="POST", origin="http://evil.example").status == 403
    assert call(server, "/api/apply", method="POST", body="", headers={"Content-Type": "text/plain"}).status == 403
    assert call(server, "/api/apply", method="POST", host="evil.example:1").status == 403
    assert calls == []


def test_apply_swaps_the_approved_rows(server, reviewable, monkeypatch):
    _root, db_path, current = reviewable
    db = extended.get_db(db_path)
    try:
        _queue_row(db, current + ".approved", identity="confirmed", staged=current, status="approved")
    finally:
        db.close()
    seen = []

    def fake_apply(_db, row, **kw):
        seen.append((row["path"], kw.get("library_root")))
        return extended.ApplyOutcome(
            True, "swapped (undo with: rekordboxaz extended restore 2026-01-01-120000-ab12cd34)"
        )

    monkeypatch.setattr(extended, "apply_row", fake_apply)

    response = call(server, "/api/apply", method="POST", origin=same_origin(server), json_body={})
    assert response.status == 200
    assert response.json() == {"swapped": 1}
    # The UI passes its library root, so the swap rebuilds the real master.xml.
    assert seen == [(current + ".approved", reviewable[0])]


def test_the_tally_counts_outcomes_not_words_in_the_message(server, reviewable, monkeypatch):
    """A row that was NOT replaced is not counted, however its message reads.

    The count comes from `ApplyOutcome.swapped`. It used to come from searching the
    message for "swapped", which a refusal that names the swap would have inflated.
    """
    _root, db_path, current = reviewable
    db = extended.get_db(db_path)
    try:
        _queue_row(db, current + ".approved", identity="confirmed", staged=current, status="approved")
    finally:
        db.close()
    monkeypatch.setattr(
        extended,
        "apply_row",
        lambda *a, **k: extended.ApplyOutcome(False, "skipped: this file was already swapped by an earlier run"),
    )

    response = call(server, "/api/apply", method="POST", origin=same_origin(server), json_body={})
    assert response.status == 200
    assert response.json() == {"swapped": 0}


def test_a_vote_is_recorded_by_queue_index(server, reviewable):
    _root, db_path, current = reviewable
    assert call(server, "/api/vote", method="POST", json_body={"idx": 0, "vote": "yes"}).status == 200
    assert _status_of(db_path, current) == "approved"
    assert call(server, "/api/vote", method="POST", json_body={"idx": 0, "vote": "no"}).status == 200
    assert _status_of(db_path, current) == "rejected"


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"idx": 1, "vote": "yes"}, 404),
        ({"idx": -1, "vote": "yes"}, 404),
        ({"idx": "first", "vote": "yes"}, 404),
        ({"idx": 1.5, "vote": "yes"}, 404),
        ({"vote": "yes"}, 404),
        ({"idx": 0}, 400),
        ({"idx": 0, "vote": "maybe"}, 400),
        ({"idx": 0, "vote": 1}, 400),
    ],
)
def test_bad_votes_are_a_4xx_with_a_json_error(server, body, status):
    response = call(server, "/api/vote", method="POST", json_body=body)
    assert response.status == status
    assert response.json()["error"]


def test_malformed_and_oversized_bodies_are_rejected(server):
    bad = call(server, "/api/vote", method="POST", body="{", headers={"Content-Type": "application/json"})
    assert bad.status == 400 and bad.json()["error"]

    blob = "x" * (local_server.MAX_BODY_BYTES + 1)
    big = call(server, "/api/vote", method="POST", body=blob, headers={"Content-Type": "application/json"})
    assert big.status == 413 and big.json()["error"]


def test_unknown_routes_and_methods_answer_with_json(server):
    assert call(server, "/api/nope").status == 404
    assert call(server, "/api/nope", method="POST", json_body={}).status == 404
    assert call(server, "/api/vote", method="PUT").status == 405


def test_both_sides_of_the_comparison_are_served(server):
    for which in ("current", "candidate"):
        response = call(server, f"/audio/{which}/0")
        assert response.status == 200, which
        assert response.body == AUDIO
        assert response.headers["content-type"] == "audio/mp4"

    partial = call(server, "/audio/current/0", headers={"Range": "bytes=0-3"})
    assert partial.status == 206 and partial.body == AUDIO[:4]


@pytest.mark.parametrize("path", ["/audio/current/1", "/audio/current/x", "/audio/sideways/0", "/audio/0"])
def test_unknown_audio_requests_are_a_404(server, path):
    assert call(server, path).status == 404


def test_a_staged_path_outside_the_library_serves_nothing(tmp_path):
    root = tmp_path / "library"
    current = root / "pl/organized/House/A/A - X.m4a"
    current.parent.mkdir(parents=True)
    current.write_bytes(AUDIO)
    secret = tmp_path / "elsewhere/secret.m4a"
    secret.parent.mkdir(parents=True)
    secret.write_bytes(b"PRIVATE")

    db_path = root / "library_ops.db"
    db = extended.get_db(db_path)
    try:
        _queue_row(db, str(current), identity="uncertain", staged=str(secret))
    finally:
        db.close()

    state = review_server._State(db_path, [root, extended.staging_dir_for(root)], review_server.load_queue(db_path))
    with running(review_server.Handler, state) as srv:
        response = call(srv, "/audio/candidate/0")
        assert response.status == 403
        assert b"PRIVATE" not in response.body
        assert call(srv, "/audio/current/0").status == 200


def test_zero_length_suffix_cannot_be_served(server):
    assert call(server, "/audio/current/0", headers={"Range": "bytes=-0"}).status == 416
