"""Burned-video check — `cook verify-shipment --content`.

A burn pads a black bar under the picture and draws the subtitles inside it.
Three things can go wrong and none shows in the files' existence or size: the
duration drifts from the raw (the wrong pipeline ran), the geometry is off
(the bar rides up into the picture on a non-16:9 frame), or subtitle ink
lands in the picture area. This module decodes the same timestamps from the
raw and the burned video and compares the picture area pixel by pixel:
re-encode noise keeps the mean difference small and the count of strongly
differing pixels tiny, while a misplaced bar or a subtitle block shows up as
a wide spread of large differences.

In bottom-bar mode the picture area is the top `bar` rows fewer than the
cooked height; in overlay mode the subtitles sit in the picture by design, so
the picture comparison is skipped and only duration and frames are checked.

FUNCTIONS ONLY — the CLI lives in cook. Needs numpy (pip install
video-cook[review]) and ffmpeg on PATH.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

# Re-encode noise vs a real difference, measured on a 1080p bottom-bar burn:
# same picture area gives a mean difference under 2 and fewer than one pixel
# in a thousand differing by more than 24; a misplaced block spreads large
# differences across the frame.
MEAN_MAX = 2.0
STRONG_DIFF = 24
STRONG_SHARE = 1000
DURATION_TOL_S = 0.5
DEFAULT_SAMPLES = 14


def _probe(path: Path) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height,nb_frames,r_frame_rate:format=duration",
                        "-of", "default=nw=1", str(path)], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {path}: {r.stderr.strip()[-200:]}")
    return dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)


def frame_gray(path: Path, t: float, w: int, h: int):
    """One grayscale frame at t as a (h, w) uint8 array."""
    import numpy as np
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", str(path), "-frames:v", "1",
                        "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True)
    if len(r.stdout) != w * h:
        raise RuntimeError(f"could not decode a {w}x{h} frame at {t}s from {path}: {r.stderr.decode('utf-8', 'replace')[-200:]}")
    return np.frombuffer(r.stdout, np.uint8).reshape(h, w)


def sample_times(duration: float, n: int = DEFAULT_SAMPLES) -> list[float]:
    """n instants spread over the video (its midpoints of n equal spans)."""
    return [round((k + 0.5) * duration / n, 3) for k in range(n)]


def compare_picture(raw_frame, cooked_frame, picture_h: int) -> dict:
    import numpy as np
    d = np.abs(raw_frame.astype(int) - cooked_frame[:picture_h, :].astype(int))
    mean = float(d.mean())
    strong = int((d > STRONG_DIFF).sum())
    return {"mean": round(mean, 3), "strong": strong,
            "ok": mean < MEAN_MAX and strong <= d.size // STRONG_SHARE}


def bar_ink(cooked_frame, picture_h: int) -> int:
    """Bright pixels in the bar (subtitle ink); zero on a frame with no cue."""
    return int((cooked_frame[picture_h:, :] > 128).sum())


def check(root: Path, name: str, dub: bool = False, samples: int = DEFAULT_SAMPLES) -> dict:
    """Compare the burned video with the raw. `issues` is empty when clean."""
    import numpy as np  # noqa: F401 — the optional dependency, fail early with a clear message

    raw = root / "raw" / f"{name}.raw.mp4"
    if dub:
        cooked = root / "cooked" / f"{name}.dubbed.mp4"
    else:
        bar_mp4 = root / "cooked" / f"{name}.cooked.bar.mp4"
        cooked = bar_mp4 if bar_mp4.is_file() else root / "cooked" / f"{name}.cooked.mp4"
    missing = [str(p) for p in (raw, cooked) if not p.is_file()]
    if missing:
        return {"ok": False, "mode": "dub" if dub else "bilingual", "missing": missing, "issues": [], "frames": []}

    pr, pc = _probe(raw), _probe(cooked)
    issues: list[str] = []
    w, h = int(pc["width"]), int(pc["height"])
    rw, rh = int(pr["width"]), int(pr["height"])
    bar = h - rh
    if w != rw or bar < 0:
        issues.append(f"geometry: cooked is {w}x{h}, raw is {rw}x{rh} (same width and at least the raw height expected)")
    dr, dc = float(pr["duration"]), float(pc["duration"])
    if abs(dc - dr) > DURATION_TOL_S:
        issues.append(f"duration: raw {dr:.3f}s, cooked {dc:.3f}s")
    if pr.get("nb_frames", "N/A").isdigit() and pc.get("nb_frames", "N/A").isdigit() \
            and pr["nb_frames"] != pc["nb_frames"]:
        issues.append(f"frames: raw {pr['nb_frames']}, cooked {pc['nb_frames']}")
    if pr.get("r_frame_rate") != pc.get("r_frame_rate"):
        issues.append(f"frame rate: raw {pr.get('r_frame_rate')}, cooked {pc.get('r_frame_rate')}")

    frames = []
    for t in sample_times(dr, samples):
        row = {"t": t}
        if bar > 0 and w == rw and bar >= 0:
            c = frame_gray(cooked, t, w, h)
            a = frame_gray(raw, t, rw, rh)
            cmp = compare_picture(a, c, rh)
            row.update(cmp)
            row["bar_ink"] = bar_ink(c, rh)
            if not cmp["ok"]:
                issues.append(f"picture differs from raw at {t}s: mean {cmp['mean']}, {cmp['strong']} pixels over {STRONG_DIFF}")
        frames.append(row)
    return {"ok": not issues, "mode": "dub" if dub else ("bottom-bar" if bar > 0 else "overlay"),
            "picture_compared": bar > 0, "width": w, "height": h, "bar_px": bar,
            "duration": {"raw": round(dr, 3), "cooked": round(dc, 3)},
            "frames": frames, "issues": issues}
