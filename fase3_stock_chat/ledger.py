"""Operaciones determinísticas del Kardex append-only e ingestión idempotente."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import math
import re
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Tuple
import unicodedata


VALID_EVENT_TYPES = frozenset({"VENTA", "INGRESO_MERCADERIA", "EGRESO_CAJA", "REVISAR"})
VALID_PAYMENT_METHODS = frozenset({"EFECTIVO", "DIGITAL", "NO_VISIBLE"})
VALID_CONFIDENCES = frozenset({"ALTA", "MEDIA", "BAJA"})
VALID_RECONCILIATION_STATES = frozenset({"NO_APLICA", "PENDIENTE", "CONCILIADO", "AMBIGUO"})
VALID_STOCK_MOVEMENT_TYPES = frozenset(
    {"INVENTARIO_INICIAL", "VENTA_IA", "INGRESO_COMPRA", "AJUSTE_CONTEO", "MERMA", "REVERSION"}
)
VALID_REFERENCE_TYPES = frozenset(
    {"evento_caja", "comprobante", "chat_cmd", "micro_verif", "reversion"}
)


@dataclass(frozen=True)
class ResolvedProduct:
    """Producto resuelto desde el catálogo maestro o su tabla de alias."""

    id_producto: str
    nombre_estandar: str
    estado: str
    controla_stock: bool
    matched_via: str


@dataclass(frozen=True)
class EventIngestionResult:
    """Resultado determinístico al intentar registrar un evento en `eventos_caja`."""

    evento_uid: str
    inserted: bool
    evento_id: Optional[int]
    tipo_movimiento: str
    id_producto: Optional[str]
    stock_aplicado: bool
    movimiento_stock_id: Optional[int]
    requiere_revision_cantidad: bool
    estado_conciliacion: str


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalize_zero(value: float) -> float:
    return 0.0 if value == 0.0 else value


def normalize_product_key(name: str) -> str:
    """Normaliza un nombre de producto para búsqueda determinística sin tildes ni símbolos."""
    text = unicodedata.normalize("NFKD", (name or "").strip())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def _parse_finite_float(value: Any) -> Optional[float]:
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
    return _normalize_zero(parsed)


def _format_canonical_decimal(value: Any, decimals: int) -> str:
    parsed = _parse_finite_float(value)
    if parsed is None:
        return "null"
    rounded = round(parsed, decimals)
    if abs(rounded) < 0.5 * (10 ** (-decimals)) or rounded == 0.0:
        rounded = 0.0
    return f"{rounded:.{decimals}f}"


def _build_uid_base_key(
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

    parsed_sec = _parse_finite_float(abs_start_sec)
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


def build_event_uid(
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
    """Genera un `evento_uid` estable e idempotente idéntico al de Fase 2."""
    base_key = _build_uid_base_key(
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


def get_current_stock(conn: sqlite3.Connection, id_producto: str) -> float:
    """Calcula el stock actual estrictamente desde el Kardex (`SUM(delta_unidades)`)."""
    row = conn.execute(
        "SELECT COALESCE(SUM(delta_unidades), 0.0) FROM movimientos_stock WHERE id_producto = ?;",
        (id_producto,),
    ).fetchone()
    total = float(row[0]) if row and row[0] is not None else 0.0
    return _normalize_zero(total)


def get_controlled_stocks(conn: sqlite3.Connection) -> Dict[str, float]:
    """Devuelve el stock actual para cada producto activo con `controla_stock = 1`."""
    rows = conn.execute(
        """
        SELECT p.id_producto, COALESCE(SUM(m.delta_unidades), 0.0) AS stock_actual
        FROM productos p
        LEFT JOIN movimientos_stock m ON m.id_producto = p.id_producto
        WHERE p.controla_stock = 1 AND p.estado <> 'INACTIVO'
        GROUP BY p.id_producto
        ORDER BY p.id_producto;
        """
    ).fetchall()
    return {str(r[0]): _normalize_zero(float(r[1] or 0.0)) for r in rows}


def resolve_product(
    conn: sqlite3.Connection,
    *,
    id_producto: Optional[str] = None,
    producto_raw: Optional[str] = None,
) -> Optional[ResolvedProduct]:
    """Resuelve un producto por `id_producto`, `nombre_key` o `alias_productos`."""
    pid_clean = str(id_producto or "").strip()
    if pid_clean:
        row = conn.execute(
            """
            SELECT id_producto, nombre_estandar, estado, controla_stock
            FROM productos
            WHERE id_producto = ?;
            """,
            (pid_clean,),
        ).fetchone()
        if row is not None:
            return ResolvedProduct(
                id_producto=str(row["id_producto"]),
                nombre_estandar=str(row["nombre_estandar"]),
                estado=str(row["estado"]),
                controla_stock=bool(row["controla_stock"]),
                matched_via="id_producto",
            )

    key = normalize_product_key(str(producto_raw or ""))
    if not key:
        return None

    row = conn.execute(
        """
        SELECT id_producto, nombre_estandar, estado, controla_stock
        FROM productos
        WHERE nombre_key = ?;
        """,
        (key,),
    ).fetchone()
    if row is not None:
        return ResolvedProduct(
            id_producto=str(row["id_producto"]),
            nombre_estandar=str(row["nombre_estandar"]),
            estado=str(row["estado"]),
            controla_stock=bool(row["controla_stock"]),
            matched_via="nombre_key",
        )

    alias_row = conn.execute(
        """
        SELECT p.id_producto, p.nombre_estandar, p.estado, p.controla_stock
        FROM alias_productos a
        JOIN productos p ON p.id_producto = a.id_producto
        WHERE a.alias_key = ?;
        """,
        (key,),
    ).fetchone()
    if alias_row is not None:
        return ResolvedProduct(
            id_producto=str(alias_row["id_producto"]),
            nombre_estandar=str(alias_row["nombre_estandar"]),
            estado=str(alias_row["estado"]),
            controla_stock=bool(alias_row["controla_stock"]),
            matched_via="alias_productos",
        )
    return None


def append_stock_movement(
    conn: sqlite3.Connection,
    *,
    id_producto: str,
    tipo: str,
    delta_unidades: float,
    costo_unitario: Optional[float] = None,
    referencia_tipo: Optional[str] = None,
    referencia_id: Optional[str] = None,
    usuario_id: Optional[str] = None,
    nota: Optional[str] = None,
    creado_en: Optional[str] = None,
) -> int:
    """Inserta un movimiento inmutable en `movimientos_stock`."""
    tipo_norm = str(tipo or "").strip().upper()
    if tipo_norm not in VALID_STOCK_MOVEMENT_TYPES:
        raise ValueError(f"Tipo de movimiento de stock inválido: {tipo!r}")

    delta_val = _parse_finite_float(delta_unidades)
    if delta_val is None:
        raise ValueError(f"delta_unidades inválido: {delta_unidades!r}")

    costo_val = _parse_finite_float(costo_unitario)
    ref_tipo_clean = str(referencia_tipo).strip() if referencia_tipo else None
    if ref_tipo_clean is not None and ref_tipo_clean not in VALID_REFERENCE_TYPES:
        raise ValueError(f"referencia_tipo inválida: {referencia_tipo!r}")

    ts = str(creado_en or "").strip() or _utc_now_iso()
    cursor = conn.execute(
        """
        INSERT INTO movimientos_stock (
            id_producto, tipo, delta_unidades, costo_unitario,
            referencia_tipo, referencia_id, usuario_id, nota, creado_en
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            id_producto,
            tipo_norm,
            delta_val,
            costo_val,
            ref_tipo_clean,
            str(referencia_id) if referencia_id is not None else None,
            str(usuario_id) if usuario_id is not None else None,
            nota,
            ts,
        ),
    )
    if tipo_norm == "INVENTARIO_INICIAL":
        conn.execute(
            """
            UPDATE productos
            SET fecha_inicio_stock = COALESCE(fecha_inicio_stock, ?)
            WHERE id_producto = ?;
            """,
            (ts, id_producto),
        )
    return int(cursor.lastrowid)


def _append_quantity_review_note(notas: str) -> str:
    tag = "[REVISAR_CANTIDAD]"
    clean = str(notas or "").strip()
    if tag in clean:
        return clean
    return f"{tag} {clean}".strip() if clean else tag


def ingest_cash_event(
    conn: sqlite3.Connection,
    event: Dict[str, Any],
    *,
    now_iso: Optional[str] = None,
    occurrence_index: int = 0,
) -> EventIngestionResult:
    """Ingiere un evento de Fase 2 en SQLite de forma atómica e idempotente."""
    archivo_video = str(event.get("archivo_video") or event.get("_archivo") or "").strip()
    fecha = str(event.get("fecha") or "").strip()
    if not fecha:
        raise ValueError("El evento debe incluir 'fecha' (YYYY-MM-DD).")
    hora = str(event.get("hora") or event.get("hora_exacta") or "00:00:00").strip()

    tipo_raw = str(event.get("tipo_movimiento") or "REVISAR").strip().upper()
    if tipo_raw not in VALID_EVENT_TYPES:
        raise ValueError(f"tipo_movimiento inválido: {tipo_raw!r}")

    producto_raw = str(event.get("producto_raw") or event.get("producto") or "").strip() or None
    raw_qty = event.get("cantidad")
    qty_parsed = _parse_finite_float(raw_qty)
    monto_parsed = _parse_finite_float(event.get("monto_detectado"))

    metodo_pago = str(event.get("metodo_pago") or "NO_VISIBLE").strip().upper()
    if metodo_pago not in VALID_PAYMENT_METHODS:
        metodo_pago = "NO_VISIBLE"

    confianza = str(event.get("confianza") or "BAJA").strip().upper()
    if confianza not in VALID_CONFIDENCES:
        confianza = "BAJA"

    notas = str(event.get("notas") or "").strip()

    explicit_uid = str(event.get("evento_uid") or "").strip()
    evento_uid = explicit_uid or build_event_uid(
        archivo_video=archivo_video,
        fecha=fecha,
        tipo_movimiento=tipo_raw,
        hora=hora,
        producto=producto_raw or "",
        cantidad=raw_qty,
        monto_detectado=monto_parsed,
        abs_start_sec=event.get("_abs_start_sec"),
        occurrence_index=occurrence_index,
    )

    if tipo_raw == "EGRESO_CAJA":
        raw_conc = str(event.get("estado_conciliacion") or "PENDIENTE").strip().upper()
        estado_conciliacion = raw_conc if raw_conc in VALID_RECONCILIATION_STATES else "PENDIENTE"
    else:
        estado_conciliacion = "NO_APLICA"

    ts = str(now_iso or "").strip() or _utc_now_iso()

    with conn:
        existing = conn.execute(
            """
            SELECT id, tipo_movimiento, id_producto, stock_aplicado, estado_conciliacion
            FROM eventos_caja
            WHERE evento_uid = ?;
            """,
            (evento_uid,),
        ).fetchone()
        if existing is not None:
            return EventIngestionResult(
                evento_uid=evento_uid,
                inserted=False,
                evento_id=int(existing["id"]),
                tipo_movimiento=str(existing["tipo_movimiento"]),
                id_producto=str(existing["id_producto"]) if existing["id_producto"] is not None else None,
                stock_aplicado=bool(existing["stock_aplicado"]),
                movimiento_stock_id=None,
                requiere_revision_cantidad=False,
                estado_conciliacion=str(existing["estado_conciliacion"]),
            )

        resolved = resolve_product(
            conn,
            id_producto=event.get("id_producto"),
            producto_raw=producto_raw,
        )
        resolved_id = resolved.id_producto if resolved is not None else None

        stock_aplicado = 0
        requiere_revision_cantidad = False
        delta_to_apply: Optional[float] = None
        cantidad_to_store: Optional[float] = qty_parsed

        if tipo_raw == "VENTA":
            if qty_parsed is None or qty_parsed <= 0.0:
                # Se conserva tipo_movimiento = 'VENTA' para no perder monto_detectado en totales.
                notas = _append_quantity_review_note(notas)
                requiere_revision_cantidad = True
                stock_aplicado = 0
            elif resolved is not None and resolved.controla_stock and resolved.estado != "INACTIVO":
                delta_to_apply = -qty_parsed
                stock_aplicado = 1
            else:
                # Producto no catalogado, inactivo o con controla_stock = 0 -> solo auditoría de venta.
                stock_aplicado = 0
        elif tipo_raw == "INGRESO_MERCADERIA":
            # Regla estricta: INGRESO_MERCADERIA de cámara nunca suma stock.
            stock_aplicado = 0

        cursor = conn.execute(
            """
            INSERT INTO eventos_caja (
                evento_uid, archivo_video, fecha, hora, tipo_movimiento,
                id_producto, producto_raw, cantidad, monto_detectado,
                metodo_pago, confianza, notas, estado_conciliacion,
                stock_aplicado, creado_en
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                evento_uid,
                archivo_video or None,
                fecha,
                hora,
                tipo_raw,
                resolved_id,
                producto_raw,
                cantidad_to_store,
                monto_parsed,
                metodo_pago,
                confianza,
                notas,
                estado_conciliacion,
                stock_aplicado,
                ts,
            ),
        )
        evento_id = int(cursor.lastrowid)

        movimiento_stock_id: Optional[int] = None
        if delta_to_apply is not None and resolved_id is not None:
            movimiento_stock_id = append_stock_movement(
                conn,
                id_producto=resolved_id,
                tipo="VENTA_IA",
                delta_unidades=delta_to_apply,
                referencia_tipo="evento_caja",
                referencia_id=evento_uid,
                nota=notas or "Venta detectada por cámara",
                creado_en=ts,
            )

        return EventIngestionResult(
            evento_uid=evento_uid,
            inserted=True,
            evento_id=evento_id,
            tipo_movimiento=tipo_raw,
            id_producto=resolved_id,
            stock_aplicado=bool(stock_aplicado),
            movimiento_stock_id=movimiento_stock_id,
            requiere_revision_cantidad=requiere_revision_cantidad,
            estado_conciliacion=estado_conciliacion,
        )


def ingest_cash_events_batch(
    conn: sqlite3.Connection,
    events: Sequence[Dict[str, Any]],
    *,
    now_iso: Optional[str] = None,
) -> List[EventIngestionResult]:
    """Ingiere un lote de eventos asignando `occurrence_index` estable cuando falta `evento_uid`."""
    counts: Counter[str] = Counter()
    results: List[EventIngestionResult] = []
    for ev in events:
        explicit_uid = str(ev.get("evento_uid") or "").strip()
        if explicit_uid:
            results.append(ingest_cash_event(conn, ev, now_iso=now_iso))
            continue

        base_key = _build_uid_base_key(
            archivo_video=str(ev.get("archivo_video") or ev.get("_archivo") or ""),
            fecha=str(ev.get("fecha") or ""),
            tipo_movimiento=str(ev.get("tipo_movimiento") or "REVISAR"),
            hora=str(ev.get("hora") or ev.get("hora_exacta") or "00:00:00"),
            producto=str(ev.get("producto_raw") or ev.get("producto") or ""),
            cantidad=ev.get("cantidad"),
            monto_detectado=ev.get("monto_detectado"),
            abs_start_sec=ev.get("_abs_start_sec"),
        )
        occ_idx = counts[base_key]
        counts[base_key] += 1
        results.append(
            ingest_cash_event(
                conn,
                ev,
                now_iso=now_iso,
                occurrence_index=occ_idx,
            )
        )
    return results
