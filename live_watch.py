#!/usr/bin/env python3
"""
live_watch.py - Monitor continuo de directos de YouTube en bloques (default: 60 min).

Como funciona:
  1. Graba un bloque temporal de --block-min minutos (default 60) directo del stream HLS
     en vivo sin recodificar (-c copy).
  2. Analiza esa hora con clipper.py (preset reality/podcast o gaming) + Whisper local.
  3. Si la hora estuvo aburrida (sin picos por encima de --min-score), la ignora y pasa
     a la siguiente hora.
  4. Si encontro momentos fuertes, corta solo esos clips (YOLO + subtitulos + gancho),
     los acumula en <out>/moments.json y <out>/titulos.md/.csv para que aparezcan en
     Clip Studio listos para revisar o publicar.
  5. Borra inmediatamente el archivo crudo temporal de 1 hora para no llenar el disco,
     y continua con la siguiente hora hasta completar --max-blocks (o hasta cancelar).
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import yt_dlp
from yt_dlp.utils import download_range_func

import ai_features
import clipper


_STOP_REQUESTED = False


def _handle_stop(signum, frame):
    global _STOP_REQUESTED
    _STOP_REQUESTED = True
    print("\nDetencion solicitada: cerrando bloque actual...", flush=True)


def resolve_live_stream(url: str, max_height: int) -> tuple[str, str, str, str]:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "remote_components": ["ejs:github"],
        "format": f"bv*[height<={max_height}]+ba/b[height<={max_height}]/best",
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    title = info.get("title") or "live"
    vid = info.get("id") or "live"
    rfs = info.get("requested_formats") or [info]
    v_url = rfs[0].get("url") or info.get("url") or info.get("manifest_url") or ""
    a_url = rfs[1].get("url", "") if len(rfs) > 1 else ""
    if not v_url:
        raise RuntimeError("No se pudo obtener la URL del directo (verifica que siga al aire).")
    return title, vid, v_url, a_url


def parse_ago_time(spec: str) -> float:
    """Convierte '-2:02:23', '2:02:23', '-45:00' o '120m' en segundos hacia atras desde el vivo."""
    s = (spec or "").strip().lstrip("-").strip()
    if not s:
        return 0.0
    return clipper.parse_time(s)


def _build_m3u8_by_ago(m3u8_url: str, ago_start_sec: float, ago_end_sec: float) -> tuple[str, float]:
    """Construye una playlist HLS exacta para el tramo [ago_start_sec -> ago_end_sec] hacia atras
    desde el borde actual del directo (ej. -2:02:23 hasta -1:00:00), usando los /sq/ de YouTube Live."""
    txt = urllib.request.urlopen(m3u8_url, timeout=20).read().decode("utf-8", errors="ignore")
    lines = txt.splitlines()
    headers = []
    segs: list[tuple[float, str]] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("#EXTINF:"):
            d = float(ln.split(":")[1].split(",")[0])
            uri = lines[i + 1] if i + 1 < len(lines) else ""
            segs.append((d, uri))
            i += 2
        elif ln.startswith("#EXT-X-ENDLIST") or ln.startswith("#EXT-X-DISCONTINUITY"):
            i += 1
        else:
            if not segs:
                headers.append(ln)
            i += 1

    if not segs:
        return "", 0.0

    seg_dur = segs[-1][0] or 5.0
    last_uri = segs[-1][1]
    m = re.search(r"/sq/(\d+)/", last_uri)
    if not m:
        # Fallback si no tiene /sq/: usar ventana del playlist tal cual
        total_d = sum(d for d, _ in segs)
        s0 = max(0.0, total_d - ago_start_sec)
        s1 = max(s0, total_d - ago_end_sec)
        return _slice_m3u8(m3u8_url, s0, s1 - s0)

    first_m = re.search(r"/sq/(\d+)/", segs[0][1])
    first_sq = int(first_m.group(1)) if first_m else 0
    last_sq = int(m.group(1))
    req_start = last_sq - int(round(ago_start_sec / seg_dur))
    req_end = last_sq - int(round(ago_end_sec / seg_dur))
    if req_start < first_sq:
        avail_min = ((last_sq - first_sq + 1) * seg_dur) / 60.0
        print(f"   Aviso: el stream HLS solo conserva los ultimos {avail_min:.0f} min (-1:00:00 -> 0:00). "
              f"Ajustando inicio al borde disponible.", flush=True)
    sq_start = max(first_sq, req_start)
    sq_end = min(last_sq, max(sq_start, req_end))
    if sq_end <= sq_start:
        return "", 0.0

    # Actualizar EXT-X-MEDIA-SEQUENCE al primer segmento pedido
    out = []
    for h in headers:
        if h.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            out.append(f"#EXT-X-MEDIA-SEQUENCE:{sq_start}")
        else:
            out.append(h)

    for sq in range(sq_start, sq_end + 1):
        out.append(f"#EXTINF:{seg_dur:.3f},")
        out.append(re.sub(r"/sq/\d+/", f"/sq/{sq}/", last_uri))
    out.append("#EXT-X-ENDLIST")
    return "\n".join(out) + "\n", (sq_end - sq_start + 1) * seg_dur


def _slice_m3u8(m3u8_url: str, start_sec: float, dur_sec: float) -> tuple[str, float]:
    """Recorta [start_sec, start_sec + dur_sec] de una playlist HLS en vivo y agrega #EXT-X-ENDLIST."""
    txt = urllib.request.urlopen(m3u8_url, timeout=20).read().decode("utf-8", errors="ignore")
    lines = txt.splitlines()
    headers = []
    segs: list[tuple[float, str, str]] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("#EXTINF:"):
            d = float(ln.split(":")[1].split(",")[0])
            uri = lines[i + 1] if i + 1 < len(lines) else ""
            segs.append((d, ln, uri))
            i += 2
        elif ln.startswith("#EXT-X-ENDLIST") or ln.startswith("#EXT-X-DISCONTINUITY"):
            i += 1
        else:
            if not segs:
                headers.append(ln)
            i += 1

    out = list(headers)
    acc = 0.0
    kept = 0.0
    for d, inf, uri in segs:
        if acc + d <= start_sec:
            acc += d
            continue
        if kept >= dur_sec:
            break
        out.append(inf)
        out.append(uri)
        kept += d
        acc += d
    out.append("#EXT-X-ENDLIST")
    return "\n".join(out) + "\n", kept


def _fetch_bytes(url: str, retries: int = 3) -> bytes:
    for attempt in range(retries):
        if _STOP_REQUESTED:
            return b""
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                return r.read()
        except Exception:
            if attempt + 1 >= retries:
                return b""
            time.sleep(0.6 * (attempt + 1))
    return b""


def download_dash_dvr_block(url: str, dest: Path, ago_start_sec: float, ago_end_sec: float, max_height: int) -> bool:
    """Descarga cualquier rango DVR (hasta 12 horas atras, ej. -2:10:23 -> -1:00:00)
    usando segmentos MPEG-DASH (yt-dlp + deno + ejs:github) en paralelo."""
    opts = {
        "quiet": True,
        "no_warnings": True,
        "live_from_start": True,
        "remote_components": ["ejs:github"],
        "format": f"bv*[height<={max_height}][ext=mp4]+ba[ext=m4a]/bv*[height<={max_height}]+ba/best",
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        print(f"   Aviso DASH ({exc}); probando HLS...", flush=True)
        return False

    rfs = info.get("requested_formats") or []
    if len(rfs) < 2 or "dash" not in str(rfs[0].get("protocol", "")):
        return False

    v_base, a_base = rfs[0]["url"], rfs[1]["url"]
    try:
        with urllib.request.urlopen(urllib.request.Request(v_base, method="HEAD"), timeout=15) as r:
            head_sq = int(r.headers["X-Head-Seqnum"])
            head_sec = float(r.headers["X-Head-Time-Sec"])
    except Exception as exc:
        print(f"   Aviso HEAD DASH: {exc}", flush=True)
        return False

    seg_dur = head_sec / max(head_sq, 1)
    if not (1.0 <= seg_dur <= 12.0):
        seg_dur = 5.0

    sq_start = max(0, head_sq - int(round(ago_start_sec / seg_dur)))
    sq_end = min(head_sq, max(sq_start, head_sq - int(round(ago_end_sec / seg_dur))))
    seqs = list(range(sq_start, sq_end + 1))
    if len(seqs) < 2:
        print("   Rango DVR demasiado corto.", flush=True)
        return False

    total_min = len(seqs) * seg_dur / 60.0
    print(f"   DASH DVR 12h: descargando {len(seqs)} segmentos ({total_min:.1f} min, sq {sq_start}..{sq_end})...", flush=True)

    with tempfile.TemporaryDirectory(prefix="live_dash_") as td:
        td_p = Path(td)
        vf, af = td_p / "v.mp4", td_p / "a.m4a"

        def _dl_pair(sq: int):
            vb = _fetch_bytes(f"{v_base}&sq={sq}")
            ab = _fetch_bytes(f"{a_base}&sq={sq}")
            return sq, vb, ab

        v_chunks: dict[int, bytes] = {}
        a_chunks: dict[int, bytes] = {}
        t0 = time.time()
        with cf.ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(_dl_pair, sq) for sq in seqs]
            done = 0
            for fut in cf.as_completed(futs):
                if _STOP_REQUESTED:
                    break
                sq, vb, ab = fut.result()
                if vb and ab:
                    v_chunks[sq] = vb
                    a_chunks[sq] = ab
                done += 1
                if done % 25 == 0 or done == len(seqs):
                    pct = int(done * 100 / len(seqs))
                    print(f"\r   descargando DVR: {pct:3d}% ({done}/{len(seqs)} segs, {time.time() - t0:.0f}s)", end="", flush=True)
        print(flush=True)

        if _STOP_REQUESTED or len(v_chunks) < 2:
            return False

        ordered = sorted(v_chunks.keys())
        with vf.open("wb") as fv, af.open("wb") as fa:
            for sq in ordered:
                fv.write(v_chunks[sq])
                fa.write(a_chunks[sq])

        cmd = [
            "ffmpeg", "-v", "error", "-y",
            "-i", str(vf), "-i", str(af),
            "-c", "copy", "-movflags", "+faststart", str(dest),
        ]
        res = subprocess.run(cmd)
        return res.returncode == 0 and dest.exists() and dest.stat().st_size > 500_000


def download_dvr_block(url: str, dest: Path, start_sec: float, end_sec: float, max_height: int,
                       ago_mode: bool = False) -> bool:
    """Descarga rapido un tramo de un directo (DASH hasta 12h atras, HLS 1h atras, o VOD)."""
    if ago_mode:
        if download_dash_dvr_block(url, dest, start_sec, end_sec, max_height):
            return True
    dur_sec = max(10.0, (start_sec - end_sec) if ago_mode else (end_sec - start_sec))
    extract_opts = {
        "quiet": True,
        "no_warnings": True,
        "format": f"bv*[height<={max_height}]+ba/b[height<={max_height}]/best",
    }
    try:
        with yt_dlp.YoutubeDL(extract_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        print(f"   Error consultando directo: {exc}", flush=True)
        return False

    rfs = info.get("requested_formats") or [info]
    v_url = rfs[0].get("url", "")
    a_url = rfs[1].get("url", "") if len(rfs) > 1 else ""

    # Ruta rapida para directos HLS (soporta hasta ~12h atras usando /sq/ de YouTube Live)
    if "m3u8" in v_url or "hls_playlist" in v_url:
        try:
            with tempfile.TemporaryDirectory(prefix="live_hls_") as td:
                td_p = Path(td)
                if ago_mode:
                    v_txt, v_kept = _build_m3u8_by_ago(v_url, start_sec, end_sec)
                else:
                    v_txt, v_kept = _slice_m3u8(v_url, start_sec, dur_sec)
                if v_kept < 10.0:
                    print("   No quedan segmentos DVR en ese rango.", flush=True)
                    return False
                vm = td_p / "v.m3u8"
                vm.write_text(v_txt, encoding="utf-8")
                cmd = [
                    "ffmpeg", "-v", "error", "-y",
                    "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
                    "-i", str(vm),
                ]
                if a_url:
                    if ago_mode:
                        a_txt, _ = _build_m3u8_by_ago(a_url, start_sec, end_sec)
                    else:
                        a_txt, _ = _slice_m3u8(a_url, start_sec, dur_sec)
                    am = td_p / "a.m3u8"
                    am.write_text(a_txt, encoding="utf-8")
                    cmd += [
                        "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
                        "-i", str(am),
                    ]
                cmd += ["-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", str(dest)]
                print(f"   Descargando {v_kept / 60:.1f} min del DVR en alta velocidad (video + audio)...", flush=True)
                proc = subprocess.Popen(cmd)
                while proc.poll() is None:
                    if _STOP_REQUESTED:
                        proc.terminate()
                        break
                    time.sleep(0.5)
                code = proc.wait()
                return code == 0 and dest.exists() and dest.stat().st_size > 500_000
        except Exception as exc:
            print(f"   Error descargando DVR HLS: {exc}", flush=True)
            return False

    # Fallback para VOD ya terminado (no HLS live)
    stem = dest.with_suffix("")
    opts = {
        "format": f"bv*[height<={max_height}]+ba/b[height<={max_height}]/best",
        "format_sort": ["res", "vcodec:h264", "acodec:aac"],
        "merge_output_format": "mp4",
        "outtmpl": f"{stem}.%(ext)s",
        "noplaylist": True,
        "download_ranges": download_range_func(None, [(start_sec, end_sec)]),
        "retries": 5,
        "fragment_retries": 5,
        "quiet": True,
        "no_warnings": True,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            code = ydl.download([url])
        if code != 0:
            return False
    except Exception as exc:
        print(f"   Aviso VOD bloque {clipper.fmt_time(start_sec)}->{clipper.fmt_time(end_sec)}: {exc}", flush=True)
        return False

    if dest.exists() and dest.stat().st_size > 500_000:
        return True
    for cand in dest.parent.glob(f"{dest.stem}.*"):
        if cand.suffix.lower() in clipper.VIDEO_EXTS and cand.stat().st_size > 500_000:
            cand.replace(dest)
            return True
    return False


def record_block(v_url: str, a_url: str, dest: Path, duration_sec: int) -> bool:
    rc = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
    cmd = ["ffmpeg", "-v", "error", "-y", *rc, "-i", v_url]
    if a_url:
        cmd += [*rc, "-i", a_url]
    cmd += [
        "-t", str(duration_sec),
        "-c", "copy",
        "-bsf:a", "aac_adtstoasc",
        "-movflags", "+faststart",
        str(dest),
    ]
    proc = subprocess.Popen(cmd)
    try:
        while proc.poll() is None:
            if _STOP_REQUESTED:
                proc.terminate()
                break
            time.sleep(1.0)
        proc.wait(timeout=15)
    except Exception:
        proc.kill()
        proc.wait()
    return dest.exists() and dest.stat().st_size > 500_000


def next_clip_number(out_dir: Path) -> int:
    mj = out_dir / "moments.json"
    max_n = 0
    if mj.exists():
        try:
            for m in json.loads(mj.read_text(encoding="utf-8")):
                max_n = max(max_n, int(m.get("n") or 0))
        except Exception:
            pass
    return max_n + 1


def append_moments(out_dir: Path, new_moments: list[dict], game: str, copy_lang: str):
    mj = out_dir / "moments.json"
    existing = []
    if mj.exists():
        try:
            existing = json.loads(mj.read_text(encoding="utf-8"))
        except Exception:
            existing = []
    combined = existing + new_moments
    mj.write_text(json.dumps(combined, indent=2, ensure_ascii=False), encoding="utf-8")
    ai_features.export_titles(combined, out_dir, game=game, copy_lang=copy_lang)


def analyze_and_cut_block(block_file: Path, block_idx: int, args, out_dir: Path) -> int:
    duration = clipper.probe_duration(block_file)
    if duration < 30:
        print(f"   Bloque #{block_idx} demasiado corto ({duration:.0f}s), se ignora.", flush=True)
        return 0
    size = clipper.probe_size(block_file)

    c_args = SimpleNamespace(
        out=str(out_dir),
        chunk_min=20.0,
        jobs=2,
        hwaccel=False,
        pre=args.pre,
        post=args.post,
        min_score=args.min_score,
        preset=args.preset,
        copy_lang=args.lang,
        framing=args.framing,
        anchor=0.5 if args.preset in ("reality", "podcast") else 0.37,
        anchor_cutscene=0.5,
        anchor_y=0.5,
        max_shift=0.08,
        zoom=1.0,
        horizontal=False,
        preview=False,
        dry_run=False,
        resume=False,
        whisper=True,
        subs=args.subs,
        subs_words=args.subs_words,
        subs_y=0.74,
        title=args.title,
        title_sec=3.5,
        title_y=0.14,
        title_style="box",
        whisper_model=args.whisper_model,
        lang=args.lang,
        vision=False,
        vision_provider="agent",
        vision_model="claude-haiku-4-5",
        vision_frames=6,
        vision_jobs=4,
        vision_min=3.0,
        game=args.game,
        pool=2,
        w_audio=0.45,
        w_text=0.55,
        w_vision=0.0,
        yolo_model="yolov8n.pt",
        yolo_conf=0.25,
    )

    score, _, _ = clipper.score_video(block_file, duration, c_args, out_dir)
    pool = max(args.max_clips * 2, args.max_clips)
    moments = clipper.pick_moments(score, duration, pool, args.pre, args.post, args.min_score)
    if not moments:
        print(f"   Bloque #{block_idx}: sin momentos fuertes (picos < {args.min_score}). Se descarta.", flush=True)
        return 0

    clipper.prepare_moments(block_file, moments, c_args, size)
    # Transcribir con Whisper y reordenar por audio + reacciones en espanol/ingles
    moments = ai_features.rerank(block_file, moments, c_args, args.max_clips, out_dir=out_dir)

    # Filtro adicional: en reality/podcast exigir dialogo real si min_whisper > 0
    if args.min_whisper > 0:
        kept = [m for m in moments if (m.get("whisper") or {}).get("score", 0.0) >= args.min_whisper]
        if not kept:
            print(f"   Bloque #{block_idx}: picos sin dialogo/reaccion fuerte (Whisper < {args.min_whisper}). Se descarta.", flush=True)
            return 0
        moments = kept

    start_n = next_clip_number(out_dir)
    stamp = datetime.now().strftime("%m%d_%H%M")
    for i, m in enumerate(moments):
        n = start_n + i
        m["n"] = n
        m["topic"] = args.game
        if (args.hashtags or "").strip():
            m["hashtags"] = args.hashtags.strip()
        m["clip"] = f"live_{stamp}_clip{n:02d}_9x16.mp4"

    print(f"   Bloque #{block_idx}: {len(moments)} momento(s) destacados encontrados. Cortando...", flush=True)
    clipper.render(block_file, moments, c_args, out_dir, size, start_n=start_n)

    saved = [{"video": str(block_file.name), **m} for m in moments if m.get("file")]
    if saved:
        append_moments(out_dir, saved, args.game, args.lang)
    return len(saved)


def main():
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    ap = argparse.ArgumentParser(description="Monitor continuo de directos de YouTube por bloques temporales.")
    ap.add_argument("url", help="Enlace del directo EN VIVO de YouTube")
    ap.add_argument("--out", default="clips_alofoke", help="Carpeta de salida de clips (default: clips_alofoke)")
    ap.add_argument("--game", default="La Casa de Alofoke 3", help="Nombre del programa/tema")
    ap.add_argument("--hashtags", default="", help="Hashtags personalizados para los clips generados")
    ap.add_argument("--preset", choices=["reality", "podcast", "gaming"], default="reality")
    ap.add_argument("--lang", choices=["es", "en"], default="es")
    ap.add_argument("--source-mode", choices=["dvr", "realtime"], default="dvr",
                    help="dvr = baja rapido desde el DVR del directo (~2 min/hora, default); realtime = graba en tiempo real")
    ap.add_argument("--start-min", type=float, default=0.0,
                    help="Minuto desde donde empezar en modo dvr normal (default: 0)")
    ap.add_argument("--ago-start", default="",
                    help="Tiempo hacia atras en el directo (como muestra YouTube, ej: -2:02:23). Sobrescribe --start-min")
    ap.add_argument("--ago-end", default="",
                    help="Tiempo limite hacia atras en el directo (ej: -1:00:00 o 0:00 para llegar al vivo)")
    ap.add_argument("--block-min", type=float, default=60.0,
                    help="Minutos por bloque temporal de analisis (default: 60 = 1 hora)")
    ap.add_argument("--max-blocks", type=int, default=0,
                    help="Cantidad maxima de bloques a analizar (default: 0 = continuo hasta cancelar)")
    ap.add_argument("--max-clips", type=int, default=3,
                    help="Maximo de clips a cortar por bloque si hay momentos buenos (default: 3)")
    ap.add_argument("--min-score", type=float, default=2.6,
                    help="Puntuacion minima de audio para considerar un momento (default: 2.6)")
    ap.add_argument("--min-whisper", type=float, default=1.5,
                    help="Puntuacion minima de Whisper/reacciones (default: 1.5; 0 = sin filtro)")
    ap.add_argument("--pre", type=float, default=12.0, help="Segundos antes del pico (default: 12)")
    ap.add_argument("--post", type=float, default=20.0, help="Segundos despues del pico (default: 20)")
    ap.add_argument("--framing", choices=["follow", "anchor", "smart", "blur"], default="follow")
    ap.add_argument("--subs", action="store_true", default=True)
    ap.add_argument("--no-subs", dest="subs", action="store_false")
    ap.add_argument("--subs-words", type=int, default=3)
    ap.add_argument("--title", action="store_true", default=True)
    ap.add_argument("--no-title", dest="title", action="store_false")
    ap.add_argument("--whisper-model", default="small")
    ap.add_argument("--max-height", type=int, default=1080)
    args = ap.parse_args()

    out_dir = Path(args.out)
    tmp_dir = out_dir / ".cache" / "live_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    block_sec = max(60, int(round(args.block_min * 60)))
    use_ago = bool((args.ago_start or "").strip())
    ago_cursor = parse_ago_time(args.ago_start) if use_ago else 0.0
    ago_limit = parse_ago_time(args.ago_end) if (args.ago_end or "").strip() else 0.0
    cursor_sec = max(0.0, args.start_min * 60.0)

    print(f"== Monitor de Directo ({args.source_mode.upper()}): {args.game}", flush=True)
    if use_ago:
        print(f"   Rango en vivo: -{clipper.fmt_time(ago_cursor)} -> -{clipper.fmt_time(ago_limit)} "
              f"(bloques de {args.block_min:g} min)", flush=True)
    else:
        print(f"   Bloques temporales: {args.block_min:g} min | Max clips/bloque: {args.max_clips} | "
              f"Umbral audio: {args.min_score} | Whisper min: {args.min_whisper}", flush=True)
    print(f"   El video crudo temporal se borra automaticamente al terminar cada bloque.", flush=True)

    block_idx = 0
    total_clips = 0

    while not _STOP_REQUESTED:
        if args.max_blocks > 0 and block_idx >= args.max_blocks:
            break
        block_idx += 1
        tmp_file = tmp_dir / f"live_block_{block_idx:03d}.mp4"

        if args.source_mode == "dvr" and use_ago:
            if ago_cursor <= ago_limit + 10:
                print(f"   Rango completado hasta -{clipper.fmt_time(ago_limit)}.", flush=True)
                break
            b_start = ago_cursor
            b_end = max(ago_limit, ago_cursor - block_sec)
            print(f"\n--- Bloque #{block_idx}: -{clipper.fmt_time(b_start)} -> -{clipper.fmt_time(b_end)} (DVR rapido) ---", flush=True)
            ok = download_dvr_block(args.url, tmp_file, b_start, b_end, args.max_height, ago_mode=True)
            if not ok:
                print(f"   No se pudo bajar el tramo -{clipper.fmt_time(b_start)} -> -{clipper.fmt_time(b_end)}.", flush=True)
                tmp_file.unlink(missing_ok=True)
                break
            ago_cursor = b_end
        elif args.source_mode == "dvr":
            start_s = cursor_sec
            end_s = cursor_sec + block_sec
            print(f"\n--- Bloque #{block_idx}: {clipper.fmt_time(start_s)} -> {clipper.fmt_time(end_s)} (descarga rapida DVR) ---", flush=True)
            ok = download_dvr_block(args.url, tmp_file, start_s, end_s, args.max_height)
            if not ok:
                print(f"   No hay mas video disponible a partir de {clipper.fmt_time(start_s)} (llegaste al borde del directo o termino).", flush=True)
                tmp_file.unlink(missing_ok=True)
                break
            cursor_sec = end_s
        else:
            print(f"\n--- Bloque #{block_idx} ({datetime.now().strftime('%H:%M:%S')}) ---", flush=True)
            try:
                title, vid, v_url, a_url = resolve_live_stream(args.url, args.max_height)
                print(f"   Directo activo: {title} [{vid}] (video + {'audio' if a_url else 'muxed'})", flush=True)
            except Exception as exc:
                print(f"   No se pudo conectar al directo: {exc}", file=sys.stderr, flush=True)
                if _STOP_REQUESTED:
                    break
                print("   Reintentando en 30 segundos...", flush=True)
                time.sleep(30)
                continue

            print(f"   Escuchando bloque #{block_idx} durante {args.block_min:g} min en tiempo real...", flush=True)
            ok = record_block(v_url, a_url, tmp_file, block_sec)
            if not ok:
                print(f"   Bloque #{block_idx} sin video valido; limpiando y reintentando.", flush=True)
                tmp_file.unlink(missing_ok=True)
                if _STOP_REQUESTED:
                    break
                time.sleep(10)
                continue

        try:
            n_cut = analyze_and_cut_block(tmp_file, block_idx, args, out_dir)
            total_clips += n_cut
            print(f"   Bloque #{block_idx} terminado: +{n_cut} clip(s) guardados (total sesion: {total_clips}).", flush=True)
        except Exception as exc:
            print(f"   Error analizando bloque #{block_idx}: {exc}", file=sys.stderr, flush=True)
        finally:
            tmp_file.unlink(missing_ok=True)
            # Limpiar tambien la cache de analisis del archivo temporal ya borrado
            for old_cache in (out_dir / ".cache").glob(f"{tmp_file.stem}-*"):
                import shutil
                shutil.rmtree(old_cache, ignore_errors=True)
            print(f"   Temporal del bloque #{block_idx} eliminado (0 GB crudo retenido).", flush=True)

    print(f"\nMonitor finalizado. Total clips generados: {total_clips}. Revisa Clips & Editor en Clip Studio.")


if __name__ == "__main__":
    main()
