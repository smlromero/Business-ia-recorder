"""Carga y validación de configuración para el analizador de Fase 2."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_AUDIO_FREE_MODELS: Tuple[str, ...] = ("gemini-3.6-flash", "gemini-3.8-flash")
DEFAULT_VISUAL_FREE_MODELS: Tuple[str, ...] = (
    "gemini-4-helium",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
)


@dataclass
class AnalyzerConfig:
    drive_folder_id: str = ""
    spreadsheet_id: str = ""
    google_backend: str = "auto"
    google_credentials_file: str = ""
    gemini_model: str = "gemini-4-helium"
    reasoning_effort: str = "high"
    fallback_model: str = ""
    audio_model: str = "gemini-3.6-flash"
    visual_model: str = "gemini-4-helium"
    audio_free_models: List[str] = field(default_factory=lambda: list(DEFAULT_AUDIO_FREE_MODELS))
    visual_free_models: List[str] = field(default_factory=lambda: list(DEFAULT_VISUAL_FREE_MODELS))
    paid_model: str = "gemini-3.8-flash"
    force_free_only: bool = True
    service_tier: str = "standard"
    paid_service_tier: str = "flex"
    allow_standard_fallback: bool = False
    free_cooldown_sec: float = 150.0
    free_rpm_max_retries: int = 2
    free_rpm_max_wait_sec: float = 60.0
    pipeline_mode: str = "hybrid"
    visual_confirm_mode: str = "video"
    visual_keyframes_count: int = 5
    visual_batch_size: int = 12
    visual_batch_separator_sec: float = 3.0
    visual_batch_max_duration_sec: float = 660.0
    visual_clip_pad_before_sec: float = 12.0
    visual_clip_pad_after_sec: float = 22.0
    visual_queue_path: str = "data/cola_carril2.json"
    require_official_match_for_audio_direct: bool = False
    silent_motion_detection_enabled: bool = False
    silent_motion_roi_box: Optional[List[float]] = None
    video_fps: float = 1.0
    group_hours: float = 1.5
    max_group_active_min: float = 95.0
    files_api_threshold_mb: float = 8.5
    max_inline_clip_mb: float = 9.5
    audio_bitrate_bps: int = 16000
    currency_symbol: str = "S/"
    timezone: str = "America/Lima"
    quota_reset_timezone: str = "America/Los_Angeles"
    daily_flush_time: str = "23:30"
    inactivity_flush_min: int = 90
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
    "visualClipPadBeforeSec": "visual_clip_pad_before_sec",
    "visualClipPadAfterSec": "visual_clip_pad_after_sec",
    "visualQueuePath": "visual_queue_path",
    "requireOfficialMatchForAudioDirect": "require_official_match_for_audio_direct",
    "silentMotionDetectionEnabled": "silent_motion_detection_enabled",
    "silentMotionRoiBox": "silent_motion_roi_box",
    "videoFps": "video_fps",
    "groupHours": "group_hours",
    "maxGroupActiveMin": "max_group_active_min",
    "filesApiThresholdMB": "files_api_threshold_mb",
    "maxInlineClipMB": "max_inline_clip_mb",
    "audioBitrateBps": "audio_bitrate_bps",
    "currencySymbol": "currency_symbol",
    "timezone": "timezone",
    "quotaResetTimezone": "quota_reset_timezone",
    "dailyFlushTime": "daily_flush_time",
    "inactivityFlushMin": "inactivity_flush_min",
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


def resolve_lane_models(cfg: AnalyzerConfig) -> Tuple[str, List[str], str, List[str]]:
    """Resuelve las dos cadenas de modelos separadas `(audio_primary, audio_chain, visual_primary, visual_chain)`."""
    audio_chain: List[str] = []
    for m in (getattr(cfg, "audio_free_models", None) or []):
        c = str(m or "").strip()
        if c and c not in audio_chain:
            audio_chain.append(c)
    if not audio_chain:
        audio_chain = list(DEFAULT_AUDIO_FREE_MODELS)

    audio_primary = str(getattr(cfg, "audio_model", "") or "").strip()
    if audio_primary:
        if audio_primary in audio_chain:
            audio_chain.remove(audio_primary)
        audio_chain.insert(0, audio_primary)
    else:
        audio_primary = audio_chain[0]

    visual_chain: List[str] = []
    for m in (getattr(cfg, "visual_free_models", None) or []):
        c = str(m or "").strip()
        if c and c not in visual_chain:
            visual_chain.append(c)
    if not visual_chain:
        visual_chain = list(DEFAULT_VISUAL_FREE_MODELS)

    visual_primary = str(getattr(cfg, "visual_model", "") or "").strip()
    if visual_primary:
        if visual_primary in visual_chain:
            visual_chain.remove(visual_primary)
        visual_chain.insert(0, visual_primary)
    else:
        visual_primary = visual_chain[0]

    return audio_primary, audio_chain, visual_primary, visual_chain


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

    env_files_thr = os.environ.get("FASE2_FILES_API_THRESHOLD_MB", "").strip()
    if env_files_thr:
        cfg.files_api_threshold_mb = float(env_files_thr)

    env_queue = os.environ.get("FASE2_VISUAL_QUEUE_PATH", "").strip()
    if env_queue:
        cfg.visual_queue_path = env_queue

    env_req_off = os.environ.get("FASE2_REQUIRE_OFFICIAL_MATCH_FOR_AUDIO_DIRECT", "").strip().lower()
    if env_req_off in ("1", "true", "yes", "si", "on"):
        cfg.require_official_match_for_audio_direct = True
    elif env_req_off in ("0", "false", "no", "off"):
        cfg.require_official_match_for_audio_direct = False

    env_silent_motion = os.environ.get("FASE2_SILENT_MOTION_DETECTION_ENABLED", "").strip().lower()
    if env_silent_motion in ("1", "true", "yes", "si", "on"):
        cfg.silent_motion_detection_enabled = True
    elif env_silent_motion in ("0", "false", "no", "off"):
        cfg.silent_motion_detection_enabled = False

    env_flush_time = os.environ.get("FASE2_DAILY_FLUSH_TIME", "").strip()
    if env_flush_time:
        cfg.daily_flush_time = env_flush_time

    env_inact_flush = os.environ.get("FASE2_INACTIVITY_FLUSH_MIN", "").strip()
    if env_inact_flush:
        cfg.inactivity_flush_min = int(env_inact_flush)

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
    cfg.visual_batch_size = max(1, min(30, int(cfg.visual_batch_size)))
    cfg.visual_batch_separator_sec = max(0.5, min(5.0, float(cfg.visual_batch_separator_sec)))
    cfg.visual_batch_max_duration_sec = max(30.0, float(cfg.visual_batch_max_duration_sec))
    cfg.visual_clip_pad_before_sec = max(0.0, float(cfg.visual_clip_pad_before_sec))
    cfg.visual_clip_pad_after_sec = max(0.0, float(cfg.visual_clip_pad_after_sec))
    cfg.visual_queue_path = str(cfg.visual_queue_path or "data/cola_carril2.json").strip() or "data/cola_carril2.json"
    cfg.require_official_match_for_audio_direct = bool(cfg.require_official_match_for_audio_direct)
    cfg.silent_motion_detection_enabled = bool(cfg.silent_motion_detection_enabled)
    if isinstance(cfg.silent_motion_roi_box, list) and len(cfg.silent_motion_roi_box) == 4:
        cfg.silent_motion_roi_box = [float(x) for x in cfg.silent_motion_roi_box]
    else:
        cfg.silent_motion_roi_box = None
    cfg.video_fps = max(0.25, min(5.0, float(cfg.video_fps)))
    cfg.group_hours = max(0.25, float(cfg.group_hours))
    cfg.max_group_active_min = max(1.0, float(cfg.max_group_active_min))
    cfg.files_api_threshold_mb = max(0.0, float(cfg.files_api_threshold_mb))
    cfg.max_inline_clip_mb = max(1.0, float(cfg.max_inline_clip_mb))
    cfg.audio_bitrate_bps = max(8000, min(128000, int(cfg.audio_bitrate_bps)))
    cfg.min_video_duration_min = float(cfg.min_video_duration_min)
    cfg.quota_reset_timezone = str(cfg.quota_reset_timezone or "America/Los_Angeles").strip()
    cfg.daily_flush_time = str(cfg.daily_flush_time or "").strip()
    cfg.inactivity_flush_min = max(0, int(cfg.inactivity_flush_min))
    cfg.poll_interval_sec = max(30, int(cfg.poll_interval_sec))
    cfg.max_wait_before_flush_min = max(1, int(cfg.max_wait_before_flush_min))
    cfg.free_min_interval_sec = max(0.0, float(cfg.free_min_interval_sec))
    cfg.min_file_age_sec = max(0, int(cfg.min_file_age_sec))
    cfg.max_file_retries = max(1, int(cfg.max_file_retries))
    cfg.logs_dir = str(cfg.logs_dir or "logs").strip()
    cfg.sqlite_bridge_enabled = bool(cfg.sqlite_bridge_enabled)
    cfg.sqlite_db_path = str(cfg.sqlite_db_path or "data/negocio.db").strip() or "data/negocio.db"

    return cfg
