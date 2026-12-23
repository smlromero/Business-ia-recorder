"""Adaptador real de Telegram Bot API (long polling, solo stdlib y whitelist ADMIN)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
import re
import socket
import sqlite3
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import urllib.error
import urllib.request

from .base import (
    ActionButton,
    IncomingEvent,
    MAX_ACTION_TOKEN_BYTES,
    TEMPLATE_AMBIGUOUS_RECONCILIATION,
    TEMPLATE_Q1_CRITICAL_STOCK,
    TEMPLATE_Q3_STOCK_DIGEST,
    TEMPLATE_RECEIPT_REMINDER,
    TEMPLATE_STOCK_MICRO_VERIF,
)


logger = logging.getLogger(__name__)

SYSTEM_KEY_TELEGRAM_OFFSET = "telegram_update_offset"
ADMIN_USER_ENV_VARS = ("FASE3_ADMIN_USER_IDS", "TELEGRAM_ADMIN_CHAT_ID")
DEFAULT_ADMIN_ROLES: Tuple[str, ...] = ("ADMIN",)

_BOT_TOKEN_IN_URL_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
_NUMERIC_ID_RE = re.compile(r"^\d+$")
_CALLBACK_NOTICE_MAX_LEN = 200


class TelegramApiError(RuntimeError):
    """Error controlado de comunicación con Telegram Bot API con secretos redactados."""

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def sanitize_telegram_secrets(text: str, bot_token: Optional[str] = None) -> str:
    """Elimina cualquier aparición de `TELEGRAM_BOT_TOKEN` en URLs, logs o excepciones."""
    cleaned = str(text or "")
    if bot_token:
        cleaned = cleaned.replace(bot_token, "[REDACTED]")
    return _BOT_TOKEN_IN_URL_RE.sub("bot[REDACTED]", cleaned)


def _is_numeric_user_id(raw: Any) -> bool:
    return bool(_NUMERIC_ID_RE.match(str(raw or "").strip()))


def resolve_admin_user_ids_from_env() -> List[str]:
    """Obtiene los IDs numéricos de `ADMIN` desde variables de entorno (nunca fijos en código)."""
    result: List[str] = []
    for env_name in ADMIN_USER_ENV_VARS:
        raw_val = os.environ.get(env_name, "").strip()
        if not raw_val:
            continue
        for part in raw_val.split(","):
            candidate = part.strip()
            if not candidate:
                continue
            if not _is_numeric_user_id(candidate):
                logger.warning(
                    "Se ignoró un ID no numérico en la variable de entorno %s.",
                    env_name,
                )
                continue
            if candidate not in result:
                result.append(candidate)
    return result


def bootstrap_admin_users(
    conn: sqlite3.Connection,
    channel: str = "telegram",
    admin_ids: Optional[Sequence[str]] = None,
) -> int:
    """Registra o reactiva de forma idempotente cuentas `ADMIN` en `usuarios_autorizados`."""
    canal = str(channel or "telegram").strip().lower()
    raw_ids = list(admin_ids) if admin_ids is not None else resolve_admin_user_ids_from_env()
    valid_ids: List[str] = []
    for raw_id in raw_ids:
        uid = str(raw_id or "").strip()
        if not uid:
            continue
        if canal == "telegram" and not _is_numeric_user_id(uid):
            logger.warning("Se omitió bootstrap ADMIN para ID no numérico en Telegram.")
            continue
        if uid not in valid_ids:
            valid_ids.append(uid)

    if not valid_ids:
        return 0

    with conn:
        for uid in valid_ids:
            conn.execute(
                """
                INSERT INTO usuarios_autorizados (canal, usuario_externo_id, nombre, rol, activo)
                VALUES (?, ?, ?, 'ADMIN', 1)
                ON CONFLICT (canal, usuario_externo_id) DO UPDATE SET
                    rol = 'ADMIN',
                    activo = 1;
                """,
                (canal, uid, "Admin bootstrap"),
            )
    return len(valid_ids)


def check_user_authorization(
    conn: sqlite3.Connection,
    channel: str,
    user_id: str,
    allowed_roles: Sequence[str] = DEFAULT_ADMIN_ROLES,
) -> Tuple[bool, Optional[str]]:
    """Valida `(canal, user_id)` contra `usuarios_autorizados` antes de tocar negocio o IA."""
    canal = str(channel or "").strip().lower()
    uid = str(user_id or "").strip()
    if not canal or not uid:
        return False, None
    if canal == "telegram" and not _is_numeric_user_id(uid):
        return False, None

    row = conn.execute(
        """
        SELECT rol, activo
        FROM usuarios_autorizados
        WHERE canal = ? AND usuario_externo_id = ?;
        """,
        (canal, uid),
    ).fetchone()
    if row is None or int(row["activo"] or 0) != 1:
        return False, None

    rol = str(row["rol"] or "").strip().upper()
    allowed = {str(r).strip().upper() for r in allowed_roles}
    if rol not in allowed:
        return False, None
    return True, rol


def _format_num(value: Any, decimals: int = 2) -> str:
    if value is None:
        return "-"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    if abs(num - round(num)) < 1e-6:
        return str(int(round(num)))
    return f"{num:.{decimals}f}"


def render_telegram_template(template_name: str, params: Dict[str, Any]) -> str:
    """Renderiza localmente en español claro las plantillas neutrales de `MessagingAdapter`."""
    tpl = str(template_name or "").strip()

    if tpl == TEMPLATE_Q1_CRITICAL_STOCK:
        producto = str(params.get("producto") or params.get("id_producto") or "Producto")
        stock = _format_num(params.get("stock_actual"))
        modo = str(params.get("modo_calculo") or "MANUAL")
        cobertura = params.get("dias_cobertura")
        sugerida = params.get("cantidad_sugerida")
        lines = [
            f"ALERTA Q1 — Stock crítico: {producto}",
            f"Stock actual: {stock} und (modo {modo})",
        ]
        if cobertura is not None:
            lines.append(f"Cobertura estimada: {_format_num(cobertura, 1)} días")
        if sugerida is not None and float(sugerida) > 0:
            lines.append(f"Sugerencia de compra: {_format_num(sugerida)} und")
        return "\n".join(lines)

    if tpl == TEMPLATE_Q3_STOCK_DIGEST:
        fecha = str(params.get("fecha") or "")
        items = params.get("items") or []
        header = f"Resumen Q3 ({fecha}) — {len(items)} producto(s) por reponer:" if fecha else (
            f"Resumen Q3 — {len(items)} producto(s) por reponer:"
        )
        lines = [header]
        for item in items:
            nombre = str(item.get("producto") or item.get("id_producto") or "Producto")
            stock = _format_num(item.get("stock_actual"))
            sug = item.get("cantidad_sugerida")
            extra = f" | pedir ~{_format_num(sug)}" if sug is not None and float(sug) > 0 else ""
            lines.append(f"- {nombre}: {stock} und{extra}")
        return "\n".join(lines)

    if tpl == TEMPLATE_STOCK_MICRO_VERIF:
        producto = str(params.get("producto") or params.get("id_producto") or "Producto")
        stock = _format_num(params.get("stock_actual"))
        return f"Cálculo: {stock} und de {producto}. ¿Es correcto?"

    if tpl == TEMPLATE_RECEIPT_REMINDER:
        hora = str(params.get("hora") or "").strip()
        if hora:
            return (
                f"Se detectó llegada de mercadería a las {hora}. "
                "Envía foto de la boleta cuando puedas."
            )
        return "Se detectó llegada de mercadería. Envía foto de la boleta cuando puedas."

    if tpl == TEMPLATE_AMBIGUOUS_RECONCILIATION:
        comprobante_id = params.get("comprobante_id")
        serie = str(params.get("serie_numero") or "").strip()
        monto = _format_num(params.get("monto_total"), 2)
        candidatos = params.get("candidatos") or []
        titulo = f"Conciliación ambigua — Boleta #{comprobante_id}"
        if serie:
            titulo += f" ({serie})"
        lines = [titulo, f"Monto: S/ {monto}", "Elige el egreso de caja correspondiente:"]
        for cand in candidatos:
            hora = str(cand.get("hora") or "")[:5]
            c_monto = _format_num(cand.get("monto_detectado"), 2)
            nota = str(cand.get("notas") or "").strip()
            sufijo = f" — {nota[:45]}" if nota else ""
            lines.append(f"- {hora} | S/ {c_monto}{sufijo}")
        return "\n".join(lines)

    return json.dumps({"plantilla": tpl, "params": params}, ensure_ascii=False)


def build_inline_keyboard(actions: Optional[List[ActionButton]]) -> Optional[Dict[str, Any]]:
    """Convierte `ActionButton` en `reply_markup` inline validando <= 64 bytes UTF-8."""
    if not actions:
        return None
    rows: List[List[Dict[str, str]]] = []
    for btn in actions:
        if len(btn.id_token.encode("utf-8")) > MAX_ACTION_TOKEN_BYTES:
            raise ValueError(
                f"callback_data excede {MAX_ACTION_TOKEN_BYTES} bytes UTF-8."
            )
        rows.append([{"text": btn.label, "callback_data": btn.id_token}])
    return {"inline_keyboard": rows}


def _extract_event_timestamp(raw_unix: Any) -> str:
    if isinstance(raw_unix, (int, float)) and raw_unix > 0:
        return datetime.fromtimestamp(float(raw_unix), tz=timezone.utc).isoformat(timespec="seconds")
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class TelegramAdapter:
    """Implementación real de `MessagingAdapter` sobre Telegram Bot API con long polling."""

    channel: str = "telegram"

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        bot_token: Optional[str] = None,
        api_base_url: str = "https://api.telegram.org",
        poll_timeout_sec: int = 25,
        http_timeout_sec: int = 35,
        max_media_bytes: int = 10 * 1024 * 1024,
        allow_non_private_chats: bool = False,
        opener: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.conn = conn
        token = bot_token if bot_token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self._bot_token = str(token or "").strip()
        if not self._bot_token:
            raise ValueError("Falta la variable de entorno TELEGRAM_BOT_TOKEN para TelegramAdapter.")
        self._api_base_url = str(api_base_url or "https://api.telegram.org").rstrip("/")
        self._poll_timeout_sec = max(1, int(poll_timeout_sec))
        self._http_timeout_sec = max(5, int(http_timeout_sec))
        self._max_media_bytes = max(1024, int(max_media_bytes))
        self._allow_non_private_chats = bool(allow_non_private_chats)
        self._opener = opener or urllib.request.urlopen
        self._callback_ids: Dict[int, str] = {}
        self._acked_events: set[int] = set()

    def _ensure_no_open_transaction(self) -> None:
        if self.conn.in_transaction:
            self.conn.commit()

    def _api_url(self, method: str) -> str:
        return f"{self._api_base_url}/bot{self._bot_token}/{method}"

    def _file_url(self, file_path: str) -> str:
        cleaned = str(file_path or "").lstrip("/")
        return f"{self._api_base_url}/file/bot{self._bot_token}/{cleaned}"

    def _call_api(
        self,
        method: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        timeout: Optional[int] = None,
    ) -> Any:
        self._ensure_no_open_transaction()
        url = self._api_url(method)
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        eff_timeout = self._http_timeout_sec if timeout is None else max(5, int(timeout))

        try:
            with self._opener(req, timeout=eff_timeout) as resp:
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            safe_body = sanitize_telegram_secrets(body[:400], self._bot_token)
            raise TelegramApiError(
                f"Error HTTP {exc.code} de Telegram Bot API ({method}): {safe_body}",
                status_code=exc.code,
            ) from None
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
            safe_err = sanitize_telegram_secrets(str(exc), self._bot_token)
            raise TelegramApiError(
                f"Error de red/timeout en Telegram Bot API ({method}): {safe_err}"
            ) from None

        try:
            decoded = json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            safe_err = sanitize_telegram_secrets(str(exc), self._bot_token)
            raise TelegramApiError(
                f"Respuesta JSON inválida de Telegram Bot API ({method}): {safe_err}"
            ) from None

        if not isinstance(decoded, dict) or not decoded.get("ok"):
            desc = sanitize_telegram_secrets(
                str(decoded.get("description") if isinstance(decoded, dict) else decoded)[:300],
                self._bot_token,
            )
            code = decoded.get("error_code") if isinstance(decoded, dict) else None
            raise TelegramApiError(
                f"Telegram Bot API rechazó '{method}': {desc}",
                status_code=int(code) if isinstance(code, int) else None,
            )
        return decoded.get("result")

    def send_message(
        self,
        chat_id: str,
        text: str,
        actions: Optional[List[ActionButton]] = None,
    ) -> str:
        payload: Dict[str, Any] = {
            "chat_id": str(chat_id),
            "text": str(text),
        }
        markup = build_inline_keyboard(actions)
        if markup is not None:
            payload["reply_markup"] = markup
        result = self._call_api("sendMessage", payload)
        if isinstance(result, dict) and result.get("message_id") is not None:
            return str(result["message_id"])
        return ""

    def send_template(
        self,
        chat_id: str,
        template_name: str,
        params: Dict[str, Any],
        actions: Optional[List[ActionButton]] = None,
    ) -> str:
        rendered = render_telegram_template(template_name, params)
        return self.send_message(chat_id, rendered, actions=actions)

    def edit_message(
        self,
        chat_id: str,
        message_id: str,
        text: str,
        actions: Optional[List[ActionButton]] = None,
    ) -> None:
        payload: Dict[str, Any] = {
            "chat_id": str(chat_id),
            "message_id": int(message_id) if str(message_id).isdigit() else message_id,
            "text": str(text),
        }
        markup = build_inline_keyboard(actions)
        if markup is not None:
            payload["reply_markup"] = markup
        self._call_api("editMessageText", payload)

    def download_media(self, media_ref: str) -> bytes:
        file_id = str(media_ref or "").strip()
        if not file_id:
            raise ValueError("media_ref vacío al descargar archivo de Telegram.")
        info = self._call_api("getFile", {"file_id": file_id})
        if not isinstance(info, dict) or not info.get("file_path"):
            raise TelegramApiError("Telegram no devolvió file_path para el archivo solicitado.")

        reported_size = info.get("file_size")
        if isinstance(reported_size, (int, float)) and int(reported_size) > self._max_media_bytes:
            raise ValueError(
                f"La imagen excede el tamaño máximo permitido ({self._max_media_bytes} bytes)."
            )

        self._ensure_no_open_transaction()
        req = urllib.request.Request(self._file_url(str(info["file_path"])), method="GET")
        chunks: List[bytes] = []
        total = 0
        try:
            with self._opener(req, timeout=self._http_timeout_sec) as resp:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > self._max_media_bytes:
                        raise ValueError(
                            f"La imagen excede el tamaño máximo permitido ({self._max_media_bytes} bytes)."
                        )
                    chunks.append(chunk)
        except ValueError:
            raise
        except urllib.error.HTTPError as exc:
            raise TelegramApiError(
                f"Error HTTP {exc.code} descargando media de Telegram.",
                status_code=exc.code,
            ) from None
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
            safe_err = sanitize_telegram_secrets(str(exc), self._bot_token)
            raise TelegramApiError(
                f"Error de red/timeout descargando media de Telegram: {safe_err}"
            ) from None
        return b"".join(chunks)

    def _answer_callback_query_id(self, callback_query_id: str, notice: str = "") -> None:
        payload: Dict[str, Any] = {"callback_query_id": str(callback_query_id)}
        clean_notice = str(notice or "").strip()
        if clean_notice:
            payload["text"] = clean_notice[:_CALLBACK_NOTICE_MAX_LEN]
        self._call_api("answerCallbackQuery", payload)

    def ack_action(self, event: IncomingEvent, notice: str = "") -> None:
        key = id(event)
        cb_id = self._callback_ids.pop(key, None)
        if not cb_id:
            return
        self._acked_events.add(key)
        self._answer_callback_query_id(cb_id, notice=notice)

    def _get_persisted_offset(self) -> Optional[int]:
        row = self.conn.execute(
            "SELECT valor FROM estado_sistema WHERE clave = ?;",
            (SYSTEM_KEY_TELEGRAM_OFFSET,),
        ).fetchone()
        if row is None or row[0] is None:
            return None
        raw = str(row[0]).strip()
        if not raw.lstrip("-").isdigit():
            return None
        return int(raw)

    def _persist_offset(self, update_id: int) -> None:
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO estado_sistema (clave, valor, actualizado_en)
                VALUES (?, ?, ?)
                ON CONFLICT (clave) DO UPDATE SET
                    valor = excluded.valor,
                    actualizado_en = excluded.actualizado_en;
                """,
                (SYSTEM_KEY_TELEGRAM_OFFSET, str(int(update_id)), now_iso),
            )

    def _parse_update(
        self, update: Dict[str, Any]
    ) -> Tuple[Optional[IncomingEvent], Optional[str], bool]:
        """Devuelve `(event, callback_query_id, ignored_non_private)`."""
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            cb_id = str(callback.get("id") or "").strip() or None
            from_obj = callback.get("from") or {}
            msg_obj = callback.get("message") or {}
            chat_obj = msg_obj.get("chat") or {}
            chat_type = str(chat_obj.get("type") or "").strip().lower()
            user_id = str(from_obj.get("id") or "").strip()
            chat_id = str(chat_obj.get("id") or "").strip()
            data = str(callback.get("data") or "").strip() or None

            if chat_type != "private" and not self._allow_non_private_chats:
                logger.warning(
                    "Callback rechazado desde chat no privado (type=%s).",
                    chat_type or "desconocido",
                )
                return None, cb_id, True

            if not user_id or not chat_id:
                return None, cb_id, False

            event = IncomingEvent(
                channel="telegram",
                user_id=user_id,
                chat_id=chat_id,
                text=None,
                media_ref=None,
                action_token=data,
                timestamp=_extract_event_timestamp(msg_obj.get("date")),
            )
            return event, cb_id, False

        message = update.get("message")
        if not isinstance(message, dict):
            return None, None, False

        from_obj = message.get("from") or {}
        chat_obj = message.get("chat") or {}
        chat_type = str(chat_obj.get("type") or "").strip().lower()
        user_id = str(from_obj.get("id") or "").strip()
        chat_id = str(chat_obj.get("id") or "").strip()

        if chat_type != "private" and not self._allow_non_private_chats:
            logger.warning(
                "Mensaje rechazado desde chat no privado (type=%s).",
                chat_type or "desconocido",
            )
            return None, None, True

        if not user_id or not chat_id:
            return None, None, False

        text: Optional[str] = None
        if message.get("text") is not None:
            text = str(message.get("text"))
        elif message.get("caption") is not None:
            text = str(message.get("caption"))

        media_ref: Optional[str] = None
        photos = message.get("photo")
        if isinstance(photos, list) and photos:
            best = photos[-1]
            if isinstance(best, dict) and best.get("file_id"):
                media_ref = str(best["file_id"])
        else:
            doc = message.get("document")
            if isinstance(doc, dict):
                mime = str(doc.get("mime_type") or "").strip().lower()
                if mime.startswith("image/") and doc.get("file_id"):
                    media_ref = str(doc["file_id"])

        event = IncomingEvent(
            channel="telegram",
            user_id=user_id,
            chat_id=chat_id,
            text=text,
            media_ref=media_ref,
            action_token=None,
            timestamp=_extract_event_timestamp(message.get("date")),
        )
        return event, None, False

    def poll_once(
        self,
        handler: Callable[[IncomingEvent], None],
        *,
        timeout_sec: Optional[int] = None,
    ) -> int:
        """Ejecuta una iteración de `getUpdates` y persiste offset recién tras procesar cada update."""
        poll_to = self._poll_timeout_sec if timeout_sec is None else max(0, int(timeout_sec))
        last_offset = self._get_persisted_offset()
        payload: Dict[str, Any] = {
            "timeout": poll_to,
            "allowed_updates": ["message", "callback_query"],
        }
        if last_offset is not None:
            payload["offset"] = last_offset + 1

        updates = self._call_api("getUpdates", payload, timeout=poll_to + 15)
        if not isinstance(updates, list):
            return 0

        processed = 0
        for update in updates:
            if not isinstance(update, dict) or update.get("update_id") is None:
                continue
            update_id = int(update["update_id"])
            event, cb_id, ignored_non_private = self._parse_update(update)

            if ignored_non_private:
                if cb_id:
                    try:
                        self._answer_callback_query_id(cb_id)
                    except TelegramApiError:
                        logger.warning("No se pudo responder answerCallbackQuery de chat no privado.")
                self._persist_offset(update_id)
                continue

            if event is None:
                self._persist_offset(update_id)
                continue

            ev_key = id(event)
            if cb_id:
                self._callback_ids[ev_key] = cb_id
            try:
                handler(event)
                processed += 1
            finally:
                if cb_id and ev_key not in self._acked_events:
                    self._callback_ids.pop(ev_key, None)
                    try:
                        self._answer_callback_query_id(cb_id)
                    except TelegramApiError:
                        logger.warning("No se pudo enviar ack_action de respaldo en Telegram.")
                self._acked_events.discard(ev_key)
                self._callback_ids.pop(ev_key, None)

            # Persistir el offset recién después de procesar el update.
            self._persist_offset(update_id)

        return processed

    def run_forever(
        self,
        handler: Callable[[IncomingEvent], None],
        *,
        stop_event: Optional[threading.Event] = None,
        on_tick: Optional[Callable[[], None]] = None,
        retry_sleep_sec: float = 3.0,
    ) -> None:
        """Bucle continuo de long polling con salida limpia ante `stop_event`."""
        while stop_event is None or not stop_event.is_set():
            if on_tick is not None:
                on_tick()
            try:
                self.poll_once(handler)
            except TelegramApiError as exc:
                logger.error("Fallo en polling de Telegram: %s", sanitize_telegram_secrets(str(exc), self._bot_token))
                if stop_event is not None:
                    stop_event.wait(retry_sleep_sec)
                else:
                    threading.Event().wait(retry_sleep_sec)
