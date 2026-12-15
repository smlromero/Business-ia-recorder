"""Cliente REST ligero para Gemini Files API + generateContent (sin dependencias externas)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import time
from typing import Any, Dict, Optional
import urllib.error
import urllib.request


BASE_URL = "https://generativelanguage.googleapis.com"
CHUNK_SIZE = 8 * 1024 * 1024  # 8 MiB (múltiplo válido para resumable upload)


class GeminiClientError(RuntimeError):
    """Error controlado al comunicarse con Gemini API."""


def get_api_key(explicit_key: Optional[str] = None) -> str:
    key = (explicit_key if explicit_key is not None else os.environ.get("GEMINI_API_KEY", "")).strip()
    if not key:
        raise GeminiClientError(
            "Falta la variable de entorno GEMINI_API_KEY. Guárdala antes de ejecutar el análisis con IA."
        )
    return key


def _http_json(
    method: str,
    url: str,
    api_key: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: int = 120,
) -> Dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "x-goog-api-key": api_key,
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
    except urllib.error.URLError as exc:
        raise GeminiClientError(f"Error de red conectando con Gemini API: {exc.reason}") from exc


def validate_api_key(api_key: Optional[str] = None) -> None:
    """Comprueba rápidamente que GEMINI_API_KEY sea aceptada por generativelanguage.googleapis.com."""
    key = get_api_key(api_key)
    try:
        _http_json("GET", f"{BASE_URL}/v1beta/models?pageSize=1", key, timeout=20)
    except GeminiClientError as exc:
        msg = str(exc)
        if "API_KEY_INVALID" in msg or "Error HTTP 400" in msg or "Error HTTP 401" in msg or "Error HTTP 403" in msg:
            raise GeminiClientError(
                "La GEMINI_API_KEY configurada fue rechazada por Gemini API (API_KEY_INVALID). "
                "Genera o copia una clave válida de Google AI Studio (AIza...) sin espacios."
            ) from exc
        raise


def upload_video_resumable(file_path: str | Path, display_name: str, api_key: str) -> str:
    """Sube un clip MP4 por bloques (streaming en disco) y espera hasta estado ACTIVE."""
    path = Path(file_path)
    if not path.is_file():
        raise GeminiClientError(f"No existe el archivo a subir: {path}")
    file_size = path.stat().st_size
    if file_size <= 0:
        raise GeminiClientError(f"El archivo a subir está vacío: {path}")

    start_url = f"{BASE_URL}/upload/v1beta/files"
    start_body = json.dumps({"file": {"display_name": display_name}}).encode("utf-8")
    start_headers = {
        "x-goog-api-key": api_key,
        "X-Goog-Upload-Protocol": "resumable",
        "X-Goog-Upload-Command": "start",
        "X-Goog-Upload-Header-Content-Length": str(file_size),
        "X-Goog-Upload-Header-Content-Type": "video/mp4",
        "Content-Type": "application/json",
    }
    start_req = urllib.request.Request(start_url, data=start_body, headers=start_headers, method="POST")

    upload_url: Optional[str] = None
    try:
        with urllib.request.urlopen(start_req, timeout=60) as resp:
            for k, v in resp.headers.items():
                if k.lower() == "x-goog-upload-url":
                    upload_url = v
                    break
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise GeminiClientError(f"Error iniciando subida resumable ({exc.code}): {body[:300]}") from exc
    except urllib.error.URLError as exc:
        raise GeminiClientError(f"Error de red iniciando subida resumable: {exc.reason}") from exc

    if not upload_url:
        raise GeminiClientError("Gemini Files API no devolvió la URL de subida resumable.")

    file_meta: Dict[str, Any] = {}
    offset = 0
    with path.open("rb") as fh:
        while offset < file_size:
            chunk = fh.read(CHUNK_SIZE)
            if not chunk:
                break
            next_offset = offset + len(chunk)
            is_last = next_offset >= file_size
            cmd = "upload, finalize" if is_last else "upload"

            chunk_headers = {
                "x-goog-api-key": api_key,
                "Content-Length": str(len(chunk)),
                "X-Goog-Upload-Offset": str(offset),
                "X-Goog-Upload-Command": cmd,
            }
            req = urllib.request.Request(upload_url, data=chunk, headers=chunk_headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=180) as resp:
                    raw = resp.read().decode("utf-8")
                    if is_last and raw:
                        file_meta = json.loads(raw)
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                raise GeminiClientError(f"Error subiendo bloque de video ({exc.code}): {body[:300]}") from exc
            except urllib.error.URLError as exc:
                raise GeminiClientError(f"Error de red subiendo bloque de video: {exc.reason}") from exc

            offset = next_offset

    file_obj = file_meta.get("file", file_meta)
    file_name = file_obj.get("name", "")
    file_uri = file_obj.get("uri", "")
    state = file_obj.get("state", "")
    if not file_name or not file_uri:
        raise GeminiClientError(f"Respuesta inesperada al finalizar subida: {file_meta}")

    deadline = time.monotonic() + 240.0
    while state != "ACTIVE":
        if state == "FAILED":
            raise GeminiClientError(f"Gemini falló procesando el video remoto {file_name}.")
        if time.monotonic() >= deadline:
            raise GeminiClientError(f"Tiempo agotado esperando que {file_name} pase a estado ACTIVE.")
        time.sleep(2.5)
        info = _http_json("GET", f"{BASE_URL}/v1beta/{file_name}", api_key, timeout=30)
        file_obj = info.get("file", info)
        state = file_obj.get("state", "")
        file_uri = file_obj.get("uri", file_uri)

    return file_name, file_uri  # type: ignore[return-value]


def delete_remote_file(file_name: str, api_key: str) -> None:
    if not file_name:
        return
    try:
        _http_json("DELETE", f"{BASE_URL}/v1beta/{file_name}", api_key, timeout=30)
    except Exception:
        pass


def analyze_video_clip(
    file_path: str | Path,
    prompt: str,
    response_schema: Dict[str, Any],
    model: str = "gemini-2.5-flash",
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Sube un clip MP4, ejecuta generateContent con JSON estructurado y borra el archivo remoto."""
    key = get_api_key(api_key)
    path = Path(file_path)
    remote_name = ""
    try:
        remote_name, remote_uri = upload_video_resumable(path, path.name, key)

        payload: Dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "file_data": {
                                "mime_type": "video/mp4",
                                "file_uri": remote_uri,
                            }
                        },
                        {"text": prompt},
                    ],
                }
            ],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
                "responseSchema": response_schema,
            },
        }

        url = f"{BASE_URL}/v1beta/models/{model}:generateContent"
        backoffs = [2, 5, 10]
        last_exc: Optional[Exception] = None
        resp_json: Optional[Dict[str, Any]] = None

        for attempt in range(len(backoffs) + 1):
            try:
                resp_json = _http_json("POST", url, key, payload=payload, timeout=240)
                break
            except GeminiClientError as exc:
                last_exc = exc
                msg = str(exc)
                retryable = any(code in msg for code in ("HTTP 429", "HTTP 500", "HTTP 503", "HTTP 504"))
                if retryable and attempt < len(backoffs):
                    time.sleep(backoffs[attempt])
                    continue
                raise

        if resp_json is None:
            raise GeminiClientError(str(last_exc or "Error desconocido en generateContent"))

        candidates = resp_json.get("candidates", [])
        if not candidates:
            raise GeminiClientError(f"Gemini no devolvió candidatos: {resp_json}")
        parts = candidates[0].get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
        if not text:
            raise GeminiClientError(f"Respuesta vacía de Gemini: {resp_json}")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise GeminiClientError(f"Gemini no devolvió JSON válido: {text[:300]}") from exc
    finally:
        if remote_name:
            delete_remote_file(remote_name, key)
