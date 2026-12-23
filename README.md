# Negocio-IA

Sistema de analisis de operaciones en caja (Python) y futura gestion de inventario y consultas por chat. Procesa los bloques de video respaldados en Google Drive por **`DRIVE-grabador`** (repositorio separado para la captura en Windows/C#) utilizando la API de **Gemini**.

La integracion entre ambos repositorios ocurre unicamente a traves de Google Drive segun `docs/CONTRATO_ARCHIVOS.md`.

## Estado de fases
- **Fase 1 (repositorio separado `DRIVE-grabador`):** captura H.264 2K + AAC desde camara TP-Link Tapo C210 y respaldo en Google Drive.
- **Fase 2 (en produccion en OCI ARM - `fase2_analizador/`):** analisis Audio-First + multi-modelo Free con fallback, resiliencia ante errores 503/429/PyAV y registro en Google Sheets (`Control_Negocio_IA`).
- **Fase 3 (en diseno - `docs/SPEC_FASE3_STOCK_CHAT.md`):** base SQLite con Kardex, alertas automaticas de stock con Matriz de Eisenhower, carga por fotos de boletas/facturas y consultas bajo demanda por Telegram (preparado para migrar a WhatsApp Cloud API).

## Estructura del repositorio
- `fase2_analizador/` - Motor de analisis, cliente multi-modelo, filtro de audio/video, sincronizacion Drive/Sheets y orquestador `--watch`.
- `tests/` - Suite de pruebas unitarias offline.
- `docs/CONTRATO_ARCHIVOS.md` - Contrato de carpetas, nombres MP4 y columnas CSV con `DRIVE-grabador`.
- `docs/SPEC_AUTOMATIZACION_FASE2.md` - Especificacion de automatizacion de Fase 2.
- `docs/SPEC_FASE3_STOCK_CHAT.md` - Especificacion de Fase 3 (stock, boletas y chat).
- `fase2_config.example.json` - Plantilla de configuracion sin secretos.
- `AGENTS.md` - Arquitectura vigente, reglas operativas y pendientes conocidos.

## Uso y pruebas
1. Copia `fase2_config.example.json` a `fase2_config.json` (o usa variables de entorno en `fase2.env`); nunca subas credenciales a Git.
2. Revisa `fase2_analizador/README.md` para los detalles de ejecucion y configuracion en OCI ARM.
3. Ejecuta las pruebas offline:

        python -m unittest discover -s tests -v