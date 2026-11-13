"""Резолверы ссылок: ссылка из сообщения → документы. Ядро выбирает ссылки и пишет статусы,
резолвер конкретного типа только раскрывает одну ссылку.

Контракт резолвера — OpenResolver в resolvers/base.py. Новый источник = модуль + строка в RESOLVERS.
"""

import importlib
import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from monitor.artifacts import ArtifactSync, Origin, SyncStats
from monitor.config import Settings
from monitor.models import Artifact, ArtifactSource, Item, Link, utcnow
from monitor.resolvers.base import NoAccess, NotARecording

log = logging.getLogger(__name__)

RESOLVERS = {
    "yadisk": "monitor.resolvers.yadisk",
    "elearn": "monitor.resolvers.elearn",
    "bbb": "monitor.resolvers.bbb",
    "tolk": "monitor.resolvers.tolk",
    "other": "monitor.resolvers.web",  # страницы, формы и файлы по прямым ссылкам
    "video": "monitor.resolvers.video",  # YouTube, RuTube, VK Видео: сведения и субтитры, копия по просьбе
}


@dataclass
class ResolveReport:
    links: Counter = field(default_factory=Counter)  # статусы ссылок после прогона
    errors: list[str] = field(default_factory=list)
    stats: SyncStats = field(default_factory=SyncStats)


def _network(exc: Exception) -> bool:
    text = f"{type(exc).__name__} {exc}".lower()
    return any(w in text for w in ("timed out", "timeout", "сайт не ответил", "connecterror", "connection reset"))


async def resolve_links(
    kind: str,
    session_factory: sessionmaker[Session],
    settings: Settings,
    recheck: bool = False,
    since: datetime | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    retry_delay: float = 2.0,
) -> ResolveReport:
    """Раскрывает новые ссылки типа kind; recheck=True — ещё и перепроверяет уже раскрытые.

    Каждая ссылка — отдельная транзакция: ошибка на одной не откатывает остальные.
    since — только ссылки из сообщений не старше этой даты. Старые пересланные материалы
    (записи прошлых лет, гигабайты видео) так не качаются, пока их не попросят явно;
    решать по смыслу, что из старого нужно, будет LLM.
    """
    if kind not in RESOLVERS:
        raise KeyError(f"Раскрытие ссылок типа {kind} пока не поддерживается")
    module = importlib.import_module(RESOLVERS[kind])

    statuses = ["new", "failed"] + (["resolved", "no_access"] if recheck else [])
    report = ResolveReport()
    courses = _config_courses(settings)
    with session_factory() as session:
        async with module.open_resolver(settings, session, transport=transport, retry_delay=retry_delay) as resolve:
            query = select(Link.id, Link.url).where(Link.kind == kind, Link.status.in_(statuses)).order_by(Link.id)
            if since is not None:
                query = query.join(Item, Item.id == Link.item_id).where(Item.created_at >= since)
            rows = session.execute(query).all()
            for link_id, url in rows:
                link = session.get(Link, link_id)
                sync = ArtifactSync(session, settings, report.stats)
                failed_before = report.stats.statuses["failed"]
                try:
                    origin = _origin(session, link)
                    await resolve(sync, url, origin)
                    if origin.course_id is None:
                        _course_from_title(session, link, courses)
                    failed = report.stats.statuses["failed"] - failed_before
                    if failed:
                        # Раскрыто, но не всё скачалось: следующий обычный прогон повторит ссылку
                        link.status, link.error = "failed", f"не скачано файлов: {failed}"
                        report.errors.append(f"{url}: {link.error}")
                    else:
                        link.status, link.error = "resolved", None
                except NotARecording as exc:
                    session.rollback()
                    link = session.get(Link, link_id)
                    link.status, link.error = "skipped", str(exc)
                except NoAccess as exc:
                    session.rollback()
                    link = session.get(Link, link_id)
                    link.status, link.error = "no_access", str(exc)
                    _close(ArtifactSync(session, settings, report.stats), session, link)
                except Exception as exc:
                    session.rollback()
                    if _network(exc):
                        # Сайт не ответил: повторится при следующем прогоне, трейс в журнале не нужен
                        log.warning("Ссылка %s: сайт не ответил (%s)", url, str(exc)[:200])
                    else:
                        log.exception("Ошибка раскрытия ссылки %s", url)
                    link = session.get(Link, link_id)
                    link.status, link.error = "failed", f"{type(exc).__name__}: {exc}"
                    report.errors.append(f"{url}: {link.error}")
                link.resolved_at = utcnow()
                report.links[link.status] += 1
                session.commit()
    return report


def _config_courses(settings: Settings) -> list:
    """Курсы из sources.yaml для угадывания курса по названию; без файла угадывания нет."""
    from monitor.sources_config import load_sources

    try:
        return load_sources(settings.sources_file).courses
    except (FileNotFoundError, ValueError):
        return []


def _course_from_title(session: Session, link: Link, courses: list) -> None:
    """Сообщение со ссылкой курса не дало: курс по названию документа.

    В названиях записей пар обычно есть дисциплина или фамилия преподавателя:
    «Запись Цифровые технологии управления предприятием (Баженов О.В. СБ 10:15)».
    """
    from monitor.models import Course
    from monitor.sources_config import guess_course

    tops = session.scalars(
        select(Artifact)
        .join(ArtifactSource, ArtifactSource.artifact_id == Artifact.id)
        .where(ArtifactSource.link_id == link.id, Artifact.parent_id.is_(None), Artifact.course_id.is_(None))
    )
    for art in tops:
        cfg = guess_course(art.title or "", courses)
        course = session.scalar(select(Course).where(Course.key == cfg.key)) if cfg else None
        if course is None:
            continue
        stack = [art]
        while stack:  # курс получают и файлы внутри записи
            node = stack.pop()
            if node.course_id is None:
                node.course_id = course.id
            stack.extend(session.scalars(select(Artifact).where(Artifact.parent_id == node.id)))


def _origin(session: Session, link: Link) -> Origin:
    item = session.get(Item, link.item_id)
    return Origin(source_id=item.source_id, item_id=item.id, link_id=link.id, course_id=item.course_id)


def _close(sync: ArtifactSync, session: Session, link: Link) -> None:
    """Ссылку закрыли: верхние документы, раскрытые по ней раньше, помечаются удалёнными."""
    tops = session.scalars(
        select(Artifact)
        .join(ArtifactSource, ArtifactSource.artifact_id == Artifact.id)
        .where(ArtifactSource.link_id == link.id, Artifact.parent_id.is_(None))
    )
    for art in tops:
        sync.remove(art)
