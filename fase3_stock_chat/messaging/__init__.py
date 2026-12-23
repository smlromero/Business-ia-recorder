"""Capa de mensajería desacoplada para Fase 3 (Telegram v1 -> WhatsApp v2)."""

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
from .telegram import (
    ADMIN_USER_ENV_VARS,
    DEFAULT_ADMIN_ROLES,
    SYSTEM_KEY_TELEGRAM_OFFSET,
    TelegramAdapter,
    TelegramApiError,
    bootstrap_admin_users,
    build_inline_keyboard,
    check_user_authorization,
    render_telegram_template,
    resolve_admin_user_ids_from_env,
    sanitize_telegram_secrets,
)

__all__ = [
    "ADMIN_USER_ENV_VARS",
    "ActionButton",
    "DEFAULT_ADMIN_ROLES",
    "IncomingEvent",
    "MAX_ACTION_TOKEN_BYTES",
    "MessagingAdapter",
    "SYSTEM_KEY_TELEGRAM_OFFSET",
    "TEMPLATE_AMBIGUOUS_RECONCILIATION",
    "TEMPLATE_Q1_CRITICAL_STOCK",
    "TEMPLATE_Q3_STOCK_DIGEST",
    "TEMPLATE_RECEIPT_REMINDER",
    "TEMPLATE_STOCK_MICRO_VERIF",
    "TelegramAdapter",
    "TelegramApiError",
    "bootstrap_admin_users",
    "build_inline_keyboard",
    "check_user_authorization",
    "render_telegram_template",
    "resolve_admin_user_ids_from_env",
    "sanitize_telegram_secrets",
]
