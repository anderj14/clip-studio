#!/usr/bin/env python3
"""
download.py - Descarga videos de YouTube para pasarlos luego por clipper.py.

Usalo solo con videos tuyos, de amigos que te hayan dado permiso, o con licencia que lo
permita. Descargar contenido ajeno va contra las condiciones de YouTube y puede violar
derechos de autor. Para tus propios videos, YouTube Studio tambien te deja bajar el original.

Requisitos:  pip3 install -U yt-dlp   y   ffmpeg instalado (brew install ffmpeg)

Ejemplos:
  python3 download.py "https://www.youtube.com/watch?v=XXXX"
  python3 download.py URL1 URL2 URL3 --out videos/
  python3 download.py --file lista.txt            # un enlace por linea, # para comentarios
  python3 download.py URL --max-height 1440       # mas calidad (default: 1080)
  python3 download.py URL --duration 1:00:00      # solo la primera hora de un video largo
  python3 download.py URL --part 2                # la segunda hora (--part 3 = la tercera...)
  python3 download.py URL --start 5:00:00 --duration 1:00:00   # una hora desde la hora 5
  python3 download.py URL --cookies-from-browser chrome   # videos privados/no listados tuyos

Al bajar videos completos se acuerda de lo que ya bajo (descargados.txt), asi que puedes
repetir el comando sin volver a descargar nada. Al bajar tramos no usa esa lista y pone el
tramo en el nombre del archivo (parte 0h00m-1h00m), para que cada parte sea su propio archivo.
"""
import argparse
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

try:
    import yt_dlp
    from yt_dlp.utils import download_range_func
except ImportError:
    sys.exit("Falta yt-dlp. Instalalo con:  pip3 install -U yt-dlp")


def parse_time(s: str) -> float:
    """'90' = 90 s, '5:30' = 5 min 30 s, '1:00:00' = 1 hora."""
    try:
        parts = [float(p) for p in s.strip().split(":")]
        if not 1 <= len(parts) <= 3 or any(p < 0 for p in parts):
            raise ValueError
    except ValueError:
        raise argparse.ArgumentTypeError(f"tiempo no valido: {s!r} (usa segundos, mm:ss o hh:mm:ss)")
    sec = 0.0
    for p in parts:
        sec = sec * 60 + p
    return sec


def time_label(t: float) -> str:
    if t == float("inf"):
        return "fin"
    return f"{int(t // 3600)}h{int(t % 3600 // 60):02d}m"


def read_list(path: str):
    urls = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            urls.append(line)
    return urls


def sanitize_filename(name: str) -> str:
    clean = re.sub(r'[\\/:*?"<>|]+', "", name or "live").strip()
    return (clean[:75].rstrip() or "live")


def capture_live_stream(url: str, out: Path, minutes: float, max_height: int, cookies_browser: str | None = None):
    """Captura N minutos de un directo en vivo de YouTube (HLS) sin recodificar (-c copy)."""
    extract_opts = {
        "quiet": True,
        "no_warnings": True,
        "format": f"bv*[height<={max_height}]+ba/b[height<={max_height}]/best",
    }
    if cookies_browser:
        extract_opts["cookiesfrombrowser"] = (cookies_browser,)

    print(f"Obteniendo stream en vivo de: {url}", flush=True)
    with yt_dlp.YoutubeDL(extract_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    title = sanitize_filename(info.get("title") or "live")
    vid = info.get("id") or "live"
    stamp = datetime.now().strftime("%Y-%m-%d_%Hh%Mm")
    target = out / f"{title} [{vid}] LIVE {stamp}.mp4"
    part = out / f"{title} [{vid}] LIVE {stamp}.part.mp4"

    rfs = info.get("requested_formats") or [info]
    v_url = rfs[0].get("url") or info.get("url") or info.get("manifest_url") or ""
    a_url = rfs[1].get("url", "") if len(rfs) > 1 else ""
    if not v_url:
        sys.exit("No se pudo obtener la URL del stream en vivo. Verifica que el directo este al aire.")

    dur_sec = max(10, int(round(minutes * 60)))
    print(f"Capturando {minutes:g} min en vivo -> {target.name}", flush=True)
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", v_url]
    if a_url:
        cmd += ["-i", a_url]
    cmd += [
        "-t", str(dur_sec),
        "-c", "copy",
        "-bsf:a", "aac_adtstoasc",
        "-movflags", "+faststart",
        str(part),
    ]
    proc = subprocess.Popen(cmd)
    try:
        code = proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        code = proc.wait()

    if part.exists() and part.stat().st_size > 100_000:
        part.replace(target)
        print(f"\nListo. Directo capturado en: {target.resolve()}")
        return 0
    part.unlink(missing_ok=True)
    print("No se pudo guardar el tramo del directo.", file=sys.stderr)
    return code or 1


def main():
    ap = argparse.ArgumentParser(description="Descarga videos o directos de YouTube.")
    ap.add_argument("urls", nargs="*", help="Enlaces de videos, directos o listas de reproduccion")
    ap.add_argument("--file", help="Archivo de texto con un enlace por linea")
    ap.add_argument("--out", default="videos", help="Carpeta de salida (default: videos)")
    ap.add_argument("--max-height", type=int, default=1080,
                    help="Altura maxima en pixeles: 720, 1080, 1440, 2160... (default: 1080)")
    ap.add_argument("--live-minutes", type=float, default=None, metavar="MIN",
                    help="Para directos EN VIVO: captura los proximos N minutos en tiempo real (ej: 15 o 30)")
    ap.add_argument("--live-from-start", action="store_true",
                    help="Para directos con DVR: empieza a bajar desde el inicio de la transmision")
    ap.add_argument("--duration", type=parse_time, metavar="TIEMPO",
                    help="Bajar solo esta cantidad de video, desde el inicio o desde --start. "
                         "Ej: 1:00:00 (1 hora), 30:00 (30 min)")
    ap.add_argument("--start", type=parse_time, default=0.0, metavar="TIEMPO",
                    help="Desde que momento empezar (default: 0). Ej: 2:00:00")
    ap.add_argument("--part", type=int, metavar="N",
                    help="Bajar el trozo numero N, de --duration cada uno (default 1 hora). "
                         "--part 1 = primera hora, --part 2 = segunda hora... Ignora --start")
    ap.add_argument("--precise", action="store_true",
                    help="Cortar exacto en los limites (mas lento: recodifica). Por defecto corta en "
                         "el fotograma clave mas cercano, que puede variar unos segundos")
    ap.add_argument("--no-playlist", action="store_true",
                    help="Si el enlace es de un video dentro de una lista, bajar solo ese video")
    ap.add_argument("--cookies-from-browser", metavar="NAVEGADOR",
                    help="Usar la sesion de tu navegador (chrome, firefox, safari...) para videos "
                         "privados o no listados de tu cuenta")
    args = ap.parse_args()

    urls = list(args.urls)
    if args.file:
        urls += read_list(args.file)
    if not urls:
        sys.exit("Pasa al menos un enlace o usa --file lista.txt")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    if args.live_minutes is not None:
        code = 0
        for u in urls:
            res = capture_live_stream(u, out, args.live_minutes, args.max_height, args.cookies_from_browser)
            if res != 0:
                code = res
        sys.exit(code)

    # Tramo a bajar (None = el video completo)
    start, dur = args.start, args.duration
    if args.part:
        if args.part < 1:
            sys.exit("--part empieza en 1")
        dur = dur or 3600.0
        start = (args.part - 1) * dur
    section = start > 0 or dur is not None
    end = start + dur if dur else float("inf")
    suffix = f" parte {time_label(start)}-{time_label(end)}" if section else ""
    if section:
        print(f"Se bajara solo el tramo {time_label(start)} -> {time_label(end)} de cada video.")

    opts = {
        # mejor video hasta la altura pedida + mejor audio; prefiere h264/aac, que funciona
        # en cualquier editor y en clipper.py sin problemas
        "format": f"bv*[height<={args.max_height}]+ba/b[height<={args.max_height}]",
        "format_sort": ["res", "vcodec:h264", "acodec:aac"],
        "merge_output_format": "mp4",
        "outtmpl": str(out / f"%(title).80s [%(id)s]{suffix}.%(ext)s"),
        "noplaylist": args.no_playlist,
        "ignoreerrors": True,      # si uno falla, sigue con los demas
        "retries": 10,
        "fragment_retries": 10,
        "continuedl": True,        # reanuda descargas cortadas
        "restrictfilenames": False,
        "windowsfilenames": True,
    }
    if section:
        opts["download_ranges"] = download_range_func(None, [(start, end)])
        opts["force_keyframes_at_cuts"] = args.precise
        # sin "descargados.txt": si no, la parte 2 se saltaria porque el video ya figura bajado
    else:
        opts["download_archive"] = str(out / "descargados.txt")
    if args.live_from_start:
        opts["live_from_start"] = True
    if args.cookies_from_browser:
        opts["cookiesfrombrowser"] = (args.cookies_from_browser,)

    with yt_dlp.YoutubeDL(opts) as ydl:
        code = ydl.download(urls)
    print(f"\nListo. Videos en: {out.resolve()}")
    sys.exit(1 if code else 0)


if __name__ == "__main__":
    main()