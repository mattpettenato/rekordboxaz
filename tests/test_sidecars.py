"""Orphaned analysis sidecars: only recognized sidecar names are ever reported or deleted."""

from __future__ import annotations

from rekordboxaz import sidecars


def _touch(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_delete_keeps_playable_audio_named_like_a_sidecar(tmp_path):
    folder = tmp_path / "pl/organized/House/A"
    playable = _touch(folder / "Mix.v2.analysis.final.mp3")
    orphan = _touch(folder / "gone.m4a.analysis.v2.json")

    assert sidecars.delete_orphans(tmp_path) == (1, [])

    assert playable.exists()
    assert not orphan.exists()


def test_only_sidecars_of_supported_audio_count_as_orphans(tmp_path):
    folder = tmp_path / "pl/organized/House/A"
    _touch(folder / "here.m4a")
    _touch(folder / "here.m4a.analysis.v2.json")
    _touch(folder / "Mix.v2.analysis.final.json")
    _touch(folder / "notes.analysis.json")
    untagged = _touch(folder / "gone.FLAC.analysis.json")
    tagged = _touch(folder / "[gone].mp3.analysis.v2.json")

    assert sidecars.find_orphans(tmp_path) == sorted([untagged, tagged])
