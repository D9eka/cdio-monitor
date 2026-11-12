"""Текст документов и поиск по всему собранному."""

from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.api.deps import get_session
from monitor.artifacts import recording_info
from monitor.models import Artifact, Chunk, Course
from monitor.search import search

router = APIRouter(prefix="/api")


@router.get("/documents/{artifact_id}")
def document(artifact_id: int, session: Session = Depends(get_session)) -> dict:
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
    }


@router.get("/search")
def search_all(q: str, course_id: int | None = None, limit: int = 30, session: Session = Depends(get_session)) -> dict:
    hits = search(session, q, course_id, min(limit, 100))
    return {"q": q, "results": [{k: v for k, v in asdict(h).items() if k != "rank"} for h in hits]}
