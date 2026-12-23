# Contrato de Archivos: DRIVE-grabador -> Negocio-IA

Este documento define el unico punto de acoplamiento entre `DRIVE-grabador` (Windows/C#) y `Negocio-IA` (Python/OCI ARM).
No modificar rutas, nombres ni columnas sin actualizar **ambos** repositorios.

## Estructura en Google Drive
- **Carpeta raiz:** `Grabaciones_Negocio` (ID: `1aPczhh_SsgGGryU2OwWrlxZJQplDapQt`)
- **Videos MP4:** `Grabaciones_Negocio/YYYY-MM-DD/caja_YYYY-MM-DD_HH-mm-ss_a_HH-mm-ss.mp4`
- **Indices CSV (UTF-8 con BOM):**
  - `Grabaciones_Negocio/indice_general.csv`
  - `Grabaciones_Negocio/YYYY-MM-DD/indice_YYYY-MM-DD.csv`

## Especificaciones de grabacion
- **Bloques:** 30 minutos (`1800s`, `-segment_atclocktime 1`).
- **Video:** copia directa (`-c:v copy`), H.264 2K (`2304x1296`).
- **Audio:** `AAC 16 kHz` (`-c:a aac -b:a 64k -ar 16000`).
- **Zona horaria:** `America/Lima` (los nombres usan fecha/hora local de la tienda).

## Esquema CSV (11 columnas exactas, en este orden)
`fecha,hora_inicio,hora_fin,duracion_min,tamano_mb,calidad,audio,archivo,ruta_completa,subido_drive,analizado_ia`

## Regla de ciclo de vida local (DRIVE-grabador)
- Los archivos se graban en `_en_curso/` y al cerrarse cada bloque se mueven atomicamente a `YYYY-MM-DD/`.
- Solo se eliminan de `D:` los `.mp4` con mas de **7 dias** si `subido_drive == "SI"` (proteccion de emergencia a `20 GB` libres).