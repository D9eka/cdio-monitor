"""История изменений постов и «откуда взято»: сравнение версий, лента, происхождение поста и файла."""

import json
import sqlite3
import warnings
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from monitor.api import deps
from monitor.api.app import app
from monitor.connectors.base import RawAttachment, RawItem
from monitor.db import Base, make_engine, make_session_factory
from monitor.ingest import save_items
from monitor.models import Artifact, ArtifactEvent, ArtifactSource, Blob, Item, Link, Source
from monitor.revisions import diff, history, summarize
from monitor.sources_config import SourcesFile, apply_sources, ensure_owner

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    from fastapi.testclient import TestClient

NOW = datetime(2026, 11, 13, 9, 0, tzinfo=UTC)
V1 = "Задание «Эссе»\nСрок сдачи: 16.10.2026 23:59\n\nНаписать эссе на 3 страницы."
V2 = "Задание «Эссе»\nСрок сдачи: 20.10.2026 23:59\n\nНаписать эссе на 5 страниц.\nПрислать в eLearn."


def test_diff_names_what_changed():
    changes = diff(V1, V2)
    kinds = [(c.kind, c.label) for c in changes]
    assert ("changed", "Срок сдачи") in kinds and ("added", None) in kinds
    deadline = next(c for c in changes if c.label == "Срок сдачи")
    assert (deadline.before, deadline.after) == ("Срок сдачи: 16.10.2026 23:59", "Срок сдачи: 20.10.2026 23:59")
    assert summarize(changes) == "изменилось: Срок сдачи; изменено строк: 1; добавлено строк: 1"
    assert summarize(diff(V1, V1)) == "текст не изменился"


def test_history_follows_revision_key_not_topic(session):
    [chat] = apply_sources(session, SourcesFile.model_validate(
        {"program": {"code": "x", "name": "x"}, "sources": [{"type": "telegram", "name": "Чат", "chat_id": 1}]}))
    save_items(session, chat, [
        RawItem("a1", NOW - timedelta(days=2), text=V1, revision_key="mod:5"),
        RawItem("a2", NOW, text=V2, revision_key="mod:5"),
        RawItem("t1", NOW, text="Сообщение в той же теме", thread_id="mod:5"),  # тема, не версия
    ])
    latest = session.scalar(select(Item).where(Item.external_id == "a2"))
    versions = history(session, latest)
    assert [v.text for v in versions] == [V1, V2]
    assert versions[0].changes == [] and versions[1].summary.startswith("изменилось: Срок сдачи")
    lone = session.scalar(select(Item).where(Item.external_id == "t1"))
    assert [v.id for v in history(session, lone)] == [lone.id]


def test_migration_fills_revision_key_and_edited_at(tmp_path):
    from test_recordings import upgrade_db_to

    from monitor.db import upgrade_db

    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    upgrade_db_to(url, "0008")
    con = sqlite3.connect(tmp_path / "m.db")
    con.execute("insert into users (id, role, settings_json) values (1, 'student', '{}')")
    con.execute("insert into sources (id, user_id, type, name, config_json) values (1, 1, 'elearn', 'Курс', '{}')")
    con.execute("insert into sources (id, user_id, type, name, config_json) values (2, 1, 'telegram', 'Чат', '{}')")
    con.execute("insert into items (id, source_id, external_id, thread_id, created_at, fetched_at) "
                "values (1, 1, 'assign:7:1', 'mod:12', '2026-11-01', '2026-11-01')")
    con.execute("insert into items (id, source_id, external_id, thread_id, raw_json, created_at, fetched_at) "
                "values (2, 2, '55', '24', ?, '2026-11-01', '2026-11-01')",
                (json.dumps({"export": {"edited_unixtime": "1789042437"}}),))
    con.commit()
    con.close()

    upgrade_db(url)
    con = sqlite3.connect(tmp_path / "m.db")
    rows = {r[0]: r[1:] for r in con.execute("select id, revision_key, edited_at from items")}
    assert rows[1] == ("mod:12", None)  # у eLearn тема и была ключом версий
    assert rows[2][0] is None and rows[2][1].startswith("2026-09-10")  # у Telegram тема — не версия


# --- API: лента и происхождение ---


@pytest.fixture
def client(tmp_path):
    engine = make_engine(f"sqlite:///{(tmp_path / 'api.db').as_posix()}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as s:
        cfg = {"program": {"code": "x", "name": "x"},
               "courses": [{"key": "psi", "name": "Практики системной инженерии", "short_name": "ПСИ"}],
               "sources": [{"type": "telegram", "name": "Маги", "chat_id": 1, "topics": {24: "psi"}}]}
        [chat] = apply_sources(s, SourcesFile.model_validate(cfg))
        ensure_owner(s, None)
        elearn = Source(user_id=1, type="elearn", name="eLearn ПСИ", config_json={})
        s.add(elearn)
        s.flush()
        s.add(chat.course_links[0].__class__(course_id=chat.course_links[0].course_id, source_id=elearn.id))
        s.flush()
        save_items(s, elearn, [RawItem("assign:7:1", NOW - timedelta(days=3), text=V1, revision_key="mod:12", url="https://e/7"),
                               RawItem("assign:7:2", NOW - timedelta(days=1), text=V2, revision_key="mod:12", url="https://e/7")])
        save_items(s, chat, [
            RawItem("100", NOW - timedelta(days=2), text="Методичка https://disk.yandex.ru/d/AAA", thread_id="24",
                    author="Rama", url="https://t.me/c/1/100", edited_at=NOW - timedelta(days=1),
                    attachments=[RawAttachment("photo", "photo_1.jpg")]),
            RawItem("101", NOW - timedelta(hours=1), text="Спасибо!", thread_id="24", reply_to_external_id="100"),
        ])
        msg = s.scalar(select(Item).where(Item.external_id == "100"))
        link = msg.links[0]
        link.status = "resolved"
        blob = Blob(sha256="b" * 64, size=3, storage_path="x")
        s.add(blob)
        s.flush()
        folder = Artifact(external_key="yadisk:f", kind="folder", title="Материалы", status="stored", meta_json={})
        s.add(folder)
        s.flush()
        doc = Artifact(external_key="yadisk:f/doc", kind="document", title="Методичка.pdf", status="stored",
                       blob_id=blob.id, parent_id=folder.id, meta_json={})
        copy = Artifact(external_key="elearn:h/doc", kind="document", title="Методичка (1).pdf", status="stored",
                        blob_id=blob.id, meta_json={})
        s.add_all([doc, copy])
        s.flush()
        s.add(ArtifactSource(artifact_id=folder.id, source_id=chat.id, item_id=msg.id, link_id=link.id))
        s.add(ArtifactEvent(artifact_id=doc.id, kind="renamed", details_json={"old_title": "metodichka.pdf"}))
        s.commit()
        ids = {"msg": msg.id, "reply": s.scalar(select(Item.id).where(Item.external_id == "101")),
               "doc": doc.id, "copy": copy.id, "course": chat.course_links[0].course_id}

    def session_override():
        with factory() as session:
            yield session

    app.dependency_overrides[deps.get_session] = session_override
    yield TestClient(app), ids
    app.dependency_overrides.clear()
    engine.dispose()


def test_feed_shows_latest_version_with_count(client):
    c, ids = client
    feed = c.get(f"/api/courses/{ids['course']}/feed").json()
    assignments = [i for i in feed["items"] if i["text"].startswith("Задание")]
    assert len(assignments) == 1 and assignments[0]["text"] == V2 and assignments[0]["revisions"] == 2
    assert feed["total"] == 3  # задание одной карточкой + два сообщения
    edited = next(i for i in feed["items"] if i["id"] == ids["msg"])
    assert edited["edited_at"] and edited["revisions"] == 1

    hist = c.get(f"/api/items/{assignments[0]['id']}/history").json()
    assert [v["summary"] for v in hist["versions"]][1].startswith("изменилось: Срок сдачи")


def test_item_origin(client):
    c, ids = client
    origin = c.get(f"/api/items/{ids['msg']}/origin").json()
    assert origin["source"]["type"] == "telegram" and origin["thread_id"] == "24"
    assert origin["why_course"] == "тема чата №24 закреплена за курсом в sources.yaml"
    assert origin["links"] == [{"url": "https://disk.yandex.ru/d/AAA", "kind": "yadisk", "status": "resolved",
                                "error": None, "files": 1}]
    reply = c.get(f"/api/items/{ids['reply']}/origin").json()
    assert reply["reply_to"]["id"] == ids["msg"] and reply["reply_to"]["author"] == "Rama"
    assert c.get("/api/items/999999/origin").status_code == 404


def test_artifact_origin_inherits_folder_places(client):
    c, ids = client
    origin = c.get(f"/api/artifacts/{ids['doc']}/origin").json()
    [place] = origin["places"]  # у файла своих мест нет — берутся у папки, куда его скачали
    assert place["source"]["name"] == "Маги" and place["link"]["kind"] == "yadisk"
    assert place["item"]["author"] == "Rama" and place["item"]["url"] == "https://t.me/c/1/100"
    assert [p["title"] for p in origin["path"]] == ["Материалы"]
    assert [x["id"] for x in origin["copies"]] == [ids["copy"]]
    assert origin["history"][0]["kind"] == "renamed" and origin["history"][0]["details"]["old_title"] == "metodichka.pdf"
