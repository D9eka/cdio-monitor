"""Тесты новых возможностей к защите 12 декабря:
- База знаний (/knowledge): парсинг глоссариев, конфликтов терминов, граф онтологии и Obsidian Vault (.zip);
- Детектор пробелов (/api/gaps): неполные задачи, прошедшие пары без записи, протухшие источники;
- Верификация ДЗ (POST /api/tasks/{id}/audit): извлечение текста и В&В отчёт по критериям курса;
- Тренажёр к экзамену (/api/exam/*): каталог вопросов, проверка ответа с цитатами и радар готовности.
"""

from __future__ import annotations

import io
import json
import zipfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from monitor.agent.providers import ProviderSpec
from monitor.api import deps
from monitor.api.app import app
from monitor.config import Settings
from monitor.db import Base, make_engine, make_session_factory
from monitor.models import Artifact, Chunk, Course, Event, Source, Task, User


def _seed_wiki(settings: Settings) -> None:
    kdir = settings.agent_dir / "knowledge"
    (kdir / "courses" / "pss" / "lectures").mkdir(parents=True, exist_ok=True)
    (kdir / "courses" / "psi" / "lectures").mkdir(parents=True, exist_ok=True)

    (kdir / "courses" / "pss" / "overview.md").write_text(
        "# Проектирование сложных систем (ПСС)\n"
        "- ID курса: `1` | Преподаватель: Шолина И.И. | Статус: `active`\n\n"
        "## Обзор\nКурс по системной инженерии.\n\n"
        "## Ключевые темы\n- Системный подход\n- Требования\n- Верификация и валидация\n\n"
        "## На что обратить внимание к зачёту/экзамену\n"
        "- Определение системы и эмерджентности\n"
        "- Трассировка требований\n",
        encoding="utf-8",
    )
    (kdir / "courses" / "pss" / "glossary.md").write_text(
        "# Глоссарий курса: ПСС\n\n"
        "- **Система**: Целостная конструкция с эмерджентными свойствами. _(лекция 1)_\n"
        "- **Трассировка требований**: Связывание требований с элементами архитектуры. _(воркшоп 2)_\n",
        encoding="utf-8",
    )
    (kdir / "courses" / "pss" / "lectures" / "10.md").write_text(
        "# Вводная лекция ПСС\n\nРазбирали понятие Система и Трассировка требований.\n",
        encoding="utf-8",
    )

    (kdir / "courses" / "psi" / "overview.md").write_text(
        "# Практики системной инженерии (ПСИ)\n"
        "- ID курса: `2` | Преподаватель: Кулемин А.Н. | Статус: `active`\n\n"
        "## Обзор\nПрактики СИ.\n\n"
        "## Ключевые темы\n- Целевая система\n",
        encoding="utf-8",
    )
    (kdir / "courses" / "psi" / "glossary.md").write_text(
        "# Глоссарий курса: ПСИ\n\n"
        "- **Система**: Целевая система, продукт или сервис для стейкхолдеров. _(лекция ПСИ)_\n",
        encoding="utf-8",
    )

    (kdir / "glossary_conflicts.md").write_text(
        "# Сравнение и расхождения терминов между курсами\n\n"
        "## Система (разные акценты)\n"
        "В ПСС акцент на эмерджентности, в ПСИ — на целевой системе.\n"
        "- **ПСС**: Целостная конструкция с эмерджентными свойствами.\n"
        "- **ПСИ**: Целевая система, продукт или сервис для стейкхолдеров.\n",
        encoding="utf-8",
    )


@pytest.fixture
def env(tmp_path):
    db_path = tmp_path / "monitor.db"
    settings = Settings(database_url=f"sqlite:///{db_path}", data_dir=tmp_path)
    engine = make_engine(settings.database_url)
    Base.metadata.create_all(engine)
    sf = make_session_factory(engine)
    _seed_wiki(settings)

    now = datetime.now(UTC)
    with sf() as s:
        u = User(tg_id=1, name="Студент", role="student")
        s.add(u)
        s.flush()
        from monitor.models import Program

        prog = Program(code="cdio", name="CDIO SE")
        s.add(prog)
        s.flush()
        c1 = Course(id=1, program_id=prog.id, key="pss", name="Проектирование сложных систем", short_name="ПСС", teacher="Шолина И.И.", status="active")
        c2 = Course(id=2, program_id=prog.id, key="psi", name="Практики системной инженерии", short_name="ПСИ", teacher="Кулемин А.Н.", status="active")
        s.add_all([c1, c2])
        s.flush()

        src_bad = Source(user_id=u.id, type="lk", name="ЛК УрФУ", last_status="auth_expired", last_synced_at=now - timedelta(days=10))
        s.add(src_bad)

        # Задача без дедлайна и деталей (кейс «Эссе Кулемину»)
        t1 = Task(user_id=u.id, course_id=c2.id, title="Эссе Кулемину", description="Коротко", status="open", meta_json={"origin": "llm"})
        t2 = Task(user_id=u.id, course_id=c1.id, title="Возможно задание", description="Проверить чек-лист", status="maybe", confidence=0.6, meta_json={"origin": "llm"})
        s.add_all([t1, t2])

        # Прошедшая пара без записи
        ev = Event(user_id=u.id, course_id=c1.id, kind="class", title="Лекция ПСС", starts_at=now - timedelta(days=2), ends_at=now - timedelta(days=2) + timedelta(hours=1))
        s.add(ev)

        # Реальный билетный артефакт с вопросами
        art = Artifact(course_id=c1.id, kind="document", title="Вопросы к экзамену ПСС.docx", status="stored", meta_json={})
        s.add(art)
        s.flush()
        s.add(
            Chunk(
                artifact_id=art.id,
                position=0,
                text="1. Что такое эмерджентность системы и как она проявляется в проектах?\n"
                     "2. Объясните процесс трассировки требований в жизненном цикле системы.",
            )
        )
        s.commit()

    def _override_session():
        with sf() as s:
            yield s

    app.dependency_overrides[deps.get_session] = _override_session
    app.dependency_overrides[deps.settings] = lambda: settings
    try:
        yield TestClient(app), settings, sf
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_knowledge_overview_graph_and_obsidian_zip(env):
    client, _, _ = env

    r = client.get("/api/knowledge/overview")
    assert r.status_code == 200
    data = r.json()
    assert data["stats"]["courses"] == 2
    assert data["stats"]["terms"] == 3
    assert data["stats"]["conflicts"] == 1
    assert data["conflicts"][0]["term"] == "Система"

    rg = client.get("/api/knowledge/graph?conflicts_only=true")
    assert rg.status_code == 200
    g = rg.json()
    assert g["counts"]["conflicts"] == 1
    assert g["counts"]["courses"] == 2
    assert len(g["edges"]) == 2

    rz = client.get("/api/knowledge/obsidian.zip")
    assert rz.status_code == 200
    assert rz.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(rz.content)) as zf:
        names = set(zf.namelist())
        assert "00 - Карта программы.md" in names
        assert "01 - Конфликты терминов.md" in names
        assert "Термины/Система.md" in names
        sys_note = zf.read("Термины/Система.md").decode("utf-8")
        assert "conflict: true" in sys_note
        assert "[[Курсы/ПСС/Обзор|ПСС]]" in sys_note


def test_gap_detector_finds_all_categories(env):
    client, _, _ = env
    r = client.get("/api/gaps")
    assert r.status_code == 200
    g = r.json()
    assert g["summary"]["incomplete_tasks"] >= 2
    assert g["summary"]["missing_recordings"] == 1
    assert g["summary"]["unverified_tasks"] == 1
    assert g["summary"]["stale_sources"] == 1
    titles = [t["title"] for t in g["incomplete_tasks"]]
    assert "Эссе Кулемину" in titles


def test_homework_audit_endpoint(env, monkeypatch):
    client, _, _ = env

    class FakeCompletions:
        async def create(self, **kwargs):
            payload = {
                "summary": "Черновик раскрывает тему, но нужно уточнить определение целевой системы.",
                "requirements": [
                    {"criterion": "Сформулировать границы системы", "status": "ok", "evidence": "Раздел 1", "advice": ""},
                    {"criterion": "Добавить трассировку", "status": "missing", "evidence": "", "advice": "Вставьте таблицу требований"},
                ],
                "terminology_checks": [
                    {"term": "Система", "status": "warning", "comment": "В ПСИ используется формулировка целевой системы"},
                ],
                "next_steps": ["Добавить таблицу трассировки требований"],
            }
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))])

    async def fake_resolve(settings, provider_id=None, model=None, prefer_pro=True):
        spec = ProviderSpec(id="mock", name="MockLLM", kind="cloud", base_url="http://mock")
        client_obj = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
        return client_obj, spec, "mock-pro"

    monkeypatch.setattr("monitor.agent.homework_audit.resolve_provider", fake_resolve)

    r = client.post(
        "/api/tasks/1/audit",
        files={"file": ("essay.md", "# Эссе\n\nСистема — это целевой продукт с границами и интерфейсами.".encode("utf-8"), "text/markdown")},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["filename"] == "essay.md"
    assert len(data["requirements"]) == 2
    assert data["requirements"][1]["status"] == "missing"
    assert data["terminology_checks"][0]["status"] == "warning"


def test_exam_questions_evaluate_and_radar_progress(env, monkeypatch):
    client, _, _ = env

    rc = client.get("/api/exam/courses")
    assert rc.status_code == 200
    courses = rc.json()
    assert any(c["short"] == "ПСС" and c["questions_total"] >= 4 for c in courses)

    rq = client.get("/api/exam/questions?course_id=1")
    assert rq.status_code == 200
    bundle = rq.json()
    assert any(q["kind"] == "ticket" for q in bundle["questions"])
    assert any(q["kind"] == "conflict" for q in bundle["questions"])

    class FakeCompletions:
        async def create(self, **kwargs):
            payload = {
                "score": 85,
                "verdict": "strong",
                "summary": "Чёткое и верное определение эмерджентности.",
                "correct_points": ["Указано появление новых свойств у целого"],
                "missing_points": ["Можно добавить пример из системной инженерии"],
                "model_answer": "Эмерджентность — свойство системы, отсутствующее у её отдельных элементов.",
            }
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))])

    async def fake_resolve(settings, provider_id=None, model=None, prefer_pro=True):
        spec = ProviderSpec(id="mock", name="MockLLM", kind="cloud", base_url="http://mock")
        client_obj = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
        return client_obj, spec, "mock-pro"

    monkeypatch.setattr("monitor.agent.exam.resolve_provider", fake_resolve)

    q0 = bundle["questions"][0]
    re_eval = client.post(
        "/api/exam/evaluate",
        json={
            "course_id": 1,
            "question_id": q0["id"],
            "topic": q0["topic"],
            "question": q0["question"],
            "answer": "Эмерджентность — это появление у системы новых свойств, которых нет у её отдельных элементов.",
        },
    )
    assert re_eval.status_code == 200
    ev = re_eval.json()
    assert ev["score"] == 85
    assert ev["verdict"] == "strong"

    rp = client.get("/api/exam/progress?course_id=1")
    assert rp.status_code == 200
    prog = rp.json()
    assert prog["attempts_total"] == 1
    assert prog["avg_score"] == 85
    assert prog["radar"]["type"] == "radar"
    assert len(prog["radar"]["labels"]) >= 3


def test_exam_extracts_subnumbered_tickets_and_filters_form_garbage():
    from monitor.agent.exam import _extract_questions_from_text

    sample = (
        "1.4. Методология системной инженерии. Что ценного и нужного используете в разработке?\n"
        "1.5. Опишите стейкхолдеров своей ИС, их интересы и потребности.\n"
        "Эта форма кажется вам подозрительной? Пожаловаться\n"
        "Связаться с владельцем формы\n"
    )
    qs = _extract_questions_from_text(sample, is_form=False)
    assert len(qs) == 2
    assert any("Методология системной инженерии" in q for q in qs)
    assert any("стейкхолдеров" in q for q in qs)
    assert all("подозрительн" not in q.lower() and "владельцем" not in q.lower() for q in qs)
