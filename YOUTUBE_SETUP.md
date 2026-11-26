# Configurar subidas automáticas a YouTube (`upload.py`)

Esta configuración se hace **una sola vez** (toma ~3 minutos) y es 100% gratuita usando la API oficial de YouTube.

## Paso 1 — Crear proyecto y habilitar la API
1. Entra a [Google Cloud Console](https://console.cloud.google.com/) con la cuenta de Google de tu canal de YouTube.
2. Crea un proyecto nuevo (por ejemplo `clip-studio-uploader`) y selecciónalo.
3. En el menú izquierdo ve a **APIs y servicios → Biblioteca** (*APIs & Services → Library*).
4. Busca **YouTube Data API v3** y haz clic en **Habilitar** (*Enable*).

## Paso 2 — Configurar pantalla de consentimiento OAuth
1. Ve a **APIs y servicios → Pantalla de consentimiento de OAuth** (*Google Auth Platform / OAuth consent screen*).
2. Elige tipo **Externo** (*External*) y pon el nombre de la app (ej. `Clip Studio Uploader`) y tu correo.
3. En **Público / Usuarios de prueba** (*Test users*), agrega **tu propio correo de Gmail** (el dueño del canal de YouTube). **Sin este paso Google rechazará el login.**

## Paso 3 — Descargar `client_secret.json`
1. Ve a **APIs y servicios → Credenciales** (*Credentials*).
2. Haz clic en **+ Crear credenciales → ID de cliente de OAuth**.
3. En tipo de aplicación elige **App de escritorio** (*Desktop app*), ponle un nombre y créala.
4. Descarga el archivo JSON y guárdalo en la raíz del proyecto con el nombre exacto:
   ```text
   ./client_secret.json
   ```
   *(Nunca subas `client_secret.json` ni `youtube_token*.json` a GitHub ni los compartas).*

## Paso 4 — Primera autorización y pruebas
1. Verifica primero en modo simulación (no sube nada):
   ```bash
   ./clip.sh subir --dry-run
   ```
2. Sube tu primer clip (la primera vez se abrirá el navegador para autorizar tu canal de YouTube y quedará guardado `youtube_token.json`):
   ```bash
   ./clip.sh subir --limit 1
   ```
3. Para programar varios clips escalonados (ej. 1 por día a las 18:00 hora local):
   ```bash
   ./clip.sh programar "2026-11-25 18:00" 24h
   ```

## Notas importantes de YouTube
- **Cuota gratis:** 10,000 unidades/día = hasta **6 Shorts por día** (`1,600` unidades cada subida).
- **Historial automático:** cada clip subido se guarda en `clips/subidos.json` para que nunca se repita.
- **Modo Prueba vs. Público automático:** mientras tu app de Google Cloud esté sin auditoría de YouTube API Services, YouTube bloqueará como **`private`** los videos subidos por API. Puedes:
  - Subir todo automático con `./clip.sh subir` (ya con título, descripción, `#Shorts` y categoría Gaming) y luego solo cambiar la visibilidad a Público/Programado en YouTube Studio en 10 segundos; **o**
  - Llenar el formulario gratuito de verificación de YouTube API Services desde Google Cloud Console para poder publicar directo en `public` o con `publishAt` sin intervención manual.
