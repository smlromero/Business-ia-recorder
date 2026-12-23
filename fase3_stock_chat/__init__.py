"""Paquete base de Fase 3: SQLite (WAL + Kardex append-only) y carga de productos."""

from __future__ import annotations

from .config import (
    BackupSettings,
    ChatAiSettings,
    Phase3Config,
    ReceiptSettings,
    StockSettings,
    load_phase3_config,
    resolve_default_config_path,
    resolve_gemini_free_api_key,
    validate_phase3_config,
)
from .db import backup_database, configure_connection, init_db, open_connection
from .ledger import (
    EventIngestionResult,
    ResolvedProduct,
    append_stock_movement,
    build_event_uid,
    get_controlled_stocks,
    get_current_stock,
    ingest_cash_event,
    ingest_cash_events_batch,
    normalize_product_key,
    resolve_product,
)
from .seed_loader import SeedImportResult, import_seed_products, load_seed_records

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "BackupSettings",
    "ChatAiSettings",
    "Phase3Config",
    "ReceiptSettings",
    "StockSettings",
    "load_phase3_config",
    "resolve_default_config_path",
    "resolve_gemini_free_api_key",
    "validate_phase3_config",
    "backup_database",
    "configure_connection",
    "init_db",
    "open_connection",
    "EventIngestionResult",
    "ResolvedProduct",
    "append_stock_movement",
    "build_event_uid",
    "get_controlled_stocks",
    "get_current_stock",
    "ingest_cash_event",
    "ingest_cash_events_batch",
    "normalize_product_key",
    "resolve_product",
    "SeedImportResult",
    "import_seed_products",
    "load_seed_records",
]
