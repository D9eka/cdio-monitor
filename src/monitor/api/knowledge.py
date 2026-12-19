"""REST API для Базы знаний (/knowledge): глоссарий, конфликты терминов, граф онтологии и экспорт в Obsidian."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.agent.knowledge import build_ontology_graph, export_obsidian_zip, knowledge_overview
from monitor.api.deps import get_session, settings as get_settings
from monitor.config import Settings
from monitor.models import Course

router = APIRouter(prefix="/api/knowledge", tags=["knowledge"])


@router.get("/overview")
def get_knowledge_overview(
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    data = knowledge_overview(settings)
    db_courses = list(session.scalars(select(Course)))
    by_id = {c.id: c for c in db_courses}
    by_key = {c.key: c for c in db_courses if c.key}
    for c in data["courses"]:
        db_c = by_id.get(c.get("course_id")) or by_key.get(c.get("slug"))
        if db_c is not None:
            c["status"] = db_c.current_status
            c["course_id"] = db_c.id
    data["stats"]["active_courses"] = sum(1 for c in data["courses"] if c.get("status") == "active")
    return data


@router.get("/graph")
def get_knowledge_graph(
    course: str | None = None,
    conflicts_only: bool = False,
    settings: Settings = Depends(get_settings),
) -> dict:
    return build_ontology_graph(settings, course_slug=course, conflicts_only=conflicts_only)


@router.get("/obsidian.zip")
def download_obsidian_vault(settings: Settings = Depends(get_settings)) -> Response:
    data = export_obsidian_zip(settings)
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="monitor-obsidian-vault.zip"'},
    )
