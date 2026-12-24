"""Planificador determinista de carriles, zonas horarias y defensa de 3 capas."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from .drive_sync import IndexVideoRow


LIMA_TZ = ZoneInfo("America/Lima")
PACIFIC_TZ = ZoneInfo("America/Los_Angeles")


class SchedulePhase(str, Enum):
    FREE_ONLY_24_7 = "FREE_ONLY_24_7"


@dataclass
class DispatchPlan:
    action: str  # "DISPATCH" | "WAIT_FOR_RESET" | "IDLE"
    lane: str  # "LANE_1_HOY" | "LANE_2_BACKLOG" | "NONE"
    rows: List[IndexVideoRow]
    allow_paid_fallback: bool
    reason: str


def _to_lima(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=LIMA_TZ)
    return dt.astimezone(LIMA_TZ)


def get_operational_date(now_lima: datetime, video_fecha: Optional[str] = None) -> str:
    """Devuelve YYYY-MM-DD según la fecha calendario de grabación en America/Lima (corte 00:00)."""
    cleaned_fecha = str(video_fecha or "").strip()
    if cleaned_fecha:
        return cleaned_fecha
    return _to_lima(now_lima).date().isoformat()


def get_pacific_quota_day(now_dt: datetime) -> str:
    """Devuelve YYYY-MM-DD en America/Los_Angeles para detectar el reinicio de cuota Free."""
    aware = _to_lima(now_dt)
    return aware.astimezone(PACIFIC_TZ).date().isoformat()


def evaluate_schedule_phase(now_lima: datetime) -> SchedulePhase:
    """Operación continua 24/7 en modo Free-only (sin corte 03:20-03:45 ni rescate pago)."""
    _ = _to_lima(now_lima)
    return SchedulePhase.FREE_ONLY_24_7


def split_lanes(
    rows: List[IndexVideoRow],
    processed_videos: Set[str],
    operational_date: str,
) -> Tuple[List[IndexVideoRow], List[IndexVideoRow]]:
    """Capa 1: filtra elegibles (excluyendo `analizado_ia == SI` y cualquier fila presente en `Videos_Procesados!A2:A`, incluido `PROCESADO_PASO1`) y separa HOY (fecha == operational_date, 24 h) de BACKLOG."""
    lane1: List[IndexVideoRow] = []
    lane2: List[IndexVideoRow] = []

    for row in rows:
        if row.subido_drive.strip().upper() != "SI":
            continue
        if row.analizado_ia.strip().upper() == "SI":
            continue
        if row.archivo in processed_videos:
            continue

        if row.fecha == operational_date:
            lane1.append(row)
        else:
            lane2.append(row)

    lane1.sort(key=lambda r: (r.fecha, r.hora_inicio, r.archivo))
    lane2.sort(key=lambda r: (r.fecha, r.hora_inicio, r.archivo))
    return lane1, lane2


def _take_batch(rows: List[IndexVideoRow], max_duration_min: float) -> List[IndexVideoRow]:
    batch: List[IndexVideoRow] = []
    acc = 0.0
    for r in rows:
        if batch and acc + r.duracion_min > max_duration_min:
            break
        batch.append(r)
        acc += r.duracion_min
    return batch


def select_next_dispatch(
    lane1_rows: List[IndexVideoRow],
    lane2_rows: List[IndexVideoRow],
    now_lima: datetime,
    phase: SchedulePhase = SchedulePhase.FREE_ONLY_24_7,
    group_hours: float = 1.5,
    max_group_active_min: float = 95.0,
    max_wait_before_flush_min: int = 150,
    latest_lane1_upload_time: Optional[datetime] = None,
    latest_video_activity_lima: Optional[datetime] = None,
    daily_flush_time: str = "23:30",
    inactivity_flush_min: int = 90,
    free_rpd_exhausted: bool = False,
) -> DispatchPlan:
    """Planifica paquetes de 90 min (tope 95 min) en modo Free-only 24/7 con flush diario/inactividad."""
    _ = phase
    target_min = max(1.0, float(group_hours) * 60.0)
    batch_cap_min = max(target_min, float(max_group_active_min))
    local_now = _to_lima(now_lima)

    total_lane1_min = sum(r.duracion_min for r in lane1_rows)
    wait_exceeded = False
    if lane1_rows and latest_lane1_upload_time is not None:
        elapsed_min = (local_now - _to_lima(latest_lane1_upload_time)).total_seconds() / 60.0
        wait_exceeded = elapsed_min >= max_wait_before_flush_min

    inactivity_flush = False
    if lane1_rows and inactivity_flush_min > 0 and latest_video_activity_lima is not None:
        elapsed_inact = (local_now - _to_lima(latest_video_activity_lima)).total_seconds() / 60.0
        inactivity_flush = elapsed_inact >= float(inactivity_flush_min)

    daily_flush = False
    clean_flush_time = str(daily_flush_time or "").strip()
    if lane1_rows and clean_flush_time and local_now.strftime("%H:%M") >= clean_flush_time:
        daily_flush = True

    if lane1_rows and (total_lane1_min >= target_min or wait_exceeded or inactivity_flush or daily_flush):
        if free_rpd_exhausted:
            return DispatchPlan(
                action="WAIT_FOR_RESET",
                lane="LANE_1_HOY",
                rows=[],
                allow_paid_fallback=False,
                reason="RPD Free agotado; esperando reset pasivo en America/Los_Angeles.",
            )
        batch = _take_batch(lane1_rows, batch_cap_min)
        if total_lane1_min >= target_min:
            reason = f"Paquete 90 min listo ({total_lane1_min:.1f} min >= {target_min:.1f} min)."
        elif daily_flush:
            reason = f"Flush diario automático ({clean_flush_time}) para bloque parcial ({total_lane1_min:.1f} min)."
        elif inactivity_flush:
            reason = f"Flush por inactividad (>= {inactivity_flush_min} min) para bloque parcial ({total_lane1_min:.1f} min)."
        else:
            reason = f"Flush Carril 1 por espera máxima (>= {max_wait_before_flush_min} min)."
        return DispatchPlan(
            action="DISPATCH",
            lane="LANE_1_HOY",
            rows=batch,
            allow_paid_fallback=False,
            reason=reason,
        )

    if lane2_rows:
        if free_rpd_exhausted:
            return DispatchPlan(
                action="WAIT_FOR_RESET",
                lane="LANE_2_BACKLOG",
                rows=[],
                allow_paid_fallback=False,
                reason="RPD Free agotado; backlog pausado hasta reset en America/Los_Angeles.",
            )
        batch = _take_batch(lane2_rows, batch_cap_min)
        return DispatchPlan(
            action="DISPATCH",
            lane="LANE_2_BACKLOG",
            rows=batch,
            allow_paid_fallback=False,
            reason="Drenando backlog de días anteriores en modo Free.",
        )

    return DispatchPlan(
        action="IDLE",
        lane="NONE",
        rows=[],
        allow_paid_fallback=False,
        reason="Carril 1 acumulando hacia 90 min y sin backlog.",
    )


def _parse_iso_utc(ts: str) -> datetime:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def validate_drive_file_ready(
    row: IndexVideoRow,
    metadata: Optional[Dict[str, Any]],
    now_utc: datetime,
    min_age_sec: int = 120,
) -> Tuple[bool, str]:
    """Capa 2: valida existencia, tamaño > 0, coherencia con tamano_mb y antigüedad en Drive."""
    if not metadata:
        return False, "Archivo no encontrado en Drive."

    try:
        size_bytes = int(metadata.get("size", 0) or 0)
    except (TypeError, ValueError):
        return False, "Metadato size inválido en Drive."

    if size_bytes <= 0:
        return False, "Archivo con tamaño 0 en Drive."

    if row.tamano_mb > 0:
        expected_bytes = row.tamano_mb * 1024.0 * 1024.0
        tolerance = max(expected_bytes * 0.15, 1024.0 * 1024.0)
        if abs(size_bytes - expected_bytes) > tolerance:
            return (
                False,
                f"Tamaño inconsistente: Drive={size_bytes} B vs CSV={expected_bytes:.0f} B.",
            )

    mod_raw = metadata.get("modifiedTime")
    if not mod_raw:
        return False, "Falta modifiedTime en metadatos de Drive."

    try:
        mod_dt = _parse_iso_utc(str(mod_raw))
    except ValueError:
        return False, f"modifiedTime inválido: {mod_raw!r}"

    now_aware = now_utc.replace(tzinfo=timezone.utc) if now_utc.tzinfo is None else now_utc.astimezone(timezone.utc)
    age_sec = (now_aware - mod_dt).total_seconds()
    if age_sec < min_age_sec:
        return False, f"Archivo demasiado reciente en Drive ({age_sec:.0f}s < {min_age_sec}s)."

    return True, "OK"


def validate_local_video_integrity(video_path: Path) -> Tuple[bool, str]:
    """Capa 3: verifica con PyAV que el .mp4 local tenga pista de video legible y duración > 0."""
    if not video_path.is_file():
        return False, f"No existe el archivo local: {video_path}"
    try:
        import av  # import diferido
    except ImportError as exc:
        return False, f"PyAV no disponible: {exc}"

    try:
        with av.open(str(video_path)) as container:
            if not container.streams.video:
                return False, "El archivo no contiene pista de video."
            duration = container.duration
            if duration is None or duration <= 0:
                return False, "El archivo tiene duración <= 0."
    except Exception as exc:
        return False, f"Error abriendo video con PyAV: {exc}"

    return True, "OK"


class LockAcquisitionError(RuntimeError):
    """Error lanzado cuando ya existe un archivo .lock activo de otra ejecución."""


class ProcessLock:
    """Context manager multiplataforma con creación atómica (`O_CREAT | O_EXCL`) para evitar paralelismo."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = Path(lock_path)
        self._acquired = False

    def __enter__(self) -> "ProcessLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            fd = os.open(str(self.lock_path), flags, 0o644)
        except FileExistsError as exc:
            raise LockAcquisitionError(
                f"Ya existe una ejecución activa (candado ocupado: {self.lock_path})."
            ) from exc
        except OSError as exc:
            raise LockAcquisitionError(
                f"No se pudo adquirir el candado {self.lock_path}: {exc}"
            ) from exc

        try:
            payload = f"pid={os.getpid()}\ntimestamp={datetime.now(timezone.utc).isoformat()}\n"
            os.write(fd, payload.encode("utf-8"))
        finally:
            os.close(fd)

        self._acquired = True
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self._acquired:
            try:
                self.lock_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._acquired = False
