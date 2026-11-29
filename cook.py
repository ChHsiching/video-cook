#!/usr/bin/env python3
"""cook — deterministic executor for the video-cooking skill pipeline.

This module is the hands of the video-cooking / video-download / video-subtitle
skill trio. Skills are the brain (they decide what to do, in what order, and
handle creative work like translation). cook is the hands: it assembles the
long yt-dlp / ffmpeg / whisperx commands correctly every time, avoids shell
escaping traps, and mechanically verifies that the expected files exist.

Design principles
-----------------
- Every subcommand prints a JSON object on stdout (machine-readable) and
  human-readable progress on stderr. Agents parse stdout.
- Heavy third-party deps (yt-dlp, whisperx) are imported lazily inside the
  subcommands that need them, so `cook verify-shipment` works even if the
  user hasn't installed whisperx.
- Long tasks (transcribe, burn, dub) run in the foreground by default; --detach opts out for shell-timeout survival.
- Exit codes are meaningful: 0 = the subcommand's done criterion passed,
  non-zero = it didn't (agent can branch on this).

Run `cook --help` for the subcommand list, and `cook <subcommand> --help` for
each one's flags (the dub pipeline nests one level deeper: `cook dub --help`).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

__version__ = __import__("importlib.metadata", fromlist=["version"]).version("video-cook")

# ----------------------------------------------------------------------------
# Output helpers — JSON to stdout (agents parse this), prose to stderr (humans)
# ----------------------------------------------------------------------------

def _emit_json(obj: dict[str, Any]) -> None:
    """Print a JSON object to stdout. This is the machine-readable channel."""
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _log(msg: str) -> None:
    """Print a human-readable line to stderr. Does not pollute stdout JSON."""
    print(msg, file=sys.stderr, flush=True)


def _die(msg: str, obj: dict[str, Any] | None = None) -> None:
    """Log an error and exit non-zero. Optionally emit a JSON object first.

    The final COOK-RESULT line goes to stderr (stdout must stay pure JSON
    for agents/tests); stderr bypasses `| tail` pipes, so the verdict still
    reaches the terminal even when the exit code is masked by the pipe."""
    _log(f"cook: error: {msg}")
    if obj is not None:
        obj.setdefault("ok", False)
        obj.setdefault("error", msg)
        _emit_json(obj)
    print(f"COOK-RESULT: FAIL — {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


# ----------------------------------------------------------------------------
# Path helpers — the shared directory convention across all three skills.
# ----------------------------------------------------------------------------

def _video_dir(output_root: str | Path) -> Path:
    """The per-video directory. output_root IS the per-video dir in our
    convention (<cwd>/<author>/<video-name>/), so it's a passthrough, but
    having a named function keeps the call sites readable.

    Resolves to an absolute path: every downstream detached child process runs
    with its own cwd (the per-video dir), so relative output_root values would
    resolve against the wrong base and fail with "No such file". Resolving once
    here means callers can pass either relative or absolute paths safely.
    """
    return Path(output_root).resolve()


def _raw(output_root: str | Path, name: str, suffix: str) -> Path:
    """Path to a file under raw/."""
    return _video_dir(output_root) / "raw" / f"{name}{suffix}"


def _transcript(output_root: str | Path, name: str, suffix: str) -> Path:
    return _video_dir(output_root) / "transcript" / f"{name}{suffix}"


def _subtitle(output_root: str | Path, name: str, suffix: str) -> Path:
    return _video_dir(output_root) / "subtitle" / f"{name}{suffix}"


def _cooked(output_root: str | Path, name: str, suffix: str) -> Path:
    return _video_dir(output_root) / "cooked" / f"{name}{suffix}"


def _dubbed(output_root: str | Path, name: str, suffix: str) -> Path:
    """Path to a file under dubbed/ (video-dubbing skill's stage folder)."""
    return _video_dir(output_root) / "dubbed" / f"{name}{suffix}"


def _dubbed_dir(output_root: str | Path) -> Path:
    """The dubbed/ directory itself."""
    return _video_dir(output_root) / "dubbed"


# ----------------------------------------------------------------------------
# Long-task execution.
#
# cook runs long tasks (transcribe, burn, demucs separation) in the FOREGROUND
# by default: the command blocks until done, exit code is the task's result.
# This makes cook a pure executor — the caller (an agent shell, a task manager
# like zcode's background tasks, or a human at a terminal) owns the lifecycle:
# it decides how to wait, gets notified on completion, and can stop the task.
#
# `--detach` opts back into the old detached behaviour for users who run cook
# directly from a terminal and want to reclaim it. Detached mode launches a
# child that survives the parent shell; the caller then polls the log file for
# the done marker, since it no longer gets an exit code.
#
# The previous default was detach-always, launched via PowerShell Start-Process
# on Windows. That had two bugs this rewrite fixes:
#   1. Start-Process mangled multi-line `-c <script>` argv (PowerShell's
#      single-quoted ArgumentList elements don't preserve embedded newlines),
#      truncating whisperX's inline transcribe script at the first line break.
#   2. Detach-by-default fought any outer task manager: the detached process
#      escaped the manager's tracking, notification, and stop controls.
# ----------------------------------------------------------------------------

def _run_long_task(cmd: list[str], cwd: Path, log_file: Path, err_file: Path,
                   detach: bool = False) -> dict:
    """Run a long command either in the foreground (default) or detached.

    Foreground: blocks, returns {"ok": rc==0, "returncode": rc, "detached": False}.
    Detached:   returns immediately with {"ok": True, "pid": pid, "detached": True}.
    Both write stdout/stderr to log_file/err_file.
    """
    log_file.parent.mkdir(parents=True, exist_ok=True)
    err_file.parent.mkdir(parents=True, exist_ok=True)
    if detach:
        pid = _launch_detached(cmd, cwd, log_file, err_file)
        return {"ok": True, "detached": True, "pid": pid}
    with open(log_file, "w", encoding="utf-8") as log_fh, \
         open(err_file, "w", encoding="utf-8") as err_fh:
        rc = subprocess.run(cmd, cwd=str(cwd), stdout=log_fh, stderr=err_fh).returncode
    return {"ok": rc == 0, "detached": False, "returncode": rc}


def _launch_detached(cmd: list[str], cwd: Path, log_file: Path, err_file: Path) -> int:
    """Launch cmd detached, platform-appropriate. Returns the launched PID.

    On Windows uses subprocess.Popen with DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    rather than PowerShell Start-Process — Start-Process's -ArgumentList quoting
    mangles argv containing embedded newlines (e.g. `python -c "<multiline>"`),
    truncating the script. Popen passes argv as a list, preserving every arg.
    """
    if sys.platform == "win32":
        log_fh = open(log_file, "w", encoding="utf-8")
        err_fh = open(err_file, "w", encoding="utf-8")
        DETACHED_PROCESS = 0x00000008
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        proc = subprocess.Popen(
            cmd, cwd=str(cwd), stdout=log_fh, stderr=err_fh,
            stdin=subprocess.DEVNULL,
            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
        )
        return proc.pid
    # Unix
    with open(log_file, "wb") as log, open(err_file, "wb") as err:
        proc = subprocess.Popen(
            cmd, cwd=str(cwd), stdout=log, stderr=err,
            stdin=subprocess.DEVNULL,
            start_new_session=True,  # equivalent to setsid
        )
    return proc.pid


def _detach(cmd: list[str], cwd: Path, log_file: Path, err_file: Path) -> int:
    """Back-compat shim: launch detached via _launch_detached. Returns PID.

    Kept so any external caller (or a branch that hasn't migrated to
    _run_long_task yet) keeps working. Prefer _run_long_task(..., detach=...).
    """
    return _launch_detached(cmd, cwd, log_file, err_file)


# ----------------------------------------------------------------------------
# ffprobe helpers
# ----------------------------------------------------------------------------

def _require_ffmpeg() -> None:
    """Die with an actionable message if ffmpeg is not on PATH. Called at the
    top of commands that shell out to ffmpeg/ffprobe (extract, burn, download's
    stream-merge + ffprobe verify, dub mix). Without this the subprocess raises
    a raw FileNotFoundError traceback; doctor detects the same condition but
    these commands don't all run doctor first. cook does not install ffmpeg —
    the user (or the agent) must."""
    if shutil.which("ffmpeg") is None:
        _die(
            "ffmpeg not found on PATH — cook requires it for extract/burn/"
            "download-verify/dub-mix but cannot install it. Install ffmpeg "
            "(Windows: winget install ffmpeg or a static build on PATH; macOS: "
            "brew install ffmpeg; Linux: distro package), then retry. Run "
            "'cook doctor' to re-check all tools."
        )

def _ffprobe_duration(path: Path) -> float:
    """Return media duration in seconds, or 0.0 if unreadable."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        return float(r.stdout.strip()) if r.returncode == 0 else 0.0
    except (subprocess.TimeoutExpired, ValueError, FileNotFoundError):
        return 0.0


def _probe_frame_height(video: Path) -> int | None:
    """Return the video stream's frame height, or None when ffprobe is
    missing or doesn't answer a clean WxH (the caller falls back to the
    1080p assumption). Same ffprobe call shape as full_dub's _probe_wh; used
    by cmd_burn's bar-px geometry check to scale the expected PlayResY to
    the actual frame (a hardcoded 1080p expectation false-warned on 4K)."""
    if shutil.which("ffprobe") is None:
        return None
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height",
             "-of", "csv=p=0:s=x", str(video)],
            capture_output=True, text=True, timeout=60,
        )
        if r.returncode != 0:
            return None
        _w, h = r.stdout.strip().split("x")
        return int(h)
    except (subprocess.TimeoutExpired, ValueError, OSError):
        return None


def _measure_rms_db(path: Path) -> float:
    """Return the overall RMS level of an audio file in dB. Used by dub mix
    to detect whether no_vocals.wav actually contains BGM (RMS > -50dB) or
    is effectively silent (a pure-talk video with no background music)."""
    try:
        r = subprocess.run(
            ["ffmpeg", "-i", str(path), "-af", "astats", "-f", "null", "-"],
            capture_output=True, text=True, timeout=120,
        )
        # Parse 'RMS level dB: -XX.XXXXXX' from stderr
        for line in r.stderr.splitlines():
            if "RMS level dB:" in line:
                val = line.split("RMS level dB:")[1].strip()
                return float(val)
        return -100.0  # unreadable — treat as silent
    except (subprocess.TimeoutExpired, ValueError, FileNotFoundError):
        return -100.0


# ----------------------------------------------------------------------------
# SRT helpers (also used by verify-align and verify-shipment)
# ----------------------------------------------------------------------------

_SRT_BLOCK = re.compile(r"\r?\n\r?\n")


def _read_srt_cues(path: Path) -> list[tuple[str, str]]:
    """Return [(timestamp, text), ...] from an SRT. Cue number is discarded —
    we only care about timestamp + text for alignment/verification."""
    text = path.read_text(encoding="utf-8-sig")  # tolerate BOM
    cues = []
    for block in _SRT_BLOCK.split(text.strip()):
        lines = re.split(r"\r?\n", block)
        if len(lines) >= 2:
            ts = lines[1].strip() if "-->" in lines[1] else ""
            body = " ".join(lines[2:]).strip() if len(lines) >= 3 else ""
            cues.append((ts, body))
    return cues


def _is_relative_file(p: Path) -> bool:
    return p.exists() and p.is_file()


def _read_ass_playresy(ass_path: Path) -> int | None:
    """Read PlayResY from an ASS file's [Script Info] header. Returns None if
    the file is unreadable or has no PlayResY line. Used by cmd_burn to detect
    when a bar ASS was generated for a different bar-px than the burn is using.

    Only the header is scanned — the ASS body can be large and is irrelevant.
    """
    try:
        with open(ass_path, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if line.startswith("["):
                    # entered a new section; PlayResY lives in [Script Info],
                    # so once we leave it (or hit [Events]) we can stop.
                    if line.lower().startswith("[events") or line.lower().startswith("[v4"):
                        break
                    continue
                # case-insensitive key match; ASS keys are case-insensitive
                low = line.lower()
                if low.startswith("playresy:"):
                    val = line.split(":", 1)[1].strip()
                    return int(val)
    except (OSError, ValueError):
        return None
    return None


# ============================================================================
# Subcommand: doctor
# ============================================================================

def _sb_guard_patched(src: str) -> bool:
    """True if speechbrain's importutils source normalizes backslashes in the
    inspect.py probe guard (the Windows fix). Upstream's unpatched form is
    `importer_frame.filename.endswith("/inspect.py")` — backslash paths never
    match, so the guard never fires."""
    return "filename.replace" in src


def cmd_doctor(args: argparse.Namespace) -> None:
    """Check the environment. Reports what's available; does not fail —
    the agent reads the JSON and decides what to ask the user to install."""
    report: dict[str, Any] = {"ok": True, "tools": {}, "issues": []}

    def check_binary(name: str, min_version_args: list[str] | None = None) -> None:
        path = shutil.which(name)
        info: dict[str, Any] = {"installed": bool(path), "path": path}
        if path and min_version_args:
            try:
                r = subprocess.run([name] + min_version_args,
                                   capture_output=True, text=True, timeout=15)
                info["version"] = r.stdout.strip().splitlines()[0] if r.stdout else ""
            except (subprocess.TimeoutExpired, IndexError):
                info["version"] = "(unknown)"
        report["tools"][name] = info

    check_binary("ffmpeg", ["-version"])
    check_binary("node", ["--version"])

    # yt-dlp: prefer the python package, fall back to binary
    try:
        import yt_dlp
        report["tools"]["yt_dlp"] = {
            "installed": True, "source": "python-package",
            "version": getattr(yt_dlp.version, "__version__", "(unknown)"),
        }
    except ImportError:
        path = shutil.which("yt-dlp")
        report["tools"]["yt_dlp"] = {"installed": bool(path), "path": path}
        if not path:
            report["issues"].append("yt-dlp not found — pip install video-cook[download]")

    # whisperx + torch + CUDA detection
    try:
        import whisperx
        report["tools"]["whisperx"] = {"installed": True}
    except ImportError:
        report["tools"]["whisperx"] = {"installed": False}
        report["issues"].append("whisperx not found — pip install video-cook[transcribe]")

    # speechbrain lazy-import guard (Windows): whisperx >= 3.8 + pyannote >= 4
    # pull in speechbrain, whose LazyModule probe guard matches only
    # forward-slash "inspect.py" paths. On Windows (backslash paths) the guard
    # never fires, a probe during model load triggers the k2_fsa lazy import,
    # and `cook transcribe` dies with "No module named 'k2'". Detect whether
    # the installed copy is patched.
    try:
        import speechbrain.utils.importutils as _sb_iu
        src = Path(_sb_iu.__file__).read_text(encoding="utf-8", errors="replace")
        patched = _sb_guard_patched(src)
        report["tools"]["speechbrain"] = {
            "installed": True, "windows_inspect_guard": "patched" if patched else "unpatched",
        }
        if not patched:
            report["issues"].append(
                "speechbrain inspect-guard unpatched — cook transcribe will crash "
                "on Windows with ImportError (No module named 'k2'); patch "
                "site-packages/speechbrain/utils/importutils.py: normalize "
                "backslashes in the importer_frame.filename check"
            )
    except ImportError:
        pass  # older whisperx stacks do not pull speechbrain; nothing to check

    try:
        import torch
        cuda = torch.cuda.is_available()
        report["tools"]["torch"] = {
            "installed": True, "version": torch.__version__,
            "cuda_available": cuda,
            "device": "cuda" if cuda else "cpu",
        }
        if cuda:
            report["tools"]["torch"]["gpu"] = torch.cuda.get_device_name(0)
    except ImportError:
        report["tools"]["torch"] = {"installed": False}

    if not report["tools"]["ffmpeg"]["installed"]:
        report["issues"].append("ffmpeg not on PATH — required for extract/burn/download-verify/dub-mix")

    _emit_json(report)


# ============================================================================
# Subcommand: download
# ============================================================================

# Browsers cook tries, in order, when a cookieless -F hits an auth wall.
# Names are the exact values yt-dlp's --cookies-from-browser accepts.
_COOKIE_BROWSER_ORDER = ["firefox", "chrome", "edge", "brave"]


def cmd_download(args: argparse.Namespace) -> None:
    """Download video + source.json + thumbnail, with cookie negotiation.

    Wraps yt-dlp so the agent never hand-assembles the long command. Fixes the
    known traps: writes source.json itself from the probe result (no stdout
    redirect, no yt-dlp print_to_file — both have silently eaten output),
    renames the .raw.jpg thumbnail to <name>.jpg, and runs cookie negotiation
    internally rather than asking the agent to drive it. The format table is
    ranked by (codec family vp9 > h264 > av01, bitrate) inside the tallest
    resolution allowed by --quality, and the download is pinned to the chosen
    itags; the landed file is ffprobe-checked and the cargo (codec, height,
    fps, audio language) is recorded inside source.json.
    A bad CLI value should fail before any dependency is touched, so the
    quality sanity check sits above the import/ffmpeg gates.
    """
    if args.quality is not None and args.quality < 120:
        _die(f"--quality {args.quality} is not a sane height cap (expect >= 120); "
             "pass e.g. --quality 1080", obj={"stage": "download"})

    try:
        import yt_dlp
    except ImportError:
        _die("yt-dlp not installed. Run: pip install video-cook[download]")

    _require_ffmpeg()  # needed to merge separate video/audio streams + ffprobe verify

    url = args.url
    cwd = Path.cwd()

    # A user-supplied cookies.txt wins over browser negotiation.
    cookies_file = getattr(args, "cookies", None)
    if cookies_file:
        cookies_file = Path(cookies_file)
        if not cookies_file.is_absolute():
            cookies_file = (cwd / cookies_file).resolve()
        if not cookies_file.exists():
            _die(f"--cookies file not found: {cookies_file}")

    # --- Phase 1: probe metadata to derive author/name ---
    _log(f"cook download: probing {url}")
    probe_opts = {
        "quiet": True, "no_warnings": True, "skip_download": True,
        "js_runtimes": {"node": {}}, "remote_components": "ejs:github",
    }
    if cookies_file:
        probe_opts["cookiefile"] = str(cookies_file)
    elif args.cookies_from_browser:
        probe_opts["cookiesfrombrowser"] = (args.cookies_from_browser,)

    with yt_dlp.YoutubeDL(probe_opts) as ydl:
        try:
            info = ydl.extract_info(url, download=False)
        except Exception as e:
            err = str(e)
            if "Sign in to confirm" in err or "bot" in err.lower():
                if cookies_file:
                    _die(f"auth wall hit even with --cookies {cookies_file}; "
                         "the cookies.txt may be stale — re-export it")
                # cookieless failed with auth wall — negotiate
                cookie_src = _negotiate_cookie(url, args.cookies_from_browser)
                if cookie_src is None:
                    _die("could not find a working cookie source — "
                         "ask the user which browser they are logged in with, "
                         "or pass --cookies <cookies.txt>")
                probe_opts["cookiesfrombrowser"] = (cookie_src,)
                with yt_dlp.YoutubeDL(probe_opts) as ydl2:
                    info = ydl2.extract_info(url, download=False)
            else:
                _die(f"yt-dlp probe failed: {err}")

    title = info.get("title", "video")
    uploader = info.get("uploader") or info.get("channel") or "unknown"

    # --- Phase 2: derive paths ---
    author = args.author or _slugify(uploader)
    video_name = args.name or _slugify(title)
    name = video_name  # name stem defaults to the video name
    output_root = cwd / author / video_name
    raw_dir = output_root / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    _log(f"cook download: output_root={output_root}, name={name}")

    # --- Phase 3: real download (video + thumbnail + json in one call) ---
    # Rank the format table ourselves (vp9 > h264 > av01, then bitrate, inside
    # the tallest resolution allowed by --quality) and pin the download to the
    # chosen itags — yt-dlp's default sort keeps picking the half-bitrate av01
    # encode (four confirmed incidents). The legacy spec stays as fallback for
    # tables with nothing selectable (it also covers sources without separate
    # video/audio streams, incl. YouTube's auto-dubbed multi-audio delivery).
    selection = _select_best_formats(info.get("formats") or [],
                                     quality=args.quality,
                                     language=info.get("language"))
    if selection:
        format_spec = selection["format_spec"]
        v = selection["video"]
        a = selection["audio"] or {}
        _log(f"cook download: format selection: {v['format_id']}"
             f" ({v['codec_family']}, {v['height']}p, {v['bitrate']:.0f}k)")
        if a:
            _log(f"cook download: audio selection: {a['format_id']}"
                 f" ({a.get('language')}, {a['bitrate']:.0f}k)")
    else:
        format_spec = "bestvideo+bestaudio/best"
        if args.quality:
            format_spec = (f"bv*[height<={args.quality}]+ba"
                           f"/b[height<={args.quality}]/b")
        _log("cook download: no itag-pinnable selection, falling back to "
             f"yt-dlp default sort: {format_spec}")

    out_tpl = str(raw_dir / f"{name}.raw.%(ext)s")
    json_path = raw_dir / f"{name}.source.json"
    thumb_actual = raw_dir / f"{name}.raw.jpg"   # what yt-dlp actually writes
    thumb_target = raw_dir / f"{name}.jpg"        # what we want

    dl_opts = {
        "format": format_spec,
        "merge_output_format": "mp4",
        "writethumbnail": True,
        "convert_thumbnails": "jpg",
        "outtmpl": out_tpl,
        "js_runtimes": {"node": {}},
        "remote_components": "ejs:github",
        "quiet": False,
        "no_warnings": False,
    }
    if "cookiefile" in probe_opts:
        dl_opts["cookiefile"] = probe_opts["cookiefile"]
    elif "cookiesfrombrowser" in probe_opts:
        dl_opts["cookiesfrombrowser"] = probe_opts["cookiesfrombrowser"]

    _log("cook download: downloading video, thumbnail, and metadata")
    with yt_dlp.YoutubeDL(dl_opts) as ydl:
        ydl.download([url])

    # --- Phase 4: fix thumbnail name + handle webp->jpg fallback ---
    # yt-dlp may leave the thumbnail as <name>.raw.jpg OR <name>.raw.webp
    # (convert_thumbnails:jpg sometimes fails on newer yt-dlp). Promote either
    # to <name>.jpg, converting via ffmpeg if only webp is present.
    thumb_jpg_raw = raw_dir / f"{name}.raw.jpg"
    thumb_webp_raw = raw_dir / f"{name}.raw.webp"
    if not thumb_target.exists():
        if thumb_jpg_raw.exists():
            thumb_jpg_raw.rename(thumb_target)
            _log(f"cook download: renamed thumbnail {thumb_jpg_raw.name} -> {thumb_target.name}")
        elif thumb_webp_raw.exists():
            _log(f"cook download: converting webp thumbnail -> jpg")
            r = subprocess.run(
                ["ffmpeg", "-y", "-i", str(thumb_webp_raw), str(thumb_target)],
                capture_output=True, text=True,
            )
            if r.returncode == 0 and thumb_target.exists():
                thumb_webp_raw.unlink(missing_ok=True)
                _log(f"cook download: converted thumbnail -> {thumb_target.name}")
            else:
                _log(f"cook download: WARN webp->jpg conversion failed, keeping webp")

    # --- Phase 4b: write source.json from the probed info ---
    # We write it ourselves from the probe result rather than relying on
    # yt-dlp's print_to_file (whose %(all)j template broke on newer versions,
    # silently writing a 3-byte "NA"). The probe `info` dict is the same data.
    import json as _json
    json_path.write_text(_json.dumps(info, ensure_ascii=False, indent=2, default=str),
                         encoding="utf-8")
    _log(f"cook download: wrote source.json ({json_path.stat().st_size} bytes)")

    # --- Phase 5: verify ---
    raw_mp4 = raw_dir / f"{name}.raw.mp4"
    if not raw_mp4.exists():
        _die(f"expected {raw_mp4} but it doesn't exist", {
            "output_root": str(output_root), "name": name})

    duration = _ffprobe_duration(raw_mp4)
    if duration <= 0:
        _die(f"ffprobe reports duration <= 0 for {raw_mp4}")

    # --- Phase 5b: spot-check the cargo ---
    # yt-dlp picks among possibly dozens of streams (auto-dubbed sources carry
    # 20+ audio-language variants per resolution); its sort prefers the
    # original track, but nothing asserted what actually landed. Probe the
    # file and warn on mismatches — codec/resolution/fps/bitrate are facts
    # for the record, the language check is the one that saves a 14h pipeline
    # from transcribing a dub track.
    try:
        cargo_probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,width,height,avg_frame_rate,bit_rate"
             ":stream_tags=language",
             "-of", "json", str(raw_mp4)],
            capture_output=True, text=True)
        pdata = json.loads(cargo_probe.stdout or "{}")
        vstream = next((s for s in pdata.get("streams", [])
                        if s.get("codec_type") == "video"), {})
        astream = next((s for s in pdata.get("streams", [])
                        if s.get("codec_type") == "audio"), {})
        cargo = {
            "width": vstream.get("width"), "height": vstream.get("height"),
            "fps": vstream.get("avg_frame_rate"),
            "video_codec": vstream.get("codec_name"),
            "video_bitrate": vstream.get("bit_rate"),
            "audio_codec": astream.get("codec_name"),
            "audio_language": (astream.get("tags") or {}).get("language"),
        }
    except Exception as e:
        cargo = {"probe_error": str(e)}
    cargo_warnings = []
    height = cargo.get("height")
    if args.quality is not None and isinstance(height, int) and height > args.quality + 1:
        cargo_warnings.append(
            f"downloaded height {height} exceeds requested cap {args.quality}")
    orig_lang = (info.get("language") or "").split("-")[0].lower()
    got_lang = (cargo.get("audio_language") or "").split("-")[0].lower()
    # merging into mp4 drops the audio language tag ('und'); when the pinned
    # itag already proves the original-language track, an absent tag is not
    # evidence of a dub — only a contradicting tag still warns
    pinned_native_audio = bool(
        selection and selection["audio"]
        and (selection["audio"].get("language") or "").split("-")[0].lower()
        == orig_lang)
    if (orig_lang and got_lang and got_lang != orig_lang
            and not (pinned_native_audio and got_lang in ("", "und"))):
        cargo_warnings.append(
            f"audio language '{got_lang}' != original '{orig_lang}' — "
            "a dub track may have been grabbed instead of the original")
    # the selection was pinned to itags, so a codec mismatch means yt-dlp
    # ignored or re-resolved the spec — flag it loudly
    if selection:
        landed = _codec_family(cargo.get("video_codec"))
        if landed != "none" and landed != selection["video"]["codec_family"]:
            cargo_warnings.append(
                f"landed video codec '{cargo.get('video_codec')}' != selected "
                f"'{selection['video']['codec_family']}' (wanted itag "
                f"{selection['video']['format_id']})")
    if cargo_warnings:
        for w in cargo_warnings:
            _log(f"cook download: WARNING {w}")

    # --- Phase 5c: record the landed cargo in source.json ---
    # Mechanizes the by-hand codec check: downstream stages (and post-mortems)
    # read what actually landed from the same file they already parse.
    info["cargo"] = cargo
    info["selected_formats"] = selection
    json_path.write_text(_json.dumps(info, ensure_ascii=False, indent=2,
                                     default=str), encoding="utf-8")
    _log("cook download: recorded cargo + format selection in source.json")

    files = []
    for p in raw_dir.iterdir():
        if p.is_file():
            files.append(str(p.relative_to(output_root)))

    _emit_json({
        "ok": True,
        "output_root": str(output_root),
        "name": name,
        "author": author,
        "video_name": video_name,
        "title": title,
        "uploader": uploader,
        "duration": duration,
        "files": files,
        "thumbnail_renamed": thumb_target.exists(),
        "source_json_present": json_path.exists(),
        "cookie_source": probe_opts.get("cookiefile")
                         or probe_opts.get("cookiesfrombrowser", (None,))[0],
        "format_selection": selection,
        "cargo": cargo,
        "cargo_warnings": cargo_warnings,
    })
    if cargo_warnings:
        print("COOK-RESULT: OK with warnings — " + "; ".join(cargo_warnings),
              file=sys.stderr, flush=True)


# Windows MAX_PATH (260 chars) headroom: the stem appears twice per path —
# once as the video dir name, once in every raw/ filename — and yt-dlp's
# fragment downloads append long suffixes (.raw.fhls-audio-128000-Audio.mp4
# .part-FragNNNN.part). Auto-derived stems are capped; a truncated stem gets
# a 5-char hash tail so distinct long titles stay distinct.
_MAX_STEM = 48


def _slugify(s: str) -> str:
    """Lowercase, keep alnum, replace runs of separators with a single dash.

    Result is capped at _MAX_STEM chars; when capping drops characters, the
    tail is replaced with a short sha1 of the full slug (deterministic — the
    same title always maps to the same name)."""
    s = s.lower().strip()
    s = re.sub(r"[^\w\s-]", "", s)         # drop punctuation (unicode-aware)
    s = re.sub(r"[\s_-]+", "-", s)          # collapse separators
    s = s.strip("-") or "video"
    if len(s) > _MAX_STEM:
        digest = hashlib.sha1(s.encode("utf-8")).hexdigest()[:5]
        s = s[: _MAX_STEM - 6].rstrip("-") + "-" + digest
    return s


# Download format selection.
#
# yt-dlp's default sort ("bestvideo") prefers the newest codec, which on
# YouTube means av01 — and av01 streams at the same resolution run at HALF
# the bitrate of the vp9 encodes (1080p: av01 255k vs vp9 509k, confirmed
# four times in production runs). Within the target resolution cook ranks
# candidates by (codec family vp9 > h264 > av01, bitrate) and downloads with
# an explicit `-f <video_itag>+<audio_itag>` so there is no ambiguity about
# what lands on disk.

# codec family -> rank; higher wins. Families not listed rank below av01 and
# fall back to pure bitrate order.
_CODEC_RANK = {"vp9": 3, "h264": 2, "av01": 1}


def _codec_family(vcodec: str | None) -> str:
    """Normalize a yt-dlp/ffprobe codec string to a family name.

    Handles both flavors seen in the wild: yt-dlp's container-level tags
    ('avc1.640028', 'av01.0.08M.08', 'vp09.00.10.08') and ffprobe's
    stream-level names ('h264', 'av01', 'vp9')."""
    v = (vcodec or "").lower()
    if v.startswith(("vp9", "vp09")):
        return "vp9"
    if v.startswith(("avc1", "h264")):
        return "h264"
    if v.startswith(("av01", "av1")):
        return "av01"
    return v.split(".")[0] if v else "none"


def _select_best_formats(formats: list[dict],
                         quality: int | None = None,
                         language: str | None = None) -> dict | None:
    """Pick the best video+audio streams from a yt-dlp format list.

    Policy (see spec 2026-10-reflux, ticket 03):
    - video: restrict to height <= quality (when given), take the tallest
      remaining resolution as the target, then rank within that resolution by
      (codec family vp9 > h264 > av01, bitrate descending).
    - audio: audio-only streams of the original language (prefix match on the
      language field), highest bitrate; ties prefer the non-DRC variant.
    - a muxed pick (video stream that already carries audio) is used alone.

    Returns a selection dict with 'format_spec' plus video/audio detail rows
    (suitable for logging, the emitted JSON, and cargo cross-checks), or None
    when the table has nothing selectable — the caller then falls back to the
    legacy yt-dlp format spec.
    """
    def _bitrate(f: dict) -> float:
        return f.get("tbr") or f.get("vbr") or 0

    # --- video candidates: any stream that carries video ---
    video = [f for f in formats
             if (f.get("vcodec") or "none") != "none"
             and isinstance(f.get("height"), int) and f["height"] > 0]
    if quality is not None:
        video = [f for f in video if f["height"] <= quality]
    if not video:
        return None
    target_h = max(f["height"] for f in video)
    shortlist = [f for f in video if f["height"] == target_h]
    # sort by (codec rank desc, bitrate desc); stable order breaks any
    # remaining tie deterministically (yt-dlp lists formats stably)
    ranked = sorted(shortlist, key=lambda f: (
        -_CODEC_RANK.get(_codec_family(f.get("vcodec")), 0), -_bitrate(f)))
    vpick = ranked[0]

    # --- audio candidates: audio-ONLY streams (muxed handled below) ---
    audio_only = [f for f in formats
                  if (f.get("acodec") or "none") != "none"
                  and (f.get("vcodec") or "none") == "none"]
    orig_prefix = (language or "").split("-")[0].lower()
    if orig_prefix:
        native = [f for f in audio_only
                  if (f.get("language") or "").lower().startswith(orig_prefix)]
        if native:  # prefix matched nothing -> keep all rather than guess
            audio_only = native
    apick = None
    if audio_only:
        apick = sorted(audio_only, key=lambda f: (
            -(f.get("abr") or f.get("tbr") or 0),
            1 if "-drc" in (f.get("format_id") or "") else 0))[0]

    vrow = {"format_id": vpick.get("format_id"),
            "vcodec": vpick.get("vcodec"),
            "codec_family": _codec_family(vpick.get("vcodec")),
            "height": vpick.get("height"),
            "bitrate": _bitrate(vpick)}
    if (vpick.get("acodec") or "none") != "none":
        # muxed stream carries its own audio — use it alone
        return {"format_spec": str(vpick.get("format_id")), "video": vrow,
                "audio": None}
    if apick is None:
        return None  # video-only source without pairable audio -> legacy spec
    arow = {"format_id": apick.get("format_id"),
            "acodec": apick.get("acodec"),
            "bitrate": apick.get("abr") or apick.get("tbr"),
            "language": apick.get("language")}
    return {"format_spec": f"{vpick.get('format_id')}+{apick.get('format_id')}",
            "video": vrow, "audio": arow}


def _negotiate_cookie(url: str, user_specified: str | None) -> str | None:
    """Find a working --cookies-from-browser value. Tries the user-specified
    browser first (if any), then firefox/chrome/edge/brave in order. Returns
    the first browser whose -F returns real video formats, or None."""
    try:
        import yt_dlp
    except ImportError:
        return None

    candidates = [user_specified] if user_specified else []
    candidates += [b for b in _COOKIE_BROWSER_ORDER if b not in candidates]

    for browser in candidates:
        if not browser:
            continue
        # verify this browser's profile actually exists on Windows before trying
        if sys.platform == "win32" and not _browser_profile_exists(browser):
            _log(f"cook download: skipping {browser} (no profile found)")
            continue
        _log(f"cook download: trying cookies from {browser}")
        opts = {
            "quiet": True, "no_warnings": True, "skip_download": True,
            "cookiesfrombrowser": (browser,),
            "js_runtimes": {"node": {}}, "remote_components": "ejs:github",
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            # if we got here without exception, the cookies worked
            if info and info.get("formats"):
                _log(f"cook download: {browser} cookies work")
                return browser
        except Exception:
            continue
    return None


def _browser_profile_exists(browser: str) -> bool:
    """Quick check whether a browser's profile dir exists on Windows,
    to skip browsers that aren't installed."""
    env_local = os.environ.get("LOCALAPPDATA", "")
    env_appdata = os.environ.get("APPDATA", "")
    paths = {
        "firefox": [Path(env_appdata) / "Mozilla" / "Firefox" / "Profiles"],
        "chrome": [Path(env_local) / "Google" / "Chrome" / "User Data"],
        "edge": [Path(env_local) / "Microsoft" / "Edge" / "User Data"],
        "brave": [Path(env_local) / "BraveSoftware" / "Brave-Browser" / "User Data"],
    }.get(browser, [])
    return any(p.exists() for p in paths)


# ============================================================================
# Subcommand: extract
# ============================================================================

def cmd_extract(args: argparse.Namespace) -> None:
    """Extract 16kHz mono WAV from the raw mp4."""
    _require_ffmpeg()
    root = _video_dir(args.output_root)
    raw_mp4 = _raw(root, args.name, ".raw.mp4")
    wav = _transcript(root, args.name, ".audio.wav")
    wav.parent.mkdir(parents=True, exist_ok=True)

    if not raw_mp4.exists():
        _die(f"raw video not found: {raw_mp4}")

    _log(f"cook extract: {raw_mp4.name} -> {wav.name}")
    cmd = ["ffmpeg", "-y", "-i", str(raw_mp4), "-vn", "-ac", "1",
           "-ar", "16000", "-c:a", "pcm_s16le", str(wav)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 or not wav.exists() or wav.stat().st_size == 0:
        _die(f"ffmpeg extract failed: {r.stderr[-500:]}", {"wav": str(wav)})

    _emit_json({"ok": True, "wav": str(wav.relative_to(root)),
                "size": wav.stat().st_size})


# ============================================================================
# Subcommand: transcribe
# ============================================================================

def cmd_transcribe(args: argparse.Namespace) -> None:
    """Run whisperX transcription. Auto-detects CUDA to pick device+compute.
    Detaches so it survives shell timeouts; agent polls the log file."""
    root = _video_dir(args.output_root)
    wav = _transcript(root, args.name, ".audio.wav")
    srt = _transcript(root, args.name, ".en.srt")
    srt.parent.mkdir(parents=True, exist_ok=True)

    if not wav.exists():
        _die(f"audio not found: {wav}. Run 'cook extract' first.")

    # decide device + compute_type
    if args.compute == "auto":
        device, compute = _detect_device_compute()
    else:
        # user pinned compute; device follows
        device = "cuda" if args.compute == "float16" else "cpu"
        compute = args.compute

    model = args.model
    language = args.language
    _log(f"cook transcribe: model={model} device={device} compute={compute} lang={language}")

    # build the inner command — run the PACKAGED stages/subtitle/transcribe.py
    # in a child python (sys.executable) with the resolved device/compute, so
    # detachment is uniform across platforms and the transcribe logic lives in
    # exactly one place inside the distribution (2026-10 consolidation).
    # Positional contract of transcribe.py:
    #   <input> <output.srt> [model_size] [compute_type] [language] [device]
    inner_cmd = [
        sys.executable, str(_stage_script("subtitle", "transcribe.py")),
        str(wav), str(srt), model, compute, language, device,
    ]
    log_file = _transcript(root, args.name, ".transcribe.log")
    err_file = _transcript(root, args.name, ".transcribe.err.log")
    detach = getattr(args, "detach", False)

    if detach:
        pid = _run_long_task(inner_cmd, cwd=root, log_file=log_file,
                             err_file=err_file, detach=True)["pid"]
        _log(f"cook transcribe: detached PID={pid}, log={log_file.name}")
        _log("cook transcribe: this is the slow step (CPU large-v3 runs ~0.5-0.7x realtime)")
        _emit_json({
            "ok": True, "detached": True, "pid": pid,
            "device": device, "compute": compute, "model": model, "language": language,
            "log": str(log_file.relative_to(root)),
            "err_log": str(err_file.relative_to(root)),
            "output_srt": str(srt.relative_to(root)),
            "done_marker": "[transcribe] done.",
        })
        return

    _log(f"cook transcribe: foreground, log={log_file.name}")
    _log("cook transcribe: this is the slow step (CPU large-v3 runs ~0.5-0.7x realtime)")
    res = _run_long_task(inner_cmd, cwd=root, log_file=log_file, err_file=err_file)
    _emit_json({
        "ok": res["ok"], "detached": False, "returncode": res["returncode"],
        "device": device, "compute": compute, "model": model, "language": language,
        "log": str(log_file.relative_to(root)),
        "err_log": str(err_file.relative_to(root)),
        "output_srt": str(srt.relative_to(root)),
        "done_marker": "[transcribe] done.",
    })
    if not res["ok"]:
        _die(f"transcribe failed (exit {res['returncode']}); see {err_file}")


# The inline transcribe script this command used to exec was removed in the
# 2026-10 consolidation: cook now runs the packaged stages/subtitle/
# transcribe.py (same whisperX flow, same "[transcribe] done." marker) via
# sys.executable, so the logic exists in exactly one place.


def _detect_device_compute() -> tuple[str, str]:
    """Return (device, compute_type). CUDA -> (cuda, float16), else (cpu, float32)."""
    try:
        import torch
        if torch.cuda.is_available():
            return ("cuda", "float16")
    except ImportError:
        pass
    return ("cpu", "float32")


# ============================================================================
# Subcommand: subtitles — shorten + merge-short + biliteral + ass + cloud-srt
# ============================================================================

def _wlen(s: str) -> int:
    """Display width: CJK/full-width = 2, ASCII = 1 (mirrors subtitles.wlen)."""
    return sum(2 if ord(c) > 127 else 1 for c in s)


def _length_issues(zh_cues, en_cues):
    """Length-gate the merged SRTs in DISPLAY WIDTH units, matching what
    shorten/merge-short actually split by. Char counts false-positived on
    mixed zh+en lines (an English course name inflates the char count at
    half the width) and on EN cues that wrap fine at 2 lines. Thresholds
    mirror the pipeline's own ceilings incl. shorten's x1.15 mild-overrun
    exemption: zh 56x1.15=64, en 160x1.15=184 — a legal-but-exempt cue
    must not surface as an unfixable issue."""
    issues = []
    for cues, limit, label in [(zh_cues, 64, "zh"), (en_cues, 184, "en")]:
        over = [body for _, body in cues if _wlen(body) > limit]
        if over:
            issues.append(f"{label}.srt has {len(over)} cues over {limit} display-width units")
    return issues


def cmd_subtitles(args: argparse.Namespace) -> None:
    """Run the full subtitle-processing pipeline in one shot, including
    producing cloud-srt/ by COPYING the per-language merged SRTs (NOT by
    splitting the bilingual SRT — split has a known bug where union-mode
    bilingual SRTs leak single-language cues into the wrong output)."""
    root = _video_dir(args.output_root)
    name = args.name
    tdir = root / "transcript"
    sdir = root / "subtitle"
    sdir.mkdir(parents=True, exist_ok=True)

    en_srt = tdir / f"{name}.en.srt"
    zh_srt = tdir / f"{name}.zh.srt"
    if not en_srt.exists() or not zh_srt.exists():
        _die(f"need both {en_srt.name} and {zh_srt.name} to exist")

    # import the packaged subtitles module (stages/subtitle/subtitles.py)
    subs = _import_subtitles_module()

    # Step 4a: shorten both languages (split long cues into single-line cues)
    en_short = tdir / f"{name}.en.short.srt"
    zh_short = tdir / f"{name}.zh.short.srt"
    _run_subs(subs, ["shorten", str(en_srt), str(en_short), "--lang", "en"])
    _run_subs(subs, ["shorten", str(zh_srt), str(zh_short), "--lang", "zh", "--max-zh", "56"])

    # Step 4b: merge-short both (zh uses width-aware max-len)
    en_merged = tdir / f"{name}.en.merged.srt"
    zh_merged = tdir / f"{name}.zh.merged.srt"
    _run_subs(subs, ["merge-short", str(en_short), str(en_merged),
                     "--min-dur", "1.2", "--max-len", "160", "--lang", "en"])
    _run_subs(subs, ["merge-short", str(zh_short), str(zh_merged),
                     "--min-dur", "1.2", "--max-len", "56", "--lang", "zh"])

    # Step 4c: biliteral merge
    bilingual = sdir / f"{name}.bilingual.srt"
    _run_subs(subs, ["biliteral", str(en_merged), str(zh_merged), str(bilingual)])

    # Step 4d: ASS (overlay and/or bottom-bar) — \N wrapping handles overflow
    ass_files = []
    overlay_ass = sdir / f"{name}.bilingual.ass"
    _run_subs(subs, ["ass", str(bilingual), str(overlay_ass)])
    ass_files.append(str(overlay_ass.relative_to(root)))

    bar_ass = None
    if args.mode == "bottom-bar":
        bar_ass = sdir / f"{name}.bilingual.bar.ass"
        _run_subs(subs, ["ass", str(bilingual), str(bar_ass),
                         "--bottom-bar", str(args.bar_px)])
        ass_files.append(str(bar_ass.relative_to(root)))

    # Step 4e: cloud-srt — copy the merged single-language files, do NOT split.
    # This is the fix for B3 (splitting union-mode bilingual SRTs leaks cues
    # across languages).
    cloud_dir = root / "cloud-srt"
    cloud_dir.mkdir(parents=True, exist_ok=True)
    cloud_zh = cloud_dir / "zh.srt"
    cloud_en = cloud_dir / "en.srt"
    shutil.copyfile(zh_merged, cloud_zh)
    shutil.copyfile(en_merged, cloud_en)
    _log(f"cook subtitles: cloud-srt copied from merged (zh={zh_merged.name}, en={en_merged.name})")

    # length-check the produced files via the shared width-based gate
    issues = _length_issues(_read_srt_cues(cloud_zh), _read_srt_cues(cloud_en))

    _emit_json({
        "ok": True,
        "bilingual_srt": str(bilingual.relative_to(root)),
        "ass_files": ass_files,
        "cloud_srt": {
            "zh": str(cloud_zh.relative_to(root)),
            "en": str(cloud_en.relative_to(root)),
            "zh_cues": len(_read_srt_cues(cloud_zh)),
            "en_cues": len(_read_srt_cues(cloud_en)),
        },
        "length_issues": issues,
    })


def _stage_script(stage: str, script: str) -> Path:
    """Resolve a stage script shipped inside the video-cook distribution.

    Stage scripts live in the stages/<stage>/ package that ships with cook
    itself (the 2026-10 consolidation: deterministic scripts are owned by
    the cook repo, NOT by installed skill copies — installed copies drifted
    out of sync with the cook version driving them). Resolution order:

    1. The stages/ tree next to cook.py — covers source checkouts and
       normal wheel installs (both unpack cook.py and stages/ side by side
       in site-packages), regardless of the caller's cwd.
    2. importlib.resources on the stages.<stage> package — covers exotic
       install layouts where the package is not a plain directory next to
       cook.py.

    A miss is an installation problem (pip install --force-reinstall
    video-cook), so it dies with that remedy rather than falling back to
    any installed-skill location.
    """
    rel = Path("stages") / stage / script
    here = Path(__file__).resolve().parent / rel
    if here.is_file():
        return here
    try:
        from importlib.resources import files
        candidate = Path(str(files(f"stages.{stage}"))) / script
        if candidate.is_file():
            return candidate
    except (ModuleNotFoundError, TypeError, FileNotFoundError):
        pass
    _die(
        f"stage script missing from the video-cook installation: {rel}. "
        "The scripts ship inside the cook package — no skill install is "
        "needed or consulted. Reinstall: pip install --force-reinstall "
        "video-cook.",
        obj={"stage": stage, "script": script},
    )


def _import_stage_module(stage: str, script: str, modname: str):
    """Import a stage module shipped in the cook distribution, in-process.

    Used for stage logic whose deps are light enough to live in cook's own
    python (subtitles.py: jieba, lazily; measure_rate.py: soundfile+numpy) —
    unlike the dub synth/assemble stages, which run as subprocesses under
    --python because indextts/demucs need their own venv."""
    path = _stage_script(stage, script)
    import importlib.util
    spec = importlib.util.spec_from_file_location(modname, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _import_subtitles_module():
    """Import the packaged subtitles module (stages/subtitle/subtitles.py).

    The module's only third-party dep (jieba, for word-boundary cutting in
    shorten) is optional and imported lazily — the module degrades with a
    stderr warning when it is absent — so in-process loading via importlib
    works everywhere cook itself runs."""
    return _import_stage_module("subtitle", "subtitles.py",
                                "cook_stages_subtitle")


def _run_subs(mod, argv: list[str]) -> None:
    """Invoke the subtitles module's main with a synthetic argv.

    The stage script prints human-readable progress lines ([shorten] ...,
    [biliteral] ...) to ITS stdout. cook's contract is a pure-JSON stdout,
    so those lines are re-routed to stderr while the module runs."""
    import contextlib
    old = sys.argv
    sys.argv = ["subtitles.py"] + argv
    try:
        with contextlib.redirect_stdout(sys.stderr):
            mod.main()
    finally:
        sys.argv = old


def _run_stage_argv(mod, argv: list[str], stage: str) -> None:
    """Invoke a packaged stage module's main() with a synthetic argv (the
    _run_subs mechanism, generalized beyond subtitles), keeping cook's
    stdout pure-JSON: the stage's human-readable prints go to stderr, and a
    stage-level refusal (sys.exit "message", e.g. make_zh_dub_srt's line
    count mismatch) becomes cook's _die JSON error instead of a bare exit."""
    try:
        _run_subs(mod, argv)
    except SystemExit as e:
        if e.code not in (0, None):
            _die(str(e.code), obj={"stage": stage})


def _import_full_dub_module():
    """Import the packaged dub stage module (stages/dub/full_dub.py) for its
    pure helpers (synth_bands — the multi-worker band split). The module
    level is stdlib-only; the heavy deps (torch, indextts) load inside the
    stage functions and are never touched by this import, so in-process
    loading works everywhere cook itself runs."""
    import importlib.util
    path = _stage_script("dub", "full_dub.py")
    spec = importlib.util.spec_from_file_location("cook_stages_dub_full", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _count_dub_cues(root: Path) -> int:
    """Cue count for band splitting = non-empty lines in
    transcript/translations_dub.txt, counted exactly the way full_dub's
    load_cues counts them (lines with truthy strip())."""
    zh = root / "transcript" / "translations_dub.txt"
    with open(zh, encoding="utf-8") as f:
        return sum(1 for line in f if line.strip())


# ----------------------------------------------------------------------------
# Dub stage prerequisites.
#
# A single source-of-truth mapping from stage name to the files that must
# exist (and be non-empty) before that stage's subprocess is launched. Each
# prerequisite carries a 'produces' hint naming the command the operator
# should rerun to generate it, so the _die message is actionable.
#
# The check fires at entry to _run_dub_stage, before any subprocess (including
# the detached path) is spawned — so no IndexTTS2/demucs/ffmpeg work begins on
# a run that would die partway through.
#
# Special case: assemble's prerequisite is a DIRECTORY that must contain at
# least one .wav (the synthesized segments). That is expressed with kind="dir_glob".
# ----------------------------------------------------------------------------

def _dub_prereqs(root) -> dict:
    """Return the stage -> prerequisites mapping. Built fresh each call so the
    paths derive from the (resolved) video root passed to the check.

    Two-voice runs (dubbed/_reference/speakers.txt) satisfy the reference
    requirement with ref_<SPK>.wav per speaker instead of a placeholder
    ref.wav the stage would never read (E2E finding, 2026-11: the
    unconditional ref.wav check blocked a speakers.txt-only run)."""
    ref_dir = root / "dubbed" / "_reference"
    if (ref_dir / "speakers.txt").is_file():
        labels = [l.strip() for l in
                  (ref_dir / "speakers.txt").read_text(encoding="utf-8")
                  .splitlines() if l.strip()]
        ref_reqs = [
            {"rel": f"dubbed/_reference/ref_{s}.wav", "kind": "file",
             "produces": "the dub-prep reference step (per speakers.txt)"}
            for s in sorted(set(labels))]
    else:
        ref_reqs = [
            {"rel": "dubbed/_reference/ref.wav", "kind": "file",
             "produces": "cook dub separate + the dub-prep step"}]
    return {
        "synth": [
            {"rel": "transcript/translations_dub.txt", "kind": "file",
             "produces": "cook dub verify / the upstream dub-prep step"},
            *ref_reqs,
        ],
        "assemble": [
            {"rel": "dubbed/_full/_segments/", "kind": "dir_glob", "glob": "*.wav",
             "produces": "cook dub synth"},
        ],
        "retime": [
            {"rel": "dubbed/_full/dubbing.srt", "kind": "file",
             "produces": "cook dub assemble"},
            {"rel": "dubbed/_full/dubbing.bilingual.srt", "kind": "file",
             "produces": "cook dub assemble"},
            {"rel": "dubbed/_full/_audio_pad/", "kind": "dir_glob",
             "glob": "cue_*.wav", "produces": "cook dub assemble"},
        ],
    }


def _check_dub_stage_prerequisites(stage: str, root: Path, name: str) -> None:
    """Verify all prerequisite files for a dub stage exist and are non-empty.
    Calls _die with a clear, actionable message on the first missing/empty
    one. No-op for stages with no prerequisites in the mapping."""
    prereqs = _dub_prereqs(root).get(stage)
    if not prereqs:
        return
    for spec in prereqs:
        rel = spec["rel"]
        path = root / rel
        kind = spec["kind"]
        ok = False
        if kind == "file":
            ok = path.is_file() and path.stat().st_size > 0
        elif kind == "dir_glob":
            # directory must exist AND contain at least one file matching glob
            if path.is_dir():
                ok = any(path.glob(spec.get("glob", "*")))
        if not ok:
            produces = spec.get("produces", "the upstream dub step")
            _die(
                f"missing {rel} — run {produces}",
                {"stage": stage, "missing": rel, "produces": produces},
            )


def _run_dub_stage(stage: str, output_root: str, name: str,
                   python: str | None = None, detach: bool = False,
                   log_name: str | None = None, extra_args: list[str] | None = None,
                   workers: int = 1, stagger: float = 0.0,
                   script: str = "full_dub.py",
                   merge_report: str | None = None) -> None:
    """Run one full_dub.py stage as a subprocess under the chosen interpreter.

    This is the fix for the IndexTTS2 environment split: full_dub.py needs
    `from indextts import ...`, but indextts lives in a separate venv that
    cook's own Python cannot import. The old code exec'd full_dub.py in-process,
    which failed with ModuleNotFoundError on every stage. By launching a
    subprocess with `--python <venv>/python`, the stage runs in an interpreter
    that CAN import indextts, demucs, and torch.

    synth/assemble are both routed through here so a single
    `cook dub full --python <venv>` runs the whole pipeline in one environment.

    Before launching the subprocess, the stage-to-prerequisites mapping is
    consulted; if any required input file is missing or zero bytes, the stage
    dies with a clear message naming the file and the command that produces it.
    This fires before any subprocess launch (including the detached path), so
    no IndexTTS2/demucs/ffmpeg work begins on a doomed run.

    Multi-worker synth (ticket 10): workers > 1 spawns N-1 band workers
    (synth-worker, descending cue order, self-staggered k*S seconds) before
    the unchanged supervisor subprocess runs in the foreground; exit codes
    aggregate — any non-zero (supervisor or worker) fails the stage.

    merge_report (ticket 09): a JSON file path RELATIVE to the video root
    that the stage writes while running (e.g. the assemble retime marker).
    When the stage finished OK and the file exists, its retime state is
    merged into the emitted payload — the stdout stays a single JSON
    document carrying the stage's own report.
    """
    if workers < 1:
        _die(f"--workers must be >= 1 (got {workers})",
             obj={"stage": stage, "workers": workers})
    if stagger < 0:
        _die(f"--stagger must be >= 0 seconds (got {stagger})",
             obj={"stage": stage, "stagger": stagger})
    if workers > 1 and detach:
        _die(
            "cook dub synth --workers N does not support --detach: cook must "
            "stay in the foreground to wait for the N-1 band workers and "
            "aggregate their exit codes. Run foreground (an outer task "
            "manager can supervise cook itself), or use --workers 1 --detach.",
            obj={"stage": stage, "flag": "--detach", "workers": workers})

    root = _video_dir(output_root)
    _check_dub_stage_prerequisites(stage, root, name)

    # package-internal stage script (2026-10 consolidation: the script
    # ships with cook, so it can never be an older copy than the CLI
    # driving it — the --keep-subs version probe died with this change)
    script_path = _stage_script("dub", script)
    py_bin = python or sys.executable
    log_file = root / "dubbed" / (log_name or f"{stage}.log")
    err_file = root / "dubbed" / (log_name or f"{stage}.log").replace(".log", ".err.log")
    log_file.parent.mkdir(parents=True, exist_ok=True)

    cmd = [py_bin, str(script_path), stage, str(root), name] + (extra_args or [])
    label = f"cook dub {stage}"
    _log(f"{label}: stage={stage} python={py_bin} ({'detached' if detach else 'foreground'})")

    if detach:
        pid = _run_long_task(cmd, cwd=root, log_file=log_file,
                             err_file=err_file, detach=True)["pid"]
        # full_dub numbers its stages (Stage 1=synth, 2=assemble) — the marker
        # must quote the literal the log actually prints ("Stage 1 DONE:
        # N cues synthesized"), or a poller waits forever on a string that
        # never appears.
        _STAGE_NUM = {"synth": 1, "assemble": 2}
        _emit_json({
            "ok": True, "detached": True, "pid": pid, "stage": stage,
            "python": py_bin,
            "log": str(log_file.relative_to(root)),
            "err_log": str(err_file.relative_to(root)),
            "done_marker": f"Stage {_STAGE_NUM[stage]} DONE",
        })
        return

    # ---- multi-worker fan-out (synth only; workers==1 skips this block) ----
    spawned: list[dict] = []
    if stage == "synth" and workers > 1:
        total_cues = _count_dub_cues(root)
        bands = _import_full_dub_module().synth_bands(total_cues, workers - 1)
        _log(f"{label}: {len(bands)} worker band(s) over {total_cues} cues "
             f"(supervisor scans all cues ascending; workers descend, "
             f"stagger={stagger}s)")
        for k, (band_lo, band_hi) in enumerate(bands, start=1):
            wlog = root / "dubbed" / f"synth.worker{k}.log"
            werr = root / "dubbed" / f"synth.worker{k}.err.log"
            wcmd = [py_bin, str(script_path), "synth-worker", str(root), name,
                    "--lo", str(band_lo), "--hi", str(band_hi),
                    "--stagger", str(k * stagger)]
            _log(f"{label}: worker {k}/{len(bands)} band {band_lo}-{band_hi} "
                 f"stagger {k * stagger}s -> {wlog.name}")
            # stdout/stderr handles are duplicated into the child at Popen
            # time, so closing ours right after is safe on every platform
            with open(wlog, "w", encoding="utf-8") as lf, \
                 open(werr, "w", encoding="utf-8") as ef:
                proc = subprocess.Popen(wcmd, cwd=str(root), stdout=lf,
                                        stderr=ef, stdin=subprocess.DEVNULL)
            spawned.append({"k": k, "lo": band_lo, "hi": band_hi,
                            "proc": proc, "log": wlog, "err_log": werr})

    res = _run_long_task(cmd, cwd=root, log_file=log_file, err_file=err_file)

    # ---- join the workers and aggregate exit codes (any non-zero fails) ----
    worker_rows = []
    for w in spawned:
        rc = w["proc"].wait()
        worker_rows.append({
            "worker": w["k"], "band": [w["lo"], w["hi"]],
            "returncode": rc,
            "log": str(w["log"].relative_to(root)),
            "err_log": str(w["err_log"].relative_to(root)),
        })
        if rc != 0:
            _log(f"{label}: worker {w['k']} (band {w['lo']}-{w['hi']}) exited {rc}")

    workers_ok = all(r["returncode"] == 0 for r in worker_rows)
    ok = res["ok"] and workers_ok
    aggregate_rc = res["returncode"] if res["returncode"] != 0 else next(
        (r["returncode"] for r in worker_rows if r["returncode"] != 0), 0)
    payload = {
        "ok": ok, "detached": False, "returncode": aggregate_rc,
        "stage": stage, "python": py_bin,
        "log": str(log_file.relative_to(root)),
        "err_log": str(err_file.relative_to(root)),
    }
    if worker_rows:
        payload["workers"] = worker_rows
    if merge_report is not None and ok:
        rp = root / merge_report
        if rp.is_file():
            try:
                rep = json.loads(rp.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                rep = None
            if rep and "retime" in rep:
                payload["retime"] = rep["retime"]
                if rep.get("reason"):
                    payload["retime_reason"] = rep["reason"]
    _emit_json(payload)
    if not ok:
        failing = "; ".join(
            f"worker {r['worker']} (band {r['band'][0]}-{r['band'][1]}): "
            f"see {r['err_log']}"
            for r in worker_rows if r["returncode"] != 0)
        detail = f"; {failing}" if failing else ""
        _die(f"dub {stage} failed (exit {aggregate_rc}); see {err_file}{detail}")


# ============================================================================
# Subcommand: burn
# ============================================================================

def cmd_burn(args: argparse.Namespace) -> None:
    """Burn subtitles into video via ffmpeg. Foreground by default
    (--detach opts out). Uses subprocess
    list-form (never shell=True) so backslashes and drive letters in Windows
    paths can't break the ass filter — this is the fix for B4."""
    _require_ffmpeg()
    root = _video_dir(args.output_root)
    name = args.name
    raw_mp4 = _raw(root, name, ".raw.mp4")
    cooked_dir = root / "cooked"
    cooked_dir.mkdir(parents=True, exist_ok=True)

    if args.mode == "bottom-bar":
        ass = _subtitle(root, name, ".bilingual.bar.ass")
        out = _cooked(root, name, ".cooked.bar.mp4")
        vf = f"pad=iw:ih+{args.bar_px}:color=black,ass={ass.name}"
        cwd = ass.parent  # run from subtitle/ so ass filter gets bare filename
    else:
        ass = _subtitle(root, name, ".bilingual.ass")
        out = _cooked(root, name, ".cooked.mp4")
        vf = f"ass={ass.name}"
        cwd = ass.parent

    if not raw_mp4.exists():
        _die(f"raw video not found: {raw_mp4}")
    if not ass.exists():
        _die(f"ASS not found: {ass}. Run 'cook subtitles' first.")

    # Bar-px geometry check (bottom-bar only). Geometry model (same as
    # full_dub step 2d): the bar ASS's coordinate system is 1920 x
    # (1080 + bar_play) and libass scales it per-axis onto the padded frame,
    # so a geometrically correct build has y-scale H/1080 — the real pad of
    # bar_px pixels equals round(bar_px * 1080 / H) in ASS units. The
    # expected PlayResY is therefore 1080 + that, with H probed from the
    # actual raw video (the old check hardcoded H=1080 and false-warned on
    # every non-1080p source, e.g. 4K burns of a dub-pipeline ASS). A probe
    # failure falls back to the 1080p assumption. Warn only — don't error —
    # so the operator can decide.
    #
    # Skipped in overlay mode (no bar geometry) and when the bar ASS is absent
    # (the clearer existence error above takes precedence).
    if args.mode == "bottom-bar":
        ass_play_res_y = _read_ass_playresy(ass)
        if ass_play_res_y is not None:
            frame_h = _probe_frame_height(raw_mp4)
            if frame_h is None:
                frame_h = 1080  # probe failed; legacy 1080p assumption
            bar_play = round(args.bar_px * 1080 / frame_h)
            expected = 1080 + bar_play
            if ass_play_res_y != expected:
                _log(
                    f"cook burn: WARN bar-px geometry mismatch — "
                    f"ASS PlayResY={ass_play_res_y} but burn expects {expected} "
                    f"(frame {frame_h}p: bar-px {args.bar_px}px is {bar_play} in "
                    f"ASS units, 1080 + {bar_play}). Subtitles may be "
                    f"mispositioned. Rerun 'cook subtitles --bar-px {bar_play}'."
                )

    cmd = [
        "ffmpeg", "-y", "-i", str(raw_mp4),
        "-vf", vf,
        "-c:v", "libx264", "-preset", "faster", "-crf", "20",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(out),
    ]
    log_file = cooked_dir / "burn.log"
    err_file = cooked_dir / "burn.err.log"
    detach = getattr(args, "detach", False)

    if detach:
        _log(f"cook burn: detaching ffmpeg (mode={args.mode})")
        pid = _run_long_task(cmd, cwd=cwd, log_file=log_file,
                             err_file=err_file, detach=True)["pid"]
        _emit_json({
            "ok": True, "detached": True, "pid": pid,
            "mode": args.mode,
            "output": str(out.relative_to(root)),
            "log": str(log_file.relative_to(root)),
            "err_log": str(err_file.relative_to(root)),
            "done_marker": "kb/s",
        })
        return

    _log(f"cook burn: foreground ffmpeg (mode={args.mode})")
    res = _run_long_task(cmd, cwd=cwd, log_file=log_file, err_file=err_file)
    _emit_json({
        "ok": res["ok"], "detached": False, "returncode": res["returncode"],
        "mode": args.mode,
        "output": str(out.relative_to(root)),
        "log": str(log_file.relative_to(root)),
        "err_log": str(err_file.relative_to(root)),
        "done_marker": "kb/s",
    })
    if not res["ok"]:
        _die(f"burn failed (exit {res['returncode']}); see {err_file}")


# ============================================================================
# Subcommand: cover
# ============================================================================

def cmd_cover(args: argparse.Namespace) -> None:
    """Place cover.jpg in cooked/. Prefers reusing the raw/ thumbnail from
    download; only re-fetches via yt-dlp if raw/ has no thumbnail."""
    root = _video_dir(args.output_root)
    name = args.name
    cooked_dir = root / "cooked"
    cooked_dir.mkdir(parents=True, exist_ok=True)
    target = cooked_dir / "cover.jpg"

    raw_jpg = _raw(root, name, ".jpg")
    if raw_jpg.exists():
        shutil.copyfile(raw_jpg, target)
        _log(f"cook cover: copied {raw_jpg.name} -> {target.name}")
    elif target.exists():
        _log(f"cook cover: {target.name} already exists, skipping")
    else:
        _die(f"no thumbnail at {raw_jpg} and no existing cover.jpg. "
             "Re-run 'cook download' or place a cover manually.")

    _emit_json({"ok": True, "cover": str(target.relative_to(root)),
                "size": target.stat().st_size})


# ============================================================================
# Subcommand: show-source — extract key fields from source.json
# ============================================================================

# The fields worth surfacing to the agent. yt-dlp's full info-dict is 1MB+
# with hundreds of fields most of which are internal (formats, thumbnails
# list, automatic_caps, etc). This is the curated subset that actually helps
# translation context (Step 3) and upload metadata (Step 6/7).
_SOURCE_FIELDS = [
    "title",              # original title — for upload.md titles + README header
    "uploader",           # author name — for "who is the author" in description
    "channel",            # channel name (often same as uploader, sometimes cleaner)
    "uploader_url",       # author's profile/page — for linking their repo/handle
    "webpage_url",        # source video URL — for README header + source links
    "duration",           # seconds — for README header
    "upload_date",        # YYYYMMDD — for README header
    "description",        # source description — KEY for translation context:
                          #   often contains video topic, chapter outline,
                          #   terminology, mentioned tools/people/projects.
                          #   Helps fix ASR proper-noun errors in Step 3.
    "tags",               # source tags — terminology hints
    "categories",         # source categories — topic context
]


def cmd_show_source(args: argparse.Namespace) -> None:
    """Extract the useful fields from raw/<name>.source.json and emit them
    as a small JSON object. The source.json written by `cook download` is
    yt-dlp's full info-dict (1MB+, hundreds of fields) — fine on disk, but
    reading it wholesale into agent context wastes budget. This subcommand
    surfaces just the fields translation (Step 3) and upload metadata
    (Step 6/7) actually consume.

    Exit 1 if source.json is missing (run `cook download` first)."""
    root = _video_dir(args.output_root)
    src = _raw(root, args.name, ".source.json")
    if not src.exists():
        _die(f"source.json not found: {src}. Run 'cook download' first.")

    try:
        info = json.loads(src.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        _die(f"source.json is not valid JSON: {e}")

    out = {"ok": True, "source_json": str(src.relative_to(root))}
    for field in _SOURCE_FIELDS:
        val = info.get(field)
        if val is not None:
            # trim absurdly long values (some descriptions are 10KB+)
            if isinstance(val, str) and len(val) > 5000 and not args.full:
                out[field] = val[:5000] + f"\n... [truncated, {len(val)} chars total, pass --full to see all]"
            else:
                out[field] = val
    _emit_json(out)


# ============================================================================
# Subcommand: verify-align — DP global alignment of en.srt vs translations.txt
# ============================================================================

def cmd_verify_align(args: argparse.Namespace) -> None:
    """Needleman-Wunsch style global alignment: maps each line of
    translations.txt to a cue in en.srt, allowing skips (missing translations)
    and extras (extra translation lines). Catches the two failure modes that
    pass-by-pass self-review can't: (a) one line of translation accidentally
    covering two English cues, (b) the whole translation drifting one cue off.

    Exit 0 = perfect alignment (no missing, no extra). Exit 1 = problems found.
    """
    root = _video_dir(args.output_root)
    name = args.name
    en_srt = _transcript(root, name, ".en.srt")
    # translations.txt lives at transcript/translations.txt (no name stem) —
    # it's a pure text file, one line per English cue, line N = cue N.
    trans_file = root / "transcript" / "translations.txt"
    if not en_srt.exists():
        _die(f"en.srt not found: {en_srt}")
    if not trans_file.exists():
        _die(f"translations.txt not found at {trans_file}")

    en_cues = _read_srt_cues(en_srt)
    trans_lines = [l.strip() for l in trans_file.read_text(encoding="utf-8").splitlines()
                   if l.strip() != "" or True]  # keep position; we'll filter below
    # strip trailing blanks
    while trans_lines and trans_lines[-1] == "":
        trans_lines.pop()

    alignment = _dp_align(en_cues, trans_lines)
    # missing: en cue index whose alignment entry has j=None
    missing = [i + 1 for i, j in alignment if j is None]
    # extra: translation index whose alignment entry has i=None
    extra = [j + 1 for i, j in alignment if i is None]

    report = {
        "ok": not missing and not extra,
        "en_cues": len(en_cues),
        "translation_lines": len(trans_lines),
        "missing_translations": missing,   # en cue numbers with no zh translation
        "extra_translations": extra,        # translation line numbers with no en cue
    }
    _emit_json(report)
    sys.exit(0 if report["ok"] else 1)


def _dp_align(en_cues: list[tuple[str, str]],
              trans_lines: list[str]) -> list[tuple[int | None, int | None]]:
    """Global alignment via DP. Returns list of (en_idx_or_None, trans_idx_or_None).

    Scoring blends two signals:
    - Token overlap (when both sides have ASCII tokens — the reliable signal)
    - Position proximity (fallback when one side is token-less, e.g. pure
      Chinese translation. Without this, DP can't tell *which* cue a token-less
      line maps to, and may report the missing point at the wrong index.)
    """
    def toks(s: str) -> set[str]:
        return {t.lower() for t in re.findall(r"[A-Za-z][A-Za-z0-9_./+-]{2,}", s)}

    en_toks = [toks(t) for _, t in en_cues]
    zh_toks = [toks(t) for t in trans_lines]
    NE, NZ = len(en_cues), len(trans_lines)

    def score(ei: int, zi: int) -> float:
        et = en_toks[ei]
        zt = zh_toks[zi]
        # token-based score (primary signal)
        if et and zt:
            union = et | zt
            tok_score = len(et & zt) / len(union) if union else 0.0
        elif not et and not zt:
            tok_score = 1.0  # both token-less: compatible, defer to position
        else:
            tok_score = 0.3  # one-sided: weak signal
        # position-proximity bonus (secondary signal, matters when tokens absent)
        # reward when trans line index is close to its "expected" position
        # (i.e., zi ~ ei when counts are similar)
        if NE > 0 and NZ > 0:
            expected_z = ei * NZ / NE
            dist = abs(zi - expected_z)
            pos_bonus = max(0.0, 0.3 - 0.1 * dist)  # up to +0.3, decays with distance
        else:
            pos_bonus = 0.0
        return tok_score + pos_bonus

    NEG_INF = float("-inf")
    # f[i][j] = best score aligning en[:i] with trans[:j]
    f = [[NEG_INF] * (NZ + 1) for _ in range(NE + 1)]
    bt = [[None] * (NZ + 1) for _ in range(NE + 1)]
    f[0][0] = 0.0
    for i in range(NE + 1):
        for j in range(NZ + 1):
            if i == 0 and j == 0:
                continue
            best = NEG_INF
            op = None
            if i > 0 and j > 0:
                s = f[i - 1][j - 1] + score(i - 1, j - 1)
                if s > best:
                    best, op = s, ("M", i - 1, j - 1)
            if i > 0:  # en cue with no translation (skip)
                s = f[i - 1][j] - 0.5
                if s > best:
                    best, op = s, ("E", i - 1, None)
            if j > 0:  # translation with no en cue (extra)
                s = f[i][j - 1] - 0.5
                if s > best:
                    best, op = s, ("Z", None, j - 1)
            f[i][j] = best
            bt[i][j] = op

    # backtrack
    i, j = NE, NZ
    path = []
    while i > 0 or j > 0:
        op = bt[i][j]
        if op is None:
            break
        kind, ei, zi = op
        path.append((ei, zi))
        if kind == "M":
            i, j = i - 1, j - 1
        elif kind == "E":
            i = i - 1
        else:
            j = j - 1
    path.reverse()
    return path


# ============================================================================
# Subcommand: verify-shipment — check the full release set exists
# ============================================================================

def cmd_verify_shipment(args: argparse.Namespace) -> None:
    """Verify the full release set is present for a cooked video. Optionally
    restrict to a stage (--stage download/transcript/subtitle/cooked/cloud-srt).

    Exit 0 = everything present. Exit 1 = something missing (agent should go
    back and produce it before reporting the pipeline done)."""
    root = _video_dir(args.output_root)
    name = args.name

    # the canonical release set — keep in sync with skill docs
    release_set: dict[str, list[Path]] = {
        "raw": [
            _raw(root, name, ".raw.mp4"),
            _raw(root, name, ".source.json"),
            _raw(root, name, ".jpg"),
        ],
        "transcript": [
            _transcript(root, name, ".audio.wav"),
            _transcript(root, name, ".en.srt"),
            _transcript(root, name, ".zh.srt"),
            _transcript(root, "", "") if False else root / "transcript" / "asr-fixes.md",
        ],
        "subtitle": [
            _subtitle(root, name, ".bilingual.srt"),
            # at least one ASS must exist (overlay or bar)
        ],
        "cloud-srt": [
            root / "cloud-srt" / "zh.srt",
            root / "cloud-srt" / "en.srt",
        ],
        "cooked": [
            _cooked(root, name, ".upload.md"),
            root / "cooked" / "cover.jpg",
            # at least one cooked mp4 must exist
        ],
        "root": [
            root / "README.md",
        ],
    }

    # ASS and cooked mp4 have overlay/bar variants — accept either
    overlay_ass = _subtitle(root, name, ".bilingual.ass")
    bar_ass = _subtitle(root, name, ".bilingual.bar.ass")
    if overlay_ass.exists() or bar_ass.exists():
        release_set["subtitle"].append(overlay_ass if overlay_ass.exists() else bar_ass)

    cooked_overlay = _cooked(root, name, ".cooked.mp4")
    cooked_bar = _cooked(root, name, ".cooked.bar.mp4")
    cooked_mp4 = cooked_overlay if cooked_overlay.exists() else cooked_bar
    if cooked_mp4.exists():
        release_set["cooked"].append(cooked_mp4)

    # The dub release is optional (the pipeline asks before making one), so
    # it is a stage asked for by name, never part of the default set.
    release_set["dub"] = [
        _cooked(root, name, ".dubbed.mp4"),
        root / "cloud-srt" / "zh.dub.srt",
        root / "cloud-srt" / "en.dub.srt",
    ]

    # filter by stage if requested
    if args.stage:
        if args.stage not in release_set:
            _die(f"unknown stage: {args.stage}. Valid: {list(release_set)}")
        stages = {args.stage}
    else:
        stages = set(release_set) - {"dub"}

    present, missing = [], []
    for stage in stages:
        for p in release_set[stage]:
            rel = str(p.relative_to(root)) if p.is_relative_to(root) else str(p)
            if _is_relative_file(p):
                present.append(rel)
            else:
                missing.append(rel)

    # cross-checks (issues, not hard missing)
    issues = []
    # Author-dir detection: the classic invocation mistake is passing the
    # author dir (one level up) as output_root — everything then reads as
    # missing. If nothing was found AND the passed dir contains child dirs
    # that each hold a raw/ folder, name the mistake instead of a bare list.
    if missing and not present and root.is_dir():
        video_dirs = sorted(
            d.name for d in root.iterdir() if d.is_dir() and (d / "raw").is_dir()
        )
        if video_dirs:
            issues.append(
                "output_root appears to be the AUTHOR dir — output_root must be "
                "the per-video dir (<author>/<video-name>); video dirs found "
                "underneath: " + ", ".join(video_dirs[:5])
            )
    # raw stage: source.json must be valid JSON with a title (not the 3-byte
    # "NA" that yt-dlp's broken %(all)j template used to write), and the
    # thumbnail must be a real jpg (not a webp that conversion failed on).
    if not args.stage or args.stage == "raw":
        src_json = _raw(root, name, ".source.json")
        if src_json.exists():
            import json as _json
            try:
                data = _json.loads(src_json.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or not data.get("title"):
                    issues.append("source.json has no title — likely corrupted; re-run cook download")
            except _json.JSONDecodeError:
                issues.append("source.json is not valid JSON — re-run cook download")
        thumb = _raw(root, name, ".jpg")
        if thumb.exists():
            # jpg files start with FF D8 FF; webp starts with "RIFF".
            with open(thumb, "rb") as f:
                head = f.read(4)
            if head[:4] == b"RIFF":
                issues.append(f"{thumb.name} is actually webp, not jpg — conversion failed")
    if not args.stage or args.stage == "cooked":
        if cooked_mp4.exists():
            raw_dur = _ffprobe_duration(_raw(root, name, ".raw.mp4"))
            cooked_dur = _ffprobe_duration(cooked_mp4)
            if raw_dur > 0 and cooked_dur > 0 and abs(raw_dur - cooked_dur) > 2.0:
                issues.append(f"duration mismatch: raw={raw_dur:.1f}s cooked={cooked_dur:.1f}s")
        # Cross-check: if a dubbed video exists, its duration should be at least
        # half the raw video's — a suspiciously short dubbed file means the
        # dub pipeline truncated audio/video partway. Scoped to the cooked stage
        # (the dubbed video is a cooked-stage artifact).
        dubbed_mp4 = _cooked(root, name, ".dubbed.mp4")
        if dubbed_mp4.exists():
            raw_dur = _ffprobe_duration(_raw(root, name, ".raw.mp4"))
            dubbed_dur = _ffprobe_duration(dubbed_mp4)
            if raw_dur > 0 and dubbed_dur > 0 and dubbed_dur < raw_dur * 0.5:
                issues.append(
                    f"dubbed video suspiciously short: raw={raw_dur:.1f}s "
                    f"dubbed={dubbed_dur:.1f}s"
                )
        # cooked/ is the hand-off folder: a superseded burn or a scratch
        # capture left beside the release is one more file for the user to
        # tell apart (seven mp4s sat there at one hand-off).
        keep = {cooked_overlay.resolve(), cooked_bar.resolve(), dubbed_mp4.resolve()}
        extra = sorted(p.name for p in (root / "cooked").glob("*.mp4") if p.resolve() not in keep)
        if extra:
            issues.append("unexpected video files in cooked/: " + ", ".join(extra)
                          + " — move superseded burns out of cooked/")

    report = {
        "ok": not missing and not issues,
        "output_root": str(root),
        "name": name,
        "stage": args.stage or "all",
        "present": sorted(present),
        "missing": sorted(missing),
        "issues": issues,
    }
    _emit_json(report)
    sys.exit(0 if report["ok"] else 1)


# ============================================================================
# Subcommand: verify-subs — the subtitle text survived its three rewrites
# ============================================================================

def cmd_verify_subs(args: argparse.Namespace) -> None:
    """Reconcile the subtitle products against their sources: conservation,
    order inside the bilingual stream, and shape (timestamps, split words,
    duplicates, widths, timeline, cloud copies). `--dub` checks the dub
    release's files under dubbed/_full/ and cloud-srt/*.dub.srt.
    Exit 0 = clean. Exit 1 = `issues` names each finding."""
    root = _video_dir(args.output_root)
    vs = _import_stage_module("subtitle", "verify_subs.py", "cook_stages_verify_subs")
    raw = _raw(root, args.name, ".raw.mp4")
    video_seconds = _ffprobe_duration(raw) if raw.exists() else None
    try:
        report = vs.check(root, args.name, dub=args.dub, video_seconds=video_seconds)
    except ValueError as e:
        _die(str(e), obj={"stage": "verify-subs"})
    report = {"output_root": str(root), "name": args.name, **report}
    _emit_json(report)
    sys.exit(0 if report["ok"] else 1)


# ============================================================================
# Subcommands: verify-burn / review-sheets — the burned video's mechanical
# checks (picture integrity; review contact sheets with a layout check)
# ============================================================================

def _need_modules(stage: str, names: list[str]) -> None:
    import importlib.util
    missing = [n for n in names if importlib.util.find_spec(n) is None]
    if missing:
        _die(f"{' and '.join(missing)} not installed — {stage} needs them. "
             "Run: pip install video-cook[review]", obj={"stage": stage})


def cmd_verify_burn(args: argparse.Namespace) -> None:
    """Compare the burned video with the raw: duration, frame count and rate,
    and in bottom-bar mode the picture area pixel by pixel at sampled instants
    (re-encode noise passes; a misplaced bar or subtitle ink fails). `--dub`
    checks `cooked/<name>.dubbed.mp4`."""
    _need_modules("verify-burn", ["numpy"])
    root = _video_dir(args.output_root)
    vb = _import_stage_module("subtitle", "verify_burn.py", "cook_stages_verify_burn")
    try:
        report = vb.check(root, args.name, dub=args.dub, samples=args.samples)
    except RuntimeError as e:
        _die(str(e), obj={"stage": "verify-burn"})
    report = {"output_root": str(root), "name": args.name, **report}
    _emit_json(report)
    sys.exit(0 if report["ok"] else 1)


def cmd_review_sheets(args: argparse.Namespace) -> None:
    """Cut the frame at every cue's midpoint from the burned video into contact
    sheets (ten cues each, the subtitle bar only) under `<output-root>/_review/`
    and run the layout check on every strip. `--dub` reads the dub release."""
    _need_modules("review-sheets", ["numpy", "PIL"])
    root = _video_dir(args.output_root)
    rs = _import_stage_module("subtitle", "review_sheets.py", "cook_stages_review_sheets")
    out = Path(args.out).resolve() if args.out else None
    try:
        report = rs.make(root, args.name, dub=args.dub, out=out)
    except (RuntimeError, ValueError) as e:
        _die(str(e), obj={"stage": "review-sheets"})
    report = {"output_root": str(root), "name": args.name, **report}
    _emit_json(report)
    sys.exit(0 if report["ok"] else 1)


# ============================================================================
# Subcommands: make-zh / make-full-srt — thin shells over the packaged
# subtitle stage scripts, loaded in-process (standard library only)
# ============================================================================

def _run_stage_main(mod, script: str, argv: list[str]) -> None:
    """Run a packaged stage script's main() with a synthetic argv. Its prose
    goes to stderr; a sys.exit(message) becomes cook's JSON error."""
    import contextlib
    old = sys.argv
    sys.argv = [script] + argv
    try:
        with contextlib.redirect_stdout(sys.stderr):
            mod.main()
    except SystemExit as e:
        if e.code:
            _die(str(e.code), obj={"stage": script})
    finally:
        sys.argv = old


def cmd_make_zh(args: argparse.Namespace) -> None:
    """Write transcript/<name>.zh.srt: the lines of translations.txt laid on
    en.srt's timestamps (line N = cue N; the counts must match)."""
    root = _video_dir(args.output_root)
    mod = _import_stage_module("subtitle", "make_zh.py", "cook_stages_make_zh")
    _run_stage_main(mod, "make_zh.py", [str(root), args.name])
    zh = root / "transcript" / f"{args.name}.zh.srt"
    if not zh.is_file():
        _die(f"make-zh wrote nothing to {zh}", obj={"stage": "make-zh"})
    _emit_json({"ok": True, "stage": "make-zh", "output": str(zh),
                "cues": len(_read_srt_cues(zh))})


def cmd_make_full_srt(args: argparse.Namespace) -> None:
    """Write transcript/<name>.en.full.srt: en.srt's fragment cues merged at
    sentence-ending punctuation — the transcript video-dubbing synthesizes from."""
    root = _video_dir(args.output_root)
    mod = _import_stage_module("subtitle", "make_full_srt.py", "cook_stages_make_full_srt")
    _run_stage_main(mod, "make_full_srt.py", [str(root), args.name])
    out = root / "transcript" / f"{args.name}.en.full.srt"
    if not out.is_file():
        _die(f"make-full-srt wrote nothing to {out}", obj={"stage": "make-full-srt"})
    _emit_json({"ok": True, "stage": "make-full-srt", "output": str(out),
                "cues": len(_read_srt_cues(out))})


# ============================================================================
# Subcommand group: dub (video-dubbing skill — Chinese voiceover)


def _move_separated_stems(sep_root: Path, model: str, stem_name: str,
                          vocals: Path, no_vocals: Path, root: Path) -> None:
    """After demucs runs, move its outputs to the expected dubbed/ paths.

    demucs writes to <sep_root>/<model>/<stem_name>/{vocals,no_vocals}.wav.
    We move (not copy) them to dubbed/{vocals,no_vocals}.wav so downstream
    stages find them. In foreground mode this saves the caller a manual step;
    in detached mode the caller still does it after the done_marker appears.
    """
    out_dir = sep_root / model / stem_name
    src_vocals = out_dir / "vocals.wav"
    src_no_vocals = out_dir / "no_vocals.wav"
    if src_vocals.exists():
        shutil.move(str(src_vocals), str(vocals))
        _log(f"cook dub separate: moved {src_vocals.name} -> {vocals.relative_to(root)}")
    if src_no_vocals.exists():
        shutil.move(str(src_no_vocals), str(no_vocals))
        _log(f"cook dub separate: moved {src_no_vocals.name} -> {no_vocals.relative_to(root)}")
# ============================================================================

def cmd_dub_separate(args: argparse.Namespace) -> None:
    """Separate vocals from the raw video via Demucs. Foreground by default;
    --detach opts out for long
    videos (Demucs on CPU is ~1.5x audio duration). Produces vocals.wav +
    no_vocals.wav under dubbed/."""
    root = _video_dir(args.output_root)
    raw_mp4 = _raw(root, args.name, ".raw.mp4")
    dubbed_dir = _dubbed_dir(root)
    dubbed_dir.mkdir(parents=True, exist_ok=True)

    if not raw_mp4.exists():
        _die(f"raw video not found: {raw_mp4}")

    vocals = dubbed_dir / "vocals.wav"
    no_vocals = dubbed_dir / "no_vocals.wav"

    # Demucs writes to <out_dir>/<model>/<stem>/{vocals,no_vocals}.wav; we then
    # move them to the dubbed/ root. Run from a temp subdir to keep it clean.
    sep_root = dubbed_dir / "separated"
    model = args.model

    # Check demucs is reachable via the chosen interpreter. When --python points
    # at a separate venv, demucs may live there rather than in cook's own Python,
    # so we probe `python -m demucs --help` instead of importing here.
    py_bin = getattr(args, "python", None) or sys.executable
    probe = subprocess.run(
        [py_bin, "-m", "demucs", "--help"],
        capture_output=True, text=True,
    )
    if probe.returncode != 0:
        _die(
            f"demucs is not reachable via {py_bin}. Install it there: "
            f"{py_bin} -m pip install demucs",
            {"model": model, "raw": str(raw_mp4.relative_to(root)),
             "python": py_bin},
        )

    # Build the demucs CLI args and run in a child process so we can detach.
    # Demucs's main() parses argv itself; we re-invoke `python -m demucs`.
    inner_cmd = [
        py_bin, "-m", "demucs",
        "--two-stems", "vocals",
        "-n", model,
        "--shifts", str(args.shifts),
        "--overlap", str(args.overlap),
        "-o", str(sep_root),
        str(raw_mp4),
    ]
    log_file = dubbed_dir / "separate.log"
    err_file = dubbed_dir / "separate.err.log"

    detach = getattr(args, "detach", False)

    if detach:
        _log(f"cook dub separate: model={model} (detached)")
        pid = _run_long_task(inner_cmd, cwd=root, log_file=log_file,
                             err_file=err_file, detach=True)["pid"]
        _emit_json({
            "ok": True, "detached": True, "pid": pid,
            "model": model,
            "expected_vocals": str(vocals.relative_to(root)),
            "expected_no_vocals": str(no_vocals.relative_to(root)),
            "log": str(log_file.relative_to(root)),
            "err_log": str(err_file.relative_to(root)),
            "done_marker": "Separated tracks",
            # note: post-detach, the agent must move separated/<model>/<stem>/*.wav
            # to dubbed/{vocals,no_vocals}.wav. We emit expected paths so the agent
            # knows where to look; the move is a one-liner the agent does after
            # the done_marker appears.
        })
        return

    _log(f"cook dub separate: model={model} (foreground)")
    res = _run_long_task(inner_cmd, cwd=root, log_file=log_file, err_file=err_file)
    if not res["ok"]:
        _die(f"dub separate failed (exit {res['returncode']}); see {err_file}")
    # Foreground: move the separated stems to the expected dubbed/ paths now.
    _move_separated_stems(sep_root, model, raw_mp4.stem, vocals, no_vocals, root)
    _emit_json({
        "ok": True, "detached": False, "returncode": res["returncode"],
        "model": model,
        "vocals": str(vocals.relative_to(root)),
        "no_vocals": str(no_vocals.relative_to(root)),
        "log": str(log_file.relative_to(root)),
        "err_log": str(err_file.relative_to(root)),
    })


def cmd_dub_verify(args: argparse.Namespace) -> None:
    """Verify the dubbed/ shipment is complete. Checks files exist and
    durations cross-check. Exit 0 = dub is ready."""
    root = _video_dir(args.output_root)
    name = args.name
    dubbed_dir = _dubbed_dir(root)

    # NOTE: full_dub.py writes its working files under dubbed/_full/ and the
    # final video under cooked/<name>.dubbed.mp4 — NOT under dubbed/ directly.
    # The earlier version of this check looked for dubbed/dub.wav and
    # dubbed/<name>.dubbed.mp4, which produced false "missing" reports.
    required = {
        "vocals.wav": dubbed_dir / "vocals.wav",
        "no_vocals.wav": dubbed_dir / "no_vocals.wav",
        "dub.wav": dubbed_dir / "_full" / "dub.wav",
        "dubbed_mp4": _cooked(root, name, ".dubbed.mp4"),
        "ref.wav": dubbed_dir / "_reference" / "ref.wav",
        # ref.txt only exists when extract_reference.py wrote it; the
        # scan_reference.py path (SKILL.md Step 2) does not produce one.
        "ref.txt (optional)": dubbed_dir / "_reference" / "ref.txt",
    }

    present, missing = [], []
    for label, path in required.items():
        optional = "optional" in label
        if path.exists() and path.stat().st_size > 0:
            present.append(label)
        elif not optional:
            missing.append(label)

    issues = []
    # Cross-check: dubbed.mp4 duration should match raw within 2s
    raw_mp4 = _raw(root, name, ".raw.mp4")
    dubbed_mp4 = _cooked(root, name, ".dubbed.mp4")
    if raw_mp4.exists() and dubbed_mp4.exists():
        raw_dur = _ffprobe_duration(raw_mp4)
        dubbed_dur = _ffprobe_duration(dubbed_mp4)
        if raw_dur > 0 and dubbed_dur > 0 and abs(raw_dur - dubbed_dur) > 2.0:
            issues.append(f"duration mismatch: raw={raw_dur:.1f}s dubbed={dubbed_dur:.1f}s")
    # Cross-check: dub.wav duration should match raw within 2%
    dub_wav = dubbed_dir / "_full" / "dub.wav"
    if raw_mp4.exists() and dub_wav.exists():
        raw_dur = _ffprobe_duration(raw_mp4)
        dub_dur = _ffprobe_duration(dub_wav)
        if raw_dur > 0 and dub_dur > 0:
            if abs(dub_dur - raw_dur) / raw_dur > 0.02:
                issues.append(f"dub.wav duration off: raw={raw_dur:.1f}s dub={dub_dur:.1f}s")

    report = {
        "ok": not missing and not issues,
        "output_root": str(root),
        "name": name,
        "present": sorted(present),
        "missing": sorted(missing),
        "issues": issues,
    }
    _emit_json(report)
    sys.exit(0 if report["ok"] else 1)


# ----------------------------------------------------------------------------
# dub subcommands: plan-merge / check-fit / verify-takes / scan-reference
# Light checks in cook's own python, loaded in-process like measure-rate;
# scan-reference launches its packaged script under --python.
# ----------------------------------------------------------------------------

def cmd_dub_scan_reference(args: argparse.Namespace) -> None:
    """Rank reference-clip windows on dubbed/vocals.wav and cut the top ones
    into dubbed/_reference/ (cand1.wav …; with --full-band also 48k copies cut
    from raw/<name>.raw.mp4) — or --score takes against --anchor. Runs the
    packaged scan_reference.py under --python: its whisper and embedding deps
    live in the IndexTTS2 venv."""
    py_bin = getattr(args, "python", None) or sys.executable
    script = _stage_script("dub", "scan_reference.py")
    result: dict[str, Any] = {}
    if args.score:
        if not args.anchor:
            _die("--score needs --anchor", obj={"stage": "scan-reference"})
        cmd = [py_bin, str(script), "--score", *args.score, "--anchor", str(args.anchor)]
    else:
        root = _video_dir(args.output_root)
        vocals = _dubbed_dir(root) / "vocals.wav"
        if not vocals.exists():
            _die(f"vocals.wav not found: {vocals} — run cook dub separate first",
                 obj={"stage": "scan-reference"})
        out = _dubbed_dir(root) / "_reference"
        out.mkdir(parents=True, exist_ok=True)
        cmd = [py_bin, str(script), str(vocals), "--out", str(out),
               "--win", str(args.win), "--top", str(args.top)]
        if args.full_band:
            cmd += ["--full-band", str(_raw(root, args.name, ".raw.mp4"))]
        result = {"output_root": str(root), "name": args.name, "out_dir": str(out)}
    r = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    sys.stderr.write(r.stdout or "")
    if r.returncode != 0:
        _die(f"scan-reference failed (exit {r.returncode})", obj={"stage": "scan-reference", **result})
    wavs = sorted(p.name for p in Path(result["out_dir"]).glob("cand*.wav")) if result else []
    _emit_json({"ok": True, "stage": "scan-reference", **result, "candidates": wavs})

def cmd_dub_plan_merge(args: argparse.Namespace) -> None:
    """Group short script lines into the 9-24-syllable band (never across two
    speakers when dubbed/_reference/speakers.txt exists), rewriting
    en.full.srt, translations_dub.txt and the speaker map together; reusable
    takes are copied to their new indices. Re-run `cook dub make-srt` after."""
    root = _video_dir(args.output_root)
    bm = _import_stage_module("dub", "build_merge.py", "cook_stages_dub_build_merge")
    try:
        summary = bm.run(root, args.name, args.max_gap, args.band_max, log=_log)
    except (OSError, ValueError, AssertionError) as e:
        _die(f"plan-merge failed: {e}", obj={"stage": "plan-merge"})
    _emit_json({"ok": True, "stage": "plan-merge", "output_root": str(root),
                "name": args.name, **summary})


def cmd_dub_check_fit(args: argparse.Namespace) -> None:
    """Measure every cached take against its real window (cue start -> next
    cue's start) before assembly. Exit 1 when a take would be compressed by
    more than --max-factor: rewrite that line and re-synthesize the cue."""
    root = _video_dir(args.output_root)
    cf = _import_stage_module("dub", "check_fit.py", "cook_stages_dub_check_fit")
    raw = _raw(root, args.name, ".raw.mp4")
    if not raw.exists():
        _die(f"raw video not found: {raw}", obj={"stage": "check-fit"})
    try:
        report = cf.check(root, args.name, _ffprobe_duration(raw), args.max_factor)
    except ValueError as e:
        _die(str(e), obj={"stage": "check-fit"})
    report = {"output_root": str(root), "name": args.name, **report}
    _emit_json(report)
    sys.exit(0 if report["ok"] else 1)


def cmd_dub_verify_takes(args: argparse.Namespace) -> None:
    """Transcribe each cached take back and compare it with its script line.
    Exit 1 when a take's similarity is under --threshold (or a take is
    missing): re-synthesize those cues."""
    import importlib.util
    root = _video_dir(args.output_root)
    if importlib.util.find_spec("faster_whisper") is None:
        _die("faster_whisper is not installed — cook dub verify-takes transcribes "
             "the takes with it. It comes with the whisperx install of the "
             "shared environment (video-subtitle Step 0).", obj={"stage": "verify-takes"})
    vt = _import_stage_module("dub", "verify_takes.py", "cook_stages_dub_verify_takes")
    cues = sorted(set(args.cues)) if args.cues else None
    try:
        report = vt.check(root, args.threshold, args.model, args.device,
                          args.compute_type, cues, log=_log)
    except (FileNotFoundError, ValueError) as e:
        _die(str(e), obj={"stage": "verify-takes"})
    report = {"output_root": str(root), "name": args.name, **report}
    _emit_json(report)
    sys.exit(0 if report["ok"] else 1)


def cmd_dub_verify_placement(args: argparse.Namespace) -> None:
    """Measure where each sampled cue's first word starts in the dubbed video
    (audio cut exactly at the cue's start, transcribed with word timestamps).
    Exit 1 when a cue opens more than the tolerance late or has no speech."""
    import importlib.util
    root = _video_dir(args.output_root)
    if importlib.util.find_spec("faster_whisper") is None:
        _die("faster_whisper is not installed — cook dub verify-placement transcribes "
             "the dubbed audio with it. It comes with the whisperx install of the "
             "shared environment (video-subtitle Step 0).", obj={"stage": "verify-placement"})
    _need_modules("verify-placement", ["soundfile"])
    vp = _import_stage_module("dub", "verify_placement.py", "cook_stages_dub_verify_placement")
    raw = _raw(root, args.name, ".raw.mp4")
    if not raw.exists():
        _die(f"raw video not found: {raw}", obj={"stage": "verify-placement"})
    cues = sorted(set(args.cues)) if args.cues else None
    try:
        report = vp.check(root, args.name, _ffprobe_duration(raw), args.every, cues,
                          log=_log)
    except (RuntimeError, FileNotFoundError, ValueError) as e:
        _die(str(e), obj={"stage": "verify-placement"})
    report = {"output_root": str(root), "name": args.name, **report}
    _emit_json(report)
    sys.exit(0 if report["ok"] else 1)


def cmd_dub_invalidate(args: argparse.Namespace) -> None:
    """Delete the cached audio of the given cues (take and chunks) so the next
    `cook dub synth` makes them again — for a line edited after its take existed."""
    root = _video_dir(args.output_root)
    cf = _import_stage_module("dub", "check_fit.py", "cook_stages_dub_check_fit")
    dropped = cf.drop_takes(root, sorted(set(args.cues)))
    _emit_json({"ok": True, "stage": "invalidate", "output_root": str(root),
                "name": args.name, "dropped": dropped})


# ----------------------------------------------------------------------------
# dub subcommands: synth / assemble / full
# Thin wrappers over the package-internal stages/dub/full_dub.py — launched
# as a subprocess (under --python, so the indextts/demucs venv can supply
# the heavy deps). Same calling convention as cmd_subtitles -> subtitles.py.
# ----------------------------------------------------------------------------

def cmd_dub_synth(args: argparse.Namespace) -> None:
    """Stage 1: synthesize Chinese TTS for each cue via IndexTTS2.
    Produces dubbed/_full/_segments/sent_NNNN.wav. Cost is per cue: ~3.5
    min/cue (~8h for 141 cues — see video-dubbing SKILL.md Step 4), which is
    what --workers exists to cut down (ticket 10: 361 cues 21h -> 9h).

    --workers N (default 1, single process, unchanged behavior): N > 1 adds
    N-1 band workers (descending cue order) beside the unchanged ascending
    supervisor; --stagger S spaces each worker k's heavy model load k*S
    seconds apart so N simultaneous loads don't thrash the disk. Worker exit
    codes aggregate: any non-zero fails the stage."""
    _run_dub_stage("synth", args.output_root, args.name,
                   python=getattr(args, "python", None),
                   detach=getattr(args, "detach", False),
                   log_name="synth.log",
                   workers=getattr(args, "workers", 1),
                   stagger=getattr(args, "stagger", 0.0))


def cmd_dub_assemble(args: argparse.Namespace) -> None:
    """Stage 2: identity-timeline assembly -> cooked/<name>.dubbed.mp4.
    The video is never re-timed (the dubbed release has exactly the raw
    duration): audio over its window is compressed to fit, audio shorter
    keeps its natural pace (never stretched);
    cues are placed on the original clock, subtitles are generated on the
    original clock, and the raw video is burned once (pad + ass + loudnorm).
    See video-dubbing SKILL.md Step 5.

    Auto-retime (ticket 09, ADR 0002): by default the freshly built
    bilingual SRT is retimed onto the dubbed speech's real word times
    (faster-whisper on the clean _audio_pad tracks) BEFORE the ASS build —
    the default behavior is the correct one, no extra step to remember.
    --no-retime steps back to the old proportional-split behavior (with a
    warning); a missing faster-whisper in the --python env degrades the
    same way with an explicit warning. The JSON result carries
    retime: "applied" | "degraded" | "skipped".

    --keep-subs skips the subtitle regeneration and reuses the files already
    in dubbed/_full/ — the recovery path after a post-burn quality-gate fix
    (dubbing SKILL.md Step 5) edited dubbing.bilingual.srt or the merged
    SRTs by hand (regenerating would wipe those edits). The ASS is still
    rebuilt from the on-disk bilingual SRT, and retime never runs (its
    rewrite would wipe the hand edits too).

    No version probe: the flag is honored by the package-internal
    stages/dub/full_dub.py, which ships with this cook and cannot be an
    older copy."""
    no_retime = getattr(args, "no_retime", False)
    extra = []
    if getattr(args, "keep_subs", False):
        extra.append("--keep-subs")
    if no_retime:
        extra.append("--no-retime")
    _run_dub_stage("assemble", args.output_root, args.name,
                   python=getattr(args, "python", None),
                   detach=getattr(args, "detach", False),
                   log_name="assemble.log",
                   extra_args=extra or None,
                   merge_report="dubbed/_full/_assemble_retime.json")
    # surface the retime state on stderr too (stdout must stay pure JSON)
    marker_path = (_video_dir(args.output_root) / "dubbed" / "_full"
                   / "_assemble_retime.json")
    if marker_path.is_file():
        try:
            rep = json.loads(marker_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        state = rep.get("retime")
        if state == "applied":
            _log(f"cook dub assemble: retime applied — {rep.get('anchors')} "
                 f"anchors, {rep.get('dwells')} dwells, "
                 f"{rep.get('kept_input')} kept-input")
        elif state == "degraded":
            _log(f"cook dub assemble: WARNING retime degraded — "
                 f"{rep.get('reason')}")
        elif state == "skipped":
            _log(f"cook dub assemble: retime skipped — {rep.get('reason')}")


def cmd_dub_full(args: argparse.Namespace) -> None:
    """Run both stages in sequence: synth -> assemble.
    Use for a fresh run; resume by running individual stages (cache-aware).
    synth is the long CPU-bound stage; the assemble encode is the other slow one.
    --detach is rejected here: a detached synth returns immediately, and the
    assemble prerequisite check (segments must exist) would _die while synth
    is still running detached — detach the individual stages instead."""
    py = getattr(args, "python", None)
    detach = getattr(args, "detach", False)
    if detach:
        _die("cook dub full does not support --detach (assemble's prerequisite "
             "check would fail while synth is still running detached). Run "
             "'cook dub synth --detach' first, then 'cook dub assemble' when "
             "the segments are complete.",
             obj={"stage": "full", "flag": "--detach"})
    _run_dub_stage("synth", args.output_root, args.name, python=py,
                   detach=detach, log_name="synth.log")
    _run_dub_stage("assemble", args.output_root, args.name, python=py,
                   detach=detach, log_name="assemble.log",
                   merge_report="dubbed/_full/_assemble_retime.json")


# ----------------------------------------------------------------------------
# dub subcommand: retime — subtitle starts follow the actual speech.
# Runs stages/dub/retime.py as a subprocess under --python (faster-whisper
# lives there, small/int8/cpu, one instance, serial per cue pad wav).
# The rewrite backs up dubbing.bilingual.srt as .pre_retime first; exit
# non-zero when faster-whisper is missing (degradation is the assemble
# integration's call, ticket 09 — this stage never fails silently).
# ----------------------------------------------------------------------------

def cmd_dub_retime(args: argparse.Namespace) -> None:
    """Rewrite dubbed/_full/dubbing.bilingual.srt start times onto the
    dubbed speech's real word times (faster-whisper word timestamps on the
    clean _audio_pad/cue_NNNN.wav tracks; SequenceMatcher char anchors;
    two-pass anchors/dwells/clamp/end rules — the chain calibrated against
    the reflux lecture's r12 accepted output). The original file is backed
    up as dubbing.bilingual.srt.pre_retime before the rewrite."""
    _run_dub_stage("retime", args.output_root, args.name,
                   python=getattr(args, "python", None),
                   detach=False,
                   log_name="retime.log",
                   script="retime.py")
    # the stage already emitted the standard JSON payload; surface the
    # detailed report (anchors/dwells/rejected maps) on stderr only —
    # stdout must stay a single JSON document
    report_path = _video_dir(args.output_root) / "dubbed" / "_full" / "_retime_report.json"
    if report_path.is_file():
        try:
            rep = json.loads(report_path.read_text(encoding="utf-8"))
            _log(f"cook dub retime: {rep.get('anchors')} anchors, "
                 f"{rep.get('dwells')} dwells, {rep.get('kept_input')} kept-input "
                 f"({rep.get('maps_rejected')} source map(s) rejected) — "
                 f"details: {report_path.name}")
        except (json.JSONDecodeError, OSError):
            pass


# ----------------------------------------------------------------------------
# dub subcommand: audit-coverage — ASR speech segments vs transcript cues.
# The gate for the nate-herk incident: whisperX dropped 19s of speech under
# the intro music, the transcript never had it, and both releases shipped
# with the hole. This scans the SOURCE audio (dubbed/vocals.wav when Demucs
# has run + the raw video's own track; either track hearing speech counts)
# with faster-whisper and reports every uncovered speech segment as a gap
# (start/end/text) — before translation. Runs in-process: the stage module
# is stdlib at import time and loads faster-whisper lazily behind its
# fw_segmenter seam (the retime fw_transcriber precedent); a missing
# faster-whisper surfaces as cook's JSON error with the pip-install remedy.
# ----------------------------------------------------------------------------

def cmd_dub_audit_coverage(args: argparse.Namespace) -> None:
    """Diff the source audio's speech segments against
    transcript/<name>.en.full.srt (falling back to <name>.en.srt): every
    speech segment not covered by a cue window is reported as a gap
    (start/end/text, plus which track heard it). Tracks: dubbed/vocals.wav
    (if separation has run) + raw/<name>.raw.mp4, each scanned once;
    missing vocals degrades to raw-only and is marked in the report.
    Coverage = cue overlap beyond half the segment, or the segment's
    midpoint inside the cue, with 0.3s boundary tolerance. Exits 1 when
    gaps were found (gate contract)."""
    root = _video_dir(args.output_root)
    mod = _import_stage_module("dub", "audit_coverage.py",
                               "cook_stages_dub_audit")
    try:
        # the stage logs progress to stderr; stdout stays cook's JSON
        rep = mod.stage_audit_coverage(root, args.name)
    except SystemExit as e:
        if e.code in (0, None):
            raise
        _die(str(e.code), obj={"stage": "audit-coverage"})
    rep["stage"] = "audit-coverage"
    _emit_json(rep)
    if rep.get("ok"):
        print("COOK-RESULT: OK", file=sys.stderr, flush=True)
        sys.exit(0)
    print(f"COOK-RESULT: FAIL — coverage audit: {rep.get('gap_count')} "
          "uncovered speech segment(s); fix the transcript before "
          "translating (details in the gaps list / "
          "dubbed/_audit_coverage.json)", file=sys.stderr, flush=True)
    sys.exit(1)


# ----------------------------------------------------------------------------
# dub merge — the ONLY legal cue-merge entry: both sides in lockstep.
# ----------------------------------------------------------------------------

# The 2026-10 incident (leerob run): cue groups were merged by hand on the
# en side only, leaving translations_dub.txt one line ahead — zh/en drifted
# by one line and 8 dubbed sentences landed 4-14s late, surviving three
# review passes. cook dub merge makes that edit impossible to do halfway:
# one command merges <name>.en.full.srt AND translations_dub.txt together,
# and refuses to touch anything unless every pairing invariant holds.

_SRT_TS_RE = re.compile(
    r"(\d{2,}):(\d{2}):(\d{2}),(\d{3}) --> (\d{2,}):(\d{2}):(\d{2}),(\d{3})")


def _parse_full_srt(path: Path) -> list[dict[str, str]]:
    """Strict parse of an en.full.srt into [{start, end, text}, ...].
    start/end keep the ORIGINAL timestamp strings (no float round-trip) so
    untouched cues are rewritten byte-identically."""
    return _parse_full_srt_str(path.read_text(encoding="utf-8-sig"))


def _parse_full_srt_str(text: str) -> list[dict[str, str]]:
    """Strict SRT parse from an in-memory string (used both to load the file
    and to re-verify the serialized output before it is written)."""
    cues: list[dict[str, str]] = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = block.splitlines()
        if not lines:
            continue
        if len(lines) < 3 or not lines[0].strip().isdigit():
            _die(f"malformed SRT block near {lines[0][:40]!r}")
        ts = lines[1].strip()
        if not _SRT_TS_RE.fullmatch(ts):
            _die(f"malformed SRT timestamp in cue {lines[0].strip()}: {ts!r}")
        start, _, end = ts.partition(" --> ")
        cues.append({"start": start, "end": end,
                     "text": " ".join(l.strip() for l in lines[2:])})
    return cues


def _parse_dub_merge_groups(raw: list[str] | None,
                            n: int) -> list[list[int]]:
    """Validate --group specs against a file of n lines; return 0-based
    groups (sorted, each contiguous ascending). Raises ValueError with a
    human message on any invalid spec — the caller refuses before writing."""
    if not raw:
        raise ValueError("no --group given — nothing to merge (e.g. --group 12,13)")
    groups: list[list[int]] = []
    seen: set[int] = set()
    for spec in raw:
        try:
            idx = [int(x) for x in str(spec).split(",")]
        except ValueError:
            raise ValueError(f"{spec!r}: line numbers must be 1-based integers")
        if len(idx) < 2:
            raise ValueError(f"{spec!r}: a merge group needs >= 2 lines")
        for a, b in zip(idx, idx[1:]):
            if b != a + 1:
                raise ValueError(f"{spec!r}: lines must be consecutive "
                                 f"(got {a} then {b})")
        for i in idx:
            if not 1 <= i <= n:
                raise ValueError(f"{spec!r}: line {i} is out of range 1..{n}")
            if i in seen:
                raise ValueError(f"line {i} appears in more than one --group")
        seen.update(idx)
        groups.append([i - 1 for i in idx])
    groups.sort(key=lambda g: g[0])
    return groups


def _apply_dub_merge(cues: list[dict[str, str]], zh: list[str],
                     groups: list[list[int]]
                     ) -> tuple[list[dict[str, str]], list[str]]:
    """The pure transform. For each group: en cue = first start + last end
    window with texts space-joined; zh line = texts directly joined. Lines
    outside groups pass through unchanged. Numbering is NOT done here."""
    starts = {g[0]: g for g in groups}
    inside = {i for g in groups for i in g}
    out_cues: list[dict[str, str]] = []
    out_zh: list[str] = []
    for i, cue in enumerate(cues):
        if i in starts:
            g = starts[i]
            out_cues.append({"start": cues[g[0]]["start"],
                             "end": cues[g[-1]]["end"],
                             "text": " ".join(cues[j]["text"] for j in g)})
            out_zh.append("".join(zh[j] for j in g))
        elif i in inside:
            continue
        else:
            out_cues.append(dict(cue))
            out_zh.append(zh[i])
    return out_cues, out_zh


def _serialize_srt(cues: list[dict[str, str]]) -> str:
    parts: list[str] = []
    for k, c in enumerate(cues, 1):
        parts += [str(k), f"{c['start']} --> {c['end']}", c["text"], ""]
    return "\n".join(parts)


def _verify_dub_merge(en_text: str, zh_text: str,
                      groups: list[list[int]], cues: list[dict[str, str]],
                      zh: list[str]) -> None:
    """Final pre-write gate, run on the exact bytes about to hit the disk:
    re-parse both serializations and assert (a) the two sides still carry the
    same number of entries, and (b) every merged group starts with the first
    word/first text of its first line on BOTH sides (the marker that pairs
    them). Any mismatch means the merge corrupted the pairing — refuse."""
    re_cues = _parse_full_srt_str(en_text)
    re_zh = zh_text.splitlines()
    while re_zh and re_zh[-1].strip() == "":
        re_zh.pop()
    if len(re_cues) != len(re_zh):
        _die(f"pairing invariant violated in the merged output "
             f"({len(re_cues)} en cues vs {len(re_zh)} zh lines); refusing to write")
    removed = 0
    for g in groups:
        k = g[0] - removed  # 0-based position of this group in the output
        removed += len(g) - 1
        first_en = cues[g[0]]["text"]
        if first_en and re_cues[k]["text"].split()[:1] != first_en.split()[:1]:
            _die(f"first-word marker mismatch on en side of group "
                 f"{g[0] + 1}-{g[-1] + 1}; refusing to write")
        if not re_zh[k].startswith(zh[g[0]]):
            _die(f"first-text marker mismatch on zh side of group "
                 f"{g[0] + 1}-{g[-1] + 1}; refusing to write")


def cmd_dub_merge(args: argparse.Namespace) -> None:
    """Merge cue groups in <name>.en.full.srt and translations_dub.txt in
    LOCKSTEP — the only supported way to merge, because editing one file by
    hand desynchronizes zh/en (the 2026-10 incident: one line of drift, 8
    dubbed sentences 4-14s late, three review passes missed it).

    --group takes 1-based consecutive line numbers ("--group 12,13"),
    repeatable; a run applies to the current numbering (after a merge the
    file is renumbered, so the next --group uses the new numbers).

    --expect SUBSTR (repeatable, one per --group, paired in --group flag
    order, case-insensitive) pins the address: each group's FIRST zh line
    must contain its substring or the merge refuses. A legal-but-wrong pair
    passed every invariant below once (a prior merge had shifted the
    numbering); --expect makes the mismatch visible before anything is
    written.

    Refuses to write anything (zero side effects — no backup, no rewrite)
    unless every invariant holds:
      1. both sides carry the same number of lines (nothing was hand-merged
         on one side already);
      2. every group is in range, consecutive, >=2 lines, and no line is
         claimed twice — one validated set drives BOTH sides;
      3. the serialized output re-parses with equal counts on both sides and
         every merged group still starts with its first line's first word
         (en) / first text (zh) — the pairing marker.
    On success both originals are backed up once as *.v1 (an existing .v1 is
    kept: it holds the pristine pre-any-merge state)."""
    root = _video_dir(args.output_root)
    name = args.name
    en_path = root / "transcript" / f"{name}.en.full.srt"
    zh_path = root / "transcript" / "translations_dub.txt"
    if not en_path.exists():
        _die(f"{en_path.name} not found: {en_path}")
    if not zh_path.exists():
        _die(f"translations_dub.txt not found: {zh_path}")

    cues = _parse_full_srt(en_path)
    zh_lines = zh_path.read_text(encoding="utf-8").splitlines()
    while zh_lines and zh_lines[-1].strip() == "":
        zh_lines.pop()

    # Invariant 1: the two files must still be line-for-line paired.
    if len(cues) != len(zh_lines):
        _die(f"pairing invariant violated: {en_path.name} has {len(cues)} cues "
             f"but translations_dub.txt has {len(zh_lines)} lines — one side "
             f"was edited alone. Fix the pairing before merging.",
             {"en_cues": len(cues), "zh_lines": len(zh_lines)})

    # Invariant 2: one validated group set drives both sides.
    try:
        groups = _parse_dub_merge_groups(getattr(args, "group", None), len(cues))
    except ValueError as e:
        _die(f"--group rejected: {e}", {"en_cues": len(cues)})

    expects = [str(e) for e in (getattr(args, "expect", None) or [])]
    if expects:
        if len(expects) != len(getattr(args, "group", None) or []):
            _die(f"--expect count ({len(expects)}) must match --group count "
                 f"({len(getattr(args, 'group', None) or [])}); one substring "
                 f"per group, paired in --group flag order")
        for g_raw, want in zip(args.group, expects):
            idx = [int(x) for x in str(g_raw).split(",")]
            first = idx[0] - 1
            if not want.strip():
                _die(f"--expect rejected for group {g_raw}: an empty substring "
                     f"matches anything and pins nothing")
            first_zh = zh_lines[first]
            if want.casefold() not in first_zh.casefold():
                _die(f"--expect rejected for group {g_raw}: line {idx[0]} "
                     f"does not contain {want!r}. It reads: {first_zh!r} — "
                     f"the numbering may have shifted since the address was "
                     f"computed; re-locate the lines by content and retry",
                     {"line": idx[0], "expect": want, "actual": first_zh})

    new_cues, new_zh = _apply_dub_merge(cues, zh_lines, groups)
    en_text = _serialize_srt(new_cues)
    zh_text = "\n".join(new_zh) + "\n"

    # Invariant 3: verify the exact bytes before touching the disk.
    _verify_dub_merge(en_text, zh_text, groups, cues, zh_lines)

    # Backups first (only if absent — the pristine pre-merge state wins),
    # then the lockstep write.
    for pth in (en_path, zh_path):
        bak = pth.with_name(pth.name + ".v1")
        if not bak.exists():
            shutil.copyfile(pth, bak)
    en_path.write_text(en_text, encoding="utf-8")
    zh_path.write_text(zh_text, encoding="utf-8")

    _emit_json({"ok": True,
                "cues_before": len(cues),
                "cues_after": len(new_cues),
                "merged": [[i + 1 for i in g] for g in groups],
                "backup_suffix": ".v1"})


# dub subcommand: measure-rate — the real speech rate, measured not assumed.
# Wraps stages/dub/measure_rate.py IN-PROCESS (soundfile+numpy only, no
# indextts venv needed). Exit 0 = rate measured; exit 1 = bad invocation or
# no speech detected in an input.
# ----------------------------------------------------------------------------

def cmd_dub_measure_rate(args: argparse.Namespace) -> None:
    """Measure the real speech rate (chars per voiced second) of dub audio.

    Two input modes:
      explicit:       --wav <audition.wav> --text <the exact spoken text>
      from-segments:  --from-segments <output_root> <name> — pairs each
                      non-empty line of transcript/translations_dub.txt with
                      dubbed/_full/_segments/sent_NNNN.wav (synth's layout).

    Energy VAD (soundfile streaming blocks + RMS floor) measures each wav's
    voiced seconds; the measured rate is total chars / total voiced seconds.
    With --json the machine-readable report goes to stdout (cook's agent
    contract); without it only the human summary is printed (stderr) and
    stdout stays empty.

    An input with NO detected speech is an error, not a rate of 0 — a silent
    take means synthesis failed, and a 0-rate would poison every downstream
    estimate that consumes it."""
    import importlib.util
    if importlib.util.find_spec("soundfile") is None:
        _die("soundfile not installed — cook dub measure-rate needs it for "
             "VAD. Run: pip install soundfile numpy")

    mr = _import_stage_module("dub", "measure_rate.py",
                              "cook_stages_dub_measure")

    # --- resolve the input mode (exactly one) ---
    if args.from_segments:
        if args.wav or args.text:
            _die("--from-segments cannot be combined with --wav/--text",
                 obj={"stage": "measure-rate"})
        root = _video_dir(args.from_segments[0])
        try:
            pairs = mr.pair_segments(root)
        except (FileNotFoundError, ValueError) as e:
            _die(str(e), obj={"stage": "measure-rate"})
        labels = [w.relative_to(root).as_posix() for w, _ in pairs]
        mode = "segments"
    elif args.wav and args.text:
        wav = Path(args.wav).resolve()
        if not wav.is_file():
            _die(f"--wav not found: {wav}", obj={"stage": "measure-rate"})
        pairs = [(wav, args.text)]
        labels = [str(wav)]
        mode = "explicit"
    else:
        _die("measure-rate needs either --wav FILE --text TEXT (one audition "
             "take) or --from-segments OUTPUT_ROOT NAME (a synthesized run)",
             obj={"stage": "measure-rate"})

    # --- measure (serially: one wav's blocks in memory at a time) ---
    rate, rows = _measure_rate_pairs(mr, pairs, labels, stage="measure-rate")

    # --- per-speaker grouping (from-segments mode with a speakers map) ---
    per_speaker = None
    root_for_sidecar = (_video_dir(args.from_segments[0])
                        if args.from_segments else None)
    speakers_map = None
    if root_for_sidecar is not None:
        spk_file = root_for_sidecar / "dubbed" / "_reference" / "speakers.txt"
        if spk_file.is_file():
            spk_labels = [l.strip() for l in
                          spk_file.read_text(encoding="utf-8").splitlines()
                          if l.strip()]
            if len(spk_labels) == len(pairs):
                speakers_map = spk_labels
            else:
                _log(f"measure-rate: speakers.txt has {len(spk_labels)} labels "
                     f"vs {len(pairs)} pairs; skipping per-speaker grouping")
    if speakers_map:
        agg = {}
        for row, spk in zip(rows, speakers_map):
            a = agg.setdefault(spk, {"chars": 0, "voiced": 0.0})
            a["chars"] += row["chars"]
            a["voiced"] += row["voiced_seconds"]
        per_speaker = {spk: round(a["chars"] / a["voiced"], 3)
                       for spk, a in agg.items() if a["voiced"] > 0}

    report = {
        "ok": True,
        "mode": mode,
        "files": rows,
        "files_measured": len(rows),
        "chars": sum(r["chars"] for r in rows),
        "voiced_seconds": round(sum(r["voiced_seconds"] for r in rows), 3),
        "rate": round(rate, 3),
        "per_speaker": per_speaker,
    }
    if getattr(args, "write", None):
        sidecar = _write_rate_sidecar(Path(args.write), report, root_for_sidecar)
        report["sidecar"] = str(sidecar)
        _log(f"rate sidecar written: {sidecar}. Gate with "
             f"`cook dub gate ... --rate-file {sidecar}`")
    if getattr(args, "json", False):
        _emit_json(report)
    else:
        _log(f"measured rate: {rate:.2f} chars/s "
             f"({report['chars']} chars / {report['voiced_seconds']:.1f}s "
             f"voiced, {len(rows)} file(s))")
    print("COOK-RESULT: OK", file=sys.stderr, flush=True)
    sys.exit(0)


def _write_rate_sidecar(path: Path, report: dict, root) -> Path:
    """Write the rate sidecar (rate-lock): the measured rate(s) plus the
    provenance a bare --rate number cannot carry, namely duration_factor,
    ref-wav md5s, and sample counts. `cook dub gate --rate-file` reads
    exactly this file, so a gate pass is traceable to a measure-rate run
    instead of a typed number (the 2026-11 ruling: assumed rates pass
    every gate and dub to dead air)."""
    refs_meta = {}
    if root is not None:
        ref_dir = root / "dubbed" / "_reference"
        candidates = []
        if ref_dir.is_dir():
            for spk in (report.get("per_speaker") or {}):
                candidates += [ref_dir / f"skill_{spk}" / "ref.wav",
                               ref_dir / f"ref_{spk}.wav"]
            candidates.append(ref_dir / "ref.wav")  # single-voice runs
        for c in candidates:
            if c.is_file():
                refs_meta[c.name] = hashlib.md5(c.read_bytes()).hexdigest()
    sidecar = {
        "schema": 1,
        "unit": "chars/voiced-second",
        "counting": "len(stripped line), punctuation included "
                    "(measure_rate.count_chars)",
        "rate": report["rate"],
        "per_speaker": report.get("per_speaker"),
        "duration_factor": float(os.environ.get("DUB_DURATION_FACTOR", "1.0")),
        "ref_md5": refs_meta,
        "files_measured": report["files_measured"],
        "chars": report["chars"],
        "voiced_seconds": report["voiced_seconds"],
        "mode": report["mode"],
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sidecar, indent=1),
                    encoding="utf-8")
    return path


def _measure_rate_pairs(mr, pairs: list, labels: list[str],
                        stage: str = "measure-rate") -> tuple[float, list]:
    """Shared measurement loop behind `cook dub measure-rate` and
    `cook dub gate --self-measure`: count chars per line (measure_rate's
    convention), VAD each wav's voiced span STREAMING (one wav's blocks in
    memory at a time — safe on any file size, per the resource contract),
    and return (rate chars/s, per-file rows).

    An input with NO detected speech is an error, not a rate of 0 — a silent
    take means synthesis failed, and a 0-rate would poison every downstream
    estimate that consumes it (the gate included)."""
    rows, silent = [], []
    total_chars = 0
    total_voiced = 0.0
    for (wav, text), label in zip(pairs, labels):
        chars = mr.count_chars(text)
        voiced = mr.voiced_seconds(wav)
        if chars <= 0:
            _die(f"text for {label} has no countable characters", {
                "stage": stage, "file": label})
        if voiced <= 0.0:
            silent.append(label)
            continue
        total_chars += chars
        total_voiced += voiced
        rows.append({"file": label, "voiced_seconds": round(voiced, 3),
                     "chars": chars, "rate": round(chars / voiced, 3)})
    if silent:
        _die(f"no speech detected in {len(silent)} file(s) — the take is "
             f"silent (synthesis failed?): {', '.join(silent[:5])}"
             + (" ..." if len(silent) > 5 else ""), {
                 "stage": stage, "silent_files": silent})
    if total_voiced <= 0.0:
        _die("no speech detected in any input", obj={"stage": stage})
    return total_chars / total_voiced, rows


# ----------------------------------------------------------------------------
# dub subcommand: gate — the pre-synth length gate on translations_dub.txt,
# driven by the MEASURED speech rate (ticket 05). The assumed-rate planning
# that the old length_gate.py did internally (bucketed syll/s estimates,
# ~5 chars/s in effect) is what let the 2026-10 run's thin translation pass
# and cost ~6h of rework — here the rate is an INPUT, and it is mandatory.
# Wraps stages/dub/length_gate.py IN-PROCESS (pure arithmetic, no audio
# deps). Exit 0 = pass/advisory-only; exit 1 = refused, short, over-budget,
# or coverage out of band.
# ----------------------------------------------------------------------------

def _gate_self_measure(root: Path) -> float:
    """Derive the speech rate for the gate from the run's own synthesized
    takes: pair translations_dub.txt lines with dubbed/_full/_segments/
    sent_NNNN.wav (measure_rate.pair_segments) and VAD them serially — one
    wav's streaming blocks in memory at a time, the same resource contract
    as cook dub measure-rate. Prints the measured value (the operator must
    SEE what the gate will run on), returns it as chars/s."""
    import importlib.util
    if importlib.util.find_spec("soundfile") is None:
        _die("soundfile not installed — gate --self-measure needs it for "
             "VAD. Run: pip install soundfile numpy (or measure the rate "
             "explicitly with an environment that has it)",
             obj={"stage": "gate"})
    mr = _import_stage_module("dub", "measure_rate.py",
                              "cook_stages_dub_measure")
    try:
        pairs = mr.pair_segments(root)
    except (FileNotFoundError, ValueError) as e:
        _die(f"{e} — --self-measure needs a synthesized run "
             "(dubbed/_full/_segments). Otherwise measure an audition take "
             "with `cook dub measure-rate` and pass --rate explicitly",
             obj={"stage": "gate"})
    labels = [w.relative_to(root).as_posix() for w, _ in pairs]
    rate, rows = _measure_rate_pairs(mr, pairs, labels, stage="gate")
    _log(f"gate --self-measure: {rate:.3f} chars/s "
         f"({sum(r['chars'] for r in rows)} chars / "
         f"{sum(r['voiced_seconds'] for r in rows):.1f}s voiced, "
         f"{len(rows)} take(s)) — gating by this measured value")
    return rate


def _gate_load_rate_file(path: Path, root) -> tuple[float, dict | None, str]:
    """Read a measure-rate sidecar (rate-lock). Returns (single_rate,
    per_speaker_or_None, rate_source). Dies on a missing or invalid file
    or a non-positive rate; a sidecar with a wrong rate must fail the
    gate, not pass it."""
    if not path.is_file():
        _die(f"--rate-file not found: {path}. Write one with `cook dub "
             f"measure-rate --write {path}`", obj={"stage": "gate"})
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        _die(f"--rate-file is not valid JSON ({path}): {e}",
             obj={"stage": "gate"})
    rate = data.get("rate")
    if not isinstance(rate, (int, float)) or not (rate > 0):
        _die(f"--rate-file {path} has no positive 'rate'. Regenerate it "
             "with cook dub measure-rate --write", obj={"stage": "gate"})
    per = data.get("per_speaker") or None
    if per and not all(isinstance(v, (int, float)) and v > 0
                       for v in per.values()):
        _die(f"--rate-file {path} per_speaker block has non-positive values",
             obj={"stage": "gate"})
    src = f"rate-file:{path.name}"
    if per:
        src += " (per-speaker)"
    df = data.get("duration_factor")
    if df is not None and df != float(os.environ.get("DUB_DURATION_FACTOR", "1.0")):
        _log(f"gate: rate-file was measured at duration_factor={df} but the "
             f"env now says {os.environ.get('DUB_DURATION_FACTOR', '1.0')}. "
             "Rates are df-dependent; re-measure if df changed")
    return float(rate), per, src


def _gate_load_speakers(root) -> list[str] | None:
    """dubbed/_reference/speakers.txt -> per-cue labels, or None. Length
    mismatches are the gate evaluate's error (it knows the line count)."""
    spk_file = root / "dubbed" / "_reference" / "speakers.txt"
    if not spk_file.is_file():
        _die("--rate-file per-speaker rates need dubbed/_reference/"
             "speakers.txt (one label per cue), which is missing",
             obj={"stage": "gate"})
    return [l.strip() for l in spk_file.read_text(encoding="utf-8")
            .splitlines() if l.strip()]


def cmd_dub_gate(args: argparse.Namespace) -> None:
    """Length-gate the dub translation against the MEASURED speech rate.

    Rate sources (exactly one):
      --rate CHARS_PER_SEC   a value measured by `cook dub measure-rate`
                             (audition take or synthesized run)
      --self-measure         measure the rate right here from
                             dubbed/_full/_segments (synth's takes), print
                             it, and gate by the measured value

    Everything downstream — per-cue budget factor and total coverage — is
    computed as est = count_chars(line)/rate, the reflux budget math
    (预算 = 实测率 x 窗口) inverted, in the same char convention the rate
    was calibrated in."""
    import math

    picked = [b for b in (args.self_measure,
                           getattr(args, "rate_file", None),
                           args.rate is not None) if b]
    if len(picked) > 1:
        _die("use one of --rate-file / --rate / --self-measure, not a "
             "combination", obj={"stage": "gate"})
    speakers = rates = None
    if args.self_measure:
        rate = _gate_self_measure(_video_dir(args.output_root))
        rate_source = "self-measured"
    elif getattr(args, "rate_file", None):
        rate, rates, rate_source = _gate_load_rate_file(
            Path(args.rate_file), _video_dir(args.output_root))
        if rates:
            speakers = _gate_load_speakers(_video_dir(args.output_root))
    elif args.rate is not None:
        if not getattr(args, "rate_override", False):
            _die("--rate needs --rate-override: a typed number has no "
                 "provenance and an assumed rate is what the 2026-10 run "
                 "gated on (~6h rework). Prefer `cook dub measure-rate "
                 "--write <path>` then `--rate-file <path>`",
                 obj={"stage": "gate"})
        if not math.isfinite(args.rate) or args.rate <= 0:
            _die(f"--rate must be a positive chars/s value (got {args.rate!r}) "
                 "measured with `cook dub measure-rate` — an assumed rate is "
                 "what the 2026-10 run gated on and cost ~6h of rework",
                 obj={"stage": "gate"})
        rate = float(args.rate)
        rate_source = "flag-override"
    else:
        _die("gate requires the measured speech rate: pass --rate-file PATH "
             "(from `cook dub measure-rate --write`) or --self-measure to "
             "derive it from dubbed/_full/_segments. Refusing to run on an "
             "assumed rate — that is how the 2026-10 run's thin translation "
             "passed and cost ~6h of rework", obj={"stage": "gate"})

    # --- evaluate (in-process: the gate is pure arithmetic, no audio deps) ---
    root = _video_dir(args.output_root)
    gate = _import_stage_module("dub", "length_gate.py",
                                "cook_stages_dub_gate")
    full_srt = root / "transcript" / f"{args.name}.en.full.srt"
    trans = root / "transcript" / "translations_dub.txt"
    for f in (full_srt, trans):
        if not f.exists():
            _die(f"{f} not found — the gate needs the en.full.srt cue windows "
                 "and the dub translation (write it first)",
                 obj={"stage": "gate", "missing": str(f)})
    try:
        rep = gate.evaluate(full_srt.read_text(encoding="utf-8"),
                            trans.read_text(encoding="utf-8"), rate,
                            speakers=speakers, rates=rates,
                            breath_s=getattr(args, "breath", None),
                            breath_min_window_s=getattr(args, "breath_min_window", None))
    except ValueError as e:
        _die(str(e), obj={"stage": "gate"})

    rep.update({"ok": rep["verdict"] == "pass", "rate": rate,
                "rate_source": rate_source, "stage": "gate"})
    if getattr(args, "json", False):
        _emit_json(rep)
    else:
        for line in gate.format_report(rep, rate, rate_source):
            _log(line)
    if rep["ok"]:
        print("COOK-RESULT: OK", file=sys.stderr, flush=True)
        sys.exit(0)
    summary = (f"coverage {rep['coverage'] * 100:.1f}%" if rep["coverage"] < 0.85
               or rep["coverage"] > 1.12 else
               f"{len(rep['short'])} short, {len(rep['over'])} over-budget")
    print(f"COOK-RESULT: FAIL — length gate: {summary}; rerun after fixing "
          "the flagged lines", file=sys.stderr, flush=True)
    sys.exit(1)


# ----------------------------------------------------------------------------
# dub subcommands: make-srt / merge-short / loudness-match — the three
# thin shells the video-dubbing SKILL.md already documents but the CLI
# lacked (ticket 03: contract drift; agents had to run the stage scripts
# by hand). Each forwards to the packaged stages/ implementation, so the
# product is byte-identical to running the stage directly.
# ----------------------------------------------------------------------------

def cmd_dub_make_srt(args: argparse.Namespace) -> None:
    """Write transcript/<name>.zh.dub.srt — one zh cue per non-empty line
    of translations_dub.txt, timestamps inherited from
    transcript/<name>.en.full.srt (the skill's pre-assembly SRT; full_dub's
    timeline work recomputes the real TTS timing later).

    Thin shell over stages/dub/make_zh_dub_srt.py (stdlib-only,
    in-process): cook derives the transcript/ paths from
    <output_root>/<name> and forwards; the stage's own pairing check
    (cue count == translation line count) still fires."""
    root = _video_dir(args.output_root)
    en_full = root / "transcript" / f"{args.name}.en.full.srt"
    trans = root / "transcript" / "translations_dub.txt"
    output = root / "transcript" / f"{args.name}.zh.dub.srt"
    for f in (en_full, trans):
        if not f.exists():
            _die(f"{f.name} not found: {f} — make-srt pairs "
                 f"{en_full.name} with translations_dub.txt (write the dub "
                 f"translation first)",
                 obj={"stage": "make-srt", "missing": str(f)})

    mod = _import_stage_module("dub", "make_zh_dub_srt.py",
                               "cook_stages_dub_make_srt")
    _run_stage_argv(mod, [str(en_full), str(trans), str(output)],
                    stage="make-srt")
    _emit_json({
        "ok": True,
        "output": output.relative_to(root).as_posix(),
        "cues": len(_read_srt_cues(output)),
        "inputs": {
            "en_full_srt": en_full.relative_to(root).as_posix(),
            "translations": trans.relative_to(root).as_posix(),
        },
    })


def cmd_dub_merge_short(args: argparse.Namespace) -> None:
    """Absorb sub-min-duration and punctuation-only cues into their
    neighbours — exposed on `cook dub` for the dubbing pipeline's working
    SRTs (e.g. dubbed/_full/dubbing.short.srt -> dubbing.merged.srt).

    Thin forward to stages/subtitle/subtitles.py's cmd_merge_short with the
    stage's own defaults (min-dur 1.2s, max-len 0, lang zh): the output is
    byte-identical to running `python subtitles.py merge-short` directly."""
    inp = Path(args.input)
    if not inp.is_file():
        _die(f"input SRT not found: {inp}", obj={"stage": "merge-short",
                                                 "missing": str(inp)})

    subs = _import_subtitles_module()
    import contextlib
    ns = argparse.Namespace(input=args.input, output=args.output,
                            min_dur=args.min_dur, max_len=args.max_len,
                            lang=args.lang)
    try:
        with contextlib.redirect_stdout(sys.stderr):
            subs.cmd_merge_short(ns)
    except (OSError, ValueError, RuntimeError) as e:
        _die(f"merge-short failed: {e}", obj={"stage": "merge-short"})

    out = Path(args.output)
    _emit_json({
        "ok": True,
        "input": str(inp),
        "output": str(out),
        "cues_before": len(_read_srt_cues(inp)),
        "cues_after": len(_read_srt_cues(out)) if out.is_file() else 0,
        "min_dur": args.min_dur,
        "max_len": args.max_len,
        "lang": args.lang,
    })


def cmd_dub_loudness_match(args: argparse.Namespace) -> None:
    """Per-cue loudness matching over dubbed/_full/_segments/sent_NNNN.wav
    (ffmpeg ebur128 per cue, pulled to the anchor with peak protection).
    Run once AFTER synth and BEFORE assemble — the assembler's global
    loudnorm lands the track, not the individual voices. Assembly never
    writes the synth cache (the fit sidecar architecture: atempo products
    land in _segments_fitted/), so the matched segments in _segments/
    survive any later re-assembly.

    Thin shell over stages/dub/loudness_match.py (ffmpeg via subprocess,
    otherwise stdlib — in-process). Cues already within tolerance are
    skipped, so re-running is cheap."""
    root = _video_dir(args.output_root)
    segs = root / "dubbed" / "_full" / "_segments"
    n_cues = sum(1 for p in segs.iterdir()
                 if re.fullmatch(r"sent_\d{4}\.wav", p.name)) \
        if segs.is_dir() else 0
    if n_cues == 0:
        _die("missing dubbed/_full/_segments cue wavs — run cook dub synth",
             obj={"stage": "loudness-match", "missing": str(segs)})

    mod = _import_stage_module("dub", "loudness_match.py",
                               "cook_stages_dub_loudness")
    try:
        _run_stage_argv(mod, [str(root), args.name,
                              "--anchor", str(args.anchor),
                              "--peak", str(args.peak)],
                        stage="loudness-match")
    except RuntimeError as e:  # ebur128 parse fail / ffmpeg gain failure
        _die(str(e), obj={"stage": "loudness-match"})
    _emit_json({
        "ok": True,
        "segments_dir": segs.relative_to(root).as_posix(),
        "cue_wavs": n_cues,
        "anchor_lufs": args.anchor,
        "peak_dbfs": args.peak,
    })


# ============================================================================
# CLI entry point
# ============================================================================

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cook",
        description=__doc__.split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--version", action="version", version=f"cook {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    # doctor
    sub.add_parser("doctor", help="check environment").set_defaults(func=cmd_doctor)

    # download
    pd = sub.add_parser("download", help="download video + metadata + thumbnail")
    pd.add_argument("url")
    pd.add_argument("--author", help="override <author> path segment")
    pd.add_argument("--name", help="override <video-name> and <name> stem")
    pd.add_argument("--quality", type=int, help="cap height in pixels, e.g. 1080")
    pd.add_argument("--cookies-from-browser", help="skip negotiation, use this browser")
    pd.add_argument("--cookies", help="path to a Netscape cookies.txt file for auth "
                     "(takes precedence over --cookies-from-browser)")
    pd.set_defaults(func=cmd_download)

    # extract
    pe = sub.add_parser("extract", help="extract 16kHz mono WAV")
    pe.add_argument("output_root")
    pe.add_argument("name")
    pe.set_defaults(func=cmd_extract)

    # transcribe
    pt = sub.add_parser("transcribe", help="whisperX transcription")
    pt.add_argument("output_root")
    pt.add_argument("name")
    pt.add_argument("--model", default="large-v3")
    pt.add_argument("--compute", default="auto",
                    choices=["auto", "float16", "float32", "int8"])
    pt.add_argument("--language", default="en")
    pt.add_argument("--detach", action="store_true",
                    help="run detached (survives shell timeout). Default is foreground; "
                         "use --detach when running cook directly from a terminal. When an "
                         "outer task manager (e.g. zcode background tasks) supervises the "
                         "process, leave it foreground so that manager owns the lifecycle.")
    pt.set_defaults(func=cmd_transcribe)

    # subtitles
    ps = sub.add_parser("subtitles", help="shorten+merge+biliteral+ass+cloud-srt in one shot")
    ps.add_argument("output_root")
    ps.add_argument("name")
    ps.add_argument("--mode", choices=["overlay", "bottom-bar"], default="bottom-bar",
                    help="subtitle placement. bottom-bar (default) pads a black strip below "
                         "the frame — use for dense visual content (IDE/terminal/UI demos). "
                         "overlay renders on the picture — use only for talking-head content.")
    ps.add_argument("--bar-px", type=int, default=220)
    ps.set_defaults(func=cmd_subtitles)

    # burn
    pb = sub.add_parser("burn", help="burn subtitles into video")
    pb.add_argument("output_root")
    pb.add_argument("name")
    pb.add_argument("--mode", choices=["overlay", "bottom-bar"], default="bottom-bar",
                    help="subtitle placement. bottom-bar (default) pads a black strip below "
                         "the frame; overlay renders on the picture (talking-head only).")
    pb.add_argument("--bar-px", type=int, default=220)
    pb.add_argument("--detach", action="store_true",
                    help="run detached. Default is foreground (see transcribe --detach).")
    pb.set_defaults(func=cmd_burn)

    # cover
    pc = sub.add_parser("cover", help="place cover.jpg in cooked/")
    pc.add_argument("output_root")
    pc.add_argument("name")
    pc.set_defaults(func=cmd_cover)

    # verify-align
    pva = sub.add_parser("verify-align", help="DP-align en.srt vs translations.txt")
    pva.add_argument("output_root")
    pva.add_argument("name")
    pva.set_defaults(func=cmd_verify_align)

    # verify-shipment
    pvs = sub.add_parser("verify-shipment", help="check full release set present")
    pvs.add_argument("output_root")
    pvs.add_argument("name")
    pvs.add_argument("--stage", choices=["raw", "transcript", "subtitle",
                                          "cloud-srt", "cooked", "root", "dub"])
    pvs.set_defaults(func=cmd_verify_shipment)

    # verify-subs
    pvsub = sub.add_parser(
        "verify-subs",
        help="prove the subtitle text survived shorten/merge-short/biliteral: "
             "conservation, order, timestamps, split words, duplicates, widths")
    pvsub.add_argument("output_root")
    pvsub.add_argument("name")
    pvsub.add_argument("--dub", action="store_true",
                       help="check the dub release (dubbed/_full/ and "
                            "cloud-srt/*.dub.srt) instead of the bilingual one")
    pvsub.set_defaults(func=cmd_verify_subs)

    # verify-burn / review-sheets
    pvb = sub.add_parser("verify-burn", help="compare the burned video with the raw: duration, frames, and the picture area pixel by pixel")
    pvb.add_argument("output_root")
    pvb.add_argument("name")
    pvb.add_argument("--dub", action="store_true", help="check cooked/<name>.dubbed.mp4")
    pvb.add_argument("--samples", type=int, default=14, metavar="N",
                     help="instants spread over the video to compare (default 14)")
    pvb.set_defaults(func=cmd_verify_burn)
    prs = sub.add_parser("review-sheets", help="cut one frame per cue of the burned video into contact sheets (ten cues each) and check every strip's layout")
    prs.add_argument("output_root")
    prs.add_argument("name")
    prs.add_argument("--dub", action="store_true", help="sheet the dub release (dubbed/_full/ subtitles)")
    prs.add_argument("--out", help="sheet folder (default <output-root>/_review/sheets)")
    prs.set_defaults(func=cmd_review_sheets)

    # make-zh / make-full-srt
    pmz = sub.add_parser("make-zh", help="write transcript/<name>.zh.srt from translations.txt over en.srt's timestamps")
    pmz.add_argument("output_root")
    pmz.add_argument("name")
    pmz.set_defaults(func=cmd_make_zh)
    pmf = sub.add_parser("make-full-srt", help="merge en.srt fragment cues into full-sentence cues (transcript/<name>.en.full.srt) for dubbing")
    pmf.add_argument("output_root")
    pmf.add_argument("name")
    pmf.set_defaults(func=cmd_make_full_srt)

    # show-source
    pss = sub.add_parser("show-source",
                         help="extract key fields from source.json for translation/upload context")
    pss.add_argument("output_root")
    pss.add_argument("name")
    pss.add_argument("--full", action="store_true",
                     help="don't truncate long fields (descriptions can be 10KB+)")
    pss.set_defaults(func=cmd_show_source)

    # dub group (video-dubbing skill — Chinese voiceover). Nested subcommands
    # registered below; see `cook dub --help` for the live list.
    pdub = sub.add_parser("dub", help="video-dubbing skill: Chinese voiceover pipeline")
    dub_sub = pdub.add_subparsers(dest="dub_cmd", required=True)

    pds = dub_sub.add_parser("separate",
                             help="Demucs vocal separation -> dubbed/{vocals,no_vocals}.wav")
    pds.add_argument("output_root")
    pds.add_argument("name")
    pds.add_argument("--model", default="htdemucs",
                     help="demucs model (default htdemucs; htdemucs_ft is ~1dB better but a 4-model bag needing ~20GB RAM — OOMs on 32GB machines)")
    pds.add_argument("--shifts", type=int, default=1,
                     help="number of random shifts for artifact reduction (default 1)")
    pds.add_argument("--overlap", type=float, default=0.5,
                     help="segment overlap (default 0.5; raise for cleaner output)")
    pds.add_argument("--python", help="path to a Python interpreter for running demucs "
                     "(default: sys.executable). Use this when demucs lives in a separate venv.")
    pds.add_argument("--detach", action="store_true",
                     help="run detached. Default is foreground (see transcribe --detach). "
                          "Foreground mode auto-moves the separated stems to dubbed/.")
    pds.set_defaults(func=cmd_dub_separate)

    pdv = dub_sub.add_parser("verify",
                             help="verify the dubbed/ shipment is complete")
    pdv.add_argument("output_root")
    pdv.add_argument("name")
    pdv.set_defaults(func=cmd_dub_verify)

    # scan-reference — reference-clip candidates (packaged script under --python)
    psr = dub_sub.add_parser(
        "scan-reference",
        help="rank reference-clip windows on dubbed/vocals.wav and cut the top "
             "ones into dubbed/_reference/ (cand1.wav ...); --score takes "
             "against --anchor instead of scanning")
    psr.add_argument("output_root", nargs="?", help="per-video dir (scan mode)")
    psr.add_argument("name", nargs="?", help="<name> stem (scan mode)")
    psr.add_argument("--full-band", action="store_true",
                     help="also cut 48k copies of the candidates from raw/<name>.raw.mp4")
    psr.add_argument("--win", type=float, default=15.0, help="window length in seconds")
    psr.add_argument("--top", type=int, default=3, help="candidates to cut")
    psr.add_argument("--score", nargs="+", metavar="TAKE",
                     help="score these takes against --anchor instead of scanning")
    psr.add_argument("--anchor", help="anchor wav for --score (the speaker's real voice)")
    psr.add_argument("--python", help="interpreter for the script (the IndexTTS2 venv)")
    psr.set_defaults(func=cmd_dub_scan_reference)

    # plan-merge — group short script lines before synth
    pplan = dub_sub.add_parser(
        "plan-merge",
        help="group short script lines into the 9-24-syllable band, never "
             "across two speakers; rewrites en.full.srt + translations_dub.txt "
             "+ speakers.txt together (re-run make-srt after)")
    pplan.add_argument("output_root")
    pplan.add_argument("name")
    pplan.add_argument("--max-gap", type=float, default=1.5, metavar="SECONDS",
                       help="max inter-cue pause to merge across (default 1.5)")
    pplan.add_argument("--band-max", type=int, default=24, metavar="SYLLABLES",
                       help="max syllables in a merged group (default 24)")
    pplan.set_defaults(func=cmd_dub_plan_merge)

    # check-fit — takes against their real windows, before assemble
    pcf = dub_sub.add_parser(
        "check-fit",
        help="measure every cached take against its real window (cue start -> "
             "next cue's start) before assemble; names the ones the assembler "
             "would compress")
    pcf.add_argument("output_root")
    pcf.add_argument("name")
    pcf.add_argument("--max-factor", type=float, default=1.12, metavar="RATIO",
                     help="a take longer than window x this fails the check "
                          "(default 1.12, the length gate's coverage ceiling)")
    pcf.set_defaults(func=cmd_dub_check_fit)

    # verify-takes — ASR round-trip of the synthesized takes
    pvt = dub_sub.add_parser(
        "verify-takes",
        help="transcribe each cached take back (faster-whisper) and compare "
             "with its script line; low similarity names the cue to re-synthesize")
    pvt.add_argument("output_root")
    pvt.add_argument("name")
    pvt.add_argument("--model", default="large-v3",
                     help="faster-whisper model (default large-v3; the small "
                          "coverage-audit model mis-hears cloned Chinese)")
    pvt.add_argument("--threshold", type=float, default=0.85, metavar="RATIO",
                     help="similarity under this fails the cue (default 0.85)")
    pvt.add_argument("--cues", type=int, nargs="*", metavar="N",
                     help="check only these cue numbers (default: every take)")
    pvt.add_argument("--device", default="cpu")
    pvt.add_argument("--compute-type", default="int8")
    pvt.set_defaults(func=cmd_dub_verify_takes)

    # verify-placement — where each sampled cue's first word starts
    pvp = dub_sub.add_parser(
        "verify-placement",
        help="cut each sampled cue's audio from the dubbed video at the cue's "
             "start and measure the first word's time; a late or silent cue fails")
    pvp.add_argument("output_root")
    pvp.add_argument("name")
    pvp.add_argument("--every", type=int, default=9, metavar="N",
                     help="sample every Nth cue (default 9)")
    pvp.add_argument("--cues", type=int, nargs="*", metavar="N",
                     help="also sample these cue numbers (the re-synthesized ones)")
    pvp.add_argument("--model", default="large-v3", help="faster-whisper model (default large-v3)")
    pvp.add_argument("--device", default="cpu")
    pvp.add_argument("--compute-type", default="int8")
    pvp.set_defaults(func=cmd_dub_verify_placement)

    # invalidate — drop cached takes so synth makes them again
    pin = dub_sub.add_parser(
        "invalidate",
        help="delete the cached audio of the given cues so the next synth makes "
             "them again (for a line edited after its take existed)")
    pin.add_argument("output_root")
    pin.add_argument("name")
    pin.add_argument("--cues", type=int, nargs="+", required=True, metavar="N",
                     help="cue numbers to drop")
    pin.set_defaults(func=cmd_dub_invalidate)

    # Identity-timeline pipeline (IndexTTS2). Thin wrappers over the
    # package-internal stages/dub/full_dub.py — run as a subprocess via
    # --python so the indextts/demucs venv can supply the heavy deps.
    # Helper: every dub stage needs --python (for the indextts/demucs venv).
    # The long stages (synth, assemble, and full which runs them) also get --detach.
    def _add_dub_common(parser, with_detach=False):
        parser.add_argument("output_root")
        parser.add_argument("name")
        parser.add_argument("--python",
                            help="Python interpreter for running full_dub.py (default: "
                                 "cook's own python). Use this when indextts/demucs live "
                                 "in a separate venv — e.g. --python ~/Git/index-tts/.venv/Scripts/python.exe")
        if with_detach:
            parser.add_argument("--detach", action="store_true",
                                help="run detached. Default is foreground (see transcribe --detach).")

    pdsyn = dub_sub.add_parser("synth",
                               help="Stage 1: IndexTTS2 synthesis -> dubbed/_full/_segments/")
    _add_dub_common(pdsyn, with_detach=True)
    pdsyn.add_argument("--workers", type=int, default=1, metavar="N",
                       help="N > 1 spawns N-1 band workers (descending cue order, "
                            "evenly split bands) beside the unchanged ascending "
                            "supervisor. Default 1 = single process, unchanged.")
    pdsyn.add_argument("--stagger", type=float, default=0.0, metavar="S",
                       help="seconds to space each spawned worker's model load: "
                            "worker k sleeps k*S before loading (IO-thrash guard "
                            "for simultaneous model loads). Default 0.")
    pdsyn.set_defaults(func=cmd_dub_synth)

    pdas = dub_sub.add_parser("assemble",
                              help="Stage 2: identity assembly (video never "
                                   "re-timed, auto-retime ON by default) -> "
                                   "cooked/<name>.dubbed.mp4")
    _add_dub_common(pdas, with_detach=True)
    pdas.add_argument("--keep-subs", dest="keep_subs", action="store_true",
                      help="Skip subtitle regeneration and reuse the files in "
                           "dubbed/_full/ (recovery after editing them by hand); "
                           "the ASS is still rebuilt from the on-disk bilingual SRT")
    pdas.add_argument("--no-retime", dest="no_retime", action="store_true",
                      help="Skip the automatic subtitle retime (ADR 0002) and "
                           "keep the proportional-split starts — long cues may "
                           "drift behind the speech. Default: retime runs "
                           "(degrades with a warning when faster-whisper is "
                           "missing from the --python env)")
    pdas.set_defaults(func=cmd_dub_assemble)

    pdfl = dub_sub.add_parser("full",
                              help="Run both stages: synth -> assemble")
    _add_dub_common(pdfl, with_detach=True)
    pdfl.set_defaults(func=cmd_dub_full)

    # retime: subprocess under --python (faster-whisper env).
    prt = dub_sub.add_parser(
        "retime",
        help="rewrite dubbing.bilingual.srt starts onto the real speech "
             "times (faster-whisper word timestamps on the clean pad wavs); "
             "backs up the original as .pre_retime")
    _add_dub_common(prt)
    prt.set_defaults(func=cmd_dub_retime)

    # audit-coverage: in-process forward to the packaged stage (the stage
    # module is stdlib at import; faster-whisper loads lazily in the stage).
    pac = dub_sub.add_parser(
        "audit-coverage",
        help="ASR-scan the source audio (dubbed/vocals.wav + the raw video "
             "track) and diff speech segments against the transcript cues; "
             "reports every uncovered segment as a gap (start/end/text) — "
             "the gate that catches speech the transcriber dropped under "
             "music, BEFORE translation")
    pac.add_argument("output_root")
    pac.add_argument("name")
    pac.set_defaults(func=cmd_dub_audit_coverage)

    pdmg = dub_sub.add_parser(
        "merge",
        help="merge cue groups in en.full.srt + translations_dub.txt in "
             "lockstep (the only legal merge; refuses to write unless the "
             "zh/en pairing invariants hold)")
    pdmg.add_argument("output_root")
    pdmg.add_argument("name")
    pdmg.add_argument("--group", action="append", metavar="A,B",
                      help="1-based consecutive line numbers to merge into one "
                           "cue, e.g. --group 12,13 (repeatable; after a merge "
                           "the file is renumbered, so the next --group uses "
                           "the new numbers)")
    pdmg.add_argument("--expect", action="append", metavar="SUBSTR",
                      help="substring the group's FIRST zh line must contain "
                           "(repeatable, paired with --group in flag order, "
                           "case-insensitive); guards against a numbering "
                           "shift silently merging the wrong pair")
    pdmg.set_defaults(func=cmd_dub_merge)


    # measure-rate: in-process (soundfile+numpy only — no indextts venv).
    pmr = dub_sub.add_parser(
        "measure-rate",
        help="measure the REAL speech rate (chars per voiced second) of an "
             "audition take or a whole synthesized run, via energy VAD")
    pmr.add_argument("wav", nargs="?",
                     help="audition wav (explicit mode; pair with --text)")
    pmr.add_argument("--text",
                     help="the exact text spoken in --wav (explicit mode)")
    pmr.add_argument("--from-segments", nargs=2,
                     metavar=("OUTPUT_ROOT", "NAME"),
                     help="measure a synthesized run: pairs each non-empty "
                          "line of transcript/translations_dub.txt with "
                          "dubbed/_full/_segments/sent_NNNN.wav")
    pmr.add_argument("--write", metavar="PATH",
                     help="write a rate sidecar JSON (rate + per-speaker "
                          "rates + duration_factor + ref md5s) for "
                          "`cook dub gate --rate-file`; this is the "
                          "rate-lock provenance chain")
    pmr.add_argument("--json", action="store_true",
                     help="emit the machine-readable report on stdout "
                          "(per-file voiced seconds, chars, and the rate). "
                          "Without it only a human summary goes to stderr.")
    pmr.set_defaults(func=cmd_dub_measure_rate)

    # gate: in-process length gate over the MEASURED rate (pure arithmetic).
    pgr = dub_sub.add_parser(
        "gate",
        help="pre-synth length gate on translations_dub.txt, computed "
             "against the MEASURED speech rate — refuses to run without it")
    pgr.add_argument("output_root")
    pgr.add_argument("name")
    pgr.add_argument("--rate-file", metavar="PATH",
                     help="rate sidecar written by `cook dub measure-rate "
                          "--write`; the preferred rate source (provenance: "
                          "df, ref md5s, per-speaker rates via speakers.txt)")
    pgr.add_argument("--rate", type=float, metavar="CHARS_PER_SEC",
                     help="measured chars/s; accepted ONLY together with "
                          "--rate-override (explicit escape hatch)")
    pgr.add_argument("--rate-override", action="store_true",
                     help="accept a typed --rate despite no provenance")
    pgr.add_argument("--self-measure", action="store_true",
                     help="measure the rate right here from "
                          "dubbed/_full/_segments (synth's takes), print it, "
                          "and gate by the measured value")
    pgr.add_argument("--breath", type=float, metavar="SECONDS",
                     help="breathing reserve shaved from each budgeted "
                          "window; a fully-filled budget still leaves an "
                          "audible gap before the next cue (default 0.12; a "
                          "calibration starting point, tune per voice)")
    pgr.add_argument("--breath-min-window", type=float, metavar="SECONDS",
                     help="windows at or below this skip the breathing "
                          "reserve; backchannel-tight cues overlap anyway "
                          "(default 1.2)")
    pgr.add_argument("--json", action="store_true",
                     help="emit the machine-readable report on stdout "
                          "(findings, coverage, verdict). Without it only a "
                          "human summary goes to stderr.")
    pgr.set_defaults(func=cmd_dub_gate)

    # make-srt: thin shell over the packaged stages/dub/make_zh_dub_srt.py
    # (stdlib-only, in-process). SKILL.md Step 3's pre-assembly SRT.
    pms = dub_sub.add_parser(
        "make-srt",
        help="write transcript/<name>.zh.dub.srt — zh cues on the "
             "en.full.srt timestamps (from en.full.srt + translations_dub.txt)")
    pms.add_argument("output_root")
    pms.add_argument("name")
    pms.set_defaults(func=cmd_dub_make_srt)

    # merge-short: thin forward of the subtitles module's merge-short cmd
    # (same defaults, byte-identical output to the stage run).
    pmsh = dub_sub.add_parser(
        "merge-short",
        help="absorb sub-min-duration and punctuation-only cues into "
             "neighbours (stages/subtitle/subtitles.py merge-short)")
    pmsh.add_argument("input", help="input SRT (e.g. dubbed/_full/dubbing.short.srt)")
    pmsh.add_argument("output", help="output SRT (e.g. dubbed/_full/dubbing.merged.srt)")
    pmsh.add_argument("--min-dur", type=float, default=1.2, metavar="SECONDS",
                      help="absorb cues shorter than this (and punctuation-only "
                           "cues) into a neighbour. Default 1.2s.")
    pmsh.add_argument("--max-len", type=int, default=0, metavar="CHARS",
                      help="skip a merge that would push the target cue's text "
                           "past this length (zh: width units, CJK=2 ASCII=1). "
                           "Default 0 = no check.")
    pmsh.add_argument("--lang", choices=["zh", "en"], default="zh",
                      help="when zh, --max-len is display-width units "
                           "(CJK=2, ASCII=1). Default zh.")
    pmsh.set_defaults(func=cmd_dub_merge_short)

    # loudness-match: thin shell over the packaged
    # stages/dub/loudness_match.py (ffmpeg via subprocess, in-process).
    plm = dub_sub.add_parser(
        "loudness-match",
        help="pull every dubbed/_full/_segments take to the -18.7 LUFS "
             "anchor with -1.5 dBFS peak protection (after synth, before "
             "assemble)")
    plm.add_argument("output_root")
    plm.add_argument("name")
    plm.add_argument("--anchor", type=float, default=-18.7, metavar="LUFS",
                     help="target integrated LUFS per cue (default -18.7)")
    plm.add_argument("--peak", type=float, default=-1.5, metavar="DBFS",
                     help="true-peak ceiling in dBFS (default -1.5)")
    plm.set_defaults(func=cmd_dub_loudness_match)

    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
