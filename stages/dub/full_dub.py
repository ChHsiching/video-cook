"""Chinese-dub pipeline: IndexTTS2 synthesis -> identity-timeline assembly.

The video is NEVER re-timed: every frame keeps its original timestamp and the
dubbed release has exactly the raw video's duration. Each cue's synthesized
audio is placed at its original start; audio that runs past its window (cue
start -> next cue's start) is compressed with atempo, but audio shorter than
its window is NEVER stretched — it keeps its natural pace and the window gets
a breathing pause (a 44%-stretch round shipped and was rejected on the spot
as "robotic"; see SKILL.md Step 5). Long cues (>= CHUNK_ON chars) are
synthesized as sentence chunks and concatenated — single takes of very long
text collapse in pace and prosody (the long-line collapse; SKILL.md Step 4).
Subtitles are generated on the original clock, so there is no "dub clock".

Staged design — each stage writes its outputs to disk, so re-runs resume from
cache. Designed to be called by the `cook dub` CLI (thin wrapper that runs this
script as a subprocess), or directly.

Cache safety — the fit sidecar: assembly NEVER writes the synth cache
(_segments/). The fit pass's atempo products go to _full/_segments_fitted/,
a sidecar directory wiped and rebuilt at the start of EVERY assemble;
placement (2b) and the subtitle windows (2c) read takes through the
fitted-first resolver take_path(p, idx), so what was placed and what the
subtitles span can never disagree. Structural fix for the nate-herk
incident: an experimental 463-cue assemble errored out mid-run, but only
after its fit pass had atempo-crushed 144 synthesized takes against
misaligned windows and replaced them in place; the next assemble silently
consumed the corrupted cache and shipped it. A cache that cost hours of
synthesis must be physically un-writable by assembly: an aborted, failed,
or misaligned assemble can now damage nothing but its own sidecar.

Usage (CLI):
  python full_dub.py synth        <output-root> <name>   # stage 1: TTS synthesis (supervisor: all cues, ascending)
  python full_dub.py synth-worker <output-root> <name> --lo N --hi M [--stagger S]
                                                          # stage 1 band: cues N..M descending, staggered S seconds
                                                          # (spawned by `cook dub synth --workers N --stagger S`)
  python full_dub.py assemble     <output-root> <name> [--keep-subs] [--no-retime]  # stage 2: fit + place + subtitles + retime + burn
  python full_dub.py full     <output-root> <name>   # both, in sequence

Usage (from cook via importlib):
  from full_dub import stage_synth, stage_assemble
  stage_synth(output_root, name)

The retired re-timing path (string-of-pearls timeline + per-segment video
retiming with minterpolate) lives in deprecated/ at the repo root (code snapshot, adjuster, rate report, tests).
It was retired after its output was rejected at ear-check ("plays like
dropped frames": slow segments interpolated at 60fps still visibly hitch);
do not revive it for talking-head content.

Environment:
  INDEXTTS_DIR         — path to the index-tts checkout (default: ~/Git/index-tts)
  DUB_DURATION_FACTOR  — IndexTTS2 duration_factor (default 1.0; ~0.85 is a
                         brisker house pace — see SKILL.md Step 3a)
"""
import os, sys, time, re, json, subprocess, contextlib, wave, shutil, tempfile
from pathlib import Path

# ===== single-thread MUST be set before any numerical import (坑 5) =====
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

# IndexTTS2 checkout location — env-overridable for non-default installs
INDEXTTS_DIR = os.environ.get("INDEXTTS_DIR", str(Path.home() / "Git" / "index-tts"))


# ---------- path derivation ----------

def paths(output_root: str | Path, name: str) -> dict:
    """Derive every path this pipeline needs from (output_root, name).

    Root is resolved to absolute so downstream ffmpeg calls work regardless of
    their cwd — the encode step sets cwd=work for the ass filter's bare
    filename, which would double relative paths."""
    root = Path(output_root).resolve()
    work = root / "dubbed" / "_full"
    return {
        "root": root,
        "raw_mp4": root / "raw" / f"{name}.raw.mp4",
        "en_full_srt": root / "transcript" / f"{name}.en.full.srt",
        "zh_dub_txt": root / "transcript" / "translations_dub.txt",
        "ref_wav": root / "dubbed" / "_reference" / "ref.wav",
        "no_vocals": root / "dubbed" / "no_vocals.wav",
        "work": work,
        "segments": work / "_segments",
        "segments_fitted": work / "_segments_fitted",
        "dub_wav": work / "dub.wav",
        "dubbing_srt": work / "dubbing.srt",
        "dubbing_en_srt": work / "dubbing.en.srt",
        "dubbing_merged_srt": work / "dubbing.merged.srt",
        "burn_ass": work / "burn.ass",
        "final_mp4": root / "cooked" / f"{name}.dubbed.mp4",
        "cloud_srt": root / "cloud-srt" / "zh.dub.srt",
        "cloud_srt_en": root / "cloud-srt" / "en.dub.srt",
    }


def _probe_wh(video: Path) -> tuple[int, int]:
    """Probe the video stream's (width, height)."""
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height",
         "-of", "csv=p=0:s=x", str(video)],
        capture_output=True, text=True,
    )
    w, h = r.stdout.strip().split("x")
    return int(w), int(h)


def _mean_volume(wav: Path) -> float:
    """Mean volume in dB of a wav (for the has-BGM check)."""
    r = subprocess.run(
        ["ffmpeg", "-i", str(wav), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True, text=True,
    )
    m = re.search(r"mean_volume:\s*(-?[\d.]+) dB", r.stderr)
    return float(m.group(1)) if m else -99.0


# ---------- small utilities ----------

def get_dur(p):
    with contextlib.closing(wave.open(str(p), "rb")) as w:
        return w.getnframes() / float(w.getframerate())


def probe_dur(p):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(p)],
        capture_output=True, text=True,
    )
    return float(r.stdout.strip())


def fmt_ts(s):
    ms = int(round(s * 1000))
    h, ms = divmod(ms, 3600000); m, ms = divmod(ms, 60000); sec, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{sec:02d},{ms:03d}"


def _ts(s):
    s = s.replace(",", ".")
    h, m, sec = s.split(":")
    return int(h) * 3600 + int(m) * 60 + float(sec)


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------- cue loading ----------

_CUE_RE = re.compile(
    r"(\d+)\s*\n(\d{2}:\d{2}:\d{2}[,.]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[,.]\d{3})\s*\n"
    r"(.*?)(?=\n\n|\n\d+\s*\n|\Z)", re.DOTALL,
)


def load_cues(en_full_srt: Path, zh_dub_txt: Path):
    """Parse en.full.srt + translations_dub.txt into a list of (idx, start, end, en, zh)."""
    cues = []
    with open(en_full_srt, encoding="utf-8") as f:
        for m in _CUE_RE.finditer(f.read()):
            cues.append((int(m[1]), _ts(m[2]), _ts(m[3]), re.sub(r"\s+", " ", m[4].strip())))
    with open(zh_dub_txt, encoding="utf-8") as f:
        zh = [l.rstrip("\n") for l in f if l.strip()]
    assert len(cues) == len(zh), f"line count mismatch: en={len(cues)} zh={len(zh)}"
    return [(idx, s, e, en, z) for (idx, s, e, en), z in zip(cues, zh)]


# ---------- assemble math (pure, unit-tested) ----------

def cue_window(cues, i, total_dur):
    """Cue i's absorption window: its start to the next cue's start
    (the last cue runs to the end of the video)."""
    start = cues[i][1]
    nxt = cues[i + 1][1] if i + 1 < len(cues) else total_dur
    return nxt - start


# Edge-trim / fit-cut calibration (2026-11 Titus run): IndexTTS2 pads takes
# with 0.1-0.5s of true silence at both edges. Untrimmed, every downstream
# duration is inflated; one full-run trim recovered 173s across 1135 takes
# and dropped the over-window count 559 -> 154 before any atempo ran.
EDGE_TRIM_THRESHOLD_DB = -45   # frames below this count as silence
EDGE_TRIM_KEEP_S = 0.08        # margin kept at each edge (natural attack/decay)
EDGE_TRIM_FLOOR_S = 0.3        # never trim below this; an all-silent take is left unchanged

# Hard-cut (fit pass): atempo is capped, and a factor above the cap leaves a
# residual that would push the NEXT cue late: the assembly clock writes
# each cue at max(start, clock), so an overrun delays the next cue's start
# (46 cues up to 0.51s late shipped in the 2026-11 run before this gate
# existed). The residual is cut to the window end with a short fade, the
# broadcast-ducking shape; the cue is over budget and buried under the
# next speaker anyway.
FIT_TOL_S = 0.01               # a fitted take over its window by more than this is cut
CUT_SLACK_S = 0.03             # cut target = window - slack; leaves a small silence margin
CUT_FADE_S = 0.03              # fade-out length on the cut
CUT_FLOOR_S = 0.10             # windows below slack+floor skip the cut; the placement gate flags them
PLACE_TOL_S = 0.02             # placement invariant: audio may start late by at most this


# Long-cue chunking: single takes above this many chars collapse in pace
# (rushed, flat) — synthesized as sentence chunks and concatenated instead.
# Paired with the short-line trap in SKILL.md Step 3a (lines <= 8 syllables
# render at narration pace): the healthy band runs roughly 10-60 chars;
# merge short lines up, chunk long lines down.
CHUNK_ON = 60      # chars above this -> chunked synthesis
CHUNK_MAX = 70     # merge sentence pieces up to this many chars per chunk


def split_chunks(text: str, chunk_max: int = CHUNK_MAX) -> list[str]:
    """Split a long cue at sentence-final punctuation into <= chunk_max-char
    pieces; pieces without punctuation are hard-split at commas. Pure — unit
    tested in tests/test_validation.py."""
    parts = [q for q in re.split(r"(?<=[。？！；])", text) if q.strip()]
    out, cur = [], ""
    for q in parts:
        if len(cur) + len(q) <= chunk_max:
            cur += q
        else:
            if cur:
                out.append(cur)
            cur = q
    if cur:
        out.append(cur)
    final = []
    for q in out:
        while len(q) > chunk_max + 20:  # punctuation-less run: comma hard-split
            cut = q.rfind("，", 0, chunk_max + 20)
            cut = cut if cut > 20 else chunk_max
            final.append(q[:cut + 1])
            q = q[cut + 1:]
        if q:
            final.append(q)
    return final


def _concat_wavs(files, dst):
    """Concatenate wavs (same format) into dst via ffmpeg's concat filter."""
    cmd = ["ffmpeg", "-y", "-v", "error"]
    for f in files:
        cmd += ["-i", str(f)]
    cmd += ["-filter_complex", f"concat=n={len(files)}:v=0:a=1",
            "-c:a", "pcm_s16le", str(dst)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"concat failed: {r.stderr[-200:]}")


def _edge_trim(wav: Path) -> None:
    """Trim leading/trailing true silence from a take, in place. Runs right
    after the atomic publish inside the synth loop, so the cache stays
    single-writer; mid-stream silence is untouched (areverse trick trims the
    tail with the same filter that trims the head). On ffmpeg failure or an
    absurd result the original is kept. A padded take is a soft defect the
    fit pass absorbs; a missing one is not."""
    af = (f"silenceremove=start_periods=1:"
          f"start_threshold={EDGE_TRIM_THRESHOLD_DB}dB:start_silence={EDGE_TRIM_KEEP_S},"
          f"areverse,"
          f"silenceremove=start_periods=1:"
          f"start_threshold={EDGE_TRIM_THRESHOLD_DB}dB:start_silence={EDGE_TRIM_KEEP_S},"
          f"areverse")
    fd, tmp_name = tempfile.mkstemp(
        dir=str(wav.parent), prefix=f".trim-{wav.stem}-", suffix=wav.suffix)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        try:
            r = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-i", str(wav), "-af", af, str(tmp)],
                capture_output=True, text=True)
        except FileNotFoundError:
            # no ffmpeg on PATH: the take keeps its pad silence (the fit pass
            # absorbs it); assemble fails later with its own clear no-ffmpeg
            # message — synth must not die here (CI smoke runs have no
            # ffmpeg; the 2026-11 tag push died on exactly this path)
            log("  edge-trim skipped: ffmpeg not on PATH")
            return
        if r.returncode != 0 or not is_take(tmp):
            return
        trimmed = get_dur(tmp)
        # idempotence guard: replace only when the trim actually removed
        # edge silence. Nothing removed -> keep the original bytes (no
        # re-encode, no codec-boundary frame drift). If the result is
        # absurdly short the take was all silence, a synth glitch; keep the
        # original (fit pass absorbs).
        if (EDGE_TRIM_FLOOR_S <= trimmed
                and trimmed < get_dur(wav) - 0.01):
            os.replace(tmp, wav)
    finally:
        tmp.unlink(missing_ok=True)  # no-op after a successful replace


def _publish(dst: Path, produce) -> None:
    """Write dst through a unique temp sibling + os.replace — the
    multi-worker TOCTOU fix (code review): the ascending supervisor and a
    descending band worker can both pass the skip-if-exists check for the
    same cue and synthesize it concurrently (check-then-write race), and
    tts.infer writing the FINAL path directly meant two writers
    interleaved their bytes on one file — a corrupt wav, or a >1KB
    partial write cached as done by the other process's skip check.
    produce(tmp) writes a complete file to a mkstemp-unique temp name in
    dst's own directory (same filesystem, so the rename is atomic);
    os.replace then moves it onto dst. Every reader of dst sees one
    writer's complete output, never a partial interleave, and two
    concurrent producers of the same dst never share a temp name.

    The replace retries briefly on PermissionError: on Windows the move
    fails while ANY handle holds dst open (antivirus scans, a concurrent
    skip-check stat, an indexer) — a transient condition, not a rival
    writer, so waiting it out preserves liveness."""
    # tmp must KEEP dst's real suffix: tts.infer bottoms out in
    # torchaudio.save, which infers the audio format from the file
    # extension — a ".part"/".tmpXXXX" suffix dies with
    # "Unsupported format" (caught by the sample90 clip integration
    # run, invisible to the fake-TTS unit doubles). And the tmp prefix
    # must NOT start with dst's cue prefix (e.g. "c0009_"), or a
    # concurrent writer's startswith-glob over the chunk cache counts
    # the temp file as a finished chunk.
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dst.parent), prefix=f".tmp-{dst.stem}-", suffix=dst.suffix)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        produce(tmp)
        for attempt in range(6):
            try:
                os.replace(tmp, dst)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.01)
    finally:
        tmp.unlink(missing_ok=True)  # no-op after a successful replace


def fit_factor(audio_dur, window):
    """atempo factor that lands the audio exactly in the window.
    1.0 means it already fits. ffmpeg atempo accepts 0.5-100 in one filter;
    values outside [0.5, 2.0] mean the text is nowhere near its char budget."""
    if window <= 0:
        return 1.0
    return audio_dur / window


def clamp_factor(factor, lo=0.5, hi=2.0):
    return max(lo, min(hi, factor))


FIT_SLACK = 1.001              # a factor up to this is left at its natural pace


def needs_fit(audio_dur, window) -> bool:
    """Whether the fit pass would atempo this take."""
    return fit_factor(audio_dur, window) > FIT_SLACK


def synth_bands(n_cues: int, n_bands: int) -> list[tuple[int, int]]:
    """Split cue positions 1..n_cues into n_bands inclusive (lo, hi) bands,
    as evenly as possible — earlier bands absorb the remainder, so band k is
    computable on its own (the worker argv is built from it without seeing the
    other bands). Trailing empty bands are dropped: more workers than cues
    spawns fewer workers, never a zero-cue one. Pure — unit tested in
    test_cook.py (ticket 10: synth multi-worker band split)."""
    if n_bands < 1:
        raise ValueError(f"n_bands must be >= 1, got {n_bands}")
    base, rem = divmod(max(n_cues, 0), n_bands)
    bands = []
    lo = 1
    for k in range(n_bands):
        size = base + (1 if k < rem else 0)
        if size == 0:
            break
        bands.append((lo, lo + size - 1))
        lo += size
    return bands


# ===== Stage 1: TTS synthesis =====

def _load_synth_speakers(p: dict, cues: list):
    """Two-voice support: optional per-cue speaker map. dubbed/_reference/
    speakers.txt holds one speaker name per cue; each named speaker needs
    dubbed/_reference/ref_<speaker>.wav. Without the map, every cue uses the
    single ref.wav. NOTE: the sent_NNNN.wav cache is keyed by cue index only —
    after changing speakers.txt or a ref wav, delete the affected segments or
    the stale voice is reused.

    Returns (speakers, refs): the per-cue label list (or None) and the
    label -> ref wav map. Exits non-zero when speakers.txt names a speaker
    whose ref wav is missing, so cook reports ok:false."""
    speakers = None
    refs = {}
    spk_file = p["ref_wav"].parent / "speakers.txt"
    if spk_file.exists():
        labels = [l.strip() for l in spk_file.read_text(encoding="utf-8").splitlines() if l.strip()]
        if len(labels) == len(cues):
            for s in sorted(set(labels)):
                r = p["ref_wav"].parent / f"ref_{s}.wav"
                if not r.exists():
                    log(f"  ERROR: speakers.txt wants ref_{s}.wav but it is missing")
                    sys.exit(1)  # failed: exit non-zero so cook reports ok:false

                refs[s] = r
            speakers = labels
            counts = ", ".join(f"{s}={labels.count(s)}" for s in refs)
            log(f"  two-voice mode: {counts}")
        else:
            log(f"  WARNING: speakers.txt has {len(labels)} lines, expected {len(cues)}; ignoring it")
    return speakers, refs


def stage_synth(output_root, name: str, lo: int | None = None,
                hi: int | None = None, stagger: float = 0.0):
    """Synthesize the Chinese takes. Two modes share one body (ticket 10):

    - supervisor (no lo/hi): every cue, ascending — the pre-multi-worker
      behavior, byte-for-byte in its log contract. With N>1 workers the
      supervisor still scans the full list ascending; skip-if-exists means
      cues the descending workers finished are skipped, so the ascending
      supervisor and each descending worker only ever meet at one band edge.
    - worker (lo/hi given): only cue positions lo..hi (inclusive, 1-based
      position in translations_dub.txt), DESCENDING. stagger > 0 sleeps that
      many seconds before any heavy import (torch DLL + model load are the
      disk-thrash events the flag exists to space out); the worker's final
      marker is '[worker lo-hi] ALL DONE', deliberately NOT containing the
      supervisor's 'Stage 1 DONE' literal, so a poller on the supervisor log
      can never false-trigger off a worker's log."""
    p = paths(output_root, name)
    p["segments"].mkdir(parents=True, exist_ok=True)

    banded = lo is not None or hi is not None
    label = f"[worker {lo}-{hi}]" if banded else None
    if banded and stagger > 0:
        log(f"{label} staggering {stagger}s before model load")
        time.sleep(stagger)

    sys.path.insert(0, INDEXTTS_DIR)
    for mod in list(sys.modules):
        if mod.startswith("indextts"):
            del sys.modules[mod]
    import torch
    torch.set_num_threads(1)
    torch.set_num_interop_threads(1)

    cues = load_cues(p["en_full_srt"], p["zh_dub_txt"])
    if banded:
        band_lo = lo if lo is not None else 1
        band_hi = hi if hi is not None else len(cues)
        work = [(gi, cue) for gi, cue in enumerate(cues)
                if band_lo <= gi + 1 <= band_hi]
        work.reverse()  # descending: meet the ascending supervisor at one edge
        log(f"Stage 1 (synth worker {band_lo}-{band_hi}): {len(work)} cues (descending)")
    else:
        work = list(enumerate(cues))
        log(f"Stage 1 (synth): {len(cues)} cues (single-threaded IndexTTS2)")

    speakers, refs = _load_synth_speakers(p, cues)

    done = sum(1 for gi, cue in work if is_take(synth_take(p, cue[0])))
    if banded:
        log(f"  {label} cached: {done}/{len(work)}")
    else:
        log(f"  cached: {done}/{len(cues)}")

    df = float(os.environ.get("DUB_DURATION_FACTOR", "1.0"))

    if done < len(work):
        log("loading IndexTTS2...")
        t0 = time.time()
        from indextts.infer_v2_5 import IndexTTS2
        tts = IndexTTS2(
            cfg_path=os.path.join(INDEXTTS_DIR, "checkpoints", "config.yaml"),
            model_dir=os.path.join(INDEXTTS_DIR, "checkpoints"),
            use_bf16=False, use_cuda_kernel=False, use_deepspeed=False, device="cpu",
            use_qwen_emo=False,
        )
        log(f"loaded in {time.time()-t0:.1f}s (duration_factor={df})")

    chunk_cache = p["work"] / "_chunkcache"
    chunk_cache.mkdir(parents=True, exist_ok=True)
    t_start = time.time()
    n_done = done
    for n, (gi, (idx, s, e, en, zh)) in enumerate(work):
        out = synth_take(p, idx)
        if is_take(out):
            continue
        ref = refs[speakers[gi]] if speakers else p["ref_wav"]
        if len(zh) > CHUNK_ON:
            # long-line collapse guard: synthesize sentence chunks, concat
            # (chunks and the concat output publish atomically too — the
            # supervisor/worker race applies to them as much as to `out`)
            chunks = split_chunks(zh)
            parts = []
            for ci, c in enumerate(chunks):
                cp = chunk_cache / f"c{idx:04d}_{ci:02d}.wav"
                _publish(cp, lambda t, _c=c: tts.infer(
                    spk_audio_prompt=str(ref), text=_c, output_path=str(t),
                    lang="zh", use_random=False, duration_factor=df))
                parts.append(cp)
            _publish(out, lambda t: _concat_wavs(parts, t))
        else:
            _publish(out, lambda t: tts.infer(
                spk_audio_prompt=str(ref), text=zh, output_path=str(t),
                lang="zh", use_random=False, duration_factor=df))
        _edge_trim(out)  # pad silence removed before any reader (fit/gate/assemble)
        dur = get_dur(out)
        n_done += 1
        elapsed = time.time() - t_start
        rate = (n_done - done) / max(elapsed, 1) if elapsed > 0 else 0
        eta = (len(work) - n_done) / rate if rate > 0 else 0
        if banded:
            log(f"  {label} [{n+1}/{len(work)}] idx{idx} {dur:.2f}s zh='{zh[:30]}' elapsed={elapsed/60:.1f}min ETA={eta/60:.1f}min")
        else:
            log(f"  [{gi+1}/{len(cues)}] idx{idx} {dur:.2f}s zh='{zh[:30]}' elapsed={elapsed/60:.1f}min ETA={eta/60:.1f}min")
    if banded:
        log(f"{label} ALL DONE")
    else:
        log(f"Stage 1 DONE: {len(cues)} cues synthesized")


# ===== Stage 2: identity-timeline assembly =====

_DUB_BAR_PLAY = 220    # bar height in the ASS coordinate system (PlayRes units)
_BGM_FLOOR_DB = -50.0  # no_vocals mean quieter than this = no real BGM bed
_LOUDNORM_I = -18.0    # dub track loudness; NOT source-matched — a quiet source
                       # master (screencast mics) must not drag the dub down to a whisper


TRUNCATED_BYTES = 1000     # a take this small holds no spoken line


def is_take(wav: Path) -> bool:
    return wav.is_file() and wav.stat().st_size > TRUNCATED_BYTES


def synth_take(p: dict, idx: int) -> Path:
    """The cached synthesized wav of cue idx, before any fit pass."""
    return p["segments"] / f"sent_{idx:04d}.wav"


def take_path(p: dict, idx: int) -> Path:
    """Fitted-first take resolver: the wav THIS assembly consumes for cue
    idx — the fit sidecar's product when this assemble produced one, else
    the untouched synth cache. Placement (2b) and the subtitle window (2c)
    both resolve through here, so the placed audio and the subtitle clock
    can never disagree about which take was used."""
    fitted = p["segments_fitted"] / f"sent_{idx:04d}.wav"
    if fitted.exists():
        return fitted
    return synth_take(p, idx)


def drop_takes(p: dict, cues) -> list[int]:
    """Delete the cached audio of the given cues so synth makes them again:
    the synthesized take, its fitted copy and its chunk files. The cache is
    keyed by cue number and blind to text, so a line edited after its take
    exists keeps the old audio until this runs. Returns the cues that had audio."""
    dropped = []
    for idx in cues:
        hit = False
        for wav in (synth_take(p, idx), p["segments_fitted"] / f"sent_{idx:04d}.wav"):
            if wav.is_file():
                wav.unlink()
                hit = True
        for chunk in (p["work"] / "_chunkcache").glob(f"c{idx:04d}_*.wav"):
            chunk.unlink()
            hit = True
        if hit:
            dropped.append(idx)
    return dropped


def stage_assemble(output_root, name: str, keep_subs: bool = False,
                   no_retime: bool = False, subs_only: bool = False):
    """subs_only stops after the subtitle files are written (step 2e), before
    the encode: the review of the dub subtitles reads them before anything is
    burned, and `--keep-subs` then encodes them."""
    p = paths(output_root, name)
    cues = load_cues(p["en_full_srt"], p["zh_dub_txt"])
    raw_dur = probe_dur(p["raw_mp4"])
    log(f"Stage 2 (assemble): identity timeline — {len(cues)} cues, video untouched ({raw_dur:.2f}s)")

    if keep_subs:
        for f in (p["dubbing_merged_srt"], p["work"] / "dubbing.en.merged.srt",
                  p["work"] / "dubbing.bilingual.srt"):
            if not f.exists():
                log(f"  ERROR: --keep-subs needs {f} on disk; run a plain assemble first")
                sys.exit(1)

    # 2a. Fit pass — compress-only, INTO THE FIT SIDECAR. Audio longer than
    #     its window is atempo'd down (it would otherwise collide with the
    #     next cue); audio SHORTER keeps its natural pace and 2b pads the
    #     tail with silence (a breathing pause). Time-stretching short audio
    #     to fill the window is forbidden — slowed TTS reads as robotic, and
    #     stretching shipped and was rejected three rounds running before the
    #     rule landed. The atempo products land in _segments_fitted/, which
    #     every assemble wipes and rebuilds first: the synth cache
    #     (_segments/) is READ-ONLY for assembly — an aborted, failed, or
    #     misaligned-window assemble must be physically unable to corrupt
    #     hours of synthesis work (the nate-herk 463-cue incident).
    log("  2a: fit pass (compress over-window audio only)")
    fitted_dir = p["segments_fitted"]
    if fitted_dir.exists():
        shutil.rmtree(fitted_dir)
    fitted_dir.mkdir(parents=True, exist_ok=True)
    n_fit = 0
    budget_misses = []
    durs = []
    for i, (idx, s, e, en, zh) in enumerate(cues):
        wav = synth_take(p, idx)
        if not is_take(wav):
            log(f"  ERROR: missing/truncated {wav.name} — run the synth stage first")
            sys.exit(1)
        d = get_dur(wav)
        window = cue_window(cues, i, raw_dur)
        factor = fit_factor(d, window)
        if not needs_fit(d, window):  # fits, or shorter: natural pace + pad (no stretch)
            durs.append(d)
            continue
        if factor > 1.5:
            budget_misses.append((idx, factor, d, window))
        k = clamp_factor(factor)
        fitted = fitted_dir / wav.name
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(wav),
             "-af", f"atempo={k:.5f}", "-c:a", "pcm_s16le", str(fitted)],
            capture_output=True, text=True)
        if r.returncode != 0 or not fitted.exists():
            log(f"  ERROR: atempo cue {idx}: {r.stderr[-200:]}")
            sys.exit(1)
        d = get_dur(fitted)
        # Above the atempo cap a residual survives and would push the NEXT
        # cue late (clock writes at max(start, clock)). Cut to the window
        # end with a fade; the placement gate below holds the invariant.
        if d > window + FIT_TOL_S:
            pre_cut = d  # what atempo (capped) left in the window
            target = window - CUT_SLACK_S
            if target >= CUT_FLOOR_S:
                cut = Path(str(fitted) + ".cut.wav")
                r = subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", "-i", str(fitted),
                     "-af", (f"afade=t=out:st={max(0.0, target - CUT_FADE_S):.3f}:"
                             f"d={CUT_FADE_S}"),
                     "-t", f"{target:.3f}", "-c:a", "pcm_s16le", str(cut)],
                    capture_output=True, text=True)
                if r.returncode == 0 and is_take(cut):
                    cut.replace(fitted)
                    d = get_dur(fitted)
                    # pre_cut > window both when factor exceeded the atempo cap
                    # and when a sub-cap factor left a codec-rounding residual
                    # (E2E idx3: factor 1.91, atempo output 1.13s in a 1.10s
                    # window); the wording covers both without distinguishing
                    log(f"    CUT idx{idx}: factor {factor:.2f}, atempo left "
                        f"{pre_cut:.2f}s in a {window:.2f}s window; hard cut to "
                        f"{d:.2f}s. Edit the line and re-synthesize for best quality")
        durs.append(d)
        n_fit += 1
    log(f"    fitted {n_fit}/{len(cues)} cues")
    for idx, factor, d, window in budget_misses:
        log(f"    WARNING: idx{idx} factor {factor:.2f} (audio {d:.1f}s vs window {window:.1f}s) — "
            f"char budget miss; edit that sentence and re-synthesize the cue for best quality")

    # 2b. Place audio on the original clock — cue at its original start,
    #     silence to the next start, total exactly raw_dur. Sequential pad
    #     assembly (constant command length; no adelay+amix 32K-argv ceiling).
    log("  2b: place audio on the original clock")
    pad_dir = p["work"] / "_audio_pad"
    if pad_dir.exists():
        shutil.rmtree(pad_dir)
    pad_dir.mkdir(parents=True, exist_ok=True)
    if p["dub_wav"].exists():
        p["dub_wav"].unlink()
    with contextlib.closing(wave.open(str(p["dub_wav"]), "wb")) as out_w:
        out_w.setnchannels(1)
        out_w.setsampwidth(2)
        out_w.setframerate(22050)
        clock = 0.0
        late = []
        for i, (idx, s, e, en, zh) in enumerate(cues):
            if s > clock + 0.001:
                out_w.writeframes(b"\x00" * (int((s - clock) * 22050) * 2))
                clock = s
            elif clock - s > PLACE_TOL_S:
                # unreachable while the fit pass cuts every residual; a
                # regression guard, not a recovery path (46 cues up to
                # 0.51s late shipped silently before this existed
                late.append((idx, clock - s))
            wav = take_path(p, idx)  # fitted-first: sidecar product if any
            d = get_dur(wav)
            next_start = cues[i + 1][1] if i + 1 < len(cues) else raw_dur
            pad = max(0.0, next_start - (clock + d))
            padded = pad_dir / ("cue_%04d.wav" % i)
            r = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-i", str(wav),
                 "-af", "apad=pad_dur=%.3f" % pad,
                 "-ar", "22050", "-ac", "1", "-c:a", "pcm_s16le", str(padded)],
                capture_output=True, text=True)
            if r.returncode != 0:
                log(f"  ERROR: pad cue {idx}: {r.stderr[-300:]}")
                sys.exit(1)
            with contextlib.closing(wave.open(str(padded), "rb")) as w:
                out_w.writeframes(w.readframes(w.getnframes()))
            clock += get_dur(padded)
        if late:
            log(f"  ERROR: placement invariant violated: {len(late)} cue(s) would "
                f"start late (a take overran its window past the next cue's start):")
            for idx, by in late[:20]:
                log(f"    idx{idx} late by {by:.2f}s")
            sys.exit(1)
    if get_dur(p["dub_wav"]) > raw_dur + 0.05:
        tmp = p["work"] / "_dub_full.wav"
        p["dub_wav"].replace(tmp)
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(tmp),
             "-t", "%.3f" % raw_dur, "-ar", "22050", "-ac", "1",
             "-c:a", "pcm_s16le", str(p["dub_wav"])],
            capture_output=True, text=True)
        tmp.unlink(missing_ok=True)
        if r.returncode != 0:
            log(f"  ERROR: clamp dub.wav: {r.stderr[-300:]}")
            sys.exit(1)
    dub_dur = get_dur(p["dub_wav"])
    if abs(dub_dur - raw_dur) > 0.05:
        log(f"  ERROR: dub.wav {dub_dur:.3f}s != raw {raw_dur:.3f}s — assembly is broken, not shipping")
        sys.exit(1)
    log(f"    dub.wav: {dub_dur:.3f}s (matches raw)")

    # 2c. Subtitles on the ORIGINAL clock (there is no dub clock). ZH window
    #     spans the audio (not just the cue): end = max(cue end, start+audio).
    #     --keep-subs skips this regeneration and reuses the on-disk subtitle
    #     files (the recovery path after a post-burn quality-gate hand edit —
    #     regenerating would wipe it; the ASS is still rebuilt from the
    #     on-disk bilingual SRT).
    subs_mod = _import_subtitles_module()
    if keep_subs:
        log("  2c: --keep-subs — reusing on-disk subtitle files")
        merged_srt = p["dubbing_merged_srt"]
        en_merged_srt = p["work"] / "dubbing.en.merged.srt"
        bilingual_srt = p["work"] / "dubbing.bilingual.srt"
    else:
        log("  2c: generate dubbing.srt + dubbing.en.srt on the original clock")
        zh_lines, en_lines = [], []
        for i, (idx, s, e, en, zh) in enumerate(cues):
            ne = max(e, s + get_dur(take_path(p, idx)))  # the PLACED audio
            zh_lines += [str(i + 1), f"{fmt_ts(s)} --> {fmt_ts(ne)}", zh, ""]
            en_lines += [str(i + 1), f"{fmt_ts(s)} --> {fmt_ts(ne)}", en, ""]
        (p["dubbing_srt"]).write_text("\n".join(zh_lines), encoding="utf-8")
        (p["dubbing_en_srt"]).write_text("\n".join(en_lines), encoding="utf-8")

        # Same pipeline the bilingual release runs, on the original clock:
        # shorten splits long cues into single-line cues; EN full sentences
        # get the same treatment so union events fit the bar; biliteral unions
        # them (text repeating across the other language's breakpoints is the
        # union's design, not a defect).
        short_srt = p["work"] / "dubbing.short.srt"
        merged_srt = p["dubbing_merged_srt"]
        _run_subs(subs_mod, ["shorten", str(p["dubbing_srt"]), str(short_srt),
                             "--lang", "zh", "--max-zh", "56"])
        _run_subs(subs_mod, ["merge-short", str(short_srt), str(merged_srt),
                             "--min-dur", "1.2", "--max-len", "56", "--lang", "zh"])
        en_short_srt = p["work"] / "dubbing.en.short.srt"
        en_merged_srt = p["work"] / "dubbing.en.merged.srt"
        _run_subs(subs_mod, ["shorten", str(p["dubbing_en_srt"]), str(en_short_srt),
                             "--lang", "en"])
        _run_subs(subs_mod, ["merge-short", str(en_short_srt), str(en_merged_srt),
                             "--min-dur", "1.2", "--max-len", "160", "--lang", "en"])
        bilingual_srt = p["work"] / "dubbing.bilingual.srt"
        _run_subs(subs_mod, ["biliteral", str(en_merged_srt), str(merged_srt), str(bilingual_srt)])

    # 2c-2. Auto-retime (ticket 09, ADR 0002): the freshly built bilingual
    #     SRT still carries the shorten/merge proportional-split clock — on
    #     the reflux lecture that drifted up to 17.7s behind the actual
    #     dubbed speech. The retime stage (same module family, loaded
    #     in-process; its faster-whisper model loading stays its own) runs
    #     by default BEFORE the ASS build so the burned subtitles carry the
    #     retimed starts. --no-retime steps back to the old behavior; a
    #     missing faster-whisper degrades the same way with an explicit
    #     warning; --keep-subs never retimes (its on-disk subtitle files
    #     may hold hand edits that must survive).
    retime_state, retime_reason = "skipped", None
    if keep_subs:
        retime_reason = "--keep-subs reuses the on-disk subtitles (hand edits must survive)"
        log(f"  2c-2: retime skipped — {retime_reason}")
    elif no_retime:
        retime_reason = "--no-retime: proportional-split subtitle clock kept (old behavior)"
        log("  WARNING: 2c-2 retime skipped by --no-retime — "
            "字幕按比例摊开（旧行为），长句可能漂移")
    else:
        retime_mod = _import_retime_module()
        if not retime_mod.fw_available():
            retime_state = "degraded"
            retime_reason = ("faster-whisper is not installed in this interpreter — "
                             "install it in the --python env: pip install faster-whisper")
            log("  WARNING: 2c-2 retime DEGRADED — faster-whisper missing; "
                "字幕按比例摊开（旧行为），长句可能漂移 "
                f"({retime_reason})")
        else:
            log("  2c-2: retime — subtitle starts onto the dubbed speech's word times")
            rep = retime_mod.stage_retime(p["root"], name)
            retime_state = "applied"
            log(f"    retimed: {rep.get('anchors')} anchors / {rep.get('dwells')} "
                f"dwells / {rep.get('kept_input')} kept-input")
    retime_marker = {"retime": retime_state, "reason": retime_reason}
    if retime_state == "applied":
        retime_marker.update({k: rep.get(k) for k in
                              ("anchors", "dwells", "kept_input", "maps_rejected")})
    (p["work"] / "_assemble_retime.json").write_text(
        json.dumps(retime_marker, ensure_ascii=False, indent=2), encoding="utf-8")

    # 2d. ASS with correct geometry for THIS frame size. The subtitles module's
    #     coordinate system is 1920 x (1080 + bar); libass scales it to the
    #     real frame per-axis. For the bar to start exactly at the video's
    #     bottom edge on a frame that is not 1920x1080 16:9, the y-scale must
    #     be exactly H/1080, so: real pad = bar_play * H/1080, and
    #     PlayResX = W * 1080 / H (uniform scale, no glyph stretch).
    W, H = _probe_wh(p["raw_mp4"])
    play_x = round(W * 1080 / H)
    pad_px = round(_DUB_BAR_PLAY * H / 1080)
    if play_x != 1920:
        log(f"  2d: non-1080p frame {W}x{H} — PlayResX={play_x}, real bar={pad_px}px "
            f"(bar stays {_DUB_BAR_PLAY} in coordinate units)")
    subs_mod.PLAY_RES_X = play_x
    cooked_ass = p["work"] / "dubbing.cooked.ass"
    _run_subs(subs_mod, ["ass", str(bilingual_srt), str(cooked_ass),
                         "--bottom-bar", str(_DUB_BAR_PLAY)])
    shutil.copyfile(cooked_ass, p["burn_ass"])

    log("  2e: copy upload subtitles to cloud-srt/")
    p["cloud_srt"].parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(merged_srt, p["cloud_srt"])
    shutil.copyfile(en_merged_srt, p["cloud_srt_en"])
    if subs_only:
        log("Stage 2 DONE (subtitles only, no encode)")
        return

    # 2f. Encode — raw video stream untouched (identity), pad the bar, burn the
    #     ASS, mix the dub (+ no_vocals bed only when the source really has
    #     BGM), loudnorm to house level. Run from the work dir so the ass
    #     filter gets a bare filename (Windows rejects C: paths in ass=).
    log(f"  2f: encode (pad +{pad_px}px bar, identity video)")
    bgm_bed = (p["no_vocals"].exists()
               and _mean_volume(p["no_vocals"]) > _BGM_FLOOR_DB)
    if bgm_bed:
        log("    BGM detected in no_vocals — mixing bed at -18dB")
        a_filter = ("[2:a]volume=-18dB[nv];[1:a][nv]amix=inputs=2:duration=first:normalize=0"
                    f",loudnorm=I={_LOUDNORM_I}:TP=-1.5:LRA=11[a]")
        cmd = ["ffmpeg", "-y", "-i", str(p["raw_mp4"]), "-i", str(p["dub_wav"]),
               "-i", str(p["no_vocals"]),
               "-vf", f"pad=iw:ih+{pad_px}:0:0:color=black,ass=burn.ass",
               "-filter_complex", a_filter, "-map", "0:v", "-map", "[a]"]
    else:
        a_filter = f"loudnorm=I={_LOUDNORM_I}:TP=-1.5:LRA=11"
        cmd = ["ffmpeg", "-y", "-i", str(p["raw_mp4"]), "-i", str(p["dub_wav"]),
               "-vf", f"pad=iw:ih+{pad_px}:0:0:color=black,ass=burn.ass",
               "-af", a_filter, "-map", "0:v", "-map", "1:a"]
    cmd += ["-c:v", "libx264", "-preset", "faster", "-crf", "20",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
            "-shortest", str(p["final_mp4"])]
    p["final_mp4"].parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(cmd, cwd=str(p["work"]), capture_output=True, text=True)
    if r.returncode != 0:
        log(f"  ERROR: final encode: {r.stderr[-500:]}")
        log("Stage 2 FAILED")
        sys.exit(1)  # failed: exit non-zero so cook reports ok:false

    final_dur = probe_dur(p["final_mp4"])
    if abs(final_dur - raw_dur) > 0.5:
        log(f"  ERROR: final {final_dur:.2f}s != raw {raw_dur:.2f}s — identity violated")
        sys.exit(1)
    log(f"    DONE: {p['final_mp4']} ({final_dur:.2f}s, matches raw)")
    log("Stage 2 DONE")


# ---------- video-subtitle module loader (mirrors cook's pattern) ----------

def _import_subtitles_module():
    """Load the subtitles module for the subtitle side of assembly: the
    package-internal copy (stages/subtitle/subtitles.py — vendored
    alongside this file, version-locked to the cook release). Installed
    video-subtitle skill copies are NEVER consulted (ADR 0001: an installed
    copy can be older than the cook release driving it); a miss is an
    installation bug and dies with the reinstall remedy."""
    import importlib.util
    cand = Path(__file__).resolve().parent.parent / "subtitle" / "subtitles.py"
    if not cand.exists():
        log(f"ERROR: {cand} is missing from the cook distribution — "
            "reinstall video-cook (pip install -U video-cook)")
        sys.exit(1)  # failed: exit non-zero so cook reports ok:false
    spec = importlib.util.spec_from_file_location("subtitles", cand)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_subs(mod, argv):
    old = sys.argv
    sys.argv = ["subtitles.py"] + argv
    try:
        mod.main()
    finally:
        sys.argv = old


def _import_retime_module():
    """Load the retime stage (stages/dub/retime.py — the module sitting next
    to this file) for the in-process assemble integration (ticket 09): no
    subprocess hop, and the faster-whisper model loading stays retime's own
    (behind its fw_transcriber seam). Same file-location pattern as
    _import_subtitles_module."""
    import importlib.util
    cand = Path(__file__).resolve().parent / "retime.py"
    spec = importlib.util.spec_from_file_location("cook_stages_dub_retime", cand)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------- CLI entry ----------

_STAGES = {
    "synth": stage_synth,
    "assemble": stage_assemble,
}


def _cli_main(argv: list[str]) -> None:
    """Argv dispatch, extracted from the __main__ block so it is testable
    in-process. Stages: synth / synth-worker / assemble / full."""
    if len(argv) < 3:
        # Help text must print on any console codepage. Windows consoles
        # default to cp1252 and die on non-ASCII (this pipeline prints
        # Chinese video names in error messages too). Keep decorative
        # symbols out of __doc__; this guard is for real domain text.
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError):
                pass
        print(__doc__)
        sys.exit(1)
    cmd = argv[0]
    output_root = argv[1]
    name = argv[2] if len(argv) > 2 else None
    rest = argv[3:]

    def _take_flag_value(flag: str):
        if flag in rest:
            i = rest.index(flag)
            if i + 1 >= len(rest):
                print(f"{flag} needs a value")
                sys.exit(1)
            return rest[i + 1]
        return None

    keep_subs = "--keep-subs" in rest
    no_retime = "--no-retime" in rest
    subs_only = "--subs-only" in rest
    if (keep_subs or no_retime or subs_only) and cmd != "assemble":
        print("--keep-subs/--no-retime/--subs-only apply to the assemble stage only")
        sys.exit(1)

    if cmd == "synth-worker":
        # spawned by `cook dub synth --workers N --stagger S` (ticket 10):
        # one descending band of cue positions, self-staggered before any
        # heavy import. Band flags are legal ONLY here.
        try:
            lo = int(_take_flag_value("--lo"))
            hi = int(_take_flag_value("--hi"))
        except (TypeError, ValueError):
            print("synth-worker needs integer --lo and --hi")
            sys.exit(1)
        stag_raw = _take_flag_value("--stagger")
        try:
            stagger = float(stag_raw) if stag_raw is not None else 0.0
        except ValueError:
            print("synth-worker --stagger must be a number of seconds")
            sys.exit(1)
        stage_synth(output_root, name, lo=lo, hi=hi, stagger=stagger)
    elif cmd == "full":
        stage_synth(output_root, name)
        stage_assemble(output_root, name)
        log("all stages complete")
    elif cmd in _STAGES:
        if cmd == "assemble":
            stage_assemble(output_root, name, keep_subs=keep_subs,
                           no_retime=no_retime, subs_only=subs_only)
        elif rest:
            # `synth` accepts no flags (pre-existing contract, kept frozen:
            # the supervisor argv cook builds must never grow band flags)
            print(f"unknown flags for {cmd}: {rest}\n{__doc__}")
            sys.exit(1)
        else:
            _STAGES[cmd](output_root, name)
    else:
        print(f"unknown stage: {cmd}\n{__doc__}")
        sys.exit(1)


if __name__ == "__main__":
    _cli_main(sys.argv[1:])
