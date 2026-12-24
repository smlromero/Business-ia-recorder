# SPEC: Automatización Continua — Fase 2 (`SPEC_AUTOMATIZACION_FASE2`)

- **Estado:** Operando 24/7 en OCI ARM (`VM.Standard.A1.Flex`, `systemd`). Nunca ejecutar en la laptop de la tienda (4 GB RAM).

## 1. Objetivo
Automatizar `fase2_analizador` en modo **Free-only 24/7** con dos carriles desacoplados:
- **Carril 1 (Triaje audio, 90 min / 3 bloques de 30 min):** MP3 mono `16 kbps` (~`10.8 MB`), cadena `["gemini-3.6-flash", "gemini-3.8-flash"]`, filtro estricto de 7 booleanos + pistas silenciosas de mostrador.
- **Carril 2 (Verificación visual + audio, cola persistente):** `data/cola_carril2.json` con escritura atómica (`.tmp` + `os.replace`) y lotes grandes anti-mezcla (`12` clips / `660 s` @ `1.0 FPS`), cadena `["gemini-4-helium", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"]`.
- `gemini-3.5-flash-lite` queda eliminado de las cadenas por defecto y de `fase2_config.example.json`.

## 2. Parámetros vigentes (`fase2_config.example.json`)
- `timezone`: `"America/Lima"` | `quotaResetTimezone`: `"America/Los_Angeles"` (solo reset pasivo `00:00 PST/PDT` en `gemini_client.py`).
- `dailyFlushTime`: `"23:30"` (`America/Lima`) | `inactivityFlushMin`: `90` | `maxWaitBeforeFlushMin`: `150`.
- `forceFreeOnly` (`FASE2_FORCE_FREE_ONLY`): `true` por defecto (bloqueo estricto de `GEMINI_PAID_KEY_V2`).
- `groupHours`: `1.5` (`90.0` min) | `maxGroupActiveMin`: `95.0` | `audioBitrateBps`: `16000`.
- `filesApiThresholdMB`: `8.5` | `maxInlineClipMB`: `9.5` | `videoFps`: `1.0`.
- `visualBatchSize`: `12` | `visualBatchMaxDurationSec`: `660.0` | `visualBatchSeparatorSec`: `3.0`.
- `visualClipPadBeforeSec`: `12.0` | `visualClipPadAfterSec`: `22.0` | `visualQueuePath`: `"data/cola_carril2.json"`.
- `requireOfficialMatchForAudioDirect`: `false` | `silentMotionDetectionEnabled`: `false`.

## 3. Gemini Files API multimedia y tokens (`250K TPM`)
- Todo MP3 o MP4 que supere `filesApiThresholdMB` (`8.5 MB`) se sube automáticamente a `/upload/v1beta/files?uploadType=multipart` (`x-goog-api-key`), hace polling hasta `state == "ACTIVE"`, se envía por `file_data` (`file_uri`, `mime_type`) en `generateContent` (con `videoMetadata.fps` explícito para video) y se elimina con `DELETE` en `finally` (sin romper el flujo si falla el borrado).
- Cada llamada registra `promptTokenCount` en logs y telemetría para auditar consumo frente a `250K TPM` (`11 min` de video + `33 s` de separadores @ `1.0 FPS` ≈ `201K` tokens).

## 4. Paso 1: 7 condiciones booleanas y validación determinista
- Esquema JSON exige 7 booleanos explícitos: `producto_claro`, `presentacion_clara`, `cantidad_clara`, `items_separados_claro`, `monto_claro`, `medio_pago_claro`, `venta_concluida`, más `segundo_inicio_completo` y `segundo_fin_completo`.
- Un evento pasa como `[AUDIO_DIRECTO]` **solo si** los 7 son `True`, `tipo_movimiento == "VENTA"`, `monto_detectado > 0`, `cantidad > 0`, `metodo_pago in {"EFECTIVO", "DIGITAL"}`, `confianza == "ALTA"` (y coincide con producto/alias `OFICIAL` si `requireOfficialMatchForAudioDirect == true`).
- Todo lo demás (y todo `INGRESO_MERCADERIA`, `EGRESO_CAJA`, `REVISAR` y pistas silenciosas de mostrador) se encola para Carril 2.

## 5. Cola persistente, `Videos_Procesados` y empaquetado anti-mezcla
- `data/cola_carril2.json` usa `clip_uid` determinista, nunca muta en `--dry-run`, conserva los clips si Carril 2 devuelve `503`/`429` y solo retira cada clip al confirmar escritura de resultados (respetando `evento_uid`, `Movimientos_Caja A:K`, `Videos_Procesados A:J` y puente opt-in a SQLite).
- Tras guardar atómicamente los pendientes en cola y las ventas `[AUDIO_DIRECTO]`, los videos fuente se marcan en `Videos_Procesados` (`PROCESADO_PASO1` o `PROCESADO`) para no re-analizar audios de 90 min.
- Empaquetado anti-mezcla: márgenes `12 s` / `22 s`, fusión de solapes solo dentro del mismo `archivo_origen`, tarjeta separadora en silencio de `3.0 s` (`CLIP V2 | VENTANA NUEVA | NO UNIR CON V1`), sello fijo `[V1]`/`[V2]` en esquina superior derecha de todos los fotogramas, `clip_id` con `enum` obligatorio y rechazo en Python de timestamps que excedan la duración real del clip.

## 6. Operación 24/7 sin ventana `03:20–03:45`
- Se eliminan `RESCUE_PAID_FLEX`, `GOLDEN_FLUSH_FREE` y el corte `03:45`.
- `op_date` se alinea a la fecha calendario de grabación en `America/Lima` (corte `00:00`).
- Solo se conserva la detección pasiva de cambio de fecha en `America/Los_Angeles` (`00:00 PST/PDT`) en `FreeTierCircuitBreaker` para desbloquear modelos Free y reanudar el drenado de `data/cola_carril2.json`.
