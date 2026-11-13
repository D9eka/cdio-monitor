"""Нейронка без сети: фейковый клиент с готовыми ответами. Кэш, повтор при ответе не по схеме, задачи из постов и пар."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from monitor.artifacts import ArtifactSync, Origin, RemoteFile
from monitor.config import Settings
from monitor.connectors.base import RawItem
from monitor.db import make_session_factory
from monitor.deadlines import DeadlineIn, upsert_deadlines
from monitor.ingest import save_items
from monitor.llm import Llm, LlmError, usage
from monitor.models import Artifact, ChecklistItem, Event, Item, LlmRun, Source, Task, TaskSource
from monitor.processing import posts, run, transcripts
from monitor.processing.tasks import parse_deadline, sync_deadlines
from monitor.resolvers import video
from monitor.sources_config import SourcesFile, apply_sources, ensure_owner
from monitor.transcribe.engine import Segment
from monitor.transcribe.run import save_transcript

NOW = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)  # вторник, 14:00 по Екатеринбургу
CFG = {
    "program": {"code": "x", "name": "x"},
    "courses": [{"key": "psi", "name": "Проектирование систем", "short_name": "ПСИ", "teacher": "Кулемин Олег"},
                {"key": "ctup", "name": "Цифровые технологии", "short_name": "ЦТУП"}],
    "sources": [{"type": "telegram", "name": "Группа", "chat_id": 1},
                {"type": "telegram", "name": "ПСИ чат", "chat_id": 2, "courses": ["psi"]}],
}


class FakeClient:
    """Отвечает по очереди заранее заданными строками и считает вызовы."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list[list[dict]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, model, messages, **kw):
        self.calls.append(messages)
        answer = self.answers.pop(0) if self.answers else '{"kind": "noise"}'
        content = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        usage_ = SimpleNamespace(prompt_tokens=1000, completion_tokens=100, prompt_cache_hit_tokens=600)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))], usage=usage_)


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, data_dir=tmp_path / "data", llm_model="test-model", llm_parallel=3)


@pytest.fixture
def factory(engine):
    f = make_session_factory(engine)
    with f() as s:
        apply_sources(s, SourcesFile.model_validate(CFG))
        ensure_owner(s, None)
        s.commit()
    return f


def chat(s, name="Группа") -> Source:
    return s.scalar(select(Source).where(Source.name == name))


def say(factory, name, *texts, at=NOW, **kw):
    with factory() as s:
        src = chat(s, name)
        n = s.scalar(select(Item.id).order_by(Item.id.desc()).limit(1)) or 0
        save_items(s, src, [RawItem(f"m{n + i + 1}", at + timedelta(minutes=i), text=t, author=kw.get("author"))
                            for i, t in enumerate(texts)])
        s.commit()


def go(factory, settings, client, **kw):
    return asyncio.run(run.analyze_posts(factory, settings, llm=Llm(settings, client=client), **kw))


ESSAY = {"kind": "assignment", "course": "psi", "summary": "эссе",
         "tasks": [{"title": "Эссе по системному мышлению", "description": "3 страницы", "deadline": "2026-11-13T23:59",
                    "deadline_text": "к пятнице", "steps": ["Выбрать тему", "Написать", "Сдать в eLearn"],
                    "confidence": 0.9, "quote": "эссе к пятнице"}]}


def test_post_becomes_task_with_deadline_and_checklist(factory, settings):
    say(factory, "Группа", "+", "Кулемин просил эссе к пятнице, 3 страницы", author="Староста")
    client = FakeClient(ESSAY)
    stats = go(factory, settings, client)
    assert (stats.done, stats.skipped_noise, stats.tasks) == (2, 1, 1)
    assert len(client.calls) == 1  # «+» отсеян без нейронки
    prompt = client.calls[0][1]["content"]
    assert "Дата поста: 2026-11-10 14:01 (вторник)" in prompt and "psi = Проектирование систем (ПСИ), преп. Кулемин Олег" in prompt
    with factory() as s:
        task = s.scalar(select(Task))
        assert task.title == "Эссе по системному мышлению" and task.status == "open"
        assert task.deadline == datetime(2026, 11, 13, 18, 59, tzinfo=UTC).replace(tzinfo=None) or \
            task.deadline.replace(tzinfo=UTC) == datetime(2026, 11, 13, 18, 59, tzinfo=UTC)
        assert [c.text for c in s.scalars(select(ChecklistItem).order_by(ChecklistItem.position))] == [
            "Выбрать тему", "Написать", "Сдать в eLearn"]
        item = s.scalar(select(Item).where(Item.text.like("Кулемин%")))
        assert item.course_id == s.scalar(select(Task.course_id))  # курс угадан
        assert item.analysis_json["course_id"] == item.course_id and item.analysis_json["kind"] == "assignment"
        event = s.scalar(select(Event).where(Event.kind == "deadline"))
        assert event.task_id == task.id and event.meta_json["item_id"] == item.id and event.meta_json["check"] is False


def test_cache_and_repeat_run_do_not_call_llm(factory, settings):
    say(factory, "Группа", "Кулемин просил эссе к пятнице")
    client = FakeClient(ESSAY)
    go(factory, settings, client)
    assert go(factory, settings, client).done == 0  # уже разобрано
    with factory() as s:
        item = s.scalar(select(Item))
        item.analysis_json = {**item.analysis_json, "v": 0}  # заставим разобрать заново — ответ из кэша
        s.commit()
    assert go(factory, settings, client).done == 1 and len(client.calls) == 1
    with factory() as s:
        assert s.scalar(select(Task.id).where(Task.id > 1)) is None  # та же задача, не дубль
        assert usage(s, settings)["tasks"]["post"]["calls"] == 1


def test_invalid_answer_is_retried_once(factory, settings):
    say(factory, "Группа", "Пришлите отчёт", "Сдать проект")
    client = FakeClient('{"kind": "задание"}', ESSAY, "не json", "{}")
    stats = go(factory, settings, client)
    assert stats.done == 1 and stats.failed == 1 and len(client.calls) == 4
    assert "не по схеме" in client.calls[1][-1]["content"]
    with factory() as s:
        failed = s.scalar(select(LlmRun).where(LlmRun.error.is_not(None)))
        assert failed.prompt_tokens == 2000 and failed.response_json is None


def test_same_task_from_chat_merges_and_moves_deadline(factory, settings):
    say(factory, "ПСИ чат", "Эссе к пятнице")
    go(factory, settings, FakeClient(ESSAY))
    say(factory, "ПСИ чат", "Эссе переносится на понедельник", at=NOW + timedelta(days=1))
    moved = {"kind": "deadline", "tasks": [{"title": "Эссе", "deadline": "2026-11-16T23:59", "same_as": 1, "confidence": 0.9}]}
    client = FakeClient(moved)
    go(factory, settings, client)
    assert "id 1: Эссе по системному мышлению, срок 2026-11-13 23:59" in client.calls[0][1]["content"]
    with factory() as s:
        [task] = s.scalars(select(Task)).all()
        assert len(s.scalars(select(TaskSource)).all()) == 2
        # Срок перенесли: у той же задачи новый срок, название прежнее
        assert task.deadline.replace(tzinfo=UTC) == parse_deadline("2026-11-16T23:59")
        assert task.title == "Эссе по системному мышлению"


def test_manual_edits_survive_reanalysis(factory, settings):
    say(factory, "ПСИ чат", "Эссе к пятнице")
    go(factory, settings, FakeClient(ESSAY))
    with factory() as s:
        task = s.scalar(select(Task))
        task.title, task.meta_json = "Моё название", {**task.meta_json, "edited": ["title"]}
        s.scalar(select(Item)).text = "Эссе к пятнице, 5 страниц"  # пост поправили
        s.commit()
    changed = json.loads(json.dumps(ESSAY))
    changed["tasks"][0]["title"] = "Эссе (новое)"
    changed["tasks"][0]["description"] = "5 страниц"
    go(factory, settings, FakeClient(changed))
    with factory() as s:
        task = s.scalar(select(Task))
        assert (task.title, task.description) == ("Моё название", "5 страниц")
        assert s.scalar(select(Task.id).where(Task.id > 1)) is None


def test_low_confidence_is_maybe_and_dismissed_loses_deadline(factory, settings):
    say(factory, "ПСИ чат", "Может, к следующей паре почитаете главу 3")
    maybe = {"kind": "assignment", "tasks": [{"title": "Прочитать главу 3", "deadline": "2026-11-17T09:00", "confidence": 0.4}]}
    go(factory, settings, FakeClient(maybe))
    with factory() as s:
        task = s.scalar(select(Task))
        assert task.status == "maybe"
        assert s.scalar(select(Event).where(Event.task_id == task.id)).meta_json["check"] is True
        task.status = "dismissed"
        sync_deadlines(s, task.user_id)
        assert s.scalar(select(Event).where(Event.task_id == task.id)).removed_at is not None


def test_official_deadline_wins_for_elearn(factory, settings):
    with factory() as s:
        src = Source(user_id=1, type="elearn", name="ПСИ eLearn")
        s.add(src)
        s.flush()
        save_items(s, src, [RawItem("assign:7", NOW, text="Задание: отчёт по лабе", thread_id="mod:7", revision_key="mod:7")])
        upsert_deadlines(s, src, [DeadlineIn("assign:7", "Отчёт", datetime(2026, 11, 20, 18, 0, tzinfo=UTC), thread_id="mod:7")])
        s.commit()
    answer = {"kind": "assignment", "tasks": [{"title": "Отчёт по лабе", "deadline": "2026-11-25T23:59", "confidence": 0.95}]}
    go(factory, settings, FakeClient(answer))
    with factory() as s:
        task = s.scalar(select(Task))
        assert task.deadline.replace(tzinfo=UTC) == datetime(2026, 11, 20, 18, 0, tzinfo=UTC)
        assert task.meta_json["deadline_from"] == "elearn"
        [event] = s.scalars(select(Event).where(Event.kind == "deadline", Event.removed_at.is_(None))).all()
        assert event.task_id == task.id  # свой срок не заведён: привязан к официальному


def test_download_decision_queues_video_copy(factory, settings):
    url = "https://www.youtube.com/watch?v=abc"
    say(factory, "ПСИ чат", f"Посмотрите к паре {url}")
    with factory() as s:
        item = s.scalar(select(Item))
        link = item.links[0]
        sync = ArtifactSync(s, settings)
        folder = sync.folder(RemoteFile("video:youtube:abc", "Лекция", url, is_folder=True,
                                        meta={"recording": {"start": None, "duration_s": 1800},
                                              "external_video": {"site": "Youtube"}}),
                             Origin(item.source_id, item.id, link.id))
        s.commit()
        folder_id = folder.id
    answer = {"kind": "material", "downloads": [{"url": url, "download": True, "reason": "к паре"}]}
    stats = go(factory, settings, FakeClient(answer))
    assert stats.queued == 1
    with factory() as s:
        assert s.get(Artifact, folder_id).meta_json["save"]["status"] == "queued"


def test_transcript_windows_and_spoken_task(factory, settings):
    assert transcripts.windows([600, 700, 3000], 5400) == [(420, 880), (2820, 3180), (4500, 5400)]
    with factory() as s:
        course_id = s.scalar(select(Item.course_id)) or 1
        src = chat(s, "ПСИ чат")
        folder = Artifact(kind="folder", title="Пара ПСИ", course_id=course_id, external_key="bbb:1",
                          meta_json={"recording": {"start": NOW.isoformat(), "duration_s": 5400}})
        s.add(folder)
        s.add(Event(user_id=1, kind="class", title="ПСИ", course_id=course_id, starts_at=NOW + timedelta(days=7)))
        s.flush()
        segs = [Segment(t, t + 20, "говорим о системах") for t in range(0, 5400, 30)]
        segs[110] = Segment(3300, 3320, "Задание всем: эссе к следующей паре")
        save_transcript(s, folder, segs, "whisper", "sha1", "large")
        s.commit()
        assert transcripts.pending(s) == [folder]
    answer = {"tasks": [{"t": 3300, "title": "Эссе", "deadline": "2026-11-17T14:00", "confidence": 0.85,
                         "quote": "Задание всем: эссе к следующей паре"}]}
    client = FakeClient(answer, {"tasks": []})
    stats = asyncio.run(run.analyze_transcripts(factory, settings, llm=Llm(settings, client=client)))
    assert stats.tasks == 1 and len(client.calls) == 2
    assert "[55:00] Задание всем" in client.calls[0][1]["content"]
    assert "Следующая пара курса: 2026-11-17" in client.calls[0][1]["content"]
    with factory() as s:
        src_ = s.scalar(select(TaskSource))
        assert src_.artifact_id is not None and src_.locator == {"t": 3300.0}
        folder = s.scalar(select(Artifact).where(Artifact.external_key == "bbb:1"))
        assert folder.meta_json["recording"]["transcript"]["llm"]["tasks"][0]["t"] == 3300
        assert transcripts.pending(s) == []


def test_no_key_means_no_llm(settings):
    from monitor.llm import NoLlm

    with pytest.raises(NoLlm):
        Llm(Settings(_env_file=None))


def test_tasks_api_edit_marks_fields_and_moves_deadline(settings, tmp_path):
    from fastapi.testclient import TestClient

    from monitor.api import deps
    from monitor.api.app import app
    from monitor.db import Base, make_engine

    # Файловая SQLite: TestClient ходит в API из другого потока
    engine = make_engine(f"sqlite:///{(tmp_path / 'api.db').as_posix()}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as s:
        apply_sources(s, SourcesFile.model_validate(CFG))
        ensure_owner(s, None)
        s.commit()
    say(factory, "ПСИ чат", "Эссе к пятнице")
    go(factory, settings, FakeClient(ESSAY))
    app.dependency_overrides[deps.get_session] = lambda: (yield from _session(factory))
    try:
        api = TestClient(app)
        [task] = api.get("/api/tasks").json()
        assert task["title"].startswith("Эссе") and task["steps_total"] == 3
        full = api.patch(f"/api/tasks/{task['id']}", json={"title": "Эссе Кулемину", "deadline": "2026-11-20T18:00:00+05:00"}).json()
        assert set(full["edited"]) == {"title", "deadline"} and full["deadline_from"] == "manual"
        step = full["steps"][0]["id"]
        assert api.patch(f"/api/steps/{step}", json={"done": True}).json()["steps_done"] == 1
        with factory() as s:
            event = s.scalar(select(Event).where(Event.task_id == task["id"]))
            assert event.starts_at.replace(tzinfo=UTC) == datetime(2026, 11, 20, 13, 0, tzinfo=UTC)
        assert api.patch(f"/api/tasks/{task['id']}", json={"status": "done"}).json()["status"] == "done"
        with factory() as s:
            assert s.scalar(select(Event).where(Event.task_id == task["id"])).removed_at is not None
        assert api.get(f"/api/tasks/{task['id']}").json()["sources"][0]["kind"] == "post"
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def _session(factory):
    with factory() as s:
        yield s


def test_old_semester_post_gives_no_tasks_or_video_copies(factory, settings):
    assert posts.semester_start(datetime(2026, 11, 13, tzinfo=UTC)).date().isoformat() == "2026-08-31"  # 1 сентября по Екб
    assert posts.semester_start(datetime(2026, 3, 1, tzinfo=UTC)).astimezone(posts.LOCAL_TZ).month == 2
    assert posts.semester_start(datetime(2026, 1, 10, tzinfo=UTC)).astimezone(posts.LOCAL_TZ).year == 2025
    say(factory, "ПСИ чат", "Эссе к пятнице", at=datetime(2023, 10, 2, 9, 0, tzinfo=UTC))
    client = FakeClient(ESSAY)
    assert go(factory, settings, client).tasks == 0
    assert "Текущий семестр начался:" in client.calls[0][1]["content"]
    with factory() as s:
        assert s.scalar(select(Task)) is None and s.scalar(select(Item)).analysis_json["current"] is False
