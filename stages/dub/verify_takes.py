"""ASR round-trip of synthesized takes, the low block of `cook dub verify-takes`.

A synthesized take can be wrong in ways its file size never shows: half the
line spoken twice, a first syllable dropped. Transcribe each cached take back
and compare it with the line it was synthesized from; a low similarity names
the cue to re-synthesize. Similarity is difflib's ratio over the characters
that carry speech (CJK and ASCII letters and digits, lowercased), so
punctuation and spacing never count against a take.

FUNCTIONS ONLY, the CLI lives in cook. faster-whisper is the one third-party
dependency and loads inside fw_transcriber.
"""
from __future__ import annotations

import difflib
import importlib.util
import re
from pathlib import Path

# Below this a take has lost or gained real words. Clean takes land 0.92-1.00;
# a take that repeated its first half scored about 0.8.
DEFAULT_THRESHOLD = 0.85
# The large model reads cloned Chinese voices reliably; the small one used
# for coverage audits mis-hears too much to judge a take by.
DEFAULT_MODEL = "large-v3"


def _stage(stage: str, script: str):
    """A module shipped under stages/, loaded by file path as cook loads stages."""
    path = Path(__file__).resolve().parent.parent / stage / script
    spec = importlib.util.spec_from_file_location(f"cook_stages_{stage}_{script[:-3]}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def normalize(text: str) -> str:
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", text).lower()


def similarity(script: str, heard: str) -> float:
    return difflib.SequenceMatcher(None, normalize(script), normalize(heard), autojunk=False).ratio()


def fw_transcriber(model: str = DEFAULT_MODEL, device: str = "cpu", compute_type: str = "int8"):
    """Return transcribe(wav) -> [(start, end, word), ...] from one loaded
    faster-whisper model."""
    try:
        from faster_whisper import WhisperModel
    except ImportError as e:
        raise ImportError("faster_whisper is not installed in this environment; the whisperx "
                          "install of the shared environment brings it (video-subtitle Step 0)") from e
    asr = WhisperModel(model, device=device, compute_type=compute_type)

    def transcribe(wav: Path) -> list[tuple[float, float, str]]:
        segments, _ = asr.transcribe(str(wav), language="zh", vad_filter=False, beam_size=5,
                                     word_timestamps=True)
        return [(w.start, w.end, w.word) for seg in segments for w in seg.words or []]

    return transcribe


def check(root: Path, name: str, threshold: float = DEFAULT_THRESHOLD, model: str = DEFAULT_MODEL,
          device: str = "cpu", compute_type: str = "int8", cues: list[int] | None = None,
          log=print, transcriber=None) -> dict:
    """Transcribe every cached take (or the given cue numbers) and compare it
    with its script line. `low` lists the takes under `threshold`, lowest
    first; `issues` names each of them and each cue without a usable take."""
    assembler = _stage("dub", "full_dub.py")
    p = assembler.paths(root, name)
    transcribe = transcriber if transcriber is not None else fw_transcriber(model, device, compute_type)
    rows, issues = [], []
    for idx, _start, _end, _en, zh in assembler.load_cues(p["en_full_srt"], p["zh_dub_txt"]):
        if cues and idx not in cues:
            continue
        wav = assembler.synth_take(p, idx)
        if not assembler.is_take(wav):
            issues.append(f"cue {idx}: no usable take ({wav.relative_to(p['root'])})")
            continue
        heard = "".join(word for _, _, word in transcribe(wav)).strip()
        ratio = round(similarity(zh, heard), 3)
        rows.append({"cue": idx, "ratio": ratio, "heard": heard[:60], "script": zh[:60]})
        log(f"  cue {idx}: ratio {ratio:.2f}")
    low = sorted((r for r in rows if r["ratio"] < threshold), key=lambda r: r["ratio"])
    issues += [f"cue {r['cue']}: transcription differs from the script line "
               f"(similarity {r['ratio']}, under {threshold}): heard {r['heard']!r}" for r in low]
    return {"ok": not issues, "issues": issues, "model": model, "threshold": threshold,
            "checked": len(rows), "low": low}
