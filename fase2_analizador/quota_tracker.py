"""Telemetría de cuota, pacing para Free Tier y control de reintentos por archivo."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import time
from typing import Callable, Dict, Optional, Tuple
from zoneinfo import ZoneInfo


LIMA_TZ = ZoneInfo("America/Lima")
PACIFIC_TZ = ZoneInfo("America/Los_Angeles")


def _default_now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_aware(dt: datetime, default_tz: ZoneInfo = LIMA_TZ) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=default_tz)
    return dt


class QuotaTelemetryLogger:
    """Registra eventos de cuota en JSONL diario (America/Lima) y reinicia contadores en America/Los_Angeles."""

    def __init__(
        self,
        log_dir: Path,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.log_dir = Path(log_dir)
        self._now_fn = now_fn or _default_now_utc
        self._current_pacific_day: Optional[str] = None
        self.free_success_count_today: int = 0
        self.first_block_time: Optional[str] = None

    def _maybe_reset_daily(self, now_dt: datetime) -> None:
        pacific_day = now_dt.astimezone(PACIFIC_TZ).date().isoformat()
        if self._current_pacific_day is None:
            self._current_pacific_day = pacific_day
        elif pacific_day != self._current_pacific_day:
            self._current_pacific_day = pacific_day
            self.free_success_count_today = 0
            self.first_block_time = None

    def log_event(
        self,
        key_type: str,
        outcome: str,
        detail: str = "",
    ) -> Dict[str, object]:
        now_dt = _ensure_aware(self._now_fn(), timezone.utc)
        self._maybe_reset_daily(now_dt)

        now_lima = now_dt.astimezone(LIMA_TZ)
        if key_type == "FREE":
            if outcome == "OK":
                self.free_success_count_today += 1
            elif outcome in ("RPM_429", "RPD_EXHAUSTED") and self.first_block_time is None:
                self.first_block_time = now_lima.isoformat(timespec="seconds")

        record: Dict[str, object] = {
            "timestamp": now_lima.isoformat(timespec="seconds"),
            "key_type": key_type,
            "outcome": outcome,
            "free_success_count_today": self.free_success_count_today,
            "first_block_time": self.first_block_time,
            "detail": detail,
        }

        self.log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.log_dir / f"quota_stats_{now_lima.date().isoformat()}.jsonl"
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record


class FreeTierPacer:
    """Espaciado inicio-a-inicio exclusivo para llamadas FREE; nunca pausa en PAID_FLEX."""

    def __init__(
        self,
        min_interval_sec: float = 60.0,
        monotonic_fn: Optional[Callable[[], float]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
    ) -> None:
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self._monotonic_fn = monotonic_fn or time.monotonic
        self._sleep_fn = sleep_fn or time.sleep
        self._last_free_start: Optional[float] = None

    def wait_if_needed(self, key_type: str = "FREE") -> float:
        if key_type != "FREE":
            return 0.0

        now = self._monotonic_fn()
        waited = 0.0
        if self._last_free_start is not None and self.min_interval_sec > 0.0:
            elapsed = now - self._last_free_start
            wait = max(0.0, self.min_interval_sec - elapsed)
            if wait > 0.0:
                self._sleep_fn(wait)
                waited = wait
                now = self._monotonic_fn()

        self._last_free_start = now
        return waited


class FileRetryStore:
    """Persiste en JSON ligero los fallos consecutivos de integridad/apertura por archivo."""

    def __init__(self, state_path: Path, max_retries: int = 3) -> None:
        self.state_path = Path(state_path)
        self.max_retries = max(1, int(max_retries))
        self._counts: Dict[str, int] = self._load()

    def _load(self) -> Dict[str, int]:
        if not self.state_path.is_file():
            return {}
        try:
            with self.state_path.open("r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                return {str(k): int(v) for k, v in raw.items()}
        except (OSError, ValueError, TypeError):
            pass
        return {}

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with self.state_path.open("w", encoding="utf-8") as fh:
            json.dump(self._counts, fh, ensure_ascii=False, indent=2)

    def get_count(self, archivo: str) -> int:
        return self._counts.get(archivo, 0)

    def record_failure(self, archivo: str) -> Tuple[int, bool]:
        count = self._counts.get(archivo, 0) + 1
        self._counts[archivo] = count
        self._save()
        return count, count >= self.max_retries

    def clear(self, archivo: str) -> None:
        if archivo in self._counts:
            del self._counts[archivo]
            self._save()
