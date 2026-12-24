"""Suite de pruebas unitarias 100% offline para la automatización continua (Bloque 2B)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fase2_analizador.drive_sync import IndexVideoRow
from fase2_analizador.gemini_client import (
    FreeQuotaExhaustedError,
    GeminiClient,
    GeminiClientError,
    reset_free_circuit_breaker,
)
from fase2_analizador.google_backend import resolve_google_backend
from fase2_analizador.orchestrator import (
    LIMA_TZ,
    LockAcquisitionError,
    ProcessLock,
    SchedulePhase,
    evaluate_schedule_phase,
    get_operational_date,
    select_next_dispatch,
    split_lanes,
    validate_drive_file_ready,
    validate_local_video_integrity,
)
from fase2_analizador.quota_tracker import (
    FileRetryStore,
    FreeTierPacer,
    QuotaTelemetryLogger,
)


def _make_row(
    fecha: str = "2026-12-18",
    hora_inicio: str = "10:00:00",
    hora_fin: str = "10:30:00",
    duracion_min: float = 30.0,
    tamano_mb: float = 100.0,
    archivo: str = "caja_2026-12-18_10-00-00_a_10-30-00.mp4",
    subido_drive: str = "SI",
    analizado_ia: str = "NO",
) -> IndexVideoRow:
    return IndexVideoRow(
        fecha=fecha,
        hora_inicio=hora_inicio,
        hora_fin=hora_fin,
        duracion_min=duracion_min,
        tamano_mb=tamano_mb,
        calidad="2K",
        audio="OK",
        archivo=archivo,
        ruta_completa=f"Grabaciones_Negocio/{fecha}/{archivo}",
        subido_drive=subido_drive,
        analizado_ia=analizado_ia,
    )


class TestTimezoneAndOperationalDay(unittest.TestCase):
    """1. Zonas horarias y día operativo 24/7 (America/Lima 00:00 vs America/Los_Angeles)."""

    def test_schedule_phase_is_always_free_only_24_7(self) -> None:
        for hh, mm in ((0, 10), (2, 59), (3, 25), (3, 44), (14, 0), (23, 45)):
            dt = datetime(2026, 12, 18, hh, mm, tzinfo=LIMA_TZ)
            self.assertEqual(evaluate_schedule_phase(dt), SchedulePhase.FREE_ONLY_24_7)

    def test_get_operational_date_uses_lima_midnight_and_video_fecha(self) -> None:
        dt_late = datetime(2026, 12, 17, 23, 59, tzinfo=LIMA_TZ)
        dt_early = datetime(2026, 12, 18, 0, 1, tzinfo=LIMA_TZ)
        dt_0330 = datetime(2026, 12, 18, 3, 30, tzinfo=LIMA_TZ)
        self.assertEqual(get_operational_date(dt_late), "2026-12-17")
        self.assertEqual(get_operational_date(dt_early), "2026-12-18")
        self.assertEqual(get_operational_date(dt_0330), "2026-12-18")
        self.assertEqual(get_operational_date(dt_0330, video_fecha="2026-12-17"), "2026-12-17")


class TestLanesAndDispatch(unittest.TestCase):
    """2. Dos carriles y despacho 90 min (split_lanes + select_next_dispatch)."""

    def test_split_lanes_layer1_filters_and_separates_24h(self) -> None:
        rows = [
            _make_row(archivo="not_uploaded.mp4", subido_drive="PENDIENTE"),
            _make_row(archivo="already_ai.mp4", analizado_ia="SI"),
            _make_row(archivo="in_sheet.mp4"),
            _make_row(fecha="2026-12-18", hora_inicio="14:00:00", archivo="hoy_1400.mp4"),
            _make_row(fecha="2026-12-18", hora_inicio="23:30:00", archivo="hoy_2330.mp4"),
            _make_row(fecha="2026-12-17", hora_inicio="18:00:00", archivo="ayer_1800.mp4"),
        ]
        lane1, lane2 = split_lanes(
            rows=rows,
            processed_videos={"in_sheet.mp4"},
            operational_date="2026-12-18",
        )
        self.assertEqual([r.archivo for r in lane1], ["hoy_1400.mp4", "hoy_2330.mp4"])
        self.assertEqual([r.archivo for r in lane2], ["ayer_1800.mp4"])

    def test_free_only_24_7_dispatches_lane1_on_90min_or_flush_else_lane2(self) -> None:
        now = datetime(2026, 12, 18, 15, 0, tzinfo=LIMA_TZ)
        lane1_short = [_make_row(duracion_min=30.0, archivo="l1_a.mp4")]
        lane2 = [_make_row(fecha="2026-12-17", duracion_min=30.0, archivo="l2_a.mp4")]

        # Carril 1 < 90 min y sin timeout -> despacha backlog en Free
        plan_l2 = select_next_dispatch(
            lane1_rows=lane1_short,
            lane2_rows=lane2,
            now_lima=now,
            phase=SchedulePhase.FREE_ONLY_24_7,
            latest_lane1_upload_time=now - timedelta(minutes=30),
        )
        self.assertEqual(plan_l2.action, "DISPATCH")
        self.assertEqual(plan_l2.lane, "LANE_2_BACKLOG")
        self.assertFalse(plan_l2.allow_paid_fallback)

        # Carril 1 >= 90 min (3 videos de 30 min) -> prioridad sobre backlog, sin Paid
        lane1_90m = [
            _make_row(hora_inicio=f"{10 + i}:00:00", duracion_min=30.0, archivo=f"l1_{i}.mp4")
            for i in range(3)
        ]
        plan_l1 = select_next_dispatch(
            lane1_rows=lane1_90m,
            lane2_rows=lane2,
            now_lima=now,
            phase=SchedulePhase.FREE_ONLY_24_7,
        )
        self.assertEqual(plan_l1.action, "DISPATCH")
        self.assertEqual(plan_l1.lane, "LANE_1_HOY")
        self.assertFalse(plan_l1.allow_paid_fallback)
        self.assertEqual(len(plan_l1.rows), 3)

        # Flush diario 23:30 para bloque parcial (< 90 min)
        plan_flush = select_next_dispatch(
            lane1_rows=lane1_short,
            lane2_rows=[],
            now_lima=datetime(2026, 12, 18, 23, 35, tzinfo=LIMA_TZ),
            phase=SchedulePhase.FREE_ONLY_24_7,
            daily_flush_time="23:30",
        )
        self.assertEqual(plan_flush.action, "DISPATCH")
        self.assertEqual(plan_flush.lane, "LANE_1_HOY")
        self.assertFalse(plan_flush.allow_paid_fallback)

        # Flush por inactividad (>= 90 min desde el último video)
        plan_inact = select_next_dispatch(
            lane1_rows=lane1_short,
            lane2_rows=[],
            now_lima=now,
            phase=SchedulePhase.FREE_ONLY_24_7,
            inactivity_flush_min=90,
            latest_video_activity_lima=now - timedelta(minutes=95),
        )
        self.assertEqual(plan_inact.action, "DISPATCH")
        self.assertEqual(plan_inact.lane, "LANE_1_HOY")
        self.assertFalse(plan_inact.allow_paid_fallback)

    def test_free_rpd_exhausted_without_paid_returns_wait_for_reset(self) -> None:
        now = datetime(2026, 12, 18, 3, 10, tzinfo=LIMA_TZ)
        lane1 = [_make_row(fecha="2026-12-18", duracion_min=90.0, archivo="l1.mp4")]
        plan = select_next_dispatch(
            lane1_rows=lane1,
            lane2_rows=[],
            now_lima=now,
            phase=SchedulePhase.FREE_ONLY_24_7,
            free_rpd_exhausted=True,
        )
        self.assertEqual(plan.action, "WAIT_FOR_RESET")
        self.assertFalse(plan.allow_paid_fallback)


class TestPacerAndTelemetry(unittest.TestCase):
    """3. Pacing inicio-a-inicio (FreeTierPacer) y telemetría (QuotaTelemetryLogger)."""

    def test_free_tier_pacer_start_to_start_and_zero_wait_paid(self) -> None:
        clock = [100.0]
        sleeps = []

        def fake_monotonic() -> float:
            return clock[0]

        def fake_sleep(sec: float) -> None:
            sleeps.append(sec)
            clock[0] += sec

        pacer = FreeTierPacer(min_interval_sec=60.0, monotonic_fn=fake_monotonic, sleep_fn=fake_sleep)
        self.assertEqual(pacer.wait_if_needed("FREE"), 0.0)

        clock[0] += 25.0  # pasaron 25 s -> debe dormir 35 s
        self.assertEqual(pacer.wait_if_needed("FREE"), 35.0)
        self.assertEqual(sleeps, [35.0])

        clock[0] += 65.0  # pasaron >= 60 s -> no duerme
        self.assertEqual(pacer.wait_if_needed("FREE"), 0.0)

        clock[0] += 5.0  # PAID_FLEX nunca espera
        self.assertEqual(pacer.wait_if_needed("PAID_FLEX"), 0.0)
        self.assertEqual(sleeps, [35.0])

    def test_telemetry_jsonl_and_pacific_daily_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 2026-01-15 02:50 Lima = 2026-01-14 23:50 Pacífico
            current_dt = [datetime(2026, 1, 15, 2, 50, tzinfo=LIMA_TZ)]
            logger = QuotaTelemetryLogger(log_dir=Path(tmp), now_fn=lambda: current_dt[0])

            rec1 = logger.log_event("FREE", "OK", "bloque 1")
            rec2 = logger.log_event("FREE", "RPM_429", "429 rpm")
            self.assertEqual(rec1["free_success_count_today"], 1)
            self.assertEqual(rec2["first_block_time"], current_dt[0].isoformat(timespec="seconds"))

            log_file = Path(tmp) / "quota_stats_2026-01-15.jsonl"
            self.assertTrue(log_file.is_file())
            lines = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(lines), 2)

            # Avanza a 03:05 Lima -> cambia día en America/Los_Angeles (2026-01-15 00:05)
            current_dt[0] = datetime(2026, 1, 15, 3, 5, tzinfo=LIMA_TZ)
            rec3 = logger.log_event("FREE", "OK", "nuevo dia pacifico")
            self.assertEqual(rec3["free_success_count_today"], 1)
            self.assertIsNone(rec3["first_block_time"])


class TestGeminiClientPaidBlock(unittest.TestCase):
    """4. Bloqueo estricto de Paid en GeminiClient con transporte HTTP mockeado."""

    def setUp(self) -> None:
        reset_free_circuit_breaker()

    def tearDown(self) -> None:
        reset_free_circuit_breaker()

    def test_429_rpd_raises_free_quota_exhausted_without_calling_paid(self) -> None:
        called_keys = []

        def fake_http_json(method, url, api_key, payload=None, timeout=180):
            called_keys.append(api_key)
            raise GeminiClientError(
                "HTTP 429",
                status_code=429,
                body="Quota exceeded for metric: GenerateRequestsPerDay, Please retry in 12h",
            )

        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "test.mp3"
            audio.write_bytes(b"ID3" + b"\x00" * 32)
            with patch.dict(
                os.environ,
                {"GEMINI_FREE_API_KEY": "free-key-1", "GEMINI_PAID_KEY_V2": "paid-key-2"},
                clear=False,
            ), patch("fase2_analizador.gemini_client._http_json", side_effect=fake_http_json):
                client = GeminiClient(allow_paid_fallback=False)
                with self.assertRaises(FreeQuotaExhaustedError):
                    client.analyze_audio_group(
                        audio_path=audio,
                        audio_format="mp3",
                        system_prompt="sys",
                        user_prompt="usr",
                        response_schema={"type": "object", "properties": {}},
                    )
                self.assertTrue(client.is_free_rpd_exhausted())
                self.assertEqual(called_keys, ["free-key-1"])
                client.reset_rpd_state()
                self.assertFalse(client.is_free_rpd_exhausted())

    def test_503_with_paid_disabled_never_calls_paid(self) -> None:
        called_keys = []

        def fake_http_json(method, url, api_key, payload=None, timeout=180):
            called_keys.append(api_key)
            raise GeminiClientError("HTTP 503", status_code=503, body="Service Unavailable")

        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "test.mp3"
            audio.write_bytes(b"ID3" + b"\x00" * 32)
            with patch.dict(
                os.environ,
                {"GEMINI_FREE_API_KEY": "free-key-1", "GEMINI_PAID_KEY_V2": "paid-key-2"},
                clear=False,
            ), patch(
                "fase2_analizador.gemini_client._http_json", side_effect=fake_http_json
            ), patch("fase2_analizador.gemini_client.time.sleep") as mock_sleep:
                client = GeminiClient(allow_paid_fallback=False)
                with self.assertRaises(GeminiClientError) as ctx:
                    client.analyze_audio_group(
                        audio_path=audio,
                        audio_format="mp3",
                        system_prompt="sys",
                        user_prompt="usr",
                        response_schema={"type": "object", "properties": {}},
                    )
                self.assertEqual(ctx.exception.status_code, 503)
                self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [25.0])
                self.assertEqual(len(called_keys), 2)
                self.assertTrue(all(k == "free-key-1" for k in called_keys))
                self.assertNotIn("paid-key-2", called_keys)

    def test_group_503_long_retries_recover_24_7(self) -> None:
        from zoneinfo import ZoneInfo
        from fase2_analizador.analyzer import _execute_group_with_503_retries

        tz_lima = ZoneInfo("America/Lima")
        attempts = {"n": 0}

        def flaky_group():
            attempts["n"] += 1
            if attempts["n"] <= 1:
                raise GeminiClientError("HTTP 503", status_code=503, body="Service Unavailable")
            return ["ok"]

        with patch("fase2_analizador.analyzer.time.sleep") as mock_sleep:
            res = _execute_group_with_503_retries(flaky_group, "grupo 1/1", tz_lima)
        self.assertEqual(res, ["ok"])
        self.assertEqual(attempts["n"], 2)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [180])

        def always_503():
            raise GeminiClientError("HTTP 503", status_code=503, body="Service Unavailable")

        with patch("fase2_analizador.analyzer.time.sleep") as mock_sleep:
            with self.assertRaises(GeminiClientError) as ctx:
                _execute_group_with_503_retries(always_503, "grupo 1/1", tz_lima)
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [180])


    def test_multi_model_free_rotation_on_503_and_rpd_and_force_free_only(self) -> None:
        from fase2_analizador.config import load_config
        from fase2_analizador.gemini_client import reset_free_circuit_breaker

        reset_free_circuit_breaker()
        with patch.dict(
            os.environ,
            {
                "FASE2_FORCE_FREE_ONLY": "true",
                "FASE2_AUDIO_MODEL": "gemini-3.6-flash",
                "FASE2_AUDIO_FREE_MODELS": "gemini-3.6-flash,gemini-3.8-flash",
                "FASE2_VISUAL_MODEL": "gemini-4-helium",
                "FASE2_VISUAL_FREE_MODELS": "gemini-4-helium,gemini-4-hydrogen,gemini-3.8-flash,gemini-3.6-flash",
                "FASE2_PAID_MODEL": "gemini-3.8-flash",
            },
            clear=False,
        ):
            cfg = load_config()
            self.assertTrue(cfg.force_free_only)
            self.assertEqual(cfg.audio_model, "gemini-3.6-flash")
            self.assertEqual(
                cfg.visual_free_models,
                ["gemini-4-helium", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"],
            )
            self.assertEqual(cfg.paid_model, "gemini-3.8-flash")

        seen_models = []
        def fake_http(method, url, api_key, payload=None, timeout=300):
            m = payload["model"]
            seen_models.append(m)
            if m == "m-503":
                raise GeminiClientError("HTTP 503", status_code=503, body="high demand")
            if m == "m-rpd":
                raise GeminiClientError("HTTP 429", status_code=429, body="GenerateRequestsPerDay limit: 20")
            return {
                "choices": [{"message": {"content": '{"eventos": []}'}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            }

        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "t.mp3"
            audio.write_bytes(b"ID3" + b"\x00" * 32)
            with patch.dict(os.environ, {"GEMINI_FREE_API_KEY": "fk"}, clear=True), patch(
                "fase2_analizador.gemini_client._http_json", side_effect=fake_http
            ), patch("fase2_analizador.gemini_client.time.sleep"):
                client = GeminiClient(allow_paid_fallback=False)
                res = client.analyze_audio_group(
                    audio_path=audio,
                    audio_format="mp3",
                    system_prompt="s",
                    user_prompt="u",
                    response_schema={"type": "object", "properties": {}},
                    model="m-503",
                    free_models=["m-503", "m-rpd", "m-ok"],
                )
                self.assertEqual(res.model_used, "m-ok")
                self.assertEqual(seen_models, ["m-503", "m-rpd", "m-ok"])
                self.assertFalse(client.is_free_rpd_exhausted(["m-503", "m-rpd", "m-ok"]))
                self.assertTrue(client.is_free_rpd_exhausted(["m-rpd"]))


class TestDefenseLayersAndLock(unittest.TestCase):
    """5. Defensa Capas 2 y 3 + Concurrencia (ProcessLock)."""

    def test_validate_drive_file_ready(self) -> None:
        now = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
        row = _make_row(tamano_mb=100.0)
        mature_ts = (now - timedelta(seconds=180)).isoformat()
        recent_ts = (now - timedelta(seconds=30)).isoformat()

        self.assertFalse(validate_drive_file_ready(row, None, now)[0])
        self.assertFalse(
            validate_drive_file_ready(row, {"size": "0", "modifiedTime": mature_ts}, now)[0]
        )
        self.assertFalse(
            validate_drive_file_ready(
                row, {"size": str(10 * 1024 * 1024), "modifiedTime": mature_ts}, now
            )[0]
        )
        self.assertFalse(
            validate_drive_file_ready(
                row, {"size": str(100 * 1024 * 1024), "modifiedTime": recent_ts}, now
            )[0]
        )
        ok, msg = validate_drive_file_ready(
            row, {"size": str(100 * 1024 * 1024), "modifiedTime": mature_ts}, now
        )
        self.assertTrue(ok, msg)

    def test_file_retry_store_persistence_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "retry_state.json"
            store = FileRetryStore(state_path, max_retries=3)
            self.assertEqual(store.record_failure("a.mp4"), (1, False))
            self.assertEqual(store.record_failure("a.mp4"), (2, False))

            # Recarga desde disco para verificar persistencia
            reloaded = FileRetryStore(state_path, max_retries=3)
            self.assertEqual(reloaded.record_failure("a.mp4"), (3, True))
            reloaded.clear("a.mp4")
            self.assertEqual(reloaded.get_count("a.mp4"), 0)

    def test_validate_local_video_integrity_with_mocked_av(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "sample.mp4"
            video.write_bytes(b"fake-mp4")

            class _FakeContainer:
                def __init__(self, streams, duration):
                    self.streams = streams
                    self.duration = duration

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            fake_av_ok = SimpleNamespace(
                open=lambda _p: _FakeContainer(SimpleNamespace(video=[object()]), 1000000)
            )
            with patch.dict(sys.modules, {"av": fake_av_ok}):
                ok, _ = validate_local_video_integrity(video)
                self.assertTrue(ok)

            def _raise_corrupt(_p):
                raise RuntimeError("corrupt moov atom")

            fake_av_bad = SimpleNamespace(open=_raise_corrupt)
            with patch.dict(sys.modules, {"av": fake_av_bad}):
                ok, _ = validate_local_video_integrity(video)
                self.assertFalse(ok)

    def test_process_lock_prevents_double_acquire_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "fase2.lock"
            with ProcessLock(lock_path):
                self.assertTrue(lock_path.is_file())
                with self.assertRaises(LockAcquisitionError):
                    with ProcessLock(lock_path):
                        pass
            self.assertFalse(lock_path.exists())


class TestGoogleBackendResolution(unittest.TestCase):
    """6. Bloque 0 (resolve_google_backend)."""

    def test_auto_and_explicit_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            creds = Path(tmp) / "sa.json"
            creds.write_text("{}", encoding="utf-8")

            self.assertEqual(resolve_google_backend("auto", str(creds)), "google_api")
            with patch.dict(os.environ, {"FASE2_GOOGLE_CREDENTIALS_FILE": str(creds)}, clear=False):
                self.assertEqual(resolve_google_backend("auto", ""), "google_api")

            missing = str(Path(tmp) / "no_existe.json")
            with patch.dict(
                os.environ,
                {"FASE2_GOOGLE_CREDENTIALS_FILE": "", "GOOGLE_APPLICATION_CREDENTIALS": ""},
                clear=False,
            ):
                self.assertEqual(resolve_google_backend("auto", missing), "cli")

            self.assertEqual(resolve_google_backend("cli", str(creds)), "cli")
            self.assertEqual(resolve_google_backend("google_api", missing), "google_api")



class TestCorruptMediaResilience(unittest.TestCase):
    def test_safe_decode_packet_ignores_av_error(self) -> None:
        import av
        from fase2_analizador.motion_filter import _safe_decode_packet

        try:
            err = av.error.InvalidDataError(1094995529, "Invalid data")
        except TypeError:
            err = getattr(av, "FFmpegError", OSError)(1094995529, "Invalid data")

        class BadPacket:
            def decode(self):
                raise err

        self.assertEqual(_safe_decode_packet(BadPacket()), [])

    def test_inspect_audio_survives_corrupt_packet_without_crashing(self) -> None:
        import av
        from unittest.mock import MagicMock, patch
        from fase2_analizador.motion_filter import inspect_audio

        try:
            err = av.error.InvalidDataError(1094995529, "Invalid data")
        except TypeError:
            err = getattr(av, "FFmpegError", OSError)(1094995529, "Invalid data")

        class BadPacket:
            dts = 1
            def decode(self):
                raise err

        fake_stream = MagicMock()
        fake_stream.type = "audio"
        fake_stream.rate = 16000

        fake_container = MagicMock()
        fake_container.streams = [fake_stream]
        fake_container.demux.return_value = [BadPacket()]
        fake_container.__enter__.return_value = fake_container
        fake_container.__exit__.return_value = False

        with patch("fase2_analizador.motion_filter.av.open", return_value=fake_container):
            rep = inspect_audio("/tmp/corrupt_1s.mp4")

        self.assertTrue(rep.has_stream)
        self.assertEqual(rep.status, "MUDO_CAMARA")
        self.assertEqual(rep.max_abs, 0)

if __name__ == "__main__":
    unittest.main()
