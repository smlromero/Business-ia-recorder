"""Cliente REST ligero para Gemini vía endpoint OpenAI-compatible (`/v1beta/openai/`)."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
import json
import os
from pathlib import Path
import re
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.error
import urllib.request
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .quota_tracker import FreeTierPacer, QuotaTelemetryLogger


OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
GEMINI_API_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_UPLOAD_BASE_URL = "https://generativelanguage.googleapis.com/upload/v1beta"


def _resolve_pacific_tz() -> tzinfo:
    """Resuelve `America/Los_Angeles` respetando PST/PDT con fallback UTC-8."""
    try:
        return ZoneInfo("America/Los_Angeles")
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=-8), name="America/Los_Angeles")


def _default_pacific_now() -> datetime:
    return datetime.now(_resolve_pacific_tz())


class GeminiClientError(RuntimeError):
    """Error controlado al comunicarse con Gemini API."""

    def __init__(self, message: str, status_code: Optional[int] = None, body: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class FreeQuotaExhaustedError(RuntimeError):
    """Error explícito cuando la cuota diaria Free (RPD) está agotada y Paid está deshabilitado."""


@dataclass
class GeminiCallResult:
    data: Dict[str, Any]
    model_used: str
    tier_used: str
    key_source: str
    usage: Dict[str, int] = field(default_factory=dict)
    latency_sec: float = 0.0


@dataclass
class FreeTierCircuitBreaker:
    """Memoria en RAM por corrida para coordinar el fallback Free -> Paid sin tocar disco."""

    daily_exhausted: bool = False
    cooldown_until: float = 0.0
    last_reason: str = ""
    model_daily_exhausted: Dict[str, str] = field(default_factory=dict)
    model_cooldown_until: Dict[str, Tuple[float, str]] = field(default_factory=dict)
    free_calls_attempted: int = 0
    free_calls_succeeded: int = 0
    paid_calls_succeeded: int = 0
    free_rpm_waits: int = 0
    free_503_fallbacks: int = 0
    free_rpd_exhausted_at_call: Optional[int] = None
    pacific_day: Optional[str] = None
    now_fn: Optional[Callable[[], datetime]] = None
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def _current_pacific_day(self, now_dt: Optional[datetime] = None) -> str:
        pacific_tz = _resolve_pacific_tz()
        if now_dt is not None:
            aware = now_dt if now_dt.tzinfo is not None else now_dt.replace(tzinfo=pacific_tz)
            return aware.astimezone(pacific_tz).date().isoformat()
        raw = self.now_fn() if self.now_fn is not None else _default_pacific_now()
        aware = raw if raw.tzinfo is not None else raw.replace(tzinfo=pacific_tz)
        return aware.astimezone(pacific_tz).date().isoformat()

    def _maybe_reset_pacific_day_locked(self, now_dt: Optional[datetime] = None) -> bool:
        today = self._current_pacific_day(now_dt)
        if self.pacific_day is None:
            self.pacific_day = today
            return False
        if today != self.pacific_day:
            prev = self.pacific_day
            self.daily_exhausted = False
            self.model_daily_exhausted.clear()
            self.free_rpd_exhausted_at_call = None
            self.pacific_day = today
            print(
                f"    [Circuit Breaker] Cambio de fecha en America/Los_Angeles "
                f"({prev} -> {today}): modelos Free desbloqueados automáticamente."
            )
            return True
        return False

    def reset(self) -> None:
        with self._lock:
            self.daily_exhausted = False
            self.cooldown_until = 0.0
            self.last_reason = ""
            self.model_daily_exhausted.clear()
            self.model_cooldown_until.clear()
            self.free_calls_attempted = 0
            self.free_calls_succeeded = 0
            self.paid_calls_succeeded = 0
            self.free_rpm_waits = 0
            self.free_503_fallbacks = 0
            self.free_rpd_exhausted_at_call = None
            self.pacific_day = None

    def is_model_exhausted(self, model: str, now_dt: Optional[datetime] = None) -> bool:
        m = (model or "").strip()
        with self._lock:
            self._maybe_reset_pacific_day_locked(now_dt)
            if m and m in self.model_daily_exhausted:
                return True
            return bool(self.daily_exhausted and not self.model_daily_exhausted)

    def are_all_models_exhausted(
        self,
        models: Optional[List[str]] = None,
        now_dt: Optional[datetime] = None,
    ) -> bool:
        clean = [str(m).strip() for m in (models or []) if str(m or "").strip()]
        with self._lock:
            self._maybe_reset_pacific_day_locked(now_dt)
            if not clean:
                return bool(self.daily_exhausted)
            if self.daily_exhausted and not self.model_daily_exhausted:
                return True
            return all(m in self.model_daily_exhausted for m in clean)

    def cooldown_remaining(self, model: Optional[str] = None, now: Optional[float] = None) -> float:
        cur = time.monotonic() if now is None else float(now)
        m = (model or "").strip()
        with self._lock:
            if m and m in self.model_cooldown_until:
                return max(0.0, self.model_cooldown_until[m][0] - cur)
            return max(0.0, self.cooldown_until - cur)

    def can_try_free(
        self,
        now: Optional[float] = None,
        model: Optional[str] = None,
        now_dt: Optional[datetime] = None,
    ) -> Tuple[bool, str]:
        cur = time.monotonic() if now is None else float(now)
        m = (model or "").strip()
        with self._lock:
            self._maybe_reset_pacific_day_locked(now_dt)
            if m and m in self.model_daily_exhausted:
                return False, f"cuota diaria Free agotada para {m}"
            if self.daily_exhausted and (not m or not self.model_daily_exhausted):
                return False, "cuota diaria Free agotada en esta corrida"
            cd = self.model_cooldown_until.get(m) if m else None
            until, rsn = cd if cd is not None else (self.cooldown_until, self.last_reason)
            if until > cur:
                rem = max(1.0, until - cur)
                return False, f"cooldown Free activo ({rem:.0f}s restantes{': ' + rsn if rsn else ''})"
            return True, ""

    def mark_daily_exhausted(
        self,
        reason: str = "",
        model: Optional[str] = None,
        mark_global: bool = True,
        now_dt: Optional[datetime] = None,
    ) -> None:
        m, r = (model or "").strip(), reason.strip()
        with self._lock:
            self._maybe_reset_pacific_day_locked(now_dt)
            if m:
                self.model_daily_exhausted[m] = r
            if mark_global or not m:
                self.daily_exhausted = True
            self.last_reason = r
            if self.free_rpd_exhausted_at_call is None:
                self.free_rpd_exhausted_at_call = self.free_calls_succeeded

    def mark_cooldown(
        self,
        cooldown_sec: float,
        reason: str = "",
        now: Optional[float] = None,
        model: Optional[str] = None,
    ) -> None:
        until = (time.monotonic() if now is None else float(now)) + max(0.0, float(cooldown_sec))
        m, r = (model or "").strip(), reason.strip()
        with self._lock:
            if m:
                pu, pr = self.model_cooldown_until.get(m, (0.0, ""))
                self.model_cooldown_until[m] = (max(pu, until), r or pr)
            else:
                self.cooldown_until = max(self.cooldown_until, until)
            if r:
                self.last_reason = r

    def record_free_attempt(self) -> None:
        with self._lock:
            self.free_calls_attempted += 1

    def record_free_success(self) -> None:
        with self._lock:
            self.free_calls_succeeded += 1

    def record_paid_success(self) -> None:
        with self._lock:
            self.paid_calls_succeeded += 1

    def record_rpm_wait(self) -> None:
        with self._lock:
            self.free_rpm_waits += 1

    def record_503_fallback(self) -> None:
        with self._lock:
            self.free_503_fallbacks += 1

    def summary(self, now: Optional[float] = None, now_dt: Optional[datetime] = None) -> Dict[str, Any]:
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            self._maybe_reset_pacific_day_locked(now_dt)
            rem = max(0.0, self.cooldown_until - current) if not self.daily_exhausted else 0.0
            return {
                "daily_exhausted": self.daily_exhausted,
                "cooldown_remaining_sec": round(rem, 1),
                "last_reason": self.last_reason,
                "free_calls_attempted": self.free_calls_attempted,
                "free_calls_succeeded": self.free_calls_succeeded,
                "paid_calls_succeeded": self.paid_calls_succeeded,
                "free_rpm_waits": self.free_rpm_waits,
                "free_503_fallbacks": self.free_503_fallbacks,
                "free_rpd_exhausted_at_call": self.free_rpd_exhausted_at_call,
                "pacific_day": self.pacific_day,
            }


_FREE_CIRCUIT_BREAKER = FreeTierCircuitBreaker()


def get_free_circuit_breaker() -> FreeTierCircuitBreaker:
    return _FREE_CIRCUIT_BREAKER


def reset_free_circuit_breaker() -> None:
    _FREE_CIRCUIT_BREAKER.reset()


def resolve_api_keys(explicit_key: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    """Devuelve `(free_key, paid_key)` leyendo entorno (`GEMINI_FREE_API_KEY` = Free, `GEMINI_PAID_KEY_V2` = Paid)."""
    if explicit_key is not None and explicit_key.strip():
        return explicit_key.strip(), None
    free_key = os.environ.get("GEMINI_FREE_API_KEY", "").strip() or None
    paid_key = os.environ.get("GEMINI_PAID_KEY_V2", "").strip() or None
    return free_key, paid_key


def get_api_key(explicit_key: Optional[str] = None) -> str:
    free_key, paid_key = resolve_api_keys(explicit_key)
    key = free_key or paid_key
    if key:
        return key
    raise GeminiClientError(
        "Falta la variable de entorno GEMINI_FREE_API_KEY (Free) o GEMINI_PAID_KEY_V2 (Paid). "
        "Guárdala antes de ejecutar el análisis con IA."
    )


def _http_request_raw(
    method: str,
    url: str,
    api_key: str,
    data: Optional[bytes] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 180,
) -> bytes:
    req_headers = {"Authorization": f"Bearer {api_key}"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        raise GeminiClientError(
            f"Error HTTP {exc.code} de Gemini API: {body[:1200]}",
            status_code=exc.code,
            body=body,
        ) from exc
    except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
        reason = getattr(exc, "reason", str(exc))
        raise GeminiClientError(f"Error de red/timeout conectando con Gemini API: {reason}") from exc


def _http_json(
    method: str,
    url: str,
    api_key: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: int = 180,
) -> Dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else None
    raw_bytes = _http_request_raw(method, url, api_key, data=data, headers=headers, timeout=timeout)
    raw = raw_bytes.decode("utf-8")
    return json.loads(raw) if raw else {}


def _http_gemini_native_raw(
    method: str,
    url: str,
    api_key: str,
    data: Optional[bytes] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 300,
) -> bytes:
    """Ejecuta una llamada HTTP nativa de Gemini autenticada con `x-goog-api-key`."""
    req_headers = {"x-goog-api-key": api_key}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        raise GeminiClientError(
            f"Error HTTP {exc.code} de Gemini API: {body[:1200]}",
            status_code=exc.code,
            body=body,
        ) from exc
    except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
        reason = getattr(exc, "reason", str(exc))
        raise GeminiClientError(f"Error de red/timeout conectando con Gemini API: {reason}") from exc


def _http_gemini_native_json(
    method: str,
    url: str,
    api_key: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: int = 300,
) -> Dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else None
    raw_bytes = _http_gemini_native_raw(method, url, api_key, data=data, headers=headers, timeout=timeout)
    raw = raw_bytes.decode("utf-8")
    return json.loads(raw) if raw else {}


def _http_multipart_file(
    url: str,
    api_key: str,
    file_path: Path,
    purpose: str = "batch",
    timeout: int = 180,
    mime_type: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    use_goog_api_key: bool = False,
) -> Dict[str, Any]:
    boundary = f"----AntigravityBoundary{uuid.uuid4().hex}"
    file_bytes = file_path.read_bytes()
    if metadata is not None or use_goog_api_key:
        meta_json = json.dumps(metadata or {"file": {"display_name": file_path.name}}).encode("utf-8")
        content_type = mime_type or "application/octet-stream"
        parts = [
            (
                f"--{boundary}\r\n"
                f"Content-Type: application/json; charset=UTF-8\r\n\r\n"
            ).encode("utf-8"),
            meta_json,
            (
                f"\r\n--{boundary}\r\n"
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode("utf-8"),
            file_bytes,
            f"\r\n--{boundary}--\r\n".encode("utf-8"),
        ]
        body = b"".join(parts)
        headers = {
            "X-Goog-Upload-Protocol": "multipart",
            "Content-Type": f"multipart/related; boundary={boundary}",
        }
        raw_bytes = _http_gemini_native_raw("POST", url, api_key, data=body, headers=headers, timeout=timeout)
        raw = raw_bytes.decode("utf-8")
        return json.loads(raw) if raw else {}

    content_type = mime_type or "application/jsonl"
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"purpose\"\r\n\r\n{purpose}\r\n".encode("utf-8"),
        (
            f"--{boundary}\r\n"
            f"Content-Disposition: form-data; name=\"file\"; filename=\"{file_path.name}\"\r\n"
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8"),
        file_bytes,
        f"\r\n--{boundary}--\r\n".encode("utf-8"),
    ]
    body = b"".join(parts)
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    raw_bytes = _http_request_raw("POST", url, api_key, data=body, headers=headers, timeout=timeout)
    raw = raw_bytes.decode("utf-8")
    return json.loads(raw) if raw else {}


def _normalize_gemini_file_name(file_name: str) -> str:
    cleaned = str(file_name or "").strip().lstrip("/")
    if cleaned and not cleaned.startswith("files/"):
        return f"files/{cleaned}"
    return cleaned


def upload_gemini_file(
    file_path: str | Path,
    mime_type: str,
    api_key: str,
    display_name: Optional[str] = None,
    timeout: int = 300,
) -> Dict[str, Any]:
    """Sube un archivo multimedia (MP3/MP4) a Gemini Files API (`/upload/v1beta/files`)."""
    p = Path(file_path)
    if not p.is_file() or p.stat().st_size <= 0:
        raise GeminiClientError(f"Archivo multimedia inválido o vacío para Files API: {p}")
    url = f"{GEMINI_UPLOAD_BASE_URL}/files?uploadType=multipart"
    resp = _http_multipart_file(
        url=url,
        api_key=api_key,
        file_path=p,
        timeout=timeout,
        mime_type=mime_type,
        metadata={"file": {"display_name": display_name or p.name}},
        use_goog_api_key=True,
    )
    meta = resp.get("file") if isinstance(resp.get("file"), dict) else resp
    if not isinstance(meta, dict) or not str(meta.get("name") or "").strip():
        raise GeminiClientError(f"Respuesta inválida subiendo archivo a Gemini Files API: {resp}")
    return meta


def wait_for_gemini_file_active(
    file_meta: Dict[str, Any],
    api_key: str,
    poll_interval_sec: float = 2.0,
    max_wait_sec: float = 180.0,
    timeout: int = 60,
) -> Dict[str, Any]:
    """Espera haciendo polling hasta que el archivo en Gemini Files API esté `ACTIVE`."""
    cur = dict(file_meta or {})
    file_name = _normalize_gemini_file_name(str(cur.get("name") or ""))
    if not file_name:
        raise GeminiClientError(f"Falta 'name' en metadatos de Gemini Files API: {file_meta}")

    deadline = time.monotonic() + max(1.0, float(max_wait_sec))
    while True:
        state = str(cur.get("state") or "").strip().upper()
        if state == "ACTIVE":
            if not str(cur.get("uri") or "").strip():
                cur["uri"] = f"{GEMINI_API_BASE_URL}/{file_name}"
            return cur
        if state == "FAILED":
            err = cur.get("error") or cur
            raise GeminiClientError(f"Gemini Files API falló procesando {file_name}: {err}")
        if time.monotonic() >= deadline:
            raise GeminiClientError(
                f"Timeout esperando estado ACTIVE en Gemini Files API para {file_name} (estado={state or 'DESCONOCIDO'})."
            )
        time.sleep(max(0.1, float(poll_interval_sec)))
        resp = _http_gemini_native_json("GET", f"{GEMINI_API_BASE_URL}/{file_name}", api_key, timeout=timeout)
        cur = resp.get("file") if isinstance(resp.get("file"), dict) else resp


def delete_gemini_file(file_name: str, api_key: str, timeout: int = 60) -> bool:
    """Elimina un archivo remoto de Gemini Files API sin lanzar excepción si falla."""
    normalized = _normalize_gemini_file_name(file_name)
    if not normalized:
        return False
    try:
        _http_gemini_native_json("DELETE", f"{GEMINI_API_BASE_URL}/{normalized}", api_key, timeout=timeout)
        return True
    except Exception as exc:
        print(f"    [Files API] Aviso: no se pudo eliminar {normalized} en cleanup: {exc}")
        return False


def _to_gemini_response_schema(schema: Dict[str, Any]) -> Dict[str, Any]:
    """Convierte JSON Schema estándar al formato OpenAPI/Schema de `generateContent`."""
    if not isinstance(schema, dict):
        return schema
    out: Dict[str, Any] = {}
    raw_type = schema.get("type")
    if isinstance(raw_type, list):
        non_null = [str(t).upper() for t in raw_type if str(t).lower() != "null"]
        if non_null:
            out["type"] = non_null[0]
        if any(str(t).lower() == "null" for t in raw_type):
            out["nullable"] = True
    elif isinstance(raw_type, str):
        out["type"] = raw_type.upper()

    if "nullable" in schema:
        out["nullable"] = bool(schema["nullable"])
    if "enum" in schema and isinstance(schema["enum"], list):
        out["enum"] = list(schema["enum"])
    if "required" in schema and isinstance(schema["required"], list):
        out["required"] = list(schema["required"])
    if "properties" in schema and isinstance(schema["properties"], dict):
        out["properties"] = {
            k: _to_gemini_response_schema(v) for k, v in schema["properties"].items()
        }
    if "items" in schema and isinstance(schema["items"], dict):
        out["items"] = _to_gemini_response_schema(schema["items"])
    return out


def build_generate_content_payload(
    model: str,
    file_uri: str,
    mime_type: str,
    user_prompt: str,
    system_prompt: Optional[str] = None,
    response_schema: Optional[Dict[str, Any]] = None,
    reasoning_effort: str = "high",
    video_fps: Optional[float] = None,
    use_strict_schema: bool = True,
    use_thinking: bool = True,
    use_video_metadata: bool = True,
    use_media_processing: bool = True,
) -> Dict[str, Any]:
    """Construye payload nativo para `generateContent` usando `file_data` de Files API."""
    model_clean = (model or "gemini-3.6-flash").strip()
    file_part: Dict[str, Any] = {
        "file_data": {
            "file_uri": file_uri,
            "mime_type": mime_type,
        }
    }
    if mime_type.startswith("video/"):
        if use_media_processing:
            file_part["mediaProcessing"] = "STATIC"
        if video_fps is not None and use_video_metadata:
            file_part["videoMetadata"] = {"fps": float(video_fps)}

    gen_cfg: Dict[str, Any] = {"responseMimeType": "application/json"}
    if response_schema is not None and use_strict_schema:
        gen_cfg["responseSchema"] = _to_gemini_response_schema(response_schema)
    if not model_clean.lower().startswith("gemini-4"):
        gen_cfg["temperature"] = 0.1
    effort = (reasoning_effort or "").strip().lower()
    if use_thinking and effort and "lite" not in model_clean.lower():
        level_map = {
            "low": "LOW",
            "medium": "MEDIUM",
            "high": "HIGH",
            "xhigh": "HIGH",
        }
        if effort in level_map:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": level_map[effort]}

    body: Dict[str, Any] = {
        "contents": [
            {
                "role": "user",
                "parts": [file_part, {"text": user_prompt}],
            }
        ],
        "generationConfig": gen_cfg,
    }
    if system_prompt and system_prompt.strip():
        body["systemInstruction"] = {"parts": [{"text": system_prompt.strip()}]}
    return body


def _extract_generate_content_usage(resp_json: Dict[str, Any]) -> Dict[str, int]:
    meta = resp_json.get("usageMetadata") or {}
    prompt_t = int(meta.get("promptTokenCount", 0) or 0)
    cached_t = int(meta.get("cachedContentTokenCount", 0) or 0)
    comp_t = int(meta.get("candidatesTokenCount", 0) or 0)
    think_t = int(meta.get("thoughtsTokenCount", 0) or 0)
    total_t = int(meta.get("totalTokenCount", 0) or (prompt_t + comp_t + think_t))
    return {
        "prompt_tokens": prompt_t,
        "promptTokenCount": prompt_t,
        "cached_tokens": cached_t,
        "completion_tokens": comp_t,
        "reasoning_tokens": think_t,
        "total_tokens": total_t,
    }


def _parse_generate_content_json_response(resp_json: Dict[str, Any]) -> Dict[str, Any]:
    candidates = resp_json.get("candidates") or []
    if not candidates:
        raise GeminiClientError(f"Gemini generateContent no devolvió candidates: {resp_json}")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text_chunks = [
        str(p.get("text", ""))
        for p in parts
        if isinstance(p, dict) and not p.get("thought") and p.get("text") is not None
    ]
    text = "".join(text_chunks).strip()
    if not text:
        raise GeminiClientError(f"Respuesta vacía de Gemini generateContent: {resp_json}")
    cleaned = _strip_code_fences(text)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise GeminiClientError(f"Gemini generateContent no devolvió JSON válido: {cleaned[:300]}") from exc
    if not isinstance(parsed, dict):
        raise GeminiClientError(f"Se esperaba objeto JSON con 'eventos': {cleaned[:300]}")
    return parsed


def validate_api_key(api_key: Optional[str] = None) -> None:
    """Comprueba rápidamente que al menos una clave configurada sea aceptada por `/v1beta/openai/models`."""
    key = get_api_key(api_key)
    try:
        _http_json("GET", f"{OPENAI_BASE_URL}/models", key, timeout=25)
    except GeminiClientError as exc:
        msg = str(exc)
        if exc.status_code in (400, 401, 403) or "API_KEY_INVALID" in msg:
            raise GeminiClientError(
                "La clave GEMINI_FREE_API_KEY configurada fue rechazada por Gemini API. "
                "Verifica que esté activa en Google AI Studio y sin espacios."
            ) from exc
        raise


def _strip_code_fences(text: str) -> str:
    cleaned = text.strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", cleaned, flags=re.DOTALL | re.IGNORECASE)
    return m.group(1).strip() if m else cleaned


def _extract_usage(resp_json: Dict[str, Any]) -> Dict[str, int]:
    usage = resp_json.get("usage") or {}
    prompt_t = int(usage.get("prompt_tokens", 0) or 0)
    comp_t = int(usage.get("completion_tokens", 0) or 0)
    total_t = int(usage.get("total_tokens", 0) or (prompt_t + comp_t))
    p_details = usage.get("prompt_tokens_details") or {}
    c_details = usage.get("completion_tokens_details") or {}
    cached_t = int(p_details.get("cached_tokens", 0) or 0)
    reasoning_t = int(c_details.get("reasoning_tokens", 0) or 0)
    if reasoning_t == 0 and total_t > (prompt_t + comp_t):
        reasoning_t = max(0, total_t - prompt_t - comp_t)
    return {
        "prompt_tokens": prompt_t,
        "promptTokenCount": prompt_t,
        "cached_tokens": cached_t,
        "completion_tokens": comp_t,
        "reasoning_tokens": reasoning_t,
        "total_tokens": total_t,
    }


def build_chat_messages(
    user_parts: List[Dict[str, Any]],
    system_prompt: Optional[str] = None,
) -> List[Dict[str, Any]]:
    messages: List[Dict[str, Any]] = []
    if system_prompt and system_prompt.strip():
        messages.append({"role": "system", "content": system_prompt.strip()})
    messages.append({"role": "user", "content": user_parts})
    return messages


def build_chat_payload(
    model: str,
    messages: List[Dict[str, Any]],
    response_schema: Optional[Dict[str, Any]] = None,
    reasoning_effort: str = "high",
    service_tier: Optional[str] = None,
    use_strict_schema: bool = True,
) -> Dict[str, Any]:
    """Construye payload para `/v1beta/openai/chat/completions` compatible con Gemini 3 y Gemini 4."""
    model_clean = (model or "gemini-4-hydrogen").strip()
    fmt: Dict[str, Any] = (
        {
            "type": "json_schema",
            "json_schema": {
                "name": "eventos_caja",
                "strict": True,
                "schema": response_schema,
            },
        }
        if (response_schema is not None and use_strict_schema)
        else {"type": "json_object"}
    )
    body: Dict[str, Any] = {
        "model": model_clean,
        "response_format": fmt,
        "messages": messages,
    }
    # Gemini 4 ignora/desaconseja sampling params (temperature); solo usar en modelos anteriores
    if not model_clean.lower().startswith("gemini-4"):
        body["temperature"] = 0.1
    effort = (reasoning_effort or "").strip().lower()
    if effort and "lite" not in model_clean.lower():
        body["reasoning_effort"] = effort
    tier = (service_tier or "").strip().lower()
    if tier == "flex":
        body["service_tier"] = "flex"
    return body


def _parse_chat_json_response(resp_json: Dict[str, Any]) -> Dict[str, Any]:
    choices = resp_json.get("choices", [])
    if not choices:
        raise GeminiClientError(f"Gemini no devolvió choices: {resp_json}")
    message = choices[0].get("message", {})
    raw_content = message.get("content", "")
    if isinstance(raw_content, list):
        text = "".join(part.get("text", "") for part in raw_content if isinstance(part, dict)).strip()
    else:
        text = str(raw_content or "").strip()

    if not text:
        raise GeminiClientError(f"Respuesta vacía de Gemini: {resp_json}")

    cleaned = _strip_code_fences(text)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise GeminiClientError(f"Gemini no devolvió JSON válido: {cleaned[:300]}") from exc
    if not isinstance(parsed, dict):
        raise GeminiClientError(f"Se esperaba objeto JSON con 'eventos': {cleaned[:300]}")
    return parsed


def _is_retryable_error(exc: GeminiClientError) -> bool:
    if exc.status_code in (429, 500, 502, 503, 504):
        return True
    msg = str(exc)
    return any(
        token in msg
        for token in ("HTTP 429", "HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504", "Error de red/timeout")
    )


def _parse_retry_delay_sec(body: str) -> Optional[float]:
    text = body or ""
    m = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', text, flags=re.IGNORECASE)
    if not m:
        m = re.search(r"Please retry in\s+(\d+(?:\.\d+)?)s", text, flags=re.IGNORECASE)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _extract_quota_hint(body: str) -> str:
    text = (body or "").replace("\\n", "\n")
    m = re.search(r'(Quota exceeded for metric:[^\r\n"]+)', text, flags=re.IGNORECASE)
    if not m:
        return ""
    hint = m.group(1).strip()
    return (hint[:177] + "...") if len(hint) > 180 else hint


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


def _is_short_rpm_error(body: str, max_wait_sec: float = 60.0) -> Tuple[bool, Optional[float]]:
    if _is_daily_quota_error(body):
        return False, None
    retry_s = _parse_retry_delay_sec(body)
    if retry_s is not None:
        return (retry_s < float(max_wait_sec)), retry_s
    if re.search(
        r"(per\s+minute|PerMinute|RequestsPerMinute|TokensPerMinute|\bRPM\b|\bTPM\b)",
        body or "",
        flags=re.IGNORECASE,
    ):
        return True, None
    return False, None


def _call_chat_completions(
    messages: List[Dict[str, Any]],
    response_schema: Optional[Dict[str, Any]],
    model: str = "gemini-4-hydrogen",
    reasoning_effort: str = "high",
    api_key: Optional[str] = None,
    service_tier: str = "standard",
    paid_service_tier: str = "flex",
    allow_standard_fallback: bool = False,
    fallback_model: str = "",
    free_cooldown_sec: float = 150.0,
    free_rpm_max_retries: int = 2,
    free_rpm_max_wait_sec: float = 60.0,
    allow_paid_fallback: bool = True,
    pacer: Optional[FreeTierPacer] = None,
    telemetry: Optional[QuotaTelemetryLogger] = None,
    free_models: Optional[List[str]] = None,
    paid_model: str = "",
) -> GeminiCallResult:
    """Ejecuta `chat/completions` con rotaci?n Free por modelo, Circuit Breaker RAM y fallback Paid."""
    free_key, paid_key = resolve_api_keys(api_key)
    if not allow_paid_fallback:
        paid_key = None
    if not free_key and not paid_key:
        if not allow_paid_fallback:
            raise GeminiClientError(
                "Falta GEMINI_FREE_API_KEY en variables de entorno (allow_paid_fallback=False)."
            )
        raise GeminiClientError(
            "Falta GEMINI_FREE_API_KEY / GEMINI_PAID_KEY_V2 en variables de entorno."
        )

    raw_free_models: List[str] = []
    for fm in (free_models or [model]):
        c = str(fm or "").strip()
        if c and c not in raw_free_models:
            raw_free_models.append(c)
    if not raw_free_models:
        raw_free_models = [model]
    eff_paid_model = (paid_model or "").strip() or model

    breaker = _FREE_CIRCUIT_BREAKER
    if not allow_paid_fallback and breaker.are_all_models_exhausted(raw_free_models):
        raise FreeQuotaExhaustedError(
            f"Cuota diaria Free (RPD) agotada en esta corrida ({', '.join(raw_free_models)})."
        )

    req_tier_clean = (service_tier or "standard").strip().lower()
    paid_tier_clean = (paid_service_tier or "flex").strip().lower()
    eff_paid_tier = "flex" if paid_tier_clean == "flex" else "standard"
    paid_to = 600 if eff_paid_tier == "flex" else 300

    routes: List[Tuple[str, str, str, str, int]] = []
    if req_tier_clean == "flex":
        pk, ps = (paid_key, "paid") if paid_key else (free_key, "free")
        pm = eff_paid_model if paid_key else raw_free_models[0]
        assert pk is not None
        routes.append((pk, ps, "flex", pm, 600))
        if allow_standard_fallback:
            routes.append((pk, ps, "standard", pm, 300))
    else:
        if free_key is not None:
            non_ex = [fm for fm in raw_free_models if not breaker.is_model_exhausted(fm)]
            added_free = 0
            for fm in non_ex:
                ok, skip = breaker.can_try_free(model=fm)
                if ok:
                    routes.append((free_key, "free", "standard", fm, 300))
                    added_free += 1
                else:
                    print(f"    [Circuit Breaker] Omitiendo FREE/{fm} ({skip}).")
            if paid_key is not None:
                if added_free == 0:
                    print(f"    [Circuit Breaker] Sin FREE disponible; usando PAID ({eff_paid_model}, {eff_paid_tier}).")
                routes.append((paid_key, "paid", eff_paid_tier, eff_paid_model, paid_to))
                if eff_paid_tier == "flex" and allow_standard_fallback:
                    routes.append((paid_key, "paid", "standard", eff_paid_model, 300))
            elif added_free == 0:
                if not non_ex:
                    raise FreeQuotaExhaustedError(
                        f"Cuota diaria Free (RPD) agotada ({', '.join(raw_free_models)})."
                    )
                best_fm = min(non_ex, key=lambda fm: breaker.cooldown_remaining(model=fm))
                routes.append((free_key, "free", "standard", best_fm, 300))
        elif paid_key is not None:
            routes.append((paid_key, "paid", eff_paid_tier, eff_paid_model, paid_to))
            if eff_paid_tier == "flex" and allow_standard_fallback:
                routes.append((paid_key, "paid", "standard", eff_paid_model, 300))

    fb_model = (fallback_model or "").strip()
    if fb_model and routes and all(rt[3] != fb_model for rt in routes):
        routes.append((routes[-1][0], routes[-1][1], routes[-1][2], fb_model, 300))

    url = f"{OPENAI_BASE_URL}/chat/completions"
    backoffs_429 = [20, 40, 65, 65]
    backoffs_5xx = [25]
    last_exc: Optional[Exception] = None

    for route_idx, (r_key, r_src, r_tier, r_model, r_timeout) in enumerate(routes):
        if route_idx > 0:
            print(f"    [Fallback API] Cambiando a {r_src.upper()} ({r_model}, tier={r_tier})...")
        has_paid_fallback = any(rt[1] == "paid" for rt in routes[route_idx + 1 :])
        has_next_free = any(rt[1] == "free" for rt in routes[route_idx + 1 :])
        use_strict = response_schema is not None
        attempt = 0
        while True:
            payload = build_chat_payload(
                model=r_model,
                messages=messages,
                response_schema=response_schema,
                reasoning_effort=reasoning_effort,
                service_tier=r_tier if r_tier == "flex" else None,
                use_strict_schema=use_strict,
            )
            if r_src == "free":
                breaker.record_free_attempt()
                if pacer is not None:
                    pacer.wait_if_needed("FREE")
            key_type = "FREE" if r_src == "free" else "PAID_FLEX"
            t0 = time.monotonic()
            try:
                resp_json = _http_json("POST", url, r_key, payload=payload, timeout=r_timeout)
                latency = round(time.monotonic() - t0, 2)
                parsed = _parse_chat_json_response(resp_json)
                if r_src == "free":
                    breaker.record_free_success()
                elif r_src == "paid":
                    breaker.record_paid_success()
                usage_info = _extract_usage(resp_json)
                prompt_tok = usage_info.get("promptTokenCount", usage_info.get("prompt_tokens", 0))
                print(
                    f"    [Tokens] {r_src.upper()}/{r_model} promptTokenCount={prompt_tok} "
                    f"(cached={usage_info.get('cached_tokens', 0)}, out={usage_info.get('completion_tokens', 0)})"
                )
                if telemetry is not None:
                    telemetry.log_event(key_type, "OK", f"{r_model} ({r_tier}) promptTokenCount={prompt_tok}")
                return GeminiCallResult(
                    data=parsed,
                    model_used=r_model,
                    tier_used=r_tier,
                    key_source=r_src,
                    usage=usage_info,
                    latency_sec=latency,
                )
            except GeminiClientError as exc:
                last_exc = exc
                msg = str(exc)
                if use_strict and exc.status_code == 400 and (
                    "response_format" in msg or "json_schema" in msg or "schema" in msg.lower()
                ):
                    use_strict = False
                    continue

                if r_src == "free" and exc.status_code in (503, 504):
                    if telemetry is not None:
                        telemetry.log_event("FREE", "TRANSIENT_503", f"HTTP {exc.status_code} ({r_model})")
                    if has_next_free:
                        breaker.mark_cooldown(
                            free_cooldown_sec,
                            reason=f"HTTP {exc.status_code} alta demanda",
                            model=r_model,
                        )
                        print(
                            f"    [Alta demanda Free] HTTP {exc.status_code} en {r_model} -> "
                            f"rotando a siguiente modelo Free (cooldown {int(round(free_cooldown_sec))}s)."
                        )
                        break
                    if has_paid_fallback:
                        breaker.record_503_fallback()
                        breaker.mark_cooldown(
                            free_cooldown_sec,
                            reason=f"HTTP {exc.status_code} alta demanda",
                            model=r_model,
                        )
                        print(
                            f"    [Alta demanda Free] HTTP {exc.status_code} -> salto directo a PAID "
                            f"y cooldown Free de {int(round(free_cooldown_sec))}s."
                        )
                        break

                if exc.status_code == 429 and _is_daily_quota_error(exc.body):
                    hint = _extract_quota_hint(exc.body)
                    if r_src == "free":
                        breaker.mark_daily_exhausted(
                            reason=hint or "l?mite diario RPD alcanzado",
                            model=r_model,
                            mark_global=(len(raw_free_models) <= 1),
                        )
                        if telemetry is not None:
                            telemetry.log_event("FREE", "RPD_EXHAUSTED", f"{r_model}: {hint or 'RPD agotado'}")
                        print(
                            f"    [Cuota diaria agotada (HTTP 429)] FREE/{r_model}: "
                            f"{hint or 'l?mite diario RPD alcanzado'} "
                            f"(tras {breaker.free_calls_succeeded} llamada(s) Free exitosas); omitiendo reintentos."
                        )
                        if has_next_free:
                            print(f"    [Rotaci?n Free] {r_model} sin RPD -> pasando al siguiente modelo Free...")
                            break
                        if not allow_paid_fallback and breaker.are_all_models_exhausted(raw_free_models):
                            raise FreeQuotaExhaustedError(
                                f"Cuota diaria Free (RPD) agotada: {hint or 'l?mite diario RPD alcanzado'}"
                            ) from exc
                    else:
                        if telemetry is not None:
                            telemetry.log_event("PAID_FLEX", "RPD_EXHAUSTED", f"{r_model}: {hint or 'RPD agotado'}")
                        print(
                            f"    [Cuota diaria agotada (HTTP 429)] PAID/{r_model}: "
                            f"{hint or 'l?mite diario RPD alcanzado'}; omitiendo reintentos."
                        )
                    break

                if r_src == "free" and exc.status_code == 429:
                    if telemetry is not None:
                        telemetry.log_event("FREE", "RPM_429", f"{r_model}: {_extract_quota_hint(exc.body) or 'HTTP 429'}")
                    is_short_rpm, retry_s = _is_short_rpm_error(exc.body, max_wait_sec=free_rpm_max_wait_sec)
                    if is_short_rpm and attempt < free_rpm_max_retries:
                        wait_s = min(
                            float(free_rpm_max_wait_sec) + 3.0,
                            (retry_s + 3.0)
                            if retry_s is not None
                            else float(backoffs_429[min(attempt, len(backoffs_429) - 1)]),
                        )
                        hint = _extract_quota_hint(exc.body)
                        hint_part = f" | {hint}" if hint else ""
                        breaker.record_rpm_wait()
                        print(
                            f"    [Free RPM {attempt + 1}/{free_rpm_max_retries}] "
                            f"FREE/{r_model} (429): esperando {wait_s:.0f}s...{hint_part}"
                        )
                        time.sleep(wait_s)
                        attempt += 1
                        continue
                    if is_short_rpm and attempt >= free_rpm_max_retries and (has_next_free or has_paid_fallback):
                        breaker.mark_cooldown(free_cooldown_sec, reason="429 RPM persistente en Free", model=r_model)
                        dest = "siguiente modelo Free" if has_next_free else "PAID"
                        print(f"    [Free RPM agotado] {r_model} -> salto a {dest} (cooldown {int(round(free_cooldown_sec))}s).")
                        break
                    if not is_short_rpm and (has_next_free or has_paid_fallback):
                        breaker.mark_cooldown(free_cooldown_sec, reason="HTTP 429 en Free", model=r_model)
                        break

                cur_backoffs = backoffs_429 if exc.status_code == 429 else backoffs_5xx
                if _is_retryable_error(exc) and attempt < len(cur_backoffs):
                    if exc.status_code == 429:
                        retry_s = _parse_retry_delay_sec(exc.body)
                        wait_s = min(
                            90.0,
                            max(float(cur_backoffs[attempt]), (retry_s + 3.0) if retry_s is not None else 0.0),
                        )
                        hint = _extract_quota_hint(exc.body)
                    else:
                        wait_s = float(cur_backoffs[attempt])
                        hint = ""
                    hint_part = f" | {hint}" if hint else ""
                    print(
                        f"    [Reintento {attempt + 1}/{len(cur_backoffs)}] "
                        f"{r_src.upper()}/{r_model} ({exc.status_code or 'RED'}): esperando {wait_s:.0f}s...{hint_part}"
                    )
                    time.sleep(wait_s)
                    attempt += 1
                    continue
                if telemetry is not None and not (r_src == "free" and exc.status_code in (429, 503, 504)):
                    telemetry.log_event(key_type, "ERROR", str(exc)[:200])
                break

    if isinstance(last_exc, GeminiClientError):
        raise last_exc
    raise GeminiClientError(str(last_exc or "Error desconocido en chat/completions"))


def _call_generate_content_with_files_api(
    file_path: Path,
    mime_type: str,
    user_prompt: str,
    system_prompt: Optional[str],
    response_schema: Optional[Dict[str, Any]],
    model: str = "gemini-3.6-flash",
    reasoning_effort: str = "high",
    api_key: Optional[str] = None,
    service_tier: str = "standard",
    paid_service_tier: str = "flex",
    allow_standard_fallback: bool = False,
    fallback_model: str = "",
    free_cooldown_sec: float = 150.0,
    free_rpm_max_retries: int = 2,
    free_rpm_max_wait_sec: float = 60.0,
    allow_paid_fallback: bool = True,
    pacer: Optional[FreeTierPacer] = None,
    telemetry: Optional[QuotaTelemetryLogger] = None,
    free_models: Optional[List[str]] = None,
    paid_model: str = "",
    video_fps: Optional[float] = None,
    poll_interval_sec: float = 2.0,
    max_poll_wait_sec: float = 180.0,
) -> GeminiCallResult:
    """Sube el archivo multimedia a Gemini Files API, espera ACTIVE, llama `generateContent` y borra en `finally`."""
    free_key, paid_key = resolve_api_keys(api_key)
    if not allow_paid_fallback:
        paid_key = None
    if not free_key and not paid_key:
        if not allow_paid_fallback:
            raise GeminiClientError(
                "Falta GEMINI_FREE_API_KEY en variables de entorno (allow_paid_fallback=False)."
            )
        raise GeminiClientError("Falta GEMINI_FREE_API_KEY / GEMINI_PAID_KEY_V2 en variables de entorno.")

    raw_free_models: List[str] = []
    for fm in (free_models or [model]):
        c = str(fm or "").strip()
        if c and c not in raw_free_models:
            raw_free_models.append(c)
    if not raw_free_models:
        raw_free_models = [model]
    eff_paid_model = (paid_model or "").strip() or model

    breaker = _FREE_CIRCUIT_BREAKER
    if not allow_paid_fallback and breaker.are_all_models_exhausted(raw_free_models):
        raise FreeQuotaExhaustedError(
            f"Cuota diaria Free (RPD) agotada en esta corrida ({', '.join(raw_free_models)})."
        )

    paid_tier_clean = (paid_service_tier or "flex").strip().lower()
    eff_paid_tier = "flex" if paid_tier_clean == "flex" else "standard"
    paid_to = 600 if eff_paid_tier == "flex" else 300

    routes: List[Tuple[str, str, str, str, int]] = []
    if free_key is not None:
        non_ex = [fm for fm in raw_free_models if not breaker.is_model_exhausted(fm)]
        added_free = 0
        for fm in non_ex:
            ok, skip = breaker.can_try_free(model=fm)
            if ok:
                routes.append((free_key, "free", "standard", fm, 300))
                added_free += 1
            else:
                print(f"    [Circuit Breaker] Omitiendo FREE/{fm} ({skip}).")
        if paid_key is not None:
            routes.append((paid_key, "paid", eff_paid_tier, eff_paid_model, paid_to))
        elif added_free == 0:
            if not non_ex:
                raise FreeQuotaExhaustedError(
                    f"Cuota diaria Free (RPD) agotada ({', '.join(raw_free_models)})."
                )
            best_fm = min(non_ex, key=lambda fm: breaker.cooldown_remaining(model=fm))
            routes.append((free_key, "free", "standard", best_fm, 300))
    elif paid_key is not None:
        routes.append((paid_key, "paid", eff_paid_tier, eff_paid_model, paid_to))

    fb_model = (fallback_model or "").strip()
    if fb_model and routes and all(rt[3] != fb_model for rt in routes):
        routes.append((routes[-1][0], routes[-1][1], routes[-1][2], fb_model, 300))

    uploaded_by_key: Dict[str, Dict[str, Any]] = {}
    uploaded_handles: List[Tuple[str, str]] = []
    backoffs_429 = [20, 40, 65, 65]
    backoffs_5xx = [25]
    last_exc: Optional[Exception] = None

    try:
        for route_idx, (r_key, r_src, r_tier, r_model, r_timeout) in enumerate(routes):
            if route_idx > 0:
                print(f"    [Fallback Files API] Cambiando a {r_src.upper()} ({r_model}, tier={r_tier})...")

            if r_key not in uploaded_by_key:
                raw_meta = upload_gemini_file(
                    file_path=file_path,
                    mime_type=mime_type,
                    api_key=r_key,
                    display_name=file_path.name,
                    timeout=r_timeout,
                )
                uploaded_handles.append((str(raw_meta["name"]), r_key))
                active_meta = wait_for_gemini_file_active(
                    file_meta=raw_meta,
                    api_key=r_key,
                    poll_interval_sec=poll_interval_sec,
                    max_wait_sec=max_poll_wait_sec,
                )
                uploaded_by_key[r_key] = active_meta
                print(
                    f"    [Files API] {file_path.name} ACTIVE ({file_path.stat().st_size / (1024 * 1024):.2f} MB) "
                    f"-> {active_meta.get('name')}"
                )

            active_meta = uploaded_by_key[r_key]
            file_uri = str(active_meta.get("uri") or "")
            has_paid_fallback = any(rt[1] == "paid" for rt in routes[route_idx + 1 :])
            has_next_free = any(rt[1] == "free" for rt in routes[route_idx + 1 :])
            use_strict = response_schema is not None
            use_thinking = True
            use_video_metadata = mime_type.startswith("video/") and video_fps is not None
            use_media_processing = mime_type.startswith("video/")
            attempt = 0

            url = f"{GEMINI_API_BASE_URL}/models/{r_model}:generateContent"
            while True:
                payload = build_generate_content_payload(
                    model=r_model,
                    file_uri=file_uri,
                    mime_type=mime_type,
                    user_prompt=user_prompt,
                    system_prompt=system_prompt,
                    response_schema=response_schema,
                    reasoning_effort=reasoning_effort,
                    video_fps=video_fps,
                    use_strict_schema=use_strict,
                    use_thinking=use_thinking,
                    use_video_metadata=use_video_metadata,
                    use_media_processing=use_media_processing,
                )
                if r_src == "free":
                    breaker.record_free_attempt()
                    if pacer is not None:
                        pacer.wait_if_needed("FREE")
                key_type = "FREE" if r_src == "free" else "PAID_FLEX"
                t0 = time.monotonic()
                try:
                    resp_json = _http_gemini_native_json("POST", url, r_key, payload=payload, timeout=r_timeout)
                    latency = round(time.monotonic() - t0, 2)
                    parsed = _parse_generate_content_json_response(resp_json)
                    usage_info = _extract_generate_content_usage(resp_json)
                    prompt_tok = usage_info.get("promptTokenCount", 0)
                    print(
                        f"    [Tokens] {r_src.upper()}/{r_model} promptTokenCount={prompt_tok} "
                        f"(cached={usage_info.get('cached_tokens', 0)}, out={usage_info.get('completion_tokens', 0)})"
                    )
                    if r_src == "free":
                        breaker.record_free_success()
                    elif r_src == "paid":
                        breaker.record_paid_success()
                    if telemetry is not None:
                        telemetry.log_event(
                            key_type,
                            "OK",
                            f"{r_model} (files_api) promptTokenCount={prompt_tok}",
                        )
                    return GeminiCallResult(
                        data=parsed,
                        model_used=r_model,
                        tier_used=r_tier,
                        key_source=r_src,
                        usage=usage_info,
                        latency_sec=latency,
                    )
                except GeminiClientError as exc:
                    last_exc = exc
                    low_msg = f"{exc} {getattr(exc, 'body', '')}".lower()
                    if exc.status_code == 400:
                        if use_media_processing and ("mediaprocessing" in low_msg or "media_processing" in low_msg):
                            use_media_processing = False
                            continue
                        if use_video_metadata and ("videometadata" in low_msg or "fps" in low_msg):
                            use_video_metadata = False
                            continue
                        if use_thinking and ("thinkingconfig" in low_msg or "thinkinglevel" in low_msg):
                            use_thinking = False
                            continue
                        if use_strict and ("responseschema" in low_msg or "schema" in low_msg):
                            use_strict = False
                            continue

                    if r_src == "free" and exc.status_code in (503, 504):
                        if telemetry is not None:
                            telemetry.log_event("FREE", "TRANSIENT_503", f"HTTP {exc.status_code} ({r_model})")
                        breaker.mark_cooldown(
                            free_cooldown_sec,
                            reason=f"HTTP {exc.status_code} alta demanda",
                            model=r_model,
                        )
                        if has_next_free:
                            break
                        if has_paid_fallback:
                            breaker.record_503_fallback()
                            break

                    if exc.status_code == 429 and _is_daily_quota_error(exc.body):
                        hint = _extract_quota_hint(exc.body)
                        if r_src == "free":
                            breaker.mark_daily_exhausted(
                                reason=hint or "límite diario RPD alcanzado",
                                model=r_model,
                                mark_global=(len(raw_free_models) <= 1),
                            )
                            if telemetry is not None:
                                telemetry.log_event("FREE", "RPD_EXHAUSTED", f"{r_model}: {hint or 'RPD agotado'}")
                            print(
                                f"    [Cuota diaria agotada (HTTP 429)] FREE/{r_model}: "
                                f"{hint or 'límite diario RPD alcanzado'}."
                            )
                            if has_next_free:
                                break
                            if not allow_paid_fallback and breaker.are_all_models_exhausted(raw_free_models):
                                raise FreeQuotaExhaustedError(
                                    f"Cuota diaria Free (RPD) agotada: {hint or 'límite diario RPD alcanzado'}"
                                ) from exc
                        break

                    if r_src == "free" and exc.status_code == 429:
                        is_short_rpm, retry_s = _is_short_rpm_error(exc.body, max_wait_sec=free_rpm_max_wait_sec)
                        if is_short_rpm and attempt < free_rpm_max_retries:
                            wait_s = min(
                                float(free_rpm_max_wait_sec) + 3.0,
                                (retry_s + 3.0)
                                if retry_s is not None
                                else float(backoffs_429[min(attempt, len(backoffs_429) - 1)]),
                            )
                            breaker.record_rpm_wait()
                            time.sleep(wait_s)
                            attempt += 1
                            continue
                        if has_next_free or has_paid_fallback:
                            breaker.mark_cooldown(free_cooldown_sec, reason="HTTP 429 en Free", model=r_model)
                            break

                    cur_backoffs = backoffs_429 if exc.status_code == 429 else backoffs_5xx
                    if _is_retryable_error(exc) and attempt < len(cur_backoffs):
                        wait_s = float(cur_backoffs[attempt])
                        time.sleep(wait_s)
                        attempt += 1
                        continue
                    break

        if isinstance(last_exc, GeminiClientError):
            raise last_exc
        raise GeminiClientError(str(last_exc or "Error desconocido en generateContent (Files API)"))
    finally:
        for fname, k in uploaded_handles:
            delete_gemini_file(fname, k)


def analyze_video_clip(
    file_path: str | Path,
    prompt: str,
    response_schema: Dict[str, Any],
    model: str = "gemini-4-helium",
    reasoning_effort: str = "high",
    api_key: Optional[str] = None,
    system_prompt: Optional[str] = None,
    service_tier: str = "standard",
    paid_service_tier: str = "flex",
    allow_standard_fallback: bool = False,
    fallback_model: str = "",
    free_cooldown_sec: float = 150.0,
    free_rpm_max_retries: int = 2,
    free_rpm_max_wait_sec: float = 60.0,
    return_meta: bool = False,
    allow_paid_fallback: bool = True,
    pacer: Optional[FreeTierPacer] = None,
    telemetry: Optional[QuotaTelemetryLogger] = None,
    free_models: Optional[List[str]] = None,
    paid_model: str = "",
    files_api_threshold_mb: float = 8.5,
    video_fps: Optional[float] = 1.0,
) -> Any:
    """Envía un clip MP4 inline (base64) o vía Gemini Files API si supera `files_api_threshold_mb`."""
    path = Path(file_path)
    if not path.is_file():
        raise GeminiClientError(f"No existe el archivo a analizar: {path}")
    file_size = path.stat().st_size
    if file_size <= 0:
        raise GeminiClientError(f"El archivo a analizar está vacío: {path}")

    threshold_bytes = int(float(files_api_threshold_mb) * 1024 * 1024) if files_api_threshold_mb > 0 else 0
    if threshold_bytes > 0 and file_size > threshold_bytes:
        res = _call_generate_content_with_files_api(
            file_path=path,
            mime_type="video/mp4",
            user_prompt=prompt,
            system_prompt=system_prompt,
            response_schema=response_schema,
            model=model,
            reasoning_effort=reasoning_effort,
            api_key=api_key,
            service_tier=service_tier,
            paid_service_tier=paid_service_tier,
            allow_standard_fallback=allow_standard_fallback,
            fallback_model=fallback_model,
            free_cooldown_sec=free_cooldown_sec,
            free_rpm_max_retries=free_rpm_max_retries,
            free_rpm_max_wait_sec=free_rpm_max_wait_sec,
            allow_paid_fallback=allow_paid_fallback,
            pacer=pacer,
            telemetry=telemetry,
            free_models=free_models,
            paid_model=paid_model,
            video_fps=video_fps,
        )
        return res if return_meta else res.data

    video_b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    user_parts: List[Dict[str, Any]] = [
        {"type": "text", "text": prompt},
        {
            "type": "image_url",
            "image_url": {"url": f"data:video/mp4;base64,{video_b64}"},
        },
    ]
    messages = build_chat_messages(user_parts, system_prompt=system_prompt)
    res = _call_chat_completions(
        messages=messages,
        response_schema=response_schema,
        model=model,
        reasoning_effort=reasoning_effort,
        api_key=api_key,
        service_tier=service_tier,
        paid_service_tier=paid_service_tier,
        allow_standard_fallback=allow_standard_fallback,
        fallback_model=fallback_model,
        free_cooldown_sec=free_cooldown_sec,
        free_rpm_max_retries=free_rpm_max_retries,
        free_rpm_max_wait_sec=free_rpm_max_wait_sec,
        allow_paid_fallback=allow_paid_fallback,
        pacer=pacer,
        telemetry=telemetry,
        free_models=free_models,
        paid_model=paid_model,
    )
    return res if return_meta else res.data


def analyze_audio_group(
    audio_path: str | Path,
    audio_format: str,
    system_prompt: str,
    user_prompt: str,
    response_schema: Dict[str, Any],
    model: str = "gemini-3.6-flash",
    reasoning_effort: str = "high",
    api_key: Optional[str] = None,
    service_tier: str = "standard",
    paid_service_tier: str = "flex",
    allow_standard_fallback: bool = False,
    fallback_model: str = "",
    free_cooldown_sec: float = 150.0,
    free_rpm_max_retries: int = 2,
    free_rpm_max_wait_sec: float = 60.0,
    allow_paid_fallback: bool = True,
    pacer: Optional[FreeTierPacer] = None,
    telemetry: Optional[QuotaTelemetryLogger] = None,
    free_models: Optional[List[str]] = None,
    paid_model: str = "",
    files_api_threshold_mb: float = 8.5,
) -> GeminiCallResult:
    """Envía un archivo MP3/WAV inline o vía Gemini Files API si supera `files_api_threshold_mb`."""
    path = Path(audio_path)
    if not path.is_file() or path.stat().st_size <= 0:
        raise GeminiClientError(f"Archivo de audio inválido o vacío: {path}")

    fmt = (audio_format or "mp3").strip().lower()
    mime_type = "audio/mpeg" if fmt == "mp3" else f"audio/{fmt}"
    threshold_bytes = int(float(files_api_threshold_mb) * 1024 * 1024) if files_api_threshold_mb > 0 else 0
    if threshold_bytes > 0 and path.stat().st_size > threshold_bytes:
        return _call_generate_content_with_files_api(
            file_path=path,
            mime_type=mime_type,
            user_prompt=user_prompt,
            system_prompt=system_prompt,
            response_schema=response_schema,
            model=model,
            reasoning_effort=reasoning_effort,
            api_key=api_key,
            service_tier=service_tier,
            paid_service_tier=paid_service_tier,
            allow_standard_fallback=allow_standard_fallback,
            fallback_model=fallback_model,
            free_cooldown_sec=free_cooldown_sec,
            free_rpm_max_retries=free_rpm_max_retries,
            free_rpm_max_wait_sec=free_rpm_max_wait_sec,
            allow_paid_fallback=allow_paid_fallback,
            pacer=pacer,
            telemetry=telemetry,
            free_models=free_models,
            paid_model=paid_model,
        )

    audio_b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    user_parts: List[Dict[str, Any]] = [
        {"type": "text", "text": user_prompt},
        {"type": "input_audio", "input_audio": {"data": audio_b64, "format": fmt}},
    ]
    messages = build_chat_messages(user_parts, system_prompt=system_prompt)
    return _call_chat_completions(
        messages=messages,
        response_schema=response_schema,
        model=model,
        reasoning_effort=reasoning_effort,
        api_key=api_key,
        service_tier=service_tier,
        paid_service_tier=paid_service_tier,
        allow_standard_fallback=allow_standard_fallback,
        fallback_model=fallback_model,
        free_cooldown_sec=free_cooldown_sec,
        free_rpm_max_retries=free_rpm_max_retries,
        free_rpm_max_wait_sec=free_rpm_max_wait_sec,
        allow_paid_fallback=allow_paid_fallback,
        pacer=pacer,
        telemetry=telemetry,
        free_models=free_models,
        paid_model=paid_model,
    )


def analyze_keyframes(
    frame_paths: List[str | Path],
    system_prompt: str,
    user_prompt: str,
    response_schema: Dict[str, Any],
    model: str = "gemini-4-hydrogen",
    reasoning_effort: str = "high",
    api_key: Optional[str] = None,
    service_tier: str = "standard",
    paid_service_tier: str = "flex",
    allow_standard_fallback: bool = False,
    fallback_model: str = "",
    free_cooldown_sec: float = 150.0,
    free_rpm_max_retries: int = 2,
    free_rpm_max_wait_sec: float = 60.0,
    allow_paid_fallback: bool = True,
    pacer: Optional[FreeTierPacer] = None,
    telemetry: Optional[QuotaTelemetryLogger] = None,
    free_models: Optional[List[str]] = None,
    paid_model: str = "",
) -> GeminiCallResult:
    """Envía una secuencia de fotogramas JPEG nítidos (Paso 2 visual quirúrgico)."""
    if not frame_paths:
        raise GeminiClientError("Se requiere al menos 1 fotograma para análisis visual.")
    user_parts: List[Dict[str, Any]] = [{"type": "text", "text": user_prompt}]
    for fp in frame_paths:
        p = Path(fp)
        if not p.is_file() or p.stat().st_size <= 0:
            continue
        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        user_parts.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
            }
        )
    if len(user_parts) <= 1:
        raise GeminiClientError("Ninguno de los fotogramas proporcionados existe o tiene datos.")

    messages = build_chat_messages(user_parts, system_prompt=system_prompt)
    return _call_chat_completions(
        messages=messages,
        response_schema=response_schema,
        model=model,
        reasoning_effort=reasoning_effort,
        api_key=api_key,
        service_tier=service_tier,
        paid_service_tier=paid_service_tier,
        allow_standard_fallback=allow_standard_fallback,
        fallback_model=fallback_model,
        free_cooldown_sec=free_cooldown_sec,
        free_rpm_max_retries=free_rpm_max_retries,
        free_rpm_max_wait_sec=free_rpm_max_wait_sec,
        allow_paid_fallback=allow_paid_fallback,
        pacer=pacer,
        telemetry=telemetry,
        free_models=free_models,
        paid_model=paid_model,
    )


class GeminiClient:
    """Cliente stateful ligero para orquestación continua con pacer, telemetría y control de fallback."""

    def __init__(
        self,
        allow_paid_fallback: bool = True,
        pacer: Optional[FreeTierPacer] = None,
        telemetry: Optional[QuotaTelemetryLogger] = None,
    ) -> None:
        self.allow_paid_fallback = allow_paid_fallback
        self.pacer = pacer
        self.telemetry = telemetry

    def is_free_rpd_exhausted(self, models: Optional[List[str]] = None) -> bool:
        return _FREE_CIRCUIT_BREAKER.are_all_models_exhausted(models)

    def reset_rpd_state(self) -> None:
        reset_free_circuit_breaker()

    def analyze_video_clip(self, *args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("allow_paid_fallback", self.allow_paid_fallback)
        kwargs.setdefault("pacer", self.pacer)
        kwargs.setdefault("telemetry", self.telemetry)
        return analyze_video_clip(*args, **kwargs)

    def analyze_audio_group(self, *args: Any, **kwargs: Any) -> GeminiCallResult:
        kwargs.setdefault("allow_paid_fallback", self.allow_paid_fallback)
        kwargs.setdefault("pacer", self.pacer)
        kwargs.setdefault("telemetry", self.telemetry)
        return analyze_audio_group(*args, **kwargs)

    def analyze_keyframes(self, *args: Any, **kwargs: Any) -> GeminiCallResult:
        kwargs.setdefault("allow_paid_fallback", self.allow_paid_fallback)
        kwargs.setdefault("pacer", self.pacer)
        kwargs.setdefault("telemetry", self.telemetry)
        return analyze_keyframes(*args, **kwargs)


def build_batch_request_entry(
    custom_id: str,
    model: str,
    messages: List[Dict[str, Any]],
    response_schema: Optional[Dict[str, Any]] = None,
    reasoning_effort: str = "high",
) -> Dict[str, Any]:
    """Construye una línea compatible con Batch API `/v1/chat/completions`."""
    body = build_chat_payload(
        model=model,
        messages=messages,
        response_schema=response_schema,
        reasoning_effort=reasoning_effort,
        service_tier=None,
        use_strict_schema=response_schema is not None,
    )
    return {
        "custom_id": custom_id,
        "method": "POST",
        "url": "/v1/chat/completions",
        "body": body,
    }


def write_batch_jsonl(entries: List[Dict[str, Any]], dst_path: str | Path) -> Path:
    p = Path(dst_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8") as fh:
        for item in entries:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    return p


def submit_batch_jsonl(jsonl_path: str | Path, api_key: Optional[str] = None) -> Dict[str, Any]:
    """Sube un archivo JSONL a `/v1beta/openai/files` y crea el trabajo en `/v1beta/openai/batches`."""
    _, paid_key = resolve_api_keys(api_key)
    key = api_key.strip() if (api_key and api_key.strip()) else (paid_key or get_api_key())
    p = Path(jsonl_path)
    if not p.is_file():
        raise GeminiClientError(f"No existe el archivo JSONL Batch: {p}")

    file_obj = _http_multipart_file(f"{OPENAI_BASE_URL}/files", key, p, purpose="batch")
    input_file_id = file_obj.get("id")
    if not input_file_id:
        raise GeminiClientError(f"Error subiendo archivo Batch: {file_obj}")

    return _http_json(
        "POST",
        f"{OPENAI_BASE_URL}/batches",
        key,
        payload={
            "input_file_id": input_file_id,
            "endpoint": "/v1/chat/completions",
            "completion_window": "24h",
        },
        timeout=120,
    )


def get_batch_status(batch_id: str, api_key: Optional[str] = None) -> Dict[str, Any]:
    _, paid_key = resolve_api_keys(api_key)
    key = api_key.strip() if (api_key and api_key.strip()) else (paid_key or get_api_key())
    return _http_json("GET", f"{OPENAI_BASE_URL}/batches/{batch_id.strip()}", key, timeout=60)


def download_batch_results(output_file_id: str, api_key: Optional[str] = None) -> List[Dict[str, Any]]:
    _, paid_key = resolve_api_keys(api_key)
    key = api_key.strip() if (api_key and api_key.strip()) else (paid_key or get_api_key())
    raw = _http_request_raw(
        "GET",
        f"{OPENAI_BASE_URL}/files/{output_file_id.strip()}/content",
        key,
        timeout=120,
    ).decode("utf-8", errors="replace")
    parsed: List[Dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if line:
            parsed.append(json.loads(line))
    return parsed
