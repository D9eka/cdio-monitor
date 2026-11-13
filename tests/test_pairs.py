"""Сроки из любых источников, пары: что сейчас, что впереди, запись и сводка прошедшей пары."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from monitor.artifacts import is_recording
from monitor.connectors.base import RawItem
from monitor.deadlines import DeadlineIn, upsert_deadlines
from monitor.ingest import save_items
from monitor.models import Artifact, Course, Event, Item, Link, Source
from monitor.pairs import Calendar, needs_login, today_block
from monitor.schedule import add_override, ensure_source
from monitor.sources_config import SourcesFile, apply_sources, ensure_owner

CFG = {
    "program": {"code": "x", "name": "x"},
    "courses": [
        {"key": "psi", "name": "Практики системной инженерии", "short_name": "ПСИ", "teacher": "Кулемин А.Н."},
        {"key": "pss", "name": "Проектирование сложных систем", "short_name": "ПСС", "teacher": "Шолина И.И."},
    ],
    "sources": [{"type": "telegram", "name": "Общий", "chat_id": 1}],
}
NOW = datetime(2026, 11, 7, 9, 0, tzinfo=UTC)  # 14:00 по Екатеринбургу


@pytest.fixture
def db(session):
    [chat] = apply_sources(session, SourcesFile.model_validate(CFG))
    session.commit()
    return session, chat, ensure_owner(session, None)


def course(session, key) -> Course:
    return session.scalar(select(Course).where(Course.key == key))


def pair(session, user, start, key="psi", minutes=90, location="BigBlueButton"):
    source = ensure_source(session, user)
    event = Event(user_id=user.id, source_id=source.id, external_id=start.isoformat(), kind="class",
                  title=course(session, key).name, starts_at=start, ends_at=start + timedelta(minutes=minutes),
                  location=location, course_id=course(session, key).id, meta_json={})
    session.add(event)
    session.flush()
    return event


def deadline(session, user, due, key="psi", title="Эссе"):
    event = Event(user_id=user.id, kind="deadline", title=title, starts_at=due, course_id=course(session, key).id,
                  meta_json={})
    session.add(event)
    session.flush()
    return event


def source(session, user, type_="elearn"):
    s = Source(user_id=user.id, type=type_, name=f"{type_} 1", config_json={})
    session.add(s)
    session.flush()
    return s


# --- сроки ---


def test_upsert_deadlines_is_idempotent_and_tracks_moves(db):
    session, _, user = db
    src = source(session, user, "anything")  # ядру всё равно, откуда срок
    psi = course(session, "psi").id
    due = NOW + timedelta(days=3)
    stats = upsert_deadlines(session, src, [DeadlineIn("d1", "Эссе", due, course_id=psi)])
    assert stats.added == 1
    assert upsert_deadlines(session, src, [DeadlineIn("d1", "Эссе", due, course_id=psi)]).added == 0
    assert session.scalar(select(Event).where(Event.kind == "deadline")).course_id == psi

    moved = upsert_deadlines(session, src, [DeadlineIn("d1", "Эссе", due + timedelta(days=2), course_id=psi)])
    assert moved.moved == 1
    [event] = session.scalars(select(Event).where(Event.kind == "deadline"))
    assert event.meta_json["history"][0]["was"] == due.isoformat()

    assert upsert_deadlines(session, src, []).removed == 1
    assert event.removed_at is not None


def test_deadline_takes_course_and_link_from_its_item(db):
    session, _, user = db
    src = source(session, user)
    item = Item(source_id=src.id, course_id=course(session, "pss").id, external_id="a:1", thread_id="mod:5",
                url="https://e/mod/5", created_at=NOW)
    session.add(item)
    session.flush()
    upsert_deadlines(session, src, [DeadlineIn("assign:5", "Отчёт", NOW + timedelta(days=1), thread_id="mod:5")])
    event = session.scalar(select(Event).where(Event.kind == "deadline"))
    assert event.course_id == item.course_id
    assert event.meta_json == {"url": "https://e/mod/5", "item_id": item.id}


def test_manual_move_of_deadline_conflicts_when_source_moves_it(db):
    session, _, user = db
    src = source(session, user)
    upsert_deadlines(session, src, [DeadlineIn("d1", "Эссе", NOW + timedelta(days=3))])
    event = session.scalar(select(Event).where(Event.kind == "deadline"))
    override = add_override(session, event, "edit", {"starts_at": NOW + timedelta(days=4)})
    upsert_deadlines(session, src, [DeadlineIn("d1", "Эссе", NOW + timedelta(days=5))])
    assert override.status == "conflict"


# --- главная ---


def test_current_pair_with_join_link(db):
    session, chat, user = db
    pair(session, user, NOW - timedelta(minutes=30))
    psi = course(session, "psi").id
    save_items(session, chat, [RawItem("room", NOW - timedelta(days=2), text="Комната: https://bbb.urfu.ru/rooms/abc-def/join")])
    session.execute(Item.__table__.update().values(course_id=psi))
    session.execute(Link.__table__.update().values(status="skipped"))  # так резолвер помечает комнаты
    block = today_block(session, user, NOW)
    assert block["now"]["state"] == "current" and block["now"]["pair"]["minutes_left"] == 60
    assert block["now"]["pair"]["join_url"] == "https://bbb.urfu.ru/rooms/abc-def/join"


def test_next_then_done_today(db):
    session, _, user = db
    pair(session, user, NOW + timedelta(hours=4))  # 18:00, сегодня
    assert today_block(session, user, NOW)["now"]["state"] == "next"
    assert today_block(session, user, NOW + timedelta(hours=6))["now"]["state"] == "done"


def test_free_day_and_deadlines_only(db):
    session, _, user = db
    pair(session, user, NOW + timedelta(days=1))  # завтра — не повод писать про сегодня
    block = today_block(session, user, NOW)
    assert block["now"]["state"] == "free" and block["now"]["pair"] is None
    deadline(session, user, NOW + timedelta(hours=8))  # 22:00 сегодня
    assert today_block(session, user, NOW)["now"]["state"] == "deadlines"


def test_upcoming_events_are_separate(db):
    session, _, user = db
    pair(session, user, NOW + timedelta(days=1))
    pair(session, user, NOW + timedelta(days=1, hours=2), key="pss")
    deadline(session, user, NOW + timedelta(days=2))
    upcoming = today_block(session, user, NOW)["upcoming"]
    assert [e["kind"] for e in upcoming] == ["pair", "pair", "deadline"]
    assert upcoming[2]["title"] == "Эссе"


def test_archived_course_is_hidden_from_today(db):
    session, _, user = db
    pair(session, user, NOW + timedelta(days=1), key="pss")
    course(session, "pss").status_manual = "archive"
    assert today_block(session, user, NOW)["upcoming"] == []


# --- прошедшая пара ---


def recording(session, key, start):
    folder = Artifact(external_key=f"rec:{start.isoformat()}", kind="folder", title="Запись", status="stored",
                      course_id=course(session, key).id,
                      meta_json={"recording": {"start": start.isoformat(), "end": None, "duration_s": 5000}})
    session.add(folder)
    session.flush()
    return folder


def test_past_pair_gets_its_recording_by_time(db):
    session, _, user = db
    start = NOW - timedelta(days=1)
    event = pair(session, user, start)
    rec = recording(session, "psi", start + timedelta(minutes=17))  # включили запись позже начала
    recording(session, "psi", start - timedelta(days=7))  # запись прошлой недели — не эта пара
    recording(session, "pss", start)  # другой курс в то же время
    assert is_recording(rec)
    cal = Calendar(session, user, start - timedelta(hours=1), NOW)
    [row] = cal.pairs
    result = cal.pair(row, NOW, details=True)
    assert result["id"] == event.id and result["state"] == "past"
    assert result["recording"]["id"] == rec.id and result["join_url"] is None
    assert result["summary"] == []


def test_past_pair_summary_has_news_of_that_day(db):
    session, chat, user = db
    start = NOW - timedelta(days=1)
    pair(session, user, start)
    save_items(session, chat, [RawItem("t1", start + timedelta(hours=2), text="Задание к следующей паре в eLearn",
                                       author="Кулемин А.Н.")])
    cal = Calendar(session, user, start - timedelta(hours=1), NOW)
    summary = cal.pair(cal.pairs[0], NOW, details=True)["summary"]
    assert [c["kind"] for c in summary] == ["teacher_message"]


def test_needs_login(db):
    session, _, user = db
    source(session, user).last_status = "auth_expired"
    assert needs_login(session) == [{"type": "elearn", "name": "elearn 1", "command": "monitor elearn login"}]


def test_recording_with_transcript_is_preferred(db):
    session, _, user = db
    start = NOW - timedelta(days=1)
    pair(session, user, start)
    recording(session, "psi", start)  # Толк без расшифровки
    with_text = recording(session, "psi", start + timedelta(minutes=17))
    with_text.meta_json = {"recording": {**with_text.meta_json["recording"], "transcript": {"status": "ok"}}}
    session.flush()
    cal = Calendar(session, user, start - timedelta(hours=1), NOW)
    assert cal.pair(cal.pairs[0], NOW)["recording"]["id"] == with_text.id
