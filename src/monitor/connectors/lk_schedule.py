"""Расписание пар из ЛК УрФУ: /s/schedule/schedule?startTime=<unix>, HTML-фрагмент на две недели.

Навигация в ЛК шагает по неделе, страница показывает две. Забираем неделю назад и несколько вперёд,
пары за этот период приводятся к ЛК (schedule.import_entries), ручные правки не трогаются.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from monitor.config import Settings
from monitor.lk.client import COOKIES_KIND, LK_SESSION, LK_URL, LkClient, SessionExpired, make_http
from monitor.models import User
from monitor.schedule import Entry, ImportStats, ensure_source, import_entries, parse_week
from monitor.secrets import get_secret
from monitor.sources_config import load_sources

PAGE = timedelta(days=14)


async def sync_schedule(session: Session, settings: Settings, client: LkClient, user: User, weeks_ahead: int = 4,
                        weeks_back: int = 1) -> ImportStats:
    """weeks_back — сколько недель назад: прошедшие пары нужны, чтобы к ним привязались записи и сводки."""
    _, html = await client.page("/s/schedule/schedule", xhr=True)
    first, prev, nxt = parse_week(html)
    if prev is None or nxt is None:
        start = datetime.now(UTC)
        entries = first
        period = (min((e.starts_at for e in first), default=start), start + PAGE)
    else:
        step = (nxt - prev) // 2  # шаг навигации (неделя)
        current = nxt - step  # начало текущей страницы
        # Страница показывает две недели: назад и вперёд шагаем по две
        back = [current - step - 2 * step * i for i in range(max(1, -(-weeks_back // 2)))]
        starts = back + [current + step + 2 * step * i for i in range(max(1, weeks_ahead // 2))]
        by_id: dict[str, Entry] = {e.external_id: e for e in first}
        for t in starts:
            _, page = await client.page(f"/s/schedule/schedule?startTime={t}", xhr=True)
            for e in parse_week(page)[0]:
                by_id[e.external_id] = e
        entries = list(by_id.values())
        last = max(starts + [current])
        period = (datetime.fromtimestamp(min(starts + [current]), UTC), datetime.fromtimestamp(last, UTC) + PAGE)

    source = ensure_source(session, user)
    try:
        courses = load_sources(settings.sources_file).courses
    except FileNotFoundError:
        courses = []
    stats = import_entries(session, user, source, entries, period, courses)
    source.last_synced_at = datetime.now(UTC)
    source.last_status = "ok"
    return stats


async def sync_from_lk(session: Session, settings: Settings, user: User, weeks_ahead: int = 4, transport=None,
                       weeks_back: int = 1) -> ImportStats:
    """Расписание с сохранённым входом в ЛК.

    Через LK_SESSION автоматически сохраняет свежие Set-Cookie и при протухании пробует тихо
    обновить сессию через постоянный профиль data/browser/lk. Статус auth_expired ставится,
    только если тихое обновление не помогло.
    """
    cookies = get_secret(session, settings, user.id, COOKIES_KIND, LK_URL)
    if cookies is None and not LK_SESSION.has_profile(settings):
        raise RuntimeError("Нет входа в ЛК. Выполните: monitor lk login")
    try:
        return await LK_SESSION.run_with_refresh(
            session,
            settings,
            lambda http: sync_schedule(session, settings, LkClient(http), user, weeks_ahead, weeks_back),
            user_id=user.id,
            transport=transport,
        )
    except SessionExpired:
        session.rollback()
        ensure_source(session, user).last_status = "auth_expired"
        session.commit()
        raise
