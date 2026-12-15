"""Cliente REST ligero para Gemini vía endpoint OpenAI-compatible (`/v1beta/openai/`)."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import socket
import time
from typing import Any, Dict, Optional
import urllib.error
import urllib.request


OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"


class GeminiClientError(RuntimeError):
    """Error controlado al comunicarse con Gemini API."""


def get_api_key(explicit_key: Optional[str] = None) -> str:
    if explicit_key is not None and explicit_key.strip():
        return explicit_key.strip()
    for var_name in ("GEMINI_AUTH_KEY", "GEMINI_API_KEY"):
        val = os.environ.get(var_name, "").strip()
        if val:
            return val
    raise GeminiClientError(
        "Falta la variable de entorno GEMINI_AUTH_KEY (o GEMINI_API_KEY). "
        "Guárdala antes de ejecutar el análisis con IA."
    )


def _http_json(
    method: str,
    url: str,
    api_key: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: int = 180,
) -> Dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {api_key}",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        raise GeminiClientError(f"Error HTTP {exc.code} de Gemini API: {body[:400]}") from exc
    except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
        reason = getattr(exc, "reason", str(exc))
        raise GeminiClientError(f"Error de red/timeout conectando con Gemini API: {reason}") from exc


def validate_api_key(api_key: Optional[str] = None) -> None:
    """Comprueba rápidamente que la clave sea aceptada por /v1beta/openai/models."""
    key = get_api_key(api_key)
    try:
        _http_json("GET", f"{OPENAI_BASE_URL}/models", key, timeout=25)
    except GeminiClientError as exc:
        msg = str(exc)
        if any(code in msg for code in ("API_KEY_INVALID", "Error HTTP 400", "Error HTTP 401", "Error HTTP 403")):
            raise GeminiClientError(
                "La clave GEMINI_AUTH_KEY/GEMINI_API_KEY configurada fue rechazada por Gemini API. "
                "Verifica que esté activa en Google AI Studio y sin espacios."
            ) from exc
        raise


def _strip_code_fences(text: str) -> str:
    cleaned = text.strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", cleaned, flags=re.DOTALL | re.IGNORECASE)
    return m.group(1).strip() if m else cleaned


def analyze_video_clip(
    file_path: str | Path,
    prompt: str,
    response_schema: Dict[str, Any],
    model: str = "gemini-3.6-flash",
    reasoning_effort: str = "low",
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Envía un clip MP4 inline (base64) a `/v1beta/openai/chat/completions` y devuelve JSON parseado."""
    key = get_api_key(api_key)
    path = Path(file_path)
    if not path.is_file():
        raise GeminiClientError(f"No existe el archivo a analizar: {path}")
    file_size = path.stat().st_size
    if file_size <= 0:
        raise GeminiClientError(f"El archivo a analizar está vacío: {path}")

    video_b64 = base64.b64encode(path.read_bytes()).decode("ascii")

    def build_payload(use_strict_schema: bool) -> Dict[str, Any]:
        fmt: Dict[str, Any] = (
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "eventos_caja",
                    "strict": True,
                    "schema": response_schema,
                },
            }
            if use_strict_schema
            else {"type": "json_object"}
        )
        body: Dict[str, Any] = {
            "model": model,
            "temperature": 0.1,
            "response_format": fmt,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:video/mp4;base64,{video_b64}"},
                        },
                    ],
                }
            ],
        }
        if reasoning_effort and "lite" not in model.lower():
            body["reasoning_effort"] = reasoning_effort
        return body

    url = f"{OPENAI_BASE_URL}/chat/completions"
    backoffs = [3, 8, 15]
    use_strict = True
    last_exc: Optional[Exception] = None
    resp_json: Optional[Dict[str, Any]] = None

    attempt = 0
    while attempt <= len(backoffs):
        try:
            resp_json = _http_json("POST", url, key, payload=build_payload(use_strict), timeout=180)
            break
        except GeminiClientError as exc:
            last_exc = exc
            msg = str(exc)
            if use_strict and "Error HTTP 400" in msg and (
                "response_format" in msg or "json_schema" in msg or "schema" in msg.lower()
            ):
                use_strict = False
                continue
            retryable = any(
                token in msg
                for token in ("HTTP 429", "HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504", "Error de red/timeout")
            )
            if retryable and attempt < len(backoffs):
                time.sleep(backoffs[attempt])
                attempt += 1
                continue
            raise

    if resp_json is None:
        raise GeminiClientError(str(last_exc or "Error desconocido en chat/completions"))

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
