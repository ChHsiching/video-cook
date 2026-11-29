"""Token reconciliation for the subtitle products — `cook verify-shipment --content`.

After the agent finishes translating, three deterministic stages rewrite the
subtitle text: shorten, merge-short and the biliteral union. All three are
silent when they lose text, and `cook verify-shipment` only checks that the
files exist. Two releases carried a cue nobody missed until a frame was read:
a timestamp printed as 00:30:55,1000 made the next reader skip the cue, and
shorten split "睡不着觉了。" before its final particle. This module re-reads
the products and proves the text survived:

  conservation  source lines joined == merged lines joined, per language
  order         every merged cue is found, in order, in the bilingual stream
                of its own layer (layer by content: a line holding CJK is ZH)
  shape         no 4-digit-ms timestamp; no Chinese cue cut off mid-word (a
                merged cue ending on a bare Han character where its source
                line goes on); no cue whose lines all repeat the previous
                cue; width ceilings (ZH 64, EN 184); a monotonic timeline
                inside the video; cloud-srt copies equal to the merged files

FUNCTIONS ONLY — the CLI lives in cook, which loads this module in-process
(standard library alone).
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from pathlib import Path

# 56 x1.15 and 160 x1.15: the mild-overrun band the review gate documents.
ZH_WIDTH_CEIL = 64
EN_WIDTH_CEIL = 184

_FOUR_DIGIT_MS = re.compile(r",[0-9]{4}(?!\d)")
_TIMING = re.compile(r"(\d+:\d\d:\d\d[,.]\d{1,4})\s*-->\s*(\d+:\d\d:\d\d[,.]\d{1,4})(?=\s|$)")
# A piece opening on one of these continues the previous piece's word
# ("睡不着觉" | "了。"); a piece ending on a dangling connective has cut off
# its object ("太多靠" | "对系统里…").
_OPENERS = "的了着过吗呢吧啊呀嘛哦啦"
_DANGLERS = "把被给让使向往对从靠为比跟将由连替和或与但而来去"
_PUNCT = "，。！？、；：…"
# A dangling connective mirrors the speech when the speaker paused there: the
# cue ending on it stays a listed cut, not a failure.
PAUSE_S = 1.0


def _gap_before(cues, n: int) -> float:
    """Seconds between cue n's end and cue n+1's start (n is 1-based)."""
    if n >= len(cues):
        return 0.0
    return _seconds(cues[n][0]) - _seconds(cues[n - 1][1])


def has_cjk(s: str) -> bool:
    return any(unicodedata.east_asian_width(c) in "WF" for c in s)


def width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s)


def _seconds(ts: str) -> float:
    h, m, r = ts.strip().split(":")
    s, ms = re.split(r"[,.]", r)
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 10 ** len(ms)


def load(path: Path) -> list[tuple[str, str, list[str]]]:
    """Every cue as (start, end, lines). A malformed timing line raises and
    names the cue instead of vanishing."""
    out = []
    raw = path.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
    for block in re.split(r"\n\s*\n", raw.strip()):
        lines = [l for l in block.split("\n") if l.strip()]
        if len(lines) < 3:
            continue
        m = _TIMING.match(lines[1].strip())
        if not m:
            raise ValueError(f"{path.name}: cue {lines[0]} has a malformed timing line: {lines[1]!r}")
        out.append((m.group(1), m.group(2), lines[2:]))
    return out


def product_paths(root: Path, name: str, dub: bool = False) -> dict[str, Path]:
    """The seven subtitle files of a release, by role."""
    if dub:
        full = root / "dubbed" / "_full"
        return {
            "zh_src": full / "dubbing.srt",
            "en_src": root / "transcript" / f"{name}.en.full.srt",
            "zh_merged": full / "dubbing.merged.srt",
            "en_merged": full / "dubbing.en.merged.srt",
            "bilingual": full / "dubbing.bilingual.srt",
            "zh_cloud": root / "cloud-srt" / "zh.dub.srt",
            "en_cloud": root / "cloud-srt" / "en.dub.srt",
        }
    t = root / "transcript"
    return {
        "zh_src": t / f"{name}.zh.srt",
        "en_src": t / f"{name}.en.srt",
        "zh_merged": t / f"{name}.zh.merged.srt",
        "en_merged": t / f"{name}.en.merged.srt",
        "bilingual": root / "subtitle" / f"{name}.bilingual.srt",
        "zh_cloud": root / "cloud-srt" / "zh.srt",
        "en_cloud": root / "cloud-srt" / "en.srt",
    }


def _one_language(cues) -> str:
    return _norm(" ".join(" ".join(lines) for _, _, lines in cues))


def _first_diffs(a: str, b: str, label: str) -> list[dict]:
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag != "equal":
            out.append({"check": "conservation", "detail": (
                f"{label} {tag}: source [...{a[max(0, i1 - 10):i1]}|{a[i1:i2]}|{a[i2:i2 + 10]}...] "
                f"merged [...{b[max(0, j1 - 10):j1]}|{b[j1:j2]}|{b[j2:j2 + 10]}...]")})
    return out[:5]


def _timeline(cues, label: str, video_seconds: float | None) -> list[dict]:
    out, prev_end = [], -1.0
    for n, (start, end, _) in enumerate(cues, 1):
        s, e = _seconds(start), _seconds(end)
        if e <= s:
            out.append({"check": "timeline", "detail": f"{label} cue {n}: end {end} is not after start {start}"})
        elif s < prev_end - 1e-6:
            out.append({"check": "timeline", "detail": f"{label} cue {n}: starts {start} before the previous cue ends"})
        prev_end = max(prev_end, e)
    if video_seconds and cues and _seconds(cues[-1][1]) > video_seconds + 0.5:
        out.append({"check": "timeline", "detail": f"{label}: last cue ends at {cues[-1][1]}, past the video's end"})
    return out


def check(root: Path, name: str, dub: bool = False, video_seconds: float | None = None) -> dict:
    """Run every reconciliation over one release. Returns a JSON-ready report;
    `issues` is empty when the release is clean."""
    paths = product_paths(root, name, dub)
    missing = sorted(str(p) for p in paths.values() if not p.is_file())
    if missing:
        return {"ok": False, "mode": "dub" if dub else "bilingual", "missing": missing,
                "cues": {}, "issues": []}

    src = {"zh": load(paths["zh_src"]), "en": load(paths["en_src"])}
    merged = {"zh": load(paths["zh_merged"]), "en": load(paths["en_merged"])}
    bi = load(paths["bilingual"])
    issues: list[dict] = []

    # conservation: nothing lost or invented between the sources and the
    # per-language merged files
    conserved = {}
    for lang in ("zh", "en"):
        a, b = _one_language(src[lang]), _one_language(merged[lang])
        if lang == "en":
            a, b = a.lower(), b.lower()
        conserved[lang] = a == b
        issues += _first_diffs(a, b, lang)

    # order: each merged cue, in sequence, inside the bilingual stream of its
    # own layer (the union repeats one language across the other's breaks by
    # design, so a forward search is the test, not cue-by-cue equality)
    zh_stream = _norm("".join("".join(l for l in lines if has_cjk(l)) for _, _, lines in bi))
    en_stream = _norm(" ".join(" ".join(l for l in lines if l and not has_cjk(l)) for _, _, lines in bi)).lower()
    for lang, pieces, stream, key in (("zh", merged["zh"], zh_stream, lambda t: _norm(t)),
                                      ("en", merged["en"], en_stream, lambda t: _norm(t).lower())):
        pos, lost = 0, []
        for n, (_, _, lines) in enumerate(pieces, 1):
            k = key(" ".join(lines))
            i = stream.find(k, pos)
            if i < 0:
                lost.append((n, " ".join(lines)[:30]))
            else:
                pos = i + len(k)
        for n, text in lost[:10]:
            issues.append({"check": "order", "detail": f"{lang} merged cue {n} is not in the bilingual stream: {text!r}"})

    # A Chinese cue that stops on a bare character while its source line goes
    # on is a mid-line cut. It fails the check when the cut strands half a
    # word: the piece ends on a preposition or conjunction that still needs
    # its object, or the next piece opens with a bare particle or punctuation
    # ("睡不着觉" | "了。"). The rest are listed for the eye: they read as a
    # clause broken where nobody pauses, which is a judgment the gates make.
    midline: list[int] = []
    if conserved["zh"]:
        si, acc = 0, ""
        pieces = [_norm(" ".join(lines)) for _, _, lines in merged["zh"]]
        for n, t in enumerate(pieces, 1):
            acc += t
            at_line_end = si < len(src["zh"]) and acc == _norm(" ".join(src["zh"][si][2]))
            if t and "\u4e00" <= t[-1] <= "\u9fff" and not at_line_end:
                nxt = pieces[n] if n < len(pieces) else ""
                if nxt and (nxt[0] in _OPENERS or nxt[0] in _PUNCT):
                    issues.append({"check": "split_word", "detail": (
                        f"zh merged cue {n} leaves an orphan: ...{t[-10:]} | {nxt[:6]}...")})
                elif t[-1] in _DANGLERS and _gap_before(merged["zh"], n) < PAUSE_S:
                    issues.append({"check": "split_word", "detail": (
                        f"zh merged cue {n} ends on {t[-1]} with no object: ...{t[-12:]} | {nxt[:6]}...")})
                else:
                    midline.append(n)
            if at_line_end:
                si, acc = si + 1, ""

    for key, path in paths.items():
        text = path.read_text(encoding="utf-8")
        for m in list(_FOUR_DIGIT_MS.finditer(text))[:3]:
            issues.append({"check": "timestamp", "detail": f"{path.name}: four-digit milliseconds near {text[max(0, m.start() - 9):m.end()]!r}"})

    for n in range(1, len(bi)):
        if bi[n][2] == bi[n - 1][2]:
            issues.append({"check": "duplicate", "detail": f"bilingual cue {n + 1} repeats the previous cue in both languages: {bi[n][2][0][:24]!r}"})
    for n, (_, _, lines) in enumerate(bi, 1):
        for l in lines:
            w = width(l)
            if has_cjk(l) and w > ZH_WIDTH_CEIL:
                issues.append({"check": "width", "detail": f"bilingual cue {n}: Chinese line is {w} wide (ceiling {ZH_WIDTH_CEIL}): {l[:24]!r}"})
            elif l and not has_cjk(l) and w > EN_WIDTH_CEIL:
                issues.append({"check": "width", "detail": f"bilingual cue {n}: English line is {w} wide (ceiling {EN_WIDTH_CEIL}): {l[:40]!r}"})
    issues += _timeline(bi, "bilingual", video_seconds)

    # the upload copies are the merged files; a hand edit to one side only
    # leaves the platform subtitles telling a different story than the burn
    for lang in ("zh", "en"):
        merged_text = _norm(" ".join(" ".join(l) for _, _, l in merged[lang]))
        cloud_cues = load(paths[f"{lang}_cloud"])
        cloud_text = _norm(" ".join(" ".join(l) for _, _, l in cloud_cues))
        if merged_text.lower() != cloud_text.lower():
            issues.append({"check": "cloud_copy", "detail": f"{paths[f'{lang}_cloud'].name} differs from {paths[f'{lang}_merged'].name}"})

    return {
        "ok": not issues,
        "mode": "dub" if dub else "bilingual",
        "cues": {"bilingual": len(bi), "zh_merged": len(merged["zh"]), "en_merged": len(merged["en"])},
        "midline_cuts": midline,
        "issues": issues,
    }
