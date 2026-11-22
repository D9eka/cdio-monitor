"""Анализ и сжатие медиафайлов через встроенный PyAV (внешний ffmpeg не нужен).

Сжатие перекодирует тяжёлые видео в компактный MP4 720p (H.264 + AAC + faststart для быстрой
перемотки в браузере). Пробует аппаратный энкодер AMD (h264_amf), при отсутствии откатывается
на libx264. Уже компактные MP4 не пережимаются.
"""

from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
import logging
from pathlib import Path

log = logging.getLogger(__name__)

MAX_HEIGHT = 720
MAX_BITRATE_KBPS = 1600
MAX_FPS = 30


@dataclass
class MediaInfo:
    duration_s: int | None
    has_audio: bool
    has_video: bool
    width: int | None = None
    height: int | None = None
    video_codec: str | None = None
    bitrate_kbps: int | None = None
    format_name: str = ""


def probe_media(path: Path) -> MediaInfo:
    """Читает параметры видео/аудио за одно открытие контейнера."""
    import av

    with av.open(str(path)) as container:
        duration_s: int | None = None
        if container.duration is not None and container.duration > 0:
            duration_s = max(1, round(container.duration / av.time_base))
        vstream = container.streams.video[0] if container.streams.video else None
        astream = container.streams.audio[0] if container.streams.audio else None
        if duration_s is None:
            for st in (vstream, astream):
                if st is not None and st.duration and st.time_base:
                    duration_s = max(1, round(float(st.duration * st.time_base)))
                    break
        bitrate_kbps: int | None = None
        if container.bit_rate and container.bit_rate > 0:
            bitrate_kbps = int(container.bit_rate // 1000)
        elif duration_s and path.exists():
            bitrate_kbps = int(path.stat().st_size * 8 // (duration_s * 1000))
        return MediaInfo(
            duration_s=duration_s,
            has_audio=astream is not None,
            has_video=vstream is not None,
            width=vstream.codec_context.width if vstream is not None else None,
            height=vstream.codec_context.height if vstream is not None else None,
            video_codec=vstream.codec_context.name if vstream is not None else None,
            bitrate_kbps=bitrate_kbps,
            format_name=container.format.name or "",
        )


def needs_compression(info: MediaInfo, max_height: int = MAX_HEIGHT, max_bitrate_kbps: int = MAX_BITRATE_KBPS) -> bool:
    """Нужно ли сжимать/перекодировать видео: пропускаем аудиофайлы и уже компактные MP4 H.264."""
    if not info.has_video:
        return False
    mp4_like = "mp4" in info.format_name or "mov" in info.format_name
    if not mp4_like or info.video_codec != "h264":
        return True
    if info.height and info.height > max_height:
        return True
    if info.bitrate_kbps and info.bitrate_kbps > max_bitrate_kbps:
        return True
    return False


def _target_size(width: int, height: int, max_height: int) -> tuple[int, int]:
    if height <= max_height:
        w, h = width, height
    else:
        scale = max_height / height
        w, h = int(round(width * scale)), max_height
    # Кодеки H.264 (yuv420p) требуют чётные ширину и высоту
    return max(2, w - (w % 2)), max(2, h - (h % 2))


def _open_video_stream(out, width: int, height: int, fps: Fraction, encoder: str):
    stream = out.add_stream(encoder, rate=fps)
    stream.width = width
    stream.height = height
    stream.pix_fmt = "yuv420p"
    stream.time_base = Fraction(1, 1000)
    stream.codec_context.time_base = Fraction(1, 1000)
    if encoder == "h264_nvenc":
        stream.bit_rate = 0
        stream.options = {"preset": "p4", "rc": "vbr", "cq": "26"}
    elif encoder == "h264_amf":
        stream.options = {"rc": "cqp", "qp_i": "26", "qp_p": "28", "quality": "balanced"}
    elif encoder == "h264_mf":
        stream.bit_rate = 1_200_000
    else:
        stream.options = {"crf": "26", "preset": "faster"}
    stream.codec_context.open()
    return stream


def _clean_fps(in_v) -> Fraction:
    raw = in_v.average_rate or in_v.guessed_rate or Fraction(25, 1)
    val = float(raw) if raw and raw > 0 else 25.0
    val = min(max(val, 1.0), float(MAX_FPS))
    # Округляем странные дроби вроде 1079664259/43185714, иначе MP4-муксер падает с EINVAL
    return Fraction(round(val * 100), 100).limit_denominator(1000)


def _transcode_with(src: Path, dst: Path, encoder: str, max_height: int,
                    on_progress: Callable[[int], None] | None) -> Path:
    import av

    with av.open(str(src)) as inp:
        in_v = inp.streams.video[0]
        in_a = inp.streams.audio[0] if inp.streams.audio else None
        duration_s = (inp.duration / av.time_base) if (inp.duration and inp.duration > 0) else 0.0
        width, height = _target_size(in_v.codec_context.width, in_v.codec_context.height, max_height)
        fps = _clean_fps(in_v)

        with av.open(str(dst), "w", format="mp4", options={"movflags": "+faststart"}) as out:
            out_v = _open_video_stream(out, width, height, fps, encoder)
            out_a = None
            resampler = None
            if in_a is not None:
                sr = in_a.codec_context.sample_rate or 44100
                channels = in_a.codec_context.channels or 1
                layout = "stereo" if channels >= 2 else "mono"
                out_a = out.add_stream("aac", rate=sr)
                out_a.bit_rate = 128000 if layout == "stereo" else 96000
                out_a.layout = layout
                resampler = av.AudioResampler(format="fltp", layout=layout, rate=sr)

            first_v_ms: int | None = None
            last_v_pts = -1
            last_pct = -1
            step_ms = max(1, int(round(1000 / float(fps))))
            streams = [s for s in (in_v, in_a) if s is not None]
            for packet in inp.demux(*streams):
                if packet.dts is None:
                    continue
                if packet.stream == in_v:
                    for frame in packet.decode():
                        if frame.pts is not None and in_v.time_base:
                            raw_ms = int(round(float(frame.pts * in_v.time_base) * 1000))
                            if first_v_ms is None:
                                first_v_ms = raw_ms
                            pts_ms = raw_ms - first_v_ms
                        else:
                            pts_ms = last_v_pts + step_ms
                        if pts_ms <= last_v_pts:
                            pts_ms = last_v_pts + 1
                        last_v_pts = pts_ms
                        vf = frame.reformat(width=width, height=height, format="yuv420p")
                        vf.pts = pts_ms
                        vf.time_base = Fraction(1, 1000)
                        for out_pkt in out_v.encode(vf):
                            out.mux(out_pkt)
                        if on_progress and duration_s > 0:
                            pct = min(99, max(0, int(pts_ms / 10 / duration_s)))
                            if pct != last_pct:
                                last_pct = pct
                                on_progress(pct)
                elif packet.stream == in_a and out_a is not None and resampler is not None:
                    for frame in packet.decode():
                        for chunk in resampler.resample(frame):
                            chunk.pts = None
                            for out_pkt in out_a.encode(chunk):
                                out.mux(out_pkt)

            for out_pkt in out_v.encode(None):
                out.mux(out_pkt)
            if out_a is not None and resampler is not None:
                for chunk in resampler.resample(None):
                    chunk.pts = None
                    for out_pkt in out_a.encode(chunk):
                        out.mux(out_pkt)
                for out_pkt in out_a.encode(None):
                    out.mux(out_pkt)
    if on_progress:
        on_progress(100)
    return dst


def compress_video(
    src: Path,
    dst: Path,
    *,
    max_height: int = MAX_HEIGHT,
    on_progress: Callable[[int], None] | None = None,
    encoders: tuple[str, ...] = ("h264_nvenc", "h264_amf", "h264_mf", "libx264"),
) -> Path:
    """Перекодирует видео в MP4 720p. Пробует аппаратный энкодер, затем libx264."""
    last_exc: Exception | None = None
    for encoder in encoders:
        try:
            dst.unlink(missing_ok=True)
            return _transcode_with(src, dst, encoder, max_height, on_progress)
        except Exception as exc:
            log.info("Энкодер %s не подошёл (%s), пробую следующий", encoder, exc)
            last_exc = exc
            dst.unlink(missing_ok=True)
    raise RuntimeError(f"Не удалось сжать видео: {last_exc}") from last_exc
