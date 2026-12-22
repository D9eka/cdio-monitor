"""Тесты ИИ-агента: провайдеры, навыки SKILL.md, MCP, инструменты, SSE-цикл и REST API чата."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from monitor.agent import mcp as mcp_mod
from monitor.agent import providers as prov_mod
from monitor.agent import skills as skills_mod
from monitor.agent import workspace as ws
from monitor.agent.providers import ProviderSpec
from monitor.agent.tools import CitationBook, ToolContext, get_tool, list_tools
from monitor.api import deps
from monitor.api.app import app
from monitor.auth import ensure_group
from monitor.config import Settings
from monitor.db import Base, make_engine, make_session_factory
from monitor.models import Artifact, Chunk, Course, Event, EventOverride, Program, Task, TaskState, User
from monitor.sources_config import ensure_owner


@pytest.fixture
def env(tmp_path):
    engine = make_engine(f"sqlite:///{(tmp_path / 'chat.db').as_posix()}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        llm_base_url="https://example.invalid/v1",
        llm_api_key="test-key",
        llm_model="test-model-fast",
    )
    with factory() as s:
        owner = ensure_owner(s, None)
        group = ensure_group(s, owner)
        prog = Program(code="se", name="СИ")
        s.add(prog)
        s.flush()
        c = Course(program_id=prog.id, key="psi", name="Практики системной инженерии", short_name="ПСИ", teacher="Иванов")
        s.add(c)
        s.flush()
        rec = Artifact(
            course_id=c.id,
            kind="folder",
            title="Лекция 3. Системное мышление",
            meta_json={"recording": {"start": "2026-10-10T10:00:00+00:00", "duration_s": 3600, "transcript": {"status": "ok"}}},
        )
        s.add(rec)
        s.flush()
        s.add_all([
            Chunk(artifact_id=rec.id, position=0, locator={"t": 60.0}, text="Вводная часть о моделировании."),
            Chunk(artifact_id=rec.id, position=1, locator={"t": 125.0}, text="Определение системы в инженерном смысле: целостность и эмерджентность."),
            Chunk(artifact_id=rec.id, position=2, locator={"t": 190.0}, text="Пример на велосипеде: рама и колёса по отдельности не едут."),
        ])
        task = Task(user_id=owner.id, course_id=c.id, title="Написать эссе по системе", status="open")
        s.add(task)
        s.flush()
        now = datetime.now(UTC) + timedelta(hours=3)
        ev = Event(user_id=owner.id, course_id=c.id, kind="class", title="ПСИ Лекция", starts_at=now, ends_at=now + timedelta(hours=1), location="Ауд. 101")
        s.add(ev)
        s.flush()
        s.add(EventOverride(event_id=ev.id, action="edit", fields_json={"location": "Онлайн BBB"}, base_json={}, status="active"))
        s.commit()
        ids = {"owner_id": owner.id, "group_id": group.id, "course_id": c.id, "rec_id": rec.id, "task_id": task.id}
    return factory, settings, ids


def test_builtin_skills_and_custom_skill_crud(env):
    _, settings, _ = env
    all_skills = skills_mod.list_skills(settings)
    names = {s.name for s in all_skills}
    assert {"discuss-lecture", "exam-prep", "deep-explain", "interactive-test", "homework-coach", "compare-terms", "flashcards", "pre-class-brief"} <= names
    assert all(s.title != s.name and s.description for s in all_skills)

    saved = skills_mod.save_skill(
        settings,
        "my-case",
        title="Разбор кейса",
        description="Пошаговый разбор",
        instructions="Шаг 1: выдели проблему.",
        prompts=["Разбери кейс"],
    )
    assert saved.name == "my-case" and not saved.builtin
    assert skills_mod.get_skill(settings, "my-case") is not None
    assert skills_mod.delete_skill(settings, "my-case") is True
    assert skills_mod.get_skill(settings, "my-case") is None


def test_providers_custom_config_and_mcp_config(env):
    _, settings, _ = env
    prov_mod.save_custom_providers(settings, [
        {"id": "vllm", "name": "Local vLLM", "base_url": "http://127.0.0.1:8080/v1", "default_model": "qwen2.5-14b"},
        {"id": "cloud", "name": "hack", "base_url": "http://bad"},  # встроенный id игнорируется
    ])
    specs = prov_mod.builtin_providers(settings)
    ids = [s.id for s in specs]
    assert "cloud" in ids and "lmstudio" in ids and "ollama" in ids and "vllm" in ids

    saved_mcp = mcp_mod.save_mcp_configs(settings, {
        "fetch": {"transport": "stdio", "command": "uvx", "args": ["mcp-server-fetch"], "enabled": True},
        "remote": {"transport": "streamable-http", "url": "http://127.0.0.1:9999/mcp", "enabled": False},
    })
    assert "fetch" in saved_mcp and saved_mcp["fetch"].command == "uvx"
    assert "remote" in saved_mcp and saved_mcp["remote"].enabled is False


def test_agent_tools_search_tasks_schedule_and_workspace(env):
    factory, settings, ids = env
    with factory() as s:
        owner = s.get(User, ids["owner_id"])
        viewer = deps.Viewer(owner, ensure_group(s, owner), "steward", owner)
        cites = CitationBook()
        ctx = ToolContext(session=s, settings=settings, viewer=viewer, default_course_id=None, citations=cites)

        # Поиск по чанкам с расширением соседних чанков и валидной ссылкой на таймкод
        res = get_tool("search_materials").handler(ctx, {"query": "эмерджентность"})
        assert "эмерджентность" in res and "велосипеде" in res  # подтянулся соседний чанк position=2
        assert any(c["href"] == f"/recordings/{ids['rec_id']}?t=125" for c in cites.list())

        # Расписание учитывает EventOverride (Онлайн BBB вместо Ауд. 101)
        sched = get_tool("get_schedule").handler(ctx, {})
        assert "Онлайн BBB" in sched

        # Задачи учитывают личный TaskState участника группы
        student = User(name="Студент")
        s.add(student)
        s.flush()
        s.add(TaskState(user_id=student.id, task_id=ids["task_id"], status="done"))
        s.flush()
        student_ctx = ToolContext(
            session=s,
            settings=settings,
            viewer=deps.Viewer(student, ensure_group(s, owner), "student", owner),
            default_course_id=None,
            citations=cites,
        )
        open_tasks = get_tool("list_tasks").handler(student_ctx, {"status": "open"})
        assert "Написать эссе" not in open_tasks
        done_tasks = get_tool("list_tasks").handler(student_ctx, {"status": "done"})
        assert "Написать эссе" in done_tasks

        # Создание файла в workspace помечает артефакт для Canvas
        out = get_tool("workspace_write").handler(ctx, {"path": "exams/t1.md", "content": "# Билет 1"})
        assert "exams/t1.md" in out
        assert ctx.artifacts_touched == [{"scope": "workspace", "path": "exams/t1.md", "action": "updated"}]
        assert len(list_tools()) >= 18


def test_chat_api_crud_and_sse_tool_loop(env):
    factory, settings, ids = env

    # Фейковый OpenAI стрим: шаг 1 вызывает search_materials + workspace_write, шаг 2 отдаёт финальный ответ с [S1]
    class FakeFn:
        def __init__(self, name="", arguments=""):
            self.name = name
            self.arguments = arguments

    class FakeTC:
        def __init__(self, index, id_, name="", arguments=""):
            self.index = index
            self.id = id_
            self.function = FakeFn(name, arguments)

    class FakeDelta:
        def __init__(self, content=None, tool_calls=None, reasoning_content=None):
            self.content = content
            self.tool_calls = tool_calls
            self.reasoning_content = reasoning_content

    class FakeChunk:
        def __init__(self, delta, usage=None):
            self.choices = [type("Ch", (), {"delta": delta})()] if delta is not None else []
            self.usage = usage

    step_counter = {"n": 0}

    class FakeCompletions:
        async def create(self, **kwargs):
            step_counter["n"] += 1
            n = step_counter["n"]

            async def gen():
                if n == 1:
                    yield FakeChunk(FakeDelta(tool_calls=[FakeTC(0, "c1", "search_materials", '{"query": "эмерджентность"}')]))
                    yield FakeChunk(FakeDelta(tool_calls=[FakeTC(1, "c2", "workspace_write", '{"path": "notes/sys.md", "content": "# Система"}')]))
                else:
                    yield FakeChunk(FakeDelta(reasoning_content="Проверяю цитату"))
                    yield FakeChunk(FakeDelta(content="Эмерджентность объяснялась на лекции [S1]. "))
                    yield FakeChunk(FakeDelta(content="Заметка сохранена."))
                    u = type("U", (), {"prompt_tokens": 120, "completion_tokens": 30, "prompt_cache_hit_tokens": 10})()
                    yield FakeChunk(None, usage=u)

            return gen()

    fake_client = type("Client", (), {"chat": type("Chat", (), {"completions": FakeCompletions()})()})()
    fake_spec = ProviderSpec(id="cloud", name="Custom", kind="cloud", base_url="https://example.invalid/v1")

    def session_override():
        with factory() as s:
            yield s

    app.dependency_overrides[deps.get_session] = session_override
    app.dependency_overrides[deps.settings] = lambda: settings
    app.state.chat_client_override = (fake_client, fake_spec, "test-model-pro")

    try:
        client = TestClient(app)

        # Создаём диалог
        r = client.post("/api/chat/threads", json={"course_id": ids["course_id"], "skill_name": "deep-explain"})
        assert r.status_code == 200
        tid = r.json()["id"]

        # Отправляем сообщение и разбираем SSE-поток
        r_sse = client.post(f"/api/chat/threads/{tid}/messages", json={"content": "Объясни эмерджентность"})
        assert r_sse.status_code == 200
        assert "text/event-stream" in r_sse.headers["content-type"]

        events: list[tuple[str, dict]] = []
        for block in r_sse.text.strip().split("\n\n"):
            ev, data = "", ""
            for line in block.splitlines():
                if line.startswith("event:"):
                    ev = line.split(":", 1)[1].strip()
                elif line.startswith("data:"):
                    data = line.split(":", 1)[1].strip()
            if ev and data:
                events.append((ev, json.loads(data)))

        ev_names = [e[0] for e in events]
        assert "tool_start" in ev_names
        assert "tool_end" in ev_names
        assert "artifact_updated" in ev_names
        assert "thinking_delta" in ev_names
        assert "delta" in ev_names
        assert ev_names[-1] == "done"

        done_msg = events[-1][1]["message"]
        assert "[S1]" in done_msg["content"]
        assert done_msg["thinking"] == "Проверяю цитату"
        assert len(done_msg["citations"]) == 1
        assert done_msg["citations"][0]["href"] == f"/recordings/{ids['rec_id']}?t=125"
        assert done_msg["artifacts"] == [{"scope": "workspace", "path": "notes/sys.md", "action": "updated"}]

        # Проверяем сохранённый тред и файлы workspace через API
        detail = client.get(f"/api/chat/threads/{tid}").json()
        assert len(detail["messages"]) == 2
        assert detail["title"] == "Объясни эмерджентность"

        files = client.get("/api/agent/files").json()
        assert any(f["path"] == "notes/sys.md" for f in files["workspace"])
        read_res = client.get("/api/agent/files/workspace/notes/sys.md").json()
        assert read_res["content"] == "# Система"

        # Загрузка текстового файла в чат
        up = client.post(f"/api/chat/threads/{tid}/upload", files={"file": ("test.txt", b"Question 1: yes/no", "text/plain")})
        assert up.status_code == 200 and len(up.json()["pinned_context"]) == 1

        # Удаление треда
        assert client.delete(f"/api/chat/threads/{tid}").status_code == 200
        assert client.get(f"/api/chat/threads/{tid}").status_code == 404
    finally:
        app.dependency_overrides.clear()
        if hasattr(app.state, "chat_client_override"):
            delattr(app.state, "chat_client_override")


def test_system_prompt_enforces_strict_mentor_mode(env):
    from monitor.agent.runner import _build_system_prompt
    from monitor.models import ChatThread

    factory, settings, ids = env
    with factory() as s:
        t = ChatThread(user_id=ids["owner_id"], course_id=ids["course_id"], title="Тест наставника")
        s.add(t)
        s.flush()
        prompt = _build_system_prompt(s, settings, t, has_tools=True)
        assert "АКАДЕМИЧЕСКИЙ РЕЖИМ НАСТАВНИКА" in prompt
        assert "СТРОГО ЗАПРЕЩЕНО" in prompt
        assert "НИКОГДА не делаешь учебную работу вместо него" in prompt
