# EDITING CANON — UGC ad spots (talking-head + B-roll, 9:16, 15-35s)

This playbook was not written in theory. It was extracted from 45 real review
iterations with a professional ad editor on a live fintech campaign: every rule below
is something that got a version rejected until the algorithm respected it. The final
algorithm was written out as a list, edited by the editor, and approved as the standard.

A meta-lesson baked into this file: rules derived from individual review comments are
hypotheses until the reviewer confirms them. When 3+ rules accumulate, show the whole
rule set as a list and let the reviewer edit it. That one move replaced a dozen
guess-and-rebuild cycles.

---

## 1. Core law: two independent layers

B-roll and punch-in zooms are separate layers with exclusion zones. Not linked.

- **B-roll is placed by MEANING**: it starts on an anchor phrase (show what the voice
  is talking about), and its start and end sit strictly on speech pauses. It is NOT
  tied to zooms. Masking B-roll cuts with a scale change is an option, not a rule.
- **Zooms live only in zones free of B-roll** and must not exist in the spec inside
  B-roll windows at all. Do not rely on the assembler to trim them out.
- **L-cut is the skeleton of the format**: the speaker's voice runs uninterrupted
  under the B-roll. That continuity is the trust anchor of UGC.

## 2. Zoom rules (the approved set)

1. Zooms only on the clean talking-head; during B-roll the background is blurred,
   no zoom applies and none exists in the spec.
2. Zoom cuts only on pauses between phrases or words, never mid-word.
3. Change of framing roughly every 3-5 seconds.
4. Zoom at most 15-20% of the original frame.
5. In and out of the zoom by hard cut, no smooth push-in.
6. A gap between adjacent zooms that is >0 but <2s is a defect (micro-jump); merge
   them into one zoom.
7. Pauses >0.5s at a zoom boundary may be trimmed slightly to remove dead air.
8. After a B-roll ends: minimum 2s with no framing change (whatever framing preceded
   the B-roll continues for 2s after it).
9. Zooms go only into zones free of B-roll, with a ≥2s margin.
10. A final zoom before the packshot is optional; the reference cut dropped it.

## 3. B-roll rules

- Scale fit-height (1.0 of frame height, 9:16; black side bars are fine).
- The reviewer's semantic anchors are constants; everything else adjusts around them.
- Boundaries on REAL speech pauses. **Key lesson: a subtitle-event boundary is not a
  perceptual pause.** Verify pauses against the audio (silence detection), not the
  transcript grid, or your cut lands mid-word.
- Trim the talking-head tail right after the last phrase ends, plus ~0.2s, then
  straight to packshot.
- B-roll at most 40-50% of runtime; the hook (first 1-3s) stays on the speaker.
- **The raw source is cleaned BEFORE timing** (v3): repeated phrases keep the LAST
  repeat, silent pauses and off-camera corrections get cut out.

## 4. Working order (the approved workflow)

Reviewer/user touchpoints: (1) provides the talking-head, (2) approves B-roll
placement, (3) gives feedback on zooms, (4) final OK.

Agent steps in between:
1. Transcribe the voiceover; build the grid of phrases and pauses (verify pauses
   against audio, see §3).
2. Pick B-roll to match the script's meaning (vertical 9:16, fit-height).
3. **Layer 1 — B-roll:** place on anchor phrases, show the user a version WITHOUT zooms.
4. **Layer 2 — zooms:** after approval, place per §2 (free zones only, ≥2s margins,
   auto-check for micro-jumps).
5. Captions from the transcript, synced to the actual voiceover, short segments.
6. Music under the voiceover (quiet, mix weight 0.25-0.40 after normalization; verify
   audibility, silent-track bugs are real).
7. Optional disclaimer overlay on the main video, never on the packshot.
8. Packshot at the end (~2s).
9. Assemble in ONE pass (all layers in one spec). No manual post-steps.
10. QC with layer checks plus a contact sheet of every cut, reviewed with your eyes.
    Never deliver a degraded version.

## 5. Reference timeline (approved gold standard, 31s)

0.0-4.3 speaker normal · 4.3-8.0 B-roll #1 · 8.0-11.8 speaker · 11.8-15.1 zoom x1.15 ·
15.1-18.1 speaker · 18.1-22.0 B-roll #2 · 22.0-29.0 speaker · 29.0-31.0 packshot.
One zoom in the whole spot was enough. Rhythm beats quantity.

## 6. Cuts that hurt the eye (anti-checklist)

- A cut or zoom mid-word; a "pause" taken from the subtitle grid instead of audio.
- A zoom in the spec inside a B-roll window.
- Micro-gap <2s between zooms.
- Framing change within 2s after a B-roll ends.
- Unmotivated B-roll (not matching the current phrase): reads as an ad chop-up.
- Letterbox, stretched proportions, black frames at joints, lost layers.
- Dogmatizing a derived rule: theory from feedback is a hypothesis until the reviewer
  confirms it; show the rule set as a list for editing.
