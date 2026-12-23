"""Contrato desacoplado de mensajería (Telegram v1 -> WhatsApp v2)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Protocol, runtime_checkable


TEMPLATE_Q1_CRITICAL_STOCK = "q1_stock_critico"
TEMPLATE_Q3_STOCK_DIGEST = "q3_resumen_stock"
TEMPLATE_STOCK_MICRO_VERIF = "micro_verificacion_stock"
TEMPLATE_RECEIPT_REMINDER = "recordatorio_boleta"
TEMPLATE_AMBIGUOUS_RECONCILIATION = "conciliacion_ambigua"

MAX_ACTION_TOKEN_BYTES = 64


@dataclass(frozen=True)
class ActionButton:
    """Botón interactivo con token opaco corto persistido en `interacciones_pendientes`."""

    id_token: str
    label: str

    def __post_init__(self) -> None:
        if not isinstance(self.id_token, str):
            raise ValueError("id_token debe ser una cadena de texto.")
        if not isinstance(self.label, str):
            raise ValueError("label debe ser una cadena de texto.")
        if (
            not self.id_token
            or self.id_token != self.id_token.strip()
            or any(ch.isspace() for ch in self.id_token)
        ):
            raise ValueError("id_token no puede estar vacío ni contener espacios.")
        if any(ch in self.id_token for ch in "{}[]"):
            raise ValueError("id_token debe ser un token corto opaco, nunca JSON ni estructuras embebidas.")
        if len(self.id_token.encode("utf-8")) > MAX_ACTION_TOKEN_BYTES:
            raise ValueError(
                f"id_token excede el límite máximo de {MAX_ACTION_TOKEN_BYTES} bytes UTF-8."
            )
        if not self.label.strip():
            raise ValueError("label no puede estar vacío.")


@dataclass
class IncomingEvent:
    """Evento entrante normalizado desde cualquier canal de mensajería."""

    channel: str
    user_id: str
    chat_id: str
    text: Optional[str]
    media_ref: Optional[str]
    action_token: Optional[str]
    timestamp: str


@runtime_checkable
class MessagingAdapter(Protocol):
    """Protocolo que todo adaptador de mensajería (Telegram, WhatsApp, Fake) debe cumplir."""

    def send_message(
        self,
        chat_id: str,
        text: str,
        actions: Optional[List[ActionButton]] = None,
    ) -> str: ...

    def send_template(
        self,
        chat_id: str,
        template_name: str,
        params: Dict[str, Any],
        actions: Optional[List[ActionButton]] = None,
    ) -> str: ...

    def edit_message(
        self,
        chat_id: str,
        message_id: str,
        text: str,
        actions: Optional[List[ActionButton]] = None,
    ) -> None: ...

    def download_media(self, media_ref: str) -> bytes: ...

    def ack_action(self, event: IncomingEvent, notice: str = "") -> None: ...

    def run_forever(self, handler: Callable[[IncomingEvent], None]) -> None: ...
