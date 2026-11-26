| Comando | Qué hace |
| --- | --- |
| `./clip.sh descargar "<URL>"` | Descarga un video de YouTube en `videos/` (alias: `dl`) |
| `./clip.sh analizar videos/gameplay-1.mp4 10` | Analiza + Whisper + hojas de contacto para que yo evalúe y arme los títulos (alias: `scan`) |
| `./clip.sh cortar` | Corta los ganadores de `clips/moments.json` con YOLO + subtítulos + gancho superior + `titulos.md`/`.csv` (alias: `render`) |
| `./clip.sh rapido videos/gameplay-1.mp4 8` | Todo en 1 paso sin revisión visual (audio + Whisper + YOLO + subtítulos) (alias: `auto`) |
| `./clip.sh titulos` | Regenera `clips/titulos.md` y `clips/titulos.csv` al instante si editaste algún texto en `moments.json` |
| `./clip.sh preview` | Genera imágenes de vista previa del recorte 9:16 |
| `./clip.sh limpiar` | Borra los clips/candidatos pero conserva `.cache` (usa `./clip.sh limpiar todo` para borrar también la caché) |