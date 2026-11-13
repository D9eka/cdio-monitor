"""Прогон нейронки по постам и парам: только новое и изменённое, вызовы параллельно, ошибки не останавливают.

Посты идут «дорожками» по курсу (общий чат — по темам): внутри дорожки по порядку (новая задача должна увидеть прежние, чтобы
склеиться), разные курсы одновременно (LLM_PARALLEL). Пары — по записи, окна одной записи по порядку.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from monitor.config import Settings
from monitor.llm import Llm, LlmError, estimate_tokens
from monitor.models import Artifact, Course, Item, User
from monitor.processing import posts, transcripts
from monitor.processing.tasks import sync_deadlines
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
        session.commit()
    return stats


def _sync_deadlines(session: Session) -> None:
    for user_id in session.scalars(select(User.id)):
        sync_deadlines(session, user_id)
