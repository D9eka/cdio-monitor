"""Сроки: события календаря kind="deadline", откуда бы они ни пришли.

Источник только описывает свои сроки (DeadlineIn), а что появилось, что перенесли и что исчезло,
решается здесь. Сейчас сроки даёт eLearn (задания); дальше — LLM из чатов и ручные сроки на сайте.
Правки пользователя (перенести, отменить) — те же event_overrides, что у пар.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.ingest import course_resolver, latest_item
from monitor.models import Event, Source, utcnow
from monitor.schedule import reevaluate

KIND = "deadline"


@dataclass
class DeadlineIn:
    external_id: str  # постоянный id срока в источнике, например assign:<id>
    title: str
    due_at: datetime
    url: str | None = None
    # Ветка записей, откуда срок (задание eLearn): курс и ссылка берутся из её последней версии
    thread_id: str | None = None
    course_id: int | None = None


@dataclass
class DeadlineStats:
    added: int = 0
    moved: int = 0
    removed: int = 0


def upsert_deadlines(session: Session, source: Source, deadlines: list[DeadlineIn], complete: bool = True) -> DeadlineStats:
    """Приводит сроки источника к списку. complete=True — список полный: чего в нём нет, то исчезло."""
    stats = DeadlineStats()
    existing = {e.external_id: e for e in session.scalars(
        select(Event).where(Event.source_id == source.id, Event.kind == KIND))}
    course_for = course_resolver(session, source.id)
    seen = set()
    for d in deadlines:
        seen.add(d.external_id)
        item = latest_item(session, source.id, d.thread_id) if d.thread_id else None
        course_id = d.course_id or (item.course_id if item else None) or course_for(None)
        due = _aware(d.due_at)
        meta = {"url": d.url or (item.url if item else None), "item_id": item.id if item else None}
        event = existing.get(d.external_id)
        if event is None:
            event = Event(user_id=source.user_id, source_id=source.id, external_id=d.external_id, kind=KIND,
                          title=d.title, starts_at=due, course_id=course_id, meta_json=meta)
            session.add(event)
            stats.added += 1
            continue
        history = list((event.meta_json or {}).get("history", []))
        if _aware(event.starts_at) != due:
            # Прежний срок сохраняем: на сайте видно «срок перенесли»
            history.append({"was": _aware(event.starts_at).isoformat(), "changed_at": utcnow().isoformat()})
            stats.moved += 1
        event.title = d.title
        event.starts_at = due
        event.course_id = course_id or event.course_id
        event.removed_at = None
        event.meta_json = {**(event.meta_json or {}), **meta, "history": history}
        reevaluate(session, event)
    if complete:
        for external_id, event in existing.items():
            if external_id not in seen and event.removed_at is None:
                event.removed_at = utcnow()
                stats.removed += 1
    session.flush()
    return stats


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
