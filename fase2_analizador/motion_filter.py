"""Inspección y concatenación de audio, recorte quirúrgico, compresión y lotes visuales."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import math
from pathlib import Path
import struct
from typing import Any, Dict, List, Optional, Tuple

import av
from PIL import Image, ImageDraw, ImageFont


_AV_DECODE_ERRORS = tuple(
    dict.fromkeys(
        cls
        for cls in (
            getattr(av, "FFmpegError", None),
            getattr(av, "AVError", None),
            getattr(getattr(av, "error", None), "FFmpegError", None),
            getattr(getattr(av, "error", None), "InvalidDataError", None),
        )
        if isinstance(cls, type) and issubclass(cls, BaseException)
    )
) or (OSError, ValueError)


def _safe_decode_packet(packet: Any) -> List[Any]:
    """Decodifica un paquete PyAV ignorando paquetes corruptos (InvalidDataError/FFmpegError)."""
    try:
        return list(packet.decode())
    except _AV_DECODE_ERRORS:
        return []


@dataclass
class AudioReport:
    has_stream: bool
    status: str  # "OK", "MUDO_CAMARA", "SIN_PISTA"
    peak_dbfs: float
    rms_dbfs: float
    max_abs: int
    sample_rate: int


@dataclass
class AudioSegmentMap:
    segment_id: str
    segment_index: int
    archivo: str
    fecha: str
    hora_inicio_bloque: str
    video_path: Path
    orig_start_sec: float
    orig_end_sec: float
    concat_start_sec: float = 0.0
    concat_end_sec: float = 0.0
    audio_status: str = "OK"


@dataclass
class ActiveWindow:
    start_sec: float
    end_sec: float
    peak_rms: float
    hits: int


@dataclass
class VisualBatchSegmentMap:
    clip_id: str
    clip_index: int
    source_segment_id: str
    archivo: str
    fecha: str
    hora_inicio_bloque: str
    video_path: Path
    orig_start_sec: float
    orig_end_sec: float
    batch_start_sec: float = 0.0
    batch_end_sec: float = 0.0
    audio_hypothesis: Optional[Any] = None
    real_orig_start_sec: Optional[float] = None
    real_orig_end_sec: Optional[float] = None


def crop_to_roi(img: Image.Image, roi_box: Optional[List[float]]) -> Image.Image:
    """Recorta una imagen a coordenadas normalizadas [x1, y1, x2, y2] si se configuró ROI."""
    if not roi_box or len(roi_box) != 4:
        return img
    w, h = img.size
    x1 = max(0, min(w - 4, int(round(float(roi_box[0]) * w))))
    y1 = max(0, min(h - 4, int(round(float(roi_box[1]) * h))))
    x2 = max(x1 + 4, min(w, int(round(float(roi_box[2]) * w))))
    y2 = max(y1 + 4, min(h, int(round(float(roi_box[3]) * h))))
    return img.crop((x1, y1, x2, y2))


def detect_active_windows(
    video_path: str | Path,
    roi_box: Optional[List[float]] = None,
    sample_step_sec: int = 2,
    motion_threshold_rms: float = 12.0,
    min_hits: int = 4,
    spike_rms: float = 35.0,
    pad_before_sec: float = 10.0,
    pad_after_sec: float = 15.0,
    merge_gap_sec: float = 8.0,
) -> Tuple[List[ActiveWindow], float]:
    """Escanea keyframes periódicamente (opt-in) para detectar ráfagas de movimiento en mostrador."""
    from PIL import ImageChops, ImageStat

    duration_sec = get_video_duration_sec(video_path)
    if duration_sec <= 0.0:
        return [], 0.0

    samples: List[Tuple[float, float]] = []
    step = max(1, int(sample_step_sec))
    with av.open(str(video_path)) as container:
        v_stream = next((s for s in container.streams if s.type == "video"), None)
        if v_stream is None:
            return [], duration_sec
        v_stream.codec_context.thread_type = "AUTO"
        prev_small: Optional[Image.Image] = None
        prev_t: Optional[float] = None
        target_sec = 0
        end_limit = max(1, int(math.floor(duration_sec)))
        while target_sec < end_limit:
            container.seek(int(target_sec * 1_000_000), any_frame=False, backward=True)
            for pkt in container.demux(v_stream):
                if pkt.dts is None:
                    continue
                decoded_any = False
                for frame in _safe_decode_packet(pkt):
                    t = float(frame.pts * v_stream.time_base) if frame.pts is not None else float(target_sec)
                    if prev_t is not None and t <= prev_t + 0.25:
                        continue
                    gray = frame.reformat(width=160, height=90, format="gray")
                    small = crop_to_roi(Image.frombytes("L", (160, 90), bytes(gray.planes[0])), roi_box)
                    if prev_small is not None:
                        diff = ImageChops.difference(small, prev_small)
                        rms = float(ImageStat.Stat(diff).rms[0])
                        samples.append((t, rms))
                    prev_small = small
                    prev_t = t
                    decoded_any = True
                    break
                if decoded_any:
                    break
            target_sec += step

    if not samples:
        return [], duration_sec

    max_gap = max(step * 3.0, 10.0)
    raw_clusters: List[ActiveWindow] = []
    cur: Optional[ActiveWindow] = None
    for t, rms in samples:
        if rms < motion_threshold_rms:
            continue
        if cur is None:
            cur = ActiveWindow(start_sec=t, end_sec=t, peak_rms=rms, hits=1)
        elif (t - cur.end_sec) <= max_gap:
            cur.end_sec = t
            cur.peak_rms = max(cur.peak_rms, rms)
            cur.hits += 1
        else:
            raw_clusters.append(cur)
            cur = ActiveWindow(start_sec=t, end_sec=t, peak_rms=rms, hits=1)
    if cur is not None:
        raw_clusters.append(cur)

    valid: List[ActiveWindow] = []
    for w in raw_clusters:
        if w.hits >= min_hits or w.peak_rms >= spike_rms:
            valid.append(
                ActiveWindow(
                    start_sec=max(0.0, w.start_sec - pad_before_sec),
                    end_sec=min(duration_sec, w.end_sec + pad_after_sec),
                    peak_rms=round(w.peak_rms, 2),
                    hits=w.hits,
                )
            )
    if not valid:
        return [], duration_sec

    valid.sort(key=lambda w: w.start_sec)
    merged: List[ActiveWindow] = [valid[0]]
    for w in valid[1:]:
        last = merged[-1]
        if (w.start_sec - last.end_sec) <= merge_gap_sec:
            last.end_sec = max(last.end_sec, w.end_sec)
            last.peak_rms = max(last.peak_rms, w.peak_rms)
            last.hits += w.hits
        else:
            merged.append(w)
    return merged, duration_sec


def detect_silent_motion_bursts(
    video_path: str | Path,
    covered_intervals: List[Tuple[float, float]],
    roi_box: Optional[List[float]] = None,
    min_duration_sec: float = 25.0,
    min_hits: int = 8,
    min_peak_rms: float = 28.0,
    max_bursts_per_video: int = 3,
) -> List[ActiveWindow]:
    """Devuelve ráfagas silenciosas por movimiento/ROI que no estén cubiertas por eventos de audio."""
    windows, _ = detect_active_windows(
        video_path=video_path,
        roi_box=roi_box,
        min_hits=min_hits,
        spike_rms=min_peak_rms,
    )
    candidates: List[ActiveWindow] = []
    for w in windows:
        if (w.end_sec - w.start_sec) < min_duration_sec or w.peak_rms < min_peak_rms:
            continue
        overlaps_audio = any(
            w.start_sec <= (c_end + 10.0) and w.end_sec >= (c_ini - 10.0)
            for c_ini, c_end in covered_intervals
        )
        if not overlaps_audio:
            candidates.append(w)
    candidates.sort(key=lambda w: w.hits * w.peak_rms, reverse=True)
    kept = candidates[: max(0, int(max_bursts_per_video))]
    kept.sort(key=lambda w: w.start_sec)
    return kept


def merge_overlapping_visual_windows(
    windows: List[Dict[str, Any]],
    merge_gap_sec: float = 0.0,
    max_merged_sec: float = 150.0,
) -> List[Dict[str, Any]]:
    """Fusiona ventanas solapadas únicamente dentro del mismo `archivo_origen`."""
    if not windows:
        return []
    ordered = sorted(
        windows,
        key=lambda w: (
            str(w.get("op_date") or ""),
            str((w.get("bloque_metadata") or {}).get("hora_inicio_bloque") or ""),
            str(w.get("archivo_origen") or ""),
            float(w.get("inicio_s", 0.0) or 0.0),
        ),
    )
    merged: List[Dict[str, Any]] = []
    for item in ordered:
        arch = str(item.get("archivo_origen") or "")
        ini = float(item.get("inicio_s", 0.0) or 0.0)
        fin = max(ini, float(item.get("fin_s", ini) or ini))
        uids = list(item.get("source_clip_uids") or ([item["clip_uid"]] if item.get("clip_uid") else []))
        motivos = list(item.get("motivos_pendientes") or [])
        hyp_raw = item.get("hipotesis_json")
        hyps = list(hyp_raw) if isinstance(hyp_raw, list) else ([hyp_raw] if isinstance(hyp_raw, dict) else [])

        if (
            merged
            and str(merged[-1].get("archivo_origen") or "") == arch
            and ini <= (float(merged[-1]["fin_s"]) + float(merge_gap_sec))
            and (max(float(merged[-1]["fin_s"]), fin) - float(merged[-1]["inicio_s"])) <= float(max_merged_sec)
        ):
            cur = merged[-1]
            cur["fin_s"] = round(max(float(cur["fin_s"]), fin), 2)
            cur["duracion_s"] = round(cur["fin_s"] - float(cur["inicio_s"]), 2)
            cur_uids = cur.setdefault("source_clip_uids", [])
            for u in uids:
                if u and u not in cur_uids:
                    cur_uids.append(u)
            cur_motivos = cur.setdefault("motivos_pendientes", [])
            for m in motivos:
                if m and m not in cur_motivos:
                    cur_motivos.append(m)
            cur_hyps = cur.setdefault("hipotesis_list", [])
            cur_hyps.extend(hyps)
        else:
            entry = dict(item)
            entry["inicio_s"] = round(ini, 2)
            entry["fin_s"] = round(fin, 2)
            entry["duracion_s"] = round(fin - ini, 2)
            entry["source_clip_uids"] = uids
            entry["motivos_pendientes"] = motivos
            entry["hipotesis_list"] = hyps
            merged.append(entry)
    return merged


def get_video_duration_sec(video_path: str | Path) -> float:
    with av.open(str(video_path)) as container:
        if container.duration:
            return max(0.0, float(container.duration) / 1_000_000.0)
        video_streams = [s for s in container.streams if s.type == "video"]
        if video_streams:
            vs = video_streams[0]
            if vs.duration and vs.time_base:
                return max(0.0, float(vs.duration * vs.time_base))
            last_t = 0.0
            for pkt in container.demux(vs):
                if pkt.pts is not None and vs.time_base:
                    last_t = max(last_t, float(pkt.pts * vs.time_base))
            return last_t
    return 0.0


def inspect_audio(video_path: str | Path) -> AudioReport:
    """Analiza la pista de audio para distinguir audio real vs silencio digital de cámara."""
    with av.open(str(video_path)) as container:
        audio_streams = [s for s in container.streams if s.type == "audio"]
        if not audio_streams:
            return AudioReport(
                has_stream=False,
                status="SIN_PISTA",
                peak_dbfs=-120.0,
                rms_dbfs=-120.0,
                max_abs=0,
                sample_rate=0,
            )

        a_stream = audio_streams[0]
        rate = int(a_stream.rate or 16000)
        resampler = av.AudioResampler(format="s16", layout="mono", rate=rate)

        total_samples = 0
        sum_sq = 0.0
        max_abs = 0

        try:
            for packet in container.demux(a_stream):
                if packet.dts is None:
                    continue
                for frame in _safe_decode_packet(packet):
                    for rframe in resampler.resample(frame):
                        raw = bytes(rframe.planes[0])
                        n = len(raw) // 2
                        if n <= 0:
                            continue
                        samples = struct.unpack(f"<{n}h", raw)
                        fmin = min(samples)
                        fmax = max(samples)
                        local_peak = max(abs(fmin), abs(fmax))
                        if local_peak > max_abs:
                            max_abs = local_peak
                        sum_sq += sum(x * x for x in samples)
                        total_samples += n
        except _AV_DECODE_ERRORS:
            pass

        if total_samples == 0:
            return AudioReport(
                has_stream=True,
                status="MUDO_CAMARA",
                peak_dbfs=-120.0,
                rms_dbfs=-120.0,
                max_abs=0,
                sample_rate=rate,
            )

        rms = math.sqrt(sum_sq / total_samples)
        peak_dbfs = round(20.0 * math.log10(max_abs / 32768.0), 1) if max_abs > 0 else -120.0
        rms_dbfs = round(20.0 * math.log10(rms / 32768.0), 1) if rms > 0 else -120.0
        status = "MUDO_CAMARA" if max_abs <= 16 else "OK"

        return AudioReport(
            has_stream=True,
            status=status,
            peak_dbfs=peak_dbfs,
            rms_dbfs=rms_dbfs,
            max_abs=max_abs,
            sample_rate=rate,
        )


def cut_clip(
    src_path: str | Path,
    dst_path: str | Path,
    start_sec: float,
    end_sec: float,
    include_audio: bool = True,
) -> Path:
    """Recorta [start_sec, end_sec] copiando paquetes sin recodificar y manteniendo timestamps válidos."""
    src_p = Path(src_path)
    dst_p = Path(dst_path)
    dst_p.parent.mkdir(parents=True, exist_ok=True)

    with av.open(str(src_p)) as inp:
        in_v = next((s for s in inp.streams if s.type == "video"), None)
        if in_v is None:
            raise ValueError(f"El video {src_p} no contiene pista de video.")
        in_a = next((s for s in inp.streams if s.type == "audio"), None) if include_audio else None

        seek_target = max(0.0, float(start_sec))
        inp.seek(int(seek_target * 1_000_000), any_frame=False, backward=True)

        demux_streams = [in_v] + ([in_a] if in_a is not None else [])

        with av.open(str(dst_p), mode="w") as out:
            out_v = out.add_stream_from_template(in_v)
            out_a = out.add_stream_from_template(in_a) if in_a is not None else None

            stream_map = {in_v.index: (in_v, out_v)}
            if in_a is not None and out_a is not None:
                stream_map[in_a.index] = (in_a, out_a)

            started = False
            origin_sec = 0.0
            last_dts: dict[int, int] = {}

            for pkt in inp.demux(demux_streams):
                if pkt.dts is None:
                    continue
                in_s, out_s = stream_map[pkt.stream.index]
                tb_sec = float(in_s.time_base)
                t_pts = float(pkt.pts * in_s.time_base) if pkt.pts is not None else float(pkt.dts * in_s.time_base)
                t_dts = float(pkt.dts * in_s.time_base)

                if not started:
                    if pkt.stream.index != in_v.index or not pkt.is_keyframe:
                        continue
                    if seek_target > 5.0 and t_pts < (seek_target - 15.0):
                        continue
                    started = True
                    origin_sec = max(0.0, min(t_pts, t_dts))

                if pkt.stream.index == in_v.index and t_pts > float(end_sec):
                    break
                if pkt.stream.index != in_v.index and t_pts > float(end_sec) + 0.5:
                    continue
                if t_pts < origin_sec - 0.05 and t_dts < origin_sec - 0.05:
                    continue

                offset_ticks = int(round(origin_sec / tb_sec))
                new_dts = pkt.dts - offset_ticks
                if new_dts < 0:
                    new_dts = 0

                prev_dts = last_dts.get(out_s.index)
                if prev_dts is not None and new_dts <= prev_dts:
                    new_dts = prev_dts + 1
                last_dts[out_s.index] = new_dts

                if pkt.pts is not None:
                    new_pts = pkt.pts - offset_ticks
                    if new_pts < new_dts:
                        new_pts = new_dts
                else:
                    new_pts = new_dts

                pkt.dts = new_dts
                pkt.pts = new_pts
                pkt.stream = out_s
                out.mux(pkt)

    return dst_p


def compress_clip_for_api(
    src_clip_path: str | Path,
    dst_clip_path: str | Path,
    max_size_mb: float = 9.5,
    target_width: int = 1280,
    target_fps: float = 1.0,
    include_audio: bool = True,
    force_reencode: bool = False,
) -> Path:
    """Compacta clips a 720p @ `target_fps` (ej. 0.5, 1.0, 2.0) + audio AAC 16 kHz para envío inline."""
    src_p = Path(src_clip_path)
    if not force_reencode and src_p.stat().st_size <= int(max_size_mb * 1024 * 1024):
        return src_p

    fps_val = max(0.25, float(target_fps))
    fps_frac = Fraction(fps_val).limit_denominator(10)
    tick_tb = Fraction(fps_frac.denominator, fps_frac.numerator)

    dst_p = Path(dst_clip_path)
    dst_p.parent.mkdir(parents=True, exist_ok=True)

    with av.open(str(src_p)) as inp:
        in_v = next((s for s in inp.streams if s.type == "video"), None)
        if in_v is None:
            raise ValueError(f"El clip {src_p} no contiene pista de video.")
        in_a = next((s for s in inp.streams if s.type == "audio"), None) if include_audio else None

        src_w = int(in_v.width or target_width)
        src_h = int(in_v.height or 720)
        out_w = min(src_w, int(target_width))
        out_w = max(2, (out_w // 2) * 2)
        out_h = max(2, (int(round(src_h * out_w / src_w)) // 2) * 2)

        in_v.codec_context.thread_type = "AUTO"
        demux_streams = [in_v] + ([in_a] if in_a is not None else [])

        with av.open(str(dst_p), mode="w") as out:
            out_v = out.add_stream("libx264", rate=fps_frac)
            out_v.width = out_w
            out_v.height = out_h
            out_v.pix_fmt = "yuv420p"
            out_v.time_base = tick_tb
            out_v.codec_context.time_base = tick_tb
            out_v.options = {"preset": "veryfast", "crf": "28"}

            out_a = None
            resampler = None
            if in_a is not None:
                out_a = out.add_stream("aac", rate=16000)
                out_a.layout = "mono"
                out_a.format = "fltp"
                out_a.bit_rate = 48000
                out_a.time_base = Fraction(1, 16000)
                resampler = av.AudioResampler(format="fltp", layout="mono", rate=16000)

            sample_interval = 1.0 / fps_val
            next_sample_t: Optional[float] = None
            out_v_pts = 0
            in_v_idx = 0
            fallback_fps = float(in_v.average_rate or 15)
            audio_samples_pts = 0

            for pkt in inp.demux(demux_streams):
                if pkt.dts is None:
                    continue
                if pkt.stream.index == in_v.index:
                    for frame in _safe_decode_packet(pkt):
                        t = (
                            float(frame.pts * in_v.time_base)
                            if (frame.pts is not None and in_v.time_base)
                            else (in_v_idx / fallback_fps)
                        )
                        in_v_idx += 1
                        if next_sample_t is None or t >= (next_sample_t - 1e-4):
                            rf = frame.reformat(width=out_w, height=out_h, format="yuv420p")
                            rf.pts = out_v_pts
                            rf.time_base = tick_tb
                            rf.pict_type = av.video.frame.PictureType.NONE
                            for out_pkt in out_v.encode(rf):
                                out.mux(out_pkt)
                            out_v_pts += 1
                            next_sample_t = (t if next_sample_t is None else next_sample_t) + sample_interval
                            if next_sample_t < t:
                                next_sample_t = t + sample_interval
                elif out_a is not None and resampler is not None:
                    for frame in _safe_decode_packet(pkt):
                        for rframe in resampler.resample(frame):
                            rframe.pts = audio_samples_pts
                            rframe.time_base = Fraction(1, 16000)
                            audio_samples_pts += rframe.samples
                            for out_pkt in out_a.encode(rframe):
                                out.mux(out_pkt)

            for out_pkt in out_v.encode(None):
                out.mux(out_pkt)
            if out_a is not None and resampler is not None:
                for rframe in resampler.resample(None):
                    rframe.pts = audio_samples_pts
                    rframe.time_base = Fraction(1, 16000)
                    audio_samples_pts += rframe.samples
                    for out_pkt in out_a.encode(rframe):
                        out.mux(out_pkt)
                for out_pkt in out_a.encode(None):
                    out.mux(out_pkt)

    return dst_p


def extract_concat_audio(
    segments: List[AudioSegmentMap],
    dst_audio_path: str | Path,
    gap_sec: float = 1.0,
    audio_format: str = "mp3",
    bitrate: int = 16000,
) -> Tuple[Path, List[AudioSegmentMap]]:
    """Extrae y concatena el audio mono 16 kHz de múltiples segmentos de uno o varios videos."""
    if not segments:
        raise ValueError("Se requiere al menos un segmento para concatenar audio.")

    fmt_clean = audio_format.strip().lower()
    if fmt_clean == "mp3":
        codec = "libmp3lame"
        sample_fmt = "fltp"
        bytes_per_sample = 4
    elif fmt_clean == "wav":
        codec = "pcm_s16le"
        sample_fmt = "s16"
        bytes_per_sample = 2
    else:
        raise ValueError(f"Formato de audio no soportado: {audio_format!r} (usa mp3 o wav)")

    dst_p = Path(dst_audio_path)
    dst_p.parent.mkdir(parents=True, exist_ok=True)

    rate = 16000
    gap_samples_total = max(0, int(round(gap_sec * rate)))
    audio_samples_pts = 0

    def emit_silence(out_a_stream: Any, out_container: Any, num_samples: int) -> None:
        nonlocal audio_samples_pts
        remaining = num_samples
        while remaining > 0:
            chunk = min(remaining, 1024)
            sf = av.AudioFrame(format=sample_fmt, layout="mono", samples=chunk)
            sf.sample_rate = rate
            sf.planes[0].update(b"\x00" * (chunk * bytes_per_sample))
            sf.pts = audio_samples_pts
            sf.time_base = Fraction(1, rate)
            audio_samples_pts += chunk
            for op in out_a_stream.encode(sf):
                out_container.mux(op)
            remaining -= chunk

    with av.open(str(dst_p), mode="w") as out:
        out_a = out.add_stream(codec, rate=rate)
        out_a.layout = "mono"
        out_a.format = sample_fmt
        if codec == "libmp3lame":
            out_a.bit_rate = bitrate
        out_a.time_base = Fraction(1, rate)

        for idx, seg in enumerate(segments):
            seg.concat_start_sec = round(audio_samples_pts / float(rate), 3)
            resampler = av.AudioResampler(format=sample_fmt, layout="mono", rate=rate)

            with av.open(str(seg.video_path)) as inp:
                in_a = next((s for s in inp.streams if s.type == "audio"), None)
                if in_a is not None:
                    seek_sec = max(0.0, float(seg.orig_start_sec) - 1.0)
                    inp.seek(int(seek_sec * 1_000_000), any_frame=False, backward=True)
                    fallback_t = seek_sec
                    for pkt in inp.demux(in_a):
                        if pkt.dts is None:
                            continue
                        stop_seg = False
                        for fr in _safe_decode_packet(pkt):
                            if fr.pts is not None and in_a.time_base:
                                t = float(fr.pts * in_a.time_base)
                            else:
                                t = fallback_t
                            fallback_t = t + (fr.samples / float(in_a.rate or rate))
                            if t < float(seg.orig_start_sec) - 0.05:
                                continue
                            if t > float(seg.orig_end_sec):
                                stop_seg = True
                                break
                            for rf in resampler.resample(fr):
                                rf.pts = audio_samples_pts
                                rf.time_base = Fraction(1, rate)
                                audio_samples_pts += rf.samples
                                for op in out_a.encode(rf):
                                    out.mux(op)
                        if stop_seg:
                            break
                    for rf in resampler.resample(None):
                        rf.pts = audio_samples_pts
                        rf.time_base = Fraction(1, rate)
                        audio_samples_pts += rf.samples
                        for op in out_a.encode(rf):
                            out.mux(op)

            seg.concat_end_sec = round(audio_samples_pts / float(rate), 3)
            if seg.concat_end_sec <= seg.concat_start_sec:
                # Si la pista vino vacía en este tramo, insertar duración equivalente para no romper offsets
                pad_n = max(1600, int(round(max(0.5, seg.orig_end_sec - seg.orig_start_sec) * rate)))
                emit_silence(out_a, out, pad_n)
                seg.concat_end_sec = round(audio_samples_pts / float(rate), 3)

            if idx < len(segments) - 1 and gap_samples_total > 0:
                emit_silence(out_a, out, gap_samples_total)

        for op in out_a.encode(None):
            out.mux(op)

    return dst_p, segments


def map_concat_second_to_segment(
    concat_sec: float,
    segment_maps: List[AudioSegmentMap],
) -> Optional[AudioSegmentMap]:
    """Traduce un segundo dentro del audio concatenado al `AudioSegmentMap` correspondiente."""
    if not segment_maps:
        return None
    t = max(0.0, float(concat_sec))
    for seg in segment_maps:
        if (seg.concat_start_sec - 0.5) <= t <= (seg.concat_end_sec + 0.5):
            return seg

    nearest: Optional[AudioSegmentMap] = None
    best_dist = float("inf")
    for seg in segment_maps:
        if t < seg.concat_start_sec:
            d = seg.concat_start_sec - t
        elif t > seg.concat_end_sec:
            d = t - seg.concat_end_sec
        else:
            d = 0.0
        if d < best_dist:
            best_dist = d
            nearest = seg
    return nearest if best_dist <= 3.0 else segment_maps[-1]


def concat_second_to_orig_second(concat_sec: float, seg: AudioSegmentMap) -> float:
    """Convierte un segundo del audio concatenado a segundo real dentro del archivo de video original."""
    delta = max(0.0, float(concat_sec) - float(seg.concat_start_sec))
    max_span = max(0.0, float(seg.orig_end_sec) - float(seg.orig_start_sec))
    return round(float(seg.orig_start_sec) + min(delta, max_span), 2)


def extract_keyframes(
    video_path: str | Path,
    start_sec: float,
    end_sec: float,
    out_dir: str | Path,
    count: int = 5,
    max_width: int = 1280,
    quality: int = 80,
) -> List[Tuple[float, Path]]:
    """Extrae `count` fotogramas JPEG nítidos distribuidos en `[start_sec, end_sec]`."""
    out_p = Path(out_dir)
    out_p.mkdir(parents=True, exist_ok=True)

    s_t = max(0.0, float(start_sec))
    e_t = max(s_t + 0.5, float(end_sec))
    n = max(1, int(count))

    if n == 1:
        targets = [(s_t + e_t) / 2.0]
    else:
        span = max(0.5, (e_t - 0.4) - s_t)
        targets = [s_t + (span * i / float(n - 1)) for i in range(n)]

    extracted: List[Tuple[float, Path]] = []
    with av.open(str(video_path)) as container:
        v_stream = next((s for s in container.streams if s.type == "video"), None)
        if v_stream is None:
            return []
        v_stream.codec_context.thread_type = "AUTO"

        for idx, target_t in enumerate(targets, 1):
            container.seek(int(max(0.0, target_t) * 1_000_000), any_frame=False, backward=True)
            chosen_frame = None
            chosen_t = target_t
            last_decoded = None
            last_t = target_t
            for fr in container.decode(v_stream):
                ft = float(fr.pts * v_stream.time_base) if fr.pts is not None else target_t
                last_decoded = fr
                last_t = ft
                if ft + 0.35 >= target_t:
                    chosen_frame = fr
                    chosen_t = ft
                    break
            if chosen_frame is None and last_decoded is not None:
                chosen_frame = last_decoded
                chosen_t = last_t
            if chosen_frame is None:
                continue

            img = chosen_frame.to_image().convert("RGB")
            if max_width > 0 and img.width > max_width:
                new_h = max(2, int(round(img.height * max_width / img.width)))
                img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)

            jpg_path = out_p / f"kf_{idx:02d}_{int(round(chosen_t))}s.jpg"
            img.save(jpg_path, format="JPEG", quality=quality)
            extracted.append((round(chosen_t, 2), jpg_path))

    return extracted


def _load_banner_font(size: int) -> Any:
    candidates = (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    )
    for font_path in candidates:
        if Path(font_path).is_file():
            try:
                return ImageFont.truetype(font_path, size=size)
            except Exception:
                pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def format_clip_separator_text(clip_id: str, prev_clip_id: str) -> str:
    """Genera el texto anti-mezcla exacto para la tarjeta separadora entre dos clips."""
    return f"CLIP {clip_id} | VENTANA NUEVA | NO UNIR CON {prev_clip_id}"


def _render_clip_separator_image(
    width: int,
    height: int,
    clip_id: str,
    prev_clip_id: Optional[str] = None,
    subtitle: str = "",
) -> Image.Image:
    w = max(64, int(width))
    h = max(64, int(height))
    img = Image.new("RGB", (w, h), (17, 24, 39))
    draw = ImageDraw.Draw(img)

    margin = max(8, min(w, h) // 36)
    border_w = max(2, min(w, h) // 180)
    draw.rectangle(
        [(margin, margin), (w - 1 - margin, h - 1 - margin)],
        outline=(250, 204, 21),
        width=border_w,
    )

    if prev_clip_id:
        title = format_clip_separator_text(clip_id, prev_clip_id)
        title_font = _load_banner_font(max(18, min(w // 20, h // 9)))
    else:
        title = f"CLIP {clip_id}"
        title_font = _load_banner_font(max(24, min(w // 8, h // 4)))
    sub_font = _load_banner_font(max(14, min(w // 28, h // 14)))

    tb = draw.textbbox((0, 0), title, font=title_font)
    tw = tb[2] - tb[0]
    th = tb[3] - tb[1]
    ty = (h - th) // 2 - (h // 14 if subtitle.strip() else 0)
    tx = max(margin + 4, (w - tw) // 2)
    draw.text((tx, ty), title, fill=(250, 204, 21), font=title_font)

    if subtitle.strip():
        sb = draw.textbbox((0, 0), subtitle.strip(), font=sub_font)
        sw = sb[2] - sb[0]
        sy = ty + th + max(12, h // 20)
        sx = max(margin + 4, (w - sw) // 2)
        draw.text((sx, sy), subtitle.strip(), fill=(229, 231, 235), font=sub_font)

    return img


def _build_corner_watermark_badge(
    width: int,
    height: int,
    clip_id: str,
) -> Tuple[Image.Image, int, int]:
    """Construye una insignia discreta `[V1]` / `[V2]` para la esquina superior derecha."""
    w = max(64, int(width))
    h = max(64, int(height))
    label = f"[{clip_id}]"
    font = _load_banner_font(max(14, min(w // 32, h // 18)))
    probe = Image.new("RGB", (10, 10), (0, 0, 0))
    pdraw = ImageDraw.Draw(probe)
    tb = pdraw.textbbox((0, 0), label, font=font)
    tw = tb[2] - tb[0]
    th = tb[3] - tb[1]
    pad_x = max(6, w // 120)
    pad_y = max(4, h // 120)
    bw = tw + pad_x * 2
    bh = th + pad_y * 2
    badge = Image.new("RGB", (bw, bh), (17, 24, 39))
    bdraw = ImageDraw.Draw(badge)
    bdraw.rectangle([(0, 0), (bw - 1, bh - 1)], outline=(250, 204, 21), width=2)
    bdraw.text((pad_x - tb[0], pad_y - tb[1]), label, fill=(250, 204, 21), font=font)
    margin = max(6, min(w, h) // 48)
    x = max(0, w - bw - margin)
    y = margin
    return badge, x, y


def _stamp_frame_top_right(img: Image.Image, badge: Image.Image, x: int, y: int) -> Image.Image:
    """Quema la insignia `[Vk]` en la esquina superior derecha sin tocar el reloj de la izquierda."""
    out_img = img.convert("RGB")
    out_img.paste(badge, (x, y))
    return out_img


def _encode_concat_visual_batch_once(
    segments: List[VisualBatchSegmentMap],
    dst_video_path: Path,
    target_width: int = 1280,
    target_fps: float = 1.0,
    separator_sec: float = 1.0,
    include_audio: bool = True,
    crf: str = "30",
    audio_bitrate: int = 32000,
) -> Tuple[Path, List[VisualBatchSegmentMap]]:
    if not segments:
        raise ValueError("Se requiere al menos un segmento para concatenar clips visuales.")

    src_w = 1280
    src_h = 720
    found_video = False
    has_any_audio = False
    for seg in segments:
        with av.open(str(seg.video_path)) as probe:
            v_str = next((s for s in probe.streams if s.type == "video"), None)
            if v_str is not None and not found_video:
                src_w = int(v_str.width or 1280)
                src_h = int(v_str.height or 720)
                found_video = True
            if include_audio and any(s.type == "audio" for s in probe.streams):
                has_any_audio = True
        if found_video and (not include_audio or has_any_audio):
            break

    if not found_video:
        raise ValueError("Ninguno de los videos del lote contiene pista de video.")

    out_w = min(src_w, max(64, int(target_width)))
    out_w = max(2, (out_w // 2) * 2)
    out_h = max(2, (int(round(src_h * out_w / src_w)) // 2) * 2)

    fps_val = max(0.25, float(target_fps))
    fps_frac = Fraction(fps_val).limit_denominator(10)
    real_fps = float(fps_frac)
    tick_tb = Fraction(fps_frac.denominator, fps_frac.numerator)
    sample_interval = 1.0 / real_fps

    dst_video_path.parent.mkdir(parents=True, exist_ok=True)
    audio_rate = 16000
    audio_tb = Fraction(1, audio_rate)

    out_v_pts = 0
    audio_samples_pts = 0

    def emit_audio_silence(out_a_stream: Any, out_container: Any, num_samples: int) -> None:
        nonlocal audio_samples_pts
        remaining = int(num_samples)
        while remaining > 0:
            chunk = min(remaining, 1024)
            sf = av.AudioFrame(format="fltp", layout="mono", samples=chunk)
            sf.sample_rate = audio_rate
            sf.planes[0].update(b"\x00" * (chunk * 4))
            sf.pts = audio_samples_pts
            sf.time_base = audio_tb
            audio_samples_pts += chunk
            for op in out_a_stream.encode(sf):
                out_container.mux(op)
            remaining -= chunk

    with av.open(str(dst_video_path), mode="w") as out:
        out_v = out.add_stream("libx264", rate=fps_frac)
        out_v.width = out_w
        out_v.height = out_h
        out_v.pix_fmt = "yuv420p"
        out_v.time_base = tick_tb
        out_v.codec_context.time_base = tick_tb
        out_v.options = {"preset": "veryfast", "crf": str(crf)}

        out_a = None
        if include_audio and has_any_audio:
            out_a = out.add_stream("aac", rate=audio_rate)
            out_a.layout = "mono"
            out_a.format = "fltp"
            out_a.bit_rate = int(audio_bitrate)
            out_a.time_base = audio_tb

        for seg_idx, seg in enumerate(segments):
            anchor_s = seg.real_orig_start_sec if seg.real_orig_start_sec is not None else seg.orig_start_sec
            anchor_e = seg.real_orig_end_sec if seg.real_orig_end_sec is not None else seg.orig_end_sec
            m1, s1 = divmod(int(round(anchor_s)), 60)
            m2, s2 = divmod(int(round(anchor_e)), 60)
            subtitle = f"{seg.source_segment_id} | {m1:02d}:{s1:02d}-{m2:02d}:{s2:02d}"
            prev_cid = segments[seg_idx - 1].clip_id if seg_idx > 0 else None
            sep_img = _render_clip_separator_image(
                out_w,
                out_h,
                seg.clip_id,
                prev_clip_id=prev_cid,
                subtitle=subtitle,
            )
            badge_img, badge_x, badge_y = _build_corner_watermark_badge(out_w, out_h, seg.clip_id)

            if seg_idx > 0:
                sep_frames = max(1, int(round(max(0.5, float(separator_sec)) * real_fps)))
                for _ in range(sep_frames):
                    vf = av.VideoFrame.from_image(sep_img).reformat(width=out_w, height=out_h, format="yuv420p")
                    vf.pts = out_v_pts
                    vf.time_base = tick_tb
                    vf.pict_type = av.video.frame.PictureType.NONE
                    for op in out_v.encode(vf):
                        out.mux(op)
                    out_v_pts += 1

                if out_a is not None:
                    target_sep_samples = int(round((out_v_pts / real_fps) * audio_rate))
                    if target_sep_samples > audio_samples_pts:
                        emit_audio_silence(out_a, out, target_sep_samples - audio_samples_pts)

            seg.batch_start_sec = round(out_v_pts / real_fps, 3)
            seg_video_frames = 0
            seg_audio_samples = 0
            seg_span = max(0.5, float(seg.orig_end_sec) - float(seg.orig_start_sec))
            max_seg_audio_samples = max(1600, int(round((seg_span + 0.25) * audio_rate)))

            with av.open(str(seg.video_path)) as inp:
                in_v = next((s for s in inp.streams if s.type == "video"), None)
                if in_v is not None:
                    in_v.codec_context.thread_type = "AUTO"
                    in_a = (
                        next((s for s in inp.streams if s.type == "audio"), None)
                        if out_a is not None
                        else None
                    )
                    resampler = (
                        av.AudioResampler(format="fltp", layout="mono", rate=audio_rate)
                        if in_a is not None
                        else None
                    )
                    demux_streams = [in_v] + ([in_a] if in_a is not None else [])
                    seek_sec = max(0.0, float(seg.orig_start_sec) - 2.0)
                    inp.seek(int(seek_sec * 1_000_000), any_frame=False, backward=True)

                    next_sample_t: Optional[float] = None
                    fallback_v_fps = float(in_v.average_rate or 15)
                    v_idx = 0
                    fallback_a_t = seek_sec
                    video_done = False
                    audio_done = in_a is None

                    for pkt in inp.demux(demux_streams):
                        if pkt.dts is None:
                            continue
                        if pkt.stream.index == in_v.index:
                            if video_done:
                                continue
                            for fr in _safe_decode_packet(pkt):
                                t = (
                                    float(fr.pts * in_v.time_base)
                                    if (fr.pts is not None and in_v.time_base)
                                    else (seek_sec + v_idx / fallback_v_fps)
                                )
                                v_idx += 1
                                if t < float(seg.orig_start_sec) - 0.05:
                                    continue
                                if t > float(seg.orig_end_sec) + 0.05:
                                    video_done = True
                                    break
                                if next_sample_t is None or t >= (next_sample_t - 1e-4):
                                    stamped = _stamp_frame_top_right(
                                        fr.to_image().resize((out_w, out_h), Image.Resampling.BILINEAR),
                                        badge_img,
                                        badge_x,
                                        badge_y,
                                    )
                                    rf = av.VideoFrame.from_image(stamped).reformat(
                                        width=out_w, height=out_h, format="yuv420p"
                                    )
                                    rf.pts = out_v_pts
                                    rf.time_base = tick_tb
                                    rf.pict_type = av.video.frame.PictureType.NONE
                                    for op in out_v.encode(rf):
                                        out.mux(op)
                                    out_v_pts += 1
                                    seg_video_frames += 1
                                    next_sample_t = (
                                        t if next_sample_t is None else next_sample_t
                                    ) + sample_interval
                                    if next_sample_t < t:
                                        next_sample_t = t + sample_interval
                        elif resampler is not None and out_a is not None and not audio_done:
                            for fr in _safe_decode_packet(pkt):
                                t = (
                                    float(fr.pts * in_a.time_base)
                                    if (fr.pts is not None and in_a.time_base)
                                    else fallback_a_t
                                )
                                fallback_a_t = t + (fr.samples / float(in_a.rate or audio_rate))
                                if t < float(seg.orig_start_sec) - 0.05:
                                    continue
                                if (
                                    t > float(seg.orig_end_sec) + 0.05
                                    or seg_audio_samples >= max_seg_audio_samples
                                ):
                                    audio_done = True
                                    break
                                for rfr in resampler.resample(fr):
                                    rfr.pts = audio_samples_pts
                                    rfr.time_base = audio_tb
                                    audio_samples_pts += rfr.samples
                                    seg_audio_samples += rfr.samples
                                    for op in out_a.encode(rfr):
                                        out.mux(op)

                        if video_done and audio_done:
                            break

                    if resampler is not None and out_a is not None:
                        for rfr in resampler.resample(None):
                            if seg_audio_samples >= max_seg_audio_samples:
                                break
                            rfr.pts = audio_samples_pts
                            rfr.time_base = audio_tb
                            audio_samples_pts += rfr.samples
                            seg_audio_samples += rfr.samples
                            for op in out_a.encode(rfr):
                                out.mux(op)

            if seg_video_frames == 0:
                vf = av.VideoFrame.from_image(sep_img).reformat(width=out_w, height=out_h, format="yuv420p")
                vf.pts = out_v_pts
                vf.time_base = tick_tb
                vf.pict_type = av.video.frame.PictureType.NONE
                for op in out_v.encode(vf):
                    out.mux(op)
                out_v_pts += 1

            if out_a is not None:
                target_end_samples = int(round((out_v_pts / real_fps) * audio_rate))
                if target_end_samples > audio_samples_pts:
                    emit_audio_silence(out_a, out, target_end_samples - audio_samples_pts)

            seg.batch_end_sec = round(out_v_pts / real_fps, 3)

        for op in out_v.encode(None):
            out.mux(op)
        if out_a is not None:
            for op in out_a.encode(None):
                out.mux(op)

    return dst_video_path, segments


def build_concat_visual_batch(
    segments: List[VisualBatchSegmentMap],
    dst_video_path: str | Path,
    max_size_mb: float = 9.5,
    target_width: int = 1280,
    target_fps: float = 1.0,
    separator_sec: float = 3.0,
    include_audio: bool = True,
) -> Tuple[Path, List[VisualBatchSegmentMap]]:
    """Concatena clips quirúrgicos separados por tarjetas `CLIP V1..Vk` ajustando compresión a `max_size_mb`."""
    dst_p = Path(dst_video_path)
    max_bytes = int(float(max_size_mb) * 1024 * 1024)
    profiles = [
        (min(int(target_width), 1280), float(target_fps), "30", 32000),
        (min(int(target_width), 960), float(target_fps), "31", 24000),
        (min(int(target_width), 768), min(float(target_fps), 0.5), "32", 24000),
    ]
    out_path = dst_p
    mapped = segments
    for w_prof, fps_prof, crf_prof, a_br in profiles:
        out_path, mapped = _encode_concat_visual_batch_once(
            segments=segments,
            dst_video_path=dst_p,
            target_width=w_prof,
            target_fps=fps_prof,
            separator_sec=separator_sec,
            include_audio=include_audio,
            crf=crf_prof,
            audio_bitrate=a_br,
        )
        if out_path.is_file() and out_path.stat().st_size <= max_bytes:
            return out_path, mapped
    return out_path, mapped


def map_visual_batch_event_to_segment(
    clip_id: str,
    batch_sec: float,
    batch_segments: List[VisualBatchSegmentMap],
) -> Optional[VisualBatchSegmentMap]:
    """Traduce `(clip_id, segundo_en_lote)` al `VisualBatchSegmentMap` correspondiente."""
    if not batch_segments:
        return None
    cid = (clip_id or "").strip().upper()
    if cid.startswith("CLIP "):
        cid = cid[5:].strip()
    for seg in batch_segments:
        if seg.clip_id.strip().upper() == cid and cid:
            return seg

    t = max(0.0, float(batch_sec))
    for seg in batch_segments:
        if (seg.batch_start_sec - 0.5) <= t <= (seg.batch_end_sec + 0.5):
            return seg

    nearest: Optional[VisualBatchSegmentMap] = None
    best_dist = float("inf")
    for seg in batch_segments:
        if t < seg.batch_start_sec:
            d = seg.batch_start_sec - t
        elif t > seg.batch_end_sec:
            d = t - seg.batch_end_sec
        else:
            d = 0.0
        if d < best_dist:
            best_dist = d
            nearest = seg
    return nearest


def visual_batch_second_to_orig_second(batch_sec: float, vseg: VisualBatchSegmentMap) -> float:
    """Convierte un segundo reportado en el lote visual al segundo real dentro del archivo original."""
    span = max(0.0, float(vseg.orig_end_sec) - float(vseg.orig_start_sec))
    t = float(batch_sec)
    if (float(vseg.batch_start_sec) - 4.0) <= t <= (float(vseg.batch_end_sec) + 4.0):
        delta = max(0.0, t - float(vseg.batch_start_sec))
    elif 0.0 <= t <= (span + 4.0):
        delta = max(0.0, t)
    else:
        delta = max(0.0, t - float(vseg.batch_start_sec))
    return round(float(vseg.orig_start_sec) + min(delta, span), 2)
