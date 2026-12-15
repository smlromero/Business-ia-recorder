# Business-ia-recorder

Sistema ligero para capturar video y audio en caja con una cámara **TP-Link Tapo C210** en una laptop Windows de bajos recursos (4 GB RAM), respaldar bloques ordenados en **Google Drive** y preparar la base de datos para análisis automático con **Gemini + Google Sheets**.

## Estado del proyecto

### Fase 1: Captura automática + Respaldo en Google Drive (En producción)
- **Grabación ultraligera (`TapoGrabador.exe`):** copia directa H.264 2K (`2304x1296`) + audio `AAC` usando `FFmpeg` (~39 MB RAM totales), sin recodificar video.
- **Horarios:** Lunes a Viernes de `05:30` a `22:30`; Sábado y Domingo `24 horas`.
- **Bloques continuos de 30 minutos:** nombrados con fecha y hora exacta de inicio y fin (`caja_YYYY-MM-DD_HH-mm-ss_a_HH-mm-ss.mp4`) para preservar la cronología de cada venta.
- **Subida automática a Google Drive (`rclone`):** sube cada bloque terminado y sincroniza `indice_general.csv` + `indice_YYYY-MM-DD.csv`, eliminando copias locales después de 7 días solo cuando ya están confirmadas en Drive (`subido_drive = SI`).
- **Panel y vista en vivo (`TapoPanel.exe`):** interfaz en español + modo directo en calidad ligera (`--live-lite`) para abrir en VLC desde las cuentas `samuel` y `Tienda`.

### Fase 2: Extracción de ventas, inventario e ingresos/egresos con Gemini (Planeada)
- Lectura de bloques `.mp4` desde Google Drive (`Grabaciones_Negocio/`).
- **Catálogo Auto-Aprendido** y registro cronológico en **Google Sheets** (`Movimientos_Caja`, `Catalogo_Detectado`, `Resumen_Diario`, `Videos_Procesados`).
- Primer paso pendiente al retomar: calibración con un bloque real de 30 minutos de atención en caja.

## Archivos principales
- `TapoCommon.cs` — Configuración, cálculo de horarios, estado y utilidades compartidas.
- `TapoGrabador.cs` — Servicio en segundo plano (mutex global multiusuario, FFmpeg, anti-suspensión, rclone, retención 7 días).
- `TapoPanel.cs` — Panel de control WinForms y lanzador directo en VLC (`--live` / `--live-lite`).
- `config.example.json` — Plantilla de configuración (las claves reales viven fuera de Git en `config.json`).
- `build.ps1` — Script de compilación y despliegue hacia `D:\Grabaciones_Negocio\_app`.
- `AGENTS.md` — Memoria técnica completa del proyecto para Antigravity.

## Compilación en Windows
```powershell
.\build.ps1          # Solo compila TapoGrabador.exe y TapoPanel.exe
.\build.ps1 -Deploy  # Compila y despliega a D:\Grabaciones_Negocio\_app
```

## Cómo continuar desde Antigravity Web (celular) u otra PC
1. Abre **[antigravity.google.com](https://antigravity.google.com)** (o Antigravity en otra PC) con tu cuenta de Google.
2. Inicia una sesión remota / proyecto vinculado a este repositorio privado **`Business-ia-recorder`** en GitHub.
3. Antigravity leerá automáticamente **`AGENTS.md`** y tendrá todo el contexto del sistema para continuar con la Fase 2 (prueba de calibración con Gemini y Google Sheets) sin necesidad de encender la laptop de la tienda.
