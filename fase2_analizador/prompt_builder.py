"""Construcción de prompts calibrados, esquema JSON y normalización temporal/de catálogo."""

from __future__ import annotations

from collections import Counter
import hashlib
import math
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
                    "segundo_en_audio": {"type": "integer"},
                    "segundo_fin_audio": {"type": "integer"},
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
                    "necesita_verificacion_visual": {"type": "boolean"},
                    "motivo_verificacion": {"type": "string"},
                    "notas": {"type": "string"},
                },
                "required": [
                    "segmento_id",
                    "segundo_en_audio",
                    "segundo_fin_audio",
                    "tipo_movimiento",
                    "producto",
                    "categoria",
                    "presentacion",
                    "cantidad",
                    "monto_detectado",
                    "metodo_pago",
                    "confianza",
                    "necesita_verificacion_visual",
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
1. `VENTA`: Cliente recibe mercadería en mostrador/entrada y paga o acuerda pago. Si se lleva varios ítems en una sola compra, sepáralos si se distinguen claramente o agrúpalos sin duplicar el monto total (nunca pongas el monto total repetido en dos filas).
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
   - Devuelve únicamente JSON válido ajustado al esquema pedido."""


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

    return f"""PASO 1 (SOLO AUDIO AGRUPADO):
Estás escuchando un audio MP3 continuo de {int(round(total_audio_sec))} segundos que reúne el audio íntegro de los bloques de video ordenados cronológicamente (con ~1s de silencio entre archivos).

MAPA EXACTO DE SEGMENTOS:
{segments_table}

INSTRUCCIONES ESPECÍFICAS DEL PASO 1:
1. Para cada evento detectado indica `segmento_id` (ej. `"S1"`) y los segundos exactos dentro de ESTE audio (`segundo_en_audio`, `segundo_fin_audio`).
2. Escucha precios, kilos/unidades, vuelto ("toma", "tu vuelto", "son 7 soles") y pagos digitales ("Yape", "a qué número", confirmación de QR).
3. Marca `necesita_verificacion_visual: true` (y explica brevemente en `motivo_verificacion`) SIEMPRE QUE ocurra cualquiera de estas situaciones:
   - El producto no se nombra claramente (ej. "dame este", "¿cuánto pesa?", solo se oye bolsa/balanza).
   - No se escucha con certeza el monto final cobrado (`monto_detectado: null`).
   - No se distingue por voz si pagó en `EFECTIVO` o `DIGITAL` (`metodo_pago: "NO_VISIBLE"`).
   - Hay duda razonable de si fue una venta real en mostrador o una charla informal / llamada telefónica.
4. Si por voz TODO queda claro con certeza alta (`producto`, `monto_detectado` y `metodo_pago` distinto de `NO_VISIBLE` confirmados), marca `necesita_verificacion_visual: false` para registro directo sin video.
5. No inventes marcas ni montos que no se escuchen en el audio."""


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
- Transcribe `hora_reloj_camara` (`HH:MM:SS`) tal como aparece en la esquina superior izquierda en el instante de la entrega o cobro (o `""` si no se lee).
- Observa balanza, bolsas (ej. camote/cebolla/chifles/pan), botellas, pantalla de celular (Yape/Plin) o billetes/monedas.
- Devuelve JSON con la clave `"eventos"` siguiendo exactamente el esquema."""


def build_visual_batch_user_prompt(
    batch_segments: List[Any],
    total_video_sec: float,
) -> str:
    """Prompt dinámico de Paso 2 para analizar un lote visual con separadores `CLIP V1..Vk`."""
    clip_blocks: List[str] = []
    for seg in batch_segments:
        base_sec = parse_hms_seconds(seg.hora_inicio_bloque) or 0
        real_ini = format_hms(base_sec + int(round(seg.orig_start_sec)))
        real_fin = format_hms(base_sec + int(round(seg.orig_end_sec)))
        b1 = int(round(seg.batch_start_sec))
        b2 = int(round(seg.batch_end_sec))
        m1, s1 = divmod(b1, 60)
        m2, s2 = divmod(b2, 60)

        hyp = getattr(seg, "audio_hypothesis", None)
        if isinstance(hyp, dict):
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

        clip_blocks.append(
            f"- CLIP {seg.clip_id} (origen {seg.source_segment_id}) | "
            f"video {m1:02d}:{s1:02d}-{m2:02d}:{s2:02d} ({b1}s..{b2}s) | "
            f"archivo={seg.archivo} | hora_real {real_ini}-{real_fin}\n{hyp_desc}"
        )

    clips_table = "\n".join(clip_blocks)
    clip_ids_hint = ", ".join(f'"{seg.clip_id}"' for seg in batch_segments)

    return f"""PASO 2 (VERIFICACIÓN VISUAL POR LOTES — {len(batch_segments)} ESCENAS INDEPENDIENTES):
Estás viendo un video MP4 de {int(round(total_video_sec))} segundos que agrupa {len(batch_segments)} recortes quirúrgicos independientes, cada uno precedido por una pantalla oscura con el título `CLIP V1`, `CLIP V2`, etc.

MAPA EXACTO DE CLIPS EN ESTE VIDEO:
{clips_table}

INSTRUCCIONES ESTRICTAS DEL LOTE VISUAL:
1. Cada `CLIP V1..Vk` es una escena independiente. NUNCA mezcles productos, precios ni métodos de pago de un clip con los de otro clip.
2. En cada evento devuelto indica el `clip_id` exacto ({clip_ids_hint}) según la tarjeta separadora previa a esa escena.
3. Indica `segundo_en_clip` y `segundo_fin_clip` en segundos dentro de ESTE video combinado (dentro del rango `Xs..Ys` indicado para ese clip).
4. Transcribe `hora_reloj_camara` (`HH:MM:SS`) tal como aparece en la esquina superior izquierda en el instante de la entrega o cobro (o `""` si está ilegible).
5. Conserva el monto o detalle escuchado con claridad en la hipótesis del Paso 1 salvo contradicción visual evidente; si confirmas que en un clip NO hubo transacción real, NO emitas evento para ese `clip_id`.
6. Observa balanza, bolsas, botellas, pantalla de celular (Yape/Plin) o billetes/monedas y devuelve únicamente JSON válido con `"eventos"`."""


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
