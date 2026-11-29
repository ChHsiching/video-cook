"""Audio placement check — `cook dub verify --placement`.

Assemble writes each take at its cue's start on the original clock, and the
placement invariant is enforced inside the assembler. The proof an agent can
show is measured: cut each sampled cue's audio from the dubbed video starting
exactly at the cue's start, transcribe it with word timestamps, and compare
the first word's time with the cut. The cut starts at the instant itself; a
pre-roll lets the recognizer anchor the first word to the head of the clip,
and every cue then measures a fixed amount early (one run read -0.30 s on all
51 samples from a 0.3 s pre-roll).

FUNCTIONS ONLY — the CLI lives in cook. Needs ffmpeg and faster-whisper (the
whisperx install of the shared environment carries it).
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_EVERY = 9
LATE_S = 0.35
LOW_SIMILARITY = 0.75
DEFAULT_MODEL = "large-v3"


def _sibling(name: str):
    """A stage module shipped beside this one (cook loads stages by file path)."""
    key = f"cook_stages_dub_{name}_for_placement"
    if key not in sys.modules:
        spec = importlib.util.spec_from_file_location(key, Path(__file__).with_name(f"{name}.py"))
        sys.modules[key] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sys.modules[key])
    return sys.modules[key]


def extract_audio(video: Path, dst: Path) -> None:
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000", str(dst)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"could not extract audio from {video}: {r.stderr.strip()[-200:]}")


def check(root: Path, name: str, video_seconds: float, every: int = DEFAULT_EVERY, cues: list[int] | None = None,
          late_s: float = LATE_S, model: str = DEFAULT_MODEL, device: str = "cpu", compute_type: str = "int8",
          log=print) -> dict:
    """Sample cues and measure where their first word starts. `late` lists cues
    whose first word starts more than `late_s` after the cue, `silent` cues
    with no word heard; `ok` is False when either is non-empty. `low` lists
    cues whose heard text differs a lot from the script line, for the eye."""
    import importlib.util

    if importlib.util.find_spec("faster_whisper") is None:
        raise RuntimeError("faster_whisper is not installed in this environment")
    import soundfile as sf
    from faster_whisper import WhisperModel

    fit, takes = _sibling("check_fit"), _sibling("verify_takes")
    video = root / "cooked" / f"{name}.dubbed.mp4"
    if not video.is_file():
        raise FileNotFoundError(f"dubbed video not found: {video}")
    starts = fit.read_starts(root / "transcript" / f"{name}.en.full.srt")
    slots = fit.windows(starts, video_seconds)
    script = [l.strip() for l in (root / "transcript" / "translations_dub.txt").read_text(encoding="utf-8").splitlines()
              if l.strip()]
    sample = sorted(set(range(1, len(starts) + 1, every)) | set(cues or []))

    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "a.wav"
        extract_audio(video, wav)
        audio, rate = sf.read(str(wav), dtype="float32")
        asr = WhisperModel(model, device=device, compute_type=compute_type)
        late, silent, low, rows = [], [], [], []
        for i in sample:
            s = starts[i - 1]
            e = min(s + slots[i - 1] + 0.4, len(audio) / rate)
            if e - s < 0.5:
                continue
            cut = Path(tmp) / f"c{i}.wav"
            sf.write(str(cut), audio[int(s * rate):int(e * rate)], rate)
            segments, _ = asr.transcribe(str(cut), language="zh", vad_filter=False, beam_size=5,
                                         word_timestamps=True)
            words = [w for seg in segments for w in seg.words]
            if not words:
                silent.append(i)
                rows.append({"cue": i, "offset": None})
                log(f"  cue {i}: no word heard")
                continue
            offset = round(words[0].start, 3)
            heard = "".join(w.word for w in words).strip()
            ratio = round(takes.similarity(script[i - 1] if i <= len(script) else "", heard), 3)
            rows.append({"cue": i, "offset": offset, "similarity": ratio, "heard": heard[:30]})
            if offset > late_s:
                late.append({"cue": i, "offset": offset})
            if ratio < LOW_SIMILARITY:
                low.append({"cue": i, "similarity": ratio, "heard": heard[:30]})
            log(f"  cue {i}: first word +{offset:.2f}s, similarity {ratio:.2f}")
    return {"ok": not late and not silent, "model": model, "late_after_s": late_s, "checked": len(rows),
            "late": late, "silent": silent, "low_similarity": low}
