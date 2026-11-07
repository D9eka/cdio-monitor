"""Синхронизация источников одного типа: health → fetch_new → save_items → курсор, всё в одной транзакции."""

import logging
from dataclasses import dataclass, field

from sqlalchemy.orm import Session, sessionmaker

from monitor.config import Settings
from monitor.connectors import ConnectorFactory
from monitor.connectors.base import Status
from monitor.ingest import IngestStats, save_items
from monitor.models import Source, utcnow
from monitor.sources_config import SourcesFile, apply_sources

log = logging.getLogger(__name__)


@dataclass
class SourceReport:
    name: str
    status: str
    stats: IngestStats = field(default_factory=IngestStats)
    error: str | None = None


async def sync_type(
    source_type: str,
    cfg: SourcesFile,
    settings: Settings,
    session_factory: sessionmaker[Session],
    factory: ConnectorFactory,
) -> list[SourceReport]:
    reports: list[SourceReport] = []
    with session_factory() as session:
        sources = [s for s in apply_sources(session, cfg, settings.owner_tg_id) if s.type == source_type]
        session.commit()
        if not sources:
            return reports

        async with factory(settings) as make_connector:
            for source in sources:
                reports.append(await _sync_one(session, source, make_connector))
    return reports


async def _sync_one(session: Session, source: Source, make_connector) -> SourceReport:
    # Ошибка одного источника не останавливает остальные
    report = SourceReport(name=source.name, status=Status.ERROR)
    try:
        connector = make_connector(source)
        status = await connector.health()
        if status != Status.OK:
            report.status = status
            source.last_status = status
            session.commit()
            return report

        raw_items, cursor = await connector.fetch_new(source.cursor)
        report.stats = save_items(session, source, raw_items)
        source.cursor = cursor
        source.last_synced_at = utcnow()
        source.last_status = Status.OK
        session.commit()
        report.status = Status.OK
    except Exception as exc:
        session.rollback()
        log.exception("Ошибка синхронизации источника %s", source.name)
        report.error = f"{type(exc).__name__}: {exc}"
        source.last_status = Status.ERROR
        session.commit()
    return report
