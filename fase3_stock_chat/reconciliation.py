"""Conciliación móvil de 24 h entre boletas confirmadas y eventos `EGRESO_CAJA`."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
import json
import secrets
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .config import Phase3Config
from .messaging import (
    ActionButton,
    MessagingAdapter,
    TEMPLATE_AMBIGUOUS_RECONCILIATION,
)
from .stock_engine import (
    format_aware_iso,
    normalize_now,
    parse_aware_datetime,
    resolve_alert_chat_id,
    resolve_timezone,
)


_CONFIRMED_RECEIPT_STATES = ("AUTO_CONFIRMADO", "CONFIRMADO_MANUAL")
_EXACT_MATCH_EPS = 0.005


@dataclass(frozen=True)
class ReconciliationOutcome:
    """Resultado de intentar conciliar una boleta confirmada contra `EGRESO_CAJA`."""

    comprobante_id: int
    estado_conciliacion: str
    egreso_evento_id: Optional[int] = None
    candidatos: int = 0
    notificado: bool = False
    mensaje: str = ""


@dataclass(frozen=True)
class ReconciliationSweepReport:
    """Resumen consolidado de un barrido `reconcile_pending_receipts`."""

    evaluado_en: str
    conciliados: int = 0
    ambiguos: int = 0
    expirados_externo: int = 0
    en_espera: int = 0
    detalles: List[ReconciliationOutcome] = field(default_factory=list)


@dataclass(frozen=True)
class AmbiguousResolutionResult:
    """Resultado atómico al resolver un botón `ELEGIR_EGRESO`."""

    token: str
    status: str  # "OK" | "NOT_FOUND" | "ALREADY_RESOLVED" | "EXPIRED" | "CONFLICT"
    applied: bool
    comprobante_id: Optional[int] = None
    egreso_evento_id: Optional[int] = None
    estado_conciliacion: Optional[str] = None
    mensaje: str = ""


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
    raise RuntimeError("No se pudo generar un token único para conciliación.")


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


def _event_datetime(row: sqlite3.Row, tz: tzinfo) -> datetime:
    fecha = str(row["fecha"] or "").strip()
    hora = str(row["hora"] or "").strip()
    if fecha and hora:
        try:
            return parse_aware_datetime(f"{fecha}T{hora}", tz)
        except ValueError:
            pass
    return parse_aware_datetime(str(row["creado_en"]), tz)


def _matches_time_window(
    egreso_dt: datetime,
    *,
    cargado_dt: datetime,
    fecha_emision: Optional[str],
    ventana: timedelta,
    tz: tzinfo,
) -> bool:
    if abs(egreso_dt - cargado_dt) <= ventana:
        return True

    raw_emision = str(fecha_emision or "").strip()
    if not raw_emision:
        return False

    try:
        if len(raw_emision) == 10 and raw_emision[4] == "-" and raw_emision[7] == "-":
            dia_inicio = parse_aware_datetime(f"{raw_emision}T00:00:00", tz)
            dia_fin = parse_aware_datetime(f"{raw_emision}T23:59:59", tz)
            return (dia_inicio - ventana) <= egreso_dt <= (dia_fin + ventana)
        emision_dt = parse_aware_datetime(raw_emision, tz)
        return abs(egreso_dt - emision_dt) <= ventana
    except ValueError:
        return False


def _find_matching_egresos(
    conn: sqlite3.Connection,
    *,
    monto_total: float,
    cargado_dt: datetime,
    fecha_emision: Optional[str],
    ventana_horas: int,
    tolerancia_soles: float,
    tz: tzinfo,
) -> List[Tuple[sqlite3.Row, datetime, float]]:
    ventana = timedelta(hours=max(1, int(ventana_horas)))
    rows = conn.execute(
        """
        SELECT id, fecha, hora, monto_detectado, notas, creado_en
        FROM eventos_caja
        WHERE tipo_movimiento = 'EGRESO_CAJA'
          AND estado_conciliacion = 'PENDIENTE'
          AND monto_detectado IS NOT NULL
        ORDER BY fecha ASC, hora ASC, id ASC;
        """
    ).fetchall()

    candidates: List[Tuple[sqlite3.Row, datetime, float]] = []
    for row in rows:
        try:
            egreso_monto = float(row["monto_detectado"])
        except (TypeError, ValueError):
            continue
        diff = abs(egreso_monto - float(monto_total))
        if diff > float(tolerancia_soles) + 1e-9:
            continue
        egreso_dt = _event_datetime(row, tz)
        if _matches_time_window(
            egreso_dt,
            cargado_dt=cargado_dt,
            fecha_emision=fecha_emision,
            ventana=ventana,
            tz=tz,
        ):
            candidates.append((row, egreso_dt, diff))

    if not candidates:
        return []

    exact = [c for c in candidates if c[2] < _EXACT_MATCH_EPS]
    return exact if exact else candidates


def _ensure_no_open_tx(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        conn.commit()


def _format_candidate_label(row: sqlite3.Row, egreso_dt: datetime) -> str:
    hhmm = egreso_dt.strftime("%H:%M")
    nota = " ".join(str(row["notas"] or "").split())
    if nota:
        return f"{hhmm} {nota[:16]}".strip()
    return f"Egreso {hhmm}"


def reconcile_receipt(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    comprobante_id: int,
    *,
    adapter: Optional[MessagingAdapter] = None,
    chat_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> ReconciliationOutcome:
    """Evalúa la conciliación de una boleta confirmada sin bloquear la carga de stock."""
    tz = resolve_timezone(cfg.timezone)
    now_local = normalize_now(now, tz)
    effective_chat_id = resolve_alert_chat_id(chat_id)
    can_send = adapter is not None and effective_chat_id is not None

    comp = conn.execute(
        """
        SELECT id, serie_numero, fecha_emision, monto_total,
               estado_stock, estado_conciliacion, egreso_evento_id,
               cargado_en, creado_en
        FROM comprobantes_compra
        WHERE id = ?;
        """,
        (int(comprobante_id),),
    ).fetchone()
    if comp is None:
        return ReconciliationOutcome(
            comprobante_id=int(comprobante_id),
            estado_conciliacion="NO_APLICA",
            mensaje="Comprobante no encontrado.",
        )

    estado_stock = str(comp["estado_stock"] or "")
    estado_conc = str(comp["estado_conciliacion"] or "")
    if estado_stock not in _CONFIRMED_RECEIPT_STATES:
        return ReconciliationOutcome(
            comprobante_id=int(comprobante_id),
            estado_conciliacion=estado_conc,
            mensaje="Solo se concilian boletas en AUTO_CONFIRMADO o CONFIRMADO_MANUAL.",
        )
    if estado_conc != "PENDIENTE_CONCILIAR_CAJA":
        return ReconciliationOutcome(
            comprobante_id=int(comprobante_id),
            estado_conciliacion=estado_conc,
            egreso_evento_id=int(comp["egreso_evento_id"]) if comp["egreso_evento_id"] is not None else None,
            mensaje="La boleta no está pendiente de conciliación.",
        )

    monto_raw = comp["monto_total"]
    cargado_raw = str(comp["cargado_en"] or comp["creado_en"] or "").strip()
    cargado_dt = parse_aware_datetime(cargado_raw, tz)

    if monto_raw is None:
        return ReconciliationOutcome(
            comprobante_id=int(comprobante_id),
            estado_conciliacion="PENDIENTE_CONCILIAR_CAJA",
            mensaje="Boleta sin monto_total.",
        )

    matches = _find_matching_egresos(
        conn,
        monto_total=float(monto_raw),
        cargado_dt=cargado_dt,
        fecha_emision=str(comp["fecha_emision"] or "") or None,
        ventana_horas=cfg.boletas.ventana_conciliacion_horas,
        tolerancia_soles=cfg.boletas.tolerancia_egreso_soles,
        tz=tz,
    )

    if len(matches) == 1:
        ev_row, ev_dt, _ = matches[0]
        egreso_id = int(ev_row["id"])
        hhmm = ev_dt.strftime("%H:%M")
        with conn:
            cur_ev = conn.execute(
                """
                UPDATE eventos_caja
                SET estado_conciliacion = 'CONCILIADO'
                WHERE id = ? AND tipo_movimiento = 'EGRESO_CAJA' AND estado_conciliacion = 'PENDIENTE';
                """,
                (egreso_id,),
            )
            if cur_ev.rowcount != 1:
                return ReconciliationOutcome(
                    comprobante_id=int(comprobante_id),
                    estado_conciliacion="PENDIENTE_CONCILIAR_CAJA",
                    mensaje="El egreso ya no estaba pendiente.",
                )
            conn.execute(
                """
                UPDATE comprobantes_compra
                SET egreso_evento_id = ?, estado_conciliacion = 'CONCILIADO'
                WHERE id = ? AND estado_conciliacion = 'PENDIENTE_CONCILIAR_CAJA';
                """,
                (egreso_id, int(comprobante_id)),
            )

        msg = f"Conciliado con egreso de caja de las {hhmm}."
        notificado = False
        if can_send and adapter is not None and effective_chat_id is not None:
            _ensure_no_open_tx(conn)
            adapter.send_message(effective_chat_id, msg)
            notificado = True

        return ReconciliationOutcome(
            comprobante_id=int(comprobante_id),
            estado_conciliacion="CONCILIADO",
            egreso_evento_id=egreso_id,
            candidatos=1,
            notificado=notificado,
            mensaje=msg,
        )

    if len(matches) >= 2:
        expira_en = format_aware_iso(now_local + timedelta(hours=cfg.stock.token_ttl_horas))
        created_tokens: List[str] = []
        actions: List[ActionButton] = []
        candidatos_params: List[Dict[str, Any]] = []

        with conn:
            conn.execute(
                """
                UPDATE comprobantes_compra
                SET estado_conciliacion = 'AMBIGUO_CAJA'
                WHERE id = ? AND estado_conciliacion = 'PENDIENTE_CONCILIAR_CAJA';
                """,
                (int(comprobante_id),),
            )
            if can_send:
                for ev_row, ev_dt, _ in matches[:6]:
                    eid = int(ev_row["id"])
                    tok = _insert_token(
                        conn,
                        tipo="ELEGIR_EGRESO",
                        payload={
                            "comprobante_id": int(comprobante_id),
                            "egreso_evento_id": eid,
                        },
                        expira_en=expira_en,
                    )
                    created_tokens.append(tok)
                    actions.append(
                        ActionButton(
                            id_token=tok,
                            label=_format_candidate_label(ev_row, ev_dt),
                        )
                    )
                    candidatos_params.append(
                        {
                            "egreso_evento_id": eid,
                            "hora": ev_dt.strftime("%H:%M:%S"),
                            "monto_detectado": float(ev_row["monto_detectado"]),
                            "notas": str(ev_row["notas"] or ""),
                        }
                    )
                tok_ext = _insert_token(
                    conn,
                    tipo="ELEGIR_EGRESO",
                    payload={
                        "comprobante_id": int(comprobante_id),
                        "egreso_evento_id": None,
                        "modo": "pago_externo",
                    },
                    expira_en=expira_en,
                )
                created_tokens.append(tok_ext)
                actions.append(ActionButton(id_token=tok_ext, label="Pago externo"))

        notificado = False
        if can_send and adapter is not None and effective_chat_id is not None:
            _ensure_no_open_tx(conn)
            try:
                adapter.send_template(
                    effective_chat_id,
                    TEMPLATE_AMBIGUOUS_RECONCILIATION,
                    {
                        "comprobante_id": int(comprobante_id),
                        "serie_numero": str(comp["serie_numero"] or ""),
                        "monto_total": float(monto_raw),
                        "candidatos": candidatos_params,
                    },
                    actions=actions,
                )
                notificado = True
            except Exception:
                _cleanup_tokens(conn, created_tokens)
                with conn:
                    conn.execute(
                        """
                        UPDATE comprobantes_compra
                        SET estado_conciliacion = 'PENDIENTE_CONCILIAR_CAJA'
                        WHERE id = ? AND estado_conciliacion = 'AMBIGUO_CAJA';
                        """,
                        (int(comprobante_id),),
                    )
                raise

        return ReconciliationOutcome(
            comprobante_id=int(comprobante_id),
            estado_conciliacion="AMBIGUO_CAJA",
            candidatos=len(matches),
            notificado=notificado,
            mensaje=f"Se encontraron {len(matches)} egresos posibles; requiere elección manual.",
        )

    # 0 coincidencias: esperar hasta expiracion_conciliacion_horas desde la carga.
    expiracion = timedelta(hours=max(1, int(cfg.boletas.expiracion_conciliacion_horas)))
    if (now_local - cargado_dt) >= expiracion:
        with conn:
            conn.execute(
                """
                UPDATE comprobantes_compra
                SET estado_conciliacion = 'PAGO_EXTERNO_O_CREDITO'
                WHERE id = ? AND estado_conciliacion = 'PENDIENTE_CONCILIAR_CAJA';
                """,
                (int(comprobante_id),),
            )
        return ReconciliationOutcome(
            comprobante_id=int(comprobante_id),
            estado_conciliacion="PAGO_EXTERNO_O_CREDITO",
            candidatos=0,
            mensaje="Ventana de 24 h cumplida sin egreso coincidente: marcado como pago externo o crédito.",
        )

    return ReconciliationOutcome(
        comprobante_id=int(comprobante_id),
        estado_conciliacion="PENDIENTE_CONCILIAR_CAJA",
        candidatos=0,
        mensaje="Aún dentro de la ventana de conciliación de 24 h.",
    )


def reconcile_pending_receipts(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    *,
    adapter: Optional[MessagingAdapter] = None,
    chat_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> ReconciliationSweepReport:
    """Barrido periódico de boletas confirmadas en `PENDIENTE_CONCILIAR_CAJA`."""
    tz = resolve_timezone(cfg.timezone)
    now_local = normalize_now(now, tz)
    now_iso = format_aware_iso(now_local)

    rows = conn.execute(
        """
        SELECT id
        FROM comprobantes_compra
        WHERE estado_stock IN ('AUTO_CONFIRMADO', 'CONFIRMADO_MANUAL')
          AND estado_conciliacion = 'PENDIENTE_CONCILIAR_CAJA'
        ORDER BY id ASC;
        """
    ).fetchall()

    detalles: List[ReconciliationOutcome] = []
    conciliados = 0
    ambiguos = 0
    expirados_externo = 0
    en_espera = 0

    for row in rows:
        outcome = reconcile_receipt(
            conn,
            cfg,
            int(row["id"]),
            adapter=adapter,
            chat_id=chat_id,
            now=now_local,
        )
        detalles.append(outcome)
        if outcome.estado_conciliacion == "CONCILIADO":
            conciliados += 1
        elif outcome.estado_conciliacion == "AMBIGUO_CAJA":
            ambiguos += 1
        elif outcome.estado_conciliacion == "PAGO_EXTERNO_O_CREDITO":
            expirados_externo += 1
        else:
            en_espera += 1

    return ReconciliationSweepReport(
        evaluado_en=now_iso,
        conciliados=conciliados,
        ambiguos=ambiguos,
        expirados_externo=expirados_externo,
        en_espera=en_espera,
        detalles=detalles,
    )


def _invalidate_sibling_reconciliation_tokens(
    conn: sqlite3.Connection,
    comprobante_id: int,
    exclude_token: str,
) -> None:
    rows = conn.execute(
        """
        SELECT token, payload_json
        FROM interacciones_pendientes
        WHERE tipo = 'ELEGIR_EGRESO' AND resuelto = 0 AND token <> ?;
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


def resolve_ambiguous_reconciliation_token(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    token: str,
    *,
    now: Optional[datetime] = None,
) -> AmbiguousResolutionResult:
    """Resuelve atómicamente una elección manual de `EGRESO_CAJA` para una boleta ambigua."""
    tz = resolve_timezone(cfg.timezone)
    now_local = normalize_now(now, tz)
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
        return AmbiguousResolutionResult(
            token=token_clean,
            status="NOT_FOUND",
            applied=False,
            mensaje="Acción de conciliación no encontrada.",
        )

    payload = json.loads(str(row["payload_json"] or "{}"))
    comprobante_id = int(payload.get("comprobante_id") or 0)
    raw_egreso_id = payload.get("egreso_evento_id")
    egreso_id = int(raw_egreso_id) if raw_egreso_id is not None else None
    modo = str(payload.get("modo") or "").strip().lower()

    if int(row["resuelto"] or 0) == 1:
        return AmbiguousResolutionResult(
            token=token_clean,
            status="ALREADY_RESOLVED",
            applied=False,
            comprobante_id=comprobante_id or None,
            egreso_evento_id=egreso_id,
            mensaje="Esta conciliación ya fue resuelta.",
        )

    if now_local > parse_aware_datetime(str(row["expira_en"]), tz):
        return AmbiguousResolutionResult(
            token=token_clean,
            status="EXPIRED",
            applied=False,
            comprobante_id=comprobante_id or None,
            egreso_evento_id=egreso_id,
            mensaje="Esta acción expiró.",
        )

    with conn:
        cur_tok = conn.execute(
            "UPDATE interacciones_pendientes SET resuelto = 1 WHERE token = ? AND resuelto = 0;",
            (token_clean,),
        )
        if cur_tok.rowcount != 1:
            return AmbiguousResolutionResult(
                token=token_clean,
                status="ALREADY_RESOLVED",
                applied=False,
                comprobante_id=comprobante_id or None,
                egreso_evento_id=egreso_id,
                mensaje="Esta conciliación ya fue resuelta.",
            )

        comp = conn.execute(
            """
            SELECT estado_stock, estado_conciliacion
            FROM comprobantes_compra
            WHERE id = ?;
            """,
            (comprobante_id,),
        ).fetchone()
        if (
            comp is None
            or str(comp["estado_stock"]) not in _CONFIRMED_RECEIPT_STATES
            or str(comp["estado_conciliacion"]) != "AMBIGUO_CAJA"
        ):
            return AmbiguousResolutionResult(
                token=token_clean,
                status="CONFLICT",
                applied=False,
                comprobante_id=comprobante_id or None,
                egreso_evento_id=egreso_id,
                mensaje="La boleta ya no se encuentra en estado AMBIGUO_CAJA.",
            )

        if modo == "pago_externo" or egreso_id is None:
            conn.execute(
                """
                UPDATE comprobantes_compra
                SET estado_conciliacion = 'PAGO_EXTERNO_O_CREDITO', egreso_evento_id = NULL
                WHERE id = ? AND estado_conciliacion = 'AMBIGUO_CAJA';
                """,
                (comprobante_id,),
            )
            _invalidate_sibling_reconciliation_tokens(conn, comprobante_id, token_clean)
            return AmbiguousResolutionResult(
                token=token_clean,
                status="OK",
                applied=True,
                comprobante_id=comprobante_id,
                egreso_evento_id=None,
                estado_conciliacion="PAGO_EXTERNO_O_CREDITO",
                mensaje="Boleta marcada como pago externo o crédito.",
            )

        cur_ev = conn.execute(
            """
            UPDATE eventos_caja
            SET estado_conciliacion = 'CONCILIADO'
            WHERE id = ? AND tipo_movimiento = 'EGRESO_CAJA' AND estado_conciliacion = 'PENDIENTE';
            """,
            (egreso_id,),
        )
        if cur_ev.rowcount != 1:
            # Revertir el consumo de este token para que el usuario pueda elegir otra opción.
            conn.execute(
                "UPDATE interacciones_pendientes SET resuelto = 0 WHERE token = ?;",
                (token_clean,),
            )
            return AmbiguousResolutionResult(
                token=token_clean,
                status="CONFLICT",
                applied=False,
                comprobante_id=comprobante_id,
                egreso_evento_id=egreso_id,
                mensaje="Ese egreso ya no está en estado PENDIENTE. Elige otra opción.",
            )

        conn.execute(
            """
            UPDATE comprobantes_compra
            SET egreso_evento_id = ?, estado_conciliacion = 'CONCILIADO'
            WHERE id = ? AND estado_conciliacion = 'AMBIGUO_CAJA';
            """,
            (egreso_id, comprobante_id),
        )
        _invalidate_sibling_reconciliation_tokens(conn, comprobante_id, token_clean)

        ev_row = conn.execute(
            "SELECT fecha, hora, creado_en FROM eventos_caja WHERE id = ?;",
            (egreso_id,),
        ).fetchone()
        hhmm = _event_datetime(ev_row, tz).strftime("%H:%M") if ev_row is not None else "--:--"
        return AmbiguousResolutionResult(
            token=token_clean,
            status="OK",
            applied=True,
            comprobante_id=comprobante_id,
            egreso_evento_id=egreso_id,
            estado_conciliacion="CONCILIADO",
            mensaje=f"Conciliado con egreso de caja de las {hhmm}.",
        )
