from __future__ import annotations

import json
from pathlib import Path

import pytest

from rekordboxaz import curation_db as cs


def _touch(p: Path) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x")


@pytest.fixture
def conn():
    c = cs.connect(":memory:")
    yield c
    c.close()  # close so the connection isn't GC'd mid-other-test -> ResourceWarning (filterwarnings=error)


def test_scan_identifies_tracks_from_filename_when_untagged(tmp_path, conn):
    _touch(tmp_path / "Some Playlist/organized/Tech House/Luma Vale/Luma Vale - Cloudline.m4a")
    cs.scan_into_db(conn, tmp_path)
    row = cs.queue(conn)[0]
    assert row["artist"] == "Luma Vale"
    assert row["title"] == "Cloudline"
    assert row["genre"] == "Tech House"


def test_scan_dedupes_by_norm_key(tmp_path, conn):
    # Same track in two playlists -> one row.
    _touch(tmp_path / "pl1/organized/Tech House/Luma Vale/Cloudline.m4a")
    _touch(tmp_path / "pl2/organized/Tech House/Luma Vale/Cloudline (Extended Mix).m4a")
    new = cs.scan_into_db(conn, tmp_path)
    rows = conn.execute("SELECT norm_key FROM tracks").fetchall()
    assert len(rows) == 1
    assert new == 1


def test_verdict_roundtrip_and_no_clobber(tmp_path, conn):
    _touch(tmp_path / "pl1/organized/Tech House/Luma Vale/Cloudline.m4a")
    cs.scan_into_db(conn, tmp_path)
    (nk,) = conn.execute("SELECT norm_key FROM tracks").fetchone()
    cs.set_verdict(conn, nk, "cull")
    assert cs.queue(conn) == []  # culled -> out of queue
    assert cs.tallies(conn)["cull"] == 1
    # Re-scan must not wipe the verdict.
    new = cs.scan_into_db(conn, tmp_path)
    assert new == 0
    row = conn.execute("SELECT verdict FROM tracks WHERE norm_key=?", (nk,)).fetchone()
    assert row[0] == "cull"


def test_energy_to_colour_total_and_monotonic():
    colours = [cs.energy_to_colour(e) for e in range(1, 11)]
    assert all(c.startswith("0x") and len(c) == 8 for c in colours)
    # 8 distinct buckets across 1-10 (1-2 and 9-10 share)
    assert len(set(colours)) == 8
    assert cs.energy_to_colour(1) == cs.energy_to_colour(2)
    assert cs.energy_to_colour(9) == cs.energy_to_colour(10)
    with pytest.raises(ValueError):
        cs.energy_to_colour(0)
    with pytest.raises(ValueError):
        cs.energy_to_colour(11)


def test_build_comment():
    assert cs.build_comment(7, ["dark", "rolling"], "peak") == "#E7 #dark #rolling #peak"
    assert cs.build_comment(3, [], None) == "#E3"
    assert cs.build_comment(10, None, "closer") == "#E10 #closer"


def test_set_vibe_and_load_map(tmp_path, conn):
    (tmp_path / "pl/organized/Tech House/A/T.m4a").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "pl/organized/Tech House/A/T.m4a").write_bytes(b"x")
    cs.scan_into_db(conn, tmp_path)
    (nk,) = conn.execute("SELECT norm_key FROM tracks").fetchone()
    # vibe_queue only surfaces kept-but-untagged tracks
    cs.set_verdict(conn, nk, "keep")
    assert [r["norm_key"] for r in cs.vibe_queue(conn)] == [nk]
    cs.set_vibe(conn, nk, 7, ["dark", "rolling"], "peak")
    assert cs.vibe_queue(conn) == []  # now tagged -> out of queue
    row = conn.execute("SELECT energy, moods, slot FROM tracks WHERE norm_key=?", (nk,)).fetchone()
    assert row[0] == 7
    assert json.loads(row[1]) == ["dark", "rolling"]
    assert row[2] == "peak"


def test_curation_view_of_missing_db_is_empty():
    curation = cs.Curation.load("definitely_not_a_real_file.db")
    assert curation.vibes == {}
    assert curation.culled == frozenset()
    assert curation.genre_overrides == {}
    assert curation.vibe_attrs("anything") == {}


def test_genre_override(tmp_path, conn):
    p = tmp_path / "pl/organized/House/A/A - X.m4a"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x")
    cs.scan_into_db(conn, tmp_path)
    (nk,) = conn.execute("SELECT norm_key FROM tracks").fetchone()
    assert cs.queue(conn)[0]["genre"] == "House"  # folder-derived default
    cs.set_genre(conn, nk, "Tech House")
    assert cs.queue(conn)[0]["genre"] == "Tech House"  # override wins
    assert "Tech House" in cs.genres_available(conn)
    cs.set_genre(conn, nk, "")  # blank reverts
    assert cs.queue(conn)[0]["genre"] == "House"


def test_playlist_of(tmp_path):
    p = tmp_path / "SAMPLE CRATE/organized/House/A/x.m4a"
    assert cs.playlist_of(p, tmp_path) == "SAMPLE CRATE"
    legacy = tmp_path / "organized/House/A/x.m4a"
    assert cs.playlist_of(legacy, tmp_path) == tmp_path.resolve().name


def test_per_playlist_queue_and_overview(tmp_path, conn):
    # Shared track lives in two playlists (same norm_key); Solo only in plA.
    for rel in [
        "plA/organized/House/A/A - Shared.m4a",
        "plB/organized/House/A/A - Shared.m4a",
        "plA/organized/House/B/B - Solo.m4a",
    ]:
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
    cs.scan_into_db(conn, tmp_path)

    ov = {d["playlist"]: d for d in cs.playlists_overview(conn)}
    assert ov["plA"]["total"] == 2 and ov["plB"]["total"] == 1
    assert ov["plA"]["pending"] == 2 and ov["plB"]["pending"] == 1
    assert len(cs.queue(conn, playlist="plB")) == 1
    assert {t["title"] for t in cs.queue(conn, playlist="plA")} == {"Shared", "Solo"}

    # Rate the shared track once -> it leaves BOTH playlists' pending (global verdict by norm_key).
    (nk,) = conn.execute("SELECT norm_key FROM memberships WHERE playlist='plB'").fetchone()
    cs.set_verdict(conn, nk, "cull")
    ov = {d["playlist"]: d for d in cs.playlists_overview(conn)}
    assert ov["plB"]["pending"] == 0 and ov["plA"]["pending"] == 1
    assert cs.pending_count(conn, "triage", "plA") == 1
    assert cs.queue(conn, playlist="plB") == []


def test_compute_stats(tmp_path, conn):
    for g, a, t in [("House", "A", "x"), ("House", "A2", "y"), ("Tech House", "B", "z")]:
        p = tmp_path / f"pl/organized/{g}/{a}/{a} - {t}.m4a"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    cs.scan_into_db(conn, tmp_path)
    rows = [r[0] for r in conn.execute("SELECT norm_key FROM tracks ORDER BY artist").fetchall()]
    cs.set_verdict(conn, rows[0], "keep")
    cs.set_verdict(conn, rows[1], "keep")
    cs.set_verdict(conn, rows[2], "cull")
    cs.set_vibe(conn, rows[0], 8, ["dark"], "peak")
    s = cs.compute_stats(conn)
    assert s["total"] == 3 and s["keep"] == 2 and s["cull"] == 1
    assert s["judged"] == 3 and s["untouched"] == 0
    assert s["tagged"] == 1 and s["avg_energy"] == 8
    assert len(s["energy_hist"]) == 10 and s["energy_hist"][7] == 1  # energy 8 -> index 7
    assert s["keep_rate"] == 67  # 2 of 3 decided
    assert ("dark", 1) in s["moods"]
    assert ["peak", 1] in s["slots"]
    assert any(g["genre"] == "House" for g in s["genres"])


def test_compute_stats_empty(conn):
    s = cs.compute_stats(conn)
    assert s["total"] == 0 and s["keep_rate"] == 0 and s["energy_hist"] == [0] * 10


def test_load_culled(tmp_path):
    p = tmp_path / "pl/organized/Tech House/A/T.m4a"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x")
    db = tmp_path / "curation.db"
    c = cs.connect(str(db))
    cs.scan_into_db(c, tmp_path)
    (nk,) = c.execute("SELECT norm_key FROM tracks").fetchone()
    cs.set_verdict(c, nk, "cull")
    c.close()
    assert cs.Curation.load(db).culled == frozenset({nk})
    assert cs.Curation.load("definitely_not_a_real_file.db").culled == frozenset()


def test_queue_limit_and_pending_count(tmp_path, conn):
    for n in range(5):
        p = tmp_path / f"pl/organized/Tech House/A{n}/T{n}.m4a"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    cs.scan_into_db(conn, tmp_path)
    assert cs.pending_count(conn, "triage") == 5
    assert len(cs.queue(conn, limit=2)) == 2  # batch slice
    assert len(cs.queue(conn)) == 5  # no limit = all
    # a decision drops the track from the pending count
    (nk,) = conn.execute("SELECT norm_key FROM tracks LIMIT 1").fetchone()
    cs.set_verdict(conn, nk, "keep")
    assert cs.pending_count(conn, "triage") == 4
    assert cs.pending_count(conn, "vibe") == 1  # the kept-but-untagged track
