"""Текст документов и поиск по всему собранному."""

from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from monitor.api.deps import get_session, settings as get_app_settings
from monitor.artifacts import recording_info
from monitor.config import Settings
from monitor.models import Artifact, ArtifactVersion, Blob, Chunk, Course
from monitor.search import search
from monitor.storage import BlobStore

router = APIRouter(prefix="/api")


@router.get("/documents/{artifact_id}")
def document(artifact_id: int, session: Session = Depends(get_session),
             settings: Settings = Depends(get_app_settings)) -> dict:
    art = session.get(Artifact, artifact_id)
    if art is None or art.kind == "folder":
        raise HTTPException(404, "Документа нет")
    course = session.get(Course, art.course_id) if art.course_id else None
    parent = session.get(Artifact, art.parent_id) if art.parent_id else None
    norm = (art.meta_json or {}).get("normalized") or {}
    chunks = session.scalars(select(Chunk).where(Chunk.artifact_id == art.id).order_by(Chunk.position))
    return {
        "id": art.id,
        "title": art.title,
        "kind": art.kind,
        "mime": art.mime,
        "size": art.size,
        "downloadable": art.blob_id is not None,
        "removed": art.removed_at is not None,
        "course": {"id": course.id, "name": course.name, "short": course.short_name or course.name} if course else None,
        "folder": parent.title if parent else None,
        "recording_id": parent.id if parent is not None and recording_info(parent) is not None else None,
        "text_status": norm.get("status"),
        "text_error": norm.get("error"),
        "chunks": [{"position": c.position, "locator": c.locator or {}, "text": c.text or ""} for c in chunks],
        **_web_copy(session, settings, art),
    }


def _web_copy(session: Session, settings: Settings, art: Artifact) -> dict:
    """Копия страницы по ссылке: сама статья (очищенная разметка), откуда и когда снята."""
    web = (art.meta_json or {}).get("web")
    if not web or web.get("kind") == "file" or art.blob_id is None:
        return {"web": web}
    blob = session.get(Blob, art.blob_id)
    html = BlobStore(settings.blobs_dir).path_for(blob.sha256).read_text(encoding="utf-8", errors="replace")
    captured = session.scalar(select(func.max(ArtifactVersion.seen_at)).where(ArtifactVersion.artifact_id == art.id))
    return {"web": web, "html": html, "captured_at": captured.isoformat() if captured else None}


@router.get("/search")
def search_all(
    q: str,
    course_id: int | None = None,
    limit: int = 30,
    hybrid: bool = True,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_app_settings),
) -> dict:
    hits = search(session, q, course_id, min(limit, 100), settings=settings if hybrid else None)
    return {"q": q, "results": [{k: v for k, v in asdict(h).items() if k != "rank"} for h in hits]}
