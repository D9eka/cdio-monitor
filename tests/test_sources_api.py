"""Источники с сайта: типы и формы, добавить, курс с пересчётом, пауза, удалить, загрузка экспорта, sources.yaml их не трогает."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from monitor.api import deps
from monitor.api import sources as sources_api
from monitor.api.app import app
from monitor.config import Settings
from monitor.db import Base, make_engine, make_session_factory
from monitor.models import Item, Source
from monitor.sources_config import SourcesFile, apply_sources, ensure_owner

EXPORT = Path(__file__).parent / "fixtures" / "telegram_export" / "result.json"
CFG = {"program": {"code": "x", "name": "x"},
       "courses": [{"key": "pss", "name": "Проектирование сложных систем", "short_name": "ПСС"},
                   {"key": "psi", "name": "Практики системной инженерии", "short_name": "ПСИ"}],
       "sources": [{"type": "telegram", "name": "Чат", "chat_id": 1, "courses": ["pss"]}]}


@pytest.fixture
def client(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{(tmp_path / 'api.db').as_posix()}")
    Base.metadata.create_all(engine)
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", vk_service_token="t")
    factory = make_session_factory(engine)
    with factory() as s:
        apply_sources(s, SourcesFile.model_validate(CFG))
        ensure_owner(s, None)
        s.commit()

    async def describe(settings, session, source):
        return {"name": "Системная инженерия УрФУ", "id": 123, "closed": False}

    monkeypatch.setattr(sources_api, "_describe", describe)
    monkeypatch.setattr(sources_api, "_sync_in_background", lambda request, source_id: None)

    def session_override():
        with factory() as session:
            yield session

    app.dependency_overrides[deps.get_session] = session_override
    app.dependency_overrides[deps.settings] = lambda: settings
    yield TestClient(app), factory
    app.dependency_overrides.clear()
    engine.dispose()


def courses(factory) -> dict[str, int]:
    with factory() as s:
        from monitor.models import Course

        return {c.key: c.id for c in s.scalars(select(Course))}


def test_types_have_forms(client):
    api, _ = client
    types = {t["type"]: t for t in api.get("/api/source-types").json()}
    assert set(types) == {"telegram", "vk"}  # eLearn находит курсы сам, с сайта не добавляется
    assert [f["name"] for f in types["vk"]["fields"]] == ["group"] and types["vk"]["access"] == "token"
    assert {f["name"]: f["type"] for f in types["telegram"]["fields"]} == {"name": "text", "chat_id": "number"}


def test_add_vk_group_set_course_pause_delete(client):
    api, factory = client
    c = courses(factory)
    resp = api.post("/api/sources", json={"type": "vk", "fields": {"group": "vk.com/se_urfu"}, "course_id": c["psi"]})
    assert resp.status_code == 200 and resp.json()["name"] == "Системная инженерия УрФУ"
    sid = resp.json()["id"]
    assert api.post("/api/sources", json={"type": "vk", "fields": {"group": "vk.com/se_urfu"}}).status_code == 409
    assert api.post("/api/sources", json={"type": "vk", "fields": {}}).status_code == 400

    listed = {s["id"]: s for s in api.get("/api/sources").json()["sources"]}
    assert listed[sid]["courses"][0]["key"] == "psi" and listed[sid]["origin"] == "site"
    assert listed[sid]["url"] == "https://vk.com/se_urfu"

    assert api.patch(f"/api/sources/{sid}", json={"course_id": c["pss"], "paused": True}).json() == {"ok": True}
    listed = {s["id"]: s for s in api.get("/api/sources").json()["sources"]}
    assert listed[sid]["courses"][0]["key"] == "pss" and listed[sid]["paused"] is True

    api.delete(f"/api/sources/{sid}")
    assert sid not in {s["id"] for s in api.get("/api/sources").json()["sources"]}

    # sources.yaml при следующем sync не трогает источник с сайта и правку курса у своего источника
    with factory() as s:
        chat = s.scalar(select(Source).where(Source.name == "Чат"))
        chat_id = chat.id
    api.patch(f"/api/sources/{chat_id}", json={"course_id": c["psi"], "paused": True})
    with factory() as s:
        apply_sources(s, SourcesFile.model_validate(CFG))
        s.commit()
        chat = s.get(Source, chat_id)
        assert [cs.course_id for cs in chat.course_links] == [c["psi"]] and chat.config_json["paused"] is True
        assert s.get(Source, sid).config_json["removed"] is True


def test_telegram_chat_from_site_and_export_upload(client):
    api, factory = client
    sid = api.post("/api/sources", json={"type": "telegram", "fields": {"name": "Общий чат"}}).json()["id"]
    resp = api.post(f"/api/sources/{sid}/telegram-export",
                    files=[("files", ("Export/result.json", EXPORT.read_bytes(), "application/json"))])
    assert resp.status_code == 200, resp.text
    assert resp.json()["new"] > 0
    with factory() as s:
        src = s.get(Source, sid)
        assert src.config_json["chat_id"] and len(s.scalars(select(Item).where(Item.source_id == sid)).all()) == resp.json()["new"]
    again = api.post(f"/api/sources/{sid}/telegram-export", files=[("files", ("result.json", EXPORT.read_bytes(), "application/json"))])
    assert again.json()["new"] == 0  # повторная загрузка без дублей
    bad = api.post(f"/api/sources/{sid}/telegram-export", files=[("files", ("x.txt", b"hi", "text/plain"))])
    assert bad.status_code == 400 and "result.json" in bad.json()["detail"]


def test_safe_paths():
    assert sources_api._safe_rel("../../etc/passwd") == Path("etc/passwd")
    assert sources_api._safe_rel("C:/Windows/x") == Path("Windows/x")
    assert sources_api._safe_rel("Export/photos/a.jpg") == Path("Export/photos/a.jpg")


def test_access_lists_vk_key_even_without_groups(client):
    api, _ = client
    vk = next(a for a in api.get("/api/access").json() if a["kind"] == "vk")
    assert vk["method"] == "token" and vk["needed"] is False  # окно «Нужен вход» его не покажет
    assert api.post("/api/access/telegram/login").status_code == 400  # Telegram только в терминале
