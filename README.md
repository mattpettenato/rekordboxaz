# rekordboxaz

I built rekordboxaz to clean up my DJ library. It helps me find duplicate tracks,
check whether a longer recording adds new music and undo a file replacement.

**[Try the interactive demo](https://rekordboxaz.netlify.app/)** or open [site/index.html](site/index.html)
locally. Tap a song to hear it, then choose **Find repeats**. Four entries in the sample
playlist contain the same music under different names. One plays the same section
twice. Remove the three extra copies, listen to the result or undo the change.

The Python tool works on audio you already have. Its `dedup` command groups files by
artist and title. The demo uses the audio comparison from the replacement workflow
to search for a specific passage in the sample playlist. It never opens your library.

![The demo finds four versions of Move With Me and marks the one with the complete song](docs/cleanup.png)

## What it does

- **Finds short versions.** `rekordboxaz extended audit` flags files whose title says they are a
  short cut, or (with `--by-duration` and a Beatport token) that are shorter than the full length
  Beatport lists for that track.
- **Gates a replacement twice.** `rekordboxaz extended find` runs a quality check and then a
  structural fingerprint check over a candidate replacement file, and records a verdict per row.
- **Puts a person in the loop.** `rekordboxaz extended review` lists the queue on the command line;
  `rekordboxaz review` serves a local page that plays both files side by side and records a vote.
- **Swaps reversibly.** `rekordboxaz extended apply` replaces the audio at the library path; the
  original moves to `_replaced/`, and `rekordboxaz extended restore` puts it back.
- **Triages the crate.** `rekordboxaz curate` deals one card per unique track for keep / cull /
  skip plus energy, mood and set-slot tags. A cull is a mark; nothing on disk is deleted.
- **Exports for Rekordbox.** `rekordboxaz xml master` writes one XML covering every playlist in the
  library; `rekordboxaz playlist <url>` orders a playlist from Spotify metadata, and
  `rekordboxaz xml quality` writes a best-quality subset.

![The deck playing the matched region of Move With Me, with review controls and three tracks in the crate](docs/crate.png)

## The replacement flow

```mermaid
flowchart TD
  A[library file already on disk] --> C
  B[candidate replacement file] --> C
  C[quality check then fingerprint alignment] --> D{verdict}
  D -->|confirmed| K{Approved or eligible with --auto enabled?}
  K -->|yes| F
  K -->|no| L[Wait for approval]
  D -->|uncertain| E[human review in the local UI]
  D -->|rejected or no fingerprint| R["refused unless --force"]
  E -->|approved| F
  E -->|rejected| R
  F[journal written first] --> G[original moved to _replaced quarantine]
  G --> H[replacement written at the original path]
  H --> I[master.xml rebuilt]
  I --> J[extended restore puts the original back]
```

## How identity is verified

`src/rekordboxaz/audio_identity.py` works on the raw Chromaprint frame stream
(`fpcalc -raw -json -length 0`), not on a similarity score. Two frames count as matching within
a Hamming distance of `FP_BIT_THRESH = 6` bits out of 32. From there:

- The library file must appear as one **contiguous** stretch inside the candidate.
  `FP_ALIGN_CONFIRM = 0.70` of its frames must align at the best offset to confirm; below
  `FP_ALIGN_REJECT = 0.45` the candidate is a different recording.
- The candidate must contain **novel** material: at least `NOVELTY_MIN_MS = 45_000` ms of audio
  that is not explainable as a contiguous copy of the library file. A frame counts as reused only
  inside a matching run of `MIN_REUSE_RUN = 20` frames (about 2.5 s) or longer.
- Length has to be plausible: at least `EXTRA_MIN_MS = 60_000` ms longer and at least
  `EXTRA_MIN_FRAC = 0.20` of the original's length longer, and no more than
  `EXTRA_MAX_RATIO = 2.5` times the original. Durations are the stream lengths `fpcalc` reports;
  they are not silence-trimmed, so leading or trailing silence counts towards the comparison.
- Two or more non-overlapping full alignments of the library file inside the candidate is a loop.
- Under `MIN_FRAMES = 16` frames the fingerprint is too short to decide.

The verdict is one of four. **`confirmed`** means the alignment, length and novelty rules all
passed. **`rejected`** means one of them actively failed. **`uncertain`** means a comparison ran
and came out borderline. **`not-fingerprinted`** means no comparison ran at all (`fpcalc` missing,
a file it could not read, or a fingerprint too short to compare). Absence of evidence is never
treated as a pass, and a person can approve an `uncertain` row but not a `not-fingerprinted` one.

What it cannot tell you: the module's own docstring records the blind spot. Audio reshuffled into
chunks shorter than `MIN_REUSE_RUN` cannot be distinguished from genuinely new material by
contiguity, and per-frame matching does not help — the fingerprint space is dense enough that any
single frame has a close neighbour. A candidate assembled from sub-2.5 s shuffled
fragments therefore passes the acoustic gate. It is also an acoustic test only: it says nothing
about which master, mix or pressing a file came from. During `extended find`, the lineage check
rejects a candidate when its embedded ISRC and the Beatport ISRC are both present and differ.
Automatic swapping is off by default.

## Why the swap is reversible

[`swap_engine.py`](src/rekordboxaz/swap_engine.py) handles file replacement and recovery.

- **Refuse before touching anything.** Missing staged file, a container family that contradicts the
  destination extension, an occupied destination, an unreadable manifest, or another swap holding
  the library lock — all refused up front.
- **Journal first.** The intent, including the SHA-256 of both files, is written to
  `<playlist>/_replaced/<date>/<HHMMSS-uuid8>/restore.json` and fsynced *before* the first
  destructive step. Every destructive step is described on disk before it runs.
- **Atomic writes.** Each file is written to a temp file in the destination directory, fsynced,
  then `os.replace`d. A reader sees the whole old file or the whole new one.
- **Quarantine, not deletion.** The original and its Rekordbox `.analysis.*` sidecars move into the
  journal directory. The only file the engine ever removes is a `master.xml` it created itself,
  because that is derived data.
- **Interruption is recoverable.** `KeyboardInterrupt` rolls back and re-raises; an ordinary
  exception rolls back and returns `ok=False`. A rollback that cannot finish reports exactly what
  it left behind and where the original is, rather than claiming success. A process killed
  mid-swap leaves the journal listed as `status="pending"`, and `rekordboxaz extended restore`
  undoes it through the same code path as an ordinary restore.
- **Restore is idempotent, and refuses rather than guesses.** It compares SHA-256 against the
  journal and changes nothing if a file moved underneath it. The journal survives a restore with
  its outcome recorded, so a swap stays auditable after being undone.

## Limitations

- **Rekordbox's own analysis is not migrated.** Rekordbox keys beatgrid, cues and waveform on a
  track's Location, so after a same-path swap that analysis describes audio that is gone. The
  `.analysis.*` sidecars move into quarantine so Rekordbox re-analyzes, but cues held in
  Rekordbox's own database are untouched and have to be redone by hand.
- **Durability depends on the hardware honouring fsync.** fsync is requested for every file and,
  on POSIX, for the containing directory. On a write-caching drive without barriers, or some
  network and virtualised filesystems, a journal write or a rename can still be lost on power loss.
- **The lock only excludes another `rekordboxaz` swap** on the same library root. It does not stop
  Rekordbox, Finder or you from editing the same files mid-swap.
- **A swap is a sequence of atomic steps, not one transaction.** An interruption leaves a recorded,
  reversible intermediate state — not an invisible one, but not nothing either.
- **Fuzzy track matching is a linear scan.** `find_in_index` falls back to comparing the key
  against every key in the index, which is fine at personal-library size and would not be at scale.
- **Spotify and Beatport are tested with stub clients.** The test suite monkeypatches both; there
  is no live integration test, in CI or otherwise.
- **The two web UIs are local tools with no authentication.** They bind to loopback and refuse
  cross-origin and rebound-host requests, which is the whole of their security model. They are not
  meant to be exposed.
- **Playlist order is lost by `manifests`**, which rebuilds from path order.

## Quickstart

Python 3.10 or newer.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e .            # add '.[dev]' for nox, pytest, ruff, pip-audit
```

External tools, both resolved from `PATH`:

| Tool | Needed for |
| --- | --- |
| `ffmpeg` / `ffprobe` | the quality gate's decode and rolloff measurement; the loudness-normalized fingerprint retry; generating test fixtures. Unmeasurable means "cannot confirm", which routes to review. |
| `fpcalc` (Chromaprint) | fingerprints. Without it every identity verdict is `not-fingerprinted`, so no swap happens without `--force`. |

Configuration comes from the CLI, then the environment, then a documented default. Copy
`.env.example` to `.env` in the directory you run from:

| Variable | Meaning |
| --- | --- |
| `REKORDBOXAZ_ROOT` | library root; also `--root`, defaults to the current directory |
| `REKORDBOXAZ_CANDIDATES_DIR` | folder of candidate replacement files; also `--candidates-dir` |
| `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` / `SPOTIFY_REDIRECT_URI` | your own Spotify application, for `rekordboxaz playlist` |
| `BEATPORT_ACCESS_TOKEN` | bearer token for Beatport genre and version lookups |

**Spotify:** bring your own Spotify developer app credentials. The tool reads playlist metadata
only to match against local files and order the exported playlist, and does not play, fetch or
store Spotify audio or write Spotify metadata into files.

**Beatport credentials.** Set `BEATPORT_ACCESS_TOKEN` for `genres`, `extended audit --by-duration`
and `extended find`. Finding a replacement requires a token even when the candidate is on disk.
If a version lookup fails during `find`, the track stays pending. Run `extended find` again to retry.

Start with a copy of your library. You can organize it, review tracks with `curate` and export
playlists without a token. Start with files under `~/dj/<playlist>/organized/`. The scanner
skips symbolic links. Close the curation server with Ctrl+C before running the next command.

```bash
rekordboxaz --root ~/dj organize --dry-run
rekordboxaz --root ~/dj organize
rekordboxaz --root ~/dj curate
rekordboxaz --root ~/dj xml master
```

For replacements, set `REKORDBOXAZ_CANDIDATES_DIR` to a folder of local files and supply
your Beatport token. The review page lists uncertain fingerprint matches. To approve a
confirmed candidate, use `extended review --approve` with its library path.

```bash
rekordboxaz --root ~/dj extended audit               # queue short-version suspects
rekordboxaz --root ~/dj extended find                # requires a Beatport token
rekordboxaz --root ~/dj extended review              # list the queue
rekordboxaz --root ~/dj review                       # listen and vote on uncertain matches
rekordboxaz --root ~/dj extended apply --dry-run     # the planned swaps, nothing changed
rekordboxaz --root ~/dj extended apply
rekordboxaz --root ~/dj extended restore --list      # undo one by id if needed
rekordboxaz --root ~/dj xml master
```

## Command reference

| Command | What it does |
| --- | --- |
| `playlist <url>` | match a Spotify playlist or album against the library and write its XML |
| `organize` | file every track into `organized/<Genre>/<Artist>/` from its own tags |
| `extended audit` | scan the library and queue short-version suspects |
| `extended find` | look for a fuller version of each suspect and run the gates |
| `extended review` | list the queue, or approve/reject one row by path |
| `extended apply` | replace approved rows' audio with the fuller version (and all-pass rows with `--auto`) |
| `extended restore` | undo a swap: put the original file, manifest entry and master.xml back |
| `extended report` | list rejected rows and what is missing for each |
| `xml master` | one XML covering every playlist in the library |
| `xml quality` | write a "Best Quality" playlist manifest |
| `xml extended` | one playlist per genre of the tracks the swap engine replaced |
| `dedup` | report tracks the library holds more than one copy of |
| `sidecars` | report (or delete) analysis sidecars whose audio file is gone |
| `manifests` | rebuild `playlist.json` manifests from the files on disk |
| `genres` | tag tracks with their Beatport genre and re-file them |
| `curate` | serve the local keep/cull/vibe triage UI |
| `review` | serve the local UI for reviewing uncertain version candidates |
| `mcp` | serve the read-only MCP tools over stdio (needs the `mcp` extra) |

`--dry-run` exists on `organize`, `genres`, `manifests`, `sidecars`, `extended apply` and
`extended restore`. `extended apply --auto` and `--force` additionally require
`--i-understand-this-replaces-audio`.

## MCP server

`rekordboxaz mcp` exposes the library to an MCP client over stdio, so an AI assistant can inspect
it and preview operations without being able to change anything. Install the optional extra with
`pip install -e ".[mcp]"`.

| Tool | What it returns |
| --- | --- |
| `library_summary` | track count, playlists, tracks by genre and by format |
| `search_tracks` | tracks matching artist, title or genre substrings, paginated |
| `verify_pair` | the quality and fingerprint verdicts for a library file and a candidate file |
| `preview_swap` | the dry-run plan for replacing one file with another |
| `list_reversible_swaps` | swaps on record that `extended restore` can undo |
| `preview_restore` | the dry-run plan for undoing one swap |

Every tool is marked read-only. The two previews call the same dry-run code paths as the CLI, the
library root is fixed when the server starts, and every path a client sends must resolve inside
it. A test hashes every file under the root before and after each tool call. One documented
exception: `preview_restore` briefly creates and removes the swap lock file. `verify_pair` does not
call Beatport, so it never reports a candidate as eligible for automatic swapping.

```json
{"mcpServers": {"rekordboxaz": {"command": "rekordboxaz",
  "args": ["--root", "/path/to/your/library", "mcp"]}}}
```

## Testing

```bash
pip install -e ".[dev,mcp]"
nox -s lint          # ruff format --check, ruff check, mypy, hygiene guard, compileall
pytest
```

Run `python -m pytest -q` for the current test count and line coverage. The suite requires at least
85% coverage. CI runs lint, the suite on Python 3.10 and 3.13 with `ffmpeg` and `libchromaprint-tools`
installed, and `pip-audit --strict`. Integration tests that need `ffmpeg` or `fpcalc` skip
themselves when the binary is absent.

To check the browser demo separately, install Chrome and run `python -m pip install playwright`
in your development environment. Run `python scripts/check_demo.py` to exercise the comparison,
undo, playback, tagging and simulated swap and restore at phone and desktop widths.

To rebuild the demo fingerprints, run `python scripts/build_comparison.py` with ffmpeg and
fpcalc installed. It takes 92 seconds of "Move With Me" and joins two copies of that section
to make a longer recording. The Python engine checks the samples and the three full songs.
The browser searches the fingerprints for that section of "Move With Me". This demonstrates
one check from the replacement flow. The names and playlist changes are simulated.

What is actually tested, beyond the happy paths:

- **Per-step failure injection.** `execute_swap`'s destructive steps are named in `SWAP_STEPS`, and
  the suite fails each one in turn and asserts the library comes back byte-identical.
- **Kill recovery.** A swap killed at any step is asserted to be listed as pending, dry-runnable,
  undoable, and followed by a second swap that still works.
- **Restore round-trip.** Byte-identical restore, sidecar restore, idempotent re-runs, and refusal
  when the library file, the quarantined original or the record itself changed.
- **Rollback honesty.** A rollback that cannot finish is asserted to report `ok=False` with the
  state it left behind.
- **Request forgery on the local UIs.** A foreign origin, a rebound `Host`, a POST without the JSON
  content type, and a preflight are each asserted to be refused; a foreign page is asserted not to
  be able to trigger a swap.
- **Path containment.** Database rows pointing outside the library root, traversing or symlinked,
  of an unplayable extension, or whose file is gone all serve nothing.
- **Pure decision logic.** The identity and quality gates are decided by pure functions over frame
  arrays and measurements, so most of their behaviour is unit-tested with synthetic numbers and no
  audio at all.

## Design decisions

- **Keep the original instead of overwriting.** The swap moves the old file into
  `_replaced/<date>/<id>/`, outside `organized/`, so no library walker picks it up as a second
  copy and nothing has to be deleted for the swap to succeed.
- **A person approves what the machine is unsure about.** A swap needs a real fingerprint verdict:
  `confirmed`, or `uncertain` plus explicit human approval. `rejected` or not-fingerprinted refuses
  unless `--force`, which says in its output exactly what it overrode.
- **Refuse rather than guess.** A container family that contradicts the destination extension, an
  occupied destination, an unreadable manifest, or a file whose hash moved since the journal was
  written all stop the operation instead of being worked around.
- **Stdlib HTTP servers on loopback with origin checks.** The two UIs are `ThreadingHTTPServer`s
  with the request guards in one shared place (`local_server.py`): Host must match, state-changing
  requests must be JSON, `OPTIONS` answers 405 rather than permissive CORS, and an `Origin` must be
  this server's own. No framework, no auth layer to get wrong.
- **No hidden state outside the library root.** Queue, curation database, journals, staging and the
  Spotify token cache all live under the root you point at. Nothing is derived from where this
  source tree happens to be installed.

## Project layout

```
src/rekordboxaz/
  cli.py             argparse front end; every command's entry point
  config.py          path resolution: CLI option, then environment, then default
  audio_identity.py  structural Chromaprint gate; pure frame logic plus an fpcalc wrapper
  audio_quality.py   floor, upscale, integrity and relative-downgrade checks
  swap_engine.py     journal-first, reversible file replacement
  extended.py        the five-stage short-version pipeline and its queue database
  library.py         filesystem rules for an organized/<Genre>/<Artist>/ library
  normalize.py       track-identity normalization; loose keys plus preserved version tags
  tags.py            the one tag reader: embedded tags, then filename, then folder layout
  organize.py        file tracks into organized/ from their own tags, idempotently
  rekordbox_xml.py   the four XML and manifest builders over one collection format
  spotify.py         playlist and album metadata, for matching and ordering only
  beatport.py        genre lookup and version/lineage parsing
  genres.py          fill genres from Beatport, then re-file
  curation_db.py     keep/cull verdicts and vibe tags
  curate_server.py   local keep/cull triage UI
  review_server.py   local UI for the uncertain candidates
  local_server.py    shared loopback HTTP plumbing and request guards
  dedup.py           report duplicate copies (read-only)
  sidecars.py        find orphaned Rekordbox analysis sidecars
  manifests.py       rebuild playlist.json from disk
  mcp_server.py      read-only MCP tools over stdio (optional extra)
  static/            the two UI pages and their waveform renderer
tests/               pytest suite, mirroring the modules above
site/                the static demo page
```

## License and notices

The code is available under the [MIT license](LICENSE). The recordings in `site/audio/`
are separate from the code license. **Matt Pettenato** is the artist on *Move With Me*,
*Stay for the Rhythm* and *Stay in Motion*, created with Suno.
Repository: <https://github.com/mattpettenato/rekordboxaz>

Not affiliated with or endorsed by AlphaTheta / Pioneer DJ, Rekordbox, Spotify or Beatport. Those
names are trademarks of their respective owners.
