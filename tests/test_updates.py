"""Карточки «что нового», оповещения, преподаватели, сводка по дням, «прямо сейчас»."""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from monitor.connectors.base import RawItem
from monitor.ingest import save_items
from monitor.models import Artifact, ArtifactVersion, Blob, Course, Event, Item, Link, Source
from monitor.schedule import LOCAL_TZ, ensure_source
from monitor.sources_config import SourcesFile, apply_sources, ensure_owner
from monitor.updates import CourseIndex, build_cards, daily_digest, is_alert, latest_teacher_actions, now_block

CFG = {
    "program": {"code": "x", "name": "x"},
    "courses": [
        {"key": "psi", "name": "Практики системной инженерии", "short_name": "ПСИ", "teacher": "Кулемин А.Н."},
        {"key": "pss", "name": "Проектирование сложных систем", "short_name": "ПСС", "teacher": "Шолина И.И."},
        {"key": "ekis", "name": "Эффективные коммуникации", "short_name": "ЭКиС", "teacher": "Киреева Н.А."},
    ],
    "sources": [{"type": "telegram", "name": "Общий", "chat_id": 1}],
}
NOW = datetime(2026, 11, 7, 9, 0, tzinfo=UTC)  # 14:00 по Екатеринбургу


@pytest.fixture
def db(session):
    [chat] = apply_sources(session, SourcesFile.model_validate(CFG))
    session.commit()
    return session, chat


def course(session, key) -> Course:
    return session.scalar(select(Course).where(Course.key == key))


def post(session, chat, *messages):
    items = [RawItem(f"m{i}", at, text=text, author=author) for i, (text, at, author) in enumerate(messages)]
    save_items(session, chat, items)
    session.commit()


# --- оповещения ---


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("⏺ Сегодня пары Кулемина и Шолиной онлайн", {"psi", "pss"}),
        ("Сегодня пары Киреевой НА полностью онлайн", {"ekis"}),
        ("Завтра Кулемин АН только онлайн", {"psi"}),
        ("типо коллоквиум онлайн ?", set()),  # вопрос
        ("Походу и Шолина онлайн, а значит и колотка не будет", set()),  # догадка, без времени
        ("Как верифицироваться в Claude", set()),
        ("Спасибо за пару", set()),
    ],
)
def test_alerts(db, text, expected):
    session, _ = db
    index = CourseIndex(list(session.scalars(select(Course))))
    keys = {session.get(Course, cid).key for cid in is_alert(text, None, index)}
    assert keys == expected


def test_alert_in_course_topic_without_names(db):
    session, _ = db
    index = CourseIndex(list(session.scalars(select(Course))))
    pss = course(session, "pss").id
    assert is_alert("Пара онлайн с 14:30", pss, index) == [pss]


def test_teacher_recognized_in_any_case(db):
    session, _ = db
    index = CourseIndex(list(session.scalars(select(Course))))
    assert index.teacher_course("Шолина Ирина") == course(session, "pss").id
    assert index.teacher_course("Иван Студент") is None


# --- карточки ---


def test_chat_cards_only_alerts_and_teachers(db):
    session, chat = db
    post(session, chat,
         ("Сегодня пары Кулемина и Шолиной онлайн", NOW - timedelta(hours=3), "Староста"),
         ("Как верифицироваться в Claude?", NOW - timedelta(hours=2), "Студент"),
         ("Материалы к семинару в папке", NOW - timedelta(hours=1), "Шолина И."))
    cards = build_cards(session, NOW - timedelta(days=1), NOW)
    assert [c["kind"] for c in cards] == ["teacher_message", "alert"]
    assert {c["short"] for c in cards[1]["courses"]} == {"ПСИ", "ПСС"}
    assert cards[0]["course"]["short"] == "ПСС"  # курс по автору-преподавателю, хоть и в общей ленте


def _recording(session, course_id, start, downloaded_at):
    folder = Artifact(external_key=f"bbb:h:{start.isoformat()}", kind="folder", title="Курс", status="stored",
                      course_id=course_id, modified_at=downloaded_at, meta_json={"start": start.isoformat(), "duration_s": 3600})
    session.add(folder)
    session.flush()
    session.add(Artifact(external_key=folder.external_key + ":slide", kind="photo", title="Слайд 1.svg", status="stored",
                         blob_id=_blob(session), parent_id=folder.id, course_id=course_id, modified_at=downloaded_at, meta_json={}))
    session.flush()
    return folder


def _blob(session, sha="a" * 64):
    blob = session.scalar(select(Blob).where(Blob.sha256 == sha))
    if blob is None:
        blob = Blob(sha256=sha, size=1, storage_path="x")
        session.add(blob)
        session.flush()
    return blob.id


def test_recording_is_one_card_dated_by_pair(db):
    session, _ = db
    pss = course(session, "pss").id
    pair = NOW - timedelta(days=3)
    _recording(session, pss, start=pair, downloaded_at=NOW)  # скачали сегодня, пара была 3 дня назад
    cards = build_cards(session, NOW - timedelta(days=7), NOW + timedelta(days=1))
    assert [c["kind"] for c in cards] == ["recording"]  # слайды внутри записи отдельно не показываются
    assert cards[0]["day"] == pair.astimezone(LOCAL_TZ).date().isoformat()


def test_files_grouped_by_course_and_folder(db):
    session, _ = db
    psi = course(session, "psi").id
    folder = Artifact(external_key="elearn:h:mod:1", kind="folder", title="Лекции", status="stored", course_id=psi, meta_json={})
    session.add(folder)
    session.flush()
    for i in range(3):
        session.add(Artifact(external_key=f"elearn:h/{i}.pdf", kind="document", title=f"{i}.pdf", status="stored",
                             blob_id=_blob(session, str(i) * 64), parent_id=folder.id, course_id=psi,
                             modified_at=NOW - timedelta(hours=2), meta_json={}))
    session.flush()
    [card] = build_cards(session, NOW - timedelta(days=1), NOW)
    assert (card["kind"], card["folder"], card["title"], card["origin"]) == ("files", "Лекции", "Новых файлов: 3", "elearn")


def _elearn(session):
    source = Source(user_id=ensure_owner(session, None).id, type="elearn", name="eLearn 1", config_json={})
    session.add(source)
    session.flush()
    return source


def test_assignment_new_and_changed_due(db):
    session, _ = db
    src = _elearn(session)
    psi = course(session, "psi").id
    due1, due2 = int((NOW + timedelta(days=5)).timestamp()), int((NOW + timedelta(days=8)).timestamp())
    for ext, at, due in (("assign:7:1", NOW - timedelta(days=3), due1), ("assign:7:2", NOW - timedelta(hours=1), due2)):
        session.add(Item(source_id=src.id, course_id=psi, external_id=ext, thread_id="mod:12", text="Задание «Эссе»",
                         created_at=at, raw_json={"elearn": {"name": "Эссе", "duedate": due}}))
    session.flush()
    cards = build_cards(session, NOW - timedelta(days=7), NOW)
    assert [c["kind"] for c in cards] == ["assignment_changed", "assignment"]
    [change] = cards[0]["changes"]
    assert change["field"] == "срок" and change["after"] > change["before"]


def test_latest_teacher_action_per_course(db):
    session, chat = db
    pss = course(session, "pss").id
    _recording(session, pss, start=NOW - timedelta(days=4), downloaded_at=NOW)
    post(session, chat, ("Слайды выложу вечером", NOW - timedelta(hours=1), "Шолина И.И."))
    [latest] = latest_teacher_actions(session, NOW)
    assert latest["kind"] == "teacher_message" and latest["course"]["short"] == "ПСС"


def test_yadisk_file_from_chat_is_not_teacher_action(db):
    session, _ = db
    session.add(Artifact(external_key="yadisk:r1", kind="document", title="таблица.xlsx", status="stored",
                         blob_id=_blob(session), course_id=course(session, "pss").id,
                         modified_at=NOW - timedelta(hours=1), meta_json={}))
    session.flush()
    assert latest_teacher_actions(session, NOW) == []


def test_daily_digest_paging(db):
    session, chat = db
    post(session, chat, *[(f"Сегодня пары Кулемина онлайн #{d}", NOW - timedelta(days=d), "Староста") for d in range(6)])
    first = daily_digest(session, NOW.date() + timedelta(days=1), days=4)
    assert [d["count"] for d in first["days"]] == [1, 1, 1, 1]
    assert first["next_before"] == first["days"][-1]["day"]
    rest = daily_digest(session, date.fromisoformat(first["next_before"]), days=4)
    assert len(rest["days"]) == 2 and rest["next_before"] is None
    assert rest["days"][0]["groups"][0]["course"]["short"] == "ПСИ"


# --- прямо сейчас ---


def _pair(session, user, start, minutes=90, title="Практики системной инженерии", location="BigBlueButton"):
    source = ensure_source(session, user)
    session.add(Event(user_id=user.id, source_id=source.id, external_id=start.isoformat(), kind="class", title=title,
                      starts_at=start, ends_at=start + timedelta(minutes=minutes), location=location,
                      course_id=course(session, "psi").id, meta_json={}))
    session.flush()


def test_now_current_pair_with_join_link(db):
    session, chat = db
    user = ensure_owner(session, None)
    _pair(session, user, NOW - timedelta(minutes=30))
    psi = course(session, "psi").id
    save_items(session, chat, [RawItem("room", NOW - timedelta(days=2), text="Комната: https://bbb.urfu.ru/rooms/abc-def/join")])
    session.execute(Item.__table__.update().values(course_id=psi))
    session.execute(Link.__table__.update().values(status="skipped"))  # так резолвер помечает комнаты
    block = now_block(session, user, NOW)
    assert block["state"] == "current" and block["pair"]["minutes_left"] == 60
    assert block["pair"]["join_url"] == "https://bbb.urfu.ru/rooms/abc-def/join"


def test_now_soon_and_next_day(db):
    session, _ = db
    user = ensure_owner(session, None)
    _pair(session, user, NOW + timedelta(hours=2))
    assert now_block(session, user, NOW)["state"] == "soon"
    late = NOW + timedelta(hours=5)  # пара уже прошла, следующая завтра
    _pair(session, user, NOW + timedelta(days=1))
    block = now_block(session, user, late)
    assert block["state"] == "none" and len(block["next_day"]["pairs"]) == 1
