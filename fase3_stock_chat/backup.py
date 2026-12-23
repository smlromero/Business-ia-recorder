"""Backup rotativo WAL-safe de SQLite (`negocio.db`) local y opcional hacia Drive vía `rclone`."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import gzip
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
from typing import List, Optional, Tuple, Union

from .config import Phase3Config
from .db import backup_database


logger = logging.getLogger(__name__)
REPO_ROOT = Path(__file__).resolve().parent.parent
BACKUP_FILENAME_RE = re.compile(r"^negocio_(\d{8}_\d{6}Z)\.db(?:\.gz)?$")


@dataclass(frozen=True)
class BackupResult:
    """Resumen determinístico de una ejecución de respaldo local y/o remoto."""

    ok: bool
    dry_run: bool = False
    source_db: str = ""
    local_dir: str = ""
    backup_path: Optional[str] = None
    size_bytes: int = 0
    local_pruned: List[str] = field(default_factory=list)
    remote_destination: Optional[str] = None
    remote_attempted: bool = False
    remote_ok: Optional[bool] = None
    remote_pruned: bool = False
    remote_error: str = ""
    error: str = ""


def resolve_repo_path(raw_path: Union[str, Path]) -> Path:
    """Resuelve rutas relativas respecto a la raíz del repositorio."""
    path = Path(str(raw_path).strip())
    if not path.is_absolute():
        return (REPO_ROOT / path).resolve()
    return path


def resolve_rclone_destination(rclone_remote: str, rclone_folder: str) -> Optional[str]:
    """Construye `<remote>:<carpeta>` sin duplicar `:` y devuelve `None` si no hay remote."""
    remote = str(rclone_remote or "").strip()
    if not remote:
        return None
    folder = str(rclone_folder or "").strip().strip("/")
    if ":" in remote:
        prefix, rest = remote.split(":", 1)
        prefix = prefix.strip()
        rest_clean = rest.strip().strip("/")
        if rest_clean:
            return f"{prefix}:{rest_clean}"
        return f"{prefix}:{folder}" if folder else f"{prefix}:"
    return f"{remote}:{folder}" if folder else f"{remote}:"


def validate_rclone_destination(dest: str) -> str:
    """Exige un destino `remote:subcarpeta` válido y rechaza la raíz del remote."""
    cleaned = str(dest or "").strip()
    if not cleaned or ":" not in cleaned:
        raise ValueError(
            f"Destino rclone inválido ({cleaned!r}): debe incluir formato 'remote:subcarpeta'."
        )
    remote, folder = cleaned.split(":", 1)
    remote = remote.strip()
    folder_clean = folder.strip().strip("/")
    if not remote:
        raise ValueError(f"Destino rclone inválido ({cleaned!r}): falta el nombre del remote.")
    if not folder_clean:
        raise ValueError(
            f"Destino rclone rechazado ({cleaned!r}): no se permite borrar ni respaldar en la raíz del remote."
        )
    parts = [p for p in folder_clean.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise ValueError(f"Destino rclone inválido ({cleaned!r}): subcarpeta no permitida.")
    return f"{remote}:{'/'.join(parts)}"


def verify_sqlite_integrity(db_file: Path) -> None:
    """Verifica `PRAGMA integrity_check == 'ok'` sobre un archivo SQLite de respaldo."""
    conn = sqlite3.connect(str(db_file))
    try:
        row = conn.execute("PRAGMA integrity_check;").fetchone()
        status = str(row[0]).strip().lower() if row else ""
        if status != "ok":
            raise RuntimeError(f"El snapshot SQLite no superó integrity_check: {status!r}")
    finally:
        conn.close()


def verify_gzip_sqlite_integrity(gz_file: Path) -> None:
    """Descomprime un respaldo `.db.gz` a un temporal y verifica su integridad SQLite."""
    fd, tmp_name = tempfile.mkstemp(
        prefix=".verify_gz_",
        suffix=".db",
        dir=str(gz_file.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with gzip.open(str(gz_file), "rb") as src, tmp_path.open("wb") as dst:
            shutil.copyfileobj(src, dst)
        verify_sqlite_integrity(tmp_path)
    finally:
        _cleanup_temp_files(tmp_path)


def _cleanup_temp_files(*paths: Path) -> None:
    for path in paths:
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(f"{path}{suffix}") if suffix else path
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                pass


def _parse_backup_timestamp(path: Path) -> Optional[datetime]:
    match = BACKUP_FILENAME_RE.match(path.name)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%d_%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _list_local_backups(local_dir: Path) -> List[Tuple[datetime, Path]]:
    if not local_dir.is_dir():
        return []
    found: List[Tuple[datetime, Path]] = []
    for entry in local_dir.iterdir():
        if not entry.is_file():
            continue
        ts = _parse_backup_timestamp(entry)
        if ts is not None:
            found.append((ts, entry))
    found.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    return found


def select_local_backups_to_prune(
    local_dir: Path,
    *,
    retencion_dias: int,
    min_keep_backups: int,
    protected_path: Optional[Path] = None,
    now_utc: Optional[datetime] = None,
) -> List[Path]:
    """Devuelve copias locales vencidas respetando `min_keep_backups` y el snapshot recién creado."""
    current = now_utc.astimezone(timezone.utc) if now_utc else datetime.now(timezone.utc)
    cutoff = current - timedelta(days=max(1, int(retencion_dias)))
    keep_min = max(1, int(min_keep_backups))
    protected_resolved = protected_path.resolve() if protected_path is not None else None

    backups = _list_local_backups(local_dir)
    to_prune: List[Path] = []
    for idx, (ts, path) in enumerate(backups):
        if protected_resolved is not None and path.resolve() == protected_resolved:
            continue
        if idx < keep_min:
            continue
        if ts < cutoff:
            to_prune.append(path)
    return to_prune


def prune_local_backups(
    local_dir: Path,
    *,
    retencion_dias: int,
    min_keep_backups: int,
    protected_path: Optional[Path] = None,
    now_utc: Optional[datetime] = None,
) -> List[str]:
    """Elimina copias locales vencidas y devuelve sus rutas."""
    candidates = select_local_backups_to_prune(
        local_dir,
        retencion_dias=retencion_dias,
        min_keep_backups=min_keep_backups,
        protected_path=protected_path,
        now_utc=now_utc,
    )
    removed: List[str] = []
    for path in candidates:
        try:
            path.unlink()
            removed.append(str(path))
        except OSError as exc:
            logger.warning("No se pudo eliminar respaldo local antiguo %s: %s", path, exc)
    return removed


def _create_validated_snapshot(
    source_db: Path,
    final_path: Path,
    *,
    compress_gzip: bool,
) -> Path:
    final_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_db_name = tempfile.mkstemp(
        prefix=f".{final_path.stem}_",
        suffix=".db.tmp",
        dir=str(final_path.parent),
    )
    os.close(fd)
    tmp_db_path = Path(tmp_db_name)
    tmp_gz_path: Optional[Path] = None

    try:
        backup_database(source_db, tmp_db_path)
        verify_sqlite_integrity(tmp_db_path)

        if compress_gzip:
            fd_gz, tmp_gz_name = tempfile.mkstemp(
                prefix=f".{final_path.stem}_",
                suffix=".db.gz.tmp",
                dir=str(final_path.parent),
            )
            os.close(fd_gz)
            tmp_gz_path = Path(tmp_gz_name)
            with tmp_db_path.open("rb") as src, gzip.open(str(tmp_gz_path), "wb") as dst:
                shutil.copyfileobj(src, dst)
            verify_gzip_sqlite_integrity(tmp_gz_path)
            _cleanup_temp_files(tmp_db_path)
            os.replace(str(tmp_gz_path), str(final_path))
            tmp_gz_path = None
        else:
            os.replace(str(tmp_db_path), str(final_path))
        return final_path
    finally:
        _cleanup_temp_files(tmp_db_path)
        if tmp_gz_path is not None:
            _cleanup_temp_files(tmp_gz_path)


def _upload_and_prune_remote(
    snapshot_path: Path,
    destination: str,
    *,
    retencion_dias: int,
    timeout_sec: int,
) -> Tuple[bool, bool, str]:
    validated_dest = validate_rclone_destination(destination)
    copy_cmd = ["rclone", "copy", str(snapshot_path), validated_dest]
    try:
        copy_proc = subprocess.run(
            copy_cmd,
            shell=False,
            timeout=timeout_sec,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return False, False, "rclone no está instalado o no se encuentra en PATH."
    except subprocess.TimeoutExpired:
        return False, False, f"Timeout ({timeout_sec}s) ejecutando rclone copy."

    if copy_proc.returncode != 0:
        detail = (copy_proc.stderr or copy_proc.stdout or "").strip()[:300]
        return False, False, f"rclone copy devolvió código {copy_proc.returncode}: {detail}"

    if int(retencion_dias) < 1:
        return True, False, ""

    delete_dest = validate_rclone_destination(validated_dest)
    delete_cmd = [
        "rclone",
        "delete",
        delete_dest,
        "--min-age",
        f"{int(retencion_dias)}d",
        "--include",
        "negocio_*.db",
        "--include",
        "negocio_*.db.gz",
        "--max-depth",
        "1",
    ]
    try:
        del_proc = subprocess.run(
            delete_cmd,
            shell=False,
            timeout=timeout_sec,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return True, False, "rclone desapareció antes de ejecutar limpieza remota."
    except subprocess.TimeoutExpired:
        return True, False, f"Subida OK, pero timeout ({timeout_sec}s) en limpieza remota."

    if del_proc.returncode != 0:
        detail = (del_proc.stderr or del_proc.stdout or "").strip()[:300]
        return True, False, f"Subida OK, pero rclone delete falló ({del_proc.returncode}): {detail}"
    return True, True, ""


def run_backup(
    cfg: Phase3Config,
    *,
    db_path: Optional[Union[str, Path]] = None,
    no_upload: bool = False,
    dry_run: bool = False,
    now_utc: Optional[datetime] = None,
) -> BackupResult:
    """Ejecuta respaldo atómico local + retención segura + subida opcional con `rclone`."""
    source_db = resolve_repo_path(db_path if db_path is not None else cfg.db_path)
    local_dir = resolve_repo_path(cfg.backup.local_dir)
    current = now_utc.astimezone(timezone.utc) if now_utc else datetime.now(timezone.utc)
    stamp = current.strftime("%Y%m%d_%H%M%SZ")
    ext = ".db.gz" if cfg.backup.compress_gzip else ".db"
    final_path = local_dir / f"negocio_{stamp}{ext}"

    raw_dest = resolve_rclone_destination(cfg.backup.rclone_remote, cfg.backup.rclone_folder)
    validated_dest: Optional[str] = None
    if not no_upload and raw_dest is not None:
        try:
            validated_dest = validate_rclone_destination(raw_dest)
        except ValueError as exc:
            if dry_run:
                return BackupResult(
                    ok=False,
                    dry_run=True,
                    source_db=str(source_db),
                    local_dir=str(local_dir),
                    backup_path=str(final_path),
                    remote_destination=raw_dest,
                    error=str(exc),
                )
            return BackupResult(
                ok=False,
                dry_run=False,
                source_db=str(source_db),
                local_dir=str(local_dir),
                backup_path=str(final_path),
                remote_destination=raw_dest,
                remote_error=str(exc),
                error=str(exc),
            )

    if dry_run:
        candidates = [
            str(p)
            for p in select_local_backups_to_prune(
                local_dir,
                retencion_dias=cfg.backup.retencion_dias,
                min_keep_backups=cfg.backup.min_keep_backups,
                protected_path=final_path,
                now_utc=current,
            )
        ]
        logger.info(
            "[DRY-RUN] Backup previsto: %s | origen=%s | borrar_local=%d | destino_remoto=%s",
            final_path,
            source_db,
            len(candidates),
            validated_dest or "(omitido)",
        )
        return BackupResult(
            ok=True,
            dry_run=True,
            source_db=str(source_db),
            local_dir=str(local_dir),
            backup_path=str(final_path),
            local_pruned=candidates,
            remote_destination=validated_dest,
            remote_attempted=False,
        )

    if not source_db.is_file():
        err = f"No existe la base de datos origen para respaldar: {source_db}"
        logger.error(err)
        return BackupResult(
            ok=False,
            source_db=str(source_db),
            local_dir=str(local_dir),
            error=err,
        )

    try:
        _create_validated_snapshot(
            source_db,
            final_path,
            compress_gzip=bool(cfg.backup.compress_gzip),
        )
    except Exception as exc:
        err = f"Error creando o validando el snapshot SQLite: {exc}"
        logger.error(err)
        return BackupResult(
            ok=False,
            source_db=str(source_db),
            local_dir=str(local_dir),
            backup_path=str(final_path),
            error=err,
        )

    size_bytes = final_path.stat().st_size if final_path.is_file() else 0
    local_pruned = prune_local_backups(
        local_dir,
        retencion_dias=cfg.backup.retencion_dias,
        min_keep_backups=cfg.backup.min_keep_backups,
        protected_path=final_path,
        now_utc=current,
    )
    logger.info(
        "Backup local OK: %s (%d bytes) | copias locales podadas=%d",
        final_path,
        size_bytes,
        len(local_pruned),
    )

    if no_upload or validated_dest is None:
        logger.info("Subida remota omitida (%s).", "--no-upload" if no_upload else "rclone_remote no configurado")
        return BackupResult(
            ok=True,
            source_db=str(source_db),
            local_dir=str(local_dir),
            backup_path=str(final_path),
            size_bytes=size_bytes,
            local_pruned=local_pruned,
            remote_destination=None,
            remote_attempted=False,
        )

    remote_ok, remote_pruned, remote_error = _upload_and_prune_remote(
        final_path,
        validated_dest,
        retencion_dias=cfg.backup.retencion_dias,
        timeout_sec=cfg.backup.rclone_timeout_sec,
    )
    if remote_error:
        logger.error("Error en respaldo remoto (%s): %s. El backup local se conserva intacto.", validated_dest, remote_error)
    else:
        logger.info("Respaldo remoto OK en %s (retención remota aplicada=%s).", validated_dest, remote_pruned)

    return BackupResult(
        ok=bool(remote_ok),
        source_db=str(source_db),
        local_dir=str(local_dir),
        backup_path=str(final_path),
        size_bytes=size_bytes,
        local_pruned=local_pruned,
        remote_destination=validated_dest,
        remote_attempted=True,
        remote_ok=remote_ok,
        remote_pruned=remote_pruned,
        remote_error=remote_error,
        error=remote_error if not remote_ok else "",
    )
