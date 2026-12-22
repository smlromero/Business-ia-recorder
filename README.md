# Business-ia-recorder

Sistema ligero para capturar video y audio en caja con una cámara **TP-Link Tapo C210** en una laptop Windows (4 GB RAM), respaldar bloques en **Google Drive** y analizar ventas con **Gemini + Google Sheets**.

## Estado del proyecto

### Fase 1: Captura automática + Respaldo en Google Drive (En producción)
- **Grabación (`TapoGrabador.exe`):** H.264 2K + `AAC` con `FFmpeg` (~39 MB RAM), sin recodificar.
- **Horarios:** L-V `05:30–22:30`; Sáb y Dom `24 horas` (bloques de 30 min).
- **Drive (`rclone`):** sube bloques, sincroniza `indice_general.csv` + `indice_YYYY-MM-DD.csv` y retiene 7 días.
- **Panel (`TapoPanel.exe`):** WinForms en español + VLC (`--live` / `--live-lite`).

### Fase 2: Analizador Audio-First + Multi-Modelo en OCI ARM (En producción)
- **Google Sheet `Control_Negocio_IA`:** `Movimientos_Caja`, `Catalogo_Detectado`, `Resumen_Diario` y `Videos_Procesados`.
- **Audio-First (`motion_filter.py`):** sin ROI; PyAV tolerante a paquetes corruptos, filtra micro-clips `< 1 min` y crea MP3 `16 kbps`.
- **Flujo híbrido (`analyzer.py`):** Paso 1 agrupa `2 h` / `65 min` (`AUDIO_DIRECTO` si todo está claro); Paso 2 verifica dudas en lotes dinámicos (`<= 10 clips` / `360 s` / `9.5 MB`).
- **Resiliencia (`gemini_client.py`):** rotación Free por modelo, `FASE2_FORCE_FREE_ONLY`, `Paid Flex` opcional, timeout `300 s`, reintentos `25 s + 180 s` y caché Paso 1.

## Archivos principales
- `TapoCommon.cs`, `TapoGrabador.cs`, `TapoPanel.cs`, `config.example.json`, `build.ps1` — Fase 1 (Windows).
- `fase2_analizador/` — Módulo Python Fase 2 (ver [fase2_analizador/README.md](fase2_analizador/README.md)).
- `fase2_config.example.json` y `docs/SPEC_AUTOMATIZACION_FASE2.md` — Plantilla y spec de Fase 2.
- `tests/` — Suite offline (`52` tests).
- `AGENTS.md` — Memoria técnica del proyecto.

## Ejecución rápida
```powershell
.\build.ps1 -Deploy # Fase 1 (Windows)
```
```bash
python3 -m fase2_analizador --dry-run --limit 4
python3 -m fase2_analizador --run-cycle
python3 -m fase2_analizador --watch
```
