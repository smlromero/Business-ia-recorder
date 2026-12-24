"""Orquestador CLI de la Fase 2: audio-first continuo, triaje híbrido 2 pasos, Gemini 4, Sheets y Drive."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import shutil
import signal
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from .config import AnalyzerConfig, load_config, resolve_lane_models
from .drive_sync import DriveSync, IndexVideoRow
from .gemini_client import (
    FreeQuotaExhaustedError,
    GeminiCallResult,
    GeminiClient,
    GeminiClientError,
    analyze_audio_group,
    analyze_keyframes,
    analyze_video_clip,
    build_batch_request_entry,
    build_chat_messages,
    get_batch_status,
    get_free_circuit_breaker,
    resolve_api_keys,
    submit_batch_jsonl,
    validate_api_key,
    write_batch_jsonl,
)
from .motion_filter import (
    AudioReport,
    AudioSegmentMap,
    VisualBatchSegmentMap,
    build_concat_visual_batch,
    compress_clip_for_api,
    concat_second_to_orig_second,
    cut_clip,
    detect_silent_motion_bursts,
    get_video_duration_sec,
    extract_concat_audio,
    extract_keyframes,
    inspect_audio,
    map_concat_second_to_segment,
    map_visual_batch_event_to_segment,
    visual_batch_second_to_orig_second,
)
from .prompt_builder import (
    AUDIO_STEP1_RESPONSE_SCHEMA,
    OPENAI_RESPONSE_SCHEMA,
    VISUAL_BATCH_RESPONSE_SCHEMA,
    attach_event_uids,
    build_analysis_prompt,
    build_audio_group_user_prompt,
    build_static_system_prompt,
    build_visual_batch_response_schema,
    build_visual_batch_user_prompt,
    build_visual_confirm_user_prompt,
    compute_exact_time,
    deduplicate_overlap_events,
    evaluate_step1_audio_direct,
    format_hms,
    format_video_minute_range,
    load_official_product_keys,
    parse_hms_seconds,
    validate_visual_batch_event,
)
from .sheets_store import SheetsStore
from .sqlite_bridge import sync_video_events_to_sqlite
from .visual_queue import (
    QueuedVisualClip,
    VisualQueueStore,
    _merge_queued_windows,
    compute_clip_uid,
    partition_visual_queue_batches,
    should_dispatch_visual_queue,
)
from .orchestrator import (
    LockAcquisitionError,
    ProcessLock,
    SchedulePhase,
    evaluate_schedule_phase,
    get_operational_date,
    get_pacific_quota_day,
    select_next_dispatch,
    split_lanes,
    validate_drive_file_ready,
    validate_local_video_integrity,
)
from .quota_tracker import FileRetryStore, FreeTierPacer, QuotaTelemetryLogger


@dataclass
class PreparedVideo:
    row: IndexVideoRow
    video_dir: Path
    video_path: Path
    audio: AudioReport
    duration_sec: float
    actual_dur_min: float
    active_minutes: float
    start_dt: Optional[datetime] = None


def _parse_video_start_dt(fecha: str, hora_inicio: str) -> Optional[datetime]:
    try:
        return datetime.strptime(f"{fecha.strip()} {hora_inicio.strip()}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _select_target_videos(
    index_rows: List[IndexVideoRow],
    processed_sheet: set[str],
    cfg: AnalyzerConfig,
    target_file: Optional[str],
    force: bool,
    limit: Optional[int],
    min_duration_override: Optional[float],
    from_time: Optional[str] = None,
) -> List[IndexVideoRow]:
    min_dur = min_duration_override if min_duration_override is not None else cfg.min_video_duration_min
    target_names: Optional[set[str]] = None
    if target_file:
        target_names = {part.strip().lower() for part in target_file.split(",") if part.strip()}

    from_sec = parse_hms_seconds(from_time) if from_time else None

    selected: List[IndexVideoRow] = []
    for row in index_rows:
        if row.subido_drive != "SI":
            continue
        if target_names is not None:
            if row.archivo.lower() not in target_names:
                continue
        else:
            if row.duracion_min < min_dur:
                continue
            if from_sec is not None:
                row_sec = parse_hms_seconds(row.hora_inicio)
                if row_sec is not None and row_sec < from_sec:
                    continue
        if not force and (row.analizado_ia == "SI" or row.archivo in processed_sheet):
            continue
        selected.append(row)
        if limit is not None and limit >= 0 and len(selected) >= limit:
            break

    return selected


def group_prepared_videos(
    videos: List[PreparedVideo],
    group_hours: float = 2.0,
    max_active_min: float = 18.0,
) -> List[List[PreparedVideo]]:
    """Agrupa videos consecutivos en bloques de hasta `group_hours` o `max_active_min` de actividad."""
    if not videos:
        return []

    ordered = sorted(videos, key=lambda v: (v.row.fecha, v.row.hora_inicio, v.row.archivo))
    max_span_sec = max(900.0, float(group_hours) * 3600.0)
    max_act = max(1.0, float(max_active_min))

    groups: List[List[PreparedVideo]] = []
    cur_group: List[PreparedVideo] = []
    cur_start_dt: Optional[datetime] = None
    cur_active = 0.0

    for v in ordered:
        if not cur_group:
            cur_group = [v]
            cur_start_dt = v.start_dt
            cur_active = v.active_minutes
            continue

        exceeds_active = (cur_active + v.active_minutes) > (max_act + 1e-6)
        exceeds_span = False
        if cur_start_dt is not None and v.start_dt is not None:
            end_dt = v.start_dt + timedelta(minutes=max(1.0, v.actual_dur_min))
            if (end_dt - cur_start_dt).total_seconds() > (max_span_sec + 60.0):
                exceeds_span = True
        elif cur_group[-1].row.fecha != v.row.fecha:
            exceeds_span = True

        if exceeds_active or exceeds_span:
            groups.append(cur_group)
            cur_group = [v]
            cur_start_dt = v.start_dt
            cur_active = v.active_minutes
        else:
            cur_group.append(v)
            cur_active += v.active_minutes

    if cur_group:
        groups.append(cur_group)
    return groups


def _prepare_video(
    row: IndexVideoRow,
    cfg: AnalyzerConfig,
    drive: DriveSync,
    work_dir: Path,
    local_video: Optional[Path],
) -> PreparedVideo:
    video_dir = work_dir / row.archivo.replace(".mp4", "")
    video_dir.mkdir(parents=True, exist_ok=True)
    video_path = local_video if local_video is not None else (video_dir / row.archivo)

    if local_video is None:
        print(f"  Descargando de Drive: {row.fecha}/{row.archivo} ({row.tamano_mb:.1f} MB)...")
        drive.download_video(row.fecha, row.archivo, video_path)
    else:
        print(f"  Usando video local: {video_path}")

    audio: AudioReport = inspect_audio(video_path)
    duration_sec = get_video_duration_sec(video_path)
    actual_dur_min = round(duration_sec / 60.0, 2) if duration_sec > 0 else row.duracion_min
    active_minutes = actual_dur_min

    print(
        f"  Audio: {audio.status} (max_abs={audio.max_abs}, peak={audio.peak_dbfs} dBFS) | "
        f"Duración continua: {actual_dur_min:.2f} min"
    )

    return PreparedVideo(
        row=row,
        video_dir=video_dir,
        video_path=video_path,
        audio=audio,
        duration_sec=duration_sec,
        actual_dur_min=actual_dur_min,
        active_minutes=active_minutes,
        start_dt=_parse_video_start_dt(row.fecha, row.hora_inicio),
    )


def _record_empty_video(
    pv: PreparedVideo,
    cfg: AnalyzerConfig,
    drive: DriveSync,
    sheets: SheetsStore,
) -> None:
    now_str = datetime.now(ZoneInfo(cfg.timezone)).strftime("%Y-%m-%d %H:%M:%S")
    sheets.record_processed_video(
        [
            pv.row.archivo,
            pv.row.fecha,
            pv.row.hora_inicio,
            pv.actual_dur_min,
            0.0,
            pv.audio.status,
            0,
            "FILTRO_MOVIMIENTO",
            now_str,
            "SIN_MOVIMIENTO",
        ]
    )
    drive.mark_video_analyzed(pv.row.fecha, pv.row.archivo, pv.video_dir, status="SI")
    print(f"  [{pv.row.archivo}] Sin actividad en caja: registrado como SIN_MOVIMIENTO (costo IA = 0).")


def _build_movement_rows(
    archivo: str,
    fecha: str,
    hora_inicio_bloque: str,
    clean_events: List[Dict[str, Any]],
) -> List[List[Any]]:
    movement_rows: List[List[Any]] = []
    for ev in clean_events:
        offset_sec = float(ev.get("_clip_offset_sec", 0.0))
        seg_ini = float(ev.get("segundo_en_clip", 0) or 0)
        seg_fin = float(ev.get("segundo_fin_clip", seg_ini) or seg_ini)
        hora_exacta = compute_exact_time(
            hora_inicio_bloque,
            offset_sec,
            seg_ini,
            str(ev.get("hora_reloj_camara", "")),
        )
        min_range = format_video_minute_range(offset_sec, seg_ini, seg_fin)
        monto = ev.get("monto_detectado")
        if monto is None or isinstance(monto, bool) or (isinstance(monto, str) and not monto.strip()):
            monto_cell: Any = ""
        else:
            try:
                monto_num = float(monto)
                monto_cell = round(monto_num, 2) if math.isfinite(monto_num) else ""
            except (TypeError, ValueError):
                monto_cell = ""
        try:
            cantidad_cell: Any = round(float(ev.get("cantidad", 1) or 1), 3)
        except (TypeError, ValueError):
            cantidad_cell = 1

        movement_rows.append(
            [
                str(fecha).strip(),
                str(hora_exacta).strip(),
                str(ev.get("tipo_movimiento", "REVISAR")).upper(),
                str(ev.get("producto", "Producto no identificado")).strip(),
                cantidad_cell,
                monto_cell,
                str(ev.get("metodo_pago", "NO_VISIBLE")).upper(),
                str(ev.get("confianza", "BAJA")).upper(),
                archivo,
                min_range,
                str(ev.get("notas", "")).strip(),
            ]
        )
    return movement_rows


def _accumulate_usage(stats: Dict[str, Any], res: GeminiCallResult) -> None:
    stats["prompt_tokens"] += res.usage.get("prompt_tokens", 0)
    stats["cached_tokens"] += res.usage.get("cached_tokens", 0)
    stats["completion_tokens"] += res.usage.get("completion_tokens", 0)
    stats["reasoning_tokens"] += res.usage.get("reasoning_tokens", 0)
    stats["models_used"].add(f"{res.model_used}({res.key_source}/{res.tier_used})")


def _process_video_direct_clips(
    pv: PreparedVideo,
    cfg: AnalyzerConfig,
    drive: DriveSync,
    sheets: SheetsStore,
    catalog: List[Dict[str, str]],
) -> List[Dict[str, str]]:
    """Ruta visual directa por clips (para `--mode video` o videos con cámara sin audio `MUDO_CAMARA`)."""
    has_real_audio = pv.audio.status == "OK"
    raw_events: List[Dict[str, Any]] = []
    system_prompt = build_static_system_prompt(catalog, cfg.currency_symbol)
    force_fps_encode = abs(float(cfg.video_fps) - 1.0) > 1e-3
    last_model_label = f"{cfg.gemini_model} ({cfg.reasoning_effort}/video-{cfg.video_fps}fps)"

    from types import SimpleNamespace
    direct_clips = []
    cur_t = 0.0
    while cur_t < pv.duration_sec:
        end_t = min(pv.duration_sec, cur_t + 300.0)
        direct_clips.append(SimpleNamespace(start_sec=cur_t, end_sec=end_t))
        cur_t = end_t

    for idx, win in enumerate(direct_clips, 1):
        raw_clip_path = pv.video_dir / f"clip_{idx:02d}_{int(win.start_sec)}s_{int(win.end_sec)}s.mp4"
        cut_clip(pv.video_path, raw_clip_path, win.start_sec, win.end_sec, include_audio=has_real_audio)
        compact_path = pv.video_dir / f"clip_{idx:02d}_{int(win.start_sec)}s_{int(win.end_sec)}s_api.mp4"
        send_clip_path = compress_clip_for_api(
            raw_clip_path,
            compact_path,
            max_size_mb=cfg.max_inline_clip_mb,
            target_fps=cfg.video_fps,
            include_audio=has_real_audio,
            force_reencode=force_fps_encode,
        )
        send_mb = send_clip_path.stat().st_size / (1024 * 1024)
        clip_dur = max(1.0, win.end_sec - win.start_sec)
        prompt = build_analysis_prompt(
            fecha_video=pv.row.fecha,
            hora_inicio_bloque=pv.row.hora_inicio,
            clip_offset_sec=win.start_sec,
            clip_duration_sec=clip_dur,
            has_real_audio=has_real_audio,
            catalog_items=[],  # El catálogo estable ya viaja en system_prompt (Implicit Caching)
            currency_symbol=cfg.currency_symbol,
        )
        print(
            f"  Analizando clip {idx}/{len(direct_clips)} ({send_mb:.2f} MB @ {cfg.video_fps}fps) "
            f"con {cfg.gemini_model} (thinking={cfg.reasoning_effort})..."
        )
        res: GeminiCallResult = analyze_video_clip(
            file_path=send_clip_path,
            prompt=prompt,
            response_schema=OPENAI_RESPONSE_SCHEMA,
            model=cfg.gemini_model,
            reasoning_effort=cfg.reasoning_effort,
            system_prompt=system_prompt,
            service_tier=cfg.service_tier,
            paid_service_tier=cfg.paid_service_tier,
            allow_standard_fallback=cfg.allow_standard_fallback,
            fallback_model=cfg.fallback_model,
            free_cooldown_sec=cfg.free_cooldown_sec,
            free_rpm_max_retries=cfg.free_rpm_max_retries,
            free_rpm_max_wait_sec=cfg.free_rpm_max_wait_sec,
            return_meta=True,
        )
        last_model_label = f"{res.model_used} ({cfg.reasoning_effort}/video-{cfg.video_fps}fps)"
        clip_events = res.data.get("eventos", []) or []
        print(
            f"    -> {len(clip_events)} evento(s) | {res.latency_sec:.1f}s | "
            f"in={res.usage.get('prompt_tokens', 0)} (cache={res.usage.get('cached_tokens', 0)}) "
            f"out={res.usage.get('completion_tokens', 0)} think={res.usage.get('reasoning_tokens', 0)}"
        )
        for ev in clip_events:
            if not isinstance(ev, dict):
                continue
            seg_ini = float(ev.get("segundo_en_clip", 0) or 0)
            seg_fin = float(ev.get("segundo_fin_clip", seg_ini) or seg_ini)
            ev["_archivo"] = pv.row.archivo
            ev["_clip_offset_sec"] = win.start_sec
            ev["_abs_start_sec"] = win.start_sec + max(0.0, seg_ini)
            ev["_abs_end_sec"] = win.start_sec + max(seg_ini, seg_fin)
            ev["_source"] = "visual"
            raw_events.append(ev)

    clean_events = deduplicate_overlap_events(raw_events)
    clean_events = attach_event_uids(pv.row.archivo, pv.row.fecha, pv.row.hora_inicio, clean_events)
    movement_rows = _build_movement_rows(pv.row.archivo, pv.row.fecha, pv.row.hora_inicio, clean_events)

    now_str = datetime.now(ZoneInfo(cfg.timezone)).strftime("%Y-%m-%d %H:%M:%S")
    sheets.append_movements(movement_rows)
    updated_catalog = sheets.upsert_catalog(catalog, clean_events, pv.row.fecha)
    sheets.update_daily_summary(pv.row.fecha)
    sheets.record_processed_video(
        [
            pv.row.archivo,
            pv.row.fecha,
            pv.row.hora_inicio,
            pv.actual_dur_min,
            pv.active_minutes,
            pv.audio.status,
            len(movement_rows),
            last_model_label,
            now_str,
            "PROCESADO",
        ]
    )
    drive.mark_video_analyzed(pv.row.fecha, pv.row.archivo, pv.video_dir, status="SI")
    sync_video_events_to_sqlite(
        cfg,
        archivo=pv.row.archivo,
        fecha=pv.row.fecha,
        hora_inicio_bloque=pv.row.hora_inicio,
        clean_events=clean_events,
        catalog=updated_catalog,
    )
    print(f"  Completado [{pv.row.archivo}]: {len(movement_rows)} movimiento(s) guardados en Control_Negocio_IA.")
    return updated_catalog


def _resolve_audio_event_segment(
    ev: Dict[str, Any],
    seg_by_id: Dict[str, AudioSegmentMap],
    segment_maps: List[AudioSegmentMap],
) -> Optional[AudioSegmentMap]:
    seg_id = str(ev.get("segmento_id", "")).strip().upper()
    t_audio = float(ev.get("segundo_en_audio", 0) or 0)
    by_id = seg_by_id.get(seg_id)
    if by_id is not None and (by_id.concat_start_sec - 4.0) <= t_audio <= (by_id.concat_end_sec + 4.0):
        return by_id
    return map_concat_second_to_segment(t_audio, segment_maps)


def _coalesce_visual_targets(
    targets: List[Tuple[AudioSegmentMap, float, float, Optional[Dict[str, Any]]]],
) -> List[Tuple[AudioSegmentMap, float, float, Optional[Dict[str, Any]]]]:
    """Evita llamadas Paso 2 repetidas sobre sub-ventanas o mitades silenciosas del mismo estallido."""
    if len(targets) <= 1:
        return targets
    kept: List[Tuple[AudioSegmentMap, float, float, Optional[Dict[str, Any]]]] = []
    for seg, s_t, e_t, hyp in targets:
        merged = False
        if hyp is None:
            for k_seg, ks, ke, k_hyp in kept:
                if k_seg.archivo == seg.archivo and (
                    (s_t <= ke + 15.0 and e_t >= ks - 15.0)
                    or (
                        k_hyp is None
                        and seg.orig_start_sec <= k_seg.orig_end_sec + 10.0
                        and seg.orig_end_sec >= k_seg.orig_start_sec - 10.0
                    )
                ):
                    merged = True
                    break
        if not merged:
            kept.append((seg, s_t, e_t, hyp))
    return kept


def compute_surgical_clip_bounds(
    seg: AudioSegmentMap,
    orig_ini: float,
    orig_fin: float,
    video_duration_sec: float = 0.0,
    pad_before_sec: float = 12.0,
    pad_after_sec: float = 22.0,
    max_clip_sec: float = 90.0,
) -> Tuple[float, float]:
    """Calcula `[v_start, v_end]` para el clip quirúrgico de Carril 2 con márgenes configurables."""
    max_end = (
        min(float(video_duration_sec), float(seg.orig_end_sec))
        if video_duration_sec > 0
        else float(seg.orig_end_sec)
    )
    v_start = max(0.0, max(float(seg.orig_start_sec), float(orig_ini) - max(0.0, float(pad_before_sec))))
    v_end = min(max_end, max(float(orig_ini), float(orig_fin)) + max(0.0, float(pad_after_sec)))
    cap = max(10.0, float(max_clip_sec))
    if (v_end - v_start) > cap:
        v_end = min(max_end, v_start + cap)
    if v_end <= v_start:
        fallback_cap = float(video_duration_sec) if video_duration_sec > 0 else (v_start + 20.0)
        v_end = min(fallback_cap, v_start + 20.0)
    return round(v_start, 2), round(v_end, 2)


def partition_visual_targets(
    targets: List[Tuple[AudioSegmentMap, float, float, Optional[Dict[str, Any]]]],
    max_batch_size: int = 12,
    max_batch_duration_sec: float = 660.0,
) -> List[List[Tuple[AudioSegmentMap, float, float, Optional[Dict[str, Any]]]]]:
    """Reparte clips quirúrgicos de Paso 2 en lotes balanceados y acotados por duración total."""
    n = len(targets)
    if n == 0:
        return []
    batch_cap = max(1, int(max_batch_size))
    if batch_cap <= 1 or n == 1:
        return [[t] for t in targets]

    num_batches = math.ceil(n / float(batch_cap))
    q, r = divmod(n, num_batches)
    prelim: List[List[Tuple[AudioSegmentMap, float, float, Optional[Dict[str, Any]]]]] = []
    cursor = 0
    for idx in range(num_batches):
        size = q + (1 if idx < r else 0)
        prelim.append(targets[cursor : cursor + size])
        cursor += size

    dur_cap = max(30.0, float(max_batch_duration_sec))
    final_batches: List[List[Tuple[AudioSegmentMap, float, float, Optional[Dict[str, Any]]]]] = []
    for chunk in prelim:
        cur_sub: List[Tuple[AudioSegmentMap, float, float, Optional[Dict[str, Any]]]] = []
        cur_dur = 0.0
        for item in chunk:
            item_dur = max(1.0, float(item[2]) - float(item[1]))
            if cur_sub and (cur_dur + item_dur) > dur_cap:
                final_batches.append(cur_sub)
                cur_sub = [item]
                cur_dur = item_dur
            else:
                cur_sub.append(item)
                cur_dur += item_dur
        if cur_sub:
            final_batches.append(cur_sub)
    return final_batches


def _process_carril1_audio_group(
    group: List[PreparedVideo],
    group_idx: int,
    cfg: AnalyzerConfig,
    drive: DriveSync,
    sheets: SheetsStore,
    catalog: List[Dict[str, str]],
    work_dir: Path,
    queue_store: VisualQueueStore,
    gemini_client: Optional[GeminiClient] = None,
    step1_cache: Optional[Dict[str, Any]] = None,
    dry_run: bool = False,
) -> Tuple[List[Dict[str, str]], int]:
    """Ejecuta Carril 1 (Paso 1, ~90 min MP3 vía Files API si > umbral), encola pendientes y marca `Videos_Procesados`."""
    group_dir = work_dir / f"grupo_{group_idx:02d}"
    group_dir.mkdir(parents=True, exist_ok=True)
    breaker = get_free_circuit_breaker()
    _audio_fn = gemini_client.analyze_audio_group if gemini_client is not None else analyze_audio_group

    audio_model, audio_free_models, _, _ = resolve_lane_models(cfg)
    paid_model = (getattr(cfg, "paid_model", "") or audio_model).strip()
    system_prompt = build_static_system_prompt(catalog, cfg.currency_symbol)
    stats: Dict[str, Any] = {
        "prompt_tokens": 0,
        "cached_tokens": 0,
        "completion_tokens": 0,
        "reasoning_tokens": 0,
        "models_used": set(),
    }

    if step1_cache is not None and "res1" in step1_cache and "segments" in step1_cache:
        segments = step1_cache["segments"]
        res1 = step1_cache["res1"]
        _accumulate_usage(stats, res1)
        audio_events = res1.data.get("eventos", []) or []
    else:
        segments = []
        seg_counter = 0
        for pv in group:
            if pv.duration_sec <= 0:
                continue
            seg_counter += 1
            segments.append(
                AudioSegmentMap(
                    segment_id=f"S{seg_counter}",
                    segment_index=seg_counter,
                    archivo=pv.row.archivo,
                    fecha=pv.row.fecha,
                    hora_inicio_bloque=pv.row.hora_inicio,
                    video_path=pv.video_path,
                    orig_start_sec=0.0,
                    orig_end_sec=pv.duration_sec,
                    audio_status=pv.audio.status,
                )
            )
        audio_path, segments = extract_concat_audio(
            segments,
            group_dir / f"grupo_{group_idx:02d}_audio.mp3",
            gap_sec=1.0,
            audio_format="mp3",
            bitrate=cfg.audio_bitrate_bps,
        )
        total_audio_sec = segments[-1].concat_end_sec if segments else 0.0
        audio_mb = audio_path.stat().st_size / (1024 * 1024)
        total_act_min = round(sum(pv.active_minutes for pv in group), 2)
        print(
            f"\n[Carril 1 - Grupo {group_idx}] {len(group)} video(s) ({group[0].row.hora_inicio} -> {group[-1].row.hora_fin}) | "
            f"{total_act_min:.2f} min | Audio MP3={audio_mb:.2f} MB"
        )
        user_prompt = build_audio_group_user_prompt(segments, total_audio_sec)
        res1 = _audio_fn(
            audio_path=audio_path,
            audio_format="mp3",
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            response_schema=AUDIO_STEP1_RESPONSE_SCHEMA,
            model=audio_model,
            reasoning_effort=cfg.reasoning_effort,
            service_tier=cfg.service_tier,
            paid_service_tier=cfg.paid_service_tier,
            allow_standard_fallback=cfg.allow_standard_fallback,
            fallback_model=cfg.fallback_model,
            free_cooldown_sec=cfg.free_cooldown_sec,
            free_rpm_max_retries=cfg.free_rpm_max_retries,
            free_rpm_max_wait_sec=cfg.free_rpm_max_wait_sec,
            free_models=audio_free_models,
            paid_model=paid_model,
            files_api_threshold_mb=cfg.files_api_threshold_mb,
        )
        if step1_cache is not None:
            step1_cache["segments"] = segments
            step1_cache["res1"] = res1
        _accumulate_usage(stats, res1)
        audio_events = res1.data.get("eventos", []) or []
        print(
            f"    -> Paso 1 detectó {len(audio_events)} candidato(s) en {res1.latency_sec:.1f}s "
            f"[{res1.key_source.upper()}/{res1.tier_used}/{res1.model_used}] | "
            f"promptTokenCount={res1.usage.get('promptTokenCount', res1.usage.get('prompt_tokens', 0))}"
        )

    pv_by_file = {pv.row.archivo: pv for pv in group}
    seg_by_id = {s.segment_id: s for s in segments}
    direct_events_by_file: Dict[str, List[Dict[str, Any]]] = {pv.row.archivo: [] for pv in group}
    covered_by_file: Dict[str, List[Tuple[float, float]]] = {pv.row.archivo: [] for pv in group}
    pending_raw: List[QueuedVisualClip] = []
    tz_lima = ZoneInfo(cfg.timezone)
    now_iso = datetime.now(tz_lima).isoformat(timespec="seconds")
    now_str = datetime.now(tz_lima).strftime("%Y-%m-%d %H:%M:%S")
    require_official = bool(getattr(cfg, "require_official_match_for_audio_direct", False))
    official_keys = (
        load_official_product_keys(catalog, sqlite_db_path=cfg.sqlite_db_path if cfg.sqlite_bridge_enabled else None)
        if require_official
        else set()
    )

    for ev in audio_events:
        if not isinstance(ev, dict):
            continue
        seg = _resolve_audio_event_segment(
            {
                "segmento_id": ev.get("segmento_id"),
                "segundo_en_audio": ev.get("segundo_inicio_completo", ev.get("segundo_en_audio", 0)),
            },
            seg_by_id,
            segments,
        )
        if seg is None:
            continue

        seg_audio_ini = float(ev.get("segundo_inicio_completo", ev.get("segundo_en_audio", 0)) or 0)
        seg_audio_fin = float(ev.get("segundo_fin_completo", ev.get("segundo_fin_audio", seg_audio_ini)) or seg_audio_ini)
        orig_ini = concat_second_to_orig_second(seg_audio_ini, seg)
        orig_fin = concat_second_to_orig_second(max(seg_audio_ini, seg_audio_fin), seg)
        covered_by_file[seg.archivo].append((orig_ini, orig_fin))

        is_direct, fail_reasons = evaluate_step1_audio_direct(
            ev,
            require_official_match=require_official,
            official_keys=official_keys,
        )
        if is_direct:
            confirmed = dict(ev)
            confirmed["_archivo"] = seg.archivo
            confirmed["_clip_offset_sec"] = 0.0
            confirmed["segundo_en_clip"] = int(round(orig_ini))
            confirmed["segundo_fin_clip"] = int(round(max(orig_ini, orig_fin)))
            confirmed["hora_reloj_camara"] = ""
            confirmed["_abs_start_sec"] = orig_ini
            confirmed["_abs_end_sec"] = max(orig_ini, orig_fin)
            prev_notas = str(confirmed.get("notas") or "").strip()
            confirmed["notas"] = f"[AUDIO_DIRECTO] {prev_notas}".strip() if prev_notas else "[AUDIO_DIRECTO]"
            confirmed["_source"] = "audio"
            direct_events_by_file[seg.archivo].append(confirmed)
        else:
            pv = pv_by_file[seg.archivo]
            v_start, v_end = compute_surgical_clip_bounds(
                seg,
                orig_ini,
                orig_fin,
                video_duration_sec=pv.duration_sec,
                pad_before_sec=cfg.visual_clip_pad_before_sec,
                pad_after_sec=cfg.visual_clip_pad_after_sec,
            )
            clip_uid = compute_clip_uid(seg.archivo, seg.fecha, v_start, v_end)
            pending_raw.append(
                QueuedVisualClip(
                    clip_uid=clip_uid,
                    archivo_origen=seg.archivo,
                    inicio_s=v_start,
                    fin_s=v_end,
                    duracion_s=round(max(0.0, v_end - v_start), 2),
                    hipotesis_json=dict(ev),
                    motivos_pendientes=fail_reasons,
                    op_date=get_operational_date(datetime.now(tz_lima), video_fecha=seg.fecha),
                    bloque_metadata={
                        "fecha_video": seg.fecha,
                        "hora_inicio_bloque": seg.hora_inicio_bloque,
                        "hora_fin_bloque": pv.row.hora_fin,
                        "duracion_video_sec": round(pv.duration_sec, 2),
                        "audio_status": pv.audio.status,
                        "segmento_id": seg.segment_id,
                        "modelo_paso1": res1.model_used,
                    },
                    encolado_en=now_iso,
                )
            )

    if bool(getattr(cfg, "silent_motion_detection_enabled", False)):
        for pv in group:
            bursts = detect_silent_motion_bursts(
                pv.video_path,
                covered_intervals=covered_by_file.get(pv.row.archivo, []),
                roi_box=getattr(cfg, "silent_motion_roi_box", None),
            )
            for bw in bursts:
                v_start = round(max(0.0, bw.start_sec), 2)
                v_end = round(min(pv.duration_sec, bw.end_sec), 2)
                if v_end <= v_start:
                    continue
                pending_raw.append(
                    QueuedVisualClip(
                        clip_uid=compute_clip_uid(pv.row.archivo, pv.row.fecha, v_start, v_end),
                        archivo_origen=pv.row.archivo,
                        inicio_s=v_start,
                        fin_s=v_end,
                        duracion_s=round(v_end - v_start, 2),
                        hipotesis_json=None,
                        motivos_pendientes=["rafaga_movimiento_silencioso"],
                        op_date=get_operational_date(datetime.now(tz_lima), video_fecha=pv.row.fecha),
                        bloque_metadata={
                            "fecha_video": pv.row.fecha,
                            "hora_inicio_bloque": pv.row.hora_inicio,
                            "hora_fin_bloque": pv.row.hora_fin,
                            "duracion_video_sec": round(pv.duration_sec, 2),
                            "audio_status": pv.audio.status,
                            "segmento_id": "SIL",
                            "modelo_paso1": res1.model_used,
                        },
                        encolado_en=now_iso,
                    )
                )

    # Pre-recortar mini-clips locales en data/carril2_clips/ (evita re-descargar 250 MB de Drive luego)
    if pending_raw and not dry_run:
        cache_dir = queue_store.queue_path.parent / "carril2_clips"
        cache_dir.mkdir(parents=True, exist_ok=True)
        for q_item in pending_raw:
            pv = pv_by_file.get(q_item.archivo_origen)
            if pv is None or not pv.video_path.is_file():
                continue
            cached_mp4 = cache_dir / f"{q_item.clip_uid}.mp4"
            try:
                if not cached_mp4.is_file():
                    cut_clip(
                        pv.video_path,
                        cached_mp4,
                        q_item.inicio_s,
                        q_item.fin_s,
                        include_audio=(pv.audio.status == "OK"),
                    )
                if cached_mp4.is_file() and cached_mp4.stat().st_size > 0:
                    q_item.bloque_metadata["cached_clip_path"] = str(cached_mp4)
            except Exception as cut_exc:
                print(f"    [Caché Carril 2] No se pudo pre-recortar {q_item.clip_uid}: {cut_exc}")

    enqueued_count = 0
    if pending_raw and not dry_run:
        enqueued_count = queue_store.enqueue(pending_raw)

    # Escribir ventas [AUDIO_DIRECTO] y marcar los videos fuente en Videos_Procesados (A:J)
    touched_dates: set[str] = set()
    pending_by_file = {q.archivo_origen for q in pending_raw}
    total_direct = 0
    for pv in group:
        clean_ev = deduplicate_overlap_events(direct_events_by_file.get(pv.row.archivo, []), window_sec=25.0)
        clean_ev = attach_event_uids(pv.row.archivo, pv.row.fecha, pv.row.hora_inicio, clean_ev)
        movement_rows = _build_movement_rows(pv.row.archivo, pv.row.fecha, pv.row.hora_inicio, clean_ev)
        if not dry_run:
            sheets.append_movements(movement_rows)
            catalog = sheets.upsert_catalog(catalog, clean_ev, pv.row.fecha)
            estado_video = "PROCESADO_PASO1" if pv.row.archivo in pending_by_file else "PROCESADO"
            sheets.record_processed_video(
                [
                    pv.row.archivo,
                    pv.row.fecha,
                    pv.row.hora_inicio,
                    pv.actual_dur_min,
                    pv.active_minutes,
                    pv.audio.status,
                    len(movement_rows),
                    f"{res1.model_used} ({cfg.reasoning_effort}/carril1-90m)",
                    now_str,
                    estado_video,
                ]
            )
            drive.mark_video_analyzed(pv.row.fecha, pv.row.archivo, pv.video_dir, status="SI")
            sync_video_events_to_sqlite(
                cfg,
                archivo=pv.row.archivo,
                fecha=pv.row.fecha,
                hora_inicio_bloque=pv.row.hora_inicio,
                clean_events=clean_ev,
                catalog=catalog,
            )
            touched_dates.add(pv.row.fecha)
        total_direct += len(movement_rows)

    if not dry_run:
        for d_str in sorted(touched_dates):
            sheets.update_daily_summary(d_str)

    cb_info = breaker.summary()
    print(
        f"  [Resumen Carril 1 - Grupo {group_idx}] audio_directo={total_direct} | "
        f"encolados_carril2={enqueued_count} (total_candidatos_pendientes={len(pending_raw)}) | "
        f"free_ok={cb_info['free_calls_succeeded']}/{cb_info['free_calls_attempted']}"
    )
    return catalog, enqueued_count


def _drain_carril2_visual_queue(
    cfg: AnalyzerConfig,
    drive: DriveSync,
    sheets: SheetsStore,
    catalog: List[Dict[str, str]],
    work_dir: Path,
    queue_store: VisualQueueStore,
    gemini_client: Optional[GeminiClient] = None,
    latest_video_activity_lima: Optional[datetime] = None,
    force_flush: bool = False,
    dry_run: bool = False,
) -> Tuple[List[Dict[str, str]], int]:
    """Drena `data/cola_carril2.json` en lotes grandes anti-mezcla cuando corresponde despachar."""
    items = queue_store.load()
    if not items:
        return catalog, 0

    tz_lima = ZoneInfo(cfg.timezone)
    now_lima = datetime.now(tz_lima)
    should_run, reason, drain_all = should_dispatch_visual_queue(
        items=items,
        now_lima=now_lima,
        cfg=cfg,
        latest_video_activity_lima=latest_video_activity_lima,
        force_flush=force_flush,
    )
    if not should_run:
        print(f"  [Carril 2 - Cola] {reason}")
        return catalog, 0

    _, _, visual_model, visual_free_models = resolve_lane_models(cfg)
    if gemini_client is not None and gemini_client.is_free_rpd_exhausted(visual_free_models):
        print(
            f"  [Carril 2 - Cola] {reason} | RPD Free agotado para {visual_free_models}; "
            "conservando clips en cola hasta reset en America/Los_Angeles."
        )
        return catalog, 0

    merged_windows = _merge_queued_windows(items)
    batches = partition_visual_queue_batches(
        merged_windows=merged_windows,
        max_batch_size=cfg.visual_batch_size,
        max_batch_duration_sec=cfg.visual_batch_max_duration_sec,
        drain_all=drain_all,
    )
    if not batches:
        return catalog, 0

    print(f"  [Carril 2 - Cola] {reason} -> {len(batches)} lote(s) a procesar.")
    if dry_run:
        return catalog, 0

    _video_fn = gemini_client.analyze_video_clip if gemini_client is not None else analyze_video_clip
    paid_model = (getattr(cfg, "paid_model", "") or visual_model).strip()
    system_prompt = build_static_system_prompt(catalog, cfg.currency_symbol)
    downloaded_cache: Dict[str, Path] = {}
    removed_total = 0

    for b_idx, batch in enumerate(batches, 1):
        batch_dir = work_dir / f"carril2_lote_{b_idx:02d}"
        batch_dir.mkdir(parents=True, exist_ok=True)
        batch_segments: List[VisualBatchSegmentMap] = []
        batch_uids: List[str] = []

        for i, win in enumerate(batch, 1):
            meta = dict(win.get("bloque_metadata") or {})
            archivo = str(win.get("archivo_origen") or "")
            fecha_v = str(meta.get("fecha_video") or win.get("op_date") or "")
            hora_ini = str(meta.get("hora_inicio_bloque") or "00:00:00")
            ini_s = float(win.get("inicio_s", 0.0) or 0.0)
            fin_s = float(win.get("fin_s", ini_s) or ini_s)
            dur_s = max(0.5, fin_s - ini_s)
            batch_uids.extend(str(u) for u in (win.get("source_clip_uids") or []) if str(u).strip())

            cached_raw = str(meta.get("cached_clip_path") or "").strip()
            cached_p = Path(cached_raw) if cached_raw else None
            if cached_p is not None and cached_p.is_file() and cached_p.stat().st_size > 0:
                src_path = cached_p
                seg_orig_s, seg_orig_e = 0.0, dur_s
            else:
                if archivo not in downloaded_cache:
                    dst_dl = work_dir / "carril2_dl" / archivo
                    drive.download_video(fecha_v, archivo, dst_dl)
                    downloaded_cache[archivo] = dst_dl
                src_path = downloaded_cache[archivo]
                seg_orig_s, seg_orig_e = ini_s, fin_s

            hyps = win.get("hipotesis_list") or []
            batch_segments.append(
                VisualBatchSegmentMap(
                    clip_id=f"V{i}",
                    clip_index=i,
                    source_segment_id=str(meta.get("segmento_id") or f"Q{i}"),
                    archivo=archivo,
                    fecha=fecha_v,
                    hora_inicio_bloque=hora_ini,
                    video_path=src_path,
                    orig_start_sec=seg_orig_s,
                    orig_end_sec=seg_orig_e,
                    audio_hypothesis=hyps if len(hyps) > 1 else (hyps[0] if hyps else None),
                    real_orig_start_sec=ini_s,
                    real_orig_end_sec=fin_s,
                )
            )

        batch_video_path, batch_segments = build_concat_visual_batch(
            batch_segments,
            batch_dir / f"lote_{b_idx:02d}.mp4",
            max_size_mb=max(45.0, cfg.max_inline_clip_mb),
            target_width=1280,
            target_fps=cfg.video_fps,
            separator_sec=cfg.visual_batch_separator_sec,
            include_audio=True,
        )
        total_batch_sec = batch_segments[-1].batch_end_sec if batch_segments else 0.0
        clip_ids = [bs.clip_id for bs in batch_segments]
        u_prompt = build_visual_batch_user_prompt(batch_segments, total_batch_sec)
        batch_schema = build_visual_batch_response_schema(clip_ids)

        try:
            res2 = _video_fn(
                file_path=batch_video_path,
                prompt=u_prompt,
                response_schema=batch_schema,
                model=visual_model,
                reasoning_effort=cfg.reasoning_effort,
                system_prompt=system_prompt,
                service_tier=cfg.service_tier,
                paid_service_tier=cfg.paid_service_tier,
                allow_standard_fallback=cfg.allow_standard_fallback,
                fallback_model=cfg.fallback_model,
                free_cooldown_sec=cfg.free_cooldown_sec,
                free_rpm_max_retries=cfg.free_rpm_max_retries,
                free_rpm_max_wait_sec=cfg.free_rpm_max_wait_sec,
                free_models=visual_free_models,
                paid_model=paid_model,
                return_meta=True,
                files_api_threshold_mb=cfg.files_api_threshold_mb,
                video_fps=cfg.video_fps,
            )
        except (FreeQuotaExhaustedError, GeminiClientError) as exc:
            queue_store.record_attempt_error(batch_uids, str(exc))
            print(
                f"    [Carril 2 - Retención] Lote {b_idx}/{len(batches)} falló ({exc}); "
                f"{len(batch_uids)} clip(s) conservados en {queue_store.queue_path.name}."
            )
            break

        vis_events = res2.data.get("eventos", []) or []
        print(
            f"    - Lote Carril 2 {b_idx}/{len(batches)} [{','.join(clip_ids)}] "
            f"({total_batch_sec:.0f}s) -> {len(vis_events)} evento(s) | "
            f"[{res2.key_source.upper()}/{res2.model_used}] | "
            f"promptTokenCount={res2.usage.get('promptTokenCount', res2.usage.get('prompt_tokens', 0))}"
        )

        events_by_file: Dict[str, List[Dict[str, Any]]] = {}
        meta_by_file: Dict[str, Tuple[str, str]] = {}
        for ev in vis_events:
            ok_ev, vseg, orig_s, orig_e, err_reason = validate_visual_batch_event(ev, batch_segments)
            if not ok_ev or vseg is None:
                print(f"      [Anti-mezcla] Evento descartado ({err_reason}): {ev.get('clip_id')}")
                continue
            ev_clean = dict(ev)
            ev_clean["_archivo"] = vseg.archivo
            ev_clean["_clip_offset_sec"] = 0.0
            ev_clean["segundo_en_clip"] = int(round(orig_s))
            ev_clean["segundo_fin_clip"] = int(round(orig_e))
            ev_clean["_abs_start_sec"] = orig_s
            ev_clean["_abs_end_sec"] = orig_e
            ev_clean["_source"] = "visual_batch"
            events_by_file.setdefault(vseg.archivo, []).append(ev_clean)
            meta_by_file[vseg.archivo] = (vseg.fecha, vseg.hora_inicio_bloque)

        touched_dates: set[str] = set()
        for archivo, f_events in events_by_file.items():
            fecha_v, hora_ini = meta_by_file[archivo]
            clean_ev = deduplicate_overlap_events(f_events, window_sec=25.0)
            clean_ev = attach_event_uids(archivo, fecha_v, hora_ini, clean_ev)
            movement_rows = _build_movement_rows(archivo, fecha_v, hora_ini, clean_ev)
            sheets.append_movements(movement_rows)
            catalog = sheets.upsert_catalog(catalog, clean_ev, fecha_v)
            sync_video_events_to_sqlite(
                cfg,
                archivo=archivo,
                fecha=fecha_v,
                hora_inicio_bloque=hora_ini,
                clean_events=clean_ev,
                catalog=catalog,
            )
            touched_dates.add(fecha_v)

        for d_str in sorted(touched_dates):
            sheets.update_daily_summary(d_str)

        removed_total += queue_store.remove_completed(batch_uids)

    return catalog, removed_total


def _process_hybrid_group(
    group: List[PreparedVideo],
    group_idx: int,
    cfg: AnalyzerConfig,
    drive: DriveSync,
    sheets: SheetsStore,
    catalog: List[Dict[str, str]],
    work_dir: Path,
    gemini_client: Optional[GeminiClient] = None,
    step1_cache: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, str]]:
    """Ejecuta el flujo híbrido en 2 pasos (Audio agrupado -> Verificación visual quirúrgica) sobre 1 paquete."""
    group_dir = work_dir / f"grupo_{group_idx:02d}"
    group_dir.mkdir(parents=True, exist_ok=True)
    breaker = get_free_circuit_breaker()
    _audio_fn = gemini_client.analyze_audio_group if gemini_client is not None else analyze_audio_group
    _video_fn = gemini_client.analyze_video_clip if gemini_client is not None else analyze_video_clip
    _keyframes_fn = gemini_client.analyze_keyframes if gemini_client is not None else analyze_keyframes

    audio_model = (getattr(cfg, "audio_model", "") or cfg.gemini_model).strip()
    audio_free_models = list(getattr(cfg, "audio_free_models", []) or []) or [audio_model]
    if audio_model and audio_model not in audio_free_models:
        audio_free_models.insert(0, audio_model)
    visual_model = (getattr(cfg, "visual_model", "") or cfg.gemini_model).strip()
    visual_free_models = list(getattr(cfg, "visual_free_models", []) or []) or [visual_model]
    if visual_model and visual_model not in visual_free_models:
        visual_free_models.insert(0, visual_model)
    paid_model = (getattr(cfg, "paid_model", "") or cfg.gemini_model).strip()

    system_prompt = build_static_system_prompt(catalog, cfg.currency_symbol)
    stats: Dict[str, Any] = {
        "prompt_tokens": 0,
        "cached_tokens": 0,
        "completion_tokens": 0,
        "reasoning_tokens": 0,
        "models_used": set(),
    }

    if step1_cache is not None and "res1" in step1_cache and "segments" in step1_cache:
        segments = step1_cache["segments"]
        res1 = step1_cache["res1"]
        _accumulate_usage(stats, res1)
        audio_events = res1.data.get("eventos", []) or []
        print(
            f"  [Paso 1 - Audio] Reutilizando cach? ({len(audio_events)} candidato(s), "
            f"{res1.model_used}) tras reintento de Paso 2 sin reenviar audio."
        )
    else:
        segments = []
        seg_counter = 0
        for pv in group:
            if pv.duration_sec <= 0:
                continue
            seg_counter += 1
            segments.append(
                AudioSegmentMap(
                    segment_id=f"S{seg_counter}",
                    segment_index=seg_counter,
                    archivo=pv.row.archivo,
                    fecha=pv.row.fecha,
                    hora_inicio_bloque=pv.row.hora_inicio,
                    video_path=pv.video_path,
                    orig_start_sec=0.0,
                    orig_end_sec=pv.duration_sec,
                    audio_status=pv.audio.status,
                )
            )

        audio_path, segments = extract_concat_audio(
            segments,
            group_dir / f"grupo_{group_idx:02d}_audio.mp3",
            gap_sec=1.0,
            audio_format="mp3",
            bitrate=cfg.audio_bitrate_bps,
        )
        total_audio_sec = segments[-1].concat_end_sec if segments else 0.0
        audio_mb = audio_path.stat().st_size / (1024 * 1024)
        total_act_min = round(sum(pv.active_minutes for pv in group), 2)

        print(
            f"\n[Grupo {group_idx}] {len(group)} video(s) ({group[0].row.hora_inicio} -> {group[-1].row.hora_fin}) | "
            f"{len(segments)} ventanas | {total_act_min:.2f} min activos | Audio MP3={audio_mb:.2f} MB"
        )
        user_prompt = build_audio_group_user_prompt(segments, total_audio_sec)
        print(
            f"  [Paso 1 - Audio] Enviando a {audio_model} "
            f"(Free={','.join(audio_free_models)}, thinking={cfg.reasoning_effort}, tier={cfg.service_tier})..."
        )
        res1 = _audio_fn(
            audio_path=audio_path,
            audio_format="mp3",
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            response_schema=AUDIO_STEP1_RESPONSE_SCHEMA,
            model=audio_model,
            reasoning_effort=cfg.reasoning_effort,
            service_tier=cfg.service_tier,
            paid_service_tier=cfg.paid_service_tier,
            allow_standard_fallback=cfg.allow_standard_fallback,
            fallback_model=cfg.fallback_model,
            free_cooldown_sec=cfg.free_cooldown_sec,
            free_rpm_max_retries=cfg.free_rpm_max_retries,
            free_rpm_max_wait_sec=cfg.free_rpm_max_wait_sec,
            free_models=audio_free_models,
            paid_model=paid_model,
        )
        if step1_cache is not None:
            step1_cache["segments"] = segments
            step1_cache["res1"] = res1
        _accumulate_usage(stats, res1)
        audio_events = res1.data.get("eventos", []) or []
        print(
            f"    -> Paso 1 detect? {len(audio_events)} candidato(s) en {res1.latency_sec:.1f}s "
            f"[{res1.key_source.upper()}/{res1.tier_used}/{res1.model_used}] | "
            f"in={res1.usage.get('prompt_tokens', 0)} (cache={res1.usage.get('cached_tokens', 0)}) "
            f"out={res1.usage.get('completion_tokens', 0)} think={res1.usage.get('reasoning_tokens', 0)}"
        )

    pv_by_file = {pv.row.archivo: pv for pv in group}
    seg_by_id = {s.segment_id: s for s in segments}
    events_by_file: Dict[str, List[Dict[str, Any]]] = {pv.row.archivo: [] for pv in group}
    segments_with_audio_events: set[str] = set()
    visual_targets: List[Tuple[AudioSegmentMap, float, float, Optional[Dict[str, Any]]]] = []

    for ev in audio_events:
        if not isinstance(ev, dict):
            continue
        seg = _resolve_audio_event_segment(ev, seg_by_id, segments)
        if seg is None:
            continue
        segments_with_audio_events.add(seg.segment_id)

        seg_audio_ini = float(ev.get("segundo_en_audio", 0) or 0)
        seg_audio_fin = float(ev.get("segundo_fin_audio", seg_audio_ini) or seg_audio_ini)
        orig_ini = concat_second_to_orig_second(seg_audio_ini, seg)
        orig_fin = concat_second_to_orig_second(max(seg_audio_ini, seg_audio_fin), seg)

        needs_vis = (
            bool(ev.get("necesita_verificacion_visual"))
            or ev.get("monto_detectado") is None
            or str(ev.get("metodo_pago", "")).upper() == "NO_VISIBLE"
            or str(ev.get("confianza", "")).upper() != "ALTA"
            or str(ev.get("tipo_movimiento", "")).upper() == "REVISAR"
        )

        if not needs_vis:
            confirmed = dict(ev)
            confirmed["_archivo"] = seg.archivo
            confirmed["_clip_offset_sec"] = 0.0
            confirmed["segundo_en_clip"] = int(round(orig_ini))
            confirmed["segundo_fin_clip"] = int(round(max(orig_ini, orig_fin)))
            confirmed["hora_reloj_camara"] = ""
            confirmed["_abs_start_sec"] = orig_ini
            confirmed["_abs_end_sec"] = max(orig_ini, orig_fin)
            prev_notas = str(confirmed.get("notas") or "").strip()
            confirmed["notas"] = f"[AUDIO_DIRECTO] {prev_notas}".strip() if prev_notas else "[AUDIO_DIRECTO]"
            confirmed["_source"] = "audio"
            events_by_file[seg.archivo].append(confirmed)
        else:
            v_start, v_end = compute_surgical_clip_bounds(
                seg,
                orig_ini,
                orig_fin,
                video_duration_sec=pv_by_file[seg.archivo].duration_sec,
            )
            visual_targets.append((seg, v_start, v_end, ev))

    visual_targets = _coalesce_visual_targets(visual_targets)

    def _run_single_visual_target(
        vis_dir: Path,
        idx_label: str,
        seg: AudioSegmentMap,
        v_start: float,
        v_end: float,
        hyp: Optional[Dict[str, Any]],
    ) -> None:
        pv = pv_by_file[seg.archivo]
        if cfg.visual_confirm_mode == "video":
            raw_v = vis_dir / "vis_raw.mp4"
            cut_clip(pv.video_path, raw_v, v_start, v_end, include_audio=True)
            api_v = vis_dir / "vis_api.mp4"
            send_v = compress_clip_for_api(
                raw_v,
                api_v,
                max_size_mb=cfg.max_inline_clip_mb,
                target_fps=cfg.video_fps,
                include_audio=True,
                force_reencode=True,
            )
            u_prompt = build_visual_confirm_user_prompt(
                archivo=seg.archivo,
                fecha=seg.fecha,
                hora_inicio_bloque=seg.hora_inicio_bloque,
                orig_start_sec=v_start,
                orig_end_sec=v_end,
                audio_hypothesis=hyp,
            )
            res2 = _video_fn(
                file_path=send_v,
                prompt=u_prompt,
                response_schema=OPENAI_RESPONSE_SCHEMA,
                model=visual_model,
                reasoning_effort=cfg.reasoning_effort,
                system_prompt=system_prompt,
                service_tier=cfg.service_tier,
                paid_service_tier=cfg.paid_service_tier,
                allow_standard_fallback=cfg.allow_standard_fallback,
                fallback_model=cfg.fallback_model,
                free_cooldown_sec=cfg.free_cooldown_sec,
                free_rpm_max_retries=cfg.free_rpm_max_retries,
                free_rpm_max_wait_sec=cfg.free_rpm_max_wait_sec,
                free_models=visual_free_models,
                paid_model=paid_model,
                return_meta=True,
            )
        else:
            kf_pairs = extract_keyframes(
                pv.video_path,
                start_sec=v_start,
                end_sec=v_end,
                out_dir=vis_dir,
                count=cfg.visual_keyframes_count,
                max_width=1280,
                quality=80,
            )
            if not kf_pairs:
                return
            base_sec = parse_hms_seconds(seg.hora_inicio_bloque) or 0
            ts_labels = [
                f"{format_hms(base_sec + int(round(t_s)))} (+{int(round(t_s - v_start))}s)"
                for t_s, _ in kf_pairs
            ]
            u_prompt = build_visual_confirm_user_prompt(
                archivo=seg.archivo,
                fecha=seg.fecha,
                hora_inicio_bloque=seg.hora_inicio_bloque,
                orig_start_sec=v_start,
                orig_end_sec=v_end,
                audio_hypothesis=hyp,
                frame_timestamps=ts_labels,
            )
            res2 = _keyframes_fn(
                frame_paths=[p for _, p in kf_pairs],
                system_prompt=system_prompt,
                user_prompt=u_prompt,
                response_schema=OPENAI_RESPONSE_SCHEMA,
                model=visual_model,
                reasoning_effort=cfg.reasoning_effort,
                service_tier=cfg.service_tier,
                paid_service_tier=cfg.paid_service_tier,
                allow_standard_fallback=cfg.allow_standard_fallback,
                fallback_model=cfg.fallback_model,
                free_cooldown_sec=cfg.free_cooldown_sec,
                free_rpm_max_retries=cfg.free_rpm_max_retries,
                free_rpm_max_wait_sec=cfg.free_rpm_max_wait_sec,
                free_models=visual_free_models,
                paid_model=paid_model,
            )

        _accumulate_usage(stats, res2)
        vis_events = res2.data.get("eventos", []) or []
        label_src = hyp.get("producto") if hyp else "verificacion-visual"
        print(
            f"    - Check {idx_label} ({seg.segment_id}, {label_src}): "
            f"-> {len(vis_events)} evento(s) | {res2.latency_sec:.1f}s "
            f"[{res2.key_source.upper()}/{res2.tier_used}/{res2.model_used}] | "
            f"in={res2.usage.get('prompt_tokens', 0)} (cache={res2.usage.get('cached_tokens', 0)})"
        )
        for ev in vis_events:
            if not isinstance(ev, dict):
                continue
            seg_ini = float(ev.get("segundo_en_clip", 0) or 0)
            seg_fin = float(ev.get("segundo_fin_clip", seg_ini) or seg_ini)
            ev["_archivo"] = seg.archivo
            ev["_clip_offset_sec"] = v_start
            ev["_abs_start_sec"] = v_start + max(0.0, seg_ini)
            ev["_abs_end_sec"] = v_start + max(seg_ini, seg_fin)
            ev["_source"] = "visual"
            events_by_file[seg.archivo].append(ev)

    num_visual_calls = 0
    used_visual_batch = False
    if cfg.visual_confirm_mode == "video" and cfg.visual_batch_size > 1 and len(visual_targets) >= 2:
        batches = partition_visual_targets(
            visual_targets,
            max_batch_size=cfg.visual_batch_size,
            max_batch_duration_sec=cfg.visual_batch_max_duration_sec,
        )
        print(
            f"  [Paso 2 - Visual] {len(visual_targets)} verificación(es) quirúrgica(s) "
            f"agrupadas en {len(batches)} lote(s) de hasta {cfg.visual_batch_size} clips (video)..."
        )
        for b_idx, batch in enumerate(batches, 1):
            num_visual_calls += 1
            if len(batch) == 1:
                seg, v_start, v_end, hyp = batch[0]
                _run_single_visual_target(
                    group_dir / f"lote_{b_idx:02d}_{seg.segment_id}",
                    f"{b_idx}/{len(batches)}",
                    seg,
                    v_start,
                    v_end,
                    hyp,
                )
                continue

            used_visual_batch = True
            batch_dir = group_dir / f"lote_{b_idx:02d}"
            batch_segments: List[VisualBatchSegmentMap] = []
            for i, (seg, v_start, v_end, hyp) in enumerate(batch, 1):
                pv = pv_by_file[seg.archivo]
                batch_segments.append(
                    VisualBatchSegmentMap(
                        clip_id=f"V{i}",
                        clip_index=i,
                        source_segment_id=seg.segment_id,
                        archivo=seg.archivo,
                        fecha=seg.fecha,
                        hora_inicio_bloque=seg.hora_inicio_bloque,
                        video_path=pv.video_path,
                        orig_start_sec=v_start,
                        orig_end_sec=v_end,
                        audio_hypothesis=hyp,
                    )
                )

            batch_video_path, batch_segments = build_concat_visual_batch(
                batch_segments,
                batch_dir / f"lote_{b_idx:02d}.mp4",
                max_size_mb=cfg.max_inline_clip_mb,
                target_width=1280,
                target_fps=cfg.video_fps,
                separator_sec=cfg.visual_batch_separator_sec,
                include_audio=True,
            )
            total_batch_sec = batch_segments[-1].batch_end_sec if batch_segments else 0.0
            batch_mb = batch_video_path.stat().st_size / (1024 * 1024)
            u_prompt = build_visual_batch_user_prompt(batch_segments, total_batch_sec)
            res2 = _video_fn(
                file_path=batch_video_path,
                prompt=u_prompt,
                response_schema=VISUAL_BATCH_RESPONSE_SCHEMA,
                model=visual_model,
                reasoning_effort=cfg.reasoning_effort,
                system_prompt=system_prompt,
                service_tier=cfg.service_tier,
                paid_service_tier=cfg.paid_service_tier,
                allow_standard_fallback=cfg.allow_standard_fallback,
                fallback_model=cfg.fallback_model,
                free_cooldown_sec=cfg.free_cooldown_sec,
                free_rpm_max_retries=cfg.free_rpm_max_retries,
                free_rpm_max_wait_sec=cfg.free_rpm_max_wait_sec,
                free_models=visual_free_models,
                paid_model=paid_model,
                return_meta=True,
            )
            _accumulate_usage(stats, res2)
            vis_events = res2.data.get("eventos", []) or []
            clips_desc = ", ".join(f"{bs.clip_id}({bs.source_segment_id})" for bs in batch_segments)
            print(
                f"    - Lote {b_idx}/{len(batches)} [{clips_desc}] ({batch_mb:.2f} MB, {total_batch_sec:.0f}s) "
                f"-> {len(vis_events)} evento(s) | {res2.latency_sec:.1f}s "
                f"[{res2.key_source.upper()}/{res2.tier_used}/{res2.model_used}] | "
                f"in={res2.usage.get('prompt_tokens', 0)} (cache={res2.usage.get('cached_tokens', 0)})"
            )
            for ev in vis_events:
                if not isinstance(ev, dict):
                    continue
                b_ini = float(ev.get("segundo_en_clip", 0) or 0)
                b_fin = float(ev.get("segundo_fin_clip", b_ini) or b_ini)
                vseg = map_visual_batch_event_to_segment(
                    clip_id=str(ev.get("clip_id", "") or ""),
                    batch_sec=b_ini,
                    batch_segments=batch_segments,
                )
                if vseg is None:
                    continue
                orig_s = visual_batch_second_to_orig_second(b_ini, vseg)
                orig_e = visual_batch_second_to_orig_second(max(b_ini, b_fin), vseg)
                if orig_e < orig_s:
                    orig_e = orig_s
                ev["_archivo"] = vseg.archivo
                ev["_clip_offset_sec"] = 0.0
                ev["segundo_en_clip"] = int(round(orig_s))
                ev["segundo_fin_clip"] = int(round(orig_e))
                ev["_abs_start_sec"] = orig_s
                ev["_abs_end_sec"] = orig_e
                ev["_source"] = "visual_batch"
                events_by_file[vseg.archivo].append(ev)
    else:
        print(f"  [Paso 2 - Visual] {len(visual_targets)} verificación(es) quirúrgica(s) ({cfg.visual_confirm_mode})...")
        for v_idx, (seg, v_start, v_end, hyp) in enumerate(visual_targets, 1):
            num_visual_calls += 1
            _run_single_visual_target(
                group_dir / f"vis_{v_idx:02d}_{seg.segment_id}",
                f"{v_idx}/{len(visual_targets)}",
                seg,
                v_start,
                v_end,
                hyp,
            )

    now_str = datetime.now(ZoneInfo(cfg.timezone)).strftime("%Y-%m-%d %H:%M:%S")
    touched_dates: set[str] = set()
    total_movements_group = 0
    step2_tag = "hybrid-2p-lote" if used_visual_batch else "hybrid-2p"

    for pv in group:
        clean_ev = deduplicate_overlap_events(events_by_file.get(pv.row.archivo, []), window_sec=25.0)
        clean_ev = attach_event_uids(pv.row.archivo, pv.row.fecha, pv.row.hora_inicio, clean_ev)
        movement_rows = _build_movement_rows(pv.row.archivo, pv.row.fecha, pv.row.hora_inicio, clean_ev)
        sheets.append_movements(movement_rows)
        catalog = sheets.upsert_catalog(catalog, clean_ev, pv.row.fecha)
        sheets.record_processed_video(
            [
                pv.row.archivo,
                pv.row.fecha,
                pv.row.hora_inicio,
                pv.actual_dur_min,
                pv.active_minutes,
                pv.audio.status,
                len(movement_rows),
                f"{res1.model_used} ({cfg.reasoning_effort}/{step2_tag})",
                now_str,
                "PROCESADO",
            ]
        )
        drive.mark_video_analyzed(pv.row.fecha, pv.row.archivo, pv.video_dir, status="SI")
        sync_video_events_to_sqlite(
            cfg,
            archivo=pv.row.archivo,
            fecha=pv.row.fecha,
            hora_inicio_bloque=pv.row.hora_inicio,
            clean_events=clean_ev,
            catalog=catalog,
        )
        touched_dates.add(pv.row.fecha)
        total_movements_group += len(movement_rows)
        print(f"  Guardado [{pv.row.archivo}]: {len(movement_rows)} movimiento(s).")

    for d_str in sorted(touched_dates):
        sheets.update_daily_summary(d_str)

    p_tok = stats["prompt_tokens"]
    c_tok = stats["cached_tokens"]
    cache_pct = round(100.0 * c_tok / p_tok, 1) if p_tok > 0 else 0.0
    cb_info = breaker.summary()
    print(
        f"  [Resumen Grupo {group_idx}] movimientos={total_movements_group} | "
        f"llamadas=1+{num_visual_calls} ({len(visual_targets)} clips) | "
        f"tokens_in={p_tok} (cached={c_tok}, {cache_pct}%) | "
        f"tokens_out={stats['completion_tokens']} | thinking={stats['reasoning_tokens']}"
    )
    print(
        f"  [Circuit Breaker RAM] free_ok={cb_info['free_calls_succeeded']}/{cb_info['free_calls_attempted']} | "
        f"paid_ok={cb_info['paid_calls_succeeded']} | free_agotada={cb_info['daily_exhausted']} | "
        f"rpm_esperas={cb_info['free_rpm_waits']} | saltos_503={cb_info['free_503_fallbacks']}"
    )
    return catalog


def _prepare_batch_jsonl_for_groups(
    groups: List[List[PreparedVideo]],
    cfg: AnalyzerConfig,
    catalog: List[Dict[str, str]],
    work_dir: Path,
    submit: bool,
) -> None:
    entries: List[Dict[str, Any]] = []
    system_prompt = build_static_system_prompt(catalog, cfg.currency_symbol)
    for g_idx, group in enumerate(groups, 1):
        g_dir = work_dir / f"batch_g{g_idx:02d}"
        segments: List[AudioSegmentMap] = []
        s_cnt = 0
        for pv in group:
            if pv.duration_sec <= 0:
                continue
            s_cnt += 1
            segments.append(
                AudioSegmentMap(
                    segment_id=f"S{s_cnt}",
                    segment_index=s_cnt,
                    archivo=pv.row.archivo,
                    fecha=pv.row.fecha,
                    hora_inicio_bloque=pv.row.hora_inicio,
                    video_path=pv.video_path,
                    orig_start_sec=0.0,
                    orig_end_sec=pv.duration_sec,
                    audio_status=pv.audio.status,
                )
            )
        audio_path, segments = extract_concat_audio(
            segments, g_dir / f"grupo_{g_idx:02d}.mp3", gap_sec=1.0, audio_format="mp3", bitrate=cfg.audio_bitrate_bps
        )
        total_audio_sec = segments[-1].concat_end_sec if segments else 0.0
        u_prompt = build_audio_group_user_prompt(segments, total_audio_sec)
        import base64

        a_b64 = base64.b64encode(audio_path.read_bytes()).decode("ascii")
        user_parts = [
            {"type": "text", "text": u_prompt},
            {"type": "input_audio", "input_audio": {"data": a_b64, "format": "mp3"}},
        ]
        msgs = build_chat_messages(user_parts, system_prompt=system_prompt)
        cid = f"grupo_{g_idx:02d}_{group[0].row.archivo}_a_{group[-1].row.archivo}"
        entries.append(
            build_batch_request_entry(
                custom_id=cid,
                model=cfg.gemini_model,
                messages=msgs,
                response_schema=AUDIO_STEP1_RESPONSE_SCHEMA,
                reasoning_effort=cfg.reasoning_effort,
            )
        )

    out_jsonl = Path.cwd() / f"batch_fase2_{datetime.now(ZoneInfo(cfg.timezone)).strftime('%Y%m%d_%H%M%S')}.jsonl"
    write_batch_jsonl(entries, out_jsonl)
    print(f"\nArchivo Batch JSONL generado ({len(entries)} solicitud(es)): {out_jsonl}")

    _, paid_key = resolve_api_keys()
    if submit and paid_key:
        batch_obj = submit_batch_jsonl(out_jsonl, api_key=paid_key)
        print(f"Batch enviado correctamente -> ID: {batch_obj.get('id')} | estado: {batch_obj.get('status')}")
        print(f"Consulta luego con: python3 -m fase2_analizador --batch-status {batch_obj.get('id')}")
    elif submit:
        print(
            "Aviso: El modo Batch API (-50%) requiere Paid Tier (`GEMINI_PAID_KEY_V2`). "
            "No se encontró `GEMINI_PAID_KEY_V2`, así que el JSONL quedó listo localmente sin enviarse."
        )


def _run_compare_fps(
    pv: PreparedVideo,
    cfg: AnalyzerConfig,
    catalog: List[Dict[str, str]],
) -> int:
    """Ejecuta una prueba comparativa controlada 1.0 FPS vs 0.5 FPS sobre una ventana real (sin escribir Sheets)."""
    if pv.duration_sec <= 0:
        print("El video seleccionado no tiene duración válida para comparar FPS.")
        return 0

    s_t = 0.0
    e_t = min(pv.duration_sec, 75.0)
    print(
        f"\n[Comparativa FPS] Video: {pv.row.archivo} | Ventana elegida: "
        f"{int(s_t//60):02d}:{int(s_t%60):02d} -> {int(e_t//60):02d}:{int(e_t%60):02d} ({e_t - s_t:.1f}s)"
    )

    cmp_dir = pv.video_dir / "compare_fps"
    raw_clip = cmp_dir / "cmp_raw.mp4"
    has_audio = pv.audio.status == "OK"
    cut_clip(pv.video_path, raw_clip, s_t, e_t, include_audio=has_audio)

    system_prompt = build_static_system_prompt(catalog, cfg.currency_symbol)
    prompt = build_analysis_prompt(
        fecha_video=pv.row.fecha,
        hora_inicio_bloque=pv.row.hora_inicio,
        clip_offset_sec=s_t,
        clip_duration_sec=max(1.0, e_t - s_t),
        has_real_audio=has_audio,
        catalog_items=[],
        currency_symbol=cfg.currency_symbol,
    )

    rows_summary: List[Tuple[str, float, GeminiCallResult]] = []
    for label, fps_val in [("1.0 FPS (MP4)", 1.0), ("0.5 FPS (MP4)", 0.5)]:
        out_mp4 = cmp_dir / f"cmp_{str(fps_val).replace('.', '')}.mp4"
        compress_clip_for_api(
            raw_clip,
            out_mp4,
            max_size_mb=cfg.max_inline_clip_mb,
            target_fps=fps_val,
            include_audio=has_audio,
            force_reencode=True,
        )
        size_mb = out_mp4.stat().st_size / (1024 * 1024)
        print(f"  Probando {label} ({size_mb:.2f} MB) con {cfg.gemini_model} (thinking={cfg.reasoning_effort})...")
        res = analyze_video_clip(
            file_path=out_mp4,
            prompt=prompt,
            response_schema=OPENAI_RESPONSE_SCHEMA,
            model=cfg.gemini_model,
            reasoning_effort=cfg.reasoning_effort,
            system_prompt=system_prompt,
            service_tier=cfg.service_tier,
            paid_service_tier=cfg.paid_service_tier,
            allow_standard_fallback=cfg.allow_standard_fallback,
            fallback_model=cfg.fallback_model,
            free_cooldown_sec=cfg.free_cooldown_sec,
            free_rpm_max_retries=cfg.free_rpm_max_retries,
            free_rpm_max_wait_sec=cfg.free_rpm_max_wait_sec,
            return_meta=True,
        )
        rows_summary.append((label, size_mb, res))

    print("\n=== RESULTADO COMPARATIVA 1.0 FPS vs 0.5 FPS ===")
    for label, size_mb, res in rows_summary:
        evs = res.data.get("eventos", []) or []
        print(
            f"- {label}: peso={size_mb:.2f} MB | latencia={res.latency_sec:.1f}s | "
            f"tokens_in={res.usage.get('prompt_tokens', 0)} (cache={res.usage.get('cached_tokens', 0)}) | "
            f"out={res.usage.get('completion_tokens', 0)} | think={res.usage.get('reasoning_tokens', 0)} | "
            f"eventos={len(evs)}"
        )
        for ev in evs:
            print(
                f"    * {ev.get('tipo_movimiento')} | {ev.get('producto')} | "
                f"monto={ev.get('monto_detectado')} | pago={ev.get('metodo_pago')} | "
                f"conf={ev.get('confianza')} | reloj={ev.get('hora_reloj_camara')}"
            )
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fase2_analizador",
        description="Analizador automático de grabaciones Tapo C210 con Gemini 4 + Google Sheets.",
    )
    parser.add_argument("--config", help="Ruta al archivo JSON de configuración (por defecto fase2_config.json).")
    parser.add_argument("--dry-run", action="store_true", help="Inspecciona Drive, Sheets y estado de audio sin gastar Gemini API.")
    parser.add_argument("--list-only", action="store_true", help="Solo lista videos pendientes según Drive y Sheets.")
    parser.add_argument("--file", dest="target_file", help="Nombre exacto del .mp4 (o varios separados por coma).")
    parser.add_argument("--from-time", dest="from_time", help="Procesar videos desde HH:MM:SS en adelante (ej. 06:30:00).")
    parser.add_argument("--local-video", help="Ruta local ya descargada correspondiente a --file (evita re-descargar).")
    parser.add_argument("--limit", type=int, default=None, help="Número máximo de videos a procesar en esta corrida.")
    parser.add_argument("--model", dest="gemini_model", help="Modelo Gemini a usar (ej. gemini-4-hydrogen).")
    parser.add_argument(
        "--thinking",
        dest="reasoning_effort",
        choices=["low", "medium", "high", "xhigh"],
        help="Nivel de razonamiento del modelo (thinking_level).",
    )
    parser.add_argument(
        "--mode",
        dest="pipeline_mode",
        choices=["hybrid", "video"],
        help="Modo de análisis: hybrid (2 pasos audio->visual) o video directo.",
    )
    parser.add_argument(
        "--visual-mode",
        dest="visual_confirm_mode",
        choices=["keyframes", "video"],
        help="Modo visual para Paso 2: keyframes (fotos) o video (mini-clip).",
    )
    parser.add_argument(
        "--visual-batch-size",
        dest="visual_batch_size",
        type=int,
        help="Máximo de clips visuales agrupados por llamada en Paso 2 (default 4, 1=individual).",
    )
    parser.add_argument("--fps", dest="video_fps", type=float, help="FPS para modo video (ej. 1.0 o 0.5).")
    parser.add_argument("--group-hours", dest="group_hours", type=float, help="Horas máximas por paquete agrupado (ej. 2.0).")
    parser.add_argument(
        "--max-group-active-min",
        dest="max_group_active_min",
        type=float,
        help="Tope máximo de minutos activos por paquete agrupado (ej. 30.0).",
    )
    parser.add_argument(
        "--service-tier",
        dest="service_tier",
        choices=["standard", "flex", "batch"],
        help="Modalidad de inferencia API: standard (Free/Paid), flex (-50%% síncrono Paid) o batch (-50%% asíncrono Paid).",
    )
    parser.add_argument(
        "--free-cooldown-sec",
        dest="free_cooldown_sec",
        type=float,
        help="Segundos de cooldown en RAM para Free Tier tras 503 o RPM persistente (default 150).",
    )
    parser.add_argument(
        "--free-rpm-retries",
        dest="free_rpm_max_retries",
        type=int,
        help="Reintentos máximos en Free Tier ante 429 RPM corto antes de saltar a Paid (default 2).",
    )
    parser.add_argument("--batch-status", dest="batch_status", help="Consulta el estado de un lote Batch API por su ID.")
    parser.add_argument("--compare-fps", action="store_true", help="Compara 1.0 FPS vs 0.5 FPS sobre el video seleccionado sin tocar Sheets.")
    parser.add_argument("--min-duration-min", type=float, default=None, help="Duración mínima en minutos para incluir videos.")
    parser.add_argument("--force", action="store_true", help="Permite procesar aunque ya aparezca marcado como analizado.")
    parser.add_argument("--run-cycle", action="store_true", help="Ejecuta un único ciclo del orquestador automático y termina.")
    parser.add_argument("--watch", action="store_true", help="Ejecuta el orquestador en bucle continuo compatible con systemd.")
    return parser


LONG_RETRY_503_DELAYS_SEC: Tuple[int, ...] = (180,)


def _is_transient_503_504(exc: GeminiClientError) -> bool:
    """Identifica indisponibilidad temporal HTTP 503/504 de Gemini."""
    if exc.status_code in (503, 504):
        return True
    msg = str(exc)
    return "HTTP 503" in msg or "HTTP 504" in msg


def _execute_group_with_503_retries(
    run_fn: Callable[[], Any],
    group_label: str,
    tz_lima: ZoneInfo,
    long_delays_sec: Tuple[int, ...] = LONG_RETRY_503_DELAYS_SEC,
    force_free_only: bool = True,
) -> Any:
    """Ejecuta un grupo con pausa larga ante 503/504 conservando `/tmp/` (operación continua 24/7)."""
    _ = tz_lima, force_free_only
    attempt = 0
    while True:
        try:
            return run_fn()
        except GeminiClientError as exc:
            if not _is_transient_503_504(exc):
                raise
            if attempt >= len(long_delays_sec):
                print(
                    f"  [Orquestador] HTTP {exc.status_code or '503/504'} persistente en {group_label} "
                    f"tras {len(long_delays_sec)} pausa(s) larga(s): cerrando ciclo limpio."
                )
                raise
            wait_s = int(long_delays_sec[attempt])
            attempt += 1
            print(
                f"  [Orquestador] HTTP {exc.status_code or '503/504'} en {group_label}: "
                f"pausa larga {attempt}/{len(long_delays_sec)} de {wait_s}s conservando archivos en /tmp/..."
            )
            time.sleep(wait_s)


def _run_orchestrated_cycle(
    cfg: AnalyzerConfig,
    gemini_client: GeminiClient,
    retry_store: FileRetryStore,
    last_pacific_day: Optional[str] = None,
    dry_run: bool = False,
) -> Tuple[int, str]:
    """Ejecuta un único ciclo del orquestador 24/7 Free-only (Carril 1 90 min + cola Carril 2)."""
    logs_dir = Path(getattr(cfg, "logs_dir", "logs"))
    lock_path = logs_dir / "fase2_watch.lock"
    tz_lima = ZoneInfo(getattr(cfg, "timezone", "America/Lima"))
    now_utc = datetime.now(timezone.utc)
    now_lima = now_utc.astimezone(tz_lima)

    pacific_day = get_pacific_quota_day(now_utc)
    if last_pacific_day is not None and pacific_day != last_pacific_day:
        gemini_client.reset_rpd_state()
        print(
            f"[Orquestador] Cambio de día en America/Los_Angeles "
            f"({last_pacific_day} -> {pacific_day}): RPD reiniciado en RAM."
        )

    max_wait_min = int(getattr(cfg, "max_wait_before_flush_min", 150))
    min_age_sec = int(getattr(cfg, "min_file_age_sec", 120))
    daily_flush_time = str(getattr(cfg, "daily_flush_time", "23:30") or "").strip()
    inactivity_flush_min = int(getattr(cfg, "inactivity_flush_min", 90))
    _, audio_free_models, _, visual_free_models = resolve_lane_models(cfg)

    op_date = get_operational_date(now_lima)
    phase = evaluate_schedule_phase(now_lima)
    queue_store = VisualQueueStore(cfg.visual_queue_path, dry_run=dry_run)
    gemini_client.allow_paid_fallback = False

    try:
        with ProcessLock(lock_path):
            drive = DriveSync(
                cfg.drive_folder_id,
                backend=cfg.google_backend,
                credentials_file=cfg.google_credentials_file,
            )
            sheets = SheetsStore(
                cfg.spreadsheet_id,
                backend=cfg.google_backend,
                credentials_file=cfg.google_credentials_file,
            )

            base_tmp = Path(cfg.temp_dir) if cfg.temp_dir else None
            work_dir = Path(tempfile.mkdtemp(prefix="fase2_cycle_", dir=str(base_tmp) if base_tmp else None))
            try:
                _, index_rows, _ = drive.read_index_general(work_dir)
                processed_sheet = sheets.load_processed_videos()
                lane1_rows, lane2_rows = split_lanes(
                    rows=index_rows,
                    processed_videos=processed_sheet,
                    operational_date=op_date,
                )

                latest_activity_lima: Optional[datetime] = None
                for r in index_rows:
                    if r.subido_drive.strip().upper() == "SI":
                        dt_r = _parse_video_start_dt(r.fecha, r.hora_fin or r.hora_inicio)
                        if dt_r is not None:
                            dt_lima = dt_r.replace(tzinfo=tz_lima)
                            if latest_activity_lima is None or dt_lima > latest_activity_lima:
                                latest_activity_lima = dt_lima

                plan = select_next_dispatch(
                    lane1_rows=lane1_rows,
                    lane2_rows=lane2_rows,
                    now_lima=now_lima,
                    phase=phase,
                    group_hours=cfg.group_hours,
                    max_group_active_min=cfg.max_group_active_min,
                    max_wait_before_flush_min=max_wait_min,
                    latest_video_activity_lima=latest_activity_lima,
                    daily_flush_time=daily_flush_time,
                    inactivity_flush_min=inactivity_flush_min,
                    free_rpd_exhausted=gemini_client.is_free_rpd_exhausted(audio_free_models),
                )

                print(
                    f"[Ciclo {now_lima.strftime('%Y-%m-%d %H:%M:%S')}] "
                    f"op_date={op_date} | phase={phase.value} | action={plan.action} | "
                    f"lane={plan.lane} | {plan.reason}"
                )

                catalog = sheets.load_catalog()

                if plan.action == "DISPATCH" and plan.rows:
                    ready_pvs: List[PreparedVideo] = []
                    for row in plan.rows:
                        metadata = drive.get_video_metadata(row.fecha, row.archivo)
                        is_ready, ready_reason = validate_drive_file_ready(
                            row=row,
                            metadata=metadata,
                            now_utc=now_utc,
                            min_age_sec=min_age_sec,
                        )
                        if not is_ready:
                            print(f"  [Capa 2] {row.archivo} omitido sin fallo: {ready_reason}")
                            continue

                        video_dir = work_dir / row.archivo.replace(".mp4", "")
                        video_dir.mkdir(parents=True, exist_ok=True)
                        video_path = video_dir / row.archivo
                        drive.download_video(row.fecha, row.archivo, video_path)

                        ok_integrity, int_reason = validate_local_video_integrity(video_path)
                        if not ok_integrity:
                            if not dry_run:
                                count, exhausted = retry_store.record_failure(row.archivo)
                                print(
                                    f"  [Capa 3] {row.archivo} falló integridad "
                                    f"({count}/{retry_store.max_retries}): {int_reason}"
                                )
                                if exhausted:
                                    now_str = datetime.now(tz_lima).strftime("%Y-%m-%d %H:%M:%S")
                                    sheets.record_processed_video(
                                        [
                                            row.archivo,
                                            row.fecha,
                                            row.hora_inicio,
                                            row.duracion_min,
                                            0.0,
                                            "ERROR",
                                            0,
                                            "CAPA3_INTEGRIDAD",
                                            now_str,
                                            "ERROR_ARCHIVO",
                                        ]
                                    )
                            continue

                        try:
                            pv = _prepare_video(row, cfg, drive, work_dir, local_video=video_path)
                        except Exception as prep_exc:
                            if not dry_run:
                                count, exhausted = retry_store.record_failure(row.archivo)
                                print(
                                    f"  [Capa 3] {row.archivo} falló preparación "
                                    f"({count}/{retry_store.max_retries}): {prep_exc}"
                                )
                                if exhausted:
                                    now_str = datetime.now(tz_lima).strftime("%Y-%m-%d %H:%M:%S")
                                    sheets.record_processed_video(
                                        [
                                            row.archivo,
                                            row.fecha,
                                            row.hora_inicio,
                                            row.duracion_min,
                                            0.0,
                                            "ERROR",
                                            0,
                                            "CAPA3_PREPARACION",
                                            now_str,
                                            "ERROR_ARCHIVO",
                                        ]
                                    )
                            continue

                        if not dry_run:
                            retry_store.clear(row.archivo)
                        ready_pvs.append(pv)

                    hybrid_ready: List[PreparedVideo] = []
                    try:
                        min_dur_sec = max(0.0, float(getattr(cfg, "min_video_duration_min", 1.0)) * 60.0)
                        for pv in ready_pvs:
                            if pv.duration_sec <= 0 or (min_dur_sec > 0 and pv.duration_sec < min_dur_sec):
                                if not dry_run:
                                    _record_empty_video(pv, cfg, drive, sheets)
                            elif cfg.pipeline_mode == "video" or pv.audio.status != "OK":
                                if not dry_run:
                                    catalog = _execute_group_with_503_retries(
                                        run_fn=lambda _pv=pv, _cat=catalog: _process_video_direct_clips(
                                            _pv, cfg, drive, sheets, _cat
                                        ),
                                        group_label=f"video directo {pv.row.archivo}",
                                        tz_lima=tz_lima,
                                    )
                            else:
                                hybrid_ready.append(pv)

                        if hybrid_ready:
                            groups = group_prepared_videos(
                                hybrid_ready,
                                group_hours=cfg.group_hours,
                                max_active_min=cfg.max_group_active_min,
                            )
                            for g_idx, grp in enumerate(groups, 1):
                                g_step1_cache: Dict[str, Any] = {}
                                catalog, _ = _execute_group_with_503_retries(
                                    run_fn=lambda _grp=grp, _idx=g_idx, _cat=catalog, _c=g_step1_cache: _process_carril1_audio_group(
                                        group=_grp,
                                        group_idx=_idx,
                                        cfg=cfg,
                                        drive=drive,
                                        sheets=sheets,
                                        catalog=_cat,
                                        work_dir=work_dir,
                                        queue_store=queue_store,
                                        gemini_client=gemini_client,
                                        step1_cache=_c,
                                        dry_run=dry_run,
                                    ),
                                    group_label=f"carril1 grupo {g_idx}/{len(groups)}",
                                    tz_lima=tz_lima,
                                )
                    except FreeQuotaExhaustedError as exc:
                        print(f"  [Orquestador] Cuota Free RPD agotada en Carril 1: {exc}")
                    except GeminiClientError as exc:
                        if _is_transient_503_504(exc):
                            print(
                                f"  [Orquestador] Carril 1 cerrado limpiamente tras 503/504 ({exc}). "
                                "Se reintentará en el próximo ciclo."
                            )
                        else:
                            raise

                # Drenado de cola Carril 2 (lote grande lleno o flush por cierre/inactividad)
                try:
                    if not gemini_client.is_free_rpd_exhausted(visual_free_models):
                        _drain_carril2_visual_queue(
                            cfg=cfg,
                            drive=drive,
                            sheets=sheets,
                            catalog=catalog,
                            work_dir=work_dir,
                            queue_store=queue_store,
                            gemini_client=gemini_client,
                            latest_video_activity_lima=latest_activity_lima,
                            dry_run=dry_run,
                        )
                    elif queue_store.load():
                        print(
                            "  [Carril 2 - Cola] RPD Free agotado para todos los modelos de Carril 2; "
                            "esperando reset pasivo en America/Los_Angeles."
                        )
                except FreeQuotaExhaustedError as exc:
                    print(f"  [Orquestador] Cuota Free RPD agotada en Carril 2: {exc}")

                return 0, pacific_day
            finally:
                shutil.rmtree(work_dir, ignore_errors=True)
    except LockAcquisitionError as exc:
        print(f"[Orquestador] {exc}")
        return 0, pacific_day


def _run_watch_loop(cfg: AnalyzerConfig) -> int:
    """Bucle continuo compatible con systemd con manejo limpio de SIGTERM/SIGINT."""
    stop_requested = False

    def _handle_signal(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True
        print(f"\n[Watch] Señal {signum} recibida; cerrando limpiamente tras el ciclo actual...")

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    logs_dir = Path(getattr(cfg, "logs_dir", "logs"))
    pacer = FreeTierPacer(min_interval_sec=float(getattr(cfg, "free_min_interval_sec", 60.0)))
    telemetry = QuotaTelemetryLogger(log_dir=logs_dir)
    retry_store = FileRetryStore(
        state_path=logs_dir / "file_retries.json",
        max_retries=int(getattr(cfg, "max_file_retries", 3)),
    )
    gemini_client = GeminiClient(allow_paid_fallback=False, pacer=pacer, telemetry=telemetry)
    poll_sec = max(5, int(getattr(cfg, "poll_interval_sec", 900)))
    last_pacific_day: Optional[str] = None

    print(f"[Watch] Iniciando bucle continuo (pollIntervalSec={poll_sec}s)...")
    while not stop_requested:
        _, last_pacific_day = _run_orchestrated_cycle(
            cfg=cfg,
            gemini_client=gemini_client,
            retry_store=retry_store,
            last_pacific_day=last_pacific_day,
        )
        if stop_requested:
            break
        slept = 0
        while slept < poll_sec and not stop_requested:
            step = min(5, poll_sec - slept)
            time.sleep(step)
            slept += step

    print("[Watch] Apagado limpio completado.")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    cfg = load_config(
        config_path=args.config,
        cli_overrides={
            "gemini_model": args.gemini_model,
            "reasoning_effort": args.reasoning_effort,
            "pipeline_mode": args.pipeline_mode,
            "visual_confirm_mode": args.visual_confirm_mode,
            "visual_batch_size": args.visual_batch_size,
            "video_fps": args.video_fps,
            "group_hours": args.group_hours,
            "max_group_active_min": args.max_group_active_min,
            "service_tier": args.service_tier,
            "free_cooldown_sec": args.free_cooldown_sec,
            "free_rpm_max_retries": args.free_rpm_max_retries,
        },
    )

    if args.batch_status:
        status_obj = get_batch_status(args.batch_status)
        print(json.dumps(status_obj, ensure_ascii=False, indent=2))
        return 0

    if args.watch:
        return _run_watch_loop(cfg)

    if args.run_cycle:
        logs_dir = Path(getattr(cfg, "logs_dir", "logs"))
        pacer = FreeTierPacer(min_interval_sec=float(getattr(cfg, "free_min_interval_sec", 60.0)))
        telemetry = QuotaTelemetryLogger(log_dir=logs_dir)
        retry_store = FileRetryStore(
            state_path=logs_dir / "file_retries.json",
            max_retries=int(getattr(cfg, "max_file_retries", 3)),
        )
        gemini_client = GeminiClient(allow_paid_fallback=False, pacer=pacer, telemetry=telemetry)
        code, _ = _run_orchestrated_cycle(
            cfg=cfg,
            gemini_client=gemini_client,
            retry_store=retry_store,
            dry_run=bool(args.dry_run),
        )
        return code

    if args.local_video and not Path(args.local_video).is_dir() and not args.target_file:
        print("Error: --local-video como archivo requiere indicar --file <nombre_archivo.mp4>.")
        return 2

    if not args.dry_run and not args.list_only:
        try:
            validate_api_key()
        except GeminiClientError as exc:
            print(f"Error de API Key Gemini: {exc}")
            return 1

    drive = DriveSync(
        cfg.drive_folder_id,
        backend=cfg.google_backend,
        credentials_file=cfg.google_credentials_file,
    )
    sheets = SheetsStore(
        cfg.spreadsheet_id,
        backend=cfg.google_backend,
        credentials_file=cfg.google_credentials_file,
    )

    base_tmp = Path(cfg.temp_dir) if cfg.temp_dir else None
    work_dir = Path(tempfile.mkdtemp(prefix="fase2_", dir=str(base_tmp) if base_tmp else None))
    try:
        _, index_rows, _ = drive.read_index_general(work_dir)
        processed_sheet = sheets.load_processed_videos()
        catalog = sheets.load_catalog()

        print(
            f"Estado inicial -> índice Drive: {len(index_rows)} video(s) | "
            f"Videos_Procesados: {len(processed_sheet)} | Catalogo_Detectado: {len(catalog)} producto(s)"
        )

        targets = _select_target_videos(
            index_rows=index_rows,
            processed_sheet=processed_sheet,
            cfg=cfg,
            target_file=args.target_file,
            force=args.force,
            limit=args.limit,
            min_duration_override=args.min_duration_min,
            from_time=args.from_time,
        )

        if not targets:
            print("No hay videos pendientes por analizar con los filtros actuales.")
            return 0

        print(f"Videos seleccionados ({len(targets)}):")
        for r in targets:
            print(f"  * {r.fecha} | {r.hora_inicio}-{r.hora_fin} | {r.duracion_min:.2f} min | {r.tamano_mb:.1f} MB | {r.archivo}")

        if args.list_only:
            return 0

        local_p = Path(args.local_video) if args.local_video else None
        first_target_name = args.target_file.split(",")[0].strip().lower() if args.target_file else ""
        prepared: List[PreparedVideo] = []
        for r in targets:
            print(f"\nPreparando {r.archivo}...")
            use_local: Optional[Path] = None
            if local_p is not None:
                if local_p.is_dir():
                    cand_local = local_p / r.archivo
                    if cand_local.is_file():
                        use_local = cand_local
                elif r.archivo.lower() == first_target_name:
                    use_local = local_p
            prepared.append(
                _prepare_video(
                    row=r,
                    cfg=cfg,
                    drive=drive,
                    work_dir=work_dir,
                    local_video=use_local,
                )
            )

        if args.compare_fps:
            return _run_compare_fps(prepared[0], cfg, catalog)

        if args.dry_run:
            active_pvs = [pv for pv in prepared if pv.duration_sec > 0 and pv.audio.status == "OK"]
            groups = group_prepared_videos(active_pvs, cfg.group_hours, cfg.max_group_active_min)
            print(f"\n[DRY-RUN] Paquetes híbridos propuestos: {len(groups)} grupo(s) (sin llamadas a Gemini ni cambios en Sheets/Drive).")
            for gi, grp in enumerate(groups, 1):
                mins = sum(pv.active_minutes for pv in grp)
                print(f"  * Grupo {gi}: {len(grp)} video(s), {mins:.2f} min activos ({grp[0].row.hora_inicio}->{grp[-1].row.hora_fin})")
            if cfg.service_tier == "batch" and groups:
                _prepare_batch_jsonl_for_groups(groups, cfg, catalog, work_dir, submit=False)
            return 0

        # Separar videos sin movimiento, videos sin audio usable (`MUDO_CAMARA`), y videos con audio para flujo híbrido
        hybrid_ready: List[PreparedVideo] = []
        for pv in prepared:
            if pv.duration_sec <= 0:
                _record_empty_video(pv, cfg, drive, sheets)
            elif cfg.pipeline_mode == "video" or pv.audio.status != "OK":
                if pv.audio.status != "OK":
                    print(f"  [{pv.row.archivo}] Audio {pv.audio.status}: usando ruta visual directa.")
                catalog = _process_video_direct_clips(pv, cfg, drive, sheets, catalog)
            else:
                hybrid_ready.append(pv)

        if hybrid_ready:
            groups = group_prepared_videos(
                hybrid_ready,
                group_hours=cfg.group_hours,
                max_active_min=cfg.max_group_active_min,
            )
            if cfg.service_tier == "batch":
                _prepare_batch_jsonl_for_groups(groups, cfg, catalog, work_dir, submit=True)
            else:
                for g_idx, grp in enumerate(groups, 1):
                    catalog = _process_hybrid_group(
                        group=grp,
                        group_idx=g_idx,
                        cfg=cfg,
                        drive=drive,
                        sheets=sheets,
                        catalog=catalog,
                        work_dir=work_dir,
                    )

        return 0
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
