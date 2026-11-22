"""Пары и сроки для сайта: что идёт сейчас, что впереди, что было на прошедшей паре.

Источники здесь неизвестны: пары и сроки — события календаря (schedule.effective),
записи — документы с meta.recording (artifacts.recording_info), новости — карточки updates.build_cards.
"""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.artifacts import recording_info
from monitor.models import Artifact, Course, Item, Link, Source, User
from monitor.schedule import LOCAL_TZ, effective
from monitor.updates import build_cards, course_ref

# Запись начинают раньше пары, а иногда и позже: окно поиска записи — от этого до конца пары
EARLY_RECORDING = timedelta(minutes=40)
ONLINE_WORDS = ("bigbluebutton", "онлайн", "толк", "дистанц", "ktalk", "гибрид")
GONE = ("cancelled", "removed")
# Что из новостей дня попадает в сводку прошедшей пары
SUMMARY_KINDS = {"assignment", "assignment_changed", "announcement", "files", "teacher_message", "alert"}


def aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def local_day(dt: datetime) -> str:
    return dt.astimezone(LOCAL_TZ).date().isoformat()


def day_bounds(now: datetime) -> tuple[datetime, datetime]:
    local = now.astimezone(LOCAL_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    return local.astimezone(UTC), (local + timedelta(days=1)).astimezone(UTC)


def active_course_ids(session: Session) -> set[int]:
    return {c.id for c in session.scalars(select(Course)) if c.current_status == "active"}


class Calendar:
    """Пары и сроки за период с готовыми данными для ответа API: курсы, записи, оповещения."""

    def __init__(self, session: Session, user: User, start: datetime, end: datetime, course_id: int | None = None,
                 active_only: bool = False, viewer_id: int | None = None):
        self.session = session
        self.courses = {c.id: c for c in session.scalars(select(Course))}
        active = {cid for cid, c in self.courses.items() if c.current_status == "active"}

        def keep(row: dict) -> bool:
            if course_id is not None:
                return row["course_id"] == course_id
            return not active_only or row["course_id"] is None or row["course_id"] in active

        self.pairs = [self._norm(r) for r in effective(session, user, start, end, viewer_id=viewer_id) if keep(r)]
        self.deadlines = [self._norm(r) for r in effective(session, user, start, end, kind="deadline", viewer_id=viewer_id)
                          if keep(r)]
        self._recordings: dict[int, list[tuple[datetime, Artifact]]] | None = None
        self._recordings_by_event: dict[int, list[Artifact]] | None = None
        self._cards: list[dict] | None = None
        self._window = (start, end, course_id)

    @staticmethod
    def _norm(row: dict) -> dict:
        row["starts_at"], row["ends_at"] = aware(row["starts_at"]), aware(row["ends_at"])
        return row

    # --- записи и новости ---

    def _load_recordings(self) -> None:
        if self._recordings is not None:
            return
        self._recordings = defaultdict(list)
        self._recordings_by_event = defaultdict(list)
        for a in self.session.scalars(select(Artifact).where(Artifact.kind == "folder", Artifact.removed_at.is_(None))):
            info = recording_info(a)
            if not info:
                continue
            if info.get("event_id"):
                self._recordings_by_event[int(info["event_id"])].append(a)
            if info.get("start") and a.course_id:
                self._recordings[a.course_id].append((aware(datetime.fromisoformat(info["start"])), a))

    def recordings(self) -> dict[int, list[tuple[datetime, Artifact]]]:
        self._load_recordings()
        assert self._recordings is not None
        return self._recordings

    def recording_for(self, row: dict) -> Artifact | None:
        self._load_recordings()
        assert self._recordings_by_event is not None
        direct = list(self._recordings_by_event.get(row["id"], []))
        if direct:
            direct.sort(key=lambda a: ((recording_info(a) or {}).get("transcript") or {}).get("status") != "ok")
            return direct[0]
        if not row["course_id"]:
            return None
        end = row["ends_at"] or row["starts_at"] + timedelta(minutes=90)
        hits = [a for start, a in self.recordings().get(row["course_id"], [])
                if row["starts_at"] - EARLY_RECORDING <= start <= end]
        # Пару иногда пишут сразу в двух местах (Толк и BBB): лучше та запись, у которой есть расшифровка
        hits.sort(key=lambda a: ((recording_info(a) or {}).get("transcript") or {}).get("status") != "ok")
        return hits[0] if hits else None

    def cards(self) -> list[dict]:
        """Новости за период (плюс день до него для оповещений), считаются один раз."""
        if self._cards is None:
            start, end, course_id = self._window
            self._cards = build_cards(self.session, start - timedelta(days=2), end, course_id)
        return self._cards

    def alerts_for(self, row: dict) -> list[dict]:
        """Оповещения из чатов про курс пары, написанные в день пары или накануне."""
        cid = row["course_id"]
        return [c for c in self.cards() if c["kind"] == "alert" and cid in [x["id"] for x in c.get("courses", [])]
                and timedelta(0) <= row["starts_at"] - c["at"] <= timedelta(hours=36)]

    # --- ответы API ---

    def pair(self, row: dict, now: datetime, details: bool = False) -> dict:
        end = row["ends_at"] or row["starts_at"] + timedelta(minutes=90)
        state = "past" if end <= now else "current" if row["starts_at"] <= now else "upcoming"
        recording = self.recording_for(row) if state != "upcoming" else None
        alerts = self.alerts_for(row)
        result: dict[str, Any] = {
            **{k: row[k] for k in ("id", "title", "location", "teacher", "manual", "status")},
            "kind": "pair", "starts_at": row["starts_at"], "ends_at": row["ends_at"],
            "course": course_ref(self.courses.get(row["course_id"])), "edited": bool(row["overrides"]), "mine": bool(row.get("mine")),
            "state": state, "online": is_online(row["location"]) or bool(alerts),
            "alert": alerts[0]["title"] if alerts else None,
            "recording": _recording_brief(self.session, recording) if recording else None,
        }
        if details or state == "current":
            # Ссылку на комнату даём только онлайн-паре: у очной она была бы старой и чужой
            result["join_url"] = self.join_url(row, alerts) if state != "past" and result["online"] else None
        if details and state == "past":
            result["summary"] = self.summary(row)
        return result

    def deadline(self, row: dict, now: datetime) -> dict:
        meta = row.get("meta") or {}
        history = meta.get("history") or []
        return {
            "id": row["id"], "kind": "deadline", "title": row["title"], "due_at": row["starts_at"],
            "course": course_ref(self.courses.get(row["course_id"])), "url": meta.get("url"),
            "post_id": meta.get("item_id"),  # наша копия задания, откуда срок
            "status": row["status"], "manual": row["manual"], "edited": bool(row["overrides"]), "mine": bool(row.get("mine")),
            "passed": row["starts_at"] <= now, "moved_from": history[-1]["was"] if history else None,
            # Срок задачи, которую нашла нейронка: ссылка на задачу, «проверь» при низкой уверенности, место на паре
            "task_id": row.get("task_id"), "check": bool(meta.get("check")), "recording": meta.get("recording"),
        }

    def join_url(self, row: dict, alerts: list[dict]) -> str | None:
        """Ссылка на комнату: из оповещения о паре, иначе самая свежая из сообщений курса."""
        for alert in alerts:
            url = next((link["url"] for link in alert.get("links", []) if link["kind"] in ("bbb", "tolk")), None)
            if url:
                return url
        if not row["course_id"]:
            return None
        found = self.session.execute(
            select(Link.url).join(Item, Item.id == Link.item_id)
            .where(Item.course_id == row["course_id"], Link.kind.in_(("bbb", "tolk")), Link.status == "skipped")
            .order_by(Item.created_at.desc()).limit(1)
        ).first()
        return found[0] if found else None

    def summary(self, row: dict) -> list[dict]:
        """Что было вокруг пары: новости курса за день пары. Пересказ самой пары появится с расшифровкой."""
        day = local_day(row["starts_at"])
        return [c for c in self.cards()
                if c["kind"] in SUMMARY_KINDS and c["course"] and c["course"]["id"] == row["course_id"]
                and (c["day"] == day or c in self.alerts_for(row))]


def is_online(location: str | None) -> bool:
    return any(w in (location or "").lower() for w in ONLINE_WORDS)


def _recording_brief(session: Session, art: Artifact) -> dict:
    info = recording_info(art) or {}
    children = session.scalars(select(Artifact).where(Artifact.parent_id == art.id))
    slides = sum(1 for a in children if "slide" in (a.meta_json or {}) and a.kind != "document")
    transcript = info.get("transcript") or {}
    return {"id": art.id, "title": art.title, "start": info.get("start"), "duration_s": info.get("duration_s"),
            "slides": slides, "transcript": transcript.get("status") == "ok",
            "markers": len(transcript.get("markers") or [])}


# --- главная ---


def today_block(session: Session, user: User, now: datetime, days_ahead: int = 7, viewer_id: int | None = None) -> dict:
    """«Прямо сейчас» про сегодняшний день и отдельные ближайшие события на неделю."""
    today_start, today_end = day_bounds(now)
    cal = Calendar(session, user, today_start, today_start + timedelta(days=days_ahead + 1), active_only=True,
                   viewer_id=viewer_id)
    pairs = [r for r in cal.pairs if r["status"] not in GONE]
    deadlines = [r for r in cal.deadlines if r["status"] not in GONE]

    today_pairs = [r for r in pairs if r["starts_at"] < today_end]
    current = next((r for r in today_pairs if r["starts_at"] <= now < (r["ends_at"] or r["starts_at"])), None)
    upcoming_today = [r for r in today_pairs if r["starts_at"] > now]
    shown = current or (upcoming_today[0] if upcoming_today else None)
    today_deadlines = [r for r in deadlines if now < r["starts_at"] < today_end]

    if current:
        state = "current"
    elif shown:
        state = "next"
    elif today_pairs:
        state = "done"
    elif today_deadlines:
        state = "deadlines"
    else:
        state = "free"

    pair = None
    if shown is not None:
        pair = cal.pair(shown, now, details=True)
        pair["minutes_left"] = int(((shown["ends_at"] or shown["starts_at"]) - now).total_seconds() // 60)
        pair["minutes_to_start"] = int((shown["starts_at"] - now).total_seconds() // 60)

    limit = now + timedelta(days=days_ahead)
    upcoming = [cal.pair(r, now) for r in pairs if now < r["starts_at"] < limit and r is not shown]
    upcoming += [cal.deadline(r, now) for r in deadlines if now < r["starts_at"] < limit and r not in today_deadlines]
    upcoming.sort(key=lambda e: e["starts_at"] if e["kind"] == "pair" else e["due_at"])
    return {
        "now": {"state": state, "pair": pair, "pairs_today": len(today_pairs),
                "deadlines": [cal.deadline(r, now) for r in today_deadlines]},
        "upcoming": upcoming,
    }


def needs_login(session: Session) -> list[dict]:
    """Источники, которым нужен повторный вход: без этого автообновление их не заберёт."""
    rows = session.scalars(select(Source).where(Source.last_status == "auth_expired"))
    types = {}
    for s in rows:
        types.setdefault(s.type, s.name)
    commands = {"elearn": "monitor elearn login", "lk": "monitor lk login", "telegram": "monitor login"}
    return [{"type": t, "name": name, "command": commands.get(t)} for t, name in types.items()]
