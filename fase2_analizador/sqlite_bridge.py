"""Puente opt-in Fase 2 -> SQLite (`negocio.db`) reutilizando Fase 3 sin duplicar lógica."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
import logging
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .prompt_builder import compute_exact_time


logger = logging.getLogger(__name__)
REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class BridgeSyncResult:
    """Resultado determinístico y aislado de sincronizar eventos hacia SQLite."""

    enabled: bool
    ok: bool
    db_path: str = ""
    inserted: int = 0
    duplicates: int = 0
    stock_movements: int = 0
    auto_products_created: int = 0
    error: str = ""


def resolve_sqlite_db_path(raw_path: str) -> str:
    """Resuelve rutas relativas respecto a la raíz del repositorio (no del `cwd` accidental)."""
    cleaned = str(raw_path or "data/negocio.db").strip() or "data/negocio.db"
    if cleaned == ":memory:" or cleaned.startswith("file:"):
        return cleaned
    path = Path(cleaned)
    if not path.is_absolute():
        return str((REPO_ROOT / path).resolve())
    return str(path)


def _resolve_tz(tz_name: str = "America/Lima") -> tzinfo:
    cleaned = str(tz_name or "America/Lima").strip() or "America/Lima"
    try:
        return ZoneInfo(cleaned)
    except ZoneInfoNotFoundError:
        if cleaned == "America/Lima":
            return timezone(timedelta(hours=-5), name="America/Lima")
        raise


def _next_product_id_sqlite(conn: Any) -> str:
    rows = conn.execute("SELECT id_producto FROM productos;").fetchall()
    max_num = 0
    for row in rows:
        match = re.search(r"(\d+)$", str(row[0] or ""))
        if match:
            max_num = max(max_num, int(match.group(1)))
    return f"PROD-{max_num + 1:04d}"


def _build_catalog_id_lookup(catalog: Optional[Sequence[Dict[str, Any]]], normalize_fn: Any) -> Dict[str, str]:
    lookup: Dict[str, str] = {}
    if not catalog:
        return lookup
    for item in catalog:
        pid = str(item.get("id_producto") or "").strip()
        nombre = str(item.get("nombre_estandar") or "").strip()
        if not pid or not nombre:
            continue
        key = normalize_fn(nombre)
        if key:
            lookup[key] = pid
    return lookup


def _ensure_auto_detected_products(
    conn: Any,
    clean_events: Sequence[Dict[str, Any]],
    *,
    catalog: Optional[Sequence[Dict[str, Any]]],
    normalize_fn: Any,
    resolve_fn: Any,
) -> int:
    """Inserta solo productos nuevos como `AUTO_DETECTADO` sin pisar jamás `OFICIAL` ni `controla_stock`."""
    catalog_ids = _build_catalog_id_lookup(catalog, normalize_fn)
    created = 0
    with conn:
        for ev in clean_events:
            if not isinstance(ev, dict):
                continue
            tipo = str(ev.get("tipo_movimiento") or "").strip().upper()
            if tipo == "EGRESO_CAJA":
                continue
            nombre = str(ev.get("producto") or "").strip()
            if not nombre:
                continue
            nombre_key = normalize_product_key_safe(nombre, normalize_fn)
            if not nombre_key:
                continue

            if resolve_fn(conn, producto_raw=nombre) is not None:
                continue

            preferred_id = catalog_ids.get(nombre_key, "")
            if preferred_id:
                taken = conn.execute(
                    "SELECT 1 FROM productos WHERE id_producto = ?;",
                    (preferred_id,),
                ).fetchone()
                new_id = _next_product_id_sqlite(conn) if taken is not None else preferred_id
            else:
                new_id = _next_product_id_sqlite(conn)

            categoria = str(ev.get("categoria") or "").strip() or "General"
            presentacion = str(ev.get("presentacion") or "").strip() or "Unidad"
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO productos (
                    id_producto, nombre_estandar, nombre_key,
                    categoria, presentacion, estado, controla_stock, importancia
                ) VALUES (?, ?, ?, ?, ?, 'AUTO_DETECTADO', 0, 'BAJA');
                """,
                (new_id, nombre, nombre_key, categoria, presentacion),
            )
            if cursor.rowcount and cursor.rowcount > 0:
                created += 1
    return created


def normalize_product_key_safe(nombre: str, normalize_fn: Any) -> str:
    return str(normalize_fn(nombre) or "").strip()


def _build_ledger_payloads(
    *,
    archivo: str,
    fecha: str,
    hora_inicio_bloque: str,
    clean_events: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    payloads: List[Dict[str, Any]] = []
    for ev in clean_events:
        if not isinstance(ev, dict):
            continue
        offset_sec = float(ev.get("_clip_offset_sec", 0.0) or 0.0)
        seg_ini = float(ev.get("segundo_en_clip", 0) or 0.0)
        hora_exacta = compute_exact_time(
            hora_inicio_bloque,
            offset_sec,
            seg_ini,
            str(ev.get("hora_reloj_camara", "")),
        )
        payload: Dict[str, Any] = {
            "archivo_video": archivo,
            "fecha": fecha,
            "hora": hora_exacta,
            "tipo_movimiento": str(ev.get("tipo_movimiento") or "REVISAR").strip().upper(),
            "producto_raw": str(ev.get("producto") or "").strip(),
            "cantidad": ev.get("cantidad"),
            "monto_detectado": ev.get("monto_detectado"),
            "metodo_pago": str(ev.get("metodo_pago") or "NO_VISIBLE").strip().upper(),
            "confianza": str(ev.get("confianza") or "BAJA").strip().upper(),
            "notas": str(ev.get("notas") or "").strip(),
            "_abs_start_sec": ev.get("_abs_start_sec"),
        }
        explicit_uid = str(ev.get("evento_uid") or "").strip()
        if explicit_uid:
            payload["evento_uid"] = explicit_uid
        payloads.append(payload)
    return payloads


def sync_video_events_to_sqlite(
    cfg: Any,
    *,
    archivo: str,
    fecha: str,
    hora_inicio_bloque: str,
    clean_events: Sequence[Dict[str, Any]],
    catalog: Optional[Sequence[Dict[str, Any]]] = None,
    now_iso: Optional[str] = None,
) -> BridgeSyncResult:
    """Sincroniza eventos de un bloque hacia SQLite en modo *opt-in* y aislado de fallos."""
    if not bool(getattr(cfg, "sqlite_bridge_enabled", False)):
        return BridgeSyncResult(enabled=False, ok=True)

    resolved_db = resolve_sqlite_db_path(str(getattr(cfg, "sqlite_db_path", "data/negocio.db")))
    conn = None
    try:
        # Lazy import estricto: solo se importa Fase 3 cuando el puente está activado.
        from fase3_stock_chat.db import init_db, open_connection
        from fase3_stock_chat.ledger import (
            ingest_cash_events_batch,
            normalize_product_key,
            resolve_product,
        )

        tz = _resolve_tz(str(getattr(cfg, "timezone", "America/Lima")))
        effective_now_iso = str(now_iso or "").strip() or datetime.now(tz).isoformat(timespec="seconds")
        payloads = _build_ledger_payloads(
            archivo=archivo,
            fecha=fecha,
            hora_inicio_bloque=hora_inicio_bloque,
            clean_events=clean_events,
        )

        conn = open_connection(resolved_db)
        init_db(conn)
        created_products = _ensure_auto_detected_products(
            conn,
            clean_events,
            catalog=catalog,
            normalize_fn=normalize_product_key,
            resolve_fn=resolve_product,
        )
        results = ingest_cash_events_batch(conn, payloads, now_iso=effective_now_iso)

        inserted = sum(1 for r in results if r.inserted)
        duplicates = sum(1 for r in results if not r.inserted)
        stock_movements = sum(1 for r in results if r.movimiento_stock_id is not None)
        return BridgeSyncResult(
            enabled=True,
            ok=True,
            db_path=resolved_db,
            inserted=inserted,
            duplicates=duplicates,
            stock_movements=stock_movements,
            auto_products_created=created_products,
        )
    except Exception as exc:
        logger.error(
            "Error en puente Fase 2 -> SQLite (%s) para %s: %s. "
            "Google Sheets y el ciclo continuo no se vieron afectados.",
            resolved_db,
            archivo,
            exc,
        )
        return BridgeSyncResult(
            enabled=True,
            ok=False,
            db_path=resolved_db,
            error=str(exc),
        )
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
