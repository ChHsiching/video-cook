"""Review contact sheets, the sheets block of `cook verify-shipment --sheets`.

A full-cue review of a burned video needs every cue's frame. For every cue of
the burned bilingual SRT this module takes the frame at the cue's midpoint,
crops the subtitle bar, scales it to 1120 px wide, labels it with the cue
number and times, and stacks ten strips into one JPEG sheet.

The same strips feed a layout check: each strip's rows of ink are counted and
compared with what the cue's text predicts (a two-line cue draws two or three
bands, since English wraps to two lines), and ink touching the bar's edges is
reported, which is what a clipped or out-of-bounds line looks like.

FUNCTIONS ONLY, the CLI lives in cook. Needs Pillow and numpy (pip install
video-cook[review]) and ffmpeg on PATH.
"""
from __future__ import annotations

import importlib.util
import io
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
verify_burn = _stage("subtitle", "verify_burn.py")

SHEET_WIDTH = 1120
PER_SHEET = 10
LABEL_PX = 20               # label strip above each bar
INK = 100                   # a pixel brighter than this counts as ink
DRAWN_PIXELS = 2            # ink pixels a row or column needs to count as drawn
MERGE_GAP = 3               # blank rows at most this many apart belong to one text line
TWO_LINE_BANDS = (2, 3)     # ink bands a two-line cue may draw: its two lines, or three when English wraps
# Margins in the 128-px-high strip of a 1920-wide frame with a 220-px bar; other
# bar heights scale with the strip.
REF_STRIP_H = 128
TOP_MIN, BOTTOM_MIN, X_MIN, X_MAX = 8, 12, 35, 1084
ZH_SLOT = (0.08, 0.38)      # share of the strip's height where the Chinese line sits
OVERLAY_SHARE = 0.2         # overlay mode: the subtitles sit in the lower fifth of the frame


def load_cues(srt: Path) -> list[tuple[int, float, float, list[str]]]:
    """(number, start, end, lines) per cue; a malformed timing line raises and
    names the cue."""
    return [(n, start, end, lines)
            for n, (start, end, lines) in enumerate(subtitles.read_srt(srt), 1)]


def language(lines: list[str]) -> str:
    """`ZH+EN`, `ZH` or `EN`: which layers a cue's lines hold."""
    has_zh = any(subtitles.has_cjk(x) for x in lines)
    has_en = any(x and not subtitles.has_cjk(x) for x in lines)
    return "ZH+EN" if has_zh and has_en else "ZH" if has_zh else "EN"


def video_geometry(video: Path) -> tuple[int, int]:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height", "-of", "csv=p=0", str(video)], capture_output=True, text=True)
    if r.returncode != 0 or "," not in r.stdout:
        raise RuntimeError(f"ffprobe failed on {video}: {r.stderr.strip()[-200:]}")
    w, h = r.stdout.strip().split(",")[:2]
    return int(w), int(h)


def bar_strip(video: Path, t: float, width: int, bar_h: int, top: int):
    """The subtitle bar of the frame at t, scaled to SHEET_WIDTH wide, as a PIL image."""
    from PIL import Image
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1",
                        "-vf", f"crop={width}:{bar_h}:0:{top},scale={SHEET_WIDTH}:-1",
                        "-f", "image2pipe", "-vcodec", "png", "-"], capture_output=True)
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError(f"could not cut the bar at {t}s from {video}: {r.stderr.decode('utf-8', 'replace')[-200:]}")
    return Image.open(io.BytesIO(r.stdout)).convert("RGB")


def strip_problem(cue_lines: list[str], gray, strip_h: int) -> str | None:
    """What is wrong with one strip's layout, or None. `gray` is the strip as
    a (height, width) array of luminance."""
    import numpy as np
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
    n_lines = sum(1 for line in cue_lines if line)
    if n_lines >= 2 and len(bands) not in TWO_LINE_BANDS:
        return (f"{len(bands)} ink bands for a two-line cue (four or more: the Chinese line folded; "
                f"one: a layer did not render)")
    if n_lines == 1 and len(bands) > 2:
        return f"{len(bands)} ink bands for a one-line cue"
    if n_lines >= 2 and language(cue_lines) == "ZH+EN" \
            and ink[int(ZH_SLOT[0] * strip_h):int(ZH_SLOT[1] * strip_h)].sum() < DRAWN_PIXELS:
        return "no ink in the Chinese line's slot"
    scale = strip_h / REF_STRIP_H
    if bands[0][0] < TOP_MIN * scale:
        return f"ink {bands[0][0]} rows from the top edge"
    if strip_h - 1 - bands[-1][1] < BOTTOM_MIN * scale:
        return f"ink {strip_h - 1 - bands[-1][1]} rows from the bottom edge"
    cols = np.where(ink.sum(axis=0) >= DRAWN_PIXELS)[0]
    if cols[0] < X_MIN or cols[-1] > X_MAX:
        return f"ink spans {cols[0]}..{cols[-1]} of {SHEET_WIDTH} (margins {X_MIN}..{X_MAX})"
    return None


def make(root: Path, name: str, dub: bool = False, out: Path | None = None) -> dict:
    """Cut the sheets and run the layout check. `issues` names each cue whose
    strip has a layout problem."""
    from PIL import Image, ImageDraw
    import numpy as np

    srt = (root / "dubbed" / "_full" / "dubbing.bilingual.srt") if dub else (root / "subtitle" / f"{name}.bilingual.srt")
    video = verify_burn.burned_video(root, name, dub)
    missing = [str(p) for p in (srt, video) if not p.is_file()]
    if missing:
        return {"ok": False, "issues": [f"missing: {m}" for m in missing], "sheets": [], "cues": 0, "kinds": {}}
    cues = load_cues(srt)
    width, height = video_geometry(video)
    raw = root / "raw" / f"{name}.raw.mp4"
    raw_h = video_geometry(raw)[1] if raw.is_file() else height
    bar_h = height - raw_h if height > raw_h else int(height * OVERLAY_SHARE)
    top = height - bar_h

    out_dir = out or (root / "_review" / ("sheets_dub" if dub else "sheets"))
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("sheet_*.jpg"):
        old.unlink()

    rows, issues, kinds = [], [], {}
    strip_h = None
    for cue, start, end, lines in cues:
        strip = bar_strip(video, (start + end) / 2, width, bar_h, top)
        if strip_h is None:
            strip_h = strip.size[1]
        lang = language(lines)
        kinds[lang] = kinds.get(lang, 0) + 1
        problem = strip_problem(lines, np.asarray(strip.convert("L")), strip_h)
        if problem:
            issues.append(f"cue {cue}: {problem}")
        row = Image.new("RGB", (SHEET_WIDTH, LABEL_PX + strip.size[1]), (40, 40, 40))
        ImageDraw.Draw(row).text((6, 4), f"cue {cue}   {start:9.2f}s - {end:9.2f}s   [{lang}]",
                                 fill=(255, 255, 0))
        row.paste(strip, (0, LABEL_PX))
        rows.append(row)

    sheets = []
    for i in range(0, len(rows), PER_SHEET):
        chunk = rows[i:i + PER_SHEET]
        sheet = Image.new("RGB", (SHEET_WIDTH, (LABEL_PX + strip_h) * len(chunk)), (0, 0, 0))
        for k, row in enumerate(chunk):
            sheet.paste(row, (0, k * (LABEL_PX + strip_h)))
        path = out_dir / f"sheet_{i // PER_SHEET + 1:02d}.jpg"
        sheet.save(path, quality=88)
        sheets.append(path.name)
    return {"ok": not issues, "mode": "dub" if dub else "bilingual", "cues": len(cues),
            "kinds": kinds, "sheets": len(sheets), "dir": str(out_dir), "issues": issues}
