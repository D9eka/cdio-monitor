"""Что нового: карточки для главной, сводки по дням и (потом) дайджеста бота.

Карточки собираются правилами из уже собранного, без LLM: записи пар, задания и объявления
eLearn, файлы курсов, оповещения о парах из чатов, сообщения преподавателей. Обычная болтовня
в чатах сюда не попадает: отделять важное от неё будет LLM (этап 11).

День карточки — по содержимому (дата пары, публикации, сообщения), а не по времени скачивания.
"""

import re
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from monitor.models import Artifact, ArtifactVersion, Course, Item, Link, Source, User
from monitor.schedule import LOCAL_TZ, effective

RECORDING_PREFIXES = ("bbb:", "tolk:")
CHANGE_WORDS = re.compile(
    r"онлайн|офлайн|оффлайн|очно|дистанц|гибрид|перен[её]с|переносит|отмен|не будет|аудитори|замен|bbb|ktalk|толк|ссылк\w* на пару",
    re.I,
)
TIME_WORDS = re.compile(
    r"сегодня|завтра|послезавтра|на этой неделе|на следующей неделе|с этой недели"
    r"|в (понедельник|вторник|среду|четверг|пятницу|субботу|воскресенье)|по (понедельникам|вторникам|средам|четвергам|пятницам|субботам)"
    r"|\b\d{1,2}[:.]\d{2}\b|\b\d{1,2}\s+(январ|феврал|март|апрел|ма[яй]|июн|июл|август|сентябр|октябр|ноябр|декабр)",
    re.I,
)


# --- курсы и преподаватели ---


class CourseIndex:
    """Узнаёт курсы по упоминаниям: название, сокращение, фамилия преподавателя в любом падеже."""

    def __init__(self, courses: list[Course]):
        self.courses = {c.id: c for c in courses}
        self.stems = {}
        for c in courses:
            if c.teacher:
                surname = c.teacher.split()[0].lower()
                # «Кулемин» → «кулем»: ловит «Кулемина», «Кулеминым»; «Шолина» → «шоли»: «Шолиной»
                self.stems[c.id] = surname[: max(4, len(surname) - 2)]

    def mentioned(self, text: str) -> list[int]:
        low = text.lower()
        words = re.findall(r"\w+", low)
        found = []
        for cid, c in self.courses.items():
            names = [n.lower() for n in [c.short_name, *(c.aliases or [])] if n and len(n) >= 2]
            if c.name and c.name.lower() in low or any(n in words for n in names):
                found.append(cid)
            elif cid in self.stems and any(w.startswith(self.stems[cid]) for w in words):
                found.append(cid)
        return found

    def teacher_course(self, author: str | None) -> int | None:
        """Курс, преподаватель которого — автор сообщения. Студенты и неизвестные — None."""
        if not author:
            return None
        words = re.findall(r"\w+", author.lower())
        hits = [cid for cid, stem in self.stems.items() if any(w.startswith(stem) for w in words)]
        return hits[0] if len(hits) == 1 else None


def is_alert(text: str | None, item_course: int | None, index: CourseIndex) -> list[int]:
    """Курсы, к которым относится оповещение о парах, или [] если это не оповещение.

    Нужны: упоминание курса (или сообщение в теме курса), признак изменения и указание времени,
    и это не вопрос. «Сегодня пары Кулемина и Шолиной онлайн» — да; «типо коллоквиум онлайн ?» — нет.
    """
    if not text or "?" in text or len(text) > 600:
        return []
    if not CHANGE_WORDS.search(text) or not TIME_WORDS.search(text):
        return []
    courses = index.mentioned(text)
    if not courses and item_course is not None:
        courses = [item_course]
    return courses


# --- карточки ---


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _iso_dt(value: str | None) -> datetime | None:
    return _aware(datetime.fromisoformat(value)) if value else None


def _day(dt: datetime) -> str:
    return dt.astimezone(LOCAL_TZ).date().isoformat()


def _course_ref(c: Course | None) -> dict | None:
    return {"id": c.id, "name": c.name, "short": c.short_name or c.name} if c else None


def _card(kind: str, at: datetime, course: Course | None, title: str, **extra: Any) -> dict:
    return {"kind": kind, "at": at, "day": _day(at), "course": _course_ref(course), "title": title,
            "teacher": course.teacher if course else None, **extra}


def build_cards(session: Session, start: datetime, end: datetime, course_id: int | None = None) -> list[dict]:
    courses = list(session.scalars(select(Course)))
    by_id = {c.id: c for c in courses}
    index = CourseIndex(courses)
    cards: list[dict] = []

    def within(dt: datetime | None) -> bool:
        return dt is not None and start <= dt < end

    # Записи пар и файлы
    artifacts = list(session.scalars(select(Artifact)))
    recordings = {a.id: a for a in artifacts if a.kind == "folder" and (a.external_key or "").startswith(RECORDING_PREFIXES)}
    folders = {a.id: a for a in artifacts if a.kind == "folder"}
    versions = dict(session.execute(select(ArtifactVersion.artifact_id, func.count()).group_by(ArtifactVersion.artifact_id)).all())
    for rec in recordings.values():
        meta = rec.meta_json or {}
        at = _iso_dt(meta.get("start")) or _aware(rec.modified_at)
        if within(at) and rec.removed_at is None:
            cards.append(_card("recording", at, by_id.get(rec.course_id), rec.title or "Запись пары",
                               target={"type": "recording", "id": rec.id}, duration_s=meta.get("duration_s")))

    groups: dict[tuple, list[Artifact]] = defaultdict(list)
    for a in artifacts:
        if a.kind == "folder" or a.parent_id in recordings or a.blob_id is None or a.removed_at is not None:
            continue
        at = _aware(a.modified_at)
        if not within(at):
            continue
        parent = folders.get(a.parent_id)
        updated = versions.get(a.id, 0) > 1
        origin = (a.external_key or "telegram:").split(":", 1)[0]
        groups[(_day(at), a.course_id, parent.title if parent else None, updated, origin)].append(a)
    for (_, cid, folder, updated, origin), files in groups.items():
        files.sort(key=lambda a: a.title or "")
        at = max(_aware(a.modified_at) for a in files)
        n = len(files)
        title = f"{'Обновлено' if updated else 'Новых'} файлов: {n}" if n > 1 else (
            f"{'Обновлён' if updated else 'Новый'} файл «{files[0].title}»")
        cards.append(_card("files", at, by_id.get(cid), title, folder=folder, updated=updated, origin=origin,
                           files=[{"id": a.id, "title": a.title, "size": a.size} for a in files[:20]]))

    # Записи: eLearn и чаты
    sources = {s.id: s for s in session.scalars(select(Source))}
    items = list(session.scalars(select(Item).order_by(Item.created_at)))
    seen_threads: dict[tuple, Item] = {}
    for item in items:
        src = sources.get(item.source_id)
        at = _aware(item.created_at)
        prefix = item.external_id.split(":", 1)[0]
        if src and src.type == "elearn" and prefix == "assign":
            key = (item.source_id, item.thread_id)
            previous = seen_threads.get(key)
            seen_threads[key] = item
            if not within(at):
                continue
            card = _assignment(item, previous, by_id.get(item.course_id), at)
            if card:
                cards.append(card)
        elif src and src.type == "elearn" and prefix == "post" and within(at):
            title, _, body = (item.text or "").partition("\n\n")
            cards.append(_card("announcement", at, by_id.get(item.course_id), title.strip() or "Объявление",
                               text=body.strip()[:400], author=item.author, target={"type": "url", "url": item.url}))
        elif src and src.type == "telegram" and within(at):
            alert = is_alert(item.text, item.course_id, index)
            teacher_course = index.teacher_course(item.author)
            if alert:
                cards.append(_card("alert", at, by_id.get(alert[0]), _short(item.text, 200),
                                   courses=[_course_ref(by_id[c]) for c in alert], author=item.author,
                                   links=_links(item), target={"type": "url", "url": item.url}))
            elif teacher_course is not None:
                cards.append(_card("teacher_message", at, by_id.get(teacher_course), _short(item.text, 300),
                                   author=item.author, target={"type": "url", "url": item.url}))

    if course_id is not None:
        cards = [c for c in cards if (c["course"] and c["course"]["id"] == course_id)
                 or any(x["id"] == course_id for x in c.get("courses", []))]
    cards.sort(key=lambda c: c["at"], reverse=True)
    return cards


def _assignment(item: Item, previous: Item | None, course: Course | None, at: datetime) -> dict | None:
    meta = (item.raw_json or {}).get("elearn") or {}
    due = meta.get("duedate")
    due_iso = datetime.fromtimestamp(due, UTC).isoformat() if due else None
    name = meta.get("name") or (item.text or "").split("\n", 1)[0]
    if previous is None:
        return _card("assignment", at, course, name, due=due_iso, target={"type": "url", "url": item.url})
    prev_due = ((previous.raw_json or {}).get("elearn") or {}).get("duedate")
    changes = []
    if prev_due != due:
        changes.append({"field": "срок", "before": datetime.fromtimestamp(prev_due, UTC).isoformat() if prev_due else None,
                        "after": due_iso})
    if (previous.text or "") != (item.text or "") and not changes:
        changes.append({"field": "описание"})
    return _card("assignment_changed", at, course, name, due=due_iso, changes=changes,
                 target={"type": "url", "url": item.url})


def _short(text: str | None, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _links(item: Item) -> list[dict]:
    return [{"url": link.url, "kind": link.kind} for link in item.links]


# --- главная: последнее от преподавателей, сводка по дням ---


TEACHER_KINDS = {"recording", "assignment", "assignment_changed", "announcement", "files", "teacher_message"}


def latest_teacher_actions(session: Session, now: datetime, days: int = 14) -> list[dict]:
    """Самое свежее действие преподавателя по каждому курсу за последние дни."""
    latest: dict[int, dict] = {}
    for card in build_cards(session, now - timedelta(days=days), now + timedelta(days=1)):
        # Файлы считаются действием преподавателя, только если выложены в курс eLearn:
        # ссылку на Диск в чат мог скинуть кто угодно
        if card["kind"] == "files" and card.get("origin") != "elearn":
            continue
        if card["kind"] in TEACHER_KINDS and card["course"] and card["course"]["id"] not in latest:
            latest[card["course"]["id"]] = card
    return sorted(latest.values(), key=lambda c: c["at"], reverse=True)


def daily_digest(session: Session, before: date, days: int = 7, course_id: int | None = None,
                 lookback: int = 120) -> dict:
    """Сводки за дни до before (не включая), только дни, где что-то было; внутри дня — по курсам."""
    end = datetime(before.year, before.month, before.day, tzinfo=LOCAL_TZ).astimezone(UTC)
    cards = build_cards(session, end - timedelta(days=lookback), end, course_id)
    by_day: dict[str, list[dict]] = defaultdict(list)
    for card in cards:
        by_day[card["day"]].append(card)
    result = []
    for day in sorted(by_day, reverse=True)[:days]:
        per_course: dict[Any, list[dict]] = defaultdict(list)
        for card in by_day[day]:
            per_course[card["course"]["id"] if card["course"] else None].append(card)
        groups = [{"course": cs[0]["course"], "cards": cs} for cs in per_course.values()]
        groups.sort(key=lambda g: (g["course"] is None, g["course"]["name"] if g["course"] else ""))
        result.append({"day": day, "count": len(by_day[day]), "groups": groups})
    more = len(by_day) > days
    return {"days": result, "next_before": result[-1]["day"] if result and more else None}


# --- прямо сейчас ---


def now_block(session: Session, user: User, now: datetime) -> dict:
    """Текущая пара, иначе ближайшая сегодня (до 3 часов), иначе следующий учебный день."""
    local = now.astimezone(LOCAL_TZ)
    day_start = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    rows = [r for r in effective(session, user, day_start, day_start + timedelta(days=14))
            if r["status"] not in ("cancelled", "removed")]
    for r in rows:
        r["starts_at"], r["ends_at"] = _aware(r["starts_at"]), _aware(r["ends_at"])

    current = next((r for r in rows if r["starts_at"] <= now < (r["ends_at"] or r["starts_at"])), None)
    upcoming = next((r for r in rows if now < r["starts_at"] and _day(r["starts_at"]) == _day(now)
                     and r["starts_at"] - now <= timedelta(hours=3)), None)
    pair = current or upcoming
    result: dict[str, Any] = {"state": "current" if current else "soon" if upcoming else "none", "pair": None, "next_day": None}
    if pair is not None:
        result["pair"] = _pair_context(session, pair, now)
        return result

    future = [r for r in rows if r["starts_at"] > now and _day(r["starts_at"]) != _day(now)]
    if future:
        first_day = _day(future[0]["starts_at"])
        result["next_day"] = {"day": first_day, "pairs": [_pair_brief(session, r) for r in future if _day(r["starts_at"]) == first_day]}
    return result


def _pair_brief(session: Session, r: dict) -> dict:
    course = session.get(Course, r["course_id"]) if r["course_id"] else None
    return {"id": r["id"], "title": r["title"], "starts_at": r["starts_at"], "ends_at": r["ends_at"],
            "location": r["location"], "teacher": r["teacher"], "course": _course_ref(course), "status": r["status"]}


def _pair_context(session: Session, r: dict, now: datetime) -> dict:
    brief = _pair_brief(session, r)
    cid = r["course_id"]
    alerts = [c for c in build_cards(session, now - timedelta(hours=36), now + timedelta(minutes=1), cid)
              if c["kind"] == "alert"] if cid else []
    join = None
    for alert in alerts:
        join = next((link["url"] for link in alert.get("links", []) if link["kind"] in ("bbb", "tolk")), None)
        if join:
            break
    if join is None and cid:
        join = _room_link(session, cid)
    online = any(w in (r["location"] or "").lower() for w in ("bigbluebutton", "онлайн", "толк", "дистанц")) or bool(alerts)
    last_recording = None
    if cid:
        recs = [a for a in session.scalars(select(Artifact).where(Artifact.course_id == cid, Artifact.kind == "folder"))
                if (a.external_key or "").startswith(RECORDING_PREFIXES)]
        recs.sort(key=lambda a: (a.meta_json or {}).get("start") or "", reverse=True)
        last_recording = {"id": recs[0].id, "start": (recs[0].meta_json or {}).get("start")} if recs else None
    return {**brief, "minutes_left": int(((r["ends_at"] or r["starts_at"]) - now).total_seconds() // 60),
            "minutes_to_start": int((r["starts_at"] - now).total_seconds() // 60),
            "alerts": [{"title": a["title"], "at": a["at"]} for a in alerts],
            "join_url": join if online or join else None, "online": online, "last_recording": last_recording}


def _room_link(session: Session, course_id: int) -> str | None:
    """Самая свежая ссылка на комнату BBB или Толка из сообщений курса (резолверы помечают их skipped)."""
    row = session.execute(
        select(Link.url).join(Item, Item.id == Link.item_id)
        .where(Item.course_id == course_id, Link.kind.in_(("bbb", "tolk")), Link.status == "skipped")
        .order_by(Item.created_at.desc()).limit(1)
    ).first()
    return row[0] if row else None
