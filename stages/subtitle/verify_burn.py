"""Burned-video check, the burn block of `cook verify-shipment --content`.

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

FUNCTIONS ONLY, the CLI lives in cook. Needs numpy (pip install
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


def burned_video(root: Path, name: str, dub: bool = False) -> Path:
    """The video a release ships: the dubbed one, or the bar burn when both a
    bar and an overlay burn exist."""
    if dub:
        return root / "cooked" / f"{name}.dubbed.mp4"
    bar = root / "cooked" / f"{name}.cooked.bar.mp4"
    return bar if bar.is_file() else root / "cooked" / f"{name}.cooked.mp4"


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


def check(root: Path, name: str, dub: bool = False, samples: int = DEFAULT_SAMPLES) -> dict:
    """Compare the burned video with the raw. `issues` is empty when clean."""
    raw = root / "raw" / f"{name}.raw.mp4"
    cooked = burned_video(root, name, dub)
    missing = [str(p) for p in (raw, cooked) if not p.is_file()]
    if missing:
        return {"ok": False, "mode": "dub" if dub else "bilingual", "picture_compared": False,
                "frames": [], "issues": [f"missing: {m}" for m in missing]}

    pr, pc = _probe(raw), _probe(cooked)
    issues: list[str] = []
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
    return {"ok": not issues, "mode": "dub" if dub else ("bottom-bar" if bar > 0 else "overlay"),
            "picture_compared": bool(frames), "width": w, "height": h, "bar_px": bar,
            "duration": {"raw": round(dr, 3), "cooked": round(dc, 3)},
            "frames": frames, "issues": issues}
