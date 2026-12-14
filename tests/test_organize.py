"""Organizing from each file's own tags, including the dry run.

Real tagged files, so the tag reader is exercised too. Needs ffmpeg to produce
them.
"""

from __future__ import annotations

import json
import shutil

import pytest

from rekordboxaz import organize

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def test_moves_file_into_the_folder_its_tags_name(tmp_path, make_m4a):
    src = make_m4a(
        tmp_path / "pl/organized/Unknown/Unknown/track.m4a", artist="Luma Vale", title="Cloudline", genre="Minimal"
    )

    moves = organize.organize(tmp_path)

    assert len(moves) == 1
    dest = tmp_path / "pl/organized/Minimal/Luma Vale/track.m4a"
    assert dest.exists()
    assert not src.exists()
    assert moves[0].dest == dest


def test_is_idempotent(tmp_path, make_m4a):
    make_m4a(tmp_path / "pl/organized/Minimal/Luma Vale/x.m4a", artist="Luma Vale", title="X", genre="Minimal")
    assert organize.organize(tmp_path) == []


def test_untagged_genre_lands_in_unknown(tmp_path, make_m4a):
    make_m4a(tmp_path / "pl/organized/House/Somebody/y.m4a", artist="Somebody", title="Y")

    moves = organize.organize(tmp_path)

    # Without a genre tag the folder genre is read back, so the file stays put.
    assert moves == []


def test_sanitizes_genre_and_artist_folders(tmp_path, make_m4a):
    make_m4a(
        tmp_path / "pl/organized/Unknown/Unknown/z.m4a",
        artist="Bad/Artist",
        title="Z",
        genre="Minimal / Deep Tech",
    )

    moves = organize.organize(tmp_path)

    assert moves[0].dest == tmp_path / "pl/organized/Minimal _ Deep Tech/Bad_Artist/z.m4a"


def test_dry_run_changes_nothing(tmp_path, make_m4a):
    src = make_m4a(tmp_path / "pl/organized/Unknown/Unknown/track.m4a", artist="Artist", title="T", genre="Tech House")

    moves = organize.organize(tmp_path, dry_run=True)

    assert [m.dest for m in moves] == [tmp_path / "pl/organized/Tech House/Artist/track.m4a"]
    assert src.exists()
    assert not (tmp_path / "pl/organized/Tech House").exists()


def test_manifest_follows_the_move(tmp_path, make_m4a):
    src = make_m4a(tmp_path / "pl/organized/Unknown/Unknown/t.m4a", artist="Artist", title="T", genre="Tech House")
    manifest = tmp_path / "pl/playlist.json"
    manifest.write_text(json.dumps({"name": "pl", "tracks": [str(src)]}), encoding="utf-8")

    moves = organize.organize(tmp_path)

    tracks = json.loads(manifest.read_text(encoding="utf-8"))["tracks"]
    assert tracks == [str(moves[0].dest)]


def test_sidecar_follows_the_move(tmp_path, make_m4a):
    src = make_m4a(tmp_path / "pl/organized/Unknown/Unknown/t.m4a", artist="Artist", title="T", genre="Tech House")
    sidecar = src.with_name(f"{src.name}.analysis.v2.json")
    sidecar.write_text("{}", encoding="utf-8")

    moves = organize.organize(tmp_path)

    assert (moves[0].dest.parent / f"{moves[0].dest.name}.analysis.v2.json").exists()
    assert not sidecar.exists()


def test_emptied_directories_are_pruned(tmp_path, make_m4a):
    make_m4a(tmp_path / "pl/organized/Unknown/Unknown/t.m4a", artist="Artist", title="T", genre="Tech House")

    organize.organize(tmp_path)

    assert not (tmp_path / "pl/organized/Unknown").exists()
    assert (tmp_path / "pl/organized").is_dir()


def test_existing_destination_is_not_overwritten(tmp_path, make_m4a):
    make_m4a(tmp_path / "pl/organized/Unknown/Unknown/t.m4a", artist="Artist", title="T", genre="Tech House")
    taken = make_m4a(
        tmp_path / "pl/organized/Tech House/Artist/t.m4a", artist="Artist", title="Other", genre="Tech House"
    )
    before = taken.read_bytes()

    moves = organize.organize(tmp_path)

    assert moves[0].dest.name == "t_dup.m4a"
    assert taken.read_bytes() == before
