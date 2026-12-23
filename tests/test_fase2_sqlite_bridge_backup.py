"""Pruebas unitarias 100 % offline del puente Fase 2 -> SQLite y backup rotativo con rclone."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import gzip
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fase2_analizador.config import AnalyzerConfig, load_config
from fase2_analizador.prompt_builder import attach_event_uids
from fase2_analizador.sqlite_bridge import resolve_sqlite_db_path, sync_video_events_to_sqlite
from fase3_stock_chat.backup import (
    resolve_rclone_destination,
    run_backup,
    validate_rclone_destination,
)
from fase3_stock_chat.config import Phase3Config, load_phase3_config
from fase3_stock_chat.db import configure_connection, init_db, open_connection
from fase3_stock_chat.ledger import append_stock_movement, get_current_stock
from fase3_stock_chat.runner import main as fase3_main


REPO_ROOT = Path(__file__).resolve().parent.parent


def _import_analyzer_helpers():
    """Importa utilidades de `analyzer.py` tolerando entornos sin PyAV/Pillow."""
    try:
        from fase2_analizador import analyzer

        return analyzer
    except ModuleNotFoundError:
        stub_av = SimpleNamespace(error=SimpleNamespace(InvalidDataError=Exception, FFmpegError=Exception))
        stub_pil = SimpleNamespace(
            Image=SimpleNamespace(),
            ImageDraw=SimpleNamespace(),
            ImageFont=SimpleNamespace(),
        )
        with patch.dict(
            sys.modules,
            {
                "av": stub_av,
                "PIL": stub_pil,
                "PIL.Image": stub_pil.Image,
                "PIL.ImageDraw": stub_pil.ImageDraw,
                "PIL.ImageFont": stub_pil.ImageFont,
            },
        ):
            from fase2_analizador import analyzer

            return analyzer


class TestDbBusyTimeoutAndGitignore(unittest.TestCase):
    """Verifica el orden de PRAGMAs en `db.py` y cobertura de `.gitignore`."""

    def test_busy_timeout_is_set_before_wal_mode(self) -> None:
        executed: list[str] = []

        class RecordingConn:
            row_factory = None

            def execute(self, sql: str):
                executed.append(sql.strip().upper())
                return None

        configure_connection(RecordingConn())  # type: ignore[arg-type]
        idx_timeout = next(i for i, s in enumerate(executed) if "BUSY_TIMEOUT" in s)
        idx_wal = next(i for i, s in enumerate(executed) if "JOURNAL_MODE" in s)
        self.assertLess(idx_timeout, idx_wal)

    def test_gitignore_covers_data_backups(self) -> None:
        text = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("data/backups/", text)

    def test_resolve_sqlite_db_path_uses_repo_root_for_relative_paths(self) -> None:
        resolved = resolve_sqlite_db_path("data/negocio.db")
        self.assertEqual(Path(resolved), (REPO_ROOT / "data" / "negocio.db").resolve())


class TestFase2SqliteBridge(unittest.TestCase):
    """Pruebas del puente opt-in Fase 2 -> SQLite, idempotencia y aislamiento de fallos."""

    def test_bridge_disabled_by_default_does_not_create_db_or_import_fase3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "no_debe_existir.db"
            cfg = AnalyzerConfig(sqlite_bridge_enabled=False, sqlite_db_path=str(db_path))
            with patch.dict(sys.modules, {"fase3_stock_chat.db": None, "fase3_stock_chat.ledger": None}):
                res = sync_video_events_to_sqlite(
                    cfg,
                    archivo="caja_test.mp4",
                    fecha="2026-12-23",
                    hora_inicio_bloque="10:00:00",
                    clean_events=[
                        {
                            "tipo_movimiento": "VENTA",
                            "producto": "Cerveza Pilsen Lata 355ml",
                            "cantidad": 2,
                            "monto_detectado": 8.0,
                        }
                    ],
                )
            self.assertFalse(res.enabled)
            self.assertTrue(res.ok)
            self.assertFalse(db_path.exists())

    def test_phase2_config_example_has_bridge_disabled(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_config(str(REPO_ROOT / "fase2_config.example.json"))
        self.assertFalse(cfg.sqlite_bridge_enabled)
        self.assertEqual(cfg.sqlite_db_path, "data/negocio.db")

    def test_bridge_enabled_rules_idempotency_and_no_uid_in_sheets(self) -> None:
        analyzer = _import_analyzer_helpers()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "negocio.db"
            conn = open_connection(db_path)
            try:
                init_db(conn)
                with conn:
                    conn.execute(
                        """
                        INSERT INTO productos (
                            id_producto, nombre_estandar, nombre_key,
                            estado, controla_stock, importancia, stock_minimo_manual
                        ) VALUES (
                            'PROD-0001', 'Cerveza Pilsen Lata 355ml',
                            'cerveza pilsen lata 355ml', 'OFICIAL', 1, 'ALTA', 6
                        );
                        """
                    )
                    conn.execute(
                        """
                        INSERT INTO productos (
                            id_producto, nombre_estandar, nombre_key,
                            estado, controla_stock, importancia, stock_minimo_manual
                        ) VALUES (
                            'PROD-0002', 'Snack Nuevo Sin Oficializar',
                            'snack nuevo sin oficializar', 'AUTO_DETECTADO', 1, 'BAJA', 0
                        );
                        """
                    )
                    append_stock_movement(
                        conn,
                        id_producto="PROD-0001",
                        tipo="INVENTARIO_INICIAL",
                        delta_unidades=20,
                        creado_en="2026-12-23T00:00:00-05:00",
                    )
                    append_stock_movement(
                        conn,
                        id_producto="PROD-0002",
                        tipo="INVENTARIO_INICIAL",
                        delta_unidades=10,
                        creado_en="2026-12-23T00:00:00-05:00",
                    )
            finally:
                conn.close()

            clean_events = [
                {
                    "tipo_movimiento": "VENTA",
                    "producto": "Cerveza Pilsen Lata 355ml",
                    "cantidad": 3,
                    "monto_detectado": 12.0,
                    "metodo_pago": "EFECTIVO",
                    "confianza": "ALTA",
                    "segundo_en_clip": 10,
                    "_clip_offset_sec": 0.0,
                    "_abs_start_sec": 10.0,
                },
                {
                    "tipo_movimiento": "VENTA",
                    "producto": "Cerveza Pilsen Lata 355ml",
                    "cantidad": 1,
                    "monto_detectado": 4.0,
                    "metodo_pago": "EFECTIVO",
                    "confianza": "ALTA",
                    "segundo_en_clip": 60,
                    "_clip_offset_sec": 0.0,
                    "_abs_start_sec": 60.0,
                },
                {
                    "tipo_movimiento": "VENTA",
                    "producto": "Cerveza Pilsen Lata 355ml",
                    "cantidad": 1,
                    "monto_detectado": 4.0,
                    "metodo_pago": "EFECTIVO",
                    "confianza": "ALTA",
                    "segundo_en_clip": 60,
                    "_clip_offset_sec": 0.0,
                    "_abs_start_sec": 60.0,
                },
                {
                    "tipo_movimiento": "VENTA",
                    "producto": "Snack Nuevo Sin Oficializar",
                    "cantidad": 2,
                    "monto_detectado": 6.0,
                    "metodo_pago": "DIGITAL",
                    "confianza": "ALTA",
                    "segundo_en_clip": 90,
                    "_clip_offset_sec": 0.0,
                    "_abs_start_sec": 90.0,
                },
                {
                    "tipo_movimiento": "VENTA",
                    "producto": "Cerveza Pilsen Lata 355ml",
                    "cantidad": 0,
                    "monto_detectado": 5.0,
                    "metodo_pago": "NO_VISIBLE",
                    "confianza": "MEDIA",
                    "segundo_en_clip": 120,
                    "_clip_offset_sec": 0.0,
                    "_abs_start_sec": 120.0,
                },
                {
                    "tipo_movimiento": "INGRESO_MERCADERIA",
                    "producto": "Cerveza Pilsen Lata 355ml",
                    "cantidad": 12,
                    "monto_detectado": None,
                    "metodo_pago": "NO_VISIBLE",
                    "confianza": "ALTA",
                    "segundo_en_clip": 150,
                    "_clip_offset_sec": 0.0,
                    "_abs_start_sec": 150.0,
                },
                {
                    "tipo_movimiento": "EGRESO_CAJA",
                    "producto": "Pago hielo",
                    "cantidad": 1,
                    "monto_detectado": 15.0,
                    "metodo_pago": "EFECTIVO",
                    "confianza": "ALTA",
                    "segundo_en_clip": 180,
                    "_clip_offset_sec": 0.0,
                    "_abs_start_sec": 180.0,
                },
                {
                    "tipo_movimiento": "VENTA",
                    "producto": "   ",
                    "cantidad": 1,
                    "monto_detectado": 2.0,
                    "metodo_pago": "EFECTIVO",
                    "confianza": "BAJA",
                    "segundo_en_clip": 210,
                    "_clip_offset_sec": 0.0,
                    "_abs_start_sec": 210.0,
                },
                {
                    "tipo_movimiento": "VENTA",
                    "producto": "Producto Nuevo Camara 500ml",
                    "cantidad": 1,
                    "monto_detectado": 3.5,
                    "metodo_pago": "EFECTIVO",
                    "confianza": "ALTA",
                    "segundo_en_clip": 240,
                    "_clip_offset_sec": 0.0,
                    "_abs_start_sec": 240.0,
                },
            ]
            clean_events = attach_event_uids("caja_01.mp4", "2026-12-23", "10:00:00", clean_events)
            sheet_rows = analyzer._build_movement_rows("caja_01.mp4", "2026-12-23", "10:00:00", clean_events)
            for row in sheet_rows:
                self.assertEqual(len(row), 11)
                self.assertFalse(any("ev_" in str(cell) for cell in row))

            cfg = AnalyzerConfig(
                sqlite_bridge_enabled=True,
                sqlite_db_path=str(db_path),
                timezone="America/Lima",
            )
            res1 = sync_video_events_to_sqlite(
                cfg,
                archivo="caja_01.mp4",
                fecha="2026-12-23",
                hora_inicio_bloque="10:00:00",
                clean_events=clean_events,
            )
            res2 = sync_video_events_to_sqlite(
                cfg,
                archivo="caja_01.mp4",
                fecha="2026-12-23",
                hora_inicio_bloque="10:00:00",
                clean_events=clean_events,
            )
            self.assertTrue(res1.ok)
            self.assertEqual(res1.inserted, len(clean_events))
            self.assertEqual(res1.duplicates, 0)
            self.assertTrue(res2.ok)
            self.assertEqual(res2.inserted, 0)
            self.assertEqual(res2.duplicates, len(clean_events))

            check = open_connection(db_path)
            try:
                self.assertFalse(check.in_transaction)
                # PROD-0001: 20 - (3 + 1 + 1) = 15 (cantidad=0 y INGRESO_MERCADERIA no alteran stock)
                self.assertEqual(get_current_stock(check, "PROD-0001"), 15.0)
                # PROD-0002 es AUTO_DETECTADO -> no debe descontar stock aunque tenga controla_stock=1
                self.assertEqual(get_current_stock(check, "PROD-0002"), 10.0)
                p1 = check.execute(
                    "SELECT estado, controla_stock, stock_minimo_manual FROM productos WHERE id_producto = 'PROD-0001';"
                ).fetchone()
                self.assertEqual((p1["estado"], p1["controla_stock"], p1["stock_minimo_manual"]), ("OFICIAL", 1, 6.0))
                egreso = check.execute(
                    "SELECT estado_conciliacion FROM eventos_caja WHERE tipo_movimiento = 'EGRESO_CAJA';"
                ).fetchone()
                self.assertEqual(egreso["estado_conciliacion"], "PENDIENTE")
                qty_bad = check.execute(
                    "SELECT tipo_movimiento, stock_aplicado, notas FROM eventos_caja WHERE cantidad = 0;"
                ).fetchone()
                self.assertEqual(qty_bad["tipo_movimiento"], "VENTA")
                self.assertEqual(qty_bad["stock_aplicado"], 0)
                self.assertIn("[REVISAR_CANTIDAD]", qty_bad["notas"])
                blank = check.execute(
                    "SELECT COUNT(*) FROM productos WHERE TRIM(nombre_estandar) = '';"
                ).fetchone()[0]
                self.assertEqual(blank, 0)
            finally:
                check.close()

    def test_bridge_failure_is_isolated_and_does_not_abort_sheets(self) -> None:
        cfg = AnalyzerConfig(sqlite_bridge_enabled=True, sqlite_db_path=":memory:")
        with patch("fase3_stock_chat.db.open_connection", side_effect=sqlite3.OperationalError("database is locked")):
            res = sync_video_events_to_sqlite(
                cfg,
                archivo="caja_lock.mp4",
                fecha="2026-12-23",
                hora_inicio_bloque="10:00:00",
                clean_events=[
                    {
                        "tipo_movimiento": "VENTA",
                        "producto": "Cerveza Pilsen Lata 355ml",
                        "cantidad": 1,
                        "monto_detectado": 4.0,
                    }
                ],
            )
        self.assertTrue(res.enabled)
        self.assertFalse(res.ok)
        self.assertIn("database is locked", res.error)

    def test_analyzer_dry_run_never_invokes_sqlite_bridge(self) -> None:
        analyzer = _import_analyzer_helpers()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "dryrun.db"
            cfg = AnalyzerConfig(
                drive_folder_id="dummy-drive",
                spreadsheet_id="dummy-sheet",
                sqlite_bridge_enabled=True,
                sqlite_db_path=str(db_path),
            )
            fake_row = analyzer.IndexVideoRow(
                fecha="2026-12-23",
                hora_inicio="10:00:00",
                hora_fin="10:30:00",
                duracion_min=30.0,
                tamano_mb=10.0,
                calidad="1080p",
                audio="OK",
                archivo="caja_dry.mp4",
                ruta_completa="2026-12-23/caja_dry.mp4",
                subido_drive="SI",
                analizado_ia="NO",
            )
            fake_pv = analyzer.PreparedVideo(
                row=fake_row,
                video_dir=Path(tmp),
                video_path=Path(tmp) / "caja_dry.mp4",
                audio=SimpleNamespace(status="OK"),
                duration_sec=1800.0,
                actual_dur_min=30.0,
                active_minutes=30.0,
                start_dt=datetime(2026, 12, 23, 10, 0, 0),
            )
            fake_drive = SimpleNamespace(read_index_general=lambda _wd: ("id", [fake_row], ""))
            fake_sheets = SimpleNamespace(load_processed_videos=lambda: set(), load_catalog=lambda: [])

            with (
                patch.object(analyzer, "load_config", return_value=cfg),
                patch.object(analyzer, "DriveSync", return_value=fake_drive),
                patch.object(analyzer, "SheetsStore", return_value=fake_sheets),
                patch.object(analyzer, "_prepare_video", return_value=fake_pv),
                patch.object(analyzer, "sync_video_events_to_sqlite") as mock_bridge,
            ):
                code = analyzer.main(["--dry-run"])
            self.assertEqual(code, 0)
            mock_bridge.assert_not_called()
            self.assertFalse(db_path.exists())


class TestBackupAndRclone(unittest.TestCase):
    """Pruebas offline de snapshots WAL-safe, retención local/remota y CLI `--backup`."""

    def _create_sample_db(self, db_path: Path) -> None:
        conn = open_connection(db_path)
        try:
            init_db(conn)
            with conn:
                conn.execute(
                    """
                    INSERT INTO productos (id_producto, nombre_estandar, nombre_key, estado, controla_stock, importancia)
                    VALUES ('PROD-0001', 'Cerveza Pilsen Lata 355ml', 'cerveza pilsen lata 355ml', 'OFICIAL', 1, 'ALTA');
                    """
                )
                append_stock_movement(
                    conn,
                    id_producto="PROD-0001",
                    tipo="INVENTARIO_INICIAL",
                    delta_unidades=15,
                    creado_en="2026-12-23T00:00:00-05:00",
                )
        finally:
            conn.close()

    def test_rclone_destination_resolution_and_root_rejection(self) -> None:
        self.assertEqual(
            resolve_rclone_destination("gdrive", "Backups_Fase3_DB"),
            "gdrive:Backups_Fase3_DB",
        )
        self.assertEqual(
            resolve_rclone_destination("gdrive:Backups_Fase3_DB", "Ignorar"),
            "gdrive:Backups_Fase3_DB",
        )
        self.assertEqual(
            resolve_rclone_destination("gdrive:", "Backups_Fase3_DB"),
            "gdrive:Backups_Fase3_DB",
        )
        self.assertIsNone(resolve_rclone_destination("", "Backups_Fase3_DB"))

        for bad in ("", "gdrive", "gdrive:", "gdrive:/", "gdrive:///", ":carpeta", "gdrive:../otra"):
            with self.assertRaises(ValueError):
                validate_rclone_destination(bad)

    def test_local_backup_gzip_and_retention_min_keep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "negocio.db"
            backups_dir = Path(tmp) / "backups"
            self._create_sample_db(db_path)
            backups_dir.mkdir(parents=True, exist_ok=True)

            old_names = [
                "negocio_20261101_040000Z.db.gz",
                "negocio_20261102_040000Z.db.gz",
                "negocio_20261103_040000Z.db.gz",
                "negocio_20261104_040000Z.db.gz",
            ]
            for name in old_names:
                (backups_dir / name).write_bytes(b"old")

            cfg = Phase3Config(db_path=str(db_path))
            cfg.backup.local_dir = str(backups_dir)
            cfg.backup.retencion_dias = 14
            cfg.backup.min_keep_backups = 3
            cfg.backup.compress_gzip = True
            cfg.backup.rclone_remote = ""

            now = datetime(2026, 12, 23, 9, 15, 0, tzinfo=timezone.utc)
            res = run_backup(cfg, now_utc=now)
            self.assertTrue(res.ok)
            self.assertIsNotNone(res.backup_path)
            created = Path(res.backup_path)
            self.assertTrue(created.is_file())
            self.assertTrue(created.name.endswith(".db.gz"))

            # Verificar que se puede descomprimir y consultar
            restored_db = Path(tmp) / "restored.db"
            with gzip.open(str(created), "rb") as src, restored_db.open("wb") as dst:
                dst.write(src.read())
            check = open_connection(restored_db)
            try:
                self.assertEqual(get_current_stock(check, "PROD-0001"), 15.0)
            finally:
                check.close()

            remaining = sorted(p.name for p in backups_dir.iterdir() if p.is_file())
            self.assertEqual(len(remaining), 3)
            self.assertIn(created.name, remaining)

    def test_failed_integrity_check_cleans_tmp_and_keeps_previous_backups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "negocio.db"
            backups_dir = Path(tmp) / "backups"
            self._create_sample_db(db_path)
            backups_dir.mkdir(parents=True, exist_ok=True)
            prev = backups_dir / "negocio_20261101_040000Z.db"
            prev.write_bytes(b"backup-previo")

            cfg = Phase3Config(db_path=str(db_path))
            cfg.backup.local_dir = str(backups_dir)
            cfg.backup.retencion_dias = 1
            cfg.backup.min_keep_backups = 1

            with patch("fase3_stock_chat.backup.verify_sqlite_integrity", side_effect=RuntimeError("corrupto")):
                res = run_backup(cfg, no_upload=True)

            self.assertFalse(res.ok)
            self.assertTrue(prev.is_file())
            leftovers = [p.name for p in backups_dir.iterdir() if ".tmp" in p.name]
            self.assertEqual(leftovers, [])

    def test_rclone_copy_and_delete_exact_args_and_error_preserves_local(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "negocio.db"
            backups_dir = Path(tmp) / "backups"
            self._create_sample_db(db_path)

            cfg = Phase3Config(db_path=str(db_path))
            cfg.backup.local_dir = str(backups_dir)
            cfg.backup.rclone_remote = "gdrive"
            cfg.backup.rclone_folder = "Backups_Fase3_DB"
            cfg.backup.retencion_dias = 14
            cfg.backup.rclone_timeout_sec = 30

            calls: list[tuple[list[str], dict]] = []

            def fake_run(cmd, **kwargs):
                calls.append((list(cmd), dict(kwargs)))
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch("fase3_stock_chat.backup.subprocess.run", side_effect=fake_run):
                res = run_backup(cfg, now_utc=datetime(2026, 12, 23, 9, 15, 0, tzinfo=timezone.utc))

            self.assertTrue(res.ok)
            self.assertTrue(res.remote_ok)
            self.assertTrue(res.remote_pruned)
            self.assertEqual(len(calls), 2)
            copy_cmd, copy_kw = calls[0]
            del_cmd, del_kw = calls[1]
            self.assertFalse(copy_kw.get("shell", True))
            self.assertFalse(del_kw.get("shell", True))
            self.assertEqual(copy_cmd[0:2], ["rclone", "copy"])
            self.assertEqual(copy_cmd[3], "gdrive:Backups_Fase3_DB")
            self.assertEqual(
                del_cmd,
                [
                    "rclone",
                    "delete",
                    "gdrive:Backups_Fase3_DB",
                    "--min-age",
                    "14d",
                    "--include",
                    "negocio_*.db",
                    "--include",
                    "negocio_*.db.gz",
                    "--max-depth",
                    "1",
                ],
            )

            # Si rclone falla o da timeout, conserva backup local y NO ejecuta delete
            for side_effect in (
                FileNotFoundError("rclone"),
                subprocess.TimeoutExpired(["rclone"], 30),
                subprocess.CompletedProcess(["rclone"], 1, "", "network error"),
            ):
                calls.clear()

                def fake_fail(cmd, **kwargs):
                    calls.append((list(cmd), dict(kwargs)))
                    if isinstance(side_effect, Exception):
                        raise side_effect
                    return side_effect

                with patch("fase3_stock_chat.backup.subprocess.run", side_effect=fake_fail):
                    fail_res = run_backup(cfg, now_utc=datetime(2026, 12, 23, 9, 20, 0, tzinfo=timezone.utc))
                self.assertFalse(fail_res.ok)
                self.assertFalse(fail_res.remote_pruned)
                self.assertTrue(Path(fail_res.backup_path).is_file())
                self.assertEqual(len(calls), 1)

    def test_cli_check_backup_dry_run_and_no_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "negocio.db"
            backups_dir = Path(tmp) / "backups"
            with patch.dict(
                os.environ,
                {"FASE3_BACKUP_LOCAL_DIR": str(backups_dir)},
                clear=True,
            ):
                self.assertEqual(
                    fase3_main(["--config", str(REPO_ROOT / "fase3_config.example.json"), "--db", str(db_path), "--check"]),
                    0,
                )
                self.assertEqual(
                    fase3_main(["--config", str(REPO_ROOT / "fase3_config.example.json"), "--db", str(db_path), "--backup", "--dry-run"]),
                    0,
                )
                self.assertFalse(backups_dir.exists())
                self.assertEqual(
                    fase3_main(["--config", str(REPO_ROOT / "fase3_config.example.json"), "--db", str(db_path), "--backup", "--no-upload"]),
                    0,
                )
                self.assertTrue(any(backups_dir.iterdir()))

    def test_phase3_example_config_includes_backup_keys(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_phase3_config(REPO_ROOT / "fase3_config.example.json")
        self.assertEqual(cfg.backup.local_dir, "data/backups")
        self.assertEqual(cfg.backup.rclone_remote, "")
        self.assertEqual(cfg.backup.rclone_folder, "Backups_Fase3_DB")
        self.assertEqual(cfg.backup.retencion_dias, 14)
        self.assertEqual(cfg.backup.min_keep_backups, 3)
        self.assertFalse(cfg.backup.compress_gzip)
        self.assertEqual(cfg.backup.rclone_timeout_sec, 120)


if __name__ == "__main__":
    unittest.main()
