# Business-ia-recorder

Sistema ligero para capturar video y audio en caja con una cámara **TP-Link Tapo C210** en una laptop Windows de bajos recursos (4 GB RAM), respaldar bloques ordenados en **Google Drive** y preparar la base de datos para análisis automático con **Gemini + Google Sheets**.

## Estado del proyecto

### Fase 1: Captura automática + Respaldo en Google Drive (En producción)
- **Grabación ultraligera (`TapoGrabador.exe`):** copia directa H.264 2K (`2304x1296`) + audio `AAC` usando `FFmpeg` (~39 MB RAM totales), sin recodificar video.
- **Horarios:** Lunes a Viernes de `05:30` a `22:30`; Sábado y Domingo `24 horas`.
- **Bloques continuos de 30 minutos:** nombrados con fecha y hora exacta de inicio y fin (`caja_YYYY-MM-DD_HH-mm-ss_a_HH-mm-ss.mp4`) para preservar la cronología de cada venta.
- **Subida automática a Google Drive (`rclone`):** sube cada bloque terminado y sincroniza `indice_general.csv` + `indice_YYYY-MM-DD.csv`, eliminando copias locales después de 7 días solo cuando ya están confirmadas en Drive (`subido_drive = SI`).
- **Panel y vista en vivo (`TapoPanel.exe`):** interfaz en español + modo directo en calidad ligera (`--live-lite`) para abrir en VLC desde las cuentas `samuel` y `Tienda`.

### Fase 2: Extracción optimizada con Gemini 4 Hydrogen + Google Sheets (En producción)
- **Google Sheet `Control_Negocio_IA`** dentro de `Grabaciones_Negocio/` con las 4 pestañas: `Movimientos_Caja`, `Catalogo_Detectado`, `Resumen_Diario` y `Videos_Procesados`.
- **Zona ROI en caja (`[0.40, 0.02, 0.98, 0.57]`) y diagnóstico de audio (`fase2_analizador/motion_filter.py`):** escanea cada bloque con PyAV + Pillow midiendo movimiento exclusivamente en caja/balanza/cliente (ignorando reloj digital, estantes estáticos y mascotas en el piso) y descarta bloques vacíos (`SIN_MOVIMIENTO`, costo IA = 0).
- **Flujo híbrido en 2 pasos con agrupación de 2 horas (`fase2_analizador/analyzer.py`):**
  1. **Paso 1 (Audio agrupado):** concatena ventanas activas de bloques consecutivos (hasta 2 h o 30 min activos) en un MP3 ligero (`~25 tok/s`) y lo analiza en una sola llamada con **`gemini-4-hydrogen`** (`thinking: high`, prefijo estable para Implicit Caching).
  2. **Paso 2 (Verificación visual quirúrgica):** solo cuando falta producto, monto, método de pago o hay movimiento ROI sostenido sin diálogo, envía un mini-clip MP4 720p acotado a `<= 55 s` (+20 s extra al final para captar pagos en caja) o fotos clave (`--visual-mode keyframes`) para confirmar la venta, leer Yape/Plin o descartar falsas alarmas.
- **Soporte Free -> Paid + Flex / Batch (`fase2_analizador/gemini_client.py`):** usa por defecto la clave Free Tier (`GEMINI_FREE_API_KEY`), con detección inmediata de cuota diaria agotada (RPD) y respaldo automático a Paid Tier (`GEMINI_PAID_KEY_V2`) en modalidad **Flex (-50 % síncrono)** y **Batch API (-50 % asíncrono)**.

## Archivos principales
- `TapoCommon.cs` — Configuración, cálculo de horarios, estado y utilidades compartidas.
- `TapoGrabador.cs` — Servicio en segundo plano (mutex global multiusuario, FFmpeg, anti-suspensión, rclone, retención 7 días).
- `TapoPanel.cs` — Panel de control WinForms y lanzador directo en VLC (`--live` / `--live-lite`).
- `config.example.json` — Plantilla de configuración Fase 1 (las claves reales viven fuera de Git en `config.json`).
- `build.ps1` — Script de compilación y despliegue hacia `D:\Grabaciones_Negocio\_app`.
- `fase2_analizador/` — Analizador automático Fase 2 en Python (`python3 -m fase2_analizador`). Ver [fase2_analizador/README.md](fase2_analizador/README.md).
- `fase2_config.example.json` — Plantilla de configuración Fase 2 (la configuración real vive fuera de Git en `fase2_config.json`).
- `tests/test_fase2.py` — Pruebas unitarias y de integración real para la Fase 2 (`25` tests).
- `AGENTS.md` — Memoria técnica completa del proyecto para Antigravity.

## Compilación en Windows (Fase 1)
```powershell
.\build.ps1          # Solo compila TapoGrabador.exe y TapoPanel.exe
.\build.ps1 -Deploy  # Compila y despliega a D:\Grabaciones_Negocio\_app
```

## Ejecución de Fase 2
```bash
python3 -m fase2_analizador --list-only                     # Ver bloques pendientes sin descargar
python3 -m fase2_analizador --dry-run --limit 4             # Inspeccionar ROI, audio y agrupación 2h
python3 -m fase2_analizador --group-hours 2 --thinking high # Flujo híbrido agrupado en vivo
python3 -m fase2_analizador --service-tier flex             # Respaldo Paid Tier con 50% descuento
python3 -m fase2_analizador --service-tier batch            # Envío asíncrono Batch API (-50%)
```

## Cómo continuar desde Antigravity Web (celular) u otra PC
1. Abre **[antigravity.google.com](https://antigravity.google.com)** (o Antigravity en otra PC) con tu cuenta de Google.
2. Inicia una sesión remota / proyecto vinculado a este repositorio privado **`Business-ia-recorder`** en GitHub.
3. Antigravity leerá automáticamente **`AGENTS.md`** y tendrá todo el contexto del sistema para ejecutar y afinar la Fase 2 sin necesidad de encender la laptop de la tienda.
