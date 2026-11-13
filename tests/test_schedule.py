"""Расписание из ЛК и ручные правки поверх него."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from monitor.lk.client import LkClient, SessionExpired, cookie_jar
from monitor.models import Course, Event, EventOverride
from monitor.schedule import LOCAL_TZ, add_override, effective, ensure_source, import_entries, parse_week, reevaluate
from monitor.sources_config import CourseCfg, SourcesFile, apply_sources, ensure_owner

HTML = (Path(__file__).parent / "fixtures" / "lk_schedule.html").read_text(encoding="utf-8")
COURSES = [
    CourseCfg(key="ioie", name="Инженерная онтология и эпистемология", short_name="ИОиЭ"),
    CourseCfg(key="ctup", name="Цифровые технологии управления предприятием", short_name="ЦТУП"),
]
PERIOD = (datetime(2026, 11, 2, tzinfo=UTC), datetime(2026, 11, 23, tzinfo=UTC))


@pytest.fixture
def ctx(session):
    apply_sources(session, SourcesFile.model_validate(
        {"program": {"code": "x", "name": "x"}, "courses": [c.model_dump() for c in COURSES]}))
    user = ensure_owner(session, None)
    return session, user, ensure_source(session, user)


def load(ctx, html=HTML):
    session, user, source = ctx
    stats = import_entries(session, user, source, parse_week(html)[0], PERIOD, COURSES)
    session.flush()
    return stats


def event(session, external_id) -> Event:
    return session.scalar(select(Event).where(Event.external_id == external_id))


def test_parse_week():
    entries, prev, nxt = parse_week(HTML)
    assert (prev, nxt) == (1793559600, 1794769200)
    first = entries[0]
    assert first.external_id == "1001"
    assert first.title == "Инженерная онтология и эпистемология"
    assert first.starts_at == datetime(2026, 11, 9, 17, 40, tzinfo=LOCAL_TZ)
    assert first.ends_at == datetime(2026, 11, 9, 19, 5, tzinfo=LOCAL_TZ)
    assert (first.kind, first.location, first.teacher, first.npair) == (
        "Практические занятия", "BigBlueButton", "Шишкин Р.М.", "6")  # задвоенное место схлопнуто
    assert entries[2].teacher is None and entries[2].location == "Ф214"


def test_import_is_idempotent_and_maps_courses(ctx):
    session = ctx[0]
    assert load(ctx).added == 3
    stats = load(ctx)
    assert (stats.added, stats.updated, stats.removed) == (0, 0, 0)
    assert session.get(Course, event(session, "1002").course_id).key == "ctup"
    assert event(session, "1003").course_id is None  # дисциплины нет в sources.yaml


def test_pair_removed_from_lk(ctx):
    session = ctx[0]
    load(ctx)
    without = HTML.replace('data-event-id="1003"', 'data-event-id="9999"')
    stats = load(ctx, without)
    assert stats.removed == 1 and event(session, "1003").removed_at is not None


def test_overrides_survive_reimport(ctx):
    session, user, _ = ctx
    load(ctx)
    cancel = add_override(session, event(session, "1001"), "cancel")
    new_start = datetime(2026, 11, 14, 13, 0, tzinfo=LOCAL_TZ)
    move = add_override(session, event(session, "1002"), "edit", {"starts_at": new_start, "location": "Онлайн"})
    load(ctx)  # повторный импорт

    assert (cancel.status, move.status) == ("active", "active")
    rows = {r["id"]: r for r in effective(session, user, *PERIOD)}
    assert rows[event(session, "1001").id]["status"] == "cancelled"
    moved = rows[event(session, "1002").id]
    assert moved["starts_at"] == new_start and moved["location"] == "Онлайн"


def test_conflict_when_lk_changes_edited_pair(ctx):
    session = ctx[0]
    load(ctx)
    override = add_override(session, event(session, "1002"), "edit", {"location": "Онлайн"})
    load(ctx, HTML.replace("ПШ-205", "ПШ-301"))  # ЛК поменял аудиторию иначе
    assert override.status == "conflict"


def test_applied_when_lk_agrees(ctx):
    session = ctx[0]
    load(ctx)
    override = add_override(session, event(session, "1002"), "edit", {"location": "Онлайн"})
    load(ctx, HTML.replace("<span class=\"info\">ПШ-205</span>", "<span class=\"info\">Онлайн</span>"))
    assert override.status == "applied"


def test_cancel_applied_when_pair_disappears(ctx):
    session = ctx[0]
    load(ctx)
    override = add_override(session, event(session, "1003"), "cancel")
    load(ctx, HTML.replace('data-event-id="1003"', 'data-event-id="9999"'))
    reevaluate(session, event(session, "1003"))
    assert override.status == "applied"


def test_manual_pair_is_kept(ctx):
    session, user, _ = ctx
    load(ctx)
    manual = Event(user_id=user.id, kind="class", title="Консультация", meta_json={},
                   starts_at=datetime(2026, 11, 12, 10, 0, tzinfo=UTC), ends_at=datetime(2026, 11, 12, 11, 0, tzinfo=UTC))
    session.add(manual)
    session.flush()
    load(ctx)  # импорт ЛК не трогает пары без source_id
    rows = {r["id"]: r for r in effective(session, user, *PERIOD)}
    assert rows[manual.id]["manual"] is True and rows[manual.id]["status"] == "ok"


# --- клиент ЛК ---


def test_session_expired_on_redirect_to_sso():
    def handler(request):
        if request.url.host == "istudent.urfu.ru":
            return httpx.Response(302, headers={"location": "https://keys.urfu.ru/auth/realms/urfu-lk/protocol/openid-connect/auth"})
        return httpx.Response(200, text="вход")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            await LkClient(http, retry_delay=0).page("/s/schedule/schedule", xhr=True)

    with pytest.raises(SessionExpired):
        asyncio.run(go())



def test_session_expired_on_401():
    async def go():
        transport = httpx.MockTransport(lambda request: httpx.Response(401, text="Unauthorized"))
        async with httpx.AsyncClient(transport=transport) as http:
            await LkClient(http, retry_delay=0).page("/s/schedule/schedule", xhr=True)

    with pytest.raises(SessionExpired):
        asyncio.run(go())

def test_xhr_header_and_cookies():
    seen = {}

    def handler(request):
        seen["xhr"] = request.headers.get("x-requested-with")
        seen["cookie"] = request.headers.get("cookie")
        return httpx.Response(200, text=HTML)

    jar = cookie_jar(json.dumps([{"name": "sid", "value": "abc", "domain": "istudent.urfu.ru", "path": "/"}]))

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), cookies=jar) as http:
            return await LkClient(http, retry_delay=0).page("/s/schedule/schedule", xhr=True)

    asyncio.run(go())
    assert seen == {"xhr": "XMLHttpRequest", "cookie": "sid=abc"}


class FakeLk:
    """ЛК, который на любую страницу отдаёт один и тот же фрагмент и запоминает, что просили."""

    def __init__(self):
        self.asked: list[str] = []

    async def page(self, path: str, xhr: bool = False):
        self.asked.append(path)
        return "https://istudent.urfu.ru" + path, HTML


def test_sync_goes_back_for_whole_semester(ctx, tmp_path):
    from monitor.config import Settings
    from monitor.connectors.lk_schedule import sync_schedule

    session, user, _ = ctx
    settings = Settings(_env_file=None, data_dir=tmp_path, sources_file=tmp_path / "нет.yaml")
    lk = FakeLk()
    asyncio.run(sync_schedule(session, settings, lk, user, weeks_ahead=4, weeks_back=16))
    times = sorted(int(p.split("=")[1]) for p in lk.asked if "startTime" in p)
    week, current = 7 * 86400, 1794769200 - 7 * 86400  # из навигации в фикстуре: prev и next через две недели
    back = [current - week - 2 * week * i for i in range(8)]  # 16 недель назад — 8 страниц по две недели
    assert times == sorted(back + [current + week, current + 3 * week])

    lk_default = FakeLk()
    asyncio.run(sync_schedule(session, settings, lk_default, user))
    assert len([p for p in lk_default.asked if "startTime" in p]) == 3  # как раньше: неделя назад и 4 вперёд
