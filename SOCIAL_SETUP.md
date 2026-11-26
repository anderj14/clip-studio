# Configurar Instagram Reels y TikTok en Clip Studio

Ambos usan las **APIs oficiales** (sin riesgo de shadowban por cookies/bots). Una vez configurados, puedes publicar desde la pestaña **Publicación** en http://127.0.0.1:8765 o desde terminal (`./clip.sh ig` y `./clip.sh tiktok`).

---

## 1. Instagram Reels (100% automático y público vía `rupload`)

### Requisitos previos
- Tu cuenta de Instagram debe estar en modo **Cuenta Profesional** (*Configuración → Tipo de cuenta y herramientas → Cambiar a cuenta profesional → Creador o Empresa*).

### Pasos (una sola vez, ~5 minutos — Instagram Unified Login)
1. Entra a [Meta for Developers](https://developers.facebook.com/) → **Mis apps → Crear app**.
2. Elige caso de uso **Instagram** / **Negocios** (*Business*) y ponle nombre (ej. `Clip Studio Publisher`).
3. En **Roles de la app → Roles → Agregar personas**, agrega tu usuario como **Evaluador de Instagram** (*Instagram Tester*) y acepta la invitación desde Instagram Web (*Configuración → Permisos de sitios web → Invitaciones de evaluador*).
4. Ve a **Casos de uso → Personalizar** (*API setup with Instagram / Unified login*) → **2. Genera identificadores de acceso** → **Agregar cuenta**, autoriza tu cuenta profesional y copia el token (`IG...`).
5. Abre **Clip Studio** (`http://127.0.0.1:8765`) → **Publicación → Instagram Reels**:
   - **Instagram User ID:** escribe `me` *(se resuelve automáticamente cuando el token empieza con `IG...`; si usas un token `EAA...` de Facebook Login, pega tu ID numérico `178414...`)*.
   - **Meta Access Token:** pega el token y pulsa **Guardar**.

### Comandos
```bash
./clip.sh ig --dry-run      # simula sin publicar
./clip.sh ig --limit 2      # publica los próximos 2 Reels en Instagram
```

---

## 2. TikTok (envío a Borradores / Inbox sin auditoría)

TikTok bloquea la publicación pública directa hasta que pasas su revisión de app, **pero el modo Borradores (`inbox`) funciona de inmediato**: sube el video limpio a tu cuenta y te llega notificación al celular para agregar música en tendencia y publicar en 2 segundos.

### Pasos (una sola vez, ~5 minutos)
1. Entra a [TikTok for Developers](https://developers.tiktok.com/) → **Manage apps → Create an app**.
2. Ponle nombre (ej. `HavocCut Studio`) y agrega el producto **Content Posting API** (con scope `video.upload`) y **Login Kit**.
3. En **Redirect URI** de Login Kit agrega exactamente:
   ```text
   http://127.0.0.1:8766/callback
   ```
4. En **Sandbox** (o *Target users*), agrega tu cuenta de TikTok de HavocCut como usuario de prueba.
5. Copia tu **Client Key** y **Client Secret**.
6. Abre **HavocCut Studio** (`http://127.0.0.1:8765`) → **Publicar → TikTok** → pega ambos datos, dale **Guardar** y luego haz clic en **Autorizar TikTok** (o corre `./clip.sh tiktok --auth`).

### Comandos
```bash
./clip.sh tiktok --auth       # autoriza tu cuenta (una sola vez)
./clip.sh tiktok --dry-run    # simula el envío
./clip.sh tiktok --limit 3    # envía 3 clips a tus Borradores (Inbox) de TikTok
```

*(En la pestaña **Publicar → TikTok** de HavocCut Studio tienes además un botón **Copiar** junto a cada clip con el caption + hashtags `#fyp` listos para pegar en el celular).*
