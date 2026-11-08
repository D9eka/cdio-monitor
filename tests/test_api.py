"""API сайта: разделы, файлы с Range, правки расписания."""

import warnings
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from monitor.api import deps
from monitor.api.app import HOST, app
from monitor.config import Settings
from monitor.connectors.base import RawItem
from monitor.db import Base, make_engine, make_session_factory
from monitor.ingest import save_items
from monitor.models import Artifact, Blob, Event
from monitor.schedule import LOCAL_TZ, ensure_source
from monitor.sources_config import SourcesFile, apply_sources, ensure_owner
from monitor.storage import BlobStore

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    from fastapi.testclient import TestClient

VIDEO = bytes(range(256)) * 4  # 1024 байта


@pytest.fixture
def client(tmp_path):
    # Файловая SQLite: TestClient ходит в API из другого потока, а у SQLite в памяти своя база на соединение
    engine = make_engine(f"sqlite:///{(tmp_path / 'api.db').as_posix()}")
    Base.metadata.create_all(engine)
    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    factory = make_session_factory(engine)
    with factory() as s:
        cfg = {"program": {"code": "x", "name": "x"}, "courses": [{"key": "pss", "name": "Проектирование сложных систем", "short_name": "ПСС"}],
               "sources": [{"type": "telegram", "name": "Чат", "chat_id": 1, "courses": ["pss"]}]}
        [chat] = apply_sources(s, SourcesFile.model_validate(cfg))
        user = ensure_owner(s, None)
        save_items(s, chat, [RawItem("1", datetime.now(UTC), text="Запись: https://bbb-claster.urfu.ru/playback/video/x/", author="Шолина")])
        course_id = chat.course_links[0].course_id

        store = BlobStore(settings.blobs_dir)
        sha, path = store.put_bytes(VIDEO)
        blob = Blob(sha256=sha, size=len(VIDEO), mime="video/mp4", storage_path=str(path))
        s.add(blob)
        s.flush()
        folder = Artifact(external_key="bbb:h:R", kind="folder", title="Пара ПСС", status="stored", course_id=course_id,
                          meta_json={"start": "2026-11-01T10:00:00+00:00", "duration_s": 5400})
        s.add(folder)
        s.flush()
        s.add_all([
            Artifact(external_key="bbb:h:R:video-0.m4v", kind="video", title="video-0.m4v", status="stored",
                     blob_id=blob.id, parent_id=folder.id, course_id=course_id, meta_json={}),
            Artifact(external_key="bbb:h:R:s1", kind="photo", title="Слайд 1.svg", status="stored", blob_id=blob.id,
                     parent_id=folder.id, course_id=course_id, meta_json={"slide": 1, "shown": [[0.0, 14.2]]}),
            Artifact(external_key="elearn:h/f.pdf", kind="document", title="ТЗ.pdf", status="stored", blob_id=blob.id,
                     course_id=course_id, meta_json={}),
        ])
        source = ensure_source(s, user)
        start = datetime.now(UTC) + timedelta(hours=3)
        s.add(Event(user_id=user.id, source_id=source.id, external_id="e1", kind="class", title="Проектирование сложных систем",
                    starts_at=start, ends_at=start + timedelta(minutes=90), location="Ф214", course_id=course_id, meta_json={}))
        s.commit()

    def session_override():
        with factory() as session:
            yield session

    app.dependency_overrides[deps.get_session] = session_override
    app.dependency_overrides[deps.settings] = lambda: settings
    yield TestClient(app), factory
    app.dependency_overrides.clear()
    engine.dispose()


def test_only_localhost():
    assert HOST == "127.0.0.1"


def test_courses_and_detail(client):
    c, _ = client
    [course] = c.get("/api/courses").json()
    assert (course["short"], course["items"], course["recordings"], course["upcoming_pairs"]) == ("ПСС", 1, 1, 1)
    assert course["files"] == 3  # видео, слайд и ТЗ: файлы курса без папок
    detail = c.get(f"/api/courses/{course['id']}").json()
    assert [r["title"] for r in detail["recordings"]] == ["Пара ПСС"]
    assert detail["pairs"][0]["location"] == "Ф214"


def test_feed_and_materials(client):
    c, _ = client
    cid = c.get("/api/courses").json()[0]["id"]
    feed = c.get(f"/api/courses/{cid}/feed").json()
    assert feed["total"] == 1 and feed["items"][0]["links"][0]["kind"] == "bbb"
    groups = c.get(f"/api/courses/{cid}/materials").json()
    titles = [f["title"] for g in groups for f in g["files"]]
    assert titles == ["ТЗ.pdf"]  # видео и слайды записи — во вкладке «Записи», не в материалах


def test_recording(client):
    c, factory = client
    with factory() as s:
        folder_id = s.scalar(select(Artifact.id).where(Artifact.kind == "folder"))
    rec = c.get(f"/api/recordings/{folder_id}").json()
    assert [v["title"] for v in rec["videos"]] == ["video-0.m4v"]
    assert rec["slides"] == [{"id": rec["slides"][0]["id"], "n": 1, "shown": [[0.0, 14.2]], "text_id": None}]
    assert c.get("/api/recordings/999999").status_code == 404


def test_file_range(client):
    c, factory = client
    with factory() as s:
        video_id = s.scalar(select(Artifact.id).where(Artifact.kind == "video"))
    full = c.get(f"/api/files/{video_id}")
    assert full.status_code == 200 and full.content == VIDEO and full.headers["accept-ranges"] == "bytes"
    part = c.get(f"/api/files/{video_id}", headers={"Range": "bytes=100-199"})
    assert part.status_code == 206 and part.content == VIDEO[100:200]
    assert part.headers["content-range"] == f"bytes 100-199/{len(VIDEO)}"
    tail = c.get(f"/api/files/{video_id}", headers={"Range": "bytes=-24"})
    assert tail.content == VIDEO[-24:]
    assert c.get(f"/api/files/{video_id}", headers={"Range": "bytes=5000-"}).status_code == 416
    assert c.get("/api/files/999999").status_code == 404


def test_schedule_edits_through_api(client):
    c, factory = client
    [pair] = c.get("/api/schedule").json()
    assert c.post(f"/api/schedule/{pair['id']}/cancel", json={}).json() == {"ok": True}
    assert c.get("/api/schedule").json()[0]["status"] == "cancelled"
    c.post(f"/api/schedule/{pair['id']}/undo")
    new_start = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0)
    c.post(f"/api/schedule/{pair['id']}/move", json={"starts_at": new_start.isoformat(), "location": "Онлайн"})
    moved = c.get("/api/schedule?days=3").json()[0]
    assert moved["location"] == "Онлайн" and moved["edited"] is True
    with factory() as s:
        event = s.get(Event, pair["id"])
        assert event.location == "Ф214"  # само событие (как в ЛК) не тронуто, правка лежит отдельно

    added = c.post("/api/schedule", json={"title": "Консультация", "starts_at": new_start.isoformat(),
                                          "ends_at": (new_start + timedelta(hours=1)).isoformat()}).json()
    assert any(p["id"] == added["id"] and p["manual"] for p in c.get("/api/schedule?days=3").json())


def test_today_and_digest(client):
    c, _ = client
    today = c.get("/api/today").json()
    assert set(today) == {"now", "teachers", "day"}
    assert today["now"]["state"] in ("soon", "none")  # пара через 3 часа: на границе «скоро»
    digest = c.get("/api/digest?days=3").json()
    assert set(digest) == {"days", "next_before"}


def test_schedule_week(client):
    c, _ = client
    start = datetime.now(UTC).astimezone(LOCAL_TZ).date()
    week = c.get(f"/api/schedule?start={start.isoformat()}&days=7").json()
    assert len(week) == 1 and "alert" in week[0]
    later = c.get(f"/api/schedule?start={(start + timedelta(days=8)).isoformat()}&days=7").json()
    assert later == []
