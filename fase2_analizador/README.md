# Analizador Automático — Fase 2 (`fase2_analizador`)

Módulo en Python diseñado para ejecutarse en la nube o en otra PC (sin consumir memoria ni CPU de la laptop de la tienda) leyendo las grabaciones en **Google Drive** y registrando los resultados en el Google Sheet **`Control_Negocio_IA`**.

## Requisitos
- Python 3.10+
- `av` (PyAV) y `Pillow` (`PIL`)
- CLIs autenticados en `PATH`: `gdrive` y `gsheets`
- Variable de entorno `GEMINI_API_KEY` con una clave activa de Google AI Studio (`generativelanguage.googleapis.com`)

## Configuración
1. Copia `fase2_config.example.json` a `fase2_config.json` (ignorado por Git).
2. Verifica `driveFolderId` (ID de la carpeta `Grabaciones_Negocio` en Drive) y `spreadsheetId` (ID del Google Sheet `Control_Negocio_IA`).
3. Opcionalmente puedes sobreescribir valores con variables de entorno:
   - `FASE2_DRIVE_FOLDER_ID`
   - `FASE2_SPREADSHEET_ID`
   - `FASE2_GEMINI_MODEL` (por defecto `gemini-2.5-flash`)

## Uso rápido

```bash
# Listar videos pendientes sin descargar ni gastar Gemini API
python3 -m fase2_analizador --list-only

# Ensayo completo (descarga, revisa audio y ventanas de movimiento, sin llamar a Gemini ni escribir Sheets)
python3 -m fase2_analizador --dry-run --limit 1

# Analizar un bloque específico (ej. calibración)
python3 -m fase2_analizador --file caja_2026-12-15_05-30-05_a_06-00-01.mp4

# Procesar automáticamente todos los bloques pendientes (>= 1 min)
python3 -m fase2_analizador
```

## Qué hace por cada bloque de video
1. Lee `Videos_Procesados` y `Catalogo_Detectado` desde Google Sheets para evitar reprocesamientos y reutilizar nombres estandarizados.
2. Verifica si la pista de audio tiene sonido real (`OK`) o silencio digital de cámara (`MUDO_CAMARA`).
3. Escanea keyframes cada 3s para descartar tramos vacíos; si no hubo movimiento, marca el bloque como `SIN_MOVIMIENTO` con costo IA = 0.
4. Recorta sin recodificar solo los tramos con actividad en caja, los sube temporalmente a Gemini Files API, obtiene el JSON estructurado y elimina el archivo remoto al terminar.
5. Inserta filas en `Movimientos_Caja`, actualiza/crea ítems en `Catalogo_Detectado`, actualiza `Resumen_Diario` y `Videos_Procesados`, y marca `analizado_ia = SI` en `indice_general.csv` e `indice_YYYY-MM-DD.csv` en Drive.
