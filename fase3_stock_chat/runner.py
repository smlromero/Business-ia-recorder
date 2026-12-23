"""Punto de entrada CLI y bucle continuo de Fase 3.2 (Telegram + stock + conciliación)."""

from __future__ import annotations

import argparse
import logging
import signal
import threading
import time
from typing import Optional, Sequence

from .backup import run_backup
from .commands import handle_incoming_event
from .config import Phase3Config, load_phase3_config
from .db import init_db, open_connection
from .messaging.telegram import TelegramAdapter, bootstrap_admin_users
from .reconciliation import reconcile_pending_receipts
from .stock_engine import evaluate_inventory, resolve_alert_chat_id


logger = logging.getLogger(__name__)

_REQUIRED_TABLES = (
    "productos",
    "alias_productos",
    "alias_proveedor",
    "eventos_caja",
    "movimientos_stock",
    "comprobantes_compra",
    "estado_alertas",
    "usuarios_autorizados",
    "interacciones_pendientes",
    "estado_sistema",
)


def run_preflight_check(cfg: Phase3Config, *, db_path: Optional[str] = None) -> int:
    """Valida config Free-only y esquema SQLite sin abrir ninguna conexión de red."""
    target_db = db_path or cfg.db_path
    if not cfg.boletas.solo_free or not cfg.chat_ia.solo_free:
        raise ValueError("La verificación falló: Fase 3 exige solo_free=True.")

    conn = open_connection(target_db)
    try:
        init_db(conn)
        integrity = conn.execute("PRAGMA integrity_check;").fetchone()
        if not integrity or str(integrity[0]).strip().lower() != "ok":
            raise RuntimeError(f"SQLite no superó integrity_check: {integrity!r}")
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table';").fetchall()
        existing = {str(r[0]) for r in rows}
        missing = [t for t in _REQUIRED_TABLES if t not in existing]
        if missing:
            raise RuntimeError(f"Faltan tablas requeridas en SQLite: {', '.join(missing)}")
    finally:
        conn.close()

    print(
        f"Check Fase 3 OK: canal={cfg.channel}, solo_free=True, "
        f"db={target_db}, tablas={len(_REQUIRED_TABLES)}, modelos_ocr_free={len(cfg.boletas.modelos_ocr_free)}"
    )
    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fase3_stock_chat",
        description="Bot operativo Fase 3.2 (Telegram long polling, Eisenhower, boletas OCR Free y conciliación 24 h).",
    )
    parser.add_argument("--config", dest="config_path", help="Ruta opcional a fase3_config.json.")
    parser.add_argument("--db", dest="db_path", help="Ruta opcional a negocio.db.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Valida configuración Free-only y esquema SQLite sin salir a red.",
    )
    parser.add_argument(
        "--backup",
        action="store_true",
        help="Genera respaldo atómico WAL-safe de SQLite y opcionalmente lo sube vía rclone.",
    )
    parser.add_argument(
        "--no-upload",
        action="store_true",
        help="Con --backup, realiza únicamente el respaldo local sin ejecutar rclone.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Con --backup, muestra el plan sin crear, borrar ni subir archivos.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Ejecuta un único ciclo de evaluación, conciliación y polling.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Ejecuta el modo `--check` o el servicio continuo con salida limpia ante SIGINT/SIGTERM."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    args = _build_arg_parser().parse_args(argv)
    cfg = load_phase3_config(args.config_path)
    target_db = args.db_path or cfg.db_path

    if args.check:
        return run_preflight_check(cfg, db_path=target_db)

    if args.backup:
        res = run_backup(
            cfg,
            db_path=target_db,
            no_upload=bool(args.no_upload),
            dry_run=bool(args.dry_run),
        )
        if res.ok:
            print(
                f"Backup Fase 3 OK (dry_run={res.dry_run}): archivo={res.backup_path}, "
                f"podados_local={len(res.local_pruned)}, destino_remoto={res.remote_destination or '(omitido)'}"
            )
            return 0
        print(f"Backup Fase 3 ERROR: {res.error}")
        return 1

    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        logger.info("Señal %s recibida; cerrando Fase 3 limpiamente...", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    conn = open_connection(target_db)
    try:
        init_db(conn)
        admins = bootstrap_admin_users(conn, channel=cfg.channel)
        logger.info("Fase 3.2 iniciada (canal=%s, admins_bootstrap=%d).", cfg.channel, admins)

        max_bytes = int(float(cfg.boletas.max_imagen_mb) * 1024 * 1024)
        adapter = TelegramAdapter(conn, max_media_bytes=max_bytes)
        alert_chat_id = resolve_alert_chat_id()
        interval_sec = max(60.0, float(cfg.stock.check_interval_min) * 60.0)
        last_tick = 0.0

        def _periodic_tick() -> None:
            nonlocal last_tick
            now_mono = time.monotonic()
            if last_tick > 0.0 and (now_mono - last_tick) < interval_sec:
                return
            last_tick = now_mono
            try:
                evaluate_inventory(conn, cfg, adapter=adapter, chat_id=alert_chat_id)
                reconcile_pending_receipts(conn, cfg, adapter=adapter, chat_id=alert_chat_id)
            except Exception as exc:
                logger.error("Error en tick periódico de Fase 3: %s", exc)

        def _on_event(event) -> None:
            handle_incoming_event(conn, cfg, event, adapter)

        if args.once:
            _periodic_tick()
            adapter.poll_once(_on_event, timeout_sec=1)
            return 0

        adapter.run_forever(_on_event, stop_event=stop_event, on_tick=_periodic_tick)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
