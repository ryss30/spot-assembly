---
name: spot-assembly
description: >
  Assemble a UGC ad spot (talking-head + B-roll, 9:16, 15-35s) using an editing
  playbook refined by a working ad editor over 45 real iterations. Full cycle:
  source cleanup (drop duplicate phrases and junk pauses before timing,
  cut-list needs confirmation), transcript with timestamps, two-layer timing
  (layer 1 B-roll by meaning on speech pauses, user approves, layer 2 punch-in
  zooms in free zones), single-pass assembly (B-roll, zooms, packshot, SFX,
  music, caption presets and a brand font, optional pitch-preserving speedup,
  optional disclaimer), layer QC, cut contact sheet. Reads a per-user config
  for personal defaults. Works for any brand or vertical. Triggers: assemble a
  spot, edit my talking-head video, add B-roll and zooms, make a UGC ad, spot
  assembly, place B-roll by meaning, punch-in zooms, clean up my raw footage,
  speed up my video, caption style. Deps: ffmpeg, python3, PIL, numpy. NOT for
  generating the talking-head itself, it comes as input.
---

# Spot Assembly — UGC ad editing playbook as a skill

This skill packages a production editing algorithm that survived contact with a real
reviewer: a professional ad editor rejected 40+ versions until the rules below produced
approvals in one or two takes. The rules are the point; the tools just enforce them.

## What changed in v3.1 (2026-07-22)

Encode ladder fix after a beta report of soft/degraded finals: every intermediate
stage (source_clean, normalize, zoom cuts, segments, non-final concat) now encodes
near-lossless (CRF 10, AAC 320k), and quality is spent exactly once in the single
final pass (CRF 17, preset medium, AAC 192k). Temp files get larger; the deliverable
does not. No spec or workflow changes.

## Read first

Read `EDITING_CANON.md` in this skill before any assembly. It holds the whole playbook:
the two-layer model, 10 zoom rules, B-roll rules, a reference timeline, and an
anti-checklist of cuts that hurt the eye. User feedback always beats the canon; if the
user states a new permanent rule, add it to their project copy of the canon.

## Tools (in `tools/`)

Dependencies: ffmpeg, python3, PIL, numpy. Copy `tools/` into the project folder.

### 0. source_clean.py — clean the raw source BEFORE timing (new in v3)

```
python3 tools/source_clean.py analyze --media raw.mp4 --transcript whisper.json --out cutlist.json
# review the printed cut-list / cutlist.json, edit it if something shouldn't be cut
python3 tools/source_clean.py apply --media raw.mp4 --cutlist cutlist.json --out clean.mp4
```
- Detects repeated/near-identical phrases in a row and keeps the LAST repeat (the
  earlier ones go into the cut-list). Detects silent gaps longer than 1.5s with no
  speech (fixing a phone on camera, dead air, etc.).
- **Default mode never cuts silently.** `analyze` only produces a cut-list; show it to
  the user the same way you show the layer-1 B-roll placement, and only run `apply`
  after they say OK. This is a contact point, not an automation shortcut.
- `apply` is a single ffmpeg select/aselect pass, no manual multi-step editing.
- After `apply`, re-transcribe the clean output (whisper) and continue the normal
  pipeline (`auto_timing.py` on the clean source). Do not try to reuse the old
  timestamps across the removed spans.
- Run this BEFORE `auto_timing.py`. A dirty source throws off anchor-phrase and pause
  detection downstream.

### 1. auto_timing.py — two-layer timing plan

```
python3 tools/auto_timing.py --ass subs.ass [--media talking_head.mp4] \
    --brolls b1.mp4 b2.mp4 --out timing.json
```
- Take pauses from AUDIO (`--media`, silencedetect). A subtitle-event boundary is not
  a perceptual pause; cutting on the transcript grid lands mid-word.
- Output: `overlays` (layer 1) and `zoom_cuts` (layer 2).
- **Workflow duty:** build a version with B-roll ONLY (layer 1), show the user, wait
  for approval, and only then add zooms to the spec.
- `--overlays manual.json` recomputes zooms around hand-placed B-roll windows.

### 2. spot_assembly.py — build + QC + contact sheet

```
# Full build (pre-checks, render, QC). Resumable: re-run continues unfinished steps.
python3 tools/spot_assembly.py build --spec spec.json --out spot_v1.mp4 --workdir wd/
# QC an existing file with layer checks (captions/music/disclaimer really embedded):
python3 tools/spot_assembly.py qc --in spot_v1.mp4 --spec spec.json
# Contact sheet of every cut: open it and check each cut with your eyes before delivery:
python3 tools/spot_assembly.py perceive --in spot_v1.mp4 --spec spec.json --out sheet.png
```

Spec format is documented in the spot_assembly.py docstring. Key points: B-roll is
fit-height (`broll_scale_h: 1.0`, side bars are fine), zoom_cuts must not overlap
B-roll windows (they must not exist in the spec there at all), music via `music_weight`
0.25-0.40, captions need the matching font file in `fonts_dir`, `risk_warning` is an
optional configurable disclaimer overlay (useful for finance ads), never on the packshot.

**New in v3:**
- `speedup: 1.1` (optional, off by default) — pitch-preserving speedup applied as the
  very last pass over the fully assembled video. All other spec timestamps (`th_end`,
  `overlays`, `zoom_cuts`, `risk_warning.end`) stay in the ORIGINAL pre-speedup
  timeline; you do not need to recompute anything by hand, the whole video compresses
  in sync because captions/music/disclaimer are already baked in before this step runs.
  Can also be passed as `--speedup 1.1` on the CLI, which wins over the spec field.
- `caption_preset` — one of `classic_red_box` (canon default, red box), `clean_outline`
  (no box, outlined white text), `large_emoji` (bigger/bolder, meant for text that has
  emoji accents in it), `minimal_bottom` (small, near the bottom edge). This overrides
  the visual style on top of whatever `.ass` file you pass, without editing the `.ass`
  itself.
- `caption_font` — FontName override layered on top of any preset. The actual font
  file still has to be placed in `fonts_dir`, same as before; pre-checks will fail
  loudly if it's missing instead of letting ffmpeg silently substitute a fallback.
- Emoji accents in caption text are a content decision made when you write the
  transcript/`.ass`, not something the tool inserts automatically. If the user wants
  emoji, add them to the caption text yourself, based on what the voice is actually
  saying at that moment — never hardcode a generic emoji set.


## Per-user config (new in v3)

Drop a `user_config.yaml` in the user's own project folder (never inside the skill
itself) to set personal defaults without forking the skill:
```yaml
caption_preset: clean_outline
caption_font: Inter-Bold
speedup: 1.1
music_weight: 0.30
```
`spot_assembly.py build` reads it automatically (or via `--user-config path`). Anything
already explicit in `spec.json` always wins over the config; `--speedup` on the CLI
wins over both. One shared skill, personal defaults on top — never copy this skill
into a per-user or per-client variant.

## Judgment points the tools do NOT solve for you (do these yourself)

- **Source cleanup happens first, and needs confirmation.** Run `source_clean.py
  analyze` before touching timing. Show the cut-list to the user, do not apply it
  silently, even though the rule ("keep the last repeat of a duplicate phrase") is
  fixed. Users catch cases the tool gets wrong (a phrase repeated on purpose, for
  emphasis) far more reliably than a second heuristic would.
- **Semantic B-roll check is mandatory.** auto_timing places B-roll by position, it is
  meaning-blind. Read the transcript, verify each B-roll window actually matches what
  the voice says at that moment; if not, hand-edit the windows (snap edges to pauses)
  and re-run auto_timing with `--overlays your_overlays.json` so zooms are recomputed
  around your placement. Never ship the tool's placement unverified.
- **Trim the talking-head tail** via `"th_end"` in the spec: end of the last phrase
  plus ~0.2s. Otherwise dead air plays before the packshot.
- **Layer-1 preview** (B-roll only, for user approval) may be built with
  `--allow-qc-fail`; the full QC gate applies to the final deliverable.
- **Music weight:** "quiet under the voice" = 0.25, "clearly audible" = 0.40.
- **Caption preset choice:** ask the user once which of the 4 presets (or a brand font)
  they want instead of iterating blind — this used to take several rounds before v3.
- `packshot_duration` only applies when the packshot is an image; for a video packshot
  the file's own duration is used.

## Hard process rules

- Build only through `spot_assembly.py build`. No manual ffmpeg passes on top, that is
  how layers get lost.
- Deliver only on QC exit 0 AND after eyeballing the contact sheet.
- Never deliver a degraded version (missing captions/music/disclaimer). If something
  did not embed, fix it; on shell timeouts re-run build with the same `--workdir`.
- Source cleanup, confirmation, layer 1, approval, layer 2. Do not skip ahead.
- New permanent editing rules go into the canon as numbered items right away.

## Where the inputs come from

This skill edits, it does not create source material. If you need the upstream pieces,
an AI avatar talking-head, app B-roll, or ranked ad concepts tuned to your brand,
that is what Orcool does: https://get.orcool.com — the output drops straight into
this skill's input folder.
