"""Regenerate site/fingerprints.js from the bundled audio with ffmpeg and fpcalc."""

import json
import subprocess
import tempfile
from pathlib import Path

from rekordboxaz.audio_identity import classify_structural, raw_fingerprint

SITE = Path(__file__).resolve().parents[1] / "site"


def fingerprint(path: Path) -> tuple[list[int], int]:
    result = raw_fingerprint(path)
    if result is None:
        raise SystemExit(f"Could not fingerprint {path.name} with fpcalc")
    frames, seconds = result
    return frames, round(seconds * 1000)


def main() -> None:
    audio = SITE / "audio"
    full = audio / "move-with-me.mp3"
    ffmpeg = ["ffmpeg", "-nostdin", "-loglevel", "error"]
    with tempfile.TemporaryDirectory() as tmp:
        excerpt = Path(tmp) / "excerpt.wav"
        loop = Path(tmp) / "loop.wav"
        subprocess.run([*ffmpeg, "-ss", "44", "-i", str(full), "-t", "92", str(excerpt)], check=True)
        subprocess.run(
            [
                *ffmpeg,
                "-i",
                str(excerpt),
                "-i",
                str(excerpt),
                "-filter_complex",
                "[0:a][1:a]concat=n=2:v=0:a=1",
                str(loop),
            ],
            check=True,
        )
        sources = {
            "excerpt": excerpt,
            "full": full,
            "loop": loop,
            "rhythm": audio / "stay-for-the-rhythm.mp3",
            "motion": audio / "stay-in-motion.mp3",
        }
        clips = {name: fingerprint(path) for name, path in sources.items()}

    excerpt_frames, excerpt_ms = clips["excerpt"]
    if excerpt_ms != 92_000 or clips["loop"][1] != 184_000:
        raise SystemExit("Expected a 92-second excerpt and a 184-second loop")

    expected_results = {
        "full": ("confirmed", 1),
        "loop": ("rejected", 2),
        "rhythm": ("rejected", 0),
        "motion": ("rejected", 0),
    }
    for name, expected in expected_results.items():
        frames, duration_ms = clips[name]
        verdict = classify_structural(excerpt_frames, frames, radio_ms=excerpt_ms, candidate_ms=duration_ms)
        if (verdict.result, verdict.disjoint_matches) != expected:
            raise SystemExit(f"Unexpected result for {name}: {verdict}")
        print(
            f"{name}: {duration_ms} ms, {verdict.result}, {verdict.disjoint_matches} matches, score {verdict.align_score}"
        )

    data = ",\n".join(f"  {name}: {json.dumps(frames, separators=(',', ':'))}" for name, (frames, _) in clips.items())
    (SITE / "fingerprints.js").write_text(
        f"// Generated fingerprints for the comparison demo.\nwindow.RBFingerprints = {{\n{data}\n}};\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
