"""Разделы сайта: сегодня, курсы, записи пар, расписание, источники. Только чтение, кроме правок расписания."""

from collections import Counter
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from monitor.api.deps import current_user, get_session
from monitor.models import Artifact, Course, Event, EventOverride, Item, Link, Source, User
from monitor.schedule import LOCAL_TZ, add_override, effective, reevaluate
from monitor.updates import build_cards, daily_digest, latest_teacher_actions, now_block

router = APIRouter(prefix="/api")

ITEM_KINDS = {"assign": "задание", "post": "объявление", "page": "страница", "url": "ссылка", "label": "курс", "section": "курс"}
RECORDING_PREFIXES = ("bbb:", "tolk:")


# --- общее ---


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def _course(c: Course | None) -> dict | None:
    return {"id": c.id, "key": c.key, "name": c.name, "short": c.short_name or c.name} if c else None



def _item(i: Item, sources: dict[int, Source], courses: dict[int, Course]) -> dict:
    src = sources.get(i.source_id)
    prefix = i.external_id.split(":", 1)[0]
    kind = ITEM_KINDS.get(prefix, "сообщение") if src and src.type == "elearn" else "сообщение"
    return {
        "id": i.id,
        "kind": kind,
        "source": {"type": src.type, "name": src.name} if src else None,
        "course": _course(courses.get(i.course_id)),
        "author": i.author,
        "text": i.text or "",
        "url": i.url,
        "created_at": _aware(i.created_at),
        "links": [{"url": link.url, "kind": link.kind, "status": link.status} for link in i.links],
    }


def _artifact(a: Artifact, courses: dict[int, Course] | None = None) -> dict:
    return {
        "id": a.id,
        "kind": a.kind,
        "title": a.title,
        "size": a.size,
        "status": a.status,
        "removed": a.removed_at is not None,
        "modified_at": _aware(a.modified_at),
        "downloadable": a.blob_id is not None,
        "course": _course(courses.get(a.course_id)) if courses else None,
    }


def _maps(session: Session) -> tuple[dict[int, Source], dict[int, Course]]:
    return (
        {s.id: s for s in session.scalars(select(Source))},
        {c.id: c for c in session.scalars(select(Course))},
    )


def _is_recording(a: Artifact) -> bool:
    return a.kind == "folder" and (a.external_key or "").startswith(RECORDING_PREFIXES)


def _schedule_row(row: dict, courses: dict[int, Course]) -> dict:
    return {**{k: row[k] for k in ("id", "title", "location", "teacher", "manual", "status")},
            "starts_at": _aware(row["starts_at"]), "ends_at": _aware(row["ends_at"]),
            "course": _course(courses.get(row["course_id"])), "edited": bool(row["overrides"])}


# --- главная ---


@router.get("/today")
def today(session: Session = Depends(get_session), user: User = Depends(current_user)) -> dict:
    """Прямо сейчас, последнее от преподавателей и сводка за последний день, когда что-то было."""
    now = datetime.now(UTC)
    tomorrow = (now.astimezone(LOCAL_TZ) + timedelta(days=1)).date()
    digest = daily_digest(session, tomorrow, days=1)
    return {
        "now": now_block(session, user, now),
        "teachers": latest_teacher_actions(session, now),
        "day": digest["days"][0] if digest["days"] else None,
    }


@router.get("/digest")
def digest(before: date | None = None, days: int = 7, course_id: int | None = None,
           session: Session = Depends(get_session)) -> dict:
    """Сводки по дням, сверху новые; before — с какого дня (не включая) листать дальше."""
    start = before or (datetime.now(UTC).astimezone(LOCAL_TZ) + timedelta(days=1)).date()
    return daily_digest(session, start, days=min(days, 30), course_id=course_id)


# --- курсы ---


@router.get("/courses")
def courses_list(session: Session = Depends(get_session)) -> list[dict]:
    items = dict(session.execute(select(Item.course_id, func.count()).group_by(Item.course_id)).all())
    files = dict(session.execute(
        select(Artifact.course_id, func.count()).where(Artifact.kind != "folder").group_by(Artifact.course_id)).all())
    recs = Counter(a.course_id for a in session.scalars(select(Artifact).where(Artifact.kind == "folder")) if _is_recording(a))
    pairs = dict(session.execute(
        select(Event.course_id, func.count()).where(Event.starts_at >= datetime.now(UTC)).group_by(Event.course_id)).all())
    result = []
    for c in session.scalars(select(Course).order_by(Course.status, Course.name)):
        result.append({**_course(c), "teacher": c.teacher, "status": c.status, "items": items.get(c.id, 0),
                       "files": files.get(c.id, 0), "recordings": recs.get(c.id, 0), "upcoming_pairs": pairs.get(c.id, 0)})
    return result


@router.get("/courses/{course_id}")
def course_detail(course_id: int, session: Session = Depends(get_session), user: User = Depends(current_user)) -> dict:
    course = session.get(Course, course_id)
    if course is None:
        raise HTTPException(404, "Курса нет")
    _, courses = _maps(session)
    now = datetime.now(UTC)
    pairs = [r for r in effective(session, user, now - timedelta(days=1), now + timedelta(days=28)) if r["course_id"] == course_id]
    recordings = [a for a in session.scalars(
        select(Artifact).where(Artifact.course_id == course_id, Artifact.kind == "folder").order_by(Artifact.modified_at.desc()))
        if _is_recording(a)]
    return {
        **_course(course),
        "teacher": course.teacher,
        "status": course.status,
        "pairs": [_schedule_row(r, courses) for r in pairs],
        "recordings": [{**_artifact(a), "start": (a.meta_json or {}).get("start"),
                        "duration_s": (a.meta_json or {}).get("duration_s")} for a in recordings],
    }


@router.get("/courses/{course_id}/feed")
def course_feed(course_id: int, offset: int = 0, limit: int = 30, session: Session = Depends(get_session)) -> dict:
    sources, courses = _maps(session)
    query = select(Item).where(Item.course_id == course_id)
    total = session.scalar(select(func.count()).select_from(query.subquery()))
    rows = session.scalars(query.order_by(Item.created_at.desc()).offset(offset).limit(min(limit, 100)))
    return {"total": total, "items": [_item(i, sources, courses) for i in rows]}


@router.get("/courses/{course_id}/materials")
def course_materials(course_id: int, session: Session = Depends(get_session)) -> list[dict]:
    """Файлы курса, сгруппированные по папке (модуль eLearn, папка Диска, вложения из чата)."""
    groups: dict[str, list[dict]] = {}
    for a in session.scalars(
        select(Artifact).where(Artifact.course_id == course_id, Artifact.kind != "folder").order_by(Artifact.title)
    ):
        parent = session.get(Artifact, a.parent_id) if a.parent_id else None
        if parent is not None and _is_recording(parent):
            continue  # файлы записей пар — во вкладке «Записи»
        group = parent.title if parent is not None else ("Вложения из чатов" if a.external_key is None else "Без папки")
        groups.setdefault(group or "Без папки", []).append(_artifact(a))
    return [{"group": g, "files": files} for g, files in sorted(groups.items())]


# --- запись пары ---


@router.get("/recordings/{artifact_id}")
def recording(artifact_id: int, session: Session = Depends(get_session)) -> dict:
    folder = session.get(Artifact, artifact_id)
    if folder is None or not _is_recording(folder):
        raise HTTPException(404, "Записи нет")
    _, courses = _maps(session)
    children = list(session.scalars(select(Artifact).where(Artifact.parent_id == folder.id)))
    videos = sorted((a for a in children if a.kind == "video"), key=lambda a: (a.title != "video-0.m4v", a.title))
    slides, texts = [], {}
    for a in children:
        meta = a.meta_json or {}
        if "slide" not in meta:
            continue
        if (a.mime or "").startswith("text/") or (a.title or "").endswith(".txt"):
            texts[meta["slide"]] = a.id
        else:
            slides.append({"id": a.id, "n": meta["slide"], "shown": meta.get("shown", [])})
    slides.sort(key=lambda s: s["n"])
    for s in slides:
        s["text_id"] = texts.get(s["n"])
    meta = folder.meta_json or {}
    return {
        **_artifact(folder, courses),
        "start": meta.get("start"),
        "duration_s": meta.get("duration_s"),
        "playback": meta.get("playback"),
        "videos": [_artifact(v) for v in videos],
        "slides": slides,
    }


# --- расписание ---


@router.get("/schedule")
def schedule(start: date | None = None, days: int = 7, session: Session = Depends(get_session),
             user: User = Depends(current_user)) -> list[dict]:
    """Пары с даты start (по умолчанию сегодня) на days дней; у пар с оповещением из чата — alert."""
    _, courses = _maps(session)
    first = start or datetime.now(LOCAL_TZ).date()
    begin = datetime(first.year, first.month, first.day, tzinfo=LOCAL_TZ).astimezone(UTC)
    rows = [_schedule_row(r, courses) for r in effective(session, user, begin, begin + timedelta(days=days))]
    # Оповещение относится к паре, если оно про её курс и написано в день пары или накануне
    alerts = [c for c in build_cards(session, begin - timedelta(days=2), begin + timedelta(days=days)) if c["kind"] == "alert"]
    for row in rows:
        cid = row["course"]["id"] if row["course"] else None
        row["alert"] = next((a["title"] for a in alerts if cid in [x["id"] for x in a["courses"]]
                             and timedelta(0) <= row["starts_at"] - a["at"] <= timedelta(hours=36)), None)
    return rows


class MoveBody(BaseModel):
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    location: str | None = None
    teacher: str | None = None
    note: str | None = None


class AddBody(BaseModel):
    title: str
    starts_at: datetime
    ends_at: datetime
    location: str | None = None
    teacher: str | None = None
    course_id: int | None = None


def _own_event(session: Session, user: User, event_id: int) -> Event:
    event = session.get(Event, event_id)
    if event is None or event.user_id != user.id:
        raise HTTPException(404, "Пары нет")
    return event


@router.post("/schedule/{event_id}/cancel")
def schedule_cancel(event_id: int, body: MoveBody | None = None, session: Session = Depends(get_session),
                    user: User = Depends(current_user)) -> dict:
    event = _own_event(session, user, event_id)
    add_override(session, event, "cancel", note=body.note if body else None)
    session.commit()
    return {"ok": True}


@router.post("/schedule/{event_id}/move")
def schedule_move(event_id: int, body: MoveBody, session: Session = Depends(get_session),
                  user: User = Depends(current_user)) -> dict:
    event = _own_event(session, user, event_id)
    fields: dict[str, Any] = {k: v for k, v in body.model_dump(exclude={"note"}).items() if v is not None}
    if "starts_at" in fields and "ends_at" not in fields and event.ends_at:
        fields["ends_at"] = fields["starts_at"] + (_aware(event.ends_at) - _aware(event.starts_at))
    if not fields:
        raise HTTPException(422, "Нечего менять")
    add_override(session, event, "edit", fields, body.note)
    session.commit()
    return {"ok": True}


@router.post("/schedule/{event_id}/undo")
def schedule_undo(event_id: int, session: Session = Depends(get_session), user: User = Depends(current_user)) -> dict:
    event = _own_event(session, user, event_id)
    if event.source_id is None:
        session.delete(event)  # пара, добавленная вручную
    else:
        for o in session.scalars(select(EventOverride).where(
                EventOverride.event_id == event_id, EventOverride.status.in_(("active", "conflict")))):
            o.status = "undone"
        reevaluate(session, event)
    session.commit()
    return {"ok": True}


@router.post("/schedule")
def schedule_add(body: AddBody, session: Session = Depends(get_session), user: User = Depends(current_user)) -> dict:
    event = Event(user_id=user.id, kind="class", meta_json={}, **body.model_dump())
    session.add(event)
    session.commit()
    return {"id": event.id}


# --- источники ---


@router.get("/sources")
def sources_status(session: Session = Depends(get_session)) -> dict:
    items = dict(session.execute(select(Item.source_id, func.count()).group_by(Item.source_id)).all())
    result = []
    for s in session.scalars(select(Source).order_by(Source.type, Source.name)):
        result.append({"id": s.id, "type": s.type, "name": s.name, "status": s.last_status,
                       "last_synced_at": _aware(s.last_synced_at), "items": items.get(s.id, 0)})
    links = Counter((k, st) for k, st in session.execute(select(Link.kind, Link.status)))
    files = Counter((a.external_key or "telegram:").split(":", 1)[0] + "|" + a.status
                    for a in session.scalars(select(Artifact).where(Artifact.kind != "folder")))
    return {
        "sources": result,
        "links": [{"kind": k, "status": st, "count": n} for (k, st), n in sorted(links.items())],
        "files": [{"origin": key.split("|")[0], "status": key.split("|")[1], "count": n} for key, n in sorted(files.items())],
    }
