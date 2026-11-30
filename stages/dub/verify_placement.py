"""Audio placement check, `cook dub verify --placement`.

Assemble writes each take at its cue's start on the original clock, and the
placement invariant is enforced inside the assembler. This module measures the
result on the dub track: for each cue, the time from the cue's start to the
first frame that carries speech. The dub track is what the encode mixes, on
the same clock, so a late or silent cue here is late or silent in the video.
Speech is detected by level alone, at the assembler's own silence threshold.
An ASR model's first-word time is not a measurement of this: given 0.6 s of
silence before the speech, one run of faster-whisper reported 0.0 to 0.4 s.

FUNCTIONS ONLY, the CLI lives in cook. Needs numpy; standard library otherwise.
"""
from __future__ import annotations

import contextlib
import importlib.util
import wave
from pathlib import Path


def _stage(stage: str, script: str):
    """A module shipped under stages/, loaded by file path as cook loads stages."""
    path = Path(__file__).resolve().parent.parent / stage / script
    spec = importlib.util.spec_from_file_location(f"cook_stages_{stage}_{script[:-3]}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


check_fit = _stage("dub", "check_fit.py")
assembler = _stage("dub", "full_dub.py")

LATE_S = 0.35                 # speech starting later than this after its cue fails the cue
FRAME_S = 0.01                # the level is measured in frames of this length


def speech_onset(samples, rate: int) -> float | None:
    """Seconds until the first frame whose RMS reaches the assembler's silence
    threshold, or None when no frame does. `samples` is mono, full scale."""
    import numpy as np
    n = int(rate * FRAME_S)
    frames = samples[:len(samples) // n * n].reshape(-1, n)
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1))
    loud = np.flatnonzero(20 * np.log10(rms + 1e-12) >= assembler.EDGE_TRIM_THRESHOLD_DB)
    return None if not len(loud) else float(loud[0] * FRAME_S)


def check(root: Path, name: str, cues: list[int] | None = None, log=print) -> dict:
    """Measure every cue of the dub track, or only the given cue numbers.
    `issues` names each cue whose speech starts more than LATE_S after the cue
    and each cue with no speech in its window; `onsets` holds every measurement."""
    p = assembler.paths(root, name)
    if not p["dub_wav"].is_file():
        raise FileNotFoundError(f"dub track not found: {p['dub_wav']}")
    script = assembler.load_cues(p["en_full_srt"], p["zh_dub_txt"])
    if cues and max(cues) > len(script):
        raise ValueError(f"cue {max(cues)} is outside the {len(script)} cues of {p['en_full_srt'].name}")
    total = check_fit.raw_seconds(root, name)

    import numpy as np
    issues, onsets = [], []
    with contextlib.closing(wave.open(str(p["dub_wav"]), "rb")) as w:
        rate, channels = w.getframerate(), w.getnchannels()
        for n, (idx, start, _end, _en, _zh) in enumerate(script, 1):
            if cues and idx not in cues:
                continue
            window = assembler.cue_window(script, n - 1, total)
            w.setpos(int(start * rate))
            samples = np.frombuffer(w.readframes(int(window * rate)), np.int16) / 32768.0
            if channels > 1:
                samples = samples.reshape(-1, channels).mean(axis=1)
            onset = speech_onset(samples, rate)
            if onset is None:
                issues.append(f"cue {idx}: no speech in its {window:.2f}s window from {start:.2f}s")
                log(f"  cue {idx}: no speech")
            else:
                if onset > LATE_S:
                    issues.append(f"cue {idx}: speech starts {onset:.2f}s after the cue start at "
                                  f"{start:.2f}s (limit {LATE_S}s)")
                log(f"  cue {idx}: speech at +{onset:.2f}s")
            onsets.append({"cue": idx, "onset": onset})
    return {"ok": not issues, "issues": issues, "checked": len(onsets), "late_after_s": LATE_S,
            "onsets": onsets}
