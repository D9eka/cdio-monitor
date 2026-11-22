"""Загрузка видео/аудио, запуск расшифровки, экспорт текста и конспект «Кратко»."""

from datetime import UTC, datetime
from pathlib import Path
import shutil
from typing import Literal
from urllib.parse import quote
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from monitor.api.deps import get_session, require_steward, settings as get_settings
from monitor.artifacts import VIDEO_CATEGORIES, is_recording, recording_info, recording_videos
from monitor.config import Settings
from monitor.llm import Llm, LlmError, NoLlm, configured as llm_configured
from monitor.models import Artifact, ArtifactEvent, Chunk, Course, Event, utcnow
from monitor.processing.summary import summarize_recording
from monitor.transcribe.engine import LANGUAGES
from monitor.transcribe.media import probe_media
from monitor.transcribe.queue import TranscribeQueue
from monitor.transcribe.run import format_transcript, transcript_of

router = APIRouter(prefix="/api")
STEWARD = [Depends(require_steward)]
CHUNK = 1024 * 1024

# Общая очередь GPU-задач; в тестах может подменяться через app.state.transcribe_queue
QUEUE = TranscribeQueue()


def get_queue(request: Request | None = None) -> TranscribeQueue:
    if request is not None:
        custom = getattr(request.app.state, "transcribe_queue", None)
        if custom is not None:
            return custom
    return QUEUE


def _factory_for(session: Session) -> sessionmaker[Session]:
    return sessionmaker(bind=session.get_bind(), expire_on_commit=False)


def _safe_filename(name: str | None) -> str:
    base = Path((name or "video.mp4").replace("\\", "/")).name.strip()
    return base or "video.mp4"


def _resolve_event_and_course(session: Session, course_id: int | None, event_id: int | None) -> tuple[int | None, datetime | None]:
    start: datetime | None = None
    if event_id is not None:
        ev = session.get(Event, event_id)
        if ev is None:
            raise HTTPException(400, "Выбранной пары нет")
        start = ev.starts_at
        if course_id is None:
            course_id = ev.course_id
    if course_id is not None and session.get(Course, course_id) is None:
        raise HTTPException(400, "Выбранного курса нет")
    return course_id, start


@router.post("/recordings/upload", dependencies=STEWARD)
async def upload_recording(
    request: Request,
    file: UploadFile = File(...),
    title: str | None = Form(None),
    course_id: int | None = Form(None),
    event_id: int | None = Form(None),
    category: str = Form("pair"),
    language: str = Form("ru"),
    compress: bool = Form(True),
    transcribe_now: bool = Form(True),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Потоковая загрузка локального видео или аудио с опциональным сжатием и немедленной расшифровкой."""
    if category not in VIDEO_CATEGORIES:
        raise HTTPException(400, f"Неизвестная категория: {category}")
    if language not in LANGUAGES:
        raise HTTPException(400, f"Неизвестный язык: {language}")
    course_id, start = _resolve_event_and_course(session, course_id, event_id)

    raw_name = _safe_filename(file.filename)
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = settings.tmp_dir / f"upload-{uuid.uuid4().hex}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = tmp_dir / raw_name
    try:
        with tmp_path.open("wb") as out:
            while block := await file.read(CHUNK):
                out.write(block)
        size = tmp_path.stat().st_size
        if size == 0:
            raise HTTPException(400, "Файл пустой")
        try:
            info = probe_media(tmp_path)
        except Exception as exc:
            raise HTTPException(400, f"Не удалось открыть медиафайл: {exc}") from exc
        if not info.has_audio:
            raise HTTPException(400, "В файле нет звуковой дорожки")
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    now = datetime.now(UTC)
    clean_title = (title or "").strip() or Path(raw_name).stem
    uid = uuid.uuid4().hex
    rec_meta: dict = {
        "start": start.isoformat() if start else None,
        "end": None,
        "duration_s": info.duration_s,
        "category": category,
    }
    if event_id is not None:
        rec_meta["event_id"] = event_id
    folder = Artifact(
        external_key=f"upload:{uid}",
        kind="folder",
        title=clean_title,
        course_id=course_id,
        status="stored",
        modified_at=start or now,
        meta_json={
            "recording": rec_meta,
            "upload": {
                "filename": raw_name,
                "uploaded_at": now.isoformat(),
                "language": language,
                "size": size,
            },
        },
    )
    session.add(folder)
    session.flush()
    session.add(ArtifactEvent(artifact_id=folder.id, kind="added", details_json={"upload": True}))
    session.commit()

    kind = "video" if info.has_video else "audio"
    state = get_queue(request).enqueue_upload(
        _factory_for(session),
        settings,
        folder.id,
        tmp_path,
        filename=raw_name,
        kind=kind,
        title=clean_title,
        compress=compress,
        transcribe_now=transcribe_now,
        language=language,
    )
    return {"id": folder.id, "title": folder.title, "transcribing": state}


class UrlRecordingBody(BaseModel):
    url: str
    title: str | None = None
    course_id: int | None = None
    event_id: int | None = None
    category: Literal["pair", "material", "consultation", "other"] = "material"
    language: Literal["ru", "auto", "en"] = "ru"
    compress: bool = True
    transcribe_now: bool = True


@router.post("/recordings/from-url", dependencies=STEWARD)
def add_recording_from_url(
    body: UrlRecordingBody,
    request: Request,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Добавить видео по прямой ссылке (YouTube, RuTube, VK и др.): скачать, сжать и расшифровать."""
    url = body.url.strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "Ссылка должна начинаться с http:// или https://")
    course_id, start = _resolve_event_and_course(session, body.course_id, body.event_id)

    now = datetime.now(UTC)
    clean_title = (body.title or "").strip() or url
    uid = uuid.uuid4().hex
    rec_meta: dict = {
        "start": start.isoformat() if start else None,
        "end": None,
        "duration_s": None,
        "category": body.category,
    }
    if body.event_id is not None:
        rec_meta["event_id"] = body.event_id
    folder = Artifact(
        external_key=f"upload-url:{uid}",
        kind="folder",
        title=clean_title,
        course_id=course_id,
        status="stored",
        modified_at=start or now,
        meta_json={
            "recording": rec_meta,
            "playback": url,
            "upload": {
                "url": url,
                "uploaded_at": now.isoformat(),
                "language": body.language,
            },
        },
    )
    session.add(folder)
    session.flush()
    session.add(ArtifactEvent(artifact_id=folder.id, kind="added", details_json={"upload": True, "url": url}))
    session.commit()

    state = get_queue(request).enqueue_url(
        _factory_for(session),
        settings,
        folder.id,
        url,
        title=clean_title,
        compress=body.compress,
        transcribe_now=body.transcribe_now,
        language=body.language,
    )
    return {"id": folder.id, "title": folder.title, "transcribing": state}


class EditRecordingBody(BaseModel):
    title: str | None = None
    course_id: int | None = None
    clear_course: bool = False
    event_id: int | None = None
    clear_event: bool = False
    category: Literal["pair", "material", "consultation", "other"] | None = None


@router.patch("/recordings/{artifact_id}", dependencies=STEWARD)
def edit_recording(
    artifact_id: int,
    body: EditRecordingBody,
    session: Session = Depends(get_session),
) -> dict:
    """Поправить название, курс, категорию или привязку к паре у записи."""
    folder = session.get(Artifact, artifact_id)
    if folder is None or not is_recording(folder):
        raise HTTPException(404, "Записи нет")

    meta = dict(folder.meta_json or {})
    rec = dict(meta.get("recording") or {})

    if body.title is not None:
        clean = body.title.strip()
        if not clean:
            raise HTTPException(400, "Название не может быть пустым")
        folder.title = clean

    if body.clear_course:
        folder.course_id = None
    elif body.course_id is not None:
        if session.get(Course, body.course_id) is None:
            raise HTTPException(400, "Выбранного курса нет")
        folder.course_id = body.course_id

    if body.clear_event:
        rec.pop("event_id", None)
    elif body.event_id is not None:
        ev = session.get(Event, body.event_id)
        if ev is None:
            raise HTTPException(400, "Выбранной пары нет")
        rec["event_id"] = ev.id
        if not rec.get("start"):
            rec["start"] = ev.starts_at.isoformat()
        if folder.course_id is None and ev.course_id is not None:
            folder.course_id = ev.course_id

    if body.category is not None:
        rec["category"] = body.category

    meta["recording"] = rec
    folder.meta_json = meta
    # Курс дочерних файлов (видео, слайды) держим синхронным с папкой записи
    for child in session.scalars(select(Artifact).where(Artifact.parent_id == folder.id)):
        child.course_id = folder.course_id
    session.commit()
    return {"ok": True, "id": folder.id, "title": folder.title, "course_id": folder.course_id,
            "category": rec.get("category"), "event_id": rec.get("event_id")}


class TranscribeBody(BaseModel):
    language: Literal["ru", "auto", "en"] = "ru"


@router.post("/recordings/{artifact_id}/transcribe", dependencies=STEWARD)
def start_transcribe(
    artifact_id: int,
    request: Request,
    body: TranscribeBody | None = None,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Запустить или перерасшифровать запись прямо сейчас на видеокарте."""
    folder = session.get(Artifact, artifact_id)
    if folder is None or not is_recording(folder):
        raise HTTPException(404, "Записи нет")
    if not recording_videos(session, folder):
        raise HTTPException(422, "У записи нет скачанного видео или аудио")
    q = get_queue(request)
    if q.engine_factory(settings) is None:
        raise HTTPException(503, "whisper.cpp не найден или нет модели: см. docs/ACCESS.md")
    lang = body.language if body is not None else "ru"
    state = q.enqueue_transcribe(_factory_for(session), settings, folder.id, folder.title or f"Запись #{folder.id}",
                                 language=lang)
    return {"transcribing": state}


class SummarizeBody(BaseModel):
    force: bool = False


@router.post("/recordings/{artifact_id}/summarize", dependencies=STEWARD)
async def summarize(
    artifact_id: int,
    request: Request,
    body: SummarizeBody | None = None,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Сделать краткий конспект и таймкоды глав для вкладки «Кратко»."""
    folder = session.get(Artifact, artifact_id)
    if folder is None or not is_recording(folder):
        raise HTTPException(404, "Записи нет")
    llm_factory = getattr(request.app.state, "llm_factory", None)
    if llm_factory is not None:
        llm = llm_factory(settings)
    else:
        if not llm_configured(settings):
            raise HTTPException(503, "Нейронка не настроена: впишите LLM_BASE_URL, LLM_API_KEY и LLM_MODEL в .env")
        llm = Llm(settings)
    try:
        summary = await summarize_recording(session, llm, folder, force=body.force if body else False)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (NoLlm, LlmError) as exc:
        raise HTTPException(503, str(exc)) from exc
    return {"summary": summary}


@router.get("/recordings/{artifact_id}/transcript")
def download_transcript(
    artifact_id: int,
    format: Literal["txt", "plain", "srt", "md"] = "txt",
    download: bool = True,
    session: Session = Depends(get_session),
) -> Response:
    """Отдать текст расшифровки в формате txt (с таймкодами), plain, srt или md."""
    folder = session.get(Artifact, artifact_id)
    if folder is None or not is_recording(folder):
        raise HTTPException(404, "Записи нет")
    info = transcript_of(folder)
    if info.get("status") != "ok":
        raise HTTPException(404, "Готовой расшифровки нет")
    chunks = list(session.scalars(select(Chunk).where(Chunk.artifact_id == folder.id).order_by(Chunk.position)))
    segments = [{"t": (c.locator or {}).get("t", 0.0), "end": (c.locator or {}).get("end"), "text": c.text or ""}
                for c in chunks]
    body = format_transcript(segments, format, title=folder.title)
    ext = "txt" if format in ("txt", "plain") else format
    mime = {"txt": "text/plain; charset=utf-8", "plain": "text/plain; charset=utf-8",
            "srt": "application/x-subrip; charset=utf-8", "md": "text/markdown; charset=utf-8"}[format]
    safe_title = (folder.title or f"transcript-{folder.id}").replace("/", "_").replace("\\", "_")[:80]
    headers = {}
    if download:
        headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(f'{safe_title}.{ext}')}"
    return Response(content=body, media_type=mime, headers=headers)


@router.delete("/recordings/{artifact_id}", dependencies=STEWARD)
def delete_recording(artifact_id: int, session: Session = Depends(get_session)) -> dict:
    """Удалить вручную загруженное видео (мягкое удаление: остаётся в истории БД, пропадает со страниц)."""
    folder = session.get(Artifact, artifact_id)
    if folder is None or not is_recording(folder):
        raise HTTPException(404, "Записи нет")
    if "upload" not in (folder.meta_json or {}):
        raise HTTPException(400, "Удалять можно только видео, добавленные вручную")
    now = utcnow()
    folder.removed_at = now
    for child in session.scalars(select(Artifact).where(Artifact.parent_id == folder.id)):
        if child.removed_at is None:
            child.removed_at = now
    session.commit()
    return {"ok": True}
