"""Тесты для карточки статуса саммаризации нейронкой на /sources и оповещения на /today."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from monitor.api import deps
from monitor.api.app import app
from monitor.config import Settings
from monitor.db import Base, make_engine, make_session_factory
from monitor.models import Course, Item, LlmRun, Program, Source, User
from monitor.processing.posts import VERSION as POST_VERSION, text_hash


def _setup(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'test.db'}"
    settings = Settings(database_url=db_url, data_dir=tmp_path / "data", llm_api_key="", llm_model="")
    engine = make_engine(db_url)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as s:
        u = User(tg_id=1, name="Студент")
        s.add(u)
        s.flush()
        p = Program(code="27.04.03", name="САиУ")
        s.add(p)
        s.flush()
        c = Course(program_id=p.id, key="psi", name="ПСИ", short_name="ПСИ", status="active")
        s.add(c)
        s.flush()
        tg = Source(user_id=u.id, type="telegram", name="Чат группы", config_json={})
        llm_src = Source(user_id=u.id, type="llm", name="Нейронка", config_json={})
        s.add_all([tg, llm_src])
        s.flush()
        t_old = datetime.now(UTC) - timedelta(hours=2)
        s.add(
            LlmRun(
                key="run-old-1",
                task="post",
                model="test-model-fast",
                request_json=[],
                response_json={"kind": "material"},
                created_at=t_old,
            )
        )
        item_done = Item(
            source_id=tg.id,
            course_id=c.id,
            external_id="m1",
            text="Старый важный пост о практике системной инженерии",
            created_at=t_old - timedelta(minutes=10),
        )
        s.add(item_done)
        s.flush()
        item_done.analysis_json = {"v": POST_VERSION, "hash": text_hash(item_done), "kind": "material"}
        s.commit()
        ids = {"tg": tg.id, "course": c.id}

    def _override_session():
        with factory() as session:
            yield session

    app.dependency_overrides[deps.get_session] = _override_session
    app.dependency_overrides[deps.settings] = lambda: settings
    return settings, factory, ids


def test_sources_hides_llm_pseudo_source_and_reports_pending(tmp_path):
    settings, factory, ids = _setup(tmp_path)
    try:
        client = TestClient(app)

        # 1. Изначально все содержательные посты разобраны -> needs_run == False, но last_checked_at из LlmRun есть
        r1 = client.get("/api/sources")
        assert r1.status_code == 200
        body1 = r1.json()
        assert all(src["type"] != "llm" for src in body1["sources"])
        assert len(body1["sources"]) == 1
        assert body1["llm_summary"]["last_checked_at"] is not None
        assert body1["llm_summary"]["needs_run"] is False
        assert body1["llm_summary"]["pending_posts_meaningful"] == 0
        assert body1["llm_summary"]["processed_posts"] == 1

        # 2. Добавляем новый содержательный пост и один шумовой ("ок") после последней проверки
        with factory() as s:
            now = datetime.now(UTC)
            s.add_all(
                [
                    Item(
                        source_id=ids["tg"],
                        course_id=ids["course"],
                        external_id="m2",
                        text="Новое домашнее задание: сдать отчёт по системному анализу до пятницы",
                        created_at=now,
                    ),
                    Item(
                        source_id=ids["tg"],
                        course_id=ids["course"],
                        external_id="m3",
                        text="ок",
                        created_at=now,
                    ),
                ]
            )
            s.commit()

        r2 = client.get("/api/sources")
        assert r2.status_code == 200
        llm2 = r2.json()["llm_summary"]
        assert llm2["needs_run"] is True
        assert llm2["pending_posts"] == 2
        assert llm2["pending_posts_meaningful"] == 1
        assert llm2["new_items_since"] == 2

        # 3. Проверяем, что /api/gaps тоже сигналит о неразобранных постах
        rg = client.get("/api/gaps")
        assert rg.status_code == 200
        assert rg.json()["llm_pending"]["needs_run"] is True
        assert rg.json()["llm_pending"]["pending_posts_meaningful"] == 1
    finally:
        app.dependency_overrides.clear()


def test_llm_analyze_endpoint_rejects_when_unconfigured(tmp_path):
    _setup(tmp_path)
    try:
        client = TestClient(app)
        r = client.post("/api/llm/analyze")
        assert r.status_code == 400
    finally:
        app.dependency_overrides.clear()
