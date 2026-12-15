"""Beatport genre backfill: tag, then re-file. The lookup itself is stubbed."""

from __future__ import annotations

import shutil

import pytest

from rekordboxaz import genres
from rekordboxaz.tags import read_tags

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def test_backfill_tags_and_refiles_known_tracks(tmp_path, monkeypatch, make_m4a):
    known = make_m4a(tmp_path / "pl/organized/Unknown/Luma Vale/a.m4a", artist="Luma Vale", title="Cloudline")
    unknown = make_m4a(tmp_path / "pl/organized/Unknown/Nobody/b.m4a", artist="Nobody", title="Obscure")

    monkeypatch.setattr(genres, "lookup_genres", lambda pairs, workers=6: {("Luma Vale", "Cloudline"): "Minimal"})

    found, moved, failures = genres.backfill(tmp_path)

    assert (found, moved, failures) == (1, 1, [])
    moved_path = tmp_path / "pl/organized/Minimal/Luma Vale/a.m4a"
    assert moved_path.exists()
    assert read_tags(moved_path).genre == "Minimal"
    assert not known.exists()
    assert unknown.exists()  # Beatport had nothing, so it was left alone


def test_backfill_dry_run_writes_nothing(tmp_path, monkeypatch, make_m4a):
    path = make_m4a(tmp_path / "pl/organized/Unknown/Luma Vale/a.m4a", artist="Luma Vale", title="Cloudline")
    monkeypatch.setattr(genres, "lookup_genres", lambda pairs, workers=6: {("Luma Vale", "Cloudline"): "Minimal"})

    found, moved, failures = genres.backfill(tmp_path, dry_run=True)

    assert (found, moved, failures) == (1, 1, [])
    assert path.exists()
    assert read_tags(path).genre == "Unknown"  # the folder genre, still untagged
    assert not (tmp_path / "pl/organized/Minimal").exists()
