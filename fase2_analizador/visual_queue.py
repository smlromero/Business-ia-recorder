"""Cola persistente atómica para clips pendientes de Carril 2 (`data/cola_carril2.json`)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo


REPO_ROOT = Path(__file__).resolve().parent.parent
LIMA_TZ = ZoneInfo("America/Lima")


def resolve_visual_queue_path(raw_path: str = "data/cola_carril2.json") -> Path:
    """Resuelve rutas relativas de la cola respecto a la raíz del repositorio."""
    cleaned = str(raw_path or "data/cola_carril2.json").strip() or "data/cola_carril2.json"
    p = Path(cleaned)
    return p if p.is_absolute() else (REPO_ROOT / p).resolve()


def compute_clip_uid(
    archivo_origen: str,
    fecha_video: str,
    inicio_s: float,
    fin_s: float,
) -> str:
    """Genera una clave determinista `vq_<sha256[:24]>` para idempotencia de cola."""
    raw_file = str(archivo_origen or "").strip()
    archivo_norm = re.split(r"[\\/]", raw_file)[-1].lower() if raw_file else ""
    fecha_norm = str(fecha_video or "").strip()
    ini_int = int(round(max(0.0, float(inicio_s))))
    fin_int = int(round(max(float(ini_int), float(fin_s))))
    canonical = f"vq1|{archivo_norm}|{fecha_norm}|{ini_int}|{fin_int}"
    return "vq_" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


@dataclass
class QueuedVisualClip:
    clip_uid: str
    archivo_origen: str
    inicio_s: float
    fin_s: float
    duracion_s: float
    hipotesis_json: Optional[Any] = None
    motivos_pendientes: List[str] = field(default_factory=list)
    op_date: str = ""
    bloque_metadata: Dict[str, Any] = field(default_factory=dict)
    encolado_en: str = ""
    intentos_carril2: int = 0
    ultimo_error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "QueuedVisualClip":
        ini = float(raw.get("inicio_s", 0.0) or 0.0)
        fin = max(ini, float(raw.get("fin_s", ini) or ini))
        dur = float(raw.get("duracion_s", round(fin - ini, 2)) or round(fin - ini, 2))
        meta = raw.get("bloque_metadata")
        return cls(
            clip_uid=str(raw.get("clip_uid") or "").strip(),
            archivo_origen=str(raw.get("archivo_origen") or "").strip(),
            inicio_s=round(ini, 2),
            fin_s=round(fin, 2),
            duracion_s=round(dur, 2),
            hipotesis_json=raw.get("hipotesis_json"),
            motivos_pendientes=[str(m) for m in (raw.get("motivos_pendientes") or []) if str(m).strip()],
            op_date=str(raw.get("op_date") or "").strip(),
            bloque_metadata=dict(meta) if isinstance(meta, dict) else {},
            encolado_en=str(raw.get("encolado_en") or "").strip(),
            intentos_carril2=int(raw.get("intentos_carril2", 0) or 0),
            ultimo_error=str(raw.get("ultimo_error") or "").strip(),
        )


def _merge_queued_windows(
    items: Sequence[QueuedVisualClip],
    merge_gap_sec: float = 0.0,
    max_merged_sec: float = 150.0,
) -> List[Dict[str, Any]]:
    """Agrupa y fusiona ventanas solapadas dentro del mismo `archivo_origen` (sin requerir PyAV)."""
    if not items:
        return []
    ordered = sorted(
        items,
        key=lambda c: (
            c.op_date,
            str(c.bloque_metadata.get("hora_inicio_bloque") or ""),
            c.archivo_origen,
            c.inicio_s,
        ),
    )
    merged: List[Dict[str, Any]] = []
    for clip in ordered:
        hyps = (
            list(clip.hipotesis_json)
            if isinstance(clip.hipotesis_json, list)
            else ([clip.hipotesis_json] if isinstance(clip.hipotesis_json, dict) else [])
        )
        if (
            merged
            and merged[-1]["archivo_origen"] == clip.archivo_origen
            and clip.inicio_s <= (float(merged[-1]["fin_s"]) + float(merge_gap_sec))
            and (max(float(merged[-1]["fin_s"]), clip.fin_s) - float(merged[-1]["inicio_s"])) <= float(max_merged_sec)
        ):
            cur = merged[-1]
            cur["fin_s"] = round(max(float(cur["fin_s"]), clip.fin_s), 2)
            cur["duracion_s"] = round(cur["fin_s"] - float(cur["inicio_s"]), 2)
            if clip.clip_uid and clip.clip_uid not in cur["source_clip_uids"]:
                cur["source_clip_uids"].append(clip.clip_uid)
            for m in clip.motivos_pendientes:
                if m and m not in cur["motivos_pendientes"]:
                    cur["motivos_pendientes"].append(m)
            cur["hipotesis_list"].extend(hyps)
            if not cur["bloque_metadata"].get("cached_clip_path") and clip.bloque_metadata.get("cached_clip_path"):
                cur["bloque_metadata"]["cached_clip_path"] = clip.bloque_metadata["cached_clip_path"]
        else:
            merged.append(
                {
                    "clip_uid": clip.clip_uid,
                    "source_clip_uids": [clip.clip_uid] if clip.clip_uid else [],
                    "archivo_origen": clip.archivo_origen,
                    "inicio_s": round(clip.inicio_s, 2),
                    "fin_s": round(clip.fin_s, 2),
                    "duracion_s": round(max(0.0, clip.fin_s - clip.inicio_s), 2),
                    "hipotesis_list": hyps,
                    "motivos_pendientes": list(clip.motivos_pendientes),
                    "op_date": clip.op_date,
                    "bloque_metadata": dict(clip.bloque_metadata),
                    "encolado_en": clip.encolado_en,
                }
            )
    return merged


class VisualQueueStore:
    """Almacén persistente atómico (`.tmp` + `os.replace`) para la cola de Carril 2."""

    def __init__(self, queue_path: str | Path, dry_run: bool = False) -> None:
        self.queue_path = resolve_visual_queue_path(str(queue_path))
        self.dry_run = bool(dry_run)

    def load(self) -> List[QueuedVisualClip]:
        if not self.queue_path.is_file():
            return []
        try:
            raw = json.loads(self.queue_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return []
        entries = raw.get("items", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        result: List[QueuedVisualClip] = []
        for entry in entries:
            if isinstance(entry, dict) and str(entry.get("clip_uid") or "").strip():
                result.append(QueuedVisualClip.from_dict(entry))
        return result

    def _save_atomic(self, items: Sequence[QueuedVisualClip]) -> None:
        if self.dry_run:
            return
        self.queue_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.queue_path.with_suffix(self.queue_path.suffix + ".tmp")
        payload = {
            "version": 1,
            "items": [item.to_dict() for item in items],
        }
        with tmp_path.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(self.queue_path))

    def enqueue(self, new_items: Sequence[QueuedVisualClip]) -> int:
        if not new_items:
            return 0
        existing = self.load()
        by_uid = {item.clip_uid: item for item in existing if item.clip_uid}
        added = 0
        changed = False
        for item in new_items:
            uid = item.clip_uid
            if not uid:
                continue
            if uid in by_uid:
                cur = by_uid[uid]
                for m in item.motivos_pendientes:
                    if m and m not in cur.motivos_pendientes:
                        cur.motivos_pendientes.append(m)
                        changed = True
                continue
            existing.append(item)
            by_uid[uid] = item
            added += 1
            changed = True
        if changed and not self.dry_run:
            self._save_atomic(existing)
        return added

    def remove_completed(self, clip_uids: Iterable[str]) -> int:
        target_uids = {str(u).strip() for u in clip_uids if str(u).strip()}
        if not target_uids:
            return 0
        existing = self.load()
        kept: List[QueuedVisualClip] = []
        removed: List[QueuedVisualClip] = []
        for item in existing:
            if item.clip_uid in target_uids:
                removed.append(item)
            else:
                kept.append(item)
        if removed and not self.dry_run:
            self._save_atomic(kept)
            for item in removed:
                cached = str((item.bloque_metadata or {}).get("cached_clip_path") or "").strip()
                if cached:
                    try:
                        Path(cached).unlink(missing_ok=True)
                    except OSError:
                        pass
        return len(removed)

    def record_attempt_error(self, clip_uids: Iterable[str], error_msg: str) -> None:
        target_uids = {str(u).strip() for u in clip_uids if str(u).strip()}
        if not target_uids or self.dry_run:
            return
        existing = self.load()
        changed = False
        snippet = str(error_msg or "")[:300]
        for item in existing:
            if item.clip_uid in target_uids:
                item.intentos_carril2 += 1
                item.ultimo_error = snippet
                changed = True
        if changed:
            self._save_atomic(existing)


def _parse_iso_lima(raw_ts: str) -> Optional[datetime]:
    cleaned = str(raw_ts or "").strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=LIMA_TZ)
    return dt.astimezone(LIMA_TZ)


def should_dispatch_visual_queue(
    items: Sequence[QueuedVisualClip],
    now_lima: datetime,
    cfg: Any,
    latest_video_activity_lima: Optional[datetime] = None,
    force_flush: bool = False,
) -> Tuple[bool, str, bool]:
    """Decide si se despacha Carril 2: devuelve `(despachar, motivo, drain_all)`."""
    if not items:
        return False, "Cola Carril 2 vacía.", False

    local_now = now_lima.replace(tzinfo=LIMA_TZ) if now_lima.tzinfo is None else now_lima.astimezone(LIMA_TZ)
    today_lima = local_now.date().isoformat()

    if force_flush:
        return True, "Flush explícito de cola Carril 2.", True

    if any(item.op_date and item.op_date < today_lima for item in items):
        return True, "Flush Carril 2 de fecha operativa cerrada.", True

    flush_time = str(getattr(cfg, "daily_flush_time", "") or "").strip()
    if flush_time and local_now.strftime("%H:%M") >= flush_time:
        return True, f"Flush diario automático ({flush_time}).", True

    inactivity_min = int(getattr(cfg, "inactivity_flush_min", 0) or 0)
    if inactivity_min > 0 and latest_video_activity_lima is not None:
        act_lima = (
            latest_video_activity_lima.replace(tzinfo=LIMA_TZ)
            if latest_video_activity_lima.tzinfo is None
            else latest_video_activity_lima.astimezone(LIMA_TZ)
        )
        elapsed_inact = (local_now - act_lima).total_seconds() / 60.0
        if elapsed_inact >= float(inactivity_min):
            return True, f"Flush por inactividad (>= {inactivity_min} min).", True

    max_wait_min = int(getattr(cfg, "max_wait_before_flush_min", 150) or 150)
    if max_wait_min > 0:
        oldest_dt: Optional[datetime] = None
        for item in items:
            parsed = _parse_iso_lima(item.encolado_en)
            if parsed is not None and (oldest_dt is None or parsed < oldest_dt):
                oldest_dt = parsed
        if oldest_dt is not None:
            waited_min = (local_now - oldest_dt).total_seconds() / 60.0
            if waited_min >= float(max_wait_min):
                return True, f"Flush por espera máxima en cola (>= {max_wait_min} min).", True

    merged = _merge_queued_windows(items)
    batch_size = max(1, int(getattr(cfg, "visual_batch_size", 12) or 12))
    batch_max_dur = max(30.0, float(getattr(cfg, "visual_batch_max_duration_sec", 660.0) or 660.0))
    total_dur = sum(float(w["duracion_s"]) for w in merged)
    if len(merged) >= batch_size or total_dur >= (batch_max_dur * 0.9):
        return (
            True,
            f"Lote grande de Carril 2 listo ({len(merged)} clips, {total_dur:.0f}s).",
            False,
        )

    return (
        False,
        f"Acumulando cola Carril 2 ({len(merged)}/{batch_size} clips, {total_dur:.0f}/{batch_max_dur:.0f}s).",
        False,
    )


def partition_visual_queue_batches(
    merged_windows: Sequence[Dict[str, Any]],
    max_batch_size: int = 12,
    max_batch_duration_sec: float = 660.0,
    drain_all: bool = False,
) -> List[List[Dict[str, Any]]]:
    """Reparte ventanas fusionadas en lotes grandes; si `drain_all=False` retiene el remanente pequeño."""
    if not merged_windows:
        return []
    cap_n = max(1, int(max_batch_size))
    cap_dur = max(30.0, float(max_batch_duration_sec))
    full_dur_threshold = cap_dur * 0.9

    batches: List[List[Dict[str, Any]]] = []
    cur: List[Dict[str, Any]] = []
    cur_dur = 0.0

    for w in merged_windows:
        w_dur = max(1.0, float(w.get("duracion_s", 0.0) or 0.0))
        if cur and (len(cur) >= cap_n or (cur_dur + w_dur) > cap_dur):
            batches.append(cur)
            cur = [dict(w)]
            cur_dur = w_dur
        else:
            cur.append(dict(w))
            cur_dur += w_dur

    if cur:
        if drain_all or len(cur) >= cap_n or cur_dur >= full_dur_threshold:
            batches.append(cur)
    return batches
