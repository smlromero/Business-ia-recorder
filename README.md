# Business-ia-recorder

Sistema ligero para capturar video y audio en caja con una cámara **TP-Link Tapo C210** en una laptop Windows de bajos recursos (4 GB RAM), respaldar bloques ordenados en **Google Drive** y preparar la base de datos para análisis automático con **Gemini + Google Sheets**.

## Estado del proyecto

### Fase 1: Captura automática + Respaldo en Google Drive (En producción)
- **Grabación ultraligera (`TapoGrabador.exe`):** copia directa H.264 2K (`2304x1296`) + audio `AAC` usando `FFmpeg` (~39 MB RAM totales), sin recodificar video.
- **Horarios:** Lunes a Viernes de `05:30` a `22:30`; Sábado y Domingo `24 horas`.
- **Bloques continuos de 30 minutos:** nombrados con fecha y hora exacta de inicio y fin (`caja_YYYY-MM-DD_HH-mm-ss_a_HH-mm-ss.mp4`) para preservar la cronología de cada venta.
- **Subida automática a Google Drive (`rclone`):** sube cada bloque terminado y sincroniza `indice_general.csv` + `indice_YYYY-MM-DD.csv`, eliminando copias locales después de 7 días solo cuando ya están confirmadas en Drive (`subido_drive = SI`).
- **Panel y vista en vivo (`TapoPanel.exe`):** interfaz en español + modo directo en calidad ligera (`--live-lite`) para abrir en VLC desde las cuentas `samuel` y `Tienda`.

### Fase 2: Extracción de ventas, inventario e ingresos/egresos con Gemini (Implementada — pendiente API Key válida)
- **Google Sheet `Control_Negocio_IA`** dentro de `Grabaciones_Negocio/` con las 4 pestañas: `Movimientos_Caja`, `Catalogo_Detectado`, `Resumen_Diario` y `Videos_Procesados`.
- **Filtro inteligente de movimiento y diagnóstico de audio (`fase2_analizador/motion_filter.py`):** escanea cada bloque con PyAV + Pillow, detecta si la cámara graba silencio digital (`MUDO_CAMARA`), omite bloques sin actividad (`SIN_MOVIMIENTO`, costo IA = 0) y recorta sin recodificar únicamente las ventanas activas.
- **Analizador automático (`python3 -m fase2_analizador`):** consulta `Catalogo_Detectado`, analiza los clips activos con Gemini (`gemini-2.5-flash` por defecto), agrega movimientos y productos nuevos (`AUTO_DETECTADO`), actualiza `Resumen_Diario` con fórmulas y marca `analizado_ia = SI` en `indice_general.csv` e `indice_YYYY-MM-DD.csv` en Drive.

## Archivos principales
- `TapoCommon.cs` — Configuración, cálculo de horarios, estado y utilidades compartidas.
- `TapoGrabador.cs` — Servicio en segundo plano (mutex global multiusuario, FFmpeg, anti-suspensión, rclone, retención 7 días).
- `TapoPanel.cs` — Panel de control WinForms y lanzador directo en VLC (`--live` / `--live-lite`).
- `config.example.json` — Plantilla de configuración Fase 1 (las claves reales viven fuera de Git en `config.json`).
- `build.ps1` — Script de compilación y despliegue hacia `D:\Grabaciones_Negocio\_app`.
- `fase2_analizador/` — Analizador automático Fase 2 en Python (`python3 -m fase2_analizador`). Ver [fase2_analizador/README.md](fase2_analizador/README.md).
- `fase2_config.example.json` — Plantilla de configuración Fase 2 (la configuración real vive fuera de Git en `fase2_config.json`).
- `tests/test_fase2.py` — Pruebas unitarias y de integración para la Fase 2.
- `AGENTS.md` — Memoria técnica completa del proyecto para Antigravity.

## Compilación en Windows (Fase 1)
```powershell
.\build.ps1          # Solo compila TapoGrabador.exe y TapoPanel.exe
.\build.ps1 -Deploy  # Compila y despliega a D:\Grabaciones_Negocio\_app
```

## Ejecución de Fase 2
```bash
python3 -m fase2_analizador --dry-run          # Inspeccionar pendientes, audio y movimiento sin gastar API
python3 -m fase2_analizador                    # Analizar bloques pendientes y actualizar Control_Negocio_IA
```

## Cómo continuar desde Antigravity Web (celular) u otra PC
1. Abre **[antigravity.google.com](https://antigravity.google.com)** (o Antigravity en otra PC) con tu cuenta de Google.
2. Inicia una sesión remota / proyecto vinculado a este repositorio privado **`Business-ia-recorder`** en GitHub.
3. Antigravity leerá automáticamente **`AGENTS.md`** y tendrá todo el contexto del sistema para ejecutar y afinar la Fase 2 sin necesidad de encender la laptop de la tienda.
