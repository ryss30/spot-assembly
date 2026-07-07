#!/usr/bin/env python3
"""
fxpro_auto_timing.py — авто-тайминг B-roll и zoom-cuts per the approved editing canon (see EDITING_CANON.md).

Двухслойная модель:
  СЛОЙ 1 — бироллы: по смыслу на якорных фразах, границы строго на паузах,
           к зумам НЕ привязаны (canon §1). Показать ревьюеру
           версию без зумов, ждать ОК.
  СЛОЙ 2 — зумы: только в свободных от бироллов зонах с запасом >=2с (canon §2.8-9),
           в спеке зумов в окнах бироллов НЕТ вообще (canon §1), только на паузах,
           15-20%, прямая склейка, зазор между зумами <2с = брак.
ВАЖНО: паузы верифицировать по аудио (--media, silencedetect) — граница
субтитрового события != перцептивная пауза (урок v33, canon).

Источники пауз (по приоритету):
  a) --ass subs.ass       — гэпы между Dialogue-событиями (Gemini-транскрипт,
                            уже есть в пайплайне: subtitles_vn_v22.ass);
  b) --media file.mp4     — ffmpeg silencedetect по аудио (без транскрипта).

Использование:
  python3 fxpro_auto_timing.py --ass subs.ass --media th.mp4 \
      --brolls broll1.mp4 broll2.mp4 --out timing.json
Выход: JSON-фрагмент спеки {"zoom_cuts": [...], "overlays": [...]} — подставить
в spec ASSEMBLER'а. Коды: 0 ок, 1 ошибка.
"""

import argparse
import json
import re
import subprocess
import sys

# Параметры правил (дефолты из эталона spot_vietnam_v45, canon)
ZOOM_SCALE = 1.15          # 15% (не больше 15-20%, canon)
ZOOM_MIN, ZOOM_MAX = 2.0, 3.5   # длина укрупнения
GAP_AFTER_ZOOM_MIN = 3.0        # мин. обычный план между зумами; gap <2s = defect (canon 2.6)
FIRST_ZOOM_NOT_BEFORE = 1.0     # хук не режем в первые секунды
PAUSE_MIN = 0.25                # что считаем паузой между фразами
BROLL_MIN_DUR = 3.5             # эталон v45: бироллы 3.71с и 3.94с
BROLL_TARGET_DUR = 4.0          # цель; конец снапится к паузе
BROLL_CLEAR = 2.0               # зона отчуждения вокруг биролла для зумов (canon §2.8-9)


def run(cmd):
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         universal_newlines=True)
    if res.returncode != 0:
        raise RuntimeError("CMD FAILED: %s\n%s" % (" ".join(cmd), res.stdout[-2000:]))
    return res.stdout


def pauses_from_ass(path, pause_min=PAUSE_MIN):
    """Паузы = гэпы между Dialogue-событиями .ass; плюс границы событий как
    словесные границы (склейка «не посреди слова» валидна и там).
    → ([(start,end)], word_boundaries, speech_end)."""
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
    """Fallback: silencedetect по аудиодорожке."""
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
    """Точки склейки: середины пауз (сильные) + границы фраз/слов (слабые).
    Both are guaranteed not mid-word (canon 2.2)."""
    return sorted(set([round((a + b) / 2, 2) for a, b in pauses] + list(boundaries)))


def plan_overlays(brolls, points, speech_end):
    """СЛОЙ 1 (canon §1): бироллы по СМЫСЛУ,
    границы строго на паузах, к зумам НЕ привязаны. Распределяем равномерно
    (эталон v45: старты ~15% и ~60% ролика), конец — ближайшая пауза к +4с."""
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
    """СЛОЙ 2 (canon §2): зумы ТОЛЬКО в зонах, свободных
    от бироллов, с запасом >= BROLL_CLEAR; зумов в окнах бироллов нет В СПЕКЕ
    (canon §1); зазор между зумами <2с — брак, не создаём; границы на паузах."""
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
    ap.add_argument("--ass", help=".ass транскрипт (источник пауз, приоритетный)")
    ap.add_argument("--media", help="видео/аудио для silencedetect (fallback или --verify)")
    ap.add_argument("--brolls", nargs="*", default=[], help="файлы B-roll по порядку")
    ap.add_argument("--out", help="куда положить JSON-фрагмент спеки")
    ap.add_argument("--pause-min", type=float, default=PAUSE_MIN)
    args = ap.parse_args()

    if args.ass:
        pauses, boundaries, speech_end = pauses_from_ass(args.ass, args.pause_min)
        src = "ass:%s" % args.ass
    elif args.media:
        pauses, boundaries, speech_end = pauses_from_audio(args.media, args.pause_min)
        src = "audio:%s" % args.media
    else:
        print("Нужен --ass или --media", file=sys.stderr)
        sys.exit(1)

    # ВАЖНО: для границ бироллов брать только РЕАЛЬНЫЕ паузы (аудио/гэпы),
    # не границы субтитровых событий (canon §3). Границы событий — только для зумов.
    pause_points = cut_points(pauses)
    all_points = cut_points(pauses, boundaries)

    # СЛОЙ 1: бироллы (показать ревьюеру без зумов!) → СЛОЙ 2: зумы в свободных зонах
    overlays = plan_overlays(args.brolls, pause_points, speech_end)
    zoom_cuts = plan_zoom_cuts(all_points, speech_end, overlays)

    result = {"zoom_cuts": zoom_cuts, "overlays": overlays,
              "_meta": {"pauses_source": src, "speech_end": round(speech_end, 2),
                        "pauses": [[round(a, 2), round(b, 2)] for a, b in pauses],
                        "workflow": "СЛОЙ 1 (overlays) показать ревьюеру БЕЗ зумов; "
                                    "zoom_cuts добавлять только после ОК",
                        "rules": "editing canon v2: zooms only in broll-free zones, brolls placed by meaning on pauses"}}
    text = json.dumps(result, indent=2, ensure_ascii=False)
    if args.out:
        with open(args.out, "w") as f:
            f.write(text)
    print(text)
    print("\n# zoom_cuts: %d, overlays: %d, speech_end=%.2fs, пауз=%d"
          % (len(zoom_cuts), len(overlays), speech_end, len(pauses)),
          file=sys.stderr)
    sys.exit(0)


if __name__ == "__main__":
    main()
