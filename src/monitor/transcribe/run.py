"""Расшифровка записей пар: любой документ-запись (artifacts.is_recording) и его видео.

Текст хранится как chunks самой записи с таймкодами: так он сразу в поиске и пойдёт в LLM.
Итог — в meta.recording.transcript: {source, sha, version, model, status, seconds, chunks, took_s, markers}.
Источник расшифровки бывает свой (whisper) или готовый чужой (kontur): сохраняются одинаково.
"""

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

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
                    model: str | None, took_s: float | None = None) -> dict:
    """Заменяет расшифровку записи: chunks с таймкодами и сводка в meta.recording.transcript."""
    session.execute(delete(Chunk).where(Chunk.artifact_id == folder.id))
    paras = paragraphs(segments)
    session.add_all(Chunk(artifact_id=folder.id, position=i, locator={"t": round(p.start, 1), "end": round(p.end, 1)},
                          text=p.text) for i, p in enumerate(paras))
    transcript = {"source": source, "sha": sha, "version": TRANSCRIBE_VERSION, "model": model,
                  "status": "ok" if paras else "empty", "seconds": round(segments[-1].end) if segments else 0,
                  "chunks": len(paras), "took_s": round(took_s) if took_s is not None else None,
                  "markers": find_markers(segments)}
    _set_transcript(folder, transcript)
    session.flush()
    return transcript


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
        # Видео по ссылке без даты пары: его расшифровываем, когда скачана копия (по просьбе), а не по свежести
        linked_video = "external_video" in (folder.meta_json or {})
        if since is not None and not linked_video and (not start or datetime.fromisoformat(start) < since):
            continue
        if not external and (folder.meta_json or {}).get("transcription_url"):
            continue
        done = transcript_of(folder)
        video = main_video(session, folder)
        if linked_video and video is None:
            continue  # копии ещё нет; субтитры сайта уже лежат как временная расшифровка
        sha = session.get(Blob, video.blob_id).sha256 if video else None
        fresh = done.get("version") == TRANSCRIBE_VERSION and done.get("sha") == sha and done.get("status") != "failed"
        if done.get("source") == "kontur" or fresh:
            continue
        todo.append((start or "", folder.id))
    return [fid for _, fid in sorted(todo, reverse=True)]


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
    store = BlobStore(blobs_dir)
    with session_factory() as session:
        todo = pending(session, since, external)
    for i, folder_id in enumerate(todo):
        if limit is not None and i >= limit:
            stats.stopped_early = True
            break
        with session_factory() as session:
            folder = session.get(Artifact, folder_id)
            video = main_video(session, folder, store)
            if video is None:
                mark_transcript(folder, "no_video")
                session.commit()
                stats.count("no_video")
                continue
            sha = session.get(Blob, video.blob_id).sha256
            started = time.monotonic()
            try:
                # Сама расшифровка идёт без открытой транзакции: на час записи — минуты работы
                session.commit()
                segments = engine.transcribe(store.path_for(sha))
                took = time.monotonic() - started
                transcript = save_transcript(session, folder, segments, "whisper", sha, engine.name, took)
                session.commit()
                stats.count(transcript["status"])
                stats.audio_seconds += transcript["seconds"]
                stats.work_seconds += took
            except Exception as exc:  # одна битая запись не останавливает остальные
                session.rollback()
                log.warning("Не удалось расшифровать %s: %s", folder.title, exc)
                folder = session.get(Artifact, folder_id)
                mark_transcript(folder, "failed", f"{type(exc).__name__}: {exc}", sha=sha)
                session.commit()
                transcript = transcript_of(folder)
                stats.count("failed")
            if progress:
                progress(folder, transcript)
    return stats
