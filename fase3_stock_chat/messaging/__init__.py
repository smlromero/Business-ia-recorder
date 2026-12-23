"""Capa de mensajería desacoplada para Fase 3 (sin red ni dependencias externas)."""

from __future__ import annotations

from .base import (
    MAX_ACTION_TOKEN_BYTES,
    TEMPLATE_AMBIGUOUS_RECONCILIATION,
    TEMPLATE_Q1_CRITICAL_STOCK,
    TEMPLATE_Q3_STOCK_DIGEST,
    TEMPLATE_RECEIPT_REMINDER,
    TEMPLATE_STOCK_MICRO_VERIF,
    ActionButton,
    IncomingEvent,
    MessagingAdapter,
)

__all__ = [
    "ActionButton",
    "IncomingEvent",
    "MAX_ACTION_TOKEN_BYTES",
    "MessagingAdapter",
    "TEMPLATE_AMBIGUOUS_RECONCILIATION",
    "TEMPLATE_Q1_CRITICAL_STOCK",
    "TEMPLATE_Q3_STOCK_DIGEST",
    "TEMPLATE_RECEIPT_REMINDER",
    "TEMPLATE_STOCK_MICRO_VERIF",
]
