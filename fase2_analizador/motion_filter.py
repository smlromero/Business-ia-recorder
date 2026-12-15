"""Inspección de audio, detección de ventanas con movimiento, recorte sin recodificar y compresión ligera."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import math
from pathlib import Path
import struct
from typing import List, Optional, Tuple

import av
from PIL import Image, ImageChops, ImageStat

from .config import AnalyzerConfig


@dataclass
class AudioReport:
    has_stream: bool
    status: str  # "OK", "MUDO_CAMARA", "SIN_PISTA"
    peak_dbfs: float
    rms_dbfs: float
    max_abs: int
    sample_rate: int


@dataclass
class ActiveWindow:
    start_sec: float
    end_sec: float
    peak_rms: float
    hits: int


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

        for packet in container.demux(a_stream):
            if packet.dts is None:
                continue
            for frame in packet.decode():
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


def group_motion_samples(
    samples: List[Tuple[float, float]],
    duration_sec: float,
    cfg: AnalyzerConfig,
) -> List[ActiveWindow]:
    """Agrupa muestras (tiempo_seg, rms_diferencia) en ventanas activas con padding, fusión y partición."""
    if not samples or duration_sec <= 0.0:
        return []

    max_gap_within_cluster = max(cfg.motion_sample_step_sec * 3.0, 10.0)
    raw_clusters: List[ActiveWindow] = []
    current: Optional[ActiveWindow] = None

    for t, rms in samples:
        if rms < cfg.motion_threshold_rms:
            continue
        if current is None:
            current = ActiveWindow(start_sec=t, end_sec=t, peak_rms=rms, hits=1)
        elif (t - current.end_sec) <= max_gap_within_cluster:
            current.end_sec = t
            current.peak_rms = max(current.peak_rms, rms)
            current.hits += 1
        else:
            raw_clusters.append(current)
            current = ActiveWindow(start_sec=t, end_sec=t, peak_rms=rms, hits=1)

    if current is not None:
        raw_clusters.append(current)

    # Filtrar ruido aislado
    valid: List[ActiveWindow] = []
    for w in raw_clusters:
        if w.hits >= cfg.motion_min_hits or w.peak_rms >= cfg.motion_spike_rms:
            padded_start = max(0.0, w.start_sec - cfg.clip_pad_before_sec)
            padded_end = min(duration_sec, w.end_sec + cfg.clip_pad_after_sec)
            valid.append(
                ActiveWindow(
                    start_sec=padded_start,
                    end_sec=padded_end,
                    peak_rms=round(w.peak_rms, 2),
                    hits=w.hits,
                )
            )

    if not valid:
        return []

    # Fusionar ventanas solapadas o separadas por <= clip_merge_gap_sec
    valid.sort(key=lambda w: w.start_sec)
    merged: List[ActiveWindow] = [valid[0]]
    for w in valid[1:]:
        last = merged[-1]
        if (w.start_sec - last.end_sec) <= cfg.clip_merge_gap_sec:
            last.end_sec = max(last.end_sec, w.end_sec)
            last.peak_rms = max(last.peak_rms, w.peak_rms)
            last.hits += w.hits
        else:
            merged.append(w)

    # Dividir ventanas que excedan clip_max_duration_sec con solape clip_overlap_sec
    final_windows: List[ActiveWindow] = []
    max_dur = float(cfg.clip_max_duration_sec)
    overlap = float(cfg.clip_overlap_sec)
    for w in merged:
        if (w.end_sec - w.start_sec) <= max_dur:
            final_windows.append(w)
            continue
        cursor = w.start_sec
        while cursor < w.end_sec:
            chunk_end = min(w.end_sec, cursor + max_dur)
            final_windows.append(
                ActiveWindow(
                    start_sec=round(cursor, 2),
                    end_sec=round(chunk_end, 2),
                    peak_rms=w.peak_rms,
                    hits=w.hits,
                )
            )
            if chunk_end >= w.end_sec:
                break
            cursor = max(cursor + 1.0, chunk_end - overlap)

    return final_windows


def detect_active_windows(video_path: str | Path, cfg: AnalyzerConfig) -> Tuple[List[ActiveWindow], float]:
    """Escanea keyframes periódicamente y devuelve las ventanas activas y la duración total en segundos."""
    duration_sec = get_video_duration_sec(video_path)
    if duration_sec <= 0.0:
        return [], 0.0

    samples: List[Tuple[float, float]] = []
    step = max(1, int(cfg.motion_sample_step_sec))

    with av.open(str(video_path)) as container:
        video_streams = [s for s in container.streams if s.type == "video"]
        if not video_streams:
            return [], duration_sec
        v_stream = video_streams[0]
        v_stream.codec_context.thread_type = "AUTO"

        prev_small: Optional[Image.Image] = None
        prev_t: Optional[float] = None

        target_sec = 0
        end_limit = max(1, int(math.floor(duration_sec)))
        while target_sec < end_limit:
            container.seek(int(target_sec * 1_000_000), any_frame=False, backward=True)
            for frame in container.decode(v_stream):
                t = float(frame.pts * v_stream.time_base) if frame.pts is not None else float(target_sec)
                if prev_t is not None and t <= prev_t + 0.25:
                    continue
                gray = frame.reformat(width=160, height=90, format="gray")
                small = Image.frombytes("L", (160, 90), bytes(gray.planes[0]))
                if prev_small is not None:
                    diff = ImageChops.difference(small, prev_small)
                    rms = float(ImageStat.Stat(diff).rms[0])
                    samples.append((t, rms))
                prev_small = small
                prev_t = t
                break
            target_sec += step

    windows = group_motion_samples(samples, duration_sec, cfg)
    return windows, duration_sec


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
    target_fps: int = 2,
    include_audio: bool = True,
) -> Path:
    """Compacta clips mayores a `max_size_mb` a 720p @ 2 fps + audio AAC 16 kHz para envío inline."""
    src_p = Path(src_clip_path)
    if src_p.stat().st_size <= int(max_size_mb * 1024 * 1024):
        return src_p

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
            out_v = out.add_stream("libx264", rate=target_fps)
            out_v.width = out_w
            out_v.height = out_h
            out_v.pix_fmt = "yuv420p"
            out_v.time_base = Fraction(1, target_fps)
            out_v.options = {"preset": "veryfast", "crf": "26"}

            out_a = None
            resampler = None
            if in_a is not None:
                out_a = out.add_stream("aac", rate=16000)
                out_a.layout = "mono"
                out_a.format = "fltp"
                out_a.bit_rate = 48000
                out_a.time_base = Fraction(1, 16000)
                resampler = av.AudioResampler(format="fltp", layout="mono", rate=16000)

            sample_interval = 1.0 / float(target_fps)
            next_sample_t: Optional[float] = None
            out_v_pts = 0
            in_v_idx = 0
            fallback_fps = float(in_v.average_rate or 15)
            audio_samples_pts = 0

            for pkt in inp.demux(demux_streams):
                if pkt.dts is None:
                    continue
                if pkt.stream.index == in_v.index:
                    for frame in pkt.decode():
                        t = (
                            float(frame.pts * in_v.time_base)
                            if (frame.pts is not None and in_v.time_base)
                            else (in_v_idx / fallback_fps)
                        )
                        in_v_idx += 1
                        if next_sample_t is None or t >= (next_sample_t - 1e-4):
                            rf = frame.reformat(width=out_w, height=out_h, format="yuv420p")
                            rf.pts = out_v_pts
                            rf.time_base = out_v.time_base
                            rf.pict_type = av.video.frame.PictureType.NONE
                            for out_pkt in out_v.encode(rf):
                                out.mux(out_pkt)
                            out_v_pts += 1
                            next_sample_t = (t if next_sample_t is None else next_sample_t) + sample_interval
                            if next_sample_t < t:
                                next_sample_t = t + sample_interval
                elif out_a is not None and resampler is not None:
                    for frame in pkt.decode():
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
