"""Cliente multimodal Gemini estrictamente Free-only para OCR de boletas en Fase 3."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
import json
import logging
import re
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import (
    ChatAiSettings,
    DEFAULT_FREE_NLQ_MODELS,
    DEFAULT_FREE_OCR_MODELS,
    ReceiptSettings,
    resolve_gemini_free_api_key,
)


logger = logging.getLogger(__name__)

OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
_API_KEY_PATTERN_RE = re.compile(r"AIza[0-9A-Za-z_-]{16,}")
_BEARER_PATTERN_RE = re.compile(r"Bearer\s+[A-Za-z0-9._-]+", flags=re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", flags=re.DOTALL | re.IGNORECASE)


class FreeOnlyPolicyError(ValueError):
    """Error cuando se intenta usar una configuración o clave paga en Fase 3."""


class FreeGeminiError(RuntimeError):
    """Error controlado al invocar Gemini Free API con secretos redactados."""

    def __init__(self, message: str, status_code: Optional[int] = None, body: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class FreeOcrUnavailableError(FreeGeminiError):
    """Error cuando todos los modelos Free están agotados, en cooldown o sin clave."""


class FreeChatUnavailableError(FreeGeminiError):
    """Error cuando ningún modelo Free está disponible para consultas NLQ."""


@dataclass(frozen=True)
class FreeOcrResult:
    """Resultado estructurado de una extracción OCR exitosa en cuota Free."""

    data: Dict[str, Any]
    model_used: str
    latency_sec: float = 0.0


@dataclass(frozen=True)
class FreeChatToolCall:
    """Llamada a herramienta solicitada por el modelo en *function calling*."""

    id: str
    name: str
    arguments_raw: str


@dataclass(frozen=True)
class FreeChatTurnResult:
    """Respuesta de una ronda de *chat completions* con soporte de *tool calling*."""

    content: Optional[str]
    tool_calls: List[FreeChatToolCall]
    model_used: str
    latency_sec: float = 0.0


def sanitize_gemini_secrets(text: str, api_key: Optional[str] = None) -> str:
    """Redacta la clave API de Gemini en logs, errores HTTP y excepciones."""
    cleaned = str(text or "")
    if api_key:
        cleaned = cleaned.replace(api_key, "[REDACTED]")
    cleaned = _BEARER_PATTERN_RE.sub("Bearer [REDACTED]", cleaned)
    return _API_KEY_PATTERN_RE.sub("[REDACTED_KEY]", cleaned)


def resolve_pacific_timezone() -> tzinfo:
    """Resuelve la zona horaria real `America/Los_Angeles` (respeta horario PST/PDT)."""
    try:
        return ZoneInfo("America/Los_Angeles")
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=-8), name="America/Los_Angeles")


_resolve_pacific_tz = resolve_pacific_timezone


def resolve_free_ocr_models(settings: ReceiptSettings) -> List[str]:
    """Construye la lista ordenada de modelos Free ignorando placeholders `CONFIGURABLE_*`."""
    models: List[str] = []
    candidates: List[str] = []
    if settings.modelo_ocr:
        candidates.append(str(settings.modelo_ocr))
    candidates.extend(str(m) for m in (settings.modelos_ocr_free or []))

    for raw in candidates:
        cleaned = raw.strip()
        if not cleaned or cleaned.upper().startswith("CONFIGURABLE_"):
            continue
        if cleaned not in models:
            models.append(cleaned)

    return models or list(DEFAULT_FREE_OCR_MODELS)


def detect_image_mime(image_bytes: bytes) -> str:
    """Detecta tipo MIME seguro de imagen a partir de magic bytes."""
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("Formato de imagen no soportado (solo JPEG, PNG o WEBP).")


def _parse_retry_delay_sec(body: str) -> Optional[float]:
    text = body or ""
    match = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', text, flags=re.IGNORECASE)
    if not match:
        match = re.search(r"Please retry in\s+(\d+(?:\.\d+)?)s", text, flags=re.IGNORECASE)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _is_daily_quota_error(body: str) -> bool:
    text = body or ""
    if re.search(
        r"(per\s+day|PerDay|GenerateRequestsPerDay|Please retry in\s+\d+h)",
        text,
        flags=re.IGNORECASE,
    ):
        return True
    delay_s = _parse_retry_delay_sec(text)
    return delay_s is not None and delay_s > 300.0


def _is_short_rpm_error(body: str, max_wait_sec: float = 30.0) -> Tuple[bool, Optional[float]]:
    if _is_daily_quota_error(body):
        return False, None
    retry_s = _parse_retry_delay_sec(body)
    if retry_s is not None:
        return (retry_s <= float(max_wait_sec)), retry_s
    if re.search(
        r"(per\s+minute|PerMinute|RequestsPerMinute|TokensPerMinute|\bRPM\b|\bTPM\b)",
        body or "",
        flags=re.IGNORECASE,
    ):
        return True, None
    return False, None


@dataclass
class FreeOnlyCircuitBreaker:
    """Circuit breaker en RAM para rotación multi-modelo Free con reset diario Pacífico."""

    pacific_tz: tzinfo = field(default_factory=_resolve_pacific_tz)
    now_pacific_fn: Optional[Callable[[], datetime]] = None
    monotonic_fn: Callable[[], float] = time.monotonic
    pacific_day: Optional[str] = None
    model_daily_exhausted: Dict[str, str] = field(default_factory=dict)
    model_cooldown_until: Dict[str, Tuple[float, str]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def _current_pacific_day(self, now_dt: Optional[datetime] = None) -> str:
        if now_dt is not None:
            aware = now_dt if now_dt.tzinfo is not None else now_dt.replace(tzinfo=self.pacific_tz)
            return aware.astimezone(self.pacific_tz).date().isoformat()
        if self.now_pacific_fn is not None:
            dt = self.now_pacific_fn()
            aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=self.pacific_tz)
            return aware.astimezone(self.pacific_tz).date().isoformat()
        return datetime.now(self.pacific_tz).date().isoformat()

    def _maybe_reset_daily_locked(self, now_dt: Optional[datetime] = None) -> None:
        today = self._current_pacific_day(now_dt)
        if self.pacific_day is None:
            self.pacific_day = today
            return
        if today != self.pacific_day:
            logger.info(
                "Reset diario de cuota Free detectado en America/Los_Angeles (%s -> %s).",
                self.pacific_day,
                today,
            )
            self.model_daily_exhausted.clear()
            self.pacific_day = today

    def reset(self) -> None:
        with self._lock:
            self.pacific_day = None
            self.model_daily_exhausted.clear()
            self.model_cooldown_until.clear()

    def can_try_model(self, model: str, now_dt: Optional[datetime] = None) -> Tuple[bool, str]:
        m = str(model or "").strip()
        cur = float(self.monotonic_fn())
        with self._lock:
            self._maybe_reset_daily_locked(now_dt)
            if m in self.model_daily_exhausted:
                return False, "cuota diaria RPD agotada"
            cd = self.model_cooldown_until.get(m)
            if cd is not None and cd[0] > cur:
                return False, f"cooldown activo ({cd[0] - cur:.0f}s)"
            return True, ""

    def mark_daily_exhausted(
        self,
        model: str,
        reason: str = "",
        now_dt: Optional[datetime] = None,
    ) -> None:
        m = str(model or "").strip()
        if not m:
            return
        with self._lock:
            self._maybe_reset_daily_locked(now_dt)
            self.model_daily_exhausted[m] = reason.strip() or "RPD agotado"

    def mark_cooldown(self, model: str, cooldown_sec: float, reason: str = "") -> None:
        m = str(model or "").strip()
        if not m:
            return
        until = float(self.monotonic_fn()) + max(0.0, float(cooldown_sec))
        with self._lock:
            self.model_cooldown_until[m] = (until, reason.strip() or "cooldown temporal")

    def are_all_exhausted(self, models: Sequence[str], now_dt: Optional[datetime] = None) -> bool:
        clean = [str(m).strip() for m in models if str(m).strip()]
        if not clean:
            return True
        with self._lock:
            self._maybe_reset_daily_locked(now_dt)
            return all(m in self.model_daily_exhausted for m in clean)


_DEFAULT_BREAKER = FreeOnlyCircuitBreaker()


def get_free_ocr_circuit_breaker() -> FreeOnlyCircuitBreaker:
    """Devuelve el circuit breaker compartido en RAM para OCR Free-only."""
    return _DEFAULT_BREAKER


def _strip_code_fences(text: str) -> str:
    cleaned = str(text or "").strip()
    match = _CODE_FENCE_RE.match(cleaned)
    return match.group(1).strip() if match else cleaned


def _build_ocr_payload(
    *,
    model: str,
    image_b64: str,
    mime_type: str,
    prompt: str,
    response_schema: Optional[Dict[str, Any]],
    use_strict_schema: bool,
) -> Dict[str, Any]:
    fmt: Dict[str, Any] = (
        {
            "type": "json_schema",
            "json_schema": {
                "name": "boleta_compra",
                "strict": True,
                "schema": response_schema,
            },
        }
        if (response_schema is not None and use_strict_schema)
        else {"type": "json_object"}
    )
    body: Dict[str, Any] = {
        "model": model,
        "response_format": fmt,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime_type};base64,{image_b64}"},
                    },
                ],
            }
        ],
    }
    if not model.lower().startswith("gemini-4"):
        body["temperature"] = 0.1
    if "lite" not in model.lower():
        body["reasoning_effort"] = "medium"
    return body


def _parse_json_completion(resp_json: Dict[str, Any]) -> Dict[str, Any]:
    choices = resp_json.get("choices") or []
    if not choices:
        raise FreeGeminiError("Gemini Free no devolvió 'choices' en la respuesta OCR.")
    raw_content = choices[0].get("message", {}).get("content", "")
    if isinstance(raw_content, list):
        text = "".join(part.get("text", "") for part in raw_content if isinstance(part, dict)).strip()
    else:
        text = str(raw_content or "").strip()
    if not text:
        raise FreeGeminiError("Gemini Free devolvió contenido vacío en la respuesta OCR.")
    cleaned = _strip_code_fences(text)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise FreeGeminiError(f"Gemini Free no devolvió JSON válido: {cleaned[:200]}") from exc
    if not isinstance(parsed, dict):
        raise FreeGeminiError("La respuesta JSON del OCR debe ser un objeto.")
    return parsed


def extract_receipt_ocr_free(
    *,
    image_bytes: bytes,
    prompt: str,
    settings: ReceiptSettings,
    response_schema: Optional[Dict[str, Any]] = None,
    breaker: Optional[FreeOnlyCircuitBreaker] = None,
    opener: Optional[Callable[..., Any]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    timeout_sec: int = 90,
    cooldown_sec: float = 150.0,
    rpm_max_retries: int = 1,
    rpm_max_wait_sec: float = 30.0,
    now_dt: Optional[datetime] = None,
) -> FreeOcrResult:
    """Extrae datos de una boleta usando estrictamente cuota Free y rotación multi-modelo."""
    if not settings.solo_free:
        raise FreeOnlyPolicyError("Fase 3 OCR solo permite modo solo_free=True.")
    env_name = str(settings.api_key_env or "").strip().upper()
    if env_name == "GEMINI_PAID_KEY_V2" or "PAID" in env_name:
        raise FreeOnlyPolicyError(
            f"Se bloqueó el uso de la variable paga '{settings.api_key_env}' en Fase 3 OCR."
        )

    try:
        api_key = resolve_gemini_free_api_key(settings)
    except ValueError as exc:
        raise FreeOnlyPolicyError(str(exc)) from exc
    except RuntimeError as exc:
        raise FreeOcrUnavailableError(str(exc)) from exc

    mime_type = detect_image_mime(image_bytes)
    image_b64 = base64.b64encode(image_bytes).decode("ascii")
    models = resolve_free_ocr_models(settings)
    cb = breaker if breaker is not None else _DEFAULT_BREAKER
    http_open = opener or urllib.request.urlopen

    if cb.are_all_exhausted(models, now_dt=now_dt):
        raise FreeOcrUnavailableError(
            "Cuota diaria Free (RPD) agotada en todos los modelos configurados."
        )

    url = f"{OPENAI_BASE_URL}/chat/completions"
    last_reason = "sin modelos Free disponibles"

    for model in models:
        can_try, skip_reason = cb.can_try_model(model, now_dt=now_dt)
        if not can_try:
            logger.info("Omitiendo modelo Free %s (%s).", model, skip_reason)
            last_reason = f"{model}: {skip_reason}"
            continue

        use_strict = response_schema is not None
        rpm_attempts = 0

        while True:
            payload = _build_ocr_payload(
                model=model,
                image_b64=image_b64,
                mime_type=mime_type,
                prompt=prompt,
                response_schema=response_schema,
                use_strict_schema=use_strict,
            )
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            t0 = time.monotonic()
            try:
                with http_open(req, timeout=timeout_sec) as resp:
                    raw = resp.read()
                latency = round(time.monotonic() - t0, 2)
                resp_json = json.loads(raw.decode("utf-8"))
                parsed = _parse_json_completion(resp_json)
                return FreeOcrResult(data=parsed, model_used=model, latency_sec=latency)
            except urllib.error.HTTPError as exc:
                body = ""
                try:
                    body = exc.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                safe_body = sanitize_gemini_secrets(body[:500], api_key)
                status = int(exc.code)

                if use_strict and status == 400 and (
                    "response_format" in safe_body
                    or "json_schema" in safe_body
                    or "schema" in safe_body.lower()
                ):
                    use_strict = False
                    continue

                if status == 429 and _is_daily_quota_error(body):
                    cb.mark_daily_exhausted(model, reason="HTTP 429 RPD", now_dt=now_dt)
                    last_reason = f"{model}: HTTP 429 cuota diaria agotada"
                    logger.warning("Cuota diaria agotada (HTTP 429) en %s; rotando modelo Free.", model)
                    break

                if status == 429:
                    is_short, retry_s = _is_short_rpm_error(body, max_wait_sec=rpm_max_wait_sec)
                    if is_short and rpm_attempts < rpm_max_retries:
                        wait_s = min(rpm_max_wait_sec, (retry_s + 1.0) if retry_s is not None else 5.0)
                        rpm_attempts += 1
                        logger.warning(
                            "Límite RPM transitorio (HTTP 429) en %s; esperando %.1fs.",
                            model,
                            wait_s,
                        )
                        sleep_fn(wait_s)
                        continue
                    cb.mark_cooldown(model, cooldown_sec, reason="HTTP 429 RPM")
                    last_reason = f"{model}: HTTP 429 RPM persistente"
                    logger.warning("HTTP 429 persistente en %s; rotando modelo Free.", model)
                    break

                if status in (503, 504):
                    cb.mark_cooldown(model, cooldown_sec, reason=f"HTTP {status}")
                    last_reason = f"{model}: HTTP {status}"
                    logger.warning("Alta demanda (HTTP %s) en %s; rotando modelo Free.", status, model)
                    break

                last_reason = f"{model}: HTTP {status} ({safe_body[:160]})"
                logger.warning("Error HTTP %s en %s: %s", status, model, safe_body[:160])
                break
            except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
                safe_err = sanitize_gemini_secrets(str(exc), api_key)
                cb.mark_cooldown(model, cooldown_sec, reason="timeout/red")
                last_reason = f"{model}: error de red/timeout ({safe_err[:120]})"
                logger.warning("Error de red/timeout en %s: %s", model, safe_err[:120])
                break
            except FreeGeminiError as exc:
                safe_err = sanitize_gemini_secrets(str(exc), api_key)
                last_reason = f"{model}: {safe_err[:160]}"
                logger.warning("Respuesta inválida en %s: %s", model, safe_err[:160])
                break

    raise FreeOcrUnavailableError(
        sanitize_gemini_secrets(
            f"OCR Free no disponible en ninguno de los modelos ({last_reason}).",
            api_key,
        )
    )


def resolve_free_nlq_models(settings: ChatAiSettings) -> List[str]:
    """Construye la lista ordenada de modelos Free para NLQ ignorando `CONFIGURABLE_*`."""
    models: List[str] = []
    candidates: List[str] = []
    if settings.modelo_consultas:
        candidates.append(str(settings.modelo_consultas))
    candidates.extend(str(m) for m in (settings.modelos_nlq_free or []))

    for raw in candidates:
        cleaned = raw.strip()
        if not cleaned or cleaned.upper().startswith("CONFIGURABLE_"):
            continue
        if cleaned not in models:
            models.append(cleaned)

    return models or list(DEFAULT_FREE_NLQ_MODELS)


def _build_chat_tools_payload(
    *,
    model: str,
    messages: Sequence[Dict[str, Any]],
    tools: Optional[Sequence[Dict[str, Any]]],
    use_reasoning: bool,
) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "model": model,
        "messages": list(messages),
    }
    if tools:
        body["tools"] = list(tools)
        body["tool_choice"] = "auto"
    if not model.lower().startswith("gemini-4"):
        body["temperature"] = 0.1
    if use_reasoning and "lite" not in model.lower():
        body["reasoning_effort"] = "low"
    return body


def _parse_chat_turn_response(resp_json: Dict[str, Any], *, model: str, latency: float) -> FreeChatTurnResult:
    choices = resp_json.get("choices") or []
    if not choices:
        raise FreeGeminiError("Gemini Free no devolvió 'choices' en la respuesta de chat.")
    message = choices[0].get("message") or {}
    if not isinstance(message, dict):
        raise FreeGeminiError("Formato inválido en 'message' de Gemini Free.")

    raw_content = message.get("content")
    content: Optional[str]
    if isinstance(raw_content, list):
        joined = "".join(part.get("text", "") for part in raw_content if isinstance(part, dict)).strip()
        content = joined or None
    elif raw_content is not None:
        cleaned = str(raw_content).strip()
        content = cleaned or None
    else:
        content = None

    tool_calls: List[FreeChatToolCall] = []
    raw_calls = message.get("tool_calls") or []
    if isinstance(raw_calls, list):
        for idx, tc in enumerate(raw_calls):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            if not isinstance(fn, dict):
                continue
            name = str(fn.get("name") or "").strip()
            if not name:
                continue
            raw_args = fn.get("arguments")
            if isinstance(raw_args, dict):
                args_str = json.dumps(raw_args, ensure_ascii=False)
            else:
                args_str = str(raw_args if raw_args is not None else "{}")
            call_id = str(tc.get("id") or f"call_{idx}").strip() or f"call_{idx}"
            tool_calls.append(FreeChatToolCall(id=call_id, name=name, arguments_raw=args_str))

    return FreeChatTurnResult(
        content=content,
        tool_calls=tool_calls,
        model_used=model,
        latency_sec=latency,
    )


def call_chat_tools_free(
    *,
    messages: Sequence[Dict[str, Any]],
    settings: ChatAiSettings,
    tools: Optional[Sequence[Dict[str, Any]]] = None,
    breaker: Optional[FreeOnlyCircuitBreaker] = None,
    opener: Optional[Callable[..., Any]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    timeout_sec: int = 60,
    cooldown_sec: float = 150.0,
    rpm_max_retries: int = 1,
    rpm_max_wait_sec: float = 20.0,
    now_dt: Optional[datetime] = None,
) -> FreeChatTurnResult:
    """Ejecuta una ronda de *function calling* en Gemini estrictamente con cuota Free."""
    if not settings.solo_free:
        raise FreeOnlyPolicyError("Fase 3 NLQ solo permite modo solo_free=True.")
    env_name = str(settings.api_key_env or "").strip().upper()
    if env_name == "GEMINI_PAID_KEY_V2" or "PAID" in env_name:
        raise FreeOnlyPolicyError(
            f"Se bloqueó el uso de la variable paga '{settings.api_key_env}' en Fase 3 NLQ."
        )

    try:
        api_key = resolve_gemini_free_api_key(settings)
    except ValueError as exc:
        raise FreeOnlyPolicyError(str(exc)) from exc
    except RuntimeError as exc:
        raise FreeChatUnavailableError(str(exc)) from exc

    models = resolve_free_nlq_models(settings)
    cb = breaker if breaker is not None else _DEFAULT_BREAKER
    http_open = opener or urllib.request.urlopen

    if cb.are_all_exhausted(models, now_dt=now_dt):
        raise FreeChatUnavailableError(
            "Cuota diaria Free (RPD) agotada en todos los modelos configurados para NLQ."
        )

    url = f"{OPENAI_BASE_URL}/chat/completions"
    last_reason = "sin modelos Free disponibles"

    for model in models:
        can_try, skip_reason = cb.can_try_model(model, now_dt=now_dt)
        if not can_try:
            logger.info("Omitiendo modelo Free NLQ %s (%s).", model, skip_reason)
            last_reason = f"{model}: {skip_reason}"
            continue

        use_reasoning = "lite" not in model.lower()
        rpm_attempts = 0

        while True:
            payload = _build_chat_tools_payload(
                model=model,
                messages=messages,
                tools=tools,
                use_reasoning=use_reasoning,
            )
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            t0 = time.monotonic()
            try:
                with http_open(req, timeout=timeout_sec) as resp:
                    raw = resp.read()
                latency = round(time.monotonic() - t0, 2)
                resp_json = json.loads(raw.decode("utf-8"))
                return _parse_chat_turn_response(resp_json, model=model, latency=latency)
            except urllib.error.HTTPError as exc:
                body = ""
                try:
                    body = exc.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                safe_body = sanitize_gemini_secrets(body[:500], api_key)
                status = int(exc.code)

                if status == 400:
                    lower_body = safe_body.lower()
                    if use_reasoning and "reasoning_effort" in lower_body:
                        logger.warning(
                            "HTTP 400 por reasoning_effort en %s; reintentando sin reasoning_effort.",
                            model,
                        )
                        use_reasoning = False
                        continue
                    last_reason = f"{model}: HTTP 400 ({safe_body[:160]})"
                    logger.warning(
                        "HTTP 400 en %s (tools/parámetros no soportados); rotando modelo Free: %s",
                        model,
                        safe_body[:160],
                    )
                    break

                if status == 429 and _is_daily_quota_error(body):
                    cb.mark_daily_exhausted(model, reason="HTTP 429 RPD", now_dt=now_dt)
                    last_reason = f"{model}: HTTP 429 cuota diaria agotada"
                    logger.warning("Cuota diaria agotada (HTTP 429) en %s; rotando modelo Free.", model)
                    break

                if status == 429:
                    is_short, retry_s = _is_short_rpm_error(body, max_wait_sec=rpm_max_wait_sec)
                    if is_short and rpm_attempts < rpm_max_retries:
                        wait_s = min(rpm_max_wait_sec, (retry_s + 1.0) if retry_s is not None else 5.0)
                        rpm_attempts += 1
                        logger.warning(
                            "Límite RPM transitorio (HTTP 429) en %s; esperando %.1fs.",
                            model,
                            wait_s,
                        )
                        sleep_fn(wait_s)
                        continue
                    cb.mark_cooldown(model, cooldown_sec, reason="HTTP 429 RPM")
                    last_reason = f"{model}: HTTP 429 RPM persistente"
                    logger.warning("HTTP 429 persistente en %s; rotando modelo Free.", model)
                    break

                if status in (503, 504):
                    cb.mark_cooldown(model, cooldown_sec, reason=f"HTTP {status}")
                    last_reason = f"{model}: HTTP {status}"
                    logger.warning("Alta demanda (HTTP %s) en %s; rotando modelo Free.", status, model)
                    break

                last_reason = f"{model}: HTTP {status} ({safe_body[:160]})"
                logger.warning("Error HTTP %s en %s: %s", status, model, safe_body[:160])
                break
            except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
                safe_err = sanitize_gemini_secrets(str(exc), api_key)
                cb.mark_cooldown(model, cooldown_sec, reason="timeout/red")
                last_reason = f"{model}: error de red/timeout ({safe_err[:120]})"
                logger.warning("Error de red/timeout en %s: %s", model, safe_err[:120])
                break
            except FreeGeminiError as exc:
                safe_err = sanitize_gemini_secrets(str(exc), api_key)
                last_reason = f"{model}: {safe_err[:160]}"
                logger.warning("Respuesta inválida en %s: %s", model, safe_err[:160])
                break

    raise FreeChatUnavailableError(
        sanitize_gemini_secrets(
            f"Consultas IA Free no disponibles en ninguno de los modelos ({last_reason}).",
            api_key,
        )
    )
