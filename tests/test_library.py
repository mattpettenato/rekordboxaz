from __future__ import annotations

from pathlib import Path

from rekordboxaz.library import (
    IS_WINDOWS,
    find_in_index,
    genre_from_organized_path,
    index_by_norm_key,
    is_supported_audio,
    iter_audio_files,
    organized_dirs,
    rekordbox_location,
    sanitize_folder_name,
)
from rekordboxaz.tags import read_tags


def test_audio_extension_rules_are_case_insensitive():
    assert is_supported_audio(Path("track.M4A"))
    assert is_supported_audio(Path("track.flac"))
    assert not is_supported_audio(Path("notes.txt"))


def test_iter_audio_files_filters_non_audio(tmp_path: Path):
    audio = tmp_path / "Music" / "Track.MP3"
    text = tmp_path / "Music" / "notes.txt"
    audio.parent.mkdir()
    audio.write_bytes(b"audio")
    text.write_text("notes", encoding="utf-8")

    assert list(iter_audio_files(tmp_path)) == [audio]


def test_organized_dirs_discovers_nested_roots_once(tmp_path: Path):
    top = tmp_path / "organized"
    nested = tmp_path / "imports" / "week-7" / "organized"
    top.mkdir()
    nested.mkdir(parents=True)

    assert organized_dirs(tmp_path) == sorted([top.resolve(), nested.resolve()])


def test_genre_from_organized_path():
    path = Path("Playlist") / "organized" / "Tech House" / "Artist" / "Track.m4a"

    assert genre_from_organized_path(path) == "Tech House"
    assert genre_from_organized_path(Path("Track.m4a")) == ""


def test_sanitize_folder_name_strips_reserved_and_non_ascii():
    assert sanitize_folder_name("Bad:/Name* With Emoji \U0001f525") == "Bad__Name_ With Emoji"
    assert sanitize_folder_name("Minimal / Deep Tech") == "Minimal _ Deep Tech"
    assert sanitize_folder_name("...") == "Unknown"
    assert sanitize_folder_name("\U0001f525") == "Unknown"


def test_rekordbox_location_matches_the_platform(tmp_path):
    path = tmp_path / "track.m4a"
    path.write_bytes(b"x")
    location = rekordbox_location(path)
    assert not location.startswith("file://")
    if IS_WINDOWS:
        assert location == str(path.resolve())
    else:
        assert location == str(path.resolve()).lstrip("/")


def test_read_tags_falls_back_to_filename_then_folder(tmp_path: Path):
    named = tmp_path / "pl/organized/Tech House/Luma Vale/Luma Vale - Cloudline [321s].m4a"
    named.parent.mkdir(parents=True)
    named.write_bytes(b"not really audio")
    meta = read_tags(named)
    assert (meta.artist, meta.title, meta.genre) == ("Luma Vale", "Cloudline", "Tech House")
    assert meta.duration_ms == 0

    bare = named.with_name("Cloudline.m4a")
    bare.write_bytes(b"not really audio")
    assert read_tags(bare).artist == "Luma Vale"  # the artist folder


def test_index_and_find_use_normalized_identity(tmp_path: Path):
    path = tmp_path / "pl/organized/House/A/A - One Two Three Four.m4a"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"x")

    index = index_by_norm_key(tmp_path)
    assert find_in_index(index, "A", "One Two Three Four (Extended Mix)") == path
    assert find_in_index(index, "A", "One Two Three Four!") == path  # punctuation folded
    assert find_in_index(index, "Somebody", "Else Entirely") is None


def test_library_scans_skip_redirected_files_and_trees(tmp_path):
    from rekordboxaz.library import iter_organized_audio_files

    outside = tmp_path / "outside"
    outside.mkdir()
    audio = outside / "elsewhere.mp3"
    audio.write_bytes(b"audio")
    root = tmp_path / "library"
    local = root / "organized"
    local.mkdir(parents=True)
    (local / "link.mp3").symlink_to(audio)
    playlist = root / "playlist"
    playlist.mkdir()
    (playlist / "organized").symlink_to(outside, target_is_directory=True)
    assert list(iter_organized_audio_files(root)) == []
