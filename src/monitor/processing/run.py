"""Прогон нейронки по постам и парам: только новое и изменённое, вызовы параллельно, ошибки не останавливают.

Посты идут «дорожками» по курсу (общий чат — по темам): внутри дорожки по порядку (новая задача должна увидеть прежние, чтобы
склеиться), разные курсы одновременно (LLM_PARALLEL). Пары — по записи, окна одной записи по порядку.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from monitor.config import Settings
from monitor.llm import Llm, LlmError, configured as llm_configured, estimate_tokens
from monitor.models import Artifact, Course, Item, LlmRun, Source, User
from monitor.processing import documents, posts, transcripts
from monitor.processing.tasks import llm_source, sync_deadlines
from monitor.updates import CourseIndex

log = logging.getLogger(__name__)


@dataclass
class RunStats:
    done: int = 0
    failed: int = 0
    skipped_noise: int = 0
    tasks: int = 0
    queued: int = 0
    kinds: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    tokens_estimate: int = 0


def _courses(session: Session) -> list[Course]:
    return [c for c in session.scalars(select(Course).order_by(Course.id)) if c.key and c.current_status != "ignore"]


def dry_run_posts(session: Session, limit: int = 0, since: datetime | None = None) -> tuple[RunStats, list[dict] | None]:
    """Сколько постов уйдёт в нейронку и примерно токенов; пример промпта первого поста."""
    stats = RunStats()
    courses = _courses(session)
    index = CourseIndex(courses)
    sample = None
    for item in posts.pending(session, limit, since):
        if posts.is_noise(item):
            stats.skipped_noise += 1
            continue
        messages = posts.build_messages(session, item, courses, index)
        sample = sample or messages
        stats.done += 1
        stats.tokens_estimate += estimate_tokens(messages) + 400
    return stats, sample


def dry_run_transcripts(session: Session, limit: int = 0) -> tuple[RunStats, list[dict] | None]:
    stats = RunStats()
    sample = None
    for folder in transcripts.pending(session, limit):
        for messages in transcripts.plan(session, folder):
            sample = sample or messages
            stats.tokens_estimate += estimate_tokens(messages) + 300
        stats.done += 1
    return stats, sample


async def analyze_posts(factory: sessionmaker[Session], settings: Settings, limit: int = 0, since: datetime | None = None,
                        llm: Llm | None = None, progress: Callable[[int, int], None] | None = None) -> RunStats:
    llm = llm or Llm(settings)
    stats = RunStats()
    with factory() as session:
        courses = _courses(session)
        index = CourseIndex(courses)
        todo = posts.pending(session, limit, since)
        # Без курса (общий чат) — отдельная дорожка на каждую тему: иначе сотни постов идут строго по одному
        lanes: dict[object, list[int]] = {}
        for item in todo:
            key = item.course_id if item.course_id is not None else (item.source_id, item.thread_id)
            lanes.setdefault(key, []).append(item.id)
        total, counter = len(todo), [0]
        gate = asyncio.Semaphore(max(1, settings.llm_parallel))

        async def lane(ids: list[int]) -> None:
            for item_id in ids:
                item = session.get(Item, item_id)
                async with gate:
                    try:
                        result = await posts.analyze(session, llm, item, courses, index)
                    except LlmError as exc:
                        stats.failed += 1
                        stats.errors.append(f"пост {item_id}: {exc}"[:300])
                        session.commit()
                        continue
                    except Exception:
                        log.exception("Ошибка разбора поста %s", item_id)
                        session.rollback()
                        stats.failed += 1
                        continue
                stats.done += 1
                stats.skipped_noise += not result["llm"]
                stats.tasks += result["tasks"]
                stats.queued += result["queued"]
                stats.kinds[result["kind"]] = stats.kinds.get(result["kind"], 0) + 1
                session.commit()
                counter[0] += 1
                if progress:
                    progress(counter[0], total)

        await asyncio.gather(*(lane(ids) for ids in lanes.values()))
        _sync_deadlines(session)
        _touch_llm_source(session, ok=(stats.failed == 0 or stats.done > 0))
        session.commit()
    return stats


async def analyze_transcripts(factory: sessionmaker[Session], settings: Settings, limit: int = 0, llm: Llm | None = None,
                              progress: Callable[[int, int], None] | None = None) -> RunStats:
    llm = llm or Llm(settings)
    stats = RunStats()
    with factory() as session:
        todo = [a.id for a in transcripts.pending(session, limit)]
        gate = asyncio.Semaphore(max(1, settings.llm_parallel))
        counter = [0]

        async def one(folder_id: int) -> None:
            folder = session.get(Artifact, folder_id)
            async with gate:
                try:
                    result = await transcripts.analyze(session, llm, folder)
                except LlmError as exc:
                    stats.failed += 1
                    stats.errors.append(f"запись {folder_id}: {exc}"[:300])
                    session.commit()
                    return
            stats.done += 1
            stats.tasks += result["tasks"]
            session.commit()
            counter[0] += 1
            if progress:
                progress(counter[0], len(todo))

        # Записи одного курса — по очереди: задача второй пары должна увидеть задачу первой
        by_course: dict[int | None, list[int]] = {}
        for folder_id in todo:
            by_course.setdefault(session.get(Artifact, folder_id).course_id, []).append(folder_id)

        async def lane(ids: list[int]) -> None:
            for folder_id in sorted(ids):
                await one(folder_id)

        await asyncio.gather(*(lane(ids) for ids in by_course.values()))
        _sync_deadlines(session)
        _touch_llm_source(session, ok=(stats.failed == 0 or stats.done > 0))
        session.commit()
    return stats


def dry_run_documents(session: Session, limit: int = 0) -> tuple[RunStats, list[dict] | None]:
    stats = RunStats()
    courses = _courses(session)
    user_id = session.scalar(select(User.id).order_by(User.id).limit(1)) or 1
    sample = None
    for art in documents.pending(session, limit):
        messages = documents.build_messages(session, art, courses, user_id)
        sample = sample or messages
        stats.done += 1
        stats.tokens_estimate += estimate_tokens(messages) + 300
    return stats, sample


async def analyze_documents(
    factory: sessionmaker[Session],
    settings: Settings,
    limit: int = 0,
    llm: Llm | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> RunStats:
    llm = llm or Llm(settings)
    stats = RunStats()
    with factory() as session:
        courses = _courses(session)
        todo = [a.id for a in documents.pending(session, limit)]
        total = len(todo)
        gate = asyncio.Semaphore(max(1, settings.llm_parallel))
        counter = [0]

        async def one(art_id: int) -> None:
            art = session.get(Artifact, art_id)
            if art is None:
                return
            async with gate:
                try:
                    res = await documents.analyze(session, llm, art, courses)
                except LlmError as exc:
                    stats.failed += 1
                    stats.errors.append(f"документ {art_id}: {exc}"[:300])
                    session.commit()
                    return
                except Exception:
                    log.exception("Ошибка разбора документа %s", art_id)
                    session.rollback()
                    stats.failed += 1
                    return
            stats.done += 1
            stats.tasks += res["tasks"]
            session.commit()
            counter[0] += 1
            if progress:
                progress(counter[0], total)

        await asyncio.gather(*(one(art_id) for art_id in todo))
        if stats.done > 0 or stats.failed > 0:
            _sync_deadlines(session)
            _touch_llm_source(session, ok=(stats.failed == 0 or stats.done > 0))
            session.commit()
    return stats


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def _touch_llm_source(session: Session, *, ok: bool) -> None:
    """Фиксирует время последнего успешного прогона нейронки в техническом Source(type='llm')."""
    now = datetime.now(UTC)
    for user_id in session.scalars(select(User.id)):
        src = llm_source(session, user_id)
        if ok:
            src.last_synced_at = now
        src.last_status = "ok" if ok else "error"


def llm_processing_status(session: Session, settings: Settings) -> dict[str, Any]:
    """Сводка состояния анализа/саммаризации нейронкой: когда чекала последний раз и накопились ли новые материалы."""
    from monitor.agent.digest import wiki_overview_stats
    from monitor.agent.providers import resolve_processing_endpoint
    from monitor.processing.reset import preview_llm_reset

    ep = resolve_processing_endpoint(settings)
    is_local = bool(ep["is_local"]) if ep else False

    llm_sources = list(session.scalars(select(Source).where(Source.type == "llm")))
    synced_times = [_aware(s.last_synced_at) for s in llm_sources if s.last_synced_at is not None]
    last_status = next((s.last_status for s in llm_sources if s.last_status), None)

    last_run_raw = session.scalar(
        select(func.max(LlmRun.created_at)).where(
            LlmRun.task.in_(("post", "transcript", "document", "consolidate")), LlmRun.error.is_(None)
        )
    )
    if last_run_raw is not None:
        synced_times.append(_aware(last_run_raw))
    last_checked_at = max((t for t in synced_times if t is not None), default=None)

    processed_posts = int(
        session.scalar(select(func.count(LlmRun.id)).where(LlmRun.task == "post", LlmRun.error.is_(None))) or 0
    )
    processed_transcripts = int(
        session.scalar(select(func.count(LlmRun.id)).where(LlmRun.task == "transcript", LlmRun.error.is_(None))) or 0
    )
    processed_documents = int(
        session.scalar(select(func.count(LlmRun.id)).where(LlmRun.task == "document", LlmRun.error.is_(None))) or 0
    )

    pending_posts_list = posts.pending(session)
    pending_posts = len(pending_posts_list)
    pending_posts_meaningful = sum(
        1
        for it in pending_posts_list
        if not posts.is_noise(it) and (not is_local or posts.is_current(it, posts._official_deadline(session, it)))
    )
    pending_transcripts = len(transcripts.pending(session))
    pending_documents = len(documents.pending(session))

    new_items_since = 0
    new_artifacts_since = 0
    if last_checked_at is not None:
        cutoff_naive = last_checked_at.astimezone(UTC).replace(tzinfo=None)
        new_items_since = int(
            session.scalar(select(func.count(Item.id)).where(Item.created_at > cutoff_naive)) or 0
        )
        new_artifacts_since = int(
            session.scalar(
                select(func.count(Artifact.id)).where(
                    Artifact.kind != "folder",
                    Artifact.removed_at.is_(None),
                    Artifact.created_at > cutoff_naive,
                )
            )
            or 0
        )

    wiki = wiki_overview_stats(session, settings)
    wiki_done = int(wiki.get("lectures_done", 0))
    wiki_total = int(wiki.get("lectures_total", 0))
    needs_run = pending_posts_meaningful > 0 or pending_transcripts > 0 or pending_documents > 0

    return {
        "configured": ep is not None,
        "model": ep["model"] if ep else (settings.llm_model or None),
        "provider_id": ep["provider_id"] if ep else None,
        "provider_name": ep["provider_name"] if ep else None,
        "is_local": is_local,
        "last_checked_at": last_checked_at,
        "last_status": last_status or ("ok" if last_checked_at is not None else None),
        "needs_run": needs_run,
        "pending_posts": pending_posts,
        "pending_posts_meaningful": pending_posts_meaningful,
        "pending_transcripts": pending_transcripts,
        "pending_documents": pending_documents,
        "new_items_since": new_items_since,
        "new_artifacts_since": new_artifacts_since,
        "processed_posts": processed_posts,
        "processed_transcripts": processed_transcripts,
        "processed_documents": processed_documents,
        "reset_preview": preview_llm_reset(session),
        "wiki_updated_at": wiki.get("updated_at"),
        "wiki_lectures_done": wiki_done,
        "wiki_lectures_total": wiki_total,
        "wiki_lectures_pending": max(0, wiki_total - wiki_done),
    }


def _sync_deadlines(session: Session) -> None:
    for user_id in session.scalars(select(User.id)):
        sync_deadlines(session, user_id)
