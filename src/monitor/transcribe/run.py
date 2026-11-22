"""Расшифровка записей пар: любой документ-запись (artifacts.is_recording) и его видео.

Текст хранится как chunks самой записи с таймкодами: так он сразу в поиске и пойдёт в LLM.
Итог — в meta.recording.transcript: {source, sha, version, model, status, seconds, chunks, took_s, markers}.
Источник расшифровки бывает свой (whisper) или готовый чужой (kontur): сохраняются одинаково.
"""

import inspect
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from monitor.artifacts import recording_info, recording_videos
from monitor.models import Artifact, Blob, Chunk
from monitor.storage import BlobStore
from monitor.transcribe.engine import Segment, Transcriber, has_audio

log = logging.getLogger(__name__)

TRANSCRIBE_VERSION = 1
PARAGRAPH_S = 30.0  # абзац расшифровки — не длиннее этого
PAUSE_S = 2.0  # или до паузы в речи
# Первый проход концепта 6.7: где в речи могло прозвучать задание. Разбирать окно будет LLM (этап 11)
# Слово целиком с начала: «техзадание» — не задание
MARKERS = re.compile(
    r"(?<!\w)(?:задани\w*|домашн\w*|сдать|сдаём|сдаете|сдаёте|к следующей паре|к следующему занятию|дедлайн\w*|эссе"
    r"|пришлите|присылайте|отправьте|до \d{1,2}(?:-?го)? (?:числа|январ|феврал|март|апрел|ма[яй]|июн|июл|август|сентябр|октябр|ноябр|декабр))",
    re.I,
)


@dataclass
class TranscribeStats:
    statuses: dict[str, int] = field(default_factory=dict)
    audio_seconds: float = 0.0
    work_seconds: float = 0.0
    stopped_early: bool = False

    def count(self, status: str) -> None:
        self.statuses[status] = self.statuses.get(status, 0) + 1


# --- текст ---


def paragraphs(segments: list[Segment]) -> list[Segment]:
    """Склеивает фразы в абзацы: до PARAGRAPH_S секунд или до паузы."""
    result: list[Segment] = []
    for s in segments:
        last = result[-1] if result else None
        if last and s.start - last.end < PAUSE_S and s.end - last.start <= PARAGRAPH_S:
            result[-1] = Segment(last.start, s.end, f"{last.text} {s.text}".strip())
        else:
            result.append(Segment(s.start, s.end, s.text.strip()))
    return [p for p in result if p.text]


def find_markers(segments: list[Segment]) -> list[dict]:
    """Моменты, где прозвучали слова-маркеры задания. Подряд идущие в пределах минуты — одна метка."""
    marks: list[dict] = []
    for s in segments:
        m = MARKERS.search(s.text)
        if not m:
            continue
        if marks and s.start - marks[-1]["t"] < 60:
            continue
        marks.append({"t": round(s.start, 1), "word": m.group(0).lower(), "text": s.text[:200]})
    return marks


def save_transcript(session: Session, folder: Artifact, segments: list[Segment], source: str, sha: str | None,
                    model: str | None, took_s: float | None = None, language: str | None = None) -> dict:
    """Заменяет расшифровку записи: chunks с таймкодами и сводка в meta.recording.transcript."""
    session.execute(delete(Chunk).where(Chunk.artifact_id == folder.id))
    paras = paragraphs(segments)
    session.add_all(Chunk(artifact_id=folder.id, position=i, locator={"t": round(p.start, 1), "end": round(p.end, 1)},
                          text=p.text) for i, p in enumerate(paras))
    seconds = round(segments[-1].end) if segments else 0
    transcript = {"source": source, "sha": sha, "version": TRANSCRIBE_VERSION, "model": model,
                  "status": "ok" if paras else "empty", "seconds": seconds,
                  "chunks": len(paras), "took_s": round(took_s) if took_s is not None else None,
                  "markers": find_markers(segments)}
    if language:
        transcript["language"] = language
    _set_transcript(folder, transcript)
    info = recording_info(folder) or {}
    if not info.get("duration_s") and seconds:
        meta = folder.meta_json or {}
        folder.meta_json = {**meta, "recording": {**(meta.get("recording") or {}), "duration_s": seconds}}
    session.flush()
    return transcript


def _clock(sec: float) -> str:
    t = max(0, int(sec))
    h, m, s = t // 3600, t % 3600 // 60, t % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _srt_time(sec: float) -> str:
    ms = max(0, int(round(sec * 1000)))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def format_transcript(segments: list[dict] | list[Segment], fmt: str = "txt", title: str | None = None) -> str:
    """Форматирует расшифровку для скачивания или копирования: txt, plain, srt, md."""
    items: list[tuple[float, float, str]] = []
    for s in segments:
        if isinstance(s, Segment):
            items.append((s.start, s.end, s.text))
        else:
            start = float(s.get("t", s.get("start", 0)) or 0)
            end = float(s.get("end") if s.get("end") is not None else start + 5.0)
            items.append((start, end, str(s.get("text") or "").strip()))
    items = [(a, b, t) for a, b, t in items if t]

    if fmt == "plain":
        return "\n\n".join(t for _, _, t in items)
    if fmt == "srt":
        blocks = []
        for idx, (a, b, t) in enumerate(items, 1):
            end = b if b > a else a + 2.0
            blocks.append(f"{idx}\n{_srt_time(a)} --> {_srt_time(end)}\n{t}")
        return "\n\n".join(blocks)
    if fmt == "md":
        head = [f"# {title}", ""] if title else []
        body = [f"**[{_clock(a)}]** {t}" for a, _, t in items]
        return "\n\n".join(head + body)
    if fmt == "txt":
        return "\n\n".join(f"[{_clock(a)}] {t}" for a, _, t in items)
    raise ValueError(f"Неизвестный формат расшифровки: {fmt}")


def call_engine(
    engine: Transcriber,
    media: Path,
    *,
    language: str | None = None,
    prompt: str | None = None,
    on_progress: Callable[[str, int | None], None] | None = None,
) -> list[Segment]:
    """Вызывает engine.transcribe, передавая только те доп. аргументы, которые движок принимает."""
    params = inspect.signature(engine.transcribe).parameters
    kwargs = {}
    if language is not None and "language" in params:
        kwargs["language"] = language
    if prompt is not None and "prompt" in params:
        kwargs["prompt"] = prompt
    if on_progress is not None and "on_progress" in params:
        kwargs["on_progress"] = on_progress
    return engine.transcribe(media, **kwargs)


def mark_transcript(folder: Artifact, status: str, error: str | None = None, **extra) -> None:
    transcript = {"version": TRANSCRIBE_VERSION, "status": status, **extra}
    if error:
        transcript["error"] = error[:500]
    _set_transcript(folder, transcript)


def _set_transcript(folder: Artifact, transcript: dict) -> None:
    meta = folder.meta_json or {}
    folder.meta_json = {**meta, "recording": {**(meta.get("recording") or {}), "transcript": transcript}}


def transcript_of(folder: Artifact) -> dict:
    return (recording_info(folder) or {}).get("transcript") or {}


# --- очередь ---


def main_video(session: Session, folder: Artifact, store: BlobStore | None = None) -> Artifact | None:
    """Видео со звуком, по которому делается расшифровка (оно же первое в плеере).

    С store проверяется, есть ли в файле звук, и ответ запоминается в meta.audio: у записей BBB
    демонстрация экрана беззвучная, и брать её нельзя.
    """
    for video in recording_videos(session, folder):
        meta = video.meta_json or {}
        if store is not None and "audio" not in meta:
            sha = session.get(Blob, video.blob_id).sha256
            audio = has_audio(store.path_for(sha))
            if audio is not None:
                video.meta_json = {**meta, "audio": audio}
                meta = video.meta_json
        if meta.get("audio") is not False:
            return video
    return None


def pending(session: Session, since: datetime | None = None, external: bool = False) -> list[int]:
    """Записи, которым нужна расшифровка, свежие первыми.

    external=False — записи с готовой расшифровкой у источника (Толк) пропускаются: их импортируют.
    """
    todo = []
    for folder in session.scalars(select(Artifact).where(Artifact.kind == "folder", Artifact.removed_at.is_(None))):
        info = recording_info(folder)
        if info is None:
            continue
        start = info.get("start")
        # Видео по ссылке без даты пары и ручные загрузки: не отфильтровываются по дате пары
        meta = folder.meta_json or {}
        linked_video = "external_video" in meta
        uploaded = "upload" in meta
        if since is not None and not linked_video and not uploaded and (not start or datetime.fromisoformat(start) < since):
            continue
        if not external and meta.get("transcription_url"):
            continue
        done = transcript_of(folder)
        video = main_video(session, folder)
        if (linked_video or uploaded) and video is None:
            continue  # копии ещё нет или загрузка ещё сжимается
        sha = session.get(Blob, video.blob_id).sha256 if video else None
        fresh = done.get("version") == TRANSCRIBE_VERSION and done.get("sha") == sha and done.get("status") != "failed"
        if done.get("source") == "kontur" or fresh:
            continue
        todo.append((start or "", folder.id))
    return [fid for _, fid in sorted(todo, reverse=True)]


def transcribe_one(
    session_factory: sessionmaker[Session],
    blobs_dir: Path,
    folder_id: int,
    engine: Transcriber,
    *,
    language: str | None = None,
    prompt: str | None = None,
    on_progress: Callable[[str, int | None], None] | None = None,
) -> dict:
    """Расшифровывает одну конкретную запись: без открытой транзакции во время работы GPU."""
    store = BlobStore(blobs_dir)
    with session_factory() as session:
        folder = session.get(Artifact, folder_id)
        if folder is None:
            raise LookupError(f"Записи #{folder_id} нет")
        video = main_video(session, folder, store)
        if video is None:
            mark_transcript(folder, "no_video")
            session.commit()
            return transcript_of(folder)
        sha = session.get(Blob, video.blob_id).sha256
        started = time.monotonic()
        try:
            # Сама расшифровка идёт без открытой транзакции: на час записи — минуты работы
            session.commit()
            segments = call_engine(engine, store.path_for(sha), language=language, prompt=prompt, on_progress=on_progress)
            took = time.monotonic() - started
            transcript = save_transcript(session, folder, segments, "whisper", sha, engine.name, took, language=language)
            session.commit()
            return transcript
        except Exception as exc:
            session.rollback()
            log.warning("Не удалось расшифровать %s: %s", folder.title, exc)
            folder = session.get(Artifact, folder_id)
            mark_transcript(folder, "failed", f"{type(exc).__name__}: {exc}", sha=sha)
            session.commit()
            return transcript_of(folder)


def transcribe_pending(
    session_factory: sessionmaker[Session],
    blobs_dir,
    engine: Transcriber,
    limit: int | None = None,
    since: datetime | None = None,
    external: bool = False,
    progress: Callable[[Artifact, dict], None] | None = None,
) -> TranscribeStats:
    stats = TranscribeStats()
    with session_factory() as session:
        todo = pending(session, since, external)
    for i, folder_id in enumerate(todo):
        if limit is not None and i >= limit:
            stats.stopped_early = True
            break
        transcript = transcribe_one(session_factory, blobs_dir, folder_id, engine)
        status = transcript.get("status", "failed")
        stats.count(status)
        if status in ("ok", "empty"):
            stats.audio_seconds += transcript.get("seconds") or 0
            stats.work_seconds += transcript.get("took_s") or 0
        if progress:
            with session_factory() as session:
                folder = session.get(Artifact, folder_id)
                progress(folder, transcript)
    return stats
