"""Carga y validación de configuración para el analizador de Fase 2."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional


@dataclass
class AnalyzerConfig:
    drive_folder_id: str = ""
    spreadsheet_id: str = ""
    google_backend: str = "auto"
    google_credentials_file: str = ""
    gemini_model: str = "gemini-4-hydrogen"
    reasoning_effort: str = "high"
    fallback_model: str = ""
    service_tier: str = "standard"
    paid_service_tier: str = "flex"
    allow_standard_fallback: bool = False
    free_cooldown_sec: float = 150.0
    free_rpm_max_retries: int = 2
    free_rpm_max_wait_sec: float = 60.0
    roi_box: Optional[List[float]] = None
    pipeline_mode: str = "hybrid"
    visual_confirm_mode: str = "video"
    visual_keyframes_count: int = 5
    visual_batch_size: int = 4
    visual_batch_separator_sec: float = 1.0
    video_fps: float = 1.0
    group_hours: float = 2.0
    max_group_active_min: float = 30.0
    max_inline_clip_mb: float = 9.5
    currency_symbol: str = "S/"
    timezone: str = "America/Lima"
    quota_reset_timezone: str = "America/Los_Angeles"
    operational_cutoff_time: str = "23:00"
    sla_deadline: str = "03:45"
    sla_rescue_start: str = "03:20"
    poll_interval_sec: int = 900
    max_wait_before_flush_min: int = 150
    free_min_interval_sec: float = 60.0
    min_file_age_sec: int = 120
    max_file_retries: int = 3
    logs_dir: str = "logs"
    min_video_duration_min: float = 1.0
    motion_sample_step_sec: int = 3
    motion_threshold_rms: float = 9.0
    motion_spike_rms: float = 15.0
    motion_min_hits: int = 2
    clip_pad_before_sec: int = 8
    clip_pad_after_sec: int = 8
    clip_merge_gap_sec: int = 25
    clip_max_duration_sec: int = 150
    clip_overlap_sec: int = 10
    temp_dir: str = ""


_KEY_MAP = {
    "driveFolderId": "drive_folder_id",
    "spreadsheetId": "spreadsheet_id",
    "googleBackend": "google_backend",
    "googleCredentialsFile": "google_credentials_file",
    "geminiModel": "gemini_model",
    "reasoningEffort": "reasoning_effort",
    "thinkingLevel": "reasoning_effort",
    "fallbackModel": "fallback_model",
    "serviceTier": "service_tier",
    "paidServiceTier": "paid_service_tier",
    "allowStandardFallback": "allow_standard_fallback",
    "freeCooldownSec": "free_cooldown_sec",
    "freeRpmMaxRetries": "free_rpm_max_retries",
    "freeRpmMaxWaitSec": "free_rpm_max_wait_sec",
    "roiBox": "roi_box",
    "pipelineMode": "pipeline_mode",
    "visualConfirmMode": "visual_confirm_mode",
    "visualKeyframesCount": "visual_keyframes_count",
    "visualBatchSize": "visual_batch_size",
    "visualBatchSeparatorSec": "visual_batch_separator_sec",
    "videoFps": "video_fps",
    "groupHours": "group_hours",
    "maxGroupActiveMin": "max_group_active_min",
    "maxInlineClipMB": "max_inline_clip_mb",
    "currencySymbol": "currency_symbol",
    "timezone": "timezone",
    "quotaResetTimezone": "quota_reset_timezone",
    "operationalCutoffTime": "operational_cutoff_time",
    "slaDeadline": "sla_deadline",
    "slaRescueStart": "sla_rescue_start",
    "pollIntervalSec": "poll_interval_sec",
    "maxWaitBeforeFlushMin": "max_wait_before_flush_min",
    "freeMinIntervalSec": "free_min_interval_sec",
    "minFileAgeSec": "min_file_age_sec",
    "maxFileRetries": "max_file_retries",
    "logsDir": "logs_dir",
    "minVideoDurationMin": "min_video_duration_min",
    "motionSampleStepSec": "motion_sample_step_sec",
    "motionThresholdRms": "motion_threshold_rms",
    "motionSpikeRms": "motion_spike_rms",
    "motionMinHits": "motion_min_hits",
    "clipPadBeforeSec": "clip_pad_before_sec",
    "clipPadAfterSec": "clip_pad_after_sec",
    "clipMergeGapSec": "clip_merge_gap_sec",
    "clipMaxDurationSec": "clip_max_duration_sec",
    "clipOverlapSec": "clip_overlap_sec",
    "tempDir": "temp_dir",
}


def validate_roi_box(roi: Any) -> Optional[List[float]]:
    if roi is None or roi == [] or roi == "":
        return None
    if not isinstance(roi, (list, tuple)) or len(roi) != 4:
        raise ValueError(f"roiBox inválido: se esperaba lista de 4 números [x1, y1, x2, y2], recibido {roi!r}")
    x1, y1, x2, y2 = (float(roi[0]), float(roi[1]), float(roi[2]), float(roi[3]))
    if not (0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0):
        raise ValueError(f"roiBox fuera de rango normalizado 0..1 (x1<x2, y1<y2): {roi!r}")
    return [round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4)]


def resolve_default_config_path() -> Optional[Path]:
    cwd_cfg = Path.cwd() / "fase2_config.json"
    if cwd_cfg.is_file():
        return cwd_cfg
    repo_cfg = Path(__file__).resolve().parent.parent / "fase2_config.json"
    if repo_cfg.is_file():
        return repo_cfg
    return None


def load_config(
    config_path: Optional[str] = None,
    cli_overrides: Optional[Dict[str, Any]] = None,
) -> AnalyzerConfig:
    cfg = AnalyzerConfig()

    chosen_path: Optional[Path] = None
    if config_path:
        chosen_path = Path(config_path)
        if not chosen_path.is_file():
            raise FileNotFoundError(f"No se encontró el archivo de configuración: {chosen_path}")
    else:
        chosen_path = resolve_default_config_path()

    if chosen_path is not None and chosen_path.is_file():
        with chosen_path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            raise ValueError(f"El archivo {chosen_path} debe contener un objeto JSON.")
        for json_key, attr_name in _KEY_MAP.items():
            if json_key in raw and raw[json_key] is not None:
                setattr(cfg, attr_name, raw[json_key])
            elif attr_name in raw and raw[attr_name] is not None:
                setattr(cfg, attr_name, raw[attr_name])

    env_folder = os.environ.get("FASE2_DRIVE_FOLDER_ID", "").strip()
    if env_folder:
        cfg.drive_folder_id = env_folder

    env_sheet = os.environ.get("FASE2_SPREADSHEET_ID", "").strip()
    if env_sheet:
        cfg.spreadsheet_id = env_sheet

    env_backend = os.environ.get("FASE2_GOOGLE_BACKEND", "").strip()
    if env_backend:
        cfg.google_backend = env_backend

    env_creds = os.environ.get("FASE2_GOOGLE_CREDENTIALS_FILE", "").strip()
    if env_creds:
        cfg.google_credentials_file = env_creds
    elif not str(cfg.google_credentials_file or "").strip():
        env_app_creds = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
        if env_app_creds:
            cfg.google_credentials_file = env_app_creds

    env_model = os.environ.get("FASE2_GEMINI_MODEL", "").strip()
    if env_model:
        cfg.gemini_model = env_model

    env_thinking = os.environ.get("FASE2_THINKING_LEVEL", "").strip()
    if env_thinking:
        cfg.reasoning_effort = env_thinking

    env_tier = os.environ.get("FASE2_SERVICE_TIER", "").strip()
    if env_tier:
        cfg.service_tier = env_tier

    if cli_overrides:
        for attr_name, val in cli_overrides.items():
            if val is not None and hasattr(cfg, attr_name):
                setattr(cfg, attr_name, val)

    # Normalizar y validar opciones
    cfg.google_backend = str(cfg.google_backend or "auto").strip().lower()
    if cfg.google_backend not in ("auto", "google_api", "cli"):
        raise ValueError(f"google_backend inválido: {cfg.google_backend!r} (usa auto|google_api|cli)")
    cfg.google_credentials_file = str(cfg.google_credentials_file or "").strip()

    cfg.gemini_model = str(cfg.gemini_model or "gemini-4-hydrogen").strip()
    cfg.reasoning_effort = str(cfg.reasoning_effort or "high").strip().lower()
    if cfg.reasoning_effort not in ("", "low", "medium", "high", "xhigh"):
        raise ValueError(f"reasoning_effort inválido: {cfg.reasoning_effort!r} (usa low|medium|high|xhigh)")

    cfg.fallback_model = str(cfg.fallback_model or "").strip()
    cfg.service_tier = str(cfg.service_tier or "standard").strip().lower()
    if cfg.service_tier not in ("standard", "flex", "batch"):
        raise ValueError(f"service_tier inválido: {cfg.service_tier!r} (usa standard|flex|batch)")

    cfg.paid_service_tier = str(cfg.paid_service_tier or "flex").strip().lower()
    if cfg.paid_service_tier not in ("standard", "flex", "batch"):
        raise ValueError(f"paid_service_tier inválido: {cfg.paid_service_tier!r} (usa standard|flex|batch)")

    cfg.allow_standard_fallback = bool(cfg.allow_standard_fallback)
    cfg.free_cooldown_sec = max(5.0, float(cfg.free_cooldown_sec))
    cfg.free_rpm_max_retries = max(0, min(5, int(cfg.free_rpm_max_retries)))
    cfg.free_rpm_max_wait_sec = max(5.0, float(cfg.free_rpm_max_wait_sec))
    cfg.roi_box = validate_roi_box(cfg.roi_box)

    cfg.pipeline_mode = str(cfg.pipeline_mode or "hybrid").strip().lower()
    if cfg.pipeline_mode not in ("hybrid", "video"):
        raise ValueError(f"pipeline_mode inválido: {cfg.pipeline_mode!r} (usa hybrid|video)")

    cfg.visual_confirm_mode = str(cfg.visual_confirm_mode or "video").strip().lower()
    if cfg.visual_confirm_mode not in ("keyframes", "video"):
        raise ValueError(f"visual_confirm_mode inválido: {cfg.visual_confirm_mode!r} (usa keyframes|video)")

    cfg.visual_keyframes_count = max(1, min(12, int(cfg.visual_keyframes_count)))
    cfg.visual_batch_size = max(1, min(8, int(cfg.visual_batch_size)))
    cfg.visual_batch_separator_sec = max(0.5, min(5.0, float(cfg.visual_batch_separator_sec)))
    cfg.video_fps = max(0.25, min(5.0, float(cfg.video_fps)))
    cfg.group_hours = max(0.25, float(cfg.group_hours))
    cfg.max_group_active_min = max(1.0, float(cfg.max_group_active_min))
    cfg.max_inline_clip_mb = max(1.0, float(cfg.max_inline_clip_mb))
    cfg.min_video_duration_min = float(cfg.min_video_duration_min)
    cfg.motion_sample_step_sec = max(1, int(cfg.motion_sample_step_sec))
    cfg.motion_threshold_rms = float(cfg.motion_threshold_rms)
    cfg.motion_spike_rms = float(cfg.motion_spike_rms)
    cfg.motion_min_hits = max(1, int(cfg.motion_min_hits))
    cfg.clip_pad_before_sec = max(0, int(cfg.clip_pad_before_sec))
    cfg.clip_pad_after_sec = max(0, int(cfg.clip_pad_after_sec))
    cfg.clip_merge_gap_sec = max(0, int(cfg.clip_merge_gap_sec))
    cfg.clip_max_duration_sec = max(30, int(cfg.clip_max_duration_sec))
    cfg.clip_overlap_sec = max(0, min(cfg.clip_overlap_sec, cfg.clip_max_duration_sec // 3))
    cfg.quota_reset_timezone = str(cfg.quota_reset_timezone or "America/Los_Angeles").strip()
    cfg.operational_cutoff_time = str(cfg.operational_cutoff_time or "23:00").strip()
    cfg.sla_deadline = str(cfg.sla_deadline or "03:45").strip()
    cfg.sla_rescue_start = str(cfg.sla_rescue_start or "03:20").strip()
    cfg.poll_interval_sec = max(30, int(cfg.poll_interval_sec))
    cfg.max_wait_before_flush_min = max(1, int(cfg.max_wait_before_flush_min))
    cfg.free_min_interval_sec = max(0.0, float(cfg.free_min_interval_sec))
    cfg.min_file_age_sec = max(0, int(cfg.min_file_age_sec))
    cfg.max_file_retries = max(1, int(cfg.max_file_retries))
    cfg.logs_dir = str(cfg.logs_dir or "logs").strip()

    return cfg
