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


def _three_alike(tmp_path, make_m4a):
    """Three different recordings, all named t.m4a, all tagged for one folder, each with a sidecar."""
    srcs = []
    for folder, title in [("A", "One"), ("B", "Two"), ("C", "Three")]:
        src = make_m4a(tmp_path / f"pl/organized/{folder}/Unknown/t.m4a", artist="Artist", title=title, genre="Techno")
        src.with_name(f"{src.name}.analysis.v2.json").write_text(title, encoding="utf-8")
        srcs.append(src)
    return srcs


def test_same_named_files_with_shared_tags_all_survive(tmp_path, make_m4a):
    srcs = _three_alike(tmp_path, make_m4a)
    audio = {src: src.read_bytes() for src in srcs}
    analysis = {src: src.with_name(f"{src.name}.analysis.v2.json").read_text(encoding="utf-8") for src in srcs}
    manifest = tmp_path / "pl/playlist.json"
    manifest.write_text(json.dumps({"name": "pl", "tracks": [str(s) for s in srcs]}), encoding="utf-8")

    moves = organize.organize(tmp_path)

    assert sorted(m.src for m in moves) == sorted(srcs)
    assert len({m.dest for m in moves}) == 3
    dest_of = {m.src: m.dest for m in moves}
    for src in srcs:
        assert dest_of[src].read_bytes() == audio[src]
        sidecar = dest_of[src].with_name(f"{dest_of[src].name}.analysis.v2.json")
        assert sidecar.read_text(encoding="utf-8") == analysis[src]
    tracks = json.loads(manifest.read_text(encoding="utf-8"))["tracks"]
    assert tracks == [str(dest_of[src]) for src in srcs]


def test_dry_run_reports_the_destinations_a_real_run_uses(tmp_path, make_m4a):
    _three_alike(tmp_path, make_m4a)

    planned = organize.organize(tmp_path, dry_run=True)

    assert planned == organize.organize(tmp_path)


def test_sidecar_already_at_the_destination_is_not_overwritten(tmp_path, make_m4a):
    src = make_m4a(tmp_path / "pl/organized/Unknown/Unknown/t.m4a", artist="Artist", title="T", genre="Tech House")
    src.with_name(f"{src.name}.analysis.v2.json").write_text("moving", encoding="utf-8")
    stray = tmp_path / "pl/organized/Tech House/Artist/t.m4a.analysis.v2.json"
    stray.parent.mkdir(parents=True)
    stray.write_text("already here", encoding="utf-8")

    moves = organize.organize(tmp_path)

    assert stray.read_text(encoding="utf-8") == "already here"
    dest = moves[0].dest
    assert dest.with_name(f"{dest.name}.analysis.v2.json").read_text(encoding="utf-8") == "moving"


def test_sidecars_are_matched_by_literal_name(tmp_path, make_m4a):
    folder = tmp_path / "pl/organized/House/Artist"
    make_m4a(folder / "a.m4a", artist="Artist", title="A", genre="House")
    mover = make_m4a(folder / "[ab].m4a", artist="Artist", title="B", genre="Techno")
    staying = folder / "a.m4a.analysis.v2.json"
    staying.write_text("a", encoding="utf-8")
    (folder / "[ab].m4a.analysis.v2.json").write_text("ab", encoding="utf-8")

    moves = organize.organize(tmp_path)

    assert [m.src for m in moves] == [mover]
    assert staying.read_text(encoding="utf-8") == "a"
    moved = tmp_path / "pl/organized/Techno/Artist/[ab].m4a.analysis.v2.json"
    assert moved.read_text(encoding="utf-8") == "ab"


def test_never_moves_through_a_symlink_out_of_the_tree(tmp_path, make_m4a):
    outside = tmp_path / "outside"
    outside.mkdir()
    tree = tmp_path / "pl/organized"
    src = make_m4a(tree / "Unknown/Unknown/t.m4a", artist="Artist", title="T", genre="Tech House")
    (tree / "Tech House").symlink_to(outside, target_is_directory=True)

    assert organize.organize(tmp_path, dry_run=True) == []
    assert organize.organize(tmp_path) == []
    assert src.exists()
    assert list(outside.iterdir()) == []
