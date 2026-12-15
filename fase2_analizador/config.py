"""Carga y validación de configuración para el analizador de Fase 2."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any, Dict, Optional


@dataclass
class AnalyzerConfig:
    drive_folder_id: str = ""
    spreadsheet_id: str = ""
    gemini_model: str = "gemini-3.6-flash"
    reasoning_effort: str = "low"
    max_inline_clip_mb: float = 9.5
    currency_symbol: str = "S/"
    timezone: str = "America/Lima"
    min_video_duration_min: float = 1.0
    motion_sample_step_sec: int = 3
    motion_threshold_rms: float = 9.0
    motion_spike_rms: float = 15.0
    motion_min_hits: int = 2
    clip_pad_before_sec: int = 15
    clip_pad_after_sec: int = 15
    clip_merge_gap_sec: int = 35
    clip_max_duration_sec: int = 150
    clip_overlap_sec: int = 10
    temp_dir: str = ""


_KEY_MAP = {
    "driveFolderId": "drive_folder_id",
    "spreadsheetId": "spreadsheet_id",
    "geminiModel": "gemini_model",
    "reasoningEffort": "reasoning_effort",
    "maxInlineClipMB": "max_inline_clip_mb",
    "currencySymbol": "currency_symbol",
    "timezone": "timezone",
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

    env_model = os.environ.get("FASE2_GEMINI_MODEL", "").strip()
    if env_model:
        cfg.gemini_model = env_model

    if cli_overrides:
        for attr_name, val in cli_overrides.items():
            if val is not None and hasattr(cfg, attr_name):
                setattr(cfg, attr_name, val)

    # Normalizar tipos numéricos básicos
    cfg.reasoning_effort = str(cfg.reasoning_effort or "").strip()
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

    return cfg
