# SPEC: Automatizacion Continua — Fase 2 (`SPEC_AUTOMATIZACION_FASE2`)

- **Estado:** Operando 24/7 en OCI ARM (`VM.Standard.A1.Flex`, `systemd`). Nunca ejecutar en la laptop de la tienda (4 GB RAM).

## 1. Objetivo
Automatizar `fase2_analizador` con flujo **Audio-First** (`groupHours: 2.0`, `maxGroupActiveMin: 65.0`, MP3 `16 kbps`) y lotes visuales dinamicos (`<= 10 clips` / `360 s` / `9.5 MB`), maximizando cuota gratuita con rotacion multi-modelo Free y cerrando el dia operativo antes de las **03:45 AM (`America/Lima`)**.

## 2. Parametros congelados
- `timezone`: `"America/Lima"` | `quotaResetTimezone`: `"America/Los_Angeles"` (reset 00:00 Pacifico).
- `operationalCutoffTime`: `"23:00"` | `slaRescueStart`: `"03:20"` | `slaDeadline`: `"03:45"`.
- `forceFreeOnly` (`FASE2_FORCE_FREE_ONLY`): bloquea `PAID_FLEX` incluso en `03:20–03:45` de forma reversible.
- `pollIntervalSec`: `900`, `maxWaitBeforeFlushMin`: `150`, `freeMinIntervalSec`: `60`.
- `minFileAgeSec`: `120`, `maxFileRetries`: `3`, `minVideoDurationMin`: `1.0`.
- `maxGroupActiveMin`: `65.0`, `audioBitrateBps`: `16000`, `visualBatchSize`: `10`, `visualBatchMaxDurationSec`: `360.0`.

## 3. Carriles (`America/Lima`)
- **Carril 1 (`HOY < 23:00`):** `FREE_ONLY` de dia (`>= 2 h` o `150 min`); flush `FREE` tras reset Pacifico; rescate `PAID_FLEX` (`03:20–03:45`) salvo `forceFreeOnly=true`.
- **Carril 2 (`BACKLOG / >= 23:00`):** solo si Carril 1 esta vacio y siempre `FREE_ONLY`.

## 4. Defensa 3 capas y medios corruptos
1. CSV `subido_drive=SI` y `analizado_ia!=SI`, excluyendo `Videos_Procesados`.
2. Drive: existencia, tamano `> 0` y antiguedad `>= 120 s`.
3. PyAV: integridad + `_prepare_video` en `retry_store` (`3` -> `ERROR_ARCHIVO`), `_safe_decode_packet` y micro-clips `< 1 min` -> `SIN_MOVIMIENTO`.

## 5. Circuit Breaker, Resiliencia 503/429 y Telemetria
- Circuit Breaker por modelo en RAM (`audioFreeModels` / `visualFreeModels`), reiniciado al cambiar dia en Pacifico.
- Log `(HTTP 429)` en RPD, `timeout=300 s` (`600 s` Flex), reintento `25 s` + pausa `180 s` conservando `/tmp/` (omitida en `03:20–03:45`) y cache de Paso 1 ante `503` en Paso 2.
- Pacing `60 s` solo en `FREE` y telemetria en `logs/quota_stats_YYYY-MM-DD.jsonl`.

## 6. Concurrencia y 7. Fuera de alcance
- Flags `--watch` (`systemd`) y `--run-cycle` con candado `ProcessLock`.
- Fuera de alcance: alertas WhatsApp/Telegram, tope duro USD y refactor estructural futuro.

## 8. Criterios de aceptacion (52 tests offline)
Suite en `tests/test_fase2.py` y `tests/test_automatizacion_fase2.py`: cronograma Lima/Pacifico, `forceFreeOnly`, rotacion Free por modelo, reintentos `25s+180s`, cache Paso 1, Audio-First (`16 kbps`, `65 min`, lotes `10 clips`/`360 s`), 3 capas, `ProcessLock` y tolerancia PyAV (`InvalidDataError`).

## 9. Backend dual (Bloque 0 — OCI ARM)
`googleBackend` (`"auto"|"google_api"|"cli"`): Drive API v3 + Sheets API v4 (`USER_ENTERED`) con Service Account y `fase2_analizador/requirements.txt`, manteniendo compatibilidad CLI.
