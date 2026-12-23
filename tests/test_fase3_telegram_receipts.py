"""Pruebas unitarias 100 % offline para Fase 3.2: Telegram, comandos, OCR Free, 3 candados y conciliación."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from typing import Any, Callable, Dict, List, Optional
from unittest import mock
import urllib.error

from fase3_stock_chat import (
    ActionButton,
    FreeOcrResult,
    FreeOcrUnavailableError,
    FreeOnlyCircuitBreaker,
    FreeOnlyPolicyError,
    IncomingEvent,
    Phase3Config,
    SYSTEM_KEY_AWAITING_COUNT_PREFIX,
    SYSTEM_KEY_TELEGRAM_OFFSET,
    TEMPLATE_AMBIGUOUS_RECONCILIATION,
    TEMPLATE_Q1_CRITICAL_STOCK,
    TEMPLATE_Q3_STOCK_DIGEST,
    TEMPLATE_STOCK_MICRO_VERIF,
    TelegramAdapter,
    TelegramApiError,
    append_stock_movement,
    bootstrap_admin_users,
    check_user_authorization,
    evaluate_inventory,
    evaluate_three_locks,
    extract_receipt_ocr_free,
    get_current_stock,
    handle_incoming_event,
    has_external_payment_keyword,
    ingest_cash_event,
    init_db,
    open_connection,
    process_incoming_receipt,
    reconcile_pending_receipts,
    reconcile_receipt,
    render_telegram_template,
    reprocess_pending_ocr_receipts,
    resolve_ambiguous_reconciliation_token,
    resolve_free_ocr_models,
    resolve_pacific_timezone,
    resolve_receipt_action_token,
    resolve_timezone,
    run_preflight_check,
    validate_phase3_config,
)


LIMA_TZ = resolve_timezone("America/Lima")
PACIFIC_TZ = resolve_pacific_timezone()
FAKE_JPEG = b"\xff\xd8\xff\xe0" + b"JFIF" + (b"\x00" * 32)
FAKE_PNG = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 32)


class _FakeHttpResponse:
    def __init__(self, payload: bytes) -> None:
        self._stream = io.BytesIO(payload)

    def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _make_http_error(url: str, code: int, body: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg=f"HTTP {code}",
        hdrs={},  # type: ignore[arg-type]
        fp=io.BytesIO(body.encode("utf-8")),
    )


class _RecordingAdapter:
    """Adaptador simulado con verificación opcional de ausencia de transacción SQLite."""

    def __init__(
        self,
        conn,
        *,
        media_bytes: bytes = FAKE_JPEG,
        fail_on_send: bool = False,
        assert_no_tx: bool = True,
        on_before_send: Optional[Callable[[], None]] = None,
    ) -> None:
        self.conn = conn
        self.media_bytes = media_bytes
        self.fail_on_send = fail_on_send
        self.assert_no_tx = assert_no_tx
        self.on_before_send = on_before_send
        self.messages: List[Dict[str, Any]] = []
        self.templates: List[Dict[str, Any]] = []
        self.acks: List[Dict[str, Any]] = []
        self.edits: List[Dict[str, Any]] = []
        self._seq = 0

    def _check_tx(self) -> None:
        if self.assert_no_tx and self.conn.in_transaction:
            raise AssertionError("Se llamó a red externa con una transacción SQLite abierta.")

    def _next_id(self) -> str:
        self._seq += 1
        return f"m_{self._seq}"

    def send_message(
        self,
        chat_id: str,
        text: str,
        actions: Optional[List[ActionButton]] = None,
    ) -> str:
        self._check_tx()
        if self.on_before_send is not None:
            self.on_before_send()
        if self.fail_on_send:
            raise RuntimeError("Fallo simulado de red.")
        mid = self._next_id()
        self.messages.append({"id": mid, "chat_id": chat_id, "text": text, "actions": list(actions or [])})
        return mid

    def send_template(
        self,
        chat_id: str,
        template_name: str,
        params: Dict[str, Any],
        actions: Optional[List[ActionButton]] = None,
    ) -> str:
        self._check_tx()
        if self.on_before_send is not None:
            self.on_before_send()
        if self.fail_on_send:
            raise RuntimeError("Fallo simulado de plantilla.")
        mid = self._next_id()
        self.templates.append(
            {
                "id": mid,
                "chat_id": chat_id,
                "template_name": template_name,
                "params": dict(params),
                "actions": list(actions or []),
            }
        )
        return mid

    def edit_message(
        self,
        chat_id: str,
        message_id: str,
        text: str,
        actions: Optional[List[ActionButton]] = None,
    ) -> None:
        self._check_tx()
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text})

    def download_media(self, media_ref: str) -> bytes:
        self._check_tx()
        return self.media_bytes

    def ack_action(self, event: IncomingEvent, notice: str = "") -> None:
        self._check_tx()
        self.acks.append({"token": event.action_token, "notice": notice})

    def run_forever(self, handler: Callable[[IncomingEvent], None]) -> None:
        return None


def _insert_product(
    conn,
    id_producto: str,
    nombre: str,
    *,
    estado: str = "OFICIAL",
    controla_stock: int = 1,
    importancia: str = "ALTA",
    stock_minimo_manual: float = 2.0,
    stock_alerta_manual: float = 6.0,
    stock_objetivo: float = 24.0,
) -> None:
    key = " ".join("".join(ch.lower() if ch.isalnum() else " " for ch in nombre).split())
    conn.execute(
        """
        INSERT INTO productos (
            id_producto, nombre_estandar, nombre_key, estado, controla_stock,
            importancia, stock_minimo_manual, stock_alerta_manual, stock_objetivo
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            id_producto,
            nombre,
            key,
            estado,
            controla_stock,
            importancia,
            stock_minimo_manual,
            stock_alerta_manual,
            stock_objetivo,
        ),
    )
    conn.commit()


def _insert_alias_proveedor(
    conn,
    ruc_proveedor: str,
    texto_boleta_key: str,
    id_producto: str,
    factor: float,
) -> None:
    conn.execute(
        """
        INSERT INTO alias_proveedor (
            ruc_proveedor, texto_boleta_key, id_producto, factor_conversion,
            aprobado_por, aprobado_en
        ) VALUES (?, ?, ?, ?, '1001', '2026-06-01T10:00:00-05:00');
        """,
        (ruc_proveedor, texto_boleta_key, id_producto, factor),
    )
    conn.commit()


class TestFase32TelegramReceipts(unittest.TestCase):
    """Pruebas offline integrales de Fase 3.2."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.conn = open_connection(":memory:")
        init_db(self.conn)
        self.cfg = Phase3Config()
        self.cfg.boletas.comprobantes_dir = str(Path(self.tmpdir.name) / "comprobantes")
        self.admin_id = "100001"
        bootstrap_admin_users(self.conn, channel="telegram", admin_ids=[self.admin_id])
        self.adapter = _RecordingAdapter(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmpdir.cleanup()

    def test_whitelist_blocks_unauthorized_before_db_or_ai(self) -> None:
        ocr_called = False

        def _fake_ocr(**_kwargs: Any) -> FreeOcrResult:
            nonlocal ocr_called
            ocr_called = True
            raise AssertionError("No debe llamarse a OCR para usuario no autorizado.")

        # Mensaje, foto y callback de usuario no autorizado
        for ev in (
            IncomingEvent("telegram", "999999", "999999", "/stock", None, None, "2026-06-20T10:00:00Z"),
            IncomingEvent("telegram", "999999", "999999", "boleta", "file_1", None, "2026-06-20T10:00:00Z"),
            IncomingEvent("telegram", "999999", "999999", None, None, "tk_fake", "2026-06-20T10:00:00Z"),
        ):
            ok = handle_incoming_event(self.conn, self.cfg, ev, self.adapter, ocr_fn=_fake_ocr)
            self.assertFalse(ok)

        self.assertFalse(ocr_called)
        self.assertEqual(self.adapter.messages, [])
        self.assertEqual(len(self.adapter.acks), 1)

        # Preparación por roles: OPERADOR rechazado por defecto en ADMIN, aceptado cuando se permite
        self.conn.execute(
            "INSERT INTO usuarios_autorizados (canal, usuario_externo_id, nombre, rol, activo) VALUES ('telegram', '200002', 'Op', 'OPERADOR', 1);"
        )
        self.conn.commit()
        self.assertEqual(check_user_authorization(self.conn, "telegram", "200002", ("ADMIN",)), (False, None))
        self.assertEqual(
            check_user_authorization(self.conn, "telegram", "200002", ("ADMIN", "OPERADOR")),
            (True, "OPERADOR"),
        )

    def test_telegram_adapter_token_redaction_offset_non_private_and_media_limit(self) -> None:
        secret_token = "123456:SECRET_TOKEN_XYZ_987"
        requests_seen: List[str] = []

        def _failing_opener(req, timeout=30):
            requests_seen.append(req.full_url)
            self.assertFalse(self.conn.in_transaction)
            raise _make_http_error(req.full_url, 401, f"Unauthorized for bot{secret_token}/sendMessage")

        tg = TelegramAdapter(self.conn, bot_token=secret_token, opener=_failing_opener, max_media_bytes=2048)
        with self.assertRaises(TelegramApiError) as ctx:
            tg.send_message(self.admin_id, "hola")
        self.assertNotIn(secret_token, str(ctx.exception))
        self.assertIn("[REDACTED]", str(ctx.exception))

        # getUpdates: descarta grupo, procesa privado y avanza telegram_update_offset después de procesar
        updates_payload = {
            "ok": True,
            "result": [
                {
                    "update_id": 100,
                    "message": {
                        "date": 1700000000,
                        "from": {"id": int(self.admin_id)},
                        "chat": {"id": -555, "type": "group"},
                        "text": "/stock",
                    },
                },
                {
                    "update_id": 101,
                    "callback_query": {
                        "id": "cb_101",
                        "from": {"id": int(self.admin_id)},
                        "data": "tk_abc123",
                        "message": {"date": 1700000001, "chat": {"id": int(self.admin_id), "type": "private"}},
                    },
                },
            ],
        }
        calls: List[str] = []

        def _ok_opener(req, timeout=30):
            self.assertFalse(self.conn.in_transaction)
            calls.append(req.full_url)
            if req.full_url.endswith("/getUpdates"):
                return _FakeHttpResponse(json.dumps(updates_payload).encode("utf-8"))
            if req.full_url.endswith("/answerCallbackQuery"):
                return _FakeHttpResponse(json.dumps({"ok": True, "result": True}).encode("utf-8"))
            if req.full_url.endswith("/getFile"):
                return _FakeHttpResponse(
                    json.dumps({"ok": True, "result": {"file_path": "photos/a.jpg", "file_size": 5000}}).encode("utf-8")
                )
            return _FakeHttpResponse(json.dumps({"ok": True, "result": {"message_id": 7}}).encode("utf-8"))

        tg_ok = TelegramAdapter(self.conn, bot_token=secret_token, opener=_ok_opener, max_media_bytes=2048)
        received: List[IncomingEvent] = []

        def _handler(ev: IncomingEvent) -> None:
            # El offset aún NO debe haber avanzado a 101 mientras corre el handler.
            row = self.conn.execute(
                "SELECT valor FROM estado_sistema WHERE clave = ?;",
                (SYSTEM_KEY_TELEGRAM_OFFSET,),
            ).fetchone()
            self.assertEqual(str(row[0]), "100")
            received.append(ev)
            tg_ok.ack_action(ev, "Ok")

        count = tg_ok.poll_once(_handler, timeout_sec=0)
        self.assertEqual(count, 1)
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0].action_token, "tk_abc123")
        row_after = self.conn.execute(
            "SELECT valor FROM estado_sistema WHERE clave = ?;",
            (SYSTEM_KEY_TELEGRAM_OFFSET,),
        ).fetchone()
        self.assertEqual(str(row_after[0]), "101")

        # Tope de tamaño en download_media
        with self.assertRaises(ValueError):
            tg_ok.download_media("big_file")

        # Renderizado de plantillas en español
        self.assertIn("ALERTA Q1", render_telegram_template(TEMPLATE_Q1_CRITICAL_STOCK, {"producto": "Inca", "stock_actual": 1}))
        self.assertIn("Resumen Q3", render_telegram_template(TEMPLATE_Q3_STOCK_DIGEST, {"fecha": "2026-06-20", "items": [{"producto": "Sal", "stock_actual": 0}]}))
        self.assertIn("¿Es correcto?", render_telegram_template(TEMPLATE_STOCK_MICRO_VERIF, {"producto": "Agua", "stock_actual": 4}))
        self.assertIn("Conciliación ambigua", render_telegram_template(TEMPLATE_AMBIGUOUS_RECONCILIATION, {"comprobante_id": 5, "monto_total": 100.0, "candidatos": [{"hora": "10:15:00", "monto_detectado": 100.0, "notas": "pago"}]}))

    def test_deterministic_commands_without_gemini_key(self) -> None:
        now = datetime(2026, 6, 20, 12, 0, tzinfo=LIMA_TZ)
        _insert_product(self.conn, "PROD-0001", "Coca Cola 500ml", importancia="ALTA", stock_minimo_manual=2, stock_alerta_manual=6)
        _insert_product(self.conn, "PROD-0002", "Galleta Soda", importancia="BAJA", stock_minimo_manual=2)

        def _send(text: str) -> str:
            ev = IncomingEvent("telegram", self.admin_id, self.admin_id, text, None, None, now.isoformat())
            with mock.patch.dict(os.environ, {}, clear=True):
                handle_incoming_event(self.conn, self.cfg, ev, self.adapter, now=now)
            return self.adapter.messages[-1]["text"]

        self.assertIn("/stock", _send("/start"))
        self.assertIn("/compras", _send("/ayuda"))
        self.assertIn("Coca Cola 500ml", _send("/stock"))
        self.assertIn("[Q1]", _send("/compras"))

        self.assertIn("Ingreso registrado", _send("/ingreso Coca Cola 500ml 10"))
        self.assertAlmostEqual(get_current_stock(self.conn, "PROD-0001"), 10.0)

        # Ajuste negativo rechazado, valores no finitos rechazados con mensaje claro, delta == 0 no crea fila 0
        self.assertIn("no puede ser negativo", _send("/ajuste Coca Cola 500ml -1"))
        self.assertIn("inválido", _send("/ajuste Coca Cola 500ml NaN"))
        self.assertIn("finito", _send("/ingreso Coca Cola 500ml inf"))
        self.assertIn("inválido", _send("/merma Coca Cola 500ml NaN"))
        movs_before = self.conn.execute("SELECT COUNT(*) FROM movimientos_stock;").fetchone()[0]
        self.assertIn("sin diferencias", _send("/ajuste Coca Cola 500ml 10"))
        movs_after = self.conn.execute("SELECT COUNT(*) FROM movimientos_stock;").fetchone()[0]
        self.assertEqual(movs_after, movs_before)

        self.assertIn("Ajuste aplicado", _send("/ajuste Coca Cola 500ml 8"))
        self.assertAlmostEqual(get_current_stock(self.conn, "PROD-0001"), 8.0)

        self.assertIn("Merma registrada", _send("/merma Coca Cola 500ml 2 envase roto"))
        self.assertAlmostEqual(get_current_stock(self.conn, "PROD-0001"), 6.0)

        self.assertIn("No hay boletas pendientes", _send("/pendientes"))

    def test_corregir_two_step_allows_slash_commands_and_cancelar(self) -> None:
        now = datetime(2026, 6, 20, 12, 0, tzinfo=LIMA_TZ)
        _insert_product(self.conn, "PROD-0001", "Pilsen 630ml", importancia="ALTA", stock_minimo_manual=3)
        append_stock_movement(self.conn, id_producto="PROD-0001", tipo="INVENTARIO_INICIAL", delta_unidades=1, creado_en=now.isoformat())
        self.conn.commit()

        evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.admin_id, now=now)
        tok_corr = next(b.id_token for b in self.adapter.templates[-1]["actions"] if b.label == "Corregir stock")

        # Paso 1: clic en Corregir stock
        handle_incoming_event(
            self.conn,
            self.cfg,
            IncomingEvent("telegram", self.admin_id, self.admin_id, None, None, tok_corr, now.isoformat()),
            self.adapter,
            now=now,
        )
        key_wait = f"{SYSTEM_KEY_AWAITING_COUNT_PREFIX}telegram:{self.admin_id}:{self.admin_id}"
        self.assertIsNotNone(self.conn.execute("SELECT valor FROM estado_sistema WHERE clave = ?;", (key_wait,)).fetchone())

        # /stock durante Corregir pendiente responde el stock y no trata "/stock" como conteo inválido
        handle_incoming_event(
            self.conn,
            self.cfg,
            IncomingEvent("telegram", self.admin_id, self.admin_id, "/stock", None, None, now.isoformat()),
            self.adapter,
            now=now,
        )
        self.assertIn("Pilsen 630ml", self.adapter.messages[-1]["text"])
        self.assertIsNotNone(self.conn.execute("SELECT valor FROM estado_sistema WHERE clave = ?;", (key_wait,)).fetchone())

        # Valor inválido no quema el token
        handle_incoming_event(
            self.conn,
            self.cfg,
            IncomingEvent("telegram", self.admin_id, self.admin_id, "abc", None, None, now.isoformat()),
            self.adapter,
            now=now,
        )
        self.assertIn("Conteo inválido", self.adapter.messages[-1]["text"])

        # /cancelar limpia el estado pendiente
        handle_incoming_event(
            self.conn,
            self.cfg,
            IncomingEvent("telegram", self.admin_id, self.admin_id, "/cancelar", None, None, now.isoformat()),
            self.adapter,
            now=now,
        )
        self.assertIn("cancelada", self.adapter.messages[-1]["text"])
        self.assertIsNone(self.conn.execute("SELECT valor FROM estado_sistema WHERE clave = ?;", (key_wait,)).fetchone())

    def test_free_only_ocr_rotation_paid_block_secret_redaction_and_pacific_reset(self) -> None:
        # Bloqueo explícito de config paga
        bad_cfg = Phase3Config()
        bad_cfg.boletas.solo_free = False
        with self.assertRaises(ValueError):
            validate_phase3_config(bad_cfg)

        bad_settings = Phase3Config().boletas
        bad_settings.api_key_env = "GEMINI_PAID_KEY_V2"
        with self.assertRaises(FreeOnlyPolicyError):
            extract_receipt_ocr_free(image_bytes=FAKE_JPEG, prompt="ocr", settings=bad_settings)

        # Ignora placeholder CONFIGURABLE_GEMINI_MULTIMODAL
        settings = Phase3Config().boletas
        settings.modelo_ocr = "CONFIGURABLE_GEMINI_MULTIMODAL"
        settings.modelos_ocr_free = ["CONFIGURABLE_X", "gemini-3.8-flash", "gemini-3.6-flash"]
        self.assertEqual(resolve_free_ocr_models(settings), ["gemini-3.8-flash", "gemini-3.6-flash"])

        # Rotación 429 RPD -> 503 -> éxito en siguiente modelo, y GEMINI_PAID_KEY_V2 ignorada
        used_keys: List[str] = []
        used_models: List[str] = []
        free_secret = "AIzaFreeSecretKey1234567890"
        paid_secret = "AIzaPaidSecretKey9876543210"
        breaker = FreeOnlyCircuitBreaker()
        day1 = datetime(2026, 6, 20, 23, 30, tzinfo=PACIFIC_TZ)

        def _fake_opener(req, timeout=30):
            used_keys.append(req.get_header("Authorization"))
            body_sent = json.loads(req.data.decode("utf-8"))
            model = body_sent["model"]
            used_models.append(model)
            if model == "gemini-3.8-flash":
                raise _make_http_error(req.full_url, 429, f"GenerateRequestsPerDay exceeded key={free_secret}")
            if model == "gemini-3.6-flash":
                raise _make_http_error(req.full_url, 503, "High demand")
            resp = {"choices": [{"message": {"content": json.dumps({"monto_total": 10.0, "precios_incluyen_igv": True, "items": []})}}]}
            return _FakeHttpResponse(json.dumps(resp).encode("utf-8"))

        settings.modelos_ocr_free = ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-4-helium"]
        with mock.patch.dict(os.environ, {"GEMINI_FREE_API_KEY": free_secret, "GEMINI_PAID_KEY_V2": paid_secret}, clear=True):
            res = extract_receipt_ocr_free(
                image_bytes=FAKE_JPEG,
                prompt="ocr",
                settings=settings,
                breaker=breaker,
                opener=_fake_opener,
                sleep_fn=lambda _s: None,
                now_dt=day1,
            )
        self.assertEqual(res.model_used, "gemini-4-helium")
        self.assertEqual(used_models, ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-4-helium"])
        self.assertTrue(all(paid_secret not in (k or "") for k in used_keys))

        # Al cambiar de día en America/Los_Angeles se resetea RPD automáticamente
        self.assertFalse(breaker.can_try_model("gemini-3.8-flash", now_dt=day1)[0])
        day2 = datetime(2026, 6, 21, 0, 5, tzinfo=PACIFIC_TZ)
        self.assertTrue(breaker.can_try_model("gemini-3.8-flash", now_dt=day2)[0])

    def test_three_locks_igv_alias_learning_hash_resend_and_undo_releases_egreso(self) -> None:
        now = datetime(2026, 6, 20, 12, 0, tzinfo=LIMA_TZ)
        _insert_product(self.conn, "PROD-0001", "Cerveza Cristal 650ml", importancia="ALTA", stock_minimo_manual=5)
        _insert_alias_proveedor(self.conn, "20100047218", "cristal caja x12", "PROD-0001", 12.0)

        # Palabras clave con/sin tildes
        self.assertTrue(has_external_payment_keyword("Pagado con CRÉDITO personal", self.cfg.boletas.palabras_pago_externo))
        self.assertTrue(has_external_payment_keyword("YAPE del dueño", self.cfg.boletas.palabras_pago_externo))
        self.assertFalse(has_external_payment_keyword("boleta proveedor", self.cfg.boletas.palabras_pago_externo))

        # Guardar imagen usando solo hash_imagen + extensión segura
        ocr_ok_igv_desglosado = {
            "ruc_proveedor": "20100047218",
            "razon_social": "Backus",
            "serie_numero": "F001-0001",
            "fecha_emision": "2026-06-20",
            "moneda": "PEN",
            "subtotal": 100.0,
            "igv": 18.0,
            "monto_total": 118.0,
            "precios_incluyen_igv": False,
            "items": [
                {
                    "texto_crudo": "CRISTAL CAJA X12",
                    "cantidad_bulto": 2,
                    "precio_linea": 100.0,
                }
            ],
        }
        res_auto = process_incoming_receipt(
            self.conn,
            self.cfg,
            image_bytes=FAKE_JPEG,
            caption="compra mañana",
            usuario_id=self.admin_id,
            adapter=self.adapter,
            chat_id=self.admin_id,
            ocr_fn=lambda **_k: FreeOcrResult(data=ocr_ok_igv_desglosado, model_used="gemini-3.8-flash"),
            now=now,
        )
        self.assertEqual(res_auto.status, "AUTO_CONFIRMADO")
        self.assertAlmostEqual(get_current_stock(self.conn, "PROD-0001"), 24.0)
        # Costo unitario con IGV incluido: 118 / 24 = 4.916667
        costo = self.conn.execute("SELECT costo_unitario_ref FROM productos WHERE id_producto = 'PROD-0001';").fetchone()[0]
        self.assertAlmostEqual(costo, 118.0 / 24.0, places=5)
        expected_hash = hashlib.sha256(FAKE_JPEG).hexdigest()
        saved_path = self.conn.execute("SELECT ruta_imagen_local FROM comprobantes_compra WHERE id = ?;", (res_auto.comprobante_id,)).fetchone()[0]
        self.assertEqual(Path(saved_path).name, f"{expected_hash}.jpg")

        # Deduplicación SHA-256 mientras está confirmada
        res_dup = process_incoming_receipt(
            self.conn,
            self.cfg,
            image_bytes=FAKE_JPEG,
            ocr_fn=lambda **_k: (_ for _ in ()).throw(AssertionError("No debe invocar OCR")),
            now=now,
        )
        self.assertEqual(res_dup.status, "DUPLICADO")

        # Conciliar contra un EGRESO_CAJA y luego revertir con Deshacer -> egreso vuelve a PENDIENTE
        ev_res = ingest_cash_event(
            self.conn,
            {
                "archivo_video": "vid1.mp4",
                "fecha": "2026-06-20",
                "hora": "12:10:00",
                "tipo_movimiento": "EGRESO_CAJA",
                "monto_detectado": 118.0,
                "notas": "pago camion",
            },
            now_iso=now.isoformat(),
        )
        rec = reconcile_receipt(self.conn, self.cfg, res_auto.comprobante_id, adapter=self.adapter, chat_id=self.admin_id, now=now)
        self.assertEqual(rec.estado_conciliacion, "CONCILIADO")
        self.assertIn("12:10", rec.mensaje)

        undo_res = resolve_receipt_action_token(self.conn, self.cfg, res_auto.undo_token, usuario_id=self.admin_id, now=now)
        self.assertEqual(undo_res.status, "OK")
        self.assertAlmostEqual(get_current_stock(self.conn, "PROD-0001"), 0.0)
        eg_state = self.conn.execute("SELECT estado_conciliacion FROM eventos_caja WHERE id = ?;", (ev_res.evento_id,)).fetchone()[0]
        self.assertEqual(eg_state, "PENDIENTE")

        # Tras REVERTIDO, reenviar la misma imagen SÍ se permite
        res_resend = process_incoming_receipt(
            self.conn,
            self.cfg,
            image_bytes=FAKE_JPEG,
            caption="pago yape",
            usuario_id=self.admin_id,
            ocr_fn=lambda **_k: FreeOcrResult(data=ocr_ok_igv_desglosado, model_used="gemini-3.8-flash"),
            now=now + timedelta(minutes=5),
        )
        self.assertEqual(res_resend.status, "AUTO_CONFIRMADO")
        self.assertEqual(res_resend.estado_conciliacion, "PAGO_EXTERNO_O_CREDITO")

        # Candado 1 falla si precios_incluyen_igv falta o no es bool estricto
        bad_igv = dict(ocr_ok_igv_desglosado, serie_numero="F001-0002", precios_incluyen_igv="false")
        lock_bad = evaluate_three_locks(self.conn, self.cfg, bad_igv, hash_imagen="h_bad_igv")
        self.assertFalse(lock_bad.lock1_aritmetico)
        self.assertFalse(lock_bad.passed)

        # Candado 3 falla si (ruc, serie_numero) duplicado
        lock_dup_rs = evaluate_three_locks(self.conn, self.cfg, ocr_ok_igv_desglosado, hash_imagen="h_otro")
        self.assertFalse(lock_dup_rs.lock3_no_duplicado)

        # Cola PENDIENTE_OCR y /reprocesar
        res_q = process_incoming_receipt(
            self.conn,
            self.cfg,
            image_bytes=FAKE_PNG,
            caption="crédito",
            ocr_fn=lambda **_k: (_ for _ in ()).throw(FreeOcrUnavailableError("RPD agotado")),
            now=now,
        )
        self.assertEqual(res_q.status, "PENDIENTE_OCR")
        self.assertEqual(res_q.estado_conciliacion, "PAGO_EXTERNO_O_CREDITO")

        new_item_ocr = {
            "ruc_proveedor": "20999999999",
            "serie_numero": "B001-0009",
            "fecha_emision": "2026-06-20",
            "monto_total": 60.0,
            "precios_incluyen_igv": True,
            "items": [
                {
                    "texto_crudo": "CRISTAL SIXPACK",
                    "id_producto_sugerido": "PROD-0001",
                    "cantidad_bulto": 2,
                    "factor_conversion_sugerido": 6,
                    "precio_linea": 60.0,
                }
            ],
        }
        reproc = reprocess_pending_ocr_receipts(
            self.conn,
            self.cfg,
            ocr_fn=lambda **_k: FreeOcrResult(data=new_item_ocr, model_used="gemini-3.6-flash"),
            now=now + timedelta(hours=1),
        )
        self.assertEqual(reproc[0].status, "PENDIENTE_CONFIRMAR")  # Candado 2: sin alias aún
        tok_conf = next(b.id_token for b in reproc[0].actions if b.label == "Confirmar")
        conf_res = resolve_receipt_action_token(self.conn, self.cfg, tok_conf, usuario_id=self.admin_id, now=now + timedelta(hours=1))
        self.assertEqual(conf_res.status, "OK")
        self.assertEqual(conf_res.estado_stock, "CONFIRMADO_MANUAL")
        # Alias aprendido en alias_proveedor
        al = self.conn.execute(
            "SELECT factor_conversion FROM alias_proveedor WHERE ruc_proveedor = '20999999999' AND texto_boleta_key = 'cristal sixpack';"
        ).fetchone()
        self.assertIsNotNone(al)
        self.assertAlmostEqual(float(al[0]), 6.0)

    def test_reconciliation_ambiguous_expiry_and_no_tx_lock_on_send_failure(self) -> None:
        now = datetime(2026, 6, 20, 12, 0, tzinfo=LIMA_TZ)
        # Insertar comprobante confirmado en PENDIENTE_CONCILIAR_CAJA (cargado antes de los egresos)
        self.conn.execute(
            """
            INSERT INTO comprobantes_compra (
                ruc_proveedor, serie_numero, fecha_emision, moneda, monto_total,
                items_json, estado_stock, estado_conciliacion, hash_imagen, cargado_en, creado_en
            ) VALUES ('20111111111', 'F001-10', '2026-06-20', 'PEN', 50.0, '[]',
                      'AUTO_CONFIRMADO', 'PENDIENTE_CONCILIAR_CAJA', 'hash_amb', ?, ?);
            """,
            (now.isoformat(), now.isoformat()),
        )
        cid_amb = int(self.conn.execute("SELECT last_insert_rowid();").fetchone()[0])

        # Boleta sin egreso coincidente -> espera < 24 h, expira >= 24 h a PAGO_EXTERNO_O_CREDITO
        self.conn.execute(
            """
            INSERT INTO comprobantes_compra (
                ruc_proveedor, serie_numero, fecha_emision, moneda, monto_total,
                items_json, estado_stock, estado_conciliacion, hash_imagen, cargado_en, creado_en
            ) VALUES ('20222222222', 'F001-20', '2026-06-20', 'PEN', 999.0, '[]',
                      'CONFIRMADO_MANUAL', 'PENDIENTE_CONCILIAR_CAJA', 'hash_exp', ?, ?);
            """,
            (now.isoformat(), now.isoformat()),
        )
        cid_exp = int(self.conn.execute("SELECT last_insert_rowid();").fetchone()[0])
        self.conn.commit()

        # 2 egresos del mismo monto -> AMBIGUO_CAJA
        e1 = ingest_cash_event(self.conn, {"archivo_video": "v1.mp4", "fecha": "2026-06-20", "hora": "13:00:00", "tipo_movimiento": "EGRESO_CAJA", "monto_detectado": 50.0, "notas": "prov A"}, now_iso=now.isoformat())
        e2 = ingest_cash_event(self.conn, {"archivo_video": "v2.mp4", "fecha": "2026-06-20", "hora": "14:00:00", "tipo_movimiento": "EGRESO_CAJA", "monto_detectado": 50.0, "notas": "prov B"}, now_iso=now.isoformat())

        sweep1 = reconcile_pending_receipts(self.conn, self.cfg, adapter=self.adapter, chat_id=self.admin_id, now=now + timedelta(hours=2))
        self.assertEqual(sweep1.ambiguos, 1)
        self.assertEqual(sweep1.en_espera, 1)

        # Elegir primer egreso manualmente
        tok_first = self.adapter.templates[-1]["actions"][0].id_token
        res_sel = resolve_ambiguous_reconciliation_token(self.conn, self.cfg, tok_first, now=now + timedelta(hours=2, minutes=5))
        self.assertEqual(res_sel.status, "OK")
        self.assertEqual(res_sel.egreso_evento_id, e1.evento_id)
        self.assertEqual(
            self.conn.execute("SELECT estado_conciliacion FROM eventos_caja WHERE id = ?;", (e1.evento_id,)).fetchone()[0],
            "CONCILIADO",
        )
        self.assertEqual(
            self.conn.execute("SELECT estado_conciliacion FROM eventos_caja WHERE id = ?;", (e2.evento_id,)).fetchone()[0],
            "PENDIENTE",
        )

        # A las 24 h exactas expira cid_exp a PAGO_EXTERNO_O_CREDITO
        sweep2 = reconcile_pending_receipts(self.conn, self.cfg, adapter=self.adapter, chat_id=self.admin_id, now=now + timedelta(hours=24))
        self.assertEqual(sweep2.expirados_externo, 1)
        self.assertEqual(
            self.conn.execute("SELECT estado_conciliacion FROM comprobantes_compra WHERE id = ?;", (cid_exp,)).fetchone()[0],
            "PAGO_EXTERNO_O_CREDITO",
        )
        _ = cid_amb
        # Los 3 tokens ELEGIR_EGRESO creados en sweep1 (2 egresos + Pago externo) deben quedar resueltos.
        elegir_total = self.conn.execute(
            "SELECT COUNT(*) FROM interacciones_pendientes WHERE tipo = 'ELEGIR_EGRESO';"
        ).fetchone()[0]
        elegir_pend = self.conn.execute(
            "SELECT COUNT(*) FROM interacciones_pendientes WHERE tipo = 'ELEGIR_EGRESO' AND resuelto = 0;"
        ).fetchone()[0]
        self.assertEqual(elegir_total, 3)
        self.assertEqual(elegir_pend, 0)

    def test_preflight_check_and_orphan_token_cleanup_on_http_failure(self) -> None:
        now = datetime(2026, 6, 20, 12, 0, tzinfo=LIMA_TZ)
        # Verificar preflight --check offline (10 tablas incluyendo alias_productos y estado_sistema)
        self.assertEqual(run_preflight_check(self.cfg, db_path=":memory:"), 0)

        # Con BD limpia, fallo HTTP en send_template no deja tokens huérfanos ni transacción abierta
        _insert_product(self.conn, "PROD-TX", "Producto TX", importancia="ALTA", stock_minimo_manual=5)
        failing = _RecordingAdapter(self.conn, fail_on_send=True, assert_no_tx=True)
        with self.assertRaises(RuntimeError):
            evaluate_inventory(self.conn, self.cfg, adapter=failing, chat_id=self.admin_id, now=now)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM interacciones_pendientes;").fetchone()[0], 0)

        # Concurrencia: si un token fue resuelto mientras fallaba el envío, AND resuelto = 0 lo preserva
        def _resolve_one_then_fail() -> None:
            self.conn.execute(
                "UPDATE interacciones_pendientes SET resuelto = 1 WHERE tipo = 'PEDIDO_EN_CAMINO';"
            )
            self.conn.commit()

        failing_race = _RecordingAdapter(
            self.conn,
            fail_on_send=True,
            assert_no_tx=True,
            on_before_send=_resolve_one_then_fail,
        )
        with self.assertRaises(RuntimeError):
            evaluate_inventory(self.conn, self.cfg, adapter=failing_race, chat_id=self.admin_id, now=now)
        remaining = self.conn.execute(
            "SELECT tipo, resuelto FROM interacciones_pendientes;"
        ).fetchall()
        self.assertEqual([(str(r[0]), int(r[1])) for r in remaining], [("PEDIDO_EN_CAMINO", 1)])


if __name__ == "__main__":
    unittest.main()
