#!/usr/bin/env python3
"""
source_clean.py — v3: clean the raw source BEFORE timing (canon, source
cleanup step).

Why: a messy source (repeated phrases, silent pauses like fixing your phone
on camera) breaks auto_timing — anchor phrases and pause boundaries are
computed from a transcript that doesn't match what should actually be shown.
Cleanup happens BEFORE the two-layer timing step; downstream is the normal
pipeline (auto_timing on the clean source).

Two passes:
  1. analyze — detect duplicates + junk pauses -> a cut-list (does NOT cut
     silently). Duplicates: repeated/near-identical phrases in a row -> keep
     the LAST repeat, the rest go into the cut-list. Junk pauses: silence
     >1.5s with no speech (silencedetect) -> into the cut-list. The cut-list
     is printed for the user to confirm — the same contact point as the
     B-roll layer-1 approval.
  2. apply — one ffmpeg pass (select/aselect by segment, no concat demuxer)
     over the confirmed (possibly hand-edited) cut-list.

Usage:
  python3 source_clean.py analyze --media raw.mp4 --transcript whisper.json \
      --out cutlist.json
  # review cutlist.json / the printed report, edit it if you want to keep
  # something (e.g. a deliberate dramatic pause), then:
  python3 source_clean.py apply --media raw.mp4 --cutlist cutlist.json \
      --out clean.mp4

Transcript: whisper-style JSON — a list of segments [{"start":.., "end":..,
"text":".."}, ...] ("segments" key is also accepted).

After apply: re-transcribe clean.mp4 (whisper) — simpler and more robust
than remapping timestamps across the removed spans — and run auto_timing.py
on the clean source as usual.

Exit codes: 0 = success; 1 = error (missing file, empty transcript, etc.).
"""

import argparse
import difflib
import json
import os
import re
import subprocess
import sys

DUP_THRESHOLD = 0.82       # phrase similarity to flag as a duplicate (difflib ratio)
DUP_LOOKBACK = 4           # how many preceding segments to compare against
SILENCE_MIN = 1.5          # junk-pause threshold
SILENCE_NOISE_DB = -30     # silence threshold for silencedetect


def run(cmd):
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         universal_newlines=True)
    if res.returncode != 0:
        raise RuntimeError("CMD FAILED: %s\n%s" % (" ".join(cmd), res.stdout[-2000:]))
    return res.stdout


def probe_duration(path):
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "default=noprint_wrappers=1:nokey=1", path])
    return float(out.strip() or 0.0)


# ----------------------------- transcript -----------------------------

def load_segments(path):
    """whisper-style JSON -> [{"start","end","text"}], sorted by start."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    segs = data.get("segments", data) if isinstance(data, dict) else data
    out = []
    for s in segs:
        if "start" in s and "end" in s and "text" in s:
            out.append({"start": float(s["start"]), "end": float(s["end"]),
                        "text": str(s["text"]).strip()})
    out.sort(key=lambda s: s["start"])
    return out


def norm_text(t):
    """Normalize for comparison: lowercase, strip punctuation, collapse whitespace."""
    t = t.lower().strip()
    t = re.sub(r"[^\w\s]", "", t, flags=re.UNICODE)
    t = re.sub(r"\s+", " ", t)
    return t


# ----------------------------- duplicate detection -----------------------------

def find_duplicate_cuts(segments, threshold=DUP_THRESHOLD, lookback=DUP_LOOKBACK):
    """Repeated/near-identical phrases in a row (within `lookback` segments)
    -> keep the LAST repeat, cut the rest. Returns [{"start","end","reason"}]."""
    cuts = []
    norm = [norm_text(s["text"]) for s in segments]
    cut_idx = set()
    for i in range(len(segments)):
        if not norm[i]:
            continue
        for j in range(max(0, i - lookback), i):
            if j in cut_idx:
                continue
            if not norm[j]:
                continue
            ratio = difflib.SequenceMatcher(None, norm[i], norm[j]).ratio()
            if ratio >= threshold:
                # i repeats j -> the earlier one (j) is the duplicate, keep i
                # (the last repeat). If j itself was already flagged against
                # an even earlier segment, that's fine, j still gets cut.
                cut_idx.add(j)
                break
    for j in sorted(cut_idx):
        s = segments[j]
        cuts.append({"start": round(s["start"], 3), "end": round(s["end"], 3),
                     "reason": "duplicate phrase: «%s» (keeping the last repeat)"
                               % (s["text"][:80])})
    return cuts


# ----------------------------- junk-pause detection -----------------------------

def find_silence_cuts(media, segments, silence_min=SILENCE_MIN,
                      noise_db=SILENCE_NOISE_DB):
    """Silence longer than silence_min seconds with NO speech (does not
    overlap any transcript segment) -> into the cut-list. The first/last
    0.3s of the clip are left alone (that is th_end/the hook's job, not
    source_clean's)."""
    dur = probe_duration(media)
    out = run(["ffmpeg", "-i", media, "-af",
               "silencedetect=n=%ddB:d=%.2f" % (noise_db, silence_min),
               "-f", "null", "-"])
    starts = [float(x) for x in re.findall(r"silence_start:\s*(-?\d+\.?\d*)", out)]
    ends = [float(x) for x in re.findall(r"silence_end:\s*(-?\d+\.?\d*)", out)]
    if len(ends) < len(starts):
        ends.append(dur)
    cuts = []
    for a, b in zip(starts, ends):
        a, b = max(0.3, a), min(dur - 0.3, b)
        if b - a < silence_min:
            continue
        # don't cut silence that overlaps a transcript segment (the
        # transcript's own boundary might be off — better safe than cutting
        # into a live phrase)
        # 0.15s tolerance: silencedetect and transcript timestamps jitter
        # slightly at the boundary — barely touching a segment edge should
        # not sink an otherwise legitimate silence cut
        eps = 0.15
        overlaps_speech = any(not (b <= s["start"] + eps or a >= s["end"] - eps)
                              for s in segments)
        if overlaps_speech:
            continue
        cuts.append({"start": round(a, 3), "end": round(b, 3),
                     "reason": "%.1fs of silence with no speech" % (b - a)})
    return cuts


# ----------------------------- building the cut-list -----------------------------

def merge_cuts(cuts):
    """Sort + merge overlapping/adjacent (<0.05s) intervals."""
    cuts = sorted(cuts, key=lambda c: c["start"])
    merged = []
    for c in cuts:
        if merged and c["start"] <= merged[-1]["end"] + 0.05:
            merged[-1]["end"] = max(merged[-1]["end"], c["end"])
            merged[-1]["reason"] = merged[-1]["reason"] + "; " + c["reason"]
        else:
            merged.append(dict(c))
    return merged


def analyze(media, transcript_path, dup_threshold, silence_min):
    segments = load_segments(transcript_path)
    if not segments:
        raise RuntimeError("Transcript is empty or unrecognized: %s" % transcript_path)
    dup_cuts = find_duplicate_cuts(segments, dup_threshold)
    sil_cuts = find_silence_cuts(media, segments, silence_min)
    cutlist = merge_cuts(dup_cuts + sil_cuts)
    dur = probe_duration(media)
    removed = sum(c["end"] - c["start"] for c in cutlist)
    return {
        "media": media, "duration": round(dur, 3),
        "cuts": cutlist,
        "_meta": {
            "removed_seconds": round(removed, 3),
            "estimated_output_seconds": round(dur - removed, 3),
            "dup_cuts": len(dup_cuts), "silence_cuts": len(sil_cuts),
            "workflow": "show the cut-list to the user for confirmation (the same "
                        "contact point as the B-roll layer-1 approval); only run "
                        "apply after their OK",
        },
    }


# ----------------------------- apply: one ffmpeg pass -----------------------------

def apply_cuts(media, cuts, out_path):
    """One select/aselect pass: keep = the complement of the cut-list, no
    concat demuxer. cuts — the confirmed (possibly hand-edited) list."""
    dur = probe_duration(media)
    cuts = sorted(cuts, key=lambda c: c["start"])
    keep, cursor = [], 0.0
    for c in cuts:
        s, e = max(0.0, float(c["start"])), min(dur, float(c["end"]))
        if s > cursor + 0.01:
            keep.append((cursor, s))
        cursor = max(cursor, e)
    if cursor < dur - 0.01:
        keep.append((cursor, dur))
    if not keep:
        raise RuntimeError("The cut-list removes the entire clip — nothing left to assemble")

    expr = "+".join("between(t,%.3f,%.3f)" % (a, b) for a, b in keep)
    vf = "select='%s',setpts=N/FRAME_RATE/TB" % expr
    af = "aselect='%s',asetpts=N/SR/TB" % expr
    run(["ffmpeg", "-y", "-i", media, "-vf", vf, "-af", af,
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "10",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "320k",
         "-movflags", "+faststart", out_path])
    kept_seconds = sum(b - a for a, b in keep)
    return {"out": out_path, "segments_kept": len(keep),
            "estimated_duration": round(kept_seconds, 3)}


# ----------------------------- CLI -----------------------------

def main():
    ap = argparse.ArgumentParser(
        description="Clean the source (duplicates + junk pauses) before timing")
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("analyze", help="detect duplicates/pauses -> cut-list (does not cut)")
    a.add_argument("--media", required=True)
    a.add_argument("--transcript", required=True, help="whisper-style JSON with timestamps")
    a.add_argument("--out", required=True, help="where to write cutlist.json")
    a.add_argument("--dup-threshold", type=float, default=DUP_THRESHOLD)
    a.add_argument("--silence-min", type=float, default=SILENCE_MIN)

    p = sub.add_parser("apply", help="apply a confirmed cut-list, one ffmpeg pass")
    p.add_argument("--media", required=True)
    p.add_argument("--cutlist", required=True)
    p.add_argument("--out", required=True)

    args = ap.parse_args()

    if args.cmd == "analyze":
        if not os.path.exists(args.media):
            print("Missing file: %s" % args.media, file=sys.stderr)
            sys.exit(1)
        result = analyze(args.media, args.transcript, args.dup_threshold, args.silence_min)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2, ensure_ascii=False)
        if not result["cuts"]:
            print("Cut-list is empty — the source is clean, no duplicates or junk pauses found.")
        else:
            print("Cut-list (%d entries, ~%.1fs to be removed, input %.1fs -> output ~%.1fs):"
                  % (len(result["cuts"]), result["_meta"]["removed_seconds"],
                     result["duration"], result["_meta"]["estimated_output_seconds"]))
            for c in result["cuts"]:
                print("  cut %.2f-%.2f: %s" % (c["start"], c["end"], c["reason"]))
            print("\nNOT applied yet. Review the cut-list, edit %s if needed (remove "
                  "entries that shouldn't be cut), then run apply." % args.out)
        sys.exit(0)

    if args.cmd == "apply":
        if not os.path.exists(args.media):
            print("Missing file: %s" % args.media, file=sys.stderr)
            sys.exit(1)
        with open(args.cutlist, encoding="utf-8") as f:
            data = json.load(f)
        cuts = data.get("cuts", data) if isinstance(data, dict) else data
        if not cuts:
            print("Cut-list is empty — copying the source as-is.")
            run(["ffmpeg", "-y", "-i", args.media, "-c", "copy", args.out])
            sys.exit(0)
        res = apply_cuts(args.media, cuts, args.out)
        print("Done: %s (~%d segments kept, estimated duration %.2fs)."
              % (res["out"], res["segments_kept"], res["estimated_duration"]))
        print("Next: re-transcribe %s (whisper) and run auto_timing.py on the "
              "clean source — the normal pipeline." % res["out"])
        sys.exit(0)


if __name__ == "__main__":
    main()
