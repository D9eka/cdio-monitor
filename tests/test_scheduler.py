"""Автообновление: задачи по очереди, ошибка одной не мешает другим, протухший вход виден."""

from sqlalchemy import select

from monitor.config import Settings
from monitor.db import make_session_factory
from monitor.lk.client import SessionExpired
from monitor.models import Source
from monitor.scheduler import AutoSync, _mark_expired
from monitor.sources_config import ensure_owner


def make(engine, tmp_path, minutes=60):
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", auto_sync_minutes=minutes)
    return AutoSync(settings, make_session_factory(engine))


def test_default_jobs_without_telegram_api(engine, tmp_path):
    auto = make(engine, tmp_path)
    assert list(auto.jobs) == ["sources", "texts", "schedule", "video_copies", "keepalive"]  # нет ключа нейронки и auto_resolve_links=False
    assert auto.jobs["sources"][0].every_minutes == 60 and auto.jobs["schedule"][0].every_minutes == 360

    settings_with_links = Settings(_env_file=None, data_dir=tmp_path / "data", auto_sync_minutes=60, auto_resolve_links=True)
    auto_links = AutoSync(settings_with_links, make_session_factory(engine))
    assert list(auto_links.jobs) == ["sources", "links", "recheck", "texts", "schedule", "video_copies", "keepalive"]


def test_failing_job_does_not_stop_others(engine, tmp_path):
    auto = make(engine, tmp_path)
    calls = []

    def broken(settings, factory):
        raise SessionExpired("Сессия ЛК истекла. Выполните: monitor lk login")

    def boom(settings, factory):
        raise ValueError("сломалось")

    def fine(settings, factory):
        calls.append("fine")
        return "новых записей 3"

    auto.jobs.clear()
    auto.add("a", "A", 60, broken)
    auto.add("b", "B", 60, boom)
    auto.add("c", "C", 60, fine)
    for name in auto.jobs:
        auto.run(name)
    status = {s["name"]: s for s in auto.status()}
    assert status["a"]["ok"] is False and status["a"]["result"].startswith("Сессия ЛК истекла")
    assert status["b"]["result"] == "ValueError: сломалось"
    assert status["c"]["ok"] is True and status["c"]["result"] == "новых записей 3" and calls == ["fine"]
    assert all(not s["running"] and s["last_finished"] for s in status.values())


def test_start_and_shutdown_schedule_jobs(engine, tmp_path):
    auto = make(engine, tmp_path)
    auto.start()
    try:
        assert all(s["next_run"] is not None for s in auto.status())
    finally:
        auto.shutdown()


def test_expired_token_marks_sources(session, engine, tmp_path):
    user = ensure_owner(session, None)
    session.add(Source(user_id=user.id, type="elearn", name="Курс", config_json={}))
    session.commit()
    _mark_expired(make_session_factory(engine), "elearn")
    session.expire_all()
    assert session.scalar(select(Source.last_status)) == "auth_expired"
