from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from rekordboxaz import curation_db as cs
from rekordboxaz import rekordbox_xml


def test_build_master_xml_writes_colour_and_comments(tmp_path):
    from rekordboxaz import rekordbox_xml as bmx

    # One organized track in one playlist.
    audio = tmp_path / "pl/organized/Tech House/Luma Vale/Cloudline.m4a"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"x")

    # Tag it in a curation.db at the repo-relative default the builder will read.
    db = tmp_path / "curation.db"
    conn = cs.connect(db)
    cs.scan_into_db(conn, tmp_path)
    (nk,) = conn.execute("SELECT norm_key FROM tracks").fetchone()
    cs.set_verdict(conn, nk, "keep")
    cs.set_vibe(conn, nk, 7, ["dark"], "peak")
    conn.close()

    out = tmp_path / "master.xml"
    bmx.build_master_xml(root=tmp_path, output=out)

    text = out.read_text(encoding="utf-8")
    assert 'Colour="0xFF0000"' in text  # energy 7 -> Red
    assert "#E7 #dark #peak" in text


def test_build_master_xml_tags_hyphenated_filename(tmp_path):
    """Regression: 'Artist - Title.ext' files must still get tagged.

    The scanner keys on (parent-dir, full stem); the builder must use the same
    key, not the ' - ' display split, or tags silently never apply.
    """
    from rekordboxaz import rekordbox_xml as bmx

    audio = tmp_path / "pl/organized/Tech House/Luma Vale/Luma Vale - Cloudline.m4a"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"x")

    db = tmp_path / "curation.db"
    conn = cs.connect(db)
    cs.scan_into_db(conn, tmp_path)
    (nk,) = conn.execute("SELECT norm_key FROM tracks").fetchone()
    cs.set_verdict(conn, nk, "keep")
    cs.set_vibe(conn, nk, 7, ["dark"], "peak")
    conn.close()

    out = tmp_path / "master.xml"
    bmx.build_master_xml(root=tmp_path, output=out)

    text = out.read_text(encoding="utf-8")
    assert 'Colour="0xFF0000"' in text  # energy 7 -> Red
    assert "#E7 #dark #peak" in text


def test_build_master_xml_excludes_culled(tmp_path):
    from rekordboxaz import rekordbox_xml as bmx

    keep = tmp_path / "pl/organized/House/Keepie/Keepie - Stay.m4a"
    cull = tmp_path / "pl/organized/House/Cullie/Cullie - Begone.m4a"
    for f in (keep, cull):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
    db = tmp_path / "curation.db"
    conn = cs.connect(db)
    cs.scan_into_db(conn, tmp_path)
    for nk, artist in conn.execute("SELECT norm_key, artist FROM tracks"):
        cs.set_verdict(conn, nk, "cull" if artist == "Cullie" else "keep")
    conn.close()

    out = tmp_path / "master.xml"
    bmx.build_master_xml(root=tmp_path, output=out)
    text = out.read_text(encoding="utf-8")
    assert "Stay" in text  # kept track present
    assert "Begone" not in text and "Cullie" not in text  # culled track dropped entirely


def test_build_master_xml_genre_override(tmp_path):
    from rekordboxaz import rekordbox_xml as bmx

    audio = tmp_path / "pl/organized/House/A/A - X.m4a"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"x")
    db = tmp_path / "curation.db"
    conn = cs.connect(db)
    cs.scan_into_db(conn, tmp_path)
    (nk,) = conn.execute("SELECT norm_key FROM tracks").fetchone()
    cs.set_genre(conn, nk, "Tech House")
    conn.close()

    out = tmp_path / "master.xml"
    bmx.build_master_xml(root=tmp_path, output=out)
    text = out.read_text(encoding="utf-8")
    assert 'Genre="Tech House"' in text  # override wins
    assert 'Genre="House"' not in text  # original folder genre not written


def test_vibe_attrs_empty_when_untagged():
    assert cs.Curation().vibe_attrs("nope") == {}


# ── playlist discovery + master/extended/quality builders ───────────────────


def _audio(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return path


def test_master_xml_from_manifest_groups_by_genre(tmp_path):
    playlist_dir = tmp_path / "Playlist A"
    track_a = _audio(playlist_dir / "organized/Tech House/Artist A/Artist A - Track A.m4a")
    track_b = _audio(playlist_dir / "organized/Minimal/Artist B/Artist B - Track B.m4a")
    (playlist_dir / "playlist.json").write_text(
        json.dumps({"name": "Playlist A", "group_by_genre": True, "tracks": [str(track_a), str(track_b)]}),
        encoding="utf-8",
    )

    playlists, warnings = rekordbox_xml.discover_playlists(tmp_path)
    assert playlists == [rekordbox_xml.PlaylistEntry("Playlist A", [track_a, track_b], True)]
    assert warnings == []

    build = rekordbox_xml.build_master_xml(tmp_path, tmp_path / "master.xml")
    assert (build.unique_tracks, len(build.playlists)) == (2, 1)
    assert (build.skipped, build.warnings, build.extended_tracks) == ([], [], 0)
    tree = ET.parse(tmp_path / "master.xml")
    names = [node.get("Name") for node in tree.iter("NODE")]
    assert "Tech House" in names and "Minimal" in names


def test_discover_playlists_names_root_tree_after_its_folder(tmp_path):
    library = tmp_path / "My Library"
    _audio(library / "organized/House/A/A - X.m4a")
    entries, _warnings = rekordbox_xml.discover_playlists(library)
    assert [entry.name for entry in entries] == ["My Library"]


def test_discover_playlists_reports_an_unreadable_manifest_instead_of_printing(tmp_path, capsys):
    _audio(tmp_path / "pl/organized/House/A/A - X.m4a")
    (tmp_path / "pl/playlist.json").write_text("{not json", encoding="utf-8")

    entries, warnings = rekordbox_xml.discover_playlists(tmp_path)

    assert [entry.name for entry in entries] == []  # a playlist with a manifest it cannot read
    assert len(warnings) == 1 and "failed to read" in warnings[0]
    assert capsys.readouterr().out == ""


def test_master_xml_without_playlists_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        rekordbox_xml.build_master_xml(tmp_path)


def test_master_xml_says_an_unreadable_manifest_is_why_it_found_nothing(tmp_path):
    """The error is all the caller sees when discovery comes back empty."""
    _audio(tmp_path / "pl/organized/House/A/A - X.m4a")
    (tmp_path / "pl/playlist.json").write_text("{not json", encoding="utf-8")

    with pytest.raises(FileNotFoundError, match="failed to read"):
        rekordbox_xml.build_master_xml(tmp_path)


def test_write_playlist_xml_keeps_given_order(tmp_path):
    first = _audio(tmp_path / "pl/organized/House/A/A - One.m4a")
    second = _audio(tmp_path / "pl/organized/House/A/A - Two.m4a")
    out = tmp_path / "pl/rekordbox_import.xml"

    assert rekordbox_xml.write_playlist_xml(tmp_path, out, "Set", [second, first]) == 2

    tree = ET.parse(out)
    collection = {t.get("TrackID"): t.get("Name") for t in tree.iter("TRACK") if t.get("TrackID")}
    playlist = [collection[node.get("Key")] for node in tree.iter("TRACK") if node.get("Key")]
    assert playlist == ["Two", "One"]


def test_extended_xml_reads_restore_manifests(tmp_path):
    swapped = _audio(tmp_path / "pl/organized/Tech House/A/A - Long.m4a")
    restore = tmp_path / "pl/_replaced/2026-01-01/120000-abc/restore.json"
    restore.parent.mkdir(parents=True)
    restore.write_text(json.dumps({"new_path": str(swapped)}), encoding="utf-8")

    assert rekordbox_xml.collect_extended_paths(tmp_path) == [swapped]
    build = rekordbox_xml.build_extended_xml(tmp_path)
    assert (build.unique_tracks, len(build.playlists)) == (1, 1)
    assert build.output == tmp_path / rekordbox_xml.EXTENDED_XML_NAME
    ET.parse(tmp_path / rekordbox_xml.EXTENDED_XML_NAME)


def _journal(path: Path, **record: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")


def test_extended_paths_list_only_swaps_still_in_effect(tmp_path):
    """A restored or rolled-back swap put the original back; it is not an extended mix."""
    replaced = tmp_path / "pl/_replaced/2026-01-01"
    in_effect = {}
    for status in ("complete", None, "pending", "restored", "rolled_back", "rollback_incomplete"):
        track = _audio(tmp_path / f"pl/organized/House/A/A - {status}.m4a")
        fields = {"new_path": str(track)} | ({"status": status} if status else {})
        _journal(replaced / f"{status}/restore.json", **fields)
        in_effect[status] = track

    # No status is a journal written before statuses existed, which only a completed swap wrote.
    assert rekordbox_xml.collect_extended_paths(tmp_path) == sorted([in_effect["complete"], in_effect[None]])


def test_extended_paths_stay_inside_the_library(tmp_path):
    library = tmp_path / "library"
    outside = _audio(tmp_path / "elsewhere/A - Long.m4a")
    link = library / "pl/organized/House/A/A - Linked.m4a"
    link.parent.mkdir(parents=True)
    link.symlink_to(outside)
    replaced = library / "pl/_replaced/2026-01-01"
    _journal(replaced / "1/restore.json", status="complete", new_path=str(outside))  # a copied library's journal
    _journal(replaced / "2/restore.json", status="complete", new_path=str(link))  # inside, but only by a symlink

    assert rekordbox_xml.collect_extended_paths(library) == []


@pytest.mark.parametrize("content", [b"[]", b'{"new_path": 7}', b"\xff\xfe not text", b"{not json"])
def test_extended_paths_skip_a_journal_they_cannot_use(tmp_path, content):
    journal = tmp_path / "pl/_replaced/2026-01-01/1/restore.json"
    journal.parent.mkdir(parents=True)
    journal.write_bytes(content)

    assert rekordbox_xml.collect_extended_paths(tmp_path) == []


def test_quality_manifest_without_matches_raises(tmp_path):
    _audio(tmp_path / "pl/organized/House/A/A - X.m4a")
    with pytest.raises(FileNotFoundError):
        rekordbox_xml.build_quality_manifest(tmp_path)
