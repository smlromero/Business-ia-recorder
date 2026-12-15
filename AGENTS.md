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

## 4. Especificación acordada para Fase 2 (PENDIENTE — Análisis con Gemini + Google Sheets)

### Decisiones confirmadas por el usuario
1. **Sin catálogo oficial inicial (Catálogo Auto-Aprendido en fase piloto):**
   - El negocio maneja mucha variedad y aún no tiene catálogo formal.
   - Antes de analizar cada video, el analizador leerá la pestaña **`Catalogo_Detectado`** del Google Sheets y se la enviará a Gemini con la instrucción estricta de reutilizar nombres/códigos ya registrados y solo agregar productos nuevos normalizados (`Categoría + Marca + Presentación`, estado `AUTO_DETECTADO`) hasta que el usuario los valide como `OFICIAL`.
2. **Almacenamiento exclusivo en Google Sheets (en Google Drive, CERO base de datos local):**
   - Archivo único en Google Drive (ej. `Control_Negocio_IA`) con 4 pestañas:
     - `Movimientos_Caja`: `fecha`, `hora_exacta` (`HH:MM:SS` calculada sumando la `hora_inicio` del bloque `.mp4` + el minuto/segundo del evento y contrastada con el reloj en pantalla de la cámara), `tipo_movimiento` (`VENTA`, `INGRESO_MERCADERIA`, `EGRESO_CAJA`, `REVISAR`), `producto`, `cantidad`, `monto_detectado`, `metodo_pago` (`EFECTIVO`, `DIGITAL`, `NO_VISIBLE`), `confianza` (`ALTA`, `MEDIA`, `BAJA`), `archivo_origen`, `minuto_video`, `notas`.
     - `Catalogo_Detectado`: `id_producto`, `nombre_estandar`, `categoria`, `presentacion`, `precio_referencia`, `estado` (`AUTO_DETECTADO` / `OFICIAL`), `primera_vez_visto`, `veces_vendido`.
     - `Resumen_Diario`: totales diarios de ventas, egresos, neto y productos principales.
     - `Videos_Procesados`: registro de bloques ya analizados para evitar duplicados (y marcar `analizado_ia = SI` en `indice_general.csv`).
3. **Diseño pensado para no cargar la laptop de 4 GB RAM:**
   - El módulo de Fase 2 debe ejecutarse preferiblemente en la nube o en otra PC leyendo los videos ya subidos a `gdrive:Grabaciones_Negocio`, utilizando filtrado de tramos vacíos y/o modo eficiente de Gemini API (modelos Flash / Flash-Lite o modo agéntico) para optimizar costo y evitar reprocesamientos.
4. **Siguiente paso exacto al retomar:**
   - El usuario avisará cuando tenga grabaciones reales atendiendo en caja para hacer **primero una prueba de calibración con 1 bloque de 30 minutos**, validar calidad visual de productos/audio en caja y afinar el prompt antes de automatizar todo el flujo diario.
