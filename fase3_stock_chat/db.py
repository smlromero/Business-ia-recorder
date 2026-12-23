"""Inicialización idempotente del esquema SQLite (WAL + Kardex) y backup atómico."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Union


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS productos (
    id_producto TEXT PRIMARY KEY,
    nombre_estandar TEXT NOT NULL,
    nombre_key TEXT UNIQUE NOT NULL,
    categoria TEXT,
    presentacion TEXT,
    precio_venta_ref REAL,
    costo_unitario_ref REAL,
    estado TEXT NOT NULL CHECK (estado IN ('AUTO_DETECTADO', 'OFICIAL', 'INACTIVO')),
    controla_stock INTEGER NOT NULL DEFAULT 0 CHECK (controla_stock IN (0, 1)),
    importancia TEXT NOT NULL DEFAULT 'BAJA' CHECK (importancia IN ('ALTA', 'BAJA')),
    lead_time_dias REAL NOT NULL DEFAULT 1,
    margen_seguridad_dias REAL NOT NULL DEFAULT 1,
    ventana_pedido_dias REAL NOT NULL DEFAULT 3,
    stock_minimo_manual REAL NOT NULL DEFAULT 0,
    stock_alerta_manual REAL NOT NULL DEFAULT 0,
    stock_objetivo REAL,
    fecha_inicio_stock TEXT,
    ultima_verificacion_fisica TEXT
);

CREATE TABLE IF NOT EXISTS alias_productos (
    alias_key TEXT PRIMARY KEY,
    id_producto TEXT NOT NULL,
    origen TEXT NOT NULL CHECK (origen IN ('MANUAL', 'AUTO_MAPEO')),
    creado_en TEXT NOT NULL,
    FOREIGN KEY (id_producto) REFERENCES productos(id_producto)
);

CREATE TABLE IF NOT EXISTS alias_proveedor (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ruc_proveedor TEXT NOT NULL DEFAULT '',
    texto_boleta_key TEXT NOT NULL,
    id_producto TEXT NOT NULL,
    factor_conversion REAL NOT NULL CHECK (factor_conversion > 0),
    aprobado_por TEXT,
    aprobado_en TEXT NOT NULL,
    UNIQUE (ruc_proveedor, texto_boleta_key),
    FOREIGN KEY (id_producto) REFERENCES productos(id_producto)
);

CREATE TABLE IF NOT EXISTS eventos_caja (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    evento_uid TEXT UNIQUE NOT NULL,
    archivo_video TEXT,
    fecha TEXT NOT NULL,
    hora TEXT NOT NULL,
    tipo_movimiento TEXT NOT NULL CHECK (
        tipo_movimiento IN ('VENTA', 'INGRESO_MERCADERIA', 'EGRESO_CAJA', 'REVISAR')
    ),
    id_producto TEXT,
    producto_raw TEXT,
    cantidad REAL,
    monto_detectado REAL,
    metodo_pago TEXT CHECK (metodo_pago IN ('EFECTIVO', 'DIGITAL', 'NO_VISIBLE')),
    confianza TEXT CHECK (confianza IN ('ALTA', 'MEDIA', 'BAJA')),
    notas TEXT,
    estado_conciliacion TEXT NOT NULL DEFAULT 'NO_APLICA' CHECK (
        estado_conciliacion IN ('NO_APLICA', 'PENDIENTE', 'CONCILIADO', 'AMBIGUO')
    ),
    stock_aplicado INTEGER NOT NULL DEFAULT 0 CHECK (stock_aplicado IN (0, 1)),
    creado_en TEXT NOT NULL,
    FOREIGN KEY (id_producto) REFERENCES productos(id_producto)
);

CREATE TABLE IF NOT EXISTS movimientos_stock (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    id_producto TEXT NOT NULL,
    tipo TEXT NOT NULL CHECK (
        tipo IN ('INVENTARIO_INICIAL', 'VENTA_IA', 'INGRESO_COMPRA', 'AJUSTE_CONTEO', 'MERMA', 'REVERSION')
    ),
    delta_unidades REAL NOT NULL,
    costo_unitario REAL,
    referencia_tipo TEXT CHECK (
        referencia_tipo IS NULL OR referencia_tipo IN (
            'evento_caja', 'comprobante', 'chat_cmd', 'micro_verif', 'reversion'
        )
    ),
    referencia_id TEXT,
    usuario_id TEXT,
    nota TEXT,
    creado_en TEXT NOT NULL,
    FOREIGN KEY (id_producto) REFERENCES productos(id_producto)
);

CREATE TABLE IF NOT EXISTS comprobantes_compra (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ruc_proveedor TEXT,
    razon_social TEXT,
    serie_numero TEXT,
    fecha_emision TEXT,
    moneda TEXT NOT NULL DEFAULT 'PEN',
    monto_total REAL,
    items_json TEXT NOT NULL DEFAULT '[]',
    estado_stock TEXT NOT NULL CHECK (
        estado_stock IN (
            'PENDIENTE_OCR',
            'PENDIENTE_CONFIRMAR',
            'AUTO_CONFIRMADO',
            'CONFIRMADO_MANUAL',
            'REVERTIDO',
            'RECHAZADO'
        )
    ),
    estado_conciliacion TEXT NOT NULL CHECK (
        estado_conciliacion IN (
            'PENDIENTE_CONCILIAR_CAJA',
            'CONCILIADO',
            'AMBIGUO_CAJA',
            'PAGO_EXTERNO_O_CREDITO',
            'NO_APLICA'
        )
    ),
    egreso_evento_id INTEGER,
    hash_imagen TEXT NOT NULL,
    ruta_imagen_local TEXT,
    caption_texto TEXT,
    cargado_en TEXT,
    motivo_pendiente TEXT,
    canal_origen TEXT,
    usuario_id TEXT,
    creado_en TEXT NOT NULL,
    FOREIGN KEY (egreso_evento_id) REFERENCES eventos_caja(id)
);

CREATE TABLE IF NOT EXISTS estado_alertas (
    id_producto TEXT PRIMARY KEY,
    cuadrante_actual TEXT NOT NULL CHECK (cuadrante_actual IN ('Q1', 'Q2', 'Q3', 'Q4')),
    en_lista_compra INTEGER NOT NULL DEFAULT 0 CHECK (en_lista_compra IN (0, 1)),
    modo_calculo TEXT NOT NULL CHECK (modo_calculo IN ('MANUAL', 'AUTO')),
    dias_cobertura_calc REAL,
    estado_operativo TEXT NOT NULL CHECK (
        estado_operativo IN ('NORMAL', 'ALERTADO', 'PEDIDO_EN_CAMINO', 'POSPUESTO_24H')
    ),
    ultima_alerta_en TEXT,
    silenciado_hasta TEXT,
    stock_en_ultima_alerta REAL,
    ultima_micro_verif_en TEXT,
    FOREIGN KEY (id_producto) REFERENCES productos(id_producto)
);

CREATE TABLE IF NOT EXISTS usuarios_autorizados (
    canal TEXT NOT NULL,
    usuario_externo_id TEXT NOT NULL,
    nombre TEXT,
    rol TEXT NOT NULL CHECK (rol IN ('ADMIN', 'OPERADOR', 'SOLO_LECTURA')),
    activo INTEGER NOT NULL DEFAULT 1 CHECK (activo IN (0, 1)),
    PRIMARY KEY (canal, usuario_externo_id)
);

CREATE TABLE IF NOT EXISTS interacciones_pendientes (
    token TEXT PRIMARY KEY,
    tipo TEXT NOT NULL CHECK (
        tipo IN (
            'CONFIRMAR_BOLETA',
            'DESHACER_BOLETA',
            'PEDIDO_EN_CAMINO',
            'POSPONER_ALERTA',
            'MICRO_VERIF',
            'ELEGIR_EGRESO',
            'CORREGIR_STOCK'
        )
    ),
    payload_json TEXT NOT NULL,
    expira_en TEXT NOT NULL,
    resuelto INTEGER NOT NULL DEFAULT 0 CHECK (resuelto IN (0, 1))
);

CREATE TABLE IF NOT EXISTS estado_sistema (
    clave TEXT PRIMARY KEY,
    valor TEXT NOT NULL,
    actualizado_en TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_movimientos_stock_producto_fecha
    ON movimientos_stock (id_producto, creado_en);

CREATE INDEX IF NOT EXISTS idx_eventos_caja_fecha_tipo
    ON eventos_caja (fecha, tipo_movimiento);

CREATE INDEX IF NOT EXISTS idx_eventos_caja_conciliacion
    ON eventos_caja (estado_conciliacion);

CREATE INDEX IF NOT EXISTS idx_comprobantes_hash_imagen
    ON comprobantes_compra (hash_imagen);

CREATE INDEX IF NOT EXISTS idx_comprobantes_conciliacion
    ON comprobantes_compra (estado_conciliacion);

CREATE INDEX IF NOT EXISTS idx_comprobantes_estado_stock
    ON comprobantes_compra (estado_stock);

CREATE UNIQUE INDEX IF NOT EXISTS idx_comprobantes_ruc_serie_confirmados
    ON comprobantes_compra (ruc_proveedor, serie_numero)
    WHERE ruc_proveedor IS NOT NULL AND TRIM(ruc_proveedor) <> ''
      AND serie_numero IS NOT NULL AND TRIM(serie_numero) <> ''
      AND estado_stock IN ('AUTO_CONFIRMADO', 'CONFIRMADO_MANUAL');

CREATE TRIGGER IF NOT EXISTS trg_movimientos_stock_no_update
BEFORE UPDATE ON movimientos_stock
BEGIN
    SELECT RAISE(ABORT, 'Kardex inmutable: no se permite UPDATE en movimientos_stock');
END;

CREATE TRIGGER IF NOT EXISTS trg_movimientos_stock_no_delete
BEFORE DELETE ON movimientos_stock
BEGIN
    SELECT RAISE(ABORT, 'Kardex inmutable: no se permite DELETE en movimientos_stock');
END;
"""


def configure_connection(conn: sqlite3.Connection) -> sqlite3.Connection:
    """Aplica los PRAGMAs obligatorios de WAL, integridad referencial y timeout."""
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


def open_connection(db_path: Union[str, Path]) -> sqlite3.Connection:
    """Abre una conexión SQLite creando directorios padre si corresponde."""
    raw_path = str(db_path).strip()
    is_uri = raw_path.startswith("file:")
    if raw_path != ":memory:" and not is_uri:
        Path(raw_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(raw_path, uri=is_uri)
    return configure_connection(conn)


_COMPROBANTES_ADDITIVE_COLUMNS = (
    ("ruta_imagen_local", "TEXT"),
    ("caption_texto", "TEXT"),
    ("cargado_en", "TEXT"),
    ("motivo_pendiente", "TEXT"),
)


def _ensure_additive_columns(conn: sqlite3.Connection) -> None:
    """Agrega de forma idempotente columnas aditivas en bases SQLite creadas previamente."""
    rows = conn.execute("PRAGMA table_info(comprobantes_compra);").fetchall()
    existing = {str(r[1]) for r in rows}
    for col_name, col_type in _COMPROBANTES_ADDITIVE_COLUMNS:
        if col_name not in existing:
            conn.execute(f"ALTER TABLE comprobantes_compra ADD COLUMN {col_name} {col_type};")


def init_db(target: Union[str, Path, sqlite3.Connection]) -> None:
    """Crea de forma idempotente todas las tablas, índices y triggers del esquema Fase 3."""
    owns_conn = not isinstance(target, sqlite3.Connection)
    conn = open_connection(target) if owns_conn else configure_connection(target)
    try:
        conn.executescript(SCHEMA_SQL)
        _ensure_additive_columns(conn)
        # Reaplicar PRAGMAs tras executescript para asegurar foreign_keys y busy_timeout activos
        configure_connection(conn)
        conn.commit()
    finally:
        if owns_conn:
            conn.close()


def _cleanup_temp_sqlite_files(tmp_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{tmp_path}{suffix}")
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass


def backup_database(
    source: Union[str, Path, sqlite3.Connection],
    dest_path: Union[str, Path],
) -> Path:
    """Genera un respaldo íntegro y atómico usando `sqlite3.Connection.backup()`."""
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.stem}_tmp_",
        suffix=".db",
        dir=str(dest.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    owns_src = not isinstance(source, sqlite3.Connection)
    src_conn = open_connection(source) if owns_src else source
    dst_conn: sqlite3.Connection | None = None
    replaced = False
    try:
        dst_conn = sqlite3.connect(str(tmp_path))
        src_conn.backup(dst_conn)
        row = dst_conn.execute("PRAGMA integrity_check;").fetchone()
        status = str(row[0]).strip().lower() if row else ""
        if status != "ok":
            raise RuntimeError(f"El respaldo SQLite no superó integrity_check: {status!r}")
        dst_conn.commit()
        dst_conn.close()
        dst_conn = None

        for suffix in ("-wal", "-shm"):
            try:
                Path(f"{tmp_path}{suffix}").unlink(missing_ok=True)
            except OSError:
                pass

        os.replace(str(tmp_path), str(dest))
        replaced = True
        return dest
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if owns_src:
            src_conn.close()
        if not replaced:
            _cleanup_temp_sqlite_files(tmp_path)
