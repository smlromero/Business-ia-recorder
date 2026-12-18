"""Sincronización con Google Drive usando backend dual (`google_api` o `gdrive` CLI)."""

from __future__ import annotations

import csv
from dataclasses import dataclass
import io
import json
from pathlib import Path
import subprocess
from typing import Any, Dict, List, Optional

from .google_backend import GoogleDriveApiClient, resolve_google_backend


EXPECTED_COLUMNS = [
    "fecha",
    "hora_inicio",
    "hora_fin",
    "duracion_min",
    "tamano_mb",
    "calidad",
    "audio",
    "archivo",
    "ruta_completa",
    "subido_drive",
    "analizado_ia",
]


@dataclass
class IndexVideoRow:
    fecha: str
    hora_inicio: str
    hora_fin: str
    duracion_min: float
    tamano_mb: float
    calidad: str
    audio: str
    archivo: str
    ruta_completa: str
    subido_drive: str
    analizado_ia: str


def parse_index_csv(csv_text: str) -> List[IndexVideoRow]:
    """Parsea el esquema exacto de 11 columnas generado por TapoGrabador.cs."""
    cleaned = csv_text.lstrip("\ufeff")
    reader = csv.reader(io.StringIO(cleaned))
    rows: List[IndexVideoRow] = []
    first = True
    for cols in reader:
        if not cols or all(not c.strip() for c in cols):
            continue
        if first:
            first = False
            if cols[0].strip().lower() == "fecha":
                continue
        if len(cols) < 11:
            cols = cols + [""] * (11 - len(cols))
        try:
            dur = float(cols[3].strip() or "0")
        except ValueError:
            dur = 0.0
        try:
            size_mb = float(cols[4].strip() or "0")
        except ValueError:
            size_mb = 0.0
        rows.append(
            IndexVideoRow(
                fecha=cols[0].strip(),
                hora_inicio=cols[1].strip(),
                hora_fin=cols[2].strip(),
                duracion_min=dur,
                tamano_mb=size_mb,
                calidad=cols[5].strip(),
                audio=cols[6].strip(),
                archivo=cols[7].strip(),
                ruta_completa=cols[8].strip(),
                subido_drive=cols[9].strip().upper(),
                analizado_ia=cols[10].strip().upper(),
            )
        )
    return rows


def update_csv_analizado_ia(csv_text: str, archivo: str, new_status: str = "SI") -> str:
    """Actualiza la columna `analizado_ia` preservando las 11 columnas exactas, BOM UTF-8 y CRLF."""
    cleaned = csv_text.lstrip("\ufeff")
    reader = csv.reader(io.StringIO(cleaned))
    out_buf = io.StringIO()
    writer = csv.writer(out_buf, lineterminator="\r\n")

    wrote_header = False
    for row_idx, cols in enumerate(reader):
        if not cols:
            continue
        if row_idx == 0 and cols[0].strip().lower() == "fecha":
            writer.writerow(EXPECTED_COLUMNS if len(cols) < 11 else cols)
            wrote_header = True
            continue
        if not wrote_header:
            writer.writerow(EXPECTED_COLUMNS)
            wrote_header = True
        if len(cols) < 11:
            cols = cols + [""] * (11 - len(cols))
        if cols[7].strip().lower() == archivo.strip().lower():
            cols[10] = new_status
        writer.writerow(cols)

    return "\ufeff" + out_buf.getvalue()


class DriveSync:
    """Acceso controlado a `Grabaciones_Negocio/` en Google Drive (`google_api` o `gdrive` CLI)."""

    def __init__(self, root_folder_id: str, backend: str = "auto", credentials_file: str = ""):
        if not root_folder_id:
            raise ValueError("Falta driveFolderId en la configuración.")
        self.root_folder_id = root_folder_id
        self.backend = resolve_google_backend(backend, credentials_file)
        self._api_client: Optional[GoogleDriveApiClient] = (
            GoogleDriveApiClient(credentials_file) if self.backend == "google_api" else None
        )

    @staticmethod
    def _run_gdrive(args: List[str]) -> str:
        proc = subprocess.run(
            ["gdrive"] + args,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Error ejecutando `gdrive {' '.join(args)}`: {proc.stderr.strip() or proc.stdout.strip()}"
            )
        return proc.stdout

    def list_folder_items(self, folder_id: str) -> List[Dict[str, Any]]:
        if self._api_client is not None:
            return self._api_client.list_folder_items(folder_id)
        out = self._run_gdrive(["readonly", "ls", folder_id, "--json"])
        data = json.loads(out or "[]")
        if isinstance(data, dict):
            return list(data.get("files", []))
        if isinstance(data, list):
            return data
        return []

    def find_child_id(self, parent_id: str, name: str) -> Optional[str]:
        for item in self.list_folder_items(parent_id):
            if str(item.get("name", "")).strip().lower() == name.strip().lower():
                return str(item.get("id", ""))
        return None

    def get_video_metadata(self, fecha: str, archivo: str) -> Optional[Dict[str, Any]]:
        """Devuelve metadatos (`id`, `name`, `size`, `modifiedTime`) del video en Drive o `None`."""
        day_folder_id = self.find_child_id(self.root_folder_id, fecha)
        if not day_folder_id:
            return None
        target = archivo.strip().lower()
        for item in self.list_folder_items(day_folder_id):
            if str(item.get("name", "")).strip().lower() == target:
                return {
                    "id": str(item.get("id", "")),
                    "name": str(item.get("name", "")),
                    "size": item.get("size"),
                    "modifiedTime": item.get("modifiedTime"),
                }
        return None

    def download_text_file(self, file_id: str, dest_path: Path) -> str:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        if self._api_client is not None:
            self._api_client.download_file(file_id, dest_path)
        else:
            self._run_gdrive(["readonly", "download", file_id, "--out", str(dest_path)])
        return dest_path.read_text(encoding="utf-8")

    def read_index_general(self, work_dir: Path) -> tuple[Optional[str], List[IndexVideoRow], str]:
        idx_id = self.find_child_id(self.root_folder_id, "indice_general.csv")
        if not idx_id:
            return None, [], ""
        local_csv = work_dir / "indice_general.csv"
        raw = self.download_text_file(idx_id, local_csv)
        return idx_id, parse_index_csv(raw), raw

    def download_video(self, fecha: str, archivo: str, dest_path: Path) -> Path:
        day_folder_id = self.find_child_id(self.root_folder_id, fecha)
        if not day_folder_id:
            raise FileNotFoundError(f"No existe la carpeta del día '{fecha}' en Google Drive.")
        video_id = self.find_child_id(day_folder_id, archivo)
        if not video_id:
            raise FileNotFoundError(f"No se encontró '{archivo}' en Drive ({fecha}/).")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        if self._api_client is not None:
            self._api_client.download_file(video_id, dest_path)
        else:
            self._run_gdrive(["readonly", "download", video_id, "--out", str(dest_path)])
        return dest_path

    def _update_csv_file(self, file_id: str, local_path: Path) -> None:
        if self._api_client is not None:
            self._api_client.update_text_file(file_id, local_path, mime_type="text/csv")
        else:
            self._run_gdrive(["mutate", "update", file_id, str(local_path)])

    def mark_video_analyzed(self, fecha: str, archivo: str, work_dir: Path, status: str = "SI") -> None:
        # 1. Actualizar indice_general.csv
        main_id, _, main_raw = self.read_index_general(work_dir)
        if main_id and main_raw:
            updated_main = update_csv_analizado_ia(main_raw, archivo, status)
            main_path = work_dir / "indice_general_updated.csv"
            main_path.write_text(updated_main, encoding="utf-8")
            self._update_csv_file(main_id, main_path)

        # 2. Actualizar YYYY-MM-DD/indice_YYYY-MM-DD.csv
        day_folder_id = self.find_child_id(self.root_folder_id, fecha)
        if day_folder_id:
            day_csv_name = f"indice_{fecha}.csv"
            day_csv_id = self.find_child_id(day_folder_id, day_csv_name)
            if day_csv_id:
                local_day = work_dir / day_csv_name
                day_raw = self.download_text_file(day_csv_id, local_day)
                updated_day = update_csv_analizado_ia(day_raw, archivo, status)
                day_path_up = work_dir / f"indice_{fecha}_updated.csv"
                day_path_up.write_text(updated_day, encoding="utf-8")
                self._update_csv_file(day_csv_id, day_path_up)
