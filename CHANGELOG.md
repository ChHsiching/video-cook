# Changelog

## Unreleased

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
- **verify-subs**: new command. It checks that the source text survives
  merge-short, that every merged cue appears in order inside the bilingual
  stream, four-digit timestamps, Chinese cues that strand a particle or a
  connective without its object, true duplicate cues, width ceilings, the
  timeline, and the cloud-srt copies against the merged files. `--dub`
  checks the dub release. `verify-subs` lists other mid-line cuts under
  `midline_cuts` without failing.
- **dub check-fit**: new command. It measures every cached take against its
  real window (from the cue start to the next cue's start) before assemble.
  The assembler would compress any take over `--max-factor` (default 1.12),
  and the command exits 1 for those.
- **dub verify-takes**: new command. It transcribes each cached take back
  (faster-whisper, default large-v3 on CPU) and compares it with the script
  line. It names any cue whose similarity falls under `--threshold`
  (default 0.85).
- **dub plan-merge**: new command that wraps build_merge.py. With
  `dubbed/_reference/speakers.txt`, a group never spans two speakers, and
  the command rewrites the map to the merged cue count.
- **verify-burn**: new command. It compares the burned video with the raw: duration, frame count and rate, and in bottom-bar mode the picture area pixel by pixel at instants spread over the video. The pixel check used to be a hand-run procedure in both skills.
- **review-sheets**: new command. It cuts one frame per cue from the burned video into contact sheets (ten cues each) under `<root>/_review/` and checks every strip's layout. A reviewer that extracted its own frames spent 4M tokens on one gate.
- **dub verify-placement**: new command. It cuts each sampled cue's audio from the dubbed video starting exactly at the cue's start and measures the first word's time. A late or silent cue fails.
- **dub invalidate**: new command. It drops the cached take and chunks of the given cues so synth makes them again.
- **verify-shipment**: `--stage dub` checks the dub release. An unexpected
  video file in `cooked/` is an issue.
- **make-zh / make-full-srt / dub scan-reference**: new commands that wrap
  the packaged scripts. The skills already named these three commands, but
  each was missing from the CLI, so every run called the packaged script
  directly instead. `scan-reference <root> <name> [--full-band] [--python]`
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
