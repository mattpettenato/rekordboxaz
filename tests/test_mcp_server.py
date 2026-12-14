"""Tests for the read-only MCP server.

Every tool call goes through the SDK's own in-process client, so the real tool
schemas, argument validation and JSON serialization are exercised rather than
the Python functions alone. One test drives the server as a real subprocess
over stdio.

The invariant that matters most is checked by hashing every file under the
library root before and after each call: a tool must leave the tree
byte-identical, including the two preview tools. The one allowed exception is
documented in `mcp_server` — the restore preview takes and releases the library
lock file, which is gone again by the time the call returns.

Skipped entirely when the optional `mcp` extra is not installed.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp", reason="needs the optional 'mcp' extra")

import anyio
from mcp import Client, StdioServerParameters

from rekordboxaz import audio_identity, cli, mcp_server, swap_engine

HAVE_FFMPEG = shutil.which("ffmpeg") is not None

pytestmark = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg to generate audio")

TOOL_NAMES = {
    "library_summary",
    "search_tracks",
    "verify_pair",
    "preview_swap",
    "list_reversible_swaps",
    "preview_restore",
}


# ── helpers ────────────────────────────────────────────────────────────────


def _noise(path: Path, parts: list[tuple[str, int, float]]) -> Path:
    """A wav concatenating noise segments (color, seed, seconds).

    Reusing a tuple reproduces the same audio, so a segment can be embedded
    identically inside a longer file — which is what the identity gate looks
    for. Noise, not tones: chroma folds octaves, so sine waves fingerprint
    alike whatever their pitch.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    inputs: list[str] = []
    for color, seed, dur in parts:
        inputs += ["-f", "lavfi", "-i", f"anoisesrc=color={color}:seed={seed}:duration={dur}:amplitude=0.5"]
    filt = "".join(f"[{i}:a]" for i in range(len(parts))) + f"concat=n={len(parts)}:v=0:a=1[out]"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", *inputs, "-filter_complex", filt, "-map", "[out]", str(path)],
        check=True,
    )
    return path


def _tree(root: Path) -> dict[str, str]:
    """SHA-256 of every file under `root`, keyed by relative path."""
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            out[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def _call(server, name: str, arguments: dict | None = None):
    async def run():
        async with Client(server) as client:
            return await client.call_tool(name, arguments or {})

    return anyio.run(run)


def _list_tools(server):
    async def run():
        async with Client(server) as client:
            return await client.list_tools()

    return anyio.run(run)


def _ok(result):
    assert not result.is_error, result.content[0].text
    return result.structured_content


def _error_text(result) -> str:
    assert result.is_error, result.structured_content
    return result.content[0].text


@pytest.fixture
def lib(tmp_path, make_m4a):
    """A small organized library, plus a candidates folder outside the root."""
    root = tmp_path / "library"
    make_m4a(root / "Set A" / "organized" / "Tech House" / "Alpha" / "Alpha - One.m4a", artist="Alpha", title="One")
    make_m4a(
        root / "Set A" / "organized" / "Tech House" / "Alpha" / "Alpha - Two.m4a",
        artist="Alpha",
        title="Two",
        genre="Tech House",
    )
    make_m4a(root / "Set B" / "organized" / "Minimal" / "Beta" / "Beta - Three.m4a", artist="Beta", title="Three")
    candidates = tmp_path / "candidates"
    make_m4a(candidates / "Alpha - One (Extended).m4a", artist="Alpha", title="One (Extended)", seconds=3)
    return root, candidates


@pytest.fixture
def server(lib):
    root, candidates = lib
    return mcp_server.build_server(root, candidates)


# ── tool listing ───────────────────────────────────────────────────────────


def test_tools_are_listed_and_annotated_read_only(server):
    tools = _list_tools(server).tools
    assert {t.name for t in tools} == TOOL_NAMES
    for tool in tools:
        assert tool.annotations is not None, tool.name
        assert tool.annotations.read_only_hint is True, tool.name
        assert tool.annotations.destructive_hint is False, tool.name
        assert tool.description, tool.name
        assert tool.output_schema is not None, tool.name


# ── happy paths ────────────────────────────────────────────────────────────


def test_library_summary_counts_genres_formats_and_playlists(server, lib):
    root, _ = lib
    data = _ok(_call(server, "library_summary"))
    assert data["library_root"] == str(root.resolve())
    assert data["track_count"] == 3
    assert data["tracks_by_format"] == {"m4a": 3}
    assert data["tracks_by_genre"]["Tech House"] == 2
    assert data["tracks_by_genre"]["Minimal"] == 1
    assert {p["name"] for p in data["playlists"]} == {"Set A", "Set B"}
    assert data["playlist_count"] == 2


def test_search_tracks_filters_on_tags(server):
    data = _ok(_call(server, "search_tracks", {"artist": "alph"}))
    assert [t["title"] for t in data["tracks"]] == ["One", "Two"]
    assert all(t["path"].startswith("Set A/organized/") for t in data["tracks"])
    assert data["tracks"][0]["duration_ms"] > 0
    assert data["has_more"] is False

    by_title = _ok(_call(server, "search_tracks", {"title": "THREE"}))
    assert [t["artist"] for t in by_title["tracks"]] == ["Beta"]

    by_genre = _ok(_call(server, "search_tracks", {"genre": "minimal"}))
    assert [t["title"] for t in by_genre["tracks"]] == ["Three"]

    assert _ok(_call(server, "search_tracks", {"artist": "nobody"}))["tracks"] == []


def test_search_tracks_paginates(server):
    first = _ok(_call(server, "search_tracks", {"limit": 1}))
    assert len(first["tracks"]) == 1
    assert first["has_more"] is True

    rest = _ok(_call(server, "search_tracks", {"limit": 10, "offset": 1}))
    assert len(rest["tracks"]) == 2
    assert rest["has_more"] is False
    assert rest["tracks"][0]["path"] != first["tracks"][0]["path"]

    past_end = _ok(_call(server, "search_tracks", {"offset": 99}))
    assert past_end["tracks"] == []
    assert past_end["has_more"] is False


@pytest.mark.parametrize("limit", [0, mcp_server.MAX_LIMIT + 1])
def test_search_tracks_limit_is_capped(server, limit):
    assert "validation error" in _error_text(_call(server, "search_tracks", {"limit": limit}))


def test_verify_pair_reports_quality_and_identity(server):
    data = _ok(
        _call(
            server,
            "verify_pair",
            {
                "library_path": "Set A/organized/Tech House/Alpha/Alpha - One.m4a",
                "candidate_path": "Alpha - One (Extended).m4a",
            },
        )
    )
    assert data["quality"]["codec"] == "aac"
    assert data["quality"]["sample_rate"] > 0
    assert data["quality"]["reason"]
    assert data["identity"]["result"] in {"confirmed", "rejected", "uncertain", audio_identity.NOT_FINGERPRINTED}
    assert data["identity"]["reason"]
    assert data["lineage_checked"] is False
    assert data["routing"] in {"auto", "review", "rejected", "none"}
    assert data["routing"] != "auto"  # lineage is never confirmed here


@pytest.mark.skipif(not audio_identity.have_fpcalc(), reason="needs the fpcalc binary")
def test_verify_pair_runs_a_real_fingerprint_comparison(tmp_path):
    """A real fpcalc run: the shorter file is embedded inside the longer one.

    Asserted on the measurements and the deciding rule rather than on a
    "confirmed" verdict: the gate's novelty test is computed over Chromaprint
    frames, and synthetic noise is too flat in chroma for a generated file to
    read as genuinely new material. The point here is that the tool reaches the
    real fingerprint path and reports what it measured — the verdict logic
    itself is covered by `test_audio_identity*`.
    """
    root = tmp_path / "library"
    radio = [("pink", 11, 15.0), ("brown", 22, 15.0), ("white", 33, 15.0)]  # 45s
    _noise(root / "Set" / "organized" / "Tech House" / "Alpha" / "short.wav", radio)
    _noise(
        root / "Set" / "organized" / "Tech House" / "Alpha" / "long.wav",
        [("violet", 44, 31.0), *radio, ("blue", 55, 31.0)],  # 107s
    )
    server = mcp_server.build_server(root)
    data = _ok(
        _call(
            server,
            "verify_pair",
            {
                "library_path": "Set/organized/Tech House/Alpha/short.wav",
                "candidate_path": "Set/organized/Tech House/Alpha/long.wav",
            },
        )
    )
    identity = data["identity"]
    assert identity["result"] in {"confirmed", "rejected", "uncertain"}, identity
    assert identity["result"] != audio_identity.NOT_FINGERPRINTED
    assert identity["align_score"] > 0.9, identity  # the short file really is in there
    assert identity["align_offset"] > 0, identity
    assert identity["extra_ms"] > 50_000, identity
    assert identity["reason"]
    assert data["quality"]["lossless"] is True
    assert data["quality"]["codec"].startswith("pcm_")


def test_verify_pair_says_not_fingerprinted_without_fpcalc(server, monkeypatch):
    monkeypatch.setattr(audio_identity, "have_fpcalc", lambda: False)
    data = _ok(
        _call(
            server,
            "verify_pair",
            {
                "library_path": "Set A/organized/Tech House/Alpha/Alpha - One.m4a",
                "candidate_path": "Alpha - One (Extended).m4a",
            },
        )
    )
    assert data["identity"]["result"] == audio_identity.NOT_FINGERPRINTED
    assert "fpcalc" in data["identity"]["reason"]
    assert any("not established" in note for note in data["notes"])


def test_preview_swap_plans_without_touching_anything(server, lib):
    root, _ = lib
    before = _tree(root)
    data = _ok(
        _call(
            server,
            "preview_swap",
            {
                "library_path": "Set A/organized/Tech House/Alpha/Alpha - One.m4a",
                "candidate_path": "Alpha - One (Extended).m4a",
            },
        )
    )
    assert data["would_proceed"] is True
    assert data["reason"] == "dry-run"
    assert data["playlist_dir"] == "Set A"
    assert data["planned_path"] == "Set A/organized/Tech House/Alpha/Alpha - One.m4a"
    assert any("would quarantine" in step for step in data["planned_steps"])
    assert any("would write" in step for step in data["planned_steps"])
    assert _tree(root) == before


def test_preview_swap_refuses_a_container_mismatch(server, lib):
    _, candidates = lib
    # wav bytes under an .m4a name: ffmpeg picks its muxer from the extension,
    # so the file has to be written as a wav and then copied.
    _noise(candidates / "real.wav", [("white", 7, 2.0)])
    shutil.copy(candidates / "real.wav", candidates / "wrong.m4a")
    data = _ok(
        _call(
            server,
            "preview_swap",
            {
                "library_path": "Set A/organized/Tech House/Alpha/Alpha - One.m4a",
                "candidate_path": "wrong.m4a",
            },
        )
    )
    assert data["would_proceed"] is False
    assert "holds wav data" in data["reason"]
    assert data["planned_steps"] == []


def test_preview_swap_rejects_a_file_outside_an_organized_tree(server, lib):
    root, _ = lib
    loose = root / "loose.m4a"
    shutil.copy(root / "Set A" / "organized" / "Tech House" / "Alpha" / "Alpha - One.m4a", loose)
    text = _error_text(
        _call(server, "preview_swap", {"library_path": "loose.m4a", "candidate_path": "Alpha - One (Extended).m4a"})
    )
    assert "organized/ tree" in text


# ── swap records and the restore preview ───────────────────────────────────


@pytest.fixture
def swapped(lib):
    """A real, completed swap in the temp library, so a journal exists to undo.

    Performed by calling the engine directly — not through any MCP tool — with
    `library_root=None` so no master.xml is written.
    """
    root, candidates = lib
    base = root / "Set A"
    old = base / "organized" / "Tech House" / "Alpha" / "Alpha - One.m4a"
    staged = candidates / "staged.m4a"
    shutil.copy(candidates / "Alpha - One (Extended).m4a", staged)
    result = swap_engine.execute_swap(
        base_dir=base,
        old_path=old,
        staged_file=staged,
        new_filename=old.name,
        genre="Tech House",
        artist="Alpha",
        reason="test fixture",
        candidate_url="",
        library_root=None,
    )
    assert result.ok, result.reason
    return root, result.swap_id


def test_list_reversible_swaps_and_preview_restore(server, swapped):
    root, swap_id = swapped
    listed = _ok(_call(server, "list_reversible_swaps"))
    assert [s["swap_id"] for s in listed["swaps"]] == [swap_id]
    row = listed["swaps"][0]
    assert row["status"] == "complete"
    assert row["original_path"] == "Set A/organized/Tech House/Alpha/Alpha - One.m4a"
    assert row["record_path"].startswith("Set A/_replaced/")
    assert listed["has_more"] is False

    before = _tree(root)
    preview = _ok(_call(server, "preview_restore", {"swap_id": swap_id}))
    assert preview["would_succeed"] is True
    assert preview["swap_id"] == swap_id
    assert "would restore" in preview["reason"]
    assert any("Alpha - One.m4a" in step for step in preview["planned_steps"])
    assert _tree(root) == before, "the restore preview changed the library"
    assert not (root / swap_engine.LOCK_NAME).exists(), "the lock file was left behind"


def test_list_reversible_swaps_paginates(server, swapped):
    page = _ok(_call(server, "list_reversible_swaps", {"limit": 1, "offset": 1}))
    assert page["swaps"] == []
    assert page["has_more"] is False


def test_preview_restore_reports_an_unknown_id(server):
    data = _ok(_call(server, "preview_restore", {"swap_id": "2020-01-01-000000-deadbeef"}))
    assert data["would_succeed"] is False
    assert "no swap with id" in data["reason"]
    assert data["planned_steps"] == []


# ── path handling ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "bad",
    [
        "../outside.m4a",
        "Set A/../../outside.m4a",
        "/etc/hosts",
        "escape.m4a",  # a symlink inside the root pointing out of it
        "",
        "has\x00null.m4a",
    ],
)
def test_paths_outside_the_root_are_refused(server, lib, bad):
    root, _ = lib
    outside = root.parent / "outside.m4a"
    shutil.copy(root / "Set A" / "organized" / "Tech House" / "Alpha" / "Alpha - One.m4a", outside)
    (root / "escape.m4a").symlink_to(outside)

    text = _error_text(_call(server, "verify_pair", {"library_path": bad, "candidate_path": "whatever.m4a"}))
    assert "library_path" in text
    assert "outside" in text or "required" in text or "null byte" in text


def test_a_candidate_outside_both_roots_is_refused(server, lib):
    root, _ = lib
    stray = root.parent / "stray.m4a"
    shutil.copy(root / "Set A" / "organized" / "Tech House" / "Alpha" / "Alpha - One.m4a", stray)
    text = _error_text(
        _call(
            server,
            "verify_pair",
            {
                "library_path": "Set A/organized/Tech House/Alpha/Alpha - One.m4a",
                "candidate_path": str(stray),
            },
        )
    )
    assert "candidate_path is outside" in text


def test_a_candidate_in_the_candidates_folder_is_accepted_by_absolute_path(server, lib):
    _, candidates = lib
    data = _ok(
        _call(
            server,
            "verify_pair",
            {
                "library_path": "Set A/organized/Tech House/Alpha/Alpha - One.m4a",
                "candidate_path": str(candidates / "Alpha - One (Extended).m4a"),
            },
        )
    )
    assert data["candidate_path"].endswith("Alpha - One (Extended).m4a")


def test_a_missing_file_is_a_clear_error(server):
    text = _error_text(
        _call(
            server,
            "verify_pair",
            {"library_path": "Set A/organized/Tech House/Alpha/gone.m4a", "candidate_path": "whatever.m4a"},
        )
    )
    assert "library_path does not exist" in text


def test_an_unsupported_extension_is_refused(server, lib):
    root, _ = lib
    (root / "notes.txt").write_text("not audio", encoding="utf-8")
    text = _error_text(_call(server, "verify_pair", {"library_path": "notes.txt", "candidate_path": "notes.txt"}))
    assert "not a supported audio file" in text


def test_a_directory_is_refused(server):
    text = _error_text(_call(server, "verify_pair", {"library_path": "Set A", "candidate_path": "Set A"}))
    assert "not a supported audio file" in text or "not a file" in text


# ── the invariant, across every tool ───────────────────────────────────────


def test_no_tool_changes_the_library(server, swapped, lib):
    """Every tool, on its happy path, leaves the tree byte-identical."""
    root, swap_id = swapped
    _, candidates = lib
    pair = {
        "library_path": "Set A/organized/Tech House/Alpha/Alpha - Two.m4a",
        "candidate_path": str(candidates / "Alpha - One (Extended).m4a"),
    }
    calls = [
        ("library_summary", {}),
        ("search_tracks", {}),
        ("search_tracks", {"artist": "alpha", "limit": 1}),
        ("verify_pair", pair),
        ("preview_swap", pair),
        ("list_reversible_swaps", {}),
        ("preview_restore", {"swap_id": swap_id}),
    ]
    before = _tree(root)
    assert before, "the fixture library is empty"
    for name, args in calls:
        _ok(_call(server, name, args))
        assert _tree(root) == before, f"{name} changed the library"


# ── stdio transport and the CLI ────────────────────────────────────────────


def test_the_real_server_answers_over_stdio(lib):
    """Spawn `python -m rekordboxaz.cli --root <dir> mcp` and talk to it."""
    root, _ = lib
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "rekordboxaz.cli", "--root", str(root), "mcp"],
    )

    async def run():
        with anyio.fail_after(120):
            async with Client(params) as client:
                tools = await client.list_tools()
                summary = await client.call_tool("library_summary", {})
                return {t.name for t in tools.tools}, summary

    names, summary = anyio.run(run)
    assert names == TOOL_NAMES
    assert _ok(summary)["track_count"] == 3


def test_mcp_subcommand_help_exits_cleanly_without_starting_a_server():
    with pytest.raises(SystemExit) as excinfo:
        cli.build_parser().parse_args(["mcp", "--help"])
    assert excinfo.value.code == 0


def test_mcp_subcommand_explains_the_missing_extra(monkeypatch, capsys, lib):
    """Without the SDK the command exits with one line, not a traceback."""
    import importlib.util

    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **kw: None if name == "mcp" else real(name))
    root, _ = lib
    assert cli.main(["--root", str(root), "mcp"]) == 2
    assert 'pip install "rekordboxaz[mcp]"' in capsys.readouterr().err


def test_the_candidates_folder_is_optional(lib):
    root, _ = lib
    server = mcp_server.build_server(root)
    text = _error_text(
        _call(
            server,
            "verify_pair",
            {
                "library_path": "Set A/organized/Tech House/Alpha/Alpha - One.m4a",
                "candidate_path": str(Path(root).parent / "candidates" / "Alpha - One (Extended).m4a"),
            },
        )
    )
    assert "candidate_path is outside" in text


def test_a_broken_manifest_is_reported_in_notes_not_on_stdout(server, lib, capsys):
    root, _ = lib
    (root / "Set A" / "playlist.json").write_text("{not json", encoding="utf-8")
    data = _ok(_call(server, "library_summary"))
    assert any("failed to read" in note for note in data["notes"])
    assert "failed to read" not in capsys.readouterr().out


def test_the_summary_json_round_trips(server):
    """The structured content is plain JSON, as the client receives it."""
    result = _call(server, "library_summary")
    assert json.loads(result.content[0].text)["track_count"] == 3
