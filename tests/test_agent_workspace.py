"""Тесты песочницы агента (data/agent/), SQLite workspace и пайплайна переваривания базы знаний (Wiki)."""

import asyncio
import json

import pytest

from monitor.agent import digest, workspace as ws
from monitor.agent.providers import ProviderSpec
from monitor.config import Settings
from monitor.db import Base, make_engine, make_session_factory
from monitor.models import Artifact, Chunk, Course, Program, Task
from monitor.sources_config import ensure_owner


@pytest.fixture
def env(tmp_path):
    engine = make_engine(f"sqlite:///{(tmp_path / 'agent.db').as_posix()}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    return factory, settings


def test_workspace_blocks_path_traversal(env):
    _, settings = env
    with pytest.raises(ws.WorkspaceError):
        ws.safe_path(settings, "workspace", "../monitor.db")
    with pytest.raises(ws.WorkspaceError):
        ws.safe_path(settings, "workspace", "../../etc/passwd")
    with pytest.raises(ws.WorkspaceError):
        ws.safe_path(settings, "workspace", "C:/Windows/win.ini")
    with pytest.raises(ws.WorkspaceError):
        ws.safe_path(settings, "unknown_scope", "a.md")


def test_workspace_crud_and_search(env):
    _, settings = env
    wf = ws.write_text(settings, "workspace", "exams/psi.md", "# Билет 1\nСистемный подход в инженерии.\n")
    assert wf.path == "exams/psi.md"
    assert "Системный подход" in ws.read_text(settings, "workspace", "exams/psi.md")

    ws.edit_text(settings, "workspace", "exams/psi.md", "Системный подход", "Системный анализ")
    assert "Системный анализ" in ws.read_text(settings, "workspace", "exams/psi.md")

    hits = ws.search_files(settings, "workspace", "системный анализ")
    assert len(hits) == 1 and hits[0]["path"] == "exams/psi.md"

    files = ws.list_files(settings, "workspace")
    assert [f.path for f in files] == ["exams/psi.md"]

    assert ws.delete_file(settings, "workspace", "exams/psi.md") is True
    assert ws.list_files(settings, "workspace") == []


def test_workspace_sql_sandbox(env):
    _, settings = env
    ws.run_workspace_sql(
        settings,
        "study.db",
        "CREATE TABLE tickets (id INTEGER PRIMARY KEY, q TEXT, score INTEGER); "
        "INSERT INTO tickets (q, score) VALUES ('Что такое система?', 5);",
    )
    res = ws.run_workspace_sql(settings, "study.db", "SELECT q, score FROM tickets WHERE score >= ?", [4])
    assert res["ok"] is True
    assert res["columns"] == ["q", "score"]
    assert res["rows"] == [["Что такое система?", 5]]

    desc = ws.describe_sqlite(settings, "study.db")
    assert "tickets" in desc and "Что такое система?" in desc

    with pytest.raises(ws.WorkspaceError):
        ws.run_workspace_sql(settings, "study.db", "ATTACH DATABASE '../monitor.db' AS m")


def test_digest_builds_wiki_and_is_incremental(env, monkeypatch):
    factory, settings = env
    with factory() as s:
        owner = ensure_owner(s, None)
        prog = Program(code="se", name="Системная инженерия")
        s.add(prog)
        s.flush()
        c1 = Course(program_id=prog.id, key="psi", name="Практики системной инженерии", short_name="ПСИ", teacher="Иванов")
        c2 = Course(program_id=prog.id, key="ont", name="Онтология", short_name="Онтология", teacher="Петров")
        s.add_all([c1, c2])
        s.flush()
        rec = Artifact(
            course_id=c1.id,
            kind="folder",
            title="Лекция 1. Системы",
            meta_json={
                "recording": {
                    "start": "2026-10-01T10:00:00+00:00",
                    "duration_s": 1800,
                    "transcript": {"status": "ok", "sha": "sha1"},
                }
            },
        )
        doc = Artifact(course_id=c1.id, kind="pdf", title="Методичка.pdf")
        s.add_all([rec, doc])
        s.flush()
        s.add(Chunk(artifact_id=rec.id, position=0, locator={"t": 15.0}, text="Система — это совокупность взаимосвязанных элементов."))
        s.add(Chunk(artifact_id=doc.id, position=0, locator={"page": 1}, text="Психологический тест и критерии оценки."))
        s.add(Task(user_id=owner.id, course_id=c1.id, title="Сдать эссе"))
        s.commit()

    calls: list[str] = []

    class FakeMsg:
        def __init__(self, content):
            self.content = content

    class FakeChoice:
        def __init__(self, content):
            self.message = FakeMsg(content)

    class FakeResp:
        def __init__(self, content):
            self.choices = [FakeChoice(content)]
            self.usage = None

    class FakeCompletions:
        async def create(self, **kwargs):
            sys_txt = kwargs["messages"][0]["content"]
            calls.append(sys_txt[:30])
            if "конспект лекции" in sys_txt:
                return FakeResp(json.dumps({
                    "overview": "Разбор базового определения системы.",
                    "chapters": [{"t": 15, "title": "Определение системы"}],
                    "key_points": ["Система состоит из элементов и связей"],
                    "definitions": [{"term": "Система", "definition": "Совокупность элементов", "t": 15}],
                    "exam_hints": ["Будет на коллоквиуме"],
                }))
            if "сравниваешь глоссарии" in sys_txt:
                return FakeResp(json.dumps({
                    "conflicts": [{"term": "Система", "kind": "разные акценты", "comparison": "Инженерный vs философский",
                                   "by_course": [{"course": "ПСИ", "definition": "Элементы и связи"}, {"course": "Онтология", "definition": "Бытие"}]}]
                }))
            return FakeResp(json.dumps({
                "overview": "Курс о практиках системной инженерии.",
                "main_topics": ["Системный подход"],
                "exam_focus": ["Эссе"],
                "glossary": [{"term": "Система", "definition": "Совокупность элементов", "source": "Лекция 1"}],
            }))

    class FakeClient:
        chat = type("C", (), {"completions": FakeCompletions()})()

    async def fake_resolve(*args, **kwargs):
        return FakeClient(), ProviderSpec(id="cloud", name="DeepSeek", kind="cloud", base_url="https://api.deepseek.com"), "deepseek-v4-pro"

    monkeypatch.setattr(digest, "resolve_provider", fake_resolve)

    res1 = asyncio.run(digest.run_digest(factory, settings))
    assert res1["processed_lectures"] == 1
    assert res1["processed_courses"] == 2
    assert "index.md" in [f.path for f in ws.list_files(settings, "knowledge")]
    assert "glossary_conflicts.md" in [f.path for f in ws.list_files(settings, "knowledge")]
    assert "Методичка.pdf" in ws.read_text(settings, "knowledge", "courses/psi/materials_index.md")
    assert "Определение системы" in ws.read_text(settings, "knowledge", f"courses/psi/lectures/{rec.id}.md")

    # Повторный запуск без изменений ничего не пересчитывает
    calls.clear()
    res2 = asyncio.run(digest.run_digest(factory, settings))
    assert res2["processed_lectures"] == 0 and res2["skipped_lectures"] == 1
    assert res2["processed_courses"] == 0
    assert calls == []
