"""Pruebas unitarias e integración para el analizador de Fase 2."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

import av

from unittest.mock import patch
import os

from fase2_analizador.config import AnalyzerConfig
from fase2_analizador.drive_sync import EXPECTED_COLUMNS, parse_index_csv, update_csv_analizado_ia
from fase2_analizador.gemini_client import get_api_key
from fase2_analizador.motion_filter import (
    ActiveWindow,
    compress_clip_for_api,
    cut_clip,
    detect_active_windows,
    group_motion_samples,
    inspect_audio,
)
from fase2_analizador.prompt_builder import (
    compute_exact_time,
    deduplicate_overlap_events,
    format_video_minute_range,
    normalize_product_key,
)
from fase2_analizador.sheets_store import compute_top_products, plan_catalog_updates


SAMPLE_30M_VIDEO = Path(
    "/home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/"
    "ed9ec24a-d796-49b6-a6d2-9b1d2737a6f7/scratch/block30.mp4"
)
SAMPLE_0630_VIDEO = Path(
    "/home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/"
    "ed9ec24a-d796-49b6-a6d2-9b1d2737a6f7/scratch/block_0630.mp4"
)


class TestPromptAndTimeHelpers(unittest.TestCase):
    def test_get_api_key_prefers_auth_key_over_api_key(self) -> None:
        with patch.dict(os.environ, {"GEMINI_AUTH_KEY": "auth_val", "GEMINI_API_KEY": "old_val"}, clear=True):
            self.assertEqual(get_api_key(), "auth_val")
        with patch.dict(os.environ, {"GEMINI_API_KEY": "fallback_val"}, clear=True):
            self.assertEqual(get_api_key(), "fallback_val")

    def test_compute_exact_time_uses_camera_clock_when_close(self) -> None:
        # 05:30:05 + 185s = 05:33:10; reloj cámara marca 05:33:12 (diff 2s <= 90s)
        res = compute_exact_time("05:30:05", 180.0, 5.0, "05:33:12")
        self.assertEqual(res, "05:33:12")

    def test_compute_exact_time_falls_back_when_camera_clock_far_or_empty(self) -> None:
        res_empty = compute_exact_time("05:30:05", 180.0, 5.0, "")
        self.assertEqual(res_empty, "05:33:10")
        res_far = compute_exact_time("05:30:05", 180.0, 5.0, "09:10:00")
        self.assertEqual(res_far, "05:33:10")

    def test_compute_exact_time_midnight_wraparound(self) -> None:
        res = compute_exact_time("23:58:00", 180.0, 15.0, "00:01:17")
        self.assertEqual(res, "00:01:17")

    def test_format_video_minute_range(self) -> None:
        self.assertEqual(format_video_minute_range(165.0, 15.0, 95.0), "03:00-04:20")

    def test_normalize_product_key(self) -> None:
        self.assertEqual(
            normalize_product_key("  Gaseosa   Inca Kola  500ml "),
            "gaseosa inca kola 500ml",
        )
        self.assertEqual(
            normalize_product_key("Café Instantáneo Águila"),
            "cafe instantaneo aguila",
        )

    def test_deduplicate_overlap_events(self) -> None:
        events = [
            {
                "_abs_start_sec": 357.0,
                "tipo_movimiento": "VENTA",
                "producto": "Gaseosa Coca Cola 500ml",
                "monto_detectado": None,
                "confianza": "MEDIA",
                "notas": "corto",
            },
            {
                "_abs_start_sec": 359.0,
                "tipo_movimiento": "VENTA",
                "producto": "Gaseosa Coca-Cola 500ml",
                "monto_detectado": 3.5,
                "confianza": "ALTA",
                "notas": "completo en segundo subclip",
            },
        ]
        deduped = deduplicate_overlap_events(events)
        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0]["monto_detectado"], 3.5)
        self.assertEqual(deduped[0]["confianza"], "ALTA")


class TestCatalogAndSummaryLogic(unittest.TestCase):
    def test_upsert_catalog_reuses_and_preserves_oficial(self) -> None:
        existing = [
            {
                "_row": "2",
                "id_producto": "PROD-0001",
                "nombre_estandar": "Gaseosa Inca Kola 500ml",
                "categoria": "Bebidas",
                "presentacion": "Botella 500ml",
                "precio_referencia": "3.50",
                "estado": "OFICIAL",
                "primera_vez_visto": "2026-12-14",
                "veces_vendido": "4",
            },
            {
                "_row": "3",
                "id_producto": "PROD-0002",
                "nombre_estandar": "Snack Chifles Bolsa",
                "categoria": "Snacks",
                "presentacion": "Bolsa",
                "precio_referencia": "",
                "estado": "AUTO_DETECTADO",
                "primera_vez_visto": "2026-12-14",
                "veces_vendido": "1",
            },
        ]
        events = [
            {
                "tipo_movimiento": "VENTA",
                "producto": "Gaseosa Inca Kola 500ml",
                "categoria": "Bebidas",
                "presentacion": "Botella 500ml",
                "cantidad": 1,
                "monto_detectado": 4.0,  # NO debe pisar precio_referencia de OFICIAL
            },
            {
                "tipo_movimiento": "VENTA",
                "producto": "Snack Chifles Bolsa",
                "categoria": "Snacks",
                "presentacion": "Bolsa",
                "cantidad": 1,
                "monto_detectado": 2.0,  # Sí llena precio_referencia vacío en AUTO_DETECTADO
            },
            {
                "tipo_movimiento": "VENTA",
                "producto": "Granel Arroz Bolsa",
                "categoria": "Abarrotes",
                "presentacion": "Bolsa 1kg",
                "cantidad": 1,
                "monto_detectado": 4.5,
            },
            {
                "tipo_movimiento": "EGRESO_CAJA",
                "producto": "Pago hielo",
                "categoria": "Gasto",
                "presentacion": "Servicio",
                "cantidad": 1,
                "monto_detectado": 10.0,
            },
        ]

        updates, new_rows, snapshot = plan_catalog_updates(existing, events, "2026-12-15")
        self.assertEqual(len(updates), 2)
        # PROD-0001 mantiene OFICIAL y 3.50, incrementa veces_vendido a 5
        self.assertEqual(updates[0]["range"], "Catalogo_Detectado!E2:H2")
        self.assertEqual(updates[0]["data"][0], [3.5, "OFICIAL", "2026-12-14", 5])
        # PROD-0002 actualiza precio a 2.0 y veces_vendido a 2
        self.assertEqual(updates[1]["range"], "Catalogo_Detectado!E3:H3")
        self.assertEqual(updates[1]["data"][0], [2.0, "AUTO_DETECTADO", "2026-12-14", 2])
        # Nuevo producto PROD-0003 creado (EGRESO_CAJA ignorado en catálogo)
        self.assertEqual(len(new_rows), 1)
        self.assertEqual(new_rows[0][0], "PROD-0003")
        self.assertEqual(new_rows[0][1], "Granel Arroz Bolsa")
        self.assertEqual(new_rows[0][5], "AUTO_DETECTADO")
        self.assertEqual(new_rows[0][7], 1)
        self.assertEqual(len(snapshot), 3)

    def test_compute_top_products(self) -> None:
        rows = [
            ["2026-12-15", "05:33:10", "VENTA", "Granel Arroz Bolsa", 1, 4.5, "DIGITAL", "ALTA"],
            ["2026-12-15", "05:40:10", "VENTA", "Granel Arroz Bolsa", 1, 4.5, "EFECTIVO", "ALTA"],
            ["2026-12-15", "05:51:10", "VENTA", "Verdura Cebolla China Atado", 1, 1.5, "DIGITAL", "ALTA"],
            ["2026-12-15", "05:55:00", "EGRESO_CAJA", "Pago proveedor", 1, 20, "EFECTIVO", "ALTA"],
            ["2026-12-14", "10:00:00", "VENTA", "Otro Dia", 1, 5, "EFECTIVO", "ALTA"],
        ]
        summary = compute_top_products(rows, "2026-12-15")
        self.assertEqual(summary, "Granel Arroz Bolsa (2), Verdura Cebolla China Atado (1)")


class TestCsvIndexPreservation(unittest.TestCase):
    def test_update_csv_preserves_bom_crlf_and_columns(self) -> None:
        raw = (
            "\ufeff"
            + ",".join(EXPECTED_COLUMNS)
            + "\r\n"
            + "2026-12-15,05:30:05,06:00:01,29.94,253.14,2K (stream1),SI,"
            + "caja_2026-12-15_05-30-05_a_06-00-01.mp4,"
            + r"D:\Grabaciones_Negocio\2026-12-15\caja_2026-12-15_05-30-05_a_06-00-01.mp4,"
            + "SI,PENDIENTE\r\n"
        )
        updated = update_csv_analizado_ia(raw, "caja_2026-12-15_05-30-05_a_06-00-01.mp4", "SI")
        self.assertTrue(updated.startswith("\ufeff"))
        self.assertIn("\r\n", updated)
        parsed = parse_index_csv(updated)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].analizado_ia, "SI")
        self.assertEqual(parsed[0].subido_drive, "SI")
        self.assertEqual(parsed[0].duracion_min, 29.94)


class TestMotionGrouping(unittest.TestCase):
    def test_group_motion_samples_merges_and_splits(self) -> None:
        cfg = AnalyzerConfig(
            motion_sample_step_sec=3,
            motion_threshold_rms=9.0,
            motion_spike_rms=15.0,
            motion_min_hits=2,
            clip_pad_before_sec=10,
            clip_pad_after_sec=10,
            clip_merge_gap_sec=20,
            clip_max_duration_sec=60,
            clip_overlap_sec=5,
        )
        samples = [
            (30.0, 12.0),
            (33.0, 14.0),  # burst 1: [20, 43]
            (100.0, 10.0), # ruido de 1 hit < spike -> ignorado
            (200.0, 18.0), # spike -> válido
            (240.0, 19.0),
            (280.0, 18.0), # [190, 290] (100s > max 60s -> se parte en 2)
        ]
        windows = group_motion_samples(samples, duration_sec=400.0, cfg=cfg)
        self.assertGreaterEqual(len(windows), 3)
        self.assertAlmostEqual(windows[0].start_sec, 20.0)
        self.assertAlmostEqual(windows[0].end_sec, 43.0)
        # Verificar solape de 5s en la ventana dividida
        self.assertAlmostEqual(windows[1].end_sec - windows[2].start_sec, 5.0)


@unittest.skipUnless(SAMPLE_30M_VIDEO.is_file(), "Video de calibración local no presente")
class TestRealVideoIntegration(unittest.TestCase):
    def test_inspect_audio_and_detect_windows_and_cut_clip(self) -> None:
        cfg = AnalyzerConfig()
        audio = inspect_audio(SAMPLE_30M_VIDEO)
        self.assertTrue(audio.has_stream)
        self.assertEqual(audio.status, "MUDO_CAMARA")
        self.assertLessEqual(audio.max_abs, 16)

        windows, dur_sec = detect_active_windows(SAMPLE_30M_VIDEO, cfg)
        self.assertGreater(dur_sec, 1700.0)
        self.assertGreaterEqual(len(windows), 2)
        self.assertLessEqual(len(windows), 10)

        w0 = windows[0]
        with tempfile.TemporaryDirectory() as tmpdir:
            # Probar recorte con audio y solo video para asegurar mux válido en ambos modos
            clip_av = Path(tmpdir) / "clip_av.mp4"
            cut_clip(SAMPLE_30M_VIDEO, clip_av, w0.start_sec, min(w0.end_sec, w0.start_sec + 35.0), include_audio=True)
            self.assertTrue(clip_av.is_file())
            self.assertGreater(clip_av.stat().st_size, 100_000)
            with av.open(str(clip_av)) as container:
                types = [s.type for s in container.streams]
                self.assertIn("video", types)
                self.assertIn("audio", types)
                decoded = 0
                for frame in container.decode(video=0):
                    decoded += 1
                    if decoded >= 5:
                        break
                self.assertGreaterEqual(decoded, 5)

    @unittest.skipUnless(SAMPLE_0630_VIDEO.is_file(), "Video con audio 06:30 local no presente")
    def test_compress_clip_for_api_preserves_real_audio(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            raw_clip = Path(tmpdir) / "raw_75s.mp4"
            compact_clip = Path(tmpdir) / "compact_75s.mp4"
            cut_clip(SAMPLE_0630_VIDEO, raw_clip, 0.0, 75.0, include_audio=True)
            self.assertGreater(raw_clip.stat().st_size, 9 * 1024 * 1024)

            out_path = compress_clip_for_api(
                raw_clip,
                compact_clip,
                max_size_mb=9.0,
                target_width=1280,
                target_fps=2,
                include_audio=True,
            )
            self.assertEqual(out_path, compact_clip)
            self.assertTrue(compact_clip.is_file())
            self.assertLess(compact_clip.stat().st_size, 6 * 1024 * 1024)

            audio_report = inspect_audio(compact_clip)
            self.assertTrue(audio_report.has_stream)
            self.assertEqual(audio_report.status, "OK")
            with av.open(str(compact_clip)) as container:
                types = [s.type for s in container.streams]
                self.assertIn("video", types)
                self.assertIn("audio", types)
                decoded = 0
                for frame in container.decode(video=0):
                    decoded += 1
                    if decoded >= 5:
                        break
                self.assertGreaterEqual(decoded, 5)
