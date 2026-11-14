"""Расписание пар: импорт из ЛК («как написано») + ручные правки («как на самом деле»).

Импорт перезаписывает только сами события, правки лежат в event_overrides и не затираются.
Итоговое расписание (effective) = события + правки. Если ЛК изменил пару, которую вы правили,
правка становится конфликтом и видна, а не тихо пропадает; если ЛК сам пришёл к тому же — applied.
"""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from html import unescape
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.models import Course, Event, EventOverride, Source, User, utcnow
from monitor.sources_config import CourseCfg, guess_course

# Екатеринбург, без перехода на летнее время
LOCAL_TZ = timezone(timedelta(hours=5))
IMPORTED = ("title", "starts_at", "ends_at", "location", "teacher")
# Звонки УрФУ: сетка расписания на сайте строится по парам, а не по часам
BELLS = [("08:30", "10:00"), ("10:15", "11:45"), ("12:00", "13:30"), ("14:15", "15:45"),
         ("16:00", "17:30"), ("17:40", "19:10"), ("19:15", "20:45")]
SOURCE_TYPE = "lk"
SOURCE_NAME = "ЛК УрФУ: расписание"


@dataclass
class Entry:
    external_id: str
    title: str
    starts_at: datetime
    ends_at: datetime
    kind: str | None  # лекция, практика...
    location: str | None
    teacher: str | None
    npair: str | None


# --- разбор страницы ЛК ---


def parse_week(html: str) -> tuple[list[Entry], int | None, int | None]:
    """Фрагмент /s/schedule/schedule → (пары, startTime предыдущего периода, следующего)."""
    entries = []
    for day, block in _days(html):
        for row in re.findall(r'<tr class="inner-container">(.*?)</tr>', block, flags=re.S):
            event_id = re.search(r'data-event-id="([^"]+)"', row)
            time = re.search(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})", _text(_cell(row, "time")))
            if not event_id or not time:
                continue
            rasp = _cell(row, "rasp")
            infos = [_text(i) for i in re.findall(r'<span class="info">(.*?)</span>', rasp, flags=re.S)]
            teacher = next((i.split(":", 1)[1].strip() for i in infos if i.startswith("Преподаватель")), None)
            rest = [i for i in infos if not i.startswith("Преподаватель")]
            h1, m1, h2, m2 = map(int, time.groups())
            entries.append(
                Entry(
                    external_id=event_id.group(1),
                    title=_text(re.search(r"<strong>(.*?)</strong>", rasp, flags=re.S).group(1)) if "<strong>" in rasp else "",
                    starts_at=datetime(day.year, day.month, day.day, h1, m1, tzinfo=LOCAL_TZ).astimezone(UTC),
                    ends_at=datetime(day.year, day.month, day.day, h2, m2, tzinfo=LOCAL_TZ).astimezone(UTC),
                    kind=rest[0] if rest else None,
                    location=_dedupe(rest[1]) if len(rest) > 1 else None,
                    teacher=teacher,
                    npair=_text(_cell(row, "npair")) or None,
                )
            )
    prev = re.search(r'class="nav prev"[^>]*data-time="(\d+)"', html)
    nxt = re.search(r'class="nav next"[^>]*data-time="(\d+)"', html)
    return entries, int(prev.group(1)) if prev else None, int(nxt.group(1)) if nxt else None


def _days(html: str):
    parts = re.split(r'id="schedule-event-date-(\d{4}-\d{2}-\d{2})"', html)
    for i in range(1, len(parts), 2):
        yield date.fromisoformat(parts[i]), parts[i + 1]


def _cell(row: str, cls: str) -> str:
    m = re.search(rf'<td[^>]*class="{cls}[^"]*"[^>]*>(.*?)</td>', row, flags=re.S)
    return m.group(1) if m else ""


def _text(html: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


def _dedupe(text: str) -> str:
    # В ЛК место иногда задвоено: «BigBlueButton BigBlueButton»
    words = text.split()
    half = len(words) // 2
    return " ".join(words[:half]) if half and words[:half] == words[half:] else text


# --- импорт ---


@dataclass
class ImportStats:
    added: int = 0
    updated: int = 0
    removed: int = 0
    conflicts: int = 0


def ensure_source(session: Session, user: User) -> Source:
    source = session.scalar(select(Source).where(Source.user_id == user.id, Source.type == SOURCE_TYPE))
    if source is None:
        source = Source(user_id=user.id, type=SOURCE_TYPE, name=SOURCE_NAME, config_json={})
        session.add(source)
        session.flush()
    return source


def import_entries(
    session: Session,
    user: User,
    source: Source,
    entries: list[Entry],
    period: tuple[datetime, datetime],
    courses: list[CourseCfg],
) -> ImportStats:
    """Пары за период приводятся к тому, что сейчас в ЛК. Пары периода, которых больше нет, — removed_at."""
    stats = ImportStats()
    existing = {
        e.external_id: e
        for e in session.scalars(select(Event).where(Event.source_id == source.id))
    }
    seen = set()
    for entry in entries:
        seen.add(entry.external_id)
        event = existing.get(entry.external_id)
        values = {
            "title": entry.title,
            "starts_at": entry.starts_at,
            "ends_at": entry.ends_at,
            "location": entry.location,
            "teacher": entry.teacher,
        }
        if event is None:
            event = Event(user_id=user.id, source_id=source.id, external_id=entry.external_id, kind="class", **values)
            session.add(event)
            stats.added += 1
        else:
            changed = snapshot(event) != _iso(values) or event.removed_at is not None
            for key, value in values.items():
                setattr(event, key, value)
            event.removed_at = None
            if changed:
                stats.updated += 1
        event.course_id = event.course_id or _course_id(session, entry.title, courses)
        event.meta_json = {"type": entry.kind, "npair": entry.npair}
    start, end = period
    for external_id, event in existing.items():
        if external_id not in seen and event.removed_at is None and start <= _aware(event.starts_at) < end:
            event.removed_at = utcnow()  # в ЛК пары больше нет
            stats.removed += 1
    session.flush()
    for event in session.scalars(select(Event).where(Event.source_id == source.id)):
        stats.conflicts += sum(1 for o in reevaluate(session, event) if o.status == "conflict")
    return stats


def _course_id(session: Session, title: str, courses: list[CourseCfg]) -> int | None:
    cfg = guess_course(title, courses)
    if cfg is not None:
        return session.scalar(select(Course.id).where(Course.key == cfg.key))
    # Курсы, созданные из eLearn, в sources.yaml нет: ищем по точному названию
    return session.scalar(select(Course.id).where(Course.name == title).limit(1))


# --- правки ---


def snapshot(event: Event) -> dict[str, Any]:
    return _iso({k: getattr(event, k) for k in IMPORTED})


def add_override(session: Session, event: Event, action: str, fields: dict[str, Any] | None = None, note: str | None = None,
                 user_id: int | None = None) -> EventOverride:
    """user_id — личная правка участника группы (видна только ему); пусто — правка для всей группы."""
    override = EventOverride(
        event_id=event.id, action=action, fields_json=_iso(fields or {}), base_json=snapshot(event), note=note,
        user_id=user_id,
    )
    session.add(override)
    session.flush()
    return override


def reevaluate(session: Session, event: Event) -> list[EventOverride]:
    """Сверяет правки с тем, что сейчас пришло из ЛК."""
    overrides = list(
        session.scalars(
            select(EventOverride).where(EventOverride.event_id == event.id, EventOverride.status.in_(("active", "conflict")))
        )
    )
    current = snapshot(event)
    for o in overrides:
        if o.action == "cancel" and event.removed_at is not None:
            o.status = "applied"  # ЛК сам убрал пару
        elif o.action == "edit" and all(current.get(k) == v for k, v in o.fields_json.items()):
            o.status = "applied"  # ЛК сам исправил так же
        elif current != o.base_json:
            o.status = "conflict"  # ЛК поменял пару иначе, чем правка
        else:
            o.status = "active"
    return overrides


def effective(session: Session, user: User, start: datetime, end: datetime, kind: str = "class",
              viewer_id: int | None = None) -> list[dict[str, Any]]:
    """Итоговые события за период (пары или сроки): из источников и ручные, поверх них правки.

    user — владелец данных группы; viewer_id — участник: его личные события и правки накладываются сверху,
    а сроки задач, которые он у себя отметил сделанными или «не задание», не показываются.
    """
    from monitor.models import TaskState

    result = []
    owners = {user.id} | ({viewer_id} if viewer_id else set())
    events = session.scalars(select(Event).where(Event.user_id.in_(owners), Event.kind == kind).order_by(Event.starts_at))
    personal = viewer_id is not None and viewer_id != user.id
    states = {}
    if personal and kind == "deadline":
        states = {s.task_id: s for s in session.scalars(select(TaskState).where(TaskState.user_id == viewer_id))}
    for event in events:
        row = {"id": event.id, "kind": event.kind, **{k: getattr(event, k) for k in IMPORTED}, "course_id": event.course_id,
               "manual": event.source_id is None, "status": "ok", "overrides": [], "meta": event.meta_json or {},
               "task_id": event.task_id}
        if event.removed_at is not None:
            row["status"] = "removed"
        row["mine"] = personal and event.user_id == viewer_id  # своё событие участника
        for o in session.scalars(
            select(EventOverride).where(EventOverride.event_id == event.id, EventOverride.status.in_(("active", "conflict")))
            .order_by(EventOverride.user_id.is_not(None), EventOverride.id)
        ):
            if o.user_id is not None and o.user_id != (viewer_id or user.id):
                continue  # чужая личная правка
            if o.user_id is not None and personal:
                row["mine"] = True
            row["overrides"].append(o.id)
            if o.status == "conflict":
                row["status"] = "conflict"
            if o.action == "cancel":
                row["status"] = "cancelled" if row["status"] != "conflict" else row["status"]
            for key, value in o.fields_json.items():
                row[key] = datetime.fromisoformat(value) if key in ("starts_at", "ends_at") and value else value
        state = states.get(event.task_id) if event.task_id else None
        if state is not None:
            if state.status in ("done", "dismissed"):
                continue  # у себя сделано или «не задание»
            mine = state.fields_json or {}
            if mine.get("deadline"):
                row["starts_at"], row["mine"] = datetime.fromisoformat(mine["deadline"]), True
            if mine.get("title"):
                row["title"] = mine["title"]
        if start <= _aware(row["starts_at"]) < end:
            result.append(row)
    result.sort(key=lambda r: _aware(r["starts_at"]))
    return result


def _iso(values: dict[str, Any]) -> dict[str, Any]:
    return {k: (_aware(v).isoformat() if isinstance(v, datetime) else v) for k, v in values.items()}


def _aware(value: datetime) -> datetime:
    # SQLite возвращает время без пояса; храним всегда UTC
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
