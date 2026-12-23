"""Consultas analíticas determinísticas de solo lectura sobre SQLite (`America/Lima`).

Cero llamadas a IA y cero escrituras en la base de datos.
"""

from __future__ import annotations

from datetime import date, datetime, time as dt_time, tzinfo
import math
import re
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .config import Phase3Config
from .ledger import normalize_product_key
from .stock_engine import (
    classify_eisenhower,
    normalize_now,
    parse_aware_datetime,
    resolve_timezone,
)


VALID_PAYMENT_METHODS = frozenset({"EFECTIVO", "DIGITAL", "NO_VISIBLE"})
VALID_RANKING_METRICS = frozenset({"unidades", "monto", "margen"})
VALID_QUADRANTS = frozenset({"Q1", "Q2", "Q3", "Q4"})
_CONFIRMED_PURCHASE_STATES = frozenset({"AUTO_CONFIRMADO", "CONFIRMADO_MANUAL"})
_PENDING_REVIEW_PURCHASE_STATES = frozenset({"PENDIENTE_OCR", "PENDIENTE_CONFIRMAR"})
_PENDING_RECON_STATES = frozenset({"PENDIENTE_CONCILIAR_CAJA", "AMBIGUO_CAJA"})

_MAX_DATE_RANGE_DAYS = 366
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^(\d{2}):(\d{2})(?::(\d{2}))?$")


def _round_money(value: float) -> float:
    return round(0.0 if abs(value) < 1e-9 else float(value), 2)


def _round_qty(value: float) -> float:
    return round(0.0 if abs(value) < 1e-9 else float(value), 4)


def _strict_finite_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return 0.0 if num == 0.0 else num


def _parse_iso_date(raw: Any, field_name: str = "fecha") -> date:
    cleaned = str(raw or "").strip()
    if not _DATE_RE.match(cleaned):
        raise ValueError(f"{field_name} inválida '{cleaned}' (use formato YYYY-MM-DD).")
    try:
        return date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"{field_name} inválida '{cleaned}' (use formato YYYY-MM-DD).") from exc


def _parse_date_range(fecha_inicio: Any, fecha_fin: Any) -> Tuple[date, date]:
    d_start = _parse_iso_date(fecha_inicio, "fecha_inicio")
    d_end = _parse_iso_date(fecha_fin, "fecha_fin")
    if d_start > d_end:
        raise ValueError(
            f"Rango de fechas invertido: fecha_inicio ({d_start}) > fecha_fin ({d_end})."
        )
    if (d_end - d_start).days > _MAX_DATE_RANGE_DAYS:
        raise ValueError(
            f"Rango demasiado amplio (máximo {_MAX_DATE_RANGE_DAYS} días)."
        )
    return d_start, d_end


def _parse_time_bound(raw: Any, *, is_end: bool, field_name: str) -> dt_time:
    cleaned = str(raw or "").strip()
    match = _TIME_RE.match(cleaned)
    if not match:
        raise ValueError(f"{field_name} inválida '{cleaned}' (use HH:MM o HH:MM:SS).")
    hour = int(match.group(1))
    minute = int(match.group(2))
    second_raw = match.group(3)
    second = int(second_raw) if second_raw is not None else (59 if is_end else 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        raise ValueError(f"{field_name} fuera de rango: '{cleaned}'.")
    return dt_time(hour=hour, minute=minute, second=second)


def _validate_limit(raw_limit: Any, *, default: int = 10, max_limit: int = 25) -> int:
    if raw_limit is None:
        return max(1, min(int(default), int(max_limit)))
    if isinstance(raw_limit, bool):
        raise ValueError("limite debe ser un número entero.")
    try:
        val = int(raw_limit)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"limite inválido: {raw_limit!r}.") from exc
    if isinstance(raw_limit, float) and not math.isfinite(raw_limit):
        raise ValueError("limite debe ser un entero finito.")
    if val < 1 or val > int(max_limit):
        raise ValueError(f"limite debe estar entre 1 y {int(max_limit)} (recibido: {val}).")
    return val


def _event_local_datetime(row: sqlite3.Row, tz: tzinfo) -> Optional[datetime]:
    """Convierte un evento de `eventos_caja` a `datetime` *aware* en `tz`."""
    fecha = str(row["fecha"] or "").strip()
    hora = str(row["hora"] or "").strip()
    if fecha and hora:
        try:
            return parse_aware_datetime(f"{fecha}T{hora}", tz)
        except ValueError:
            pass
    creado = str(row["creado_en"] or "").strip()
    if creado:
        try:
            return parse_aware_datetime(creado, tz)
        except ValueError:
            pass
    return None


def _receipt_local_date(row: sqlite3.Row, tz: tzinfo) -> Optional[date]:
    """Usa `fecha_emision` (YYYY-MM-DD) si es válida; si no, fallback a `cargado_en`/`creado_en` en `tz`."""
    emision = str(row["fecha_emision"] or "").strip()
    if _DATE_RE.match(emision):
        try:
            return date.fromisoformat(emision)
        except ValueError:
            pass
    if emision:
        try:
            return parse_aware_datetime(emision, tz).date()
        except ValueError:
            pass

    for col in ("cargado_en", "creado_en"):
        raw_ts = str(row[col] or "").strip()
        if not raw_ts:
            continue
        try:
            return parse_aware_datetime(raw_ts, tz).date()
        except ValueError:
            continue
    return None


def _empty_payment_breakdown() -> Dict[str, float]:
    return {"EFECTIVO": 0.0, "DIGITAL": 0.0, "NO_VISIBLE": 0.0}


def get_data_freshness(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Devuelve la marca de agua del último bloque de `eventos_caja` en `America/Lima`."""
    tz = resolve_timezone(cfg.timezone)
    now_local = normalize_now(now, tz)
    rows = conn.execute("SELECT fecha, hora, creado_en FROM eventos_caja;").fetchall()

    latest_dt: Optional[datetime] = None
    for row in rows:
        dt = _event_local_datetime(row, tz)
        if dt is None:
            continue
        if latest_dt is None or dt > latest_dt:
            latest_dt = dt

    if latest_dt is None:
        return {
            "tiene_datos": False,
            "ultimo_bloque_iso": None,
            "ultimo_bloque_fecha": None,
            "ultimo_bloque_hora": None,
            "texto": "Sin eventos registrados aún en caja.",
        }

    if latest_dt.date() == now_local.date():
        texto = f"Actualizado hasta bloque {latest_dt.strftime('%H:%M')}"
    else:
        texto = f"Actualizado hasta bloque {latest_dt.strftime('%Y-%m-%d %H:%M')}"

    return {
        "tiene_datos": True,
        "ultimo_bloque_iso": latest_dt.isoformat(timespec="seconds"),
        "ultimo_bloque_fecha": latest_dt.date().isoformat(),
        "ultimo_bloque_hora": latest_dt.strftime("%H:%M:%S"),
        "texto": texto,
    }


def _aggregate_sales_rows(
    rows: Sequence[sqlite3.Row],
    *,
    tz: tzinfo,
    d_start: date,
    d_end: date,
    metodo_filter: Optional[str] = None,
    t_start: Optional[dt_time] = None,
    t_end: Optional[dt_time] = None,
) -> Tuple[float, int, float, Dict[str, float]]:
    total_ventas = 0.0
    cant_ventas = 0
    unidades_vendidas = 0.0
    por_metodo = _empty_payment_breakdown()

    for row in rows:
        dt = _event_local_datetime(row, tz)
        if dt is None:
            continue
        ev_date = dt.date()
        if ev_date < d_start or ev_date > d_end:
            continue
        if t_start is not None and t_end is not None:
            ev_time = dt.time().replace(tzinfo=None)
            if ev_time < t_start or ev_time > t_end:
                continue
        metodo = str(row["metodo_pago"] or "NO_VISIBLE").strip().upper()
        if metodo not in VALID_PAYMENT_METHODS:
            metodo = "NO_VISIBLE"
        if metodo_filter is not None and metodo != metodo_filter:
            continue

        cant_ventas += 1
        monto = _strict_finite_float(row["monto_detectado"])
        if monto is not None and monto >= 0.0:
            total_ventas += monto
            por_metodo[metodo] += monto
        qty = _strict_finite_float(row["cantidad"])
        if qty is not None and qty > 0.0:
            unidades_vendidas += qty

    por_metodo_rounded = {k: _round_money(v) for k, v in por_metodo.items()}
    return _round_money(total_ventas), cant_ventas, _round_qty(unidades_vendidas), por_metodo_rounded


def ventas_total_rango(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    *,
    fecha_inicio: str,
    fecha_fin: str,
    metodo_pago: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Calcula ventas totales en `[fecha_inicio, fecha_fin]` (día calendario `America/Lima`)."""
    tz = resolve_timezone(cfg.timezone)
    d_start, d_end = _parse_date_range(fecha_inicio, fecha_fin)
    metodo_filter: Optional[str] = None
    if metodo_pago is not None and str(metodo_pago).strip():
        metodo_cand = str(metodo_pago).strip().upper()
        if metodo_cand not in VALID_PAYMENT_METHODS:
            raise ValueError(
                f"metodo_pago inválido '{metodo_pago}'. Permitidos: {sorted(VALID_PAYMENT_METHODS)}."
            )
        metodo_filter = metodo_cand

    rows = conn.execute(
        """
        SELECT fecha, hora, creado_en, monto_detectado, cantidad, metodo_pago
        FROM eventos_caja
        WHERE tipo_movimiento = 'VENTA';
        """
    ).fetchall()
    total_ventas, cant_ventas, unidades, por_metodo = _aggregate_sales_rows(
        rows,
        tz=tz,
        d_start=d_start,
        d_end=d_end,
        metodo_filter=metodo_filter,
    )
    return {
        "fecha_inicio": d_start.isoformat(),
        "fecha_fin": d_end.isoformat(),
        "metodo_pago": metodo_filter,
        "total_ventas": total_ventas,
        "cant_ventas": cant_ventas,
        "unidades_vendidas": unidades,
        "por_metodo_pago": por_metodo,
        "moneda": cfg.currency,
        "frescura": get_data_freshness(conn, cfg, now=now),
    }


def ventas_por_franja_horaria(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    *,
    fecha: str,
    hora_inicio: str,
    hora_fin: str,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Calcula ventas de un día calendario `America/Lima` dentro de `[hora_inicio, hora_fin]`."""
    tz = resolve_timezone(cfg.timezone)
    d_target = _parse_iso_date(fecha, "fecha")
    t_start = _parse_time_bound(hora_inicio, is_end=False, field_name="hora_inicio")
    t_end = _parse_time_bound(hora_fin, is_end=True, field_name="hora_fin")
    if t_start > t_end:
        raise ValueError(
            f"Franja horaria invertida: hora_inicio ({t_start}) > hora_fin ({t_end})."
        )

    rows = conn.execute(
        """
        SELECT fecha, hora, creado_en, monto_detectado, cantidad, metodo_pago
        FROM eventos_caja
        WHERE tipo_movimiento = 'VENTA';
        """
    ).fetchall()
    total_ventas, cant_ventas, unidades, por_metodo = _aggregate_sales_rows(
        rows,
        tz=tz,
        d_start=d_target,
        d_end=d_target,
        t_start=t_start,
        t_end=t_end,
    )
    return {
        "fecha": d_target.isoformat(),
        "hora_inicio": t_start.strftime("%H:%M:%S"),
        "hora_fin": t_end.strftime("%H:%M:%S"),
        "total_ventas": total_ventas,
        "cant_ventas": cant_ventas,
        "unidades_vendidas": unidades,
        "por_metodo_pago": por_metodo,
        "moneda": cfg.currency,
        "frescura": get_data_freshness(conn, cfg, now=now),
    }


def top_y_peores_productos(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    *,
    fecha_inicio: str,
    fecha_fin: str,
    ordenar_por: str = "unidades",
    limite: int = 10,
    max_limit: int = 25,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Ranking determinístico de productos vendidos en `[fecha_inicio, fecha_fin]`.

    - Ignora ventas con `cantidad` inválida o `<= 0`.
    - `costo_unitario_ref` incluye IGV (convención Fase 3.2).
    - Nunca trata `costo_unitario_ref IS NULL` como `0`: excluye del ranking por margen.
    - `peores` incluye únicamente productos vendidos en el periodo.
    """
    tz = resolve_timezone(cfg.timezone)
    d_start, d_end = _parse_date_range(fecha_inicio, fecha_fin)
    metric = str(ordenar_por or "unidades").strip().lower()
    if metric not in VALID_RANKING_METRICS:
        raise ValueError(
            f"ordenar_por inválido '{ordenar_por}'. Permitidos: {sorted(VALID_RANKING_METRICS)}."
        )
    lim = _validate_limit(limite, default=10, max_limit=max_limit)

    rows = conn.execute(
        """
        SELECT e.fecha, e.hora, e.creado_en, e.id_producto, e.producto_raw,
               e.cantidad, e.monto_detectado,
               p.nombre_estandar, p.costo_unitario_ref
        FROM eventos_caja e
        LEFT JOIN productos p ON p.id_producto = e.id_producto
        WHERE e.tipo_movimiento = 'VENTA';
        """
    ).fetchall()

    grouped: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        dt = _event_local_datetime(row, tz)
        if dt is None or dt.date() < d_start or dt.date() > d_end:
            continue
        qty = _strict_finite_float(row["cantidad"])
        if qty is None or qty <= 0.0:
            # Se ignoran ventas con cantidad inválida para no distorsionar rankings ni márgenes.
            continue
        monto = _strict_finite_float(row["monto_detectado"])
        monto_val = monto if (monto is not None and monto >= 0.0) else 0.0

        pid = str(row["id_producto"] or "").strip() or None
        nombre = str(row["nombre_estandar"] or row["producto_raw"] or pid or "SIN_NOMBRE").strip()
        group_key = pid if pid else f"raw:{normalize_product_key(nombre)}"
        costo_ref = _strict_finite_float(row["costo_unitario_ref"])
        if costo_ref is not None and costo_ref < 0.0:
            costo_ref = None

        entry = grouped.get(group_key)
        if entry is None:
            entry = {
                "id_producto": pid,
                "producto": nombre,
                "unidades": 0.0,
                "monto": 0.0,
                "costo_unitario_ref": costo_ref,
                "eventos": 0,
            }
            grouped[group_key] = entry
        entry["unidades"] += qty
        entry["monto"] += monto_val
        entry["eventos"] += 1

    all_items: List[Dict[str, Any]] = []
    sin_costo: List[str] = []
    for entry in grouped.values():
        unidades = _round_qty(entry["unidades"])
        monto = _round_money(entry["monto"])
        costo_ref = entry["costo_unitario_ref"]
        if costo_ref is None:
            margen_total: Optional[float] = None
            sin_costo.append(str(entry["producto"]))
        else:
            margen_total = _round_money(monto - (costo_ref * unidades))
        all_items.append(
            {
                "id_producto": entry["id_producto"],
                "producto": entry["producto"],
                "unidades": unidades,
                "monto": monto,
                "costo_unitario_ref": _round_money(costo_ref) if costo_ref is not None else None,
                "margen_total": margen_total,
                "eventos": entry["eventos"],
            }
        )

    if metric == "margen":
        rankable = [item for item in all_items if item["margen_total"] is not None]
        sort_key = lambda item: (float(item["margen_total"]), float(item["monto"]), item["producto"])
    elif metric == "monto":
        rankable = list(all_items)
        sort_key = lambda item: (float(item["monto"]), float(item["unidades"]), item["producto"])
    else:
        rankable = list(all_items)
        sort_key = lambda item: (float(item["unidades"]), float(item["monto"]), item["producto"])

    top = sorted(rankable, key=sort_key, reverse=True)[:lim]
    peores = sorted(rankable, key=sort_key, reverse=False)[:lim]

    return {
        "fecha_inicio": d_start.isoformat(),
        "fecha_fin": d_end.isoformat(),
        "ordenar_por": metric,
        "limite": lim,
        "criterio_peores": "solo_vendidos_en_periodo",
        "nota_costos": "costo_unitario_ref incluye IGV (productos sin costo se excluyen del ranking por margen).",
        "total_productos_vendidos": len(all_items),
        "sin_costo_registrado": {
            "cantidad": len(sin_costo),
            "productos": sorted(sin_costo)[:20],
        },
        "top": top,
        "peores": peores,
        "moneda": cfg.currency,
        "frescura": get_data_freshness(conn, cfg, now=now),
    }


def estado_stock(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    *,
    filtro_producto: Optional[str] = None,
    cuadrante: Optional[str] = None,
    max_limit: int = 50,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Consulta pura de solo lectura del stock y cuadrante (cero escrituras en SQLite)."""
    cuad_filter: Optional[str] = None
    if cuadrante is not None and str(cuadrante).strip():
        cand = str(cuadrante).strip().upper()
        if cand not in VALID_QUADRANTS:
            raise ValueError(f"cuadrante inválido '{cuadrante}'. Permitidos: {sorted(VALID_QUADRANTS)}.")
        cuad_filter = cand

    raw_filter = str(filtro_producto or "").strip()
    norm_filter = normalize_product_key(raw_filter)
    raw_filter_lower = raw_filter.lower()
    cap = max(1, min(int(max_limit), 50))

    rows = conn.execute(
        """
        SELECT p.id_producto, p.nombre_estandar, p.nombre_key, p.importancia,
               p.lead_time_dias, p.margen_seguridad_dias, p.ventana_pedido_dias,
               p.stock_minimo_manual, p.stock_alerta_manual, p.stock_objetivo,
               COALESCE(m.stock_actual, 0.0) AS stock_actual,
               a.cuadrante_actual, a.en_lista_compra, a.modo_calculo,
               a.dias_cobertura_calc, a.estado_operativo
        FROM productos p
        LEFT JOIN (
            SELECT id_producto, SUM(delta_unidades) AS stock_actual
            FROM movimientos_stock
            GROUP BY id_producto
        ) m ON m.id_producto = p.id_producto
        LEFT JOIN estado_alertas a ON a.id_producto = p.id_producto
        WHERE p.estado = 'OFICIAL' AND p.controla_stock = 1
        ORDER BY p.id_producto ASC;
        """
    ).fetchall()

    matched: List[Dict[str, Any]] = []
    for row in rows:
        pid = str(row["id_producto"])
        nombre = str(row["nombre_estandar"])
        nombre_key = str(row["nombre_key"] or normalize_product_key(nombre))
        stock_actual = _round_qty(float(row["stock_actual"] or 0.0))

        if raw_filter:
            in_id = raw_filter_lower in pid.lower()
            in_name = bool(norm_filter and norm_filter in nombre_key)
            if not (in_id or in_name):
                continue

        if row["cuadrante_actual"] is not None:
            cuad = str(row["cuadrante_actual"])
            en_lista = bool(row["en_lista_compra"])
            modo = str(row["modo_calculo"] or "MANUAL")
            dias_cob = (
                round(float(row["dias_cobertura_calc"]), 2)
                if row["dias_cobertura_calc"] is not None
                else None
            )
            estado_op = str(row["estado_operativo"] or "NORMAL")
        else:
            cuad, en_lista, _ = classify_eisenhower(
                importancia=str(row["importancia"] or "BAJA"),
                stock_actual=stock_actual,
                modo_calculo="MANUAL",
                dias_cobertura=None,
                stock_minimo_manual=float(row["stock_minimo_manual"] or 0.0),
                stock_alerta_manual=float(row["stock_alerta_manual"] or 0.0),
                lead_time_dias=float(row["lead_time_dias"] or 0.0),
                margen_seguridad_dias=float(row["margen_seguridad_dias"] or 0.0),
                ventana_pedido_dias=float(row["ventana_pedido_dias"] or 0.0),
            )
            modo = "MANUAL"
            dias_cob = None
            estado_op = "NORMAL"

        if cuad_filter is not None and cuad != cuad_filter:
            continue

        matched.append(
            {
                "id_producto": pid,
                "producto": nombre,
                "stock_actual": stock_actual,
                "cuadrante": cuad,
                "en_lista_compra": en_lista,
                "modo_calculo": modo,
                "dias_cobertura_calc": dias_cob,
                "estado_operativo": estado_op,
            }
        )

    order = {"Q1": 1, "Q2": 2, "Q3": 3, "Q4": 4}
    matched.sort(key=lambda item: (order.get(item["cuadrante"], 9), item["producto"]))

    return {
        "filtro_producto": raw_filter or None,
        "cuadrante": cuad_filter,
        "total_coincidencias": len(matched),
        "truncado": len(matched) > cap,
        "items": matched[:cap],
        "frescura": get_data_freshness(conn, cfg, now=now),
    }


def _day_cash_metrics(
    rows: Sequence[sqlite3.Row],
    *,
    tz: tzinfo,
    d_start: date,
    d_end: date,
) -> Dict[str, Any]:
    total_ventas = 0.0
    cant_ventas = 0
    unidades = 0.0
    egresos_caja = 0.0
    cant_egresos = 0
    por_metodo = _empty_payment_breakdown()

    for row in rows:
        dt = _event_local_datetime(row, tz)
        if dt is None or dt.date() < d_start or dt.date() > d_end:
            continue
        tipo = str(row["tipo_movimiento"] or "").strip().upper()
        monto = _strict_finite_float(row["monto_detectado"])
        if tipo == "VENTA":
            cant_ventas += 1
            metodo = str(row["metodo_pago"] or "NO_VISIBLE").strip().upper()
            if metodo not in VALID_PAYMENT_METHODS:
                metodo = "NO_VISIBLE"
            if monto is not None and monto >= 0.0:
                total_ventas += monto
                por_metodo[metodo] += monto
            qty = _strict_finite_float(row["cantidad"])
            if qty is not None and qty > 0.0:
                unidades += qty
        elif tipo == "EGRESO_CAJA":
            cant_egresos += 1
            if monto is not None and monto >= 0.0:
                egresos_caja += monto

    tv = _round_money(total_ventas)
    ec = _round_money(egresos_caja)
    ve = _round_money(por_metodo["EFECTIVO"])
    return {
        "total_ventas": tv,
        "cant_ventas": cant_ventas,
        "unidades_vendidas": _round_qty(unidades),
        "por_metodo_pago": {k: _round_money(v) for k, v in por_metodo.items()},
        "egresos_caja": ec,
        "cant_egresos_caja": cant_egresos,
        "neto_caja": _round_money(tv - ec),
        "neto_efectivo": _round_money(ve - ec),
    }


def _diff_metric(base_val: float, comp_val: float) -> Dict[str, Any]:
    diff = _round_money(comp_val - base_val)
    pct: Optional[float] = None
    if abs(base_val) > 1e-9:
        pct = round(((comp_val - base_val) / base_val) * 100.0, 2)
    return {
        "base": base_val,
        "comparado": comp_val,
        "diferencia": diff,
        "variacion_pct": pct,
    }


def comparativa_periodos(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    *,
    fecha_base: str,
    fecha_comp: str,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Compara ventas, egresos de caja y neto entre `fecha_base` y `fecha_comp`."""
    tz = resolve_timezone(cfg.timezone)
    d_base = _parse_iso_date(fecha_base, "fecha_base")
    d_comp = _parse_iso_date(fecha_comp, "fecha_comp")

    rows = conn.execute(
        """
        SELECT fecha, hora, creado_en, tipo_movimiento, monto_detectado, cantidad, metodo_pago
        FROM eventos_caja
        WHERE tipo_movimiento IN ('VENTA', 'EGRESO_CAJA');
        """
    ).fetchall()
    m_base = _day_cash_metrics(rows, tz=tz, d_start=d_base, d_end=d_base)
    m_comp = _day_cash_metrics(rows, tz=tz, d_start=d_comp, d_end=d_comp)

    return {
        "fecha_base": d_base.isoformat(),
        "fecha_comp": d_comp.isoformat(),
        "base": m_base,
        "comparado": m_comp,
        "variacion": {
            "total_ventas": _diff_metric(m_base["total_ventas"], m_comp["total_ventas"]),
            "cant_ventas": _diff_metric(float(m_base["cant_ventas"]), float(m_comp["cant_ventas"])),
            "unidades_vendidas": _diff_metric(
                m_base["unidades_vendidas"], m_comp["unidades_vendidas"]
            ),
            "egresos_caja": _diff_metric(m_base["egresos_caja"], m_comp["egresos_caja"]),
            "neto_caja": _diff_metric(m_base["neto_caja"], m_comp["neto_caja"]),
        },
        "moneda": cfg.currency,
        "frescura": get_data_freshness(conn, cfg, now=now),
    }


def resumen_caja_y_compras(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    *,
    fecha_inicio: str,
    fecha_fin: str,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Resume caja física (`Ventas - Egresos de caja`) y compras confirmadas por separado."""
    tz = resolve_timezone(cfg.timezone)
    d_start, d_end = _parse_date_range(fecha_inicio, fecha_fin)

    ev_rows = conn.execute(
        """
        SELECT fecha, hora, creado_en, tipo_movimiento, monto_detectado, cantidad, metodo_pago
        FROM eventos_caja
        WHERE tipo_movimiento IN ('VENTA', 'EGRESO_CAJA');
        """
    ).fetchall()
    caja = _day_cash_metrics(ev_rows, tz=tz, d_start=d_start, d_end=d_end)

    comp_rows = conn.execute(
        """
        SELECT fecha_emision, cargado_en, creado_en, monto_total,
               estado_stock, estado_conciliacion
        FROM comprobantes_compra;
        """
    ).fetchall()

    total_confirmadas = 0.0
    cant_confirmadas = 0
    conciliadas_caja = 0.0
    cant_conciliadas = 0
    pendientes_conciliar_caja = 0.0
    cant_pendientes_conciliar = 0
    pago_externo_o_credito = 0.0
    cant_pago_externo = 0
    pendientes_revision = 0

    for row in comp_rows:
        comp_date = _receipt_local_date(row, tz)
        if comp_date is None or comp_date < d_start or comp_date > d_end:
            continue
        est_stock = str(row["estado_stock"] or "").strip().upper()
        if est_stock in _PENDING_REVIEW_PURCHASE_STATES:
            pendientes_revision += 1
            continue
        if est_stock not in _CONFIRMED_PURCHASE_STATES:
            # Excluye REVERTIDO y RECHAZADO
            continue

        monto = _strict_finite_float(row["monto_total"])
        monto_val = monto if (monto is not None and monto >= 0.0) else 0.0
        total_confirmadas += monto_val
        cant_confirmadas += 1

        est_conc = str(row["estado_conciliacion"] or "").strip().upper()
        if est_conc == "CONCILIADO":
            conciliadas_caja += monto_val
            cant_conciliadas += 1
        elif est_conc in _PENDING_RECON_STATES:
            pendientes_conciliar_caja += monto_val
            cant_pendientes_conciliar += 1
        elif est_conc == "PAGO_EXTERNO_O_CREDITO":
            pago_externo_o_credito += monto_val
            cant_pago_externo += 1

    return {
        "fecha_inicio": d_start.isoformat(),
        "fecha_fin": d_end.isoformat(),
        "caja_fisica": caja,
        "compras": {
            "total_confirmadas": _round_money(total_confirmadas),
            "cant_confirmadas": cant_confirmadas,
            "conciliadas_caja": _round_money(conciliadas_caja),
            "cant_conciliadas": cant_conciliadas,
            "pendientes_conciliar_caja": _round_money(pendientes_conciliar_caja),
            "cant_pendientes_conciliar": cant_pendientes_conciliar,
            "pago_externo_o_credito": _round_money(pago_externo_o_credito),
            "cant_pago_externo": cant_pago_externo,
            "pendientes_revision": pendientes_revision,
        },
        "nota_contable": (
            "PAGO_EXTERNO_O_CREDITO no modifica la caja física (Ventas - Egresos de caja). "
            "PENDIENTE_OCR y PENDIENTE_CONFIRMAR se excluyen de compras confirmadas."
        ),
        "moneda": cfg.currency,
        "frescura": get_data_freshness(conn, cfg, now=now),
    }


def format_sales_summary_text(data: Dict[str, Any]) -> str:
    """Formatea determinísticamente `/ventas` para Telegram/chat."""
    moneda = str(data.get("moneda") or "PEN")
    sym = "S/" if moneda == "PEN" else moneda
    f_ini = str(data.get("fecha_inicio") or "")
    f_fin = str(data.get("fecha_fin") or f_ini)
    titulo = f"Ventas {f_ini}" if f_ini == f_fin else f"Ventas {f_ini} a {f_fin}"
    pm = data.get("por_metodo_pago") or {}
    frescura = (data.get("frescura") or {}).get("texto") or "Sin eventos registrados aún en caja."
    return "\n".join(
        [
            titulo,
            f"Total: {sym} {float(data.get('total_ventas') or 0.0):.2f} ({int(data.get('cant_ventas') or 0)} venta(s), {float(data.get('unidades_vendidas') or 0.0):g} und)",
            f"Efectivo: {sym} {float(pm.get('EFECTIVO') or 0.0):.2f} | Digital: {sym} {float(pm.get('DIGITAL') or 0.0):.2f} | No visible: {sym} {float(pm.get('NO_VISIBLE') or 0.0):.2f}",
            frescura,
        ]
    )


def format_cash_summary_text(data: Dict[str, Any]) -> str:
    """Formatea determinísticamente `/caja` para Telegram/chat."""
    moneda = str(data.get("moneda") or "PEN")
    sym = "S/" if moneda == "PEN" else moneda
    f_ini = str(data.get("fecha_inicio") or "")
    f_fin = str(data.get("fecha_fin") or f_ini)
    titulo = f"Caja {f_ini}" if f_ini == f_fin else f"Caja {f_ini} a {f_fin}"
    caja = data.get("caja_fisica") or {}
    compras = data.get("compras") or {}
    pm = caja.get("por_metodo_pago") or {}
    frescura = (data.get("frescura") or {}).get("texto") or "Sin eventos registrados aún en caja."
    lines = [
        titulo,
        f"Ventas: {sym} {float(caja.get('total_ventas') or 0.0):.2f} (Efectivo {sym} {float(pm.get('EFECTIVO') or 0.0):.2f} | Digital {sym} {float(pm.get('DIGITAL') or 0.0):.2f})",
        f"Egresos de caja: {sym} {float(caja.get('egresos_caja') or 0.0):.2f}",
        f"Neto caja: {sym} {float(caja.get('neto_caja') or 0.0):.2f} | Neto efectivo: {sym} {float(caja.get('neto_efectivo') or 0.0):.2f}",
        (
            f"Compras confirmadas: {sym} {float(compras.get('total_confirmadas') or 0.0):.2f} "
            f"(Conciliadas {sym} {float(compras.get('conciliadas_caja') or 0.0):.2f} | "
            f"Pago externo {sym} {float(compras.get('pago_externo_o_credito') or 0.0):.2f})"
        ),
    ]
    pend_rev = int(compras.get("pendientes_revision") or 0)
    if pend_rev > 0:
        lines.append(f"Boletas pendientes de revisión (no sumadas): {pend_rev}")
    lines.append(frescura)
    return "\n".join(lines)
