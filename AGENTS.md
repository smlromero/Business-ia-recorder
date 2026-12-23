# AGENTS.md - Negocio-IA (Fase 2 y Fase 3)

## 1. Reglas obligatorias
- **Principios innegociables:** leer y respetar `docs/constitution.md` antes de proponer cambios de arquitectura, logica o specs.
- Responder siempre en **espanol claro y natural**.
- **Antes de cada llamada a herramienta que pida permiso** (terminal/shell, escritura fuera del repo, etc.), explicar primero en mensaje visible que permiso se solicita y para que sirve, en espanol sencillo.
- Nunca subir ni exponer credenciales (`fase2_config.json`, `fase3_config.json`, `*.env`, `rclone.conf`, `client_secret*.json`, tokens, `*.db`).
- **Fase 1 fuera de este repo:** el grabador C# vive en `DRIVE-grabador`. El unico contrato entre ambos proyectos es `docs/CONTRATO_ARCHIVOS.md`.

## 2. Contexto de negocio
- Tienda con venta en caja (incluye licores y bebidas en horario nocturno y madrugada de fines de semana; `America/Lima`, moneda `PEN` / `S/`).
- Horario de operacion/grabacion: Lunes a Viernes `05:30-22:30`; Sabado y Domingo `24 horas`.
- **Regla de inventario:** NO se calcula mediante fotos a estantes. Las salidas vienen de ventas detectadas en video/audio; los ingresos, ajustes y mermas se registran por chat o fotos de boletas/facturas (Fase 3).

## 3. Arquitectura vigente - Fase 2 (`fase2_analizador/`, OCI ARM + `systemd`)
- **Config:** `fase2_config.example.json` (Git); secretos en `/home/ubuntu/credenciales/fase2.env` o `fase2_config.json` (local/OCI).
- **Entrada:** lee videos e indices desde Google Drive (`Grabaciones_Negocio`, ID `1aPczhh_SsgGGryU2OwWrlxZJQplDapQt`) segun `docs/CONTRATO_ARCHIVOS.md`.
- **Multi-modelo (`gemini_client.py`):** endpoint `/v1beta/openai/` con `GEMINI_FREE_API_KEY` y `GEMINI_PAID_KEY_V2` (`paidModel: gemini-3.8-flash`), listas `audioFreeModels`/`visualFreeModels`, Circuit Breaker (`150 s`), `FASE2_FORCE_FREE_ONLY`, timeout `300 s`, reintentos `25 s + 180 s` (omitidos en `03:20-03:45`) y log `(HTTP 429)`.
- **Cuota Free (`20 RPD`/modelo):** rotacion `3.8-flash -> 3.6-flash -> 4-helium -> 4-hydrogen -> 3.5-flash-lite` (`80 RPD` de alta precision + `500 RPD` de respaldo; `lite` corre con `thinking=0`).
- **Audio-First (`motion_filter.py`, `analyzer.py`):** sin ROI ni `is_silent_roi`. Usa `_safe_decode_packet` tolerante a PyAV, filtra micro-clips (`minVideoDurationMin`, `< 1 min` -> `SIN_MOVIMIENTO`, costo IA `0`), MP3 `16 kbps` (~`6.87 MB`/60 min bajo `9.5 MB`), grupos `2 h` / `maxGroupActiveMin: 65.0`, triaje (`AUDIO_DIRECTO`), cache Paso 1 y lotes dinamicos (`<= 10 clips` / `360 s` / `9.5 MB`).
- **Orquestador (`orchestrator.py`):** `--watch` en OCI ARM (`systemd`), `ProcessLock`, backend dual (`google_api` Service Account o `cli`), carriles `HOY (< 23:00)` vs `BACKLOG`, pacing `60 s` y 3 capas (`maxFileRetries: 3`).
- **Salida actual (antes de Fase 3.0):** Google Sheet `Control_Negocio_IA` (ID `11JJzEBCFno73L7HOdcdlp2Hh-4ox9NKla7RzPQjAXGo`, locale `es_MX`, `America/Lima`) con 4 pestanas:
  - `Movimientos_Caja`: `fecha`, `hora_exacta`, `tipo_movimiento` (`VENTA`, `INGRESO_MERCADERIA`, `EGRESO_CAJA`, `REVISAR`), `producto`, `cantidad`, `monto_detectado`, `metodo_pago` (`EFECTIVO`, `DIGITAL`, `NO_VISIBLE`), `confianza` (`ALTA`, `MEDIA`, `BAJA`), `archivo_origen`, `minuto_video`, `notas`.
  - `Catalogo_Detectado`: `id_producto`, `nombre_estandar`, `categoria`, `presentacion`, `precio_referencia`, `estado` (`AUTO_DETECTADO` / `OFICIAL`), `primera_vez_visto`, `veces_vendido`.
  - `Resumen_Diario`: `fecha`, `cant_ventas`, `total_ventas`, `ventas_efectivo`, `ventas_digital`, `total_egresos`, `neto_caja`, `pendientes_revisar`, `productos_principales` (`COUNTIFS`/`SUMIFS`).
  - `Videos_Procesados`: `archivo`, `fecha_video`, `hora_inicio`, `duracion_min`, `min_activos`, `audio_estado`, `eventos_detectados`, `modelo_ia`, `procesado_en`, `estado`.

## 4. Transicion prevista - Fase 3 (`docs/SPEC_FASE3_STOCK_CHAT.md`)
Cuando se implemente `fase3_stock_chat/` (en diseno, aun no implementado):
- **SQLite (`data/negocio.db`, WAL + Kardex)** pasara a ser la fuente de verdad; `Control_Negocio_IA` pasara a ser un espejo unidireccional de solo lectura (sin sincronizacion bidireccional).
- **Pendientes conocidos de Fase 2 a corregir en Fase 3.0:**
  - `sheets_store.py` suma `+1` por evento en lugar de usar `cantidad`.
  - `prompt_builder.py` trunca el catalogo en 250 items por `id_producto` (debe priorizar `OFICIAL`) y conserva textos antiguos de `"ROI"`.
  - `INGRESO_MERCADERIA` detectado por camara NO debe sumar stock (solo auditoria y recordatorio de boleta).
- **Canal inicial:** Telegram (Bot API *long polling*) con adaptador `MessagingAdapter` preparado para migrar a WhatsApp Cloud API.

## 5. Pruebas obligatorias antes de commit
- Ejecutar pruebas offline de Python:
  `python -m unittest discover -s tests -v`
- No mezclar refactor profundo con cambios de logica de negocio en el mismo commit.