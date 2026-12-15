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

## 4. Estado actual: Fase 2 (GOOGLE SHEET Y ANALIZADOR PROGRAMADOS — pendiente API Key válida y activar audio en Tapo)

### Recursos creados en Google Drive / Google Sheets
- **Carpeta Drive `Grabaciones_Negocio`:** `1aPczhh_SsgGGryU2OwWrlxZJQplDapQt`
- **Google Sheet único `Control_Negocio_IA`** (dentro de `Grabaciones_Negocio/`, locale `es_MX`, zona horaria `America/Lima`):
  - **Spreadsheet ID:** `11JJzEBCFno73L7HOdcdlp2Hh-4ox9NKla7RzPQjAXGo`
  - **4 pestañas creadas, formateadas y con validaciones:**
    - `Movimientos_Caja`: `fecha`, `hora_exacta`, `tipo_movimiento` (`VENTA`, `INGRESO_MERCADERIA`, `EGRESO_CAJA`, `REVISAR`), `producto`, `cantidad`, `monto_detectado`, `metodo_pago` (`EFECTIVO`, `DIGITAL`, `NO_VISIBLE`), `confianza` (`ALTA`, `MEDIA`, `BAJA`), `archivo_origen`, `minuto_video`, `notas`.
    - `Catalogo_Detectado`: `id_producto`, `nombre_estandar`, `categoria`, `presentacion`, `precio_referencia`, `estado` (`AUTO_DETECTADO` / `OFICIAL`), `primera_vez_visto`, `veces_vendido`.
    - `Resumen_Diario`: `fecha`, `cant_ventas`, `total_ventas`, `ventas_efectivo`, `ventas_digital`, `total_egresos`, `neto_caja`, `pendientes_revisar`, `productos_principales` (con fórmulas `COUNTIFS`/`SUMIFS`).
    - `Videos_Procesados`: `archivo`, `fecha_video`, `hora_inicio`, `duracion_min`, `min_activos`, `audio_estado`, `eventos_detectados`, `modelo_ia`, `procesado_en`, `estado`.

### Módulo implementado en el repositorio (`fase2_analizador/`)
- **`fase2_config.example.json`** (plantilla en Git) y **`fase2_config.json`** (local en `.gitignore`).
- **`fase2_analizador/motion_filter.py`:** detecta si el `.mp4` trae audio real (`OK`), silencio digital de cámara (`MUDO_CAMARA`, `max_abs <= 16`) o carece de pista (`SIN_PISTA`); filtra bloques vacíos y recorta sin recodificar únicamente ventanas activas (divide tramos largos con solape).
- **`fase2_analizador/prompt_builder.py`:** prompt calibrado para tienda minorista en Perú (`S/`, Yape/Plin, venta a granel y balanza), `RESPONSE_SCHEMA` JSON estricto, cálculo/contraste de hora exacta con el reloj en pantalla y deduplicación de solapes.
- **`fase2_analizador/gemini_client.py`:** cliente REST stdlib (`urllib.request`) con subida resumable por chunks de 8 MiB a Gemini Files API, polling `ACTIVE`, reintentos con backoff y borrado del archivo remoto en `finally`.
- **`fase2_analizador/drive_sync.py` y `sheets_store.py`:** lectura/actualización incremental de `Control_Negocio_IA` y actualización de `analizado_ia = SI` en `indice_general.csv` e `indice_YYYY-MM-DD.csv` (preservando UTF-8 BOM + CRLF).
- **`fase2_analizador/analyzer.py`:** CLI completo (`python3 -m fase2_analizador`) con `--dry-run`, `--list-only`, `--file`, `--local-video`, `--limit`, `--model`, `--force`.

### Hallazgos de calibración (bloque `caja_2026-12-15_05-30-05_a_06-00-01.mp4`)
- **Audio:** `TapoGrabador.exe` grabó correctamente la pista `AAC 16 kHz`, pero la cámara Tapo C210 envió silencio digital constante (`-72.4 dBFS`, `max_abs = 8/32768`, `MUDO_CAMARA`). El usuario debe activar **"Grabar sonido"** y subir el micrófono en la app **Tapo**.
- **Video 2K y filtro de actividad:** de ~30 min del bloque `05:30–06:00`, solo 3 ventanas tuvieron movimiento (~10–11 min activos), reduciendo en ~65% el volumen enviado a Gemini.

### Siguiente paso inmediato al retomar
1. Guardar una **`GEMINI_API_KEY` válida** de Google AI Studio (la clave ingresada anteriormente devolvió `400 API_KEY_INVALID` contra `generativelanguage.googleapis.com`).
2. Ejecutar `python3 -m fase2_analizador --file caja_2026-12-15_05-30-05_a_06-00-01.mp4` y luego `python3 -m fase2_analizador` sobre los bloques pendientes (incluyendo el de `06:00–06:30` y los nuevos que ya tengan audio real tras activar el micrófono en la app Tapo).

