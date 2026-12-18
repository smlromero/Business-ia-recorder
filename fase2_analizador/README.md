# Analizador Automático — Fase 2 (`fase2_analizador`)

Módulo en Python diseñado para ejecutarse en la nube o en otra PC (sin consumir memoria ni CPU de la laptop de la tienda), leyendo las grabaciones en **Google Drive** y registrando los resultados en el Google Sheet **`Control_Negocio_IA`**.

## Requisitos
- Python 3.10+
- `av` (PyAV con `libx264`, `aac`, `libmp3lame`) y `Pillow` (`PIL`)
- Acceso a Google Drive y Google Sheets (dos opciones):
  - **Backend oficial `google_api` vía Service Account** *(recomendado para OCI ARM / Linux)*: instala `pip install -r fase2_analizador/requirements.txt` y configura el archivo JSON de credenciales de Service Account.
  - **CLIs autenticados en `PATH` (`cli`)**: `gdrive` y `gsheets`.
- Variables de entorno de Gemini API (`generativelanguage.googleapis.com/v1beta/openai/`):
  - `GEMINI_FREE_API_KEY`: clave principal (ej. Free Tier de Google AI Studio).
  - `GEMINI_PAID_KEY_V2` *(opcional, respaldo automático)*: clave Paid Tier para fallback automático ante `429`/`503` usando **Flex (-50 %)** o **Batch (-50 %)**.

## Configuración
1. Copia [`../fase2_config.example.json`](../fase2_config.example.json) a `fase2_config.json` (ignorado por Git).
2. Verifica `driveFolderId` (`Grabaciones_Negocio` en Drive) y `spreadsheetId` (`Control_Negocio_IA`).
3. Parámetros clave optimizados por defecto:
   - `geminiModel`: `"gemini-4-hydrogen"` (`fallbackModel` opcional).
   - `reasoningEffort` / `thinkingLevel`: `"high"` (configurable por CLI `--thinking low|medium|high|xhigh`).
   - `roiBox`: `[0.40, 0.02, 0.98, 0.57]` (zona de caja, balanza y cliente; excluye reloj digital, estantes estáticos y gato en piso).
   - `motionThresholdRms`: `11.0`, padding `8 s` antes/después, unión `25 s`.
   - `pipelineMode`: `"hybrid"` (Paso 1 audio MP3 agrupado -> Paso 2 verificación visual quirúrgica).
   - `visualConfirmMode`: `"video"` (mini-clip MP4 720p quirúrgico; alternativamente `"keyframes"` con fotos).
   - `visualBatchSize`: `4` y `visualBatchSeparatorSec`: `1.0` (agrupa hasta 4 clips visuales por llamada separados por tarjetas `CLIP V1..V4`).
   - `groupHours`: `2.0` y `maxGroupActiveMin`: `30.0` (agrupa videos consecutivos de hasta 2 h sin pasar de 30 min activos por llamada).
   - `serviceTier`: `"standard"` | `"flex"` | `"batch"`, `paidServiceTier`: `"flex"`, `freeCooldownSec`: `150`, `freeRpmMaxRetries`: `2`, `freeRpmMaxWaitSec`: `60` (Circuit Breaker en RAM `Free -> Paid Flex`: espera `429` RPM cortos `< 60 s`, salta directo a Paid con cooldown de `2.5 min` ante `503`/`504`, y recuerda en RAM si `RPD` diario se agotó en la corrida).
   - **Backend dual y automatización continua (`--watch` / `--run-cycle`):** `googleBackend` (`"auto"` | `"google_api"` | `"cli"`), `googleCredentialsFile`, `operationalCutoffTime` (`"23:00"`), `slaRescueStart` (`"03:20"`), `slaDeadline` (`"03:45"`), `pollIntervalSec` (`900`), `maxWaitBeforeFlushMin` (`150`), `freeMinIntervalSec` (`60`), `minFileAgeSec` (`120`), `maxFileRetries` (`3`), `logsDir` (`"logs"`).
4. Variables de entorno opcionales para sobreescribir config:
   - `FASE2_DRIVE_FOLDER_ID`, `FASE2_SPREADSHEET_ID`, `FASE2_GEMINI_MODEL`, `FASE2_THINKING_LEVEL`, `FASE2_SERVICE_TIER`, `FASE2_GOOGLE_BACKEND`, `FASE2_GOOGLE_CREDENTIALS_FILE`, `GOOGLE_APPLICATION_CREDENTIALS`.

## Uso rápido

```bash
# Listar videos pendientes sin descargar ni gastar Gemini API
python3 -m fase2_analizador --list-only

# Ensayo completo (descarga, revisa audio, ventanas ROI y agrupación 2h sin llamar a Gemini)
python3 -m fase2_analizador --dry-run --from-time 06:30:00 --limit 4

# Flujo híbrido agrupado cada 2 horas con lotes visuales (hasta 4 clips) y Circuit Breaker Free->Paid en RAM
python3 -m fase2_analizador --group-hours 2 --thinking high --visual-batch-size 4

# Probar con thinking low/medium, modo individual (--visual-batch-size 1) o modo visual directo
python3 -m fase2_analizador --thinking low --limit 4
python3 -m fase2_analizador --visual-batch-size 1 --free-cooldown-sec 150 --free-rpm-retries 2
python3 -m fase2_analizador --mode video --fps 1.0 --file caja_2026-12-15_05-30-05_a_06-00-01.mp4

# Comparar 1.0 FPS vs 0.5 FPS sobre una ventana real (sin escribir en Sheets)
python3 -m fase2_analizador --compare-fps --file caja_2026-12-15_06-30-01_a_07-00-01.mp4

# Modo Flex (-50% síncrono en Paid Tier) o Batch API (-50% asíncrono 24h)
python3 -m fase2_analizador --service-tier flex --group-hours 2
python3 -m fase2_analizador --service-tier batch --group-hours 2
python3 -m fase2_analizador --batch-status <batch_id>

# Orquestador automático (un ciclo controlado o servicio continuo 24/7 para systemd)
python3 -m fase2_analizador --run-cycle
python3 -m fase2_analizador --watch

# Ejecutar suite de pruebas unitarias offline
python3 -m unittest discover -s tests
```

## Cómo funciona el flujo híbrido optimizado
1. Lee `Videos_Procesados` y `Catalogo_Detectado` desde Google Sheets ordenando el catálogo de forma determinista al inicio (`role: "system"`) para aprovechar **Implicit Caching** de Gemini 4 (-95 % en prefijos repetidos >= 4,096 tokens).
2. Verifica la pista de audio (`OK` vs `MUDO_CAMARA`/`SIN_PISTA`) y escanea keyframes cada 3 s **solo dentro de la zona `roiBox`**:
   - Bloques sin movimiento -> `SIN_MOVIMIENTO` (`costo IA = 0`).
   - Bloques sin audio usable (`MUDO_CAMARA`) -> ruta visual directa (`video`).
3. Agrupa los bloques con audio en paquetes de hasta **2 horas** (tope `30 min` de audio activo por llamada), concatena sus ventanas en **un solo MP3 mono 16 kHz** (`~25 tok/s`) con mapa exacto de segmentos y ejecuta el **Paso 1** en `gemini-4-hydrogen`.
4. Prepara el **Paso 2 (verificación visual quirúrgica, clips `<= 55 s` con `+20 s` extra al final para captar pagos en caja)** únicamente en:
   - Candidatos de audio que requieren confirmar producto, monto, método de pago o descartar charla/llamada telefónica.
   - Ventanas ROI sostenidas sin diálogo (`>= 40 s`, `>= 15` hits y `peak_rms >= 35.0`), fusionando mitades superpuestas y limitando a las `3` de mayor actividad por archivo.
   - En modo `"video"` agrupa hasta `4` clips por llamada en lotes balanceados separados por pantallas `CLIP V1..V4` (`< 9.5 MB` adaptativo) con mapa de tiempos inverso.
5. Enruta cada llamada mediante el **Circuit Breaker en RAM (`Free -> Paid Flex`)**: espera brevemente ante `429` RPM (`< 60 s`) para aprovechar el Free Tier, salta de inmediato a Paid Flex con cooldown (`150 s`) ante `503`/`504`, y si `Free` reporta límite diario `RPD` recuerda en RAM enviar todo el resto de la corrida directo a Paid Flex.
6. Mapea cada evento verificado a su `archivo_origen`, `hora_exacta` y `minuto_video` reales, deduplica solapes, inserta en `Movimientos_Caja`, actualiza `Catalogo_Detectado`, `Resumen_Diario` y `Videos_Procesados`, y marca `analizado_ia = SI` en `indice_general.csv` e `indice_YYYY-MM-DD.csv` en Drive.

## Modo automático (`--watch`)
- **Concurrencia:** usa candado atómico `ProcessLock` (`<logsDir>/fase2_watch.lock`) y manejo limpio de `SIGTERM`/`SIGINT` para `systemd`.
- **Dos carriles (`America/Lima`):** **Carril 1 (`HOY`, `< 23:00`)** tiene prioridad máxima con SLA `03:45` AM; **Carril 2 (`BACKLOG` / `>= 23:00`)** se drena solo cuando el Carril 1 está vacío y exclusivamente en `FREE`.
- **Ventana dorada y rescate (`03:20–03:45`):** al cambiar la fecha en `America/Los_Angeles`, reinicia el estado `RPD` en RAM y vacía lo pendiente en `FREE`; si aún queda Carril 1 pendiente entre `03:20` y `03:45`, habilita rescate `FREE -> PAID_FLEX`.
- **Pacing `60 s`:** aplica espaciado inicio-a-inicio de `60 s` (`freeMinIntervalSec`) solo en llamadas `FREE` (desactivado en `PAID_FLEX`).
- **Defensa en 3 capas:** (1) elegibilidad estricta en CSV + `Videos_Procesados`, (2) existencia, tamaño y antigüedad `>= 120 s` en Drive, y (3) apertura con PyAV (`duracion > 0`) con hasta `maxFileRetries: 3` antes de marcar `ERROR_ARCHIVO`.
- **Telemetría:** registra eventos diarios en `<logsDir>/quota_stats_YYYY-MM-DD.jsonl`.
