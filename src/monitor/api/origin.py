"""Откуда взят пост или файл, и история изменений поста. Только чтение того, что уже собрано (provenance)."""

from dataclasses import asdict
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from monitor.api.deps import get_session
from monitor.artifacts import recording_info
from monitor.models import Artifact, ArtifactEvent, ArtifactSource, Course, CourseSource, Item, Link, Source
from monitor.revisions import history

router = APIRouter(prefix="/api")

SNIPPET = 200


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def _source(s: Source | None) -> dict | None:
    return {"id": s.id, "type": s.type, "name": s.name} if s else None


def _course(c: Course | None) -> dict | None:
    return {"id": c.id, "name": c.name, "short": c.short_name or c.name} if c else None


def _item_brief(i: Item) -> dict:
    text = " ".join((i.text or "").split())
    return {"id": i.id, "author": i.author, "created_at": _aware(i.created_at), "url": i.url,
            "text": text[:SNIPPET] + ("…" if len(text) > SNIPPET else "")}


# --- посты ---


@router.get("/items/{item_id}/history")
def item_history(item_id: int, session: Session = Depends(get_session)) -> dict:
    """Версии поста по времени и что изменилось в каждой по сравнению с предыдущей."""
    item = session.get(Item, item_id)
    if item is None:
        raise HTTPException(404, "Записи нет")
    return {"edited_at": _aware(item.edited_at),
            "versions": [{**asdict(v), "created_at": _aware(v.created_at)} for v in history(session, item)]}


@router.get("/items/{item_id}/origin")
def item_origin(item_id: int, session: Session = Depends(get_session)) -> dict:
    item = session.get(Item, item_id)
    if item is None:
        raise HTTPException(404, "Записи нет")
    source = session.get(Source, item.source_id)
    course = session.get(Course, item.course_id) if item.course_id else None
    reply = None
    if item.reply_to_external_id:
        parent = session.scalar(select(Item).where(Item.source_id == item.source_id,
                                                   Item.external_id == item.reply_to_external_id))
        reply = _item_brief(parent) if parent else {"missing": True}
    links = []
    for link in item.links:
        files = session.scalar(select(func.count()).select_from(ArtifactSource).where(ArtifactSource.link_id == link.id))
        links.append({"url": link.url, "kind": link.kind, "status": link.status, "error": link.error, "files": files})
    return {
        "source": _source(source),
        "thread_id": item.thread_id,
        "course": _course(course),
        "why_course": _why_course(session, item),
        **_item_brief(item),
        "fetched_at": _aware(item.fetched_at),
        "edited_at": _aware(item.edited_at),
        "imported": "export" in (item.raw_json or {}),  # пришло из файла экспорта, а не вживую
        "reply_to": reply,
        "links": links,
    }


def _why_course(session: Session, item: Item) -> str:
    """Почему пост отнесён к курсу: по теме чата, по всему источнику или курс не определён."""
    if item.course_id is None:
        return "курс не определён: общая лента, разберёт LLM"
    for cs in session.scalars(select(CourseSource).where(CourseSource.source_id == item.source_id,
                                                         CourseSource.course_id == item.course_id)):
        threads = (cs.filter_json or {}).get("thread_ids")
        if threads and item.thread_id in threads:
            return f"тема чата №{item.thread_id} закреплена за курсом в sources.yaml"
        if not threads:
            return "весь источник относится к курсу"
    return "курс определён по содержанию"


# --- файлы ---


@router.get("/artifacts/{artifact_id}/origin")
def artifact_origin(artifact_id: int, session: Session = Depends(get_session)) -> dict:
    art = session.get(Artifact, artifact_id)
    if art is None:
        raise HTTPException(404, "Файла нет")

    path, node = [], art
    while node.parent_id is not None and len(path) < 20:  # цепочка папок и архивов вверх
        node = session.get(Artifact, node.parent_id)
        if node is None:
            break
        path.append({"id": node.id, "title": node.title, "kind": node.kind,
                     "recording": recording_info(node) is not None})
    path.reverse()

    # Файлы внутри архива или папки пришли туда же, откуда сам архив или папка
    places = _places(session, art)
    for ancestor in reversed(path):
        if places:
            break
        places = _places(session, session.get(Artifact, ancestor["id"]))

    copies = []
    if art.blob_id is not None:
        for other in session.scalars(select(Artifact).where(Artifact.blob_id == art.blob_id, Artifact.id != art.id).limit(10)):
            copies.append({"id": other.id, "title": other.title, "removed": other.removed_at is not None,
                           "course": _course(session.get(Course, other.course_id) if other.course_id else None)})

    events = [{"kind": e.kind, "at": _aware(e.at), "details": e.details_json or {}}
              for e in session.scalars(select(ArtifactEvent).where(ArtifactEvent.artifact_id == art.id)
                                       .order_by(ArtifactEvent.at))]
    meta = art.meta_json or {}
    return {
        "id": art.id,
        "title": art.title,
        "places": places,
        "path": path,
        "copies": copies,
        "history": events,
        "external_url": meta.get("url") or meta.get("public_url") or meta.get("playback"),  # страница в источнике
        "removed_at": _aware(art.removed_at),
    }


def _places(session: Session, art: Artifact) -> list[dict]:
    result, seen = [], set()
    rows = session.scalars(select(ArtifactSource).where(ArtifactSource.artifact_id == art.id).order_by(ArtifactSource.seen_at))
    for row in rows:
        key = (row.source_id, row.item_id, row.link_id)
        if key in seen:
            continue
        seen.add(key)
        item = session.get(Item, row.item_id) if row.item_id else None
        link = session.get(Link, row.link_id) if row.link_id else None
        result.append({
            "source": _source(session.get(Source, row.source_id)),
            "seen_at": _aware(row.seen_at),
            "item": _item_brief(item) if item else None,
            "link": {"url": link.url, "kind": link.kind} if link else None,
        })
    # Сначала места с конкретным постом или ссылкой: они говорят больше, чем «весь курс eLearn»
    result.sort(key=lambda p: (p["item"] is None, p["link"] is None))
    return result
