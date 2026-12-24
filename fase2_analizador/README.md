# Analizador Automático — Fase 2 (`fase2_analizador`)

Módulo Python para ejecutar en OCI ARM (`systemd`), leyendo grabaciones en **Google Drive** y registrando ventas en **`Control_Negocio_IA`** (con puente opt-in a SQLite `data/negocio.db`).

## Requisitos
- Python 3.10+, `av` (PyAV) y `Pillow`.
- Backend Google: `google_api` con Service Account (`pip install -r fase2_analizador/requirements.txt`) o CLIs `gdrive`/`gsheets`.
- Clave Gemini: `GEMINI_FREE_API_KEY` (modo Free-only 24/7 por defecto).

## Arquitectura vigente (`Carril 1 90 min` + `Carril 2 Cola`)
- **Carril 1 (triaje audio):** paquetes de `90.0` min (`maxGroupActiveMin: 95.0`), MP3 mono `16 kbps` (~`10.8 MB`), cadena `["gemini-3.6-flash", "gemini-3.8-flash"]`.
- **Carril 2 (verificación visual + audio):** cola persistente atómica `data/cola_carril2.json`, lotes de hasta `12` clips / `660 s` (`1.0 FPS`), cadena `["gemini-4-helium", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"]`.
- **Gemini Files API:** se activa automáticamente cuando un MP3 o MP4 supera `filesApiThresholdMB` (`8.5 MB`), con polling `ACTIVE`, `file_data`, `videoMetadata.fps`, `promptTokenCount` en logs y `DELETE` en `finally`.
- **Anti-mezcla:** márgenes `12 s` / `22 s`, fusión de solapes por archivo, separador en silencio de `3.0 s` (`CLIP V2 | VENTANA NUEVA | NO UNIR CON V1`), sello `[V1]`/`[V2]` en esquina superior derecha y validación determinista de `clip_id` y duración.
- **Operación 24/7 Free-only:** sin ventana `03:20–03:45`; `op_date` usa corte `00:00 America/Lima` y `FreeTierCircuitBreaker` desbloquea modelos pasivamente al cambiar la fecha en `America/Los_Angeles`.

## Uso rápido
```bash
python3 -m fase2_analizador --list-only
python3 -m fase2_analizador --dry-run --limit 2
python3 -m fase2_analizador --run-cycle
python3 -m fase2_analizador --watch
python3 -m unittest discover -s tests -v
```
