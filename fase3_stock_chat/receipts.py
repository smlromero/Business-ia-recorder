"""Procesamiento de fotos de boletas: SHA-256, OCR Free-only, 3 candados y `Deshacer`."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hashlib
import json
import math
from pathlib import Path
import re
import secrets
import sqlite3
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import unicodedata

from .config import Phase3Config
from .gemini_free import (
    FreeOcrResult,
    FreeOcrUnavailableError,
    detect_image_mime,
    extract_receipt_ocr_free,
)
from .ledger import append_stock_movement, normalize_product_key, resolve_product
from .messaging import ActionButton, MessagingAdapter
from .reconciliation import reconcile_receipt
from .stock_engine import (
    evaluate_inventory,
    format_aware_iso,
    normalize_now,
    parse_aware_datetime,
    resolve_timezone,
)


_MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}

_RECEIPT_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "ruc_proveedor": {"type": ["string", "null"]},
        "razon_social": {"type": ["string", "null"]},
        "serie_numero": {"type": ["string", "null"]},
        "fecha_emision": {"type": ["string", "null"]},
        "moneda": {"type": ["string", "null"]},
        "subtotal": {"type": ["number", "null"]},
        "igv": {"type": ["number", "null"]},
        "monto_total": {"type": ["number", "null"]},
        "precios_incluyen_igv": {"type": ["boolean", "null"]},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "texto_crudo": {"type": "string"},
                    "id_producto_sugerido": {"type": ["string", "null"]},
                    "cantidad_bulto": {"type": ["number", "null"]},
                    "factor_conversion_sugerido": {"type": ["number", "null"]},
                    "unidades_totales": {"type": ["number", "null"]},
                    "precio_linea": {"type": ["number", "null"]},
                    "precio_unitario_neto": {"type": ["number", "null"]},
                },
                "required": ["texto_crudo", "cantidad_bulto", "precio_linea"],
            },
        },
    },
    "required": ["monto_total", "precios_incluyen_igv", "items"],
}


@dataclass(frozen=True)
class ThreeLocksResult:
    """Resultado determinístico en Python de los 3 candados de auto-confirmación."""

    passed: bool
    lock1_aritmetico: bool
    lock2_alias: bool
    lock3_no_duplicado: bool
    motivos_fallo: List[str] = field(default_factory=list)
    items_resueltos: List[Dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class ReceiptProcessResult:
    """Resultado al ingresar o reprocesar una foto de boleta."""

    status: str  # "AUTO_CONFIRMADO" | "PENDIENTE_CONFIRMAR" | "PENDIENTE_OCR" | "DUPLICADO"
    comprobante_id: Optional[int]
    estado_stock: str
    estado_conciliacion: str
    hash_imagen: str
    motivo: str = ""
    lock_result: Optional[ThreeLocksResult] = None
    undo_token: Optional[str] = None
    actions: List[ActionButton] = field(default_factory=list)
    mensaje: str = ""


@dataclass(frozen=True)
class ReceiptActionResult:
    """Resultado atómico de callbacks `CONFIRMAR_BOLETA` y `DESHACER_BOLETA`."""

    token: str
    status: str  # "OK" | "NOT_FOUND" | "ALREADY_RESOLVED" | "EXPIRED" | "CONFLICT" | "INVALID"
    applied: bool
    comprobante_id: Optional[int] = None
    estado_stock: Optional[str] = None
    estado_conciliacion: Optional[str] = None
    undo_token: Optional[str] = None
    mensaje: str = ""


OcrCallable = Callable[..., FreeOcrResult]


def _normalize_plain_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(text or "").strip())
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", stripped.lower()).split())


def has_external_payment_keyword(caption: Optional[str], keywords: Sequence[str]) -> bool:
    """Detecta palabras clave de pago externo ignorando mayúsculas y tildes."""
    norm_caption = _normalize_plain_text(caption or "")
    if not norm_caption:
        return False
    tokens = set(norm_caption.split())
    for kw in keywords:
        norm_kw = _normalize_plain_text(kw)
        if not norm_kw:
            continue
        if " " in norm_kw:
            if f" {norm_kw} " in f" {norm_caption} ":
                return True
        elif norm_kw in tokens:
            return True
    return False


def _strict_finite_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return 0.0 if parsed == 0.0 else parsed


def _generate_token() -> str:
    return f"tk_{secrets.token_hex(6)}"


def _insert_token(
    conn: sqlite3.Connection,
    *,
    tipo: str,
    payload: Dict[str, Any],
    expira_en: str,
) -> str:
    payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    for _ in range(5):
        token = _generate_token()
        try:
            conn.execute(
                """
                INSERT INTO interacciones_pendientes (token, tipo, payload_json, expira_en, resuelto)
                VALUES (?, ?, ?, ?, 0);
                """,
                (token, tipo, payload_json, expira_en),
            )
            return token
        except sqlite3.IntegrityError:
            continue
    raise RuntimeError("No se pudo generar un token único para comprobante.")


def _cleanup_tokens(conn: sqlite3.Connection, tokens: Sequence[str]) -> None:
    clean = [t for t in tokens if t]
    if not clean:
        return
    placeholders = ", ".join("?" for _ in clean)
    with conn:
        conn.execute(
            f"DELETE FROM interacciones_pendientes WHERE token IN ({placeholders}) AND resuelto = 0;",
            tuple(clean),
        )


def _save_receipt_image(image_bytes: bytes, hash_imagen: str, cfg: Phase3Config) -> Path:
    max_bytes = int(float(cfg.boletas.max_imagen_mb) * 1024 * 1024)
    if not image_bytes:
        raise ValueError("La imagen de la boleta está vacía.")
    if len(image_bytes) > max_bytes:
        raise ValueError(
            f"La imagen de la boleta supera el límite de {cfg.boletas.max_imagen_mb:.1f} MB."
        )
    mime = detect_image_mime(image_bytes)
    ext = _MIME_TO_EXT[mime]
    dest_dir = Path(cfg.boletas.comprobantes_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    # Ruta estrictamente construida desde SHA-256 y extensión segura (nunca file_name externo).
    dest_path = dest_dir / f"{hash_imagen}{ext}"
    if not dest_path.is_file():
        dest_path.write_bytes(image_bytes)
    return dest_path


def _build_ocr_prompt(conn: sqlite3.Connection, caption: Optional[str]) -> str:
    productos = conn.execute(
        """
        SELECT id_producto, nombre_estandar, presentacion
        FROM productos
        WHERE estado = 'OFICIAL'
        ORDER BY id_producto ASC
        LIMIT 250;
        """
    ).fetchall()
    aliases = conn.execute(
        """
        SELECT ruc_proveedor, texto_boleta_key, id_producto, factor_conversion
        FROM alias_proveedor
        ORDER BY ruc_proveedor ASC, texto_boleta_key ASC
        LIMIT 250;
        """
    ).fetchall()

    prod_lines = [
        f"- {r['id_producto']}: {r['nombre_estandar']} ({r['presentacion'] or ''})"
        for r in productos
    ]
    alias_lines = [
        f"- RUC={r['ruc_proveedor'] or '*'} | '{r['texto_boleta_key']}' -> {r['id_producto']} x{r['factor_conversion']}"
        for r in aliases
    ]

    parts = [
        "Extrae los datos de esta boleta o factura peruana y responde EXCLUSIVAMENTE JSON válido.",
        "Campos de cabecera: ruc_proveedor, razon_social, serie_numero, fecha_emision (YYYY-MM-DD), "
        "moneda (PEN), subtotal, igv, monto_total, precios_incluyen_igv (booleano estricto true/false).",
        "Por cada línea en 'items': texto_crudo, id_producto_sugerido, cantidad_bulto, "
        "factor_conversion_sugerido, unidades_totales, precio_linea, precio_unitario_neto.",
        "NO inventes datos ilegibles: usa null cuando no sea legible.",
    ]
    if caption and caption.strip():
        parts.append(f"Nota del usuario: {caption.strip()}")
    if prod_lines:
        parts.append("Catálogo OFICIAL:\n" + "\n".join(prod_lines))
    if alias_lines:
        parts.append("Alias de proveedor aprobados:\n" + "\n".join(alias_lines))
    return "\n\n".join(parts)


def _normalize_ruc(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "").strip())


def _normalize_serie(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "").strip().upper())


def _lookup_approved_alias(
    conn: sqlite3.Connection,
    ruc_norm: str,
    texto_boleta_key: str,
) -> Optional[sqlite3.Row]:
    if ruc_norm:
        row = conn.execute(
            """
            SELECT a.id_producto, a.factor_conversion, p.estado
            FROM alias_proveedor a
            JOIN productos p ON p.id_producto = a.id_producto
            WHERE a.ruc_proveedor = ? AND a.texto_boleta_key = ?;
            """,
            (ruc_norm, texto_boleta_key),
        ).fetchone()
        if row is not None:
            return row
    return conn.execute(
        """
        SELECT a.id_producto, a.factor_conversion, p.estado
        FROM alias_proveedor a
        JOIN productos p ON p.id_producto = a.id_producto
        WHERE a.ruc_proveedor = '' AND a.texto_boleta_key = ?;
        """,
        (texto_boleta_key,),
    ).fetchone()


def _compute_unit_costs_with_igv(
    items: List[Dict[str, Any]],
    *,
    monto_total: Optional[float],
    precios_incluyen_igv: Any,
) -> None:
    """Calcula `unidades_totales` y `costo_unitario_desembolsado` (siempre con IGV incluido)."""
    suma_lineas = sum(max(0.0, float(item.get("precio_linea") or 0.0)) for item in items)
    includes_igv = precios_incluyen_igv is True
    n_items = len(items)

    for item in items:
        qty_bulto = float(item.get("cantidad_bulto") or 0.0)
        factor = float(item.get("factor_conversion") or 1.0)
        unidades = round(qty_bulto * factor, 6)
        item["unidades_totales"] = unidades

        precio_linea = max(0.0, float(item.get("precio_linea") or 0.0))
        if includes_igv or monto_total is None or monto_total <= 0.0:
            desembolso = precio_linea
        elif suma_lineas > 0.0:
            desembolso = float(monto_total) * (precio_linea / suma_lineas)
        else:
            desembolso = float(monto_total) / max(1, n_items)

        item["desembolso_linea"] = round(desembolso, 6)
        item["costo_unitario_ref"] = round(desembolso / unidades, 6) if unidades > 0.0 else None


def evaluate_three_locks(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    ocr_data: Dict[str, Any],
    *,
    hash_imagen: str,
    exclude_comprobante_id: Optional[int] = None,
) -> ThreeLocksResult:
    """Evalúa los 3 candados determinísticos de auto-confirmación en Python (sección 6.2)."""
    tolerancia = float(cfg.boletas.tolerancia_redondeo_soles)
    ruc_norm = _normalize_ruc(ocr_data.get("ruc_proveedor"))
    serie_norm = _normalize_serie(ocr_data.get("serie_numero"))
    monto_total = _strict_finite_float(ocr_data.get("monto_total"))
    subtotal = _strict_finite_float(ocr_data.get("subtotal"))
    igv = _strict_finite_float(ocr_data.get("igv"))
    raw_igv_flag = ocr_data.get("precios_incluyen_igv")
    raw_items = ocr_data.get("items")

    motivos: List[str] = []

    # Candado 1: Aritmético (estricto, rechaza bool/NaN/inf y exige bool en precios_incluyen_igv)
    lock1 = True
    if not isinstance(raw_igv_flag, bool):
        lock1 = False
        motivos.append("Candado 1: falta 'precios_incluyen_igv' o no es booleano estricto.")
    if monto_total is None or monto_total <= 0.0:
        lock1 = False
        motivos.append("Candado 1: 'monto_total' inválido o <= 0.")
    if not isinstance(raw_items, list) or len(raw_items) == 0:
        lock1 = False
        motivos.append("Candado 1: no se detectaron líneas de productos.")

    items_resueltos: List[Dict[str, Any]] = []
    suma_lineas = 0.0
    if isinstance(raw_items, list):
        for idx, raw_item in enumerate(raw_items, start=1):
            if not isinstance(raw_item, dict):
                lock1 = False
                motivos.append(f"Candado 1: ítem #{idx} inválido.")
                continue
            texto_crudo = str(raw_item.get("texto_crudo") or "").strip()
            texto_key = normalize_product_key(texto_crudo)
            qty_bulto = _strict_finite_float(raw_item.get("cantidad_bulto"))
            precio_linea = _strict_finite_float(raw_item.get("precio_linea"))
            factor_sug = _strict_finite_float(raw_item.get("factor_conversion_sugerido"))

            if qty_bulto is None or qty_bulto <= 0.0:
                lock1 = False
                motivos.append(f"Candado 1: cantidad_bulto inválida en ítem #{idx}.")
            if precio_linea is None or precio_linea < 0.0:
                lock1 = False
                motivos.append(f"Candado 1: precio_linea inválido en ítem #{idx}.")
            else:
                suma_lineas += precio_linea

            # Resolver sugerencia para confirmación manual si no hay alias aprobado
            sug_id_raw = str(raw_item.get("id_producto_sugerido") or "").strip() or None
            resolved_sug = resolve_product(conn, id_producto=sug_id_raw, producto_raw=texto_crudo)
            fallback_id = (
                resolved_sug.id_producto
                if (resolved_sug is not None and resolved_sug.estado != "INACTIVO")
                else None
            )

            items_resueltos.append(
                {
                    "texto_crudo": texto_crudo,
                    "texto_boleta_key": texto_key,
                    "cantidad_bulto": qty_bulto,
                    "precio_linea": precio_linea,
                    "id_producto": fallback_id,
                    "factor_conversion": factor_sug if (factor_sug is not None and factor_sug > 0.0) else 1.0,
                    "alias_aprobado": False,
                }
            )

    if lock1 and monto_total is not None and isinstance(raw_igv_flag, bool):
        if raw_igv_flag is True:
            if abs(suma_lineas - monto_total) > tolerancia + 1e-9:
                lock1 = False
                motivos.append(
                    f"Candado 1: suma de líneas ({suma_lineas:.2f}) != monto_total ({monto_total:.2f})."
                )
        else:
            if subtotal is None or subtotal < 0.0 or igv is None or igv < 0.0:
                lock1 = False
                motivos.append("Candado 1: falta subtotal o igv válidos para factura sin IGV incluido.")
            else:
                if abs(suma_lineas - subtotal) > tolerancia + 1e-9:
                    lock1 = False
                    motivos.append(
                        f"Candado 1: suma de líneas ({suma_lineas:.2f}) != subtotal ({subtotal:.2f})."
                    )
                if abs((subtotal + igv) - monto_total) > tolerancia + 1e-9:
                    lock1 = False
                    motivos.append(
                        f"Candado 1: subtotal+igv ({subtotal + igv:.2f}) != monto_total ({monto_total:.2f})."
                    )

    # Candado 2: 100 % de las líneas deben coincidir con un alias_proveedor aprobado manualmente.
    lock2 = len(items_resueltos) > 0
    for idx, item in enumerate(items_resueltos, start=1):
        key = str(item.get("texto_boleta_key") or "")
        if not key:
            lock2 = False
            motivos.append(f"Candado 2: ítem #{idx} sin descripción normalizable.")
            continue
        alias_row = _lookup_approved_alias(conn, ruc_norm, key)
        if alias_row is None or str(alias_row["estado"]) == "INACTIVO":
            lock2 = False
            motivos.append(f"Candado 2: ítem '{item['texto_crudo']}' sin alias aprobado.")
            continue
        factor = _strict_finite_float(alias_row["factor_conversion"])
        if factor is None or factor <= 0.0:
            lock2 = False
            motivos.append(f"Candado 2: factor inválido en alias '{item['texto_crudo']}'.")
            continue
        item["id_producto"] = str(alias_row["id_producto"])
        item["factor_conversion"] = factor
        item["alias_aprobado"] = True

    if not items_resueltos:
        motivos.append("Candado 2: no hay líneas para validar contra alias_proveedor.")

    # Candado 3: Anti-duplicado (hash_imagen y (ruc_proveedor, serie_numero)), ignorando RECHAZADO/REVERTIDO.
    lock3 = True
    if not ruc_norm or not serie_norm:
        lock3 = False
        motivos.append("Candado 3: falta ruc_proveedor o serie_numero para validar duplicados.")
    else:
        params: List[Any] = [ruc_norm, serie_norm]
        exclude_sql = ""
        if exclude_comprobante_id is not None:
            exclude_sql = " AND id <> ?"
            params.append(int(exclude_comprobante_id))
        dup_rs = conn.execute(
            f"""
            SELECT id, estado_stock
            FROM comprobantes_compra
            WHERE ruc_proveedor = ?
              AND serie_numero = ?
              AND estado_stock NOT IN ('RECHAZADO', 'REVERTIDO')
              {exclude_sql}
            LIMIT 1;
            """,
            tuple(params),
        ).fetchone()
        if dup_rs is not None:
            lock3 = False
            motivos.append(
                f"Candado 3: comprobante duplicado ({ruc_norm} / {serie_norm}) ya registrado (#{dup_rs['id']})."
            )

    params_h: List[Any] = [hash_imagen]
    exclude_sql_h = ""
    if exclude_comprobante_id is not None:
        exclude_sql_h = " AND id <> ?"
        params_h.append(int(exclude_comprobante_id))
    dup_hash = conn.execute(
        f"""
        SELECT id, estado_stock
        FROM comprobantes_compra
        WHERE hash_imagen = ?
          AND estado_stock NOT IN ('RECHAZADO', 'REVERTIDO')
          {exclude_sql_h}
        LIMIT 1;
        """,
        tuple(params_h),
    ).fetchone()
    if dup_hash is not None:
        lock3 = False
        motivos.append(f"Candado 3: imagen duplicada ya registrada en comprobante #{dup_hash['id']}.")

    if items_resueltos and all(
        item.get("cantidad_bulto") is not None and item.get("precio_linea") is not None
        for item in items_resueltos
    ):
        _compute_unit_costs_with_igv(
            items_resueltos,
            monto_total=monto_total,
            precios_incluyen_igv=raw_igv_flag,
        )

    return ThreeLocksResult(
        passed=(lock1 and lock2 and lock3),
        lock1_aritmetico=lock1,
        lock2_alias=lock2,
        lock3_no_duplicado=lock3,
        motivos_fallo=motivos,
        items_resueltos=items_resueltos,
    )


def _apply_receipt_stock_in_tx(
    conn: sqlite3.Connection,
    *,
    comprobante_id: int,
    items: Sequence[Dict[str, Any]],
    usuario_id: Optional[str],
    now_iso: str,
) -> List[str]:
    affected_products: List[str] = []
    for item in items:
        pid = str(item.get("id_producto") or "").strip()
        qty_bulto = float(item.get("cantidad_bulto") or 0.0)
        factor = float(item.get("factor_conversion") or 1.0)
        unidades = round(qty_bulto * factor, 6)
        if not pid or unidades <= 0.0:
            raise ValueError("Ítem de boleta inválido al aplicar stock.")
        costo_unit = _strict_finite_float(item.get("costo_unitario_ref"))
        append_stock_movement(
            conn,
            id_producto=pid,
            tipo="INGRESO_COMPRA",
            delta_unidades=unidades,
            costo_unitario=costo_unit,
            referencia_tipo="comprobante",
            referencia_id=str(comprobante_id),
            usuario_id=usuario_id,
            nota=f"Boleta #{comprobante_id}: {item.get('texto_crudo') or ''}".strip(),
            creado_en=now_iso,
        )
        if costo_unit is not None and costo_unit > 0.0:
            conn.execute(
                "UPDATE productos SET costo_unitario_ref = ? WHERE id_producto = ?;",
                (costo_unit, pid),
            )
        if pid not in affected_products:
            affected_products.append(pid)
    return affected_products


def _invalidate_sibling_receipt_tokens(
    conn: sqlite3.Connection,
    comprobante_id: int,
    exclude_token: str,
) -> None:
    rows = conn.execute(
        """
        SELECT token, payload_json
        FROM interacciones_pendientes
        WHERE tipo = 'CONFIRMAR_BOLETA' AND resuelto = 0 AND token <> ?;
        """,
        (exclude_token,),
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(str(row["payload_json"] or "{}"))
        except Exception:
            continue
        if int(payload.get("comprobante_id") or -1) == int(comprobante_id):
            conn.execute(
                "UPDATE interacciones_pendientes SET resuelto = 1 WHERE token = ? AND resuelto = 0;",
                (str(row["token"]),),
            )


def _format_pending_confirmation_message(
    comprobante_id: int,
    ocr_data: Dict[str, Any],
    lock_res: ThreeLocksResult,
) -> str:
    serie = str(ocr_data.get("serie_numero") or "S/N")
    ruc = str(ocr_data.get("ruc_proveedor") or "S/R")
    monto = ocr_data.get("monto_total")
    monto_txt = f"S/ {float(monto):.2f}" if isinstance(monto, (int, float)) and not isinstance(monto, bool) else "N/D"
    lines = [
        f"Boleta #{comprobante_id} pendiente de confirmación (no se movió stock).",
        f"RUC: {ruc} | Serie: {serie} | Total: {monto_txt}",
        "Motivos:",
    ]
    for reason in lock_res.motivos_fallo[:5]:
        lines.append(f"- {reason}")
    return "\n".join(lines)


def _store_and_finalize_ocr(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    *,
    ocr_data: Dict[str, Any],
    hash_imagen: str,
    image_path: Path,
    caption: Optional[str],
    initial_conc_state: str,
    canal_origen: str,
    usuario_id: Optional[str],
    now_local: datetime,
    existing_comprobante_id: Optional[int],
    adapter: Optional[MessagingAdapter],
    chat_id: Optional[str],
) -> ReceiptProcessResult:
    tz = resolve_timezone(cfg.timezone)
    now_iso = format_aware_iso(now_local)
    ruc_norm = _normalize_ruc(ocr_data.get("ruc_proveedor")) or None
    serie_norm = _normalize_serie(ocr_data.get("serie_numero")) or None
    razon_social = str(ocr_data.get("razon_social") or "").strip() or None
    fecha_emision = str(ocr_data.get("fecha_emision") or "").strip() or None
    moneda = str(ocr_data.get("moneda") or cfg.currency or "PEN").strip().upper()
    monto_total = _strict_finite_float(ocr_data.get("monto_total"))

    lock_res = evaluate_three_locks(
        conn,
        cfg,
        ocr_data,
        hash_imagen=hash_imagen,
        exclude_comprobante_id=existing_comprobante_id,
    )
    items_payload = json.dumps(lock_res.items_resueltos, ensure_ascii=False)
    expira_en = format_aware_iso(now_local + timedelta(hours=cfg.stock.token_ttl_horas))

    if lock_res.passed:
        affected_products: List[str] = []
        with conn:
            if existing_comprobante_id is not None:
                comp_id = int(existing_comprobante_id)
                conn.execute(
                    """
                    UPDATE comprobantes_compra
                    SET ruc_proveedor = ?, razon_social = ?, serie_numero = ?,
                        fecha_emision = ?, moneda = ?, monto_total = ?,
                        items_json = ?, estado_stock = 'AUTO_CONFIRMADO',
                        estado_conciliacion = ?, ruta_imagen_local = ?,
                        caption_texto = ?, motivo_pendiente = NULL
                    WHERE id = ?;
                    """,
                    (
                        ruc_norm,
                        razon_social,
                        serie_norm,
                        fecha_emision,
                        moneda,
                        monto_total,
                        items_payload,
                        initial_conc_state,
                        str(image_path),
                        caption,
                        comp_id,
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    INSERT INTO comprobantes_compra (
                        ruc_proveedor, razon_social, serie_numero, fecha_emision,
                        moneda, monto_total, items_json, estado_stock,
                        estado_conciliacion, egreso_evento_id, hash_imagen,
                        ruta_imagen_local, caption_texto, cargado_en, motivo_pendiente,
                        canal_origen, usuario_id, creado_en
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'AUTO_CONFIRMADO', ?, NULL, ?, ?, ?, ?, NULL, ?, ?, ?);
                    """,
                    (
                        ruc_norm,
                        razon_social,
                        serie_norm,
                        fecha_emision,
                        moneda,
                        monto_total,
                        items_payload,
                        initial_conc_state,
                        hash_imagen,
                        str(image_path),
                        caption,
                        now_iso,
                        canal_origen,
                        usuario_id,
                        now_iso,
                    ),
                )
                comp_id = int(cur.lastrowid)

            affected_products = _apply_receipt_stock_in_tx(
                conn,
                comprobante_id=comp_id,
                items=lock_res.items_resueltos,
                usuario_id=usuario_id,
                now_iso=now_iso,
            )
            undo_token = _insert_token(
                conn,
                tipo="DESHACER_BOLETA",
                payload={"comprobante_id": comp_id},
                expira_en=expira_en,
            )

        # Fuera de transacción SQLite: recálculo Eisenhower y conciliación móvil.
        for pid in affected_products:
            evaluate_inventory(
                conn,
                cfg,
                adapter=adapter,
                chat_id=chat_id,
                now=now_local,
                only_product_id=pid,
                send_q3_digest=False,
            )

        final_conc = initial_conc_state
        if initial_conc_state == "PENDIENTE_CONCILIAR_CAJA":
            rec = reconcile_receipt(
                conn,
                cfg,
                comp_id,
                adapter=adapter,
                chat_id=chat_id,
                now=now_local,
            )
            final_conc = rec.estado_conciliacion

        actions = [ActionButton(id_token=undo_token, label="Deshacer")]
        msg = (
            f"Boleta #{comp_id} auto-confirmada ({serie_norm or 'S/N'}, "
            f"S/ {monto_total:.2f}, {len(lock_res.items_resueltos)} ítem(s)). "
            f"Conciliación: {final_conc}."
        )
        return ReceiptProcessResult(
            status="AUTO_CONFIRMADO",
            comprobante_id=comp_id,
            estado_stock="AUTO_CONFIRMADO",
            estado_conciliacion=final_conc,
            hash_imagen=hash_imagen,
            lock_result=lock_res,
            undo_token=undo_token,
            actions=actions,
            mensaje=msg,
        )

    # Algún candado falló -> PENDIENTE_CONFIRMAR sin modificar Kardex.
    motivo = " | ".join(lock_res.motivos_fallo)
    with conn:
        if existing_comprobante_id is not None:
            comp_id = int(existing_comprobante_id)
            conn.execute(
                """
                UPDATE comprobantes_compra
                SET ruc_proveedor = ?, razon_social = ?, serie_numero = ?,
                    fecha_emision = ?, moneda = ?, monto_total = ?,
                    items_json = ?, estado_stock = 'PENDIENTE_CONFIRMAR',
                    estado_conciliacion = ?, ruta_imagen_local = ?,
                    caption_texto = ?, motivo_pendiente = ?
                WHERE id = ?;
                """,
                (
                    ruc_norm,
                    razon_social,
                    serie_norm,
                    fecha_emision,
                    moneda,
                    monto_total,
                    items_payload,
                    initial_conc_state,
                    str(image_path),
                    caption,
                    motivo,
                    comp_id,
                ),
            )
        else:
            cur = conn.execute(
                """
                INSERT INTO comprobantes_compra (
                    ruc_proveedor, razon_social, serie_numero, fecha_emision,
                    moneda, monto_total, items_json, estado_stock,
                    estado_conciliacion, egreso_evento_id, hash_imagen,
                    ruta_imagen_local, caption_texto, cargado_en, motivo_pendiente,
                    canal_origen, usuario_id, creado_en
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDIENTE_CONFIRMAR', ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    ruc_norm,
                    razon_social,
                    serie_norm,
                    fecha_emision,
                    moneda,
                    monto_total,
                    items_payload,
                    initial_conc_state,
                    hash_imagen,
                    str(image_path),
                    caption,
                    now_iso,
                    motivo,
                    canal_origen,
                    usuario_id,
                    now_iso,
                ),
            )
            comp_id = int(cur.lastrowid)

        tok_conf = _insert_token(
            conn,
            tipo="CONFIRMAR_BOLETA",
            payload={"comprobante_id": comp_id, "accion": "confirmar"},
            expira_en=expira_en,
        )
        tok_desc = _insert_token(
            conn,
            tipo="CONFIRMAR_BOLETA",
            payload={"comprobante_id": comp_id, "accion": "descartar"},
            expira_en=expira_en,
        )

    actions = [
        ActionButton(id_token=tok_conf, label="Confirmar"),
        ActionButton(id_token=tok_desc, label="Descartar"),
    ]
    msg = _format_pending_confirmation_message(comp_id, ocr_data, lock_res)
    _ = tz
    return ReceiptProcessResult(
        status="PENDIENTE_CONFIRMAR",
        comprobante_id=comp_id,
        estado_stock="PENDIENTE_CONFIRMAR",
        estado_conciliacion=initial_conc_state,
        hash_imagen=hash_imagen,
        motivo=motivo,
        lock_result=lock_res,
        actions=actions,
        mensaje=msg,
    )


def process_incoming_receipt(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    *,
    image_bytes: bytes,
    caption: Optional[str] = None,
    canal_origen: str = "telegram",
    usuario_id: Optional[str] = None,
    adapter: Optional[MessagingAdapter] = None,
    chat_id: Optional[str] = None,
    ocr_fn: Optional[OcrCallable] = None,
    now: Optional[datetime] = None,
) -> ReceiptProcessResult:
    """Procesa una foto de boleta entrante (dedup SHA-256, palabra clave, OCR Free y 3 candados)."""
    tz = resolve_timezone(cfg.timezone)
    now_local = normalize_now(now, tz)
    now_iso = format_aware_iso(now_local)

    hash_imagen = hashlib.sha256(image_bytes).hexdigest()
    image_path = _save_receipt_image(image_bytes, hash_imagen, cfg)

    # Deduplicación previa ignorando RECHAZADO y REVERTIDO (permite reenvío tras anulación).
    dup_row = conn.execute(
        """
        SELECT id, estado_stock, estado_conciliacion, serie_numero
        FROM comprobantes_compra
        WHERE hash_imagen = ?
          AND estado_stock NOT IN ('RECHAZADO', 'REVERTIDO')
        ORDER BY id DESC
        LIMIT 1;
        """,
        (hash_imagen,),
    ).fetchone()
    if dup_row is not None:
        return ReceiptProcessResult(
            status="DUPLICADO",
            comprobante_id=int(dup_row["id"]),
            estado_stock=str(dup_row["estado_stock"]),
            estado_conciliacion=str(dup_row["estado_conciliacion"]),
            hash_imagen=hash_imagen,
            motivo="hash_imagen ya registrado.",
            mensaje=(
                f"Esta foto ya fue registrada anteriormente "
                f"(comprobante #{dup_row['id']}, estado: {dup_row['estado_stock']})."
            ),
        )

    is_external = has_external_payment_keyword(caption, cfg.boletas.palabras_pago_externo)
    initial_conc = "PAGO_EXTERNO_O_CREDITO" if is_external else "PENDIENTE_CONCILIAR_CAJA"
    prompt = _build_ocr_prompt(conn, caption)

    if conn.in_transaction:
        conn.commit()

    run_ocr = ocr_fn or extract_receipt_ocr_free
    try:
        ocr_result = run_ocr(
            image_bytes=image_bytes,
            prompt=prompt,
            settings=cfg.boletas,
            response_schema=_RECEIPT_JSON_SCHEMA,
            now_dt=now_local,
        )
    except FreeOcrUnavailableError as exc:
        motivo = f"Cola OCR Free: {str(exc)[:240]}"
        with conn:
            cur = conn.execute(
                """
                INSERT INTO comprobantes_compra (
                    ruc_proveedor, razon_social, serie_numero, fecha_emision,
                    moneda, monto_total, items_json, estado_stock,
                    estado_conciliacion, egreso_evento_id, hash_imagen,
                    ruta_imagen_local, caption_texto, cargado_en, motivo_pendiente,
                    canal_origen, usuario_id, creado_en
                ) VALUES (NULL, NULL, NULL, NULL, ?, NULL, '[]', 'PENDIENTE_OCR', ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    cfg.currency,
                    initial_conc,
                    hash_imagen,
                    str(image_path),
                    caption,
                    now_iso,
                    motivo,
                    canal_origen,
                    usuario_id,
                    now_iso,
                ),
            )
            comp_id = int(cur.lastrowid)
        return ReceiptProcessResult(
            status="PENDIENTE_OCR",
            comprobante_id=comp_id,
            estado_stock="PENDIENTE_OCR",
            estado_conciliacion=initial_conc,
            hash_imagen=hash_imagen,
            motivo=motivo,
            mensaje=(
                f"Boleta #{comp_id} guardada en cola PENDIENTE_OCR porque la cuota Free "
                "está agotada o temporalmente no disponible. Puedes usar /ingreso o /reprocesar más tarde."
            ),
        )

    return _store_and_finalize_ocr(
        conn,
        cfg,
        ocr_data=ocr_result.data,
        hash_imagen=hash_imagen,
        image_path=image_path,
        caption=caption,
        initial_conc_state=initial_conc,
        canal_origen=canal_origen,
        usuario_id=usuario_id,
        now_local=now_local,
        existing_comprobante_id=None,
        adapter=adapter,
        chat_id=chat_id,
    )


def reprocess_pending_ocr_receipts(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    *,
    comprobante_id: Optional[int] = None,
    adapter: Optional[MessagingAdapter] = None,
    chat_id: Optional[str] = None,
    ocr_fn: Optional[OcrCallable] = None,
    now: Optional[datetime] = None,
) -> List[ReceiptProcessResult]:
    """Reprocesa comprobantes guardados en `PENDIENTE_OCR` desde `ruta_imagen_local`."""
    tz = resolve_timezone(cfg.timezone)
    now_local = normalize_now(now, tz)

    if comprobante_id is not None:
        rows = conn.execute(
            """
            SELECT *
            FROM comprobantes_compra
            WHERE id = ? AND estado_stock = 'PENDIENTE_OCR'
            ORDER BY id ASC;
            """,
            (int(comprobante_id),),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT *
            FROM comprobantes_compra
            WHERE estado_stock = 'PENDIENTE_OCR'
            ORDER BY id ASC;
            """
        ).fetchall()

    results: List[ReceiptProcessResult] = []
    run_ocr = ocr_fn or extract_receipt_ocr_free
    for row in rows:
        cid = int(row["id"])
        raw_path = str(row["ruta_imagen_local"] or "").strip()
        if not raw_path or not Path(raw_path).is_file():
            results.append(
                ReceiptProcessResult(
                    status="PENDIENTE_OCR",
                    comprobante_id=cid,
                    estado_stock="PENDIENTE_OCR",
                    estado_conciliacion=str(row["estado_conciliacion"]),
                    hash_imagen=str(row["hash_imagen"]),
                    motivo="No se encontró la imagen local.",
                    mensaje=f"Boleta #{cid}: no se encontró la imagen local para reprocesar.",
                )
            )
            continue

        image_bytes = Path(raw_path).read_bytes()
        caption = row["caption_texto"]
        is_external = has_external_payment_keyword(caption, cfg.boletas.palabras_pago_externo)
        conc_state = "PAGO_EXTERNO_O_CREDITO" if is_external else str(row["estado_conciliacion"] or "PENDIENTE_CONCILIAR_CAJA")
        prompt = _build_ocr_prompt(conn, caption)
        if conn.in_transaction:
            conn.commit()
        try:
            ocr_result = run_ocr(
                image_bytes=image_bytes,
                prompt=prompt,
                settings=cfg.boletas,
                response_schema=_RECEIPT_JSON_SCHEMA,
                now_dt=now_local,
            )
        except FreeOcrUnavailableError as exc:
            results.append(
                ReceiptProcessResult(
                    status="PENDIENTE_OCR",
                    comprobante_id=cid,
                    estado_stock="PENDIENTE_OCR",
                    estado_conciliacion=conc_state,
                    hash_imagen=str(row["hash_imagen"]),
                    motivo=str(exc)[:240],
                    mensaje=f"Boleta #{cid} sigue en PENDIENTE_OCR (cuota Free no disponible).",
                )
            )
            break

        results.append(
            _store_and_finalize_ocr(
                conn,
                cfg,
                ocr_data=ocr_result.data,
                hash_imagen=str(row["hash_imagen"]),
                image_path=Path(raw_path),
                caption=caption,
                initial_conc_state=conc_state,
                canal_origen=str(row["canal_origen"] or "telegram"),
                usuario_id=row["usuario_id"],
                now_local=now_local,
                existing_comprobante_id=cid,
                adapter=adapter,
                chat_id=chat_id,
            )
        )
    return results


def resolve_receipt_action_token(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    token: str,
    *,
    usuario_id: Optional[str] = None,
    adapter: Optional[MessagingAdapter] = None,
    chat_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> ReceiptActionResult:
    """Resuelve atómicamente botones `CONFIRMAR_BOLETA` (confirmar/descartar) y `DESHACER_BOLETA`."""
    tz = resolve_timezone(cfg.timezone)
    now_local = normalize_now(now, tz)
    now_iso = format_aware_iso(now_local)
    token_clean = str(token or "").strip()

    row = conn.execute(
        """
        SELECT token, tipo, payload_json, expira_en, resuelto
        FROM interacciones_pendientes
        WHERE token = ?;
        """,
        (token_clean,),
    ).fetchone()
    if row is None:
        return ReceiptActionResult(
            token=token_clean,
            status="NOT_FOUND",
            applied=False,
            mensaje="Acción de boleta no encontrada.",
        )

    tipo = str(row["tipo"])
    payload = json.loads(str(row["payload_json"] or "{}"))
    comp_id = int(payload.get("comprobante_id") or 0)
    accion = str(payload.get("accion") or "confirmar").strip().lower()

    if int(row["resuelto"] or 0) == 1:
        return ReceiptActionResult(
            token=token_clean,
            status="ALREADY_RESOLVED",
            applied=False,
            comprobante_id=comp_id or None,
            mensaje="Esta acción ya fue procesada.",
        )

    if now_local > parse_aware_datetime(str(row["expira_en"]), tz):
        return ReceiptActionResult(
            token=token_clean,
            status="EXPIRED",
            applied=False,
            comprobante_id=comp_id or None,
            mensaje="Esta acción expiró.",
        )

    if tipo == "DESHACER_BOLETA":
        affected_products: List[str] = []
        with conn:
            cur_tok = conn.execute(
                "UPDATE interacciones_pendientes SET resuelto = 1 WHERE token = ? AND resuelto = 0;",
                (token_clean,),
            )
            if cur_tok.rowcount != 1:
                return ReceiptActionResult(
                    token=token_clean,
                    status="ALREADY_RESOLVED",
                    applied=False,
                    comprobante_id=comp_id or None,
                    mensaje="Esta acción ya fue procesada.",
                )

            comp = conn.execute(
                """
                SELECT estado_stock, egreso_evento_id
                FROM comprobantes_compra
                WHERE id = ?;
                """,
                (comp_id,),
            ).fetchone()
            if comp is None or str(comp["estado_stock"]) not in ("AUTO_CONFIRMADO", "CONFIRMADO_MANUAL"):
                return ReceiptActionResult(
                    token=token_clean,
                    status="CONFLICT",
                    applied=False,
                    comprobante_id=comp_id or None,
                    mensaje="La boleta ya no puede revertirse.",
                )

            movs = conn.execute(
                """
                SELECT id_producto, delta_unidades, costo_unitario
                FROM movimientos_stock
                WHERE referencia_tipo = 'comprobante'
                  AND referencia_id = ?
                  AND tipo = 'INGRESO_COMPRA'
                ORDER BY id ASC;
                """,
                (str(comp_id),),
            ).fetchall()
            for mov in movs:
                pid = str(mov["id_producto"])
                rev_delta = -float(mov["delta_unidades"])
                append_stock_movement(
                    conn,
                    id_producto=pid,
                    tipo="REVERSION",
                    delta_unidades=rev_delta,
                    costo_unitario=_strict_finite_float(mov["costo_unitario"]),
                    referencia_tipo="reversion",
                    referencia_id=str(comp_id),
                    usuario_id=usuario_id,
                    nota=f"Reversión de boleta #{comp_id}",
                    creado_en=now_iso,
                )
                if pid not in affected_products:
                    affected_products.append(pid)

            egreso_id = comp["egreso_evento_id"]
            if egreso_id is not None:
                conn.execute(
                    """
                    UPDATE eventos_caja
                    SET estado_conciliacion = 'PENDIENTE'
                    WHERE id = ? AND tipo_movimiento = 'EGRESO_CAJA';
                    """,
                    (int(egreso_id),),
                )

            conn.execute(
                """
                UPDATE comprobantes_compra
                SET estado_stock = 'REVERTIDO',
                    estado_conciliacion = 'NO_APLICA',
                    egreso_evento_id = NULL
                WHERE id = ?;
                """,
                (comp_id,),
            )

        for pid in affected_products:
            evaluate_inventory(
                conn,
                cfg,
                adapter=adapter,
                chat_id=chat_id,
                now=now_local,
                only_product_id=pid,
                send_q3_digest=False,
            )

        return ReceiptActionResult(
            token=token_clean,
            status="OK",
            applied=True,
            comprobante_id=comp_id,
            estado_stock="REVERTIDO",
            estado_conciliacion="NO_APLICA",
            mensaje=f"Boleta #{comp_id} revertida con filas REVERSION en Kardex.",
        )

    if tipo != "CONFIRMAR_BOLETA":
        raise ValueError(f"Tipo de token no manejado por receipts: {tipo!r}")

    if accion == "descartar":
        with conn:
            cur_tok = conn.execute(
                "UPDATE interacciones_pendientes SET resuelto = 1 WHERE token = ? AND resuelto = 0;",
                (token_clean,),
            )
            if cur_tok.rowcount != 1:
                return ReceiptActionResult(
                    token=token_clean,
                    status="ALREADY_RESOLVED",
                    applied=False,
                    comprobante_id=comp_id or None,
                    mensaje="Esta acción ya fue procesada.",
                )
            conn.execute(
                """
                UPDATE comprobantes_compra
                SET estado_stock = 'RECHAZADO',
                    estado_conciliacion = 'NO_APLICA',
                    egreso_evento_id = NULL
                WHERE id = ? AND estado_stock = 'PENDIENTE_CONFIRMAR';
                """,
                (comp_id,),
            )
            _invalidate_sibling_receipt_tokens(conn, comp_id, token_clean)

        return ReceiptActionResult(
            token=token_clean,
            status="OK",
            applied=True,
            comprobante_id=comp_id,
            estado_stock="RECHAZADO",
            estado_conciliacion="NO_APLICA",
            mensaje=f"Boleta #{comp_id} descartada sin mover stock.",
        )

    # accion == "confirmar"
    comp = conn.execute(
        """
        SELECT ruc_proveedor, serie_numero, monto_total, items_json,
               estado_stock, estado_conciliacion
        FROM comprobantes_compra
        WHERE id = ?;
        """,
        (comp_id,),
    ).fetchone()
    if comp is None or str(comp["estado_stock"]) != "PENDIENTE_CONFIRMAR":
        return ReceiptActionResult(
            token=token_clean,
            status="CONFLICT",
            applied=False,
            comprobante_id=comp_id or None,
            mensaje="La boleta ya no está en PENDIENTE_CONFIRMAR.",
        )

    ruc_norm = _normalize_ruc(comp["ruc_proveedor"])
    serie_norm = _normalize_serie(comp["serie_numero"])
    if ruc_norm and serie_norm:
        dup_rs = conn.execute(
            """
            SELECT id
            FROM comprobantes_compra
            WHERE ruc_proveedor = ?
              AND serie_numero = ?
              AND estado_stock IN ('AUTO_CONFIRMADO', 'CONFIRMADO_MANUAL')
              AND id <> ?
            LIMIT 1;
            """,
            (ruc_norm, serie_norm, comp_id),
        ).fetchone()
        if dup_rs is not None:
            return ReceiptActionResult(
                token=token_clean,
                status="CONFLICT",
                applied=False,
                comprobante_id=comp_id,
                mensaje=(
                    f"Ya existe la boleta confirmada #{dup_rs['id']} con "
                    f"({ruc_norm} / {serie_norm}). Descarta este duplicado."
                ),
            )

    items = json.loads(str(comp["items_json"] or "[]"))
    if not isinstance(items, list) or not items:
        return ReceiptActionResult(
            token=token_clean,
            status="INVALID",
            applied=False,
            comprobante_id=comp_id,
            mensaje="La boleta no tiene ítems válidos para confirmar.",
        )

    for idx, item in enumerate(items, start=1):
        pid = str(item.get("id_producto") or "").strip()
        qty = _strict_finite_float(item.get("cantidad_bulto"))
        factor = _strict_finite_float(item.get("factor_conversion"))
        if not pid or qty is None or qty <= 0.0 or factor is None or factor <= 0.0:
            return ReceiptActionResult(
                token=token_clean,
                status="INVALID",
                applied=False,
                comprobante_id=comp_id,
                mensaje=f"El ítem #{idx} no tiene producto/cantidad/factor válido.",
            )
        prod_row = conn.execute(
            "SELECT estado FROM productos WHERE id_producto = ?;",
            (pid,),
        ).fetchone()
        if prod_row is None or str(prod_row["estado"]) == "INACTIVO":
            return ReceiptActionResult(
                token=token_clean,
                status="INVALID",
                applied=False,
                comprobante_id=comp_id,
                mensaje=f"El producto '{pid}' del ítem #{idx} no existe o está inactivo.",
            )

    expira_en = format_aware_iso(now_local + timedelta(hours=cfg.stock.token_ttl_horas))
    affected_products = []
    with conn:
        cur_tok = conn.execute(
            "UPDATE interacciones_pendientes SET resuelto = 1 WHERE token = ? AND resuelto = 0;",
            (token_clean,),
        )
        if cur_tok.rowcount != 1:
            return ReceiptActionResult(
                token=token_clean,
                status="ALREADY_RESOLVED",
                applied=False,
                comprobante_id=comp_id,
                mensaje="Esta acción ya fue procesada.",
            )
        _invalidate_sibling_receipt_tokens(conn, comp_id, token_clean)

        conn.execute(
            """
            UPDATE comprobantes_compra
            SET estado_stock = 'CONFIRMADO_MANUAL',
                motivo_pendiente = NULL
            WHERE id = ? AND estado_stock = 'PENDIENTE_CONFIRMAR';
            """,
            (comp_id,),
        )

        affected_products = _apply_receipt_stock_in_tx(
            conn,
            comprobante_id=comp_id,
            items=items,
            usuario_id=usuario_id,
            now_iso=now_iso,
        )

        # Aprender alias_proveedor en confirmación manual para futuras auto-confirmaciones.
        for item in items:
            key = str(item.get("texto_boleta_key") or normalize_product_key(str(item.get("texto_crudo") or "")))
            if not key:
                continue
            conn.execute(
                """
                INSERT INTO alias_proveedor (
                    ruc_proveedor, texto_boleta_key, id_producto,
                    factor_conversion, aprobado_por, aprobado_en
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (ruc_proveedor, texto_boleta_key) DO UPDATE SET
                    id_producto = excluded.id_producto,
                    factor_conversion = excluded.factor_conversion,
                    aprobado_por = excluded.aprobado_por,
                    aprobado_en = excluded.aprobado_en;
                """,
                (
                    ruc_norm,
                    key,
                    str(item["id_producto"]),
                    float(item["factor_conversion"]),
                    usuario_id,
                    now_iso,
                ),
            )

        undo_token = _insert_token(
            conn,
            tipo="DESHACER_BOLETA",
            payload={"comprobante_id": comp_id},
            expira_en=expira_en,
        )

    for pid in affected_products:
        evaluate_inventory(
            conn,
            cfg,
            adapter=adapter,
            chat_id=chat_id,
            now=now_local,
            only_product_id=pid,
            send_q3_digest=False,
        )

    final_conc = str(comp["estado_conciliacion"] or "PENDIENTE_CONCILIAR_CAJA")
    if final_conc == "PENDIENTE_CONCILIAR_CAJA":
        rec = reconcile_receipt(
            conn,
            cfg,
            comp_id,
            adapter=adapter,
            chat_id=chat_id,
            now=now_local,
        )
        final_conc = rec.estado_conciliacion

    return ReceiptActionResult(
        token=token_clean,
        status="OK",
        applied=True,
        comprobante_id=comp_id,
        estado_stock="CONFIRMADO_MANUAL",
        estado_conciliacion=final_conc,
        undo_token=undo_token,
        mensaje=f"Boleta #{comp_id} confirmada manualmente y alias aprendidos. Conciliación: {final_conc}.",
    )
