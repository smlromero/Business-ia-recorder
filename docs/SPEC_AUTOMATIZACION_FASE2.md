# SPEC: Automatizacion Continua — Fase 2 (`SPEC_AUTOMATIZACION_FASE2`)

- **Rama base:** `prueba-1-fallback-free-paid`
- **Rama de trabajo:** `spec-automatizacion-continua`
- **Entorno destino:** Servicio continuo 24/7 en Linux (Oracle Cloud Infrastructure ARM `VM.Standard.A1.Flex`, gestionado con `systemd`). **Nunca** ejecutar en la laptop de la tienda (4 GB RAM).

## 1. Objetivo
Automatizar la ejecucion paulatina de `fase2_analizador` a medida que llegan nuevas grabaciones a Google Drive, preservando la agrupacion de bloques (`groupHours: 2.0`, `maxGroupActiveMin: 30.0`) y lotes visuales (`visualBatchSize: 4`), maximizando el uso de `GEMINI_FREE_API_KEY`, midiendo empiricamente el limite diario real gratuito y garantizando el reporte del dia operativo antes de las **03:45 AM (`America/Lima`)**.

## 2. Parametros congelados
- `timezone`: `"America/Lima"`
- `quotaResetTimezone`: `"America/Los_Angeles"` (reinicio automatico a las 00:00 Pacifico: 03:00 AM Lima nov-mar / 02:00 AM Lima mar-nov)
- `operationalCutoffTime`: `"23:00"` (bloques con `hora_inicio < 23:00` pertenecen al Carril 1 `HOY` sujeto a SLA)
- `slaDeadline`: `"03:45"`
- `slaRescueStart`: `"03:20"` (ventana `03:20–03:45` habilita `FREE -> PAID_FLEX` solo para Carril 1 `HOY`)
- `pollIntervalSec`: `900` (revision cada 15 min, configurable)
- `maxWaitBeforeFlushMin`: `150` (2.5 h desde el ultimo bloque subido del Carril 1 para evitar bloques colgados sin procesar)
- `freeMinIntervalSec`: `60` (espaciado inicio-a-inicio exclusivo para `GEMINI_FREE_API_KEY`; no aplica a `GEMINI_PAID_KEY_V2`)
- `minFileAgeSec`: `120` (margen minimo de 2 min en Drive tras modificacion)
- `maxFileRetries`: `3` (tras 3 fallos seguidos de integridad/apertura, registrar `ERROR_ARCHIVO` en `Videos_Procesados`)

## 3. Reglas de carriles y cronograma diario (`America/Lima`)
- **Carril 1 (`HOY`, bloques `< 23:00`):** Prioridad maxima.
  - **Dia y noche (`03:45` -> reinicio Pacifico `02:00`/`03:00`):** Modo `FREE_ONLY`. Dispara solo al juntar un paquete optimo (`>= 2 h` de video o `>= 30 min` activos ROI) o al superar `maxWaitBeforeFlushMin` (`2.5 h`). Si `FREE` reporta `RPD` agotado, pausa envios hasta el reinicio Pacifico.
  - **Ventana dorada (`02:00`/`03:00` -> `03:20`):** Al cambiar la fecha en `America/Los_Angeles`, limpia la bandera `RPD` en RAM y ejecuta vaciado (*flush*) de todo lo pendiente del Carril 1 en modo `FREE_ONLY`, incluso bloques sueltos de 30 min.
  - **Ventana de rescate SLA (`03:20` -> `03:45`):** Si aun quedan bloques pendientes del Carril 1 (`HOY`, `< 23:00`), habilita el respaldo `FREE -> PAID_FLEX` (`GEMINI_PAID_KEY_V2`, `-50 %`) sin el espaciado de 60 s para entregar antes de las `03:45 AM`.
- **Carril 2 (`BACKLOG` y bloques `>= 23:00`):** Se drena paulatinamente solo cuando el Carril 1 no tiene paquetes listos y **exclusivamente en modo `FREE_ONLY`**. Nunca consume `GEMINI_PAID_KEY_V2`.

## 4. Defensa contra archivos a medio subir (3 capas)
1. **Fuente de verdad estricta:** Solo son elegibles videos listados en `indice_YYYY-MM-DD.csv` / `indice_general.csv` con `subido_drive == "SI"` y `analizado_ia != "SI"`, excluyendo registros `PROCESADO`, `SIN_MOVIMIENTO` o `ERROR_ARCHIVO` en `Videos_Procesados`.
2. **Validacion en Drive:** Confirmar existencia del archivo, tamano `> 0` coherente con `tamano_mb` del CSV y antiguedad `>= 120 s`.
3. **Integridad local con PyAV:** Antes de invocar Gemini, abrir el `.mp4` descargado y validar duracion `> 0`. Si falla, omitir en ese ciclo y reintentar en ciclos siguientes hasta `maxFileRetries = 3`; al tercer fallo consecutivo marcar `ERROR_ARCHIVO` para no bloquear la cola.

## 5. Circuit Breaker, Pacing y Telemetria de Cuota
- Mantener el Circuit Breaker en RAM dentro del proceso continuo `--watch`, reiniciando automaticamente el estado `RPD` al cambiar el dia en `America/Los_Angeles`.
- Aplicar espaciado inicio-a-inicio de `60 s` (`freeMinIntervalSec`) unicamente a llamadas `FREE` para evitar falsos bloqueos `RPM` y medir el tope real diario.
- Registrar telemetria diaria local en `logs/quota_stats_YYYY-MM-DD.jsonl` (timestamp, clave `FREE`/`PAID_FLEX`, resultado `OK`/`RPM_429`/`RPD_EXHAUSTED`/`TRANSIENT_503`/`ERROR`, contador acumulado de exitos Free y hora del primer bloqueo real) junto con estado ligero en disco de reintentos por archivo.

## 6. Modo de ejecucion y concurrencia
- Agregar flags `--watch` (bucle continuo compatible con `systemd`, manejo limpio de `SIGTERM`/`SIGINT`) y `--run-cycle` (ejecucion de un solo ciclo para pruebas controladas).
- Usar archivo candado (`.lock`) para impedir ejecuciones paralelas y duplicacion de movimientos en `Movimientos_Caja`.

## 7. Fuera de alcance en esta version
- Alertas por correo o Telegram y topes duros de gasto en USD.
- Limpieza de `Catalogo_Detectado` y pestana de inventario en `Control_Negocio_IA` (planificado al concluir esta spec).
- Despliegue fisico en OCI ARM (se ejecutara tras validar portabilidad de Drive/Sheets y pruebas unitarias).

## 8. Criterios de aceptacion (Tests unitarios sin red)
Pruebas automatizadas en `tests/test_fase2.py` sin llamadas reales a Gemini, Drive ni Sheets que verifiquen:
- Deteccion de cambio de dia en `America/Los_Angeles` vs `America/Lima` (horarios nov-mar y mar-nov).
- Prioridad `HOY (< 23:00)` sobre `BACKLOG` y bloques `>= 23:00`.
- Activacion de rescate `PAID_FLEX` unicamente en `03:20–03:45` y solo para Carril 1 `HOY` (exclusion estricta de `BACKLOG`).
- Pacing de `60 s` inicio-a-inicio solo en `FREE` y desactivado en `PAID_FLEX`.
- Defensa de 3 capas con maximo `3` reintentos y bloqueo de concurrencia por `.lock`.
## 9. Bloque 0 — Backend Dual de Drive y Sheets (Portabilidad para OCI ARM)
- **Problema:** `drive_sync.py` y `sheets_store.py` invocan actualmente los CLIs `gdrive` y `gsheets` del devbox, que no existen en Ubuntu ARM de Oracle Cloud.
- **Solucion:** Mantener compatibilidad con los CLIs existentes y agregar un backend oficial de Python (`google-api-python-client` + `google-auth`) autenticado con **Cuenta de Servicio (Service Account)** sin sesiones de navegador:
  - Configuracion: `googleBackend: "auto" | "google_api" | "cli"` y `googleCredentialsFile` (o variable de entorno `FASE2_GOOGLE_CREDENTIALS_FILE` / `GOOGLE_APPLICATION_CREDENTIALS`). En modo `"auto"`, usa `google_api` si hay archivo de credenciales configurado y cae a `cli` si los binarios existen.
  - **Drive API v3 (`drive_sync.py`):** listar carpetas devolviendo metadatos reales (`id`, `name`, `size`, `modifiedTime` — necesarios para la Capa 2 de defensa contra archivos a medio subir), descargar archivos y actualizar CSV existentes sin alterar `parse_index_csv` ni `update_csv_analizado_ia`.
  - **Sheets API v4 (`sheets_store.py`):** soportar lectura de rangos y operaciones `write`/`append` usando `valueInputOption="USER_ENTERED"` para que las formulas de `Resumen_Diario` (`COUNTIFS`/`SUMIFS`) se evaluen correctamente, sin alterar `plan_catalog_updates` ni `compute_top_products`.
  - **Seguridad:** asegurar que cualquier JSON de Service Account (`*service-account*.json`, `google_credentials.json`) quede cubierto por `.gitignore` y nunca se suba al repositorio.
  - **Dependencias:** incluir un archivo `fase2_analizador/requirements.txt` con las dependencias de Python para instalar limpio en OCI ARM.