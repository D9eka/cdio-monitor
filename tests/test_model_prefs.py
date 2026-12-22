"""Тесты настроек активных моделей (чат и обработка данных), локального режима и API model-prefs."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient
from pydantic import BaseModel

from monitor.agent.providers import (
    _parse_nightrig_slots,
    discover_providers,
    is_local_provider,
    resolve_processing_endpoint,
    save_model_prefs,
)
from monitor.api import deps
from monitor.api.app import app
from monitor.config import Settings
from monitor.db import Base, make_engine, make_session_factory
from monitor.llm import Llm, _extract_json_text, configured
from monitor.models import User


class _DummyOut(BaseModel):
    ok: bool
    note: str


def _setup(tmp_path, *, with_cloud_env: bool = True):
    db_url = f"sqlite:///{tmp_path / 'test.db'}"
    settings = Settings(
        database_url=db_url,
        data_dir=tmp_path / "data",
        llm_base_url="https://example.invalid/v1" if with_cloud_env else "",
        llm_api_key="test-key" if with_cloud_env else "",
        llm_model="test-model-fast" if with_cloud_env else "",
        lmstudio_url="http://127.0.0.1:1234/v1",
        ollama_url="http://127.0.0.1:11434/v1",
        nightrig_url="",
    )
    engine = make_engine(db_url)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as s:
        s.add(User(tg_id=1, name="Студент"))
        s.commit()

    def _override_session():
        with factory() as session:
            yield session

    app.dependency_overrides[deps.get_session] = _override_session
    app.dependency_overrides[deps.settings] = lambda: settings
    return settings, factory


def test_is_local_provider_detection():
    assert is_local_provider("lmstudio", "http://127.0.0.1:1234/v1") is True
    assert is_local_provider("ollama", "http://127.0.0.1:11434/v1") is True
    assert is_local_provider("custom", "http://localhost:8080/v1") is True
    assert is_local_provider("custom", "http://192.168.1.15:8000/v1") is True
    assert is_local_provider("cloud", "https://example.invalid/v1") is False
    assert is_local_provider("custom", "https://remote.example.invalid/api/v1") is False


def test_model_prefs_api_and_sources_summary(tmp_path):
    settings, _ = _setup(tmp_path, with_cloud_env=True)
    try:
        client = TestClient(app)

        # По умолчанию обработка идёт через облако .env (is_local=False)
        r0 = client.get("/api/agent/model-prefs?probe=false")
        assert r0.status_code == 200
        d0 = r0.json()
        assert d0["processing"]["provider_id"] == "cloud"
        assert d0["processing"]["model"] == "test-model-fast"
        assert d0["processing"]["is_local"] is False

        # Сохраняем локальную LM Studio для обработки и облако для чата
        r1 = client.put(
            "/api/agent/model-prefs",
            json={
                "chat": {"provider_id": "cloud", "model": "test-model-pro"},
                "processing": {"provider_id": "lmstudio", "model": "qwen3-8b"},
            },
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["chat"]["provider_id"] == "cloud"
        assert d1["chat"]["model"] == "test-model-pro"
        assert d1["chat"]["is_local"] is False
        assert d1["processing"]["provider_id"] == "lmstudio"
        assert d1["processing"]["model"] == "qwen3-8b"
        assert d1["processing"]["is_local"] is True

        # Проверяем, что /api/sources отражает выбранную локальную модель обработки
        rs = client.get("/api/sources")
        assert rs.status_code == 200
        llm_sum = rs.json()["llm_summary"]
        assert llm_sum["model"] == "qwen3-8b"
        assert llm_sum["is_local"] is True
    finally:
        app.dependency_overrides.clear()


def test_local_processing_configured_without_cloud_env_and_parses_think_json(tmp_path):
    settings, factory = _setup(tmp_path, with_cloud_env=False)
    try:
        assert configured(settings) is False
        save_model_prefs(settings, processing={"provider_id": "lmstudio", "model": "qwen3-8b"})
        assert configured(settings) is True
        ep = resolve_processing_endpoint(settings)
        assert ep is not None
        assert ep["model"] == "qwen3-8b"
        assert ep["is_local"] is True

        assert _extract_json_text('<think>думаю</think>\n```json\n{"ok": true, "note": "да"}\n```') == '{"ok": true, "note": "да"}'

        # Проверяем Llm.ask на фейковом локальном ответе с <think> и ```json
        class _FakeCompletions:
            async def create(self, **kwargs):
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content='<think>размышляю</think>\n```json\n{"ok": true, "note": "локально"}\n```')
                        )
                    ],
                    usage=None,
                )

        fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
        llm = Llm(settings, client=fake_client)
        with factory() as s:
            res = asyncio.run(llm.ask(s, "test_local", 1, [{"role": "user", "content": "hi"}], _DummyOut))
            assert res.ok is True
            assert res.note == "локально"
    finally:
        app.dependency_overrides.clear()


def test_nightrig_slot_discovery_and_fallback(tmp_path, monkeypatch):
    settings, _ = _setup(tmp_path, with_cloud_env=False)
    try:
        slots = _parse_nightrig_slots(
            {
                "running": [
                    {
                        "id": "quick-gemma-4-12b",
                        "alias": "gemma-4-12b",
                        "port": 1235,
                        "model": "gemma-4-12B-it-QAT-Q4_0.gguf",
                        "status": "online",
                        "urls": {"local": "http://127.0.0.1:1235/v1"},
                    },
                    {
                        "id": "stopped-slot",
                        "alias": "other",
                        "port": 1236,
                        "status": "stopped",
                        "urls": {"local": "http://127.0.0.1:1236/v1"},
                    },
                ]
            }
        )
        assert len(slots) == 1
        assert slots[0].id == "nightrig:quick-gemma-4-12b"
        assert slots[0].base_url == "http://127.0.0.1:1235/v1"
        assert slots[0].models == ["gemma-4-12b", "gemma-4-12B-it-QAT-Q4_0.gguf"]
        assert is_local_provider(slots[0].kind, slots[0].base_url) is True

        # При недоступном NightRig discover_providers не падает
        settings.nightrig_url = "http://127.0.0.1:59999"
        specs = asyncio.run(discover_providers(settings, probe=False))
        assert any(s.id == "lmstudio" for s in specs)

        # Проверяем подхват NightRig в resolve_processing_endpoint при выбранном lmstudio (офлайн порт)
        settings.lmstudio_url = "http://127.0.0.1:59998/v1"
        save_model_prefs(settings, processing={"provider_id": "lmstudio", "model": "google/gemma-4-12b-qat"})
        monkeypatch.setattr("monitor.agent.providers._discover_nightrig_sync", lambda _s: slots)
        ep = resolve_processing_endpoint(settings)
        assert ep is not None
        assert ep["provider_id"] == "nightrig:quick-gemma-4-12b"
        assert ep["base_url"] == "http://127.0.0.1:1235/v1"
        assert ep["model"] == "gemma-4-12b"
        assert ep["is_local"] is True

        # Проверяем, что NightRig на порту 1234 НЕ отбрасывается из-за совпадения с lmstudio_url
        settings.lmstudio_url = "http://127.0.0.1:1234/v1"
        nr_1234 = _parse_nightrig_slots(
            {
                "running": [
                    {
                        "id": "quick-gemma-4-26b",
                        "alias": "gemma-4-26b",
                        "port": 1234,
                        "model": "gemma-4-26B_q4_0-it.gguf",
                        "status": "online",
                        "urls": {"local": "http://127.0.0.1:1234/v1"},
                    }
                ]
            }
        )

        async def _fake_nr(_s, _http):
            return nr_1234

        async def _fake_probe(spec, _http):
            if spec.id.startswith("nightrig:"):
                spec.online = True
            return spec

        monkeypatch.setattr("monitor.agent.providers._discover_nightrig_providers", _fake_nr)
        monkeypatch.setattr("monitor.agent.providers._probe_one", _fake_probe)
        discovered = asyncio.run(discover_providers(settings, probe=True))
        ids = [s.id for s in discovered]
        assert "nightrig:quick-gemma-4-26b" in ids
        assert "lmstudio" not in ids
    finally:
        app.dependency_overrides.clear()


def test_hide_and_restore_builtin_provider_resets_prefs(tmp_path):
    settings, _ = _setup(tmp_path, with_cloud_env=True)
    try:
        client = TestClient(app)
        # Выбираем cloud в чат и ollama в обработку
        r = client.put(
            "/api/agent/model-prefs",
            json={
                "chat": {"provider_id": "cloud", "model": "test-model-fast"},
                "processing": {"provider_id": "ollama", "model": "qwen3:8b"},
            },
        )
        assert r.status_code == 200

        # Скрываем ollama — она пропадает из списка, и processing сбрасывается в null
        d_res = client.delete("/api/agent/providers/ollama")
        assert d_res.status_code == 200
        d_json = d_res.json()
        assert d_json["mode"] == "hidden"
        assert "ollama" in d_json["hidden"]
        assert all(p["id"] != "ollama" for p in d_json["providers"])

        prefs = client.get("/api/agent/model-prefs?probe=false").json()
        assert prefs["saved"]["processing"]["provider_id"] is None
        assert prefs["saved"]["chat"]["provider_id"] == "cloud"

        # Восстанавливаем ollama
        r_res = client.post("/api/agent/providers/ollama/restore")
        assert r_res.status_code == 200
        assert "ollama" not in r_res.json()["hidden"]
        assert any(p["id"] == "ollama" for p in r_res.json()["providers"])
    finally:
        app.dependency_overrides.clear()


def test_nightrig_sync_cache_fallback_on_transient_error(tmp_path, monkeypatch):
    from monitor.agent import providers as prov

    settings, _ = _setup(tmp_path, with_cloud_env=False)
    settings.nightrig_url = "http://127.0.0.1:59876"
    try:
        calls = {"n": 0}

        class _Resp:
            status_code = 200

            def json(self):
                return {
                    "running": [
                        {
                            "id": "quick-gemma-4-26b",
                            "alias": "gemma-4-26b",
                            "port": 1234,
                            "status": "online",
                            "urls": {"local": "http://127.0.0.1:1234/v1"},
                        }
                    ]
                }

        def _fake_get(url, timeout=2.0):
            calls["n"] += 1
            if calls["n"] == 1:
                return _Resp()
            raise RuntimeError("transient timeout")

        monkeypatch.setattr(prov.httpx, "get", _fake_get)
        with prov._NIGHTRIG_CACHE_LOCK:
            prov._NIGHTRIG_CACHE.clear()

        # Первый вызов кладёт слот в кэш; даже после истечения TTL одиночный сбой вернёт stale fallback
        first = prov._discover_nightrig_sync(settings)
        assert len(first) == 1 and first[0].id == "nightrig:quick-gemma-4-26b"
        with prov._NIGHTRIG_CACHE_LOCK:
            ts, items = prov._NIGHTRIG_CACHE[settings.nightrig_url]
            prov._NIGHTRIG_CACHE[settings.nightrig_url] = (ts - 10.0, items)
        second = prov._discover_nightrig_sync(settings)
        assert len(second) == 1 and second[0].id == "nightrig:quick-gemma-4-26b"
        assert calls["n"] == 2
    finally:
        app.dependency_overrides.clear()
