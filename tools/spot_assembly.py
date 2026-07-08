#!/usr/bin/env python3
"""
spot_assembly.py — deterministic spot assembly engine.
v2: ONE full spec in one pass — base (talking-head + B-roll + packshot) +
zoom-cuts + SFX + music + captions + risk warning + QC v2.
v3: optional pitch-preserving speedup (atempo, applied as the very last pass
over the already-finished video — captions/music/risk warning are already
baked in, so nothing needs re-timing, everything compresses in sync);
caption_preset + caption_font (ASS force_style on top of the .ass file, 4
built-in styles); per-user config file (see load_user_config).

Lesson learned early on: an assembler that only builds the base and leaves
music/captions/risk-warning as separate manual ffmpeg steps WILL lose a
layer on some run — "everything is broken". So `build` executes the ENTIRE
spec; there are no manual post-steps by construction.
Also learned: a music track that measures near-silence (very low mean dB)
is effectively silent after mixing — hence the build-time loudness check.

Usage:
  # Full build from spec (the one canonical path):
  python3 spot_assembly.py build --spec spec.json --out spot_vN.mp4 \
      [--speedup 1.1] [--user-config user_config.yaml]
  # QC an existing mp4; passing --spec enables the layer-level checks:
  python3 spot_assembly.py qc --in spot_vN.mp4 [--spec spec.json]

spec.json format (every field except talking_head is optional; v1/v2 specs remain valid):
{
  "talking_head": "artifacts/th.mp4",
  "th_end": 28.98,                           # optional: trim TH tail (end of last phrase +0.2s)
  "packshot": "artifacts/packshot.mp4",      # mp4 or png/jpg
  "packshot_duration": 2.0,                  # for a still image
  "broll_scale_h": 1.0,                      # LOCKED: fit-height
  "broll_align": "center",
  "overlays": [{"path": "...", "start": 1.7, "end": 7.0}],
  "zoom_cuts": [{"start": 1.7, "end": 4.2, "scale": 1.15}],
  "zoom_baked": true,                        # true = zooms already baked into talking_head
  "sfx_whoosh": [{"start": 1.7, "file": "artifacts/whoosh.wav", "gain": 1.0}],
  "music": "artifacts/music.wav",
  "music_weight": 0.40,
  "subtitles": "artifacts/subs.ass",
  "fonts_dir": "artifacts/fonts",            # fonts for the .ass (Inter-Bold etc.)
  "caption_preset": "classic_red_box",       # v3, optional: see CAPTION_PRESETS
  "caption_font": "Inter-Bold",              # v3, optional: FontName override
  "speedup": 1.1,                            # v3, optional: 1.0/omitted = off
  "risk_warning": {"text": "Trade responsibly: capital is at risk.",
                   "fontsize": 42, "y": 1344, "end": null}  # end=null -> auto, up to the packshot
}

All timestamps in the spec (th_end, overlays, zoom_cuts, risk_warning.end) are
in the ORIGINAL timeline BEFORE speedup: speedup runs as the last pass over
the fully assembled video, so nothing needs manual re-timing.

Canonical output: 1080x1920, 30 fps, yuv420p, SAR 1:1, 48k stereo AAC audio.
Exit codes: 0 = success and QC PASS; 2 = QC/pre-check FAIL; 1 = execution error.
"""

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import tempfile

W, H = 1080, 1920          # canonical 9:16
FPS = 30
AR = 48000                 # audio rate

MUSIC_MIN_DB = -35.0       # a WAV quieter than this is treated as broken/silent
LAST_SUB_MIN = 2.0         # soft minimum duration for the last caption event

RISK_DEFAULTS = {
    "text": "Trade responsibly: capital is at risk.",
    "fontsize": 42,
    "y": 1344,
    "fontcolor": "white",
}

# v3: caption presets — ASS force_style overrides applied on top of the .ass
# file (the .ass itself is never touched; the style is swapped at render
# time via subtitles=...:force_style=). caption_font (spec) is layered on
# top of any preset as FontName — the font file still needs to live in
# fonts_dir. Emoji accents inside caption text are an authoring choice made
# by whoever writes the transcript/.ass, not something this tool hardcodes
# (see the SKILL.md judgment points).
CAPTION_PRESETS = {
    "classic_red_box": {           # canon default: red box, MarginV=420
        # NOTE: in ASS BorderStyle=3 (opaque box), libass takes the BOX
        # color from OutlineColour, not BackColour — that tripped up the
        # first version of this preset during testing. Outline also doubles
        # as the box's padding here, so it can't be 0 or the box collapses.
        "BorderStyle": 3, "Outline": 4, "Shadow": 0,
        "PrimaryColour": "&H00FFFFFF", "OutlineColour": "&H000000FF",
        "FontSize": 20, "MarginV": 420,
    },
    "clean_outline": {              # no box, white text with an outline
        "BorderStyle": 1, "Outline": 3, "Shadow": 0,
        "PrimaryColour": "&H00FFFFFF", "OutlineColour": "&H00000000",
        "FontSize": 20, "MarginV": 420,
    },
    "large_emoji": {                 # large, bold — meant for emoji-accented text
        "BorderStyle": 1, "Outline": 2, "Shadow": 1, "Bold": 1,
        "PrimaryColour": "&H00FFFFFF", "OutlineColour": "&H00000000",
        "FontSize": 26, "MarginV": 420,
    },
    "minimal_bottom": {              # minimal, closer to the bottom edge
        "BorderStyle": 1, "Outline": 1, "Shadow": 0,
        "PrimaryColour": "&H00FFFFFF", "OutlineColour": "&H00000000",
        "FontSize": 16, "MarginV": 80,
    },
}


# ----------------------------- utilities -----------------------------

def run(cmd, capture=True):
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         universal_newlines=True)
    if res.returncode != 0:
        raise RuntimeError("CMD FAILED (%d): %s\n%s" % (
            res.returncode, " ".join(cmd), res.stdout[-4000:]))
    return res.stdout


def probe(path):
    out = run(["ffprobe", "-v", "error", "-print_format", "json",
               "-show_streams", "-show_format", path])
    data = json.loads(out)
    v = next((s for s in data["streams"] if s["codec_type"] == "video"), None)
    a = next((s for s in data["streams"] if s["codec_type"] == "audio"), None)
    dur = float(data.get("format", {}).get("duration", 0) or 0)
    fps = 0.0
    if v and v.get("r_frame_rate", "0/1") not in ("0/0", "0/1"):
        num, den = v["r_frame_rate"].split("/")
        fps = float(num) / float(den) if float(den) else 0.0
    return {"width": int(v["width"]) if v else 0,
            "height": int(v["height"]) if v else 0,
            "duration": dur, "has_audio": a is not None, "fps": fps}


def is_image(path):
    return os.path.splitext(path)[1].lower() in (".png", ".jpg", ".jpeg", ".webp")


def audio_mean_db(path):
    """mean_volume of a file in dB (volumedetect)."""
    out = run(["ffmpeg", "-i", path, "-af", "volumedetect", "-f", "null", "-"])
    m = re.search(r"mean_volume:\s*(-?\d+\.?\d*) dB", out)
    return float(m.group(1)) if m else -99.0


def ff_escape(path):
    """Escape a path for use inside a filter argument (subtitles=filename=...)."""
    return path.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def drawtext_escape(text):
    return (text.replace("\\", "\\\\").replace(":", "\\:")
                .replace("'", "\\'").replace(",", "\\,").replace("%", "\\%"))


def _ass_color_to_rgb(ass_color):
    """ASS &HAABBGGRR (or &HBBGGRR) -> (r, g, b) ints 0-255."""
    h = (ass_color or "").upper().replace("&H", "").replace("&", "")
    h = h.rjust(8, "0")
    bb, gg, rr = h[2:4], h[4:6], h[6:8]
    return int(rr, 16), int(gg, 16), int(bb, 16)


def find_bold_font(fonts_dir=None):
    """A bold font file for drawtext (risk warning)."""
    cands = []
    if fonts_dir:
        cands += sorted(glob.glob(os.path.join(fonts_dir, "*Bold*.ttf")))
    cands += ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
              "/Library/Fonts/Arial Bold.ttf"]
    for c in cands:
        if os.path.exists(c):
            return c
    return None


# ----------------------------- .ass parsing -----------------------------

def parse_ass(path):
    """-> {"fontname": str, "events": [(start,end)], "margin_v": int, "play_res_y": int}"""
    fontname, margin_v, play_res_y = None, 0, 1280
    events = []
    ts = lambda t: (lambda h, m, s: float(h) * 3600 + float(m) * 60 + float(s))(*t.split(":"))
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if line.startswith("PlayResY:"):
                play_res_y = int(line.split(":")[1].strip())
            elif line.startswith("Style:"):
                parts = [p.strip() for p in line[len("Style:"):].split(",")]
                if len(parts) >= 22:
                    fontname = parts[1]
                    margin_v = int(float(parts[21]))
            elif line.startswith("Dialogue:"):
                parts = line[len("Dialogue:"):].split(",")
                if len(parts) >= 3:
                    events.append((ts(parts[1].strip()), ts(parts[2].strip())))
    return {"fontname": fontname, "events": events,
            "margin_v": margin_v, "play_res_y": play_res_y}


def font_available(fontname, fonts_dir):
    """Is there a font file matching the .ass fontname inside fonts_dir."""
    if not fonts_dir or not os.path.isdir(fonts_dir):
        return None
    want = re.sub(r"[^a-z0-9]", "", (fontname or "").lower())
    for f in glob.glob(os.path.join(fonts_dir, "*.tt[fc]")) + \
             glob.glob(os.path.join(fonts_dir, "*.otf")):
        base = re.sub(r"[^a-z0-9]", "", os.path.splitext(os.path.basename(f))[0].lower())
        if want and (want in base or base in want):
            return f
    return None


# ----------------------------- spec normalization -----------------------------

def normalize_spec(spec, spec_dir="."):
    """Canonical shape of the spec: aliases, defaults, absolute paths."""
    s = dict(spec)

    def ap(p):
        return p if (not p or os.path.isabs(p)) else os.path.normpath(os.path.join(spec_dir, p))

    for k in ("talking_head", "packshot", "music", "subtitles", "fonts_dir",
              "base_for_postprocess"):
        if s.get(k):
            s[k] = ap(s[k])
    s["overlays"] = [dict(o, path=ap(o["path"])) for o in s.get("overlays", [])]
    sfx = s.get("sfx") or s.get("sfx_whoosh") or []
    s["sfx"] = [dict(x, file=ap(x["file"]), gain=float(x.get("gain", 1.0))) for x in sfx]
    s["zoom_cuts"] = s.get("zoom_cuts", [])
    s["music_weight"] = float(s.get("music_weight", 0.25))
    s["speedup"] = float(s.get("speedup") or 1.0)   # v3: 1.0 = off (default)
    s["caption_preset"] = s.get("caption_preset")   # v3: None = use the .ass's own style
    s["caption_font"] = s.get("caption_font")        # v3: font name (file lives in fonts_dir)
    if s["caption_preset"] and s["caption_preset"] not in CAPTION_PRESETS:
        raise ValueError("Unknown caption_preset '%s', available: %s"
                         % (s["caption_preset"], ", ".join(sorted(CAPTION_PRESETS))))
    if s.get("risk_warning") in (True, {}):
        s["risk_warning"] = dict(RISK_DEFAULTS)
    elif isinstance(s.get("risk_warning"), dict):
        s["risk_warning"] = dict(RISK_DEFAULTS, **s["risk_warning"])
    # zoom_baked defaults to True if talking_head already looks pre-zoomed (filename has "zoom")
    if "zoom_baked" not in s:
        s["zoom_baked"] = "zoom" in os.path.basename(s.get("talking_head", "")).lower()
    return s


# ----------------------------- pre-checks (before assembly) -----------------------------

def pre_checks(spec):
    """Validate inputs BEFORE the expensive build. -> (ok, report)."""
    rep, ok = [], True

    def need(path, what):
        nonlocal ok
        if not path or not os.path.exists(path):
            ok = False
            rep.append("FAIL missing file (%s): %s" % (what, path))
            return False
        return True

    need(spec.get("talking_head"), "talking_head")
    if spec.get("packshot"):
        need(spec["packshot"], "packshot")
    for o in spec["overlays"]:
        need(o["path"], "overlay")
    for x in spec["sfx"]:
        need(x["file"], "sfx")

    # music: exists + loudness (a near-silent WAV mixes in as silence)
    if spec.get("music") and need(spec["music"], "music"):
        db = audio_mean_db(spec["music"])
        if db <= MUSIC_MIN_DB:
            ok = False
            rep.append("FAIL music too quiet: mean %.1f dB (threshold %.0f). "
                       "Normalize the WAV (loudnorm) before building." % (db, MUSIC_MIN_DB))
        else:
            rep.append("OK music: mean %.1f dB" % db)

    # captions: file + font + duration of the last caption event
    if spec.get("subtitles") and need(spec["subtitles"], "subtitles"):
        info = parse_ass(spec["subtitles"])
        if not info["events"]:
            ok = False
            rep.append("FAIL .ass has no Dialogue events")
        else:
            last = info["events"][-1]
            if last[1] - last[0] < LAST_SUB_MIN:
                rep.append("WARN last caption is %.2fs (<%.1fs) — canon asks for 2+s, "
                           "check readability" % (last[1] - last[0], LAST_SUB_MIN))
        f = font_available(info["fontname"], spec.get("fonts_dir"))
        if info["fontname"] and not f:
            ok = False
            rep.append("FAIL font '%s' not found in fonts_dir=%s — ffmpeg will silently "
                       "fall back to a default font. Add the .ttf." %
                       (info["fontname"], spec.get("fonts_dir")))
        elif f:
            rep.append("OK font '%s' -> %s" % (info["fontname"], os.path.basename(f)))
        # v3: caption_font — an override on top of the preset/.ass style, the
        # font file still has to live in fonts_dir or ffmpeg falls back silently
        if spec.get("caption_font"):
            cf = font_available(spec["caption_font"], spec.get("fonts_dir"))
            if not cf:
                ok = False
                rep.append("FAIL caption_font '%s' not found in fonts_dir=%s — "
                           "add the brand .ttf." %
                           (spec["caption_font"], spec.get("fonts_dir")))
            else:
                rep.append("OK caption_font '%s' -> %s" %
                           (spec["caption_font"], os.path.basename(cf)))

    if spec.get("risk_warning"):
        fnt = find_bold_font(spec.get("fonts_dir"))
        if not fnt:
            ok = False
            rep.append("FAIL no bold font found for the risk warning (drawtext)")
        else:
            rep.append("OK risk warning font: %s" % os.path.basename(fnt))

    return ok, rep


# ----------------------------- resumability -----------------------------
# A build may not fit into a single orchestrator call (shell timeout).
# --workdir makes every step idempotent: a finished file is skipped, a
# half-written one (.part) is redone.
RESUME = False


def _done(dst):
    return RESUME and os.path.exists(dst) and os.path.getsize(dst) > 1000


def _finish(part, dst):
    os.replace(part, dst)
    return dst


def _part(dst):
    return dst + ".part.mp4"


# ----------------------------- base assembly -----------------------------

def _canon_video_filter():
    return ("scale=%d:%d:force_original_aspect_ratio=increase,"
            "crop=%d:%d,setsar=1,fps=%d,format=yuv420p" % (W, H, W, H, FPS))


def normalize_base(src, dst, t_end=None):
    """t_end — trims the talking-head tail (canon: end of the last phrase +0.2s)."""
    if _done(dst):
        return dst
    vf = _canon_video_filter()
    p = probe(src)
    cmd = ["ffmpeg", "-y", "-i", src] + (["-t", "%.3f" % t_end] if t_end else []) + ["-vf", vf]
    if p["has_audio"]:
        cmd += ["-c:a", "aac", "-ar", str(AR), "-ac", "2"]
    else:
        cmd = ["ffmpeg", "-y", "-i", src,
               "-f", "lavfi", "-t", str(max(p["duration"], 0.1)),
               "-i", "anullsrc=r=%d:cl=stereo" % AR,
               "-vf", vf, "-c:a", "aac", "-shortest"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
            "-pix_fmt", "yuv420p", _part(dst)]
    run(cmd)
    return _finish(_part(dst), dst)


def apply_zoom_cuts(base, cuts, dst, tmp):
    """Punch-in zooms on the talking-head: hard cut in/out (no smooth zoom),
    per canon. Each zoom segment: center-crop 1/scale and scale back to canon."""
    dur = probe(base)["duration"]
    cuts = sorted([c for c in cuts if float(c["end"]) > float(c["start"])],
                  key=lambda c: float(c["start"]))
    segs, cursor, idx = [], 0.0, 0

    def cut_seg(s, e, scale, out):
        if _done(out):
            return out
        if scale and float(scale) > 1.0:
            sc = float(scale)
            vf = ("crop=iw/%.4f:ih/%.4f:(iw-iw/%.4f)/2:(ih-ih/%.4f)/2,"
                  "scale=%d:%d,setsar=1" % (sc, sc, sc, sc, W, H))
        else:
            vf = "setsar=1"
        fc = ("[0:v]trim=start=%.3f:duration=%.3f,setpts=PTS-STARTPTS,%s[v];"
              "[0:a]atrim=start=%.3f:duration=%.3f,asetpts=PTS-STARTPTS[a]"
              % (s, e - s, vf, s, e - s))
        run(["ffmpeg", "-y", "-i", base, "-filter_complex", fc,
             "-map", "[v]", "-map", "[a]", "-t", "%.3f" % (e - s),
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
             "-pix_fmt", "yuv420p", "-r", str(FPS),
             "-video_track_timescale", "90000",
             "-c:a", "aac", "-ar", str(AR), "-ac", "2", _part(out)])
        return _finish(_part(out), out)

    for c in cuts:
        s, e = max(0.0, float(c["start"])), min(dur, float(c["end"]))
        if s > cursor + 0.02:
            segs.append(cut_seg(cursor, s, None, os.path.join(tmp, "z%02d.mp4" % idx)))
            idx += 1
        segs.append(cut_seg(s, e, c.get("scale", 1.15), os.path.join(tmp, "z%02d.mp4" % idx)))
        idx += 1
        cursor = e
    if cursor < dur - 0.02:
        segs.append(cut_seg(cursor, dur, None, os.path.join(tmp, "z%02d.mp4" % idx)))
    if not segs:
        return base
    concat_segments(segs, dst)
    return dst


def make_overlay_segment(base, seg_start, seg_dur, broll, broll_scale_h, dst,
                         broll_align="center"):
    """Background = blurred base, B-roll composited on top (fit-height when scale_h=1.0)."""
    if _done(dst):
        return dst
    bh = int(H * broll_scale_h)
    y_expr = "0" if broll_align == "top" else "(H-h)/2"
    fc = ("[0:v]trim=start=%.3f:duration=%.3f,setpts=PTS-STARTPTS,"
          "boxblur=20:2[bg];"
          "[1:v]scale=-2:%d,scale='min(iw,%d)':-2,setsar=1,setpts=PTS-STARTPTS[fg];"
          "[bg][fg]overlay=(W-w)/2:%s:shortest=0[v];"
          "[0:a]atrim=start=%.3f:duration=%.3f,asetpts=PTS-STARTPTS[a]"
          % (seg_start, seg_dur, bh, W, y_expr, seg_start, seg_dur))
    run(["ffmpeg", "-y", "-i", base, "-i", broll,
         "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
         "-t", "%.3f" % seg_dur,
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
         "-pix_fmt", "yuv420p", "-r", str(FPS), "-video_track_timescale", "90000",
         "-c:a", "aac", "-ar", str(AR), "-ac", "2", _part(dst)])
    return _finish(_part(dst), dst)


def make_plain_segment(base, seg_start, seg_dur, dst):
    if _done(dst):
        return dst
    fc = ("[0:v]trim=start=%.3f:duration=%.3f,setpts=PTS-STARTPTS,setsar=1[v];"
          "[0:a]atrim=start=%.3f:duration=%.3f,asetpts=PTS-STARTPTS[a]"
          % (seg_start, seg_dur, seg_start, seg_dur))
    run(["ffmpeg", "-y", "-i", base,
         "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
         "-t", "%.3f" % seg_dur,
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
         "-pix_fmt", "yuv420p", "-r", str(FPS), "-video_track_timescale", "90000",
         "-c:a", "aac", "-ar", str(AR), "-ac", "2", _part(dst)])
    return _finish(_part(dst), dst)


def normalize_packshot(spec, dst):
    if _done(dst):
        return dst
    path = spec["packshot"]
    vf = _canon_video_filter()
    if is_image(path):
        dur = float(spec.get("packshot_duration", 1.6))
        cmd = ["ffmpeg", "-y", "-loop", "1", "-t", "%.3f" % dur, "-i", path,
               "-f", "lavfi", "-t", "%.3f" % dur, "-i",
               "anullsrc=r=%d:cl=stereo" % AR,
               "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
               "-pix_fmt", "yuv420p", "-r", str(FPS),
               "-c:a", "aac", "-ar", str(AR), "-ac", "2", "-shortest", _part(dst)]
    else:
        p = probe(path)
        if p["has_audio"]:
            cmd = ["ffmpeg", "-y", "-i", path, "-vf", vf,
                   "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                   "-pix_fmt", "yuv420p", "-r", str(FPS),
                   "-c:a", "aac", "-ar", str(AR), "-ac", "2", _part(dst)]
        else:
            cmd = ["ffmpeg", "-y", "-i", path,
                   "-f", "lavfi", "-i", "anullsrc=r=%d:cl=stereo" % AR,
                   "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                   "-pix_fmt", "yuv420p", "-r", str(FPS),
                   "-c:a", "aac", "-ar", str(AR), "-ac", "2", "-shortest", _part(dst)]
    run(cmd)
    return _finish(_part(dst), dst)


def concat_segments(segments, dst):
    if _done(dst):
        return dst
    inputs = []
    for s in segments:
        inputs += ["-i", s]
    n = len(segments)
    streams = "".join("[%d:v][%d:a]" % (i, i) for i in range(n))
    fc = "%sconcat=n=%d:v=1:a=1[v][a]" % (streams, n)
    run(["ffmpeg", "-y"] + inputs + [
        "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
        "-pix_fmt", "yuv420p", "-r", str(FPS),
        "-c:a", "aac", "-ar", str(AR), "-ac", "2",
        "-movflags", "+faststart", _part(dst)])
    return _finish(_part(dst), dst)


def build_base(spec, out_path, tmp):
    """Stage 1: talking-head (+zoom-cuts) + B-roll overlays + packshot -> base."""
    th = spec["talking_head"]
    overlays = sorted(spec.get("overlays", []), key=lambda o: float(o["start"]))
    broll_scale_h = float(spec.get("broll_scale_h", 1.0))
    broll_align = spec.get("broll_align", "center")

    base = normalize_base(th, os.path.join(tmp, "base.mp4"),
                          t_end=spec.get("th_end"))
    if spec.get("zoom_cuts") and not spec.get("zoom_baked"):
        base = apply_zoom_cuts(base, spec["zoom_cuts"],
                               os.path.join(tmp, "base_zoom.mp4"), tmp)
    base_dur = probe(base)["duration"]

    segments, cursor, idx = [], 0.0, 0
    for ov in overlays:
        s = max(0.0, float(ov["start"]))
        e = min(base_dur, float(ov["end"]))
        if e <= s:
            continue
        if s > cursor + 0.02:
            segments.append(make_plain_segment(
                base, cursor, s - cursor, os.path.join(tmp, "seg%02d.mp4" % idx)))
            idx += 1
        segments.append(make_overlay_segment(
            base, s, e - s, ov["path"], broll_scale_h,
            os.path.join(tmp, "seg%02d.mp4" % idx), broll_align))
        idx += 1
        cursor = e
    if cursor < base_dur - 0.02:
        segments.append(make_plain_segment(
            base, cursor, base_dur - cursor, os.path.join(tmp, "seg%02d.mp4" % idx)))
        idx += 1
    if not segments:
        segments = [base]

    if spec.get("packshot"):
        segments.append(normalize_packshot(spec, os.path.join(tmp, "packshot.mp4")))
    concat_segments(segments, out_path)
    return out_path, base_dur


def post_process(spec, base_path, main_dur, out_path):
    """Stage 2 (one ffmpeg pass): SFX + music + captions + risk warning.
    main_dur — duration BEFORE the packshot (the risk warning must not run
    into the packshot)."""
    if _done(out_path):
        return out_path
    total = probe(base_path)["duration"]

    vf_parts = []
    if spec.get("subtitles"):
        sub = "subtitles=filename='%s'" % ff_escape(spec["subtitles"])
        if spec.get("fonts_dir"):
            sub += ":fontsdir='%s'" % ff_escape(spec["fonts_dir"])
        style = dict(CAPTION_PRESETS.get(spec.get("caption_preset") or "", {}))
        if spec.get("caption_font"):
            style["FontName"] = spec["caption_font"]
        if style:
            style_str = ",".join("%s=%s" % (k, v) for k, v in style.items())
            sub += ":force_style='%s'" % style_str
        vf_parts.append(sub)
    rw = spec.get("risk_warning")
    if rw:
        rw_end = rw.get("end") or max(0.0, main_dur - 0.1)
        fnt = find_bold_font(spec.get("fonts_dir"))
        vf_parts.append(
            "drawtext=fontfile='%s':text='%s':fontsize=%d:fontcolor=%s:"
            "x=(w-text_w)/2:y=%d:shadowcolor=black@0.7:shadowx=2:shadowy=2:"
            "enable='between(t,0,%.2f)'"
            % (ff_escape(fnt), drawtext_escape(rw["text"]), int(rw["fontsize"]),
               rw.get("fontcolor", "white"), int(rw["y"]), float(rw_end)))
    vchain = "[0:v]" + (",".join(vf_parts) if vf_parts else "null") + "[v]"

    inputs = ["-i", base_path]
    achains, mix_labels = [], ["[0:a]"]
    iidx = 1
    for k, x in enumerate(spec.get("sfx", [])):
        inputs += ["-i", x["file"]]
        ms = int(round(float(x["start"]) * 1000))
        achains.append("[%d:a]volume=%.3f,adelay=%d|%d,apad[sx%d]"
                       % (iidx, x.get("gain", 1.0), ms, ms, k))
        mix_labels.append("[sx%d]" % k)
        iidx += 1
    if spec.get("music"):
        inputs += ["-stream_loop", "-1", "-i", spec["music"]]
        achains.append("[%d:a]volume=%.3f,atrim=0:%.3f,asetpts=PTS-STARTPTS[mus]"
                       % (iidx, spec["music_weight"], total))
        mix_labels.append("[mus]")
        iidx += 1

    if len(mix_labels) > 1:
        achain = ";".join(achains) + ";%samix=inputs=%d:duration=first:normalize=0[a]" \
                 % ("".join(mix_labels), len(mix_labels))
    else:
        achain = "[0:a]anull[a]"

    fc = vchain + ";" + achain
    run(["ffmpeg", "-y"] + inputs + [
        "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
        "-t", "%.3f" % total,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
        "-pix_fmt", "yuv420p", "-r", str(FPS),
        "-c:a", "aac", "-ar", str(AR), "-ac", "2",
        "-movflags", "+faststart", _part(out_path)])
    return _finish(_part(out_path), out_path)


def apply_speedup(src, dst, factor):
    """v3: pitch-preserving speedup — atempo (audio) + setpts (video).
    Applied LAST, over the already-fully-assembled video (captions are
    already baked into the pixels, music/risk warning already mixed in) —
    so the spec/captions do not need re-timing: everything compresses
    uniformly and stays in sync by construction. atempo, not asetrate
    (asetrate changes pitch along with speed, which is exactly what this
    flag is meant to avoid)."""
    if _done(dst):
        return dst
    factor = float(factor)
    # atempo is only valid in the 0.5-2.0 range; one node is enough for 1.1x
    atempo = "atempo=%.4f" % factor if 0.5 <= factor <= 2.0 else \
             ",".join(["atempo=2.0"] * int(factor // 2) + ["atempo=%.4f" % (factor / (2.0 ** int(factor // 2)))])
    run(["ffmpeg", "-y", "-i", src,
         "-vf", "setpts=PTS/%.4f,fps=%d" % (factor, FPS),
         "-af", atempo,
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
         "-pix_fmt", "yuv420p", "-r", str(FPS),
         "-c:a", "aac", "-ar", str(AR), "-ac", "2",
         "-movflags", "+faststart", _part(dst)])
    return _finish(_part(dst), dst)


def build(spec, out_path, workdir=None):
    """workdir -> resumable build: a repeat call finishes whatever steps are
    still missing (for orchestrators with a shell timeout)."""
    global RESUME
    if workdir:
        os.makedirs(workdir, exist_ok=True)
        RESUME = True
        tmp_ctx = None
        tmp = workdir
    else:
        tmp_ctx = tempfile.TemporaryDirectory()
        tmp = tmp_ctx.name
    try:
        speedup = float(spec.get("speedup") or 1.0)
        final_target = out_path
        if speedup != 1.0:
            final_target = os.path.join(tmp, "pre_speedup.mp4")

        needs_post = bool(spec.get("sfx") or spec.get("music")
                          or spec.get("subtitles") or spec.get("risk_warning"))
        if needs_post:
            base = os.path.join(tmp, "assembled_base.mp4")
            _, main_dur = build_base(spec, base, tmp)
            post_process(spec, base, main_dur, final_target)
        else:
            _, main_dur = build_base(spec, final_target, tmp)

        if speedup != 1.0:
            apply_speedup(final_target, out_path, speedup)
    finally:
        if tmp_ctx:
            tmp_ctx.cleanup()
    return out_path


# ----------------------------- QC v2 -----------------------------

def _grab_frame(path, t, dst):
    run(["ffmpeg", "-y", "-ss", "%.3f" % t, "-i", path, "-frames:v", "1", dst])
    return dst


def _pixels(dst):
    from PIL import Image
    import numpy as np
    return np.asarray(Image.open(dst).convert("RGB"))


def qc(path, spec=None, strict=True):
    """QC v2. Basic checks + layer checks (with a spec): music audible,
    captions burned in, risk warning present and NOT over the packshot.
    -> (ok, report)."""
    report, ok = [], True
    p = probe(path)

    # 1) format
    if (p["width"], p["height"]) != (W, H):
        ok = False
        report.append("FAIL format: %dx%d, expected %dx%d (9:16)"
                      % (p["width"], p["height"], W, H))
    else:
        report.append("OK format: %dx%d (9:16)" % (W, H))

    # 2) letterbox
    out = run(["ffmpeg", "-i", path, "-vf", "cropdetect=24:2:0", "-f", "null", "-"])
    crops = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", out)
    if crops:
        cw, ch, cx, cy = map(int, crops[-1])
        if cw < W - 4 or ch < H - 4:
            ok = False
            report.append("FAIL letterbox: content %dx%d in a %dx%d frame"
                          % (cw, ch, W, H))
        else:
            report.append("OK no letterbox (content %dx%d)" % (cw, ch))
    else:
        report.append("WARN cropdetect returned nothing")

    # 3) black frames
    out = run(["ffmpeg", "-i", path, "-vf",
               "blackdetect=d=0.05:pix_th=0.03", "-f", "null", "-"])
    blacks = re.findall(r"black_start:(\d+\.?\d*) black_end:(\d+\.?\d*)", out)
    if blacks:
        ok = False
        spans = ", ".join("%.2f-%.2fs" % (float(a), float(b)) for a, b in blacks)
        report.append("FAIL black frames: %s" % spans)
    else:
        report.append("OK no black frames/joins")

    # 4) audio
    if not p["has_audio"]:
        ok = False
        report.append("FAIL no audio track")
    else:
        mean = audio_mean_db(path)
        if mean <= -50.0:
            ok = False
            report.append("FAIL audio is near-silent (mean %.1f dB)" % mean)
        else:
            report.append("OK audio (mean %.1f dB)" % mean)

    # ---- layer checks (need a spec) ----
    if spec:
        packshot_dur = 0.0
        if spec.get("packshot"):
            packshot_dur = (float(spec.get("packshot_duration", 1.6))
                            if is_image(spec["packshot"])
                            else probe(spec["packshot"])["duration"])
        main_dur = p["duration"] - packshot_dur

        # 5) music audible: no silence >2s in the main part (the voiceover
        #    has pauses; the music track must fill them)
        if spec.get("music"):
            out = run(["ffmpeg", "-t", "%.2f" % max(main_dur, 1), "-i", path,
                       "-af", "silencedetect=n=-45dB:d=2.0", "-f", "null", "-"])
            sil = re.findall(r"silence_start:\s*(-?\d+\.?\d*)", out)
            if sil:
                ok = False
                report.append("FAIL music not audible: silence >2s in the main part "
                              "(%d spans) — the music layer is lost or too quiet" % len(sil))
            else:
                report.append("OK music: no silent gaps in the main part")

        # 6) captions burned in: check for the preset's own color in-frame
        # during an active event. classic_red_box (or no preset set, i.e.
        # whatever style already lives in the .ass — historically always the
        # red box) keeps the original red-box pixel check; the other v3
        # presets have no box, so we check for their (white) PrimaryColour
        # text instead, same technique already used for the risk warning.
        if spec.get("subtitles") and os.path.exists(spec["subtitles"]):
            info = parse_ass(spec["subtitles"])
            preset_name = spec.get("caption_preset")
            style = CAPTION_PRESETS.get(preset_name, {})
            uses_box = style.get("BorderStyle") == 3 or not preset_name
            if info["events"]:
                mid_ev = info["events"][len(info["events"]) // 2]
                t = (mid_ev[0] + mid_ev[1]) / 2
                with tempfile.TemporaryDirectory() as td:
                    px = _pixels(_grab_frame(path, t, os.path.join(td, "f.png")))
                    band = px[H // 2:, :, :]  # bottom half of the frame
                    if uses_box:
                        box_rgb = _ass_color_to_rgb(style.get("OutlineColour", "&H000000FF"))
                        count = ((abs(band[:, :, 0].astype("int16") - box_rgb[0]) < 60)
                                & (abs(band[:, :, 1].astype("int16") - box_rgb[1]) < 60)
                                & (abs(band[:, :, 2].astype("int16") - box_rgb[2]) < 60)).sum()
                        label, min_px = "box color", 500
                    else:
                        text_rgb = _ass_color_to_rgb(style.get("PrimaryColour", "&H00FFFFFF"))
                        count = ((band[:, :, 0] > text_rgb[0] - 60)
                                & (band[:, :, 1] > text_rgb[1] - 60)
                                & (band[:, :, 2] > text_rgb[2] - 60)).sum()
                        label, min_px = "text color", 150
                if count < min_px:
                    ok = False
                    report.append("FAIL captions not found in frame at t=%.1fs "
                                  "(%s: %d px) — the caption layer is lost" % (t, label, count))
                else:
                    report.append("OK captions burned in (t=%.1fs, %s %d px)" % (t, label, count))

        # 7) risk warning: white text in its band on the video, NOT on the packshot
        rw = spec.get("risk_warning")
        if rw:
            import numpy as np
            y0 = max(0, int(rw.get("y", RISK_DEFAULTS["y"])) - 10)
            y1 = min(H, y0 + int(rw.get("fontsize", 42)) + 20)
            with tempfile.TemporaryDirectory() as td:
                # a static drawtext is white in EVERY frame -> take the min
                # across 3 frames: moving white content cancels out in the
                # min, the static text survives
                times = [min(3.0, main_dur * 0.2), main_dur * 0.45, main_dur * 0.8]
                bands = []
                for i, t in enumerate(times):
                    px = _pixels(_grab_frame(path, t, os.path.join(td, "rw%d.png" % i)))
                    bands.append(px[y0:y1, :, :].astype("int16"))
                mn = np.minimum(np.minimum(bands[0], bands[1]), bands[2])
                white = ((mn[:, :, 0] > 200) & (mn[:, :, 1] > 200)
                         & (mn[:, :, 2] > 200)).sum()
                if white < 150:
                    ok = False
                    report.append("FAIL risk warning not found (stable-white px "
                                  "in band y=%d..%d: %d)" % (y0, y1, white))
                else:
                    report.append("OK risk warning present (%d px)" % white)
                if packshot_dur > 0.3:
                    tp = p["duration"] - packshot_dur / 2
                    px2 = _pixels(_grab_frame(path, tp, os.path.join(td, "ps.png")))
                    band2 = px2[y0:y1, :, :]
                    white2 = ((band2[:, :, 0] > 220) & (band2[:, :, 1] > 220)
                              & (band2[:, :, 2] > 220)).sum()
                    if white2 > 150 and white2 > white * 0.5:
                        report.append("WARN risk warning may be bleeding into the packshot "
                                      "(t=%.1fs, %d white px) — check visually"
                                      % (tp, white2))
                    else:
                        report.append("OK risk warning not on the packshot")

    report.append("Duration: %.2fs" % p["duration"])
    return ok, report


# ----------------------------- perception pass -----------------------------

def perceive(path, spec, out_sheet):
    """Contact sheet of every cut: for each B-roll/zoom boundary, a frame
    BEFORE and AFTER (+-0.2s) on one grid, plus a cut-visibility metric
    (mean abs diff). Look at the sheet with your own eyes (Read) before
    sending anything to a reviewer."""
    from PIL import Image, ImageDraw
    import numpy as np
    bounds = []
    for o in spec.get("overlays", []):
        bounds.append((float(o["start"]), "broll_in"))
        bounds.append((float(o["end"]), "broll_out"))
    ov_ranges = [(float(o["start"]), float(o["end"])) for o in spec.get("overlays", [])]
    for z in spec.get("zoom_cuts", []):
        for t, nm in ((float(z["start"]), "zoom_in"), (float(z["end"]), "zoom_out")):
            # zooms fully hidden under B-roll are invisible to the viewer, skip them
            hidden = any(a - 0.05 < t < b + 0.05 for a, b in ov_ranges)
            near_edge = any(abs(t - x) < 0.1 for x, _ in bounds)
            if not hidden or near_edge:
                if not near_edge:
                    bounds.append((t, nm))
    bounds = sorted(set(bounds))
    tw, th_ = 216, 384  # 9:16 tile
    rows = len(bounds)
    sheet = Image.new("RGB", (tw * 2 + 260, th_ * rows + 8 * (rows + 1)), (30, 32, 50))
    d = ImageDraw.Draw(sheet)
    report = []
    with tempfile.TemporaryDirectory() as td:
        for i, (t, nm) in enumerate(bounds):
            y = 8 + i * (th_ + 8)
            imgs = []
            for j, tt in enumerate((max(0, t - 0.2), t + 0.2)):
                f = _grab_frame(path, tt, os.path.join(td, "p%d_%d.png" % (i, j)))
                im = Image.open(f).convert("RGB").resize((tw, th_))
                imgs.append(im)
                sheet.paste(im, (260 + j * tw, y))
            a, b = (np.asarray(im, dtype="int16") for im in imgs)
            diff = float(np.abs(a - b).mean())
            visible = diff > 12.0
            report.append("%s %.2fs: diff=%.1f %s" % (
                nm, t, diff, "OK cut is visible" if visible
                else "WARN no visible change of shot — this cut may look off"))
            d.text((10, y + 6), "%.2fs" % t, fill=(255, 255, 255))
            d.text((10, y + 26), nm, fill=(250, 56, 16) if "broll" in nm else (160, 163, 176))
            d.text((10, y + 46), "diff %.1f" % diff,
                   fill=(69, 180, 59) if visible else (255, 189, 22))
    sheet.save(out_sheet)
    return report, out_sheet


# ----------------------------- per-user config (v3) -----------------------------

def load_user_config(path=None):
    """Tiny YAML: flat "key: value" pairs, no nesting (avoids pulling in
    PyYAML, which is outside this skill's declared dependencies). Lives in
    the USER'S OWN project folder, not in the skill (the point is one shared
    spot-assembly plus a personal config on top, instead of forking the
    skill per user). Known keys: caption_preset, caption_font, speedup,
    music_weight, dup_keep. Anything explicit in spec.json always wins over
    the config; --speedup on the CLI wins over both spec.json and the config."""
    path = path or "user_config.yaml"
    if not os.path.exists(path):
        return {}
    cfg = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            k, v = line.split(":", 1)
            k, v = k.strip(), v.strip().strip("\"'")
            if v.lower() in ("true", "false"):
                v = v.lower() == "true"
            else:
                try:
                    v = float(v) if "." in v else int(v)
                except ValueError:
                    pass
            cfg[k] = v
    return cfg


def apply_user_config_defaults(raw_spec, cfg):
    """Config values fill in only the fields not already explicit in spec.json."""
    for key in ("caption_preset", "caption_font", "speedup", "music_weight"):
        if key in cfg and key not in raw_spec:
            raw_spec[key] = cfg[key]
    return raw_spec


# ----------------------------- CLI -----------------------------

def main():
    ap = argparse.ArgumentParser(
        description="Spot assembly v3 — full spec in one pass + QC v2")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="pre-checks -> build the whole spec -> QC v2")
    b.add_argument("--spec", required=True)
    b.add_argument("--out", required=True)
    b.add_argument("--allow-qc-fail", action="store_true")
    b.add_argument("--workdir", help="resumable build: a repeat call finishes remaining "
                                     "steps. IMPORTANT: use a new workdir per new spot/spec")
    b.add_argument("--speedup", type=float,
                   help="v3: override spec['speedup'] (CLI wins over spec.json and config)")
    b.add_argument("--user-config", help="v3: path to user_config.yaml "
                                         "(default: ./user_config.yaml in the working folder)")

    q = sub.add_parser("qc", help="QC an existing mp4; --spec enables the layer checks")
    q.add_argument("--in", dest="inp", required=True)
    q.add_argument("--spec")

    pv = sub.add_parser("perceive", help="contact sheet of every cut — look at it before sending")
    pv.add_argument("--in", dest="inp", required=True)
    pv.add_argument("--spec", required=True)
    pv.add_argument("--out", required=True)

    args = ap.parse_args()

    if args.cmd == "perceive":
        with open(args.spec) as f:
            spec = normalize_spec(json.load(f), os.path.dirname(os.path.abspath(args.spec)))
        report, sheet = perceive(args.inp, spec, args.out)
        print("\n".join(report))
        print("\nSheet: %s — open it with your own eyes (Read) before sending." % sheet)
        sys.exit(0)

    if args.cmd == "qc":
        spec = None
        if args.spec:
            with open(args.spec) as f:
                spec = normalize_spec(json.load(f), os.path.dirname(os.path.abspath(args.spec)))
        ok, report = qc(args.inp, spec)
        print("\n".join(report))
        print("\n=== QC %s ===" % ("PASS" if ok else "FAIL"))
        sys.exit(0 if ok else 2)

    if args.cmd == "build":
        with open(args.spec) as f:
            raw_spec = json.load(f)
        cfg = load_user_config(args.user_config)
        raw_spec = apply_user_config_defaults(raw_spec, cfg)
        spec = normalize_spec(raw_spec, os.path.dirname(os.path.abspath(args.spec)))
        if args.speedup is not None:
            spec["speedup"] = args.speedup
        ok, rep = pre_checks(spec)
        print("\n".join(rep))
        if not ok:
            print("\n=== PRE-CHECK FAIL — build not started ===")
            sys.exit(2)
        print("\nBuilding (full spec) -> %s" % args.out)
        build(spec, args.out, workdir=args.workdir)
        ok, report = qc(args.out, spec)
        print("\n".join(report))
        print("\n=== QC %s ===" % ("PASS" if ok else "FAIL"))
        if not ok and not args.allow_qc_fail:
            print("QC failed — the file was built, but it must NOT be sent to a reviewer.")
            sys.exit(2)
        sys.exit(0)


if __name__ == "__main__":
    main()
