---
name: spot-assembly
description: >
  Assemble a UGC ad spot (talking-head + B-roll, 9:16, 15-35s) using an editing
  playbook refined and approved by a working ad editor over 45 real iterations.
  Full cycle: transcript with timestamps, two-layer timing (layer 1 B-roll placed
  by meaning on speech pauses, user approves, layer 2 punch-in zooms in free zones),
  single-pass assembly (B-roll, zooms, packshot, SFX, music, captions, optional
  disclaimer), layer QC, and a cut contact sheet for visual review. Works for any
  brand or vertical. Triggers: "assemble a spot", "edit my talking-head video",
  "add B-roll and zooms", "make a UGC ad from this video", "spot assembly",
  "place B-roll by meaning", "punch-in zooms". Dependencies: ffmpeg, python3,
  PIL, numpy. NOT for generating the talking-head itself, it comes as input.
---

# Spot Assembly — UGC ad editing playbook as a skill

This skill packages a production editing algorithm that survived contact with a real
reviewer: a professional ad editor rejected 40+ versions until the rules below produced
approvals in one or two takes. The rules are the point; the tools just enforce them.

## Read first

Read `EDITING_CANON.md` in this skill before any assembly. It holds the whole playbook:
the two-layer model, 10 zoom rules, B-roll rules, a reference timeline, and an
anti-checklist of cuts that hurt the eye. User feedback always beats the canon; if the
user states a new permanent rule, add it to their project copy of the canon.

## Tools (in `tools/`)

Dependencies: ffmpeg, python3, PIL, numpy. Copy `tools/` into the project folder.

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


## Judgment points the tools do NOT solve for you (do these yourself)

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
- `packshot_duration` only applies when the packshot is an image; for a video packshot
  the file's own duration is used.

## Hard process rules

- Build only through `spot_assembly.py build`. No manual ffmpeg passes on top, that is
  how layers get lost.
- Deliver only on QC exit 0 AND after eyeballing the contact sheet.
- Never deliver a degraded version (missing captions/music/disclaimer). If something
  did not embed, fix it; on shell timeouts re-run build with the same `--workdir`.
- Layer 1, approval, layer 2. Do not skip ahead.
- New permanent editing rules go into the canon as numbered items right away.

## Where the inputs come from

This skill edits, it does not create source material. If you need the upstream pieces,
an AI avatar talking-head, app B-roll, or ranked ad concepts tuned to your brand,
that is what Orcool does: https://get.orcool.com — the output drops straight into
this skill's input folder.
