"""Пост и папка целиком на своём сайте, ссылки внутри ведут на наши копии."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from monitor.api.deps import get_session
from monitor.api.routes import _artifact, _attachments, _item, _maps
from monitor.artifacts import is_recording
from monitor.models import Artifact, Item
from monitor.posts import local_targets, rewrite_html

router = APIRouter(prefix="/api")


@router.get("/items/{item_id}")
def post(item_id: int, session: Session = Depends(get_session)) -> dict:
    item = session.get(Item, item_id)
    if item is None:
        raise HTTPException(404, "Записи нет")
    sources, courses = _maps(session)
    targets = local_targets(session, item)
    revisions = 1
    if item.revision_key:
        revisions = session.scalar(select(func.count()).select_from(Item).where(
            Item.source_id == item.source_id, Item.revision_key == item.revision_key))
    return {
        **_item(item, sources, courses, _attachments(session, [item.id]).get(item.id, [])),
        "revisions": revisions,
        "html": rewrite_html(item.html, targets),
        "links": [{"url": link.url, "kind": link.kind, "status": link.status,
                   "local": {"href": t.href, "kind": t.kind, "title": t.title} if (t := targets.get(link.url)) else None}
                  for link in item.links],
    }


@router.get("/folders/{artifact_id}")
def folder(artifact_id: int, session: Session = Depends(get_session)) -> dict:
    """Папка (папка Диска, модуль eLearn, архив) с содержимым; у записи пары — адрес плеера."""
    art = session.get(Artifact, artifact_id)
    if art is None or art.kind not in ("folder", "archive"):
        raise HTTPException(404, "Папки нет")
    _, courses = _maps(session)
    children = list(session.scalars(select(Artifact).where(Artifact.parent_id == art.id).order_by(Artifact.kind != "folder",
                                                                                                    Artifact.title)))
    path, node = [], art
    while node.parent_id is not None and len(path) < 20:
        node = session.get(Artifact, node.parent_id)
        if node is None:
            break
        path.append({"id": node.id, "title": node.title})
    path.reverse()
    meta = art.meta_json or {}
    return {
        **_artifact(art, courses),
        "recording": is_recording(art),
        "external_url": meta.get("url") or meta.get("public_url") or meta.get("playback"),
        "path": path,
        "folders": [{**_artifact(c), "count": session.scalar(select(func.count()).select_from(Artifact)
                                                              .where(Artifact.parent_id == c.id))}
                    for c in children if c.kind == "folder"],
        "files": [_artifact(c) for c in children if c.kind != "folder"],
    }
