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

## 4. Estado actual: Fase 2 (AUDIO-FIRST + MULTI-MODELO FREE EN OCI ARM)

### Recursos creados en Google Drive / Google Sheets
- **Carpeta Drive `Grabaciones_Negocio`:** `1aPczhh_SsgGGryU2OwWrlxZJQplDapQt`
- **Google Sheet único `Control_Negocio_IA`** (dentro de `Grabaciones_Negocio/`, locale `es_MX`, zona horaria `America/Lima`):
  - **Spreadsheet ID:** `11JJzEBCFno73L7HOdcdlp2Hh-4ox9NKla7RzPQjAXGo`
  - **4 pestañas creadas, formateadas y con validaciones:**
    - `Movimientos_Caja`: `fecha`, `hora_exacta`, `tipo_movimiento` (`VENTA`, `INGRESO_MERCADERIA`, `EGRESO_CAJA`, `REVISAR`), `producto`, `cantidad`, `monto_detectado`, `metodo_pago` (`EFECTIVO`, `DIGITAL`, `NO_VISIBLE`), `confianza` (`ALTA`, `MEDIA`, `BAJA`), `archivo_origen`, `minuto_video`, `notas`.
    - `Catalogo_Detectado`: `id_producto`, `nombre_estandar`, `categoria`, `presentacion`, `precio_referencia`, `estado` (`AUTO_DETECTADO` / `OFICIAL`), `primera_vez_visto`, `veces_vendido`.
    - `Resumen_Diario`: `fecha`, `cant_ventas`, `total_ventas`, `ventas_efectivo`, `ventas_digital`, `total_egresos`, `neto_caja`, `pendientes_revisar`, `productos_principales` (con fórmulas `COUNTIFS`/`SUMIFS`).
    - `Videos_Procesados`: `archivo`, `fecha_video`, `hora_inicio`, `duracion_min`, `min_activos`, `audio_estado`, `eventos_detectados`, `modelo_ia`, `procesado_en`, `estado`.

### Arquitectura actual (`fase2_analizador/`)
- **Configuración:** `fase2_config.example.json` (Git) y `fase2_config.json` o `/home/ubuntu/credenciales/fase2.env` (OCI).
- **Multi-Modelo y Resiliencia (`gemini_client.py`):** `/v1beta/openai/` con `GEMINI_FREE_API_KEY` y `GEMINI_PAID_KEY_V2` (`paidModel: gemini-3.8-flash`), `audioFreeModels`/`visualFreeModels`, Circuit Breaker por modelo (`150 s`), `FASE2_FORCE_FREE_ONLY`, timeout `300 s`, reintentos `25 s + 180 s` (omitidos en `03:20–03:45`) y log `(HTTP 429)`.
- **Audio-First (`motion_filter.py`, `analyzer.py`):** sin ROI ni `is_silent_roi`; `_safe_decode_packet` tolerante a PyAV, micro-clips `< 1 min` -> `SIN_MOVIMIENTO`, MP3 `16 kbps`, grupos `2 h`/`65 min`, triaje (`AUDIO_DIRECTO`), caché Paso 1 y lotes dinámicos (`<= 10 clips`/`360 s`/`9.5 MB`).
- **Orquestador (`orchestrator.py`):** `--watch` en OCI ARM (`systemd`), `ProcessLock`, backend dual (`google_api` Service Account/`cli`), carriles `HOY (< 23:00)` vs `BACKLOG`, pacing `60 s` y 3 capas (`maxFileRetries: 3`).

### Hallazgos empíricos verificados
- **Cuota Free (`20 RPD`/modelo):** rotar `3.8-flash -> 3.6-flash -> 4-helium -> 4-hydrogen -> 3.5-flash-lite` suma `80 RPD` de alta precisión + `500 RPD` de respaldo (`lite` corre con `thinking=0`).
- **Audio-First en OCI:** MP3 `16 kbps` baja `60 min` a `~6.87 MB` (bajo `9.5 MB`); `maxGroupActiveMin: 65.0` junta 2 bloques de `~30.5 min` en 1 llamada.
- **Medios corruptos Tapo/RTSP:** micro-clips de `1 s` lanzaban `InvalidDataError`; ahora `_safe_decode_packet` + filtro `minVideoDurationMin` los cierran en `SIN_MOVIMIENTO` (`costo IA = 0`).
- **Tests y entorno:** `52` tests offline en verde en OCI ARM; laptop de tienda (4 GB RAM) exclusiva para Fase 1.
