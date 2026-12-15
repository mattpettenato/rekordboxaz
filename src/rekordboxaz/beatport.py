"""Beatport catalog client: genre lookup and version/lineage parsing.

Authentication is a bearer token you supply in `BEATPORT_ACCESS_TOKEN`; this
module never performs a login flow and stores nothing. Commands that need
Beatport raise `BeatportAuthError` when the variable is unset.

Genre lookups are best effort. A failed version lookup leaves the queue
untouched so the next run can retry it.
"""

from __future__ import annotations

import logging
import os
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any

import requests

API = "https://api.beatport.com/v4"
TOKEN_ENV = "BEATPORT_ACCESS_TOKEN"
REQUEST_TIMEOUT_S = 10
DEFAULT_WORKERS = 6

log = logging.getLogger(__name__)


class BeatportAuthError(RuntimeError):
    """`BEATPORT_ACCESS_TOKEN` is missing, so no Beatport request can be made."""


def access_token() -> str:
    """The bearer token from the environment.

    Raises:
        BeatportAuthError: when `BEATPORT_ACCESS_TOKEN` is unset or blank.
    """
    token = (os.environ.get(TOKEN_ENV) or "").strip()
    if not token:
        raise BeatportAuthError(
            f"{TOKEN_ENV} is not set. Export a Beatport API access token to use Beatport-backed commands."
        )
    return token


def _get(path: str, token: str, params: dict[str, Any]) -> dict[str, Any]:
    """One GET against the Beatport API.

    Raises:
        requests.RequestException: on a transport error or a non-2xx status.
        ValueError: when the body is not JSON.
    """
    response = requests.get(
        f"{API}/{path}",
        headers={"Authorization": f"Bearer {token}"},
        params=params,
        timeout=REQUEST_TIMEOUT_S,
    )
    response.raise_for_status()
    payload: dict[str, Any] = response.json()
    return payload


def lookup_genre(artist: str, title: str, isrc: str | None = None, token: str | None = None) -> str | None:
    """Beatport's genre for a track (e.g. "Tech House"), or None.

    Tried in order: ISRC, artist + title filter, then free-text search.
    """
    token = token or access_token()
    attempts: list[tuple[str, dict[str, Any]]] = []
    if isrc:
        attempts.append(("catalog/tracks/", {"isrc": isrc}))
    attempts.append(("catalog/tracks/", {"artist_name": artist, "name": title}))
    attempts.append(("catalog/search/", {"q": f"{artist} {title}", "type": "tracks", "per_page": 1}))

    for path, params in attempts:
        try:
            payload = _get(path, token, params)
        except (requests.RequestException, ValueError):
            continue
        for track in payload.get("results") or payload.get("tracks") or []:
            genre = (track.get("genre") or {}).get("name")
            if genre:
                return str(genre)
    return None


def lookup_genres(
    tracks: list[tuple[str, str]], workers: int = DEFAULT_WORKERS, token: str | None = None
) -> dict[tuple[str, str], str]:
    """{(artist, title): genre} for the pairs Beatport knows. Misses are omitted."""
    token = token or access_token()
    found: dict[tuple[str, str], str] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(lookup_genre, artist, title, None, token): (artist, title) for artist, title in tracks}
        for future in as_completed(futures):
            try:
                genre = future.result()
            # Boundary: one lookup of many. A single unexpected response shape must
            # not lose the genres the other workers found, so it is logged and skipped.
            except Exception:
                log.warning("Beatport genre lookup failed for %s", " - ".join(futures[future]), exc_info=True)
                genre = None
            if genre:
                found[futures[future]] = genre
    return found


# ── version / lineage parsing (pure) ────────────────────────────────────────


@dataclass(frozen=True)
class VersionInfo:
    mix_name: str
    length_ms: int
    isrc: str | None
    is_extended: bool
    remixer: str | None


def is_extended_mix_name(mix_name: str | None) -> bool:
    return "extended" in (mix_name or "").lower()


# Names that can never be a fuller replacement for an existing file.
_NON_TARGET_NAME = re.compile(
    r"\b(radio|short|snippet|instrumental|acapella|a\s?cappella|mega\s?mix|mashup)\b", re.IGNORECASE
)


def is_swap_target_name(mix_name: str | None) -> bool:
    """Whether a version's NAME could be a fuller replacement.

    Lets "Original Mix" / "Main Mix" / "<X> Remix" qualify — in house and techno
    the full DJ version is often not labelled "Extended" — while excluding names
    that are short forms by definition. The duration and identity gates still
    decide whether a candidate is actually longer and the same recording.
    """
    if not mix_name:
        return False
    return not _NON_TARGET_NAME.search(mix_name)


# A distinct-version marker means the track is its OWN lineage (a named remixer or
# version), not the original. Bare "mix"/"version" are deliberately excluded so
# "Original Mix"/"Album Version" stay original-lineage; "edit" IS included, but a
# pure short form ("Radio Edit", '7" Edit') strips to empty -> None (original).
_VERSION_TRIGGER = re.compile(
    r"\b(remix|rework|re-?edit|edit|refix|reflip|flip|vip|bootleg|dub|mashup)\b", re.IGNORECASE
)
_VERSION_WORDS = re.compile(
    r"\b(extended|radio|club|vip|dub|edit|remix|rework|refix|reflip|flip|bootleg|mashup|mix|"
    r"version|original|short|single|album)\b",
    re.IGNORECASE,
)
# Pure connectors only. A version with a trigger ("X Remix") whose remaining token is one
# of these collapses to nothing -> original lineage (e.g. "Re-Edit", "The Edit"). Style
# words (acid/deep/disco/vocal/...) are deliberately absent: collapsing "Acid Remix" to
# None would cross it to the original's extended, the dangerous direction. Style-word
# names stay their own lineage, so a wrong match becomes "nothing found" -> review.
_LINEAGE_STOPWORDS = {"re", "the", "a", "an", "vs", "and", "feat", "ft"}
# A version named ONLY of these markers ("Extended VIP", "Dub Mix") is still its own
# lineage; collapsing it to None would cross the original with a distinct VIP or Dub.
# "edit"/"club" are absent: a bare "Re-Edit"/"Club Mix" maps to the extended.
_DISTINCT_MARKERS = ("vip", "dub", "bootleg", "rework", "refix", "reflip", "flip", "mashup")


def lineage_remixer(name: str | None) -> str | None:
    """The remixer/version identity of a mix name or version tag; None = the original.

    "Tavi Flux Extended Remix" -> "tavi flux"; "Vale Rune VIP" -> "vale rune";
    "Foo Bootleg" -> "foo"; a name made only of a distinct marker ("Extended VIP" ->
    "vip", "Dub Mix" -> "dub") keeps that marker as its lineage. "Extended Mix",
    "Original Mix", "Radio Edit", "Re-Edit", "Album Version" and None all map to the
    original lineage. Accents are folded and version words stripped so a radio edit's
    version tag and its Beatport extended compare equal.
    """
    if not name or not _VERSION_TRIGGER.search(name):
        return None
    folded = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    stripped = re.sub(r"[^a-z0-9]+", " ", _VERSION_WORDS.sub("", folded))
    tokens = [t for t in stripped.split() if t not in _LINEAGE_STOPWORDS]
    identity = " ".join(tokens)
    if not re.search(r"[a-z]", identity):
        # No artist token survived. With distinct markers present the lineage is the full
        # sorted set of them, so a compound "Dub VIP" cannot match a plain "Extended VIP".
        present = sorted(m for m in _DISTINCT_MARKERS if re.search(rf"\b{m}\b", folded))
        return " ".join(present) if present else None
    return identity


def _length_ms(track: dict[str, Any]) -> int:
    if track.get("length_ms"):
        return int(track["length_ms"])
    length = track.get("length")  # "m:ss" or "h:mm:ss"
    if isinstance(length, str) and ":" in length:
        try:
            seconds = 0
            for part in length.split(":"):
                seconds = seconds * 60 + int(part)
            return seconds * 1000
        except ValueError:
            return 0
    return 0


def parse_track_versions(results: list[dict[str, Any]]) -> list[VersionInfo]:
    """Turn a Beatport `catalog/tracks` results array into `VersionInfo` records."""
    versions: list[VersionInfo] = []
    for track in results:
        mix_name = track.get("mix_name") or ""
        remixers = track.get("remixers") or []
        remixer = remixers[0]["name"] if remixers and remixers[0].get("name") else lineage_remixer(mix_name)
        versions.append(
            VersionInfo(
                mix_name=mix_name,
                length_ms=_length_ms(track),
                isrc=track.get("isrc"),
                is_extended=is_extended_mix_name(mix_name),
                remixer=remixer,
            )
        )
    return versions


def extended_versions_for_lineage(
    versions: list[VersionInfo], target_tag: str | None, *, include_non_extended: bool = False
) -> list[VersionInfo]:
    """Fuller versions sharing the target's lineage. Never crosses lineages.

    A radio edit of the original maps only to original-lineage versions; a radio
    edit of "X Remix" maps only to that remixer's versions; an unrelated
    remixer's edit maps to nothing, with no fallback to the original.

    Strict (default) keeps only versions literally named "Extended". Broadened
    (`include_non_extended=True`) keeps any in-lineage swap-target name. Deduped
    by (name, length).
    """
    target_remixer = lineage_remixer(target_tag)
    out: list[VersionInfo] = []
    seen: set[tuple[str, int]] = set()
    for version in versions:
        if include_non_extended:
            if not is_swap_target_name(version.mix_name):
                continue
        elif not version.is_extended:
            continue
        remixer = lineage_remixer(version.mix_name) or (version.remixer.lower() if version.remixer else None)
        in_lineage = (remixer is None) if target_remixer is None else (remixer == target_remixer)
        if not in_lineage:
            continue
        key = (version.mix_name.lower(), version.length_ms)
        if key in seen:
            continue
        seen.add(key)
        out.append(version)
    return out


def lookup_track_versions(
    artist: str, title: str, isrc: str | None = None, token: str | None = None
) -> list[VersionInfo]:
    """Every Beatport version of a track. Only a successful miss returns [].

    Same query ladder as `lookup_genre`, but keeps each version's mix name,
    exact length and ISRC instead of only the genre.
    """
    token = token or access_token()
    attempts: list[dict[str, Any]] = []
    if isrc:
        attempts.append({"isrc": isrc})
    attempts.append({"artist_name": artist, "name": title})

    for params in attempts:
        try:
            payload = _get("catalog/tracks/", token, params)
            if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
                raise ValueError("missing track list")
            if payload["results"]:
                return parse_track_versions(payload["results"])
        except (requests.RequestException, ValueError, TypeError, AttributeError, KeyError) as exc:
            raise ValueError("Beatport version lookup failed. Check your token and retry.") from exc
    return []
