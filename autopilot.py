#!/usr/bin/env python3
"""
autopilot.py - Motor de Auto-Piloto y Cola Inteligente multi-canal para Clip Studio.

Funcionalidades:
  - Calcula el siguiente horario libre de YouTube leyendo <clips_dir>/subidos.json
    para encadenar nuevos lotes sin solapar nunca con Shorts ya programados.
  - Respeta horario de descanso opcional (quiet hours, ej: 01:00-07:00 hora local).
  - Dispara subidas a YouTube por lote cuando se acumulan >= N clips pendientes
    (ej: 10 clips) respetando limite diario de cuota.
  - Publica en Instagram Reels de forma espaciada (1 Reel cada X horas) para evitar
    rafagas, ya que Meta Graph API publica de inmediato.
  - Puede correr integrado dentro de Clip Studio (hilo en segundo plano + post-job)
    o de forma independiente desde terminal / cron (`./clip.sh autopilot`).
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PROFILES_FILE = BASE_DIR / "profiles.json"


# ---------------------------------------------------------------------------
# Parseo de intervalos y fechas
# ---------------------------------------------------------------------------

def parse_interval(spec: str | float | int) -> timedelta:
    """Convierte '4h', '2h', '30m', '1d' o numero de horas en timedelta."""
    s = str(spec or "4h").strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([dhm]?)", s)
    if not m:
        return timedelta(hours=4)
    val = max(0.05, float(m.group(1)))
    unit = m.group(2) or "h"
    if unit == "d":
        return timedelta(days=val)
    if unit == "m":
        return timedelta(minutes=val)
    return timedelta(hours=val)


def parse_iso_utc(spec: str | None) -> datetime | None:
    if not spec:
        return None
    s = str(spec).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def parse_hhmm(spec: str | None) -> tuple[int, int] | None:
    s = str(spec or "").strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return hh, mm
    return None


def parse_quiet_range(spec: str | None) -> tuple[str, str]:
    """Acepta '01:00-07:00' y devuelve ('01:00', '07:00') o ('', '')."""
    s = str(spec or "").strip()
    if "-" not in s:
        return "", ""
    a, b = [p.strip() for p in s.split("-", 1)]
    if parse_hhmm(a) and parse_hhmm(b) and a != b:
        return a, b
    return "", ""


def is_in_quiet_hours(dt_local: datetime, quiet_start: str, quiet_end: str) -> bool:
    ps = parse_hhmm(quiet_start)
    pe = parse_hhmm(quiet_end)
    if not ps or not pe or ps == pe:
        return False
    cur_min = dt_local.hour * 60 + dt_local.minute
    start_min = ps[0] * 60 + ps[1]
    end_min = pe[0] * 60 + pe[1]
    if start_min < end_min:
        return start_min <= cur_min < end_min
    # Rango que cruza medianoche (ej: 23:00 -> 07:00)
    return cur_min >= start_min or cur_min < end_min


def advance_out_of_quiet_hours(dt_local: datetime, quiet_start: str, quiet_end: str) -> datetime:
    """Si dt_local cae dentro de quiet hours, lo mueve al fin de quiet hours."""
    if not is_in_quiet_hours(dt_local, quiet_start, quiet_end):
        return dt_local
    ps = parse_hhmm(quiet_start)
    pe = parse_hhmm(quiet_end)
    assert ps and pe
    start_min = ps[0] * 60 + ps[1]
    end_min = pe[0] * 60 + pe[1]
    cur_min = dt_local.hour * 60 + dt_local.minute

    target_date = dt_local.date()
    if start_min > end_min and cur_min >= start_min:
        target_date = target_date + timedelta(days=1)

    return dt_local.replace(
        year=target_date.year,
        month=target_date.month,
        day=target_date.day,
        hour=pe[0],
        minute=pe[1],
        second=0,
        microsecond=0,
    )


def round_up_minutes(dt: datetime, step_min: int = 15) -> datetime:
    step_min = max(1, int(step_min))
    dt = dt.replace(second=0, microsecond=0)
    rem = dt.minute % step_min
    if rem:
        dt = dt + timedelta(minutes=(step_min - rem))
    return dt


# ---------------------------------------------------------------------------
# Configuracion de Auto-Piloto por perfil
# ---------------------------------------------------------------------------

def default_autopilot_config(prof: dict) -> dict:
    is_reality = prof.get("preset") in ("reality", "podcast")
    return {
        "enabled": False,
        "yt_enabled": True,
        "yt_batch_size": 10,
        "yt_every": "2h" if is_reality else "4h",
        "yt_daily_limit": 24 if is_reality else 18,
        "yt_category": "24" if is_reality else "20",
        "ig_enabled": False,
        "ig_every_hours": 2.0 if is_reality else 4.0,
        "ig_daily_limit": 8 if is_reality else 6,
        "quiet_start": "",
        "quiet_end": "",
    }


def get_autopilot_config(prof: dict) -> dict:
    base = default_autopilot_config(prof)
    raw = prof.get("autopilot") or {}
    if isinstance(raw, dict):
        base.update({k: v for k, v in raw.items() if k in base})

    base["enabled"] = bool(base["enabled"])
    base["yt_enabled"] = bool(base["yt_enabled"])
    base["yt_batch_size"] = max(1, min(50, int(base.get("yt_batch_size") or 10)))
    base["yt_every"] = str(base.get("yt_every") or "4h").strip()
    base["yt_daily_limit"] = max(1, min(100, int(base.get("yt_daily_limit") or 18)))
    base["yt_category"] = str(base.get("yt_category") or "20").strip()
    base["ig_enabled"] = bool(base["ig_enabled"])
    try:
        base["ig_every_hours"] = max(0.25, min(72.0, float(base.get("ig_every_hours") or 4.0)))
    except Exception:
        base["ig_every_hours"] = 4.0
    base["ig_daily_limit"] = max(1, min(50, int(base.get("ig_daily_limit") or 6)))

    qs = str(base.get("quiet_start") or "").strip()
    qe = str(base.get("quiet_end") or "").strip()
    if not (parse_hhmm(qs) and parse_hhmm(qe) and qs != qe):
        qs, qe = "", ""
    base["quiet_start"] = qs
    base["quiet_end"] = qe
    return base


# ---------------------------------------------------------------------------
# Calculo inteligente de horarios (sin solapes)
# ---------------------------------------------------------------------------

def existing_publish_times(history: dict) -> list[datetime]:
    times: list[datetime] = []
    for info in (history or {}).values():
        if not isinstance(info, dict):
            continue
        dt = parse_iso_utc(info.get("publishAt"))
        if dt:
            times.append(dt)
    times.sort()
    return times


def max_scheduled_publish_at(history: dict, now_utc: datetime | None = None) -> datetime | None:
    now = now_utc or datetime.now(timezone.utc)
    future = [t for t in existing_publish_times(history) if t > now]
    return max(future) if future else None


def count_recent_uploads(history: dict, hours: float = 24.0, now_utc: datetime | None = None) -> int:
    now = now_utc or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=hours)
    cnt = 0
    for info in (history or {}).values():
        if not isinstance(info, dict):
            continue
        dt = parse_iso_utc(info.get("uploaded_at"))
        if dt and dt >= cutoff:
            cnt += 1
    return cnt


def last_upload_time(history: dict) -> datetime | None:
    times: list[datetime] = []
    for info in (history or {}).values():
        if not isinstance(info, dict):
            continue
        dt = parse_iso_utc(info.get("uploaded_at"))
        if dt:
            times.append(dt)
    return max(times) if times else None


def plan_youtube_slots(
    count: int,
    history: dict,
    every: timedelta,
    now_utc: datetime | None = None,
    min_lead_minutes: int = 15,
    quiet_start: str = "",
    quiet_end: str = "",
    start_override_utc: datetime | None = None,
    local_tz=None,
) -> list[datetime]:
    """
    Calcula `count` horarios UTC escalonados que:
      1. Empiezan despues del ultimo `publishAt` futuro en `history` (+ `every`),
         o en `now + min_lead_minutes` redondeado a 15 min si no hay futuros.
      2. Nunca chocan con ningun `publishAt` existente (margen de 5 min).
      3. Saltan las `quiet_hours` si estan configuradas (en hora local).
    """
    if count <= 0:
        return []
    now = now_utc or datetime.now(timezone.utc)
    tz = local_tz or datetime.now().astimezone().tzinfo
    occupied = existing_publish_times(history)

    earliest = round_up_minutes(now + timedelta(minutes=min_lead_minutes), 15)
    if start_override_utc is not None:
        cur = max(start_override_utc, now + timedelta(minutes=5))
    else:
        last_sched = max_scheduled_publish_at(history, now_utc=now)
        if last_sched is not None:
            cur = max(last_sched + every, earliest)
        else:
            cur = earliest

    slots: list[datetime] = []
    for _ in range(count):
        # Evitar quiet hours y colisiones con horarios existentes
        guard = 0
        while guard < 100:
            guard += 1
            if quiet_start and quiet_end:
                cur_loc = cur.astimezone(tz)
                adj_loc = advance_out_of_quiet_hours(cur_loc, quiet_start, quiet_end)
                cur = adj_loc.astimezone(timezone.utc)
            if any(abs((cur - ex).total_seconds()) < 300 for ex in occupied):
                cur = cur + every
                continue
            break
        slots.append(cur)
        occupied.append(cur)
        cur = cur + every
    return slots


# ---------------------------------------------------------------------------
# Inspeccion de cola y estado por perfil
# ---------------------------------------------------------------------------

def _load_json(path: Path) -> dict | list:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def load_autopilot_state(base_dir: Path, prof: dict) -> dict:
    p = base_dir / prof["clips_dir"] / ".cache" / "autopilot_state.json"
    data = _load_json(p)
    return data if isinstance(data, dict) else {}


def record_autopilot_event(
    base_dir: Path,
    prof: dict,
    platform: str,
    action: str,
    ok: bool,
    detail: str,
):
    state = load_autopilot_state(base_dir, prof)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    now_local = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    entry = {
        "at_utc": now_iso,
        "at_local": now_local,
        "platform": platform,
        "action": action,
        "ok": ok,
        "detail": detail,
    }
    log = list(state.get("log") or [])
    log.insert(0, entry)
    state["log"] = log[:15]
    state["last_run_at"] = now_local
    state["last_action"] = f"{platform.upper()}: {detail}"
    state["last_ok"] = ok

    p = base_dir / prof["clips_dir"] / ".cache" / "autopilot_state.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def pending_clips_for(base_dir: Path, prof: dict, history_filename: str) -> list[dict]:
    cdir = base_dir / prof["clips_dir"]
    moments_raw = _load_json(cdir / "moments.json")
    moments = moments_raw if isinstance(moments_raw, list) else []
    history_raw = _load_json(cdir / history_filename)
    history = history_raw if isinstance(history_raw, dict) else {}

    pending = []
    for m in moments:
        file_str = m.get("file") or (str(cdir / m["clip"]) if m.get("clip") else None)
        if not file_str:
            continue
        fp = Path(file_str)
        if not fp.is_absolute():
            fp = base_dir / fp
        if not fp.exists() or fp.stat().st_size <= 0:
            continue
        if fp.name in history:
            continue
        pending.append({"moment": m, "file": fp, "name": fp.name})
    return pending


def evaluate_profile(
    base_dir: Path,
    prof: dict,
    now_utc: datetime | None = None,
    force_batch: bool = False,
    local_tz=None,
) -> dict:
    """Evalua si un perfil tiene lote listo para YouTube y/o Reel listo para Instagram."""
    now = now_utc or datetime.now(timezone.utc)
    tz = local_tz or datetime.now().astimezone().tzinfo
    cfg = get_autopilot_config(prof)

    cdir = base_dir / prof["clips_dir"]
    yt_hist = _load_json(cdir / "subidos.json")
    if not isinstance(yt_hist, dict):
        yt_hist = {}
    ig_hist = _load_json(cdir / "subidos_instagram.json")
    if not isinstance(ig_hist, dict):
        ig_hist = {}

    has_yt_creds = (base_dir / "client_secret.json").exists() and (base_dir / prof["youtube_token"]).exists()
    ig_cfg = _load_json(base_dir / prof["instagram_config"])
    has_ig_creds = isinstance(ig_cfg, dict) and bool(ig_cfg.get("ig_user_id") and ig_cfg.get("access_token"))

    pending_yt = pending_clips_for(base_dir, prof, "subidos.json")
    pending_ig = pending_clips_for(base_dir, prof, "subidos_instagram.json")

    yt_every_td = parse_interval(cfg["yt_every"])
    yt_24h = count_recent_uploads(yt_hist, hours=24.0, now_utc=now)
    yt_rem = max(0, cfg["yt_daily_limit"] - yt_24h)
    yt_last_sched = max_scheduled_publish_at(yt_hist, now_utc=now)

    # Previsualizar proximo slot libre siempre (util para la UI y el formulario manual)
    preview_n = max(1, min(len(pending_yt) or 1, cfg["yt_batch_size"], yt_rem or cfg["yt_batch_size"]))
    yt_slots = plan_youtube_slots(
        preview_n,
        yt_hist,
        yt_every_td,
        now_utc=now,
        quiet_start=cfg["quiet_start"],
        quiet_end=cfg["quiet_end"],
        local_tz=tz,
    )
    next_slot_local = yt_slots[0].astimezone(tz) if yt_slots else None

    yt_ready = False
    yt_batch_count = 0
    if not cfg["yt_enabled"]:
        yt_reason = "YouTube desactivado en Auto-Piloto"
    elif not has_yt_creds:
        yt_reason = "Falta conectar cuenta de YouTube"
    elif yt_rem <= 0:
        yt_reason = f"Limite diario alcanzado ({yt_24h}/{cfg['yt_daily_limit']} en 24h)"
    elif not pending_yt:
        yt_reason = "Sin clips pendientes"
    elif not force_batch and len(pending_yt) < cfg["yt_batch_size"]:
        yt_reason = f"Esperando lote ({len(pending_yt)}/{cfg['yt_batch_size']} clips)"
    else:
        yt_ready = True
        yt_batch_count = min(len(pending_yt), cfg["yt_batch_size"], yt_rem)
        yt_reason = f"Listo para programar {yt_batch_count} clip(s)"

    # Evaluar Instagram (espaciado de 1 Reel cada ig_every_hours)
    ig_24h = count_recent_uploads(ig_hist, hours=24.0, now_utc=now)
    ig_rem = max(0, cfg["ig_daily_limit"] - ig_24h)
    ig_last = last_upload_time(ig_hist)
    ig_gap = timedelta(hours=cfg["ig_every_hours"])
    ig_in_quiet = is_in_quiet_hours(now.astimezone(tz), cfg["quiet_start"], cfg["quiet_end"])

    if ig_last is not None:
        ig_next_dt = ig_last + ig_gap
    else:
        ig_next_dt = now
    if cfg["quiet_start"] and cfg["quiet_end"]:
        ig_next_dt = advance_out_of_quiet_hours(ig_next_dt.astimezone(tz), cfg["quiet_start"], cfg["quiet_end"]).astimezone(timezone.utc)

    ig_ready = False
    if not cfg["ig_enabled"]:
        ig_reason = "Instagram desactivado en Auto-Piloto"
    elif not has_ig_creds:
        ig_reason = "Falta conectar cuenta de Instagram"
    elif ig_rem <= 0:
        ig_reason = f"Limite diario alcanzado ({ig_24h}/{cfg['ig_daily_limit']} en 24h)"
    elif not pending_ig:
        ig_reason = "Sin clips pendientes"
    elif ig_in_quiet and not force_batch:
        ig_reason = f"En horario de descanso ({cfg['quiet_start']}-{cfg['quiet_end']})"
    elif not force_batch and ig_last is not None and now < (ig_last + ig_gap):
        wait_min = int(max(1, ((ig_last + ig_gap) - now).total_seconds() // 60))
        ig_reason = f"Esperando espaciado (~{wait_min} min para el proximo Reel)"
    else:
        ig_ready = True
        ig_reason = "Listo para publicar 1 Reel"

    return {
        "profile_id": prof["id"],
        "name": prof["name"],
        "cfg": cfg,
        "has_yt_creds": has_yt_creds,
        "has_ig_creds": has_ig_creds,
        "pending_yt_count": len(pending_yt),
        "pending_ig_count": len(pending_ig),
        "yt_uploads_24h": yt_24h,
        "yt_remaining_daily": yt_rem,
        "yt_ready": yt_ready,
        "yt_reason": yt_reason,
        "yt_batch_count": yt_batch_count,
        "yt_slots_local": [s.astimezone(tz).strftime("%Y-%m-%d %H:%M") for s in yt_slots[:5]],
        "yt_next_slot_local": next_slot_local.strftime("%Y-%m-%d %H:%M") if next_slot_local else "",
        "yt_next_slot_input": next_slot_local.strftime("%Y-%m-%dT%H:%M") if next_slot_local else "",
        "yt_last_scheduled_local": (
            yt_last_sched.astimezone(tz).strftime("%Y-%m-%d %H:%M") if yt_last_sched else "Ninguno futuro"
        ),
        "ig_uploads_24h": ig_24h,
        "ig_remaining_daily": ig_rem,
        "ig_ready": ig_ready,
        "ig_reason": ig_reason,
        "ig_in_quiet": ig_in_quiet,
        "ig_next_eligible_local": ig_next_dt.astimezone(tz).strftime("%Y-%m-%d %H:%M"),
        "state": load_autopilot_state(base_dir, prof),
    }


# ---------------------------------------------------------------------------
# Constructores de comandos para subproceso (web.py y CLI)
# ---------------------------------------------------------------------------

def build_youtube_command(
    base_dir: Path,
    py_bin: str,
    prof: dict,
    limit: int,
    dry_run: bool = False,
) -> list[str]:
    cfg = get_autopilot_config(prof)
    cmd = [
        py_bin, str(base_dir / "upload.py"),
        "--json", f"{prof['clips_dir']}/moments.json",
        "--token", prof["youtube_token"],
        "--game", prof["topic"],
        "--lang", prof.get("lang", "en"),
        "--category", str(cfg["yt_category"]),
        "--auto-slot",
        "--every", cfg["yt_every"],
        "--limit", str(max(1, int(limit))),
    ]
    if cfg["quiet_start"] and cfg["quiet_end"]:
        cmd += ["--quiet-hours", f"{cfg['quiet_start']}-{cfg['quiet_end']}"]
    if dry_run:
        cmd.append("--dry-run")
    return cmd


def build_instagram_command(
    base_dir: Path,
    py_bin: str,
    prof: dict,
    limit: int = 1,
    dry_run: bool = False,
) -> list[str]:
    cmd = [
        py_bin, str(base_dir / "upload_instagram.py"),
        "--json", f"{prof['clips_dir']}/moments.json",
        "--config", prof["instagram_config"],
        "--game", prof["topic"],
        "--lang", prof.get("lang", "en"),
        "--limit", str(max(1, int(limit))),
        "--delay", "15",
    ]
    if dry_run:
        cmd.append("--dry-run")
    return cmd


# ---------------------------------------------------------------------------
# CLI independiente (`python autopilot.py status | run`)
# ---------------------------------------------------------------------------

def _load_profiles() -> dict:
    if not PROFILES_FILE.exists():
        sys.exit(f"No existe {PROFILES_FILE}")
    return json.loads(PROFILES_FILE.read_text(encoding="utf-8"))


def main():
    ap = argparse.ArgumentParser(description="Auto-Piloto y Cola Inteligente multi-canal.")
    ap.add_argument("command", choices=["status", "run"], help="status = ver colas y horarios | run = ejecutar cola")
    ap.add_argument("--profile", default=None, help="ID de perfil especifico (default: todos)")
    ap.add_argument("--force", action="store_true", help="Ignorar umbral de lote y espaciado al ejecutar")
    ap.add_argument("--dry-run", action="store_true", help="Simular sin subir ni publicar nada")
    args = ap.parse_args()

    store = _load_profiles()
    profiles = store.get("profiles", {})
    if args.profile:
        if args.profile not in profiles:
            sys.exit(f"Perfil no encontrado: {args.profile}. Disponibles: {', '.join(profiles)}")
        targets = [profiles[args.profile]]
    else:
        targets = list(profiles.values())

    py_bin = str(BASE_DIR / ".venv" / "bin" / "python")
    if not Path(py_bin).exists():
        py_bin = sys.executable

    for prof in targets:
        ev = evaluate_profile(BASE_DIR, prof, force_batch=args.force)
        cfg = ev["cfg"]
        status_tag = "ON" if cfg["enabled"] else "OFF"
        print(f"\n=== [{prof['id']}] {prof['name']}  (Auto-Piloto: {status_tag}) ===")
        print(
            f"  YouTube  : pendientes={ev['pending_yt_count']} | lote={cfg['yt_batch_size']} | "
            f"cada={cfg['yt_every']} | 24h={ev['yt_uploads_24h']}/{cfg['yt_daily_limit']}"
        )
        print(
            f"             ultimo programado={ev['yt_last_scheduled_local']} | "
            f"proximo slot libre={ev['yt_next_slot_local']}"
        )
        print(f"             estado -> {ev['yt_reason']}")
        print(
            f"  Instagram: pendientes={ev['pending_ig_count']} | cada={cfg['ig_every_hours']}h | "
            f"24h={ev['ig_uploads_24h']}/{cfg['ig_daily_limit']} | proximo={ev['ig_next_eligible_local']}"
        )
        print(f"             estado -> {ev['ig_reason']}")

        if args.command != "run":
            continue

        if not cfg["enabled"] and not args.force:
            print("  (Omitido: Auto-Piloto apagado. Usa --force o activalo en Clip Studio.)")
            continue

        if ev["yt_ready"]:
            cmd = build_youtube_command(BASE_DIR, py_bin, prof, limit=ev["yt_batch_count"], dry_run=args.dry_run)
            print(f"\n  >> Ejecutando YouTube ({ev['yt_batch_count']} clips)...")
            res = subprocess.run(cmd, cwd=str(BASE_DIR))
            if not args.dry_run:
                record_autopilot_event(
                    BASE_DIR, prof, "youtube", "schedule_batch",
                    res.returncode == 0,
                    f"Lote de {ev['yt_batch_count']} clip(s) desde {ev['yt_next_slot_local']}",
                )

        if ev["ig_ready"]:
            cmd = build_instagram_command(BASE_DIR, py_bin, prof, limit=1, dry_run=args.dry_run)
            print("\n  >> Ejecutando Instagram (1 Reel)...")
            res = subprocess.run(cmd, cwd=str(BASE_DIR))
            if not args.dry_run:
                record_autopilot_event(
                    BASE_DIR, prof, "instagram", "publish_reel",
                    res.returncode == 0,
                    "1 Reel publicado (espaciado automatico)",
                )


if __name__ == "__main__":
    main()
