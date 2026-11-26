#!/usr/bin/env python3
"""
upload_instagram.py - Publica automaticamente los clips de clipper.py en Instagram Reels
usando la Instagram Graph API oficial de Meta (con subida binaria directa via rupload,
sin necesitar servidor externo ni URL publica).

Requisitos (una sola vez, ver SOCIAL_SETUP.md):
  - Cuenta de Instagram Profesional (Creador o Empresa) vinculada a una Pagina de Facebook.
  - Archivo 'instagram_config.json' en esta carpeta (o variables IG_USER_ID / IG_ACCESS_TOKEN):
      {"ig_user_id": "178414...", "access_token": "EAAG..."}
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from ai_features import resolve_clip_copy

GRAPH_VERSION = "v21.0"


def _graph_base(access_token: str) -> str:
    """Tokens IG... (Instagram Login) usan graph.instagram.com; EAA... (Facebook Login) usan graph.facebook.com."""
    if (access_token or "").strip().startswith("IG"):
        return f"https://graph.instagram.com/{GRAPH_VERSION}"
    return f"https://graph.facebook.com/{GRAPH_VERSION}"


def _api_request(url: str, method: str = "GET", params: dict | None = None, headers: dict | None = None, data: bytes | None = None, timeout: int = 120) -> dict:
    if params:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {err_body}") from exc


def load_config(config_path: Path) -> tuple[str, str]:
    ig_id = os.environ.get("IG_USER_ID", "").strip()
    token = os.environ.get("IG_ACCESS_TOKEN", "").strip()
    if config_path.exists():
        try:
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
            ig_id = ig_id or str(cfg.get("ig_user_id", "")).strip()
            token = token or str(cfg.get("access_token", "")).strip()
        except Exception:
            pass
    if not ig_id or not token:
        sys.exit(
            f"Faltan credenciales de Instagram en '{config_path}'.\n"
            "Configuralas desde HavocCut Studio (pestana Publicar -> Instagram) o sigue SOCIAL_SETUP.md."
        )
    return ig_id, token


def build_caption(m: dict, game: str, copy_lang: str = "en") -> str:
    topic = str(m.get("topic") or game or "Clips").strip()
    copy = resolve_clip_copy(m, topic, copy_lang=copy_lang)
    tags = copy["hashtags"].strip()
    if "#reels" not in tags.lower():
        tags = (tags + " #Reels").strip()
    caption = f"{copy['titulo'].strip()}\n\n{copy['descripcion'].strip()}\n\n{tags}".strip()
    if len(caption) > 2200:
        caption = caption[:2197].rstrip() + "..."
    return caption


def upload_reel(ig_user_id: str, access_token: str, file_path: Path, caption: str, share_to_feed: bool = True) -> tuple[str, str]:
    base = _graph_base(access_token)
    uid = ig_user_id.strip() or "me"
    # Si el usuario puso 'me' con token IG..., resolvemos el user_id numerico
    if uid.lower() == "me" and access_token.strip().startswith("IG"):
        me = _api_request(f"{base}/me", params={"fields": "user_id,id", "access_token": access_token})
        uid = str(me.get("user_id") or me.get("id") or "me")

    # Paso 1: Crear contenedor resumable para Reel
    print("     1/4 creando contenedor Reel...", flush=True)
    init = _api_request(
        f"{base}/{uid}/media",
        method="POST",
        params={
            "media_type": "REELS",
            "upload_type": "resumable",
            "caption": caption,
            "share_to_feed": "true" if share_to_feed else "false",
            "access_token": access_token,
        },
    )
    creation_id = str(init["id"])
    upload_uri = init.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{GRAPH_VERSION}/{creation_id}"

    # Paso 2: Subir los bytes del .mp4 local directo a rupload
    raw_bytes = file_path.read_bytes()
    fsize = len(raw_bytes)
    print(f"     2/4 subiendo {fsize / (1024 * 1024):.1f} MB a Meta rupload...", flush=True)
    up_res = _api_request(
        upload_uri,
        method="POST",
        headers={
            "Authorization": f"OAuth {access_token}",
            "offset": "0",
            "file_size": str(fsize),
            "Content-Type": "application/octet-stream",
        },
        data=raw_bytes,
        timeout=300,
    )
    if not up_res.get("success", True):
        raise RuntimeError(f"Fallo rupload: {up_res}")

    # Paso 3: Esperar a que Meta termine de procesar el Reel
    print("     3/4 procesando video en Instagram...", end="", flush=True)
    for attempt in range(60):
        st = _api_request(
            f"{base}/{creation_id}",
            params={"fields": "status_code,status", "access_token": access_token},
        )
        code = str(st.get("status_code", "")).upper()
        if code == "FINISHED":
            print(" listo!")
            break
        if code in ("ERROR", "EXPIRED"):
            print()
            raise RuntimeError(f"Instagram rechazo el procesamiento: {st}")
        print(".", end="", flush=True)
        time.sleep(3)
    else:
        print()
        raise RuntimeError("Tiempo de espera agotado esperando procesamiento de Instagram.")

    # Paso 4: Publicar el Reel
    print("     4/4 publicando Reel...", flush=True)
    pub = _api_request(
        f"{base}/{uid}/media_publish",
        method="POST",
        params={"creation_id": creation_id, "access_token": access_token},
    )
    media_id = str(pub["id"])

    permalink = f"https://www.instagram.com/reel/{media_id}/"
    try:
        info = _api_request(
            f"{base}/{media_id}",
            params={"fields": "permalink", "access_token": access_token},
        )
        if info.get("permalink"):
            permalink = str(info["permalink"])
    except Exception:
        pass

    return media_id, permalink


def main():
    ap = argparse.ArgumentParser(description="Publica clips de clipper.py en Instagram Reels.")
    ap.add_argument("--json", dest="moments_json", default="clips/moments.json",
                    help="Ruta a moments.json (default: clips/moments.json)")
    ap.add_argument("--history", default=None,
                    help="Historial de subidos (default: <carpeta_json>/subidos_instagram.json)")
    ap.add_argument("--config", default="instagram_config.json",
                    help="Archivo JSON con ig_user_id y access_token (default: instagram_config.json)")
    ap.add_argument("--limit", type=int, default=3,
                    help="Maximo de Reels a publicar en esta corrida (default: 3)")
    ap.add_argument("--delay", type=int, default=15,
                    help="Segundos de pausa entre publicaciones (default: 15)")
    ap.add_argument("--no-feed", action="store_true",
                    help="Publicar solo en la pestana Reels, sin mostrar en el feed principal")
    ap.add_argument("--game", default="GTA 6", help="Juego para hashtags de respaldo (default: GTA 6)")
    ap.add_argument("--lang", choices=["en", "es"], default="en",
                    help="Idioma de respaldo para captions/hashtags (default: en)")
    ap.add_argument("--force", action="store_true", help="Permite republicar clips ya en historial")
    ap.add_argument("--dry-run", action="store_true", help="Solo muestra que se publicaria sin llamar a Meta")
    args = ap.parse_args()

    moments_path = Path(args.moments_json)
    if not moments_path.exists():
        sys.exit(f"No existe {moments_path}. Corta primero tus clips con './clip.sh cortar'.")

    moments = json.loads(moments_path.read_text(encoding="utf-8"))
    out_dir = moments_path.parent
    history_path = Path(args.history) if args.history else (out_dir / "subidos_instagram.json")
    history: dict = {}
    if history_path.exists():
        try:
            history = json.loads(history_path.read_text(encoding="utf-8"))
        except Exception:
            history = {}

    queue = []
    for m in moments:
        file_str = m.get("file") or (str(out_dir / m["clip"]) if m.get("clip") else None)
        if not file_str:
            continue
        fp = Path(file_str)
        if not fp.exists():
            continue
        if not args.force and fp.name in history:
            continue
        queue.append((m, fp))

    if not queue:
        print("No hay clips pendientes para Instagram Reels (todos ya estan en subidos_instagram.json o faltan .mp4).")
        return

    if args.limit > 0:
        queue = queue[: args.limit]

    print(f"Reels en cola para Instagram: {len(queue)}" + ("  [DRY-RUN]" if args.dry_run else ""))
    ig_id, token = ("", "") if args.dry_run else load_config(Path(args.config))

    published = 0
    for idx, (m, fp) in enumerate(queue):
        caption = build_caption(m, args.game, copy_lang=args.lang)
        first_line = caption.splitlines()[0] if caption else fp.name
        print(f"\n[{idx + 1}/{len(queue)}] {fp.name}  ({fp.stat().st_size / (1024 * 1024):.1f} MB)")
        print(f"     Caption: {first_line[:90]}")

        if args.dry_run:
            continue

        try:
            media_id, url = upload_reel(ig_id, token, fp, caption, share_to_feed=not args.no_feed)
        except Exception as exc:
            print(f"     ERROR en Instagram ({fp.name}): {exc}", file=sys.stderr)
            continue

        print(f"     OK -> {url}")
        history[fp.name] = {
            "media_id": media_id,
            "url": url,
            "title": first_line,
            "uploaded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        history_path.write_text(json.dumps(history, indent=2, ensure_ascii=False), encoding="utf-8")
        published += 1
        if idx + 1 < len(queue) and args.delay > 0:
            time.sleep(args.delay)

    if args.dry_run:
        print("\nDry-run de Instagram completado (no se publico nada).")
    else:
        print(f"\nListo: {published} Reel(s) publicados en Instagram. Historial en {history_path}")


if __name__ == "__main__":
    main()
