"""Burned-video check, the burn block of `cook verify-shipment --content`.

A burn pads a black bar under the picture and draws the subtitles inside it.
Four things can go wrong and none shows in the files' existence or size: a
subtitle input changed after the video was burned (the burn is stale), the
duration drifts from the raw (the wrong pipeline ran), the geometry is off or
subtitle ink lands in the picture area, or one cue renders wrong (a layer
that did not draw, a folded line, ink clipped at the bar's edge). This module
compares the burned video with the raw at instants spread over the video and
reads one strip of the bar per cue. Re-encode noise keeps the mean difference
small and the count of strongly differing pixels tiny, while a misplaced bar
or a subtitle block shows up as a wide spread of large differences.

In bottom-bar mode the picture area is the top `bar` rows fewer than the
cooked height and the bar is the strip below it. In overlay mode the subtitles
sit in the picture by design: the picture is not compared and the strip is
the lower fifth of the frame.

FUNCTIONS ONLY, the CLI lives in cook. Needs numpy (pip install
video-cook[review]) and ffmpeg on PATH.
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


subtitles = _stage("subtitle", "subtitles.py")
verify_subs = _stage("subtitle", "verify_subs.py")

# Re-encode noise vs a real difference, measured on a 1080p bottom-bar burn:
# same picture area gives a mean difference under 2 and fewer than one pixel
# in a thousand differing by more than 24; a misplaced block spreads large
# differences across the frame.
MEAN_MAX = 2.0
STRONG_DIFF = 24
STRONG_SHARE = 1000
DURATION_TOL_S = 0.5
DEFAULT_SAMPLES = 14
STALE_TOL_S = 1.0

STRIP_WIDTH = 1120              # every bar strip is scaled to this width
INK = 100                       # a pixel brighter than this counts as ink
DRAWN_PIXELS = 2                # ink pixels a row or column needs to count as drawn
MERGE_GAP = 3                   # blank rows at most this many apart belong to one text line
TWO_LINE_BANDS = (2, 3)         # ink bands a two-line cue may draw: its two lines, or three when English wraps
# Margins in the 128-px-high strip of a 1920-wide frame with a 220-px bar; other
# bar heights scale with the strip.
REF_STRIP_H = 128
TOP_MIN, BOTTOM_MIN, X_MIN, X_MAX = 8, 12, 35, 1084
ZH_SLOT = (0.08, 0.38)          # share of the strip's height where the Chinese line sits
OVERLAY_SHARE = 0.2             # overlay mode: the subtitles sit in the lower fifth of the frame


def burned_video(root: Path, name: str, dub: bool = False) -> Path:
    """The video a release ships: the dubbed one, or the bar burn when both a
    bar and an overlay burn exist."""
    if dub:
        return root / "cooked" / f"{name}.dubbed.mp4"
    bar = root / "cooked" / f"{name}.cooked.bar.mp4"
    return bar if bar.is_file() else root / "cooked" / f"{name}.cooked.mp4"


def burn_inputs(root: Path, name: str, dub: bool = False) -> list[Path]:
    """The subtitle files the burned video was made from."""
    t = root / "transcript"
    if dub:
        full = root / "dubbed" / "_full"
        return [full / "dubbing.bilingual.srt", full / "burn.ass", t / "translations_dub.txt",
                t / f"{name}.en.full.srt"]
    s = root / "subtitle"
    return [s / f"{name}.bilingual.srt", *(verify_subs.ass_paths(root, name) or [s / f"{name}.bilingual.bar.ass"]),
            t / f"{name}.zh.srt", t / f"{name}.en.srt"]


def _probe(path: Path) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height,nb_frames,r_frame_rate:format=duration",
                        "-of", "default=nw=1", str(path)], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {path}: {r.stderr.strip()[-200:]}")
    return dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)


def _numpy():
    try:
        import numpy
    except ImportError as e:
        raise ImportError("numpy is not installed; pip install video-cook[review]") from e
    return numpy


def frame_gray(path: Path, t: float, w: int, h: int):
    """One grayscale frame at t as a (h, w) uint8 array."""
    np = _numpy()
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", str(path), "-frames:v", "1",
                        "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True)
    if len(r.stdout) != w * h:
        raise RuntimeError(f"could not decode a {w}x{h} frame at {t}s from {path}: {r.stderr.decode('utf-8', 'replace')[-200:]}")
    return np.frombuffer(r.stdout, np.uint8).reshape(h, w)


def bar_strip(video: Path, t: float, width: int, bar_h: int, top: int):
    """The subtitle bar of the frame at t, scaled to STRIP_WIDTH wide, as a
    (height, STRIP_WIDTH) uint8 array."""
    np = _numpy()
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1",
                        "-vf", f"crop={width}:{bar_h}:0:{top},scale={STRIP_WIDTH}:-2,format=gray",
                        "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True)
    if r.returncode != 0 or not r.stdout or len(r.stdout) % STRIP_WIDTH:
        raise RuntimeError(f"could not cut the bar at {t}s from {video}: {r.stderr.decode('utf-8', 'replace')[-200:]}")
    return np.frombuffer(r.stdout, np.uint8).reshape(-1, STRIP_WIDTH)


def _sample_times(duration: float, n: int) -> list[float]:
    """n instants spread over the video (the midpoints of n equal spans)."""
    return [round((k + 0.5) * duration / n, 3) for k in range(n)]


def _picture_diff(raw_frame, cooked_frame, picture_h: int) -> dict:
    np = _numpy()
    d = np.abs(raw_frame.astype(int) - cooked_frame[:picture_h, :].astype(int))
    mean = float(d.mean())
    strong = int((d > STRONG_DIFF).sum())
    return {"mean": round(mean, 3), "strong": strong,
            "ok": mean < MEAN_MAX and strong <= d.size // STRONG_SHARE}


def strip_problem(cue_lines: list[str], gray) -> str | None:
    """What is wrong with how one cue's bar strip is laid out, or None. `gray`
    is the strip as a (height, width) array of luminance."""
    np = _numpy()
    ink = gray > INK
    rows = np.where(ink.sum(axis=1) >= DRAWN_PIXELS)[0]
    if not len(rows):
        return "no ink on the bar"
    bands: list[list[int]] = []
    for y in (int(v) for v in rows):
        if bands and y - bands[-1][1] - 1 <= MERGE_GAP:
            bands[-1][1] = y
        else:
            bands.append([y, y])
    strip_h = gray.shape[0]
    n_lines = sum(1 for line in cue_lines if line)
    zh = [line for line in cue_lines if subtitles.has_cjk(line)]
    if n_lines >= 2 and len(bands) not in TWO_LINE_BANDS:
        return (f"{len(bands)} ink bands for a two-line cue (four or more: the Chinese line folded; "
                f"one: a layer did not render)")
    if n_lines == 1 and len(bands) > 2:
        return f"{len(bands)} ink bands for a one-line cue"
    zh_slot = ink[int(ZH_SLOT[0] * strip_h):int(ZH_SLOT[1] * strip_h)].sum() >= DRAWN_PIXELS
    if zh and not zh_slot:
        return "no ink in the Chinese line's slot"
    if not zh and zh_slot:
        return "ink in the Chinese line's slot of an English-only cue"
    scale = strip_h / REF_STRIP_H
    if bands[0][0] < TOP_MIN * scale:
        return f"ink {bands[0][0]} rows from the top edge"
    if strip_h - 1 - bands[-1][1] < BOTTOM_MIN * scale:
        return f"ink {strip_h - 1 - bands[-1][1]} rows from the bottom edge"
    cols = np.where(ink.sum(axis=0) >= DRAWN_PIXELS)[0]
    if cols[0] < X_MIN or cols[-1] > X_MAX:
        return f"ink spans {cols[0]}..{cols[-1]} of {STRIP_WIDTH} (margins {X_MIN}..{X_MAX})"
    return None


def check(root: Path, name: str, dub: bool = False, samples: int = DEFAULT_SAMPLES) -> dict:
    """Compare the burned video with the raw and read every cue's bar strip.
    `issues` is empty when clean."""
    raw = root / "raw" / f"{name}.raw.mp4"
    cooked = burned_video(root, name, dub)
    inputs = burn_inputs(root, name, dub)
    missing = [str(p) for p in (raw, cooked, *inputs) if not p.is_file()]
    if missing:
        return {"ok": False, "mode": "dub" if dub else "bilingual", "picture_compared": False,
                "frames": [], "cues": 0, "issues": [f"missing: {m}" for m in missing]}

    issues: list[str] = []
    video_time = cooked.stat().st_mtime
    issues += [f"stale burn: {p.relative_to(root)} was modified after {cooked.name}. Burn again"
               for p in inputs if p.stat().st_mtime > video_time + STALE_TOL_S]

    pr, pc = _probe(raw), _probe(cooked)
    w, h = int(pc["width"]), int(pc["height"])
    rw, rh = int(pr["width"]), int(pr["height"])
    bar = h - rh
    if w != rw or bar < 0:
        issues.append(f"geometry: cooked is {w}x{h}, raw is {rw}x{rh} (same width and at least "
                      f"the raw height expected); picture area not compared")
    dr, dc = float(pr["duration"]), float(pc["duration"])
    if abs(dc - dr) > DURATION_TOL_S:
        issues.append(f"duration: raw {dr:.3f}s, cooked {dc:.3f}s")
    if pr.get("nb_frames", "N/A").isdigit() and pc.get("nb_frames", "N/A").isdigit() \
            and pr["nb_frames"] != pc["nb_frames"]:
        issues.append(f"frames: raw {pr['nb_frames']}, cooked {pc['nb_frames']}")
    if pr.get("r_frame_rate") != pc.get("r_frame_rate"):
        issues.append(f"frame rate: raw {pr.get('r_frame_rate')}, cooked {pc.get('r_frame_rate')}")

    frames = []
    if bar > 0 and w == rw:
        for t in _sample_times(dr, samples):
            diff = _picture_diff(frame_gray(raw, t, rw, rh), frame_gray(cooked, t, w, h), rh)
            frames.append({"t": t, **diff})
            if not diff["ok"]:
                issues.append(f"picture differs from raw at {t}s: mean {diff['mean']}, "
                              f"{diff['strong']} pixels over {STRONG_DIFF}")

    cues = 0
    if w == rw and bar >= 0:
        bar_h = bar if bar > 0 else int(h * OVERLAY_SHARE)
        srt = verify_subs.product_paths(root, name, dub)["bilingual"]
        for cues, (start, end, lines) in enumerate(subtitles.read_srt(srt), 1):
            problem = strip_problem(lines, bar_strip(cooked, (start + end) / 2, w, bar_h, h - bar_h))
            if problem:
                issues.append(f"cue {cues}: {problem}")
    return {"ok": not issues, "mode": "dub" if dub else ("bottom-bar" if bar > 0 else "overlay"),
            "picture_compared": bool(frames), "width": w, "height": h, "bar_px": bar,
            "duration": {"raw": round(dr, 3), "cooked": round(dc, 3)},
            "frames": frames, "cues": cues, "issues": issues}
