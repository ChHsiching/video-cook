"""Pre-assemble length check of synthesized takes, the fit block of `cook dub verify-takes`.

The length gate plans from characters and a measured rate; a take's real
length exists only once it is synthesized. The fit pass then speeds up every
take longer than its window and reports nothing below a factor of 1.5, while
the rule is that an over-long line is rewritten and re-synthesized. This
module asks the assembler's own rule for every cached take and names the
ones the fit pass would compress.

FUNCTIONS ONLY, the CLI lives in cook (standard library alone here).
"""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path


def _stage(stage: str, script: str):
    """A module shipped under stages/, loaded by file path as cook loads stages."""
    path = Path(__file__).resolve().parent.parent / stage / script
    spec = importlib.util.spec_from_file_location(f"cook_stages_{stage}_{script[:-3]}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# The length gate's coverage ceiling: the same rule, planned from characters there and measured from audio here.
DEFAULT_MAX_FACTOR = _stage("dub", "length_gate.py").COVERAGE_MAX


def raw_seconds(root: Path, name: str) -> float:
    """Duration of raw/<name>.raw.mp4, which ends the last cue's window."""
    video = root / "raw" / f"{name}.raw.mp4"
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=noprint_wrappers=1:nokey=1", str(video)],
                           capture_output=True, text=True)
    except FileNotFoundError:
        raise RuntimeError("ffprobe is not on PATH; cook needs ffmpeg (run cook doctor)") from None
    try:
        seconds = float(r.stdout.strip()) if r.returncode == 0 else 0.0
    except ValueError:
        seconds = 0.0
    if seconds <= 0:
        raise RuntimeError(f"could not read the duration of {video}")
    return seconds


def check(root: Path, name: str, max_factor: float = DEFAULT_MAX_FACTOR) -> dict:
    """Compare every cached take with its window. `compressed` lists the takes
    the fit pass would speed up, with the factor; `issues` names each one past
    `max_factor` and each cue without a usable take."""
    assembler = _stage("dub", "full_dub.py")
    p = assembler.paths(root, name)
    cues = assembler.load_cues(p["en_full_srt"], p["zh_dub_txt"])
    total = raw_seconds(root, name)
    compressed, issues = [], []
    for i, (idx, start, _end, _en, _zh) in enumerate(cues):
        wav = assembler.synth_take(p, idx)
        if not assembler.is_take(wav):
            issues.append(f"cue {idx}: no usable take ({wav.relative_to(p['root'])})")
            continue
        audio = assembler.get_dur(wav)
        window = assembler.cue_window(cues, i, total)
        factor = assembler.fit_factor(audio, window)
        if assembler.needs_fit(audio, window):
            compressed.append({"cue": idx, "start": round(start, 3), "audio": round(audio, 3),
                               "window": round(window, 3), "factor": round(factor, 3)})
            if factor > max_factor:
                issues.append(f"cue {idx}: take {audio:.2f}s in a {window:.2f}s window "
                              f"(x{factor:.2f}, over {max_factor})")
    return {"ok": not issues, "issues": issues, "cues": len(cues), "max_factor": max_factor,
            "compressed": compressed}
