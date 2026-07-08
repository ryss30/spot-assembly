#!/usr/bin/env python3
"""
auto_timing.py — two-layer auto-timing for B-roll and zoom cuts, per the
editing canon (see EDITING_CANON.md).

Two-layer model:
  LAYER 1 — B-roll: placed by meaning on anchor phrases, edges strictly on
            pauses, NOT tied to zooms. Show the reviewer a version with
            B-roll only, wait for their OK.
  LAYER 2 — zooms: only in zones free of B-roll with a >=2s clearance
            (canon), zoom_cuts never exist inside a B-roll window in the
            spec at all, only on pauses, 15-20% scale, hard cut in/out, a
            gap between zooms below 2s is a defect.
IMPORTANT: verify pauses against the AUDIO (--media, silencedetect) — a
subtitle-event boundary is not a perceptual pause.

Pause sources (in priority order):
  a) --ass subs.ass       — gaps between Dialogue events (already produced
                            elsewhere in the pipeline);
  b) --media file.mp4     — ffmpeg silencedetect on the audio track (no
                            transcript needed).

Usage:
  python3 auto_timing.py --ass subs.ass --media th.mp4 \
      --brolls broll1.mp4 broll2.mp4 --out timing.json
Output: a JSON fragment of the spec {"zoom_cuts": [...], "overlays": [...]}
to merge into the assembler's spec. Exit codes: 0 ok, 1 error.
"""

import argparse
import json
import re
import subprocess
import sys

# Rule parameters (defaults from the golden reference spot)
ZOOM_SCALE = 1.15          # 15% (never more than 15-20%, canon)
ZOOM_MIN, ZOOM_MAX = 2.0, 3.5   # zoom-in duration
GAP_AFTER_ZOOM_MIN = 3.0        # min plain shot between zooms; gap <2s = defect (canon)
FIRST_ZOOM_NOT_BEFORE = 1.0     # never cut into the hook in the first seconds
PAUSE_MIN = 0.25                # what counts as a pause between phrases
BROLL_MIN_DUR = 3.5             # reference: B-roll windows around 3.7-3.9s
BROLL_TARGET_DUR = 4.0          # target; the end snaps to the nearest pause
BROLL_CLEAR = 2.0               # clearance zone around B-roll where zooms can't live (canon)


def run(cmd):
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         universal_newlines=True)
    if res.returncode != 0:
        raise RuntimeError("CMD FAILED: %s\n%s" % (" ".join(cmd), res.stdout[-2000:]))
    return res.stdout


def pauses_from_ass(path, pause_min=PAUSE_MIN):
    """Pauses = gaps between .ass Dialogue events; event boundaries are also
    returned as word boundaries (a cut "not mid-word" is valid there too).
    -> ([(start,end)], word_boundaries, speech_end)."""
    ts = lambda t: (lambda h, m, s: float(h) * 3600 + float(m) * 60 + float(s))(*t.split(":"))
    events = []
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            if line.strip().startswith("Dialogue:"):
                parts = line.strip()[len("Dialogue:"):].split(",")
                if len(parts) >= 3:
                    events.append((ts(parts[1].strip()), ts(parts[2].strip())))
    events.sort()
    pauses, boundaries = [], []
    for (s1, e1), (s2, e2) in zip(events, events[1:]):
        if s2 - e1 >= pause_min:
            pauses.append((e1, s2))
        else:
            boundaries.append(round(e1, 2))
    speech_end = events[-1][1] if events else 0.0
    return pauses, boundaries, speech_end


def pauses_from_audio(path, pause_min=PAUSE_MIN, noise_db=-30):
    """Fallback: silencedetect on the audio track."""
    out = run(["ffmpeg", "-i", path, "-af",
               "silencedetect=n=%ddB:d=%.2f" % (noise_db, pause_min),
               "-f", "null", "-"])
    starts = [float(x) for x in re.findall(r"silence_start:\s*(-?\d+\.?\d*)", out)]
    ends = [float(x) for x in re.findall(r"silence_end:\s*(-?\d+\.?\d*)", out)]
    pauses = list(zip(starts, ends))
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.?\d*)", out)
    dur = (int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))) if m else 0.0
    speech_end = pauses[-1][0] if pauses and dur - pauses[-1][0] < 3.0 else dur
    return pauses, [], speech_end


def cut_points(pauses, boundaries=()):
    """Cut points: pause midpoints (strong) + phrase/word boundaries (weak).
    Both are guaranteed not mid-word."""
    return sorted(set([round((a + b) / 2, 2) for a, b in pauses] + list(boundaries)))


def plan_overlays(brolls, points, speech_end):
    """LAYER 1 (canon): B-roll by MEANING, edges strictly on pauses, not
    tied to zooms. Spread evenly (reference: starts around ~15% and ~60% of
    the runtime), end snaps to the nearest pause to +4s."""
    n = len(brolls)
    if not n or not points:
        return []
    overlays, prev_end = [], 0.0
    for i, broll in enumerate(brolls):
        target = speech_end * (0.15 + 0.45 * i / max(n - 1, 1)) if n > 1 \
            else speech_end * 0.2
        cands = [p for p in points if p >= prev_end + BROLL_CLEAR and
                 p < speech_end - BROLL_MIN_DUR]
        if not cands:
            break
        s = min(cands, key=lambda p: abs(p - target))
        ends = [p for p in points if p - s >= BROLL_MIN_DUR and p <= speech_end - 1.0]
        e = min(ends, key=lambda p: abs((p - s) - BROLL_TARGET_DUR)) if ends \
            else min(s + BROLL_TARGET_DUR, speech_end - 1.0)
        overlays.append({"path": broll, "start": s, "end": round(e, 2)})
        prev_end = e
    return overlays


def plan_zoom_cuts(points, speech_end, overlays):
    """LAYER 2 (canon): zooms ONLY in zones free of B-roll, with a
    >=BROLL_CLEAR clearance; zoom_cuts never exist inside a B-roll window
    in the spec at all; a gap between zooms below 2s is a defect, so it is
    never created; edges land on pauses."""
    forb = [(o["start"] - BROLL_CLEAR, o["end"] + BROLL_CLEAR) for o in overlays]

    def free_span(a, b):
        return all(b <= fa or a >= fb for fa, fb in forb)

    cuts, t = [], FIRST_ZOOM_NOT_BEFORE
    while True:
        starts = [p for p in points if p >= t and p < speech_end - ZOOM_MIN]
        if not starts:
            break
        s = starts[0]
        ends = [p for p in points
                if ZOOM_MIN <= p - s <= ZOOM_MAX and free_span(s, p)]
        if not ends:
            t = s + 0.5
            continue
        e = ends[0]
        cuts.append({"start": s, "end": round(e, 2), "scale": ZOOM_SCALE})
        t = e + GAP_AFTER_ZOOM_MIN
    return cuts


def main():
    ap = argparse.ArgumentParser(description="Two-layer auto-timing: B-roll + zoom cuts per the editing canon")
    ap.add_argument("--ass", help=".ass transcript (preferred pause source)")
    ap.add_argument("--media", help="video/audio for silencedetect (fallback, or --verify)")
    ap.add_argument("--brolls", nargs="*", default=[], help="B-roll files, in order")
    ap.add_argument("--out", help="where to write the spec JSON fragment")
    ap.add_argument("--pause-min", type=float, default=PAUSE_MIN)
    ap.add_argument("--overlays", help="JSON of manual B-roll windows: zooms are recomputed around them")
    args = ap.parse_args()

    if args.ass and args.media:
        # PAUSES FROM AUDIO (perceptual ground truth), word boundaries from .ass, speech end from .ass
        pauses, _, _ = pauses_from_audio(args.media, args.pause_min)
        _, boundaries, speech_end = pauses_from_ass(args.ass, args.pause_min)
        src = "audio:%s + ass:%s" % (args.media, args.ass)
    elif args.ass:
        pauses, boundaries, speech_end = pauses_from_ass(args.ass, args.pause_min)
        src = "ass:%s (WARN: pauses from the subtitle grid; passing --media too is more reliable)" % args.ass
    elif args.media:
        pauses, boundaries, speech_end = pauses_from_audio(args.media, args.pause_min)
        src = "audio:%s" % args.media
    else:
        print("Need --ass or --media", file=sys.stderr)
        sys.exit(1)

    # IMPORTANT: B-roll boundaries only use REAL pauses (audio/gaps), not
    # subtitle-event boundaries. Event boundaries are only used for zooms.
    pause_points = cut_points(pauses)
    all_points = cut_points(pauses, boundaries)

    # LAYER 1: B-roll (show the reviewer a version WITHOUT zooms first) -> LAYER 2: zooms in free zones
    # --overlays: manual B-roll windows (JSON [{path,start,end}]) — zooms are recomputed around them
    if args.overlays:
        with open(args.overlays) as f:
            overlays = json.load(f)
    else:
        overlays = plan_overlays(args.brolls, pause_points, speech_end)
    zoom_cuts = plan_zoom_cuts(all_points, speech_end, overlays)

    result = {"zoom_cuts": zoom_cuts, "overlays": overlays,
              "_meta": {"pauses_source": src, "speech_end": round(speech_end, 2),
                        "pauses": [[round(a, 2), round(b, 2)] for a, b in pauses],
                        "workflow": "show LAYER 1 (overlays) to the reviewer WITHOUT "
                                    "zooms first; add zoom_cuts only after their OK",
                        "rules": "editing canon v2: zooms only in broll-free zones, "
                                 "brolls placed by meaning on pauses, no masking required"}}
    text = json.dumps(result, indent=2, ensure_ascii=False)
    if args.out:
        with open(args.out, "w") as f:
            f.write(text)
    print(text)
    print("\n# zoom_cuts: %d, overlays: %d, speech_end=%.2fs, pauses=%d"
          % (len(zoom_cuts), len(overlays), speech_end, len(pauses)),
          file=sys.stderr)
    sys.exit(0)


if __name__ == "__main__":
    main()
