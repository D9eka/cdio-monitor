"""Очередь живых GPU-задач: загрузка/сжатие видео, скачивание по ссылке и расшифровка Whisper.

Все тяжёлые операции на GPU (AMF-сжатие и whisper.cpp) идут строго по одной через общий GPU_LOCK,
чтобы не делить видеопамять и не ронять драйвер Vulkan. Состояние активных задач хранится в памяти
и отдаётся в GET /api/recordings/{id} и GET /api/sources для живого прогресса на сайте.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
import logging
import mimetypes
from pathlib import Path
import queue
import shutil
import tempfile
import threading

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from monitor.artifacts import recording_info
from monitor.config import Settings
from monitor.models import Artifact, ArtifactEvent, ArtifactVersion, Blob
from monitor.storage import BlobStore
from monitor.transcribe.engine import Transcriber, find_whisper
from monitor.transcribe.media import compress_video, needs_compression, probe_media
from monitor.transcribe.run import mark_transcript, save_transcript, transcribe_one

log = logging.getLogger(__name__)

# Общая блокировка GPU для ручной очереди и фоновой задачи AutoSync
GPU_LOCK = threading.Lock()
MAX_HISTORY = 20


@dataclass
class TaskState:
    folder_id: int
    title: str
    status: str = "queued"  # queued / running / done / failed
    stage: str = "queued"  # queued / downloading / compressing / extracting / transcribing / done / failed
    progress: int | None = None
    language: str = "ru"
    error: str | None = None
    updated_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def as_dict(self) -> dict:
        return {
            "folder_id": self.folder_id,
            "title": self.title,
            "status": self.status,
            "stage": self.stage,
            "progress": self.progress,
            "language": self.language,
            "error": self.error,
            "updated_at": self.updated_at,
        }


class TranscribeQueue:
    """Фоновая очередь для ручной расшифровки, сжатия загруженных файлов и загрузки по ссылке."""

    def __init__(self, engine_factory: Callable[[Settings], Transcriber | None] = find_whisper):
        self.engine_factory = engine_factory
        self._lock = threading.Lock()
        self._states: dict[int, TaskState] = {}
        self._order: list[int] = []
        self._q: queue.Queue[Callable[[], None]] = queue.Queue()
        self._worker: threading.Thread | None = None

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._worker = threading.Thread(target=self._loop, name="monitor-transcribe", daemon=True)
            self._worker.start()

    def _loop(self) -> None:
        while True:
            job = self._q.get()
            try:
                job()
            except Exception:
                log.exception("Неожиданная ошибка в очереди расшифровки")
            finally:
                self._q.task_done()

    def _put_state(self, folder_id: int, title: str, language: str = "ru") -> TaskState:
        with self._lock:
            st = TaskState(folder_id=folder_id, title=title, language=language)
            self._states[folder_id] = st
            self._order = [fid for fid in self._order if fid != folder_id] + [folder_id]
            if len(self._order) > MAX_HISTORY:
                for old in self._order[:-MAX_HISTORY]:
                    if self._states.get(old) and self._states[old].status in ("done", "failed"):
                        self._states.pop(old, None)
                self._order = [fid for fid in self._order if fid in self._states]
            return st

    def _update(self, folder_id: int, **fields) -> None:
        with self._lock:
            st = self._states.get(folder_id)
            if st is None:
                return
            for k, v in fields.items():
                setattr(st, k, v)
            st.updated_at = datetime.now(UTC).isoformat()

    def state(self, folder_id: int) -> dict | None:
        with self._lock:
            st = self._states.get(folder_id)
            return st.as_dict() if st else None

    def active_list(self) -> list[dict]:
        with self._lock:
            return [self._states[fid].as_dict() for fid in reversed(self._order) if fid in self._states]

    def wait_idle(self, timeout: float = 10.0) -> None:
        """Для тестов: дождаться завершения всех поставленных задач."""
        self._q.join()

    def enqueue_transcribe(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        folder_id: int,
        title: str,
        *,
        language: str = "ru",
    ) -> dict:
        with self._lock:
            cur = self._states.get(folder_id)
            if cur is not None and cur.status in ("queued", "running"):
                return cur.as_dict()
        st = self._put_state(folder_id, title, language=language)
        self._ensure_worker()

        def job() -> None:
            self._run_transcribe(session_factory, settings, folder_id, language)

        self._q.put(job)
        return st.as_dict()

    def enqueue_upload(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        folder_id: int,
        tmp_path: Path,
        *,
        filename: str,
        kind: str,
        title: str,
        compress: bool = True,
        transcribe_now: bool = True,
        language: str = "ru",
    ) -> dict:
        st = self._put_state(folder_id, title, language=language)
        self._ensure_worker()

        def job() -> None:
            try:
                self._run_upload(session_factory, settings, folder_id, tmp_path, filename, kind, compress,
                                 transcribe_now, language)
            finally:
                tmp_path.unlink(missing_ok=True)
                # Удаляем временную папку, если создавалась под загрузку
                if tmp_path.parent.name.startswith("upload-"):
                    shutil.rmtree(tmp_path.parent, ignore_errors=True)

        self._q.put(job)
        return st.as_dict()

    def enqueue_url(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        folder_id: int,
        url: str,
        *,
        title: str,
        compress: bool = True,
        transcribe_now: bool = True,
        language: str = "ru",
    ) -> dict:
        st = self._put_state(folder_id, title, language=language)
        self._ensure_worker()

        def job() -> None:
            self._run_url(session_factory, settings, folder_id, url, compress, transcribe_now, language)

        self._q.put(job)
        return st.as_dict()

    # --- исполнители внутри worker-потока ---

    def _run_transcribe(self, session_factory: sessionmaker[Session], settings: Settings, folder_id: int,
                        language: str) -> None:
        engine = self.engine_factory(settings)
        if engine is None:
            self._update(folder_id, status="failed", stage="failed",
                         error="whisper.cpp не найден или нет модели")
            return
        with GPU_LOCK:
            self._update(folder_id, status="running", stage="extracting", progress=None, error=None)

            def on_progress(stage: str, pct: int | None) -> None:
                self._update(folder_id, status="running", stage=stage, progress=pct)

            transcript = transcribe_one(session_factory, settings.blobs_dir, folder_id, engine,
                                        language=language, on_progress=on_progress)
            if transcript.get("status") in ("ok", "empty"):
                self._update(folder_id, status="done", stage="done", progress=100, error=None)
            else:
                self._update(folder_id, status="failed", stage="failed",
                             error=transcript.get("error") or transcript.get("status"))

    def _store_media_child(
        self,
        session: Session,
        settings: Settings,
        folder: Artifact,
        media_path: Path,
        filename: str,
        kind: str,
        compressed: bool = False,
        original_size: int | None = None,
    ) -> Artifact:
        store = BlobStore(settings.blobs_dir)
        size = media_path.stat().st_size
        mime = "video/mp4" if media_path.suffix.lower() == ".mp4" else (
            mimetypes.guess_type(filename)[0] or ("audio/mpeg" if kind == "audio" else "video/mp4")
        )
        sha, target = store.put_file(media_path, move=True)
        blob = session.scalar(select(Blob).where(Blob.sha256 == sha))
        if blob is None:
            blob = Blob(sha256=sha, size=size, mime=mime, storage_path=str(target))
            session.add(blob)
            session.flush()

        child_key = f"{folder.external_key}:media"
        child = session.scalar(select(Artifact).where(Artifact.external_key == child_key))
        info = probe_media(store.path_for(sha))
        child_meta = {"audio": info.has_audio}
        if compressed and original_size:
            child_meta["compressed"] = True
            child_meta["original_size"] = original_size
        if child is None:
            child = Artifact(
                external_key=child_key,
                kind=kind,
                title=filename,
                mime=mime,
                size=size,
                blob_id=blob.id,
                parent_id=folder.id,
                course_id=folder.course_id,
                status="stored",
                meta_json=child_meta,
            )
            session.add(child)
            session.flush()
            session.add(ArtifactEvent(artifact_id=child.id, kind="added", details_json={}))
        else:
            child.title = filename
            child.mime = mime
            child.size = size
            child.blob_id = blob.id
            child.status = "stored"
            child.meta_json = {**(child.meta_json or {}), **child_meta}
        session.add(ArtifactVersion(artifact_id=child.id, blob_id=blob.id, sha256=sha, size=size))
        rec = dict(recording_info(folder) or {})
        if info.duration_s:
            rec["duration_s"] = info.duration_s
        folder.meta_json = {**(folder.meta_json or {}), "recording": rec}
        session.flush()
        return child

    def _run_upload(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        folder_id: int,
        tmp_path: Path,
        filename: str,
        kind: str,
        compress: bool,
        transcribe_now: bool,
        language: str,
    ) -> None:
        try:
            final_path = tmp_path
            final_name = filename
            compressed = False
            original_size = tmp_path.stat().st_size
            info = probe_media(tmp_path)
            if compress and kind == "video" and needs_compression(info):
                with GPU_LOCK:
                    self._update(folder_id, status="running", stage="compressing", progress=0, error=None)
                    out_mp4 = tmp_path.parent / "compressed.mp4"
                    try:
                        compress_video(
                            tmp_path,
                            out_mp4,
                            on_progress=lambda pct: self._update(folder_id, status="running", stage="compressing", progress=pct),
                        )
                        # Берём сжатый файл, если он меньше или исходник был не-MP4
                        mp4_like = "mp4" in info.format_name or "mov" in info.format_name
                        if out_mp4.exists() and (out_mp4.stat().st_size < original_size or not mp4_like):
                            final_path = out_mp4
                            final_name = f"{Path(filename).stem}.mp4"
                            compressed = True
                        else:
                            out_mp4.unlink(missing_ok=True)
                    except Exception as exc:
                        log.warning("Сжатие видео %s не удалось (%s), сохраняю исходник", filename, exc)
                        out_mp4.unlink(missing_ok=True)
            elif kind == "video":
                from monitor.resolvers.video import needs_remux, remux_to_mp4

                if needs_remux(tmp_path):
                    remuxed = remux_to_mp4(tmp_path, tmp_path.parent / "remux.mp4")
                    final_path = remuxed
                    final_name = f"{Path(filename).stem}.mp4"

            with session_factory() as session:
                folder = session.get(Artifact, folder_id)
                if folder is None:
                    return
                self._store_media_child(session, settings, folder, final_path, final_name, kind,
                                        compressed=compressed, original_size=original_size)
                session.commit()

            if transcribe_now:
                self._run_transcribe(session_factory, settings, folder_id, language)
            else:
                self._update(folder_id, status="done", stage="done", progress=100, error=None)
        except Exception as exc:
            log.warning("Обработка загруженного файла %s не удалась: %s", filename, exc)
            with session_factory() as session:
                folder = session.get(Artifact, folder_id)
                if folder is not None:
                    mark_transcript(folder, "failed", f"{type(exc).__name__}: {exc}")
                    session.commit()
            self._update(folder_id, status="failed", stage="failed", error=f"{type(exc).__name__}: {exc}"[:400])

    def _run_url(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        folder_id: int,
        url: str,
        compress: bool,
        transcribe_now: bool,
        language: str,
    ) -> None:
        from monitor.resolvers.video import SOURCE as SUBS_SOURCE
        from monitor.resolvers.video import (
            needs_remux,
            parse_json3,
            parse_vtt,
            pick_subtitles,
            remux_to_mp4,
            ytdlp_download,
            ytdlp_info,
        )

        settings.tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir = Path(tempfile.mkdtemp(prefix="url-video-", dir=settings.tmp_dir))
        try:
            self._update(folder_id, status="running", stage="downloading", progress=None, error=None)
            info = ytdlp_info(url)
            if info.get("_type") == "playlist":
                entries = [e for e in info.get("entries") or [] if e]
                if not entries:
                    raise RuntimeError("По ссылке не найдено видео")
                info = entries[0]

            site = info.get("extractor_key") or info.get("extractor") or "video"
            page = info.get("webpage_url") or url
            with session_factory() as session:
                folder = session.get(Artifact, folder_id)
                if folder is None:
                    return
                if not folder.title or folder.title == url:
                    folder.title = info.get("title") or url
                    self._update(folder_id, title=folder.title)
                meta = dict(folder.meta_json or {})
                rec = dict(meta.get("recording") or {})
                if info.get("duration") and not rec.get("duration_s"):
                    rec["duration_s"] = int(info["duration"])
                meta["recording"] = rec
                meta["external_video"] = {
                    "site": site,
                    "url": page,
                    "uploader": info.get("uploader") or info.get("channel"),
                    "published": None,
                    "description": (info.get("description") or "")[:5000],
                    "language": info.get("language"),
                }
                meta["playback"] = page
                folder.meta_json = meta
                # Если есть субтитры сайта — сохраним их на случай, если видео не скачается
                picked = pick_subtitles(info)
                if picked and not transcribe_now:
                    import httpx

                    sub_url, ext, auto = picked
                    raw = httpx.get(sub_url, timeout=30, follow_redirects=True).text
                    segs = parse_json3(raw) if ext == "json3" else parse_vtt(raw)
                    if segs:
                        save_transcript(session, folder, segs, SUBS_SOURCE, None,
                                        f"субтитры {site} ({'автоматические' if auto else 'авторские'})")
                session.commit()

            max_bytes = max(settings.download_max_mb, 2048) * 1024 * 1024
            downloaded = ytdlp_download(url, tmp_dir, max_bytes)
            final_path = downloaded
            original_size = downloaded.stat().st_size
            compressed = False
            minfo = probe_media(downloaded)
            if compress and minfo.has_video and needs_compression(minfo):
                with GPU_LOCK:
                    self._update(folder_id, status="running", stage="compressing", progress=0)
                    out_mp4 = tmp_dir / "compressed.mp4"
                    try:
                        compress_video(
                            downloaded,
                            out_mp4,
                            on_progress=lambda pct: self._update(folder_id, status="running", stage="compressing", progress=pct),
                        )
                        if out_mp4.exists() and out_mp4.stat().st_size < original_size:
                            final_path = out_mp4
                            compressed = True
                    except Exception as exc:
                        log.warning("Сжатие скачанного видео %s не удалось (%s)", url, exc)
            elif needs_remux(downloaded):
                final_path = remux_to_mp4(downloaded, tmp_dir / "remux.mp4")

            kind = "video" if minfo.has_video else "audio"
            with session_factory() as session:
                folder = session.get(Artifact, folder_id)
                if folder is None:
                    return
                self._store_media_child(session, settings, folder, final_path, f"video{final_path.suffix}", kind,
                                        compressed=compressed, original_size=original_size)
                session.commit()

            if transcribe_now:
                self._run_transcribe(session_factory, settings, folder_id, language)
            else:
                self._update(folder_id, status="done", stage="done", progress=100)
        except Exception as exc:
            log.warning("Загрузка видео по ссылке %s не удалась: %s", url, exc)
            with session_factory() as session:
                folder = session.get(Artifact, folder_id)
                if folder is not None:
                    mark_transcript(folder, "failed", f"{type(exc).__name__}: {exc}")
                    session.commit()
            self._update(folder_id, status="failed", stage="failed", error=f"{type(exc).__name__}: {exc}"[:400])
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
