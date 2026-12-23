"""Carga y validación segura de configuración para Fase 3 (sin secretos en código)."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Union


_ENV_VAR_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_FORBIDDEN_SECRET_KEYS = frozenset(
    {
        "api_key",
        "gemini_api_key",
        "gemini_free_api_key",
        "gemini_paid_key_v2",
        "telegram_bot_token",
        "telegram_admin_chat_id",
        "bot_token",
        "credentials",
        "client_secret",
        "private_key",
    }
)
DEFAULT_FREE_OCR_MODELS = (
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-4-helium",
    "gemini-4-hydrogen",
    "gemini-3.5-flash-lite",
)
DEFAULT_FREE_NLQ_MODELS = DEFAULT_FREE_OCR_MODELS
_SUPPORTED_CHANNELS = frozenset({"telegram", "whatsapp"})
_TRUTHY = frozenset({"1", "true", "yes", "si", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


@dataclass
class StockSettings:
    """Parámetros del motor determinístico de inventario."""

    min_dias_historial_auto: int = 14
    ventana_demanda_dias: int = 28
    alert_cooldown_horas: int = 24
    micro_verif_cooldown_dias: int = 7
    q3_digest_hora: str = "21:00"
    q3_digest_cadencia_horas: int = 48
    check_interval_min: int = 60
    micro_verif_margen_dias: float = 1.0
    micro_verif_margen_unidades: float = 2.0
    token_ttl_horas: int = 72


@dataclass
class ReceiptSettings:
    """Parámetros de procesamiento de boletas, conciliación y OCR."""

    tolerancia_redondeo_soles: float = 0.20
    tolerancia_egreso_soles: float = 1.00
    ventana_conciliacion_horas: int = 24
    expiracion_conciliacion_horas: int = 24
    palabras_pago_externo: List[str] = field(
        default_factory=lambda: ["yape", "transferencia", "credito", "personal"]
    )
    solo_free: bool = True
    api_key_env: str = "GEMINI_FREE_API_KEY"
    modelo_ocr: str = "CONFIGURABLE_GEMINI_MULTIMODAL"
    modelos_ocr_free: List[str] = field(default_factory=lambda: list(DEFAULT_FREE_OCR_MODELS))
    comprobantes_dir: str = "data/comprobantes"
    max_imagen_mb: float = 10.0


@dataclass
class ChatAiSettings:
    """Parámetros para consultas conversacionales bajo demanda."""

    modelo_consultas: str = "CONFIGURABLE_GEMINI_FAST"
    solo_free: bool = True
    api_key_env: str = "GEMINI_FREE_API_KEY"
    modelos_nlq_free: List[str] = field(default_factory=lambda: list(DEFAULT_FREE_NLQ_MODELS))
    max_tool_rounds: int = 3
    max_result_limit: int = 25
    max_parallel_tool_calls: int = 4
    max_question_chars: int = 800


@dataclass
class BackupSettings:
    """Parámetros de respaldo diario local y remoto (rclone) de SQLite."""

    local_dir: str = "data/backups"
    drive_folder: str = "Backups_Fase3_DB"
    rclone_remote: str = ""
    rclone_folder: str = "Backups_Fase3_DB"
    retencion_dias: int = 14
    min_keep_backups: int = 3
    compress_gzip: bool = False
    rclone_timeout_sec: int = 120


@dataclass
class Phase3Config:
    """Configuración integral tipada de Fase 3."""

    db_path: str = "data/negocio.db"
    channel: str = "telegram"
    timezone: str = "America/Lima"
    currency: str = "PEN"
    stock: StockSettings = field(default_factory=StockSettings)
    boletas: ReceiptSettings = field(default_factory=ReceiptSettings)
    chat_ia: ChatAiSettings = field(default_factory=ChatAiSettings)
    backup: BackupSettings = field(default_factory=BackupSettings)


def resolve_default_config_path() -> Optional[Path]:
    """Busca `fase3_config.json` en el directorio actual o en la raíz del repositorio."""
    cwd_cfg = Path.cwd() / "fase3_config.json"
    if cwd_cfg.is_file():
        return cwd_cfg
    repo_cfg = Path(__file__).resolve().parent.parent / "fase3_config.json"
    if repo_cfg.is_file():
        return repo_cfg
    return None


def _reject_embedded_secrets(data: Any, path_prefix: str = "") -> None:
    if not isinstance(data, dict):
        return
    for key, value in data.items():
        key_norm = str(key).strip().lower()
        full_key = f"{path_prefix}.{key}" if path_prefix else str(key)
        if key_norm in _FORBIDDEN_SECRET_KEYS:
            raise ValueError(
                f"Se rechazó la clave prohibida '{full_key}': nunca guardes secretos en el JSON de configuración."
            )
        if isinstance(value, dict):
            _reject_embedded_secrets(value, path_prefix=full_key)


def _apply_section_values(target: Any, raw_section: Dict[str, Any], section_name: str) -> None:
    for key, value in raw_section.items():
        if value is None:
            continue
        if not hasattr(target, key):
            raise ValueError(f"Clave de configuración desconocida en '{section_name}': {key!r}")
        setattr(target, key, value)


def _parse_bool_env(raw: str, var_name: str) -> bool:
    cleaned = raw.strip().lower()
    if cleaned in _TRUTHY:
        return True
    if cleaned in _FALSY:
        return False
    raise ValueError(f"Valor booleano inválido en {var_name}: {raw!r}")


def _validate_api_key_env_name(env_name: str, solo_free: bool, section_name: str) -> str:
    cleaned = str(env_name or "").strip()
    if not cleaned or not _ENV_VAR_NAME_RE.match(cleaned):
        raise ValueError(
            f"'{section_name}.api_key_env' debe ser un nombre válido de variable de entorno (recibido: {env_name!r})."
        )
    upper_name = cleaned.upper()
    if solo_free and (upper_name == "GEMINI_PAID_KEY_V2" or "PAID" in upper_name):
        raise ValueError(
            f"Configuración inválida en '{section_name}': con solo_free=True no se permite usar '{cleaned}'."
        )
    return cleaned


def validate_phase3_config(cfg: Phase3Config) -> Phase3Config:
    """Valida tipos, rangos y la política estricta Free-only sin exigir claves en entorno."""
    cfg.db_path = str(cfg.db_path or "").strip()
    if not cfg.db_path:
        raise ValueError("'db_path' no puede estar vacío.")

    cfg.channel = str(cfg.channel or "telegram").strip().lower()
    if cfg.channel not in _SUPPORTED_CHANNELS:
        raise ValueError(
            f"Canal inválido: {cfg.channel!r} (permitidos: {', '.join(sorted(_SUPPORTED_CHANNELS))})."
        )

    cfg.timezone = str(cfg.timezone or "America/Lima").strip()
    cfg.currency = str(cfg.currency or "PEN").strip().upper()

    cfg.stock.min_dias_historial_auto = max(1, int(cfg.stock.min_dias_historial_auto))
    cfg.stock.ventana_demanda_dias = max(7, int(cfg.stock.ventana_demanda_dias))
    cfg.stock.alert_cooldown_horas = max(1, int(cfg.stock.alert_cooldown_horas))
    cfg.stock.micro_verif_cooldown_dias = max(1, int(cfg.stock.micro_verif_cooldown_dias))
    cfg.stock.q3_digest_hora = str(cfg.stock.q3_digest_hora or "21:00").strip()
    if not re.match(r"^(?:[01]\d|2[0-3]):[0-5]\d$", cfg.stock.q3_digest_hora):
        raise ValueError(
            f"'stock.q3_digest_hora' debe tener formato HH:MM (recibido: {cfg.stock.q3_digest_hora!r})."
        )
    cfg.stock.q3_digest_cadencia_horas = max(1, int(cfg.stock.q3_digest_cadencia_horas))
    cfg.stock.check_interval_min = max(1, int(cfg.stock.check_interval_min))
    cfg.stock.micro_verif_margen_dias = max(0.0, float(cfg.stock.micro_verif_margen_dias))
    cfg.stock.micro_verif_margen_unidades = max(0.0, float(cfg.stock.micro_verif_margen_unidades))
    cfg.stock.token_ttl_horas = max(1, int(cfg.stock.token_ttl_horas))

    cfg.boletas.tolerancia_redondeo_soles = max(0.0, float(cfg.boletas.tolerancia_redondeo_soles))
    cfg.boletas.tolerancia_egreso_soles = max(0.0, float(cfg.boletas.tolerancia_egreso_soles))
    cfg.boletas.ventana_conciliacion_horas = max(1, int(cfg.boletas.ventana_conciliacion_horas))
    cfg.boletas.expiracion_conciliacion_horas = max(1, int(cfg.boletas.expiracion_conciliacion_horas))
    cfg.boletas.palabras_pago_externo = [
        str(word).strip().lower()
        for word in (cfg.boletas.palabras_pago_externo or [])
        if str(word).strip()
    ]
    cfg.boletas.solo_free = bool(cfg.boletas.solo_free)
    if not cfg.boletas.solo_free:
        raise ValueError(
            "Configuración inválida en 'boletas': Fase 3 opera estrictamente en modo solo_free=True."
        )
    cfg.boletas.api_key_env = _validate_api_key_env_name(
        cfg.boletas.api_key_env,
        solo_free=cfg.boletas.solo_free,
        section_name="boletas",
    )
    cfg.boletas.modelo_ocr = str(cfg.boletas.modelo_ocr or "").strip()
    raw_models = cfg.boletas.modelos_ocr_free or []
    if not isinstance(raw_models, list):
        raise ValueError("'boletas.modelos_ocr_free' debe ser una lista de nombres de modelo.")
    normalized_models: List[str] = []
    for item in raw_models:
        cleaned = str(item or "").strip()
        if not cleaned or cleaned.upper().startswith("CONFIGURABLE_"):
            continue
        if cleaned not in normalized_models:
            normalized_models.append(cleaned)
    cfg.boletas.modelos_ocr_free = normalized_models or list(DEFAULT_FREE_OCR_MODELS)

    cfg.boletas.comprobantes_dir = str(cfg.boletas.comprobantes_dir or "").strip()
    if not cfg.boletas.comprobantes_dir:
        raise ValueError("'boletas.comprobantes_dir' no puede estar vacío.")
    cfg.boletas.max_imagen_mb = float(cfg.boletas.max_imagen_mb)
    if cfg.boletas.max_imagen_mb <= 0.0:
        raise ValueError("'boletas.max_imagen_mb' debe ser mayor a 0.")

    cfg.chat_ia.solo_free = bool(cfg.chat_ia.solo_free)
    if not cfg.chat_ia.solo_free:
        raise ValueError(
            "Configuración inválida en 'chat_ia': Fase 3 opera estrictamente en modo solo_free=True."
        )
    cfg.chat_ia.api_key_env = _validate_api_key_env_name(
        cfg.chat_ia.api_key_env,
        solo_free=cfg.chat_ia.solo_free,
        section_name="chat_ia",
    )
    cfg.chat_ia.modelo_consultas = str(cfg.chat_ia.modelo_consultas or "").strip()
    raw_nlq_models = cfg.chat_ia.modelos_nlq_free or []
    if not isinstance(raw_nlq_models, list):
        raise ValueError("'chat_ia.modelos_nlq_free' debe ser una lista de nombres de modelo.")
    normalized_nlq_models: List[str] = []
    for item in raw_nlq_models:
        cleaned = str(item or "").strip()
        if not cleaned or cleaned.upper().startswith("CONFIGURABLE_"):
            continue
        if cleaned not in normalized_nlq_models:
            normalized_nlq_models.append(cleaned)
    cfg.chat_ia.modelos_nlq_free = normalized_nlq_models or list(DEFAULT_FREE_NLQ_MODELS)

    for attr, low, high in (
        ("max_tool_rounds", 1, 5),
        ("max_result_limit", 1, 50),
        ("max_parallel_tool_calls", 1, 8),
        ("max_question_chars", 50, 4000),
    ):
        raw_val = getattr(cfg.chat_ia, attr)
        if isinstance(raw_val, bool):
            raise ValueError(f"'chat_ia.{attr}' debe ser un entero entre {low} y {high}.")
        try:
            int_val = int(raw_val)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"'chat_ia.{attr}' debe ser un entero entre {low} y {high}.") from exc
        if int_val < low or int_val > high:
            raise ValueError(f"'chat_ia.{attr}' debe estar entre {low} y {high} (recibido: {int_val}).")
        setattr(cfg.chat_ia, attr, int_val)

    cfg.backup.local_dir = str(cfg.backup.local_dir or "data/backups").strip() or "data/backups"
    cfg.backup.drive_folder = str(cfg.backup.drive_folder or "Backups_Fase3_DB").strip() or "Backups_Fase3_DB"
    cfg.backup.rclone_remote = str(cfg.backup.rclone_remote or "").strip()
    cfg.backup.rclone_folder = str(cfg.backup.rclone_folder or cfg.backup.drive_folder or "Backups_Fase3_DB").strip()
    cfg.backup.retencion_dias = max(1, int(cfg.backup.retencion_dias))
    cfg.backup.min_keep_backups = max(1, int(cfg.backup.min_keep_backups))
    cfg.backup.compress_gzip = bool(cfg.backup.compress_gzip)
    cfg.backup.rclone_timeout_sec = max(5, int(cfg.backup.rclone_timeout_sec))
    return cfg


def load_phase3_config(config_path: Optional[Union[str, Path]] = None) -> Phase3Config:
    """Carga configuración de Fase 3 desde JSON y variables de entorno `FASE3_*`."""
    cfg = Phase3Config()

    chosen_path: Optional[Path]
    if config_path is not None and str(config_path).strip():
        chosen_path = Path(config_path)
        if not chosen_path.is_file():
            raise FileNotFoundError(f"No se encontró el archivo de configuración de Fase 3: {chosen_path}")
    else:
        chosen_path = resolve_default_config_path()

    if chosen_path is not None and chosen_path.is_file():
        with chosen_path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            raise ValueError(f"El archivo {chosen_path} debe contener un objeto JSON.")
        _reject_embedded_secrets(raw)

        for key in ("db_path", "channel", "timezone", "currency"):
            if key in raw and raw[key] is not None:
                setattr(cfg, key, raw[key])

        section_map = (
            ("stock", cfg.stock),
            ("boletas", cfg.boletas),
            ("chat_ia", cfg.chat_ia),
            ("backup", cfg.backup),
        )
        for sec_name, sec_obj in section_map:
            if sec_name in raw and raw[sec_name] is not None:
                if not isinstance(raw[sec_name], dict):
                    raise ValueError(f"La sección '{sec_name}' debe ser un objeto JSON.")
                _apply_section_values(sec_obj, raw[sec_name], sec_name)
                if (
                    sec_name == "backup"
                    and "drive_folder" in raw[sec_name]
                    and "rclone_folder" not in raw[sec_name]
                    and raw[sec_name].get("drive_folder") is not None
                ):
                    cfg.backup.rclone_folder = str(raw[sec_name]["drive_folder"]).strip()

    env_db = os.environ.get("FASE3_DB_PATH", "").strip()
    if env_db:
        cfg.db_path = env_db
    env_channel = os.environ.get("FASE3_CHANNEL", "").strip()
    if env_channel:
        cfg.channel = env_channel
    env_tz = os.environ.get("FASE3_TIMEZONE", "").strip()
    if env_tz:
        cfg.timezone = env_tz
    env_currency = os.environ.get("FASE3_CURRENCY", "").strip()
    if env_currency:
        cfg.currency = env_currency

    env_solo_free = os.environ.get("FASE3_SOLO_FREE", "").strip()
    if env_solo_free:
        solo_free_val = _parse_bool_env(env_solo_free, "FASE3_SOLO_FREE")
        cfg.boletas.solo_free = solo_free_val
        cfg.chat_ia.solo_free = solo_free_val

    env_api_key_name = os.environ.get("FASE3_API_KEY_ENV", "").strip()
    if env_api_key_name:
        cfg.boletas.api_key_env = env_api_key_name
        cfg.chat_ia.api_key_env = env_api_key_name

    env_ocr = os.environ.get("FASE3_MODELO_OCR", "").strip()
    if env_ocr:
        cfg.boletas.modelo_ocr = env_ocr

    env_ocr_models = os.environ.get("FASE3_MODELOS_OCR_FREE", "").strip()
    if env_ocr_models:
        cfg.boletas.modelos_ocr_free = [m.strip() for m in env_ocr_models.split(",") if m.strip()]

    env_receipts_dir = os.environ.get("FASE3_COMPROBANTES_DIR", "").strip()
    if env_receipts_dir:
        cfg.boletas.comprobantes_dir = env_receipts_dir

    env_chat_model = os.environ.get("FASE3_MODELO_CONSULTAS", "").strip()
    if env_chat_model:
        cfg.chat_ia.modelo_consultas = env_chat_model

    env_nlq_models = os.environ.get("FASE3_MODELOS_NLQ_FREE", "").strip()
    if env_nlq_models:
        cfg.chat_ia.modelos_nlq_free = [m.strip() for m in env_nlq_models.split(",") if m.strip()]

    env_max_rounds = os.environ.get("FASE3_MAX_TOOL_ROUNDS", "").strip()
    if env_max_rounds:
        cfg.chat_ia.max_tool_rounds = int(env_max_rounds)

    env_backup_local = os.environ.get("FASE3_BACKUP_LOCAL_DIR", "").strip()
    if env_backup_local:
        cfg.backup.local_dir = env_backup_local
    env_backup_drive_folder = os.environ.get("FASE3_BACKUP_DRIVE_FOLDER", "").strip()
    if env_backup_drive_folder:
        cfg.backup.drive_folder = env_backup_drive_folder
        if not os.environ.get("FASE3_BACKUP_RCLONE_FOLDER", "").strip():
            cfg.backup.rclone_folder = env_backup_drive_folder
    env_backup_remote = os.environ.get("FASE3_BACKUP_RCLONE_REMOTE", "").strip()
    if env_backup_remote:
        cfg.backup.rclone_remote = env_backup_remote
    env_backup_folder = os.environ.get("FASE3_BACKUP_RCLONE_FOLDER", "").strip()
    if env_backup_folder:
        cfg.backup.rclone_folder = env_backup_folder
    env_backup_ret = os.environ.get("FASE3_BACKUP_RETENCION_DIAS", "").strip()
    if env_backup_ret:
        cfg.backup.retencion_dias = int(env_backup_ret)
    env_backup_keep = os.environ.get("FASE3_BACKUP_MIN_KEEP", "").strip()
    if env_backup_keep:
        cfg.backup.min_keep_backups = int(env_backup_keep)
    env_backup_gz = os.environ.get("FASE3_BACKUP_COMPRESS_GZIP", "").strip()
    if env_backup_gz:
        cfg.backup.compress_gzip = _parse_bool_env(env_backup_gz, "FASE3_BACKUP_COMPRESS_GZIP")
    env_backup_timeout = os.environ.get("FASE3_BACKUP_RCLONE_TIMEOUT_SEC", "").strip()
    if env_backup_timeout:
        cfg.backup.rclone_timeout_sec = int(env_backup_timeout)

    return validate_phase3_config(cfg)


def resolve_gemini_free_api_key(section: Union[ReceiptSettings, ChatAiSettings]) -> str:
    """Obtiene en tiempo de ejecución la clave Free desde la variable configurada."""
    section_name = "boletas" if isinstance(section, ReceiptSettings) else "chat_ia"
    env_name = _validate_api_key_env_name(
        section.api_key_env,
        solo_free=bool(section.solo_free),
        section_name=section_name,
    )
    value = os.environ.get(env_name, "").strip()
    if not value:
        raise RuntimeError(
            f"Falta la variable de entorno '{env_name}' requerida para llamar a Gemini en modo Free."
        )
    return value
