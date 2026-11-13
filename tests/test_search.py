"""Поиск: русские окончания, фрагменты, курсы, дубликаты, индекс следит за chunks сам."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select

from monitor.connectors.base import RawItem
from monitor.ingest import save_items
from monitor.models import Artifact, Blob, Chunk, Course
from monitor.normalize.run import index_items
from monitor.search import MARK_END, MARK_START, fts_query, search
from monitor.sources_config import SourcesFile, apply_sources

CFG = {
    "program": {"code": "x", "name": "x"},
    "courses": [{"key": "psi", "name": "Практики системной инженерии", "short_name": "ПСИ"},
                {"key": "old", "name": "Старый курс", "short_name": "СК", "status": "archive"}],
    "sources": [{"type": "telegram", "name": "Чат", "chat_id": 1, "courses": ["psi"]}],
}


@pytest.fixture
def db(session):
    [chat] = apply_sources(session, SourcesFile.model_validate(CFG))
    session.commit()
    return session, chat


def course(session, key) -> int:
    return session.scalar(select(Course.id).where(Course.key == key))


def doc(session, title, texts, course_id=None, blob_sha="a"):
    blob = session.scalar(select(Blob).where(Blob.sha256 == blob_sha * 64))
    if blob is None:
        blob = Blob(sha256=blob_sha * 64, size=1, storage_path="x")
        session.add(blob)
        session.flush()
    art = Artifact(kind="document", title=title, status="stored", blob_id=blob.id, course_id=course_id, meta_json={})
    session.add(art)
    session.flush()
    session.add_all(Chunk(artifact_id=art.id, position=i, locator={"page": i + 1}, text=t) for i, t in enumerate(texts))
    session.flush()
    return art


def test_query_stems_russian_endings():
    assert fts_query("системная инженерия") == '"системн"* "инженер"*'
    assert fts_query("V-модель") == '"модел"*'  # одна буква не сужает поиск
    assert fts_query("  ") is None


def test_finds_other_word_forms_with_page_and_snippet(db):
    session, _ = db
    art = doc(session, "Лекция.pdf", ["Введение", "Основы системной инженерии и V-модель жизненного цикла"],
              course(session, "psi"))
    [hit] = search(session, "системная инженерия")
    assert (hit.type, hit.id, hit.locator) == ("document", art.id, {"page": 2})
    assert f"{MARK_START}системной{MARK_END}" in hit.snippet and hit.course["short"] == "ПСИ"


def test_messages_and_assignment_versions(db):
    session, chat = db
    now = datetime.now(UTC)
    save_items(session, chat, [RawItem("1", now - timedelta(days=1), text="Эссе Кулемину до пятницы"),
                               RawItem("2", now, text="Кто сдал эссе?")])
    index_items(session)
    hits = search(session, "эссе")
    assert {h.type for h in hits} == {"item"} and len(hits) == 2


def test_course_filter_and_archive_last(db):
    session, _ = db
    doc(session, "Старое.pdf", ["эссе эссе эссе"], course(session, "old"), "b")
    doc(session, "Новое.pdf", ["эссе"], course(session, "psi"), "c")
    hits = search(session, "эссе")
    assert [h.title for h in hits] == ["Новое.pdf", "Старое.pdf"]  # архив ниже, даже если совпадение лучше
    assert [h.title for h in search(session, "эссе", course_id=course(session, "old"))] == ["Старое.pdf"]


def test_same_file_in_two_places_is_one_result(db):
    session, _ = db
    doc(session, "Медоуз.pdf", ["Азбука системного мышления Медоуз"], blob_sha="d")
    doc(session, "Медоуз (1).pdf", ["Азбука системного мышления Медоуз"], blob_sha="d")
    assert len(search(session, "Медоуз")) == 1


def test_index_follows_chunks(db):
    session, _ = db
    art = doc(session, "Черновик.txt", ["временный текст"])
    assert len(search(session, "временный")) == 1
    session.execute(delete(Chunk).where(Chunk.artifact_id == art.id))
    assert search(session, "временный") == []


def test_topic_messages_are_separate_but_versions_are_one(db):
    session, chat = db
    now = datetime.now(UTC)
    save_items(session, chat, [
        RawItem("1", now - timedelta(days=2), text="Эссе: тема А", thread_id="24"),  # одна тема форума
        RawItem("2", now - timedelta(days=1), text="Эссе: тема Б", thread_id="24"),
        RawItem("3", now - timedelta(hours=2), text="Задание: эссе до пятницы", revision_key="mod:5"),
        RawItem("4", now, text="Задание: эссе до понедельника", revision_key="mod:5"),  # правка задания
    ])
    index_items(session)
    texts = sorted(h.title for h in search(session, "эссе"))
    assert texts == ["Задание: эссе до понедельника", "Эссе: тема А", "Эссе: тема Б"]
