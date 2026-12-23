"""Router determinístico de comandos, botones inline y flujo de boletas (0 tokens IA)."""

from __future__ import annotations

from datetime import datetime
import logging
import math
import sqlite3
from typing import Callable, List, Optional, Sequence, Tuple

from .analytics import (
    format_cash_summary_text,
    format_sales_summary_text,
    resumen_caja_y_compras,
    ventas_total_rango,
)
from .config import Phase3Config
from .gemini_free import FreeOcrResult
from .ledger import append_stock_movement, get_current_stock, normalize_product_key, resolve_product
from .messaging import ActionButton, IncomingEvent, MessagingAdapter
from .messaging.telegram import DEFAULT_ADMIN_ROLES, check_user_authorization
from .nlq_agent import NlqResponse, answer_natural_language_query
from .receipts import (
    process_incoming_receipt,
    reprocess_pending_ocr_receipts,
    resolve_receipt_action_token,
)
from .reconciliation import resolve_ambiguous_reconciliation_token
from .stock_engine import (
    evaluate_inventory,
    format_aware_iso,
    get_shopping_list,
    normalize_now,
    resolve_interaction_token,
    resolve_timezone,
)


logger = logging.getLogger(__name__)

SYSTEM_KEY_AWAITING_COUNT_PREFIX = "esperando_conteo:"
_STOCK_CALLBACK_TYPES = frozenset({"PEDIDO_EN_CAMINO", "POSPONER_ALERTA", "MICRO_VERIF", "CORREGIR_STOCK"})
_RECEIPT_CALLBACK_TYPES = frozenset({"CONFIRMAR_BOLETA", "DESHACER_BOLETA"})
_RECON_CALLBACK_TYPES = frozenset({"ELEGIR_EGRESO"})


def _awaiting_count_key(channel: str, chat_id: str, user_id: str) -> str:
    return f"{SYSTEM_KEY_AWAITING_COUNT_PREFIX}{channel}:{chat_id}:{user_id}"


def _get_system_value(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT valor FROM estado_sistema WHERE clave = ?;", (key,)).fetchone()
    if row is None or row[0] is None:
        return None
    return str(row[0])


def _set_system_value(conn: sqlite3.Connection, key: str, value: str, updated_at: str) -> None:
    with conn:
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
    with conn:
        conn.execute("DELETE FROM estado_sistema WHERE clave = ?;", (key,))


def _safe_send(
    conn: sqlite3.Connection,
    adapter: MessagingAdapter,
    chat_id: str,
    text: str,
    actions: Optional[List[ActionButton]] = None,
) -> str:
    if conn.in_transaction:
        conn.commit()
    return adapter.send_message(chat_id, text, actions=actions)


def _parse_number_token(raw: str) -> float:
    cleaned = str(raw or "").strip().replace(",", ".")
    if not cleaned:
        raise ValueError("Falta un valor numérico.")
    try:
        val = float(cleaned)
    except ValueError as exc:
        raise ValueError(f"Valor numérico inválido: '{cleaned}'.") from exc
    if not math.isfinite(val):
        raise ValueError("El número debe ser finito (no NaN ni infinito).")
    return 0.0 if val == 0.0 else val


def _fmt_qty(value: float) -> str:
    if abs(value - round(value)) < 1e-6:
        return str(int(round(value)))
    return f"{value:.2f}"


def _extract_command(text: str) -> Tuple[Optional[str], str]:
    cleaned = str(text or "").strip()
    if not cleaned.startswith("/"):
        return None, ""
    parts = cleaned.split(None, 1)
    cmd_raw = parts[0].lower()
    if "@" in cmd_raw:
        cmd_raw = cmd_raw.split("@", 1)[0]
    args = parts[1].strip() if len(parts) > 1 else ""
    return cmd_raw, args


def _resolve_official_product(
    conn: sqlite3.Connection,
    query: str,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Devuelve `(id_producto, nombre_estandar, mensaje_error)`."""
    clean = str(query or "").strip()
    if not clean:
        return None, None, "Debes indicar el nombre o ID del producto."

    direct = resolve_product(conn, id_producto=clean, producto_raw=clean)
    if direct is not None and direct.estado != "INACTIVO":
        return direct.id_producto, direct.nombre_estandar, None

    norm_q = normalize_product_key(clean)
    if not norm_q:
        return None, None, f"No se reconoció el producto '{clean}'."

    rows = conn.execute(
        """
        SELECT id_producto, nombre_estandar, nombre_key
        FROM productos
        WHERE estado = 'OFICIAL'
        ORDER BY id_producto ASC;
        """
    ).fetchall()
    matches = [r for r in rows if norm_q in str(r["nombre_key"] or "")]
    if len(matches) == 1:
        r = matches[0]
        return str(r["id_producto"]), str(r["nombre_estandar"]), None
    if len(matches) > 1:
        opciones = ", ".join(str(r["nombre_estandar"]) for r in matches[:4])
        return None, None, f"Producto ambiguo '{clean}'. Coincidencias: {opciones}."
    return None, None, f"No se encontró el producto '{clean}'."


def _split_product_and_raw_number(args: str) -> Optional[Tuple[str, str]]:
    parts = str(args or "").strip().split()
    if len(parts) < 2:
        return None
    raw_number = parts[-1].strip()
    product_query = " ".join(parts[:-1]).strip()
    if not product_query or not raw_number:
        return None
    return product_query, raw_number


def _parse_merma_args(
    conn: sqlite3.Connection,
    args: str,
) -> Tuple[Optional[str], Optional[str], Optional[float], str, Optional[str]]:
    """Devuelve `(id_producto, nombre, cantidad, motivo, error)`."""
    parts = str(args or "").strip().split()
    if len(parts) < 2:
        return None, None, None, "", "Uso: /merma <producto> <cantidad> [motivo]"

    # Buscar desde el prefijo más largo que resuelva un producto seguido de una cantidad.
    for split_idx in range(len(parts) - 1, 0, -1):
        raw_qty = parts[split_idx].strip()
        try:
            qty = _parse_number_token(raw_qty)
        except ValueError as exc:
            if raw_qty.lower() in ("nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
                prod_query = " ".join(parts[:split_idx]).strip()
                pid, _nombre, _ = _resolve_official_product(conn, prod_query)
                if pid is not None:
                    return None, None, None, "", f"Cantidad inválida: {exc}"
            continue
        if qty <= 0.0:
            return None, None, None, "", "La cantidad de merma debe ser mayor a 0."
        prod_query = " ".join(parts[:split_idx]).strip()
        pid, nombre, _ = _resolve_official_product(conn, prod_query)
        if pid is not None:
            motivo = " ".join(parts[split_idx + 1 :]).strip()
            return pid, nombre, qty, motivo, None

    # Respaldo: si el prefijo es un producto válido y el último token falla como número, informar motivo.
    raw_last = parts[-1].strip()
    prod_query = " ".join(parts[:-1]).strip()
    pid, nombre, err = _resolve_official_product(conn, prod_query)
    if pid is not None:
        try:
            qty = _parse_number_token(raw_last)
        except ValueError as exc:
            return None, None, None, "", f"Cantidad inválida: {exc}"
        if qty <= 0.0:
            return None, None, None, "", "La cantidad de merma debe ser mayor a 0."
        return pid, nombre, qty, "", None

    return None, None, None, "", err or "Uso: /merma <producto> <cantidad> [motivo]"


def _help_text() -> str:
    return "\n".join(
        [
            "Comandos disponibles (0 IA, siempre activos):",
            "/ventas [YYYY-MM-DD] — Resumen de ventas del día (por defecto hoy)",
            "/caja [YYYY-MM-DD] — Resumen de caja física y compras del día",
            "/stock [filtro] — Stock actual, modo y cuadrante",
            "/compras — Lista priorizada (Q1 -> Q2 -> Q3)",
            "/ingreso <producto> <cantidad> — Registrar ingreso manual",
            "/ajuste <producto> <conteo_real> — Ajustar conteo físico",
            "/merma <producto> <cantidad> [motivo] — Registrar merma",
            "/pendientes — Boletas pendientes de OCR, confirmar o conciliar",
            "/reprocesar [id] — Reintentar OCR sobre boletas en cola",
            "/cancelar — Cancelar corrección de stock en curso",
            "También puedes enviar la foto de una boleta/factura o escribir una pregunta libre sobre ventas, stock, caja o compras.",
        ]
    )


def _handle_stock_cmd(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    filtro: str,
    now_local: datetime,
) -> str:
    report = evaluate_inventory(
        conn,
        cfg,
        adapter=None,
        chat_id=None,
        now=now_local,
        send_q3_digest=False,
    )
    if not report.evaluaciones:
        return "No hay productos OFICIAL con control de stock activo."

    clean_filter = str(filtro or "").strip()
    items = report.evaluaciones
    if clean_filter:
        upper_f = clean_filter.upper()
        if upper_f in ("Q1", "Q2", "Q3", "Q4"):
            items = [ev for ev in items if ev.cuadrante_actual == upper_f]
        else:
            norm_f = normalize_product_key(clean_filter)
            items = [
                ev
                for ev in items
                if norm_f in normalize_product_key(ev.nombre_estandar)
                or clean_filter.lower() in ev.id_producto.lower()
            ]

    if not items:
        return f"Sin productos para el filtro '{clean_filter}'."

    lines = [f"Stock actual ({len(items)} producto(s)):"]
    for ev in items[:40]:
        cob = f" | {ev.dias_cobertura_calc:.1f}d" if ev.dias_cobertura_calc is not None else ""
        lines.append(
            f"- [{ev.cuadrante_actual}] {ev.nombre_estandar}: {_fmt_qty(ev.stock_actual)} und "
            f"({ev.modo_calculo}{cob})"
        )
    if len(items) > 40:
        lines.append(f"... y {len(items) - 40} producto(s) más.")
    return "\n".join(lines)


def _handle_compras_cmd(conn: sqlite3.Connection, cfg: Phase3Config, now_local: datetime) -> str:
    items = get_shopping_list(conn, cfg, now=now_local)
    if not items:
        return "No hay productos en lista de compras por ahora."

    lines = [f"Lista de compras ({len(items)} producto(s)):"]
    for item in items[:40]:
        sug = f" | pedir {_fmt_qty(item.cantidad_sugerida)}" if item.cantidad_sugerida is not None else ""
        estado = " (pedido)" if item.estado_operativo == "PEDIDO_EN_CAMINO" else ""
        lines.append(
            f"- [{item.cuadrante}] {item.nombre_estandar}: {_fmt_qty(item.stock_actual)} und{sug}{estado}"
        )
    return "\n".join(lines)


def _handle_pendientes_cmd(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        """
        SELECT id, serie_numero, monto_total, estado_stock, estado_conciliacion, motivo_pendiente
        FROM comprobantes_compra
        WHERE estado_stock IN ('PENDIENTE_OCR', 'PENDIENTE_CONFIRMAR')
           OR estado_conciliacion IN ('PENDIENTE_CONCILIAR_CAJA', 'AMBIGUO_CAJA')
        ORDER BY id ASC;
        """
    ).fetchall()
    if not rows:
        return "No hay boletas pendientes de OCR, confirmación ni conciliación."

    lines = [f"Boletas pendientes ({len(rows)}):"]
    for row in rows[:30]:
        serie = str(row["serie_numero"] or "S/N")
        monto = f"S/ {float(row['monto_total']):.2f}" if row["monto_total"] is not None else "N/D"
        lines.append(
            f"- #{row['id']} ({serie}) | {monto} | stock={row['estado_stock']} | caja={row['estado_conciliacion']}"
        )
    return "\n".join(lines)


def _handle_command(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    event: IncomingEvent,
    adapter: MessagingAdapter,
    *,
    cmd: str,
    args: str,
    now_local: datetime,
    ocr_fn: Optional[Callable[..., FreeOcrResult]],
) -> None:
    now_iso = format_aware_iso(now_local)
    chat_id = event.chat_id

    if cmd in ("/start", "/ayuda", "/help"):
        _safe_send(conn, adapter, chat_id, _help_text())
        return

    if cmd == "/cancelar":
        _delete_system_value(conn, _awaiting_count_key(event.channel, event.chat_id, event.user_id))
        _safe_send(conn, adapter, chat_id, "No había una operación activa para cancelar.")
        return

    if cmd == "/stock":
        _safe_send(conn, adapter, chat_id, _handle_stock_cmd(conn, cfg, args, now_local))
        return

    if cmd == "/compras":
        _safe_send(conn, adapter, chat_id, _handle_compras_cmd(conn, cfg, now_local))
        return

    if cmd == "/pendientes":
        _safe_send(conn, adapter, chat_id, _handle_pendientes_cmd(conn))
        return

    if cmd == "/ventas":
        fecha_arg = args.strip() or now_local.date().isoformat()
        try:
            data = ventas_total_rango(
                conn,
                cfg,
                fecha_inicio=fecha_arg,
                fecha_fin=fecha_arg,
                now=now_local,
            )
            _safe_send(conn, adapter, chat_id, format_sales_summary_text(data))
        except ValueError as exc:
            _safe_send(conn, adapter, chat_id, f"Uso: /ventas [YYYY-MM-DD] ({exc})")
        return

    if cmd == "/caja":
        fecha_arg = args.strip() or now_local.date().isoformat()
        try:
            data = resumen_caja_y_compras(
                conn,
                cfg,
                fecha_inicio=fecha_arg,
                fecha_fin=fecha_arg,
                now=now_local,
            )
            _safe_send(conn, adapter, chat_id, format_cash_summary_text(data))
        except ValueError as exc:
            _safe_send(conn, adapter, chat_id, f"Uso: /caja [YYYY-MM-DD] ({exc})")
        return

    if cmd == "/ingreso":
        split_res = _split_product_and_raw_number(args)
        if split_res is None:
            _safe_send(conn, adapter, chat_id, "Uso: /ingreso <producto> <cantidad>")
            return
        prod_query, raw_qty = split_res
        try:
            qty = _parse_number_token(raw_qty)
        except ValueError as exc:
            _safe_send(conn, adapter, chat_id, f"Cantidad inválida: {exc}")
            return
        if qty <= 0.0:
            _safe_send(conn, adapter, chat_id, "La cantidad de ingreso debe ser mayor a 0.")
            return
        pid, nombre, err = _resolve_official_product(conn, prod_query)
        if err or pid is None:
            _safe_send(conn, adapter, chat_id, err or "Producto no encontrado.")
            return
        with conn:
            append_stock_movement(
                conn,
                id_producto=pid,
                tipo="INGRESO_COMPRA",
                delta_unidades=qty,
                referencia_tipo="chat_cmd",
                referencia_id="/ingreso",
                usuario_id=event.user_id,
                nota="Ingreso manual por chat",
                creado_en=now_iso,
            )
        report = evaluate_inventory(
            conn,
            cfg,
            adapter=adapter,
            chat_id=chat_id,
            now=now_local,
            only_product_id=pid,
            send_q3_digest=False,
        )
        ev = report.evaluaciones[0] if report.evaluaciones else None
        nuevo_stock = ev.stock_actual if ev is not None else get_current_stock(conn, pid)
        cuad = ev.cuadrante_actual if ev is not None else "-"
        _safe_send(
            conn,
            adapter,
            chat_id,
            f"Ingreso registrado: +{_fmt_qty(qty)} und de {nombre}. Stock: {_fmt_qty(nuevo_stock)} ({cuad}).",
        )
        return

    if cmd == "/ajuste":
        split_res = _split_product_and_raw_number(args)
        if split_res is None:
            _safe_send(conn, adapter, chat_id, "Uso: /ajuste <producto> <conteo_real>")
            return
        prod_query, raw_count = split_res
        try:
            conteo_real = _parse_number_token(raw_count)
        except ValueError as exc:
            _safe_send(conn, adapter, chat_id, f"Conteo inválido: {exc}")
            return
        if conteo_real < 0.0:
            _safe_send(conn, adapter, chat_id, "El conteo real no puede ser negativo.")
            return
        pid, nombre, err = _resolve_official_product(conn, prod_query)
        if err or pid is None:
            _safe_send(conn, adapter, chat_id, err or "Producto no encontrado.")
            return
        stock_previo = get_current_stock(conn, pid)
        delta = round(conteo_real - stock_previo, 6)
        if abs(delta) < 1e-9:
            delta = 0.0
        with conn:
            if delta != 0.0:
                append_stock_movement(
                    conn,
                    id_producto=pid,
                    tipo="AJUSTE_CONTEO",
                    delta_unidades=delta,
                    referencia_tipo="chat_cmd",
                    referencia_id="/ajuste",
                    usuario_id=event.user_id,
                    nota="Ajuste por conteo físico manual",
                    creado_en=now_iso,
                )
            conn.execute(
                "UPDATE productos SET ultima_verificacion_fisica = ? WHERE id_producto = ?;",
                (now_iso, pid),
            )
        report = evaluate_inventory(
            conn,
            cfg,
            adapter=adapter,
            chat_id=chat_id,
            now=now_local,
            only_product_id=pid,
            send_q3_digest=False,
        )
        ev = report.evaluaciones[0] if report.evaluaciones else None
        cuad = ev.cuadrante_actual if ev is not None else "-"
        if delta == 0.0:
            msg = f"Conteo verificado sin diferencias para {nombre}: {_fmt_qty(conteo_real)} und ({cuad})."
        else:
            msg = (
                f"Ajuste aplicado a {nombre}: {delta:+.2f} und. "
                f"Stock actual: {_fmt_qty(conteo_real)} und ({cuad})."
            )
        _safe_send(conn, adapter, chat_id, msg)
        return

    if cmd == "/merma":
        pid, nombre, qty, motivo, err = _parse_merma_args(conn, args)
        if err or pid is None or qty is None:
            _safe_send(conn, adapter, chat_id, err or "Uso: /merma <producto> <cantidad> [motivo]")
            return
        if qty <= 0.0:
            _safe_send(conn, adapter, chat_id, "La cantidad de merma debe ser mayor a 0.")
            return
        with conn:
            append_stock_movement(
                conn,
                id_producto=pid,
                tipo="MERMA",
                delta_unidades=-qty,
                referencia_tipo="chat_cmd",
                referencia_id="/merma",
                usuario_id=event.user_id,
                nota=motivo or "Merma registrada por chat",
                creado_en=now_iso,
            )
        report = evaluate_inventory(
            conn,
            cfg,
            adapter=adapter,
            chat_id=chat_id,
            now=now_local,
            only_product_id=pid,
            send_q3_digest=False,
        )
        ev = report.evaluaciones[0] if report.evaluaciones else None
        nuevo_stock = ev.stock_actual if ev is not None else get_current_stock(conn, pid)
        cuad = ev.cuadrante_actual if ev is not None else "-"
        extra = f" ({motivo})" if motivo else ""
        _safe_send(
            conn,
            adapter,
            chat_id,
            f"Merma registrada: -{_fmt_qty(qty)} und de {nombre}{extra}. Stock: {_fmt_qty(nuevo_stock)} ({cuad}).",
        )
        return

    if cmd == "/reprocesar":
        comp_id: Optional[int] = None
        if args.strip():
            if not args.strip().isdigit():
                _safe_send(conn, adapter, chat_id, "Uso: /reprocesar [id_comprobante]")
                return
            comp_id = int(args.strip())
        results = reprocess_pending_ocr_receipts(
            conn,
            cfg,
            comprobante_id=comp_id,
            adapter=adapter,
            chat_id=chat_id,
            ocr_fn=ocr_fn,
            now=now_local,
        )
        if not results:
            _safe_send(conn, adapter, chat_id, "No hay comprobantes en cola PENDIENTE_OCR.")
            return
        for res in results:
            _safe_send(conn, adapter, chat_id, res.mensaje, actions=res.actions or None)
        return

    _safe_send(
        conn,
        adapter,
        chat_id,
        f"Comando no reconocido: {cmd}. Usa /ayuda para ver los comandos disponibles.",
    )


def _handle_callback(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    event: IncomingEvent,
    adapter: MessagingAdapter,
    *,
    now_local: datetime,
) -> None:
    token = str(event.action_token or "").strip()
    row = conn.execute(
        "SELECT tipo FROM interacciones_pendientes WHERE token = ?;",
        (token,),
    ).fetchone()
    if row is None:
        adapter.ack_action(event, "Acción no encontrada.")
        return

    tipo = str(row["tipo"])
    if tipo in _STOCK_CALLBACK_TYPES:
        res = resolve_interaction_token(
            conn,
            cfg,
            token,
            usuario_id=event.user_id,
            adapter=adapter,
            chat_id=event.chat_id,
            now=now_local,
        )
        if res.status == "AWAITING_COUNT":
            _set_system_value(
                conn,
                _awaiting_count_key(event.channel, event.chat_id, event.user_id),
                token,
                format_aware_iso(now_local),
            )
            adapter.ack_action(event, "Ingresa el conteo real.")
            _safe_send(
                conn,
                adapter,
                event.chat_id,
                "Envía el conteo físico real (número >= 0). Puedes usar /cancelar para salir.",
            )
            return
        adapter.ack_action(event, res.mensaje[:180])
        _safe_send(conn, adapter, event.chat_id, res.mensaje)
        return

    if tipo in _RECEIPT_CALLBACK_TYPES:
        res = resolve_receipt_action_token(
            conn,
            cfg,
            token,
            usuario_id=event.user_id,
            adapter=adapter,
            chat_id=event.chat_id,
            now=now_local,
        )
        adapter.ack_action(event, res.mensaje[:180])
        actions = [ActionButton(id_token=res.undo_token, label="Deshacer")] if res.undo_token else None
        _safe_send(conn, adapter, event.chat_id, res.mensaje, actions=actions)
        return

    if tipo in _RECON_CALLBACK_TYPES:
        res = resolve_ambiguous_reconciliation_token(conn, cfg, token, now=now_local)
        adapter.ack_action(event, res.mensaje[:180])
        _safe_send(conn, adapter, event.chat_id, res.mensaje)
        return

    adapter.ack_action(event, "Acción no soportada.")


def handle_incoming_event(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    event: IncomingEvent,
    adapter: MessagingAdapter,
    *,
    allowed_roles: Sequence[str] = DEFAULT_ADMIN_ROLES,
    ocr_fn: Optional[Callable[..., FreeOcrResult]] = None,
    nlq_fn: Optional[Callable[..., NlqResponse]] = None,
    now: Optional[datetime] = None,
) -> bool:
    """Procesa un evento entrante validando whitelist `ADMIN` antes de BD de negocio o IA."""
    authorized, _rol = check_user_authorization(
        conn,
        event.channel,
        event.user_id,
        allowed_roles=allowed_roles,
    )
    if not authorized:
        logger.warning(
            "Acceso denegado en canal=%s user_id=%s (fuera de whitelist).",
            event.channel,
            event.user_id,
        )
        if event.action_token:
            adapter.ack_action(event)
        return False

    tz = resolve_timezone(cfg.timezone)
    now_local = normalize_now(now, tz)

    if event.action_token:
        _handle_callback(conn, cfg, event, adapter, now_local=now_local)
        return True

    if event.media_ref:
        if conn.in_transaction:
            conn.commit()
        try:
            image_bytes = adapter.download_media(event.media_ref)
            res = process_incoming_receipt(
                conn,
                cfg,
                image_bytes=image_bytes,
                caption=event.text,
                canal_origen=event.channel,
                usuario_id=event.user_id,
                adapter=adapter,
                chat_id=event.chat_id,
                ocr_fn=ocr_fn,
                now=now_local,
            )
            _safe_send(conn, adapter, event.chat_id, res.mensaje, actions=res.actions or None)
        except ValueError as exc:
            _safe_send(conn, adapter, event.chat_id, f"No se pudo procesar la imagen: {exc}")
        return True

    text = str(event.text or "").strip()
    if not text:
        return True

    awaiting_key = _awaiting_count_key(event.channel, event.chat_id, event.user_id)
    pending_token = _get_system_value(conn, awaiting_key)
    cmd, args = _extract_command(text)

    if cmd is not None:
        if cmd == "/cancelar" and pending_token is not None:
            _delete_system_value(conn, awaiting_key)
            _safe_send(conn, adapter, event.chat_id, "Corrección de stock cancelada.")
            return True
        # Los demás comandos '/' siempre funcionan sin tratarlos como conteo inválido.
        _handle_command(
            conn,
            cfg,
            event,
            adapter,
            cmd=cmd,
            args=args,
            now_local=now_local,
            ocr_fn=ocr_fn,
        )
        return True

    if pending_token is not None:
        try:
            conteo = _parse_number_token(text)
            res = resolve_interaction_token(
                conn,
                cfg,
                pending_token,
                conteo_real=conteo,
                usuario_id=event.user_id,
                adapter=adapter,
                chat_id=event.chat_id,
                now=now_local,
            )
        except ValueError as exc:
            _safe_send(
                conn,
                adapter,
                event.chat_id,
                f"Conteo inválido ({exc}). Envía un número >= 0 o usa /cancelar.",
            )
            return True

        _delete_system_value(conn, awaiting_key)
        _safe_send(conn, adapter, event.chat_id, res.mensaje)
        return True

    if conn.in_transaction:
        conn.commit()
    nlq_handler = nlq_fn or answer_natural_language_query
    nlq_resp = nlq_handler(conn, cfg, text, now=now_local)
    _safe_send(conn, adapter, event.chat_id, nlq_resp.text)
    return True
