#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$SCRIPT_DIR/.venv/bin/python"
CLIPPER="$SCRIPT_DIR/clipper.py"
DOWNLOADER="$SCRIPT_DIR/download.py"
UPLOADER="$SCRIPT_DIR/upload.py"
UPLOADER_IG="$SCRIPT_DIR/upload_instagram.py"
UPLOADER_TT="$SCRIPT_DIR/upload_tiktok.py"
LIVE_WATCH="$SCRIPT_DIR/live_watch.py"
AUTOPILOT="$SCRIPT_DIR/autopilot.py"
WEBAPP="$SCRIPT_DIR/web.py"
OUT_DIR="${CLIP_OUT:-clips}"
GAME="${CLIP_GAME:-GTA 6}"

if [[ ! -x "$PY" ]]; then
  echo "Error: no se encontro el entorno virtual en $PY" >&2
  exit 1
fi

cd "$SCRIPT_DIR"

usage() {
  cat <<'EOF'
clip.sh - Comandos cortos para descargar, detectar y cortar clips

Uso:
  ./clip.sh descargar <URL> [opciones]        Descarga video de YouTube a videos/
  ./clip.sh analizar <video> [top] [flags]    Paso 1: analiza + Whisper + hojas de contacto (default top=10)
  ./clip.sh seguir <video> [top] [flags]      Continua buscando clips DESPUES del ultimo clip (sin repetir)
  ./clip.sh cortar [flags]                    Paso 3: corta clips/moments.json con YOLO + subs + gancho
  ./clip.sh rapido <video> [top] [flags]      Todo en 1 paso (sin revision visual: Whisper + YOLO + subs)
  ./clip.sh preview [flags]                   Genera imagenes preview del encuadre 9:16
  ./clip.sh titulos [flags]                   Regenera clips/titulos.md y .csv sin volver a cortar
  ./clip.sh subir [flags]                     Sube clips pendientes a YouTube Shorts (ver YOUTUBE_SETUP.md)
  ./clip.sh programar "<FECHA>" [cada] [fl.]  Programa subidas escalonadas en YouTube (ej: "2026-11-25 09:00" 6h)
  ./clip.sh ig [flags]                        Publica clips pendientes en Instagram Reels (ver SOCIAL_SETUP.md)
  ./clip.sh tiktok [flags]                    Envia clips a Borradores de TikTok (--auth para autorizar)
  ./clip.sh live <URL> [min_bloque] [flags]   Monitor continuo de directo (bloques de 60 min, borra el crudo)
  ./clip.sh autopilot [status|run] [flags]    Cola inteligente / Auto-Piloto multi-canal (sin solapar horarios)
  ./clip.sh ui [puerto]                       Abre la interfaz web local Clip Studio (default: 8765)
  ./clip.sh limpiar [todo]                    Limpia clips/ (mantiene .cache y progreso; 'todo' borra todo)

Alias cortos:
  dl = descargar | scan = analizar | next = seguir | render = cortar | auto = rapido | up = subir | web = ui

Variables opcionales:
  CLIP_OUT=otra_carpeta CLIP_GAME="GTA 6" ./clip.sh ...

Ejemplos:
  ./clip.sh descargar "https://www.youtube.com/watch?v=XXXX" --duration 1:00:00
  ./clip.sh analizar videos/gameplay-1.mp4 12
  ./clip.sh cortar
  ./clip.sh subir --dry-run
  ./clip.sh programar "2026-11-25 18:00" 24h
EOF
}

cmd="${1:-help}"
if [[ $# -gt 0 ]]; then
  shift
fi

case "$cmd" in
  descargar|dl)
    if [[ $# -lt 1 ]]; then
      echo "Uso: ./clip.sh descargar <URL> [opciones de download.py]" >&2
      exit 1
    fi
    exec "$PY" "$DOWNLOADER" "$@"
    ;;

  analizar|scan)
    if [[ $# -lt 1 ]]; then
      echo "Uso: ./clip.sh analizar <video_o_carpeta> [top] [flags extra]" >&2
      exit 1
    fi
    src="$1"
    shift
    top_args=(--top 10)
    if [[ $# -gt 0 && "$1" =~ ^[0-9]+$ ]]; then
      top_args=(--top "$1")
      shift
    fi
    exec "$PY" "$CLIPPER" "$src" \
      "${top_args[@]}" --pool 3 \
      --whisper --vision --vision-provider agent \
      --game "$GAME" --out "$OUT_DIR" "$@"
    ;;

  seguir|next)
    if [[ $# -lt 1 ]]; then
      echo "Uso: ./clip.sh seguir <video_o_carpeta> [top] [flags extra]" >&2
      exit 1
    fi
    src="$1"
    shift
    top_args=(--top 5)
    if [[ $# -gt 0 && "$1" =~ ^[0-9]+$ ]]; then
      top_args=(--top "$1")
      shift
    fi
    exec "$PY" "$CLIPPER" "$src" \
      "${top_args[@]}" --pool 2 --continue --window 15 \
      --whisper --vision --vision-provider agent \
      --game "$GAME" --out "$OUT_DIR" "$@"
    ;;

  cortar|render)
    moments="$OUT_DIR/moments.json"
    if [[ ! -f "$moments" ]]; then
      echo "Error: no existe $moments. Corre primero './clip.sh analizar <video>' y evalua los candidatos." >&2
      exit 1
    fi
    exec "$PY" "$CLIPPER" \
      --from-json "$moments" \
      --framing follow --subs --title \
      --game "$GAME" --out "$OUT_DIR" "$@"
    ;;

  rapido|auto)
    if [[ $# -lt 1 ]]; then
      echo "Uso: ./clip.sh rapido <video_o_carpeta> [top] [flags extra]" >&2
      exit 1
    fi
    src="$1"
    shift
    top_args=(--top 8)
    if [[ $# -gt 0 && "$1" =~ ^[0-9]+$ ]]; then
      top_args=(--top "$1")
      shift
    fi
    exec "$PY" "$CLIPPER" "$src" \
      "${top_args[@]}" --pool 2 \
      --whisper --framing follow --subs --title \
      --game "$GAME" --out "$OUT_DIR" "$@"
    ;;

  preview)
    moments="$OUT_DIR/moments.json"
    if [[ ! -f "$moments" ]]; then
      echo "Error: no existe $moments." >&2
      exit 1
    fi
    exec "$PY" "$CLIPPER" \
      --from-json "$moments" \
      --framing follow --preview \
      --out "$OUT_DIR" "$@"
    ;;

  titulos)
    moments="$OUT_DIR/moments.json"
    if [[ ! -f "$moments" ]]; then
      echo "Error: no existe $moments." >&2
      exit 1
    fi
    exec "$PY" "$CLIPPER" \
      --from-json "$moments" \
      --dry-run --game "$GAME" --out "$OUT_DIR" "$@"
    ;;

  subir|up)
    moments="$OUT_DIR/moments.json"
    if [[ ! -f "$moments" ]]; then
      echo "Error: no existe $moments. Corta primero tus clips con './clip.sh cortar'." >&2
      exit 1
    fi
    exec "$PY" "$UPLOADER" --json "$moments" --game "$GAME" "$@"
    ;;

  programar|sched)
    if [[ $# -lt 1 ]]; then
      echo "Uso: ./clip.sh programar \"YYYY-MM-DD HH:MM\" [cada: 24h|12h|8h] [flags extra]" >&2
      exit 1
    fi
    when="$1"
    shift
    every="24h"
    if [[ $# -gt 0 && ! "$1" == -* ]]; then
      every="$1"
      shift
    fi
    moments="$OUT_DIR/moments.json"
    if [[ ! -f "$moments" ]]; then
      echo "Error: no existe $moments." >&2
      exit 1
    fi
    exec "$PY" "$UPLOADER" --json "$moments" --game "$GAME" --schedule "$when" --every "$every" "$@"
    ;;

  ig|instagram)
    moments="$OUT_DIR/moments.json"
    if [[ ! -f "$moments" ]]; then
      echo "Error: no existe $moments." >&2
      exit 1
    fi
    exec "$PY" "$UPLOADER_IG" --json "$moments" --game "$GAME" "$@"
    ;;

  tiktok|tt)
    if [[ "${1:-}" == "--auth" ]]; then
      exec "$PY" "$UPLOADER_TT" "$@"
    fi
    moments="$OUT_DIR/moments.json"
    if [[ ! -f "$moments" ]]; then
      echo "Error: no existe $moments." >&2
      exit 1
    fi
    exec "$PY" "$UPLOADER_TT" --json "$moments" --game "$GAME" "$@"
    ;;

  live|watch)
    if [[ $# -lt 1 ]]; then
      echo "Uso: ./clip.sh live <URL_DIRECTO> [min_por_bloque=60] [flags extra]" >&2
      exit 1
    fi
    url="$1"
    shift
    bmin="60"
    if [[ $# -gt 0 && "$1" =~ ^[0-9]+$ ]]; then
      bmin="$1"
      shift
    fi
    exec "$PY" "$LIVE_WATCH" "$url" --block-min "$bmin" "$@"
    ;;

  autopilot|auto-pilot|cola)
    sub="${1:-status}"
    if [[ $# -gt 0 ]]; then
      shift
    fi
    exec "$PY" "$AUTOPILOT" "$sub" "$@"
    ;;

  ui|web)
    port="8765"
    if [[ $# -gt 0 && "$1" =~ ^[0-9]+$ ]]; then
      port="$1"
      shift
    fi
    exec "$PY" "$WEBAPP" --port "$port" "$@"
    ;;

  limpiar|clean)
    if [[ "${1:-}" == "todo" ]]; then
      rm -rf "$OUT_DIR"
      echo "Carpeta $OUT_DIR eliminada por completo (incluida .cache)."
    else
      if [[ -d "$OUT_DIR" ]]; then
        find "$OUT_DIR" -mindepth 1 -maxdepth 1 ! -name ".cache" -exec rm -rf {} +
      fi
      echo "Clips y candidatos limpiados en $OUT_DIR/ (se mantuvo .cache)."
    fi
    ;;

  help|-h|--help)
    usage
    ;;

  *)
    echo "Comando desconocido: $cmd" >&2
    echo ""
    usage
    exit 1
    ;;
esac
