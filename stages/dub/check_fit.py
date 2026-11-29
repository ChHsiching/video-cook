"""Pre-assemble length check of synthesized takes — the fit block of `cook dub verify-takes`.

Also holds `drop_takes`, behind `cook dub synth --resynth`.

The length gate plans from characters and a measured rate; a take's real
length exists only once it is synthesized. The assembler then compresses
every take longer than its window (cue start -> next cue's start) and says
nothing about it below a factor of 1.5, while the rule is that an over-long
line is rewritten and re-synthesized, never left to atempo. One run found
nine takes 13-22 percent over only after assembly had squeezed them. This
module measures every cached take against its real window and names the ones
the assembler would compress.

FUNCTIONS ONLY — the CLI lives in cook (standard library alone here).
"""
from __future__ import annotations

import contextlib
import re
import wave
from pathlib import Path

# The assembler's own fit tolerance: a take within this of its window is
# left at its natural pace.
TOL_S = 0.01
# Same ceiling as the length gate's coverage band (length_gate.COVERAGE_MAX).
DEFAULT_MAX_FACTOR = 1.12

_TIMING = re.compile(r"(\d+):(\d\d):(\d\d)[,.](\d{1,4})\s*-->")


def read_starts(en_full_srt: Path) -> list[float]:
    """Start time of every cue in the full-sentence English SRT."""
    starts = []
    for block in re.split(r"\n\s*\n", en_full_srt.read_text(encoding="utf-8").strip()):
        lines = [l for l in block.splitlines() if l.strip()]
        if len(lines) < 3:
            continue
        m = _TIMING.match(lines[1].strip())
        if not m:
            raise ValueError(f"{en_full_srt.name}: cue {lines[0]} has a malformed timing line: {lines[1]!r}")
        h, mn, s, frac = m.groups()
        starts.append(int(h) * 3600 + int(mn) * 60 + int(s) + int(frac) / 10 ** len(frac))
    return starts


def windows(starts: list[float], video_seconds: float) -> list[float]:
    """Each cue's slot: its start to the next cue's start; the last cue runs
    to the end of the video."""
    return [b - a for a, b in zip(starts, starts[1:] + [video_seconds])]


def take_seconds(path: Path) -> float:
    with contextlib.closing(wave.open(str(path), "rb")) as w:
        return w.getnframes() / float(w.getframerate())


def check(root: Path, name: str, video_seconds: float, max_factor: float = DEFAULT_MAX_FACTOR) -> dict:
    """Compare every cached take with its window. `compressed` lists the takes
    the assembler would speed up (audio longer than window + tolerance);
    `ok` is False once any of them passes `max_factor`."""
    starts = read_starts(root / "transcript" / f"{name}.en.full.srt")
    slots = windows(starts, video_seconds)
    seg = root / "dubbed" / "_full" / "_segments"
    missing, compressed = [], []
    for i, window in enumerate(slots, 1):
        wav = seg / f"sent_{i:04d}.wav"
        if not wav.is_file() or wav.stat().st_size <= 1000:
            missing.append(i)
            continue
        audio = take_seconds(wav)
        if audio > window + TOL_S:
            compressed.append({"cue": i, "start": round(starts[i - 1], 3), "audio": round(audio, 3),
                               "window": round(window, 3), "factor": round(audio / window, 3)})
    over = [c for c in compressed if c["factor"] > max_factor]
    return {
        "ok": not over and not missing,
        "cues": len(slots),
        "max_factor": max_factor,
        "compressed": compressed,
        "over": over,
        "missing": missing,
    }


def drop_takes(root: Path, cues: list[int]) -> list[int]:
    """Delete the cached audio of the given cues so synth makes them again:
    the take itself in both caches and its chunk files. The cache is keyed by
    cue number and blind to text, so a line edited after its take exists keeps
    the old audio until the take is deleted. Returns the cues that had audio."""
    full = root / "dubbed" / "_full"
    dropped = []
    for i in cues:
        hit = False
        for folder in (full / "_segments", full / "_segments_fitted"):
            wav = folder / f"sent_{i:04d}.wav"
            if wav.is_file():
                wav.unlink()
                hit = True
        for chunk in (full / "_chunkcache").glob(f"c{i:04d}_*.wav"):
            chunk.unlink()
            hit = True
        if hit:
            dropped.append(i)
    return dropped
