"""Регрессионные тесты безопасности P0 и багов P1 из аудита."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient

from monitor.agent import exam, homework_audit
from monitor.api import deps
from monitor.api.app import _origin_tuple, app
from monitor.config import Settings
from monitor.db import Base, make_engine, make_session_factory
from monitor.models import Course, Group, Membership, Program, Task, User
from monitor.search import Hit


def test_spa_blocks_path_traversal():
    client = TestClient(app)
    for bad in ("/..%2f..%2f.env", "/%2e%2e/%2e%2e/.env", "/..%5c..%5c.env"):
        resp = client.get(bad)
        assert "LLM_API_KEY" not in resp.text
        assert "SESSION_SECRET" not in resp.text
        assert "SECRET_KEY" not in resp.text


def test_origin_tuple_exact_match():
    assert _origin_tuple("https://monitor.ts.net") == ("https", "monitor.ts.net", 443)
    assert _origin_tuple("https://monitor.ts.net.evil.com") != _origin_tuple("https://monitor.ts.net")
    assert _origin_tuple("http://monitor.ts.net") != _origin_tuple("https://monitor.ts.net")


def test_local_mode_blocks_foreign_origin_and_host():
    client = TestClient(app)
    r_origin = client.put("/api/agent/mcp", json={"servers": {}}, headers={"Origin": "https://evil.example"})
    assert r_origin.status_code == 403
    r_host = client.get("/api/sources", headers={"Host": "evil.example"})
    assert r_host.status_code == 403


def test_non_steward_cannot_modify_mcp_or_providers(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'sec.db'}"
    settings = Settings(_env_file=None, database_url=db_url, data_dir=tmp_path / "data")
    engine = make_engine(db_url)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as s:
        owner = User(tg_id=1, name="Староста")
        member = User(tg_id=2, name="Участник")
        s.add_all([owner, member])
        s.flush()
        grp = Group(name="Группа", owner_id=owner.id)
        s.add(grp)
        s.flush()
        s.add(Membership(group_id=grp.id, user_id=owner.id, role="steward"))
        s.add(Membership(group_id=grp.id, user_id=member.id, role="member"))
        s.commit()
        member_viewer = deps.Viewer(user=member, group=grp, role="member", owner=owner)

    def _override_session():
        with factory() as s:
            yield s

    app.dependency_overrides[deps.get_session] = _override_session
    app.dependency_overrides[deps.settings] = lambda: settings
    app.dependency_overrides[deps.viewer] = lambda: member_viewer
    try:
        client = TestClient(app)
        assert client.put("/api/agent/mcp", json={"servers": {}}).status_code == 403
        assert client.put("/api/agent/providers", json={"providers": []}).status_code == 403
        assert client.put("/api/agent/model-prefs", json={}).status_code == 403
        assert client.put("/api/agent/skills/evil", json={"title": "x", "instructions": "y"}).status_code == 403
        assert client.put("/api/agent/files/workspace/a.txt", json={"content": "x"}).status_code == 403
        assert client.post("/api/agent/digest", json={}).status_code == 403
        assert client.post("/api/agent/embeddings", json={}).status_code == 403
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_homework_audit_and_exam_evaluate_with_real_search_hits(tmp_path, monkeypatch):
    db_url = f"sqlite:///{tmp_path / 'p1.db'}"
    settings = Settings(_env_file=None, database_url=db_url, data_dir=tmp_path / "data")
    engine = make_engine(db_url)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as s:
        u = User(tg_id=1, name="Студент")
        p = Program(code="27.04.03", name="САиУ")
        s.add_all([u, p])
        s.flush()
        c = Course(program_id=p.id, key="pss", name="Проектирование сложных систем", short_name="ПСС")
        s.add(c)
        s.flush()
        t = Task(user_id=u.id, course_id=c.id, title="Построить модель", status="open")
        s.add(t)
        s.commit()
        tid, cid = t.id, c.id

    sample_hits = [
        Hit(type="item", id=10, title="Пост", course=None, snippet="про модель", locator=None, rank=1.0, hits=1, extra={}),
        Hit(type="transcript", id=20, title="Лекция 1", course=None, snippet="таймкод", locator={"t": 120}, rank=2.0, hits=1, extra={}),
        Hit(type="document", id=30, title="Методичка.pdf", course=None, snippet="требования", locator={"page": 2}, rank=3.0, hits=1, extra={}),
    ]
    monkeypatch.setattr(homework_audit, "hybrid_search", lambda *a, **kw: sample_hits)
    monkeypatch.setattr(exam, "hybrid_search", lambda *a, **kw: sample_hits)

    class _FakeClient:
        def __init__(self, payload: str):
            self.payload = payload
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **kw):
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self.payload))])

    spec = SimpleNamespace(id="fake", name="Fake", kind="custom", base_url="http://127.0.0.1:1/v1")

    async def _fake_resolve(*a, **kw):
        return (
            _FakeClient(json.dumps({"score": 80, "verdict": "strong", "summary": "ок", "study_hint": "повтори [S2]"})),
            spec,
            "fake-model",
        )

    monkeypatch.setattr(homework_audit, "resolve_provider", _fake_resolve)
    monkeypatch.setattr(exam, "resolve_provider", _fake_resolve)

    with factory() as s:
        task = s.get(Task, tid)
        course = s.get(Course, cid)
        audit_res = asyncio.run(homework_audit.audit_homework(s, settings, task, draft_text="Мой черновик работы по моделированию"))
        assert len(audit_res["citations"]) == 3
        assert audit_res["citations"][0]["url"] == "/posts/10"
        assert audit_res["citations"][1]["url"] == "/recordings/20?t=120"
        assert audit_res["citations"][2]["url"] == "/documents/30"

        eval_res = asyncio.run(
            exam.evaluate_exam_answer(
                s,
                settings,
                course,
                question="Что такое система?",
                answer="Система — это целостный комплекс элементов",
            )
        )
        assert eval_res["score"] == 80
        assert len(eval_res["citations"]) == 3

    # Проверяем, что невалидный JSON от модели НЕ ставит фейковый score=50 и НЕ пишется в exam_attempts
    async def _bad_json_resolve(*a, **kw):
        return (_FakeClient("невалидный ответ без json"), spec, "fake-model")

    monkeypatch.setattr(exam, "resolve_provider", _bad_json_resolve)
    with factory() as s:
        course = s.get(Course, cid)
        bad_res = asyncio.run(
            exam.evaluate_exam_answer(
                s,
                settings,
                course,
                question="Что такое модель?",
                answer="Модель — это упрощение реального объекта",
            )
        )
        assert bad_res["verdict"] == "unscored"
        assert bad_res["score"] is None
        assert bad_res["id"] is None
    engine.dispose()
