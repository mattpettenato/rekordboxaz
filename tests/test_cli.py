"""Every command's --help, plus the CLI's own error handling.

`--help` must exit 0 without touching the library or the network, so these also
guard against a command doing work while its parser is being built.
"""

from __future__ import annotations

import json

import pytest

from rekordboxaz import cli
from rekordboxaz.beatport import BeatportAuthError

COMMANDS = [
    [],
    ["playlist"],
    ["organize"],
    ["extended"],
    ["extended", "audit"],
    ["extended", "find"],
    ["extended", "review"],
    ["extended", "apply"],
    ["extended", "restore"],
    ["extended", "report"],
    ["xml"],
    ["xml", "master"],
    ["xml", "quality"],
    ["xml", "extended"],
    ["dedup"],
    ["sidecars"],
    ["manifests"],
    ["genres"],
    ["curate"],
    ["review"],
]


@pytest.mark.parametrize("command", COMMANDS, ids=lambda c: " ".join(c) or "root")
def test_help_exits_zero(command, capsys):
    with pytest.raises(SystemExit) as excinfo:
        cli.main([*command, "--help"])
    assert excinfo.value.code == 0
    assert "usage:" in capsys.readouterr().out


def test_every_command_is_wired_to_a_handler():
    choices = next(action.choices for action in cli.build_parser()._actions if getattr(action, "choices", None))
    assert set(choices) == set(cli._COMMANDS)


def test_missing_command_exits_nonzero():
    with pytest.raises(SystemExit) as excinfo:
        cli.main([])
    assert excinfo.value.code != 0


def test_missing_root_is_reported(tmp_path, capsys):
    assert cli.main(["--root", str(tmp_path / "nope"), "organize"]) == 2
    assert "library root does not exist" in capsys.readouterr().err


def test_beatport_auth_error_becomes_exit_one(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.genres, "backfill", lambda *a, **k: (_ for _ in ()).throw(BeatportAuthError("no token")))
    assert cli.main(["--root", str(tmp_path), "genres"]) == 1
    assert "no token" in capsys.readouterr().err


def test_apply_requires_the_acknowledgement_for_auto(tmp_path, capsys):
    # The acknowledgement is named for what the swap does: it replaces the audio at a
    # library path. It deletes nothing -- the original is quarantined and restorable.
    assert cli.main(["--root", str(tmp_path), "extended", "apply", "--auto"]) == 2
    assert "i-understand-this-replaces-audio" in capsys.readouterr().out


def test_sidecars_reports_before_it_deletes(tmp_path, capsys):
    audio = tmp_path / "pl/organized/House/A/gone.m4a"
    audio.parent.mkdir(parents=True)
    orphan = audio.with_name(f"{audio.name}.analysis.v2.json")
    orphan.write_text("{}", encoding="utf-8")

    assert cli.main(["--root", str(tmp_path), "sidecars"]) == 0
    assert orphan.exists()
    assert "1 orphaned" in capsys.readouterr().out

    assert cli.main(["--root", str(tmp_path), "sidecars", "--delete", "--dry-run"]) == 0
    assert orphan.exists()

    assert cli.main(["--root", str(tmp_path), "sidecars", "--delete"]) == 0
    assert not orphan.exists()


def test_manifests_dry_run_leaves_the_file_alone(tmp_path, capsys):
    audio = tmp_path / "pl/organized/House/A/A - X.m4a"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"x")
    manifest = tmp_path / "pl/playlist.json"
    manifest.write_text(json.dumps({"name": "pl", "tracks": []}), encoding="utf-8")

    assert cli.main(["--root", str(tmp_path), "manifests", "--dry-run"]) == 0
    assert json.loads(manifest.read_text(encoding="utf-8"))["tracks"] == []
    assert "0 -> 1 tracks" in capsys.readouterr().out

    assert cli.main(["--root", str(tmp_path), "manifests"]) == 0
    assert json.loads(manifest.read_text(encoding="utf-8"))["tracks"] == [str(audio.resolve())]


def test_dedup_reports_copies_across_playlists(tmp_path, capsys):
    for playlist in ("plA", "plB"):
        path = tmp_path / playlist / "organized/House/A/A - Same.m4a"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x")

    assert cli.main(["--root", str(tmp_path), "dedup"]) == 0
    out = capsys.readouterr().out
    assert "1 duplicate set(s), 2 files (1 redundant copies)" in out


@pytest.mark.parametrize("failure", ["timeout", "bad response"])
def test_failed_version_lookup_can_be_retried(tmp_path, monkeypatch, failure):
    from contextlib import closing

    from rekordboxaz import beatport, extended

    def unavailable(*args):
        if failure == "timeout":
            raise beatport.requests.Timeout()
        return {"error": "unavailable"}

    monkeypatch.setenv(beatport.TOKEN_ENV, "test")
    monkeypatch.setattr(beatport, "_get", unavailable)
    command = ["--root", str(tmp_path), "extended", "find"]
    with closing(extended.get_db(tmp_path / cli.QUEUE_DB_NAME)) as db:
        extended.enqueue_suspect(
            db, extended.Suspect(str(tmp_path / "test.m4a"), "A", "Song", "Radio Edit", 1000, "short", "high")
        )
        assert cli.main(command) == 1
        assert len(extended.list_queue(db, "pending")) == 1
        monkeypatch.setattr(beatport, "_get", lambda *a: {"results": []})
        assert cli.main(command) == 0
        assert len(extended.list_queue(db, "rejected")) == 1


def test_review_cannot_approve_a_missing_row(tmp_path, capsys):
    assert cli.main(["--root", str(tmp_path), "extended", "review", "--approve", "absent.mp3"]) == 1
    assert "approved" not in capsys.readouterr().out


def test_apply_reports_missing_candidate_as_failure(tmp_path):
    from contextlib import closing

    from rekordboxaz import extended

    with closing(extended.get_db(tmp_path / cli.QUEUE_DB_NAME)) as db:
        extended.enqueue_suspect(db, extended.Suspect("test.m4a", "A", "Song", "Radio Edit", 1000, "short", "high"))
        extended.set_status(db, "test.m4a", "approved")
    assert cli.main(["--root", str(tmp_path), "extended", "apply"]) == 1
