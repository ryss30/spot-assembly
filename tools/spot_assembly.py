#!/usr/bin/env python3
"""
fxpro_spot_assembly.py — детерминированный движок сборки FX Pro спота.
v2 (2026-07-01): ПОЛНАЯ спека одним проходом — база (talking-head + B-roll +
packshot) + zoom-cuts + SFX + музыка + субтитры + risk warning + QC v2.

Урок v19: ASSEMBLER собирал только базу, музыка/сабы/risk warning были ручными
ffmpeg-шагами → один прогон их забыл → «всё сломано». Теперь build исполняет
ВЕСЬ current_spot_spec, ручных пост-шагов нет по построению.
Урок v24: музыка на −54 dB = тишина → build-time проверка уровня WAV.

Использование:
  # Полная сборка по спеке (единственный канонический путь):
  python3 fxpro_spot_assembly.py build --spec spec.json --out spot_vN.mp4
  # QC готового mp4; со спекой включаются слоевые проверки (сабы/музыка/risk):
  python3 fxpro_spot_assembly.py qc --in spot_vN.mp4 [--spec spec.json]

Формат spec.json (все поля кроме talking_head опциональны; старые спеки v1 валидны):
{
  "talking_head": "artifacts/th.mp4",
  "packshot": "artifacts/packshot.mp4",      # mp4 или png/jpg
  "packshot_duration": 2.0,                  # для картинки
  "broll_scale_h": 1.0,                      # LOCKED 2026-07-01: fit-height
  "broll_align": "center",
  "overlays": [{"path": "...", "start": 1.7, "end": 7.0}],
  "zoom_cuts": [{"start": 1.7, "end": 4.2, "scale": 1.15}],
  "zoom_baked": true,                        # true = зумы уже в talking_head файле
  "sfx_whoosh": [{"start": 1.7, "file": "artifacts/whoosh.wav", "gain": 1.0}],
  "music": "artifacts/music.wav",
  "music_weight": 0.40,
  "subtitles": "artifacts/subs.ass",
  "fonts_dir": "artifacts/fonts",            # шрифты для .ass (Inter-Bold и т.п.)
  "risk_warning": {"text": "Trade responsibly: capital is at risk.",
                   "fontsize": 42, "y": 1344, "end": null}  # end=null → авто до пэкшота
}

Канон вывода: 1080x1920, 30 fps, yuv420p, SAR 1:1, аудио 48k stereo AAC.
Коды возврата: 0 — успех и QC PASS; 2 — QC/pre-check FAIL; 1 — ошибка исполнения.
"""

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import tempfile

W, H = 1080, 1920          # канон 9:16
FPS = 30
AR = 48000                 # audio rate

MUSIC_MIN_DB = -35.0       # WAV тише — считаем битым (урок v24: −54 dB)
LAST_SUB_MIN = 2.0         # мягкая норма длительности последнего саба (canon)

RISK_DEFAULTS = {          # RISK_WARNING_SPEC из ledger (v18)
    "text": "Trade responsibly: capital is at risk.",
    "fontsize": 42,
    "y": 1344,
    "fontcolor": "white",
}


# ----------------------------- утилиты -----------------------------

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
    """mean_volume файла в dB (volumedetect)."""
    out = run(["ffmpeg", "-i", path, "-af", "volumedetect", "-f", "null", "-"])
    m = re.search(r"mean_volume:\s*(-?\d+\.?\d*) dB", out)
    return float(m.group(1)) if m else -99.0


def ff_escape(path):
    """Экранирование пути для аргумента фильтра (subtitles=filename=...)."""
    return path.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def drawtext_escape(text):
    return (text.replace("\\", "\\\\").replace(":", "\\:")
                .replace("'", "\\'").replace(",", "\\,").replace("%", "\\%"))


def find_bold_font(fonts_dir=None):
    """Файл жирного шрифта для drawtext (risk warning)."""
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


# ----------------------------- парс .ass -----------------------------

def parse_ass(path):
    """→ {"fontname": str, "events": [(start,end)], "margin_v": int, "play_res_y": int}"""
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
    """Есть ли файл шрифта под имя из .ass в fonts_dir."""
    if not fonts_dir or not os.path.isdir(fonts_dir):
        return None
    want = re.sub(r"[^a-z0-9]", "", (fontname or "").lower())
    for f in glob.glob(os.path.join(fonts_dir, "*.tt[fc]")) + \
             glob.glob(os.path.join(fonts_dir, "*.otf")):
        base = re.sub(r"[^a-z0-9]", "", os.path.splitext(os.path.basename(f))[0].lower())
        if want and (want in base or base in want):
            return f
    return None


# ----------------------------- нормализация спеки -----------------------------

def normalize_spec(spec, spec_dir="."):
    """Единый вид спеки: алиасы, дефолты, абсолютные пути."""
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
    if s.get("risk_warning") in (True, {}):
        s["risk_warning"] = dict(RISK_DEFAULTS)
    elif isinstance(s.get("risk_warning"), dict):
        s["risk_warning"] = dict(RISK_DEFAULTS, **s["risk_warning"])
    # zoom_baked=True по умолчанию, если talking_head уже с зумами (имя *_zoom_*)
    if "zoom_baked" not in s:
        s["zoom_baked"] = "zoom" in os.path.basename(s.get("talking_head", "")).lower()
    return s


# ----------------------------- pre-checks (до сборки) -----------------------------

def pre_checks(spec):
    """Проверка входов ДО дорогой сборки. → (ok, report)."""
    rep, ok = [], True

    def need(path, what):
        nonlocal ok
        if not path or not os.path.exists(path):
            ok = False
            rep.append("FAIL нет файла (%s): %s" % (what, path))
            return False
        return True

    need(spec.get("talking_head"), "talking_head")
    if spec.get("packshot"):
        need(spec["packshot"], "packshot")
    for o in spec["overlays"]:
        need(o["path"], "overlay")
    for x in spec["sfx"]:
        need(x["file"], "sfx")

    # музыка: существует + уровень (урок v24: −54 dB WAV = тишина после микса)
    if spec.get("music") and need(spec["music"], "music"):
        db = audio_mean_db(spec["music"])
        if db <= MUSIC_MIN_DB:
            ok = False
            rep.append("FAIL музыка слишком тихая: mean %.1f dB (порог %.0f). "
                       "Нормализуй WAV (loudnorm) перед сборкой." % (db, MUSIC_MIN_DB))
        else:
            rep.append("OK музыка: mean %.1f dB" % db)

    # субтитры: файл + шрифт + длительность последнего саба
    if spec.get("subtitles") and need(spec["subtitles"], "subtitles"):
        info = parse_ass(spec["subtitles"])
        if not info["events"]:
            ok = False
            rep.append("FAIL в .ass нет ни одного Dialogue")
        else:
            last = info["events"][-1]
            if last[1] - last[0] < LAST_SUB_MIN:
                rep.append("WARN последний саб %.2fs (<%.1fs) — canon asks 2+s "
                           "(canon); проверь читаемость" % (last[1] - last[0], LAST_SUB_MIN))
        f = font_available(info["fontname"], spec.get("fonts_dir"))
        if info["fontname"] and not f:
            ok = False
            rep.append("FAIL шрифт '%s' не найден в fonts_dir=%s — ffmpeg молча "
                       "подставит fallback (canon). Положи .ttf." %
                       (info["fontname"], spec.get("fonts_dir")))
        elif f:
            rep.append("OK шрифт '%s' → %s" % (info["fontname"], os.path.basename(f)))

    if spec.get("risk_warning"):
        fnt = find_bold_font(spec.get("fonts_dir"))
        if not fnt:
            ok = False
            rep.append("FAIL не найден bold-шрифт для risk warning (drawtext)")
        else:
            rep.append("OK risk warning шрифт: %s" % os.path.basename(fnt))

    # cut-mask check removed per canon: zooms must not exist in broll windows.
    # # (zoom_cuts must not exist inside B-roll windows at all;
    # на фильтрацию ассемблером). Это делает одновременное маскирование обоих B-roll сплайсов
    # masking would violate canon 2.1 and 2.8.
    # 
    return ok, rep


# ----------------------------- резюмируемость -----------------------------
# Сборка может не влезать в один вызов оркестратора (таймаут шелла). --workdir
# делает шаги идемпотентными: готовый файл скипается, битый (.part) переделывается.
RESUME = False


def _done(dst):
    return RESUME and os.path.exists(dst) and os.path.getsize(dst) > 1000


def _finish(part, dst):
    os.replace(part, dst)
    return dst


def _part(dst):
    return dst + ".part.mp4"


# ----------------------------- базовая сборка -----------------------------

def _canon_video_filter():
    return ("scale=%d:%d:force_original_aspect_ratio=increase,"
            "crop=%d:%d,setsar=1,fps=%d,format=yuv420p" % (W, H, W, H, FPS))


def normalize_base(src, dst):
    if _done(dst):
        return dst
    vf = _canon_video_filter()
    p = probe(src)
    cmd = ["ffmpeg", "-y", "-i", src, "-vf", vf]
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
    """Укрупнения на talking-head: прямая склейка (без плавного зума), canon 2.5.
    Каждый zoom-кусок: центр-кроп 1/scale и масштаб обратно в канон."""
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
    """Фон = размытая база, поверх B-roll (fit-height при scale_h=1.0, canon §3)."""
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
    """Этап 1: talking-head (+zoom-cuts) + B-roll overlays + packshot → base."""
    th = spec["talking_head"]
    overlays = sorted(spec.get("overlays", []), key=lambda o: float(o["start"]))
    broll_scale_h = float(spec.get("broll_scale_h", 1.0))
    broll_align = spec.get("broll_align", "center")

    base = normalize_base(th, os.path.join(tmp, "base.mp4"))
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
    """Этап 2 (один ffmpeg-проход): SFX + музыка + субтитры + risk warning.
    main_dur — длительность ДО пэкшота (risk warning не заезжает на пэкшот,
    canon §4.7)."""
    if _done(out_path):
        return out_path
    total = probe(base_path)["duration"]

    vf_parts = []
    if spec.get("subtitles"):
        sub = "subtitles=filename='%s'" % ff_escape(spec["subtitles"])
        if spec.get("fonts_dir"):
            sub += ":fontsdir='%s'" % ff_escape(spec["fonts_dir"])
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


def build(spec, out_path, workdir=None):
    """workdir → идемпотентная резюмируемая сборка: повторный вызов доделывает
    недостающие шаги (для оркестраторов с таймаутом шелла)."""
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
        needs_post = bool(spec.get("sfx") or spec.get("music")
                          or spec.get("subtitles") or spec.get("risk_warning"))
        if needs_post:
            base = os.path.join(tmp, "assembled_base.mp4")
            _, main_dur = build_base(spec, base, tmp)
            post_process(spec, base, main_dur, out_path)
        else:
            _, main_dur = build_base(spec, out_path, tmp)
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
    """QC v2. Базовые проверки + слоевые (по спеке): музыка слышна, сабы вшиты,
    risk warning на видео и НЕ на пэкшоте. → (ok, report)."""
    report, ok = [], True
    p = probe(path)

    # 1) формат
    if (p["width"], p["height"]) != (W, H):
        ok = False
        report.append("FAIL формат: %dx%d, ожидается %dx%d (9:16)"
                      % (p["width"], p["height"], W, H))
    else:
        report.append("OK формат: %dx%d (9:16)" % (W, H))

    # 2) letterbox
    out = run(["ffmpeg", "-i", path, "-vf", "cropdetect=24:2:0", "-f", "null", "-"])
    crops = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", out)
    if crops:
        cw, ch, cx, cy = map(int, crops[-1])
        if cw < W - 4 or ch < H - 4:
            ok = False
            report.append("FAIL letterbox: контент %dx%d в кадре %dx%d"
                          % (cw, ch, W, H))
        else:
            report.append("OK без letterbox (контент %dx%d)" % (cw, ch))
    else:
        report.append("WARN cropdetect не дал результата")

    # 3) чёрные кадры
    out = run(["ffmpeg", "-i", path, "-vf",
               "blackdetect=d=0.05:pix_th=0.03", "-f", "null", "-"])
    blacks = re.findall(r"black_start:(\d+\.?\d*) black_end:(\d+\.?\d*)", out)
    if blacks:
        ok = False
        spans = ", ".join("%.2f-%.2fs" % (float(a), float(b)) for a, b in blacks)
        report.append("FAIL чёрные кадры: %s" % spans)
    else:
        report.append("OK без чёрных кадров/стыков")

    # 4) звук
    if not p["has_audio"]:
        ok = False
        report.append("FAIL нет аудиодорожки")
    else:
        mean = audio_mean_db(path)
        if mean <= -50.0:
            ok = False
            report.append("FAIL звук почти тишина (mean %.1f dB)" % mean)
        else:
            report.append("OK звук (mean %.1f dB)" % mean)

    # ---- слоевые проверки (нужна спека) ----
    if spec:
        packshot_dur = 0.0
        if spec.get("packshot"):
            packshot_dur = (float(spec.get("packshot_duration", 1.6))
                            if is_image(spec["packshot"])
                            else probe(spec["packshot"])["duration"])
        main_dur = p["duration"] - packshot_dur

        # 5) музыка слышна: в основной части не должно быть тишины >2с
        #    (войсовер имеет паузы; музыка обязана их заполнять — урок v24/v25)
        if spec.get("music"):
            out = run(["ffmpeg", "-t", "%.2f" % max(main_dur, 1), "-i", path,
                       "-af", "silencedetect=n=-45dB:d=2.0", "-f", "null", "-"])
            sil = re.findall(r"silence_start:\s*(-?\d+\.?\d*)", out)
            if sil:
                ok = False
                report.append("FAIL музыка не слышна: тишина >2с в основной части "
                              "(%d уч.) — слой музыки потерян или слишком тихий" % len(sil))
            else:
                report.append("OK музыка: пауз-тишины в основной части нет")

        # 6) субтитры вшиты: красный бокс в кадре на времени активного саба
        if spec.get("subtitles") and os.path.exists(spec["subtitles"]):
            info = parse_ass(spec["subtitles"])
            if info["events"]:
                mid_ev = info["events"][len(info["events"]) // 2]
                t = (mid_ev[0] + mid_ev[1]) / 2
                with tempfile.TemporaryDirectory() as td:
                    px = _pixels(_grab_frame(path, t, os.path.join(td, "f.png")))
                    band = px[H // 2:, :, :]  # нижняя половина кадра
                    red = ((band[:, :, 0] > 150) & (band[:, :, 1] < 90)
                           & (band[:, :, 2] < 90)).sum()
                if red < 500:
                    ok = False
                    report.append("FAIL субтитры не найдены в кадре t=%.1fs "
                                  "(красный бокс: %d px) — слой сабов потерян" % (t, red))
                else:
                    report.append("OK субтитры вшиты (t=%.1fs, red box %d px)" % (t, red))

        # 7) risk warning: белый текст в своей полосе на видео, и НЕ на пэкшоте
        rw = spec.get("risk_warning")
        if rw:
            import numpy as np
            y0 = max(0, int(rw.get("y", RISK_DEFAULTS["y"])) - 10)
            y1 = min(H, y0 + int(rw.get("fontsize", 42)) + 20)
            with tempfile.TemporaryDirectory() as td:
                # статичный drawtext бел во ВСЕХ кадрах → берём min по 3 кадрам:
                # движущийся белый контент в min гаснет, текст остаётся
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
                    report.append("FAIL risk warning не найден (стабильно-белых px "
                                  "в полосе y=%d..%d: %d)" % (y0, y1, white))
                else:
                    report.append("OK risk warning на месте (%d px)" % white)
                if packshot_dur > 0.3:
                    tp = p["duration"] - packshot_dur / 2
                    px2 = _pixels(_grab_frame(path, tp, os.path.join(td, "ps.png")))
                    band2 = px2[y0:y1, :, :]
                    white2 = ((band2[:, :, 0] > 220) & (band2[:, :, 1] > 220)
                              & (band2[:, :, 2] > 220)).sum()
                    if white2 > 150 and white2 > white * 0.5:
                        report.append("WARN возможно risk warning заезжает на пэкшот "
                                      "(t=%.1fs, %d белых px) — проверь глазами "
                                      "(canon 4.7)" % (tp, white2))
                    else:
                        report.append("OK risk warning не на пэкшоте")

    report.append("Длительность: %.2fs" % p["duration"])
    return ok, report


# ----------------------------- perception-pass -----------------------------

def perceive(path, spec, out_sheet):
    """Контактный лист склеек: для каждой границы биролла/зума — кадр ДО и ПОСЛЕ
    (±0.2с) в одной сетке + метрика видимости склейки (mean abs diff).
    Агент обязан ПОСМОТРЕТЬ лист глазами (Read) перед отправкой ревьюеру."""
    from PIL import Image, ImageDraw
    import numpy as np
    bounds = []
    for o in spec.get("overlays", []):
        bounds.append((float(o["start"]), "broll_in"))
        bounds.append((float(o["end"]), "broll_out"))
    ov_ranges = [(float(o["start"]), float(o["end"])) for o in spec.get("overlays", [])]
    for z in spec.get("zoom_cuts", []):
        for t, nm in ((float(z["start"]), "zoom_in"), (float(z["end"]), "zoom_out")):
            # зумы, целиком скрытые под бироллом, зрителю не видны — пропускаем
            hidden = any(a - 0.05 < t < b + 0.05 for a, b in ov_ranges)
            near_edge = any(abs(t - x) < 0.1 for x, _ in bounds)
            if not hidden or near_edge:
                if not near_edge:
                    bounds.append((t, nm))
    bounds = sorted(set(bounds))
    tw, th_ = 216, 384  # тайл 9:16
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
                nm, t, diff, "OK склейка видна" if visible
                else "WARN смены плана НЕ видно — склейка может резать глаз"))
            d.text((10, y + 6), "%.2fs" % t, fill=(255, 255, 255))
            d.text((10, y + 26), nm, fill=(250, 56, 16) if "broll" in nm else (160, 163, 176))
            d.text((10, y + 46), "diff %.1f" % diff,
                   fill=(69, 180, 59) if visible else (255, 189, 22))
    sheet.save(out_sheet)
    return report, out_sheet


# ----------------------------- CLI -----------------------------

def main():
    ap = argparse.ArgumentParser(
        description="FX Pro spot assembly v2 — полная спека одним проходом + QC v2")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="pre-checks → сборка ВСЕЙ спеки → QC v2")
    b.add_argument("--spec", required=True)
    b.add_argument("--out", required=True)
    b.add_argument("--allow-qc-fail", action="store_true")
    b.add_argument("--workdir", help="резюмируемая сборка: повторный вызов доделывает "
                                     "шаги. ВАЖНО: на новый спот/спеку — новый workdir")

    q = sub.add_parser("qc", help="QC готового mp4; --spec включает слоевые проверки")
    q.add_argument("--in", dest="inp", required=True)
    q.add_argument("--spec")

    pv = sub.add_parser("perceive", help="контактный лист склеек — смотреть глазами перед отправкой")
    pv.add_argument("--in", dest="inp", required=True)
    pv.add_argument("--spec", required=True)
    pv.add_argument("--out", required=True)

    args = ap.parse_args()

    if args.cmd == "perceive":
        with open(args.spec) as f:
            spec = normalize_spec(json.load(f), os.path.dirname(os.path.abspath(args.spec)))
        report, sheet = perceive(args.inp, spec, args.out)
        print("\n".join(report))
        print("\nЛист: %s — обязательно открой глазами (Read) перед отправкой." % sheet)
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
            spec = normalize_spec(json.load(f), os.path.dirname(os.path.abspath(args.spec)))
        ok, rep = pre_checks(spec)
        print("\n".join(rep))
        if not ok:
            print("\n=== PRE-CHECK FAIL — сборка не запущена ===")
            sys.exit(2)
        print("\nСборка (полная спека) → %s" % args.out)
        build(spec, args.out, workdir=args.workdir)
        ok, report = qc(args.out, spec)
        print("\n".join(report))
        print("\n=== QC %s ===" % ("PASS" if ok else "FAIL"))
        if not ok and not args.allow_qc_fail:
            print("QC не прошёл — файл собран, но ОТПРАВЛЯТЬ АНЕ НЕЛЬЗЯ.")
            sys.exit(2)
        sys.exit(0)


if __name__ == "__main__":
    main()
