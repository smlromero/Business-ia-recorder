"""Motor determinístico de inventario (Matriz de Eisenhower), anti-spam y micro-verificación.

Cero llamadas a IA, cero imports de Gemini y cero dependencias de red.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
import json
import math
import os
import secrets
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import Phase3Config
from .ledger import append_stock_movement, get_current_stock
from .messaging import (
    ActionButton,
    MessagingAdapter,
    TEMPLATE_Q1_CRITICAL_STOCK,
    TEMPLATE_Q3_STOCK_DIGEST,
    TEMPLATE_STOCK_MICRO_VERIF,
)


MIN_TRIMMED_MEAN_SAMPLES = 5
MIN_AUTO_DEMAND_WINDOW_DAYS = 14
SYSTEM_KEY_Q3_LAST_DIGEST = "q3_ultimo_digest_en"
SYSTEM_KEY_ORDER_SINCE_PREFIX = "pedido_desde:"
ALERT_CHAT_ID_ENV_VARS = ("FASE3_ALERT_CHAT_ID", "TELEGRAM_ADMIN_CHAT_ID")

_QUADRANT_PRIORITY = {"Q1": 1, "Q2": 2, "Q3": 3, "Q4": 4}
_NON_ALERTING_SILENCES = frozenset({"PEDIDO_EN_CAMINO", "POSPUESTO_24H"})


@dataclass(frozen=True)
class DailyDemandStats:
    """Resumen de reconstrucción diaria de demanda dentro de la ventana móvil."""

    dias_historial: int
    dias_validos: int
    dias_excluidos_quiebre: int
    venta_diaria_efectiva: float
    recorte_aplicado: bool


@dataclass(frozen=True)
class ProductEvaluation:
    """Resultado determinístico de evaluar un producto oficial con control de stock."""

    id_producto: str
    nombre_estandar: str
    importancia: str
    stock_actual: float
    modo_calculo: str
    cuadrante_actual: str
    en_lista_compra: bool
    estado_operativo: str
    dias_cobertura_calc: Optional[float]
    venta_diaria_efectiva: float
    dias_validos_demanda: int
    recorte_aplicado: bool
    umbral_urgente: float
    umbral_planificar: float
    cantidad_sugerida: Optional[float]
    piso_seguridad_activo: bool
    q1_alerta_enviada: bool = False
    micro_verif_enviada: bool = False
    reactivado_desde_pedido: bool = False


@dataclass(frozen=True)
class EvaluationReport:
    """Reporte consolidado de una corrida de `evaluate_inventory`."""

    evaluado_en: str
    evaluaciones: List[ProductEvaluation] = field(default_factory=list)
    alertas_q1_enviadas: int = 0
    micro_verif_enviadas: int = 0
    digest_q3_enviado: bool = False
    items_q3_digest: int = 0


@dataclass(frozen=True)
class TokenResolutionResult:
    """Resultado idempotente al resolver un token en `interacciones_pendientes`."""

    token: str
    tipo: str
    status: str  # "OK" | "NOT_FOUND" | "ALREADY_RESOLVED" | "EXPIRED" | "AWAITING_COUNT"
    applied: bool
    id_producto: Optional[str] = None
    movimiento_stock_id: Optional[int] = None
    delta_unidades: Optional[float] = None
    nuevo_stock: Optional[float] = None
    nuevo_cuadrante: Optional[str] = None
    mensaje: str = ""


@dataclass(frozen=True)
class ShoppingListItem:
    """Elemento priorizado para `/compras` (Q1 -> Q2 en ventana -> Q3)."""

    id_producto: str
    nombre_estandar: str
    cuadrante: str
    importancia: str
    modo_calculo: str
    estado_operativo: str
    stock_actual: float
    dias_cobertura_calc: Optional[float]
    cantidad_sugerida: Optional[float]


def resolve_timezone(tz_name: str = "America/Lima") -> tzinfo:
    """Resuelve una zona horaria IANA con respaldo fijo UTC-05:00 para America/Lima."""
    cleaned = str(tz_name or "America/Lima").strip() or "America/Lima"
    try:
        return ZoneInfo(cleaned)
    except ZoneInfoNotFoundError:
        if cleaned == "America/Lima":
            return timezone(timedelta(hours=-5), name="America/Lima")
        raise


def parse_aware_datetime(raw: str, default_tz: tzinfo) -> datetime:
    """Único helper para parsear timestamps ISO/fecha a `datetime` *aware* en `default_tz`."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        raise ValueError("El timestamp no puede estar vacío.")
    if cleaned.endswith(("Z", "z")):
        cleaned = cleaned[:-1] + "+00:00"
    if len(cleaned) == 10 and cleaned[4] == "-" and cleaned[7] == "-":
        dt = datetime.fromisoformat(f"{cleaned}T00:00:00").replace(tzinfo=default_tz)
    else:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
    return dt.astimezone(default_tz)


def normalize_now(now: Optional[datetime], default_tz: tzinfo) -> datetime:
    """Normaliza un reloj inyectado (o actual) a `datetime` *aware* en `default_tz`."""
    if now is None:
        return datetime.now(default_tz)
    if now.tzinfo is None:
        return now.replace(tzinfo=default_tz)
    return now.astimezone(default_tz)


def format_aware_iso(dt: datetime) -> str:
    """Formatea un `datetime` *aware* en ISO-8601 con precisión de segundos."""
    return dt.isoformat(timespec="seconds")


def resolve_alert_chat_id(chat_id: Optional[str] = None) -> Optional[str]:
    """Obtiene el `chat_id` destino por parámetro o variables de entorno (nunca fijo en código)."""
    if chat_id is not None and str(chat_id).strip():
        return str(chat_id).strip()
    for env_name in ALERT_CHAT_ID_ENV_VARS:
        value = os.environ.get(env_name, "").strip()
        if value:
            return value
    return None


def _clean_float(value: float) -> float:
    if abs(value) < 1e-9 or value == 0.0:
        return 0.0
    return round(float(value), 6)


def _get_system_value(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute(
        "SELECT valor FROM estado_sistema WHERE clave = ?;",
        (key,),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return str(row[0])


def _set_system_value(conn: sqlite3.Connection, key: str, value: str, updated_at: str) -> None:
    conn.execute(
        """
        INSERT INTO estado_sistema (clave, valor, actualizado_en)
        VALUES (?, ?, ?)
        ON CONFLICT (clave) DO UPDATE SET
            valor = excluded.valor,
            actualizado_en = excluded.actualizado_en;
        """,
        (key, value, updated_at),
    )


def _delete_system_value(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM estado_sistema WHERE clave = ?;", (key,))


def _order_since_key(id_producto: str) -> str:
    return f"{SYSTEM_KEY_ORDER_SINCE_PREFIX}{id_producto}"


def _generate_opaque_token() -> str:
    return f"tk_{secrets.token_hex(6)}"


def _insert_pending_token(
    conn: sqlite3.Connection,
    *,
    tipo: str,
    payload: Dict[str, Any],
    expira_en: str,
) -> str:
    payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    for _ in range(5):
        token = _generate_opaque_token()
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
    raise RuntimeError("No se pudo generar un token único para interacciones_pendientes.")


def compute_trimmed_daily_demand(samples: Sequence[float]) -> Tuple[float, bool]:
    """Calcula la media recortada descartando 1 extremo alto y 1 bajo si hay >= 5 muestras."""
    n = len(samples)
    if n == 0:
        return 0.0, False
    ordered = sorted(float(x) for x in samples)
    if n >= MIN_TRIMMED_MEAN_SAMPLES:
        trimmed = ordered[1:-1]
        return _clean_float(sum(trimmed) / len(trimmed)), True
    return _clean_float(sum(ordered) / n), False


def _reconstruct_daily_demand(
    movements: Sequence[sqlite3.Row],
    *,
    fecha_inicio_stock: Optional[str],
    now_local: datetime,
    tz: tzinfo,
    min_dias_historial_auto: int,
    ventana_demanda_dias: int,
) -> DailyDemandStats:
    if not fecha_inicio_stock or not str(fecha_inicio_stock).strip():
        return DailyDemandStats(
            dias_historial=0,
            dias_validos=0,
            dias_excluidos_quiebre=0,
            venta_diaria_efectiva=0.0,
            recorte_aplicado=False,
        )

    hoy_local = now_local.date()
    inicio_date = parse_aware_datetime(fecha_inicio_stock, tz).date()
    dias_historial = (hoy_local - inicio_date).days
    if dias_historial < min_dias_historial_auto:
        return DailyDemandStats(
            dias_historial=max(0, dias_historial),
            dias_validos=0,
            dias_excluidos_quiebre=0,
            venta_diaria_efectiva=0.0,
            recorte_aplicado=False,
        )

    window_days = max(MIN_AUTO_DEMAND_WINDOW_DAYS, int(ventana_demanda_dias))
    d_start = max(inicio_date, hoy_local - timedelta(days=window_days))
    d_end = hoy_local - timedelta(days=1)
    if d_start > d_end:
        return DailyDemandStats(
            dias_historial=dias_historial,
            dias_validos=0,
            dias_excluidos_quiebre=0,
            venta_diaria_efectiva=0.0,
            recorte_aplicado=False,
        )

    saldo_previo = 0.0
    delta_por_dia: Dict[date, float] = defaultdict(float)
    ventas_por_dia: Dict[date, float] = defaultdict(float)

    for row in movements:
        mov_dt = parse_aware_datetime(str(row["creado_en"]), tz)
        mov_date = mov_dt.date()
        delta = float(row["delta_unidades"] or 0.0)
        tipo = str(row["tipo"] or "").strip().upper()
        if mov_date < d_start:
            saldo_previo += delta
        elif mov_date <= d_end:
            delta_por_dia[mov_date] += delta
            if tipo == "VENTA_IA" and delta < 0.0:
                ventas_por_dia[mov_date] += -delta

    saldo_acum = _clean_float(saldo_previo)
    muestras: List[float] = []
    dias_excluidos_quiebre = 0

    current_day = d_start
    while current_day <= d_end:
        saldo_acum = _clean_float(saldo_acum + delta_por_dia.get(current_day, 0.0))
        if saldo_acum > 0.0:
            muestras.append(_clean_float(ventas_por_dia.get(current_day, 0.0)))
        else:
            dias_excluidos_quiebre += 1
        current_day += timedelta(days=1)

    venta_diaria_efectiva, recorte_aplicado = compute_trimmed_daily_demand(muestras)
    return DailyDemandStats(
        dias_historial=dias_historial,
        dias_validos=len(muestras),
        dias_excluidos_quiebre=dias_excluidos_quiebre,
        venta_diaria_efectiva=venta_diaria_efectiva,
        recorte_aplicado=recorte_aplicado,
    )


def classify_eisenhower(
    *,
    importancia: str,
    stock_actual: float,
    modo_calculo: str,
    dias_cobertura: Optional[float],
    stock_minimo_manual: float,
    stock_alerta_manual: float,
    lead_time_dias: float,
    margen_seguridad_dias: float,
    ventana_pedido_dias: float,
) -> Tuple[str, bool, bool]:
    """Clasifica `(cuadrante, en_lista_compra, piso_seguridad_activo)` de forma determinística."""
    imp = str(importancia or "BAJA").strip().upper()
    umbral_urgente = float(lead_time_dias) + float(margen_seguridad_dias)
    umbral_planificar = umbral_urgente + float(ventana_pedido_dias)
    piso_seguridad = (stock_actual <= float(stock_minimo_manual)) or (stock_actual <= 0.0)

    if modo_calculo == "AUTO" and dias_cobertura is not None:
        if imp == "ALTA":
            if piso_seguridad or dias_cobertura <= umbral_urgente:
                return "Q1", True, piso_seguridad
            if dias_cobertura <= umbral_planificar:
                return "Q2", True, False
            return "Q2", False, False
        if piso_seguridad or dias_cobertura <= umbral_urgente:
            return "Q3", True, piso_seguridad
        return "Q4", False, False

    # Modo MANUAL (arranque en frío o demanda efectiva 0)
    if imp == "ALTA":
        if piso_seguridad:
            return "Q1", True, True
        if stock_actual <= float(stock_alerta_manual):
            return "Q2", True, False
        return "Q2", False, False
    if piso_seguridad:
        return "Q3", True, True
    return "Q4", False, False


def _upsert_alert_state(
    conn: sqlite3.Connection,
    *,
    id_producto: str,
    cuadrante_actual: str,
    en_lista_compra: bool,
    modo_calculo: str,
    dias_cobertura_calc: Optional[float],
    estado_operativo: str,
    ultima_alerta_en: Optional[str],
    silenciado_hasta: Optional[str],
    stock_en_ultima_alerta: Optional[float],
    ultima_micro_verif_en: Optional[str],
) -> None:
    conn.execute(
        """
        INSERT INTO estado_alertas (
            id_producto, cuadrante_actual, en_lista_compra, modo_calculo,
            dias_cobertura_calc, estado_operativo, ultima_alerta_en,
            silenciado_hasta, stock_en_ultima_alerta, ultima_micro_verif_en
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (id_producto) DO UPDATE SET
            cuadrante_actual = excluded.cuadrante_actual,
            en_lista_compra = excluded.en_lista_compra,
            modo_calculo = excluded.modo_calculo,
            dias_cobertura_calc = excluded.dias_cobertura_calc,
            estado_operativo = excluded.estado_operativo,
            ultima_alerta_en = excluded.ultima_alerta_en,
            silenciado_hasta = excluded.silenciado_hasta,
            stock_en_ultima_alerta = excluded.stock_en_ultima_alerta,
            ultima_micro_verif_en = excluded.ultima_micro_verif_en;
        """,
        (
            id_producto,
            cuadrante_actual,
            1 if en_lista_compra else 0,
            modo_calculo,
            dias_cobertura_calc,
            estado_operativo,
            ultima_alerta_en,
            silenciado_hasta,
            stock_en_ultima_alerta,
            ultima_micro_verif_en,
        ),
    )


def _is_q3_digest_due(
    *,
    now_local: datetime,
    digest_hora: str,
    cadencia_horas: int,
    ultimo_digest_raw: Optional[str],
    tz: tzinfo,
) -> bool:
    if now_local.strftime("%H:%M") < digest_hora:
        return False
    if not ultimo_digest_raw:
        return True
    ultimo_dt = parse_aware_datetime(ultimo_digest_raw, tz)
    if now_local < ultimo_dt:
        return False
    if cadencia_horas % 24 == 0:
        dias_req = cadencia_horas // 24
        return (now_local.date() - ultimo_dt.date()).days >= dias_req
    return (now_local - ultimo_dt) >= timedelta(hours=cadencia_horas)


def _resolve_order_since(
    conn: sqlite3.Connection,
    *,
    id_producto: str,
    lead_time_dias: float,
    silenciado_hasta_raw: Optional[str],
    ultima_alerta_en_raw: Optional[str],
    tz: tzinfo,
) -> Optional[datetime]:
    stored = _get_system_value(conn, _order_since_key(id_producto))
    if stored:
        return parse_aware_datetime(stored, tz)
    if silenciado_hasta_raw:
        return parse_aware_datetime(silenciado_hasta_raw, tz) - timedelta(days=float(lead_time_dias) + 1.0)
    if ultima_alerta_en_raw:
        return parse_aware_datetime(ultima_alerta_en_raw, tz)
    return None


def _cleanup_unspent_tokens(conn: sqlite3.Connection, tokens: Sequence[str]) -> None:
    """Elimina tokens huérfanos solo si no fueron resueltos concurrentemente."""
    clean = [t for t in tokens if t]
    if not clean:
        return
    placeholders = ", ".join("?" for _ in clean)
    with conn:
        conn.execute(
            f"DELETE FROM interacciones_pendientes WHERE token IN ({placeholders}) AND resuelto = 0;",
            tuple(clean),
        )


def _send_q1_alert_tx(
    conn: sqlite3.Connection,
    *,
    adapter: MessagingAdapter,
    chat_id: str,
    token_ttl_horas: int,
    now_local: datetime,
    now_iso: str,
    evaluation: ProductEvaluation,
) -> None:
    expira_en = format_aware_iso(now_local + timedelta(hours=token_ttl_horas))
    # Paso A: confirmar tokens y estado previo en SQLite antes de salir a red.
    with conn:
        tok_pedido = _insert_pending_token(
            conn,
            tipo="PEDIDO_EN_CAMINO",
            payload={"id_producto": evaluation.id_producto},
            expira_en=expira_en,
        )
        tok_corregir = _insert_pending_token(
            conn,
            tipo="CORREGIR_STOCK",
            payload={
                "id_producto": evaluation.id_producto,
                "origen": "alerta_q1",
                "stock_calculado": evaluation.stock_actual,
            },
            expira_en=expira_en,
        )
        tok_posponer = _insert_pending_token(
            conn,
            tipo="POSPONER_ALERTA",
            payload={"id_producto": evaluation.id_producto},
            expira_en=expira_en,
        )
    if conn.in_transaction:
        conn.commit()

    actions = [
        ActionButton(id_token=tok_pedido, label="Ya lo pedi"),
        ActionButton(id_token=tok_corregir, label="Corregir stock"),
        ActionButton(id_token=tok_posponer, label="Posponer 24h"),
    ]
    params = {
        "id_producto": evaluation.id_producto,
        "producto": evaluation.nombre_estandar,
        "stock_actual": evaluation.stock_actual,
        "modo_calculo": evaluation.modo_calculo,
        "dias_cobertura": evaluation.dias_cobertura_calc,
        "cantidad_sugerida": evaluation.cantidad_sugerida,
        "cuadrante": evaluation.cuadrante_actual,
    }
    created_tokens = (tok_pedido, tok_corregir, tok_posponer)

    # Paso B: HTTP externo sin sostener SAVEPOINT ni transacción de escritura abierta.
    try:
        adapter.send_template(chat_id, TEMPLATE_Q1_CRITICAL_STOCK, params, actions=actions)
    except Exception:
        _cleanup_unspent_tokens(conn, created_tokens)
        raise

    # Paso C: confirmar cooldown únicamente tras envío efectivo.
    with conn:
        conn.execute(
            """
            UPDATE estado_alertas
            SET estado_operativo = 'ALERTADO',
                ultima_alerta_en = ?,
                stock_en_ultima_alerta = ?
            WHERE id_producto = ?;
            """,
            (now_iso, evaluation.stock_actual, evaluation.id_producto),
        )


def _send_micro_verif_tx(
    conn: sqlite3.Connection,
    *,
    adapter: MessagingAdapter,
    chat_id: str,
    token_ttl_horas: int,
    now_local: datetime,
    now_iso: str,
    evaluation: ProductEvaluation,
) -> None:
    expira_en = format_aware_iso(now_local + timedelta(hours=token_ttl_horas))
    # Paso A: confirmar tokens y estado previo en SQLite antes de salir a red.
    with conn:
        tok_si = _insert_pending_token(
            conn,
            tipo="MICRO_VERIF",
            payload={"id_producto": evaluation.id_producto},
            expira_en=expira_en,
        )
        tok_corregir = _insert_pending_token(
            conn,
            tipo="CORREGIR_STOCK",
            payload={
                "id_producto": evaluation.id_producto,
                "origen": "micro_verif",
                "stock_calculado": evaluation.stock_actual,
            },
            expira_en=expira_en,
        )
    if conn.in_transaction:
        conn.commit()

    actions = [
        ActionButton(id_token=tok_si, label="Si"),
        ActionButton(id_token=tok_corregir, label="Corregir"),
    ]
    params = {
        "id_producto": evaluation.id_producto,
        "producto": evaluation.nombre_estandar,
        "stock_actual": evaluation.stock_actual,
        "modo_calculo": evaluation.modo_calculo,
        "dias_cobertura": evaluation.dias_cobertura_calc,
    }
    created_tokens = (tok_si, tok_corregir)

    # Paso B: HTTP externo sin sostener SAVEPOINT ni transacción de escritura abierta.
    try:
        adapter.send_template(chat_id, TEMPLATE_STOCK_MICRO_VERIF, params, actions=actions)
    except Exception:
        _cleanup_unspent_tokens(conn, created_tokens)
        raise

    # Paso C: confirmar cooldown únicamente tras envío efectivo.
    with conn:
        conn.execute(
            """
            UPDATE estado_alertas
            SET ultima_micro_verif_en = ?
            WHERE id_producto = ?;
            """,
            (now_iso, evaluation.id_producto),
        )


def _send_q3_digest_tx(
    conn: sqlite3.Connection,
    *,
    adapter: MessagingAdapter,
    chat_id: str,
    now_iso: str,
    q3_items: Sequence[ProductEvaluation],
) -> None:
    params = {
        "fecha": now_iso[:10],
        "total_items": len(q3_items),
        "items": [
            {
                "id_producto": item.id_producto,
                "producto": item.nombre_estandar,
                "stock_actual": item.stock_actual,
                "modo_calculo": item.modo_calculo,
                "dias_cobertura": item.dias_cobertura_calc,
                "cantidad_sugerida": item.cantidad_sugerida,
            }
            for item in q3_items
        ],
    }
    if conn.in_transaction:
        conn.commit()
    adapter.send_template(chat_id, TEMPLATE_Q3_STOCK_DIGEST, params, actions=None)
    with conn:
        _set_system_value(conn, SYSTEM_KEY_Q3_LAST_DIGEST, now_iso, now_iso)


def evaluate_inventory(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    *,
    adapter: Optional[MessagingAdapter] = None,
    chat_id: Optional[str] = None,
    now: Optional[datetime] = None,
    only_product_id: Optional[str] = None,
    send_q3_digest: bool = True,
) -> EvaluationReport:
    """Evalúa el stock de productos `OFICIAL` con `controla_stock = 1` y dispara alertas según política."""
    tz = resolve_timezone(cfg.timezone)
    now_local = normalize_now(now, tz)
    now_iso = format_aware_iso(now_local)
    effective_chat_id = resolve_alert_chat_id(chat_id)
    can_send = adapter is not None and effective_chat_id is not None

    if only_product_id:
        product_rows = conn.execute(
            """
            SELECT *
            FROM productos
            WHERE estado = 'OFICIAL' AND controla_stock = 1 AND id_producto = ?
            ORDER BY id_producto;
            """,
            (only_product_id,),
        ).fetchall()
    else:
        product_rows = conn.execute(
            """
            SELECT *
            FROM productos
            WHERE estado = 'OFICIAL' AND controla_stock = 1
            ORDER BY id_producto;
            """
        ).fetchall()

    evaluaciones: List[ProductEvaluation] = []
    q3_candidates: List[ProductEvaluation] = []
    alertas_q1_enviadas = 0
    micro_verif_enviadas = 0
    cooldown_alerta = timedelta(hours=cfg.stock.alert_cooldown_horas)
    cooldown_micro = timedelta(days=cfg.stock.micro_verif_cooldown_dias)

    for prod in product_rows:
        id_producto = str(prod["id_producto"])
        nombre_estandar = str(prod["nombre_estandar"])
        importancia = str(prod["importancia"] or "BAJA").strip().upper()
        lead_time_dias = float(prod["lead_time_dias"] or 0.0)
        margen_seguridad_dias = float(prod["margen_seguridad_dias"] or 0.0)
        ventana_pedido_dias = float(prod["ventana_pedido_dias"] or 0.0)
        stock_minimo_manual = float(prod["stock_minimo_manual"] or 0.0)
        stock_alerta_manual = float(prod["stock_alerta_manual"] or 0.0)
        stock_objetivo = float(prod["stock_objetivo"]) if prod["stock_objetivo"] is not None else None
        fecha_inicio_stock = str(prod["fecha_inicio_stock"]).strip() if prod["fecha_inicio_stock"] else None
        ultima_verif_fisica = (
            str(prod["ultima_verificacion_fisica"]).strip()
            if prod["ultima_verificacion_fisica"]
            else None
        )

        umbral_urgente = lead_time_dias + margen_seguridad_dias
        umbral_planificar = umbral_urgente + ventana_pedido_dias
        stock_actual = _clean_float(get_current_stock(conn, id_producto))

        movements = conn.execute(
            """
            SELECT tipo, delta_unidades, creado_en
            FROM movimientos_stock
            WHERE id_producto = ?
            ORDER BY id ASC;
            """,
            (id_producto,),
        ).fetchall()

        demand_stats = _reconstruct_daily_demand(
            movements,
            fecha_inicio_stock=fecha_inicio_stock,
            now_local=now_local,
            tz=tz,
            min_dias_historial_auto=cfg.stock.min_dias_historial_auto,
            ventana_demanda_dias=cfg.stock.ventana_demanda_dias,
        )

        if demand_stats.venta_diaria_efectiva > 0.0:
            modo_calculo = "AUTO"
            dias_cobertura: Optional[float] = _clean_float(
                stock_actual / demand_stats.venta_diaria_efectiva
            )
        else:
            modo_calculo = "MANUAL"
            dias_cobertura = None

        cuadrante, en_lista_compra, piso_seguridad = classify_eisenhower(
            importancia=importancia,
            stock_actual=stock_actual,
            modo_calculo=modo_calculo,
            dias_cobertura=dias_cobertura,
            stock_minimo_manual=stock_minimo_manual,
            stock_alerta_manual=stock_alerta_manual,
            lead_time_dias=lead_time_dias,
            margen_seguridad_dias=margen_seguridad_dias,
            ventana_pedido_dias=ventana_pedido_dias,
        )
        cantidad_sugerida = (
            max(0.0, _clean_float(stock_objetivo - stock_actual))
            if stock_objetivo is not None
            else None
        )

        prev_row = conn.execute(
            """
            SELECT cuadrante_actual, estado_operativo, ultima_alerta_en,
                   silenciado_hasta, stock_en_ultima_alerta, ultima_micro_verif_en
            FROM estado_alertas
            WHERE id_producto = ?;
            """,
            (id_producto,),
        ).fetchone()

        if prev_row is not None:
            prev_estado = str(prev_row["estado_operativo"] or "NORMAL")
            ultima_alerta_raw = str(prev_row["ultima_alerta_en"]).strip() if prev_row["ultima_alerta_en"] else None
            silenciado_hasta_raw = str(prev_row["silenciado_hasta"]).strip() if prev_row["silenciado_hasta"] else None
            stock_en_ultima_alerta = (
                float(prev_row["stock_en_ultima_alerta"])
                if prev_row["stock_en_ultima_alerta"] is not None
                else None
            )
            ultima_micro_raw = (
                str(prev_row["ultima_micro_verif_en"]).strip()
                if prev_row["ultima_micro_verif_en"]
                else None
            )
        else:
            prev_estado = "NORMAL"
            ultima_alerta_raw = None
            silenciado_hasta_raw = None
            stock_en_ultima_alerta = None
            ultima_micro_raw = None

        estado_operativo = prev_estado
        borrar_clave_pedido = False
        reactivado_desde_pedido = False

        if prev_estado == "PEDIDO_EN_CAMINO":
            pedido_desde_dt = _resolve_order_since(
                conn,
                id_producto=id_producto,
                lead_time_dias=lead_time_dias,
                silenciado_hasta_raw=silenciado_hasta_raw,
                ultima_alerta_en_raw=ultima_alerta_raw,
                tz=tz,
            )
            ingreso_posterior = pedido_desde_dt is not None and any(
                str(m["tipo"] or "").strip().upper() == "INGRESO_COMPRA"
                and parse_aware_datetime(str(m["creado_en"]), tz) > pedido_desde_dt
                for m in movements
            )
            plazo_vencido = (silenciado_hasta_raw is None) or (
                now_local >= parse_aware_datetime(silenciado_hasta_raw, tz)
            )
            if ingreso_posterior or plazo_vencido or cuadrante in ("Q2", "Q4"):
                estado_operativo = "NORMAL"
                silenciado_hasta_raw = None
                borrar_clave_pedido = True
                reactivado_desde_pedido = ingreso_posterior or plazo_vencido
                if cuadrante == "Q1":
                    # Al salir de PEDIDO_EN_CAMINO y seguir en Q1, avisar de inmediato.
                    ultima_alerta_raw = None
                    stock_en_ultima_alerta = None

        elif prev_estado == "POSPUESTO_24H":
            plazo_vencido = (silenciado_hasta_raw is None) or (
                now_local >= parse_aware_datetime(silenciado_hasta_raw, tz)
            )
            if plazo_vencido or cuadrante in ("Q2", "Q4"):
                estado_operativo = "NORMAL"
                silenciado_hasta_raw = None
                if plazo_vencido and cuadrante == "Q1":
                    ultima_alerta_raw = None

        if cuadrante in ("Q2", "Q4"):
            estado_operativo = "NORMAL"
            silenciado_hasta_raw = None
            borrar_clave_pedido = True

        with conn:
            _upsert_alert_state(
                conn,
                id_producto=id_producto,
                cuadrante_actual=cuadrante,
                en_lista_compra=en_lista_compra,
                modo_calculo=modo_calculo,
                dias_cobertura_calc=dias_cobertura,
                estado_operativo=estado_operativo,
                ultima_alerta_en=ultima_alerta_raw,
                silenciado_hasta=silenciado_hasta_raw,
                stock_en_ultima_alerta=stock_en_ultima_alerta,
                ultima_micro_verif_en=ultima_micro_raw,
            )
            if borrar_clave_pedido:
                _delete_system_value(conn, _order_since_key(id_producto))

        ev = ProductEvaluation(
            id_producto=id_producto,
            nombre_estandar=nombre_estandar,
            importancia=importancia,
            stock_actual=stock_actual,
            modo_calculo=modo_calculo,
            cuadrante_actual=cuadrante,
            en_lista_compra=en_lista_compra,
            estado_operativo=estado_operativo,
            dias_cobertura_calc=dias_cobertura,
            venta_diaria_efectiva=demand_stats.venta_diaria_efectiva,
            dias_validos_demanda=demand_stats.dias_validos,
            recorte_aplicado=demand_stats.recorte_aplicado,
            umbral_urgente=umbral_urgente,
            umbral_planificar=umbral_planificar,
            cantidad_sugerida=cantidad_sugerida,
            piso_seguridad_activo=piso_seguridad,
            reactivado_desde_pedido=reactivado_desde_pedido,
        )

        q1_sent = False
        micro_sent = False

        if can_send and adapter is not None and effective_chat_id is not None:
            if cuadrante == "Q1" and estado_operativo not in _NON_ALERTING_SILENCES:
                quiebre_nuevo = (
                    stock_en_ultima_alerta is not None
                    and stock_en_ultima_alerta > 0.0
                    and stock_actual <= 0.0
                )
                sin_alerta_previa = ultima_alerta_raw is None
                cooldown_cumplido = (
                    not sin_alerta_previa
                    and (now_local - parse_aware_datetime(ultima_alerta_raw, tz)) >= cooldown_alerta
                )
                if sin_alerta_previa or cooldown_cumplido or quiebre_nuevo:
                    _send_q1_alert_tx(
                        conn,
                        adapter=adapter,
                        chat_id=effective_chat_id,
                        token_ttl_horas=cfg.stock.token_ttl_horas,
                        now_local=now_local,
                        now_iso=now_iso,
                        evaluation=ev,
                    )
                    q1_sent = True
                    alertas_q1_enviadas += 1
                    estado_operativo = "ALERTADO"

            elif (
                importancia == "ALTA"
                and cuadrante == "Q2"
                and estado_operativo not in _NON_ALERTING_SILENCES
            ):
                if modo_calculo == "AUTO" and dias_cobertura is not None:
                    cerca_del_borde = dias_cobertura <= (
                        umbral_urgente + cfg.stock.micro_verif_margen_dias
                    )
                else:
                    cerca_del_borde = stock_actual <= (
                        max(0.0, stock_minimo_manual) + cfg.stock.micro_verif_margen_unidades
                    )

                if cerca_del_borde:
                    verif_ok = (ultima_verif_fisica is None) or (
                        (now_local - parse_aware_datetime(ultima_verif_fisica, tz)) >= cooldown_micro
                    )
                    micro_ok = (ultima_micro_raw is None) or (
                        (now_local - parse_aware_datetime(ultima_micro_raw, tz)) >= cooldown_micro
                    )
                    if verif_ok and micro_ok:
                        _send_micro_verif_tx(
                            conn,
                            adapter=adapter,
                            chat_id=effective_chat_id,
                            token_ttl_horas=cfg.stock.token_ttl_horas,
                            now_local=now_local,
                            now_iso=now_iso,
                            evaluation=ev,
                        )
                        micro_sent = True
                        micro_verif_enviadas += 1

        final_ev = ProductEvaluation(
            id_producto=ev.id_producto,
            nombre_estandar=ev.nombre_estandar,
            importancia=ev.importancia,
            stock_actual=ev.stock_actual,
            modo_calculo=ev.modo_calculo,
            cuadrante_actual=ev.cuadrante_actual,
            en_lista_compra=ev.en_lista_compra,
            estado_operativo=estado_operativo,
            dias_cobertura_calc=ev.dias_cobertura_calc,
            venta_diaria_efectiva=ev.venta_diaria_efectiva,
            dias_validos_demanda=ev.dias_validos_demanda,
            recorte_aplicado=ev.recorte_aplicado,
            umbral_urgente=ev.umbral_urgente,
            umbral_planificar=ev.umbral_planificar,
            cantidad_sugerida=ev.cantidad_sugerida,
            piso_seguridad_activo=ev.piso_seguridad_activo,
            q1_alerta_enviada=q1_sent,
            micro_verif_enviada=micro_sent,
            reactivado_desde_pedido=reactivado_desde_pedido,
        )
        evaluaciones.append(final_ev)
        if cuadrante == "Q3" and estado_operativo not in _NON_ALERTING_SILENCES:
            q3_candidates.append(final_ev)

    digest_q3_enviado = False
    if (
        send_q3_digest
        and only_product_id is None
        and can_send
        and adapter is not None
        and effective_chat_id is not None
        and q3_candidates
    ):
        ultimo_digest_raw = _get_system_value(conn, SYSTEM_KEY_Q3_LAST_DIGEST)
        if _is_q3_digest_due(
            now_local=now_local,
            digest_hora=cfg.stock.q3_digest_hora,
            cadencia_horas=cfg.stock.q3_digest_cadencia_horas,
            ultimo_digest_raw=ultimo_digest_raw,
            tz=tz,
        ):
            _send_q3_digest_tx(
                conn,
                adapter=adapter,
                chat_id=effective_chat_id,
                now_iso=now_iso,
                q3_items=q3_candidates,
            )
            digest_q3_enviado = True

    return EvaluationReport(
        evaluado_en=now_iso,
        evaluaciones=evaluaciones,
        alertas_q1_enviadas=alertas_q1_enviadas,
        micro_verif_enviadas=micro_verif_enviadas,
        digest_q3_enviado=digest_q3_enviado,
        items_q3_digest=len(q3_candidates) if digest_q3_enviado else 0,
    )


def _validate_physical_count(raw_count: Any) -> float:
    if isinstance(raw_count, bool):
        raise ValueError("conteo_real debe ser un número válido, no booleano.")
    try:
        value = float(raw_count)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"conteo_real inválido: {raw_count!r}") from exc
    if not math.isfinite(value):
        raise ValueError("conteo_real debe ser un número finito (no NaN ni infinito).")
    if value < 0.0:
        raise ValueError("conteo_real no puede ser negativo.")
    return _clean_float(value)


def resolve_interaction_token(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    token: str,
    *,
    conteo_real: Optional[float] = None,
    usuario_id: Optional[str] = None,
    adapter: Optional[MessagingAdapter] = None,
    chat_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> TokenResolutionResult:
    """Resuelve de forma atómica e idempotente un token corto en `interacciones_pendientes`."""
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
        return TokenResolutionResult(
            token=token_clean,
            tipo="",
            status="NOT_FOUND",
            applied=False,
            mensaje="Token no encontrado.",
        )

    tipo = str(row["tipo"])
    payload = json.loads(str(row["payload_json"] or "{}"))
    id_producto = str(payload.get("id_producto") or "").strip() or None

    if int(row["resuelto"]) == 1:
        return TokenResolutionResult(
            token=token_clean,
            tipo=tipo,
            status="ALREADY_RESOLVED",
            applied=False,
            id_producto=id_producto,
            mensaje="Esta acción ya fue procesada previamente.",
        )

    if now_local > parse_aware_datetime(str(row["expira_en"]), tz):
        return TokenResolutionResult(
            token=token_clean,
            tipo=tipo,
            status="EXPIRED",
            applied=False,
            id_producto=id_producto,
            mensaje="Esta acción expiró.",
        )

    if tipo not in ("PEDIDO_EN_CAMINO", "POSPONER_ALERTA", "MICRO_VERIF", "CORREGIR_STOCK"):
        raise ValueError(f"Tipo de interacción no manejado por stock_engine: {tipo!r}")

    if not id_producto:
        raise ValueError(f"El token '{token_clean}' no incluye 'id_producto' en payload_json.")

    count_value: Optional[float] = None
    if tipo == "CORREGIR_STOCK":
        if conteo_real is None:
            return TokenResolutionResult(
                token=token_clean,
                tipo=tipo,
                status="AWAITING_COUNT",
                applied=False,
                id_producto=id_producto,
                mensaje="Ingresa el conteo físico real (unidades).",
            )
        count_value = _validate_physical_count(conteo_real)

    if tipo in ("PEDIDO_EN_CAMINO", "POSPONER_ALERTA"):
        exists_alert = conn.execute(
            "SELECT 1 FROM estado_alertas WHERE id_producto = ?;",
            (id_producto,),
        ).fetchone()
        if exists_alert is None:
            evaluate_inventory(
                conn,
                cfg,
                adapter=None,
                chat_id=None,
                now=now_local,
                only_product_id=id_producto,
                send_q3_digest=False,
            )

    mov_id: Optional[int] = None
    delta_unidades: Optional[float] = None

    with conn:
        cur = conn.execute(
            "UPDATE interacciones_pendientes SET resuelto = 1 WHERE token = ? AND resuelto = 0;",
            (token_clean,),
        )
        if cur.rowcount != 1:
            return TokenResolutionResult(
                token=token_clean,
                tipo=tipo,
                status="ALREADY_RESOLVED",
                applied=False,
                id_producto=id_producto,
                mensaje="Esta acción ya fue procesada previamente.",
            )

        if tipo == "PEDIDO_EN_CAMINO":
            prod = conn.execute(
                "SELECT lead_time_dias FROM productos WHERE id_producto = ?;",
                (id_producto,),
            ).fetchone()
            lead_time_dias = float(prod["lead_time_dias"] or 0.0) if prod is not None else 1.0
            silenciado_iso = format_aware_iso(now_local + timedelta(days=lead_time_dias + 1.0))
            conn.execute(
                """
                UPDATE estado_alertas
                SET estado_operativo = 'PEDIDO_EN_CAMINO',
                    silenciado_hasta = ?
                WHERE id_producto = ?;
                """,
                (silenciado_iso, id_producto),
            )
            _set_system_value(conn, _order_since_key(id_producto), now_iso, now_iso)
            mensaje = f"Producto marcado como pedido en camino hasta {silenciado_iso}."

        elif tipo == "POSPONER_ALERTA":
            silenciado_iso = format_aware_iso(now_local + timedelta(hours=24))
            conn.execute(
                """
                UPDATE estado_alertas
                SET estado_operativo = 'POSPUESTO_24H',
                    silenciado_hasta = ?
                WHERE id_producto = ?;
                """,
                (silenciado_iso, id_producto),
            )
            mensaje = f"Alerta pospuesta 24 h hasta {silenciado_iso}."

        elif tipo == "MICRO_VERIF":
            conn.execute(
                "UPDATE productos SET ultima_verificacion_fisica = ? WHERE id_producto = ?;",
                (now_iso, id_producto),
            )
            mensaje = "Stock confirmado mediante micro-verificación."

        else:  # CORREGIR_STOCK
            assert count_value is not None
            stock_previo = _clean_float(get_current_stock(conn, id_producto))
            delta_unidades = _clean_float(count_value - stock_previo)
            if delta_unidades != 0.0:
                ref_tipo = "micro_verif" if payload.get("origen") == "micro_verif" else "chat_cmd"
                mov_id = append_stock_movement(
                    conn,
                    id_producto=id_producto,
                    tipo="AJUSTE_CONTEO",
                    delta_unidades=delta_unidades,
                    referencia_tipo=ref_tipo,
                    referencia_id=token_clean,
                    usuario_id=usuario_id,
                    nota="Ajuste por conteo físico confirmado en chat",
                    creado_en=now_iso,
                )
            conn.execute(
                "UPDATE productos SET ultima_verificacion_fisica = ? WHERE id_producto = ?;",
                (now_iso, id_producto),
            )
            mensaje = (
                "Conteo verificado sin diferencias."
                if delta_unidades == 0.0
                else f"Stock ajustado en {delta_unidades:+.2f} unidades."
            )

    if tipo == "CORREGIR_STOCK":
        recalc = evaluate_inventory(
            conn,
            cfg,
            adapter=adapter,
            chat_id=chat_id,
            now=now_local,
            only_product_id=id_producto,
            send_q3_digest=False,
        )
        ev = recalc.evaluaciones[0] if recalc.evaluaciones else None
        return TokenResolutionResult(
            token=token_clean,
            tipo=tipo,
            status="OK",
            applied=True,
            id_producto=id_producto,
            movimiento_stock_id=mov_id,
            delta_unidades=delta_unidades,
            nuevo_stock=ev.stock_actual if ev is not None else count_value,
            nuevo_cuadrante=ev.cuadrante_actual if ev is not None else None,
            mensaje=mensaje,
        )

    return TokenResolutionResult(
        token=token_clean,
        tipo=tipo,
        status="OK",
        applied=True,
        id_producto=id_producto,
        mensaje=mensaje,
    )


def get_shopping_list(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    *,
    now: Optional[datetime] = None,
) -> List[ShoppingListItem]:
    """Devuelve la lista de compras consolidada ordenada `Q1 -> Q2 (en ventana) -> Q3`."""
    report = evaluate_inventory(
        conn,
        cfg,
        adapter=None,
        chat_id=None,
        now=now,
        send_q3_digest=False,
    )
    items = [
        ShoppingListItem(
            id_producto=ev.id_producto,
            nombre_estandar=ev.nombre_estandar,
            cuadrante=ev.cuadrante_actual,
            importancia=ev.importancia,
            modo_calculo=ev.modo_calculo,
            estado_operativo=ev.estado_operativo,
            stock_actual=ev.stock_actual,
            dias_cobertura_calc=ev.dias_cobertura_calc,
            cantidad_sugerida=ev.cantidad_sugerida,
        )
        for ev in report.evaluaciones
        if ev.en_lista_compra
    ]
    items.sort(
        key=lambda item: (
            _QUADRANT_PRIORITY.get(item.cuadrante, 99),
            1 if item.estado_operativo == "PEDIDO_EN_CAMINO" else 0,
            -1.0 if item.dias_cobertura_calc is None else item.dias_cobertura_calc,
            item.stock_actual,
            item.id_producto,
        )
    )
    return items
