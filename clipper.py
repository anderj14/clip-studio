#!/usr/bin/env python3
"""
clipper.py - Detecta los mejores momentos de videos de gameplay y los corta en clips.

Como funciona (MVP, sin modelos pesados):
  1. Audio: energia (volumen) y subidas bruscas de volumen -> gritos, explosiones, risas.
  2. Video: diferencia entre fotogramas -> persecuciones, choques, cortes de escena.
  3. Se combinan las tres senales en una puntuacion, se buscan los picos y se cortan
     los mejores momentos con margen antes y despues.
  4. Exporta en vertical 9:16 (TikTok / Reels / Shorts). Por defecto el recorte queda fijo
     sobre la posicion del personaje en pantalla (--anchor, 0.5 = centro). En juegos en
     tercera persona la camara sigue al personaje, asi que esa posicion casi no cambia.
     Calibra con --preview, que dibuja el recuadro 9:16 sobre un fotograma.

Videos largos (horas): el video se analiza en bloques de --chunk-min minutos (en paralelo,
con --jobs) y el resultado de cada bloque se guarda en <out>/.cache. Si se interrumpe, al
volver a correr el mismo comando continua donde se quedo, y cambiar --per-hour, --min-score,
--pre o --post es instantaneo porque no vuelve a decodificar. La puntuacion se normaliza con
el video completo, asi los bloques aburridos se quedan sin clips.

Requisitos: ffmpeg, ffprobe, numpy   (pip3 install numpy)

Ejemplos:
  python3 clipper.py partida.mp4 --top 8
  python3 clipper.py partida.mp4 --top 8 --out clips/
  python3 clipper.py partida.mp4 --preview                     # solo fotogramas con el recuadro 9:16
  python3 clipper.py --from-json clips/moments.json --preview  # repetir la vista previa tras editar anchors
  python3 clipper.py --from-json clips/moments.json            # cortar con los anchors de cada clip
  python3 clipper.py partida.mp4 --subs                        # subtitulos grandes (Whisper local)
  python3 clipper.py partida.mp4 --whisper --framing follow    # reacciones + seguir al personaje (YOLO)
  python3 clipper.py partida.mp4 --vision --subs --framing follow   # todo (Claude puntua los candidatos)
  python3 clipper.py partida.mp4 --anchor 0.42 --zoom 1.3      # personaje algo a la izquierda, mas cerca
  python3 clipper.py partida.mp4 --framing smart --max-shift 0.1  # con desvio limitado hacia la accion
  python3 clipper.py partida.mp4 --framing blur                # video completo con fondo difuminado
  python3 clipper.py partida.mp4 --horizontal                  # sin pasar a 9:16
  python3 clipper.py carpeta_de_videos/ --top 5 --pre 10 --post 8
  python3 clipper.py partida.mp4 --dry-run        # solo muestra los momentos, no corta
  python3 clipper.py gameplay_28h.mp4 --per-hour 6 --dry-run --hwaccel   # video largo: primero solo analizar
  python3 clipper.py gameplay_28h.mp4 --per-hour 6                       # y luego cortar (usa la cache)
"""
import argparse
import concurrent.futures as cf
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

SR = 16000         # frecuencia de muestreo del audio de analisis
HOP = 0.5           # segundos por ventana de analisis
FRAME_W, FRAME_H = 160, 90
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".ts"}

# Pesos de cada senal en la puntuacion final
W_LOUD, W_FLUX, W_MOTION = 1.0, 1.2, 0.8


def probe_duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return float(out)


def audio_db(path: Path, start: float, dur: float, nwin: int) -> np.ndarray:
    """Volumen (dB) por ventana de HOP segundos del tramo [start, start + dur]."""
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{start:.2f}", "-i", str(path),
           "-t", f"{dur:.2f}", "-vn", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    db = np.full(nwin, -90.0, dtype=np.float32)          # silencio si no hay audio
    win = int(SR * HOP)
    n = min(len(raw) // 2 // win, nwin)
    if n > 0:
        x = np.frombuffer(raw[: n * win * 2], dtype=np.int16).astype(np.float32) / 32768.0
        rms = np.sqrt((x.reshape(n, win) ** 2).mean(axis=1) + 1e-12)
        db[:n] = 20 * np.log10(rms)
    return db


def motion_diff(path: Path, start: float, dur: float, nwin: int, hwaccel: bool) -> np.ndarray:
    """Diferencia media entre fotogramas muestreados cada HOP segundos del tramo dado."""
    fps = 1.0 / HOP
    cmd = ["ffmpeg", "-v", "error"]
    if hwaccel:
        cmd += ["-hwaccel", "auto"]
    else:
        cmd += ["-skip_frame", "noref"]
    cmd += ["-ss", f"{start:.2f}", "-i", str(path), "-t", f"{dur:.2f}", "-an",
            "-vf", f"fps={fps},scale={FRAME_W}:{FRAME_H},format=gray",
            "-f", "rawvideo", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    size = FRAME_W * FRAME_H
    motion = np.zeros(nwin, dtype=np.float32)
    prev, i = None, 0
    while i < nwin:
        buf = proc.stdout.read(size)
        if len(buf) < size:
            break
        cur = np.frombuffer(buf, dtype=np.uint8).astype(np.float32)
        if prev is not None:
            motion[i] = float(np.abs(cur - prev).mean())
        prev = cur
        i += 1
    proc.stdout.close()
    proc.kill()
    proc.wait()
    return motion


def uniform_filter1d(a: np.ndarray, size: int) -> np.ndarray:
    """Media movil de ventana 'size' (misma longitud que la entrada)."""
    if size <= 1 or len(a) == 0:
        return a
    padded = np.pad(a, (size // 2, size - 1 - size // 2), mode="edge")
    return np.convolve(padded, np.ones(size, dtype=np.float32) / size, mode="valid")


def find_peaks_greedy(score: np.ndarray, distance: int, min_score: float, top: int):
    """Maximos locales de mayor a menor puntuacion, separados al menos 'distance' ventanas."""
    if len(score) < 3:
        return []
    inner = np.arange(1, len(score) - 1)
    is_peak = (score[inner] > score[inner - 1]) & (score[inner] >= score[inner + 1])
    candidates = inner[is_peak]
    candidates = candidates[np.argsort(score[candidates])[::-1]]
    chosen = []
    for p in candidates:
        if score[p] < min_score or len(chosen) >= top:
            break
        if all(abs(int(p) - q) >= distance for q in chosen):
            chosen.append(int(p))
    return chosen


def robust_z(a: np.ndarray) -> np.ndarray:
    """z-score robusto (mediana/MAD) recortado, para que un pico no aplaste al resto."""
    if len(a) == 0:
        return a
    med = np.median(a)
    mad = np.median(np.abs(a - med)) * 1.4826 + 1e-6
    return np.clip((a - med) / mad, -2.0, 8.0)


def cache_dir_for(path: Path, out_dir: Path, chunk_sec: float) -> Path:
    st = path.stat()
    key = hashlib.md5(
        f"{path.resolve()}|{st.st_size}|{int(st.st_mtime)}|{HOP}|{chunk_sec}|{FRAME_W}x{FRAME_H}".encode()
    ).hexdigest()[:10]
    d = out_dir / ".cache" / f"{path.stem}-{key}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def analyze_chunk(path: Path, cache: Path, idx: int, start: float, dur: float, hwaccel: bool):
    """Volumen y movimiento de un bloque. Se guarda en cache para poder reanudar."""
    nwin = int(dur / HOP)
    f = cache / f"chunk_{idx:05d}.npz"
    if f.exists():
        try:
            d = np.load(f)
            if len(d["db"]) == nwin and len(d["motion"]) == nwin:
                return d["db"], d["motion"]
        except Exception:
            pass
    try:
        db = audio_db(path, start, dur, nwin)
        motion = motion_diff(path, start, dur, nwin, hwaccel)
    except subprocess.CalledProcessError:
        print(f"\n   aviso: no se pudo leer el bloque en {fmt_time(start)}, se ignora", file=sys.stderr)
        return np.full(nwin, -90.0, np.float32), np.zeros(nwin, np.float32)
    tmp = f.with_name(f.stem + ".tmp.npz")
    np.savez(tmp, db=db, motion=motion)
    tmp.replace(f)
    return db, motion


def score_video(path: Path, duration: float, args, out_dir: Path):
    """Analiza el video por bloques (en paralelo y con cache) y lo puntua todo con la misma vara.

    Cada bloque se decodifica por separado para no cargar horas de audio en memoria, pero la
    normalizacion (mediana/MAD) se calcula sobre TODO el video: asi un bloque aburrido no
    tiene "sus propios mejores momentos", simplemente se queda sin picos.
    """
    chunk_sec = max(round(args.chunk_min * 60 / HOP) * HOP, 10.0)
    n_chunks = max(math.ceil(duration / chunk_sec), 1)
    cache = cache_dir_for(path, out_dir, chunk_sec)
    tasks = []
    for i in range(n_chunks):
        start = i * chunk_sec
        dur = min(chunk_sec, duration - start)
        if int(dur / HOP) >= 1:
            tasks.append((i, start, dur))

    results, t0 = {}, time.time()
    with cf.ThreadPoolExecutor(max_workers=max(args.jobs, 1)) as ex:
        futs = {ex.submit(analyze_chunk, path, cache, i, s, d, args.hwaccel): i for i, s, d in tasks}
        for k, fut in enumerate(cf.as_completed(futs), 1):
            results[futs[fut]] = fut.result()
            print(f"\r   analizando bloques: {k}/{len(tasks)}  ({time.time() - t0:.0f}s)",
                  end="", flush=True)
    print()
    if not results:
        return np.zeros(0), chunk_sec, n_chunks

    order = sorted(results)
    db = np.concatenate([results[i][0] for i in order])
    motion = np.concatenate([results[i][1] for i in order])
    flux = np.maximum(np.diff(db, prepend=db[0]), 0.0)    # solo subidas de volumen

    smooth = max(int(2.0 / HOP), 1)
    preset = getattr(args, "preset", "gaming") or "gaming"
    if preset in ("reality", "podcast"):
        # En realities/podcasts manda la voz (gritos, discusiones, risas) y casi nada el movimiento
        wl, wf, wm = 1.5, 1.8, 0.2
    else:
        wl, wf, wm = W_LOUD, W_FLUX, W_MOTION
    score = (wl * robust_z(uniform_filter1d(db, smooth))
             + wf * robust_z(flux)
             + wm * robust_z(uniform_filter1d(motion, smooth)))
    return uniform_filter1d(score, smooth), chunk_sec, n_chunks


def parse_time(spec: str) -> float:
    """Convierte '90', '17:00', '1:05:30', '16m59s' o '1h05m30s' en segundos."""
    s = str(spec).strip().lower()
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?", s)
    if m and any(m.groups()):
        h = float(m.group(1) or 0)
        mi = float(m.group(2) or 0)
        se = float(m.group(3) or 0)
        return h * 3600 + mi * 60 + se
    parts = [float(p) for p in s.split(":")]
    if not 1 <= len(parts) <= 3 or any(p < 0 for p in parts):
        raise ValueError(f"tiempo no valido: {spec!r}")
    sec = 0.0
    for p in parts:
        sec = sec * 60 + p
    return sec


def _progress_file(out_dir: Path) -> Path:
    d = out_dir / ".cache"
    d.mkdir(parents=True, exist_ok=True)
    return d / "progress.json"


def load_video_progress(src: Path, out_dir: Path) -> dict:
    """Lee el ultimo tiempo (last_end), numero (last_n) y tramos ya usados de este video.

    Combina .cache/progress.json (que sobrevive a './clip.sh limpiar'), moments.json
    y subidos.json para nunca perder donde te quedaste.
    """
    last_end = 0.0
    last_n = 0
    ranges: list[list[float]] = []

    pf = _progress_file(out_dir)
    if pf.exists():
        try:
            all_p = json.loads(pf.read_text(encoding="utf-8"))
            entry = all_p.get(src.name) or all_p.get(str(src)) or {}
            last_end = max(last_end, float(entry.get("last_end", 0.0)))
            last_n = max(last_n, int(entry.get("last_n", 0)))
            for r in entry.get("ranges", []):
                if len(r) == 2:
                    ranges.append([float(r[0]), float(r[1])])
        except Exception:
            pass

    mj = out_dir / "moments.json"
    if mj.exists():
        try:
            for m in json.loads(mj.read_text(encoding="utf-8")):
                if Path(m.get("video", "")).name != src.name:
                    continue
                f_str = m.get("file")
                if not f_str or not Path(f_str).exists():
                    continue
                s, e = float(m.get("start", 0.0)), float(m.get("end", 0.0))
                last_end = max(last_end, e)
                last_n = max(last_n, int(m.get("n") or 0))
                if e > s:
                    ranges.append([s, e])
        except Exception:
            pass

    sj = out_dir / "subidos.json"
    if sj.exists():
        try:
            pat = re.compile(rf"^{re.escape(src.stem)}_clip(\d+)_([0-9hms]+)")
            for fname in json.loads(sj.read_text(encoding="utf-8")).keys():
                mm = pat.match(fname)
                if mm:
                    last_n = max(last_n, int(mm.group(1)))
                    try:
                        t_start = parse_time(mm.group(2))
                        last_end = max(last_end, t_start + 15.0)
                    except Exception:
                        pass
        except Exception:
            pass

    return {"last_end": round(last_end, 2), "last_n": last_n, "ranges": ranges}


def save_video_progress(src: Path, out_dir: Path, moments: list[dict]):
    """Guarda el avance del video en .cache/progress.json tras renderizar clips."""
    if not moments:
        return
    pf = _progress_file(out_dir)
    all_p = {}
    if pf.exists():
        try:
            all_p = json.loads(pf.read_text(encoding="utf-8"))
        except Exception:
            all_p = {}

    cur = load_video_progress(src, out_dir)
    ranges = cur["ranges"]
    last_end = cur["last_end"]
    last_n = cur["last_n"]

    for m in moments:
        s, e = float(m.get("start", 0.0)), float(m.get("end", 0.0))
        last_end = max(last_end, e)
        last_n = max(last_n, int(m.get("n") or 0))
        if e > s and not any(abs(r[0] - s) < 1.0 and abs(r[1] - e) < 1.0 for r in ranges):
            ranges.append([round(s, 2), round(e, 2)])

    ranges.sort()
    all_p[src.name] = {
        "video": str(src),
        "last_end": round(last_end, 2),
        "last_n": last_n,
        "ranges": ranges,
    }
    pf.write_text(json.dumps(all_p, indent=2, ensure_ascii=False), encoding="utf-8")


def pick_moments(score, duration, top, pre, post, min_score,
                 after: float = 0.0, until: float | None = None, exclude_ranges=None):
    """Elige los 'top' mejores picos sin que los clips se solapen ni repitan tramos previos."""
    if len(score) == 0:
        return []
    work = np.array(score, dtype=float, copy=True)
    times = np.arange(len(work)) * HOP
    if after > 0:
        # Evita que incluso el inicio del clip (t - pre) invada lo ya procesado
        work[(times - pre) < after] = -np.inf
    if until is not None:
        work[times > until] = -np.inf
    if exclude_ranges:
        for es, ee in exclude_ranges:
            overlap = ((times + post) > es) & ((times - pre) < ee)
            work[overlap] = -np.inf

    distance = max(int((pre + post) / HOP), 1)
    peaks = find_peaks_greedy(work, distance, min_score, top)
    moments = []
    for p in peaks:
        t = p * HOP
        start = max(after, t - pre) if after > 0 else max(0.0, t - pre)
        end = min(duration, t + post)
        if end - start < 3:
            continue
        moments.append({"peak": round(t, 2), "start": round(start, 2),
                        "end": round(end, 2), "score": round(float(score[p]), 2)})
    return sorted(moments, key=lambda m: m["start"])


def fmt_time(t: float) -> str:
    h, rem = divmod(int(t), 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m{s:02d}s" if h else f"{m:02d}m{s:02d}s"


TRACK_FPS = 6        # muestras por segundo para seguir la accion
TRACK_PULL = 0.9     # cuanto se deja arrastrar el recorte hacia el movimiento (0 = fijo al centro)
TRACK_DEADZONE = 0.04
TRACK_MAXSTEP = 0.03  # maximo desplazamiento por muestra (fraccion del ancho): camara suave


def probe_size(path: Path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    w, h = out.split("x")
    return int(w), int(h)


def crop_geometry(w: int, h: int, zoom: float):
    """Tamano (ancho, alto) del recorte 9:16. zoom > 1 acerca la imagen."""
    ch = h / max(zoom, 1.0)
    cw = ch * 9 / 16
    if cw > w:
        cw = w
        ch = cw * 16 / 9
    return int(cw) // 2 * 2, int(ch) // 2 * 2


def smooth_track(targets, anchor: float, lo: float, hi: float, start=None) -> np.ndarray:
    """Convierte la posicion deseada en cada muestra en una camara suave, sin tirones."""
    # quita saltos de un solo muestreo (cortes de camara, destellos)
    t = np.array(targets, dtype=float)
    padded = np.pad(t, 1, mode="edge")
    t = np.median(np.stack([padded[:-2], padded[1:-1], padded[2:]]), axis=0)

    # camara suave: zona muerta + velocidad maxima
    cur = anchor if start is None else float(start)
    track = []
    for tgt in t:
        d = tgt - cur
        if abs(d) < TRACK_DEADZONE:
            d = 0.0
        cur += float(np.clip(d * 0.4, -TRACK_MAXSTEP, TRACK_MAXSTEP))
        track.append(cur)
    return np.clip(np.array(track), lo, hi)


def focus_track(src: Path, start: float, dur: float, lo: float, hi: float,
                anchor: float = 0.5, max_shift: float = 0.08) -> np.ndarray:
    """Centro horizontal (0-1) del recorte para cada muestra del clip.

    Parte de 'anchor' (donde esta el personaje) y solo se puede desviar hasta 'max_shift'
    hacia el movimiento localizado. El movimiento que afecta a toda la pantalla (giro de
    camara) se descuenta, asi que en ese caso el recorte se queda en el ancla.
    """
    w, h = 192, 108
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{start:.2f}", "-i", str(src),
           "-t", f"{dur:.2f}", "-an",
           "-vf", f"fps={TRACK_FPS},scale={w}:{h},format=gray", "-f", "rawvideo", "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    n = len(raw) // (w * h)
    if n < 2:
        return np.full(max(n, 1), anchor)
    frames = np.frombuffer(raw[: n * w * h], dtype=np.uint8).reshape(n, h, w).astype(np.float32)
    xs = (np.arange(w) + 0.5) / w

    targets = [anchor]
    for i in range(1, n):
        col = np.abs(frames[i] - frames[i - 1]).mean(axis=0)   # movimiento por columna
        col = uniform_filter1d(col, 9)
        col = np.maximum(col - np.median(col), 0.0)             # quita el movimiento global
        total = float(col.sum())
        if total < 1e-3:
            targets.append(anchor)
            continue
        centroid = float((col * xs).sum() / total)
        strength = min(1.0, total / (w * 1.5))
        shift = float(np.clip(TRACK_PULL * strength * (centroid - anchor), -max_shift, max_shift))
        targets.append(float(np.clip(anchor + shift, lo, hi)))

    return smooth_track(targets, anchor, lo, hi)


def x_expression(track: np.ndarray, w: int, cw: int) -> str:
    """Expresion de ffmpeg con la posicion x del recorte, interpolada entre muestras."""
    xs = np.clip(track * w - cw / 2, 0, w - cw)
    dt = 1.0 / TRACK_FPS
    last_x = float(xs[0])
    terms = [f"{last_x:.1f}"]
    for i in range(1, len(xs)):
        d = float(xs[i]) - last_x
        if abs(d) < 0.5:
            continue
        terms.append(f"{d:+.1f}*min(max((t-{(i - 1) * dt:.3f})/{dt:.3f},0),1)")
        last_x = float(xs[i])
    return "".join(terms)


def detect_bars(src: Path, times, size) -> int:
    """Alto (en px del video) de las barras negras de arriba y abajo de las escenas
    cinematicas; 0 si no hay. Tienen que verse en todos los fotogramas muestreados."""
    w, h = size
    sw, sh = 320, 180
    found = []
    for t in times:
        cmd = ["ffmpeg", "-v", "error", "-ss", f"{max(t, 0):.2f}", "-i", str(src), "-frames:v", "1",
               "-vf", f"scale={sw}:{sh},format=gray", "-f", "rawvideo", "-"]
        raw = subprocess.run(cmd, capture_output=True).stdout
        if len(raw) < sw * sh:
            continue
        img = np.frombuffer(raw[: sw * sh], dtype=np.uint8).reshape(sh, sw).astype(np.float32)
        dark = (img.mean(axis=1) < 16) & (img.std(axis=1) < 5)     # fila negra y uniforme
        top = bot = 0
        while top < sh // 4 and dark[top]:
            top += 1
        while bot < sh // 4 and dark[sh - 1 - bot]:
            bot += 1
        found.append(min(top, bot))
    if not found:
        return 0
    bar = min(found)
    if bar < 4:                       # menos de ~2% del alto: no es letterbox
        return 0
    return int(round((bar + 1) * h / sh / 2)) * 2     # +1: la fila del borde sale mezclada


def anchored_crop(w: int, h: int, args, m=None):
    """Recorte 9:16 colocado donde esta el personaje.

    Usa el 'anchor', 'zoom' y 'bars' del propio momento si los tiene (se pueden editar a mano
    en moments.json); si no, los valores de --anchor / --zoom. Las barras negras quedan fuera.
    """
    m = m or {}
    bars = int(m.get("bars", 0))
    avail = h - 2 * bars
    cw, ch = crop_geometry(w, avail, float(m.get("zoom", args.zoom)))
    lo = (cw / 2) / w
    anchor = float(np.clip(float(m.get("anchor", args.anchor)), lo, 1 - lo))
    x = int(round(np.clip(anchor * w - cw / 2, 0, w - cw)))
    y = int(round(np.clip(bars + args.anchor_y * avail - ch / 2, bars, bars + avail - ch)))
    return cw, ch, anchor, lo, x, y


def prepare_subtitles(src: Path, m: dict, args, frame_size: tuple[int, int]):
    """Prepara overlay de subtitulos quemados (Pillow + ffconcat); None si no se pidieron."""
    if not args.subs:
        return None
    from ai_features import prepare_subtitle_overlay
    return prepare_subtitle_overlay(src, m, args, frame_size)


def prepare_title(m: dict, args, frame_size: tuple[int, int]):
    """Prepara overlay del titulo/gancho superior (Pillow PNG); None si no se pidio."""
    if not getattr(args, "title", False):
        return None
    from ai_features import prepare_title_overlay
    return prepare_title_overlay(m, args, frame_size)


def follow_track(src: Path, m: dict, dur: float, size, cw: int, lo: float, anchor: float, args):
    """Camara que sigue al personaje detectado por YOLO (si no lo ve, se queda en el ancla)."""
    from ai_features import person_targets
    targets = person_targets(src, m["start"], dur, size, TRACK_FPS, cw / size[0], anchor, args)
    if len(targets) == 0:
        return np.array([anchor], dtype=float)
    return smooth_track(targets, anchor, lo, 1 - lo, start=float(targets[0]))


def follow_anchor_at(src: Path, m: dict, size, args, cw: int, anchor: float) -> float:
    """Posicion del personaje alrededor del pico, para dibujar el recuadro en --preview."""
    from ai_features import person_targets
    targets = person_targets(src, max(m["peak"] - 1.0, 0.0), 2.0, size, TRACK_FPS,
                             cw / size[0], anchor, args)
    if len(targets) == 0:
        return anchor
    return float(np.median(targets))


def preview_frame(src: Path, m: dict, out_path: Path, size, args):
    """Guarda un fotograma del momento con el recuadro 9:16 dibujado, para calibrar."""
    w, h = size
    mm = m
    if m.get("framing", args.framing) == "follow" and not args.horizontal:
        cw0, _, anchor0, _, _, _ = anchored_crop(w, h, args, m)
        mm = dict(m, anchor=follow_anchor_at(src, m, size, args, cw0, anchor0))
    cw, ch, _, _, x, y = anchored_crop(w, h, args, mm)
    vf = f"drawbox=x={x}:y={y}:w={cw}:h={ch}:color=red@0.9:t=6,scale=960:-2"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{m['peak']:.2f}", "-i", str(src),
                    "-frames:v", "1", "-vf", vf, str(out_path)], check=True)


def export_clip(src: Path, m: dict, out_path: Path, args, size):
    dur = m["end"] - m["start"]
    cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{m['start']:.2f}",
           "-i", str(src), "-t", f"{dur:.2f}"]
    w, h = size
    framing = m.get("framing", args.framing)      # se puede cambiar por clip en moments.json
    out_size = (w, h) if args.horizontal else (1080, 1920)
    sub_ov = prepare_subtitles(src, m, args, out_size)
    title_ov = prepare_title(m, args, out_size)

    overlays = []
    next_in = 1
    if sub_ov:
        cmd += ["-f", "concat", "-safe", "0", "-i", str(sub_ov["concat"])]
        overlays.append((next_in, f"overlay=0:{sub_ov['y']}:eof_action=pass"))
        next_in += 1
    if title_ov:
        cmd += ["-i", str(title_ov["png"])]
        if title_ov["sec"] > 0:
            en = f":enable='between(t,0,{title_ov['sec']:.2f})'"
        else:
            en = ""
        overlays.append((next_in, f"overlay=(W-w)/2:{title_ov['y']}{en}"))
        next_in += 1

    def chain_overlays(base_fc: str) -> str:
        cur = "base"
        parts = [base_fc]
        for idx_step, (in_i, ov_expr) in enumerate(overlays):
            is_last = idx_step == len(overlays) - 1
            nxt = "v" if is_last else f"ov{idx_step}"
            tail = ",format=yuv420p" if is_last else ""
            parts.append(f"[{cur}][{in_i}:v]{ov_expr}{tail}[{nxt}]")
            cur = nxt
        return ";".join(parts)

    if args.horizontal:
        if overlays:
            fc = chain_overlays("[0:v]setpts=PTS-STARTPTS[base]")
            cmd += ["-filter_complex", fc, "-map", "[v]", "-map", "0:a?"]
        else:
            cmd += ["-vf", "format=yuv420p"]
    elif framing == "blur":
        # video completo centrado sobre un fondo difuminado
        base_fc = ("[0:v]setpts=PTS-STARTPTS,split[a][b];"
                   "[a]scale=1080:1920:force_original_aspect_ratio=increase,"
                   "crop=1080:1920,boxblur=25:5[bg];"
                   "[b]scale=1080:-2[fg];")
        if overlays:
            fc = chain_overlays(base_fc + "[bg][fg]overlay=(W-w)/2:(H-h)/2[base]")
        else:
            fc = base_fc + "[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p[v]"
        cmd += ["-filter_complex", fc, "-map", "[v]", "-map", "0:a?"]
    else:
        cw, ch, anchor, lo, fx, y = anchored_crop(w, h, args, m)
        if framing == "smart":
            track = focus_track(src, m["start"], dur, lo, 1 - lo, anchor, args.max_shift)
            x = x_expression(track, w, cw)
        elif framing == "follow":
            track = follow_track(src, m, dur, size, cw, lo, anchor, args)
            x = x_expression(track, w, cw)
        else:
            x = str(fx)
        core = f"setpts=PTS-STARTPTS,crop=w={cw}:h={ch}:x='{x}':y={y},scale=1080:1920:flags=lanczos,setsar=1"
        if overlays:
            fc = chain_overlays(f"[0:v]{core}[base]")
            cmd += ["-filter_complex", fc, "-map", "[v]", "-map", "0:a?"]
        else:
            cmd += ["-vf", f"{core},format=yuv420p"]
    cmd += ["-t", f"{dur:.2f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
            "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out_path)]
    try:
        subprocess.run(cmd, check=True)
    finally:
        if sub_ov and sub_ov.get("tmpdir"):
            shutil.rmtree(sub_ov["tmpdir"], ignore_errors=True)
        if title_ov and title_ov.get("tmpdir"):
            shutil.rmtree(title_ov["tmpdir"], ignore_errors=True)


def prepare_moments(src: Path, moments: list, args, size):
    """Rellena barras negras, tipo de escena y ancla de cada momento, sin pisar lo que ya
    traiga (asi se respetan los valores que edites a mano en moments.json)."""
    for m in moments:
        if "bars" not in m:
            m["bars"] = detect_bars(src, [m["peak"] - 4, m["peak"], m["peak"] + 4], size)
        if "scene" not in m:
            m["scene"] = "escena" if m["bars"] else "gameplay"
        if "anchor" not in m:
            m["anchor"] = args.anchor_cutscene if m["bars"] else args.anchor


def render(src: Path, moments: list, args, out_dir: Path, size, start_n: int = 1):
    """Lista los momentos y, segun el modo, guarda vistas previas o corta los clips."""
    suffix = "" if args.horizontal else "_9x16"
    for i, m in enumerate(moments):
        n = int(m.get("n") or (start_n + i))
        name = m.get("clip") or f"{src.stem}_clip{n:02d}_{fmt_time(m['start'])}{suffix}.mp4"
        m["n"], m["clip"] = n, name
        m["file"] = None if (args.dry_run or args.preview) else str(out_dir / name)
        extra = ""
        if "final" in m:
            extra += f", IA {m['final']:.2f}"
        if m.get("whisper") and "score" in m["whisper"]:
            extra += f", Whisper {m['whisper']['score']:.1f}"
        if m.get("vision"):
            extra += f", Vision {m['vision']['score']}"
        print(f"   #{n:02d}  {fmt_time(m['start'])} -> {fmt_time(m['end'])}  "
              f"(pico {fmt_time(m['peak'])}, puntuacion {m['score']}, "
              f"{m['scene']}, ancla {float(m['anchor']):.2f}{extra})")
        if m.get("vision") and m["vision"].get("titulo"):
            print(f"        \"{m['vision']['titulo']}\"")
        elif m.get("whisper") and m["whisper"].get("text"):
            snippet = m["whisper"]["text"][:90]
            print(f"        \"{snippet}\"")
        if args.preview:
            preview_frame(src, m, out_dir / f"{src.stem}_preview{n:02d}.png", size, args)
        elif not args.dry_run:
            target = out_dir / name
            if args.resume and target.exists() and target.stat().st_size > 0:
                print("        (ya existe, se omite)")
                continue
            part = out_dir / (name[:-4] + ".part.mp4")   # se renombra al terminar: nunca queda un clip a medias
            try:
                export_clip(src, m, part, args, size)
                part.replace(target)
            except subprocess.CalledProcessError:
                print("        ERROR al cortar este clip; se continua con el siguiente", file=sys.stderr)
                part.unlink(missing_ok=True)
                m["file"] = None


def render_from_json(args):
    """Corta (o previsualiza) desde un moments.json ya existente, sin volver a analizar.
    Respeta lo que hayas editado: anchor, zoom, framing, o quitar los clips que no quieras."""
    path = Path(args.from_json)
    data = json.loads(path.read_text(encoding="utf-8"))
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    by_video = {}
    for m in data:
        by_video.setdefault(m["video"], []).append(m)
    report = []
    for video, ms in by_video.items():
        src = Path(video)
        if not src.exists():
            print(f"No existe el video: {src}", file=sys.stderr)
            continue
        print(f"\n== {src.name}  (desde {path.name})")
        size = probe_size(src)
        ms.sort(key=lambda m: m["start"])
        prepare_moments(src, ms, args, size)
        prog = load_video_progress(src, out_dir)
        start_n = prog["last_n"] + 1 if any(not m.get("n") for m in ms) else 1
        render(src, ms, args, out_dir, size, start_n=start_n)
        if not args.dry_run and not args.preview:
            save_video_progress(src, out_dir, ms)
        report += ms
    if not args.dry_run:
        (out_dir / "moments.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))
    if report:
        from ai_features import export_titles
        md_p, csv_p = export_titles(report, out_dir, game=args.game, copy_lang=args.copy_lang)
        print(f"Titulos listos para publicar: {md_p} y {csv_p}")
    print(f"\nListo: {len(report)} momentos. Detalle en {out_dir / 'moments.json'}")


def process(src: Path, args) -> list:
    duration = probe_duration(src)
    size = probe_size(src)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"\n== {src.name}  ({fmt_time(duration)})")
    prog = load_video_progress(src, out_dir)
    after_sec = 0.0
    exclude_ranges = None
    start_n = 1
    if getattr(args, "continue_after", False) or str(getattr(args, "after", "") or "").lower() == "auto":
        after_sec = prog["last_end"]
        exclude_ranges = prog["ranges"]
        start_n = prog["last_n"] + 1
        if after_sec > 0:
            print(f"   continuando despues de {fmt_time(after_sec)} (proximo clip #{start_n:02d}, "
                  f"{len(prog['ranges'])} tramos previos excluidos)")
    elif getattr(args, "after", None):
        after_sec = parse_time(args.after)
        exclude_ranges = prog["ranges"] or None
        if prog["last_n"] > 0:
            start_n = prog["last_n"] + 1
        print(f"   buscando solo despues de {fmt_time(after_sec)} (proximo clip #{start_n:02d})")

    until_sec = parse_time(args.until) if getattr(args, "until", None) else None
    window_min = float(getattr(args, "window", 0.0) or 0.0)
    if until_sec is None and window_min > 0:
        until_sec = min(duration, after_sec + window_min * 60.0)
    if until_sec is not None:
        print(f"   tramo de busqueda: {fmt_time(after_sec)} -> {fmt_time(until_sec)}")

    if after_sec >= duration - 3:
        print(f"   Ya llegaste al final del video ({fmt_time(duration)}). Usa --after 0 si quieres reiniciar.")
        return []

    score, chunk_sec, n_chunks = score_video(src, duration, args, out_dir)
    top = max(1, round(duration / 3600 * args.per_hour)) if args.per_hour else args.top
    # Con IA se evalua un grupo mayor de candidatos (--pool veces los que se quieren)
    # y la IA elige los mejores; sin IA se usan directamente los picos de audio/movimiento.
    use_ai = bool(args.whisper or args.vision) and not args.dry_run
    pool = top * max(args.pool, 1) if use_ai else top
    if (args.whisper or args.vision) and args.dry_run:
        import ai_features
        print(f"   (--dry-run: no se ejecuta la IA. Con --pool {args.pool} se evaluarian: "
              f"{ai_features.estimate(args, top * max(args.pool, 1))})")
    moments = pick_moments(score, duration, pool, args.pre, args.post, args.min_score,
                           after=after_sec, until=until_sec, exclude_ranges=exclude_ranges)
    if not moments:
        print("   No se encontraron momentos destacados en este tramo (prueba con --min-score mas bajo).")
        return []
    active = len({int(m["peak"] // chunk_sec) for m in moments})
    print(f"   {len(moments)} momentos en {active} de {n_chunks} bloques "
          f"(los otros {n_chunks - active} se descartan por poco interesantes).")
    prepare_moments(src, moments, args, size)
    setattr(args, "_next_n", start_n)
    if use_ai:
        import ai_features
        moments = ai_features.rerank(src, moments, args, top, out_dir=out_dir)
        if getattr(args, "_agent_vision_exported", False):
            return [{"video": str(src), **m} for m in moments]
    render(src, moments, args, out_dir, size, start_n=start_n)
    if not args.dry_run and not args.preview:
        save_video_progress(src, out_dir, moments)
    return [{"video": str(src), **m} for m in moments]


def collect_inputs(paths):
    files = []
    for p in map(Path, paths):
        if p.is_dir():
            files += sorted(f for f in p.iterdir() if f.suffix.lower() in VIDEO_EXTS)
        elif p.is_file():
            files.append(p)
        else:
            print(f"No existe: {p}", file=sys.stderr)
    return files


def main():
    ap = argparse.ArgumentParser(description="Genera clips de los mejores momentos de un video.")
    ap.add_argument("inputs", nargs="*", help="Videos o carpetas con videos")
    ap.add_argument("--out", default="clips", help="Carpeta de salida (default: clips)")
    ap.add_argument("--top", type=int, default=8, help="Clips por video (default: 8)")
    ap.add_argument("--per-hour", type=float, default=None,
                    help="Clips por hora de video, para videos largos (reemplaza a --top). Ej: 6")
    ap.add_argument("--chunk-min", type=float, default=20.0,
                    help="Minutos por bloque de analisis (default: 20)")
    ap.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 2),
                    help="Bloques analizados en paralelo (default: 4 o los nucleos disponibles)")
    ap.add_argument("--hwaccel", action="store_true",
                    help="Decodificacion por hardware al analizar (puede acelerar mucho en Mac)")
    ap.add_argument("--pre", type=float, default=8.0, help="Segundos antes del pico (default: 8)")
    ap.add_argument("--post", type=float, default=7.0, help="Segundos despues del pico (default: 7)")
    ap.add_argument("--preset", choices=["gaming", "reality", "podcast"], default="gaming",
                    help="Tipo de contenido: gaming (default) o reality/podcast (prioriza voces, discusiones y risas)")
    ap.add_argument("--copy-lang", choices=["en", "es"], default="en",
                    help="Idioma para titulos/descripciones automaticas (default: en)")
    ap.add_argument("--min-score", type=float, default=1.5,
                    help="Puntuacion minima para aceptar un momento (default: 1.5)")
    ap.add_argument("--continue", dest="continue_after", action="store_true",
                    help="Continua buscando clips despues del ultimo clip ya generado/subido de este video (sin repetir)")
    ap.add_argument("--after", default=None, metavar="TIEMPO",
                    help="Solo busca clips despues de este tiempo (ej: 17:00, 1:05:00 o 'auto')")
    ap.add_argument("--until", default=None, metavar="TIEMPO",
                    help="Solo busca clips antes de este tiempo (ej: 40:00)")
    ap.add_argument("--window", type=float, default=0.0, metavar="MIN",
                    help="Limita la busqueda a los proximos N minutos despues de --after (ej: 15; 0 = todo el resto)")
    ap.add_argument("--framing", choices=["anchor", "smart", "follow", "blur", "center"], default="anchor",
                    help="Como pasar a 9:16: anchor = recorte fijo sobre el personaje (default, "
                         "ajusta con --anchor), smart = anchor + desvio limitado hacia el movimiento, "
                         "follow = sigue al personaje con YOLO (requiere ultralytics), "
                         "blur = video completo con fondo difuminado (center = igual que anchor)")
    ap.add_argument("--anchor", type=float, default=0.37,
                    help="Posicion horizontal del personaje en GAMEPLAY: 0 = izquierda, 0.5 = centro, "
                         "1 = derecha (default: 0.37; en tercera persona el personaje queda a la izquierda)")
    ap.add_argument("--anchor-cutscene", type=float, default=0.5,
                    help="Igual, para ESCENAS con barras negras arriba y abajo (default: 0.5)")
    ap.add_argument("--from-json", metavar="ARCHIVO",
                    help="No analiza: corta desde un moments.json (el que se genera en --out), "
                         "respetando el anchor/zoom/framing que hayas editado por clip")
    ap.add_argument("--anchor-y", type=float, default=0.5,
                    help="Posicion vertical del recorte, util con --zoom: 0 = arriba, 1 = abajo (default: 0.5)")
    ap.add_argument("--max-shift", type=float, default=0.08,
                    help="En smart: cuanto puede desviarse del ancla, como fraccion del ancho (default: 0.08)")
    ap.add_argument("--preview", action="store_true",
                    help="No corta: guarda un fotograma por momento con el recuadro 9:16 para calibrar --anchor")
    ap.add_argument("--zoom", type=float, default=1.0,
                    help="Acercar la imagen en smart/center (1.0 = alto completo, 1.3 = mas cerca)")
    ap.add_argument("--horizontal", action="store_true", help="Mantener formato horizontal (sin 9:16)")
    ap.add_argument("--vertical", action="store_true", help=argparse.SUPPRESS)  # compatibilidad: 9:16 ya es el default
    ap.add_argument("--dry-run", action="store_true", help="Solo detectar, sin cortar")
    ap.add_argument("--resume", action="store_true",
                    help="Si se corto a la mitad, no vuelve a cortar los clips que ya existen")

    ai = ap.add_argument_group("IA (opcional; ver ai_features.py)")
    ai.add_argument("--whisper", action="store_true",
                    help="Transcribe cada candidato con Whisper local y puntua reacciones y habla")
    ai.add_argument("--subs", action="store_true",
                    help="Quema subtitulos grandes estilo Reels/Shorts en el clip (implica --whisper)")
    ai.add_argument("--subs-words", type=int, default=3, help="Palabras por subtitulo (default: 3)")
    ai.add_argument("--subs-y", type=float, default=0.74,
                    help="Posicion vertical de los subtitulos (0 = arriba, 1 = abajo; default: 0.74)")
    ai.add_argument("--title", action="store_true",
                    help="Quema el titulo/gancho en la parte superior del clip")
    ai.add_argument("--title-sec", type=float, default=3.5,
                    help="Segundos que se muestra el gancho superior (default: 3.5; 0 = todo el clip)")
    ai.add_argument("--title-y", type=float, default=0.14,
                    help="Posicion vertical del gancho superior (0 = arriba, 1 = abajo; default: 0.14)")
    ai.add_argument("--title-style", choices=["box", "clean"], default="box",
                    help="Estilo visual del gancho: box = tarjeta oscura con borde amarillo (default), clean = texto con contorno")
    ai.add_argument("--whisper-model", default="small",
                    help="Modelo de Whisper: tiny, base, small, medium... (default: small)")
    ai.add_argument("--lang", default=None,
                    help="Idioma del audio (es, en...). Por defecto se detecta solo")
    ai.add_argument("--vision", action="store_true",
                    help="Evalua fotogramas de cada candidato con un modelo multimodal")
    ai.add_argument("--vision-provider", choices=["auto", "agent", "anthropic", "gemini", "ollama"], default="auto",
                    help="Proveedor de --vision: agent = genera hojas de contacto para Antigravity (gratis, 0 RAM), "
                         "auto = usa API si hay key o agent si no (default: auto)")
    ai.add_argument("--vision-model", default="claude-haiku-4-5",
                    help="Modelo para --vision cuando usas API/Ollama (default: claude-haiku-4-5)")
    ai.add_argument("--vision-frames", type=int, default=6, help="Fotogramas por candidato (default: 6)")
    ai.add_argument("--vision-jobs", type=int, default=4, help="Llamadas en paralelo (default: 4)")
    ai.add_argument("--vision-min", type=float, default=3.0,
                    help="Descarta candidatos que Claude puntue por debajo de esto, de 0 a 10 (default: 3; 0 = no descartar)")
    ai.add_argument("--game", default="GTA 6", help="Juego, para darle contexto a Claude (default: GTA 6)")
    ai.add_argument("--pool", type=int, default=3,
                    help="Con IA se evaluan --pool veces mas candidatos de los que se quieren (default: 3)")
    ai.add_argument("--w-audio", type=float, default=0.3, help="Peso del audio/movimiento (default: 0.3)")
    ai.add_argument("--w-text", type=float, default=0.2, help="Peso de Whisper (default: 0.2)")
    ai.add_argument("--w-vision", type=float, default=0.5, help="Peso de Claude (default: 0.5)")
    ai.add_argument("--yolo-model", default="yolov8n.pt",
                    help="Modelo de YOLO para --framing follow (default: yolov8n.pt)")
    ai.add_argument("--yolo-conf", type=float, default=0.25,
                    help="Confianza minima de deteccion (default: 0.25)")
    args = ap.parse_args()
    if args.subs:
        args.whisper = True

    if args.from_json:
        render_from_json(args)
        return
    if not args.inputs:
        ap.error("pasa un video o carpeta (o usa --from-json moments.json)")
    files = collect_inputs(args.inputs)
    if not files:
        sys.exit("No hay videos para procesar.")

    report = []
    report_path = Path(args.out) / "moments.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    for f in files:
        report += process(f, args)
        if not getattr(args, "_agent_vision_exported", False) and not args.dry_run:
            report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False))  # tras cada video
    if getattr(args, "_agent_vision_exported", False):
        print(f"\nCandidatos listos ({len(report)}). Abre {Path(args.out) / 'candidates' / 'candidates.json'} con Antigravity para elegir los mejores.")
    elif args.dry_run:
        print(f"\nDry-run listo: {len(report)} momentos detectados (no se modifico {report_path}).")
    else:
        if report:
            from ai_features import export_titles
            md_p, csv_p = export_titles(report, Path(args.out), game=args.game, copy_lang=args.copy_lang)
            print(f"Titulos listos para publicar: {md_p} y {csv_p}")
        print(f"\nListo: {len(report)} momentos. Detalle en {report_path}")


if __name__ == "__main__":
    main()