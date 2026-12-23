"""Carga y validación de configuración para el analizador de Fase 2."""

from __future__ import annotations

from dataclasses import dataclass, field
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
    audio_model: str = ""
    visual_model: str = ""
    audio_free_models: List[str] = field(default_factory=list)
    visual_free_models: List[str] = field(default_factory=list)
    paid_model: str = "gemini-3.8-flash"
    force_free_only: bool = False
    service_tier: str = "standard"
    paid_service_tier: str = "flex"
    allow_standard_fallback: bool = False
    free_cooldown_sec: float = 150.0
    free_rpm_max_retries: int = 2
    free_rpm_max_wait_sec: float = 60.0
    pipeline_mode: str = "hybrid"
    visual_confirm_mode: str = "video"
    visual_keyframes_count: int = 5
    visual_batch_size: int = 10
    visual_batch_separator_sec: float = 1.0
    visual_batch_max_duration_sec: float = 360.0
    video_fps: float = 1.0
    group_hours: float = 2.0
    max_group_active_min: float = 65.0
    max_inline_clip_mb: float = 9.5
    audio_bitrate_bps: int = 16000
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
    temp_dir: str = ""
    sqlite_bridge_enabled: bool = False
    sqlite_db_path: str = "data/negocio.db"


_KEY_MAP = {
    "driveFolderId": "drive_folder_id",
    "spreadsheetId": "spreadsheet_id",
    "googleBackend": "google_backend",
    "googleCredentialsFile": "google_credentials_file",
    "geminiModel": "gemini_model",
    "reasoningEffort": "reasoning_effort",
    "thinkingLevel": "reasoning_effort",
    "fallbackModel": "fallback_model",
    "audioModel": "audio_model",
    "visualModel": "visual_model",
    "audioFreeModels": "audio_free_models",
    "visualFreeModels": "visual_free_models",
    "paidModel": "paid_model",
    "forceFreeOnly": "force_free_only",
    "serviceTier": "service_tier",
    "paidServiceTier": "paid_service_tier",
    "allowStandardFallback": "allow_standard_fallback",
    "freeCooldownSec": "free_cooldown_sec",
    "freeRpmMaxRetries": "free_rpm_max_retries",
    "freeRpmMaxWaitSec": "free_rpm_max_wait_sec",
    "pipelineMode": "pipeline_mode",
    "visualConfirmMode": "visual_confirm_mode",
    "visualKeyframesCount": "visual_keyframes_count",
    "visualBatchSize": "visual_batch_size",
    "visualBatchSeparatorSec": "visual_batch_separator_sec",
    "visualBatchMaxDurationSec": "visual_batch_max_duration_sec",
    "videoFps": "video_fps",
    "groupHours": "group_hours",
    "maxGroupActiveMin": "max_group_active_min",
    "maxInlineClipMB": "max_inline_clip_mb",
    "audioBitrateBps": "audio_bitrate_bps",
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
    "tempDir": "temp_dir",
    "sqliteBridgeEnabled": "sqlite_bridge_enabled",
    "sqliteDbPath": "sqlite_db_path",
}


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

    for env_k, attr in (
        ("FASE2_AUDIO_MODEL", "audio_model"),
        ("FASE2_VISUAL_MODEL", "visual_model"),
        ("FASE2_PAID_MODEL", "paid_model"),
    ):
        v = os.environ.get(env_k, "").strip()
        if v:
            setattr(cfg, attr, v)
    for env_k, attr in (
        ("FASE2_AUDIO_FREE_MODELS", "audio_free_models"),
        ("FASE2_VISUAL_FREE_MODELS", "visual_free_models"),
    ):
        v = os.environ.get(env_k, "").strip()
        if v:
            setattr(cfg, attr, [x.strip() for x in v.split(",") if x.strip()])
    env_ff = os.environ.get("FASE2_FORCE_FREE_ONLY", "").strip().lower()
    if env_ff in ("1", "true", "yes", "si", "on"):
        cfg.force_free_only = True
    elif env_ff in ("0", "false", "no", "off"):
        cfg.force_free_only = False

    env_bridge = os.environ.get("FASE2_SQLITE_BRIDGE_ENABLED", "").strip().lower()
    if env_bridge in ("1", "true", "yes", "si", "on"):
        cfg.sqlite_bridge_enabled = True
    elif env_bridge in ("0", "false", "no", "off"):
        cfg.sqlite_bridge_enabled = False

    env_sqlite_db = os.environ.get("FASE2_SQLITE_DB_PATH", "").strip()
    if env_sqlite_db:
        cfg.sqlite_db_path = env_sqlite_db

    if cli_overrides:
        for attr_name, val in cli_overrides.items():
            if val is not None and hasattr(cfg, attr_name):
                setattr(cfg, attr_name, val)
        if cli_overrides.get("gemini_model"):
            m_cli = str(cli_overrides["gemini_model"]).strip()
            if not cli_overrides.get("audio_model"):
                cfg.audio_model = m_cli
                cfg.audio_free_models = [m_cli]
            if not cli_overrides.get("visual_model"):
                cfg.visual_model = m_cli
                cfg.visual_free_models = [m_cli]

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
    cfg.audio_model = str(cfg.audio_model or "").strip()
    cfg.visual_model = str(cfg.visual_model or "").strip()
    cfg.paid_model = str(cfg.paid_model or "gemini-3.8-flash").strip()
    cfg.force_free_only = bool(cfg.force_free_only)
    for attr in ("audio_free_models", "visual_free_models"):
        raw_l = getattr(cfg, attr)
        if isinstance(raw_l, str):
            raw_l = [x.strip() for x in raw_l.split(",") if x.strip()]
        setattr(cfg, attr, [str(x).strip() for x in (raw_l or []) if str(x).strip()])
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

    cfg.pipeline_mode = str(cfg.pipeline_mode or "hybrid").strip().lower()
    if cfg.pipeline_mode not in ("hybrid", "video"):
        raise ValueError(f"pipeline_mode inválido: {cfg.pipeline_mode!r} (usa hybrid|video)")

    cfg.visual_confirm_mode = str(cfg.visual_confirm_mode or "video").strip().lower()
    if cfg.visual_confirm_mode not in ("keyframes", "video"):
        raise ValueError(f"visual_confirm_mode inválido: {cfg.visual_confirm_mode!r} (usa keyframes|video)")

    cfg.visual_keyframes_count = max(1, min(12, int(cfg.visual_keyframes_count)))
    cfg.visual_batch_size = max(1, min(20, int(cfg.visual_batch_size)))
    cfg.visual_batch_separator_sec = max(0.5, min(5.0, float(cfg.visual_batch_separator_sec)))
    cfg.visual_batch_max_duration_sec = max(30.0, float(cfg.visual_batch_max_duration_sec))
    cfg.video_fps = max(0.25, min(5.0, float(cfg.video_fps)))
    cfg.group_hours = max(0.25, float(cfg.group_hours))
    cfg.max_group_active_min = max(1.0, float(cfg.max_group_active_min))
    cfg.max_inline_clip_mb = max(1.0, float(cfg.max_inline_clip_mb))
    cfg.audio_bitrate_bps = max(8000, min(128000, int(cfg.audio_bitrate_bps)))
    cfg.min_video_duration_min = float(cfg.min_video_duration_min)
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
    cfg.sqlite_bridge_enabled = bool(cfg.sqlite_bridge_enabled)
    cfg.sqlite_db_path = str(cfg.sqlite_db_path or "data/negocio.db").strip() or "data/negocio.db"

    return cfg
