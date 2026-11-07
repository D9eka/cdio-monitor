"""Резолверы ссылок: ссылка из сообщения → документы. Ядро выбирает ссылки и пишет статусы,
резолвер конкретного типа только раскрывает одну ссылку.
"""

import logging
from collections import Counter
from dataclasses import dataclass, field

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from monitor.artifacts import ArtifactSync, Origin, SyncStats
from monitor.config import Settings
from monitor.models import Artifact, ArtifactSource, Item, Link, utcnow

log = logging.getLogger(__name__)

SUPPORTED = ("yadisk",)


@dataclass
class ResolveReport:
    links: Counter = field(default_factory=Counter)  # статусы ссылок после прогона
    errors: list[str] = field(default_factory=list)
    stats: SyncStats = field(default_factory=SyncStats)


async def resolve_links(
    kind: str,
    session_factory: sessionmaker[Session],
    settings: Settings,
    recheck: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
    retry_delay: float = 2.0,
) -> ResolveReport:
    """Раскрывает новые ссылки типа kind; recheck=True — ещё и перепроверяет уже раскрытые.

    Каждая ссылка — отдельная транзакция: ошибка на одной не откатывает остальные.
    """
    if kind not in SUPPORTED:
        raise KeyError(f"Раскрытие ссылок типа {kind} пока не поддерживается")
    from monitor.resolvers import yadisk

    statuses = ["new", "failed"] + (["resolved", "no_access"] if recheck else [])
    report = ResolveReport()
    async with httpx.AsyncClient(transport=transport, timeout=60) as http:
        client = yadisk.YaDiskClient(http, retry_delay=retry_delay)
        with session_factory() as session:
            rows = session.execute(
                select(Link.id, Link.url).where(Link.kind == kind, Link.status.in_(statuses)).order_by(Link.id)
            ).all()
            for link_id, url in rows:
                link = session.get(Link, link_id)
                sync = ArtifactSync(session, settings, report.stats)
                failed_before = report.stats.statuses["failed"]
                try:
                    await yadisk.resolve_link(client, sync, url, _origin(session, link))
                    failed = report.stats.statuses["failed"] - failed_before
                    if failed:
                        # Раскрыто, но не всё скачалось: следующий обычный прогон повторит ссылку
                        link.status, link.error = "failed", f"не скачано файлов: {failed}"
                        report.errors.append(f"{url}: {link.error}")
                    else:
                        link.status, link.error = "resolved", None
                except yadisk.NoAccess as exc:
                    session.rollback()
                    link = session.get(Link, link_id)
                    link.status, link.error = "no_access", str(exc)
                    _close(ArtifactSync(session, settings, report.stats), session, link)
                except Exception as exc:
                    session.rollback()
                    log.exception("Ошибка раскрытия ссылки %s", url)
                    link = session.get(Link, link_id)
                    link.status, link.error = "failed", f"{type(exc).__name__}: {exc}"
                    report.errors.append(f"{url}: {link.error}")
                link.resolved_at = utcnow()
                report.links[link.status] += 1
                session.commit()
    return report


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
