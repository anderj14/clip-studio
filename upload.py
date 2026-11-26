#!/usr/bin/env python3
"""
upload.py - Sube automaticamente los clips generados por clipper.py a YouTube Shorts
usando la YouTube Data API v3 oficial.

Caracteristicas:
  - Lee titulo, descripcion y hashtags desde clips/moments.json (o usa resolve_clip_copy).
  - Asegura #Shorts, categoria Gaming (20) y madeForKids=False.
  - Guarda historial en clips/subidos.json para NO volver a subir clips ya publicados.
  - Permite programar horarios escalonados (--schedule "2026-11-25 18:00" --every 24h).
  - Incluye --dry-run para previsualizar exactamente que se subira sin gastar cuota.

Requisitos previos (una sola vez, ver YOUTUBE_SETUP.md):
  1. Colocar tu archivo 'client_secret.json' (OAuth Desktop App) en esta carpeta.
  2. Al correr por primera vez se abrira el navegador para autorizar tu canal HavocCut
     y quedara guardado 'youtube_token.json' para futuras subidas automaticas.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ai_features import resolve_clip_copy
from autopilot import parse_quiet_range, plan_youtube_slots

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
GAMING_CATEGORY_ID = "20"


def parse_interval(spec: str) -> timedelta:
    """Convierte '24h', '12h', '30m', '1d' o horas numericas ('6') en timedelta."""
    s = (spec or "").strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([dhm]?)", s)
    if not m:
        raise argparse.ArgumentTypeError(
            f"intervalo no valido: {spec!r} (usa ej: 24h, 12h, 30m, 2d)"
        )
    val = float(m.group(1))
    unit = m.group(2) or "h"
    if unit == "d":
        return timedelta(days=val)
    if unit == "m":
        return timedelta(minutes=val)
    return timedelta(hours=val)


def parse_local_datetime(spec: str) -> datetime:
    """Convierte 'YYYY-MM-DD HH:MM' (hora local del Mac) o ISO-8601 en datetime aware UTC."""
    s = spec.strip()
    local_tz = datetime.now().astimezone().tzinfo
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=local_tz)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=local_tz)
        return dt.astimezone(timezone.utc)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"fecha no valida: {spec!r} (usa 'YYYY-MM-DD HH:MM', ej: '2026-11-25 18:00')"
        ) from exc


def extract_tags(hashtags_str: str, game: str, copy_lang: str = "en", category: str = "20") -> list[str]:
    tags: list[str] = []

    def _add(t: str):
        t = (t or "").strip()
        if t and t.lower() not in {x.lower() for x in tags}:
            tags.append(t)

    # 1. Extraer tokens limpios de hashtags (quitando emojis/puntuacion)
    for tok in re.findall(r"#([A-Za-z0-9_áéíóúñÁÉÍÓÚÑ]+)", hashtags_str or ""):
        _add(tok)

    # 2. Frases de busqueda reales de alto trafico segun tema/categoria
    combo = f"{game} {hashtags_str}".lower()
    if "alofoke" in combo:
        for kw in [
            "la casa de alofoke 3",
            "la casa de alofoke",
            "la casa de alofoke en vivo",
            "alofoke",
            "casa alofoke",
            "la casa de alofoke meme",
            "alofoke radio show",
            "santiago matias",
            "reality show republica dominicana",
            "clips virales",
            "shorts",
            "reels",
        ]:
            _add(kw)
    elif str(category) == "20":
        if "gta" in combo and "6" in combo:
            for kw in [
                "GTA 6", "GTA 6 gameplay", "GTA VI", "Grand Theft Auto 6",
                "Vice City", "Leonida", "Rockstar Games", "GTA 6 clips",
                "GTA 6 shorts", "gaming shorts", "Shorts",
            ]:
                _add(kw)
        else:
            for kw in [game, f"{game} gameplay", f"{game} clips", "Gaming", "Shorts"]:
                _add(kw)
    elif copy_lang == "es":
        for kw in [game, f"{game} en vivo", "clips virales", "momentos virales", "entretenimiento", "republica dominicana", "shorts", "reels"]:
            _add(kw)
    else:
        for kw in [game, "viral clips", "Shorts"]:
            _add(kw)

    # YouTube limita tags totales a ~500 caracteres
    kept, total = [], 0
    for t in tags:
        if total + len(t) + 1 > 450:
            break
        kept.append(t)
        total += len(t) + 1
    return kept


def build_metadata(
    m: dict,
    game: str,
    privacy: str,
    publish_at: datetime | None,
    category: str,
    copy_lang: str = "en",
) -> dict:
    topic = str(m.get("topic") or game or "Clips").strip()
    copy = resolve_clip_copy(m, topic, copy_lang=copy_lang)
    title = copy["titulo"].strip()
    if "#shorts" not in title.lower() and len(title) <= 92:
        title = f"{title} #Shorts"
    if len(title) > 100:
        title = title[:97].rstrip() + "..."

    hashtags = copy["hashtags"].strip()
    if "#shorts" not in hashtags.lower():
        hashtags = (hashtags + " #Shorts").strip()
    # YouTube ignora todos los hashtags si hay mas de 15 en la descripcion; cap seguro en 14
    ht_tokens = [t for t in hashtags.split() if t.startswith("#")]
    if len(ht_tokens) > 14:
        kept_ht = ht_tokens[:13]
        if not any(t.lower() == "#shorts" for t in kept_ht):
            kept_ht.append("#Shorts")
        else:
            kept_ht = ht_tokens[:14]
        hashtags = " ".join(kept_ht)

    description = f"{copy['descripcion'].strip()}\n\n{hashtags}".strip()
    tags = extract_tags(hashtags, topic, copy_lang=copy_lang, category=category)

    status: dict = {
        "privacyStatus": "private" if publish_at else privacy,
        "selfDeclaredMadeForKids": False,
    }
    if publish_at:
        status["publishAt"] = publish_at.strftime("%Y-%m-%dT%H:%M:%SZ")

    return {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": str(category),
        },
        "status": status,
    }


def get_youtube_client(secrets_path: Path, token_path: Path):
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError:
        sys.exit(
            "Faltan librerias de Google. Instalalas con:\n"
            "  ./.venv/bin/pip install google-api-python-client google-auth-oauthlib"
        )

    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not secrets_path.exists():
                sys.exit(
                    f"No existe '{secrets_path}'.\n"
                    "Sigue los pasos de YOUTUBE_SETUP.md (toma ~3 min) para descargar tu "
                    "client_secret.json desde Google Cloud Console y guardarlo en esta carpeta."
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(secrets_path), SCOPES)
            creds = flow.run_local_server(port=0, prompt="select_account consent")
        token_path.write_text(creds.to_json(), encoding="utf-8")

    return build("youtube", "v3", credentials=creds)


def upload_video_file(youtube, file_path: Path, body: dict) -> str:
    from googleapiclient.http import MediaFileUpload

    media = MediaFileUpload(str(file_path), chunksize=4 * 1024 * 1024, resumable=True, mimetype="video/mp4")
    req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    resp = None
    while resp is None:
        status, resp = req.next_chunk()
        if status:
            pct = int(status.progress() * 100)
            print(f"\r     subiendo... {pct:3d}%", end="", flush=True)
    print("\r     subiendo... 100%")
    return str(resp["id"])


def main():
    ap = argparse.ArgumentParser(description="Sube clips de clipper.py a YouTube Shorts.")
    ap.add_argument("--json", dest="moments_json", default="clips/moments.json",
                    help="Ruta a moments.json (default: clips/moments.json)")
    ap.add_argument("--history", default=None,
                    help="Archivo de historial de subidos (default: <carpeta_json>/subidos.json)")
    ap.add_argument("--secrets", default="client_secret.json",
                    help="Credenciales OAuth de Google Cloud (default: client_secret.json)")
    ap.add_argument("--token", default="youtube_token.json",
                    help="Token guardado tras autorizar (default: youtube_token.json)")
    ap.add_argument("--privacy", choices=["private", "unlisted", "public"], default="public",
                    help="Visibilidad si no usas --schedule (default: public)")
    ap.add_argument("--schedule", default=None,
                    help="Fecha/hora local del 1er clip (ej: '2026-11-25 18:00'). Programa en YouTube")
    ap.add_argument("--auto-slot", action="store_true",
                    help="Calcula automaticamente el proximo horario libre tras el ultimo publishAt en subidos.json")
    ap.add_argument("--quiet-hours", default="",
                    help="Horario local de descanso a saltar al programar (ej: '01:00-07:00')")
    ap.add_argument("--every", type=parse_interval, default=timedelta(hours=24),
                    help="Separacion entre clips programados (ej: 24h, 12h, 8h; default: 24h)")
    ap.add_argument("--limit", type=int, default=6,
                    help="Maximo de clips a subir en esta ejecucion (default: 6 = cuota diaria gratis)")
    ap.add_argument("--category", default=GAMING_CATEGORY_ID,
                    help="Categoria de YouTube (default: 20 = Gaming)")
    ap.add_argument("--game", default="GTA 6", help="Juego para etiquetas de respaldo (default: GTA 6)")
    ap.add_argument("--lang", choices=["en", "es"], default="en",
                    help="Idioma de respaldo para titulos/descripciones (default: en)")
    ap.add_argument("--auth", action="store_true",
                    help="Autoriza (o re-autoriza) la cuenta/canal de YouTube para este token sin subir nada")
    ap.add_argument("--force", action="store_true", help="Permite volver a subir clips ya en historial")
    ap.add_argument("--dry-run", action="store_true", help="Solo muestra que se subiria, sin llamar a YouTube")
    args = ap.parse_args()

    if args.auth:
        tok = Path(args.token)
        tok.unlink(missing_ok=True)
        get_youtube_client(Path(args.secrets), tok)
        print(f"Cuenta de YouTube autorizada y guardada en {tok}")
        return

    moments_path = Path(args.moments_json)
    if not moments_path.exists():
        sys.exit(f"No existe {moments_path}. Genera tus clips primero con './clip.sh cortar'.")

    moments = json.loads(moments_path.read_text(encoding="utf-8"))
    out_dir = moments_path.parent
    history_path = Path(args.history) if args.history else (out_dir / "subidos.json")
    history: dict = {}
    if history_path.exists():
        try:
            history = json.loads(history_path.read_text(encoding="utf-8"))
        except Exception:
            history = {}

    first_publish = parse_local_datetime(args.schedule) if args.schedule else None
    if first_publish and first_publish <= datetime.now(timezone.utc) + timedelta(minutes=5):
        print("Aviso: --schedule debe estar al menos unos minutos en el futuro.", file=sys.stderr)

    queue = []
    for m in moments:
        file_str = m.get("file") or (str(out_dir / m["clip"]) if m.get("clip") else None)
        if not file_str:
            continue
        fp = Path(file_str)
        if not fp.exists():
            print(f"Aviso: no se encontro el archivo {fp}, se omite.", file=sys.stderr)
            continue
        key = fp.name
        if not args.force and key in history:
            continue
        queue.append((m, fp, key))

    if not queue:
        print("No hay clips pendientes por subir (todos ya estan en subidos.json o no existen .mp4).")
        return

    if args.limit > 0:
        queue = queue[: args.limit]

    local_tz = datetime.now().astimezone().tzinfo
    q_start, q_end = parse_quiet_range(args.quiet_hours)
    planned_slots: list[datetime | None] = [None] * len(queue)
    if args.auto_slot or first_publish:
        planned_slots = plan_youtube_slots(
            len(queue),
            history,
            args.every,
            quiet_start=q_start,
            quiet_end=q_end,
            start_override_utc=None if args.auto_slot else first_publish,
            local_tz=local_tz,
        )

    print(f"Clips en cola para subir: {len(queue)}" + ("  [DRY-RUN]" if args.dry_run else ""))
    if args.auto_slot and planned_slots and planned_slots[0]:
        print(
            f"Auto-slot activo: primer horario libre -> "
            f"{planned_slots[0].astimezone(local_tz).strftime('%Y-%m-%d %H:%M %Z')}"
        )
    youtube = None if args.dry_run else get_youtube_client(Path(args.secrets), Path(args.token))

    uploaded_count = 0

    for idx, (m, fp, key) in enumerate(queue):
        pub_utc = planned_slots[idx]
        body = build_metadata(m, args.game, args.privacy, pub_utc, args.category, copy_lang=args.lang)
        pub_label = (
            f"PROGRAMADO {pub_utc.astimezone(local_tz).strftime('%Y-%m-%d %H:%M %Z')}"
            if pub_utc
            else body["status"]["privacyStatus"].upper()
        )
        print(f"\n[{idx + 1}/{len(queue)}] {fp.name}  ({fp.stat().st_size / (1024 * 1024):.1f} MB)")
        print(f"     Titulo: {body['snippet']['title']}")
        print(f"     Estado: {pub_label}")
        print(f"     Tags:   {', '.join(body['snippet']['tags'][:8])}")

        if args.dry_run:
            continue

        try:
            vid = upload_video_file(youtube, fp, body)
        except Exception as exc:
            err_s = str(exc)
            print(f"     ERROR al subir {fp.name}: {exc}", file=sys.stderr)
            if any(tok in err_s for tok in ("quotaExceeded", "Quota exceeded", "rateLimitExceeded", "uploadLimitExceeded")):
                print("     Se alcanzo la cuota diaria de YouTube API (se reinicia a medianoche hora del Pacifico / 04:00 AST).", file=sys.stderr)
                break
            continue

        url = f"https://youtube.com/shorts/{vid}"
        print(f"     OK -> {url}")
        history[key] = {
            "video_id": vid,
            "url": url,
            "title": body["snippet"]["title"],
            "privacy": body["status"]["privacyStatus"],
            "publishAt": body["status"].get("publishAt"),
            "uploaded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        history_path.write_text(json.dumps(history, indent=2, ensure_ascii=False), encoding="utf-8")
        uploaded_count += 1
        if idx + 1 < len(queue):
            time.sleep(2)

    if args.dry_run:
        print("\nDry-run completado (no se subio nada). Quita --dry-run cuando tengas client_secret.json.")
    else:
        print(f"\nListo: {uploaded_count} clip(s) subidos. Historial en {history_path}")
        if queue and uploaded_count == 0:
            sys.exit(1)


if __name__ == "__main__":
    main()
