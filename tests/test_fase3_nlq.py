"""Pruebas 100 % offline para Fase 3.3 (analytics read-only, NLQ Free-only y /ventas /caja)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
import os
import unittest
import urllib.error
from unittest.mock import patch

from fase3_stock_chat.analytics import (
    comparativa_periodos,
    estado_stock,
    get_data_freshness,
    resumen_caja_y_compras,
    top_y_peores_productos,
    ventas_por_franja_horaria,
    ventas_total_rango,
)
from fase3_stock_chat.commands import SYSTEM_KEY_AWAITING_COUNT_PREFIX, handle_incoming_event
from fase3_stock_chat.config import ChatAiSettings, Phase3Config, validate_phase3_config
from fase3_stock_chat.db import init_db, open_connection
from fase3_stock_chat.gemini_free import (
    FreeChatToolCall,
    FreeChatTurnResult,
    FreeChatUnavailableError,
    FreeOnlyCircuitBreaker,
    FreeOnlyPolicyError,
    call_chat_tools_free,
)
from fase3_stock_chat.ledger import append_stock_movement, normalize_product_key
from fase3_stock_chat.messaging import ActionButton, IncomingEvent
from fase3_stock_chat.nlq_agent import (
    NlqResponse,
    answer_natural_language_query,
    build_degraded_nlq_message,
    execute_read_only_tool,
)


LIMA_TZ = timezone(timedelta(hours=-5))


class FakeMessagingAdapter:
    """Adaptador simulado sin red que opcionalmente verifica `conn.in_transaction`."""

    def __init__(self, conn=None) -> None:
        self.conn = conn
        self.sent_messages = []
        self.tx_states = []

    def send_message(self, chat_id: str, text: str, actions=None) -> str:
        if self.conn is not None:
            self.tx_states.append(bool(self.conn.in_transaction))
        self.sent_messages.append((chat_id, text, actions))
        return str(len(self.sent_messages))

    def send_template(self, chat_id: str, template_name: str, params, actions=None) -> str:
        return self.send_message(chat_id, f"[{template_name}] {params}", actions=actions)

    def edit_message(self, chat_id: str, message_id: str, text: str, actions=None) -> None:
        pass

    def download_media(self, media_ref: str) -> bytes:
        return b""

    def ack_action(self, event: IncomingEvent, notice: str = "") -> None:
        pass

    def run_forever(self, handler) -> None:
        pass


class _FakeHttpResponse:
    def __init__(self, payload: dict) -> None:
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _http_error(code: int, body: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://example.invalid/v1beta/openai/chat/completions",
        code=code,
        msg="error",
        hdrs=None,
        fp=io.BytesIO(body.encode("utf-8")),
    )


class TestFase3Nlq(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = open_connection(":memory:")
        init_db(self.conn)
        self.cfg = Phase3Config()
        self.now_local = datetime(2026, 12, 23, 18, 30, 0, tzinfo=LIMA_TZ)
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO usuarios_autorizados (canal, usuario_externo_id, nombre, rol, activo)
                VALUES ('telegram', '12345', 'Admin Test', 'ADMIN', 1);
                """
            )
            self._insert_product("PROD-0001", "Cerveza Pilsen 630ml", 6.0, True, "ALTA", 5, 10)
            self._insert_product("PROD-0002", "Inca Kola 500ml", None, True, "BAJA", 3, 6)
            self._insert_product("PROD-0003", "Gaseosa Sprite 500ml", 2.0, True, "ALTA", 4, 8)
            append_stock_movement(
                self.conn,
                id_producto="PROD-0001",
                tipo="INVENTARIO_INICIAL",
                delta_unidades=12.0,
                creado_en="2026-12-20T10:00:00-05:00",
            )
            append_stock_movement(
                self.conn,
                id_producto="PROD-0002",
                tipo="INVENTARIO_INICIAL",
                delta_unidades=2.0,
                creado_en="2026-12-20T10:00:00-05:00",
            )
            append_stock_movement(
                self.conn,
                id_producto="PROD-0003",
                tipo="INVENTARIO_INICIAL",
                delta_unidades=20.0,
                creado_en="2026-12-20T10:00:00-05:00",
            )

    def tearDown(self) -> None:
        self.conn.close()

    def _insert_product(
        self,
        pid: str,
        nombre: str,
        costo: float | None,
        controla: bool,
        importancia: str,
        min_manual: float,
        alerta_manual: float,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO productos (
                id_producto, nombre_estandar, nombre_key, costo_unitario_ref,
                estado, controla_stock, importancia, stock_minimo_manual, stock_alerta_manual
            ) VALUES (?, ?, ?, ?, 'OFICIAL', ?, ?, ?, ?);
            """,
            (
                pid,
                nombre,
                normalize_product_key(nombre),
                costo,
                1 if controla else 0,
                importancia,
                min_manual,
                alerta_manual,
            ),
        )

    def _insert_event(
        self,
        uid: str,
        fecha: str,
        hora: str,
        tipo: str,
        *,
        pid: str | None = None,
        producto_raw: str | None = None,
        cantidad: float | None = 1.0,
        monto: float | None = 10.0,
        metodo: str = "EFECTIVO",
        creado_en: str = "2026-12-23T18:00:00-05:00",
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO eventos_caja (
                    evento_uid, fecha, hora, tipo_movimiento, id_producto, producto_raw,
                    cantidad, monto_detectado, metodo_pago, confianza, estado_conciliacion,
                    stock_aplicado, creado_en
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ALTA', 'NO_APLICA', 0, ?);
                """,
                (uid, fecha, hora, tipo, pid, producto_raw, cantidad, monto, metodo, creado_en),
            )

    def _insert_receipt(
        self,
        *,
        fecha_emision: str | None,
        cargado_en: str,
        monto_total: float,
        estado_stock: str,
        estado_conciliacion: str,
        hash_imagen: str,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO comprobantes_compra (
                    fecha_emision, monto_total, items_json, estado_stock,
                    estado_conciliacion, hash_imagen, cargado_en, creado_en
                ) VALUES (?, ?, '[]', ?, ?, ?, ?, ?);
                """,
                (
                    fecha_emision,
                    monto_total,
                    estado_stock,
                    estado_conciliacion,
                    hash_imagen,
                    cargado_en,
                    cargado_en,
                ),
            )

    def test_freshness_empty_and_previous_day(self) -> None:
        empty = get_data_freshness(self.conn, self.cfg, now=self.now_local)
        self.assertFalse(empty["tiene_datos"])
        self.assertIn("Sin eventos", empty["texto"])

        self._insert_event("ev_1", "2026-12-22", "23:15:00", "VENTA", monto=10.0)
        prev = get_data_freshness(self.conn, self.cfg, now=self.now_local)
        self.assertTrue(prev["tiene_datos"])
        self.assertEqual(prev["texto"], "Actualizado hasta bloque 2026-12-22 23:15")

        self._insert_event("ev_2", "2026-12-23", "18:05:00", "VENTA", monto=10.0)
        today = get_data_freshness(self.conn, self.cfg, now=self.now_local)
        self.assertEqual(today["texto"], "Actualizado hasta bloque 18:05")

    def test_sales_range_franja_and_comparativa(self) -> None:
        self._insert_event(
            "ev_a", "2026-12-22", "10:00:00", "VENTA", pid="PROD-0001", cantidad=2, monto=20.0, metodo="EFECTIVO"
        )
        self._insert_event(
            "ev_b", "2026-12-22", "12:00:00", "EGRESO_CAJA", cantidad=None, monto=5.0, metodo="EFECTIVO"
        )
        self._insert_event(
            "ev_c", "2026-12-23", "14:00:00", "VENTA", pid="PROD-0001", cantidad=3, monto=30.0, metodo="EFECTIVO"
        )
        self._insert_event(
            "ev_d", "2026-12-23", "16:30:00", "VENTA", pid="PROD-0003", cantidad=1, monto=10.0, metodo="DIGITAL"
        )
        self._insert_event(
            "ev_e", "2026-12-23", "17:00:00", "EGRESO_CAJA", cantidad=None, monto=15.0, metodo="EFECTIVO"
        )

        rango = ventas_total_rango(
            self.conn, self.cfg, fecha_inicio="2026-12-23", fecha_fin="2026-12-23", now=self.now_local
        )
        self.assertEqual(rango["total_ventas"], 40.0)
        self.assertEqual(rango["cant_ventas"], 2)
        self.assertEqual(rango["unidades_vendidas"], 4.0)
        self.assertEqual(rango["por_metodo_pago"]["EFECTIVO"], 30.0)
        self.assertEqual(rango["por_metodo_pago"]["DIGITAL"], 10.0)

        franja = ventas_por_franja_horaria(
            self.conn, self.cfg, fecha="2026-12-23", hora_inicio="16:00", hora_fin="16:59", now=self.now_local
        )
        self.assertEqual(franja["total_ventas"], 10.0)
        self.assertEqual(franja["cant_ventas"], 1)

        comp = comparativa_periodos(
            self.conn, self.cfg, fecha_base="2026-12-22", fecha_comp="2026-12-23", now=self.now_local
        )
        self.assertEqual(comp["variacion"]["total_ventas"]["diferencia"], 20.0)
        self.assertEqual(comp["variacion"]["total_ventas"]["variacion_pct"], 100.0)
        self.assertEqual(comp["base"]["neto_caja"], 15.0)
        self.assertEqual(comp["comparado"]["neto_caja"], 25.0)

    def test_top_y_peores_excludes_null_cost_from_margin_and_invalid_qty(self) -> None:
        self._insert_event("ev_1", "2026-12-23", "10:00:00", "VENTA", pid="PROD-0001", cantidad=2, monto=20.0)
        self._insert_event("ev_2", "2026-12-23", "11:00:00", "VENTA", pid="PROD-0002", cantidad=5, monto=25.0)
        self._insert_event("ev_3", "2026-12-23", "12:00:00", "VENTA", pid="PROD-0003", cantidad=4, monto=12.0)
        self._insert_event("ev_bad", "2026-12-23", "13:00:00", "VENTA", pid="PROD-0001", cantidad=0, monto=50.0)

        res_margin = top_y_peores_productos(
            self.conn,
            self.cfg,
            fecha_inicio="2026-12-23",
            fecha_fin="2026-12-23",
            ordenar_por="margen",
            limite=5,
            now=self.now_local,
        )
        self.assertEqual(res_margin["criterio_peores"], "solo_vendidos_en_periodo")
        self.assertEqual(res_margin["sin_costo_registrado"]["cantidad"], 1)
        self.assertIn("Inca Kola 500ml", res_margin["sin_costo_registrado"]["productos"])
        top_names = [x["producto"] for x in res_margin["top"]]
        self.assertEqual(top_names, ["Cerveza Pilsen 630ml", "Gaseosa Sprite 500ml"])
        self.assertEqual(res_margin["top"][0]["margen_total"], 8.0)   # 20 - (6*2)
        self.assertEqual(res_margin["top"][1]["margen_total"], 4.0)   # 12 - (2*4)

    def test_resumen_caja_y_compras_utc_lima_and_exclusions(self) -> None:
        self._insert_event("ev_v1", "2026-12-23", "10:00:00", "VENTA", monto=100.0, metodo="EFECTIVO")
        self._insert_event("ev_e1", "2026-12-23", "12:00:00", "EGRESO_CAJA", monto=20.0, metodo="EFECTIVO")

        # 2026-12-24T02:00:00+00:00 == 2026-12-23 21:00 America/Lima (sin fecha_emision -> fallback cargado_en)
        self._insert_receipt(
            fecha_emision=None,
            cargado_en="2026-12-24T02:00:00+00:00",
            monto_total=20.0,
            estado_stock="AUTO_CONFIRMADO",
            estado_conciliacion="CONCILIADO",
            hash_imagen="h1",
        )
        self._insert_receipt(
            fecha_emision="2026-12-23",
            cargado_en="2026-12-23T15:00:00-05:00",
            monto_total=50.0,
            estado_stock="CONFIRMADO_MANUAL",
            estado_conciliacion="PAGO_EXTERNO_O_CREDITO",
            hash_imagen="h2",
        )
        self._insert_receipt(
            fecha_emision="2026-12-23",
            cargado_en="2026-12-23T16:00:00-05:00",
            monto_total=99.0,
            estado_stock="PENDIENTE_OCR",
            estado_conciliacion="PENDIENTE_CONCILIAR_CAJA",
            hash_imagen="h3",
        )
        self._insert_receipt(
            fecha_emision="2026-12-23",
            cargado_en="2026-12-23T16:10:00-05:00",
            monto_total=88.0,
            estado_stock="PENDIENTE_CONFIRMAR",
            estado_conciliacion="PENDIENTE_CONCILIAR_CAJA",
            hash_imagen="h4",
        )
        self._insert_receipt(
            fecha_emision="2026-12-23",
            cargado_en="2026-12-23T16:20:00-05:00",
            monto_total=77.0,
            estado_stock="REVERTIDO",
            estado_conciliacion="NO_APLICA",
            hash_imagen="h5",
        )
        self._insert_receipt(
            fecha_emision="2026-12-23",
            cargado_en="2026-12-23T16:30:00-05:00",
            monto_total=66.0,
            estado_stock="RECHAZADO",
            estado_conciliacion="NO_APLICA",
            hash_imagen="h6",
        )

        res = resumen_caja_y_compras(
            self.conn, self.cfg, fecha_inicio="2026-12-23", fecha_fin="2026-12-23", now=self.now_local
        )
        # PAGO_EXTERNO_O_CREDITO NO modifica caja física
        self.assertEqual(res["caja_fisica"]["neto_caja"], 80.0)
        self.assertEqual(res["caja_fisica"]["neto_efectivo"], 80.0)
        self.assertEqual(res["compras"]["total_confirmadas"], 70.0)
        self.assertEqual(res["compras"]["conciliadas_caja"], 20.0)
        self.assertEqual(res["compras"]["pago_externo_o_credito"], 50.0)
        self.assertEqual(res["compras"]["pendientes_revision"], 2)

    def test_estado_stock_is_pure_read_only_and_safe_filter(self) -> None:
        alertas_before = self.conn.execute("SELECT COUNT(*) FROM estado_alertas;").fetchone()[0]
        tokens_before = self.conn.execute("SELECT COUNT(*) FROM interacciones_pendientes;").fetchone()[0]

        res = estado_stock(self.conn, self.cfg, filtro_producto="pilsen", now=self.now_local)
        self.assertEqual(res["total_coincidencias"], 1)
        self.assertEqual(res["items"][0]["id_producto"], "PROD-0001")

        # Caracteres especiales LIKE no deben matchear todo ni lanzar error
        res_wild = estado_stock(self.conn, self.cfg, filtro_producto="%_", now=self.now_local)
        self.assertEqual(res_wild["total_coincidencias"], 0)

        alertas_after = self.conn.execute("SELECT COUNT(*) FROM estado_alertas;").fetchone()[0]
        tokens_after = self.conn.execute("SELECT COUNT(*) FROM interacciones_pendientes;").fetchone()[0]
        self.assertEqual(alertas_before, alertas_after)
        self.assertEqual(tokens_before, tokens_after)

    def test_tool_validation_rejects_invalid_and_unknown(self) -> None:
        bad_tool = execute_read_only_tool(self.conn, self.cfg, "drop_table", {})
        self.assertIn("error", bad_tool)

        bad_date = execute_read_only_tool(
            self.conn, self.cfg, "ventas_total_rango", {"fecha_inicio": "2026/12/01", "fecha_fin": "2026-12-02"}
        )
        self.assertIn("error", bad_date)

        inverted = execute_read_only_tool(
            self.conn, self.cfg, "ventas_total_rango", {"fecha_inicio": "2026-12-10", "fecha_fin": "2026-12-01"}
        )
        self.assertIn("error", inverted)

        too_big = execute_read_only_tool(
            self.conn,
            self.cfg,
            "top_y_peores_productos",
            {"fecha_inicio": "2026-12-01", "fecha_fin": "2026-12-23", "limite": 999},
        )
        self.assertIn("error", too_big)

        extra_arg = execute_read_only_tool(
            self.conn, self.cfg, "estado_stock", {"sql": "DELETE FROM productos"}
        )
        self.assertIn("error", extra_arg)

    def test_commands_whitelist_ventas_caja_and_two_step_routing(self) -> None:
        adapter = FakeMessagingAdapter(self.conn)
        nlq_calls = []

        def fake_nlq(conn, cfg, text, **kwargs):
            self.assertFalse(conn.in_transaction)
            nlq_calls.append(text)
            return NlqResponse(text="Respuesta IA simulada")

        # Usuario no autorizado -> ni BD de negocio ni IA
        ev_unauth = IncomingEvent("telegram", "99999", "99999", "¿cuanto vendi hoy?", None, None, "2026-12-23T18:00:00Z")
        ok = handle_incoming_event(self.conn, self.cfg, ev_unauth, adapter, nlq_fn=fake_nlq, now=self.now_local)
        self.assertFalse(ok)
        self.assertEqual(nlq_calls, [])
        self.assertEqual(adapter.sent_messages, [])

        self._insert_event("ev_1", "2026-12-23", "15:00:00", "VENTA", monto=45.0, metodo="EFECTIVO")
        # /ventas y /caja -> 0 llamadas a IA
        handle_incoming_event(
            self.conn, self.cfg,
            IncomingEvent("telegram", "12345", "12345", "/ventas", None, None, "2026-12-23T18:00:00Z"),
            adapter, nlq_fn=fake_nlq, now=self.now_local,
        )
        handle_incoming_event(
            self.conn, self.cfg,
            IncomingEvent("telegram", "12345", "12345", "/caja 2026-12-23", None, None, "2026-12-23T18:00:00Z"),
            adapter, nlq_fn=fake_nlq, now=self.now_local,
        )
        handle_incoming_event(
            self.conn, self.cfg,
            IncomingEvent("telegram", "12345", "12345", "/ventas fecha-mala", None, None, "2026-12-23T18:00:00Z"),
            adapter, nlq_fn=fake_nlq, now=self.now_local,
        )
        self.assertEqual(nlq_calls, [])
        self.assertIn("45.00", adapter.sent_messages[0][1])
        self.assertIn("Neto caja", adapter.sent_messages[1][1])
        self.assertIn("Uso: /ventas", adapter.sent_messages[2][1])

        # Flujo de 2 pasos pendiente -> no llama a Gemini
        key = f"{SYSTEM_KEY_AWAITING_COUNT_PREFIX}telegram:12345:12345"
        with self.conn:
            self.conn.execute(
                "INSERT INTO estado_sistema (clave, valor, actualizado_en) VALUES (?, 'tk_fake', '2026-12-23T18:00:00-05:00');",
                (key,),
            )
        handle_incoming_event(
            self.conn, self.cfg,
            IncomingEvent("telegram", "12345", "12345", "no-numero", None, None, "2026-12-23T18:00:00Z"),
            adapter, nlq_fn=fake_nlq, now=self.now_local,
        )
        self.assertEqual(nlq_calls, [])
        with self.conn:
            self.conn.execute("DELETE FROM estado_sistema WHERE clave = ?;", (key,))

        # Texto libre autorizado -> sí invoca NLQ con conn.in_transaction == False
        handle_incoming_event(
            self.conn, self.cfg,
            IncomingEvent("telegram", "12345", "12345", "¿cuánto vendí hoy?", None, None, "2026-12-23T18:00:00Z"),
            adapter, nlq_fn=fake_nlq, now=self.now_local,
        )
        self.assertEqual(nlq_calls, ["¿cuánto vendí hoy?"])
        self.assertTrue(all(state is False for state in adapter.tx_states))

    def test_nlq_deduplicates_calls_truncates_question_and_caps_rounds(self) -> None:
        self._insert_event("ev_1", "2026-12-23", "15:00:00", "VENTA", monto=45.0, metodo="EFECTIVO")
        self.cfg.chat_ia.max_question_chars = 80
        self.cfg.chat_ia.max_tool_rounds = 2
        self.cfg.chat_ia.max_parallel_tool_calls = 4

        seen_user_len = []
        round_counter = {"n": 0}

        def fake_chat(*, messages, settings, tools, now_dt):
            self.assertFalse(self.conn.in_transaction)
            round_counter["n"] += 1
            if round_counter["n"] == 1:
                seen_user_len.append(len(messages[1]["content"]))
                return FreeChatTurnResult(
                    content=None,
                    tool_calls=[
                        FreeChatToolCall("c1", "ventas_total_rango", '{"fecha_inicio":"2026-12-23","fecha_fin":"2026-12-23"}'),
                        FreeChatToolCall("c2", "ventas_total_rango", '{"fecha_fin":"2026-12-23","fecha_inicio":"2026-12-23"}'),
                    ],
                    model_used="gemini-3.8-flash",
                )
            return FreeChatTurnResult(
                content="Hoy vendiste S/ 45.00.",
                tool_calls=[],
                model_used="gemini-3.8-flash",
            )

        resp = answer_natural_language_query(
            self.conn, self.cfg, "A" * 200, chat_fn=fake_chat, now=self.now_local
        )
        self.assertFalse(resp.degraded)
        self.assertEqual(seen_user_len, [80])
        self.assertEqual(resp.tool_calls_executed, 1)  # deduplicado
        self.assertIn("Actualizado hasta bloque 15:00", resp.text)

    def test_nlq_degrades_gracefully_on_unavailable(self) -> None:
        def fake_unavailable(**_kwargs):
            raise FreeChatUnavailableError("429 RPD agotado")

        resp = answer_natural_language_query(
            self.conn, self.cfg, "¿cómo vamos?", chat_fn=fake_unavailable, now=self.now_local
        )
        self.assertTrue(resp.degraded)
        self.assertEqual(resp.text, build_degraded_nlq_message())
        self.assertIn("/ventas", resp.text)
        self.assertIn("/caja", resp.text)

    def test_free_only_blocks_paid_keys_and_rotates_on_http_400_tools(self) -> None:
        paid_settings = ChatAiSettings(solo_free=False, api_key_env="GEMINI_FREE_API_KEY")
        with self.assertRaises(FreeOnlyPolicyError):
            call_chat_tools_free(messages=[{"role": "user", "content": "hola"}], settings=paid_settings)

        paid_env_settings = ChatAiSettings(solo_free=True, api_key_env="GEMINI_PAID_KEY_V2")
        with self.assertRaises(FreeOnlyPolicyError):
            call_chat_tools_free(messages=[{"role": "user", "content": "hola"}], settings=paid_env_settings)

        with self.assertRaises(ValueError):
            bad_cfg = Phase3Config()
            bad_cfg.chat_ia.max_tool_rounds = 99
            validate_phase3_config(bad_cfg)

        sent_payloads = []
        breaker = FreeOnlyCircuitBreaker()

        def fake_opener(req, timeout=60):
            body = json.loads(req.data.decode("utf-8"))
            sent_payloads.append(body)
            model = body["model"]
            if model == "gemini-3.8-flash":
                raise _http_error(400, '{"error":"tools not supported"}')
            return _FakeHttpResponse(
                {"choices": [{"message": {"content": "OK desde modelo alternativo"}}]}
            )

        settings = ChatAiSettings(
            solo_free=True,
            api_key_env="GEMINI_FREE_API_KEY",
            modelos_nlq_free=["gemini-3.8-flash", "gemini-4-helium"],
        )
        with patch.dict(os.environ, {"GEMINI_FREE_API_KEY": "AIzaFAKE_TEST_KEY_1234567890"}):
            res = call_chat_tools_free(
                messages=[{"role": "user", "content": "hola"}],
                settings=settings,
                tools=[{"type": "function", "function": {"name": "estado_stock", "parameters": {}}}],
                breaker=breaker,
                opener=fake_opener,
            )
        self.assertEqual(res.model_used, "gemini-4-helium")
        self.assertEqual(res.content, "OK desde modelo alternativo")
        # gemini-4* no debe enviar temperature
        self.assertNotIn("temperature", sent_payloads[1])


if __name__ == "__main__":
    unittest.main()
