"""Importador externo (CSV/JSON) de productos semilla hacia SQLite sin tocar el Kardex."""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from .config import load_phase3_config
from .db import init_db, open_connection
from .ledger import normalize_product_key


_VALID_ESTADOS = frozenset({"AUTO_DETECTADO", "OFICIAL", "INACTIVO"})
_VALID_IMPORTANCIAS = frozenset({"ALTA", "BAJA"})
_TRUTHY = frozenset({"1", "true", "yes", "si", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


@dataclass(frozen=True)
class SeedImportResult:
    """Resumen de la importación de productos semilla."""

    insertados: int
    actualizados: int
    omitidos: int
    total_procesados: int


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    return False


def _parse_optional_str(value: Any) -> Optional[str]:
    if _is_missing(value):
        return None
    return str(value).strip()


def _parse_optional_float(value: Any, field_name: str) -> Optional[float]:
    if _is_missing(value):
        return None
    if isinstance(value, bool):
        raise ValueError(f"Valor numérico inválido en '{field_name}': {value!r}")
    try:
        parsed = float(str(value).strip()) if isinstance(value, str) else float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Valor numérico inválido en '{field_name}': {value!r}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"Valor numérico no finito en '{field_name}': {value!r}")
    return parsed


def _parse_optional_bool_int(value: Any, field_name: str) -> Optional[int]:
    if _is_missing(value):
        return None
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)) and value in (0, 1):
        return int(value)
    cleaned = str(value).strip().lower()
    if cleaned in _TRUTHY:
        return 1
    if cleaned in _FALSY:
        return 0
    raise ValueError(f"Valor booleano inválido en '{field_name}': {value!r}")


def _next_product_id(conn: sqlite3.Connection) -> str:
    rows = conn.execute("SELECT id_producto FROM productos;").fetchall()
    max_num = 0
    for row in rows:
        match = re.search(r"(\d+)$", str(row[0] or ""))
        if match:
            max_num = max(max_num, int(match.group(1)))
    return f"PROD-{max_num + 1:04d}"


def load_seed_records(file_path: Union[str, Path]) -> List[Dict[str, Any]]:
    """Lee registros de productos desde un archivo CSV (UTF-8/BOM) o JSON."""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"No se encontró el archivo semilla: {path}")

    suffix = path.suffix.lower()
    if suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            if not reader.fieldnames:
                return []
            return [dict(row) for row in reader]

    if suffix == ".json":
        with path.open("r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
        if isinstance(data, list):
            return [dict(item) for item in data if isinstance(item, dict)]
        if isinstance(data, dict) and isinstance(data.get("productos"), list):
            return [dict(item) for item in data["productos"] if isinstance(item, dict)]
        raise ValueError("El JSON semilla debe ser una lista de productos o un objeto con clave 'productos'.")

    raise ValueError(f"Formato semilla no soportado: {path.suffix!r} (usa .csv o .json).")


def _normalize_estado(raw_estado: Any, default_estado: str) -> str:
    parsed = _parse_optional_str(raw_estado)
    value = parsed.upper() if parsed is not None else default_estado
    if value not in _VALID_ESTADOS:
        raise ValueError(f"Estado de producto inválido: {value!r}")
    return value


def _normalize_importancia(raw_importancia: Any, default_importancia: str) -> str:
    parsed = _parse_optional_str(raw_importancia)
    value = parsed.upper() if parsed is not None else default_importancia
    if value not in _VALID_IMPORTANCIAS:
        raise ValueError(f"Importancia de producto inválida: {value!r}")
    return value


def _extract_precio_venta(record: Dict[str, Any]) -> Optional[float]:
    if "precio_venta_ref" in record and not _is_missing(record.get("precio_venta_ref")):
        return _parse_optional_float(record.get("precio_venta_ref"), "precio_venta_ref")
    if "precio_referencia" in record and not _is_missing(record.get("precio_referencia")):
        return _parse_optional_float(record.get("precio_referencia"), "precio_referencia")
    return None


def import_seed_products(
    conn: sqlite3.Connection,
    records: Sequence[Dict[str, Any]],
    *,
    default_estado: str = "OFICIAL",
    default_controla_stock: int = 1,
    default_importancia: str = "ALTA",
) -> SeedImportResult:
    """Ejecuta upsert seguro de metadatos en `productos` sin insertar `INVENTARIO_INICIAL`."""
    def_estado = _normalize_estado(default_estado, "OFICIAL")
    def_importancia = _normalize_importancia(default_importancia, "ALTA")
    def_controla = 1 if int(default_controla_stock) else 0

    insertados = 0
    actualizados = 0
    omitidos = 0

    with conn:
        for rec in records:
            nombre = _parse_optional_str(rec.get("nombre_estandar"))
            if not nombre:
                omitidos += 1
                continue
            nombre_key = normalize_product_key(nombre)
            if not nombre_key:
                omitidos += 1
                continue

            req_id = _parse_optional_str(rec.get("id_producto"))
            estado = _normalize_estado(rec.get("estado"), def_estado)
            importancia = _normalize_importancia(rec.get("importancia"), def_importancia)
            controla_opt = _parse_optional_bool_int(rec.get("controla_stock"), "controla_stock")
            controla_stock = def_controla if controla_opt is None else controla_opt

            categoria = _parse_optional_str(rec.get("categoria"))
            presentacion = _parse_optional_str(rec.get("presentacion"))
            precio_venta_ref = _extract_precio_venta(rec)
            costo_unitario_ref = _parse_optional_float(
                rec.get("costo_unitario_ref"), "costo_unitario_ref"
            )
            lead_time_dias = _parse_optional_float(rec.get("lead_time_dias"), "lead_time_dias")
            margen_seguridad_dias = _parse_optional_float(
                rec.get("margen_seguridad_dias"), "margen_seguridad_dias"
            )
            ventana_pedido_dias = _parse_optional_float(
                rec.get("ventana_pedido_dias"), "ventana_pedido_dias"
            )
            stock_minimo_manual = _parse_optional_float(
                rec.get("stock_minimo_manual"), "stock_minimo_manual"
            )
            stock_alerta_manual = _parse_optional_float(
                rec.get("stock_alerta_manual"), "stock_alerta_manual"
            )
            stock_objetivo = _parse_optional_float(rec.get("stock_objetivo"), "stock_objetivo")
            fecha_inicio_stock = _parse_optional_str(rec.get("fecha_inicio_stock"))
            ultima_verificacion_fisica = _parse_optional_str(rec.get("ultima_verificacion_fisica"))

            existing = None
            if req_id:
                existing = conn.execute(
                    "SELECT * FROM productos WHERE id_producto = ?;",
                    (req_id,),
                ).fetchone()
            if existing is None:
                existing = conn.execute(
                    "SELECT * FROM productos WHERE nombre_key = ?;",
                    (nombre_key,),
                ).fetchone()

            if existing is None:
                new_id = req_id or _next_product_id(conn)
                conn.execute(
                    """
                    INSERT INTO productos (
                        id_producto, nombre_estandar, nombre_key, categoria, presentacion,
                        precio_venta_ref, costo_unitario_ref, estado, controla_stock, importancia,
                        lead_time_dias, margen_seguridad_dias, ventana_pedido_dias,
                        stock_minimo_manual, stock_alerta_manual, stock_objetivo,
                        fecha_inicio_stock, ultima_verificacion_fisica
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        new_id,
                        nombre,
                        nombre_key,
                        categoria,
                        presentacion,
                        precio_venta_ref,
                        costo_unitario_ref,
                        estado,
                        controla_stock,
                        importancia,
                        1.0 if lead_time_dias is None else lead_time_dias,
                        1.0 if margen_seguridad_dias is None else margen_seguridad_dias,
                        3.0 if ventana_pedido_dias is None else ventana_pedido_dias,
                        0.0 if stock_minimo_manual is None else stock_minimo_manual,
                        0.0 if stock_alerta_manual is None else stock_alerta_manual,
                        stock_objetivo,
                        fecha_inicio_stock,
                        ultima_verificacion_fisica,
                    ),
                )
                insertados += 1
            else:
                # Upsert seguro: preserva campos operativos existentes cuando no vienen en el archivo.
                conn.execute(
                    """
                    UPDATE productos
                    SET nombre_estandar = ?,
                        nombre_key = ?,
                        categoria = COALESCE(?, categoria),
                        presentacion = COALESCE(?, presentacion),
                        precio_venta_ref = COALESCE(?, precio_venta_ref),
                        costo_unitario_ref = COALESCE(?, costo_unitario_ref),
                        estado = ?,
                        controla_stock = ?,
                        importancia = ?,
                        lead_time_dias = COALESCE(?, lead_time_dias),
                        margen_seguridad_dias = COALESCE(?, margen_seguridad_dias),
                        ventana_pedido_dias = COALESCE(?, ventana_pedido_dias),
                        stock_minimo_manual = COALESCE(?, stock_minimo_manual),
                        stock_alerta_manual = COALESCE(?, stock_alerta_manual),
                        stock_objetivo = COALESCE(?, stock_objetivo),
                        fecha_inicio_stock = COALESCE(?, fecha_inicio_stock),
                        ultima_verificacion_fisica = COALESCE(?, ultima_verificacion_fisica)
                    WHERE id_producto = ?;
                    """,
                    (
                        nombre,
                        nombre_key,
                        categoria,
                        presentacion,
                        precio_venta_ref,
                        costo_unitario_ref,
                        estado,
                        controla_stock,
                        importancia,
                        lead_time_dias,
                        margen_seguridad_dias,
                        ventana_pedido_dias,
                        stock_minimo_manual,
                        stock_alerta_manual,
                        stock_objetivo,
                        fecha_inicio_stock,
                        ultima_verificacion_fisica,
                        str(existing["id_producto"]),
                    ),
                )
                actualizados += 1

    return SeedImportResult(
        insertados=insertados,
        actualizados=actualizados,
        omitidos=omitidos,
        total_procesados=len(records),
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fase3_stock_chat.seed_loader",
        description="Importa productos semilla desde CSV o JSON hacia SQLite sin tocar el Kardex.",
    )
    parser.add_argument("--file", required=True, dest="seed_file", help="Ruta al archivo CSV o JSON de productos.")
    parser.add_argument("--db", dest="db_path", help="Ruta opcional a negocio.db (sobrescribe la config).")
    parser.add_argument("--config", dest="config_path", help="Ruta opcional a fase3_config.json.")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Punto de entrada CLI para cargar productos iniciales en SQLite."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    cfg = load_phase3_config(args.config_path)
    target_db = args.db_path or cfg.db_path
    records = load_seed_records(args.seed_file)

    conn = open_connection(target_db)
    try:
        init_db(conn)
        result = import_seed_products(conn, records)
    finally:
        conn.close()

    print(
        f"Importación completada en {target_db}: "
        f"insertados={result.insertados}, actualizados={result.actualizados}, "
        f"omitidos={result.omitidos}, total={result.total_procesados}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
