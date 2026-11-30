# Changelog

## 0.9.4 (2026-11-30)

Subtitle-stage fixes and pre-gate checks (2026-11 Pi creators run reflux):

- **subtitles: timestamp carry.** `fmt_ts` works in integer milliseconds.
  The float form printed `00:30:55,1000` for 1855.9995 and the next reader
  dropped the cue. A release once shipped with a whole subtitle line missing.
- **subtitles: malformed timing lines raise.** `read_srt` names the block
  instead of skipping it, and refuses a four-digit millisecond field.
  `parse_ts` reads one to four fractional digits as a fraction of a second.
- **subtitles: shorten keeps a short overrun sentence whole.** `shorten` no
  longer hard-cuts a sentence-ending clause that has no clause punctuation
  and fits the 64-width band. The width cut once split "睡不着觉" | "了。".
- **subtitles: Chinese joins carry no space.** merge-short and the biliteral
  union join two Chinese texts with no separator, because a half-width space
  renders as a gap on screen. A space stays when one side of the join is an
  ASCII word.
- **subtitles: merge-short dedups exact repeats only.** A short cue whose
  text was a substring of its neighbour was dropped as a repeat, for example
  a spoken "对。" after a line containing 对.
- **verify-shipment --text-only, --content**: two content options. Every
  check block reports `ok` and `issues`, a list of strings that name the cue
  or file, and the command lists each finding under its block's name.
  `--text-only` reconciles the subtitle text, and the ASS, with the sources.
  It needs no burned video, so it runs before a burn. The text check fails on
  a source line lost in merge-short, a merged cue out of order in the
  bilingual stream, a malformed timing line, a four-digit timestamp, a Chinese
  cue that strands a particle or a connective without its object, a true
  duplicate cue, a cue with two lines of one language, a line over the width
  ceiling, a cue that ends before it starts, a cue that overlaps the previous
  cue, a cue that runs past the video's end, a cloud-srt copy that differs
  from the merged file, or an ASS line whose text or start differs from the
  bilingual SRT's. Other mid-line cuts are listed under `midline_cuts` without
  failing. A cue that ends on 对, 和, 给 or 让 does not count as a dangling
  connective, because those four often close a clause as a verb. `--content`
  adds the burned video against the raw: its duration, its frame count, the
  picture area at instants spread over the video, the layout of every cue's
  bar strip, and that no subtitle input changed after the burn. Each of these
  checks used to be a hand-run procedure.
- **dub assemble --subs-only**: new flag. The stage writes `dub.wav` and the
  subtitle files and stops before the encode, so the dub subtitles are
  reviewed before anything is burned. `--keep-subs` encodes them after.
- **dub verify-takes**: new command with two blocks. The `fit` block asks the
  assembler's own rule for every cached take: the window, which runs from the
  cue start to the next cue's start, and the factor above which the fit pass
  speeds a take up. It names each take over `--max-factor` (default 1.12, the
  length gate's ceiling) and each cue without a usable take. The `low` block
  transcribes each take back with faster-whisper (large-v3 on CPU by default)
  and compares the text with its script line. It names each take under
  `--threshold` (default 0.85). An input the check cannot read becomes an
  issue in the report. It used to end the command with a traceback.
- **dub verify --placement**: new option. For every cue it measures, on the
  dub track, the time from the cue's start to the first frame that carries
  speech, at the assembler's own silence threshold. A cue whose speech starts
  more than 0.35 s late, or not at all, fails. The check runs over all cues in
  seconds and needs numpy only. A placement check that cannot run leaves the
  file report in the output. It used to end the command and drop the report.
- **dub verify**: a speakers run is checked for its own reference clips. With
  `dubbed/_reference/speakers.txt` the command asks for `ref_<speaker>.wav`
  per speaker, the rule synth's prerequisite check already applies. It used
  to demand `ref.wav` from every run, so a speakers run could never exit 0.
- **dub synth --resynth N…**: new option. It drops the cached take, its fitted
  copy and its chunks of the given cues, so they are synthesized again.
- **dub merge --plan**: new option that runs the merge planner. When
  `dubbed/_reference/speakers.txt` exists, a group never spans two speakers,
  and the planner rewrites the map to the merged cue count. A line count that
  differs between `en.full.srt` and `translations_dub.txt` refuses the plan
  before anything is written.
- **verify-shipment**: `--stage dub` checks the dub release. A stray video in
  `cooked/` is an issue.
- **make-zh / make-full-srt / dub scan-reference**: new commands that wrap
  the packaged scripts. The skills already named these three commands, but
  each was missing from the CLI. Every run therefore called the packaged
  script directly. `scan-reference <root> <name> [--full-band] [--python]`
  scans `dubbed/vocals.wav` into `dubbed/_reference/`. With
  `--score <takes…> --anchor <clip>` it scores takes against the speaker's
  real voice.

## 0.9.3 (2026-11-07)

- **dub merge --expect**: pin the merge address to content before writing.
  `--expect SUBSTR` (repeatable, paired with `--group` in flag order,
  case-insensitive) requires the group's first zh line to contain the
  substring or the merge refuses, quoting the line actually sitting at
  that number; empty substrings refuse (they pin nothing). Every merge
  renumbers the file, so a group computed against the pre-merge
  numbering addresses a legal but wrong pair that passes every existing
  invariant — the 2026-11 incident merged exactly that and needed hand
  surgery to undo.

## 0.9.2 (2026-11-04)

- **help**: --breath/--breath-min-window state their defaults inline
  (0.12s / 1.2s). 0.9.1's wheel shipped a GLOSSARY.md pointer instead,
  but the wheel carries no GLOSSARY.md; --help is the CLI's environment
  and must be self-contained for pip users.

## 0.9.1 (2026-11-03)

Assembly placement and rate-lock (2026-11 Titus run reflux; ADR 0003):

- **synth**: edge-trim every take at publish (-45dB, 80ms margins,
  idempotent), so downstream durations exclude the synthesized pad
  silence. One full-run trim recovered 173s across 1135 takes.
- **assemble fit pass**: hard-cut residuals beyond the atempo cap to the
  window end with a 30ms fade (GLOSSARY: fit). A take can no longer push
  the NEXT cue late; that defect shipped 46 late cues in 0.9.0.
- **assemble placement invariant**: enforced in the placement loop; a
  violation fails the assemble (GLOSSARY: placement invariant).
- **measure-rate --write**: rate sidecar with per-speaker grouping,
  duration_factor, and ref md5s. This is the provenance chain.
- **gate --rate-file**: gates by the sidecar, per-speaker rates applied
  via speakers.txt. A typed `--rate` now requires `--rate-override`.
- **gate --breath / --breath-min-window**: breathing reserve in the
  budget math (GLOSSARY: breathing reserve), so a fully-filled budget
  still leaves an audible gap. Coverage reports against reserved
  windows.
- GLOSSARY.md and ADR 0003 added; TestRateLockAndBreath added.
