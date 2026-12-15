"""Orquestador CLI de la Fase 2: filtro de movimiento/audio, Gemini API, Sheets y Drive."""

from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
import shutil
import tempfile
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from .config import AnalyzerConfig, load_config
from .drive_sync import DriveSync, IndexVideoRow
from .gemini_client import GeminiClientError, analyze_video_clip, validate_api_key
from .motion_filter import (
    AudioReport,
    compress_clip_for_api,
    cut_clip,
    detect_active_windows,
    inspect_audio,
)
from .prompt_builder import (
    OPENAI_RESPONSE_SCHEMA,
    build_analysis_prompt,
    compute_exact_time,
    deduplicate_overlap_events,
    format_video_minute_range,
)
from .sheets_store import SheetsStore


def _select_target_videos(
    index_rows: List[IndexVideoRow],
    processed_sheet: set[str],
    cfg: AnalyzerConfig,
    target_file: Optional[str],
    force: bool,
    limit: Optional[int],
    min_duration_override: Optional[float],
) -> List[IndexVideoRow]:
    min_dur = min_duration_override if min_duration_override is not None else cfg.min_video_duration_min
    selected: List[IndexVideoRow] = []

    for row in index_rows:
        if row.subido_drive != "SI":
            continue
        if target_file:
            if row.archivo.lower() != target_file.strip().lower():
                continue
        else:
            if row.duracion_min < min_dur:
                continue
            if not force and (row.analizado_ia == "SI" or row.archivo in processed_sheet):
                continue
        if target_file and not force and (row.analizado_ia == "SI" or row.archivo in processed_sheet):
            continue
        selected.append(row)
        if limit is not None and limit >= 0 and len(selected) >= limit:
            break

    return selected


def _process_single_video(
    row: IndexVideoRow,
    cfg: AnalyzerConfig,
    drive: DriveSync,
    sheets: SheetsStore,
    catalog: List[Dict[str, str]],
    work_dir: Path,
    dry_run: bool,
    local_video: Optional[Path],
) -> List[Dict[str, str]]:
    video_dir = work_dir / row.archivo.replace(".mp4", "")
    video_dir.mkdir(parents=True, exist_ok=True)
    video_path = local_video if local_video is not None else (video_dir / row.archivo)

    if local_video is None:
        print(f"  Descargando de Drive: {row.fecha}/{row.archivo} ({row.tamano_mb:.1f} MB)...")
        drive.download_video(row.fecha, row.archivo, video_path)
    else:
        print(f"  Usando video local: {video_path}")

    audio: AudioReport = inspect_audio(video_path)
    windows, duration_sec = detect_active_windows(video_path, cfg)
    active_minutes = round(sum(w.end_sec - w.start_sec for w in windows) / 60.0, 2)
    actual_dur_min = round(duration_sec / 60.0, 2) if duration_sec > 0 else row.duracion_min

    print(
        f"  Audio: {audio.status} (max_abs={audio.max_abs}, peak={audio.peak_dbfs} dBFS) | "
        f"Ventanas activas: {len(windows)} ({active_minutes:.2f} min de {actual_dur_min:.2f} min)"
    )
    for idx, w in enumerate(windows, 1):
        m1, s1 = divmod(int(round(w.start_sec)), 60)
        m2, s2 = divmod(int(round(w.end_sec)), 60)
        print(f"    - Ventana {idx}: {m1:02d}:{s1:02d} -> {m2:02d}:{s2:02d} (hits={w.hits}, peak_rms={w.peak_rms:.2f})")

    if dry_run:
        print("  [DRY-RUN] Sin llamadas a Gemini ni cambios en Google Sheets o Drive.")
        return catalog

    now_str = datetime.now(ZoneInfo(cfg.timezone)).strftime("%Y-%m-%d %H:%M:%S")

    if not windows:
        sheets.record_processed_video(
            [
                row.archivo,
                row.fecha,
                row.hora_inicio,
                actual_dur_min,
                0.0,
                audio.status,
                0,
                "FILTRO_MOVIMIENTO",
                now_str,
                "SIN_MOVIMIENTO",
            ]
        )
        drive.mark_video_analyzed(row.fecha, row.archivo, video_dir, status="SI")
        print("  Sin actividad en caja: registrado como SIN_MOVIMIENTO (costo IA = 0).")
        return catalog

    has_real_audio = audio.status == "OK"
    raw_events: List[Dict[str, Any]] = []

    for idx, win in enumerate(windows, 1):
        raw_clip_path = video_dir / f"clip_{idx:02d}_{int(win.start_sec)}s_{int(win.end_sec)}s.mp4"
        cut_clip(video_path, raw_clip_path, win.start_sec, win.end_sec, include_audio=has_real_audio)
        compact_path = video_dir / f"clip_{idx:02d}_{int(win.start_sec)}s_{int(win.end_sec)}s_api.mp4"
        send_clip_path = compress_clip_for_api(
            raw_clip_path,
            compact_path,
            max_size_mb=cfg.max_inline_clip_mb,
            include_audio=has_real_audio,
        )
        send_mb = send_clip_path.stat().st_size / (1024 * 1024)
        clip_dur = max(1.0, win.end_sec - win.start_sec)
        prompt = build_analysis_prompt(
            fecha_video=row.fecha,
            hora_inicio_bloque=row.hora_inicio,
            clip_offset_sec=win.start_sec,
            clip_duration_sec=clip_dur,
            has_real_audio=has_real_audio,
            catalog_items=catalog,
            currency_symbol=cfg.currency_symbol,
        )
        print(f"  Analizando clip {idx}/{len(windows)} ({send_mb:.2f} MB) con {cfg.gemini_model}...")
        result = analyze_video_clip(
            file_path=send_clip_path,
            prompt=prompt,
            response_schema=OPENAI_RESPONSE_SCHEMA,
            model=cfg.gemini_model,
            reasoning_effort=cfg.reasoning_effort,
        )
        clip_events = result.get("eventos", []) or []
        print(f"    -> {len(clip_events)} evento(s) detectado(s) en clip {idx}.")
        for ev in clip_events:
            if not isinstance(ev, dict):
                continue
            seg_ini = float(ev.get("segundo_en_clip", 0) or 0)
            seg_fin = float(ev.get("segundo_fin_clip", seg_ini) or seg_ini)
            ev["_clip_offset_sec"] = win.start_sec
            ev["_abs_start_sec"] = win.start_sec + max(0.0, seg_ini)
            ev["_abs_end_sec"] = win.start_sec + max(seg_ini, seg_fin)
            raw_events.append(ev)

    clean_events = deduplicate_overlap_events(raw_events)
    movement_rows: List[List[Any]] = []
    for ev in clean_events:
        offset_sec = float(ev.get("_clip_offset_sec", 0.0))
        seg_ini = float(ev.get("segundo_en_clip", 0) or 0)
        seg_fin = float(ev.get("segundo_fin_clip", seg_ini) or seg_ini)
        hora_exacta = compute_exact_time(
            row.hora_inicio,
            offset_sec,
            seg_ini,
            str(ev.get("hora_reloj_camara", "")),
        )
        min_range = format_video_minute_range(offset_sec, seg_ini, seg_fin)
        monto = ev.get("monto_detectado")
        monto_cell: Any = "" if monto is None else round(float(monto), 2)
        try:
            cantidad_cell: Any = round(float(ev.get("cantidad", 1) or 1), 3)
        except (TypeError, ValueError):
            cantidad_cell = 1

        movement_rows.append(
            [
                row.fecha,
                hora_exacta,
                str(ev.get("tipo_movimiento", "REVISAR")).upper(),
                str(ev.get("producto", "Producto no identificado")).strip(),
                cantidad_cell,
                monto_cell,
                str(ev.get("metodo_pago", "NO_VISIBLE")).upper(),
                str(ev.get("confianza", "BAJA")).upper(),
                row.archivo,
                min_range,
                str(ev.get("notas", "")).strip(),
            ]
        )

    sheets.append_movements(movement_rows)
    updated_catalog = sheets.upsert_catalog(catalog, clean_events, row.fecha)
    sheets.update_daily_summary(row.fecha)
    sheets.record_processed_video(
        [
            row.archivo,
            row.fecha,
            row.hora_inicio,
            actual_dur_min,
            active_minutes,
            audio.status,
            len(movement_rows),
            cfg.gemini_model,
            now_str,
            "PROCESADO",
        ]
    )
    drive.mark_video_analyzed(row.fecha, row.archivo, video_dir, status="SI")
    print(f"  Completado: {len(movement_rows)} movimiento(s) guardados en Control_Negocio_IA.")
    return updated_catalog


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fase2_analizador",
        description="Analizador automático de grabaciones Tapo C210 con Gemini API + Google Sheets.",
    )
    parser.add_argument("--config", help="Ruta al archivo JSON de configuración (por defecto fase2_config.json).")
    parser.add_argument("--dry-run", action="store_true", help="Inspecciona Drive, Sheets, audio y movimiento sin gastar Gemini API.")
    parser.add_argument("--list-only", action="store_true", help="Solo lista videos pendientes según Drive y Sheets.")
    parser.add_argument("--file", dest="target_file", help="Nombre exacto del .mp4 a procesar (ej. caja_2026-12-15_06-30-01_a_07-00-01.mp4).")
    parser.add_argument("--local-video", help="Ruta local ya descargada correspondiente a --file (evita re-descargar).")
    parser.add_argument("--limit", type=int, default=None, help="Número máximo de videos a procesar en esta corrida.")
    parser.add_argument("--model", dest="gemini_model", help="Modelo Gemini a usar (ej. gemini-3.6-flash).")
    parser.add_argument("--min-duration-min", type=float, default=None, help="Duración mínima en minutos para incluir videos.")
    parser.add_argument("--force", action="store_true", help="Permite procesar aunque ya aparezca marcado como analizado.")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    cfg = load_config(
        config_path=args.config,
        cli_overrides={"gemini_model": args.gemini_model},
    )

    if args.local_video and not args.target_file:
        print("Error: --local-video requiere indicar --file <nombre_archivo.mp4>.")
        return 2

    if not args.dry_run and not args.list_only:
        try:
            validate_api_key()
        except GeminiClientError as exc:
            print(f"Error de API Key Gemini: {exc}")
            return 1

    drive = DriveSync(cfg.drive_folder_id)
    sheets = SheetsStore(cfg.spreadsheet_id)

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
        for r in targets:
            print(f"\nProcesando {r.archivo}...")
            catalog = _process_single_video(
                row=r,
                cfg=cfg,
                drive=drive,
                sheets=sheets,
                catalog=catalog,
                work_dir=work_dir,
                dry_run=args.dry_run,
                local_video=local_p if (local_p and r.archivo.lower() == args.target_file.lower()) else None,
            )

        return 0
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
