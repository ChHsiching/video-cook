"""Review contact sheets — `cook verify-shipment --sheets`.

A full-cue review of a burned video needs every cue's frame. A reviewer that
extracts its own frames spends millions of tokens on ffmpeg calls; the router
cuts them once instead. For every cue of the burned bilingual SRT this module
takes the frame at the cue's midpoint, crops the subtitle bar, scales it to
1120 px wide, labels it with the cue number and times, and stacks ten strips
into one JPEG sheet.

The same strips feed a layout check no reader should spend attention on: each
strip's rows of ink are counted, and the count is compared with what the cue's
text predicts (a two-line cue draws two or three bands — English wraps to two
lines — so four bands mean the Chinese line folded, one means a layer never
rendered). Strips are also checked for ink touching the bar's edges, which is
what a clipped or out-of-bounds line looks like.

FUNCTIONS ONLY — the CLI lives in cook. Needs Pillow and numpy (pip install
video-cook[review]) and ffmpeg on PATH.
"""
from __future__ import annotations

import io
import re
import subprocess
import unicodedata
from pathlib import Path

SHEET_WIDTH = 1120
PER_SHEET = 10
HEAD_PX = 20            # label strip above each bar
INK = 100               # a pixel brighter than this counts as ink
MIN_PIXELS = 2          # a row (or column) needs this many ink pixels to count as drawn
MERGE_GAP = 3           # ink runs at most this many blank rows apart are one text line
# Margins in the 128-px-high strip of a 1920-wide frame with a 220-px bar; other
# bar heights scale with the strip.
REF_STRIP_H = 128
TOP_MIN, BOTTOM_MIN, X_MIN, X_MAX = 8, 12, 35, 1084

_TIMING = re.compile(r"(\d+:\d\d:\d\d[,.]\d{1,4})\s*-->\s*(\d+:\d\d:\d\d[,.]\d{1,4})(?=\s|$)")


def has_cjk(s: str) -> bool:
    return any(unicodedata.east_asian_width(c) in "WF" for c in s)


def _seconds(ts: str) -> float:
    h, m, r = ts.strip().split(":")
    s, ms = re.split(r"[,.]", r)
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 10 ** len(ms)


def load_cues(srt: Path) -> list[tuple[int, float, float, list[str]]]:
    """(number, start, end, lines) per cue; a malformed timing line raises."""
    out = []
    raw = srt.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
    for block in re.split(r"\n\s*\n", raw.strip()):
        lines = [l for l in block.split("\n") if l.strip()]
        if len(lines) < 3:
            continue
        m = _TIMING.match(lines[1].strip())
        if not m:
            raise ValueError(f"{srt.name}: cue {lines[0]} has a malformed timing line: {lines[1]!r}")
        out.append((int(lines[0]), _seconds(m.group(1)), _seconds(m.group(2)), lines[2:]))
    return out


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


def ink_bands(strip):
    """Row bands of ink in a grayscale strip: [[first_row, last_row], ...],
    runs at most MERGE_GAP blank rows apart merged into one text line."""
    import numpy as np
    ink = strip > INK
    rowhas = ink.sum(axis=1) >= MIN_PIXELS
    idx = [int(y) for y in np.where(rowhas)[0]]
    if not idx:
        return [], None, None
    raw, start, prev = [], idx[0], idx[0]
    for y in idx[1:]:
        if y - prev > 1:
            raw.append([start, prev])
            start = y
        prev = y
    raw.append([start, prev])
    bands = [raw[0]]
    for s0, e0 in raw[1:]:
        if s0 - bands[-1][1] - 1 <= MERGE_GAP:
            bands[-1][1] = e0
        else:
            bands.append([s0, e0])
    colhas = ink.sum(axis=0) >= MIN_PIXELS
    xs = [int(x) for x in np.where(colhas)[0]]
    zh_slot = bool(ink[int(0.08 * strip.shape[0]):int(0.38 * strip.shape[0])].sum() >= MIN_PIXELS)
    return bands, (xs[0], xs[-1]), zh_slot


def layout_issue(cue_lines: list[str], bands, x_range, zh_slot, strip_h: int) -> str | None:
    """What is wrong with one strip's layout, or None."""
    scale = strip_h / REF_STRIP_H
    n_lines = sum(1 for x in cue_lines if x)
    has_zh = any(has_cjk(x) for x in cue_lines)
    if not bands:
        return "no ink on the bar"
    n = len(bands)
    if n_lines >= 2 and n not in (2, 3):
        return f"{n} ink bands for a two-line cue (four or more: the Chinese line folded; one: a layer did not render)"
    if n_lines == 1 and n > 2:
        return f"{n} ink bands for a one-line cue"
    if n_lines >= 2 and has_zh and not zh_slot:
        return "no ink in the Chinese line's slot"
    top = bands[0][0]
    bottom = strip_h - 1 - bands[-1][1]
    if top < TOP_MIN * scale:
        return f"ink {top} rows from the top edge"
    if bottom < BOTTOM_MIN * scale:
        return f"ink {bottom} rows from the bottom edge"
    if x_range[0] < X_MIN or x_range[1] > X_MAX:
        return f"ink spans {x_range[0]}..{x_range[1]} of {SHEET_WIDTH} (margins {X_MIN}..{X_MAX})"
    return None


def make(root: Path, name: str, dub: bool = False, out: Path | None = None) -> dict:
    """Cut the sheets and run the layout check. `issues` lists layout problems
    as {cue, problem}; `ok` is False when any is found."""
    from PIL import Image, ImageDraw

    if dub:
        srt = root / "dubbed" / "_full" / "dubbing.bilingual.srt"
        video = root / "cooked" / f"{name}.dubbed.mp4"
    else:
        srt = root / "subtitle" / f"{name}.bilingual.srt"
        bar_mp4 = root / "cooked" / f"{name}.cooked.bar.mp4"
        video = bar_mp4 if bar_mp4.is_file() else root / "cooked" / f"{name}.cooked.mp4"
    missing = [str(p) for p in (srt, video) if not p.is_file()]
    if missing:
        return {"ok": False, "missing": missing, "issues": [], "sheets": [], "cues": 0}
    cues = load_cues(srt)
    width, height = video_geometry(video)
    raw = root / "raw" / f"{name}.raw.mp4"
    raw_h = video_geometry(raw)[1] if raw.is_file() else height
    bar_h = height - raw_h if height > raw_h else int(height * 0.2)   # overlay mode: the lower fifth carries the subtitles
    top = height - bar_h

    out_dir = out or (root / "_review" / ("sheets_dub" if dub else "sheets"))
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("sheet_*.jpg"):
        old.unlink()

    import numpy as np
    rows, issues, kinds = [], [], {"both": 0, "en_only": 0, "zh_only": 0}
    strip_h = None
    for n, a, e, lines in cues:
        strip = bar_strip(video, (a + e) / 2, width, bar_h, top)
        if strip_h is None:
            strip_h = strip.size[1]
        gray = np.asarray(strip.convert("L"))
        bands, x_range, zh_slot = ink_bands(gray)
        problem = layout_issue(lines, bands, x_range, zh_slot, strip_h)
        if problem:
            issues.append({"cue": n, "problem": problem})
        has_zh = any(has_cjk(x) for x in lines)
        kinds["both" if has_zh and any(not has_cjk(x) for x in lines) else "zh_only" if has_zh else "en_only"] += 1
        row = Image.new("RGB", (SHEET_WIDTH, HEAD_PX + strip.size[1]), (40, 40, 40))
        ImageDraw.Draw(row).text((6, 4), f"cue {n}   {a:9.2f}s - {e:9.2f}s   "
                              f"[{'ZH+EN' if has_zh and any(not has_cjk(x) for x in lines) else 'ZH' if has_zh else 'EN'}]",
                              fill=(255, 255, 0))
        row.paste(strip, (0, HEAD_PX))
        rows.append(row)

    sheets = []
    for i in range(0, len(rows), PER_SHEET):
        chunk = rows[i:i + PER_SHEET]
        sheet = Image.new("RGB", (SHEET_WIDTH, (HEAD_PX + strip_h) * len(chunk)), (0, 0, 0))
        for k, row in enumerate(chunk):
            sheet.paste(row, (0, k * (HEAD_PX + strip_h)))
        path = out_dir / f"sheet_{i // PER_SHEET + 1:02d}.jpg"
        sheet.save(path, quality=88)
        sheets.append(path.name)
    return {"ok": not issues, "mode": "dub" if dub else "bilingual", "cues": len(cues),
            "kinds": kinds, "sheets": len(sheets), "dir": str(out_dir), "issues": issues}
