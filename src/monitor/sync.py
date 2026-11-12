"""Синхронизация источников одного типа: health → fetch_new → save_items → курсор, всё в одной транзакции.

Если у коннектора есть deadlines и sync_files, после записей забираются сроки и файлы
(каждое отдельной транзакцией).
"""

import logging
from dataclasses import dataclass, field

from sqlalchemy.orm import Session, sessionmaker

from monitor.artifacts import ArtifactSync, SyncStats
from monitor.config import Settings
from monitor.connectors import ConnectorFactory, ConnectorSession
from monitor.connectors.base import Status
from monitor.deadlines import DeadlineStats, upsert_deadlines
from monitor.ingest import IngestStats, store_batch
from monitor.models import Source
from monitor.sources_config import SourcesFile, apply_sources

log = logging.getLogger(__name__)


@dataclass
class SourceReport:
    name: str
    status: str
    stats: IngestStats = field(default_factory=IngestStats)
    files: SyncStats | None = None
    deadlines: DeadlineStats | None = None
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

        async with factory(settings, session) as cs:
            discover = getattr(cs, "discover", None)
            if discover is not None:
                # Источник сам находит свои ленты (курсы eLearn); заданные в sources.yaml не дублируются
                known = {s.id for s in sources}
                sources += [s for s in await discover(session, cfg) if s.id not in known]
                session.commit()
            for source in sources:
                reports.append(await _sync_one(session, settings, source, cs))
    return reports


async def _sync_one(session: Session, settings: Settings, source: Source, cs: ConnectorSession) -> SourceReport:
    # Ошибка одного источника не останавливает остальные
    report = SourceReport(name=source.name, status=Status.ERROR)
    try:
        connector = cs.connector(source)
        status = await connector.health()
        if status != Status.OK:
            report.status = status
            source.last_status = status
            session.commit()
            return report

        raw_items, cursor = await connector.fetch_new(source.cursor)
        report.stats = store_batch(session, source, raw_items, cursor)
        report.status = Status.OK
    except Exception as exc:
        session.rollback()
        log.exception("Ошибка синхронизации источника %s", source.name)
        report.error = f"{type(exc).__name__}: {exc}"
        source.last_status = Status.ERROR
        session.commit()
        return report

    deadlines = getattr(connector, "deadlines", None)
    if deadlines is not None:
        try:
            report.deadlines = upsert_deadlines(session, source, await deadlines())
            session.commit()
        except Exception as exc:
            session.rollback()
            log.exception("Ошибка сроков источника %s", source.name)
            report.error = f"сроки: {type(exc).__name__}: {exc}"

    sync_files = getattr(connector, "sync_files", None)
    if sync_files is not None:
        report.files = SyncStats()
        try:
            await sync_files(ArtifactSync(session, settings, report.files), source)
            session.commit()
        except Exception as exc:
            session.rollback()
            log.exception("Ошибка загрузки файлов источника %s", source.name)
            report.error = f"файлы: {type(exc).__name__}: {exc}"
    return report
