#!/usr/bin/env python3
"""
web.py - Interfaz web local (FastAPI + HTMX) Multi-Canal para HavocCut Studio.

Soporta multiples perfiles/canales independientes (ej. HavocCut Gaming EN y
La Casa de Alofoke 3 Reality ES), cada uno con sus propias carpetas de videos,
clips, idioma, presets de deteccion y credenciales de YouTube / Instagram.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import autopilot
import clipper
from ai_features import export_titles, resolve_clip_copy

BASE_DIR = Path(__file__).resolve().parent
BRANDING_DIR = BASE_DIR / "branding"
TEMPLATES_DIR = BASE_DIR / "templates"
PROFILES_FILE = BASE_DIR / "profiles.json"

PY_BIN = str(BASE_DIR / ".venv" / "bin" / "python")
if not Path(PY_BIN).exists():
    PY_BIN = sys.executable

BRANDING_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_PROFILES = {
    "active": "gaming",
    "profiles": {
        "gaming": {
            "id": "gaming",
            "name": "Gaming Channel",
            "preset": "gaming",
            "topic": "GTA 6",
            "default_hashtags": "#Gaming #GamingClips #Shorts #Reels",
            "lang": "en",
            "videos_dir": "videos",
            "clips_dir": "clips",
            "pre": 8,
            "post": 7,
            "framing": "follow",
            "youtube_token": "youtube_token.json",
            "instagram_config": "instagram_config.json",
            "tiktok_config": "tiktok_config.json",
            "tiktok_token": "tiktok_token.json",
        },
        "podcast": {
            "id": "podcast",
            "name": "Podcast & Live Clips",
            "preset": "reality",
            "topic": "Live Show",
            "default_hashtags": "#Podcast #Clips #Viral #Shorts #Reels",
            "lang": "es",
            "videos_dir": "videos_podcast",
            "clips_dir": "clips_podcast",
            "pre": 12,
            "post": 20,
            "framing": "follow",
            "youtube_token": "youtube_token_podcast.json",
            "instagram_config": "instagram_config_podcast.json",
            "tiktok_config": "tiktok_config_podcast.json",
            "tiktok_token": "tiktok_token_podcast.json",
        },
    },
}


def load_profiles_store() -> dict:
    if not PROFILES_FILE.exists():
        PROFILES_FILE.write_text(json.dumps(DEFAULT_PROFILES, indent=2, ensure_ascii=False), encoding="utf-8")
        return json.loads(json.dumps(DEFAULT_PROFILES))
    try:
        data = json.loads(PROFILES_FILE.read_text(encoding="utf-8"))
        if not data.get("profiles"):
            return json.loads(json.dumps(DEFAULT_PROFILES))
        if data.get("active") not in data["profiles"]:
            data["active"] = next(iter(data["profiles"]))
        return data
    except Exception:
        return json.loads(json.dumps(DEFAULT_PROFILES))


def save_profiles_store(data: dict):
    PROFILES_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def get_active_profile() -> dict:
    store = load_profiles_store()
    prof = store["profiles"][store["active"]]
    (BASE_DIR / prof["videos_dir"]).mkdir(parents=True, exist_ok=True)
    (BASE_DIR / prof["clips_dir"]).mkdir(parents=True, exist_ok=True)
    return prof


def get_profile_by_id(pid: str) -> dict:
    store = load_profiles_store()
    if pid not in store["profiles"]:
        raise HTTPException(status_code=404, detail="Perfil no encontrado")
    return store["profiles"][pid]


@asynccontextmanager
async def lifespan(_app: FastAPI):
    autopilot_daemon.start()
    try:
        yield
    finally:
        autopilot_daemon.stop()


app = FastAPI(title="HavocCut Studio", lifespan=lifespan)
app.mount("/media/branding", StaticFiles(directory=str(BRANDING_DIR)), name="branding_media")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

_DURATION_CACHE: dict[tuple[str, int], float] = {}


def cached_duration(path: Path) -> float:
    try:
        st = path.stat()
        key = (str(path), st.st_size)
        if key not in _DURATION_CACHE:
            _DURATION_CACHE[key] = clipper.probe_duration(path)
        return _DURATION_CACHE[key]
    except Exception:
        return 0.0


def fmt_mmss(sec: float) -> str:
    sec = max(0.0, float(sec))
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m{s:02d}s" if h else f"{m:02d}m{s:02d}s"


templates.env.filters["fmt_time"] = fmt_mmss


@app.get("/media/profile/{pid}/{rel_path:path}")
def serve_profile_media(pid: str, rel_path: str):
    prof = get_profile_by_id(pid)
    root = (BASE_DIR / prof["clips_dir"]).resolve()
    target = (root / rel_path).resolve()
    if not str(target).startswith(str(root)) or not target.is_file():
        raise HTTPException(status_code=404, detail="Archivo no encontrado")
    return FileResponse(target)


def _ensure_thumb(src: Path, dest: Path, seek_sec: float, scale_expr: str) -> Path | None:
    if dest.exists() and dest.stat().st_size > 1000:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-v", "error", "-y",
        "-ss", f"{max(0.0, seek_sec):.2f}", "-i", str(src),
        "-frames:v", "1", "-vf", scale_expr, "-q:v", "4", str(dest),
    ]
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode == 0 and dest.exists() and dest.stat().st_size > 500:
        return dest
    # Reintento en t=0 por si el video es muy corto
    cmd[5] = "0.00"
    subprocess.run(cmd, capture_output=True)
    return dest if dest.exists() and dest.stat().st_size > 500 else None


@app.get("/media/thumb-video/{pid}/{filename}")
def serve_video_thumb(pid: str, filename: str):
    prof = get_profile_by_id(pid)
    vroot = (BASE_DIR / prof["videos_dir"]).resolve()
    src = (vroot / filename).resolve()
    if not str(src).startswith(str(vroot)) or not src.is_file():
        raise HTTPException(status_code=404, detail="Video no encontrado")
    st = src.stat()
    tdir = BASE_DIR / prof["clips_dir"] / ".cache" / "thumbs"
    dest = tdir / f"vid_{src.stem}_{st.st_size}.jpg"
    dur = cached_duration(src)
    seek = min(45.0, max(2.0, dur * 0.08)) if dur > 0 else 5.0
    thumb = _ensure_thumb(src, dest, seek, "scale=480:270:force_original_aspect_ratio=increase,crop=480:270")
    if not thumb:
        raise HTTPException(status_code=404, detail="No se pudo generar miniatura")
    return FileResponse(thumb, media_type="image/jpeg")


@app.get("/media/thumb-clip/{pid}/{clip_name}")
def serve_clip_thumb(pid: str, clip_name: str, seek: float = 1.6):
    prof = get_profile_by_id(pid)
    croot = (BASE_DIR / prof["clips_dir"]).resolve()
    src = (croot / clip_name).resolve()
    if not str(src).startswith(str(croot)) or not src.is_file():
        raise HTTPException(status_code=404, detail="Clip no encontrado")
    st = src.stat()
    tdir = croot / ".cache" / "thumbs"
    dest = tdir / f"clip_{src.stem}_{int(st.st_mtime)}.jpg"
    thumb = _ensure_thumb(src, dest, seek, "scale=320:-2")
    if not thumb:
        raise HTTPException(status_code=404, detail="No se pudo generar miniatura")
    return FileResponse(thumb, media_type="image/jpeg")


# ---------------------------------------------------------------------------
# Background Job Manager
# ---------------------------------------------------------------------------

class JobManager:
    def __init__(self):
        self._lock = threading.Lock()
        self.running: bool = False
        self.name: str = ""
        self.cmd_str: str = ""
        self.status: str = "idle"
        self.started_at: float = 0.0
        self.ended_at: float = 0.0
        self.lines: deque[str] = deque(maxlen=250)
        self.proc: Optional[subprocess.Popen] = None
        self.completed_seq: int = 0
        self._on_any_finish: Optional[Callable[[str], None]] = None

    def start(
        self,
        name: str,
        cmd: list[str],
        on_done: Optional[Callable[[bool], None]] = None,
    ) -> tuple[bool, str]:
        with self._lock:
            if self.running:
                return False, f"Ya hay una tarea corriendo: {self.name}"
            self.running = True
            self.name = name
            self.cmd_str = " ".join(cmd)
            self.status = "running"
            self.started_at = time.time()
            self.ended_at = 0.0
            self.lines.clear()
            self.lines.append(f"$ {self.cmd_str}")

        t = threading.Thread(target=self._run, args=(cmd, on_done), daemon=True)
        t.start()
        return True, "Iniciado"

    def _run(self, cmd: list[str], on_done: Optional[Callable[[bool], None]] = None):
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        final_status = "error"
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(BASE_DIR),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
                start_new_session=True,
            )
            with self._lock:
                self.proc = proc

            buf = ""
            assert proc.stdout is not None
            while True:
                ch = proc.stdout.read(1)
                if not ch:
                    break
                if ch in ("\n", "\r"):
                    line = buf.strip()
                    buf = ""
                    if not line:
                        continue
                    with self._lock:
                        if ch == "\r" and self.lines and (
                            "analizando bloques:" in line
                            or "Whisper:" in line
                            or "subiendo..." in line
                        ):
                            if self.lines[-1].startswith(line.split(":")[0]):
                                self.lines[-1] = line
                            else:
                                self.lines.append(line)
                        else:
                            self.lines.append(line)
                else:
                    buf += ch
            if buf.strip():
                with self._lock:
                    self.lines.append(buf.strip())

            code = proc.wait()
            with self._lock:
                if self.status != "cancelled":
                    self.status = "ok" if code == 0 else "error"
                    self.lines.append(
                        f"--- Finalizado OK (codigo {code}) ---"
                        if code == 0
                        else f"--- Termino con error (codigo {code}) ---"
                    )
                final_status = self.status
        except Exception as exc:
            with self._lock:
                self.status = "error"
                self.lines.append(f"ERROR: {exc}")
                final_status = "error"
        finally:
            with self._lock:
                self.running = False
                self.proc = None
                self.ended_at = time.time()
                self.completed_seq += 1
                any_cb = self._on_any_finish
            if on_done is not None:
                try:
                    on_done(final_status == "ok")
                except Exception:
                    pass
            if any_cb is not None:
                try:
                    any_cb(final_status)
                except Exception:
                    pass

    def cancel(self):
        with self._lock:
            proc = self.proc
            if proc and self.running:
                self.status = "cancelled"
                self.lines.append("--- Cancelado por el usuario ---")
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                # Si algun subproceso (ej. ffmpeg) tarda, forzar SIGKILL tras 1.5s
                def _force_kill(p):
                    time.sleep(1.5)
                    if p.poll() is None:
                        try:
                            os.killpg(os.getpgid(p.pid), signal.SIGKILL)
                        except Exception:
                            try:
                                p.kill()
                            except Exception:
                                pass
                threading.Thread(target=_force_kill, args=(proc,), daemon=True).start()

    def snapshot(self) -> dict:
        with self._lock:
            elapsed = (
                time.time() - self.started_at
                if self.running
                else (self.ended_at - self.started_at if self.ended_at else 0.0)
            )
            return {
                "running": self.running,
                "name": self.name,
                "status": self.status,
                "elapsed": int(max(0.0, elapsed)),
                "logs": "\n".join(self.lines),
                "completed_seq": self.completed_seq,
            }


jobs = JobManager()


class AutopilotDaemon:
    """Revisa periodicamente (y al terminar tareas) las colas de los perfiles con Auto-Piloto activo."""

    def __init__(self, poll_sec: float = 60.0):
        self.poll_sec = poll_sec
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._cooldown_until: dict[tuple[str, str], float] = {}

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        jobs._on_any_finish = self._on_job_finish
        self._thread = threading.Thread(target=self._loop, daemon=True, name="autopilot-daemon")
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def wake(self):
        self._wake.set()

    def _on_job_finish(self, status: str):
        if status == "ok":
            # Esperar 2s para que el filesystem termine de escribir y re-evaluar colas
            def _delayed():
                time.sleep(2.0)
                self._wake.set()
            threading.Thread(target=_delayed, daemon=True).start()

    def _in_cooldown(self, pid: str, platform: str) -> bool:
        return time.time() < self._cooldown_until.get((pid, platform), 0.0)

    def _set_cooldown(self, pid: str, platform: str, seconds: float):
        self._cooldown_until[(pid, platform)] = time.time() + seconds

    def dispatch_for_profile(
        self,
        prof: dict,
        force_batch: bool = False,
        dry_run: bool = False,
        platform_filter: str = "auto",
    ) -> tuple[bool, str]:
        """Despacha la siguiente accion lista (YouTube lote o Instagram 1 Reel) via JobManager."""
        if jobs.running:
            return False, f"Hay una tarea en curso: {jobs.name}"

        ev = autopilot.evaluate_profile(BASE_DIR, prof, force_batch=force_batch)
        pid = prof["id"]

        # 1. Prioridad: lote programado de YouTube
        if platform_filter in ("auto", "youtube") and ev["yt_ready"]:
            if force_batch or dry_run or not self._in_cooldown(pid, "youtube"):
                n_clips = ev["yt_batch_count"]
                cmd = autopilot.build_youtube_command(BASE_DIR, PY_BIN, prof, limit=n_clips, dry_run=dry_run)
                tag = "[DRY-RUN] " if dry_run else ""
                label = f"{tag}[Auto-Piloto · {prof['name']}] YouTube ({n_clips} clips desde {ev['yt_next_slot_local']})"

                def _done_yt(ok: bool):
                    if not dry_run:
                        autopilot.record_autopilot_event(
                            BASE_DIR, prof, "youtube", "schedule_batch", ok,
                            f"{'Programado' if ok else 'Error al programar'} lote de {n_clips} clip(s) desde {ev['yt_next_slot_local']}",
                        )
                        if not ok:
                            self._set_cooldown(pid, "youtube", 600.0)

                return jobs.start(label, cmd, on_done=_done_yt)

        # 2. Instagram Reels espaciado (1 Reel por ciclo)
        if platform_filter in ("auto", "instagram") and ev["ig_ready"]:
            if force_batch or dry_run or not self._in_cooldown(pid, "instagram"):
                cmd = autopilot.build_instagram_command(BASE_DIR, PY_BIN, prof, limit=1, dry_run=dry_run)
                tag = "[DRY-RUN] " if dry_run else ""
                label = f"{tag}[Auto-Piloto · {prof['name']}] Instagram Reel (1 clip espaciado)"

                def _done_ig(ok: bool):
                    if not dry_run:
                        autopilot.record_autopilot_event(
                            BASE_DIR, prof, "instagram", "publish_reel", ok,
                            "1 Reel publicado automaticamente" if ok else "Error al publicar Reel en Instagram",
                        )
                        if not ok:
                            self._set_cooldown(pid, "instagram", 600.0)

                return jobs.start(label, cmd, on_done=_done_ig)

        return False, f"Sin accion lista — YT: {ev['yt_reason']} | IG: {ev['ig_reason']}"

    def _loop(self):
        # Breve pausa inicial al levantar el servidor
        self._wake.wait(timeout=5.0)
        while not self._stop.is_set():
            self._wake.clear()
            try:
                if not jobs.running:
                    store = load_profiles_store()
                    for prof in store.get("profiles", {}).values():
                        cfg = autopilot.get_autopilot_config(prof)
                        if not cfg["enabled"]:
                            continue
                        started, _ = self.dispatch_for_profile(prof, force_batch=False, dry_run=False)
                        if started:
                            break
            except Exception:
                pass
            self._wake.wait(timeout=self.poll_sec)


autopilot_daemon = AutopilotDaemon(poll_sec=60.0)


# ---------------------------------------------------------------------------
# Helpers de datos por perfil
# ---------------------------------------------------------------------------

def load_json_file(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def load_moments(prof: dict) -> list[dict]:
    p = BASE_DIR / prof["clips_dir"] / "moments.json"
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []


def save_moments(prof: dict, moments: list[dict]):
    cdir = BASE_DIR / prof["clips_dir"]
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / "moments.json").write_text(
        json.dumps(moments, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    if moments:
        export_titles(moments, cdir, game=prof["topic"], copy_lang=prof.get("lang", "en"))


def load_uploaded(prof: dict, filename: str = "subidos.json") -> dict:
    return load_json_file(BASE_DIR / prof["clips_dir"] / filename)


def load_candidates_payload(prof: dict) -> dict:
    return load_json_file(BASE_DIR / prof["clips_dir"] / "candidates" / "candidates.json")


def list_videos_info(prof: dict) -> list[dict]:
    vdir = BASE_DIR / prof["videos_dir"]
    cdir = BASE_DIR / prof["clips_dir"]
    vdir.mkdir(parents=True, exist_ok=True)
    items = []
    for p in sorted(vdir.iterdir()):
        if not p.is_file() or p.suffix.lower() not in clipper.VIDEO_EXTS:
            continue
        dur = cached_duration(p)
        prog = clipper.load_video_progress(p, cdir)
        pct = min(100, int(round((prog["last_end"] / dur) * 100))) if dur > 0 else 0
        items.append({
            "name": p.name,
            "rel_path": f"{prof['videos_dir']}/{p.name}",
            "thumb_url": f"/media/thumb-video/{prof['id']}/{p.name}",
            "size_mb": round(p.stat().st_size / (1024 * 1024), 1),
            "duration": dur,
            "last_end": prog["last_end"],
            "last_n": prog["last_n"],
            "next_n": prog["last_n"] + 1,
            "pct": pct,
            "n_ranges": len(prog["ranges"]),
        })
    return items


def build_clips_view(prof: dict) -> list[dict]:
    cdir = BASE_DIR / prof["clips_dir"]
    moments = load_moments(prof)
    uploaded = load_uploaded(prof, "subidos.json")
    out = []
    for idx, m in enumerate(moments):
        copy = resolve_clip_copy(m, prof["topic"], copy_lang=prof.get("lang", "en"))
        clip_name = m.get("clip") or ""
        if not clip_name and m.get("video"):
            stem = Path(m["video"]).stem
            n = int(m.get("n") or (idx + 1))
            clip_name = f"{stem}_clip{n:02d}_{clipper.fmt_time(m['start'])}_9x16.mp4"
        fp = cdir / clip_name if clip_name else None
        exists = bool(fp and fp.exists() and fp.stat().st_size > 0)
        up_info = uploaded.get(clip_name)
        out.append({
            "idx": idx,
            "n": int(m.get("n") or (idx + 1)),
            "video": m.get("video", ""),
            "clip": clip_name,
            "exists": exists,
            "size_mb": round(fp.stat().st_size / (1024 * 1024), 1) if exists and fp else 0.0,
            "media_url": f"/media/profile/{prof['id']}/{clip_name}?v={int(fp.stat().st_mtime)}" if exists and fp else "",
            "thumb_url": f"/media/thumb-clip/{prof['id']}/{clip_name}?v={int(fp.stat().st_mtime)}" if exists and fp else "",
            "start": float(m.get("start", 0)),
            "end": float(m.get("end", 0)),
            "peak": float(m.get("peak", 0)),
            "dur": round(float(m.get("end", 0)) - float(m.get("start", 0)), 1),
            "scene": m.get("scene", "gameplay"),
            "framing": m.get("framing", prof.get("framing", "follow")),
            "score": m.get("score", 0),
            "vision_score": (m.get("vision") or {}).get("score"),
            "whisper_text": ((m.get("whisper") or {}).get("text") or "").strip(),
            "hook": copy["hook"],
            "titulo": copy["titulo"],
            "descripcion": copy["descripcion"],
            "hashtags": copy["hashtags"],
            "uploaded": up_info,
        })
    return out


# ---------------------------------------------------------------------------
# Perfiles: cambiar / crear
# ---------------------------------------------------------------------------

@app.post("/profiles/switch")
def switch_profile(profile_id: str = Form(...)):
    store = load_profiles_store()
    if profile_id in store["profiles"]:
        store["active"] = profile_id
        save_profiles_store(store)
    return RedirectResponse(url="/", status_code=303)


@app.post("/profiles/create")
def create_profile(
    name: str = Form(...),
    preset: str = Form("reality"),
    topic: str = Form(""),
    lang: str = Form("es"),
):
    store = load_profiles_store()
    slug = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_") or f"canal_{len(store['profiles']) + 1}"
    if slug in store["profiles"]:
        slug = f"{slug}_{len(store['profiles']) + 1}"
    is_reality = preset in ("reality", "podcast")
    store["profiles"][slug] = {
        "id": slug,
        "name": name.strip(),
        "preset": preset,
        "topic": topic.strip() or name.strip(),
        "lang": lang,
        "videos_dir": f"videos_{slug}",
        "clips_dir": f"clips_{slug}",
        "pre": 12 if is_reality else 8,
        "post": 20 if is_reality else 7,
        "framing": "follow",
        "youtube_token": f"youtube_token_{slug}.json",
        "instagram_config": f"instagram_config_{slug}.json",
        "tiktok_config": f"tiktok_config_{slug}.json",
        "tiktok_token": f"tiktok_token_{slug}.json",
    }
    store["active"] = slug
    save_profiles_store(store)
    (BASE_DIR / f"videos_{slug}").mkdir(parents=True, exist_ok=True)
    (BASE_DIR / f"clips_{slug}").mkdir(parents=True, exist_ok=True)
    return RedirectResponse(url="/", status_code=303)


# ---------------------------------------------------------------------------
# Pagina principal y Partials HTMX
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def index(request: Request, tab: str = "videos"):
    store = load_profiles_store()
    prof = get_active_profile()
    logo_file = f"{prof['id']}_logo_98x98.png"
    if not (BRANDING_DIR / logo_file).exists():
        logo_file = "havoccut_logo_98x98.png"
    has_logo = (BRANDING_DIR / logo_file).exists()
    ap_cfg = autopilot.get_autopilot_config(prof)
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "active_tab": tab,
            "has_logo": has_logo,
            "logo_url": f"/media/branding/{logo_file}",
            "profile": prof,
            "ap_enabled": ap_cfg["enabled"],
            "all_profiles": list(store["profiles"].values()),
            "job": jobs.snapshot(),
            "counts": {
                "videos": len(list_videos_info(prof)),
                "candidates": len(load_candidates_payload(prof).get("candidates", [])),
                "clips": len(load_moments(prof)),
                "uploaded": len(load_uploaded(prof, "subidos.json")) + len(load_uploaded(prof, "subidos_instagram.json")),
            },
        },
    )


@app.get("/partials/job", response_class=HTMLResponse)
def partial_job(request: Request, seq: int = -1):
    snap = jobs.snapshot()
    resp = templates.TemplateResponse(request, "partials/job_bar.html", {"job": snap})
    if seq >= 0 and not snap["running"] and snap["completed_seq"] > seq:
        resp.headers["HX-Trigger"] = "jobFinished"
    return resp


@app.get("/partials/videos", response_class=HTMLResponse)
def partial_videos(request: Request):
    prof = get_active_profile()
    return templates.TemplateResponse(
        request,
        "partials/videos.html",
        {"videos": list_videos_info(prof), "profile": prof},
    )


@app.get("/partials/candidates", response_class=HTMLResponse)
def partial_candidates(request: Request):
    prof = get_active_profile()
    cdir = BASE_DIR / prof["clips_dir"]
    payload = load_candidates_payload(prof)
    grids = []
    for g in payload.get("grids", []):
        gp = BASE_DIR / g
        if gp.exists():
            rel = gp.relative_to(cdir).as_posix()
            grids.append({
                "name": gp.name,
                "url": f"/media/profile/{prof['id']}/{rel}?v={int(gp.stat().st_mtime)}",
            })
    cands = []
    for c in payload.get("candidates", []):
        copy = resolve_clip_copy(c, payload.get("game", prof["topic"]), copy_lang=prof.get("lang", "en"))
        cands.append({
            "id": c.get("candidate_id"),
            "start": float(c.get("start", 0)),
            "end": float(c.get("end", 0)),
            "peak": float(c.get("peak", 0)),
            "score": c.get("score", 0),
            "scene": c.get("scene", "gameplay"),
            "whisper_score": (c.get("whisper") or {}).get("score", 0),
            "whisper_text": ((c.get("whisper") or {}).get("text") or "").strip(),
            "hook": copy["hook"],
            "titulo": copy["titulo"],
            "descripcion": copy["descripcion"],
            "hashtags": copy["hashtags"],
        })
    return templates.TemplateResponse(
        request,
        "partials/candidates.html",
        {
            "profile": prof,
            "payload": payload,
            "grids": grids,
            "candidates": cands,
            "next_n": payload.get("next_n", 1),
            "target_top": payload.get("target_top", 5),
        },
    )


@app.get("/partials/clips", response_class=HTMLResponse)
def partial_clips(request: Request):
    prof = get_active_profile()
    return templates.TemplateResponse(
        request,
        "partials/clips.html",
        {"clips": build_clips_view(prof), "profile": prof},
    )


@app.get("/partials/youtube", response_class=HTMLResponse)
def partial_youtube(request: Request):
    prof = get_active_profile()
    clips = build_clips_view(prof)
    yt_up = load_uploaded(prof, "subidos.json")
    ig_up = load_uploaded(prof, "subidos_instagram.json")
    tt_up = load_uploaded(prof, "subidos_tiktok.json")

    pending_yt = [c for c in clips if c["exists"] and c["clip"] not in yt_up]
    pending_ig = [c for c in clips if c["exists"] and c["clip"] not in ig_up]
    pending_tt = [c for c in clips if c["exists"] and c["clip"] not in tt_up]

    cdir = BASE_DIR / prof["clips_dir"]

    def _thumb_for_uploaded(clip_name: str, video_id: str | None = None) -> str:
        fp = cdir / clip_name
        if fp.exists() and fp.stat().st_size > 0:
            return f"/media/thumb-clip/{prof['id']}/{clip_name}?v={int(fp.stat().st_mtime)}"
        if video_id:
            return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
        return ""

    yt_rows = sorted(
        [{"clip": k, "thumb_url": _thumb_for_uploaded(k, v.get("video_id")), **v} for k, v in yt_up.items()],
        key=lambda r: r.get("uploaded_at", ""),
        reverse=True,
    )
    ig_rows = sorted(
        [{"clip": k, "thumb_url": _thumb_for_uploaded(k), **v} for k, v in ig_up.items()],
        key=lambda r: r.get("uploaded_at", ""),
        reverse=True,
    )
    tt_rows = sorted(
        [{"clip": k, "thumb_url": _thumb_for_uploaded(k), **v} for k, v in tt_up.items()],
        key=lambda r: r.get("uploaded_at", ""),
        reverse=True,
    )

    ig_cfg = load_json_file(BASE_DIR / prof["instagram_config"])
    tt_cfg = load_json_file(BASE_DIR / prof["tiktok_config"])
    ap = autopilot.evaluate_profile(BASE_DIR, prof)

    tomorrow_9 = (datetime.now() + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    default_sched = ap["yt_next_slot_input"] or tomorrow_9.strftime("%Y-%m-%dT%H:%M")
    return templates.TemplateResponse(
        request,
        "partials/youtube.html",
        {
            "profile": prof,
            "ap": ap,
            "has_secret": (BASE_DIR / "client_secret.json").exists(),
            "has_token": (BASE_DIR / prof["youtube_token"]).exists(),
            "has_ig_cfg": bool(ig_cfg.get("ig_user_id") and ig_cfg.get("access_token")),
            "ig_user_id": ig_cfg.get("ig_user_id", ""),
            "has_tt_cfg": bool(tt_cfg.get("client_key") and tt_cfg.get("client_secret")),
            "tt_client_key": tt_cfg.get("client_key", ""),
            "has_tt_token": (BASE_DIR / prof["tiktok_token"]).exists(),
            "pending": pending_yt,
            "pending_ig": pending_ig,
            "pending_tt": pending_tt,
            "uploaded_rows": yt_rows,
            "ig_rows": ig_rows,
            "tt_rows": tt_rows,
            "default_schedule": default_sched,
        },
    )


# ---------------------------------------------------------------------------
# Acciones HTMX (todas usan el perfil activo)
# ---------------------------------------------------------------------------

def _job_response(request: Request, msg: str = "", ok: bool = True) -> HTMLResponse:
    snap = jobs.snapshot()
    return templates.TemplateResponse(
        request,
        "partials/job_bar.html",
        {"job": snap, "flash": msg, "flash_ok": ok},
    )


@app.post("/jobs/cancel", response_class=HTMLResponse)
def cancel_job(request: Request):
    jobs.cancel()
    return _job_response(request, "Tarea cancelada", ok=False)


@app.post("/actions/download", response_class=HTMLResponse)
def action_download(
    request: Request,
    url: str = Form(...),
    duration: str = Form(""),
    part: str = Form(""),
    live_minutes: str = Form(""),
    live_from_start: Optional[str] = Form(None),
    max_height: str = Form("1080"),
):
    prof = get_active_profile()
    cmd = [
        PY_BIN, str(BASE_DIR / "download.py"), url.strip(),
        "--out", prof["videos_dir"],
        "--max-height", max_height,
    ]
    if live_minutes.strip():
        cmd += ["--live-minutes", live_minutes.strip()]
        label = f"[{prof['name']}] Capturando directo en vivo ({live_minutes.strip()} min)"
    else:
        if live_from_start:
            cmd.append("--live-from-start")
        if duration.strip():
            cmd += ["--duration", duration.strip()]
        if part.strip():
            cmd += ["--part", part.strip()]
        label = f"[{prof['name']}] Descargando video de YouTube"
    ok, msg = jobs.start(label, cmd)
    return _job_response(request, msg, ok=ok)


@app.post("/actions/live-watch", response_class=HTMLResponse)
def action_live_watch(
    request: Request,
    url: str = Form(...),
    game: str = Form(""),
    hashtags: str = Form(""),
    preset: str = Form(""),
    source_mode: str = Form("dvr"),
    ago_start: str = Form(""),
    ago_end: str = Form(""),
    start_min: float = Form(0.0),
    block_min: float = Form(60.0),
    max_blocks: int = Form(0),
    max_clips: int = Form(3),
    min_score: float = Form(2.6),
    min_whisper: float = Form(1.5),
    framing: str = Form("follow"),
):
    prof = get_active_profile()
    topic = game.strip() or prof["topic"]
    use_preset = preset.strip() or prof.get("preset", "reality")
    use_tags = hashtags.strip() or prof.get("default_hashtags", "")
    cmd = [
        PY_BIN, str(BASE_DIR / "live_watch.py"), url.strip(),
        "--out", prof["clips_dir"],
        "--game", topic,
        "--preset", use_preset,
        "--lang", prof.get("lang", "es"),
        "--source-mode", source_mode,
        "--start-min", str(max(0.0, start_min)),
        "--block-min", str(max(1.0, block_min)),
        "--max-blocks", str(max(0, max_blocks)),
        "--max-clips", str(max(1, max_clips)),
        "--min-score", str(min_score),
        "--min-whisper", str(min_whisper),
        "--pre", str(prof.get("pre", 12)),
        "--post", str(prof.get("post", 20)),
        "--framing", framing,
    ]
    if use_tags:
        cmd += ["--hashtags", use_tags]
    if ago_start.strip():
        cmd.append(f"--ago-start={ago_start.strip().lstrip('-')}")
    if ago_end.strip():
        cmd.append(f"--ago-end={ago_end.strip().lstrip('-')}")
    label = f"[{prof['name']}] Escaneo Directo ({ago_start.strip() or source_mode.upper()})"
    ok, msg = jobs.start(label, cmd)
    return _job_response(request, msg, ok=ok)


@app.post("/actions/analyze", response_class=HTMLResponse)
def action_analyze(
    request: Request,
    video: str = Form(...),
    mode: str = Form("continue"),
    top: int = Form(5),
    window: float = Form(15.0),
    game: str = Form(""),
    preset: str = Form(""),
    pre: float = Form(8.0),
    post: float = Form(7.0),
    lang: str = Form(""),
    after: str = Form(""),
):
    prof = get_active_profile()
    topic = game.strip() or prof["topic"]
    use_preset = preset.strip() or prof.get("preset", "gaming")
    use_lang = lang.strip() or prof.get("lang", "en")

    cmd = [
        PY_BIN, str(BASE_DIR / "clipper.py"), video,
        "--top", str(max(1, top)),
        "--pool", "2",
        "--pre", str(pre),
        "--post", str(post),
        "--preset", use_preset,
        "--copy-lang", use_lang,
        "--whisper",
        "--lang", use_lang,
        "--game", topic,
        "--out", prof["clips_dir"],
    ]
    if mode == "continue":
        cmd += ["--continue", "--vision", "--vision-provider", "agent"]
        if window > 0:
            cmd += ["--window", str(window)]
        label = f"[{prof['name']}] Siguiendo {Path(video).name} (+{int(window)} min)"
    elif mode == "fast":
        if after.strip():
            cmd += ["--after", after.strip()]
        else:
            cmd += ["--continue"]
            if window > 0:
                cmd += ["--window", str(window)]
        cmd += ["--framing", prof.get("framing", "follow"), "--subs", "--title"]
        label = f"[{prof['name']}] Modo rapido en {Path(video).name}"
    else:
        cmd += ["--vision", "--vision-provider", "agent"]
        if after.strip():
            cmd += ["--after", after.strip()]
        if window > 0:
            cmd += ["--window", str(window)]
        label = f"[{prof['name']}] Analizando {Path(video).name}"

    ok, msg = jobs.start(label, cmd)
    return _job_response(request, msg, ok=ok)


@app.post("/actions/select-candidates", response_class=HTMLResponse)
async def action_select_candidates(request: Request):
    prof = get_active_profile()
    form = await request.form()
    selected_ids = {int(x) for x in form.getlist("pick")}
    payload = load_candidates_payload(prof)
    cands = payload.get("candidates", [])
    next_n = int(payload.get("next_n", 1))

    if not selected_ids:
        return HTMLResponse('<div class="toast err">Selecciona al menos 1 candidato antes de guardar.</div>')

    chosen = []
    for c in cands:
        cid = int(c.get("candidate_id", 0))
        if cid not in selected_ids:
            continue
        item = dict(c)
        item["vision"] = {
            "score": float(c.get("vision", {}).get("score", 8.5)),
            "hook": str(form.get(f"hook_{cid}", "")).strip(),
            "titulo": str(form.get(f"titulo_{cid}", "")).strip(),
            "descripcion": str(form.get(f"descripcion_{cid}", "")).strip(),
            "hashtags": str(form.get(f"hashtags_{cid}", "")).strip(),
            "razon": f"Selected in {prof['name']} Studio",
        }
        chosen.append(item)

    chosen.sort(key=lambda m: m["start"])
    for idx, m in enumerate(chosen):
        m["n"] = next_n + idx
        m.pop("clip", None)
        m.pop("file", None)

    save_moments(prof, chosen)
    resp = HTMLResponse(
        f'<div class="toast ok">Guardados {len(chosen)} clips (#{next_n:02d}-#{next_n + len(chosen) - 1:02d}) en <code>{prof["clips_dir"]}/moments.json</code>.</div>'
    )
    resp.headers["HX-Trigger"] = "jobFinished"
    return resp


@app.post("/actions/moments/{idx}", response_class=HTMLResponse)
def action_save_moment(
    idx: int,
    hook: str = Form(""),
    titulo: str = Form(""),
    descripcion: str = Form(""),
    hashtags: str = Form(""),
    start: float = Form(...),
    end: float = Form(...),
    framing: str = Form("follow"),
):
    prof = get_active_profile()
    moments = load_moments(prof)
    if not (0 <= idx < len(moments)):
        return HTMLResponse('<span class="toast err">Clip no encontrado</span>')
    m = moments[idx]
    m["start"] = round(float(start), 2)
    m["end"] = round(max(float(start) + 3.0, float(end)), 2)
    m["framing"] = framing
    vis = m.setdefault("vision", {})
    vis["hook"] = hook.strip()
    vis["titulo"] = titulo.strip()
    vis["descripcion"] = descripcion.strip()
    vis["hashtags"] = hashtags.strip()
    save_moments(prof, moments)
    return HTMLResponse('<span class="badge ok">Guardado ✓</span>')


@app.delete("/actions/moments/{idx}", response_class=HTMLResponse)
def action_delete_moment(request: Request, idx: int):
    prof = get_active_profile()
    moments = load_moments(prof)
    if 0 <= idx < len(moments):
        moments.pop(idx)
        save_moments(prof, moments)
    return partial_clips(request)


@app.post("/actions/render", response_class=HTMLResponse)
def action_render(
    request: Request,
    framing: str = Form("follow"),
    subs: Optional[str] = Form(None),
    title: Optional[str] = Form(None),
    title_sec: str = Form("3.5"),
    title_style: str = Form("box"),
    subs_words: str = Form("3"),
    resume: Optional[str] = Form(None),
):
    prof = get_active_profile()
    cmd = [
        PY_BIN, str(BASE_DIR / "clipper.py"),
        "--from-json", f"{prof['clips_dir']}/moments.json",
        "--framing", framing,
        "--subs-words", subs_words,
        "--title-sec", title_sec,
        "--title-style", title_style,
        "--lang", prof.get("lang", "en"),
        "--copy-lang", prof.get("lang", "en"),
        "--game", prof["topic"],
        "--out", prof["clips_dir"],
    ]
    if subs:
        cmd.append("--subs")
    if title:
        cmd.append("--title")
    if resume:
        cmd.append("--resume")
    ok, msg = jobs.start(f"[{prof['name']}] Cortando clips (YOLO + subtitulos + gancho)", cmd)
    return _job_response(request, msg, ok=ok)


@app.post("/actions/upload", response_class=HTMLResponse)
def action_upload(
    request: Request,
    mode: str = Form("schedule"),
    schedule_at: str = Form(""),
    every: str = Form("4h"),
    privacy: str = Form("public"),
    limit: int = Form(10),
    dry_run: Optional[str] = Form(None),
):
    prof = get_active_profile()
    ap_cfg = autopilot.get_autopilot_config(prof)
    cmd = [
        PY_BIN, str(BASE_DIR / "upload.py"),
        "--json", f"{prof['clips_dir']}/moments.json",
        "--token", prof["youtube_token"],
        "--game", prof["topic"],
        "--lang", prof.get("lang", "en"),
        "--category", str(ap_cfg["yt_category"]),
        "--limit", str(max(1, limit)),
    ]
    if mode == "auto_slot":
        cmd += ["--auto-slot", "--every", every.strip() or ap_cfg["yt_every"]]
        if ap_cfg["quiet_start"] and ap_cfg["quiet_end"]:
            cmd += ["--quiet-hours", f"{ap_cfg['quiet_start']}-{ap_cfg['quiet_end']}"]
        label = f"[{prof['name']}] Programando en YouTube (auto-slot cada {every})"
    elif mode == "schedule" and schedule_at.strip():
        when = schedule_at.strip().replace("T", " ")
        cmd += ["--schedule", when, "--every", every.strip() or "4h"]
        if ap_cfg["quiet_start"] and ap_cfg["quiet_end"]:
            cmd += ["--quiet-hours", f"{ap_cfg['quiet_start']}-{ap_cfg['quiet_end']}"]
        label = f"[{prof['name']}] Programando en YouTube ({when}, cada {every})"
    else:
        cmd += ["--privacy", privacy]
        label = f"[{prof['name']}] Subiendo a YouTube ({privacy})"
    if dry_run:
        cmd.append("--dry-run")
        label = "[DRY-RUN] " + label
    ok, msg = jobs.start(label, cmd)
    return _job_response(request, msg, ok=ok)


@app.post("/actions/autopilot/config", response_class=HTMLResponse)
def action_autopilot_config(
    enabled: Optional[str] = Form(None),
    yt_enabled: Optional[str] = Form(None),
    yt_batch_size: int = Form(10),
    yt_every: str = Form("4h"),
    yt_daily_limit: int = Form(18),
    yt_category: str = Form("20"),
    ig_enabled: Optional[str] = Form(None),
    ig_every_hours: float = Form(4.0),
    ig_daily_limit: int = Form(6),
    quiet_start: str = Form(""),
    quiet_end: str = Form(""),
):
    store = load_profiles_store()
    pid = store["active"]
    prof = store["profiles"][pid]
    prof["autopilot"] = autopilot.get_autopilot_config({
        **prof,
        "autopilot": {
            "enabled": bool(enabled),
            "yt_enabled": bool(yt_enabled),
            "yt_batch_size": yt_batch_size,
            "yt_every": yt_every,
            "yt_daily_limit": yt_daily_limit,
            "yt_category": yt_category,
            "ig_enabled": bool(ig_enabled),
            "ig_every_hours": ig_every_hours,
            "ig_daily_limit": ig_daily_limit,
            "quiet_start": quiet_start,
            "quiet_end": quiet_end,
        },
    })
    save_profiles_store(store)
    if prof["autopilot"]["enabled"]:
        autopilot_daemon.wake()
    state_lbl = "ACTIVO" if prof["autopilot"]["enabled"] else "PAUSADO"
    resp = HTMLResponse(f'<span class="badge {"ok" if prof["autopilot"]["enabled"] else "warn"}">Auto-Piloto guardado ({state_lbl}) ✓</span>')
    resp.headers["HX-Trigger"] = "jobFinished"
    return resp


@app.post("/actions/autopilot/toggle", response_class=HTMLResponse)
def action_autopilot_toggle(request: Request):
    store = load_profiles_store()
    pid = store["active"]
    prof = store["profiles"][pid]
    cfg = autopilot.get_autopilot_config(prof)
    cfg["enabled"] = not cfg["enabled"]
    prof["autopilot"] = cfg
    save_profiles_store(store)
    if cfg["enabled"]:
        autopilot_daemon.wake()
    resp = partial_youtube(request)
    return resp


@app.post("/actions/autopilot/run", response_class=HTMLResponse)
def action_autopilot_run(
    request: Request,
    force_batch: Optional[str] = Form(None),
    dry_run: Optional[str] = Form(None),
    platform: str = Form("auto"),
):
    prof = get_active_profile()
    ok, msg = autopilot_daemon.dispatch_for_profile(
        prof,
        force_batch=bool(force_batch),
        dry_run=bool(dry_run),
        platform_filter=platform,
    )
    return _job_response(request, msg, ok=ok)


@app.post("/actions/auth/youtube", response_class=HTMLResponse)
def action_auth_youtube(request: Request):
    prof = get_active_profile()
    cmd = [
        PY_BIN, str(BASE_DIR / "upload.py"),
        "--token", prof["youtube_token"],
        "--auth",
    ]
    ok, msg = jobs.start(f"[{prof['name']}] Conectando cuenta de YouTube (OAuth)", cmd)
    return _job_response(request, msg, ok=ok)


@app.post("/actions/config/instagram", response_class=HTMLResponse)
def action_config_instagram(ig_user_id: str = Form(...), access_token: str = Form(...)):
    prof = get_active_profile()
    cfg = {"ig_user_id": ig_user_id.strip(), "access_token": access_token.strip()}
    (BASE_DIR / prof["instagram_config"]).write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    resp = HTMLResponse('<span class="badge ok">Instagram guardado ✓</span>')
    resp.headers["HX-Trigger"] = "jobFinished"
    return resp


@app.post("/actions/upload/instagram", response_class=HTMLResponse)
def action_upload_instagram(
    request: Request,
    limit: int = Form(3),
    delay: int = Form(15),
    dry_run: Optional[str] = Form(None),
):
    prof = get_active_profile()
    cmd = [
        PY_BIN, str(BASE_DIR / "upload_instagram.py"),
        "--json", f"{prof['clips_dir']}/moments.json",
        "--config", prof["instagram_config"],
        "--game", prof["topic"],
        "--lang", prof.get("lang", "en"),
        "--limit", str(max(1, limit)),
        "--delay", str(max(0, delay)),
    ]
    label = f"[{prof['name']}] Publicando Reels en Instagram (limite {limit})"
    if dry_run:
        cmd.append("--dry-run")
        label = "[DRY-RUN] " + label
    ok, msg = jobs.start(label, cmd)
    return _job_response(request, msg, ok=ok)


@app.post("/actions/config/tiktok", response_class=HTMLResponse)
def action_config_tiktok(
    client_key: str = Form(...),
    client_secret: str = Form(...),
    redirect_uri: str = Form("http://127.0.0.1:8766/callback"),
):
    prof = get_active_profile()
    cfg = {
        "client_key": client_key.strip(),
        "client_secret": client_secret.strip(),
        "redirect_uri": redirect_uri.strip() or "http://127.0.0.1:8766/callback",
    }
    (BASE_DIR / prof["tiktok_config"]).write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    resp = HTMLResponse('<span class="badge ok">TikTok guardado ✓</span>')
    resp.headers["HX-Trigger"] = "jobFinished"
    return resp


@app.post("/actions/auth/tiktok", response_class=HTMLResponse)
def action_auth_tiktok(request: Request, mode: str = Form("inbox")):
    prof = get_active_profile()
    cmd = [
        PY_BIN, str(BASE_DIR / "upload_tiktok.py"),
        "--config", prof["tiktok_config"],
        "--token", prof["tiktok_token"],
        "--auth", "--mode", mode,
    ]
    ok, msg = jobs.start(f"[{prof['name']}] Autorizando TikTok", cmd)
    return _job_response(request, msg, ok=ok)


@app.post("/actions/upload/tiktok", response_class=HTMLResponse)
def action_upload_tiktok(
    request: Request,
    mode: str = Form("inbox"),
    privacy: str = Form("SELF_ONLY"),
    limit: int = Form(5),
    dry_run: Optional[str] = Form(None),
):
    prof = get_active_profile()
    cmd = [
        PY_BIN, str(BASE_DIR / "upload_tiktok.py"),
        "--json", f"{prof['clips_dir']}/moments.json",
        "--config", prof["tiktok_config"],
        "--token", prof["tiktok_token"],
        "--game", prof["topic"],
        "--mode", mode,
        "--privacy", privacy,
        "--limit", str(max(1, limit)),
    ]
    label = f"[{prof['name']}] Enviando clips a TikTok ({mode})"
    if dry_run:
        cmd.append("--dry-run")
        label = "[DRY-RUN] " + label
    ok, msg = jobs.start(label, cmd)
    return _job_response(request, msg, ok=ok)


def main():
    ap = argparse.ArgumentParser(description="Servidor web HTMX Multi-Canal para HavocCut Studio")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    import uvicorn

    print(f"HavocCut Studio corriendo en http://{args.host}:{args.port}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
