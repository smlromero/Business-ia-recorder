"""Backend oficial de Google Drive API v3 y Google Sheets API v4 (Service Account)."""

from __future__ import annotations

import io
import os
from pathlib import Path
from typing import Any, Dict, List


DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]


def resolve_credentials_path(credentials_file: str = "") -> str:
    """Resuelve la ruta al JSON de Service Account desde config o variables de entorno."""
    candidates = [
        credentials_file,
        os.environ.get("FASE2_GOOGLE_CREDENTIALS_FILE", ""),
        os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", ""),
    ]
    for cand in candidates:
        cleaned = str(cand or "").strip()
        if cleaned:
            return cleaned
    return ""


def resolve_google_backend(backend: str = "auto", credentials_file: str = "") -> str:
    """Resuelve el backend a usar (`google_api` o `cli`)."""
    mode = str(backend or "auto").strip().lower()
    if mode in ("google_api", "cli"):
        return mode
    if mode != "auto":
        raise ValueError(f"google_backend inválido: {backend!r} (usa auto|google_api|cli)")

    creds_path = resolve_credentials_path(credentials_file)
    if creds_path and Path(creds_path).is_file():
        return "google_api"
    return "cli"


def _build_service(api_name: str, api_version: str, scopes: List[str], credentials_file: str = "") -> Any:
    """Construye un cliente de Google API con imports diferidos para no exigir dependencias en modo CLI."""
    creds_path = resolve_credentials_path(credentials_file)
    if not creds_path:
        raise FileNotFoundError(
            "No se especificó archivo de credenciales Service Account "
            "(googleCredentialsFile / FASE2_GOOGLE_CREDENTIALS_FILE / GOOGLE_APPLICATION_CREDENTIALS)."
        )
    path_obj = Path(creds_path)
    if not path_obj.is_file():
        raise FileNotFoundError(f"No existe el archivo de credenciales Service Account: {path_obj}")

    from google.oauth2 import service_account  # type: ignore[import-untyped]
    from googleapiclient.discovery import build  # type: ignore[import-untyped]

    creds = service_account.Credentials.from_service_account_file(str(path_obj), scopes=scopes)
    return build(api_name, api_version, credentials=creds, cache_discovery=False)


class GoogleDriveApiClient:
    """Cliente ligero de Google Drive API v3 con descarga en streaming."""

    def __init__(self, credentials_file: str = ""):
        self.credentials_file = credentials_file
        self._service: Any = None

    def _get_service(self) -> Any:
        if self._service is None:
            self._service = _build_service("drive", "v3", DRIVE_SCOPES, self.credentials_file)
        return self._service

    def list_folder_items(self, folder_id: str) -> List[Dict[str, Any]]:
        service = self._get_service()
        items: List[Dict[str, Any]] = []
        page_token: str | None = None
        query = f"'{folder_id}' in parents and trashed = false"
        while True:
            resp = (
                service.files()
                .list(
                    q=query,
                    pageSize=1000,
                    pageToken=page_token,
                    fields="nextPageToken, files(id, name, size, modifiedTime, mimeType)",
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
            items.extend(resp.get("files", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return items

    def download_file(self, file_id: str, dest_path: Path) -> Path:
        from googleapiclient.http import MediaIoBaseDownload  # type: ignore[import-untyped]

        service = self._get_service()
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
        with dest_path.open("wb") as fh:
            downloader = MediaIoBaseDownload(fh, request, chunksize=4 * 1024 * 1024)
            done = False
            while not done:
                _, done = downloader.next_chunk()
        return dest_path

    def update_text_file(self, file_id: str, local_path: Path, mime_type: str = "text/csv") -> None:
        from googleapiclient.http import MediaFileUpload  # type: ignore[import-untyped]

        service = self._get_service()
        media = MediaFileUpload(str(local_path), mimetype=mime_type, resumable=False)
        service.files().update(
            fileId=file_id,
            media_body=media,
            supportsAllDrives=True,
        ).execute()


class GoogleSheetsApiClient:
    """Cliente de Google Sheets API v4 con evaluación de fórmulas (`USER_ENTERED`)."""

    def __init__(self, credentials_file: str = ""):
        self.credentials_file = credentials_file
        self._service: Any = None

    def _get_service(self) -> Any:
        if self._service is None:
            self._service = _build_service("sheets", "v4", SHEETS_SCOPES, self.credentials_file)
        return self._service

    def read_range(self, spreadsheet_id: str, range_a1: str) -> List[List[Any]]:
        service = self._get_service()
        resp = (
            service.spreadsheets()
            .values()
            .get(spreadsheetId=spreadsheet_id, range=range_a1)
            .execute()
        )
        return list(resp.get("values", []))

    def batch_ops(self, spreadsheet_id: str, ops: List[Dict[str, Any]]) -> None:
        if not ops:
            return
        service = self._get_service()
        values_api = service.spreadsheets().values()
        for op in ops:
            kind = str(op.get("op", "")).strip().lower()
            range_a1 = str(op.get("range", "")).strip()
            data = op.get("data", [])
            if not range_a1:
                continue
            if kind == "write":
                values_api.update(
                    spreadsheetId=spreadsheet_id,
                    range=range_a1,
                    valueInputOption="USER_ENTERED",
                    body={"values": data},
                ).execute()
            elif kind == "append":
                values_api.append(
                    spreadsheetId=spreadsheet_id,
                    range=range_a1,
                    valueInputOption="USER_ENTERED",
                    insertDataOption="INSERT_ROWS",
                    body={"values": data},
                ).execute()
            else:
                raise ValueError(f"Operación de Sheets no soportada: {kind!r}")
