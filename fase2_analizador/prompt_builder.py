"""Construcción de prompts calibrados, esquema JSON y normalización temporal/de catálogo."""

from __future__ import annotations

from collections import Counter
import hashlib
import math
from pathlib import Path
import re
import sqlite3
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple


STEP1_AUDIO_DIRECT_BOOLEANS: Tuple[str, ...] = (
    "producto_claro",
    "presentacion_clara",
    "cantidad_clara",
    "items_separados_claro",
    "monto_claro",
    "medio_pago_claro",
    "venta_concluida",
)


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


VISUAL_BATCH_RESPONSE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "eventos": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "clip_id": {"type": "string"},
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
                    "clip_id",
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


AUDIO_STEP1_RESPONSE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "eventos": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "segmento_id": {"type": "string"},
                    "segundo_inicio_completo": {"type": "integer"},
                    "segundo_fin_completo": {"type": "integer"},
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
                    "producto_claro": {"type": "boolean"},
                    "presentacion_clara": {"type": "boolean"},
                    "cantidad_clara": {"type": "boolean"},
                    "items_separados_claro": {"type": "boolean"},
                    "monto_claro": {"type": "boolean"},
                    "medio_pago_claro": {"type": "boolean"},
                    "venta_concluida": {"type": "boolean"},
                    "motivo_verificacion": {"type": "string"},
                    "notas": {"type": "string"},
                },
                "required": [
                    "segmento_id",
                    "segundo_inicio_completo",
                    "segundo_fin_completo",
                    "tipo_movimiento",
                    "producto",
                    "categoria",
                    "presentacion",
                    "cantidad",
                    "monto_detectado",
                    "metodo_pago",
                    "confianza",
                    "producto_claro",
                    "presentacion_clara",
                    "cantidad_clara",
                    "items_separados_claro",
                    "monto_claro",
                    "medio_pago_claro",
                    "venta_concluida",
                    "motivo_verificacion",
                    "notas",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["eventos"],
    "additionalProperties": False,
}


def build_visual_batch_response_schema(clip_ids: Sequence[str]) -> Dict[str, Any]:
    """Clona `VISUAL_BATCH_RESPONSE_SCHEMA` fijando `enum` obligatorio sobre `clip_id`."""
    import copy

    schema = copy.deepcopy(VISUAL_BATCH_RESPONSE_SCHEMA)
    clean_ids = [str(cid).strip() for cid in clip_ids if str(cid).strip()]
    if clean_ids:
        schema["properties"]["eventos"]["items"]["properties"]["clip_id"] = {
            "type": "string",
            "enum": clean_ids,
        }
    return schema


def load_official_product_keys(
    catalog_items: Sequence[Dict[str, Any]],
    sqlite_db_path: Optional[str] = None,
) -> Set[str]:
    """Obtiene el conjunto normalizado de nombres y alias `OFICIAL` desde catálogo y SQLite (si existe)."""
    official_keys: Set[str] = set()
    for item in catalog_items or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("estado", "")).strip().upper() != "OFICIAL":
            continue
        nk = normalize_product_key(str(item.get("nombre_estandar", "")))
        if nk:
            official_keys.add(nk)
        raw_alias = item.get("alias") or item.get("aliases")
        if isinstance(raw_alias, str) and raw_alias.strip():
            for part in raw_alias.split(","):
                ak = normalize_product_key(part)
                if ak:
                    official_keys.add(ak)
        elif isinstance(raw_alias, (list, tuple, set)):
            for part in raw_alias:
                ak = normalize_product_key(str(part))
                if ak:
                    official_keys.add(ak)

    db_raw = str(sqlite_db_path or "").strip()
    if db_raw and Path(db_raw).is_file():
        conn = None
        try:
            conn = sqlite3.connect(f"file:{Path(db_raw).resolve()}?mode=ro", uri=True)
            for row in conn.execute("SELECT nombre_key FROM productos WHERE estado = 'OFICIAL';").fetchall():
                if row and str(row[0] or "").strip():
                    official_keys.add(str(row[0]).strip())
            for row in conn.execute(
                """
                SELECT a.alias_key
                FROM alias_productos a
                JOIN productos p ON p.id_producto = a.id_producto
                WHERE p.estado = 'OFICIAL';
                """
            ).fetchall():
                if row and str(row[0] or "").strip():
                    official_keys.add(str(row[0]).strip())
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    return official_keys


def evaluate_step1_audio_direct(
    ev: Dict[str, Any],
    *,
    require_official_match: bool = False,
    official_keys: Optional[Set[str]] = None,
) -> Tuple[bool, List[str]]:
    """Validación determinista en Python de las 7 condiciones + reglas contables para `[AUDIO_DIRECTO]`."""
    reasons: List[str] = []
    if not isinstance(ev, dict):
        return False, ["evento_invalido"]

    tipo = str(ev.get("tipo_movimiento", "")).strip().upper()
    if tipo != "VENTA":
        reasons.append(f"tipo_no_venta:{tipo or 'VACIO'}")

    for field_name in STEP1_AUDIO_DIRECT_BOOLEANS:
        val = ev.get(field_name)
        if not (isinstance(val, bool) and val is True):
            reasons.append(f"condicion_falsa:{field_name}")

    monto = _parse_canonical_float(ev.get("monto_detectado"))
    if monto is None or monto <= 0.0:
        reasons.append("monto_invalido")

    cantidad = _parse_canonical_float(ev.get("cantidad"))
    if cantidad is None or cantidad <= 0.0:
        reasons.append("cantidad_invalida")

    metodo = str(ev.get("metodo_pago", "")).strip().upper()
    if metodo not in {"EFECTIVO", "DIGITAL"}:
        reasons.append(f"metodo_pago_no_claro:{metodo or 'VACIO'}")

    confianza = str(ev.get("confianza", "")).strip().upper()
    if confianza != "ALTA":
        reasons.append(f"confianza_no_alta:{confianza or 'VACIA'}")

    prod_key = normalize_product_key(str(ev.get("producto", "")))
    if not prod_key:
        reasons.append("producto_vacio")
    elif require_official_match:
        allowed = official_keys or set()
        if prod_key not in allowed:
            reasons.append("producto_no_oficial")

    return (len(reasons) == 0), reasons


def validate_visual_batch_event(
    ev: Dict[str, Any],
    batch_segments: Sequence[Any],
) -> Tuple[bool, Optional[Any], float, float, str]:
    """Valida `clip_id` exacto y que ningún timestamp supere la duración real de ese clip."""
    if not isinstance(ev, dict):
        return False, None, 0.0, 0.0, "evento_invalido"
    raw_cid = str(ev.get("clip_id", "") or "").strip().upper()
    if raw_cid.startswith("CLIP "):
        raw_cid = raw_cid[5:].strip()
    if not raw_cid:
        return False, None, 0.0, 0.0, "clip_id_faltante"

    matched_seg = None
    for seg in batch_segments:
        if str(getattr(seg, "clip_id", "") or "").strip().upper() == raw_cid:
            matched_seg = seg
            break
    if matched_seg is None:
        return False, None, 0.0, 0.0, f"clip_id_desconocido:{raw_cid}"

    raw_orig_start = getattr(matched_seg, "orig_start_sec", None)
    raw_orig_end = getattr(matched_seg, "orig_end_sec", None)
    orig_start_val = 0.0 if raw_orig_start is None else float(raw_orig_start)
    orig_end_val = 0.0 if raw_orig_end is None else float(raw_orig_end)
    real_dur = max(0.0, orig_end_val - orig_start_val)
    seg_ini = _parse_canonical_float(ev.get("segundo_en_clip"))
    seg_fin = _parse_canonical_float(ev.get("segundo_fin_clip"))
    if seg_ini is None:
        return False, None, 0.0, 0.0, "segundo_en_clip_invalido"
    if seg_fin is None:
        seg_fin = seg_ini

    if seg_ini < 0.0 or seg_fin < 0.0:
        return False, None, 0.0, 0.0, "timestamp_negativo"
    if seg_ini > real_dur or seg_fin > real_dur:
        return (
            False,
            None,
            0.0,
            0.0,
            f"timestamp_supera_duracion_clip:{max(seg_ini, seg_fin):.1f}>{real_dur:.1f}",
        )

    raw_real_start = getattr(matched_seg, "real_orig_start_sec", None)
    anchor_start = orig_start_val if raw_real_start is None else float(raw_real_start)
    orig_s = round(anchor_start + seg_ini, 2)
    orig_e = round(anchor_start + max(seg_ini, seg_fin), 2)
    return True, matched_seg, orig_s, orig_e, "OK"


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


def _catalog_status_priority(estado: str) -> int:
    return 0 if str(estado or "").strip().upper() == "OFICIAL" else 1


def _format_catalog_block(catalog_items: List[Dict[str, str]]) -> str:
    if not catalog_items:
        return "(Catálogo vacío por ahora: estandariza cada producto nuevo siguiendo 'Categoría + Marca + Presentación')."
    eligible = [
        item
        for item in catalog_items
        if str(item.get("nombre_estandar", "")).strip()
        and str(item.get("estado", "")).strip().upper() != "INACTIVO"
    ]
    if not eligible:
        return "(Catálogo vacío por ahora)."
    ordered = sorted(
        eligible,
        key=lambda x: (
            _catalog_status_priority(str(x.get("estado", ""))),
            str(x.get("id_producto", "")).strip(),
            normalize_product_key(str(x.get("nombre_estandar", ""))),
        ),
    )
    lines = []
    for item in ordered[:250]:
        nombre = str(item.get("nombre_estandar", "")).strip()
        cat = str(item.get("categoria", "")).strip()
        pres = str(item.get("presentacion", "")).strip()
        precio = str(item.get("precio_referencia", "")).strip()
        estado = str(item.get("estado", "")).strip()
        extra = f" | precio_ref={precio}" if precio else ""
        lines.append(f"- {nombre} ({cat} / {pres} | {estado}{extra})")
    return "\n".join(lines) if lines else "(Catálogo vacío por ahora)."


def build_static_system_prompt(
    catalog_items: List[Dict[str, str]],
    currency_symbol: str = "S/",
) -> str:
    """Prefijo fijo determinista para `role='system'` que habilita Implicit Caching en Gemini 4."""
    catalog_block = _format_catalog_block(catalog_items)
    return f"""Eres el auditor contable de una tienda/bodega minorista en Perú (moneda: {currency_symbol} Soles).
Analizas audio y/o video capturado por una cámara Tapo C210 enfocada sobre la zona de caja, balanza digital y mostrador.

CATÁLOGO EXISTENTE (ORDEN ESTABLE — REGLA ESTRICTA DE REUTILIZACIÓN):
Si un producto coincide con alguno de esta lista, DEBES usar EXACTAMENTE su `nombre_estandar`:
{catalog_block}

REGLAS DE NOMBRES PARA PRODUCTOS NUEVOS:
- Si no está en la lista, usa formato normalizado: `Categoría + Marca + Presentación` (ej. `Gaseosa Coca Cola 500ml`, `Cerveza Pilsen Lata 355ml`, `Snack Chifles Bolsa`).
- Si es producto a granel/peso sin marca visible, usa `Granel + Producto + Presentación` o `Verdura/Fruta + Producto + Presentación` (ej. `Granel Arroz Bolsa`, `Verdura Camote Bolsa`, `Verdura Cebolla China Atado`).
- Si no es posible identificar el producto con certeza, descríbelo de forma corta y honesta y coloca `confianza: "BAJA"`.

TIPOS DE MOVIMIENTO Y MÉTODOS DE PAGO:
1. `VENTA`: Cliente recibe mercadería en mostrador/entrada y paga o acuerda pago. Si se lleva varios ítems en una sola compra, emite una fila por cada producto con su monto individual real (nunca cargues el total conjunto a un solo producto, nunca dejes un ítem con monto vacío y nunca dupliques el total en dos filas).
2. `INGRESO_MERCADERIA`: Proveedor o vendedor descarga cajas, sacos o mercadería hacia estantes/almacén (sin venta a cliente).
3. `EGRESO_CAJA`: Salida explícita de efectivo de la caja (pago a proveedor, compras internas, retiro).
4. `REVISAR`: Operación ambigua donde parece haber compra/cobro pero no queda confirmada.
5. Métodos de pago:
   - `DIGITAL`: Pago con Yape/Plin (mención verbal de Yape/Plin/QR, cliente muestra pantalla de celular o escanea QR del mostrador).
   - `EFECTIVO`: Entrega de billetes/monedas, mención explícita de vuelto/sencillo o cobro en efectivo.
   - `NO_VISIBLE`: No se logra confirmar cómo pagó.
6. QUÉ IGNORAR (NO registrar):
   - Mascotas (ej. gatos), limpieza de mostrador (trapo amarillo), acomodo rutinario sin cliente, charlas entre familiares o conversaciones telefónicas que NO concluyen en entrega/cobro real en caja.
7. NUNCA INVENTES DATOS:
   - Si falta monto real, pon `monto_detectado: null`.
   - Devuelve únicamente JSON válido ajustado al esquema pedido.

GLOSARIO PERUANO DE MONEDA Y REGLAS ESTRICTAS DE PRECIO:
- **Moneda y jerga peruana ({currency_symbol} Soles):**
  - `sol`, `soles`, `luca`, `lucas`, `mango`, `mangos` = `{currency_symbol} 1.00` (ej.: `"tres lucas"` = `3.00`, `"luca y media"` = `1.50`).
  - `china` = `{currency_symbol} 0.50` (ej.: `"china"` = `0.50`, `"un sol china"` = `1.50`, `"tres china"` / `"tres lucas china"` = `3.50`, `"cinco china"` = `5.50`).
  - Entero + decena hablada = céntimos (ej.: `"dos veinte"` = `2.20`, `"tres cincuenta"` = `3.50`, `"uno ochenta"` = `1.80`).
  - Compras por monto en productos a granel/peso (ej.: `"dame 2 soles de plátano"`, `"tres china de zanahoria"`): `monto_detectado` es exactamente el monto pedido en soles (`2.00`, `3.50`).
- **Regla estricta "billete entregado ≠ precio":**
  - Prohibido registrar el billete entregado (`"cóbrate de 5"`, `"toma 10"`, `"¿tienes sencillo de 20?"`) como `monto_detectado`.
  - Si se escucha/ve billete entregado `B` y vuelto `V`, calcular `monto_detectado = B - V`.
  - Si solo se oye/ve el billete pero no se confirma con certeza el precio ni el vuelto, devolver `monto_detectado: null` (y en Paso 1 marcar obligatoriamente `monto_claro: false`).
- **Regla para compras de varios productos / total conjunto:**
  - Nunca cargues el total de varios ítems a un solo producto, nunca dupliques el total en dos filas ni dejes un ítem con monto vacío.
  - Si en Paso 1 solo se escucha un total conjunto sin el precio individual de cada artículo, marca obligatoriamente `items_separados_claro: false` y `monto_claro: false` para que Carril 2 los separe usando video + catálogo.
- **Uso de `precio_referencia` (`precio_ref`) del catálogo:**
  - Usa `precio_referencia` (`precio_ref`) del catálogo para desambiguar audio borroso o desglosar totales conjuntos entre productos conocidos, respetando siempre el monto real si hubo descuento o venta a granel."""


def build_audio_group_user_prompt(
    segment_maps: List[Any],
    total_audio_sec: float,
) -> str:
    """Prompt dinámico de Paso 1 para analizar audio concatenado de un grupo de videos (ej. 2h)."""
    table_lines = []
    for seg in segment_maps:
        base_sec = parse_hms_seconds(seg.hora_inicio_bloque) or 0
        real_ini = format_hms(base_sec + int(round(seg.orig_start_sec)))
        real_fin = format_hms(base_sec + int(round(seg.orig_end_sec)))
        c1 = int(round(seg.concat_start_sec))
        c2 = int(round(seg.concat_end_sec))
        m1, s1 = divmod(c1, 60)
        m2, s2 = divmod(c2, 60)
        table_lines.append(
            f"- {seg.segment_id} | audio {m1:02d}:{s1:02d}-{m2:02d}:{s2:02d} ({c1}s..{c2}s) -> "
            f"{seg.archivo} | hora_real {real_ini}-{real_fin}"
        )
    segments_table = "\n".join(table_lines)

    return f"""PASO 1 (SOLO AUDIO AGRUPADO — FILTRO ESTRICTO DE 7 CONDICIONES):
Estás escuchando un audio MP3 continuo de {int(round(total_audio_sec))} segundos que reúne el audio íntegro de los bloques de video ordenados cronológicamente (con ~1s de silencio entre archivos).

MAPA EXACTO DE SEGMENTOS:
{segments_table}

INSTRUCCIONES ESPECÍFICAS DEL PASO 1:
1. Para cada evento o pista de mostrador indica `segmento_id` (ej. `"S1"`) y el rango COMPLETO de la atención dentro de ESTE audio en `segundo_inicio_completo` y `segundo_fin_completo`.
2. Evalúa con rigor los 7 booleanos obligatorios de cada venta:
   - `producto_claro`: true SOLO si se escuchó literalmente el producto exacto (no "dame este", "uno de esos", ni solo ruido de bolsa).
   - `presentacion_clara`: true SOLO si se escuchó literalmente la marca y el tamaño, peso, sabor o envase exacto (`ml`, `L`, `g`, `kg`, lata/botella/sobre/etc.) cuando el producto tiene variantes. **REGLA EXPLÍCITA:** nombres genéricos sin marca ni presentación/tamaño real (ej.: `"Cerveza Botella Vidrio"`, `"Sillao Botella"`, `"Detergente Bolsa"`) deben marcar `presentacion_clara: false` para bajar a Carril 2 y NO pasar como `[AUDIO_DIRECTO]`.
   - `cantidad_clara`: true SOLO si la cantidad exacta está explícita y sin ambigüedad (`cantidad > 0`).
   - `items_separados_claro`: true SOLO si cada producto tiene su precio individual confirmado sin mezcla de varios ítems ni total conjunto sin desglosar. **REGLA EXPLÍCITA:** si solo se escucha un total conjunto de varios productos sin el precio individual de cada artículo, marca obligatoriamente `items_separados_claro: false` y `monto_claro: false` para que Carril 2 los separe usando video + catálogo (nunca cargues el total a un solo producto ni dejes un ítem con monto vacío).
   - `monto_claro`: true SOLO si se escuchó el monto final exacto cobrado (`monto_detectado > 0`, aplicando glosario peruano o `B - V`). **REGLA ESTRICTA BILLETE ≠ PRECIO:** prohibido usar el billete entregado (`"cóbrate de 5"`, `"toma 10"`, `"¿tienes sencillo de 20?"`) como `monto_detectado`; si se oye el billete pero no se confirma con certeza el precio ni el vuelto, marca obligatoriamente `monto_claro: false` (y `monto_detectado: null`) para enviarlo a Carril 2.
   - `medio_pago_claro`: true SOLO si se confirmó por voz `EFECTIVO` o `DIGITAL` (si es `NO_VISIBLE`, debe ser `false`).
   - `venta_concluida`: true SOLO si la entrega y el cobro concluyeron sin duda.
3. **VENTAS SILENCIOSAS (PISTAS NO VERBALES DE MOSTRADOR):**
   Si escuchas actividad de mostrador sin diálogo claro (bolsa, balanza, monedas/cajón de caja, pitido QR/Yape, botellas sobre mostrador o actividad sostenida), **emite igualmente el candidato** con `segundo_inicio_completo`..`segundo_fin_completo`, `venta_concluida: false` y `motivo_verificacion` describiendo la pista, para que Carril 2 lo verifique en video.
4. Para `INGRESO_MERCADERIA`, `EGRESO_CAJA` y `REVISAR`, explica en `motivo_verificacion` lo escuchado (Python siempre los enviará a Carril 2).
5. No inventes marcas, presentaciones ni montos que no se escuchen en el audio."""


def build_visual_confirm_user_prompt(
    archivo: str,
    fecha: str,
    hora_inicio_bloque: str,
    orig_start_sec: float,
    orig_end_sec: float,
    audio_hypothesis: Optional[Dict[str, Any]] = None,
    frame_timestamps: Optional[List[str]] = None,
) -> str:
    """Prompt dinámico de Paso 2 para verificación visual quirúrgica (fotos clave o mini-clip)."""
    m1, s1 = divmod(int(round(orig_start_sec)), 60)
    m2, s2 = divmod(int(round(orig_end_sec)), 60)
    dur_sec = max(1, int(round(orig_end_sec - orig_start_sec)))

    if audio_hypothesis:
        hyp_text = (
            f"HIPÓTESIS DESDE PASO 1 (AUDIO):\n"
            f"- Producto provisional: {audio_hypothesis.get('producto')}\n"
            f"- Tipo provisional: {audio_hypothesis.get('tipo_movimiento')}\n"
            f"- Monto provisional: {audio_hypothesis.get('monto_detectado')}\n"
            f"- Método pago provisional: {audio_hypothesis.get('metodo_pago')}\n"
            f"- Motivo de revisión visual: {audio_hypothesis.get('motivo_verificacion') or 'Confirmar producto, monto y método de pago'}\n"
            f"- Notas audio: {audio_hypothesis.get('notas')}\n"
            f"Usa estas imágenes/clip para CONFIRMAR, COMPLETAR o CORREGIR la hipótesis (o devolver eventos: [] si confirmas que NO hubo transacción real)."
        )
    else:
        hyp_text = (
            "VERIFICACIÓN VISUAL SIN HIPÓTESIS PREVIA:\n"
            "Observa cuidadosamente si hubo una transacción real en caja (venta, ingreso de mercadería o egreso). "
            "Si confirmas que no hubo transacción real, devuelve `\"eventos\": []`."
        )

    frames_note = ""
    if frame_timestamps:
        frames_note = (
            f"\n- Secuencia de {len(frame_timestamps)} fotogramas dentro del tramo: "
            + ", ".join(frame_timestamps)
            + "\n- Usa `segundo_en_clip` y `segundo_fin_clip` como segundos relativos (0.."
            + str(dur_sec)
            + ") dentro de esta ventana."
        )

    return f"""PASO 2 (VERIFICACIÓN VISUAL QUIRÚRGICA):
- Archivo origen: {archivo}
- Fecha: {fecha} | Hora inicio bloque completo: {hora_inicio_bloque}
- Ventana analizada en el bloque: {m1:02d}:{s1:02d} a {m2:02d}:{s2:02d} (desfase +{int(round(orig_start_sec))}s, duración {dur_sec}s)
- Reloj visible en la esquina superior izquierda: YYYY-MM-DD HH:MM:SS{frames_note}

{hyp_text}

Reglas finales:
- Conserva el monto o detalle escuchado con claridad en la hipótesis del Paso 1 si la escena visual no lo contradice; solo cámbialo si la imagen muestra un monto distinto o confirma que NO hubo venta real.
- Aplica la regla estricta billete ≠ precio (`B - V` si ves/escuchas billete entregado `B` y vuelto `V`; nunca registres el billete entregado como precio) y usa video + `precio_referencia` (`precio_ref`) del catálogo para desglosar totales conjuntos sin cargar el total a un solo producto ni dejar ítems con monto vacío (respetando siempre el monto real ante descuento o venta a granel).
- Transcribe `hora_reloj_camara` (`HH:MM:SS`) tal como aparece en la esquina superior izquierda en el instante de la entrega o cobro (o `""` si no se lee).
- Observa balanza, bolsas (ej. camote/cebolla/chifles/pan), botellas, pantalla de celular (Yape/Plin) o billetes/monedas.
- Devuelve JSON con la clave `"eventos"` siguiendo exactamente el esquema."""


def build_visual_batch_user_prompt(
    batch_segments: List[Any],
    total_video_sec: float,
) -> str:
    """Prompt dinámico de Paso 2 para analizar un lote visual con separadores `CLIP V1..Vk`."""
    clip_blocks: List[str] = []
    for idx, seg in enumerate(batch_segments):
        raw_ini = getattr(seg, "real_orig_start_sec", None)
        anchor_ini = float(seg.orig_start_sec if raw_ini is None else raw_ini)
        raw_fin = getattr(seg, "real_orig_end_sec", None)
        anchor_fin = float(seg.orig_end_sec if raw_fin is None else raw_fin)
        base_sec = parse_hms_seconds(seg.hora_inicio_bloque) or 0
        real_ini = format_hms(base_sec + int(round(anchor_ini)))
        real_fin = format_hms(base_sec + int(round(anchor_fin)))
        b1 = int(round(seg.batch_start_sec))
        b2 = int(round(seg.batch_end_sec))
        m1, s1 = divmod(b1, 60)
        m2, s2 = divmod(b2, 60)
        dur_max_int = max(0, int(math.floor(max(0.0, anchor_fin - anchor_ini))))

        hyp = getattr(seg, "audio_hypothesis", None)
        if isinstance(hyp, list) and hyp:
            parts_h = []
            for h_item in hyp:
                if isinstance(h_item, dict):
                    parts_h.append(
                        f"{h_item.get('tipo_movimiento')} {h_item.get('producto')} "
                        f"monto={h_item.get('monto_detectado')} pago={h_item.get('metodo_pago')} "
                        f"motivo={h_item.get('motivo_verificacion') or 'Verificar'}"
                    )
            hyp_desc = "  Hipótesis Paso 1 (audio): " + " ; ".join(parts_h)
        elif isinstance(hyp, dict):
            hyp_desc = (
                f"  Hipótesis Paso 1 (audio): producto={hyp.get('producto')} | "
                f"tipo={hyp.get('tipo_movimiento')} | monto={hyp.get('monto_detectado')} | "
                f"pago={hyp.get('metodo_pago')} | "
                f"motivo={hyp.get('motivo_verificacion') or 'Confirmar producto, monto y método de pago'} | "
                f"notas={hyp.get('notas')}"
            )
        else:
            hyp_desc = (
                "  Sin hipótesis previa de audio: verifica si hubo transacción real; si no hubo, NO emitas evento para este clip_id."
            )

        sep_note = ""
        if idx > 0:
            prev_cid = batch_segments[idx - 1].clip_id
            sep_note = f" | precedido por tarjeta: CLIP {seg.clip_id} | VENTANA NUEVA | NO UNIR CON {prev_cid}"

        clip_blocks.append(
            f"- CLIP {seg.clip_id} (origen {seg.source_segment_id}) | "
            f"video {m1:02d}:{s1:02d}-{m2:02d}:{s2:02d} ({b1}s..{b2}s) | "
            f"duracion_maxima=0..{dur_max_int}s | "
            f"archivo={seg.archivo} | hora_real {real_ini}-{real_fin}{sep_note}\n{hyp_desc}"
        )

    clips_table = "\n".join(clip_blocks)
    clip_ids_hint = ", ".join(f'"{seg.clip_id}"' for seg in batch_segments)

    return f"""PASO 2 (VERIFICACIÓN VISUAL POR LOTES — {len(batch_segments)} ESCENAS INDEPENDIENTES):
Estás viendo un video MP4 de {int(round(total_video_sec))} segundos que agrupa {len(batch_segments)} recortes quirúrgicos independientes.
- Todos los fotogramas de cada escena llevan el sello fijo `[V1]`, `[V2]`, ... en la **esquina superior derecha**.
- Entre escenas distintas hay una tarjeta silenciosa de 2.5–3.0 s: `CLIP V2 | VENTANA NUEVA | NO UNIR CON V1`.

MAPA EXACTO DE CLIPS EN ESTE VIDEO:
{clips_table}

INSTRUCCIONES ESTRICTAS DEL LOTE VISUAL:
1. Cada `CLIP V1..Vk` es una escena independiente. NUNCA mezcles productos, precios ni métodos de pago de un clip con los de otro clip.
2. En cada evento devuelto indica el `clip_id` exacto ({clip_ids_hint}) según el sello `[Vk]` de la esquina superior derecha.
3. Indica `segundo_en_clip` y `segundo_fin_clip` como segundos **relativos dentro de ESE `CLIP Vk` (`0` hasta su `duracion_maxima`)**. Nunca superes la duración real del clip.
4. Transcribe `hora_reloj_camara` (`HH:MM:SS`) tal como aparece en la esquina superior izquierda en el instante de la entrega o cobro (o `""` si está ilegible).
5. Conserva el monto o detalle escuchado con claridad en la hipótesis del Paso 1 salvo contradicción visual evidente; si confirmas que en un clip NO hubo transacción real, NO emitas evento para ese `clip_id`.
6. Aplica la regla estricta billete ≠ precio (`B - V` si ves/escuchas billete entregado `B` y vuelto `V`; nunca registres el billete entregado como precio) y usa video + `precio_referencia` (`precio_ref`) del catálogo para desglosar totales conjuntos sin cargar el total a un solo producto ni dejar ítems con monto vacío (respetando siempre el monto real ante descuento o venta a granel).
7. Observa balanza, bolsas, botellas, pantalla de celular (Yape/Plin) o billetes/monedas y devuelve únicamente JSON válido con `"eventos"`."""


def build_analysis_prompt(
    fecha_video: str,
    hora_inicio_bloque: str,
    clip_offset_sec: float,
    clip_duration_sec: float,
    has_real_audio: bool,
    catalog_items: List[Dict[str, str]],
    currency_symbol: str = "S/",
) -> str:
    """Construye el prompt calibrado para analizar un segmento activo en caja (modo video directo)."""
    catalog_block = _format_catalog_block(catalog_items)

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
1. `VENTA`: Cliente recibe productos en mostrador/entrada y paga o acuerda pago. Si en una misma atención se lleva varios productos distintos, emite una fila por cada producto con su monto individual real (nunca cargues el total conjunto a un solo producto, nunca dejes un ítem con monto vacío y nunca dupliques el total en varios ítems). Aplica la regla estricta billete ≠ precio (`B - V` si ves/escuchas billete entregado `B` y vuelto `V`; nunca registres el billete entregado como precio) y usa `precio_referencia` (`precio_ref`) del catálogo para desambiguar audio borroso o desglosar totales entre productos conocidos, respetando siempre el monto real ante descuento o venta a granel.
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
    """Elimina duplicados producidos en la zona de solape entre dos subclips consecutivos del mismo archivo."""
    if not events:
        return []

    conf_rank = {"ALTA": 3, "MEDIA": 2, "BAJA": 1}

    def score(ev: Dict[str, Any]) -> tuple:
        has_amt = 1 if ev.get("monto_detectado") is not None else 0
        c = conf_rank.get(str(ev.get("confianza", "")).upper(), 0)
        src_bonus = 1 if str(ev.get("_source", "")).startswith("visual") else 0
        return (has_amt, c, src_bonus, len(str(ev.get("notas", ""))))

    ordered = sorted(
        events,
        key=lambda e: (str(e.get("_archivo", "")), float(e.get("_abs_start_sec", 0.0))),
    )
    kept: List[Dict[str, Any]] = []

    for ev in ordered:
        ev_arch = str(ev.get("_archivo", ""))
        ev_key = normalize_product_key(str(ev.get("producto", "")))
        ev_type = str(ev.get("tipo_movimiento", "")).upper()
        ev_t = float(ev.get("_abs_start_sec", 0.0))

        matched_idx: Optional[int] = None
        for idx in range(len(kept) - 1, -1, -1):
            prev = kept[idx]
            prev_arch = str(prev.get("_archivo", ""))
            if ev_arch and prev_arch and ev_arch != prev_arch:
                continue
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


def _parse_canonical_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return 0.0 if parsed == 0.0 else parsed


def _format_canonical_decimal(value: Any, decimals: int) -> str:
    parsed = _parse_canonical_float(value)
    if parsed is None:
        return "null"
    rounded = round(parsed, decimals)
    if abs(rounded) < 0.5 * (10 ** (-decimals)) or rounded == 0.0:
        rounded = 0.0
    return f"{rounded:.{decimals}f}"


def _build_event_uid_base_key(
    *,
    archivo_video: str,
    fecha: str,
    tipo_movimiento: str,
    hora: str = "",
    producto: str = "",
    cantidad: Any = None,
    monto_detectado: Any = None,
    abs_start_sec: Any = None,
) -> str:
    raw_file = str(archivo_video or "").strip()
    archivo_norm = re.split(r"[\\/]", raw_file)[-1].lower() if raw_file else ""
    fecha_norm = str(fecha or "").strip()
    tipo_norm = str(tipo_movimiento or "").strip().upper()

    parsed_sec = _parse_canonical_float(abs_start_sec)
    if parsed_sec is not None:
        sec_int = int(round(parsed_sec))
        if sec_int == 0:
            sec_int = 0
        anchor = f"sec:{sec_int}"
    else:
        anchor = f"hms:{str(hora or '').strip()}"

    producto_key = normalize_product_key(str(producto or ""))
    cantidad_norm = _format_canonical_decimal(cantidad, 3)
    monto_norm = _format_canonical_decimal(monto_detectado, 2)
    return (
        f"v1|{archivo_norm}|{fecha_norm}|{tipo_norm}|{anchor}|"
        f"{producto_key}|{cantidad_norm}|{monto_norm}"
    )


def compute_event_uid(
    *,
    archivo_video: str,
    fecha: str,
    tipo_movimiento: str,
    hora: str = "",
    producto: str = "",
    cantidad: Any = None,
    monto_detectado: Any = None,
    abs_start_sec: Any = None,
    occurrence_index: int = 0,
) -> str:
    """Genera un `evento_uid` estable e idempotente compartido con Fase 3."""
    base_key = _build_event_uid_base_key(
        archivo_video=archivo_video,
        fecha=fecha,
        tipo_movimiento=tipo_movimiento,
        hora=hora,
        producto=producto,
        cantidad=cantidad,
        monto_detectado=monto_detectado,
        abs_start_sec=abs_start_sec,
    )
    occ = max(0, int(occurrence_index))
    canonical = f"{base_key}|{occ}"
    return "ev_" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def attach_event_uids(
    archivo: str,
    fecha: str,
    hora_inicio_bloque: str,
    events: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Adjunta `evento_uid` estable a cada evento limpio sin alterar las columnas de Sheets."""
    counts: Counter[str] = Counter()
    for ev in events:
        if not isinstance(ev, dict):
            continue
        offset_sec = float(ev.get("_clip_offset_sec", 0.0) or 0.0)
        seg_ini = float(ev.get("segundo_en_clip", 0) or 0.0)
        abs_start = ev.get("_abs_start_sec")
        hora_exacta = compute_exact_time(
            hora_inicio_bloque,
            offset_sec,
            seg_ini,
            str(ev.get("hora_reloj_camara", "")),
        )
        base_key = _build_event_uid_base_key(
            archivo_video=archivo,
            fecha=fecha,
            tipo_movimiento=str(ev.get("tipo_movimiento", "REVISAR")),
            hora=hora_exacta,
            producto=str(ev.get("producto", "")),
            cantidad=ev.get("cantidad"),
            monto_detectado=ev.get("monto_detectado"),
            abs_start_sec=abs_start,
        )
        occ_idx = counts[base_key]
        counts[base_key] += 1
        ev["evento_uid"] = compute_event_uid(
            archivo_video=archivo,
            fecha=fecha,
            tipo_movimiento=str(ev.get("tipo_movimiento", "REVISAR")),
            hora=hora_exacta,
            producto=str(ev.get("producto", "")),
            cantidad=ev.get("cantidad"),
            monto_detectado=ev.get("monto_detectado"),
            abs_start_sec=abs_start,
            occurrence_index=occ_idx,
        )
    return events
