"""Движки расшифровки: faster-whisper на CUDA (NVIDIA, батчевый инференс) и whisper.cpp (Vulkan/CUDA).

Звук из видео достаётся через PyAV в WAV 16 кГц моно (ffmpeg отдельно не нужен).
В тестах движок подменяется фейковым (протокол Transcriber).
"""

import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from monitor.config import Settings

log = logging.getLogger(__name__)

SAMPLE_RATE = 16000
LANGUAGES = ("ru", "auto", "en")
_PROGRESS_RE = re.compile(r"progress\s*=\s*(\d+)%")
_DLL_HANDLES: list[Any] = []
_DLL_REGISTERED = False
_MODEL_LOCK = threading.Lock()
_CT2_CACHE: dict[tuple[str, str, str, str], tuple[Any, Any]] = {}


@dataclass
class Segment:
    start: float  # секунды от начала записи
    end: float
    text: str


class Transcriber(Protocol):
    name: str

    def transcribe(self, media: Path) -> list[Segment]: ...


class TranscribeError(Exception):
    pass


def extract_audio_array(media: Path):
    """Первая звуковая дорожка → 1D float32 numpy-массив (16 кГц моно, [-1..1]) и длительность в секундах."""
    import av
    import numpy as np

    chunks: list[np.ndarray] = []
    frames = 0
    with av.open(str(media)) as container:
        if not container.streams.audio:
            raise TranscribeError("в видео нет звука")
        resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
        for frame in container.decode(container.streams.audio[0]):
            for chunk in resampler.resample(frame):
                arr = chunk.to_ndarray().reshape(-1)
                chunks.append(arr.copy())
                frames += chunk.samples
        for chunk in resampler.resample(None):
            arr = chunk.to_ndarray().reshape(-1)
            chunks.append(arr.copy())
            frames += chunk.samples
    if not chunks:
        return np.zeros(0, dtype=np.float32), 0.0
    pcm = np.concatenate(chunks).astype(np.float32) / 32768.0
    return pcm, frames / SAMPLE_RATE


def extract_audio(media: Path, wav_path: Path) -> float:
    """Первая звуковая дорожка → WAV 16 кГц моно 16 бит. Возвращает длительность в секундах."""
    import av

    frames = 0
    with av.open(str(media)) as container:
        if not container.streams.audio:
            # Проверяем до открытия WAV: иначе wave при закрытии подменит ошибку на «# channels not specified»
            raise TranscribeError("в видео нет звука")
        with wave.open(str(wav_path), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(SAMPLE_RATE)
            resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
            for frame in container.decode(container.streams.audio[0]):
                for chunk in resampler.resample(frame):
                    data = chunk.to_ndarray().tobytes()
                    out.writeframes(data)
                    frames += chunk.samples
            for chunk in resampler.resample(None):  # хвост ресемплера
                out.writeframes(chunk.to_ndarray().tobytes())
                frames += chunk.samples
    return frames / SAMPLE_RATE


@dataclass
class WhisperCpp:
    cli: Path
    model: Path
    vad_model: Path | None = None
    language: str = "ru"
    threads: int = 4

    @property
    def name(self) -> str:
        return f"whisper.cpp {self.model.stem.removeprefix('ggml-')}"

    def transcribe(
        self,
        media: Path,
        *,
        language: str | None = None,
        prompt: str | None = None,
        on_progress: Callable[[str, int | None], None] | None = None,
    ) -> list[Segment]:
        lang = language or self.language
        with tempfile.TemporaryDirectory(prefix="monitor-whisper-") as tmp:
            if on_progress:
                on_progress("extracting", None)
            wav = Path(tmp) / "audio.wav"
            extract_audio(media, wav)
            out = Path(tmp) / "out"
            args = [str(self.cli), "-m", str(self.model), "-l", lang, "-f", str(wav),
                    "-t", str(self.threads), "-oj", "-of", str(out)]
            if prompt:
                args += ["--prompt", prompt]
            if self.vad_model is not None:
                args += ["--vad", "-vm", str(self.vad_model)]
            if on_progress is None:
                args.append("-np")
                done = subprocess.run(args, capture_output=True)
                if done.returncode != 0:
                    tail = done.stderr.decode("utf-8", "replace").strip()[-500:]
                    raise TranscribeError(tail or f"whisper-cli завершился с кодом {done.returncode}")
            else:
                args.append("-pp")
                on_progress("transcribing", 0)
                stderr_tail: list[str] = []
                proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                        encoding="utf-8", errors="replace")
                assert proc.stderr is not None
                for line in proc.stderr:
                    stderr_tail.append(line)
                    if len(stderr_tail) > 40:
                        stderr_tail.pop(0)
                    pct = parse_progress(line)
                    if pct is not None:
                        on_progress("transcribing", pct)
                code = proc.wait()
                if code != 0:
                    tail = "".join(stderr_tail).strip()[-500:]
                    raise TranscribeError(tail or f"whisper-cli завершился с кодом {code}")
                on_progress("transcribing", 100)
            return parse_whisper_json(out.with_suffix(".json").read_text(encoding="utf-8", errors="replace"))


def parse_progress(line: str) -> int | None:
    """Извлекает процент из строки вывода whisper-cli -pp (progress = 42%)."""
    m = _PROGRESS_RE.search(line)
    return min(100, int(m.group(1))) if m else None


def parse_whisper_json(raw: str) -> list[Segment]:
    """Вывод whisper-cli -oj: {"transcription": [{"offsets": {"from": мс, "to": мс}, "text": "..."}]}."""
    data = json.loads(raw)
    segments = []
    for s in data.get("transcription") or []:
        text = (s.get("text") or "").strip()
        offsets = s.get("offsets") or {}
        if text:
            segments.append(Segment(offsets.get("from", 0) / 1000, offsets.get("to", 0) / 1000, text))
    return segments


def _register_cuda_dlls() -> None:
    """Добавляет папки с cublas/cudnn/nvrtc из pip-пакетов nvidia-* в поиск DLL на Windows."""
    global _DLL_REGISTERED
    if _DLL_REGISTERED or sys.platform != "win32" or not hasattr(os, "add_dll_directory"):
        return
    _DLL_REGISTERED = True
    for pkg in ("cublas", "cudnn", "cuda_nvrtc"):
        for sub in ("bin", "lib"):
            try:
                mod = __import__(f"nvidia.{pkg}.{sub}", fromlist=["__path__"])
                for p in getattr(mod, "__path__", []):
                    if Path(p).is_dir():
                        _DLL_HANDLES.append(os.add_dll_directory(p))
                        os.environ["PATH"] = f"{p};{os.environ.get('PATH', '')}"
            except Exception:
                continue


def cuda_available() -> bool:
    """Доступна ли CUDA в CTranslate2 (быстрая проверка без загрузки модели)."""
    _register_cuda_dlls()
    try:
        import ctranslate2
        import faster_whisper  # noqa: F401

        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False


@dataclass
class FasterWhisper:
    """Расшифровка через faster-whisper (CTranslate2 CUDA, BatchedInferencePipeline + Silero VAD)."""

    model_id: str
    cache_dir: Path
    device: str = "cuda"
    compute_type: str = "int8_float16"
    batch_size: int = 16
    beam_size: int = 1
    language: str = "ru"

    @property
    def name(self) -> str:
        short = self.model_id.rsplit("/", 1)[-1].removeprefix("faster-whisper-")
        return f"faster-whisper {short} ({self.device})"

    def _pipeline(self):
        _register_cuda_dlls()
        key = (self.model_id, str(self.cache_dir), self.device, self.compute_type)
        with _MODEL_LOCK:
            cached = _CT2_CACHE.get(key)
            if cached is not None:
                return cached
            from faster_whisper import BatchedInferencePipeline, WhisperModel

            self.cache_dir.mkdir(parents=True, exist_ok=True)
            local_dir = self.cache_dir / self.model_id
            source = str(local_dir) if (local_dir / "model.bin").is_file() else self.model_id
            model = WhisperModel(
                source,
                device=self.device,
                compute_type=self.compute_type,
                download_root=str(self.cache_dir),
            )
            pipe = BatchedInferencePipeline(model=model)
            _CT2_CACHE[key] = (model, pipe)
            return model, pipe

    def transcribe(
        self,
        media: Path,
        *,
        language: str | None = None,
        prompt: str | None = None,
        on_progress: Callable[[str, int | None], None] | None = None,
    ) -> list[Segment]:
        lang = language or self.language
        lang_arg = None if lang == "auto" else lang
        if on_progress:
            on_progress("extracting", None)
        audio, duration = extract_audio_array(media)
        if audio.size == 0:
            return []
        if on_progress:
            on_progress("transcribing", 0)
        _, pipe = self._pipeline()
        kwargs: dict[str, Any] = {
            "language": lang_arg,
            "batch_size": max(1, self.batch_size),
            "vad_filter": True,
            "beam_size": max(1, self.beam_size),
        }
        if prompt:
            kwargs["initial_prompt"] = prompt
        raw_segments, info = pipe.transcribe(audio, **kwargs)
        total = float(getattr(info, "duration", 0) or duration or 0)
        segments: list[Segment] = []
        last_pct = 0
        for s in raw_segments:
            text = (s.text or "").strip()
            if text:
                segments.append(Segment(float(s.start), float(s.end), text))
            if on_progress and total > 0:
                pct = min(99, max(0, int(float(s.end) / total * 100)))
                if pct > last_pct:
                    last_pct = pct
                    on_progress("transcribing", pct)
        if on_progress:
            on_progress("transcribing", 100)
        return segments


def _find_whisper_cpp(settings: Settings) -> WhisperCpp | None:
    cli, model = settings.whisper_cli, settings.whisper_model
    if not cli.exists() or not model.exists():
        return None
    vad = settings.whisper_vad_model if settings.whisper_vad_model and settings.whisper_vad_model.exists() else None
    return WhisperCpp(cli, model, vad, threads=settings.whisper_threads)


def _find_faster_whisper(settings: Settings) -> FasterWhisper | None:
    _register_cuda_dlls()
    try:
        import faster_whisper  # noqa: F401
    except Exception:
        return None
    if settings.whisper_device == "cuda" and not cuda_available():
        return None
    return FasterWhisper(
        model_id=settings.whisper_ct2_model,
        cache_dir=settings.data_dir / "whisper" / "ct2",
        device=settings.whisper_device,
        compute_type=settings.whisper_compute_type,
        batch_size=settings.whisper_batch_size,
        beam_size=settings.whisper_beam_size,
    )


def find_whisper(settings: Settings) -> Transcriber | None:
    """Движок расшифровки из настроек: auto выбирает faster-whisper (CUDA), иначе whisper.cpp."""
    if settings.whisper_backend == "whisper_cpp":
        return _find_whisper_cpp(settings)
    if settings.whisper_backend == "faster_whisper":
        return _find_faster_whisper(settings)
    return _find_faster_whisper(settings) or _find_whisper_cpp(settings)


def has_audio(media: Path) -> bool | None:
    """Есть ли в файле звуковая дорожка; None — файл не прочитался (решит сама расшифровка)."""
    import av

    try:
        with av.open(str(media)) as container:
            return bool(container.streams.audio)
    except Exception:
        return None
