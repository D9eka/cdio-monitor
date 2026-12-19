"""Разделы сайта: сегодня, курсы, записи пар, расписание, источники.

Только чтение, кроме правок расписания и сроков, статуса курса и запуска обновления.
"""

from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Session, aliased, object_session

from monitor.api.deps import Viewer, current_user, get_session, require_steward, settings as get_settings, viewer
from monitor.api.recordings import get_queue
from monitor.api.tasks import _hidden_courses as hidden_courses, task_dict
from monitor.artifacts import is_pair_recording, is_recording, recording_info, recording_videos
from monitor.config import Settings
from monitor.llm import configured as llm_configured
from monitor.models import Artifact, ArtifactSource, Chunk, Course, Event, EventOverride, Item, Link, Source, Task, TaskSource, User
from monitor.pairs import Calendar, day_bounds, needs_login, today_block
from monitor.schedule import BELLS, LOCAL_TZ, add_override, reevaluate
from monitor.updates import daily_digest, latest_teacher_actions

router = APIRouter(prefix="/api")

ITEM_KINDS = {"assign": "задание", "post": "объявление", "page": "страница", "url": "ссылка", "label": "курс", "section": "курс"}
STATUSES = ("active", "archive", "ignore")
PAST_DAYS = 120  # сколько дней прошедших пар показывать в расписании курса


# --- общее ---


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def _course(c: Course | None) -> dict | None:
    return {"id": c.id, "key": c.key, "name": c.name, "short": c.short_name or c.name} if c else None


def _item(i: Item, sources: dict[int, Source], courses: dict[int, Course], files: list[Artifact]) -> dict:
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
        "edited_at": _aware(i.edited_at),
        "files": [_artifact(a) for a in files],
        "analysis": _analysis(i),
    }


def _analysis(i: Item) -> dict | None:
    """Что поняла нейронка: класс поста, угадан ли курс, сколько задач."""
    a = i.analysis_json
    if not a:
        return None
    return {"kind": a.get("kind"), "summary": a.get("summary"), "tasks": a.get("tasks") or [],
            "course_guessed": a.get("course_id") is not None and a.get("course_id") == i.course_id}


def _attachments(session: Session, item_ids: list[int]) -> dict[int, list[Artifact]]:
    """Вложения записей по provenance (artifact_sources.item_id), из какого бы источника они ни были.

    Только то, что приложено к самой записи: файлы по ссылкам из текста (папка Диска, запись пары)
    видны через ссылки, а содержимое архива — внутри архива.
    """
    result: dict[int, list[Artifact]] = defaultdict(list)
    if not item_ids:
        return result
    rows = session.execute(
        select(ArtifactSource.item_id, Artifact).join(Artifact, Artifact.id == ArtifactSource.artifact_id)
        .where(ArtifactSource.item_id.in_(item_ids), ArtifactSource.link_id.is_(None), Artifact.kind != "folder",
               Artifact.removed_at.is_(None))
        .order_by(Artifact.title)
    ).all()
    # Распакованное содержимое (архив в архиве и т. п.) — внутри своего файла, а не отдельными вложениями
    containers = {art.id for _, art in rows}
    for item_id, art in rows:
        if art.parent_id not in containers and art not in result[item_id]:
            result[item_id].append(art)
    return result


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
        # ok — текст достан и его можно читать на сайте (normalize/run.py)
        "text_status": ((a.meta_json or {}).get("normalized") or {}).get("status"),
    }


def _maps(session: Session) -> tuple[dict[int, Source], dict[int, Course]]:
    return (
        {s.id: s for s in session.scalars(select(Source))},
        {c.id: c for c in session.scalars(select(Course))},
    )


def _local_start(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=LOCAL_TZ).astimezone(UTC)


# --- главная ---


@router.get("/today")
def today(session: Session = Depends(get_session), v: Viewer = Depends(viewer)) -> dict:
    """Сегодняшний день, ближайшие события, последнее от преподавателей и сводка за последний день с новостями."""
    now = datetime.now(UTC)
    tomorrow = (now.astimezone(LOCAL_TZ) + timedelta(days=1)).date()
    digest = daily_digest(session, tomorrow, days=1)
    return {
        **today_block(session, v.owner, now, viewer_id=v.user.id),
        "teachers": latest_teacher_actions(session, now),
        "day": digest["days"][0] if digest["days"] else None,
        "needs_login": needs_login(session) if v.steward else [],
        # «Возможно, задание, проверь»: сомнительные находки нейронки, свежие и с несгоревшим сроком
        "check": [d for d in (task_dict(session, t, v=v) for t in session.scalars(
            select(Task).where(Task.user_id == v.owner.id, Task.status == "maybe").order_by(Task.created_at.desc()))
            if _fresh(t, now) and t.course_id not in hidden_courses(session)) if d["status"] == "maybe"][:10],
    }


def _fresh(task: Task, now: datetime) -> bool:
    if task.deadline is not None:
        return _aware(task.deadline) > now
    from monitor.api.tasks import _source_at

    first = task_first_source(task)
    given = _source_at(object_session(task), first) or _aware(task.created_at)
    return given > now - timedelta(days=14)


def task_first_source(task: Task):
    return object_session(task).scalar(select(TaskSource).where(TaskSource.task_id == task.id).order_by(TaskSource.id).limit(1))


@router.get("/gaps")
def gaps(recording_days: int = 28, stale_days: int = 7, session: Session = Depends(get_session)) -> dict:
    """Детектор пробелов и рисков: задания без деталей/срока, прошедшие пары без записи, устаревшие источники."""
    from monitor.gaps import detect_gaps

    return detect_gaps(session, recording_days=min(max(recording_days, 1), 180), stale_days=min(max(stale_days, 1), 90))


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
    recs = Counter(a.course_id for a in session.scalars(select(Artifact).where(Artifact.kind == "folder")) if is_pair_recording(a))
    pairs = dict(session.execute(
        select(Event.course_id, func.count()).where(Event.kind == "class", Event.starts_at >= datetime.now(UTC))
        .group_by(Event.course_id)).all())
    result = []
    for c in session.scalars(select(Course).order_by(Course.name)):
        result.append({**_course(c), "teacher": c.teacher, "status": c.current_status, "items": items.get(c.id, 0),
                       "files": files.get(c.id, 0), "recordings": recs.get(c.id, 0), "upcoming_pairs": pairs.get(c.id, 0)})
    return result


@router.get("/courses/{course_id}")
def course_detail(course_id: int, request: Request, session: Session = Depends(get_session), v: Viewer = Depends(viewer)) -> dict:
    """Курс и его расписание: прошедшие пары за семестр (с записью и сводкой) и 4 недели вперёд."""
    course = session.get(Course, course_id)
    if course is None:
        raise HTTPException(404, "Курса нет")
    now = datetime.now(UTC)
    today_start, _ = day_bounds(now)
    # Назад — весь семестр: у прошедших пар записи и расшифровки; вперёд — 4 недели
    cal = Calendar(session, v.owner, today_start - timedelta(days=PAST_DAYS), today_start + timedelta(days=29),
                   course_id=course_id, viewer_id=v.user.id)
    folders = [a for a in session.scalars(
        select(Artifact).where(Artifact.course_id == course_id, Artifact.kind == "folder", Artifact.removed_at.is_(None))
        .order_by(Artifact.modified_at.desc()))
        if is_recording(a)]
    q = get_queue(request)
    recordings = [a for a in folders if is_pair_recording(a)]
    videos = [a for a in folders if not is_pair_recording(a)]  # видео по ссылкам и доп. видео курса
    return {
        **_course(course),
        "teacher": course.teacher,
        "status": course.current_status,
        "status_config": course.status,
        "pairs": [cal.pair(r, now, details=True) for r in cal.pairs],
        "deadlines": [cal.deadline(r, now) for r in cal.deadlines],
        "recordings": [_recording(a, queue=q) for a in recordings],
        "videos": [_recording(a, queue=q) for a in videos],
        "tasks": [task_dict(session, t, v=v) for t in session.scalars(
            select(Task).where(Task.course_id == course_id, Task.user_id.in_({v.owner.id, v.user.id}))
            .order_by(Task.deadline.is_(None), Task.deadline.desc(), Task.id.desc()))],
    }


class StatusBody(BaseModel):
    status: Literal["active", "archive", "ignore"] | None


@router.post("/courses/{course_id}/status")
def course_status(course_id: int, body: StatusBody, session: Session = Depends(get_session),
                  _: Viewer = Depends(require_steward)) -> dict:
    """Статус курса с сайта; null — вернуть статус из sources.yaml."""
    course = session.get(Course, course_id)
    if course is None:
        raise HTTPException(404, "Курса нет")
    course.status_manual = body.status
    session.commit()
    return {"status": course.current_status}


class MergeCourseBody(BaseModel):
    target_id: int
    status: Literal["archive", "ignore"] = "ignore"


@router.post("/courses/{course_id}/merge")
def course_merge(
    course_id: int,
    body: MergeCourseBody,
    session: Session = Depends(get_session),
    _: Viewer = Depends(require_steward),
) -> dict:
    """Переносит задачи, посты, события и артефакты из course_id в target_id и скрывает/архивирует дубль."""
    from monitor.models import CourseSource

    if course_id == body.target_id:
        raise HTTPException(400, "Нельзя объединить курс с самим собой")
    src = session.get(Course, course_id)
    dst = session.get(Course, body.target_id)
    if src is None or dst is None:
        raise HTTPException(404, "Курс не найден")

    moved_tasks = 0
    for t in session.scalars(select(Task).where(Task.course_id == course_id)):
        t.course_id = body.target_id
        moved_tasks += 1
    moved_items = 0
    for it in session.scalars(select(Item).where(Item.course_id == course_id)):
        it.course_id = body.target_id
        moved_items += 1
    moved_events = 0
    for ev in session.scalars(select(Event).where(Event.course_id == course_id)):
        ev.course_id = body.target_id
        moved_events += 1
    moved_artifacts = 0
    for art in session.scalars(select(Artifact).where(Artifact.course_id == course_id)):
        art.course_id = body.target_id
        moved_artifacts += 1
    existing_src_ids = {
        cs.source_id for cs in session.scalars(select(CourseSource).where(CourseSource.course_id == body.target_id))
    }
    for cs in list(session.scalars(select(CourseSource).where(CourseSource.course_id == course_id))):
        if cs.source_id in existing_src_ids:
            session.delete(cs)
        else:
            cs.course_id = body.target_id
            existing_src_ids.add(cs.source_id)

    src.status_manual = body.status
    session.commit()
    return {
        "ok": True,
        "source_id": course_id,
        "target_id": body.target_id,
        "status": src.current_status,
        "moved": {
            "tasks": moved_tasks,
            "items": moved_items,
            "events": moved_events,
            "artifacts": moved_artifacts,
        },
    }


@router.get("/courses/{course_id}/feed")
def course_feed(course_id: int, offset: int = 0, limit: int = 30, session: Session = Depends(get_session)) -> dict:
    """Лента курса: у поста, который правили, только последняя версия, с числом версий."""
    sources, courses = _maps(session)
    newer = aliased(Item)
    has_newer = exists().where(newer.source_id == Item.source_id, newer.revision_key == Item.revision_key,
                               or_(newer.created_at > Item.created_at,
                                   and_(newer.created_at == Item.created_at, newer.id > Item.id)))
    query = select(Item).where(Item.course_id == course_id, or_(Item.revision_key.is_(None), ~has_newer))
    total = session.scalar(select(func.count()).select_from(query.subquery()))
    rows = list(session.scalars(query.order_by(Item.created_at.desc()).offset(offset).limit(min(limit, 100))))
    files = _attachments(session, [i.id for i in rows])
    counts = _revision_counts(session, rows)
    return {"total": total, "items": [{**_item(i, sources, courses, files.get(i.id, [])),
                                       "revisions": counts.get((i.source_id, i.revision_key), 1)} for i in rows]}


def _revision_counts(session: Session, items: list[Item]) -> dict[tuple, int]:
    keys = {i.revision_key for i in items if i.revision_key}
    if not keys:
        return {}
    return {(source_id, key): n for source_id, key, n in session.execute(
        select(Item.source_id, Item.revision_key, func.count()).where(Item.revision_key.in_(keys))
        .group_by(Item.source_id, Item.revision_key))}


@router.get("/courses/{course_id}/materials")
def course_materials(course_id: int, session: Session = Depends(get_session)) -> list[dict]:
    """Файлы курса, сгруппированные по папке (модуль eLearn, папка Диска, вложения из чата)."""
    groups: dict[str, list[dict]] = {}
    for a in session.scalars(
        select(Artifact).where(Artifact.course_id == course_id, Artifact.kind != "folder").order_by(Artifact.title)
    ):
        parent = session.get(Artifact, a.parent_id) if a.parent_id else None
        if parent is not None and is_recording(parent):
            continue  # файлы записей пар — во вкладке «Записи»
        group = parent.title if parent is not None else ("Вложения из чатов" if a.external_key is None else "Без папки")
        groups.setdefault(group or "Без папки", []).append(_artifact(a))
    return [{"group": g, "files": files} for g, files in sorted(groups.items())]


# --- запись пары ---


def _recording(a: Artifact, courses: dict[int, Course] | None = None, queue=None) -> dict:
    info = recording_info(a) or {}
    tr = info.get("transcript") or {}
    return {
        **_artifact(a, courses),
        "start": info.get("start"),
        "duration_s": info.get("duration_s"),
        "category": info.get("category"),
        "event_id": info.get("event_id"),
        "transcript_status": tr.get("status"),
        "transcribing": queue.state(a.id) if queue is not None else None,
    }


def _transcript(session: Session, folder: Artifact) -> dict | None:
    """Расшифровка записи: абзацы с таймкодами и метки «возможно задание»; None — её ещё нет."""
    info = (recording_info(folder) or {}).get("transcript")
    if not info:
        return None
    chunks = session.scalars(select(Chunk).where(Chunk.artifact_id == folder.id).order_by(Chunk.position))
    return {
        "status": info.get("status"),
        "source": info.get("source"),
        "model": info.get("model"),
        "language": info.get("language"),
        "error": info.get("error"),
        "markers": info.get("markers") or [],
        "llm": (info.get("llm") or {}).get("tasks"),  # задания, которые нейронка нашла в речи
        "segments": [{"t": (c.locator or {}).get("t", 0), "end": (c.locator or {}).get("end"), "text": c.text or ""}
                     for c in chunks],
    }


@router.get("/recordings/{artifact_id}")
def recording(
    artifact_id: int,
    request: Request,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    folder = session.get(Artifact, artifact_id)
    if folder is None or folder.removed_at is not None or not is_recording(folder):
        raise HTTPException(404, "Записи нет")
    _, courses = _maps(session)
    children = list(session.scalars(select(Artifact).where(Artifact.parent_id == folder.id)))
    videos = recording_videos(session, folder)  # сначала видео/аудио со звуком: у BBB демонстрация экрана беззвучная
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
    q = get_queue(request)
    info = recording_info(folder) or {}
    event_id = info.get("event_id")
    pair_ref = None
    if event_id:
        ev = session.get(Event, event_id)
        if ev is not None:
            pair_ref = {"id": ev.id, "title": ev.title, "starts_at": _aware(ev.starts_at)}
    return {
        **_recording(folder, courses, queue=q),
        "playback": (folder.meta_json or {}).get("playback"),
        "transcript": _transcript(session, folder),
        "summary": info.get("summary"),
        "pair": pair_ref,
        "videos": [_artifact(v) for v in videos],
        "slides": slides,
        # Видео по ссылке из поста: откуда, описание, превью и копия по просьбе
        "external": (folder.meta_json or {}).get("external_video"),
        "upload": (folder.meta_json or {}).get("upload"),
        "thumbnail_id": next((a.id for a in children if (a.meta_json or {}).get("thumbnail") and a.blob_id), None),
        "save": (folder.meta_json or {}).get("save"),
        "whisper_available": q.engine_factory(settings) is not None,
        "llm_available": getattr(request.app.state, "llm_factory", None) is not None or llm_configured(settings),
    }


@router.post("/recordings/{artifact_id}/save")
def recording_save(artifact_id: int, request: Request, session: Session = Depends(get_session)) -> dict:
    """«Сохранить копию видео»: в очередь, и задача копий запускается сразу, если автообновление работает."""
    from monitor.resolvers.video import queue_copy

    folder = session.get(Artifact, artifact_id)
    if folder is None:
        raise HTTPException(404, "Записи нет")
    try:
        save = queue_copy(session, folder)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    session.commit()
    autosync = getattr(request.app.state, "autosync", None)
    if autosync is not None:
        autosync.run_soon("video_copies")
    return {"save": save, "started": autosync is not None}


# --- расписание ---


@router.get("/schedule")
def schedule(start: date | None = None, days: int = 7, session: Session = Depends(get_session),
             v: Viewer = Depends(viewer)) -> dict:
    """Пары и сроки с даты start (по умолчанию сегодня) на days дней и звонки для сетки."""
    first = start or datetime.now(LOCAL_TZ).date()
    begin = _local_start(first)
    now = datetime.now(UTC)
    cal = Calendar(session, v.owner, begin, begin + timedelta(days=min(days, 62)), viewer_id=v.user.id)
    return {
        "bells": [{"n": i + 1, "start": s, "end": e} for i, (s, e) in enumerate(BELLS)],
        "pairs": [cal.pair(r, now) for r in cal.pairs],
        "deadlines": [cal.deadline(r, now) for r in cal.deadlines],
    }


@router.get("/pairs/{event_id}")
def pair_detail(event_id: int, session: Session = Depends(get_session), v: Viewer = Depends(viewer)) -> dict:
    """Пара целиком: ссылка для подключения, а у прошедшей — запись и что было в этот день."""
    event = _own_event(session, v, event_id)
    starts = _aware(event.starts_at)
    for o in session.scalars(select(EventOverride).where(EventOverride.event_id == event_id,
                                                         EventOverride.status.in_(("active", "conflict")))):
        if o.user_id not in (None, v.user.id):
            continue
        if o.fields_json.get("starts_at"):
            starts = datetime.fromisoformat(o.fields_json["starts_at"])  # пару могли перенести на другой день
    day_start, _ = day_bounds(starts)
    cal = Calendar(session, v.owner, day_start, day_start + timedelta(days=1), viewer_id=v.user.id)
    row = next((r for r in cal.pairs if r["id"] == event_id), None)
    if row is None:
        raise HTTPException(404, "Пары нет")
    return cal.pair(row, datetime.now(UTC), details=True)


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


class DeadlineBody(BaseModel):
    title: str
    due_at: datetime
    course_id: int | None = None
    url: str | None = None


def _own_event(session: Session, v: Viewer, event_id: int) -> Event:
    event = session.get(Event, event_id)
    if event is None or event.user_id not in (v.owner.id, v.user.id):
        raise HTTPException(404, "События нет")
    return event


def _who(v: Viewer, event: Event) -> int | None:
    """Чья правка: участник по общему событию правит только у себя, ответственный — для всех."""
    return v.user.id if v.personal and event.user_id == v.owner.id else None


def move_fields(event: Event, body: MoveBody) -> dict[str, Any]:
    fields: dict[str, Any] = {k: val for k, val in body.model_dump(exclude={"note"}).items() if val is not None}
    if "starts_at" in fields and "ends_at" not in fields and event.ends_at:
        fields["ends_at"] = fields["starts_at"] + (_aware(event.ends_at) - _aware(event.starts_at))
    return fields


@router.post("/schedule/{event_id}/cancel")
def schedule_cancel(event_id: int, body: MoveBody | None = None, session: Session = Depends(get_session),
                    v: Viewer = Depends(viewer)) -> dict:
    event = _own_event(session, v, event_id)
    add_override(session, event, "cancel", note=body.note if body else None, user_id=_who(v, event))
    session.commit()
    return {"ok": True, "personal": _who(v, event) is not None}


@router.post("/schedule/{event_id}/move")
def schedule_move(event_id: int, body: MoveBody, session: Session = Depends(get_session),
                  v: Viewer = Depends(viewer)) -> dict:
    event = _own_event(session, v, event_id)
    fields = move_fields(event, body)
    if not fields:
        raise HTTPException(422, "Нечего менять")
    add_override(session, event, "edit", fields, body.note, user_id=_who(v, event))
    session.commit()
    return {"ok": True, "personal": _who(v, event) is not None}


@router.post("/schedule/{event_id}/undo")
def schedule_undo(event_id: int, session: Session = Depends(get_session), v: Viewer = Depends(viewer)) -> dict:
    """Снять правки: участник — свои, ответственный — общие. Добавленное вручную своё событие удаляется."""
    event = _own_event(session, v, event_id)
    who = _who(v, event)
    if event.source_id is None and (event.user_id == v.user.id or v.steward):
        session.delete(event)  # событие, добавленное вручную
    else:
        mine = EventOverride.user_id == who if who is not None else EventOverride.user_id.is_(None)
        for o in session.scalars(select(EventOverride).where(
                EventOverride.event_id == event_id, EventOverride.status.in_(("active", "conflict")), mine)):
            o.status = "undone"
        reevaluate(session, event)
    session.commit()
    return {"ok": True}


@router.post("/schedule")
def schedule_add(body: AddBody, session: Session = Depends(get_session), v: Viewer = Depends(viewer)) -> dict:
    """Ответственный добавляет пару группе, участник — себе."""
    event = Event(user_id=v.owner.id if v.steward else v.user.id, kind="class", meta_json={}, **body.model_dump())
    session.add(event)
    session.commit()
    return {"id": event.id}


@router.post("/deadlines")
def deadline_add(body: DeadlineBody, session: Session = Depends(get_session), v: Viewer = Depends(viewer)) -> dict:
    """Срок, которого нет ни в одном источнике: сказали на паре, написали в MAX. Участник добавляет себе."""
    event = Event(user_id=v.owner.id if v.steward else v.user.id, kind="deadline", title=body.title,
                  starts_at=body.due_at, course_id=body.course_id, meta_json={"url": body.url} if body.url else {})
    session.add(event)
    session.commit()
    return {"id": event.id}


# --- источники ---


@router.get("/sources")
def sources_status(request: Request, session: Session = Depends(get_session),
                   settings: Settings = Depends(get_settings)) -> dict:
    items = dict(session.execute(select(Item.source_id, func.count()).group_by(Item.source_id)).all())
    result = []
    from monitor.api.sources import SYNCING, links_job_state, llm_job_state
    from monitor.connectors import TYPES
    from monitor.processing.run import llm_processing_status

    for s in session.scalars(select(Source).order_by(Source.type, Source.name)):
        cfg = s.config_json or {}
        if cfg.get("removed") or s.type == "llm":
            continue
        courses = [_course(session.get(Course, cs.course_id)) for cs in s.course_links]
        result.append({"id": s.id, "type": s.type, "type_title": TYPES[s.type].title if s.type in TYPES else s.type,
                       "name": s.name, "status": s.last_status, "last_synced_at": _aware(s.last_synced_at),
                       "items": items.get(s.id, 0), "courses": courses, "topics": any(cs.filter_json for cs in s.course_links),
                       "origin": cfg.get("origin", "config"), "paused": bool(cfg.get("paused")),
                       "url": _source_url(s), "syncing": SYNCING.get(s.id),
                       "note": "Посты со стены не забираются: ВК отдаёт стену только после входа в аккаунт. Видео группы забираются."
                       if (s.cursor or {}).get("wall_closed") else None})
    links = Counter((k, st) for k, st in session.execute(select(Link.kind, Link.status)))
    arts = list(session.scalars(select(Artifact).where(Artifact.kind != "folder")))
    files = Counter((a.external_key or "telegram:").split(":", 1)[0] + "|" + a.status for a in arts)
    texts = Counter(((a.meta_json or {}).get("normalized") or {}).get("status", "pending")
                    for a in arts if a.blob_id is not None and a.removed_at is None)
    rec_folders = _recording_folders(session)
    q = get_queue(request)
    _, courses_map = _maps(session)
    uploads = sorted(
        [a for a in rec_folders if "upload" in (a.meta_json or {})],
        key=lambda a: a.created_at or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )[:20]
    links_prompt = {
        "new_count": sum(n for (_, st), n in links.items() if st == "new"),
        "failed_count": sum(n for (_, st), n in links.items() if st == "failed"),
        "auto_resolve_links": bool(settings.auto_resolve_links),
        "job": links_job_state(),
    }
    llm_summary = {**llm_processing_status(session, settings), "job": llm_job_state()}
    return {
        "llm_summary": llm_summary,
        "links_prompt": links_prompt,
        "sources": result,
        "links": [{"kind": k, "status": st, "count": n} for (k, st), n in sorted(links.items())],
        "files": [{"origin": key.split("|")[0], "status": key.split("|")[1], "count": n} for key, n in sorted(files.items())],
        "texts": [{"status": st, "count": n} for st, n in texts.most_common()],
        "transcripts": _transcripts_summary(rec_folders),
        "transcribe_queue": q.active_list(),
        "recent_uploads": [_recording(a, courses_map, queue=q) for a in uploads],
        "whisper_available": q.engine_factory(settings) is not None,
    }


def _source_url(s: Source) -> str | None:
    cfg = s.config_json or {}
    if s.type == "vk" and cfg.get("group"):
        from monitor.connectors.vk import group_ref

        ref = group_ref(str(cfg["group"]))
        return f"https://vk.com/{'club' + ref if ref.isdigit() else ref}"
    return None


def _recording_folders(session: Session) -> list[Artifact]:
    return [a for a in session.scalars(select(Artifact).where(Artifact.kind == "folder", Artifact.removed_at.is_(None)))
            if is_recording(a)]


def _transcripts_summary(recordings: list[Artifact]) -> list[dict]:
    """Сколько записей расшифровано и сколько часов ещё ждёт."""
    counts: Counter = Counter()
    hours: Counter = Counter()
    for rec in recordings:
        info = recording_info(rec) or {}
        status = (info.get("transcript") or {}).get("status", "pending")
        counts[status] += 1
        hours[status] += (info.get("duration_s") or 0) / 3600
    return [{"status": st, "count": n, "hours": round(hours[st], 1)} for st, n in counts.most_common()]
