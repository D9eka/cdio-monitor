"""Тесты подтверждения задач, явных источников (чат/PDF/лекция), безопасного сброса и парсера VERSION = 3."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import select

from monitor.api import deps
from monitor.api.app import app
from monitor.config import Settings
from monitor.connectors.base import RawItem
from monitor.db import Base, make_engine, make_session_factory
from monitor.deadlines import DeadlineIn, upsert_deadlines
from monitor.ingest import save_items
from monitor.llm import Llm
from monitor.models import (
    Artifact,
    ArtifactSource,
    Blob,
    Chunk,
    Course,
    Event,
    Item,
    LlmRun,
    Source,
    Task,
    TaskSource,
)
from monitor.processing import consolidate, documents, posts, reset, run, transcripts
from monitor.sources_config import SourcesFile, apply_sources, ensure_owner
from monitor.transcribe.engine import Segment
from monitor.transcribe.run import save_transcript

NOW = datetime(2026, 11, 18, 9, 0, tzinfo=UTC)
CFG = {
    "program": {"code": "27.04.03", "name": "САиУ"},
    "courses": [
        {"key": "ekis", "name": "Эффективные команды и самоменеджмент", "short_name": "ЭКиС", "teacher": "Киреева"},
        {"key": "pss", "name": "Проектирование сложных систем", "short_name": "ПСС", "teacher": "Пиhal"},
    ],
    "sources": [
        {"type": "telegram", "name": "Маги УПИШ-26", "chat_id": 100},
        {"type": "telegram", "name": "ПСС чат", "chat_id": 101, "courses": ["pss"]},
    ],
}


class FakeClient:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list[list[dict]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, model, messages, **kw):
        self.calls.append(messages)
        answer = self.answers.pop(0) if self.answers else {"kind": "noise"}
        content = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        usage = SimpleNamespace(prompt_tokens=600, completion_tokens=80, prompt_cache_hit_tokens=0)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))], usage=usage)


def _setup_env(tmp_path: Path):
    db_file = tmp_path / "monitor.db"
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{db_file.as_posix()}",
        data_dir=tmp_path / "data",
        llm_model="test-gemma",
        llm_parallel=2,
    )
    engine = make_engine(settings.database_url)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as s:
        apply_sources(s, SourcesFile.model_validate(CFG))
        ensure_owner(s, None)
        s.commit()
    return settings, engine, factory


def test_neighbor_context_document_provenance_and_bare_deadline_filter(tmp_path):
    settings, engine, factory = _setup_env(tmp_path)
    try:
        with factory() as s:
            src = s.scalar(select(Source).where(Source.name == "Маги УПИШ-26"))
            save_items(
                s,
                src,
                [
                    RawItem("m1", NOW, text="Коллеги, выкладываю задания по ЭКиС от Киреевой к вебинару", author="Староста"),
                    RawItem("m2", NOW + timedelta(minutes=3), text="Задание №2 во вложении", author="Староста"),
                    RawItem("m3", NOW + timedelta(minutes=10), text="Сдать задания до 23 декабря", author="Староста"),
                ],
            )
            item2 = s.scalar(select(Item).where(Item.external_id == "m2"))
            blob = Blob(sha256="a" * 64, size=1024, mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document", storage_path="x")
            s.add(blob)
            s.flush()
            doc = Artifact(
                external_key="tg:doc:belbin",
                kind="document",
                title="Test BELBINA.docx",
                mime=blob.mime,
                size=1024,
                blob_id=blob.id,
                status="stored",
            )
            s.add(doc)
            s.flush()
            s.add(ArtifactSource(artifact_id=doc.id, source_id=src.id, item_id=item2.id))
            s.add(Chunk(artifact_id=doc.id, position=0, locator={"page": 2}, text="Пройти тест Белбина и посчитать командные роли"))
            s.commit()
            doc_id = doc.id

        client = FakeClient(
            {"kind": "announcement", "course": "ekis", "summary": "анонс заданий"},
            {
                "kind": "assignment",
                "course": "ekis",
                "summary": "тест Белбина",
                "tasks": [
                    {
                        "title": "Пройти тест Белбина и определить роли",
                        "description": "Заполнить бланк и посчитать баллы по шкалам",
                        "steps": ["Ответить на 7 блоков", "Посчитать роли"],
                        "source_files": [doc_id],
                        "confidence": 0.92,
                        "quote": "Пройти тест Белбина и посчитать командные роли",
                    }
                ],
            },
            # Модель ошибочно пытается создать пустую карточку «Сдать задания до 23 декабря» без same_as -> фильтр обязан её отбросить
            {
                "kind": "deadline",
                "course": "ekis",
                "tasks": [
                    {
                        "title": "Сдать задания до 23 декабря",
                        "deadline": "2026-12-23T23:59",
                        "confidence": 0.6,
                    }
                ],
            },
        )
        stats = asyncio.run(run.analyze_posts(factory, settings, llm=Llm(settings, client=client)))
        assert stats.tasks == 1

        # Проверяем, что во 2-й пост попали соседние сообщения чата и текст файла [doc:ID]
        second_prompt = client.calls[1][1]["content"]
        assert "Соседние сообщения в этом чате" in second_prompt
        assert "задания по ЭКиС от Киреевой" in second_prompt
        assert f"[doc:{doc_id}] «Test BELBINA.docx»" in second_prompt

        # Теперь преподаватель на лекции устно напоминает про это же задание -> добавляется 3-й источник «🎬 Лекция»
        with factory() as s:
            ekis = s.scalar(select(Course).where(Course.key == "ekis"))
            rec = Artifact(
                kind="folder",
                title="Лекция ЭКиС 18.11",
                course_id=ekis.id,
                external_key="bbb:ekis:1",
                meta_json={"recording": {"start": (NOW + timedelta(hours=3)).isoformat(), "duration_s": 3600}},
            )
            s.add(rec)
            s.flush()
            segs = [Segment(t, t + 20, "обсуждаем команды") for t in range(0, 3600, 30)]
            segs[-5] = Segment(3400, 3420, "Не забудьте сдать задание с тестом Белбина")
            save_transcript(s, rec, segs, "whisper", "sha-ekis", "large")
            s.commit()

            belbin_task = s.scalar(select(Task))
            belbin_id = belbin_task.id

        t_client = FakeClient(
            {
                "tasks": [
                    {
                        "t": 3400,
                        "title": "Тест Белбина",
                        "same_as": belbin_id,
                        "deadline": "2026-11-25T23:59",
                        "confidence": 0.88,
                        "quote": "Не забудьте сдать задание с тестом Белбина",
                    }
                ]
            }
        )
        asyncio.run(run.analyze_transcripts(factory, settings, llm=Llm(settings, client=t_client)))

        # Проверяем через API явные источники (💬 Чат + 📄 DOCX + 🎬 Лекция) и подтверждение задачи
        def _override_s():
            with factory() as s:
                yield s

        app.dependency_overrides[deps.get_session] = _override_s
        app.dependency_overrides[deps.settings] = lambda: settings
        api = TestClient(app)

        tasks = api.get("/api/tasks").json()
        assert len(tasks) == 1
        row = tasks[0]
        assert row["confirmed"] is False
        badge_kinds = [b["kind"] for b in row["source_badges"]]
        assert "telegram" in badge_kinds
        assert "docx" in badge_kinds
        assert "recording" in badge_kinds

        detail = api.get(f"/api/tasks/{belbin_id}").json()
        doc_src = next(s for s in detail["sources"] if s["kind"] == "document")
        assert doc_src["file_type"] == "DOCX"
        assert doc_src["page"] == 2
        assert doc_src["href"].endswith(f"/documents/{doc_id}#page-2")

        # Подтверждаем задачу через PATCH /api/tasks/{id}
        confirmed_resp = api.patch(f"/api/tasks/{belbin_id}", json={"confirmed": True}).json()
        assert confirmed_resp["confirmed"] is True
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_safe_reset_keeps_confirmed_and_manual_deletes_unconfirmed_and_creates_backup(tmp_path):
    settings, engine, factory = _setup_env(tmp_path)
    try:
        with factory() as s:
            src_general = s.scalar(select(Source).where(Source.name == "Маги УПИШ-26"))
            src_pss = s.scalar(select(Source).where(Source.name == "ПСС чат"))
            pss_course = s.scalar(select(Course).where(Course.key == "pss"))

            # Пост в общем чате (курс будет угадан нейронкой -> должен сброситься в None)
            save_items(s, src_general, [RawItem("g1", NOW, text="Задание по ЭКиС + ненужный шум")])
            # Пост в курсовом чате ПСС (курс из маппинга -> НЕ должен сброситься!)
            save_items(s, src_pss, [RawItem("p1", NOW, text="Построить BPMN-диаграмму процесса")])
            # Официальный срок eLearn
            elearn = Source(user_id=1, type="elearn", name="ПСС eLearn")
            s.add(elearn)
            s.flush()
            upsert_deadlines(s, elearn, [DeadlineIn("assign:99", "Срок eLearn", NOW + timedelta(days=5), course_id=pss_course.id)])
            s.commit()

        client = FakeClient(
            {
                "kind": "assignment",
                "course": "ekis",
                "tasks": [{"title": "Сомнительная задача от нейронки", "deadline": "2026-11-28T23:59", "confidence": 0.5}],
            },
            {
                "kind": "assignment",
                "course": "pss",
                "tasks": [{"title": "Построить схему BPMN 2.0", "deadline": "2026-11-29T23:59", "confidence": 0.95}],
            },
        )
        asyncio.run(run.analyze_posts(factory, settings, llm=Llm(settings, client=client)))

        def _override_s():
            with factory() as s:
                yield s

        app.dependency_overrides[deps.get_session] = _override_s
        app.dependency_overrides[deps.settings] = lambda: settings
        api = TestClient(app)

        # Создаём ручную задачу и подтверждаем задачу по BPMN, а первую LLM-задачу оставляем неподтверждённой
        manual = api.post("/api/tasks", json={"title": "Моя личная задача вручную"}).json()
        assert manual["confirmed"] is True and manual["source_badges"][0]["kind"] == "manual"

        all_before = api.get("/api/tasks").json()
        bpmn_task = next(t for t in all_before if "BPMN" in t["title"])
        junk_task = next(t for t in all_before if "Сомнительная" in t["title"])
        api.patch(f"/api/tasks/{bpmn_task['id']}", json={"confirmed": True})

        # Проверяем превью сброса на /api/sources
        preview = api.get("/api/sources").json()["llm_summary"]["reset_preview"]
        assert preview["manual_tasks"] == 1
        assert preview["confirmed_llm_tasks"] == 1
        assert preview["unconfirmed_llm_tasks"] == 1

        # Запускаем сброс через POST /api/llm/reset
        res = api.post("/api/llm/reset", json={}).json()
        assert res["deleted_tasks"] == 1
        assert res["kept_manual_tasks"] == 1
        assert res["kept_confirmed_tasks"] == 1
        assert res["backup_path"] and Path(res["backup_path"]).exists()

        remaining = api.get("/api/tasks").json()
        remaining_ids = {t["id"] for t in remaining}
        assert remaining_ids == {manual["id"], bpmn_task["id"]}
        assert junk_task["id"] not in remaining_ids

        with factory() as s:
            g_item = s.scalar(select(Item).where(Item.external_id == "g1"))
            p_item = s.scalar(select(Item).where(Item.external_id == "p1"))
            # Сами тексты постов на месте, analysis_json очищен; угаданный курс сброшен, а маппинг канала сохранён!
            assert g_item.text.startswith("Задание по ЭКиС")
            assert g_item.analysis_json is None and g_item.course_id is None
            assert p_item.analysis_json is None and p_item.course_id == pss_course.id
            # Официальный дедлайн eLearn и срок подтверждённой BPMN-задачи сохранены!
            elearn_ev = s.scalar(select(Event).where(Event.external_id == "assign:99"))
            assert elearn_ev is not None and elearn_ev.removed_at is None
            bpmn_ev = s.scalar(select(Event).where(Event.task_id == bpmn_task["id"], Event.removed_at.is_(None)))
            assert bpmn_ev is not None
            assert s.scalar(select(LlmRun)) is None
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_standalone_document_and_consolidation_protects_confirmed_tasks(tmp_path):
    settings, engine, factory = _setup_env(tmp_path)
    try:
        with factory() as s:
            ekis = s.scalar(select(Course).where(Course.key == "ekis"))
            yadisk = Source(user_id=1, type="yadisk", name="Папка курса")
            s.add(yadisk)
            blob = Blob(sha256="b" * 64, size=2048, mime="application/pdf", storage_path="y")
            s.add(blob)
            s.flush()
            pdf = Artifact(
                external_key="yadisk:ipr.pdf",
                kind="document",
                title="Практическое задание ИПР.pdf",
                mime="application/pdf",
                size=2048,
                blob_id=blob.id,
                status="stored",
                created_at=NOW,
            )
            s.add(pdf)
            s.flush()
            s.add(ArtifactSource(artifact_id=pdf.id, source_id=yadisk.id))
            s.add(Chunk(artifact_id=pdf.id, position=0, locator={"page": 1}, text="Задание: составить индивидуальный план развития (ИПР)"))

            # Добавим дубль этой задачи из чата (подтверждённый!), задачу без курса и мусорную задачу «Проверить баллы»
            t_confirmed = Task(
                user_id=1,
                course_id=ekis.id,
                title="Составить таблицу ИПР",
                status="open",
                confidence=0.9,
                meta_json={"origin": "llm", "confirmed": True},
            )
            t_orphan = Task(
                user_id=1,
                course_id=None,
                title="Подготовить диаграмму BPMN процесса",
                status="open",
                confidence=0.85,
                meta_json={"origin": "llm", "confirmed": False},
            )
            t_noise = Task(
                user_id=1,
                course_id=ekis.id,
                title="Проверить выставленные баллы в БРС",
                status="maybe",
                confidence=0.4,
                meta_json={"origin": "llm", "confirmed": False},
            )
            s.add_all([t_confirmed, t_orphan, t_noise])
            s.commit()
            confirmed_id, orphan_id, noise_id, pdf_id = t_confirmed.id, t_orphan.id, t_noise.id, pdf.id

        # 1. Разбор самостоятельного PDF с Яндекс.Диска создаёт несвязанную задачу-дубль (например модель не указала same_as)
        doc_client = FakeClient(
            {
                "course": None,
                "tasks": [
                    {
                        "title": "Индивидуальный план развития (ИПР)",
                        "deadline": "2026-12-20T23:59",
                        "confidence": 0.85,
                        "quote": "Задание: составить индивидуальный план развития (ИПР)",
                    }
                ],
            }
        )
        d_stats = asyncio.run(run.analyze_documents(factory, settings, llm=Llm(settings, client=doc_client)))
        assert d_stats.done == 1 and d_stats.tasks == 1

        with factory() as s:
            dup_task = s.scalar(select(Task).where(Task.title.like("Индивидуальный план%")))
            dup_id = dup_task.id

        # 2. Консолидация: даже если модель ошибочно поставила confirmed_id в drop_ids И в dismiss —
        # код обязан сохранить confirmed_id, влить в него PDF-источник из dup_id, назначить курс ПСС для orphan_id и отклонить noise_id!
        cons_client = FakeClient(
            {
                "merges": [
                    {
                        "keep_id": dup_id,
                        "drop_ids": [confirmed_id],
                        "merged_title": "Попытка перезаписать подтверждённый заголовок",
                        "deadline": "2026-12-20T23:59",
                    }
                ],
                "assign_course": [{"task_id": orphan_id, "course_key": "pss"}],
                "dismiss": [
                    {"task_id": noise_id, "reason": "организационное действие, не ДЗ"},
                    {"task_id": confirmed_id, "reason": "галлюцинация модели — подтверждённую нельзя трогать"},
                ],
            }
        )
        c_stats = asyncio.run(consolidate.consolidate_tasks(factory, settings, llm=Llm(settings, client=cons_client)))
        assert c_stats.merged_dropped == 1
        assert c_stats.assigned_courses == 1
        assert c_stats.dismissed == 1  # только noise_id, а НЕ confirmed_id!

        with factory() as s:
            kept = s.get(Task, confirmed_id)
            assert kept is not None and kept.status == "open"
            assert kept.title == "Составить таблицу ИПР"  # подтверждённый заголовок не затёрт!
            assert kept.deadline is not None  # недостающий срок подтянулся из PDF-дубля
            assert s.get(Task, dup_id) is None
            # PDF-источник переехал на подтверждённую задачу!
            srcs = list(s.scalars(select(TaskSource).where(TaskSource.task_id == confirmed_id)))
            assert any(src.artifact_id == pdf_id for src in srcs)

            orphan = s.get(Task, orphan_id)
            pss = s.scalar(select(Course).where(Course.key == "pss"))
            assert orphan.course_id == pss.id
            assert s.get(Task, noise_id).status == "dismissed"
    finally:
        engine.dispose()


def test_document_page_matching_hash_refresh_and_transparent_source_api(tmp_path):
    settings, engine, factory = _setup_env(tmp_path)
    try:
        with factory() as s:
            src_pss = s.scalar(select(Source).where(Source.name == "ПСС чат"))
            pss_course = s.scalar(select(Course).where(Course.key == "pss"))
            save_items(s, src_pss, [RawItem("m_pdf", NOW, text="Материалы к практической работе в файле", author="Пиhal")])
            item = s.scalar(select(Item).where(Item.external_id == "m_pdf"))
            blob = Blob(sha256="c" * 64, size=3072, mime="application/pdf", storage_path="z")
            s.add(blob)
            s.flush()
            pdf = Artifact(
                external_key="tg:doc:multipage",
                kind="document",
                title="Методичка ПСС.pdf",
                mime="application/pdf",
                size=3072,
                blob_id=blob.id,
                status="stored",
                created_at=NOW,
            )
            s.add(pdf)
            s.flush()
            s.add(ArtifactSource(artifact_id=pdf.id, source_id=src_pss.id, item_id=item.id))
            s.add_all(
                [
                    Chunk(artifact_id=pdf.id, position=0, locator={"page": 1}, text="Титульный лист и оглавление курса ПСС"),
                    Chunk(artifact_id=pdf.id, position=1, locator={"page": 2}, text="Теоретические сведения о методологиях"),
                    Chunk(artifact_id=pdf.id, position=2, locator={"page": 3}, text="Задание 3: Построить IDEF0-диаграмму и сдать отчёт"),
                ]
            )
            elearn = Source(user_id=1, type="elearn", name="ПСС eLearn")
            s.add(elearn)
            s.flush()
            upsert_deadlines(
                s,
                elearn,
                [
                    DeadlineIn(
                        "assign:300",
                        "Лабораторная IDEF0",
                        NOW + timedelta(days=7),
                        course_id=pss_course.id,
                        url="https://elearn.urfu.ru/mod/assign/view.php?id=300",
                    )
                ],
            )
            s.commit()
            pdf_id = pdf.id
            item_id = item.id

        client = FakeClient(
            {
                "kind": "assignment",
                "course": "pss",
                "tasks": [
                    {
                        "title": "Построить IDEF0-диаграмму и сдать отчёт",
                        "source_files": [pdf_id],
                        "confidence": 0.91,
                        "quote": "Задание 3: Построить IDEF0-диаграмму и сдать отчёт",
                    }
                ],
            }
        )
        stats = asyncio.run(run.analyze_posts(factory, settings, llm=Llm(settings, client=client)))
        assert stats.tasks == 1

        # Если у прикреплённого документа обновился blob_id (перезалили файл), пост должен снова попасть в pending()
        with factory() as s:
            task = s.scalar(select(Task))
            ev = s.scalar(select(Event).where(Event.external_id == "assign:300"))
            ev.task_id = task.id
            task.deadline = ev.starts_at
            task.meta_json = {**(task.meta_json or {}), "deadline_from": "elearn"}
            it = s.get(Item, item_id)
            assert posts.pending(s) == []
            new_blob = Blob(sha256="d" * 64, size=4096, mime="application/pdf", storage_path="z2")
            s.add(new_blob)
            s.flush()
            art = s.get(Artifact, pdf_id)
            art.blob_id = new_blob.id
            s.commit()
            assert [p.id for p in posts.pending(s)] == [it.id]

        def _override_s():
            with factory() as s:
                yield s

        app.dependency_overrides[deps.get_session] = _override_s
        app.dependency_overrides[deps.settings] = lambda: settings
        api = TestClient(app)

        tasks = api.get("/api/tasks").json()
        assert len(tasks) == 1
        row = tasks[0]
        assert any("ПСС чат" in b["label"] for b in row["source_badges"])
        assert any("стр. 3" in b["label"] for b in row["source_badges"])
        assert row["source_preview"]["author"] == "Пиhal"
        assert row["source_preview"]["where"] == "ПСС чат"
        assert "IDEF0" in (row["source_preview"]["quote"] or "")

        detail = api.get(f"/api/tasks/{row['id']}").json()
        doc_src = next(s for s in detail["sources"] if s["kind"] == "document")
        assert doc_src["page"] == 3
        assert doc_src["href"].endswith(f"/documents/{pdf_id}#page-3")
        assert detail["official_deadline_source"] is not None
        assert detail["official_deadline_source"]["where"] == "ПСС eLearn"
        assert detail["official_deadline_source"]["url"] == "https://elearn.urfu.ru/mod/assign/view.php?id=300"
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
