"""ASR round-trip of synthesized takes — `cook dub verify-takes`.

A synthesized take can be wrong in ways its file size never shows: half the
line spoken twice, a first syllable dropped. Transcribe each cached take back
and compare it with the line it was synthesized from; a low similarity names
the cue to re-synthesize. Similarity is difflib's ratio over the characters
that carry speech (CJK and ASCII letters and digits, lowercased), so
punctuation and spacing never count against a take.

FUNCTIONS ONLY — the CLI lives in cook, which loads this module in-process
(faster-whisper comes with the whisperx install the shared environment
already guarantees).
"""
from __future__ import annotations

import difflib
import re
from pathlib import Path

# Below this a take has lost or gained real words. Clean takes land 0.92-1.00;
# a take that repeated its first half scored about 0.8.
DEFAULT_THRESHOLD = 0.85
# The large model reads cloned Chinese voices reliably; the small one used
# for coverage audits mis-hears too much to judge a take by.
DEFAULT_MODEL = "large-v3"


def normalize(text: str) -> str:
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", text).lower()


def similarity(script: str, heard: str) -> float:
    return difflib.SequenceMatcher(None, normalize(script), normalize(heard), autojunk=False).ratio()


def pair_takes(root: Path) -> list[tuple[Path, str]]:
    """[(wav, script line)] in cue order: translations_dub.txt line N pairs
    with dubbed/_full/_segments/sent_NNNN.wav, the synth layout's contract."""
    trans = root / "transcript" / "translations_dub.txt"
    if not trans.is_file():
        raise FileNotFoundError(f"translations file not found: {trans}")
    seg_dir = root / "dubbed" / "_full" / "_segments"
    wavs = sorted(seg_dir.glob("sent_*.wav")) if seg_dir.is_dir() else []
    lines = [l.strip() for l in trans.read_text(encoding="utf-8").splitlines() if l.strip()]
    if not wavs:
        raise FileNotFoundError(f"no sent_*.wav under {seg_dir}")
    if len(wavs) != len(lines):
        raise ValueError(f"{len(lines)} translation lines vs {len(wavs)} segment wavs — they must pair 1:1")
    return list(zip(wavs, lines))


def check(root: Path, threshold: float = DEFAULT_THRESHOLD, model: str = DEFAULT_MODEL,
          device: str = "cpu", compute_type: str = "int8", cues: list[int] | None = None,
          log=print) -> dict:
    """Transcribe every cached take (or the given cue numbers) and compare it
    with its script line. `low` lists the takes under `threshold`, lowest
    first; `ok` is False when any take is under or missing."""
    pairs = pair_takes(root)
    from faster_whisper import WhisperModel

    asr = WhisperModel(model, device=device, compute_type=compute_type)
    rows, missing = [], []
    for i, (wav, script) in enumerate(pairs, 1):
        if cues and i not in cues:
            continue
        if wav.stat().st_size <= 1000:
            missing.append(i)
            continue
        segments, _ = asr.transcribe(str(wav), language="zh", vad_filter=False, beam_size=5)
        heard = "".join(s.text for s in segments).strip()
        ratio = round(similarity(script, heard), 3)
        rows.append({"cue": i, "ratio": ratio, "heard": heard[:60], "script": script[:60]})
        log(f"  cue {i}: ratio {ratio:.2f}")
    low = sorted((r for r in rows if r["ratio"] < threshold), key=lambda r: r["ratio"])
    return {
        "ok": not low and not missing,
        "model": model,
        "threshold": threshold,
        "checked": len(rows),
        "lowest": sorted(rows, key=lambda r: r["ratio"])[:5],
        "low": low,
        "missing": missing,
    }
