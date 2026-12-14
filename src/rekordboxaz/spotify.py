"""Spotify playlist and album metadata.

Used for two things only: deciding which files already in the local library a
playlist refers to, and the order they go in. Nothing read from Spotify is
written into a file's tags.

Credentials are your own Spotify application's, read from the environment
(`SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`, optional
`SPOTIFY_REDIRECT_URI`). The first run opens a browser for the user
authorization flow; the token is then cached in the library root. Playlist reads
need user authorization because Spotify removed client-credentials access to
`playlist_items` in November 2024.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import SPOTIFY_CACHE_NAME
from .library import find_in_index

#: An authorized spotipy client. spotipy ships no type information, so this stays
#: `Any` at the boundary rather than inventing a type for someone else's class.
SpotifyClient = Any

SCOPE = "playlist-read-private playlist-read-collaborative"
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8888/callback"
_PLAYLIST_ID = re.compile(r"playlist[/:]([A-Za-z0-9]+)")
_ALBUM_ID = re.compile(r"album[/:]([A-Za-z0-9]+)")


class SpotifyCredentialsError(RuntimeError):
    """Spotify application credentials are missing from the environment."""


@dataclass(frozen=True)
class SpotifyTrack:
    artist: str
    title: str
    album: str = ""
    year: str = ""
    isrc: str = ""
    duration_ms: int = 0
    added_at: str = ""


def extract_playlist_id(url: str) -> str:
    match = _PLAYLIST_ID.search(url)
    if not match:
        raise ValueError(f"not a Spotify playlist URL: {url}")
    return match.group(1)


def extract_album_id(url: str) -> str:
    match = _ALBUM_ID.search(url)
    if not match:
        raise ValueError(f"not a Spotify album URL: {url}")
    return match.group(1)


def is_album_url(url: str) -> bool:
    return bool(_ALBUM_ID.search(url))


def make_client(cache_dir: Path) -> SpotifyClient:
    """An authorized spotipy client.

    Raises:
        SpotifyCredentialsError: when the client id or secret is unset.
    """
    missing = [key for key in ("SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET") if not os.environ.get(key)]
    if missing:
        raise SpotifyCredentialsError(f"missing environment variable(s): {', '.join(missing)}")

    import spotipy
    from spotipy.oauth2 import SpotifyOAuth

    return spotipy.Spotify(
        auth_manager=SpotifyOAuth(
            client_id=os.environ["SPOTIFY_CLIENT_ID"],
            client_secret=os.environ["SPOTIFY_CLIENT_SECRET"],
            redirect_uri=os.environ.get("SPOTIFY_REDIRECT_URI", DEFAULT_REDIRECT_URI),
            scope=SCOPE,
            cache_path=str(Path(cache_dir) / SPOTIFY_CACHE_NAME),
        )
    )


def _year(release_date: str | None) -> str:
    return release_date.split("-")[0] if release_date else ""


def fetch_album(client: SpotifyClient, url: str) -> tuple[str, list[SpotifyTrack]]:
    """(album name, tracks in album order)."""
    album_id = extract_album_id(url)
    album = client.album(album_id)
    name = album.get("name", album_id)
    year = _year(album.get("release_date"))

    tracks: list[SpotifyTrack] = []
    page = client.album_tracks(album_id)
    while page:
        for item in page["items"]:
            if not item:
                continue
            tracks.append(
                SpotifyTrack(
                    artist=item["artists"][0]["name"],
                    title=item["name"],
                    album=name,
                    year=year,
                    isrc=(item.get("external_ids") or {}).get("isrc", ""),
                    duration_ms=item.get("duration_ms", 0),
                )
            )
        page = client.next(page) if page.get("next") else None
    return name, tracks


def fetch_playlist(client: SpotifyClient, url: str) -> tuple[str, list[SpotifyTrack]]:
    """(playlist name, tracks in playlist order)."""
    playlist_id = extract_playlist_id(url)
    name = client.playlist(playlist_id).get("name", playlist_id)

    tracks: list[SpotifyTrack] = []
    page = client.playlist_items(playlist_id, additional_types=("track",))
    while page:
        for item in page["items"]:
            # Spotify renamed "track" to "item" in playlist responses in 2025.
            track = item.get("item") or item.get("track")
            if not track or item.get("is_local") or track.get("type") != "track":
                continue
            album = track.get("album") or {}
            tracks.append(
                SpotifyTrack(
                    artist=track["artists"][0]["name"],
                    title=track["name"],
                    album=album.get("name", ""),
                    year=_year(album.get("release_date")),
                    isrc=(track.get("external_ids") or {}).get("isrc", ""),
                    duration_ms=track.get("duration_ms", 0),
                    added_at=item.get("added_at", ""),
                )
            )
        page = client.next(page) if page.get("next") else None
    return name, tracks


def fetch_tracks(client: SpotifyClient, url: str, limit: int | None = None) -> tuple[str, list[SpotifyTrack]]:
    """(name, tracks) for a playlist or album URL.

    `limit` keeps the N most recently added tracks of a playlist (Spotify does
    not report an added-at date for album tracks, so there the first N are kept).
    """
    name, tracks = fetch_album(client, url) if is_album_url(url) else fetch_playlist(client, url)
    if limit and limit < len(tracks):
        if any(track.added_at for track in tracks):
            tracks = sorted(tracks, key=lambda t: t.added_at, reverse=True)[:limit]
        else:
            tracks = tracks[:limit]
    return name, tracks


def match_against_library(
    tracks: list[SpotifyTrack], index: dict[str, list[Path]]
) -> tuple[list[tuple[SpotifyTrack, Path]], list[SpotifyTrack]]:
    """Split `tracks` into (matched with its library file, unmatched).

    Playlist order is preserved, and one library file is never used twice: a
    playlist that lists the same recording under two titles matches it once.
    """
    matched: list[tuple[SpotifyTrack, Path]] = []
    unmatched: list[SpotifyTrack] = []
    used: set[Path] = set()
    for track in tracks:
        path = find_in_index(index, track.artist, track.title)
        if path is None or path in used:
            unmatched.append(track)
            continue
        used.add(path)
        matched.append((track, path))
    return matched, unmatched
