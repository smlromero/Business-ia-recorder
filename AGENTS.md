# Memoria del Proyecto: Business-ia-recorder

Este archivo es la memoria viva del proyecto para que cualquier sesión de Antigravity (en Antigravity Web desde el celular o en cualquier PC) retome exactamente donde quedó la conversación anterior.

## 1. Reglas de interacción con el usuario (OBLIGATORIAS)
- Responder siempre en **español claro y natural**.
- **Antes de cada llamada a una herramienta que pida permiso** (por ejemplo comandos de terminal/shell), explicar primero en tu mensaje visible al usuario qué permiso estás solicitando y para qué sirve, en español sencillo.
- Nunca subir ni exponer credenciales reales (`config.json`, `rclone.conf`, `client_secret*.json`, tokens).

## 2. Contexto del negocio y objetivo
- **Negocio:** Tienda con venta en caja (incluye licores y bebidas en horario nocturno y madrugada los fines de semana).
- **Objetivo:** Grabar las operaciones en caja con una cámara **TP-Link Tapo C210**, respaldar automáticamente en **Google Drive** (~5 TiB disponibles con suscripción Google AI Pro), y en la Fase 2 analizar los videos con **Gemini** para registrar ventas, inventario (calculado **solo a partir de las ventas en caja**, NO mediante fotos a estantes), ingresos/egresos de caja y apoyo en toma de decisiones.

## 3. Estado actual: Fase 1 (COMPLETA Y EN PRODUCCIÓN en la laptop de la tienda)

### Hardware y entorno de la laptop de tienda
- **CPU:** AMD Ryzen 3 3250U (2 núcleos / 4 hilos).
- **RAM:** **4 GB** (3.4 GB utilizables; el sistema debe mantenerse ultraligero).
- **GPU:** AMD Radeon Graphics integrada.
- **Disco `D:`:** ~296 GB libres para almacenamiento temporal y binarios compartidos.
- **SO y cuentas Windows:** Windows 10 Pro con dos cuentas locales activas: `samuel` (administrador) y `Tienda` (cuenta usada en operación diaria). **Agent DVR fue desinstalado por completo** de todos los usuarios.

### Despliegue compartido en `D:\Grabaciones_Negocio\_app\`
- **`TapoGrabador.exe`** (`TapoGrabador.cs` + `TapoCommon.cs`, `.NET Framework 4` WinExe sin consola):
  - Mutex global multiusuario (`Global\TapoNegocioGrabadorMutex` con permisos `Everyone`) para evitar grabaciones duplicadas si `samuel` y `Tienda` tienen sesión abierta simultáneamente.
  - Evita suspensión del sistema mientras graba mediante `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)`.
  - Ejecuta `ffmpeg.exe` (`9.0.2-essentials_build`) en modo copia directa de video (`-c:v copy`, H.264 2K `2304x1296`) + audio `AAC 16 kHz` (`-c:a aac -b:a 64k -ar 16000`), consumiendo ~39 MB RAM combinados en prueba real.
  - **Horario automático (`AUTO`):** Lunes a Viernes `05:30` a `22:30`; Sábado `24 horas`; Domingo `24 horas`.
  - **Bloques continuos de 30 minutos** (`1800s`, `-segment_atclocktime 1`) para evitar cortes a mitad de una venta.
  - Graba en `_en_curso/` y al cerrarse cada bloque lo mueve atómicamente a `D:\Grabaciones_Negocio\YYYY-MM-DD\caja_YYYY-MM-DD_HH-mm-ss_a_HH-mm-ss.mp4`.
- **`TapoPanel.exe`** (`TapoPanel.cs` + `TapoCommon.cs`):
  - Panel visual en español para estado en vivo, modos (`AUTO`, `FORCE_ON`, `FORCE_OFF`), configuración y lanzamiento de **VLC** (`liveStream`).
  - Soporta `--live` y `--live-lite` (abre VLC directo en `stream2` ligero sin abrir el panel y sin modificar la grabación `2K`).
  - Acceso directo `"Ver Cámara en Vivo (Ligera).lnk"` creado en el Escritorio de `samuel` y de `Tienda`.
  - Inicio automático de `TapoGrabador.exe` configurado en la carpeta `Startup` de ambos usuarios (`samuel` y `Tienda`).
- **`rclone.exe` (`v1.76.1`) + `rclone.conf`:**
  - Vinculado con proyecto propio de Google Cloud (`Grabaciones-Tienda`, publicado en Producción, `scope=drive.file`) a la cuenta `smtools.soluciones@gmail.com`.
  - Sube en segundo plano cada `.mp4` terminado con prioridad `BelowNormal` y flags ligeros (`--transfers 1 --checkers 1 --drive-chunk-size 16M --buffer-size 8M`) hacia `gdrive:Grabaciones_Negocio/YYYY-MM-DD/`.
  - Actualiza `subido_drive` de `PENDIENTE` a `SI` en los CSV y sube `indice_YYYY-MM-DD.csv` e `indice_general.csv` a Drive.
  - Borra de `D:` los `.mp4` de más de **7 días** únicamente si `subido_drive == "SI"` (y protección de emergencia a `20 GB` libres).

### Esquema exacto de archivos e índices CSV en Drive (`Grabaciones_Negocio/`)
- **Videos:** `Grabaciones_Negocio/YYYY-MM-DD/caja_YYYY-MM-DD_HH-mm-ss_a_HH-mm-ss.mp4`
- **Índices:** `Grabaciones_Negocio/indice_general.csv` y `Grabaciones_Negocio/YYYY-MM-DD/indice_YYYY-MM-DD.csv`
- **11 columnas exactas (UTF-8 con BOM):**
  `fecha,hora_inicio,hora_fin,duracion_min,tamano_mb,calidad,audio,archivo,ruta_completa,subido_drive,analizado_ia`

## 4. Estado actual: Fase 2 (OPTIMIZADA CON `gemini-4-hydrogen` Y RESPALDO PAID FLEX ACTIVO)

### Recursos creados en Google Drive / Google Sheets
- **Carpeta Drive `Grabaciones_Negocio`:** `1aPczhh_SsgGGryU2OwWrlxZJQplDapQt`
- **Google Sheet único `Control_Negocio_IA`** (dentro de `Grabaciones_Negocio/`, locale `es_MX`, zona horaria `America/Lima`):
  - **Spreadsheet ID:** `11JJzEBCFno73L7HOdcdlp2Hh-4ox9NKla7RzPQjAXGo`
  - **4 pestañas creadas, formateadas y con validaciones:**
    - `Movimientos_Caja`: `fecha`, `hora_exacta`, `tipo_movimiento` (`VENTA`, `INGRESO_MERCADERIA`, `EGRESO_CAJA`, `REVISAR`), `producto`, `cantidad`, `monto_detectado`, `metodo_pago` (`EFECTIVO`, `DIGITAL`, `NO_VISIBLE`), `confianza` (`ALTA`, `MEDIA`, `BAJA`), `archivo_origen`, `minuto_video`, `notas`.
    - `Catalogo_Detectado`: `id_producto`, `nombre_estandar`, `categoria`, `presentacion`, `precio_referencia`, `estado` (`AUTO_DETECTADO` / `OFICIAL`), `primera_vez_visto`, `veces_vendido`.
    - `Resumen_Diario`: `fecha`, `cant_ventas`, `total_ventas`, `ventas_efectivo`, `ventas_digital`, `total_egresos`, `neto_caja`, `pendientes_revisar`, `productos_principales` (con fórmulas `COUNTIFS`/`SUMIFS`).
    - `Videos_Procesados`: `archivo`, `fecha_video`, `hora_inicio`, `duracion_min`, `min_activos`, `audio_estado`, `eventos_detectados`, `modelo_ia`, `procesado_en`, `estado`.

### Arquitectura optimizada (`fase2_analizador/`)
- **`fase2_config.example.json`** (plantilla en Git) y **`fase2_config.json`** (local en `.gitignore`).
- **Autenticación y respaldo (`fase2_analizador/gemini_client.py`):**
  - Usa el endpoint OpenAI-compatible (`/v1beta/openai/chat/completions`) con `Authorization: Bearer` (necesario en este entorno para las claves nuevas `AQ.Ab...` almacenadas en `GEMINI_FREE_API_KEY` (Free) y `GEMINI_PAID_KEY_V2`).
  - Soporta **`gemini-4-hydrogen`** (`reasoning_effort: high` por defecto en pruebas; configurable `low|medium|high|xhigh`, **sin** enviar `temperature` en Gemini 4), **`service_tier="flex"`** (-50 %), **`Batch API`** (`/files` + `/batches`, -50 % asíncrono) y fallback automático **`Free -> Paid (Flex)`** usando `GEMINI_PAID_KEY_V2` (vinculada a proyecto `tienda-ai-proyecto-paid`, Nivel 1 prepago con $10 USD/mes de Google AI Pro aplicados primero antes del depósito prepago de $5 USD).
  - Incluye `timeout=120 s` en estándar (`600 s` en Flex), lectura exacta de `retryDelay` ante `HTTP 429` transitorios y **fast-fail en cuota diaria (`RPD`)** para saltar de inmediato a Paid sin dormir.
  - **Circuit Breaker en RAM (`Free -> Paid Flex`):** `freeCooldownSec: 150`, `freeRpmMaxRetries: 2`, `freeRpmMaxWaitSec: 60` (espera 429 RPM < 60 s, salta a Paid Flex con cooldown de 150 s ante 503/504 y recuerda en RAM si se agotó RPD diario). Variables retiradas: `GEMINI_API_KEY`, `GEMINI_AUTH_KEY` y `GEMINI_PAID_API_KEY`.
- **Filtro ROI y multimedia (`fase2_analizador/motion_filter.py`):**
  - Recorte ROI en caja `[0.40, 0.02, 0.98, 0.57]` (`motionThresholdRms=11.0`, padding `8 s`, merge `25 s`): cubre cliente, balanza y mostrador excluyendo reloj digital, estantes estáticos y mascotas en el piso.
  - Detecta audio real (`OK`) vs silencio digital (`MUDO_CAMARA`, `max_abs <= 16`) vs `SIN_PISTA`.
  - Concatena ventanas activas en MP3 mono 16 kHz 32 kbps con mapa temporal exacto (`extract_concat_audio`, `map_concat_second_to_segment`), comprime clips MP4 720p a `0.5`/`1.0`/`2.0 FPS` (`compress_clip_for_api`) y extrae fotogramas clave (`extract_keyframes`).
- **Flujo híbrido en 2 pasos + agrupación 2 h (`fase2_analizador/analyzer.py`, `prompt_builder.py`):**
  - Ordena determinísticamente `Catalogo_Detectado` dentro de `role: "system"` para activar **Implicit Caching** de Gemini 4 (-95 % en prefijos repetidos >= 4,096 tokens).
  - Agrupa bloques consecutivos con audio en paquetes de hasta **2 horas** (`--group-hours 2`) y tope **30 min activos** (`--max-group-active-min 30`).
  - **Paso 1:** analiza el MP3 agrupado con `gemini-4-hydrogen` (`~25 tok/s`).
  - **Paso 2:** confirma visualmente con mini-clips MP4 720p quirúrgicos acotados a `<= 55 s` (`compute_surgical_clip_bounds`, extendidos `+20 s` al final y deduplicación `window_sec=25 s`, `--visual-mode video` por defecto) o fotogramas (`--visual-mode keyframes`), fusionando mitades silenciosas superpuestas y limitando a máximo `3` verificaciones silenciosas/archivo (`>= 40 s`, `>= 15 hits`, `peak_rms >= 35.0`). En modo `"video"` agrupa hasta 4 clips por llamada (`visualBatchSize: 4`, `visualBatchSeparatorSec: 1.0`) separados por pantallas `CLIP V1..V4` (< 9.5 MB adaptativo) con mapa de tiempos inverso.
  - Videos `MUDO_CAMARA` pasan automáticamente por ruta visual directa; videos vacíos se registran como `SIN_MOVIMIENTO` (`costo IA = 0`).
- **Sincronización (`drive_sync.py` y `sheets_store.py`):** inserta movimientos, actualiza/reutiliza catálogo (recargando `_row` tras crear nuevos ítems), actualiza `Resumen_Diario` y marca `analizado_ia = SI` en `indice_general.csv` e `indice_YYYY-MM-DD.csv` (UTF-8 BOM + CRLF).

### Hallazgos empíricos verificados
- **Audio en cámara Tapo C210:** los bloques iniciales (`05:30–06:00`) tenían silencio digital (`MUDO_CAMARA`); tras activar el micrófono en la app Tapo, desde `06:30` en adelante graba audio real nítido (`OK`, `peak=0.0 dBFS`).
- **Escaneo ROI `[0.40, 0.02, 0.98, 0.57]` sobre bloques reales de `2026-12-15`:**
  - `06:30–08:30`: `06:30` = `11.87 min` (`8` ventanas), `07:00` = `27.57 min` (`13` ventanas), `07:30` = `12.13 min` (`7` ventanas), `08:00` = `10.57 min` (`7` ventanas); el tope de `30 min` permite agrupar `07:30 + 08:00` (`22.70 min`) en una sola llamada de audio.
  - `08:30–10:30`: `08:30` = `6.00 min` (`5` ventanas), `09:00` = `21.10 min` (`14` ventanas), `09:30` = `22.23 min` (`11` ventanas), `10:00` = `27.53 min` (`13` ventanas); agrupa `08:30 + 09:00` (`27.10 min <= 30.0 min`).
- **Comparativa `1.0 FPS` vs `0.5 FPS` (`75 s` de `06:30–07:00` con `gemini-4-hydrogen`, `thinking=high`):**
  - `1.0 FPS`: `4.69 MB`, `16.1 s`, `10,019` tokens entrada, `17` salida, `1,746` thinking.
  - `0.5 FPS`: `3.16 MB` (**-33 % peso**), `23.9 s`, `10,101` tokens entrada, `22` salida, `1,585` thinking. *(Gemini 4 tokeniza MP4 por duración de video; bajar FPS reduce ancho de banda sin ahorrar tokens).*
- **Paso 2 visual (`video` vs `keyframes`):** 5 fotos sueltas JPEG consumen `5,558` tokens en Gemini 4 (`~1,108 tok/imagen` incluso a `384px`/`detail=low`), mientras un mini-clip MP4 720p consume `~5,191–5,609` tokens (`<= 35 s`) o `~6,838–8,304` tokens (`<= 55 s`) con audio y movimiento completo; por ello `visualConfirmMode` quedó en `"video"` por defecto.
- **Cuota y caché observados en Free Tier (`gemini-4-hydrogen`):** en ensayos iniciales de `06:30–07:00` se registró **`23,344 / 25,407` tokens en caché (91.9 % Implicit Caching)** en Paso 1 y el tope diario gratuito de **`20` solicitudes/día (`20 RPD`)** en `generate_content_free_tier_requests`, por lo que `GEMINI_PAID_KEY_V2` quedó lista para respaldo automático a `Paid Flex -50 %` o `Batch API -50 %`.
- **Corrida en vivo Tramo 1 `06:30–08:30` (`2026-12-15`, clips `<= 35 s`, `gemini-4-hydrogen`, `thinking=high`):**
  - `06:30–07:00` (`1` bloque): `1 + 4` llamadas (`47,568` in, `1,107` out, `11,466` thinking), **`3` movimientos**.
  - `07:30–08:30` (`2` bloques agrupados, MP3 `5.25 MB`, `22.70 min`): `1 + 11` llamadas (`105,324` in, `3,387` out, `26,328` thinking), **`9` movimientos** (`5` + `4`).
  - `07:00–07:30` (`1` bloque `27.57 min`, MP3 `6.36 MB`): `1 + 9` llamadas (`106,476` in, `2,177` out, `21,183` thinking), **`4` movimientos** (incluyendo `INGRESO_MERCADERIA` en ROI silencioso `S6`).
- **Corrida en vivo Tramo 2 `08:30–10:30` (`2026-12-15`, clips `<= 55 s` con `+20 s` al final, `thinking=high`):**
  - `08:30–09:30` (`2` bloques agrupados, MP3 `6.27 MB`, `27.10 min` activos): `1 + 12` llamadas (`147,762` in, `3,523` out, `26,026` thinking), **`10` movimientos** (`2` + `8`).
  - `09:30–10:00` (`1` bloque, MP3 `5.13 MB`, `22.23 min`): `1 + 7` llamadas (`101,461` in, `1,590` out, `14,882` thinking), **`5` movimientos** (incluyendo venta silenciosa ROI `S2`).
  - `10:00–10:30` (`1` bloque, MP3 `6.35 MB`, `27.53 min`): `1 + 12` llamadas (`147,939` in con **`54,659 / 56,710` = `96.4 %` caché** en Paso 1, `4,040` out, `28,384` thinking), **`8` movimientos**.
- **Comparativa `<= 35 s` (`06:30–08:30`) vs `<= 55 s` (`08:30–10:30`, `+20 s` al final):**
  - **`REVISAR`:** bajó de **`31.2 %` (`5/16`)** a **`13.0 %` (`3/23`)** (-18.2 puntos).
  - **`VENTA` con monto detectado:** subió de **`60.0 %` (`6/10`)** a **`73.7 %` (`14/19`)**.
  - **`VENTA` con pago visible (`EFECTIVO`/`DIGITAL`):** subió de **`40.0 %` (`4/10`: `4` ef, `0` dig)** a **`68.4 %` (`13/19`: `9` ef, `4` dig Yape/QR)**.
  - **Estado acumulado en `Control_Negocio_IA` (de `38` videos en Drive):** **`39` movimientos** (`29` ventas por `S/ 80.50`: `S/ 24.30` efectivo + `S/ 18.90` digital), **`33` productos únicos** en `Catalogo_Detectado` (reutilizando `Snack Canchita Picante Bolsa`, `Panadería Pan de Trigo Bolsa`, etc., y con `PROD-0003` en estado `OFICIAL`), `Resumen_Diario` sin errores de fórmula, **`8` filas `PROCESADO`** en `Videos_Procesados` y `8/8` bloques marcados `analizado_ia = SI` en `indice_general.csv` e `indice_2026-12-15.csv` (`30` bloques pendientes).
- **Pruebas automatizadas:** `32` tests en `tests/test_fase2.py` + `18` tests unitarios 100 % offline en `tests/test_automatizacion_fase2.py` (`50` tests totales pendientes de ejecutar en OCI ARM).
- **Automatización continua y portabilidad OCI ARM** *(rama `spec-automatizacion-continua`, creada desde `prueba-1-fallback-free-paid`, basada en `docs/SPEC_AUTOMATIZACION_FASE2.md`)*:
  - **Bloque 0 (Backend dual):** `google_backend.py` + `requirements.txt` soportando `googleBackend` (`"auto"` | `"google_api"` | `"cli"`) con Service Account (Drive API v3 en streaming + Sheets API v4 con `USER_ENTERED`), manteniendo compatibilidad con CLIs `gdrive`/`gsheets`.
  - **Bloques 1 y 2A (Orquestador):** `orchestrator.py` y `quota_tracker.py` integrados en `analyzer.py` y `gemini_client.py` con modos `--watch` (para `systemd`) y `--run-cycle`, candado atómico `ProcessLock` (`<logsDir>/fase2_watch.lock`), dos carriles (`HOY < 23:00` con SLA `03:45` y rescate `Paid Flex` exclusivo `03:20–03:45` vs. `BACKLOG / >= 23:00` solo `FREE`), reinicio automático `RPD` al cambiar día en `America/Los_Angeles`, pacing `60 s` inicio-a-inicio solo en `FREE`, telemetría `logs/quota_stats_YYYY-MM-DD.jsonl` y defensa en 3 capas (`maxFileRetries: 3`).
- **Nota de entorno:** en la laptop de la tienda (4 GB RAM) solo se realizan ediciones de texto/documentación y Git, manteniendo la ejecución y pruebas de `fase2_analizador` en la nube o en otra PC.

