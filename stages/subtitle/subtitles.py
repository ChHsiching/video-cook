#!/usr/bin/env python3
"""Subtitle post-processing: build bilingual SRT/ASS, split into pure-language
files, and keep every cue short enough for Bilibili cloud subtitles.

Commands:
    python subtitles.py biliteral   <en.srt> <zh.srt> <out_bilingual.srt>
        Merge two SRTs (zh on top, en below) into one bilingual SRT. 1:1 cue
        alignment -> fast pairwise path; mismatched cue counts -> automatic
        timestamp-union merge (short intervals that would overflow are kept
        standalone rather than dropped).

    python subtitles.py merge-short <input.srt> <output.srt> [--min-dur 1.2]
        Absorb cues shorter than --min-dur and cues whose text is only
        punctuation into the previous cue. Run after `shorten` to clean up the
        sub-second fragments and orphan punctuation that char-based splitting
        leaves behind.

    python subtitles.py ass          <bilingual.srt> <out.ass> [--bottom-bar PX]
        Convert a bilingual SRT (zh line + en line) into a styled ASS for
        hard-burning. Chinese larger on top, English smaller below. With
        --bottom-bar PX, grow the ASS play resolution by PX and place subtitles
        inside a black strip padded below the picture (no image overlap); the
        ffmpeg burn command must pad the frame to match.

    python subtitles.py split        <bilingual.srt> <out_zh.srt> <out_en.srt>
        Split a bilingual SRT back into two pure-language SRTs. WARNING: if
        the bilingual SRT was produced by `biliteral`'s timestamp-union path
        (which fires when en/zh cue counts differ), cues that had content in
        only one language get inserted into the bilingual SRT as single lines,
        and `split` will assign those to the wrong output (English lines leak
        into zh.srt). Prefer copying the per-language merged SRTs to cloud-srt/
        directly — `cook subtitles` does this. Use `split` only on pairwise
        biliteral output where cue counts matched.

    python subtitles.py shorten      <input.srt> <output.srt> [--lang {zh,en}] [--max-zh N] [--max-en N]
        Split any cue longer than the limit on sentence punctuation, then
        hard-wrap, redistributing timestamps proportionally. --lang picks
        which limit applies (zh -> --max-zh, en -> --max-en); both default
        to pipeline-safe values (zh=42 width units ~= 21 CJK chars, en=160
        ASCII chars ~= 2 wrapped ASS lines).

Length control is the whole point of `shorten` and the reason this file
exists as one module: long cues get rejected by platforms (Bilibili's limit
is ~45 Chinese chars / ~90 ASCII per cue), and whisperX occasionally emits
one cue spanning several sentences. `shorten` fixes both: split on 。！？；/.!?;,
then hard-wrap at commas when a fragment still exceeds the limit.

Comma-first hard cuts (ticket 04, nate-herk reflux): when a cue exceeds the
limit and the sentence-punctuation ladder leaves a block that STILL exceeds
it, the hard cut prefers the last clause comma (，,；;) inside the limit over
a word boundary, and only falls to the word-level cut when no such comma
exists. Judgment case, hit by BOTH the bilingual-subtitle and the dubbing
pipelines (nate-herk en cue 146 / dub Gate C round 1): the long question
"Where does that break ... right scoped API keys or whatever ..." has no
sentence punctuation, its comma clause still ran past 160 chars, and the
word-level cut split "API keys" across two cues. A comma BEYOND the limit is
not a legal cut (it would trade a length violation for term integrity) —
that specific cue was patched at the product layer; this rule narrows the
class of cues where a word-level split can break a multi-word term at all.

Sub-clauses that STILL exceed the limit after the punctuation ladder
(sentence -> clause -> dash/quote) is exhausted are hard-cut at the width
boundary, snapped to the nearest jieba word boundary when jieba is
installed (pip install video-cook[subtitle]) so a cut never splits a word
in two («…新技» / «能，…»). Without jieba the legacy width-only cut runs
and a one-time stderr warning names the fix — shorten never hard-fails on
an optional dependency.
"""
import sys
import re
import argparse

MAX_ZH = 42
MAX_EN = 160  # 2 lines of English (ASS wraps at spaces); only split cues beyond this
# Absorption ceiling for the biliteral union's short-interval merge: 56 x1.15,
# matching shorten's mild-overrun exemption and the documented ZH <=64 review
# ceiling. The union must never EMIT a cue wider than the pipeline's legal band.
_ZH_ABSORB_CEIL = 64
MIN_DUR = 1.2  # broadcast-subtitle readability floor (seconds)
# Legacy aliases for the argparse defaults below.
MAX_ZH_DEFAULT = MAX_ZH
MAX_EN_DEFAULT = MAX_EN


def wlen(s):
    """Display-width units: CJK/full-width char = 2, ASCII/half-width = 1.
    Mixed zh+en cues overflow at a lower char count than pure-CJK cues
    because ASCII chars render ~half as wide. zh length checks use this."""
    return sum(2 if ord(c) > 127 else 1 for c in s)


# ---------- SRT parsing ----------

_TS_RE = re.compile(r"(\d+):(\d\d):(\d\d)[,.](\d{1,4})")


def parse_ts(tc: str) -> float:
    """SRT timestamp to seconds. One to four fractional digits are accepted
    under either separator and read as a fraction of a second (`.1000` is
    100 ms; the old 3-digit-only pattern read it as 1000 ms)."""
    m = _TS_RE.fullmatch(tc.strip())
    if not m:
        raise ValueError(f"bad SRT timestamp: {tc!r}")
    h, mn, s, frac = m.groups()
    return int(h) * 3600 + int(mn) * 60 + int(s) + int(frac) / 10 ** len(frac)


def fmt_ts(ts: float) -> str:
    """Seconds to HH:MM:SS,mmm in integer milliseconds, so a fractional part
    that rounds up to 1000 ms carries into the seconds. The float form
    printed 00:30:55,1000 for 1855.9995 and the next reader dropped the cue."""
    ms = int(round(ts * 1000))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def read_srt(path: str):
    """Yield (start, end, [text_lines]). A block whose timing line is not two
    well-formed timestamps raises and names the block: skipping it removed
    a whole cue with no other signal (a 4-digit-ms start time)."""
    with open(path, encoding="utf-8") as f:
        raw = f.read()
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    for block in re.split(r"\n\s*\n", raw.strip()):
        lines = [l for l in block.strip().split("\n") if l.strip()]
        if len(lines) < 3:
            continue
        tc = lines[1]
        m = re.match(r"(\d+:\d\d:\d\d)([,.])(\d{1,4})\s*-->\s*(\d+:\d\d:\d\d)([,.])(\d{1,4})(?=\s|$)", tc.strip())
        if not m:
            raise ValueError(f"{path}: cue {lines[0]} has a malformed timing line: {tc!r}")
        if len(m.group(3)) == 4 or len(m.group(6)) == 4:
            raise ValueError(f"{path}: cue {lines[0]} has a four-digit millisecond field: {tc!r}")
        yield (parse_ts(m.group(1) + m.group(2) + m.group(3)),
               parse_ts(m.group(4) + m.group(5) + m.group(6)), lines[2:])


def write_srt(path: str, cues):
    """cues: list of (start, end, text). Writes sequential index.
    Outputs LF line endings (Bilibili accepts LF). Filters empty cues."""
    out = []
    i = 0
    for start, end, text in cues:
        if not text or not text.strip():
            continue  # skip empty cues — they break Bilibili upload
        i += 1
        out.append(f"{i}\n{fmt_ts(start)} --> {fmt_ts(end)}\n{text}")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n\n".join(out) + "\n")


# ---------- merge-short: absorb sub-MIN_DUR and punctuation-only cues ----------

def _is_punct_only(t: str) -> bool:
    return bool(t) and not re.search(r"[A-Za-z0-9\u4e00-\u9fff]", t)


def _join_sep(left: str, right: str) -> str:
    """Separator between two cue texts merged onto one line. Chinese takes
    none: a half-width space between two full-width characters renders as a
    visible gap on screen. A space goes in only where a side meets an ASCII
    word character."""
    if not left or not right:
        return ""
    if ord(left[-1]) > 127 and ord(right[0]) > 127:
        return ""
    return " "


def _merge_pass(cues, min_dur, max_len=0, width_aware=False):
    """Single pass: absorb any cue whose duration < min_dur or whose text is
    punctuation-only into a neighbour. Prefers the previous cue; if max_len > 0
    and merging into the previous would overflow it, tries the next cue
    instead; if both overflow, leaves the short cue standalone (it carries
    real content that can't be dropped). When width_aware=True, uses wlen().
    A short cue is dropped as a repeat only when its text equals its
    neighbour's exactly: a substring test also swallowed real lines (a spoken
    "对。" after a line that happened to contain 对)."""
    mlen = wlen if width_aware else len
    out = []
    i = 0
    pending = list(cues)
    # forward pass absorbing into previous
    for s, e, lines in pending:
        text = " ".join(lines).strip() if isinstance(lines, list) else lines.strip()
        dur = e - s
        absorb = dur < min_dur or _is_punct_only(text)
        if out and absorb:
            ps, pe, pt = out[-1]
            sep = "" if _is_punct_only(text) or _is_punct_only(pt) else _join_sep(pt, text)
            candidate = (pt + sep + text).strip() if (text and text != pt) else pt
            if max_len and mlen(candidate) > max_len and not _is_punct_only(text):
                out.append([s, e, text])  # keep standalone, will try backward merge below
            else:
                out[-1] = (ps, e, candidate)
        else:
            out.append([s, e, text])
    # backward pass: short cues left standalone by the forward pass try merging
    # into the next cue instead
    if max_len:
        for j in range(len(out) - 2, -1, -1):
            s, e, text = out[j]
            dur = e - s
            if dur >= min_dur and not _is_punct_only(text):
                continue
            ns, ne, nt = out[j + 1]
            sep = "" if _is_punct_only(text) or _is_punct_only(nt) else _join_sep(text, nt)
            candidate = (text + sep + nt).strip() if (text and text != nt) else nt
            if mlen(candidate) <= max_len:
                out[j] = (s, ne, candidate)
                del out[j + 1]
    return out


def cmd_merge_short(args):
    cues = list(read_srt(args.input))
    # convert read_srt's (start, end, [lines]) into (start, end, text) for merging
    flat = [(s, e, " ".join(lines).strip()) for s, e, lines in cues]
    wa = args.lang == "zh"
    merged = _merge_pass(flat, args.min_dur, args.max_len, width_aware=wa)
    # iterate to stable — one pass may leave a fresh short cue
    for _ in range(3):
        new = _merge_pass(merged, args.min_dur, args.max_len, width_aware=wa)
        if len(new) == len(merged):
            break
        merged = new
    out = [(s, e, t) for s, e, t in merged if t and t.strip()]
    write_srt(args.output, out)
    durs = [e - s for s, e, _ in out]
    short_count = sum(1 for d in durs if d < args.min_dur)
    print(f"[merge-short] {len(cues)} -> {len(out)} cues, "
          f"min {min(durs):.2f}s, <{args.min_dur}s 的 {short_count} 条 -> {args.output}")


# ---------- biliteral: merge two SRTs (pairwise if aligned, else by timestamp) ----------

def _merge_pairwise(en_cues, zh_cues):
    """Fast path: both SRTs share segmentation -> pair cue i with cue i."""
    out = []
    for (start, end, en_lines), (_zs, _ze, zh_lines) in zip(en_cues, zh_cues):
        zh_text = " ".join(zh_lines).strip()
        en_text = " ".join(en_lines).strip()
        out.append((start, end, f"{zh_text}\n{en_text}"))
    return out


def _active_text(cues, t):
    """Text of the cue whose [start, end) contains t; prefer the
    latest-starting overlapping cue. '' if none."""
    best = None
    for s, e, lines in cues:
        if s <= t < e and (best is None or s >= best[0]):
            best = (s, e, " ".join(lines).strip())
    return best[2] if best else ""


def _merge_by_timestamp(en_cues, zh_cues):
    """Fallback path: en and zh have different granularity (e.g. shorten ran
    independently on each). Union all cue boundaries -> atomic intervals; each
    interval takes the active zh + active en text; coalesce consecutive
    identical (zh, en) pairs; absorb sub-MIN_DUR and punctuation-only intervals
    into the previous cue (extending its time). Content is never dropped to
    fit a length limit — an interval whose text would overflow is kept as a
    standalone cue instead. Counts how many short intervals could not be
    absorbed so the caller can surface it."""
    bounds = sorted({c[0] for c in en_cues + zh_cues} | {c[1] for c in en_cues + zh_cues})
    iv = [(s, e, _active_text(zh_cues, (s + e) / 2), _active_text(en_cues, (s + e) / 2))
          for s, e in zip(bounds[:-1], bounds[1:]) if e - s > 1e-6]

    # coalesce identical consecutive (zh, en) pairs
    coal = []
    for s, e, z, x in iv:
        if coal and z == coal[-1][2] and x == coal[-1][3]:
            coal[-1] = (coal[-1][0], e, z, x)
        else:
            coal.append([s, e, z, x])

    # absorb short / punct-only intervals into the previous cue, length-aware.
    # Punct-only intervals are always safe to drop their text (carry no
    # meaning). Meaningful short intervals merge only when they fit; if they
    # would overflow the previous cue, keep them standalone rather than lose
    # the text — content correctness beats a clean one-cue merge.
    #
    # Two guards keep the absorbed text legal (both learned the hard way):
    # 1. Width ceiling 64 = 56 x1.15, the same exemption band shorten and the
    #    documented ZH <=64 review ceiling use. The old MAX_ZH*2 (=84) let
    #    absorbed cues reach widths the single-line ZH band cannot render.
    # 2. Continuation awareness: a short interval whose text stays active in
    #    the NEXT interval is a boundary sliver (one language's cue starts a
    #    few ms/100s of ms before the other's boundary). Its text is about to
    #    be shown in full by the following cue — merging it into the previous
    #    cue as well made the same clause display twice back-to-back. Skip
    #    the merge for the continuing language; the text survives next cue.
    out = []
    kept_short = 0
    for i, (s, e, z, x) in enumerate(coal):
        dur = e - s
        both_punct = _is_punct_only(z) and _is_punct_only(x)
        if out and (dur < MIN_DUR or both_punct):
            nxt = coal[i + 1] if i + 1 < len(coal) else None
            z_continues = nxt is not None and z and z == nxt[2]
            x_continues = nxt is not None and x and x == nxt[3]
            ps, pe, pz, px = out[-1]
            new_z, new_x = pz, px
            fit = True
            if z and z not in pz and not z_continues:
                cand = (pz + _join_sep(pz, z) + z).strip() if pz else z
                if wlen(cand) <= _ZH_ABSORB_CEIL:    # width-aware overflow guard
                    new_z = cand
                else:
                    fit = False
            if x and x not in px and not x_continues:
                cand = (px + " " + x).strip() if px else x
                # 160 x1.15 = 184, matching the EN exemption band the review
                # gate allows (same symmetry as the ZH ceiling above).
                if len(cand) <= int(MAX_EN * 1.15):
                    new_x = cand
                else:
                    fit = False
            if both_punct or fit:
                out[-1] = (ps, e, new_z, new_x)    # absorb: extend time, text merged
            else:
                out.append([s, e, z, x])           # overflow: keep standalone, don't drop
                kept_short += 1
        else:
            out.append([s, e, z, x])

    # dedup: if adjacent cues share the same ZH text, merge them — keep ZH
    # once, union the EN text. This prevents the "stuttering" where one ZH
    # sentence repeats because the EN spanned two cues. ZH is necessarily
    # identical here (it's the merge key), so only EN can overflow — union the
    # EN only if it fits; otherwise leave the EN on its own cue (the ZH repeats
    # across them, which is the union design for a long ZH over short EN cues).
    deduped = []
    for s, e, z, x in out:
        if deduped and z and z == deduped[-1][2]:
            ps, pe, pz, px = deduped[-1]
            if x and x != px:
                cand = (px + " " + x).strip() if px else x
                if len(cand) <= MAX_EN:
                    deduped[-1] = (ps, e, pz, cand)   # fits: union EN, ZH stays once
                else:
                    deduped.append([s, e, z, x])       # overflow: keep separate, ZH repeats
            else:
                deduped[-1] = (ps, e, pz, px)          # EN identical: pure time extension
        else:
            deduped.append([s, e, z, x])
    out = deduped

    return ([(s, e, _bilingual_text(z, x)) for s, e, z, x in out if (z or x)],
            kept_short)


def _bilingual_text(zh: str, en: str) -> str:
    """Lay out zh + en as a bilingual cue. Both present -> zh on top, en below
    (the ass/split commands read line 0 as zh, line 1 as en). Only one present
    -> place it on its own line so downstream length checks don't misread an
    English-only cue as an over-length zh line."""
    if zh and en:
        return f"{zh}\n{en}"
    return zh or en


def cmd_biliteral(args):
    en_cues = list(read_srt(args.en))
    zh_cues = list(read_srt(args.zh))
    if len(en_cues) == len(zh_cues):
        out = _merge_pairwise(en_cues, zh_cues)
        path = "pairwise (1:1 aligned)"
        note = ""
    else:
        out, kept_short = _merge_by_timestamp(en_cues, zh_cues)
        path = (f"timestamp-union (en={len(en_cues)}, zh={len(zh_cues)} mismatch)")
        note = f", {kept_short} short interval(s) kept standalone (would overflow)" if kept_short else ""
    write_srt(args.output, out)
    print(f"[biliteral] {path}{note}: {len(out)} cues -> {args.output}")


# ---------- ass: bilingual SRT -> styled ASS ----------

# Layout constants (ASS script coordinates, assuming a 1920x1080 source frame).
PLAY_RES_X = 1920
PLAY_RES_Y = 1080

# In-bar mode the subtitle sits inside the padded bottom bar, so its
# vertical margin is measured from the bottom of the bar. Without a bar
# the margin is measured from the bottom of the picture itself.
ZH_MARGINV_OVERLAY = 70   # zh baseline above bottom edge (overlay mode)
EN_MARGINV_OVERLAY = 130  # en baseline above bottom edge (overlay mode)
ZH_MARGINV_BAR = 140      # zh baseline above the bar's bottom edge
EN_MARGINV_BAR = 48       # en baseline: leaves gap below ZH (2-line EN top ~94 < ZH bottom ~108)


def ass_header(bottom_bar: int = 0, fontsize: int = 64, marginv: int | None = None) -> str:
    """Build the ASS [Script Info] + [V4+ Styles] header.

    bottom_bar=0 (default): overlay mode — subtitles render over the picture,
    PlayResY stays 1080. bottom_bar>0: the bar's height is added to PlayResY
    so the subtitle coordinate system extends into the bar; ffmpeg then pads
    the frame with a black strip of that height before burning the ASS.

    fontsize overrides the ZH Style's Fontsize (default 64). EN is always 44.
    marginv overrides the ZH Style's MarginV. When None, uses the mode default
    (ZH_MARGINV_BAR for bar, ZH_MARGINV_OVERLAY for overlay).
    """
    res_y = PLAY_RES_Y + bottom_bar
    if marginv is not None:
        zh_v = marginv
    elif bottom_bar > 0:
        zh_v = ZH_MARGINV_BAR
    else:
        zh_v = ZH_MARGINV_OVERLAY
    en_v = EN_MARGINV_BAR if bottom_bar > 0 else EN_MARGINV_OVERLAY
    return f"""[Script Info]
Title: Bilingual ZH-EN
ScriptType: v4.00+
WrapStyle: 0
ScaledBorderAndShadow: yes
PlayResY: {res_y}
PlayResX: {PLAY_RES_X}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: ZH,Microsoft YaHei,{fontsize},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,3,1,2,60,60,{zh_v},1
Style: EN,Arial,44,&H00E0E0E0,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,1,2,60,60,{en_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def ass_ts(ts: float) -> str:
    """float seconds -> ASS timestamp H:MM:SS.CS."""
    h = int(ts // 3600)
    m = int(ts % 3600) // 60
    s = ts % 60
    return f"{h:d}:{m:02d}:{int(s):02d}.{int(round((s - int(s)) * 100)):02d}"


def cmd_ass(args):
    events = []
    n = 0
    misrouted = 0
    for start, end, text_lines in read_srt(args.input):
        s, e = ass_ts(start), ass_ts(end)
        # The biliteral union can emit single-language cues (one track has no
        # active text in that window). Route by CONTENT, not line position: a
        # lone English line dropped into the ZH layer renders in the wrong
        # font/position and leaves the EN band empty (seen in the wild).
        zh, en = "", ""
        if len(text_lines) >= 2:
            zh, en = text_lines[0], text_lines[1]
        elif len(text_lines) == 1:
            if any(ord(c) > 127 for c in text_lines[0]):
                zh = text_lines[0]
            else:
                en = text_lines[0]
        events.append(f"Dialogue: 0,{s},{e},ZH,,0,0,0,,{zh}")
        events.append(f"Dialogue: -1,{s},{e},EN,,0,0,0,,{en}")
        if zh and all(ord(c) < 128 for c in zh):
            misrouted += 1
        if en and any(ord(c) > 127 for c in en):
            misrouted += 1
        n += 1
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(ass_header(args.bottom_bar, args.fontsize, args.marginv))
        f.write("\n".join(events))
    print(f"[ass] {n} cues (x2 layers) -> {args.output}")
    if misrouted:
        print(f"[ass] WARNING: {misrouted} misrouted event(s) — ZH layer holds "
              f"ASCII-only text or EN layer holds CJK; inspect the input SRT",
              file=sys.stderr)
    if args.bottom_bar > 0:
        print(
            f"[ass] bottom-bar mode: PlayResY={PLAY_RES_Y + args.bottom_bar}. "
            f"Pad the frame with `pad=iw:ih+{args.bottom_bar}:black` before burning.",
            file=sys.stderr,
        )


# ---------- split: bilingual SRT -> two pure-language ----------

def cmd_split(args):
    zh_out, en_out = [], []
    for start, end, text_lines in read_srt(args.input):
        zh_text = text_lines[0] if len(text_lines) > 0 else ""
        en_text = text_lines[1] if len(text_lines) > 1 else ""
        zh_out.append((start, end, zh_text.strip()))
        en_out.append((start, end, en_text.strip()))
    write_srt(args.out_zh, zh_out)
    write_srt(args.out_en, en_out)
    print(f"[split] zh {len(zh_out)} cues -> {args.out_zh}")
    print(f"[split] en {len(en_out)} cues -> {args.out_en}")


# ---------- shorten: split long cues, hard-wrap, redistribute time ----------

def split_zh(text, limit=MAX_ZH_DEFAULT):
    """Split Chinese text into fragments under `limit` WIDTH units (wlen).
    Splits at sentence punctuation (。！？；), then clause punctuation (，、：),
    then em-dash/quote boundaries (—— ""). A sub-clause still over the limit
    after the ladder is exhausted is emitted whole — pack_zh hard-cuts it,
    snapped to the nearest jieba word boundary (see pack_zh)."""
    parts = re.split(r"(?<=[。！？；])", text)
    parts = [p.strip() for p in parts if p.strip()]
    refined = []
    for p in parts:
        if wlen(p) <= limit:
            refined.append(p)
            continue
        subs = re.split(r"(?<=[，、：])", p)
        subs = [s.strip() for s in subs if s.strip()]
        if all(wlen(s) <= limit for s in subs):
            refined.extend(subs)
            continue
        for s in subs:
            if wlen(s) <= limit:
                refined.append(s)
                continue
            ss = re.split(r"(?<=[——""])", s)
            refined.extend(x.strip() for x in ss if x.strip())
    return refined


def split_en(text, limit=MAX_EN_DEFAULT):
    parts = re.split(r"(?<=[.!?;])\s+", text)
    parts = [p.strip() for p in parts if p.strip()]
    refined = []
    for p in parts:
        if len(p) <= limit:
            refined.append(p)
            continue
        # long sentence with no internal sentence punctuation -> split at commas
        subs = re.split(r"(?<=,)\s+", p)
        refined.extend(s.strip() for s in subs if s.strip())
    return refined


# Soft clause punctuation the hard cut prefers over a word boundary
# (ticket 04). Full-width ，and ；are normally consumed upstream by the
# punctuation ladder; ASCII , and ; (and full-width chars surviving an
# English-side split) are exactly the ones that reach the hard cut.
_SOFT_BREAK = "，,；;"


def _last_comma_cut(p: str, limit: int, width_two: bool) -> int:
    """Char index just past the last soft clause punct (，,；;) whose prefix
    still fits `limit` length units, or 0 when none exists — the caller then
    keeps its legacy word-level/width cut. `width_two=True` counts width
    units (wlen, CJK=2) like pack_zh; False counts chars like pack. A comma
    past the limit is never returned: cutting there would trade a length
    violation for term integrity (see the module docstring's judgment case).
    """
    best, w = 0, 0
    for i, c in enumerate(p):
        w += 2 if (width_two and ord(c) > 127) else 1
        if w > limit:
            break
        if c in _SOFT_BREAK:
            best = i + 1
    return best


def pack(parts, limit):
    """Greedily pack fragments into chunks under `limit` chars (English).
    Word-boundary safe: never splits a word mid-character. A piece that
    itself exceeds the limit (hard cut) prefers the last clause comma
    within the limit over a word boundary (ticket 04 — keeps multi-word
    terms like "API keys" off a cue boundary); without a comma in range
    the legacy last-space cut runs unchanged."""
    chunks, buf = [], ""
    for p in parts:
        cand = (buf + " " + p) if buf else p
        if len(cand) <= limit:
            buf = cand
            continue
        if buf:
            chunks.append(buf)
            buf = ""
        while len(p) > limit:
            # comma-first: a clause boundary beats the last space (the
            # space cut is free to split "API keys" mid-term)
            cut = _last_comma_cut(p, limit, width_two=False)
            if cut < 2:
                cut = p.rfind(" ", 0, limit)
                if cut <= 0:
                    cut = limit
            chunks.append(p[:cut])
            p = p[cut:].lstrip()
        buf = p
    if buf:
        chunks.append(buf)
    return [c.strip() for c in chunks if c.strip()]


# Width a word-boundary snap may overshoot the split limit by. Same budget
# the punctuation guard uses: at the pipeline's 56 limit a chunk can never
# cross the 64 ceiling (= 56 x 1.15, the documented ZH review band).
_WB_MAX_OVERSHOOT = 8

# Sentence-ending punctuation. A clause that ends here and fits the legal
# band (limit + overshoot) is a complete sentence and stays whole: the width
# cut below once split "睡不着觉了。" before its final particle.
_SENT_END = "。！？；…”’」』）)"

_jieba = None          # cached module after first successful import
_jieba_missing = False # latched once the degradation warning has fired


def _word_boundaries(text: str):
    """Char offsets of `text` where a cut keeps the chars on both sides in
    different jieba tokens (word boundary). Returns None when jieba is not
    installed — the caller then keeps the legacy width-only hard cut and we
    warn once on stderr, the same degrade-with-a-warning contract the other
    optional-dependency stages use."""
    global _jieba, _jieba_missing
    if _jieba is None and not _jieba_missing:
        try:
            import logging
            import jieba
            jieba.setLogLevel(logging.ERROR)  # silence prefix-dict build spam
            _jieba = jieba
        except ImportError:
            _jieba_missing = True
            print("[shorten] WARNING: jieba is not installed — over-length "
                  "sub-clauses are hard-cut at the width boundary and words "
                  "may be split mid-way (seen as broken cues like 「技」「能」). "
                  "Install it with: pip install video-cook[subtitle]",
                  file=sys.stderr)
    if _jieba is None:
        return None
    cuts, pos = set(), 0
    for tok in _jieba.cut(text):
        pos += len(tok)
        cuts.add(pos)
    return cuts


def _snap_cut_to_word(p: str, cut: int, bounds, limit: int) -> int:
    """Snap a width-boundary cut to the nearest jieba word boundary in `p`
    (the punctuation ladder is exhausted; this is the must-cut path, and a
    bare-character cut splits words like 「技」「能」). Searches both sides of
    the cut; advancing right is capped so the chunk stays within
    limit + _WB_MAX_OVERSHOOT width units (the 64 band at limit 56).
    Retreating left only shortens the chunk and is always allowed. Ties go
    left (under-limit beats fuller). Falls back to `cut` unchanged when no
    boundary exists on either side (pathological single-token runs)."""
    if cut >= len(p) or cut in bounds:
        return cut
    left = next((b for b in range(cut - 1, 0, -1) if b in bounds), 0)
    right = 0
    for b in range(cut + 1, len(p) + 1):
        if wlen(p[:b]) > limit + _WB_MAX_OVERSHOOT:
            break
        if b in bounds:
            right = b
            break
    if right and right - cut < cut - left:
        return right
    return left or cut


def pack_zh(parts, limit):
    """Width-aware packer for Chinese (wlen: CJK=2, ASCII=1).
    No space joiner (Chinese has no spaces). Fragments exceeding the limit
    after split_zh's punctuation splitting are hard-cut at the width
    boundary, snapped to the nearest jieba word boundary when jieba is
    available (see _snap_cut_to_word). Before that width cut fires, the
    last clause comma within the limit wins (ticket 04) — ASCII commas and
    semicolons slip past split_zh's full-width clause ladder, and cutting
    at them keeps multi-word terms off a cue boundary."""
    chunks, buf = [], ""
    for p in parts:
        cand = (buf + p) if buf else p
        if wlen(cand) <= limit:
            buf = cand
            continue
        if buf:
            chunks.append(buf)
            buf = ""
        while wlen(p) > limit:
            if wlen(p) <= limit + _WB_MAX_OVERSHOOT and p.rstrip()[-1:] in _SENT_END:
                break  # complete sentence inside the legal band: no cut
            # comma-first: a clause boundary beats the width cut
            ccut = _last_comma_cut(p, limit, width_two=True)
            if ccut >= 2:
                chunks.append(p[:ccut])
                p = p[ccut:].lstrip()
                continue
            w, cut = 0, 0
            for i, c in enumerate(p):
                w += 2 if ord(c) > 127 else 1
                if w > limit:
                    break
                cut = i + 1
            if cut == 0:
                cut = 1
            # Word-boundary guard: if the cut lands inside an ASCII letter run,
            # retreat to the last space within the limit so embedded English
            # words (product names, commands, config filenames) stay whole.
            if cut < len(p) and p[cut - 1].isascii() and p[cut].isascii() and p[cut].isalpha():
                last_space = p.rfind(' ', 0, cut)
                if last_space > 0:
                    cut = last_space
            # Word-boundary guard, CJK: snap the cut to the nearest jieba word
            # boundary so the must-cut path never emits half a word. No-op
            # without jieba (degraded mode keeps the legacy hard cut above).
            bounds = _word_boundaries(p)
            if bounds is not None:
                cut = _snap_cut_to_word(p, cut, bounds, limit)
            # Punctuation guard: a width-boundary cut can land right BEFORE a
            # punctuation run, leaving the next chunk to start with "，本质…"
            # — a leading-punct cue that reads as a stray mark. Consume the
            # run into this chunk, capped (together with any word-snap
            # overshoot) at _WB_MAX_OVERSHOOT extra width units so the chunk
            # can never cross the 64 ceiling at the pipeline's 56 split limit
            # (56 + 8); a few units over the
            # split limit is far cheaper than an orphaned comma.
            over = max(0, wlen(p[:cut]) - limit)
            w_extra = 0
            while (cut < len(p) and p[cut] in "，。、：；！？——…）】”>),.;:!?\"'"
                   and over + w_extra + (2 if ord(p[cut]) > 127 else 1) <= _WB_MAX_OVERSHOOT):
                w_extra += 2 if ord(p[cut]) > 127 else 1
                cut += 1
            chunks.append(p[:cut])
            p = p[cut:]
        buf = p
    if buf:
        chunks.append(buf)
    return [c.strip() for c in chunks if c.strip()]


def cmd_shorten(args):
    """Split long cues at punctuation into single-line cues (one zh line each).
    Time is allocated by display-width proportion (more accurate than raw char
    count for mixed zh+en). The cue's [start, end] window is preserved — only
    its internal segments get proportional slices."""
    out, idx = [], 0
    cues = list(read_srt(args.input))
    is_zh = args.lang == "zh"
    mlen = wlen if is_zh else len
    for start, end, text_lines in cues:
        text = " ".join(text_lines).strip()
        dur = end - start
        if mlen(text) <= args.limit * 1.15:
            idx += 1
            out.append((start, end, text))
            continue
        splitter = (lambda t: split_zh(t, args.limit)) if is_zh else (lambda t: split_en(t, args.limit))
        packer = pack_zh if is_zh else pack
        parts = packer(splitter(text), args.limit) or [text]
        total = sum(mlen(p) for p in parts) or 1
        cur = start
        for p in parts:
            seg_end = min(cur + dur * (mlen(p) / total), end)
            idx += 1
            out.append((cur, seg_end, p))
            cur = seg_end
    write_srt(args.output, out)
    print(f"[shorten] {idx} cues (was {len(cues)}) -> {args.output}")


# ---------- CLI ----------

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("biliteral")
    p.add_argument("en")
    p.add_argument("zh")
    p.add_argument("output")
    p.set_defaults(func=cmd_biliteral)

    p = sub.add_parser("merge-short")
    p.add_argument("input")
    p.add_argument("output")
    p.add_argument("--min-dur", type=float, default=1.2, metavar="SECONDS",
                   help="Absorb cues shorter than this duration (and "
                        "punctuation-only cues) into a neighbour. "
                        "Default 1.2s — the broadcast-subtitle readability floor.")
    p.add_argument("--max-len", type=int, default=0, metavar="CHARS",
                   help="Skip a merge that would push the target cue's text "
                        "past this many characters (tries the other neighbour, "
                        "else leaves the short cue standalone). For zh this is "
                        "width units (CJK=2, ASCII=1). Default 0 = no check.")
    p.add_argument("--lang", choices=["zh", "en"], default="zh",
                   help="When zh, max-len is treated as display-width units "
                        "(CJK=2, ASCII=1) so mixed zh+en cues don't overflow.")
    p.set_defaults(func=cmd_merge_short)

    p = sub.add_parser("ass")
    p.add_argument("input")
    p.add_argument("output")
    p.add_argument(
        "--bottom-bar",
        type=int,
        default=0,
        metavar="PX",
        help="Pad a black bar of this many pixels below the picture and put the "
        "subtitles inside it (no overlap with the image). Default 0 = overlay "
        "subtitles onto the picture as before. When set, the ASS PlayResY grows "
        "by this many pixels and you must pad the frame with ffmpeg before burning "
        "(see SKILL.md Step 5).",
    )
    p.add_argument(
        "--fontsize",
        type=int,
        default=64,
        metavar="PX",
        help="ZH subtitle font size (default 64). EN is always 44.",
    )
    p.add_argument(
        "--marginv",
        type=int,
        default=None,
        metavar="PX",
        help="ZH vertical margin from the bottom edge. When omitted, uses the "
        "mode default (140 for bottom-bar, 70 for overlay) — every pipeline "
        "caller keeps the default, so the bilingual release and the dub burn "
        "share one layout. Override only for a custom placement.",
    )
    p.set_defaults(func=cmd_ass)

    p = sub.add_parser("split")
    p.add_argument("input")
    p.add_argument("out_zh")
    p.add_argument("out_en")
    p.set_defaults(func=cmd_split)

    p = sub.add_parser("shorten")
    p.add_argument("input")
    p.add_argument("output")
    p.add_argument("--lang", choices=["zh", "en"], default="zh")
    p.add_argument("--max-zh", type=int, default=MAX_ZH_DEFAULT)
    p.add_argument("--max-en", type=int, default=MAX_EN_DEFAULT)
    p.set_defaults(func=cmd_shorten)

    args = parser.parse_args()
    if args.cmd == "shorten":
        args.limit = args.max_zh if args.lang == "zh" else args.max_en
    args.func(args)


if __name__ == "__main__":
    main()
