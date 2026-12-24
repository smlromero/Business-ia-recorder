"""Pruebas unitarias 100 % offline para Carril 1 (90 min), Files API y Cola Carril 2."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from fase2_analizador.config import (
    AnalyzerConfig,
    DEFAULT_AUDIO_FREE_MODELS,
    DEFAULT_VISUAL_FREE_MODELS,
    load_config,
    resolve_lane_models,
)
from fase2_analizador.drive_sync import IndexVideoRow
from fase2_analizador.gemini_client import (
    GeminiCallResult,
    GeminiClientError,
    analyze_audio_group,
    analyze_video_clip,
    build_generate_content_payload,
    get_free_circuit_breaker,
    reset_free_circuit_breaker,
)
from fase2_analizador.orchestrator import LockAcquisitionError, ProcessLock, split_lanes
from fase2_analizador.sheets_store import SheetsStore
from fase2_analizador.prompt_builder import (
    AUDIO_STEP1_RESPONSE_SCHEMA,
    STEP1_AUDIO_DIRECT_BOOLEANS,
    build_visual_batch_response_schema,
    build_visual_batch_user_prompt,
    evaluate_step1_audio_direct,
    load_official_product_keys,
    validate_visual_batch_event,
)
from fase2_analizador.visual_queue import (
    QueuedVisualClip,
    VisualQueueStore,
    _merge_queued_windows,
    compute_clip_uid,
    partition_visual_queue_batches,
    should_dispatch_visual_queue,
)


REPO_ROOT = Path(__file__).resolve().parent.parent
LIMA_TZ = ZoneInfo("America/Lima")


class TestModelChainsAndExampleConfig(unittest.TestCase):
    def test_separate_chains_without_35_flash_lite(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_config(str(REPO_ROOT / "fase2_config.example.json"))
        a_pri, a_chain, v_pri, v_chain = resolve_lane_models(cfg)
        self.assertEqual(a_pri, "gemini-3.6-flash")
        self.assertEqual(a_chain, list(DEFAULT_AUDIO_FREE_MODELS))
        self.assertEqual(v_pri, "gemini-4-helium")
        self.assertEqual(v_chain, list(DEFAULT_VISUAL_FREE_MODELS))
        self.assertNotIn("gemini-3.5-flash-lite", a_chain)
        self.assertNotIn("gemini-3.5-flash-lite", v_chain)
        self.assertTrue(cfg.force_free_only)
        self.assertAlmostEqual(cfg.group_hours, 1.5)
        self.assertAlmostEqual(cfg.max_group_active_min, 95.0)
        self.assertAlmostEqual(cfg.files_api_threshold_mb, 8.5)
        self.assertEqual(cfg.visual_batch_size, 12)
        self.assertAlmostEqual(cfg.visual_batch_separator_sec, 3.0)
        self.assertAlmostEqual(cfg.visual_batch_max_duration_sec, 660.0)


class TestGeminiFilesApiAndPacificReset(unittest.TestCase):
    def setUp(self) -> None:
        reset_free_circuit_breaker()

    def tearDown(self) -> None:
        reset_free_circuit_breaker()

    def test_files_api_upload_poll_generate_and_delete_in_finally(self) -> None:
        events_log: list[str] = []
        poll_state = {"calls": 0}

        def fake_upload(file_path, mime_type, api_key, display_name=None, timeout=300):
            events_log.append(f"upload:{mime_type}")
            return {"name": "files/test123", "state": "PROCESSING"}

        def fake_native_json(method, url, api_key, payload=None, timeout=300):
            if method == "GET":
                poll_state["calls"] += 1
                events_log.append(f"poll:{poll_state['calls']}")
                return {"name": "files/test123", "state": "ACTIVE", "uri": "https://example.invalid/files/test123"}
            if method == "POST":
                events_log.append("generate")
                self.assertIn("file_data", payload["contents"][0]["parts"][0])
                self.assertNotIn("mediaProcessing", payload["contents"][0]["parts"][0])
                return {
                    "candidates": [{"content": {"parts": [{"text": '{"eventos": []}'}]}}],
                    "usageMetadata": {"promptTokenCount": 12345, "candidatesTokenCount": 50},
                }
            if method == "DELETE":
                events_log.append("delete")
                raise GeminiClientError("cleanup error simulado", status_code=500)
            raise AssertionError(f"Método inesperado: {method}")

        with tempfile.TemporaryDirectory() as tmp:
            big_mp3 = Path(tmp) / "grupo90m.mp3"
            big_mp3.write_bytes(b"0" * (1024 * 1024 + 512))
            with patch.dict(os.environ, {"GEMINI_FREE_API_KEY": "fk"}, clear=True), patch(
                "fase2_analizador.gemini_client.upload_gemini_file", side_effect=fake_upload
            ), patch(
                "fase2_analizador.gemini_client._http_gemini_native_json", side_effect=fake_native_json
            ), patch("fase2_analizador.gemini_client.time.sleep"):
                res = analyze_audio_group(
                    audio_path=big_mp3,
                    audio_format="mp3",
                    system_prompt="sys",
                    user_prompt="usr",
                    response_schema=AUDIO_STEP1_RESPONSE_SCHEMA,
                    model="gemini-3.6-flash",
                    free_models=["gemini-3.6-flash", "gemini-3.8-flash"],
                    allow_paid_fallback=False,
                    files_api_threshold_mb=0.5,
                )
        self.assertEqual(res.usage["promptTokenCount"], 12345)
        self.assertEqual(events_log, ["upload:audio/mpeg", "poll:1", "generate", "delete"])

    def test_pacific_day_change_unlocks_exhausted_models(self) -> None:
        cb = get_free_circuit_breaker()
        dt_before = datetime(2026, 1, 15, 2, 55, tzinfo=LIMA_TZ)  # 2026-01-14 23:55 PST
        dt_after = datetime(2026, 1, 15, 3, 5, tzinfo=LIMA_TZ)    # 2026-01-15 00:05 PST
        cb.mark_daily_exhausted("RPD", model="gemini-4-helium", now_dt=dt_before)
        self.assertTrue(cb.is_model_exhausted("gemini-4-helium", now_dt=dt_before))
        self.assertFalse(cb.is_model_exhausted("gemini-4-helium", now_dt=dt_after))

    def test_video_files_api_includes_static_media_processing_and_falls_back_on_400(self) -> None:
        vid_payload = build_generate_content_payload(
            model="gemini-4-helium",
            file_uri="https://example.invalid/files/vid1",
            mime_type="video/mp4",
            user_prompt="usr",
            video_fps=1.0,
        )
        vid_part = vid_payload["contents"][0]["parts"][0]
        self.assertEqual(vid_part.get("mediaProcessing"), "STATIC")
        self.assertEqual(vid_part.get("videoMetadata"), {"fps": 1.0})

        vid_no_fps = build_generate_content_payload(
            model="gemini-4-helium",
            file_uri="https://example.invalid/files/vid2",
            mime_type="video/mp4",
            user_prompt="usr",
            video_fps=None,
        )
        vid_no_fps_part = vid_no_fps["contents"][0]["parts"][0]
        self.assertEqual(vid_no_fps_part.get("mediaProcessing"), "STATIC")
        self.assertNotIn("videoMetadata", vid_no_fps_part)

        aud_payload = build_generate_content_payload(
            model="gemini-3.6-flash",
            file_uri="https://example.invalid/files/aud1",
            mime_type="audio/mpeg",
            user_prompt="usr",
            video_fps=1.0,
        )
        aud_part = aud_payload["contents"][0]["parts"][0]
        self.assertNotIn("mediaProcessing", aud_part)
        self.assertNotIn("videoMetadata", aud_part)

        for err_msg, err_body in (
            (
                'Error HTTP 400: Invalid JSON payload received. Unknown name "mediaProcessing"',
                'Unknown name "mediaProcessing"',
            ),
            ("Error HTTP 400", 'invalid argument: "media_processing" is not supported'),
        ):
            events_log: list[str] = []
            post_payloads: list[dict] = []

            def fake_upload(file_path, mime_type, api_key, display_name=None, timeout=300):
                events_log.append(f"upload:{mime_type}")
                return {"name": "files/vid123", "state": "ACTIVE", "uri": "https://example.invalid/files/vid123"}

            def fake_native_json(method, url, api_key, payload=None, timeout=300):
                if method == "POST":
                    events_log.append("generate")
                    post_payloads.append(json.loads(json.dumps(payload)))
                    if len(post_payloads) == 1:
                        raise GeminiClientError(err_msg, status_code=400, body=err_body)
                    return {
                        "candidates": [{"content": {"parts": [{"text": '{"eventos": []}'}]}}],
                        "usageMetadata": {"promptTokenCount": 4321, "candidatesTokenCount": 12},
                    }
                if method == "DELETE":
                    events_log.append("delete")
                    return {}
                raise AssertionError(f"Método inesperado: {method}")

            with tempfile.TemporaryDirectory() as tmp:
                big_mp4 = Path(tmp) / "lote_carril2.mp4"
                big_mp4.write_bytes(b"0" * (1024 * 1024 + 512))
                with patch.dict(os.environ, {"GEMINI_FREE_API_KEY": "fk"}, clear=True), patch(
                    "fase2_analizador.gemini_client.upload_gemini_file", side_effect=fake_upload
                ), patch(
                    "fase2_analizador.gemini_client._http_gemini_native_json", side_effect=fake_native_json
                ), patch("fase2_analizador.gemini_client.time.sleep"):
                    res = analyze_video_clip(
                        file_path=big_mp4,
                        prompt="usr",
                        response_schema=AUDIO_STEP1_RESPONSE_SCHEMA,
                        model="gemini-4-helium",
                        free_models=["gemini-4-helium"],
                        allow_paid_fallback=False,
                        files_api_threshold_mb=0.5,
                        video_fps=1.0,
                        return_meta=True,
                    )

            self.assertEqual(res.usage["promptTokenCount"], 4321)
            self.assertEqual(events_log, ["upload:video/mp4", "generate", "generate", "delete"])
            self.assertEqual(len(post_payloads), 2)
            first_part = post_payloads[0]["contents"][0]["parts"][0]
            second_part = post_payloads[1]["contents"][0]["parts"][0]
            self.assertEqual(first_part.get("mediaProcessing"), "STATIC")
            self.assertEqual(first_part.get("videoMetadata"), {"fps": 1.0})
            self.assertNotIn("mediaProcessing", second_part)
            self.assertEqual(second_part.get("videoMetadata"), {"fps": 1.0})


class TestStep1StrictValidation(unittest.TestCase):
    def _valid_sale(self) -> dict:
        ev = {
            "tipo_movimiento": "VENTA",
            "producto": "Gaseosa Inca Kola 500ml",
            "cantidad": 1,
            "monto_detectado": 3.5,
            "metodo_pago": "EFECTIVO",
            "confianza": "ALTA",
        }
        for k in STEP1_AUDIO_DIRECT_BOOLEANS:
            ev[k] = True
        return ev

    def test_requires_all_seven_booleans_and_official_flag(self) -> None:
        ok, reasons = evaluate_step1_audio_direct(self._valid_sale())
        self.assertTrue(ok)
        self.assertEqual(reasons, [])

        for k in STEP1_AUDIO_DIRECT_BOOLEANS:
            bad = self._valid_sale()
            bad[k] = False
            ok_b, reasons_b = evaluate_step1_audio_direct(bad)
            self.assertFalse(ok_b)
            self.assertIn(f"condicion_falsa:{k}", reasons_b)

        for non_sale in ("INGRESO_MERCADERIA", "EGRESO_CAJA", "REVISAR"):
            ev = self._valid_sale()
            ev["tipo_movimiento"] = non_sale
            ok_ns, _ = evaluate_step1_audio_direct(ev)
            self.assertFalse(ok_ns)

        official = load_official_product_keys(
            [{"nombre_estandar": "Cerveza Pilsen Lata 355ml", "estado": "OFICIAL"}]
        )
        ok_off, r_off = evaluate_step1_audio_direct(
            self._valid_sale(),
            require_official_match=True,
            official_keys=official,
        )
        self.assertFalse(ok_off)
        self.assertIn("producto_no_oficial", r_off)


class TestVisualQueueAndAntiMixValidation(unittest.TestCase):
    def test_atomic_queue_idempotency_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q_path = Path(tmp) / "cola_carril2.json"
            dry_store = VisualQueueStore(q_path, dry_run=True)
            uid = compute_clip_uid("a.mp4", "2026-12-20", 10.0, 45.0)
            clip = QueuedVisualClip(
                clip_uid=uid,
                archivo_origen="a.mp4",
                inicio_s=10.0,
                fin_s=45.0,
                duracion_s=35.0,
                op_date="2026-12-20",
                motivos_pendientes=["condicion_falsa:presentacion_clara"],
                encolado_en="2026-12-20T10:00:00-05:00",
            )
            dry_store.enqueue([clip])
            self.assertFalse(q_path.exists())

            store = VisualQueueStore(q_path, dry_run=False)
            self.assertEqual(store.enqueue([clip]), 1)
            self.assertEqual(store.enqueue([clip]), 0)
            self.assertEqual(len(store.load()), 1)
            self.assertEqual(store.remove_completed([uid]), 1)
            self.assertEqual(len(store.load()), 0)

    def test_accumulation_flush_and_merge_same_file_only(self) -> None:
        cfg = AnalyzerConfig(visual_batch_size=12, visual_batch_max_duration_sec=660.0, daily_flush_time="23:30")
        now_day = datetime(2026, 12, 20, 14, 0, tzinfo=LIMA_TZ)
        items = [
            QueuedVisualClip(
                clip_uid=f"vq_{i}",
                archivo_origen="a.mp4" if i < 2 else "b.mp4",
                inicio_s=10.0 if i == 0 else (30.0 if i == 1 else 10.0),
                fin_s=40.0 if i == 0 else (60.0 if i == 1 else 40.0),
                duracion_s=30.0,
                op_date="2026-12-20",
                encolado_en=(now_day - timedelta(minutes=10)).isoformat(),
            )
            for i in range(3)
        ]
        merged = _merge_queued_windows(items)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["archivo_origen"], "a.mp4")
        self.assertEqual(merged[1]["archivo_origen"], "b.mp4")

        run_now, _, _ = should_dispatch_visual_queue(items, now_day, cfg)
        self.assertFalse(run_now)

        run_flush, _, drain_all = should_dispatch_visual_queue(
            items, datetime(2026, 12, 20, 23, 35, tzinfo=LIMA_TZ), cfg
        )
        self.assertTrue(run_flush)
        self.assertTrue(drain_all)
        batches = partition_visual_queue_batches(merged, max_batch_size=12, max_batch_duration_sec=660.0, drain_all=True)
        self.assertEqual(len(batches), 1)

    def test_visual_batch_enum_and_timestamp_validation(self) -> None:
        schema = build_visual_batch_response_schema(["V1", "V2"])
        self.assertEqual(schema["properties"]["eventos"]["items"]["properties"]["clip_id"]["enum"], ["V1", "V2"])

        segs = [
            SimpleNamespace(clip_id="V1", orig_start_sec=0.0, orig_end_sec=40.0, real_orig_start_sec=100.0),
            SimpleNamespace(clip_id="V2", orig_start_sec=0.0, orig_end_sec=30.0, real_orig_start_sec=500.0),
        ]
        ok, vseg, os_s, os_e, reason = validate_visual_batch_event(
            {"clip_id": "V2", "segundo_en_clip": 5, "segundo_fin_clip": 20},
            segs,
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "OK")
        self.assertIs(vseg, segs[1])
        self.assertEqual((os_s, os_e), (505.0, 520.0))

        bad_ok, _, _, _, bad_reason = validate_visual_batch_event(
            {"clip_id": "V2", "segundo_en_clip": 35, "segundo_fin_clip": 40},
            segs,
        )
        self.assertFalse(bad_ok)
        self.assertIn("timestamp_supera_duracion_clip", bad_reason)

        none_segs = [
            SimpleNamespace(
                clip_id="V1",
                source_segment_id="S1",
                archivo="a.mp4",
                hora_inicio_bloque="10:00:00",
                batch_start_sec=0.0,
                batch_end_sec=40.0,
                orig_start_sec=20.0,
                orig_end_sec=60.0,
                real_orig_start_sec=None,
                real_orig_end_sec=None,
                audio_hypothesis=None,
            ),
            SimpleNamespace(
                clip_id="V2",
                source_segment_id="S2",
                archivo="b.mp4",
                hora_inicio_bloque="10:00:00",
                batch_start_sec=43.0,
                batch_end_sec=73.0,
                orig_start_sec=120.0,
                orig_end_sec=150.0,
                real_orig_start_sec=0.0,
                real_orig_end_sec=30.0,
                audio_hypothesis=None,
            ),
        ]
        prompt = build_visual_batch_user_prompt(none_segs, 73.0)
        self.assertIn("duracion_maxima=0..40s", prompt)
        self.assertIn("hora_real 10:00:00-10:00:30", prompt)

        ok_none, _, s_none, e_none, _ = validate_visual_batch_event(
            {"clip_id": "V1", "segundo_en_clip": 5, "segundo_fin_clip": 10},
            none_segs,
        )
        self.assertTrue(ok_none)
        self.assertEqual((s_none, e_none), (25.0, 30.0))

        ok_zero, _, s_zero, e_zero, _ = validate_visual_batch_event(
            {"clip_id": "V2", "segundo_en_clip": 5, "segundo_fin_clip": 10},
            none_segs,
        )
        self.assertTrue(ok_zero)
        self.assertEqual((s_zero, e_zero), (5.0, 10.0))

    def test_drain_carril2_uses_visual_model_and_visual_free_models(self) -> None:
        analyzer = _import_analyzer_helpers()
        cfg = AnalyzerConfig()
        expected_visual_free_models = [
            "gemini-4-helium",
            "gemini-4-hydrogen",
            "gemini-3.8-flash",
            "gemini-3.6-flash",
        ]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cached_clip = tmp_path / "clip_cache.mp4"
            cached_clip.write_bytes(b"fake-mp4")
            queue_store = VisualQueueStore(tmp_path / "cola_carril2.json", dry_run=False)
            clip = QueuedVisualClip(
                clip_uid=compute_clip_uid("video_c2.mp4", "2026-12-20", 10.0, 40.0),
                archivo_origen="video_c2.mp4",
                inicio_s=10.0,
                fin_s=40.0,
                duracion_s=30.0,
                op_date="2026-12-20",
                bloque_metadata={
                    "fecha_video": "2026-12-20",
                    "hora_inicio_bloque": "10:00:00",
                    "segmento_id": "S1",
                    "cached_clip_path": str(cached_clip),
                },
                encolado_en="2026-12-20T10:05:00-05:00",
            )
            queue_store.enqueue([clip])

            gemini_client_exhausted = MagicMock()
            gemini_client_exhausted.is_free_rpd_exhausted.return_value = True
            out_catalog_ex, removed_ex = analyzer._drain_carril2_visual_queue(
                cfg=cfg,
                drive=MagicMock(),
                sheets=MagicMock(),
                catalog=[],
                work_dir=tmp_path / "work_exhausted",
                queue_store=queue_store,
                gemini_client=gemini_client_exhausted,
                force_flush=True,
                dry_run=False,
            )
            self.assertEqual(out_catalog_ex, [])
            self.assertEqual(removed_ex, 0)
            gemini_client_exhausted.is_free_rpd_exhausted.assert_called_once_with(expected_visual_free_models)
            gemini_client_exhausted.analyze_video_clip.assert_not_called()
            self.assertEqual(len(queue_store.load()), 1)

            gemini_client = MagicMock()
            gemini_client.is_free_rpd_exhausted.return_value = False
            gemini_client.analyze_video_clip.return_value = GeminiCallResult(
                data={"eventos": []},
                model_used="gemini-4-helium",
                tier_used="standard",
                key_source="free",
                usage={"promptTokenCount": 123},
            )

            def fake_build_concat(segments, out_path, **kwargs):
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(b"fake-batch-mp4")
                cursor = 0.0
                for seg in segments:
                    dur = max(0.5, float(seg.orig_end_sec) - float(seg.orig_start_sec))
                    seg.batch_start_sec = cursor
                    seg.batch_end_sec = cursor + dur
                    cursor = seg.batch_end_sec
                return out_path, segments

            with patch.object(analyzer, "build_concat_visual_batch", side_effect=fake_build_concat):
                out_catalog, removed = analyzer._drain_carril2_visual_queue(
                    cfg=cfg,
                    drive=MagicMock(),
                    sheets=MagicMock(),
                    catalog=[],
                    work_dir=tmp_path / "work",
                    queue_store=queue_store,
                    gemini_client=gemini_client,
                    force_flush=True,
                    dry_run=False,
                )

            self.assertEqual(out_catalog, [])
            self.assertEqual(removed, 1)
            self.assertEqual(len(queue_store.load()), 0)
            gemini_client.is_free_rpd_exhausted.assert_called_once_with(expected_visual_free_models)
            gemini_client.analyze_video_clip.assert_called_once()
            call_kwargs = gemini_client.analyze_video_clip.call_args.kwargs
            self.assertEqual(call_kwargs["model"], "gemini-4-helium")
            self.assertEqual(call_kwargs["free_models"], expected_visual_free_models)


def _import_analyzer_helpers():
    """Importa `analyzer.py` tolerando entornos sin PyAV/Pillow."""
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


class TestProcesadoPaso1Filtering(unittest.TestCase):
    def test_procesado_paso1_row_presence_excludes_video_from_lanes_and_cli_targets(self) -> None:
        analyzer = _import_analyzer_helpers()
        store = SheetsStore("dummy-sheet", backend="cli")
        seen_ranges: list[str] = []

        def fake_read_range(range_a1: str):
            seen_ranges.append(range_a1)
            return [
                ["hoy_proc.mp4"],
                ["hoy_paso1.mp4"],
                ["ayer_paso1.mp4"],
                ["hoy_sin_mov.mp4"],
                ["hist_omitido.mp4"],
            ]

        with patch.object(store, "read_range", side_effect=fake_read_range):
            processed = store.load_processed_videos()

        self.assertEqual(seen_ranges, ["Videos_Procesados!A2:A"])
        self.assertIn("hoy_paso1.mp4", processed)
        self.assertIn("ayer_paso1.mp4", processed)

        rows = [
            IndexVideoRow(
                fecha="2026-12-20",
                hora_inicio="08:00:00",
                hora_fin="08:30:00",
                duracion_min=30.0,
                tamano_mb=100.0,
                calidad="2K",
                audio="OK",
                archivo="hoy_paso1.mp4",
                ruta_completa="2026-12-20/hoy_paso1.mp4",
                subido_drive="SI",
                analizado_ia="NO",
            ),
            IndexVideoRow(
                fecha="2026-12-19",
                hora_inicio="09:00:00",
                hora_fin="09:30:00",
                duracion_min=30.0,
                tamano_mb=100.0,
                calidad="2K",
                audio="OK",
                archivo="ayer_paso1.mp4",
                ruta_completa="2026-12-19/ayer_paso1.mp4",
                subido_drive="SI",
                analizado_ia="NO",
            ),
            IndexVideoRow(
                fecha="2026-12-20",
                hora_inicio="10:00:00",
                hora_fin="10:30:00",
                duracion_min=30.0,
                tamano_mb=100.0,
                calidad="2K",
                audio="OK",
                archivo="hoy_nuevo.mp4",
                ruta_completa="2026-12-20/hoy_nuevo.mp4",
                subido_drive="SI",
                analizado_ia="NO",
            ),
        ]

        lane1, lane2 = split_lanes(
            rows=rows,
            processed_videos=processed,
            operational_date="2026-12-20",
        )
        self.assertEqual([r.archivo for r in lane1], ["hoy_nuevo.mp4"])
        self.assertEqual(lane2, [])

        cli_targets = analyzer._select_target_videos(
            index_rows=rows,
            processed_sheet=processed,
            cfg=AnalyzerConfig(),
            target_file=None,
            force=False,
            limit=None,
            min_duration_override=None,
        )
        self.assertEqual([r.archivo for r in cli_targets], ["hoy_nuevo.mp4"])

        forced_targets = analyzer._select_target_videos(
            index_rows=rows,
            processed_sheet=processed,
            cfg=AnalyzerConfig(),
            target_file=None,
            force=True,
            limit=None,
            min_duration_override=None,
        )
        self.assertEqual(
            [r.archivo for r in forced_targets],
            ["hoy_paso1.mp4", "ayer_paso1.mp4", "hoy_nuevo.mp4"],
        )

    def test_orchestrator_lock_symbols_restored_and_functional(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "fase2.lock"
            with ProcessLock(lock_path):
                with self.assertRaises(LockAcquisitionError):
                    with ProcessLock(lock_path):
                        pass
            self.assertFalse(lock_path.exists())


if __name__ == "__main__":
    unittest.main()
