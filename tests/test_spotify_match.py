"""Spotify playlist -> local match -> ordered XML, against a stub Spotify client.

No network: the client is a stub returning the shapes the real API returns.
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from rekordboxaz import cli, library, spotify
from rekordboxaz.spotify import SpotifyCredentialsError, SpotifyTrack


class StubSpotify:
    """Returns one page of playlist items, in the 2025 response shape."""

    def __init__(self, name: str, titles: list[tuple[str, str]]) -> None:
        self._name = name
        self._titles = titles

    def playlist(self, playlist_id):
        return {"name": self._name}

    def playlist_items(self, playlist_id, additional_types=()):
        return {
            "items": [
                {
                    "added_at": f"2026-01-{index + 1:02d}T00:00:00Z",
                    "item": {
                        "type": "track",
                        "name": title,
                        "artists": [{"name": artist}],
                        "album": {"name": "An Album", "release_date": "2025-06-01"},
                        "external_ids": {"isrc": f"US{index:04d}"},
                        "duration_ms": 200_000,
                    },
                }
                for index, (artist, title) in enumerate(self._titles)
            ],
            "next": None,
        }

    def next(self, page):
        return None


def _audio(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return path


def test_url_parsing():
    assert spotify.extract_playlist_id("https://open.spotify.com/playlist/abc123?si=test") == "abc123"
    assert spotify.extract_album_id("https://open.spotify.com/album/xyz789") == "xyz789"
    assert spotify.is_album_url("https://open.spotify.com/album/xyz789")
    assert not spotify.is_album_url("https://open.spotify.com/playlist/abc123")
    with pytest.raises(ValueError):
        spotify.extract_playlist_id("https://example.com/not-spotify")


def test_make_client_requires_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv("SPOTIFY_CLIENT_ID", raising=False)
    monkeypatch.delenv("SPOTIFY_CLIENT_SECRET", raising=False)
    with pytest.raises(SpotifyCredentialsError) as excinfo:
        spotify.make_client(tmp_path)
    assert "SPOTIFY_CLIENT_ID" in str(excinfo.value)


def test_fetch_playlist_keeps_order_and_metadata():
    client = StubSpotify("My Set", [("Luma Vale", "Cloudline"), ("Artist B", "Track B")])
    name, tracks = spotify.fetch_playlist(client, "https://open.spotify.com/playlist/abc123")

    assert name == "My Set"
    assert [t.title for t in tracks] == ["Cloudline", "Track B"]
    assert tracks[0].album == "An Album"
    assert tracks[0].year == "2025"
    assert tracks[0].isrc == "US0000"


def test_limit_keeps_the_most_recently_added():
    client = StubSpotify("My Set", [("A", "Older"), ("B", "Newer")])
    _name, tracks = spotify.fetch_tracks(client, "https://open.spotify.com/playlist/abc123", limit=1)
    assert [t.title for t in tracks] == ["Newer"]


def test_match_against_library_reports_what_is_missing(tmp_path):
    present = _audio(tmp_path / "pl/organized/Minimal/Luma Vale/Luma Vale - Cloudline.m4a")
    index = library.index_by_norm_key(tmp_path)

    matched, unmatched = spotify.match_against_library(
        [
            SpotifyTrack(artist="Luma Vale", title="Cloudline (Extended Mix)"),
            SpotifyTrack(artist="Nobody", title="Not Here"),
        ],
        index,
    )

    assert matched == [(SpotifyTrack(artist="Luma Vale", title="Cloudline (Extended Mix)"), present)]
    assert [t.title for t in unmatched] == ["Not Here"]


def test_one_library_file_is_never_matched_twice(tmp_path):
    _audio(tmp_path / "pl/organized/House/A/A - One.m4a")
    index = library.index_by_norm_key(tmp_path)

    matched, unmatched = spotify.match_against_library(
        [SpotifyTrack(artist="A", title="One"), SpotifyTrack(artist="A", title="One (Radio Edit)")],
        index,
    )

    assert len(matched) == 1
    assert len(unmatched) == 1


def test_playlist_command_writes_ordered_xml_and_manifest(tmp_path, monkeypatch, capsys):
    _audio(tmp_path / "pl/organized/House/A/A - One.m4a")
    _audio(tmp_path / "pl/organized/House/A/A - Two.m4a")
    client = StubSpotify("My Set", [("A", "Two"), ("A", "One"), ("Nobody", "Missing")])
    monkeypatch.setattr(spotify, "make_client", lambda cache_dir: client)

    exit_code = cli.main(["--root", str(tmp_path), "playlist", "https://open.spotify.com/playlist/abc123"])

    assert exit_code == 0
    out_dir = tmp_path / "My Set"
    manifest = json.loads((out_dir / "playlist.json").read_text(encoding="utf-8"))
    assert [Path(p).name for p in manifest["tracks"]] == ["A - Two.m4a", "A - One.m4a"]
    assert manifest["spotify_url"] == "https://open.spotify.com/playlist/abc123"

    tree = ET.parse(out_dir / "rekordbox_import.xml")
    collection = {t.get("TrackID"): t.get("Name") for t in tree.iter("TRACK") if t.get("TrackID")}
    assert [collection[n.get("Key")] for n in tree.iter("TRACK") if n.get("Key")] == ["Two", "One"]

    assert "Nobody - Missing" in capsys.readouterr().out


def test_playlist_command_fails_when_nothing_matches(tmp_path, monkeypatch):
    _audio(tmp_path / "pl/organized/House/A/A - One.m4a")
    client = StubSpotify("My Set", [("Nobody", "Missing")])
    monkeypatch.setattr(spotify, "make_client", lambda cache_dir: client)

    assert cli.main(["--root", str(tmp_path), "playlist", "https://open.spotify.com/playlist/abc"]) == 1


class StubSpotifyAlbum:
    def album(self, album_id):
        return {"name": "An Album", "release_date": "2024-03-04"}

    def album_tracks(self, album_id):
        return {
            "items": [
                {"name": "Side A", "artists": [{"name": "A"}], "external_ids": {"isrc": "US1"}, "duration_ms": 1000},
                {"name": "Side B", "artists": [{"name": "A"}], "duration_ms": 2000},
                None,
            ],
            "next": None,
        }

    def next(self, page):
        return None


def test_fetch_album_keeps_track_order_and_album_year():
    name, tracks = spotify.fetch_tracks(StubSpotifyAlbum(), "https://open.spotify.com/album/xyz789")

    assert name == "An Album"
    assert [t.title for t in tracks] == ["Side A", "Side B"]
    assert {t.year for t in tracks} == {"2024"}
    assert tracks[0].isrc == "US1"
    assert tracks[1].isrc == ""


def test_album_limit_keeps_the_first_tracks():
    _name, tracks = spotify.fetch_tracks(StubSpotifyAlbum(), "https://open.spotify.com/album/xyz789", limit=1)
    assert [t.title for t in tracks] == ["Side A"]
