#!/usr/bin/env python3
"""
upload_tiktok.py - Envia clips de clipper.py a TikTok usando la Content Posting API v2 oficial.

Modos soportados:
  - inbox (DEFAULT): envia el video directo a tus Borradores (Inbox) de TikTok.
    Funciona SIN pasar auditoria de TikTok; te llega notificacion al celular, pegas el caption
    (y musica en tendencia si quieres) y tocas Publicar.
  - direct: publicacion directa (SELF_ONLY sin auditoria, o PUBLIC_TO_EVERYONE si TikTok aprobo tu app).

Requisitos (una sola vez, ver SOCIAL_SETUP.md):
  1. Guardar 'tiktok_config.json' con client_key y client_secret de TikTok for Developers.
  2. Correr './clip.sh tiktok --auth' para autorizar tu cuenta en el navegador.
"""
from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import math
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

from ai_features import resolve_clip_copy

TIKTOK_AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TIKTOK_TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
TIKTOK_INBOX_INIT = "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/"
TIKTOK_DIRECT_INIT = "https://open.tiktokapis.com/v2/post/publish/video/init/"
TIKTOK_STATUS_URL = "https://open.tiktokapis.com/v2/post/publish/status/fetch/"


def _json_req(url: str, payload: dict | None = None, headers: dict | None = None, form_encoded: bool = False, timeout: int = 60) -> dict:
    hdrs = dict(headers or {})
    data = None
    if payload is not None:
        if form_encoded:
            data = urllib.parse.urlencode(payload).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
        else:
            data = json.dumps(payload).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json; charset=UTF-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {body}") from exc


def load_tiktok_config(path: Path) -> dict:
    cfg = {}
    if path.exists():
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    client_key = os.environ.get("TIKTOK_CLIENT_KEY", "").strip() or str(cfg.get("client_key", "")).strip()
    client_secret = os.environ.get("TIKTOK_CLIENT_SECRET", "").strip() or str(cfg.get("client_secret", "")).strip()
    redirect_uri = str(cfg.get("redirect_uri") or "http://127.0.0.1:8766/callback").strip()
    if not client_key or not client_secret:
        sys.exit(
            f"Faltan client_key / client_secret en '{path}'.\n"
            "Configuralos en HavocCut Studio (pestana Publicar -> TikTok) o sigue SOCIAL_SETUP.md."
        )
    return {
        "client_key": client_key,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
    }


def run_oauth_login(cfg: dict, token_path: Path, direct_scope: bool = False) -> dict:
    """Abre el navegador para OAuth2 con PKCE y guarda tiktok_token.json."""
    parsed = urllib.parse.urlparse(cfg["redirect_uri"])
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8766

    state = secrets.token_urlsafe(16)
    code_verifier = secrets.token_urlsafe(48)
    code_challenge = hashlib.sha256(code_verifier.encode("ascii")).hexdigest()

    scopes = "video.upload,video.publish" if direct_scope else "video.upload"
    auth_params = {
        "client_key": cfg["client_key"],
        "response_type": "code",
        "scope": scopes,
        "redirect_uri": cfg["redirect_uri"],
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    url = f"{TIKTOK_AUTH_URL}?{urllib.parse.urlencode(auth_params)}"

    captured: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "code" in qs:
                captured["code"] = qs["code"][0]
                captured["state"] = (qs.get("state") or [""])[0]
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"<h2>TikTok autorizado en HavocCut Studio! Ya puedes cerrar esta pestana.</h2>")
            else:
                captured["error"] = (qs.get("error_description") or qs.get("error") or ["cancelado"])[0]
                self.send_response(400)
                self.end_headers()
                self.wfile.write(f"Error: {captured['error']}".encode("utf-8"))

        def log_message(self, format, *args):
            pass

    server = http.server.HTTPServer((host, port), Handler)
    server.timeout = 180
    print(f"Abriendo autorizacion de TikTok en el navegador (escuchando en {cfg['redirect_uri']})...")
    print(f"Si no se abre solo, entra a:\n  {url}")
    webbrowser.open(url)

    server.handle_request()
    server.server_close()

    if "code" not in captured:
        sys.exit(f"No se pudo completar la autorizacion de TikTok: {captured.get('error', 'sin respuesta')}")

    tok = _json_req(
        TIKTOK_TOKEN_URL,
        payload={
            "client_key": cfg["client_key"],
            "client_secret": cfg["client_secret"],
            "code": captured["code"],
            "grant_type": "authorization_code",
            "redirect_uri": cfg["redirect_uri"],
            "code_verifier": code_verifier,
        },
        form_encoded=True,
    )
    if "access_token" not in tok:
        sys.exit(f"TikTok no devolvio access_token: {tok}")

    tok["obtained_at"] = int(time.time())
    token_path.write_text(json.dumps(tok, indent=2), encoding="utf-8")
    print(f"Token de TikTok guardado en {token_path}")
    return tok


def get_valid_access_token(cfg: dict, token_path: Path, direct_scope: bool = False) -> str:
    if not token_path.exists():
        tok = run_oauth_login(cfg, token_path, direct_scope=direct_scope)
        return str(tok["access_token"])

    tok = json.loads(token_path.read_text(encoding="utf-8"))
    obtained = int(tok.get("obtained_at", 0))
    expires_in = int(tok.get("expires_in", 3600))
    if time.time() < obtained + expires_in - 120:
        return str(tok["access_token"])

    refresh = tok.get("refresh_token")
    if refresh:
        try:
            new_tok = _json_req(
                TIKTOK_TOKEN_URL,
                payload={
                    "client_key": cfg["client_key"],
                    "client_secret": cfg["client_secret"],
                    "grant_type": "refresh_token",
                    "refresh_token": refresh,
                },
                form_encoded=True,
            )
            if "access_token" in new_tok:
                new_tok["obtained_at"] = int(time.time())
                token_path.write_text(json.dumps(new_tok, indent=2), encoding="utf-8")
                return str(new_tok["access_token"])
        except Exception:
            pass

    tok = run_oauth_login(cfg, token_path, direct_scope=direct_scope)
    return str(tok["access_token"])


def build_tiktok_caption(m: dict, game: str) -> str:
    copy = resolve_clip_copy(m, game)
    tags = copy["hashtags"].strip()
    if "#fyp" not in tags.lower():
        tags = (tags + " #fyp").strip()
    parts = [copy["titulo"].strip(), copy["descripcion"].strip(), tags]
    return "\n\n".join(p for p in parts if p)[:2200]


def upload_to_tiktok(access_token: str, file_path: Path, caption: str, mode: str = "inbox", privacy: str = "SELF_ONLY") -> tuple[str, str]:
    raw_bytes = file_path.read_bytes()
    video_size = len(raw_bytes)
    # Regla oficial TikTok: <= 64 MB en 1 chunk; > 64 MB en chunks de 10 MB
    if video_size <= 64 * 1024 * 1024:
        chunk_size = video_size
        total_chunks = 1
    else:
        chunk_size = 10 * 1024 * 1024
        total_chunks = math.ceil(video_size / chunk_size)

    headers = {"Authorization": f"Bearer {access_token}"}
    source_info = {
        "source": "FILE_UPLOAD",
        "video_size": video_size,
        "chunk_size": chunk_size,
        "total_chunk_count": total_chunks,
    }

    if mode == "direct":
        init_url = TIKTOK_DIRECT_INIT
        body = {
            "post_info": {
                "title": caption[:2200],
                "privacy_level": privacy,
                "disable_duet": False,
                "disable_comment": False,
                "disable_stitch": False,
            },
            "source_info": source_info,
        }
    else:
        init_url = TIKTOK_INBOX_INIT
        body = {"source_info": source_info}

    print(f"     1/3 inicializando subida TikTok ({mode})...", flush=True)
    init_res = _json_req(init_url, payload=body, headers=headers)
    err = init_res.get("error") or {}
    if err.get("code") not in (None, "", "ok"):
        raise RuntimeError(f"TikTok init error: {err}")

    data = init_res.get("data") or {}
    publish_id = str(data["publish_id"])
    upload_url = str(data["upload_url"])

    print(f"     2/3 subiendo {video_size / (1024 * 1024):.1f} MB ({total_chunks} chunk(s))...", flush=True)
    for i in range(total_chunks):
        start = i * chunk_size
        end = min(video_size, start + chunk_size)
        chunk = raw_bytes[start:end]
        put_req = urllib.request.Request(
            upload_url,
            data=chunk,
            method="PUT",
            headers={
                "Content-Type": "video/mp4",
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {start}-{end - 1}/{video_size}",
            },
        )
        try:
            with urllib.request.urlopen(put_req, timeout=300) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"Error PUT chunk {i + 1}: HTTP {exc.code} {exc.read().decode('utf-8', errors='replace')}") from exc

    print("     3/3 verificando estado en TikTok...", end="", flush=True)
    final_status = "PROCESSING_UPLOAD"
    for _ in range(30):
        st_res = _json_req(TIKTOK_STATUS_URL, payload={"publish_id": publish_id}, headers=headers)
        st_data = st_res.get("data") or {}
        final_status = str(st_data.get("status", "UNKNOWN"))
        if final_status in ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"):
            print(f" {final_status}!")
            break
        if final_status == "FAILED":
            print()
            raise RuntimeError(f"TikTok fallo al procesar: {st_data.get('fail_reason', st_data)}")
        print(".", end="", flush=True)
        time.sleep(2)
    else:
        print(f" ({final_status})")

    return publish_id, final_status


def main():
    ap = argparse.ArgumentParser(description="Envia clips de clipper.py a TikTok (Borradores Inbox o Direct).")
    ap.add_argument("--json", dest="moments_json", default="clips/moments.json",
                    help="Ruta a moments.json (default: clips/moments.json)")
    ap.add_argument("--history", default=None,
                    help="Historial de enviados (default: <carpeta_json>/subidos_tiktok.json)")
    ap.add_argument("--config", default="tiktok_config.json",
                    help="Credenciales client_key/client_secret (default: tiktok_config.json)")
    ap.add_argument("--token", default="tiktok_token.json",
                    help="Token OAuth guardado (default: tiktok_token.json)")
    ap.add_argument("--mode", choices=["inbox", "direct"], default="inbox",
                    help="inbox = envia a Borradores de TikTok (sin auditoria, default); direct = publicacion directa")
    ap.add_argument("--privacy", choices=["SELF_ONLY", "PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS"], default="SELF_ONLY",
                    help="Privacidad en modo direct (default: SELF_ONLY)")
    ap.add_argument("--limit", type=int, default=5, help="Maximo de clips por corrida (default: 5)")
    ap.add_argument("--game", default="GTA 6", help="Juego para hashtags (default: GTA 6)")
    ap.add_argument("--auth", action="store_true", help="Solo ejecuta el login OAuth en el navegador y guarda token")
    ap.add_argument("--force", action="store_true", help="Permite reenviar clips ya en historial")
    ap.add_argument("--dry-run", action="store_true", help="Simula el envio sin llamar a TikTok")
    args = ap.parse_args()

    cfg_path = Path(args.config)
    tok_path = Path(args.token)

    if args.auth:
        cfg = load_tiktok_config(cfg_path)
        run_oauth_login(cfg, tok_path, direct_scope=(args.mode == "direct"))
        return

    moments_path = Path(args.moments_json)
    if not moments_path.exists():
        sys.exit(f"No existe {moments_path}. Corta primero tus clips con './clip.sh cortar'.")

    moments = json.loads(moments_path.read_text(encoding="utf-8"))
    out_dir = moments_path.parent
    history_path = Path(args.history) if args.history else (out_dir / "subidos_tiktok.json")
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
        print("No hay clips pendientes para TikTok (todos ya estan en subidos_tiktok.json o faltan .mp4).")
        return

    if args.limit > 0:
        queue = queue[: args.limit]

    print(f"Clips en cola para TikTok ({args.mode}): {len(queue)}" + ("  [DRY-RUN]" if args.dry_run else ""))
    access_token = ""
    if not args.dry_run:
        cfg = load_tiktok_config(cfg_path)
        access_token = get_valid_access_token(cfg, tok_path, direct_scope=(args.mode == "direct"))

    sent = 0
    for idx, (m, fp) in enumerate(queue):
        caption = build_tiktok_caption(m, args.game)
        print(f"\n[{idx + 1}/{len(queue)}] {fp.name}  ({fp.stat().st_size / (1024 * 1024):.1f} MB)")
        print(f"     Caption: {caption[:95]}")

        if args.dry_run:
            continue

        try:
            pub_id, status = upload_to_tiktok(access_token, fp, caption, mode=args.mode, privacy=args.privacy)
        except Exception as exc:
            print(f"     ERROR en TikTok ({fp.name}): {exc}", file=sys.stderr)
            continue

        print(f"     OK -> publish_id={pub_id} ({status})")
        history[fp.name] = {
            "publish_id": pub_id,
            "status": status,
            "mode": args.mode,
            "caption": caption,
            "uploaded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        history_path.write_text(json.dumps(history, indent=2, ensure_ascii=False), encoding="utf-8")
        sent += 1
        if idx + 1 < len(queue):
            time.sleep(3)

    if args.dry_run:
        print("\nDry-run de TikTok completado (no se envio nada).")
    else:
        print(f"\nListo: {sent} clip(s) enviados a TikTok ({args.mode}). Historial en {history_path}")
        if args.mode == "inbox" and sent > 0:
            print("Abre la app de TikTok en tu celular -> Bandeja de entrada / Notificaciones del sistema para publicarlos!")


if __name__ == "__main__":
    main()
