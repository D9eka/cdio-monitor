"""Движок расшифровки: whisper.cpp на видеокарте (Vulkan), вызывается как программа.

Звук из видео достаётся через PyAV в WAV 16 кГц моно (whisper.cpp читает только его),
результат — JSON с таймкодами (-oj). В тестах движок подменяется фейковым.
"""

import json
import subprocess
import tempfile
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from monitor.config import Settings

SAMPLE_RATE = 16000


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


def extract_audio(media: Path, wav_path: Path) -> float:
    """Первая звуковая дорожка → WAV 16 кГц моно 16 бит. Возвращает длительность в секундах."""
    import av

    frames = 0
    with av.open(str(media)) as container:
        if not container.streams.audio:
            # Проверяем до открытия WAV: иначе wave при закрытии подменит ошибку на «# channels not specified»
            raise TranscribeError("в видео нет звука")
    with av.open(str(media)) as container, wave.open(str(wav_path), "wb") as out:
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

    def transcribe(self, media: Path) -> list[Segment]:
        with tempfile.TemporaryDirectory(prefix="monitor-whisper-") as tmp:
            wav = Path(tmp) / "audio.wav"
            extract_audio(media, wav)
            out = Path(tmp) / "out"
            args = [str(self.cli), "-m", str(self.model), "-l", self.language, "-f", str(wav),
                    "-t", str(self.threads), "-oj", "-of", str(out), "-np"]
            if self.vad_model is not None:
                args += ["--vad", "-vm", str(self.vad_model)]
            done = subprocess.run(args, capture_output=True)
            if done.returncode != 0:
                tail = done.stderr.decode("utf-8", "replace").strip()[-500:]
                raise TranscribeError(tail or f"whisper-cli завершился с кодом {done.returncode}")
            return parse_whisper_json(out.with_suffix(".json").read_text(encoding="utf-8", errors="replace"))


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


def find_whisper(settings: Settings) -> WhisperCpp | None:
    """whisper.cpp из настроек; None — не собран или нет модели."""
    cli, model = settings.whisper_cli, settings.whisper_model
    if not cli.exists() or not model.exists():
        return None
    vad = settings.whisper_vad_model if settings.whisper_vad_model and settings.whisper_vad_model.exists() else None
    return WhisperCpp(cli, model, vad, threads=settings.whisper_threads)


def has_audio(media: Path) -> bool | None:
    """Есть ли в файле звуковая дорожка; None — файл не прочитался (решит сама расшифровка)."""
    import av

    try:
        with av.open(str(media)) as container:
            return bool(container.streams.audio)
    except Exception:
        return None
