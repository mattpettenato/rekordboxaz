"""Track-identity normalization.

Two tiers:

* `norm_key` — a loose "artist | title" key used to decide that two records
  describe the same song. Version parentheticals, featured artists, accents,
  punctuation and collaborating-artist order are all folded away.
* `version_tag` — the version/remix text that was stripped, kept so a Radio
  Edit and an Extended Mix of one song stay distinguishable even though they
  share a `norm_key`.

`base_title` is the title with version markers removed but case and spacing
intact, for API lookups that match on the base track name.

Pure functions over strings; no I/O.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

_STRIP_PARENS = re.compile(
    r"\s*\("
    r"(?:Original Mix|Extended Mix|Extended|Radio Edit|Club Mix|Dub Mix|VIP|Instrumental|"
    r"Club Edit|Short Edit|Remaster(?:ed)?|feat\.?\s[^)]*|ft\.?\s[^)]*|"
    r"with\s[^)]*)"
    r"\)\s*",
    re.IGNORECASE,
)
_REMIX_PAREN = re.compile(r"\s*\(([^)]*(?:Remix|Mix|Edit|Version|Rework|Bootleg|Dub)[^)]*)\)\s*", re.IGNORECASE)
# Dash-form version suffix ("Title - Radio Edit"): stripped only when the tail carries a
# version word, so "A - B" titles without one are left intact. Affects base_title only.
_DASH_VERSION_SUFFIX = re.compile(
    r"\s*[-,]\s*[^-]*\b(?:Radio|Extended|Club|Dub|VIP|Edit|Remix|Mix|Version|Rework|Bootleg|"
    r"Instrumental|Mashup|Refix|Reflip|Flip|Sampler)\b.*$",
    re.IGNORECASE,
)
_BARE_EXTENDED_SUFFIX = re.compile(r"\s*-?\s*Extended\s*(?:Mix)?\s*$", re.IGNORECASE)
_FEAT_NORMALIZE = re.compile(r"\b(?:feat\.?|ft\.?|featuring)\b", re.IGNORECASE)
_COLLAB_SPLIT = re.compile(r"\s*[&,]\s*|\s+x\s+|\s+vs\.?\s+", re.IGNORECASE)
_NON_ALNUM = re.compile(r"[^a-z0-9 ]")
_WHITESPACE = re.compile(r"\s+")

FUZZY_THRESHOLD = 0.85
FUZZY_MIN_LENGTH = 15


@dataclass(frozen=True)
class NormalizedTrack:
    norm_key: str
    version_tag: str | None
    artist: str
    title: str
    base_title: str = ""


def _fold(text: str) -> str:
    """Lowercase, accent-folded, alphanumeric-only, single-spaced."""
    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return _WHITESPACE.sub(" ", _NON_ALNUM.sub("", folded.lower()).strip())


def normalize_track(artist: str, title: str) -> NormalizedTrack:
    """Build the loose match key plus the version identity for one track."""
    version_tag = None
    remix_match = _REMIX_PAREN.search(title)
    if remix_match:
        version_tag = remix_match.group(1).strip()

    title_clean = _STRIP_PARENS.sub("", title)
    title_clean = _REMIX_PAREN.sub("", title_clean)
    # Bare "Extended Mix" / "Extended" without parentheses is common in file tags.
    title_clean = _BARE_EXTENDED_SUFFIX.sub("", title_clean)

    # base_title also drops a dash-form version suffix ("Foo - Radio Edit"), which is
    # deliberately kept out of norm_key so match behaviour is unaffected.
    dash_match = _DASH_VERSION_SUFFIX.search(title_clean)
    base_title = _DASH_VERSION_SUFFIX.sub("", title_clean).strip()
    # Capture a dash-form version as the version_tag when no parenthetical one was found,
    # so a remix's radio edit keeps the remixer's lineage instead of looking like the
    # original ("X - Velto Remix Radio Edit" -> "Velto Remix Radio Edit").
    if version_tag is None and dash_match:
        version_tag = dash_match.group(0).lstrip(" -,").strip()

    artist_clean = _FEAT_NORMALIZE.sub("feat", artist.strip())
    title_clean = _FEAT_NORMALIZE.sub("feat", title_clean)

    # Sort collaborating artists so "A & B" and "B & A" share a key.
    parts = [p.strip() for p in _COLLAB_SPLIT.split(artist_clean) if p.strip()]
    if len(parts) > 1:
        artist_clean = " & ".join(sorted(parts, key=str.lower))

    return NormalizedTrack(
        norm_key=f"{_fold(artist_clean)} | {_fold(title_clean)}",
        version_tag=version_tag,
        artist=artist.strip(),
        title=title.strip(),
        base_title=base_title,
    )


def fuzzy_match(key1: str, key2: str, threshold: float = FUZZY_THRESHOLD) -> bool:
    """Whether two norm_keys describe the same track.

    Short keys (either side under `FUZZY_MIN_LENGTH` characters) must be equal —
    at that length a similarity ratio confuses genuinely different tracks.
    """
    if len(key1) < FUZZY_MIN_LENGTH or len(key2) < FUZZY_MIN_LENGTH:
        return key1 == key2
    if key1 == key2:
        return True
    if abs(len(key1) - len(key2)) / max(len(key1), len(key2)) > (1 - threshold):
        return False
    return SequenceMatcher(None, key1, key2).ratio() >= threshold
