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
  - Usa el endpoint OpenAI-compatible (`/v1beta/openai/chat/completions`) con `Authorization: Bearer` (necesario en este entorno para las claves nuevas `AQ.Ab...` almacenadas en `GEMINI_AUTH_KEY` / `GEMINI_API_KEY` y `GEMINI_PAID_API_KEY`).
  - Soporta **`gemini-4-hydrogen`** (`reasoning_effort: high` por defecto en pruebas; configurable `low|medium|high|xhigh`, **sin** enviar `temperature` en Gemini 4), **`service_tier="flex"`** (-50 %), **`Batch API`** (`/files` + `/batches`, -50 % asíncrono) y fallback automático **`Free -> Paid (Flex)`** usando `GEMINI_PAID_API_KEY` (vinculada a proyecto `tienda-ai-proyecto-paid`, Nivel 1 prepago con $10 USD/mes de Google AI Pro aplicados primero antes del depósito prepago de $5 USD).
  - Incluye `timeout=120 s` en estándar (`600 s` en Flex), lectura exacta de `retryDelay` ante `HTTP 429` transitorios y **fast-fail en cuota diaria (`RPD`)** para saltar de inmediato a Paid sin dormir.
- **Filtro ROI y multimedia (`fase2_analizador/motion_filter.py`):**
  - Recorte ROI en caja `[0.40, 0.02, 0.98, 0.57]` (`motionThresholdRms=11.0`, padding `8 s`, merge `25 s`): cubre cliente, balanza y mostrador excluyendo reloj digital, estantes estáticos y mascotas en el piso.
  - Detecta audio real (`OK`) vs silencio digital (`MUDO_CAMARA`, `max_abs <= 16`) vs `SIN_PISTA`.
  - Concatena ventanas activas en MP3 mono 16 kHz 32 kbps con mapa temporal exacto (`extract_concat_audio`, `map_concat_second_to_segment`), comprime clips MP4 720p a `0.5`/`1.0`/`2.0 FPS` (`compress_clip_for_api`) y extrae fotogramas clave (`extract_keyframes`).
- **Flujo híbrido en 2 pasos + agrupación 2 h (`fase2_analizador/analyzer.py`, `prompt_builder.py`):**
  - Ordena determinísticamente `Catalogo_Detectado` dentro de `role: "system"` para activar **Implicit Caching** de Gemini 4 (-95 % en prefijos repetidos >= 4,096 tokens).
  - Agrupa bloques consecutivos con audio en paquetes de hasta **2 horas** (`--group-hours 2`) y tope **30 min activos** (`--max-group-active-min 30`).
  - **Paso 1:** analiza el MP3 agrupado con `gemini-4-hydrogen` (`~25 tok/s`).
  - **Paso 2:** confirma visualmente con mini-clips MP4 720p quirúrgicos acotados a `<= 35 s` (`--visual-mode video`, por defecto) o fotogramas (`--visual-mode keyframes`), fusionando mitades silenciosas superpuestas y limitando a máximo `3` verificaciones silenciosas/archivo (`>= 40 s`, `>= 15 hits`, `peak_rms >= 35.0`).
  - Videos `MUDO_CAMARA` pasan automáticamente por ruta visual directa; videos vacíos se registran como `SIN_MOVIMIENTO` (`costo IA = 0`).
- **Sincronización (`drive_sync.py` y `sheets_store.py`):** inserta movimientos, actualiza/reutiliza catálogo (recargando `_row` tras crear nuevos ítems), actualiza `Resumen_Diario` y marca `analizado_ia = SI` en `indice_general.csv` e `indice_YYYY-MM-DD.csv` (UTF-8 BOM + CRLF).

### Hallazgos empíricos verificados
- **Audio en cámara Tapo C210:** los bloques iniciales (`05:30–06:00`) tenían silencio digital (`MUDO_CAMARA`); tras activar el micrófono en la app Tapo, desde `06:30` en adelante graba audio real nítido (`OK`, `peak=0.0 dBFS`).
- **Escaneo ROI `[0.40, 0.02, 0.98, 0.57]` sobre bloques reales de `2026-12-15` (`06:30–08:30`):** `06:30` = `11.87 min` (`8` ventanas), `07:00` = `27.57 min` (`13` ventanas), `07:30` = `12.13 min` (`7` ventanas), `08:00` = `10.57 min` (`7` ventanas); el tope de `30 min` permite agrupar `07:30 + 08:00` (`22.70 min`) en una sola llamada de audio.
- **Comparativa `1.0 FPS` vs `0.5 FPS` (`75 s` de `06:30–07:00` con `gemini-4-hydrogen`, `thinking=high`):**
  - `1.0 FPS`: `4.69 MB`, `16.1 s`, `10,019` tokens entrada, `17` salida, `1,746` thinking.
  - `0.5 FPS`: `3.16 MB` (**-33 % peso**), `23.9 s`, `10,101` tokens entrada, `22` salida, `1,585` thinking. *(Gemini 4 tokeniza MP4 por duración de video; bajar FPS reduce ancho de banda sin ahorrar tokens).*
- **Paso 2 visual (`video` vs `keyframes`):** 5 fotos sueltas JPEG consumen `5,558` tokens en Gemini 4 (`~1,108 tok/imagen` incluso a `384px`/`detail=low`), mientras un mini-clip MP4 720p acotado a `<= 35 s` consume `5,191–5,609` tokens con audio y movimiento completo (`20–25 s` consume menos aún); por ello `visualConfirmMode` quedó en `"video"` por defecto.
- **Cuota y caché observados en Free Tier (`gemini-4-hydrogen`):** en ensayos iniciales de `06:30–07:00` se registró **`23,344 / 25,407` tokens en caché (91.9 % Implicit Caching)** en Paso 1 y el tope diario gratuito de **`20` solicitudes/día (`20 RPD`)** en `generate_content_free_tier_requests`, por lo que `GEMINI_PAID_API_KEY` quedó lista para respaldo automático a `Paid Flex -50 %` o `Batch API -50 %`.
- **Corrida completa en vivo de `06:30–08:30` (`2026-12-15`, `gemini-4-hydrogen`, `thinking=high`):**
  - **`06:30–07:00` (`1` bloque):** `1 + 4` llamadas (`47,568` entrada, `1,107` salida, `11,466` thinking), **`3` movimientos**.
  - **`07:30–08:30` (`2` bloques agrupados, MP3 `5.25 MB`, `22.70 min` activos):** `1 + 11` llamadas (`105,324` entrada, `3,387` salida, `26,328` thinking), **`9` movimientos** (`5` + `4`).
  - **`07:00–07:30` (`1` bloque de alta actividad `27.57 min`, MP3 `6.36 MB`):** `1 + 9` llamadas (`106,476` entrada, `2,177` salida, `21,183` thinking), **`4` movimientos** (incluyendo `INGRESO_MERCADERIA` detectado en verificación silenciosa ROI `S6`).
  - **Resultado consolidado en `Control_Negocio_IA` (de `38` videos en Drive):** **`16` movimientos** (`10` ventas por `S/ 17.60`, `1` ingreso de mercadería, `5` por revisar), **`15` productos únicos** en `Catalogo_Detectado` (`PROD-0001`–`PROD-0015`, con reutilización automática entre bloques), `Resumen_Diario` sin errores de fórmula, **`4` filas `PROCESADO`** en `Videos_Procesados` y `analizado_ia = SI` verificado en `indice_general.csv` e `indice_2026-12-15.csv` (UTF-8 BOM + CRLF). Todas las llamadas de esta ventana corrieron en `[FREE/standard]` tras reinicio de cuota sin gastar saldo de `GEMINI_PAID_API_KEY`, quedando el respaldo `Paid Flex (-50 %)` operativo (`HTTP 200`) para los `34` bloques restantes.
- **Pruebas automatizadas (`tests/test_fase2.py`):** `24/24` pruebas unitarias y de integración real en verde (`OK`).

