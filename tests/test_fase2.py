"""Pruebas unitarias e integración para el analizador de Fase 2."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import av
from PIL import Image

from fase2_analizador.analyzer import (
    PreparedVideo,
    _coalesce_visual_targets,
    compute_surgical_clip_bounds,
    group_prepared_videos,
    partition_visual_targets,
)
from fase2_analizador.config import AnalyzerConfig, load_config
from fase2_analizador.drive_sync import EXPECTED_COLUMNS, IndexVideoRow, parse_index_csv, update_csv_analizado_ia
from fase2_analizador.gemini_client import (
    GeminiClientError,
    _is_daily_quota_error,
    _parse_retry_delay_sec,
    analyze_audio_group,
    build_batch_request_entry,
    build_chat_messages,
    build_chat_payload,
    get_api_key,
    get_free_circuit_breaker,
    reset_free_circuit_breaker,
    write_batch_jsonl,
)
from fase2_analizador.motion_filter import (
    ActiveWindow,
    AudioReport,
    AudioSegmentMap,
    VisualBatchSegmentMap,
    build_concat_visual_batch,
    compress_clip_for_api,
    concat_second_to_orig_second,
    crop_to_roi,
    cut_clip,
    detect_active_windows,
    extract_concat_audio,
    extract_keyframes,
    group_motion_samples,
    inspect_audio,
    map_concat_second_to_segment,
    map_visual_batch_event_to_segment,
    visual_batch_second_to_orig_second,
)
from fase2_analizador.prompt_builder import (
    AUDIO_STEP1_RESPONSE_SCHEMA,
    VISUAL_BATCH_RESPONSE_SCHEMA,
    build_static_system_prompt,
    build_visual_batch_user_prompt,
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
    def test_get_api_key_uses_free_key_var(self) -> None:
        with patch.dict(os.environ, {"GEMINI_FREE_API_KEY": "auth_val"}, clear=True):
            self.assertEqual(get_api_key(), "auth_val")
        with patch.dict(os.environ, {"GEMINI_AUTH_KEY": "legacy"}, clear=True):
            with self.assertRaises(Exception):
                get_api_key()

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
                "_archivo": "caja_1.mp4",
                "_abs_start_sec": 357.0,
                "tipo_movimiento": "VENTA",
                "producto": "Gaseosa Coca Cola 500ml",
                "monto_detectado": None,
                "confianza": "MEDIA",
                "notas": "corto",
            },
            {
                "_archivo": "caja_1.mp4",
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

    def test_build_static_system_prompt_deterministic_order(self) -> None:
        items_a = [
            {"id_producto": "PROD-0002", "nombre_estandar": "Cerveza Pilsen 355ml", "categoria": "Licores", "presentacion": "Lata", "estado": "OFICIAL"},
            {"id_producto": "PROD-0001", "nombre_estandar": "Verdura Camote Bolsa", "categoria": "Verduras", "presentacion": "Bolsa", "estado": "AUTO_DETECTADO", "precio_referencia": "7.00"},
        ]
        items_b = [items_a[1], items_a[0]]
        prompt_a = build_static_system_prompt(items_a, "S/")
        prompt_b = build_static_system_prompt(items_b, "S/")
        self.assertEqual(prompt_a, prompt_b)
        self.assertLess(prompt_a.index("Verdura Camote Bolsa"), prompt_a.index("Cerveza Pilsen 355ml"))


class TestGemini4ConfigAndFallback(unittest.TestCase):
    def setUp(self) -> None:
        reset_free_circuit_breaker()

    def tearDown(self) -> None:
        reset_free_circuit_breaker()

    def test_gemini4_payload_omits_temperature_and_sets_flex(self) -> None:
        msgs = build_chat_messages([{"type": "text", "text": "hola"}], system_prompt="sys")
        payload_g4 = build_chat_payload(
            model="gemini-4-hydrogen",
            messages=msgs,
            response_schema=AUDIO_STEP1_RESPONSE_SCHEMA,
            reasoning_effort="high",
            service_tier="flex",
        )
        self.assertNotIn("temperature", payload_g4)
        self.assertEqual(payload_g4["reasoning_effort"], "high")
        self.assertEqual(payload_g4["service_tier"], "flex")
        self.assertEqual(payload_g4["messages"][0]["role"], "system")

        payload_g3 = build_chat_payload(model="gemini-3.6-flash", messages=msgs, reasoning_effort="low")
        self.assertIn("temperature", payload_g3)

    def test_free_to_paid_flex_fallback_on_429(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dummy_mp3 = Path(tmpdir) / "test.mp3"
            dummy_mp3.write_bytes(b"ID3" + b"\x00" * 128)

            calls = []

            def fake_http(method: str, url: str, api_key: str, payload=None, timeout: int = 180):
                calls.append((api_key, payload.get("service_tier") if payload else None, timeout))
                if api_key == "free_k":
                    raise GeminiClientError("Error HTTP 429 quota", status_code=429)
                return {
                    "choices": [{"message": {"content": '{"eventos": []}'}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 150},
                }

            with patch.dict(
                os.environ,
                {"GEMINI_FREE_API_KEY": "free_k", "GEMINI_PAID_KEY_V2": "paid_k"},
                clear=True,
            ), patch("fase2_analizador.gemini_client._http_json", side_effect=fake_http):
                res = analyze_audio_group(
                    audio_path=dummy_mp3,
                    audio_format="mp3",
                    system_prompt="sys",
                    user_prompt="usr",
                    response_schema=AUDIO_STEP1_RESPONSE_SCHEMA,
                    model="gemini-4-hydrogen",
                    reasoning_effort="high",
                    service_tier="standard",
                    paid_service_tier="flex",
                )
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0][:2], ("free_k", None))
            self.assertEqual(calls[1][:2], ("paid_k", "flex"))
            self.assertEqual(res.key_source, "paid")
            self.assertEqual(res.tier_used, "flex")
            self.assertEqual(res.usage["reasoning_tokens"], 40)

    def test_build_and_write_batch_jsonl(self) -> None:
        msgs = build_chat_messages([{"type": "text", "text": "audio"}], system_prompt="sys")
        entry = build_batch_request_entry(
            custom_id="grupo_01",
            model="gemini-4-hydrogen",
            messages=msgs,
            response_schema=AUDIO_STEP1_RESPONSE_SCHEMA,
            reasoning_effort="high",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            dst = write_batch_jsonl([entry], Path(tmpdir) / "batch.jsonl")
            lines = dst.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            parsed = json.loads(lines[0])
            self.assertEqual(parsed["custom_id"], "grupo_01")
            self.assertEqual(parsed["url"], "/v1/chat/completions")
            self.assertNotIn("temperature", parsed["body"])

    def test_config_reads_roi_and_thinking_alias(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_p = Path(tmpdir) / "cfg.json"
            cfg_p.write_text(
                json.dumps(
                    {
                        "roiBox": [0.4, 0.02, 0.98, 0.57],
                        "thinkingLevel": "high",
                        "groupHours": 2.0,
                        "videoFps": 0.5,
                        "freeCooldownSec": 180,
                        "freeRpmMaxRetries": 3,
                        "visualBatchSize": 4,
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(str(cfg_p))
            self.assertEqual(cfg.roi_box, [0.4, 0.02, 0.98, 0.57])
            self.assertEqual(cfg.reasoning_effort, "high")
            self.assertAlmostEqual(cfg.video_fps, 0.5)
            self.assertAlmostEqual(cfg.free_cooldown_sec, 180.0)
            self.assertEqual(cfg.free_rpm_max_retries, 3)
            self.assertEqual(cfg.visual_batch_size, 4)

    def test_parse_retry_delay_sec(self) -> None:
        self.assertAlmostEqual(_parse_retry_delay_sec('{"retryDelay": "42s"}'), 42.0)
        self.assertAlmostEqual(_parse_retry_delay_sec("Please retry in 18.5s."), 18.5)
        self.assertIsNone(_parse_retry_delay_sec('{"error": "rate limit"}'))

    def test_daily_quota_error_fails_fast_without_sleeping(self) -> None:
        daily_body = (
            '{"error": {"code": 429, "message": "Generate content requests per day limit exceeded on Free Tier. '
            'Please retry in 10h48m7.0111973s.", "status": "RESOURCE_EXHAUSTED"}}'
        )
        minute_body = '{"error": {"code": 429, "message": "Quota exceeded per minute. Please retry in 18s."}}'
        self.assertTrue(_is_daily_quota_error(daily_body))
        self.assertFalse(_is_daily_quota_error(minute_body))

        with tempfile.TemporaryDirectory() as tmpdir:
            dummy_mp3 = Path(tmpdir) / "test.mp3"
            dummy_mp3.write_bytes(b"ID3" + b"\x00" * 128)
            calls = 0

            def fake_http(method: str, url: str, api_key: str, payload=None, timeout: int = 120):
                nonlocal calls
                calls += 1
                raise GeminiClientError("Error HTTP 429", status_code=429, body=daily_body)

            with patch.dict(os.environ, {"GEMINI_FREE_API_KEY": "free_k"}, clear=True), patch(
                "fase2_analizador.gemini_client._http_json", side_effect=fake_http
            ), patch("fase2_analizador.gemini_client.time.sleep") as mock_sleep:
                with self.assertRaises(GeminiClientError):
                    analyze_audio_group(
                        audio_path=dummy_mp3,
                        audio_format="mp3",
                        system_prompt="sys",
                        user_prompt="usr",
                        response_schema=AUDIO_STEP1_RESPONSE_SCHEMA,
                        model="gemini-4-hydrogen",
                    )
            self.assertEqual(calls, 1)
            mock_sleep.assert_not_called()

    def test_circuit_breaker_rpd_remembers_in_ram_and_skips_free(self) -> None:
        daily_body = (
            '{"error": {"code": 429, "message": "GenerateRequestsPerDay limit exceeded. Please retry in 8h.", '
            '"status": "RESOURCE_EXHAUSTED"}}'
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            dummy_mp3 = Path(tmpdir) / "test.mp3"
            dummy_mp3.write_bytes(b"ID3" + b"\x00" * 128)
            calls: list[str] = []

            def fake_http(method: str, url: str, api_key: str, payload=None, timeout: int = 120):
                calls.append(api_key)
                if api_key == "free_k":
                    raise GeminiClientError("Error HTTP 429", status_code=429, body=daily_body)
                return {
                    "choices": [{"message": {"content": '{"eventos": []}'}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 5, "total_tokens": 55},
                }

            with patch.dict(
                os.environ,
                {"GEMINI_FREE_API_KEY": "free_k", "GEMINI_PAID_KEY_V2": "paid_k"},
                clear=True,
            ), patch("fase2_analizador.gemini_client._http_json", side_effect=fake_http), patch(
                "fase2_analizador.gemini_client.time.sleep"
            ) as mock_sleep:
                res1 = analyze_audio_group(
                    audio_path=dummy_mp3,
                    audio_format="mp3",
                    system_prompt="sys",
                    user_prompt="usr",
                    response_schema=AUDIO_STEP1_RESPONSE_SCHEMA,
                )
                res2 = analyze_audio_group(
                    audio_path=dummy_mp3,
                    audio_format="mp3",
                    system_prompt="sys",
                    user_prompt="usr",
                    response_schema=AUDIO_STEP1_RESPONSE_SCHEMA,
                )

            self.assertEqual(calls, ["free_k", "paid_k", "paid_k"])
            self.assertEqual(res1.key_source, "paid")
            self.assertEqual(res2.key_source, "paid")
            mock_sleep.assert_not_called()
            cb = get_free_circuit_breaker()
            self.assertTrue(cb.daily_exhausted)
            self.assertEqual(cb.free_calls_attempted, 1)
            self.assertEqual(cb.paid_calls_succeeded, 2)

    def test_circuit_breaker_503_immediate_fallback_and_cooldown_recovery(self) -> None:
        clock = {"t": 1000.0}
        with tempfile.TemporaryDirectory() as tmpdir:
            dummy_mp3 = Path(tmpdir) / "test.mp3"
            dummy_mp3.write_bytes(b"ID3" + b"\x00" * 128)
            calls: list[str] = []

            def fake_http(method: str, url: str, api_key: str, payload=None, timeout: int = 120):
                calls.append(api_key)
                if api_key == "free_k" and clock["t"] < 1100.0:
                    raise GeminiClientError("Error HTTP 503 high demand", status_code=503, body="overloaded")
                return {
                    "choices": [{"message": {"content": '{"eventos": []}'}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 5, "total_tokens": 55},
                }

            with patch.dict(
                os.environ,
                {"GEMINI_FREE_API_KEY": "free_k", "GEMINI_PAID_KEY_V2": "paid_k"},
                clear=True,
            ), patch("fase2_analizador.gemini_client._http_json", side_effect=fake_http), patch(
                "fase2_analizador.gemini_client.time.monotonic", side_effect=lambda: clock["t"]
            ), patch("fase2_analizador.gemini_client.time.sleep") as mock_sleep:
                res1 = analyze_audio_group(
                    audio_path=dummy_mp3,
                    audio_format="mp3",
                    system_prompt="sys",
                    user_prompt="usr",
                    response_schema=AUDIO_STEP1_RESPONSE_SCHEMA,
                    free_cooldown_sec=150.0,
                )
                clock["t"] = 1050.0
                res2 = analyze_audio_group(
                    audio_path=dummy_mp3,
                    audio_format="mp3",
                    system_prompt="sys",
                    user_prompt="usr",
                    response_schema=AUDIO_STEP1_RESPONSE_SCHEMA,
                    free_cooldown_sec=150.0,
                )
                clock["t"] = 1200.0
                res3 = analyze_audio_group(
                    audio_path=dummy_mp3,
                    audio_format="mp3",
                    system_prompt="sys",
                    user_prompt="usr",
                    response_schema=AUDIO_STEP1_RESPONSE_SCHEMA,
                    free_cooldown_sec=150.0,
                )

            self.assertEqual(calls, ["free_k", "paid_k", "paid_k", "free_k"])
            self.assertEqual(res1.key_source, "paid")
            self.assertEqual(res2.key_source, "paid")
            self.assertEqual(res3.key_source, "free")
            mock_sleep.assert_not_called()
            cb = get_free_circuit_breaker()
            self.assertEqual(cb.free_503_fallbacks, 1)
            self.assertEqual(cb.free_calls_succeeded, 1)
            self.assertEqual(cb.paid_calls_succeeded, 2)

    def test_free_429_short_rpm_waits_and_retries_free_before_paid(self) -> None:
        rpm_body = '{"error": {"code": 429, "message": "Quota exceeded per minute. Please retry in 12s."}}'
        rpm_body_5s = '{"error": {"code": 429, "message": "Quota exceeded per minute. Please retry in 5s."}}'
        with tempfile.TemporaryDirectory() as tmpdir:
            dummy_mp3 = Path(tmpdir) / "test.mp3"
            dummy_mp3.write_bytes(b"ID3" + b"\x00" * 128)

            # Caso A: 1er intento falla por RPM corto, 2do intento logra salir por Free
            calls_a: list[str] = []

            def fake_http_a(method: str, url: str, api_key: str, payload=None, timeout: int = 120):
                calls_a.append(api_key)
                if len(calls_a) == 1:
                    raise GeminiClientError("Error HTTP 429", status_code=429, body=rpm_body)
                return {
                    "choices": [{"message": {"content": '{"eventos": []}'}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 5, "total_tokens": 55},
                }

            with patch.dict(
                os.environ,
                {"GEMINI_FREE_API_KEY": "free_k", "GEMINI_PAID_KEY_V2": "paid_k"},
                clear=True,
            ), patch("fase2_analizador.gemini_client._http_json", side_effect=fake_http_a), patch(
                "fase2_analizador.gemini_client.time.sleep"
            ) as mock_sleep_a:
                res_a = analyze_audio_group(
                    audio_path=dummy_mp3,
                    audio_format="mp3",
                    system_prompt="sys",
                    user_prompt="usr",
                    response_schema=AUDIO_STEP1_RESPONSE_SCHEMA,
                    free_rpm_max_retries=2,
                    free_rpm_max_wait_sec=60.0,
                )
            self.assertEqual(calls_a, ["free_k", "free_k"])
            mock_sleep_a.assert_called_once_with(15.0)
            self.assertEqual(res_a.key_source, "free")
            self.assertEqual(get_free_circuit_breaker().free_rpm_waits, 1)

            # Caso B: persiste RPM en Free tras 2 reintentos -> activa cooldown y cae a Paid
            reset_free_circuit_breaker()
            calls_b: list[str] = []

            def fake_http_b(method: str, url: str, api_key: str, payload=None, timeout: int = 120):
                calls_b.append(api_key)
                if api_key == "free_k":
                    raise GeminiClientError("Error HTTP 429", status_code=429, body=rpm_body_5s)
                return {
                    "choices": [{"message": {"content": '{"eventos": []}'}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 5, "total_tokens": 55},
                }

            with patch.dict(
                os.environ,
                {"GEMINI_FREE_API_KEY": "free_k", "GEMINI_PAID_KEY_V2": "paid_k"},
                clear=True,
            ), patch("fase2_analizador.gemini_client._http_json", side_effect=fake_http_b), patch(
                "fase2_analizador.gemini_client.time.sleep"
            ) as mock_sleep_b:
                res_b = analyze_audio_group(
                    audio_path=dummy_mp3,
                    audio_format="mp3",
                    system_prompt="sys",
                    user_prompt="usr",
                    response_schema=AUDIO_STEP1_RESPONSE_SCHEMA,
                    free_rpm_max_retries=2,
                    free_rpm_max_wait_sec=60.0,
                )
            self.assertEqual(calls_b, ["free_k", "free_k", "free_k", "paid_k"])
            self.assertEqual(mock_sleep_b.call_count, 2)
            self.assertEqual(res_b.key_source, "paid")
            self.assertEqual(get_free_circuit_breaker().free_rpm_waits, 2)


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
        self.assertEqual(updates[0]["range"], "Catalogo_Detectado!E2:H2")
        self.assertEqual(updates[0]["data"][0], [3.5, "OFICIAL", "2026-12-14", 5])
        self.assertEqual(updates[1]["range"], "Catalogo_Detectado!E3:H3")
        self.assertEqual(updates[1]["data"][0], [2.0, "AUTO_DETECTADO", "2026-12-14", 2])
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


class TestMotionRoiAndGrouping(unittest.TestCase):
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
        self.assertAlmostEqual(windows[1].end_sec - windows[2].start_sec, 5.0)

    def test_crop_to_roi_dimensions(self) -> None:
        img = Image.new("L", (160, 90), color=0)
        cropped = crop_to_roi(img, [0.40, 0.02, 0.98, 0.57])
        self.assertEqual(cropped.size, (93, 49))
        self.assertEqual(crop_to_roi(img, None).size, (160, 90))

    def test_group_prepared_videos_respects_hours_and_active_caps(self) -> None:
        def make_pv(hora: str, act_min: float) -> PreparedVideo:
            row = IndexVideoRow(
                fecha="2026-12-15",
                hora_inicio=hora,
                hora_fin=hora,
                duracion_min=30.0,
                tamano_mb=250.0,
                calidad="2K",
                audio="SI",
                archivo=f"caja_{hora}.mp4",
                ruta_completa="",
                subido_drive="SI",
                analizado_ia="PENDIENTE",
            )
            return PreparedVideo(
                row=row,
                video_dir=Path("/tmp"),
                video_path=Path(f"/tmp/{row.archivo}"),
                audio=AudioReport(True, "OK", -10.0, -25.0, 10000, 16000),
                windows=[ActiveWindow(0.0, act_min * 60.0, 20.0, 10)],
                duration_sec=1800.0,
                actual_dur_min=30.0,
                active_minutes=act_min,
                start_dt=datetime.strptime(f"2026-12-15 {hora}", "%Y-%m-%d %H:%M:%S"),
            )

        # 5 videos con poca actividad: 4 entran en 2.0h (06:30..08:30), el 5to excede 2h
        vids_time = [make_pv(h, 2.0) for h in ("06:30:00", "07:00:00", "07:30:00", "08:00:00", "08:30:00")]
        g_time = group_prepared_videos(vids_time, group_hours=2.0, max_active_min=18.0)
        self.assertEqual([len(g) for g in g_time], [4, 1])

        # Videos con mucha actividad (10 min c/u): el tope max_active_min=18 parte en 1 por grupo
        vids_busy = [make_pv(h, 10.0) for h in ("10:00:00", "10:30:00")]
        g_busy = group_prepared_videos(vids_busy, group_hours=2.0, max_active_min=18.0)
        self.assertEqual([len(g) for g in g_busy], [1, 1])

    def test_coalesce_visual_targets_merges_overlapping_silent_bursts(self) -> None:
        s1 = AudioSegmentMap("S1", 1, "b.mp4", "2026-12-15", "06:30:01", Path("/tmp/b.mp4"), 10.0, 90.0)
        s6 = AudioSegmentMap("S6", 6, "b.mp4", "2026-12-15", "06:30:01", Path("/tmp/b.mp4"), 1498.0, 1648.0)
        s7 = AudioSegmentMap("S7", 7, "b.mp4", "2026-12-15", "06:30:01", Path("/tmp/b.mp4"), 1638.0, 1732.0)
        targets = [
            (s1, 14.0, 35.0, {"producto": "Gaseosa"}),
            (s1, 45.0, 70.0, {"producto": "Snack"}),
            (s6, 1508.0, 1543.0, None),
            (s7, 1648.0, 1683.0, None),
        ]
        coalesced = _coalesce_visual_targets(targets)
        self.assertEqual(len(coalesced), 3)
        self.assertEqual([c[0].segment_id for c in coalesced], ["S1", "S1", "S6"])

    def test_compute_surgical_clip_bounds_adds_20s_tail(self) -> None:
        seg = AudioSegmentMap("S1", 1, "b.mp4", "2026-12-15", "08:30:01", Path("/tmp/b.mp4"), 10.0, 120.0)
        # (a) Candidato normal: [46, 86] (+20s extra al final respecto a +16s/+6s)
        s_a, e_a = compute_surgical_clip_bounds(seg, 50.0, 55.0, video_duration_sec=1800.0, is_silent_roi=False)
        self.assertEqual((s_a, e_a), (46.0, 86.0))

        # (b) Evento al borde final de `seg`: extiende hasta +20s sin superar duración del video
        seg_edge = AudioSegmentMap("S2", 2, "b.mp4", "2026-12-15", "08:30:01", Path("/tmp/b.mp4"), 10.0, 90.0)
        s_b, e_b = compute_surgical_clip_bounds(seg_edge, 80.0, 85.0, video_duration_sec=1800.0, is_silent_roi=False)
        self.assertEqual((s_b, e_b), (76.0, 110.0))
        _, e_b_cap = compute_surgical_clip_bounds(seg_edge, 80.0, 85.0, video_duration_sec=98.0, is_silent_roi=False)
        self.assertEqual(e_b_cap, 98.0)

        # (c) Tope máximo de clip quirúrgico: 55.0 s
        seg_long = AudioSegmentMap("S3", 3, "b.mp4", "2026-12-15", "08:30:01", Path("/tmp/b.mp4"), 0.0, 150.0)
        s_c, e_c = compute_surgical_clip_bounds(seg_long, 20.0, 90.0, video_duration_sec=1800.0, is_silent_roi=False)
        self.assertEqual((s_c, e_c), (16.0, 71.0))

        # (d) Ventana silenciosa ROI: 55.0 s de duración
        seg_sil = AudioSegmentMap("S4", 4, "b.mp4", "2026-12-15", "08:30:01", Path("/tmp/b.mp4"), 100.0, 200.0)
        s_d, e_d = compute_surgical_clip_bounds(seg_sil, 100.0, 200.0, video_duration_sec=1800.0, is_silent_roi=True)
        self.assertEqual((s_d, e_d), (110.0, 165.0))

    def test_partition_visual_targets_balanced_and_duration_cap(self) -> None:
        def make_target(idx: int, dur_sec: float = 40.0):
            seg = AudioSegmentMap(f"S{idx}", idx, "b.mp4", "2026-12-15", "10:30:01", Path("/tmp/b.mp4"), 0.0, dur_sec)
            return (seg, float(idx * 50), float(idx * 50) + dur_sec, {"producto": f"Prod {idx}"})

        expected = {
            1: [1],
            4: [4],
            5: [3, 2],
            6: [3, 3],
            7: [4, 3],
            9: [3, 3, 3],
            12: [4, 4, 4],
        }
        for count, sizes in expected.items():
            targets = [make_target(i) for i in range(1, count + 1)]
            batches = partition_visual_targets(targets, max_batch_size=4, max_batch_duration_sec=220.0)
            self.assertEqual([len(b) for b in batches], sizes, msg=f"Falló reparto para n={count}")

        long_targets = [make_target(i, dur_sec=80.0) for i in range(1, 5)]
        split_batches = partition_visual_targets(long_targets, max_batch_size=4, max_batch_duration_sec=180.0)
        self.assertEqual([len(b) for b in split_batches], [2, 2])

    def test_visual_batch_mapping_and_prompt(self) -> None:
        v1 = VisualBatchSegmentMap(
            clip_id="V1",
            clip_index=1,
            source_segment_id="S1",
            archivo="caja_1030.mp4",
            fecha="2026-12-15",
            hora_inicio_bloque="10:30:01",
            video_path=Path("/tmp/caja_1030.mp4"),
            orig_start_sec=20.0,
            orig_end_sec=60.0,
            batch_start_sec=1.0,
            batch_end_sec=41.0,
            audio_hypothesis={
                "producto": "Gaseosa Inca Kola 500ml",
                "tipo_movimiento": "VENTA",
                "monto_detectado": 3.5,
                "metodo_pago": "NO_VISIBLE",
                "motivo_verificacion": "Confirmar efectivo vs Yape",
                "notas": "cliente paga en mostrador",
            },
        )
        v2 = VisualBatchSegmentMap(
            clip_id="V2",
            clip_index=2,
            source_segment_id="S3",
            archivo="caja_1030.mp4",
            fecha="2026-12-15",
            hora_inicio_bloque="10:30:01",
            video_path=Path("/tmp/caja_1030.mp4"),
            orig_start_sec=120.0,
            orig_end_sec=160.0,
            batch_start_sec=42.0,
            batch_end_sec=82.0,
            audio_hypothesis=None,
        )
        segs = [v1, v2]

        self.assertIs(map_visual_batch_event_to_segment("V2", 55.0, segs), v2)
        self.assertIs(map_visual_batch_event_to_segment("CLIP V1", 10.0, segs), v1)
        self.assertIs(map_visual_batch_event_to_segment("", 50.0, segs), v2)

        # Segundo dentro del video combinado (55s -> +13s dentro de V2 = 133s en archivo original)
        self.assertAlmostEqual(visual_batch_second_to_orig_second(55.0, v2), 133.0)
        # Segundo reportado por error relativo al clip (13s -> también 133s en archivo original)
        self.assertAlmostEqual(visual_batch_second_to_orig_second(13.0, v2), 133.0)

        prompt = build_visual_batch_user_prompt(segs, 82.0)
        self.assertIn("CLIP V1", prompt)
        self.assertIn("CLIP V2", prompt)
        self.assertIn("Hipótesis Paso 1", prompt)
        self.assertIn("Ventana silenciosa ROI", prompt)
        self.assertIn("42s..82s", prompt)

        required_fields = VISUAL_BATCH_RESPONSE_SCHEMA["properties"]["eventos"]["items"]["required"]
        self.assertIn("clip_id", required_fields)

    def test_build_concat_visual_batch_synthetic_video(self) -> None:
        import math
        import struct
        from fractions import Fraction

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            src_mp4 = tmp / "src_synth.mp4"
            with av.open(str(src_mp4), mode="w") as out:
                v_stream = out.add_stream("libx264", rate=10)
                v_stream.width = 320
                v_stream.height = 180
                v_stream.pix_fmt = "yuv420p"
                v_stream.time_base = Fraction(1, 10)
                a_stream = out.add_stream("aac", rate=16000)
                a_stream.layout = "mono"
                a_stream.format = "fltp"
                a_stream.time_base = Fraction(1, 16000)

                for f_idx in range(60):  # 6 segundos @ 10 FPS
                    im = Image.new("RGB", (320, 180), ((f_idx * 17) % 255, 80, 140))
                    fr = av.VideoFrame.from_image(im).reformat(width=320, height=180, format="yuv420p")
                    fr.pts = f_idx
                    fr.time_base = Fraction(1, 10)
                    for op in v_stream.encode(fr):
                        out.mux(op)

                a_pts = 0
                while a_pts < 6 * 16000:
                    chunk = 1024
                    samples_bytes = b"".join(
                        struct.pack("<f", 0.25 * math.sin(2.0 * math.pi * 440.0 * (a_pts + j) / 16000.0))
                        for j in range(chunk)
                    )
                    af = av.AudioFrame(format="fltp", layout="mono", samples=chunk)
                    af.sample_rate = 16000
                    af.planes[0].update(samples_bytes)
                    af.pts = a_pts
                    af.time_base = Fraction(1, 16000)
                    a_pts += chunk
                    for op in a_stream.encode(af):
                        out.mux(op)

                for op in v_stream.encode(None):
                    out.mux(op)
                for op in a_stream.encode(None):
                    out.mux(op)

            batch_segs = [
                VisualBatchSegmentMap(
                    clip_id="V1",
                    clip_index=1,
                    source_segment_id="S1",
                    archivo="src_synth.mp4",
                    fecha="2026-12-15",
                    hora_inicio_bloque="10:30:01",
                    video_path=src_mp4,
                    orig_start_sec=0.5,
                    orig_end_sec=2.5,
                ),
                VisualBatchSegmentMap(
                    clip_id="V2",
                    clip_index=2,
                    source_segment_id="S2",
                    archivo="src_synth.mp4",
                    fecha="2026-12-15",
                    hora_inicio_bloque="10:30:01",
                    video_path=src_mp4,
                    orig_start_sec=3.2,
                    orig_end_sec=5.5,
                ),
            ]
            out_batch, mapped = build_concat_visual_batch(
                batch_segs,
                tmp / "batch_synth.mp4",
                max_size_mb=9.5,
                target_width=640,
                target_fps=1.0,
                separator_sec=1.0,
                include_audio=True,
            )
            self.assertTrue(out_batch.is_file())
            self.assertLess(out_batch.stat().st_size, 9.5 * 1024 * 1024)
            self.assertGreaterEqual(mapped[0].batch_start_sec, 1.0)
            self.assertGreater(mapped[0].batch_end_sec, mapped[0].batch_start_sec)
            self.assertGreaterEqual(mapped[1].batch_start_sec, mapped[0].batch_end_sec + 1.0)
            self.assertGreater(mapped[1].batch_end_sec, mapped[1].batch_start_sec)
            self.assertEqual(inspect_audio(out_batch).status, "OK")
            with av.open(str(out_batch)) as container:
                stream_types = [s.type for s in container.streams]
                self.assertIn("video", stream_types)
                self.assertIn("audio", stream_types)
                self.assertGreaterEqual(sum(1 for _ in container.decode(video=0)), 5)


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

    @unittest.skipUnless(SAMPLE_0630_VIDEO.is_file(), "Video con audio 06:30 local no presente")
    def test_roi_detection_compress_05fps_concat_audio_and_keyframes(self) -> None:
        cfg_roi = AnalyzerConfig(roi_box=[0.40, 0.02, 0.98, 0.57], motion_threshold_rms=11.0)
        windows_roi, _ = detect_active_windows(SAMPLE_0630_VIDEO, cfg_roi)
        self.assertGreaterEqual(len(windows_roi), 2)
        self.assertLessEqual(len(windows_roi), 10)

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            raw_clip = tmp / "raw_25s.mp4"
            cut_clip(SAMPLE_0630_VIDEO, raw_clip, 25.0, 50.0, include_audio=True)

            # 1. Compresión 1.0 FPS vs 0.5 FPS conservando audio OK
            mp4_1 = compress_clip_for_api(raw_clip, tmp / "c1.mp4", max_size_mb=9.0, target_fps=1.0, include_audio=True, force_reencode=True)
            mp4_05 = compress_clip_for_api(raw_clip, tmp / "c05.mp4", max_size_mb=9.0, target_fps=0.5, include_audio=True, force_reencode=True)
            self.assertLess(mp4_05.stat().st_size, mp4_1.stat().st_size)
            self.assertEqual(inspect_audio(mp4_05).status, "OK")
            with av.open(str(mp4_05)) as container:
                self.assertIn("video", [s.type for s in container.streams])
                self.assertGreaterEqual(sum(1 for _ in container.decode(video=0)), 5)

            # 2. Concatenación MP3 multiparte + mapeo inverso
            segs = [
                AudioSegmentMap("S1", 1, "a.mp4", "2026-12-15", "06:30:01", SAMPLE_0630_VIDEO, 28.0, 42.0),
                AudioSegmentMap("S2", 2, "b.mp4", "2026-12-15", "07:00:01", SAMPLE_0630_VIDEO, 1140.0, 1155.0),
            ]
            mp3_path, mapped = extract_concat_audio(segs, tmp / "grupo.mp3", gap_sec=1.0, audio_format="mp3")
            self.assertTrue(mp3_path.is_file())
            self.assertGreater(mp3_path.stat().st_size, 15_000)
            self.assertAlmostEqual(mapped[0].concat_start_sec, 0.0, delta=0.2)
            self.assertGreater(mapped[1].concat_start_sec, mapped[0].concat_end_sec)

            s_hit = map_concat_second_to_segment(mapped[1].concat_start_sec + 3.0, mapped)
            self.assertIsNotNone(s_hit)
            assert s_hit is not None
            self.assertEqual(s_hit.segment_id, "S2")
            self.assertAlmostEqual(concat_second_to_orig_second(mapped[1].concat_start_sec + 3.0, s_hit), 1143.0, delta=0.5)

            # 3. Extracción de keyframes nítidos
            kfs = extract_keyframes(SAMPLE_0630_VIDEO, 28.0, 48.0, tmp / "kfs", count=4, max_width=1280)
            self.assertEqual(len(kfs), 4)
            self.assertTrue(all(p.is_file() and p.stat().st_size > 10_000 for _, p in kfs))
            with Image.open(kfs[0][1]) as im:
                self.assertEqual(im.width, 1280)

    @unittest.skipUnless(SAMPLE_0630_VIDEO.is_file(), "Video con audio 06:30 local no presente")
    def test_build_concat_visual_batch_real_video(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            segs = [
                VisualBatchSegmentMap("V1", 1, "S1", "a.mp4", "2026-12-15", "06:30:01", SAMPLE_0630_VIDEO, 10.0, 22.0),
                VisualBatchSegmentMap("V2", 2, "S2", "a.mp4", "2026-12-15", "06:30:01", SAMPLE_0630_VIDEO, 40.0, 52.0),
                VisualBatchSegmentMap("V3", 3, "S5", "a.mp4", "2026-12-15", "06:30:01", SAMPLE_0630_VIDEO, 1140.0, 1152.0),
            ]
            out_batch, mapped = build_concat_visual_batch(
                segs,
                tmp / "real_batch.mp4",
                max_size_mb=9.5,
                target_width=1280,
                target_fps=1.0,
                separator_sec=1.0,
                include_audio=True,
            )
            self.assertTrue(out_batch.is_file())
            self.assertLess(out_batch.stat().st_size, 9.5 * 1024 * 1024)
            self.assertEqual(inspect_audio(out_batch).status, "OK")
            self.assertGreaterEqual(mapped[0].batch_start_sec, 1.0)
            self.assertGreaterEqual(mapped[1].batch_start_sec, mapped[0].batch_end_sec + 1.0)
            self.assertGreaterEqual(mapped[2].batch_start_sec, mapped[1].batch_end_sec + 1.0)
            with av.open(str(out_batch)) as container:
                self.assertIn("video", [s.type for s in container.streams])
                self.assertGreaterEqual(sum(1 for _ in container.decode(video=0)), 30)
