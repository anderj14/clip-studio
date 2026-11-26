#!/usr/bin/env python3
"""
ai_features.py - Funciones de IA para clipper.py:
  1. Whisper local (faster-whisper): transcripcion con timestamps por palabra,
     deteccion de reacciones / frases fuertes y generacion de subtitulos estilo Reels/Shorts.
  2. YOLO (ultralytics): seguimiento inteligente del personaje principal para recorte 9:16.
  3. Vision multimodal:
     - Modo 'agent' (GRATIS, 0 RAM extra): genera hojas de contacto (grids de fotogramas +
       transcripcion) en <out>/candidates/ para que Antigravity las evalue directamente.
     - Opcionalmente soporta APIs: 'gemini' (GEMINI_API_KEY), 'anthropic' (ANTHROPIC_API_KEY)
       u 'ollama' (local).
"""
from __future__ import annotations

import base64
import concurrent.futures as cf
import hashlib
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np

SR = 16000

# Cache en memoria de modelos pesados (se cargan una sola vez por ejecucion)
_WHISPER_MODELS: dict[tuple[str, str], object] = {}
_YOLO_MODELS: dict[str, tuple[object, str]] = {}

# Expresiones / palabras fuertes de reacciones y momentos intensos (ES + EN)
REACTION_PATTERNS = [
    # Ingles (gameplay, reacciones, GTA)
    r"\b(oh my god|omg|holy shit|holy crap|what the hell|what the fuck|wtf)\b",
    r"\b(oh hell no|no way|for real|are you kidding|shut up|let'?s go|let'?s fucking go)\b",
    r"\b(shit|fuck|fucking|damn|bitch|asshole|crazy|insane|bro|dude)\b",
    r"\b(watch out|look out|get down|shoot|kill|cops|police|run|hurry|crash|boom)\b",
    # Espanol (gameplay, reacciones, realities y podcasts RD/LATAM)
    r"\b(no mames|no manches|no puede ser|que locura|qué locura|dios mio|dios mío)\b",
    r"\b(que carajo|qué carajo|que mierda|qué mierda|la madre|hijo de|no jodas)\b",
    r"\b(mierda|joder|carajo|hostia|ostia|verga|chingada|cabron|cabrón|maldita|coño|cono|diablo)\b",
    r"\b(cuidado|corre|corran|dispara|disparale|policia|policía|vamos|brutal|epico|épico)\b",
    r"\b(alofoke|chisme|mentira|mentiroso|mentirosa|callate|cállate|respeto|falso|falsa|traicion|traición)\b",
    r"\b(pelea|escandalo|escándalo|dime la verdad|estas loco|estás loco|ta loco|que lo que|klk|burlao)\b",
    r"\b(no me hables|sacalo|sácalo|fuera|eliminado|llorando|beso|drama|fuego|picante)\b",
]
_REACTION_RES = [re.compile(p, re.IGNORECASE) for p in REACTION_PATTERNS]

FONT_CANDIDATES = [
    "/System/Library/Fonts/Supplemental/Arial Black.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Impact.ttf",
    "/System/Library/Fonts/HelveticaNeue.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]


def _fmt_mmss(sec: float) -> str:
    sec = max(0.0, float(sec))
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def resolve_vision_provider(args) -> str:
    """Decide que proveedor de vision usar cuando --vision esta activo."""
    prov = getattr(args, "vision_provider", "auto") or "auto"
    if prov != "auto":
        return prov
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
        return "gemini"
    return "agent"


def estimate(args, n_candidates: int) -> str:
    """Resumen legible de las tareas de IA para --dry-run."""
    parts = []
    if getattr(args, "whisper", False) or getattr(args, "subs", False):
        parts.append(f"Whisper local '{args.whisper_model}' en {n_candidates} candidatos (gratis)")
    if getattr(args, "vision", False):
        prov = resolve_vision_provider(args)
        if prov == "agent":
            parts.append(
                f"Vision modo 'agent' ({n_candidates} candidatos x {args.vision_frames} frames -> "
                f"hojas de contacto para Antigravity, gratis)"
            )
        elif prov == "ollama":
            parts.append(f"Vision local Ollama '{args.vision_model}' en {n_candidates} candidatos (gratis)")
        else:
            est_usd = n_candidates * args.vision_frames * 0.0012
            parts.append(
                f"Vision API '{prov}' ({args.vision_model}) en {n_candidates} candidatos "
                f"(~${est_usd:.2f} USD aprox.)"
            )
    if getattr(args, "framing", "") == "follow":
        parts.append(f"YOLO ({args.yolo_model}) para seguimiento del personaje")
    return " + ".join(parts) if parts else "sin IA"


# ---------------------------------------------------------------------------
# 1. WHISPER LOCAL (faster-whisper)
# ---------------------------------------------------------------------------

def _get_whisper(model_name: str):
    key = (model_name, "cpu")
    if key in _WHISPER_MODELS:
        return _WHISPER_MODELS[key]
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError(
            "Falta faster-whisper. Instalalo en tu entorno con: pip install faster-whisper"
        ) from exc
    print(f"   cargando Whisper '{model_name}' (local, int8)...", flush=True)
    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    _WHISPER_MODELS[key] = model
    return model


def _extract_audio_f32(src: Path, start: float, dur: float) -> np.ndarray:
    cmd = [
        "ffmpeg", "-v", "error", "-ss", f"{max(start, 0.0):.2f}", "-i", str(src),
        "-t", f"{max(dur, 0.1):.2f}", "-vn", "-ac", "1", "-ar", str(SR),
        "-f", "f32le", "-",
    ]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    if not raw:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(raw, dtype=np.float32).copy()


def _whisper_cache_path(src: Path, start: float, end: float, args) -> Path:
    out_dir = Path(getattr(args, "out", "clips"))
    st = src.stat()
    key = hashlib.md5(
        f"{src.resolve()}|{st.st_size}|{start:.2f}|{end:.2f}|{args.whisper_model}|{args.lang}".encode()
    ).hexdigest()[:14]
    d = out_dir / ".cache" / "whisper"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{src.stem}_{key}.json"


def score_transcript(text: str, words: list[dict], dur: float) -> tuple[float, list[str]]:
    """Puntua de 0 a 10 que tan expresivo/interesante es el dialogo o reaccion del clip."""
    clean = (text or "").strip()
    if not clean or not words:
        return 0.0, []

    reactions: list[str] = []
    for rx in _REACTION_RES:
        for match in rx.findall(clean):
            token = match if isinstance(match, str) else " ".join(match)
            token = token.strip().lower()
            if token and token not in reactions:
                reactions.append(token)

    exclam = clean.count("!") + clean.count("¡")
    quest = clean.count("?") + clean.count("¿")
    wps = len(words) / max(dur, 1.0)

    # Habla activa (ideal ~1.5-3.5 palabras/s), frases fuertes y signos de exclamacion
    speech_pts = min(3.5, wps * 1.4)
    reaction_pts = min(4.5, len(reactions) * 1.6)
    punct_pts = min(2.0, exclam * 0.8 + quest * 0.35)
    total = round(min(10.0, speech_pts + reaction_pts + punct_pts), 2)
    return total, reactions[:6]


def transcribe_clip(src: Path, start: float, end: float, args) -> dict:
    """Transcribe [start, end] con timestamps por palabra (relativos a start) y cache en disco."""
    cache_file = _whisper_cache_path(src, start, end, args)
    if cache_file.exists():
        try:
            return json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            pass

    dur = max(end - start, 0.5)
    audio = _extract_audio_f32(src, start, dur)
    if len(audio) < SR * 0.25:
        res = {"text": "", "lang": args.lang or "", "words": [], "score": 0.0, "reactions": []}
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
        return res

    model = _get_whisper(args.whisper_model)
    segments, info = model.transcribe(
        audio,
        language=args.lang,
        word_timestamps=True,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 300},
    )

    words: list[dict] = []
    texts: list[str] = []
    for seg in segments:
        seg_text = (seg.text or "").strip()
        if seg_text:
            texts.append(seg_text)
        if seg.words:
            for w in seg.words:
                tok = (w.word or "").strip()
                if not tok:
                    continue
                ws = max(0.0, min(dur, float(w.start)))
                we = max(ws + 0.05, min(dur, float(w.end)))
                words.append({"start": round(ws, 3), "end": round(we, 3), "word": tok})

    full_text = " ".join(texts).strip()
    t_score, reactions = score_transcript(full_text, words, dur)
    res = {
        "text": full_text,
        "lang": getattr(info, "language", "") or (args.lang or ""),
        "words": words,
        "score": t_score,
        "reactions": reactions,
    }
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    return res


# ---------------------------------------------------------------------------
# 2. SUBTITULOS QUEMADOS (Pillow + overlay nativo de ffmpeg, sin libass)
# ---------------------------------------------------------------------------

def _load_bold_font(size: int):
    from PIL import ImageFont

    for fp in FONT_CANDIDATES:
        if Path(fp).exists():
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _group_words(words: list[dict], max_words: int = 3) -> list[list[dict]]:
    """Agrupa palabras en bloques cortos y legibles estilo Reels/TikTok."""
    max_words = max(1, int(max_words))
    groups: list[list[dict]] = []
    cur: list[dict] = []
    for w in words:
        if cur:
            gap = float(w["start"]) - float(cur[-1]["end"])
            prev_text = cur[-1]["word"]
            if len(cur) >= max_words or gap > 0.55 or prev_text.endswith((".", "!", "?", "...")):
                groups.append(cur)
                cur = []
        cur.append(w)
    if cur:
        groups.append(cur)
    return groups


def _render_subtitle_band(
    group: list[dict],
    active_idx: int,
    width: int,
    band_h: int,
    font,
):
    """Dibuja una franja RGBA transparente con la frase y la palabra activa resaltada."""
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (width, band_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    tokens = [w["word"].upper() for w in group]
    stroke_w = max(4, int(width * 0.008))
    space_w = draw.textlength(" ", font=font)
    max_line_w = int(width * 0.88)

    # Dividir en hasta 2 lineas si excede el ancho disponible
    lines: list[list[tuple[int, str]]] = [[]]
    line_w = 0.0
    for idx, tok in enumerate(tokens):
        tw = draw.textlength(tok, font=font)
        needed = tw if not lines[-1] else space_w + tw
        if lines[-1] and line_w + needed > max_line_w and len(lines) < 2:
            lines.append([(idx, tok)])
            line_w = tw
        else:
            lines[-1].append((idx, tok))
            line_w += needed

    bbox = draw.textbbox((0, 0), "ÁGpqy!", font=font, stroke_width=stroke_w)
    line_h = (bbox[3] - bbox[1]) + max(8, int(band_h * 0.06))
    total_h = line_h * len(lines)
    y = max(8, (band_h - total_h) // 2)

    for line in lines:
        widths = [draw.textlength(tok, font=font) for _, tok in line]
        total_w = sum(widths) + space_w * max(0, len(line) - 1)
        x = (width - total_w) / 2.0
        for (idx, tok), tw in zip(line, widths):
            fill = (255, 230, 0, 255) if idx == active_idx else (255, 255, 255, 255)
            # Sombra sutil desplazada + trazo negro grueso
            draw.text(
                (x + 4, y + 5),
                tok,
                font=font,
                fill=(0, 0, 0, 180),
                stroke_width=stroke_w,
                stroke_fill=(0, 0, 0, 180),
            )
            draw.text(
                (x, y),
                tok,
                font=font,
                fill=fill,
                stroke_width=stroke_w,
                stroke_fill=(0, 0, 0, 255),
            )
            x += tw + space_w
        y += line_h
    return img


def prepare_subtitle_overlay(src: Path, m: dict, args, frame_size: tuple[int, int]):
    """Prepara un overlay ffconcat de PNGs transparentes para quemar subtitulos en ffmpeg.

    Devuelve un dict {"concat": Path, "y": int, "tmpdir": Path} o None si no hay palabras.
    """
    from PIL import Image

    whisper_data = m.get("whisper")
    if not whisper_data or not whisper_data.get("words"):
        whisper_data = transcribe_clip(src, float(m["start"]), float(m["end"]), args)
        m["whisper"] = whisper_data

    words = whisper_data.get("words") or []
    if not words:
        return None

    dur = max(float(m["end"]) - float(m["start"]), 0.5)
    fw, fh = frame_size
    band_h = max(180, int(fh * 0.16))
    font_size = max(36, int(fw * 0.068))
    font = _load_bold_font(font_size)

    tmpdir = Path(tempfile.mkdtemp(prefix="clipper_subs_"))
    blank_path = tmpdir / "blank.png"
    Image.new("RGBA", (fw, band_h), (0, 0, 0, 0)).save(blank_path)

    groups = _group_words(words, getattr(args, "subs_words", 3))

    # Construir linea de tiempo continua [0, dur] sin huecos ni solapes
    timeline: list[tuple[Path, float]] = []
    cursor = 0.0
    img_idx = 0

    for grp in groups:
        g_start = max(cursor, float(grp[0]["start"]))
        if g_start - cursor > 0.02:
            timeline.append((blank_path, g_start - cursor))
            cursor = g_start

        for i, w in enumerate(grp):
            w_start = max(cursor, float(w["start"]))
            if i + 1 < len(grp):
                w_end = max(w_start + 0.05, float(grp[i + 1]["start"]))
            else:
                w_end = max(w_start + 0.10, float(w["end"]))
            w_end = min(dur, w_end)
            if w_end <= w_start + 0.01:
                continue
            if w_start - cursor > 0.02:
                timeline.append((blank_path, w_start - cursor))
            img_idx += 1
            png_path = tmpdir / f"s_{img_idx:04d}.png"
            _render_subtitle_band(grp, i, fw, band_h, font).save(png_path)
            timeline.append((png_path, w_end - w_start))
            cursor = w_end

    if not timeline:
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None

    if dur - cursor > 0.02:
        timeline.append((blank_path, dur - cursor))

    lines = ["ffconcat version 1.0"]
    for p, dt in timeline:
        lines.append(f"file '{p.as_posix()}'")
        lines.append(f"duration {max(dt, 0.02):.4f}")
    # Requisito de ffconcat: repetir la ultima imagen para que respete su duracion
    lines.append(f"file '{blank_path.as_posix()}'")

    concat_path = tmpdir / "subs.ffconcat"
    concat_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    subs_y = float(getattr(args, "subs_y", 0.74))
    y_pos = int(np.clip(fh * subs_y - band_h / 2.0, 0, max(0, fh - band_h)))
    return {"concat": concat_path, "y": y_pos, "tmpdir": tmpdir}


# Compatibilidad con firma anterior de clipper.py si alguien la importa directo
def subtitle_filter(src: Path, m: dict, args, out_path: Path):
    return "", None


# ---------------------------------------------------------------------------
# 2B. TITULOS / GANCHOS VISUALES (--title) Y EXPORTADOR PARA REDES
# ---------------------------------------------------------------------------

def _default_hashtags(game: str, copy_lang: str = "en") -> str:
    low = (game or "").lower()
    if "alofoke" in low:
        tags = [
            "#lacasadealofoke🇩🇴",
            "#Reels",
            "#lacasadealofoke",
            "#lacasadealofokememe",
            "#alofoke",
            "#casaalofoke",
            "#lacasadealofoke3",
            "#Shorts",
        ]
    else:
        clean_game = re.sub(r"[^A-Za-z0-9]+", "", game or "Clips")
        tags = []
        if clean_game:
            tags.append(f"#{clean_game}")
        if "gta" in low and "6" in low:
            tags += ["#GTAVI", "#GrandTheftAuto6", "#ViceCity", "#Leonida", "#RockstarGames"]
        elif "gta" in low:
            tags += ["#GrandTheftAuto", "#RockstarGames"]

        if copy_lang == "es":
            tags += ["#Viral", "#Clips", "#Shorts", "#Reels"]
        else:
            tags += ["#HavocCut", "#Gaming", "#GamingClips", "#Shorts"]

    seen = set()
    uniq = []
    for t in tags:
        if t.lower() not in seen:
            seen.add(t.lower())
            uniq.append(t)
    return " ".join(uniq)


_SENSITIVE_TITLE_RE = re.compile(
    r"\b(jode\w*|puta\w*|mierda\w*|co[nñ]o\w*|mamague\w*|singa\w*|pastillas?|muere\w*|matar\w*|suicid\w*|drog\w*|perico|fuck\w*|shit\w*|bitch\w*|coke|kill\w*)\b",
    re.IGNORECASE,
)


def _safe_auto_title_quote(tr: str) -> str:
    """Limpia frases crudas de Whisper para que YouTube no marque +18 automaticamente."""
    cleaned = re.sub(r"\s+", " ", (tr or "").strip())
    if not cleaned or _SENSITIVE_TITLE_RE.search(cleaned):
        return ""
    return cleaned[:62].rstrip(" ,;:-")


def resolve_clip_copy(m: dict, game: str = "GTA 6", copy_lang: str = "en") -> dict:
    """Extrae hook (para quemar en video), titulo, descripcion y hashtags del momento."""
    vis = m.get("vision") or {}
    wh = m.get("whisper") or {}
    tr = (wh.get("text") or "").strip()
    topic = str(m.get("topic") or game or "Clips").strip()

    titulo = str(m.get("titulo") or vis.get("titulo") or "").strip()
    if not titulo:
        safe_q = _safe_auto_title_quote(tr)
        if safe_q:
            titulo = f'{topic}: "{safe_q}"'
        elif copy_lang == "es":
            titulo = f"Momento encendido en {topic} 🔥"
        else:
            scene = "cutscene" if m.get("scene") == "escena" else "gameplay"
            titulo = f"INSANE {topic} {scene} moment ({_fmt_mmss(m.get('start', 0))})"

    hook = str(m.get("hook") or vis.get("hook") or "").strip()
    if not hook:
        hook = titulo if len(titulo) <= 48 else (titulo[:45].rstrip(" ,;:-") + "...")

    descripcion = str(m.get("descripcion") or vis.get("descripcion") or "").strip()
    if not descripcion:
        razon = str(vis.get("razon") or "").strip()
        if copy_lang == "es":
            descripcion = f"{razon}. ¿Qué opinas de lo que pasó en {topic}?" if razon else f"Momento encendido en {topic}. ¿De qué lado estás tú?"
        else:
            descripcion = f"{razon}. What do you think of this {topic} moment?" if razon else f"Wild {topic} moment you have to see. Would you survive this?"

    raw_tags = m.get("hashtags") or vis.get("hashtags")
    if isinstance(raw_tags, list):
        hashtags = " ".join(t if str(t).startswith("#") else f"#{t}" for t in raw_tags if str(t).strip())
    elif isinstance(raw_tags, str) and raw_tags.strip():
        hashtags = raw_tags.strip()
    else:
        hashtags = _default_hashtags(topic, copy_lang=copy_lang)

    return {
        "hook": hook,
        "titulo": titulo,
        "descripcion": descripcion,
        "hashtags": hashtags,
    }


def _wrap_text(draw, text: str, font, max_w: int, max_lines: int = 3) -> list[str]:
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    cur = words[0]
    for w in words[1:]:
        cand = f"{cur} {w}"
        if draw.textlength(cand, font=font) <= max_w:
            cur = cand
        else:
            lines.append(cur)
            cur = w
            if len(lines) >= max_lines - 1:
                break
    remaining_idx = sum(len(l.split()) for l in lines)
    tail = " ".join(words[remaining_idx:])
    if tail:
        # Si la ultima linea excede, recortar limpiamente
        while len(tail) > 10 and draw.textlength(tail, font=font) > max_w:
            tail = tail[:-4].rstrip() + "..."
        lines.append(tail)
    return lines[:max_lines]


def prepare_title_overlay(m: dict, args, frame_size: tuple[int, int]):
    """Renderiza una tarjeta/gancho PNG transparente para la parte superior del clip."""
    from PIL import Image, ImageDraw

    copy = resolve_clip_copy(m, getattr(args, "game", "GTA 6"))
    hook_text = copy["hook"].strip()
    if not hook_text:
        return None

    fw, fh = frame_size
    style = getattr(args, "title_style", "box")
    font_size = max(32, int(fw * 0.048))
    font = _load_bold_font(font_size)

    # Lienzo temporal para medir texto
    probe = Image.new("RGBA", (fw, 100), (0, 0, 0, 0))
    pdraw = ImageDraw.Draw(probe)
    max_text_w = int(fw * 0.80)
    lines = _wrap_text(pdraw, hook_text.upper(), font, max_text_w, max_lines=3)
    if not lines:
        return None

    stroke_w = max(3, int(fw * 0.006))
    bbox = pdraw.textbbox((0, 0), "ÁGpqy!", font=font, stroke_width=stroke_w)
    line_h = (bbox[3] - bbox[1]) + max(10, int(font_size * 0.24))
    line_widths = [pdraw.textlength(ln, font=font) for ln in lines]
    text_block_w = int(max(line_widths))
    text_block_h = line_h * len(lines)

    pad_x = max(36, int(fw * 0.042))
    pad_y = max(24, int(font_size * 0.48))
    box_w = min(int(fw * 0.90), text_block_w + 2 * pad_x)
    box_h = text_block_h + 2 * pad_y
    margin = 16

    img = Image.new("RGBA", (box_w + 2 * margin, box_h + 2 * margin), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    if style == "box":
        rect = [margin, margin, margin + box_w, margin + box_h]
        radius = max(18, int(font_size * 0.45))
        # Sombra suave
        draw.rounded_rectangle(
            [rect[0] + 4, rect[1] + 7, rect[2] + 4, rect[3] + 7],
            radius=radius,
            fill=(0, 0, 0, 145),
        )
        # Tarjeta oscura con borde amarillo estilo gaming
        draw.rounded_rectangle(
            rect,
            radius=radius,
            fill=(16, 18, 24, 222),
            outline=(255, 230, 0, 255),
            width=4,
        )

    y = margin + pad_y
    for ln, tw in zip(lines, line_widths):
        x = margin + (box_w - tw) / 2.0
        if style == "box":
            draw.text((x + 2, y + 3), ln, font=font, fill=(0, 0, 0, 190))
            draw.text((x, y), ln, font=font, fill=(255, 255, 255, 255))
        else:
            draw.text(
                (x + 4, y + 5), ln, font=font, fill=(0, 0, 0, 190),
                stroke_width=stroke_w, stroke_fill=(0, 0, 0, 190),
            )
            draw.text(
                (x, y), ln, font=font, fill=(255, 230, 0, 255),
                stroke_width=stroke_w, stroke_fill=(0, 0, 0, 255),
            )
        y += line_h

    tmpdir = Path(tempfile.mkdtemp(prefix="clipper_title_"))
    png_path = tmpdir / "title.png"
    img.save(png_path)

    title_y = float(getattr(args, "title_y", 0.14))
    y_pos = int(np.clip(fh * title_y - img.height / 2.0, 0, max(0, fh - img.height)))
    title_sec = float(getattr(args, "title_sec", 3.5))
    return {"png": png_path, "y": y_pos, "sec": title_sec, "tmpdir": tmpdir}


def export_titles(report: list[dict], out_dir: Path, game: str = "GTA 6", copy_lang: str = "en") -> tuple[Path, Path]:
    """Exporta titulos.md (copiar/pegar) y titulos.csv (hoja de calculo) en out_dir."""
    import csv

    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "titulos.md"
    csv_path = out_dir / "titulos.csv"

    md_lines = [
        f"# Títulos y descripciones listos para publicar ({game})",
        "",
        f"Total de clips: **{len(report)}**",
        "",
    ]

    rows = []
    for idx, m in enumerate(report, 1):
        copy = resolve_clip_copy(m, game, copy_lang=copy_lang)
        clip_name = m.get("clip") or f"clip_{idx:02d}.mp4"
        t_range = f"{_fmt_mmss(m.get('start', 0))} -> {_fmt_mmss(m.get('end', 0))}"
        vis_score = (m.get("vision") or {}).get("score", "")
        tr = ((m.get("whisper") or {}).get("text") or "").strip()

        md_lines += [
            f"## #{idx:02d} — `{clip_name}`",
            f"- **Tramo:** `{t_range}`" + (f" | **Visión:** `{vis_score}/10`" if vis_score != "" else ""),
            f"- **Gancho en video (`--title`):** `{copy['hook']}`",
            f"- **Título (Shorts / Reels):** {copy['titulo']}",
            f"- **Descripción + Hashtags:**",
            "",
            "```text",
            f"{copy['descripcion']}",
            "",
            f"{copy['hashtags']}",
            "```",
        ]
        if tr:
            md_lines.append(f"- **Diálogo detectado (Whisper):** *\"{tr}\"*")
        md_lines.append("")

        rows.append({
            "n": idx,
            "clip": clip_name,
            "start": _fmt_mmss(m.get("start", 0)),
            "end": _fmt_mmss(m.get("end", 0)),
            "hook": copy["hook"],
            "titulo": copy["titulo"],
            "descripcion": copy["descripcion"],
            "hashtags": copy["hashtags"],
            "vision_score": vis_score,
            "audio_score": m.get("score", ""),
        })

    md_path.write_text("\n".join(md_lines), encoding="utf-8")

    fieldnames = ["n", "clip", "start", "end", "hook", "titulo", "descripcion", "hashtags", "vision_score", "audio_score"]
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    return md_path, csv_path


# ---------------------------------------------------------------------------
# 3. DETECTOR DE PERSONAS CON YOLO (ultralytics)
# ---------------------------------------------------------------------------

def _get_yolo(model_name: str):
    if model_name in _YOLO_MODELS:
        return _YOLO_MODELS[model_name]
    try:
        import torch
        from ultralytics import YOLO
    except ImportError as exc:
        raise RuntimeError(
            "Falta ultralytics (YOLO). Instalalo con: pip install ultralytics"
        ) from exc

    device = "mps" if torch.backends.mps.is_available() else "cpu"
    print(f"   cargando YOLO '{model_name}' en {device}...", flush=True)
    model = YOLO(model_name)
    _YOLO_MODELS[model_name] = (model, device)
    return model, device


def person_targets(
    src: Path,
    start: float,
    dur: float,
    size: tuple[int, int],
    fps: float,
    crop_frac: float,
    anchor: float,
    args,
) -> np.ndarray:
    """Devuelve el centro horizontal (0..1) del personaje principal en cada muestra del clip.

    Usa YOLOv8 (clase 0 = persona) sobre fotogramas muestreados a 'fps', priorizando
    continuidad temporal y prominencia en primer plano para no saltar a NPCs de fondo.
    """
    src_w, src_h = size
    det_w = 640
    det_h = max(180, int(round(det_w * src_h / max(src_w, 1))) // 2 * 2)

    cmd = [
        "ffmpeg", "-v", "error", "-ss", f"{max(start, 0.0):.2f}", "-i", str(src),
        "-t", f"{max(dur, 0.2):.2f}", "-an",
        "-vf", f"fps={fps},scale={det_w}:{det_h}",
        "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
    ]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    frame_bytes = det_w * det_h * 3
    n = len(raw) // frame_bytes
    if n == 0:
        return np.array([anchor], dtype=float)

    frames = np.frombuffer(raw[: n * frame_bytes], dtype=np.uint8).reshape(n, det_h, det_w, 3)
    # Ultralytics espera BGR cuando recibe numpy arrays
    bgr_frames = [frames[i][:, :, ::-1] for i in range(n)]

    model, device = _get_yolo(getattr(args, "yolo_model", "yolov8n.pt"))
    conf = float(getattr(args, "yolo_conf", 0.25))

    detections: list[list[tuple[float, float, float, float, float]]] = []
    batch_size = 32
    for b0 in range(0, n, batch_size):
        batch = bgr_frames[b0 : b0 + batch_size]
        results = model.predict(
            batch,
            classes=[0],
            conf=conf,
            device=device,
            imgsz=640,
            verbose=False,
        )
        for r in results:
            boxes = []
            if r.boxes is not None and len(r.boxes) > 0:
                xyxyn = r.boxes.xyxyn.cpu().numpy()
                confs = r.boxes.conf.cpu().numpy()
                for (x1, y1, x2, y2), c in zip(xyxyn, confs):
                    boxes.append((float(x1), float(y1), float(x2), float(y2), float(c)))
            detections.append(boxes)

    # Seguimiento temporal del sujeto principal
    targets: list[float] = []
    prev_x = float(anchor)
    missed = 0
    hold_frames = max(1, int(round(fps * 1.0)))

    for boxes in detections:
        if not boxes:
            missed += 1
            if missed > hold_frames:
                prev_x = 0.85 * prev_x + 0.15 * float(anchor)
            targets.append(prev_x)
            continue

        best_x = prev_x
        best_val = -1e9
        for x1, y1, x2, y2, c in boxes:
            cx = 0.5 * (x1 + x2)
            bw = max(0.0, x2 - x1)
            bh = max(0.0, y2 - y1)
            area = bw * bh
            dist = abs(cx - prev_x)
            # Personaje principal: grande en pantalla, cerca del primer plano (y2 bajo) y continuo
            fg_bonus = 0.25 if y2 > 0.58 else 0.0
            val = (bh * 1.35 + math.sqrt(area) * 1.1 + fg_bonus) * (0.65 + 0.35 * c) - 0.85 * dist
            if val > best_val:
                best_val = val
                best_x = cx

        missed = 0
        prev_x = best_x
        targets.append(best_x)

    return np.clip(np.array(targets, dtype=float), 0.0, 1.0)


# ---------------------------------------------------------------------------
# 4. VISION MULTIMODAL (Modo Agent gratis + Gemini / Anthropic / Ollama)
# ---------------------------------------------------------------------------

def _extract_frames_jpeg(src: Path, start: float, end: float, n_frames: int, width: int = 480) -> list[tuple[float, bytes]]:
    """Extrae n_frames distribuidos en [start, end] como JPEG en memoria."""
    dur = max(end - start, 0.5)
    if n_frames <= 1:
        times = [start + dur * 0.5]
    else:
        margin = min(0.5, dur * 0.08)
        times = np.linspace(start + margin, end - margin, n_frames).tolist()

    frames: list[tuple[float, bytes]] = []
    for t in times:
        cmd = [
            "ffmpeg", "-v", "error", "-ss", f"{max(t, 0.0):.2f}", "-i", str(src),
            "-frames:v", "1", "-vf", f"scale={width}:-2",
            "-q:v", "4", "-f", "image2pipe", "-vcodec", "mjpeg", "-",
        ]
        data = subprocess.run(cmd, capture_output=True).stdout
        if data:
            frames.append((float(t), data))
    return frames


def export_agent_candidates(src: Path, moments: list[dict], args, top: int, out_dir: Path) -> Path:
    """Genera hojas de contacto (grids de imagenes + transcripcion) para que Antigravity
    pueda ver y puntuar los candidatos gratis y sin usar RAM en Ollama.
    """
    from PIL import Image, ImageDraw, ImageFont

    cand_dir = out_dir / "candidates"
    cand_dir.mkdir(parents=True, exist_ok=True)
    # Limpiar grids anteriores para no mezclar corridas viejas
    for old in cand_dir.glob("grid_*.jpg"):
        old.unlink(missing_ok=True)

    n_frames = max(2, int(getattr(args, "vision_frames", 6)))
    thumb_w, thumb_h = 320, 180
    header_h = 54
    pad = 8
    per_grid = 4

    try:
        font_title = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 19)
        font_sub = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial.ttf", 15)
    except Exception:
        font_title = ImageFont.load_default()
        font_sub = font_title

    rows_imgs = []
    candidates_meta = []

    print(f"   generando hojas de contacto ({len(moments)} candidatos x {n_frames} fotogramas)...", flush=True)
    for idx, m in enumerate(moments, 1):
        frames = _extract_frames_jpeg(src, m["start"], m["end"], n_frames, width=thumb_w)
        row_w = n_frames * thumb_w + (n_frames + 1) * pad
        row_h = header_h + thumb_h + 2 * pad
        row = Image.new("RGB", (row_w, row_h), (20, 22, 26))
        draw = ImageDraw.Draw(row)

        w_info = m.get("whisper") or {}
        transcript = (w_info.get("text") or "").replace("\n", " ").strip()
        short_tr = (transcript[:145] + "...") if len(transcript) > 148 else transcript
        w_score_str = f" | Whisper={w_info.get('score', 0):.1f}" if w_info else ""
        title_line = (
            f"#{idx:02d}  {_fmt_mmss(m['start'])} -> {_fmt_mmss(m['end'])}  "
            f"(pico {_fmt_mmss(m['peak'])}, audio={m['score']}, {m.get('scene', '?')}{w_score_str})"
        )
        draw.text((pad, 6), title_line, fill=(255, 225, 70), font=font_title)
        if short_tr:
            draw.text((pad, 30), f'"{short_tr}"', fill=(220, 225, 232), font=font_sub)
        else:
            draw.text((pad, 30), "(sin dialogo detectado)", fill=(130, 138, 150), font=font_sub)

        for fi, (ft, jpg) in enumerate(frames):
            try:
                im = Image.open(io.BytesIO(jpg)).convert("RGB")
                im.thumbnail((thumb_w, thumb_h))
                x0 = pad + fi * (thumb_w + pad) + (thumb_w - im.width) // 2
                y0 = header_h + (thumb_h - im.height) // 2
                row.paste(im, (x0, y0))
                # Etiqueta de tiempo sobre cada fotograma
                lbl = _fmt_mmss(ft)
                draw.rectangle([x0 + 4, y0 + 4, x0 + 62, y0 + 24], fill=(0, 0, 0))
                draw.text((x0 + 8, y0 + 6), lbl, fill=(255, 255, 255), font=font_sub)
            except Exception:
                continue

        rows_imgs.append(row)
        candidates_meta.append({"candidate_id": idx, "video": str(src), **m})

    grid_paths: list[str] = []
    for g0 in range(0, len(rows_imgs), per_grid):
        chunk = rows_imgs[g0 : g0 + per_grid]
        gw = max(r.width for r in chunk)
        gh = sum(r.height for r in chunk) + pad * (len(chunk) + 1)
        grid = Image.new("RGB", (gw, gh), (12, 13, 16))
        y = pad
        for r in chunk:
            grid.paste(r, (0, y))
            y += r.height + pad
        gp = cand_dir / f"grid_{g0 // per_grid + 1:02d}.jpg"
        grid.save(gp, quality=88)
        grid_paths.append(str(gp))

    payload = {
        "video": str(src),
        "game": getattr(args, "game", "GTA 6"),
        "target_top": top,
        "next_n": int(getattr(args, "_next_n", 1)),
        "grids": grid_paths,
        "candidates": candidates_meta,
    }
    meta_path = cand_dir / "candidates.json"
    meta_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"   listo: {len(grid_paths)} hojas de contacto guardadas en {cand_dir}/")
    print(f"   dile a Antigravity: \"evalua los candidatos en {meta_path}\" para elegir los mejores {top} clips.")
    return meta_path


def _vision_prompt(m: dict, game: str) -> str:
    tr = (m.get("whisper") or {}).get("text") or ""
    tr_line = f'\nClip transcript: "{tr}"' if tr else "\nTranscript: (no speech)"
    return (
        f"You are a viral gaming Shorts/TikTok editor for {game} (channel: HavocCut).\n"
        f"Look at these sequential frames from a candidate clip ({_fmt_mmss(m['start'])} to {_fmt_mmss(m['end'])}).{tr_line}\n"
        "Rate how exciting, funny, chaotic, or engaging it is as a short vertical clip.\n"
        "Penalize menus, loading screens, pauses, or slow walking.\n"
        "Reply ONLY with valid JSON using this exact schema (ALL copy in English):\n"
        '{"score": 0.0, "hook": "very short punchy uppercase hook (max 6 words) for top of video", '
        '"titulo": "viral English Shorts/Reels title", '
        '"descripcion": "short engaging English description with a question", '
        '"hashtags": "#GTA6 #GTAVI #HavocCut #Gaming #Shorts", "razon": "short reason"}'
    )


def _parse_json_obj(raw_text: str) -> dict:
    raw_text = (raw_text or "").strip()
    m = re.search(r"\{.*\}", raw_text, re.DOTALL)
    if not m:
        raise ValueError(f"Respuesta sin JSON: {raw_text[:120]}")
    obj = json.loads(m.group(0))
    return {
        "score": float(np.clip(float(obj.get("score", 0.0)), 0.0, 10.0)),
        "hook": str(obj.get("hook", "")).strip(),
        "titulo": str(obj.get("titulo", "")).strip(),
        "descripcion": str(obj.get("descripcion", "")).strip(),
        "hashtags": str(obj.get("hashtags", "")).strip(),
        "razon": str(obj.get("razon", "")).strip(),
    }


def _call_anthropic(frames: list[tuple[float, bytes]], prompt: str, model: str) -> dict:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError("Falta ANTHROPIC_API_KEY en el entorno.")
    content = []
    for _, jpg in frames:
        content.append({
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/jpeg",
                "data": base64.b64encode(jpg).decode("ascii"),
            },
        })
    content.append({"type": "text", "text": prompt})
    body = json.dumps({
        "model": model,
        "max_tokens": 250,
        "messages": [{"role": "user", "content": content}],
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=body,
        headers={
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    return _parse_json_obj(text)


def _call_gemini(frames: list[tuple[float, bytes]], prompt: str, model: str) -> dict:
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("Falta GEMINI_API_KEY en el entorno.")
    if model.startswith("claude"):
        model = "gemini-2.5-flash"
    parts = [
        {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(jpg).decode("ascii")}}
        for _, jpg in frames
    ]
    parts.append({"text": prompt})
    body = json.dumps({
        "contents": [{"parts": parts}],
        "generationConfig": {"responseMimeType": "application/json"},
    }).encode("utf-8")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    req = urllib.request.Request(url, data=body, headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    return _parse_json_obj(text)


def _call_ollama(frames: list[tuple[float, bytes]], prompt: str, model: str) -> dict:
    if model.startswith("claude"):
        model = "qwen2.5vl:7b"
    body = json.dumps({
        "model": model,
        "stream": False,
        "format": "json",
        "messages": [{
            "role": "user",
            "content": prompt,
            "images": [base64.b64encode(jpg).decode("ascii") for _, jpg in frames],
        }],
    }).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:11434/api/chat",
        data=body,
        headers={"content-type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return _parse_json_obj(data["message"]["content"])


def _score_candidate_vision(src: Path, m: dict, args, provider: str) -> dict:
    frames = _extract_frames_jpeg(src, m["start"], m["end"], int(args.vision_frames), width=512)
    if not frames:
        return {"score": 0.0, "titulo": "", "razon": "sin fotogramas"}
    prompt = _vision_prompt(m, args.game)
    if provider == "anthropic":
        return _call_anthropic(frames, prompt, args.vision_model)
    if provider == "gemini":
        return _call_gemini(frames, prompt, args.vision_model)
    if provider == "ollama":
        return _call_ollama(frames, prompt, args.vision_model)
    raise ValueError(f"Proveedor de vision desconocido: {provider}")


# ---------------------------------------------------------------------------
# 5. RERANKING COMBINADO (Audio/Movimiento + Whisper + Vision)
# ---------------------------------------------------------------------------

def rerank(src: Path, moments: list[dict], args, top: int, out_dir: Path | None = None) -> list[dict]:
    """Reordena y filtra candidatos usando Whisper local y/o vision multimodal."""
    if not moments:
        return []

    out_dir = out_dir or Path(getattr(args, "out", "clips"))

    # Paso 1: Whisper local
    if getattr(args, "whisper", False) or getattr(args, "subs", False):
        t0 = time.time()
        for i, m in enumerate(moments, 1):
            m["whisper"] = transcribe_clip(src, float(m["start"]), float(m["end"]), args)
            print(f"\r   Whisper: {i}/{len(moments)} candidatos ({time.time() - t0:.0f}s)", end="", flush=True)
        print()

    # Paso 2: Vision multimodal
    used_vision_api = False
    if getattr(args, "vision", False):
        provider = resolve_vision_provider(args)
        if provider == "agent":
            export_agent_candidates(src, moments, args, top, out_dir)
            # Marcamos que se exportaron para evaluacion externa (Antigravity)
            setattr(args, "_agent_vision_exported", True)
            return moments
        used_vision_api = True
        t0 = time.time()
        jobs = max(1, int(getattr(args, "vision_jobs", 4)))
        with cf.ThreadPoolExecutor(max_workers=jobs) as ex:
            futs = {ex.submit(_score_candidate_vision, src, m, args, provider): i for i, m in enumerate(moments)}
            for k, fut in enumerate(cf.as_completed(futs), 1):
                idx = futs[fut]
                try:
                    moments[idx]["vision"] = fut.result()
                except Exception as exc:
                    print(f"\n   aviso vision #{idx + 1}: {exc}", file=sys.stderr)
                    moments[idx]["vision"] = {"score": 0.0, "titulo": "", "razon": f"error: {exc}"}
                print(f"\r   Vision ({provider}): {k}/{len(moments)} ({time.time() - t0:.0f}s)", end="", flush=True)
        print()

        vmin = float(getattr(args, "vision_min", 3.0))
        if vmin > 0:
            kept = [m for m in moments if (m.get("vision") or {}).get("score", 0.0) >= vmin]
            if kept:
                moments = kept

    # Paso 3: Normalizar audio (0..10) y combinar pesos activos
    raw_scores = np.array([float(m["score"]) for m in moments], dtype=float)
    s_min, s_max = float(raw_scores.min()), float(raw_scores.max())
    span = max(s_max - s_min, 1e-6)

    w_a = float(getattr(args, "w_audio", 0.3))
    w_t = float(getattr(args, "w_text", 0.2)) if getattr(args, "whisper", False) else 0.0
    w_v = float(getattr(args, "w_vision", 0.5)) if used_vision_api else 0.0
    w_sum = max(w_a + w_t + w_v, 1e-6)

    for m in moments:
        a_norm = 5.0 + 5.0 * ((float(m["score"]) - s_min) / span) if s_max > s_min else 7.0
        t_norm = float((m.get("whisper") or {}).get("score", 0.0))
        v_norm = float((m.get("vision") or {}).get("score", 0.0))
        final = (w_a * a_norm + w_t * t_norm + w_v * v_norm) / w_sum
        m["final"] = round(final, 2)

    ranked = sorted(moments, key=lambda m: m["final"], reverse=True)[:top]
    return sorted(ranked, key=lambda m: m["start"])
