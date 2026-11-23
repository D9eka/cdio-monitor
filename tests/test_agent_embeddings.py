"""Тесты локального векторного поиска (embeddings.py), гибридного RRF, авто-RAG и парсера <think>."""

import asyncio
import json

import httpx
import numpy as np
import pytest

from monitor.agent import embeddings as emb
from monitor.agent import providers as prov
from monitor.agent import workspace as ws
from monitor.agent.runner import ThinkStreamSplitter, run_agent_stream
from monitor.api import deps
from monitor.auth import ensure_group
from monitor.config import Settings
from monitor.db import Base, make_engine, make_session_factory
from monitor.models import Artifact, ChatThread, Chunk, Course, Program, User
from monitor.sources_config import ensure_owner


@pytest.fixture
def env(tmp_path):
    engine = make_engine(f"sqlite:///{(tmp_path / 'emb.db').as_posix()}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", embedding_model="test-bge-m3")
    with factory() as s:
        owner = ensure_owner(s, None)
        ensure_group(s, owner)
        prog = Program(code="se", name="СИ")
        s.add(prog)
        s.flush()
        c = Course(program_id=prog.id, key="psi", name="Практики системной инженерии", short_name="ПСИ")
        s.add(c)
        s.flush()
        art1 = Artifact(course_id=c.id, kind="pdf", title="ТРИЗ и противоречия.pdf")
        art2 = Artifact(course_id=c.id, kind="pdf", title="Расписание звонков.pdf")
        s.add_all([art1, art2])
        s.flush()
        ch1 = Chunk(artifact_id=art1.id, position=0, locator={"page": 1}, text="Матрица Альтшуллера помогает снимать технические противоречия.")
        ch2 = Chunk(artifact_id=art2.id, position=0, locator={"page": 1}, text="Первая пара начинается в 8:30 утра.")
        s.add_all([ch1, ch2])
        s.commit()
        ids = {"owner_id": owner.id, "course_id": c.id, "ch1": ch1.id, "ch2": ch2.id}
    return factory, settings, ids


def _fake_embed(texts: list[str], _http=None) -> np.ndarray:
    """Простой детерминированный 4D-эмбеддер: семантика «конфликт/противоречие» -> ось 0, «время/пара» -> ось 1."""
    out = []
    for t in texts:
        low = t.lower()
        v = np.array([
            1.0 if any(w in low for w in ("противореч", "альтшуллер", "конфликт", "триз")) else 0.05,
            1.0 if any(w in low for w in ("пара", "утра", "8:30", "звонк")) else 0.05,
            0.1,
            0.1,
        ], dtype=np.float32)
        v /= np.linalg.norm(v)
        out.append(v)
    return np.vstack(out)


def test_incremental_indexing_and_semantic_hybrid_search(env):
    factory, settings, ids = env
    res1 = emb.index_chunks(factory, settings, model="test-bge-m3", embed_fn=_fake_embed)
    assert res1["indexed_now"] == 2 and res1["total_indexed"] == 2

    # Повторный прогон инкрементально пропускает уже проиндексированные чанки
    res2 = emb.index_chunks(factory, settings, model="test-bge-m3", embed_fn=_fake_embed)
    assert res2["indexed_now"] == 0 and res2["skipped"] == 2

    # Смысловой запрос («как решать конфликты» — нет ни одного точного слова из ch1!)
    vec_hits = emb.vector_search_chunks(settings, "как решать конфликты", embed_fn=lambda ts: _fake_embed(ts))
    assert vec_hits and vec_hits[0][0] == ids["ch1"]

    with factory() as s:
        hyb = emb.hybrid_search_chunks(s, settings, "как решать конфликты", embed_fn=lambda ts: _fake_embed(ts))
        assert hyb and hyb[0][0] == ids["ch1"] and hyb[0][2] == "vector"


def test_think_stream_splitter_handles_split_tags():
    sp = ThinkStreamSplitter()
    collected: list[tuple[str, str]] = []
    for part in ["<thi", "nk>Внутренняя ", "мысль</th", "ink>Чистый ", "ответ!"]:
        collected.extend(sp.feed(part))
    collected.extend(sp.flush())

    think = "".join(t for k, t in collected if k == "think")
    text = "".join(t for k, t in collected if k == "text")
    assert think == "Внутренняя мысль"
    assert text == "Чистый ответ!"


def test_provider_probe_detects_capabilities_and_filters_embeddings(env):
    _, settings, _ = env
    spec = prov.ProviderSpec(id="lmstudio", name="LM Studio", kind="lmstudio", base_url="http://127.0.0.1:1234/v1")

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "models": [
                {"name": "skaz-gm", "type": "llm", "capabilities": ["completion"]},
                {"name": "qwen3-14b", "type": "llm", "capabilities": ["completion", "tools"]},
                {"name": "text-embedding-bge-m3", "type": "embeddings", "capabilities": []},
            ]
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            await prov._probe_one(spec, http)

    asyncio.run(run())
    assert spec.online is True
    assert spec.models == ["skaz-gm", "qwen3-14b"]
    assert spec.embedding_models == ["text-embedding-bge-m3"]
    assert spec.model_supports_tools("skaz-gm") is False
    assert spec.model_supports_tools("qwen3-14b") is True


def test_auto_rag_mode_for_model_without_tools(env):
    factory, settings, ids = env
    ws.write_text(settings, "knowledge", "courses/psi/overview.md", "# ПСИ\nСильные лекции по ТРИЗ и ArchiMate.")

    captured_messages: list[dict] = []

    class FakeCompletions:
        async def create(self, **kwargs):
            assert "tools" not in kwargs  # не передаём tools модели без поддержки!
            captured_messages.extend(kwargs["messages"])

            async def gen():
                delta1 = type("D", (), {"content": "<think>Анализирую материалы</think>Материалы по ПСИ сильные.", "reasoning_content": None, "tool_calls": None})()
                yield type("C", (), {"choices": [type("Ch", (), {"delta": delta1})()], "usage": None})()

            return gen()

    fake_client = type("Client", (), {"chat": type("Chat", (), {"completions": FakeCompletions()})()})()
    fake_spec = prov.ProviderSpec(
        id="lmstudio", name="LM Studio", kind="lmstudio", base_url="http://127.0.0.1:1234/v1",
        model_tools={"skaz-gm": False},
    )

    with factory() as s:
        u = s.get(User, ids["owner_id"])
        viewer = deps.Viewer(u, ensure_group(s, u), "steward", u)
        t = ChatThread(user_id=u.id, title="Тест")
        s.add(t)
        s.commit()
        tid = t.id

    async def run():
        evs = []
        async for ev in run_agent_stream(
            factory, settings, viewer, tid, "Оцени текущие учебные материалы",
            client_override=(fake_client, fake_spec, "skaz-gm"),
        ):
            evs.append(ev)
        return evs

    events = asyncio.run(run())
    assert any(e["event"] == "thinking_delta" and "Анализирую" in e["data"]["text"] for e in events)
    done = next(e for e in events if e["event"] == "done")["data"]["message"]
    assert done["content"] == "Материалы по ПСИ сильные."
    assert done["thinking"] == "Анализирую материалы"
    # Проверяем, что реальный Wiki overview попал в контекст пользователя
    assert any("ТРИЗ и ArchiMate" in str(m.get("content", "")) for m in captured_messages)
