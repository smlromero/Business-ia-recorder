# Analizador Automático — Fase 2 (`fase2_analizador`)

Módulo Python para ejecutar en OCI ARM (`systemd`), leyendo grabaciones en **Google Drive** y registrando ventas en **`Control_Negocio_IA`**.

## Requisitos
- Python 3.10+, `av` (PyAV) y `Pillow`.
- Backend Google: `google_api` con Service Account (`pip install -r fase2_analizador/requirements.txt`) o CLIs `gdrive`/`gsheets`.
- Claves Gemini (`/v1beta/openai/`): `GEMINI_FREE_API_KEY` (principal) y `GEMINI_PAID_KEY_V2` (respaldo Paid Flex/Batch opcional).

## Configuración
Usa `fase2_config.json` (desde `../fase2_config.example.json`) o `fase2.env`:
- **Modelos:** `geminiModel`, `reasoningEffort`, `audioModel`/`audioFreeModels`, `visualModel`/`visualFreeModels`, `paidModel`, `forceFreeOnly`.
- **Audio-First:** `audioBitrateBps` (`16000`), `groupHours` (`2.0`), `maxGroupActiveMin` (`65.0`), `minVideoDurationMin` (`1.0`).
- **Video y resiliencia:** `visualBatchSize` (`10`), `visualBatchMaxDurationSec` (`360.0`), `maxInlineClipMB` (`9.5`), timeout `300 s`, reintento `25 s + 180 s`.
- **Variables `FASE2_*`:** `DRIVE_FOLDER_ID`, `SPREADSHEET_ID`, `GOOGLE_BACKEND`, `GOOGLE_CREDENTIALS_FILE`, `GEMINI_MODEL`, `THINKING_LEVEL`, `SERVICE_TIER`, `FORCE_FREE_ONLY`, `AUDIO_MODEL`, `AUDIO_FREE_MODELS`, `VISUAL_MODEL`, `VISUAL_FREE_MODELS`, `PAID_MODEL`.

## Uso rápido
```bash
python3 -m fase2_analizador --list-only
python3 -m fase2_analizador --dry-run --limit 2
python3 -m fase2_analizador --group-hours 2 --thinking medium
python3 -m fase2_analizador --run-cycle
python3 -m fase2_analizador --watch
python3 -m unittest discover -s tests
```

## Flujo Audio-First y `--watch`
1. Inspecciona audio con PyAV tolerante a paquetes corruptos; micro-clips `< 1 min` -> `SIN_MOVIMIENTO` (`costo IA = 0`).
2. **Paso 1:** audio continuo `16 kbps` (hasta `65 min`); registra claras como `AUDIO_DIRECTO` y envía a video solo dudas o pago sin pista auditiva.
3. **Paso 2:** lotes dinámicos (`<= 10 clips` / `360 s` / `9.5 MB`), con caché de Paso 1 ante `503`.
4. **Orquestador:** `ProcessLock`, carriles `HOY (< 23:00)` vs `BACKLOG`, reinicio `RPD` Pacífico, Circuit Breaker por modelo, pacing `60 s` y 3 capas (`maxFileRetries: 3`).
