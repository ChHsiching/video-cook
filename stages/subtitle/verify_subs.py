"""Token reconciliation for the subtitle products, the subs block of `cook verify-shipment --content`.

After the agent finishes translating, three deterministic stages rewrite the
subtitle text: shorten, merge-short and the biliteral union. All three are
silent when they lose text. This module re-reads the products with the strict
SRT reader and proves the text survived:

  conservation  source lines joined == merged lines joined, per language
  order         every merged cue is found, in order, in the bilingual stream
                of its own layer (layer by content: a line holding CJK is ZH)
  shape         no cue cut off mid-word (a merged cue ending on a bare Han
                character where its source line goes on); no cue whose lines
                all repeat the previous cue; at most one line per language in
                a cue; width ceilings; a monotonic timeline inside the video;
                cloud-srt copies equal to the merged files
  ass           the burned subtitle file carries, on each layer, the bilingual
                SRT's lines of that language, in order, at the same starts

FUNCTIONS ONLY, the CLI lives in cook, which loads this module in-process
(standard library alone).
"""
from __future__ import annotations

import difflib
import importlib.util
import re
from pathlib import Path


def _stage(stage: str, script: str):
    """A module shipped under stages/, loaded by file path as cook loads stages."""
    path = Path(__file__).resolve().parent.parent / stage / script
    spec = importlib.util.spec_from_file_location(f"cook_stages_{stage}_{script[:-3]}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


subtitles = _stage("subtitle", "subtitles.py")

# A piece opening on one of these continues the previous piece's word
# ("睡不着觉" | "了。"); a piece ending on a dangling connective has cut off
# its object ("太多靠" | "对系统里…").
_OPENERS = "的了着过吗呢吧啊呀嘛哦啦"
_DANGLERS = "把被使向往从靠为比跟将由连替或与但而来去"
_PUNCT = "，。！？、；：…"
_TAGS = re.compile(r"\{[^}]*\}")
# A dangling connective mirrors the speech when the speaker paused there: the
# cue ending on it stays a listed cut, not a failure.
PAUSE_S = 1.0


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s)


def read(path: Path) -> list[tuple[float, float, list[str]]]:
    """Every cue of an SRT as (start, end, lines); the reader raises on a
    malformed timing line and names the cue."""
    return list(subtitles.read_srt(path))


def _gap_before(cues, n: int) -> float:
    """Seconds between cue n's end and cue n+1's start (n is 1-based)."""
    if n >= len(cues):
        return 0.0
    return cues[n][0] - cues[n - 1][1]


def _one_language(cues) -> str:
    return _norm(" ".join(" ".join(lines) for _, _, lines in cues))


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


def ass_paths(root: Path, name: str, dub: bool = False) -> list[Path]:
    """Every ASS file of the release that exists on disk, overlay or bar."""
    if dub:
        return [root / "dubbed" / "_full" / "burn.ass"]
    s = root / "subtitle"
    return [p for p in (s / f"{name}.bilingual.bar.ass", s / f"{name}.bilingual.ass") if p.is_file()]


def read_ass(path: Path) -> list[tuple[str, float, str]]:
    """(style, start, text) per Dialogue line, override tags stripped. The
    fraction of a second is read as libass reads it: every digit after the
    dot at ten milliseconds each, so `.100` is one second."""
    out = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if not line.startswith("Dialogue:"):
            continue
        fields = line[len("Dialogue:"):].split(",", 9)
        if len(fields) < 10:
            raise ValueError(f"{path.name}: malformed Dialogue line: {line[:40]!r}")
        h, m, rest = fields[1].strip().split(":")
        sec, _, frac = rest.partition(".")
        start = int(h) * 3600 + int(m) * 60 + int(sec) + int(frac or 0) / 100
        text = _TAGS.sub("", fields[9]).replace("\\N", " ").replace("\\n", " ").replace("\\h", " ")
        out.append((fields[3].strip(), start, " ".join(text.split())))
    return out


def ass_issues(path: Path, bi) -> list[str]:
    """The burned subtitle file against the bilingual SRT, layer by layer, at
    the same starts. A cue's lines reach the layers the way the generator
    places them: a two-line cue by position (first ZH, second EN), a one-line
    cue by content; `layers` in check() holds the SRT to that shape."""
    issues = []
    spoken = [d for d in read_ass(path) if d[2]]
    placed = [(start, *_placed(lines)) for start, _end, lines in bi]
    for style, k in (("ZH", 0), ("EN", 1)):
        want = [(s, t) for s, *pair in placed for t in [pair[k]] if t]
        got = [(start, text) for st, start, text in spoken if st == style]
        if len(got) != len(want):
            issues.append(f"ass: {path.name} has {len(got)} {style} lines, the bilingual SRT has {len(want)}")
        for k, ((ws, wt), (gs, gt)) in enumerate(zip(want, got), 1):
            if wt != gt or abs(ws - gs) > 0.011:
                issues.append(f"ass: {path.name} {style} line {k}: {gt[:30]!r} at {gs:.2f}s is not "
                              f"the SRT's {wt[:30]!r} at {ws:.2f}s")
    return issues[:10]


def _placed(lines: list[str]) -> tuple[str, str]:
    """(ZH text, EN text) as the generator places a cue's lines."""
    if len(lines) == 1:
        return (lines[0], "") if subtitles.has_cjk(lines[0]) else ("", lines[0])
    return (lines[0], lines[1] if len(lines) > 1 else "")


def _first_diffs(a: str, b: str, label: str) -> list[str]:
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag != "equal":
            out.append(f"conservation: {label} {tag}: source [...{a[max(0, i1 - 10):i1]}|{a[i1:i2]}|{a[i2:i2 + 10]}...] "
                       f"merged [...{b[max(0, j1 - 10):j1]}|{b[j1:j2]}|{b[j2:j2 + 10]}...]")
    return out[:5]


def _timeline(cues, label: str, video_seconds: float | None) -> list[str]:
    fmt = subtitles.fmt_ts
    out, prev_end = [], -1.0
    for n, (start, end, _) in enumerate(cues, 1):
        if end <= start:
            out.append(f"timeline: {label} cue {n}: end {fmt(end)} is not after start {fmt(start)}")
        elif start < prev_end - 1e-6:
            out.append(f"timeline: {label} cue {n}: starts {fmt(start)} before the previous cue ends")
        prev_end = max(prev_end, end)
    if video_seconds and cues and cues[-1][1] > video_seconds + 0.5:
        out.append(f"timeline: {label}: last cue ends at {fmt(cues[-1][1])}, past the video's end")
    return out


def check(root: Path, name: str, dub: bool = False, video_seconds: float | None = None) -> dict:
    """Run every reconciliation over one release. `issues` holds one string per
    finding, each opening with its check's name; `midline_cuts` lists the
    Chinese cues cut inside a source line where no rule fires."""
    paths = product_paths(root, name, dub)
    ass = ass_paths(root, name, dub)
    missing = [str(p) for p in paths.values() if not p.is_file()]
    if not ass:
        missing.append(str(root / "dubbed" / "_full" / "burn.ass" if dub
                           else root / "subtitle" / f"{name}.bilingual.bar.ass"))
    if missing:
        return {"ok": False, "mode": "dub" if dub else "bilingual", "cues": {},
                "midline_cuts": [], "issues": [f"missing: {m}" for m in missing]}

    src = {"zh": read(paths["zh_src"]), "en": read(paths["en_src"])}
    merged = {"zh": read(paths["zh_merged"]), "en": read(paths["en_merged"])}
    bi = read(paths["bilingual"])
    issues: list[str] = []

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
    zh_stream = _norm("".join("".join(l for l in lines if subtitles.has_cjk(l)) for _, _, lines in bi))
    en_stream = _norm(" ".join(" ".join(l for l in lines if l and not subtitles.has_cjk(l)) for _, _, lines in bi)).lower()
    for lang, pieces, stream, key in (("zh", merged["zh"], zh_stream, _norm),
                                      ("en", merged["en"], en_stream, lambda t: _norm(t).lower())):
        pos, lost = 0, []
        for n, (_, _, lines) in enumerate(pieces, 1):
            k = key(" ".join(lines))
            i = stream.find(k, pos)
            if i < 0:
                lost.append((n, " ".join(lines)[:30]))
            else:
                pos = i + len(k)
        issues += [f"order: {lang} merged cue {n} is not in the bilingual stream: {text!r}" for n, text in lost[:10]]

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
                    issues.append(f"split_word: zh merged cue {n} leaves an orphan: ...{t[-10:]} | {nxt[:6]}...")
                elif t[-1] in _DANGLERS and _gap_before(merged["zh"], n) < PAUSE_S:
                    issues.append(f"split_word: zh merged cue {n} ends on {t[-1]} with no object: ...{t[-12:]} | {nxt[:6]}...")
                else:
                    midline.append(n)
            if at_line_end:
                si, acc = si + 1, ""

    for n, (_, _, lines) in enumerate(bi, 1):
        zh, en = _placed(lines)
        if (len(lines) > 2 or (len(lines) == 2 and not (subtitles.has_cjk(zh) and not subtitles.has_cjk(en)))
                or subtitles.has_cjk(en)):
            issues.append(f"layers: bilingual cue {n} does not read Chinese first, English second: "
                          f"{[l[:20] for l in lines]}")
    for path in ass:
        issues += ass_issues(path, bi)

    for n in range(1, len(bi)):
        if bi[n][2] == bi[n - 1][2]:
            issues.append(f"duplicate: bilingual cue {n + 1} repeats the previous cue in both languages: "
                          f"{bi[n][2][0][:24]!r}")
    for n, (_, _, lines) in enumerate(bi, 1):
        for l in lines:
            zh_line = subtitles.has_cjk(l)
            w = subtitles.wlen(l) if zh_line else len(l)
            ceil = subtitles.ZH_WIDTH_CEIL if zh_line else subtitles.EN_WIDTH_CEIL
            if l and w > ceil:
                issues.append(f"width: bilingual cue {n}: {'Chinese' if zh_line else 'English'} line is {w} wide "
                              f"(ceiling {ceil}): {l[:24 if zh_line else 40]!r}")
    issues += _timeline(bi, "bilingual", video_seconds)

    # the upload copies are the merged files; a hand edit to one side only
    # leaves the platform subtitles telling a different story than the burn
    for lang in ("zh", "en"):
        merged_text = _one_language(merged[lang])
        if merged_text.lower() != _one_language(read(paths[f"{lang}_cloud"])).lower():
            issues.append(f"cloud_copy: {paths[f'{lang}_cloud'].name} differs from {paths[f'{lang}_merged'].name}")

    return {
        "ok": not issues,
        "mode": "dub" if dub else "bilingual",
        "cues": {"bilingual": len(bi), "zh_merged": len(merged["zh"]), "en_merged": len(merged["en"])},
        "midline_cuts": midline,
        "issues": issues,
    }

