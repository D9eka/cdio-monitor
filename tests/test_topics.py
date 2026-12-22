"""Темы форума Telegram и привязка их к курсам."""

from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import select

from monitor.connectors.telegram import _reply_and_thread
from monitor.connectors.telegram_export import import_export, load_export
from monitor.models import Artifact, Course, Item
from monitor.sources_config import SourcesFile, apply_sources

FORUM = Path(__file__).parent / "fixtures" / "telegram_export_forum"


def cfg(topics=None, courses=None):
    source = {"type": "telegram", "name": "Маги", "chat_id": -1003955281055}
    if topics is not None:
        source["topics"] = topics
    if courses is not None:
        source["courses"] = courses
    return SourcesFile.model_validate(
        {
            "program": {"code": "27.04.03", "name": "САУ"},
            "courses": [{"key": "pss", "name": "ПСС"}, {"key": "ctup", "name": "ЦТУП"}],
            "sources": [source],
        }
    )


def courses_by_item(session):
    rows = session.execute(
        select(Item.external_id, Course.key).outerjoin(Course, Course.id == Item.course_id)
    ).all()
    return dict(rows)


def test_export_threads_and_replies():
    chat = load_export(FORUM)
    assert chat.topics == {2: "Важное", 24: "[ПСС] Петрова", 29: "[ЦТУП] Сидоров С.С."}  # с учётом переименования

    by_id = {i.external_id: i for i in chat.items}
    assert by_id["40"].thread_id is None  # общая лента
    assert by_id["41"].thread_id == "24"
    assert by_id["41"].reply_to_external_id is None  # ответ на корень темы — не ответ человеку
    assert (by_id["42"].thread_id, by_id["42"].reply_to_external_id) == ("24", "41")
    assert by_id["43"].thread_id == "24"  # цепочка из двух ответов
    assert by_id["44"].thread_id == "29"
    assert by_id["45"].thread_id == "2"
    assert by_id["46"].thread_id is None  # цепочка обрывается


def test_topics_give_courses(session):
    import_export(session, cfg(topics={24: "pss", 29: "ctup"}), load_export(FORUM))
    assert courses_by_item(session) == {
        "40": None,
        "41": "pss",
        "42": "pss",
        "43": "pss",
        "44": "ctup",
        "45": None,  # «Важное» не замаплено
        "46": None,
    }
    pdf = session.scalar(select(Artifact).where(Artifact.title == "ТЗ.pdf"))
    assert session.get(Course, pdf.course_id).key == "pss"


def test_whole_source_course_is_default_for_unmapped_threads(session):
    import_export(session, cfg(topics={29: "ctup"}, courses=["pss"]), load_export(FORUM))
    got = courses_by_item(session)
    assert got["44"] == "ctup"
    assert got["40"] == got["41"] == got["45"] == "pss"


def test_changing_mapping_reassigns_saved_items(session):
    import_export(session, cfg(), load_export(FORUM))
    assert set(courses_by_item(session).values()) == {None}

    apply_sources(session, cfg(topics={24: "pss"}))
    session.commit()
    got = courses_by_item(session)
    assert got["41"] == got["43"] == "pss"
    assert got["44"] is None
    pdf = session.scalar(select(Artifact).where(Artifact.title == "ТЗ.pdf"))
    assert pdf.course_id is not None

    apply_sources(session, cfg())  # маппинг убрали — курс снимается
    session.commit()
    assert set(courses_by_item(session).values()) == {None}


def test_live_reply_header():
    def hdr(msg_id, forum=False, top=None):
        return SimpleNamespace(reply_to_msg_id=msg_id, forum_topic=forum, reply_to_top_id=top)

    assert _reply_and_thread(None) == (None, None)
    assert _reply_and_thread(hdr(5)) == (5, None)  # обычный чат
    assert _reply_and_thread(hdr(24, forum=True)) == (None, 24)  # сообщение в теме
    assert _reply_and_thread(hdr(41, forum=True, top=24)) == (41, 24)  # ответ внутри темы
