"""Pruebas unitarias offline para Fase 3.0 (SQLite, Kardex, semilla y ajustes de Fase 2)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fase2_analizador.prompt_builder import (
    attach_event_uids,
    build_static_system_prompt,
    compute_event_uid,
    deduplicate_overlap_events,
)
from fase2_analizador.sheets_store import plan_catalog_updates
from fase3_stock_chat.config import load_phase3_config
from fase3_stock_chat.db import backup_database, init_db, open_connection
from fase3_stock_chat.ledger import (
    append_stock_movement,
    build_event_uid,
    get_controlled_stocks,
    get_current_stock,
    ingest_cash_event,
    ingest_cash_events_batch,
)
from fase3_stock_chat.seed_loader import import_seed_products, load_seed_records


REPO_ROOT = Path(__file__).resolve().parent.parent


def _import_build_movement_rows():
    """Importa `_build_movement_rows` tolerando entornos sin PyAV/Pillow instalados."""
    try:
        from fase2_analizador.analyzer import _build_movement_rows

        return _build_movement_rows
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
            from fase2_analizador.analyzer import _build_movement_rows

            return _build_movement_rows


class TestPhase3Config(unittest.TestCase):
    """Validación de `fase3_config.example.json` y carga segura sin secretos."""

    def test_example_config_loads_offline_without_gemini_env(self) -> None:
        example_path = REPO_ROOT / "fase3_config.example.json"
        self.assertTrue(example_path.is_file())
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_phase3_config(example_path)

        self.assertEqual(cfg.db_path, "data/negocio.db")
        self.assertEqual(cfg.channel, "telegram")
        self.assertEqual(cfg.timezone, "America/Lima")
        self.assertEqual(cfg.currency, "PEN")
        self.assertEqual(cfg.stock.q3_digest_hora, "21:00")
        self.assertEqual(cfg.stock.q3_digest_cadencia_horas, 48)
        self.assertEqual(cfg.boletas.expiracion_conciliacion_horas, 24)
        self.assertEqual(
            cfg.boletas.palabras_pago_externo,
            ["yape", "transferencia", "credito", "personal"],
        )
        self.assertTrue(cfg.boletas.solo_free)
        self.assertEqual(cfg.boletas.api_key_env, "GEMINI_FREE_API_KEY")
        self.assertTrue(cfg.chat_ia.solo_free)
        self.assertEqual(cfg.chat_ia.api_key_env, "GEMINI_FREE_API_KEY")

    def test_rejects_paid_key_env_when_solo_free_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "fase3_config.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "boletas": {
                            "solo_free": True,
                            "api_key_env": "GEMINI_PAID_KEY_V2",
                        }
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_phase3_config(cfg_file)

    def test_rejects_embedded_secret_key_in_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "fase3_config.json"
            cfg_file.write_text(json.dumps({"api_key": "secreto-no-permitido"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_phase3_config(cfg_file)

    def test_env_override_solo_free_rejects_paid_env(self) -> None:
        example_path = REPO_ROOT / "fase3_config.example.json"
        with patch.dict(
            os.environ,
            {"FASE3_SOLO_FREE": "true", "FASE3_API_KEY_ENV": "GEMINI_PAID_KEY_V2"},
            clear=True,
        ):
            with self.assertRaises(ValueError):
                load_phase3_config(example_path)


class TestDatabaseSchemaAndBackup(unittest.TestCase):
    """Verificación de PRAGMAs WAL, esquema idempotente, triggers Kardex y backup atómico."""

    def test_wal_pragmas_and_idempotent_init_on_temp_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "sub" / "negocio.db"
            init_db(db_path)
            init_db(db_path)  # idempotente

            conn = open_connection(db_path)
            try:
                journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
                foreign_keys = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
                busy_timeout = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])

                self.assertEqual(journal_mode, "wal")
                self.assertEqual(foreign_keys, 1)
                self.assertEqual(busy_timeout, 5000)

                tables = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table';"
                    ).fetchall()
                }
                expected_tables = {
                    "productos",
                    "alias_productos",
                    "alias_proveedor",
                    "eventos_caja",
                    "movimientos_stock",
                    "comprobantes_compra",
                    "estado_alertas",
                    "usuarios_autorizados",
                    "interacciones_pendientes",
                }
                self.assertTrue(expected_tables.issubset(tables))
            finally:
                conn.close()

    def test_comprobantes_pendiente_ocr_and_partial_unique_index(self) -> None:
        conn = open_connection(":memory:")
        try:
            init_db(conn)
            with conn:
                conn.execute(
                    """
                    INSERT INTO comprobantes_compra (
                        ruc_proveedor, serie_numero, estado_stock, estado_conciliacion,
                        hash_imagen, creado_en
                    ) VALUES ('20123456789', 'F001-10', 'PENDIENTE_OCR', 'NO_APLICA', 'h1', '2026-12-23T00:00:00+00:00');
                    """
                )
                conn.execute(
                    """
                    INSERT INTO comprobantes_compra (
                        ruc_proveedor, serie_numero, estado_stock, estado_conciliacion,
                        hash_imagen, creado_en
                    ) VALUES ('20123456789', 'F001-10', 'PENDIENTE_CONFIRMAR', 'NO_APLICA', 'h2', '2026-12-23T00:01:00+00:00');
                    """
                )
                conn.execute(
                    """
                    INSERT INTO comprobantes_compra (
                        ruc_proveedor, serie_numero, estado_stock, estado_conciliacion,
                        hash_imagen, creado_en
                    ) VALUES ('20123456789', 'F001-10', 'AUTO_CONFIRMADO', 'PENDIENTE_CONCILIAR_CAJA', 'h3', '2026-12-23T00:02:00+00:00');
                    """
                )

            with self.assertRaises(sqlite3.IntegrityError):
                with conn:
                    conn.execute(
                        """
                        INSERT INTO comprobantes_compra (
                            ruc_proveedor, serie_numero, estado_stock, estado_conciliacion,
                            hash_imagen, creado_en
                        ) VALUES ('20123456789', 'F001-10', 'CONFIRMADO_MANUAL', 'PENDIENTE_CONCILIAR_CAJA', 'h4', '2026-12-23T00:03:00+00:00');
                        """
                    )
        finally:
            conn.close()

    def test_kardex_triggers_block_update_and_delete(self) -> None:
        conn = open_connection(":memory:")
        try:
            init_db(conn)
            with conn:
                conn.execute(
                    """
                    INSERT INTO productos (id_producto, nombre_estandar, nombre_key, estado, controla_stock, importancia)
                    VALUES ('PROD-0001', 'Cerveza Pilsen Lata 355ml', 'cerveza pilsen lata 355ml', 'OFICIAL', 1, 'ALTA');
                    """
                )
                mov_id = append_stock_movement(
                    conn,
                    id_producto="PROD-0001",
                    tipo="INVENTARIO_INICIAL",
                    delta_unidades=12,
                    creado_en="2026-12-23T00:00:00+00:00",
                )

            with self.assertRaises(sqlite3.IntegrityError):
                with conn:
                    conn.execute("UPDATE movimientos_stock SET delta_unidades = 99 WHERE id = ?;", (mov_id,))

            with self.assertRaises(sqlite3.IntegrityError):
                with conn:
                    conn.execute("DELETE FROM movimientos_stock WHERE id = ?;", (mov_id,))
        finally:
            conn.close()

    def test_backup_database_creates_dirs_atomic_and_restorable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src_db = Path(tmp) / "origen" / "negocio.db"
            dst_db = Path(tmp) / "backups" / "diario" / "negocio_backup.db"
            conn = open_connection(src_db)
            try:
                init_db(conn)
                with conn:
                    conn.execute(
                        """
                        INSERT INTO productos (id_producto, nombre_estandar, nombre_key, estado, controla_stock, importancia)
                        VALUES ('PROD-0001', 'Gaseosa Inca Kola 500ml', 'gaseosa inca kola 500ml', 'OFICIAL', 1, 'ALTA');
                        """
                    )
                    append_stock_movement(
                        conn,
                        id_producto="PROD-0001",
                        tipo="INVENTARIO_INICIAL",
                        delta_unidades=24,
                        creado_en="2026-12-23T00:00:00+00:00",
                    )

                out_path = backup_database(conn, dst_db)
                self.assertEqual(out_path, dst_db)
                self.assertTrue(dst_db.is_file())
                leftovers = [p.name for p in dst_db.parent.iterdir() if "_tmp_" in p.name]
                self.assertEqual(leftovers, [])
            finally:
                conn.close()

            restored = open_connection(dst_db)
            try:
                check = restored.execute("PRAGMA integrity_check;").fetchone()[0]
                self.assertEqual(str(check).lower(), "ok")
                self.assertEqual(get_current_stock(restored, "PROD-0001"), 24.0)
            finally:
                restored.close()


class TestLedgerAndEventUid(unittest.TestCase):
    """Pruebas determinísticas de `evento_uid`, idempotencia y reglas de Kardex."""

    def setUp(self) -> None:
        self.conn = open_connection(":memory:")
        init_db(self.conn)
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO productos (id_producto, nombre_estandar, nombre_key, estado, controla_stock, importancia)
                VALUES ('PROD-0001', 'Cerveza Pilsen Lata 355ml', 'cerveza pilsen lata 355ml', 'OFICIAL', 1, 'ALTA');
                """
            )
            self.conn.execute(
                """
                INSERT INTO productos (id_producto, nombre_estandar, nombre_key, estado, controla_stock, importancia)
                VALUES ('PROD-0002', 'Verdura Camote Bolsa', 'verdura camote bolsa', 'OFICIAL', 0, 'BAJA');
                """
            )
            self.conn.execute(
                """
                INSERT INTO alias_productos (alias_key, id_producto, origen, creado_en)
                VALUES ('pilsen lata', 'PROD-0001', 'MANUAL', '2026-12-23T00:00:00+00:00');
                """
            )
            append_stock_movement(
                self.conn,
                id_producto="PROD-0001",
                tipo="INVENTARIO_INICIAL",
                delta_unidades=20,
                creado_en="2026-12-23T00:00:00+00:00",
            )

    def tearDown(self) -> None:
        self.conn.close()

    def test_event_uid_parity_and_negative_zero_normalization(self) -> None:
        uid_f3_pos = build_event_uid(
            archivo_video=r"D:\Grabaciones\2026-12-23\caja_test.mp4",
            fecha="2026-12-23",
            tipo_movimiento="VENTA",
            hora="10:05:00",
            producto="Cerveza Pilsen Lata 355ml",
            cantidad=0.0,
            monto_detectado=0.0,
            abs_start_sec=0.0,
        )
        uid_f3_neg_zero = build_event_uid(
            archivo_video="/tmp/videos/caja_test.mp4",
            fecha="2026-12-23",
            tipo_movimiento="VENTA",
            hora="10:05:00",
            producto="Cerveza Pilsen Lata 355ml",
            cantidad=-0.0,
            monto_detectado=-0.0,
            abs_start_sec=-0.0,
        )
        uid_f2 = compute_event_uid(
            archivo_video="caja_test.mp4",
            fecha="2026-12-23",
            tipo_movimiento="VENTA",
            hora="10:05:00",
            producto="Cerveza Pilsen Lata 355ml",
            cantidad=-0.0,
            monto_detectado=0.0,
            abs_start_sec=-0.0,
        )
        self.assertEqual(uid_f3_pos, uid_f3_neg_zero)
        self.assertEqual(uid_f3_pos, uid_f2)

    def test_idempotent_ingestion_and_real_quantity_discount(self) -> None:
        ev = {
            "archivo_video": "caja_2026-12-23_10-00-00_a_10-30-00.mp4",
            "fecha": "2026-12-23",
            "hora": "10:12:00",
            "tipo_movimiento": "VENTA",
            "producto": "Pilsen Lata",  # resuelto vía alias_productos
            "cantidad": 6,
            "monto_detectado": 24.0,
            "metodo_pago": "EFECTIVO",
            "confianza": "ALTA",
            "_abs_start_sec": 720.0,
        }
        res1 = ingest_cash_event(self.conn, ev, now_iso="2026-12-23T15:15:00+00:00")
        res2 = ingest_cash_event(self.conn, ev, now_iso="2026-12-23T15:16:00+00:00")

        self.assertTrue(res1.inserted)
        self.assertTrue(res1.stock_aplicado)
        self.assertEqual(res1.id_producto, "PROD-0001")
        self.assertFalse(res2.inserted)
        self.assertEqual(res1.evento_uid, res2.evento_uid)
        self.assertEqual(get_current_stock(self.conn, "PROD-0001"), 14.0)
        self.assertEqual(get_controlled_stocks(self.conn), {"PROD-0001": 14.0})

        ev_count = self.conn.execute("SELECT COUNT(*) FROM eventos_caja;").fetchone()[0]
        mov_row = self.conn.execute(
            "SELECT tipo, delta_unidades FROM movimientos_stock WHERE referencia_id = ?;",
            (res1.evento_uid,),
        ).fetchone()
        self.assertEqual(ev_count, 1)
        self.assertEqual(mov_row["tipo"], "VENTA_IA")
        self.assertEqual(mov_row["delta_unidades"], -6.0)

    def test_invalid_quantity_sale_keeps_venta_type_and_marks_note(self) -> None:
        for idx, bad_qty in enumerate((None, 0, -2, "abc")):
            res = ingest_cash_event(
                self.conn,
                {
                    "archivo_video": "caja_qty.mp4",
                    "fecha": "2026-12-23",
                    "hora": f"11:0{idx}:00",
                    "tipo_movimiento": "VENTA",
                    "producto": "Cerveza Pilsen Lata 355ml",
                    "cantidad": bad_qty,
                    "monto_detectado": 12.5,
                    "notas": "cliente pago rapido",
                },
            )
            self.assertTrue(res.inserted)
            self.assertEqual(res.tipo_movimiento, "VENTA")
            self.assertFalse(res.stock_aplicado)
            self.assertTrue(res.requiere_revision_cantidad)
            row = self.conn.execute(
                "SELECT tipo_movimiento, monto_detectado, stock_aplicado, notas FROM eventos_caja WHERE id = ?;",
                (res.evento_id,),
            ).fetchone()
            self.assertEqual(row["tipo_movimiento"], "VENTA")
            self.assertEqual(row["monto_detectado"], 12.5)
            self.assertEqual(row["stock_aplicado"], 0)
            self.assertIn("[REVISAR_CANTIDAD]", row["notas"])

        self.assertEqual(get_current_stock(self.conn, "PROD-0001"), 20.0)

    def test_uncontrolled_or_unknown_product_sale_does_not_touch_kardex(self) -> None:
        res_uncontrolled = ingest_cash_event(
            self.conn,
            {
                "archivo_video": "caja_no_ctrl.mp4",
                "fecha": "2026-12-23",
                "hora": "12:00:00",
                "tipo_movimiento": "VENTA",
                "producto": "Verdura Camote Bolsa",
                "cantidad": 3,
                "monto_detectado": 9.0,
            },
        )
        res_unknown = ingest_cash_event(
            self.conn,
            {
                "archivo_video": "caja_no_ctrl.mp4",
                "fecha": "2026-12-23",
                "hora": "12:05:00",
                "tipo_movimiento": "VENTA",
                "producto": "Producto Nuevo Sin Catalogo",
                "cantidad": 2,
                "monto_detectado": 10.0,
            },
        )
        self.assertEqual(res_uncontrolled.tipo_movimiento, "VENTA")
        self.assertFalse(res_uncontrolled.stock_aplicado)
        self.assertEqual(res_unknown.tipo_movimiento, "VENTA")
        self.assertFalse(res_unknown.stock_aplicado)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM movimientos_stock;").fetchone()[0], 1)

    def test_ingreso_mercaderia_never_changes_stock_and_egreso_is_pending(self) -> None:
        res_in = ingest_cash_event(
            self.conn,
            {
                "archivo_video": "caja_in.mp4",
                "fecha": "2026-12-23",
                "hora": "09:00:00",
                "tipo_movimiento": "INGRESO_MERCADERIA",
                "producto": "Cerveza Pilsen Lata 355ml",
                "cantidad": 12,
                "monto_detectado": None,
            },
        )
        res_out = ingest_cash_event(
            self.conn,
            {
                "archivo_video": "caja_in.mp4",
                "fecha": "2026-12-23",
                "hora": "09:10:00",
                "tipo_movimiento": "EGRESO_CAJA",
                "producto": "Pago hielo",
                "cantidad": 1,
                "monto_detectado": 15.0,
            },
        )
        self.assertFalse(res_in.stock_aplicado)
        self.assertEqual(get_current_stock(self.conn, "PROD-0001"), 20.0)
        self.assertFalse(res_out.stock_aplicado)
        self.assertEqual(res_out.estado_conciliacion, "PENDIENTE")

    def test_batch_assigns_stable_occurrence_index_for_identical_events(self) -> None:
        batch = [
            {
                "archivo_video": "caja_dup.mp4",
                "fecha": "2026-12-23",
                "hora": "13:00:00",
                "tipo_movimiento": "VENTA",
                "producto": "Cerveza Pilsen Lata 355ml",
                "cantidad": 1,
                "monto_detectado": 4.0,
                "_abs_start_sec": 300.0,
            },
            {
                "archivo_video": "caja_dup.mp4",
                "fecha": "2026-12-23",
                "hora": "13:00:00",
                "tipo_movimiento": "VENTA",
                "producto": "Cerveza Pilsen Lata 355ml",
                "cantidad": 1,
                "monto_detectado": 4.0,
                "_abs_start_sec": 300.0,
            },
        ]
        r_first = ingest_cash_events_batch(self.conn, batch)
        r_second = ingest_cash_events_batch(self.conn, batch)
        self.assertEqual([r.inserted for r in r_first], [True, True])
        self.assertEqual([r.inserted for r in r_second], [False, False])
        self.assertNotEqual(r_first[0].evento_uid, r_first[1].evento_uid)
        self.assertEqual(get_current_stock(self.conn, "PROD-0001"), 18.0)


class TestSeedLoader(unittest.TestCase):
    """Pruebas del importador externo CSV/JSON con upsert seguro de metadatos."""

    def test_csv_bom_and_json_import_preserves_operational_fields_and_no_initial_stock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "semilla.csv"
            csv_path.write_text(
                "\ufeffnombre_estandar,categoria,presentacion,precio_referencia\n"
                "Gaseosa Inca Kola 500ml,Bebidas,Botella 500ml,3.50\n"
                "Cerveza Cusqueña Trigo 330ml,Licores,Botella 330ml,5.00\n",
                encoding="utf-8",
            )
            json_path = Path(tmp) / "semilla_update.json"
            json_path.write_text(
                json.dumps(
                    {
                        "productos": [
                            {
                                "nombre_estandar": "Gaseosa Inca Kola 500ml",
                                "precio_venta_ref": 4.0,
                                "costo_unitario_ref": "",
                                "fecha_inicio_stock": "",
                                "ultima_verificacion_fisica": None,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            conn = open_connection(":memory:")
            try:
                init_db(conn)
                res_csv = import_seed_products(conn, load_seed_records(csv_path))
                self.assertEqual(res_csv.insertados, 2)
                self.assertEqual(res_csv.actualizados, 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM movimientos_stock;").fetchone()[0], 0)

                with conn:
                    conn.execute(
                        """
                        UPDATE productos
                        SET costo_unitario_ref = 2.40,
                            fecha_inicio_stock = '2026-12-01T08:00:00+00:00',
                            ultima_verificacion_fisica = '2026-12-20T20:00:00+00:00'
                        WHERE id_producto = 'PROD-0001';
                        """
                    )

                res_json = import_seed_products(conn, load_seed_records(json_path))
                self.assertEqual(res_json.insertados, 0)
                self.assertEqual(res_json.actualizados, 1)

                row = conn.execute("SELECT * FROM productos WHERE id_producto = 'PROD-0001';").fetchone()
                self.assertEqual(row["estado"], "OFICIAL")
                self.assertEqual(row["controla_stock"], 1)
                self.assertEqual(row["importancia"], "ALTA")
                self.assertEqual(row["precio_venta_ref"], 4.0)
                # Campos operativos preservados al no venir en el JSON semilla
                self.assertEqual(row["costo_unitario_ref"], 2.40)
                self.assertEqual(row["fecha_inicio_stock"], "2026-12-01T08:00:00+00:00")
                self.assertEqual(row["ultima_verificacion_fisica"], "2026-12-20T20:00:00+00:00")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM movimientos_stock;").fetchone()[0], 0)
            finally:
                conn.close()


class TestPhase2TargetedFixes(unittest.TestCase):
    """Verificación de los 3 ajustes puntuales en Fase 2."""

    def test_plan_catalog_updates_sums_real_quantity_and_ignores_invalid(self) -> None:
        existing = [
            {
                "_row": "2",
                "id_producto": "PROD-0001",
                "nombre_estandar": "Cerveza Pilsen Lata 355ml",
                "categoria": "Licores",
                "presentacion": "Lata 355ml",
                "precio_referencia": "4.00",
                "estado": "OFICIAL",
                "primera_vez_visto": "2026-12-20",
                "veces_vendido": "10",
            }
        ]
        events = [
            {"tipo_movimiento": "VENTA", "producto": "Cerveza Pilsen Lata 355ml", "cantidad": 6, "monto_detectado": 24.0},
            {"tipo_movimiento": "VENTA", "producto": "Cerveza Pilsen Lata 355ml", "cantidad": None, "monto_detectado": 4.0},
            {"tipo_movimiento": "VENTA", "producto": "Cerveza Pilsen Lata 355ml", "cantidad": 0, "monto_detectado": 4.0},
            {"tipo_movimiento": "VENTA", "producto": "Cerveza Pilsen Lata 355ml", "cantidad": "bad", "monto_detectado": 4.0},
            {"tipo_movimiento": "INGRESO_MERCADERIA", "producto": "Cerveza Pilsen Lata 355ml", "cantidad": 12, "monto_detectado": None},
            {"tipo_movimiento": "VENTA", "producto": "Snack Papas Bolsa", "cantidad": 3, "monto_detectado": 6.0},
            {"tipo_movimiento": "VENTA", "producto": "Agua Mineral 625ml", "cantidad": None, "monto_detectado": 2.0},
        ]
        updates, new_rows, _ = plan_catalog_updates(existing, events, "2026-12-23")
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["data"][0][3], 16)
        by_name = {row[1]: row for row in new_rows}
        self.assertEqual(by_name["Snack Papas Bolsa"][7], 3)
        self.assertEqual(by_name["Agua Mineral 625ml"][7], 0)
        self.assertEqual(by_name["Agua Mineral 625ml"][4], "")

    def test_prompt_prioritizes_oficial_before_250_limit_and_has_no_roi(self) -> None:
        catalog = [
            {
                "id_producto": f"PROD-{i:04d}",
                "nombre_estandar": f"Auto Item {i:03d}",
                "categoria": "General",
                "presentacion": "Unidad",
                "estado": "AUTO_DETECTADO",
            }
            for i in range(1, 261)
        ]
        catalog.append(
            {
                "id_producto": "PROD-0999",
                "nombre_estandar": "Producto Oficial Prioritario",
                "categoria": "Bebidas",
                "presentacion": "500ml",
                "estado": "OFICIAL",
            }
        )
        catalog.append(
            {
                "id_producto": "PROD-0000",
                "nombre_estandar": "Producto Inactivo Oculto",
                "categoria": "General",
                "presentacion": "Unidad",
                "estado": "INACTIVO",
            }
        )
        prompt = build_static_system_prompt(catalog, "S/")
        self.assertIn("Producto Oficial Prioritario", prompt)
        self.assertNotIn("Producto Inactivo Oculto", prompt)
        self.assertNotIn("Auto Item 260", prompt)
        self.assertNotIn("ROI", prompt.upper())

    def test_evento_uid_does_not_leak_to_sheets_rows_or_break_dedupe(self) -> None:
        events = [
            {
                "_archivo": "caja_1.mp4",
                "_clip_offset_sec": 0.0,
                "_abs_start_sec": 120.0,
                "segundo_en_clip": 120,
                "segundo_fin_clip": 130,
                "hora_reloj_camara": "10:02:00",
                "tipo_movimiento": "VENTA",
                "producto": "Cerveza Pilsen Lata 355ml",
                "cantidad": 2,
                "monto_detectado": 8.0,
                "metodo_pago": "EFECTIVO",
                "confianza": "ALTA",
                "notas": "ok",
            },
            {
                "_archivo": "caja_1.mp4",
                "_clip_offset_sec": 0.0,
                "_abs_start_sec": 122.0,
                "segundo_en_clip": 122,
                "segundo_fin_clip": 132,
                "hora_reloj_camara": "10:02:02",
                "tipo_movimiento": "VENTA",
                "producto": "Cerveza Pilsen Lata 355ml",
                "cantidad": 2,
                "monto_detectado": 8.0,
                "metodo_pago": "EFECTIVO",
                "confianza": "ALTA",
                "notas": "solape",
            },
        ]
        deduped = deduplicate_overlap_events(events)
        self.assertEqual(len(deduped), 1)
        tagged = attach_event_uids("caja_1.mp4", "2026-12-23", "10:00:00", deduped)
        self.assertTrue(tagged[0]["evento_uid"].startswith("ev_"))

        build_movement_rows = _import_build_movement_rows()
        rows = build_movement_rows("caja_1.mp4", "2026-12-23", "10:00:00", tagged)
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]), 11)
        self.assertNotIn(tagged[0]["evento_uid"], [str(cell) for cell in rows[0]])


if __name__ == "__main__":
    unittest.main()
