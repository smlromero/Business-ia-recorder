"""Construcción de prompts calibrados, esquema JSON y normalización temporal/de catálogo."""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List, Optional


RESPONSE_SCHEMA: Dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "eventos": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "segundo_en_clip": {"type": "INTEGER"},
                    "segundo_fin_clip": {"type": "INTEGER"},
                    "hora_reloj_camara": {"type": "STRING"},
                    "tipo_movimiento": {
                        "type": "STRING",
                        "enum": ["VENTA", "INGRESO_MERCADERIA", "EGRESO_CAJA", "REVISAR"],
                    },
                    "producto": {"type": "STRING"},
                    "categoria": {"type": "STRING"},
                    "presentacion": {"type": "STRING"},
                    "cantidad": {"type": "NUMBER"},
                    "monto_detectado": {"type": "NUMBER", "nullable": True},
                    "metodo_pago": {
                        "type": "STRING",
                        "enum": ["EFECTIVO", "DIGITAL", "NO_VISIBLE"],
                    },
                    "confianza": {
                        "type": "STRING",
                        "enum": ["ALTA", "MEDIA", "BAJA"],
                    },
                    "notas": {"type": "STRING"},
                },
                "required": [
                    "segundo_en_clip",
                    "segundo_fin_clip",
                    "hora_reloj_camara",
                    "tipo_movimiento",
                    "producto",
                    "categoria",
                    "presentacion",
                    "cantidad",
                    "monto_detectado",
                    "metodo_pago",
                    "confianza",
                    "notas",
                ],
            },
        }
    },
    "required": ["eventos"],
}


OPENAI_RESPONSE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "eventos": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "segundo_en_clip": {"type": "integer"},
                    "segundo_fin_clip": {"type": "integer"},
                    "hora_reloj_camara": {"type": "string"},
                    "tipo_movimiento": {
                        "type": "string",
                        "enum": ["VENTA", "INGRESO_MERCADERIA", "EGRESO_CAJA", "REVISAR"],
                    },
                    "producto": {"type": "string"},
                    "categoria": {"type": "string"},
                    "presentacion": {"type": "string"},
                    "cantidad": {"type": "number"},
                    "monto_detectado": {"type": ["number", "null"]},
                    "metodo_pago": {
                        "type": "string",
                        "enum": ["EFECTIVO", "DIGITAL", "NO_VISIBLE"],
                    },
                    "confianza": {
                        "type": "string",
                        "enum": ["ALTA", "MEDIA", "BAJA"],
                    },
                    "notas": {"type": "string"},
                },
                "required": [
                    "segundo_en_clip",
                    "segundo_fin_clip",
                    "hora_reloj_camara",
                    "tipo_movimiento",
                    "producto",
                    "categoria",
                    "presentacion",
                    "cantidad",
                    "monto_detectado",
                    "metodo_pago",
                    "confianza",
                    "notas",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["eventos"],
    "additionalProperties": False,
}


def normalize_product_key(name: str) -> str:
    """Normaliza un nombre de producto para evitar duplicados en el catálogo."""
    text = unicodedata.normalize("NFKD", (name or "").strip())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def parse_hms_seconds(hms: str) -> Optional[int]:
    """Convierte 'HH:MM:SS' a segundos del día (0..86399) o None si es inválido."""
    m = re.match(r"^\s*(\d{1,2}):(\d{2}):(\d{2})\s*$", hms or "")
    if not m:
        return None
    hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        return None
    return hh * 3600 + mm * 60 + ss


def format_hms(total_seconds: int) -> str:
    sec = int(total_seconds) % 86400
    hh, rem = divmod(sec, 3600)
    mm, ss = divmod(rem, 60)
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def compute_exact_time(
    hora_inicio_bloque: str,
    clip_offset_sec: float,
    segundo_en_clip: float,
    hora_reloj_camara: str = "",
) -> str:
    """Suma hora_inicio + offset + segundo_en_clip y contrasta con el reloj sobreimpreso."""
    base_sec = parse_hms_seconds(hora_inicio_bloque)
    if base_sec is None:
        base_sec = 0
    calc_sec = (base_sec + int(round(clip_offset_sec + max(0.0, segundo_en_clip)))) % 86400

    cam_sec = parse_hms_seconds(hora_reloj_camara)
    if cam_sec is not None:
        diff = min((cam_sec - calc_sec) % 86400, (calc_sec - cam_sec) % 86400)
        if diff <= 90:
            return format_hms(cam_sec)
    return format_hms(calc_sec)


def format_video_minute_range(clip_offset_sec: float, seg_ini: float, seg_fin: float) -> str:
    """Devuelve rango 'MM:SS-MM:SS' relativo al inicio del bloque de 30 minutos."""
    abs_ini = max(0, int(round(clip_offset_sec + max(0.0, seg_ini))))
    abs_fin = max(abs_ini, int(round(clip_offset_sec + max(0.0, seg_fin))))
    m1, s1 = divmod(abs_ini, 60)
    m2, s2 = divmod(abs_fin, 60)
    return f"{m1:02d}:{s1:02d}-{m2:02d}:{s2:02d}"


def build_analysis_prompt(
    fecha_video: str,
    hora_inicio_bloque: str,
    clip_offset_sec: float,
    clip_duration_sec: float,
    has_real_audio: bool,
    catalog_items: List[Dict[str, str]],
    currency_symbol: str = "S/",
) -> str:
    """Construye el prompt calibrado para analizar un segmento activo en caja."""
    if catalog_items:
        lines = []
        for item in catalog_items[:150]:
            nombre = item.get("nombre_estandar", "").strip()
            cat = item.get("categoria", "").strip()
            pres = item.get("presentacion", "").strip()
            precio = item.get("precio_referencia", "").strip()
            estado = item.get("estado", "").strip()
            extra = f" | precio_ref={precio}" if precio else ""
            lines.append(f"- {nombre} ({cat} / {pres} | {estado}{extra})")
        catalog_block = "\n".join(lines)
    else:
        catalog_block = "(Catálogo vacío por ahora: estandariza cada producto nuevo siguiendo 'Categoría + Marca + Presentación')."

    audio_note = (
        "El clip SÍ tiene audio real: escucha con atención montos cobrados, vuelto, nombres de productos a granel o pedidos por el cliente. "
        "IMPORTANTE: distingue conversaciones telefónicas o comentarios informales sobre precios de una VENTA real; solo registra VENTA cuando el cliente efectivamente recibe mercadería y paga o acuerda pago."
        if has_real_audio
        else "AVISO: Este clip NO tiene audio utilizable (cámara en silencio digital). No inventes montos ni sabores/marcas que no se lean visualmente; coloca monto_detectado=null si no es visible y confianza='MEDIA' o 'BAJA'."
    )

    offset_mm, offset_ss = divmod(int(round(clip_offset_sec)), 60)

    return f"""Eres el auditor contable de una tienda/bodega minorista en Perú (moneda: {currency_symbol} Soles).
Estás viendo un fragmento de cámara de seguridad (Tapo C210) ubicada sobre la zona de caja y mostrador.

CONTEXTO DEL CLIP:
- Fecha del bloque: {fecha_video}
- Hora inicio del bloque completo: {hora_inicio_bloque}
- Desfase de este clip dentro del bloque: +{offset_mm:02d}:{offset_ss:02d} ({int(round(clip_offset_sec))} segundos desde el inicio del bloque)
- Duración de este clip: {int(round(clip_duration_sec))} segundos
- Reloj visible en la esquina superior izquierda de la imagen: YYYY-MM-DD HH:MM:SS
- Audio: {audio_note}

CATÁLOGO EXISTENTE (REGLA ESTRICTA DE REUTILIZACIÓN):
Si un producto coincide con alguno de esta lista, DEBES usar EXACTAMENTE su `nombre_estandar`:
{catalog_block}

REGLAS PARA PRODUCTOS NUEVOS:
- Si no está en la lista, usa formato normalizado: `Categoría + Marca + Presentación` (por ejemplo: `Gaseosa Coca Cola 500ml`, `Cerveza Pilsen Lata 355ml`, `Snack Chifles Bolsa`).
- Si es producto a granel sin marca visible, usa `Granel + Producto + Presentación` (ej. `Granel Arroz Bolsa`, `Verdura Cebolla China Atado`, `Verdura Camote Bolsa`).
- Si no es posible identificarlo ni visualmente ni por audio, usa una descripción honesta corta y marca `confianza: "BAJA"`.

DETECCIÓN DE MOVIMIENTOS Y MÉTODOS DE PAGO:
1. `VENTA`: Cliente recibe productos en mostrador/entrada y paga o acuerda pago. Si en una misma atención se lleva varios productos distintos, puedes crear un ítem por cada producto claro o agrupar cuando no se distinga el detalle, pero nunca duplicar el monto total en varios ítems (pon el monto proporcional o `null` con nota clara).
2. `INGRESO_MERCADERIA`: Proveedor o vendedor descarga cajas, sacos o mercadería nueva hacia la tienda/estantes (sin compra de cliente).
3. `EGRESO_CAJA`: Salida de dinero en efectivo de la caja (pago a proveedor, retiro, vuelto fuera de venta).
4. `REVISAR`: Operación ambigua donde parece haber transacción pero queda tapada o dudosa.
5. Métodos de pago:
   - `DIGITAL`: El cliente muestra pantalla de celular o escanea el cartel QR de Yape/Plin en el mostrador, o el vendedor verifica confirmación en su celular.
   - `EFECTIVO`: Entrega visible de billetes o monedas, o conteo de cambio/monedas.
   - `NO_VISIBLE`: No se logra confirmar cómo pagó.
6. QUÉ IGNORAR (NO registrar):
   - Mascotas (gatos caminando), limpieza del mostrador (trapo amarillo), acomodo rutinario de estantes por el vendedor sin entrega a cliente ni movimiento de dinero, o conversaciones telefónicas que no terminan en compra.
7. NUNCA INVENTES DATOS:
   - Si el monto no se ve ni se escucha con certeza, devuelve `monto_detectado: null`.
   - En `hora_reloj_camara`, transcribe la hora `HH:MM:SS` que se lee en la esquina superior izquierda en el instante de la entrega/cobro (o `""` si está ilegible).

Devuelve únicamente JSON válido con la clave `"eventos"` siguiendo exactamente el esquema solicitado."""


def deduplicate_overlap_events(events: List[Dict[str, Any]], window_sec: float = 12.0) -> List[Dict[str, Any]]:
    """Elimina duplicados producidos en la zona de solape entre dos subclips consecutivos."""
    if not events:
        return []

    conf_rank = {"ALTA": 3, "MEDIA": 2, "BAJA": 1}

    def score(ev: Dict[str, Any]) -> tuple:
        has_amt = 1 if ev.get("monto_detectado") is not None else 0
        c = conf_rank.get(str(ev.get("confianza", "")).upper(), 0)
        return (has_amt, c, len(str(ev.get("notas", ""))))

    ordered = sorted(events, key=lambda e: float(e.get("_abs_start_sec", 0.0)))
    kept: List[Dict[str, Any]] = []

    for ev in ordered:
        ev_key = normalize_product_key(str(ev.get("producto", "")))
        ev_type = str(ev.get("tipo_movimiento", "")).upper()
        ev_t = float(ev.get("_abs_start_sec", 0.0))

        matched_idx: Optional[int] = None
        for idx in range(len(kept) - 1, -1, -1):
            prev = kept[idx]
            prev_t = float(prev.get("_abs_start_sec", 0.0))
            if (ev_t - prev_t) > window_sec:
                break
            prev_key = normalize_product_key(str(prev.get("producto", "")))
            prev_type = str(prev.get("tipo_movimiento", "")).upper()
            if prev_type == ev_type and prev_key == ev_key:
                matched_idx = idx
                break

        if matched_idx is None:
            kept.append(ev)
        else:
            if score(ev) > score(kept[matched_idx]):
                kept[matched_idx] = ev

    return kept
