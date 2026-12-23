"""Pruebas unitarias offline para Fase 3.1: motor Eisenhower, anti-spam y MessagingAdapter."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
import unittest
from typing import Any, Callable, Dict, List, Optional

from fase3_stock_chat import (
    ActionButton,
    IncomingEvent,
    MessagingAdapter,
    Phase3Config,
    SYSTEM_KEY_ORDER_SINCE_PREFIX,
    SYSTEM_KEY_Q3_LAST_DIGEST,
    TEMPLATE_Q1_CRITICAL_STOCK,
    TEMPLATE_Q3_STOCK_DIGEST,
    TEMPLATE_STOCK_MICRO_VERIF,
    append_stock_movement,
    evaluate_inventory,
    get_current_stock,
    get_shopping_list,
    init_db,
    open_connection,
    parse_aware_datetime,
    resolve_interaction_token,
    resolve_timezone,
)


LIMA_TZ = resolve_timezone("America/Lima")


@dataclass
class SentTemplateRecord:
    """Registro de plantilla enviada por `FakeMessagingAdapter`."""

    message_id: str
    chat_id: str
    template_name: str
    params: Dict[str, Any]
    actions: List[ActionButton]


class FakeMessagingAdapter:
    """Adaptador simulado para pruebas offline (no debe usarse en producción)."""

    def __init__(self, *, fail_on_send: bool = False) -> None:
        self.fail_on_send = fail_on_send
        self.messages: List[Dict[str, Any]] = []
        self.templates: List[SentTemplateRecord] = []
        self.edits: List[Dict[str, Any]] = []
        self.acks: List[Dict[str, Any]] = []
        self._seq = 0

    def _next_id(self) -> str:
        self._seq += 1
        return f"msg_{self._seq}"

    def send_message(
        self,
        chat_id: str,
        text: str,
        actions: Optional[List[ActionButton]] = None,
    ) -> str:
        if self.fail_on_send:
            raise RuntimeError("Fallo simulado al enviar mensaje.")
        msg_id = self._next_id()
        self.messages.append({"id": msg_id, "chat_id": chat_id, "text": text, "actions": list(actions or [])})
        return msg_id

    def send_template(
        self,
        chat_id: str,
        template_name: str,
        params: Dict[str, Any],
        actions: Optional[List[ActionButton]] = None,
    ) -> str:
        if self.fail_on_send:
            raise RuntimeError("Fallo simulado al enviar plantilla.")
        msg_id = self._next_id()
        self.templates.append(
            SentTemplateRecord(
                message_id=msg_id,
                chat_id=chat_id,
                template_name=template_name,
                params=dict(params),
                actions=list(actions or []),
            )
        )
        return msg_id

    def edit_message(
        self,
        chat_id: str,
        message_id: str,
        text: str,
        actions: Optional[List[ActionButton]] = None,
    ) -> None:
        self.edits.append(
            {"chat_id": chat_id, "message_id": message_id, "text": text, "actions": list(actions or [])}
        )

    def download_media(self, media_ref: str) -> bytes:
        return b""

    def ack_action(self, event: IncomingEvent, notice: str = "") -> None:
        self.acks.append({"event": event, "notice": notice})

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
    lead_time_dias: float = 1.0,
    margen_seguridad_dias: float = 1.0,
    ventana_pedido_dias: float = 3.0,
    stock_minimo_manual: float = 2.0,
    stock_alerta_manual: float = 6.0,
    stock_objetivo: Optional[float] = 20.0,
    fecha_inicio_stock: Optional[str] = None,
    ultima_verificacion_fisica: Optional[str] = None,
) -> None:
    key = "".join(ch.lower() if ch.isalnum() else " " for ch in nombre)
    key = " ".join(key.split())
    conn.execute(
        """
        INSERT INTO productos (
            id_producto, nombre_estandar, nombre_key, estado, controla_stock,
            importancia, lead_time_dias, margen_seguridad_dias, ventana_pedido_dias,
            stock_minimo_manual, stock_alerta_manual, stock_objetivo,
            fecha_inicio_stock, ultima_verificacion_fisica
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            id_producto,
            nombre,
            key,
            estado,
            controla_stock,
            importancia,
            lead_time_dias,
            margen_seguridad_dias,
            ventana_pedido_dias,
            stock_minimo_manual,
            stock_alerta_manual,
            stock_objetivo,
            fecha_inicio_stock,
            ultima_verificacion_fisica,
        ),
    )
    conn.commit()


def _button_token_by_label(record: SentTemplateRecord, label: str) -> str:
    for btn in record.actions:
        if btn.label == label:
            return btn.id_token
    raise AssertionError(f"No se encontró el botón {label!r} en {record.actions!r}")


class TestFase3StockEngine(unittest.TestCase):
    """Casos de aceptación y bordes de Fase 3.1."""

    def setUp(self) -> None:
        self.conn = open_connection(":memory:")
        init_db(self.conn)
        self.cfg = Phase3Config()
        self.adapter = FakeMessagingAdapter()
        self.chat_id = "123456789"

    def tearDown(self) -> None:
        self.conn.close()

    def test_messaging_adapter_protocol_and_action_button_validation(self) -> None:
        self.assertIsInstance(self.adapter, MessagingAdapter)
        valid = ActionButton(id_token="tk_0123456789ab", label="Ya lo pedi")
        self.assertEqual(valid.id_token, "tk_0123456789ab")

        for bad_token in (
            "",
            "   ",
            "tk con espacio",
            '{"id":1}',
            "[1,2]",
            "a" * 65,
            "é" * 33,  # 33 chars Unicode = 66 bytes UTF-8 (> 64 bytes)
        ):
            with self.subTest(bad_token=bad_token):
                with self.assertRaises(ValueError):
                    ActionButton(id_token=bad_token, label="Ok")

        with self.assertRaises(ValueError):
            ActionButton(id_token="tk_ok", label="   ")

    def test_ignores_untracked_non_official_and_inactive_products(self) -> None:
        now = datetime(2026, 6, 20, 12, 0, tzinfo=LIMA_TZ)
        _insert_product(self.conn, "PROD-0001", "Papas Granel", controla_stock=0)
        _insert_product(self.conn, "PROD-0002", "Gaseosa Auto", estado="AUTO_DETECTADO", controla_stock=1)
        _insert_product(self.conn, "PROD-0003", "Cerveza Inactiva", estado="INACTIVO", controla_stock=1)

        report = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=now)
        self.assertEqual(report.evaluaciones, [])
        self.assertEqual(self.adapter.templates, [])
        count = self.conn.execute("SELECT COUNT(*) FROM estado_alertas;").fetchone()[0]
        self.assertEqual(count, 0)
        self.assertEqual(get_shopping_list(self.conn, self.cfg, now=now), [])

    def test_cold_start_manual_modes_without_division_by_zero(self) -> None:
        now = datetime(2026, 6, 20, 12, 0, tzinfo=LIMA_TZ)
        # Fecha de inicio nula -> MANUAL Q1
        _insert_product(
            self.conn, "PROD-0001", "Cerveza Cristal 650ml",
            importancia="ALTA", stock_minimo_manual=3, stock_alerta_manual=8, fecha_inicio_stock=None,
        )
        # < 14 días de historial -> MANUAL Q2 en ventana
        _insert_product(
            self.conn, "PROD-0002", "Inca Kola 500ml",
            importancia="ALTA", stock_minimo_manual=2, stock_alerta_manual=6,
            fecha_inicio_stock=(now - timedelta(days=5)).isoformat(),
        )
        append_stock_movement(
            self.conn, id_producto="PROD-0002", tipo="INVENTARIO_INICIAL",
            delta_unidades=5, creado_en=(now - timedelta(days=5)).isoformat(),
        )
        # >= 14 días pero demanda 0 -> MANUAL Q2 fuera de ventana
        _insert_product(
            self.conn, "PROD-0003", "Agua San Luis 625ml",
            importancia="ALTA", stock_minimo_manual=2, stock_alerta_manual=6,
            fecha_inicio_stock=(now - timedelta(days=20)).isoformat(),
        )
        append_stock_movement(
            self.conn, id_producto="PROD-0003", tipo="INVENTARIO_INICIAL",
            delta_unidades=15, creado_en=(now - timedelta(days=20)).isoformat(),
        )
        # BAJA en umbral mínimo -> Q3
        _insert_product(
            self.conn, "PROD-0004", "Chicle Menta",
            importancia="BAJA", stock_minimo_manual=2, stock_alerta_manual=4,
            fecha_inicio_stock=(now - timedelta(days=3)).isoformat(),
        )
        # BAJA sobre mínimo -> Q4
        _insert_product(
            self.conn, "PROD-0005", "Fosforos Caja",
            importancia="BAJA", stock_minimo_manual=2, stock_alerta_manual=4,
            fecha_inicio_stock=(now - timedelta(days=3)).isoformat(),
        )
        append_stock_movement(
            self.conn, id_producto="PROD-0005", tipo="INVENTARIO_INICIAL",
            delta_unidades=10, creado_en=(now - timedelta(days=3)).isoformat(),
        )
        self.conn.commit()

        report = evaluate_inventory(self.conn, self.cfg, adapter=None, chat_id=None, now=now)
        by_id = {ev.id_producto: ev for ev in report.evaluaciones}

        self.assertEqual((by_id["PROD-0001"].modo_calculo, by_id["PROD-0001"].cuadrante_actual, by_id["PROD-0001"].en_lista_compra), ("MANUAL", "Q1", True))
        self.assertEqual((by_id["PROD-0002"].modo_calculo, by_id["PROD-0002"].cuadrante_actual, by_id["PROD-0002"].en_lista_compra), ("MANUAL", "Q2", True))
        self.assertEqual((by_id["PROD-0003"].modo_calculo, by_id["PROD-0003"].cuadrante_actual, by_id["PROD-0003"].en_lista_compra), ("MANUAL", "Q2", False))
        self.assertEqual((by_id["PROD-0004"].modo_calculo, by_id["PROD-0004"].cuadrante_actual, by_id["PROD-0004"].en_lista_compra), ("MANUAL", "Q3", True))
        self.assertEqual((by_id["PROD-0005"].modo_calculo, by_id["PROD-0005"].cuadrante_actual, by_id["PROD-0005"].en_lista_compra), ("MANUAL", "Q4", False))
        self.assertIsNone(by_id["PROD-0003"].dias_cobertura_calc)

    def test_auto_mode_excludes_stockout_days_and_applies_trimmed_mean(self) -> None:
        now = datetime(2026, 6, 20, 12, 0, tzinfo=LIMA_TZ)
        start = now - timedelta(days=14)
        _insert_product(
            self.conn, "PROD-0001", "Pilsen Callao 630ml",
            importancia="ALTA", lead_time_dias=1.0, margen_seguridad_dias=1.0,
            ventana_pedido_dias=3.0, stock_minimo_manual=1.0,
            fecha_inicio_stock=start.replace(hour=8, minute=0).isoformat(),
        )
        # Día 0 (hace 14 días): inventario inicial 100 antes de la primera venta
        append_stock_movement(
            self.conn, id_producto="PROD-0001", tipo="INVENTARIO_INICIAL",
            delta_unidades=100, creado_en=start.replace(hour=8, minute=0).isoformat(),
        )
        # 5 días válidos con ventas (offsets 0..4): [2, 2, 50, 2, 2]
        valid_sales = [2, 2, 50, 2, 2]
        for offset, qty in enumerate(valid_sales, start=0):
            ts = (start + timedelta(days=offset)).replace(hour=15, minute=0)
            append_stock_movement(
                self.conn, id_producto="PROD-0001", tipo="VENTA_IA",
                delta_unidades=-qty, creado_en=ts.isoformat(),
            )
        # Día 5: ajuste que deja stock en 0 durante días 5..12 (8 días con quiebre excluidos)
        day5 = (start + timedelta(days=5)).replace(hour=10, minute=0)
        append_stock_movement(
            self.conn, id_producto="PROD-0001", tipo="AJUSTE_CONTEO",
            delta_unidades=-42, creado_en=day5.isoformat(),
        )
        # Día 13 (ayer): reposición de 10 und -> 6to día válido con 0 ventas
        # Muestras válidas finales: [0, 2, 2, 2, 2, 50] -> recortado [2, 2, 2, 2] = 2.0/día
        day13 = (start + timedelta(days=13)).replace(hour=9, minute=0)
        append_stock_movement(
            self.conn, id_producto="PROD-0001", tipo="INGRESO_COMPRA",
            delta_unidades=10, creado_en=day13.isoformat(),
        )
        self.conn.commit()

        report = evaluate_inventory(self.conn, self.cfg, adapter=None, chat_id=None, now=now)
        ev = report.evaluaciones[0]
        self.assertEqual(ev.modo_calculo, "AUTO")
        self.assertTrue(ev.recorte_aplicado)
        self.assertEqual(ev.dias_validos_demanda, 6)
        self.assertAlmostEqual(ev.venta_diaria_efectiva, 2.0, places=4)
        self.assertAlmostEqual(ev.dias_cobertura_calc, 5.0, places=4)  # 10 / 2.0
        self.assertEqual(ev.cuadrante_actual, "Q2")
        self.assertTrue(ev.en_lista_compra)

    def test_auto_mode_uses_simple_mean_below_5_samples_and_safety_floor(self) -> None:
        now = datetime(2026, 6, 20, 12, 0, tzinfo=LIMA_TZ)
        start = now - timedelta(days=14)
        _insert_product(
            self.conn, "PROD-0001", "Ron Cartavio 750ml",
            importancia="ALTA", lead_time_dias=1.0, margen_seguridad_dias=1.0,
            ventana_pedido_dias=3.0, stock_minimo_manual=5.0,
            fecha_inicio_stock=start.replace(hour=8, minute=0).isoformat(),
        )
        append_stock_movement(
            self.conn, id_producto="PROD-0001", tipo="INVENTARIO_INICIAL",
            delta_unidades=20, creado_en=start.replace(hour=8, minute=0).isoformat(),
        )
        # Quiebre en día 3 para dejar solo 4 días válidos (días 0..2 + día 13)
        for offset, qty in ((0, 1), (1, 1), (2, 4)):
            ts = (start + timedelta(days=offset)).replace(hour=18, minute=0)
            append_stock_movement(
                self.conn, id_producto="PROD-0001", tipo="VENTA_IA",
                delta_unidades=-qty, creado_en=ts.isoformat(),
            )
        append_stock_movement(
            self.conn, id_producto="PROD-0001", tipo="MERMA",
            delta_unidades=-14, creado_en=(start + timedelta(days=3)).replace(hour=11, minute=0).isoformat(),
        )
        # Día 13 (ayer): repone 5 unidades (piso seguridad = 5 -> fuerza Q1 aunque cobertura = 5 / 1.5 = 3.33 > 2.0)
        append_stock_movement(
            self.conn, id_producto="PROD-0001", tipo="INGRESO_COMPRA",
            delta_unidades=5, creado_en=(start + timedelta(days=13)).replace(hour=12, minute=0).isoformat(),
        )
        self.conn.commit()

        report = evaluate_inventory(self.conn, self.cfg, adapter=None, chat_id=None, now=now)
        ev = report.evaluaciones[0]
        self.assertEqual(ev.modo_calculo, "AUTO")
        self.assertFalse(ev.recorte_aplicado)
        self.assertEqual(ev.dias_validos_demanda, 4)  # días 0,1,2,13 -> ventas [1,1,4,0]
        self.assertAlmostEqual(ev.venta_diaria_efectiva, 1.5, places=4)
        self.assertTrue(ev.piso_seguridad_activo)
        self.assertEqual(ev.cuadrante_actual, "Q1")

    def test_late_night_sale_in_utc_groups_to_lima_local_day(self) -> None:
        # 2026-06-19 23:30 America/Lima == 2026-06-20 04:30 UTC
        now = datetime(2026, 6, 20, 12, 0, tzinfo=LIMA_TZ)
        start = datetime(2026, 6, 5, 10, 0, tzinfo=LIMA_TZ)
        _insert_product(
            self.conn, "PROD-0001", "Cerveza Nocturna",
            importancia="ALTA", stock_minimo_manual=1.0,
            fecha_inicio_stock=start.isoformat(),
        )
        append_stock_movement(
            self.conn, id_producto="PROD-0001", tipo="INVENTARIO_INICIAL",
            delta_unidades=30, creado_en=start.astimezone(timezone.utc).isoformat(timespec="seconds"),
        )
        # Primera venta dentro de la ventana cerrada (2026-06-10 15:00 Lima)
        prior_sale_utc = datetime(2026, 6, 10, 15, 0, 0, tzinfo=LIMA_TZ).astimezone(timezone.utc)
        append_stock_movement(
            self.conn, id_producto="PROD-0001", tipo="VENTA_IA",
            delta_unidades=-13, creado_en=prior_sale_utc.isoformat(timespec="seconds"),
        )
        # Venta nocturna del día 2026-06-19 23:30 Lima guardada como 2026-06-20T04:30:00+00:00
        night_sale_utc = datetime(2026, 6, 20, 4, 30, 0, tzinfo=timezone.utc)
        self.assertEqual(parse_aware_datetime(night_sale_utc.isoformat(), LIMA_TZ).date().isoformat(), "2026-06-19")
        append_stock_movement(
            self.conn, id_producto="PROD-0001", tipo="VENTA_IA",
            delta_unidades=-13, creado_en=night_sale_utc.isoformat(timespec="seconds"),
        )
        self.conn.commit()

        # Si se hubiera agrupado por UTC (2026-06-20), quedaría fuera de la ventana cerrada y la única venta
        # restante sería recortada a 0.0 (MANUAL). Agrupando en Lima (2026-06-19), quedan [0]*13 + [13, 13] -> 1.0 (AUTO).
        report = evaluate_inventory(self.conn, self.cfg, adapter=None, chat_id=None, now=now)
        ev = report.evaluaciones[0]
        self.assertEqual(ev.modo_calculo, "AUTO")
        self.assertTrue(ev.recorte_aplicado)
        self.assertAlmostEqual(ev.venta_diaria_efectiva, 1.0, places=4)

    def test_q1_alert_cooldown_stockout_break_and_return_to_normal(self) -> None:
        t0 = datetime(2026, 6, 20, 10, 0, tzinfo=LIMA_TZ)
        _insert_product(
            self.conn, "PROD-0001", "Coca Cola 500ml",
            importancia="ALTA", stock_minimo_manual=3, stock_alerta_manual=8, stock_objetivo=20,
            fecha_inicio_stock=t0.isoformat(),
        )
        append_stock_movement(self.conn, id_producto="PROD-0001", tipo="INVENTARIO_INICIAL", delta_unidades=2, creado_en=t0.isoformat())
        self.conn.commit()

        r1 = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=t0)
        self.assertEqual(r1.alertas_q1_enviadas, 1)
        self.assertEqual(len(self.adapter.templates), 1)
        tpl = self.adapter.templates[0]
        self.assertEqual(tpl.template_name, TEMPLATE_Q1_CRITICAL_STOCK)
        self.assertEqual(tpl.params["cantidad_sugerida"], 18.0)
        self.assertEqual([b.label for b in tpl.actions], ["Ya lo pedi", "Corregir stock", "Posponer 24h"])

        # Dentro de cooldown (4 h después) con el mismo stock > 0 -> no repite alerta
        r2 = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=t0 + timedelta(hours=4))
        self.assertEqual(r2.alertas_q1_enviadas, 0)
        self.assertEqual(len(self.adapter.templates), 1)

        # Transición de quiebre > 0 a <= 0 dentro de cooldown -> rompe cooldown y alerta de inmediato
        append_stock_movement(
            self.conn, id_producto="PROD-0001", tipo="VENTA_IA",
            delta_unidades=-2, creado_en=(t0 + timedelta(hours=5)).isoformat(),
        )
        self.conn.commit()
        r3 = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=t0 + timedelta(hours=5))
        self.assertEqual(r3.alertas_q1_enviadas, 1)
        self.assertEqual(len(self.adapter.templates), 2)

        # Reposición sobre umbral -> vuelve a NORMAL y Q2
        append_stock_movement(
            self.conn, id_producto="PROD-0001", tipo="INGRESO_COMPRA",
            delta_unidades=15, creado_en=(t0 + timedelta(hours=6)).isoformat(),
        )
        self.conn.commit()
        r4 = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=t0 + timedelta(hours=6))
        self.assertEqual(r4.evaluaciones[0].cuadrante_actual, "Q2")
        self.assertEqual(r4.evaluaciones[0].estado_operativo, "NORMAL")

    def test_postpone_24h_and_order_in_transit_reactivation(self) -> None:
        t0 = datetime(2026, 6, 20, 10, 0, tzinfo=LIMA_TZ)
        _insert_product(
            self.conn, "PROD-0001", "Sprite 500ml",
            importancia="ALTA", lead_time_dias=2.0, stock_minimo_manual=5, stock_alerta_manual=10,
            fecha_inicio_stock=t0.isoformat(),
        )
        append_stock_movement(self.conn, id_producto="PROD-0001", tipo="INVENTARIO_INICIAL", delta_unidades=1, creado_en=t0.isoformat())
        self.conn.commit()

        evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=t0)
        tok_posponer = _button_token_by_label(self.adapter.templates[-1], "Posponer 24h")
        res = resolve_interaction_token(self.conn, self.cfg, tok_posponer, now=t0)
        self.assertEqual(res.status, "OK")
        self.assertTrue(res.applied)

        # Doble clic idempotente
        res_dup = resolve_interaction_token(self.conn, self.cfg, tok_posponer, now=t0 + timedelta(minutes=1))
        self.assertEqual(res_dup.status, "ALREADY_RESOLVED")
        self.assertFalse(res_dup.applied)

        # A las 23h59 sigue silenciado
        r_sil = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=t0 + timedelta(hours=23, minutes=59))
        self.assertEqual(r_sil.alertas_q1_enviadas, 0)

        # A las 24h exactas se reactiva y vuelve a alertar
        t_after = t0 + timedelta(hours=24)
        r_back = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=t_after)
        self.assertEqual(r_back.alertas_q1_enviadas, 1)

        # Marcar PEDIDO_EN_CAMINO
        tok_pedido = _button_token_by_label(self.adapter.templates[-1], "Ya lo pedi")
        res_ped = resolve_interaction_token(self.conn, self.cfg, tok_pedido, now=t_after)
        self.assertEqual(res_ped.status, "OK")
        key_order = f"{SYSTEM_KEY_ORDER_SINCE_PREFIX}PROD-0001"
        self.assertIsNotNone(self.conn.execute("SELECT valor FROM estado_sistema WHERE clave = ?;", (key_order,)).fetchone())

        # Durante silencio de pedido no alerta
        r_ped_sil = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=t_after + timedelta(days=1))
        self.assertEqual(r_ped_sil.alertas_q1_enviadas, 0)

        # INGRESO_COMPRA parcial posterior reactiva el producto; al seguir en Q1 limpia ultima_alerta_en y alerta de inmediato
        t_ing = t_after + timedelta(days=1, hours=2)
        append_stock_movement(
            self.conn, id_producto="PROD-0001", tipo="INGRESO_COMPRA",
            delta_unidades=1, creado_en=t_ing.astimezone(timezone.utc).isoformat(timespec="seconds"),
        )
        self.conn.commit()
        r_react = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=t_ing)
        self.assertTrue(r_react.evaluaciones[0].reactivado_desde_pedido)
        self.assertEqual(r_react.alertas_q1_enviadas, 1)
        self.assertIsNone(self.conn.execute("SELECT valor FROM estado_sistema WHERE clave = ?;", (key_order,)).fetchone())

    def test_q3_digest_anti_drift_and_persistence(self) -> None:
        _insert_product(
            self.conn, "PROD-0001", "Galleta Soda",
            importancia="BAJA", stock_minimo_manual=2, stock_alerta_manual=4,
            fecha_inicio_stock="2026-06-01T10:00:00-05:00",
        )
        # Antes de las 21:00 -> no envía
        d1_early = datetime(2026, 6, 20, 20, 59, tzinfo=LIMA_TZ)
        r_early = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=d1_early)
        self.assertFalse(r_early.digest_q3_enviado)
        self.assertEqual(len(self.adapter.templates), 0)

        # Día 1 a las 21:05 -> envía 1 resumen agrupado y persiste en estado_sistema
        d1_sent = datetime(2026, 6, 20, 21, 5, tzinfo=LIMA_TZ)
        r_d1 = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=d1_sent)
        self.assertTrue(r_d1.digest_q3_enviado)
        self.assertEqual(r_d1.items_q3_digest, 1)
        self.assertEqual(self.adapter.templates[-1].template_name, TEMPLATE_Q3_STOCK_DIGEST)
        saved_ts = self.conn.execute("SELECT valor FROM estado_sistema WHERE clave = ?;", (SYSTEM_KEY_Q3_LAST_DIGEST,)).fetchone()[0]
        self.assertEqual(saved_ts, d1_sent.isoformat(timespec="seconds"))

        # Día 2 a las 21:30 -> no envía
        r_d2 = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=datetime(2026, 6, 21, 21, 30, tzinfo=LIMA_TZ))
        self.assertFalse(r_d2.digest_q3_enviado)

        # Día 3 a las 20:59 -> no envía
        r_d3_early = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=datetime(2026, 6, 22, 20, 59, tzinfo=LIMA_TZ))
        self.assertFalse(r_d3_early.digest_q3_enviado)

        # Día 3 a las 21:00 -> sí envía (sin desfase de los 5 min del día 1)
        r_d3 = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=datetime(2026, 6, 22, 21, 0, tzinfo=LIMA_TZ))
        self.assertTrue(r_d3.digest_q3_enviado)
        self.assertEqual(len(self.adapter.templates), 2)

        # Cadencia no múltiplo de 24h (ej. 36h) exige diferencia exacta en horas
        self.cfg.stock.q3_digest_cadencia_horas = 36
        self.cfg.stock.q3_digest_hora = "00:00"
        r_35h = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=datetime(2026, 6, 24, 8, 59, tzinfo=LIMA_TZ))
        self.assertFalse(r_35h.digest_q3_enviado)
        r_36h = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=datetime(2026, 6, 24, 9, 0, tzinfo=LIMA_TZ))
        self.assertTrue(r_36h.digest_q3_enviado)

    def test_q3_empty_sends_nothing(self) -> None:
        _insert_product(
            self.conn, "PROD-0001", "Fosforos",
            importancia="BAJA", stock_minimo_manual=1,
            fecha_inicio_stock="2026-06-01T10:00:00-05:00",
        )
        append_stock_movement(self.conn, id_producto="PROD-0001", tipo="INVENTARIO_INICIAL", delta_unidades=10, creado_en="2026-06-01T10:00:00-05:00")
        self.conn.commit()
        report = evaluate_inventory(
            self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id,
            now=datetime(2026, 6, 20, 21, 30, tzinfo=LIMA_TZ),
        )
        self.assertFalse(report.digest_q3_enviado)
        self.assertEqual(self.adapter.templates, [])

    def test_no_cooldown_or_orphan_tokens_when_adapter_missing_or_send_fails(self) -> None:
        now = datetime(2026, 6, 20, 21, 30, tzinfo=LIMA_TZ)
        # Q1
        _insert_product(self.conn, "PROD-0001", "Whisky", importancia="ALTA", stock_minimo_manual=3, stock_alerta_manual=6)
        # Q2 cerca del borde -> micro-verificación
        _insert_product(self.conn, "PROD-0002", "Vino", importancia="ALTA", stock_minimo_manual=2, stock_alerta_manual=6)
        append_stock_movement(self.conn, id_producto="PROD-0002", tipo="INVENTARIO_INICIAL", delta_unidades=4, creado_en=now.isoformat())
        # Q3
        _insert_product(self.conn, "PROD-0003", "Caramelo", importancia="BAJA", stock_minimo_manual=2)
        self.conn.commit()

        # 1) adapter=None actualiza cuadrantes pero no quema cooldowns ni crea tokens
        evaluate_inventory(self.conn, self.cfg, adapter=None, chat_id=None, now=now)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM interacciones_pendientes;").fetchone()[0], 0)
        self.assertIsNone(self.conn.execute("SELECT valor FROM estado_sistema WHERE clave = ?;", (SYSTEM_KEY_Q3_LAST_DIGEST,)).fetchone())
        row_q1 = self.conn.execute("SELECT ultima_alerta_en, ultima_micro_verif_en FROM estado_alertas WHERE id_producto = 'PROD-0001';").fetchone()
        self.assertIsNone(row_q1["ultima_alerta_en"])
        row_mv = self.conn.execute("SELECT ultima_micro_verif_en FROM estado_alertas WHERE id_producto = 'PROD-0002';").fetchone()
        self.assertIsNone(row_mv["ultima_micro_verif_en"])

        # 2) Fallo en send_template no quema cooldown ni deja tokens huérfanos
        failing = FakeMessagingAdapter(fail_on_send=True)
        with self.assertRaises(RuntimeError):
            evaluate_inventory(self.conn, self.cfg, adapter=failing, chat_id=self.chat_id, now=now)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM interacciones_pendientes;").fetchone()[0], 0)
        self.assertIsNone(self.conn.execute("SELECT valor FROM estado_sistema WHERE clave = ?;", (SYSTEM_KEY_Q3_LAST_DIGEST,)).fetchone())
        row_q1 = self.conn.execute("SELECT ultima_alerta_en FROM estado_alertas WHERE id_producto = 'PROD-0001';").fetchone()
        self.assertIsNone(row_q1["ultima_alerta_en"])

        # 3) Al recuperarse el adaptador, las 3 notificaciones salen correctamente
        report = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=now)
        self.assertEqual(report.alertas_q1_enviadas, 1)
        self.assertEqual(report.micro_verif_enviadas, 1)
        self.assertTrue(report.digest_q3_enviado)

    def test_micro_verificacion_confirm_adjust_zero_and_invalid_counts(self) -> None:
        now = datetime(2026, 6, 20, 12, 0, tzinfo=LIMA_TZ)
        _insert_product(
            self.conn, "PROD-0001", "Pisco Quebranta",
            importancia="ALTA", stock_minimo_manual=2, stock_alerta_manual=8,
        )
        append_stock_movement(self.conn, id_producto="PROD-0001", tipo="INVENTARIO_INICIAL", delta_unidades=4, creado_en=now.isoformat())
        self.conn.commit()

        # Dispara micro-verificación (4 <= 2 + 2.0)
        r1 = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=now)
        self.assertEqual(r1.micro_verif_enviadas, 1)
        tpl = self.adapter.templates[-1]
        self.assertEqual(tpl.template_name, TEMPLATE_STOCK_MICRO_VERIF)

        # Cooldown 7 días impide repetir antes
        r2 = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=now + timedelta(days=6))
        self.assertEqual(r2.micro_verif_enviadas, 0)

        # Botón "Si" actualiza ultima_verificacion_fisica y resuelve el token
        tok_si = _button_token_by_label(tpl, "Si")
        res_si = resolve_interaction_token(self.conn, self.cfg, tok_si, now=now + timedelta(minutes=5))
        self.assertEqual(res_si.status, "OK")
        verif_ts = self.conn.execute("SELECT ultima_verificacion_fisica FROM productos WHERE id_producto = 'PROD-0001';").fetchone()[0]
        self.assertIsNotNone(verif_ts)

        # Botón "Corregir": sin conteo devuelve AWAITING_COUNT sin quemar token
        tok_corregir = _button_token_by_label(tpl, "Corregir")
        res_wait = resolve_interaction_token(self.conn, self.cfg, tok_corregir, now=now + timedelta(minutes=10))
        self.assertEqual(res_wait.status, "AWAITING_COUNT")
        self.assertFalse(res_wait.applied)

        # Valores inválidos (negativo, NaN, inf, bool) lanzan ValueError sin consumir el token
        for bad_count in (-1, float("nan"), float("inf"), True):
            with self.subTest(bad_count=bad_count):
                with self.assertRaises(ValueError):
                    resolve_interaction_token(self.conn, self.cfg, tok_corregir, conteo_real=bad_count, now=now + timedelta(minutes=10))
        still_open = self.conn.execute("SELECT resuelto FROM interacciones_pendientes WHERE token = ?;", (tok_corregir,)).fetchone()[0]
        self.assertEqual(still_open, 0)

        # delta == 0: actualiza ultima_verificacion_fisica y resuelve sin insertar fila 0 en movimientos_stock
        movs_before = self.conn.execute("SELECT COUNT(*) FROM movimientos_stock WHERE id_producto = 'PROD-0001';").fetchone()[0]
        t_zero = now + timedelta(minutes=15)
        res_zero = resolve_interaction_token(self.conn, self.cfg, tok_corregir, conteo_real=4.0, now=t_zero)
        self.assertEqual(res_zero.status, "OK")
        self.assertEqual(res_zero.delta_unidades, 0.0)
        self.assertIsNone(res_zero.movimiento_stock_id)
        movs_after = self.conn.execute("SELECT COUNT(*) FROM movimientos_stock WHERE id_producto = 'PROD-0001';").fetchone()[0]
        self.assertEqual(movs_after, movs_before)

        # Segunda micro-verificación tras 7 días + corrección real que baja a Q1
        t_next = t_zero + timedelta(days=7)
        r3 = evaluate_inventory(self.conn, self.cfg, adapter=self.adapter, chat_id=self.chat_id, now=t_next)
        self.assertEqual(r3.micro_verif_enviadas, 1)
        tok_corr2 = _button_token_by_label(self.adapter.templates[-1], "Corregir")
        res_adj = resolve_interaction_token(
            self.conn, self.cfg, tok_corr2, conteo_real=1.0,
            usuario_id="admin_1", adapter=self.adapter, chat_id=self.chat_id, now=t_next,
        )
        self.assertEqual(res_adj.status, "OK")
        self.assertEqual(res_adj.delta_unidades, -3.0)
        self.assertIsNotNone(res_adj.movimiento_stock_id)
        self.assertEqual(res_adj.nuevo_stock, 1.0)
        self.assertEqual(res_adj.nuevo_cuadrante, "Q1")
        self.assertAlmostEqual(get_current_stock(self.conn, "PROD-0001"), 1.0)

        # Token expirado
        self.conn.execute(
            "INSERT INTO interacciones_pendientes (token, tipo, payload_json, expira_en, resuelto) VALUES (?, ?, ?, ?, 0);",
            ("tk_expirado01", "MICRO_VERIF", '{"id_producto":"PROD-0001"}', (t_next - timedelta(hours=1)).isoformat()),
        )
        self.conn.commit()
        res_exp = resolve_interaction_token(self.conn, self.cfg, "tk_expirado01", now=t_next)
        self.assertEqual(res_exp.status, "EXPIRED")
        self.assertFalse(res_exp.applied)

    def test_shopping_list_priority_order(self) -> None:
        now = datetime(2026, 6, 20, 12, 0, tzinfo=LIMA_TZ)
        _insert_product(self.conn, "PROD-Q3", "Producto Q3", importancia="BAJA", stock_minimo_manual=2)
        _insert_product(self.conn, "PROD-Q4", "Producto Q4", importancia="BAJA", stock_minimo_manual=2)
        append_stock_movement(self.conn, id_producto="PROD-Q4", tipo="INVENTARIO_INICIAL", delta_unidades=10, creado_en=now.isoformat())
        _insert_product(self.conn, "PROD-Q2-OUT", "Producto Q2 Fuera", importancia="ALTA", stock_minimo_manual=2, stock_alerta_manual=6)
        append_stock_movement(self.conn, id_producto="PROD-Q2-OUT", tipo="INVENTARIO_INICIAL", delta_unidades=12, creado_en=now.isoformat())
        _insert_product(self.conn, "PROD-Q2-IN", "Producto Q2 Ventana", importancia="ALTA", stock_minimo_manual=2, stock_alerta_manual=6)
        append_stock_movement(self.conn, id_producto="PROD-Q2-IN", tipo="INVENTARIO_INICIAL", delta_unidades=5, creado_en=now.isoformat())
        _insert_product(self.conn, "PROD-Q1", "Producto Q1", importancia="ALTA", stock_minimo_manual=2, stock_alerta_manual=6)
        self.conn.commit()

        shopping = get_shopping_list(self.conn, self.cfg, now=now)
        self.assertEqual([item.id_producto for item in shopping], ["PROD-Q1", "PROD-Q2-IN", "PROD-Q3"])


if __name__ == "__main__":
    unittest.main()
