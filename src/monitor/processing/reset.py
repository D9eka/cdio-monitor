"""Безопасный сброс результатов разбора нейронки без потери собранных постов, файлов, расшифровок и подтверждённых задач.

- Перед сбросом делает резервную копию SQLite БД `monitor.db.bak-YYYYMMDD-HHMMSS`.
- Сохраняет все ручные задачи (`origin == "manual"`) и все подтверждённые пользователем задачи (`confirmed == True`).
- Удаляет неподтверждённые задачи нейронки, сбрасывает `items.analysis_json`, угаданные нейронкой курсы постов,
  отметки разбора расшифровок/документов и кэш `llm_runs` (`post`, `transcript`, `document`, `consolidate`).
"""

from __future__ import annotations

import shutil
import sqlite3
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from monitor.artifacts import is_pair_recording, recording_info
from monitor.config import Settings
from monitor.models import (
    Artifact,
    ChangeRequest,
    ChecklistItem,
    Event,
    EventOverride,
    Item,
    LlmRun,
    Reminder,
    Source,
    Task,
    TaskSource,
    TaskState,
    User,
)
from monitor.processing.tasks import is_confirmed, sync_deadlines

RESET_LLM_TASKS = ("post", "transcript", "document", "consolidate")


@dataclass
class ResetStats:
    backup_path: str | None = None
    deleted_tasks: int = 0
    kept_confirmed_tasks: int = 0
    kept_manual_tasks: int = 0
    reset_items: int = 0
    reset_recordings: int = 0
    reset_documents: int = 0
    deleted_llm_events: int = 0
    deleted_llm_runs: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


def _sqlite_db_path(database_url: str) -> Path | None:
    try:
        url = make_url(database_url)
    except Exception:
        return None
    if not url.drivername.startswith("sqlite") or not url.database or url.database == ":memory:":
        return None
    p = Path(url.database)
    return p if p.exists() else None


def backup_sqlite_db(database_url: str) -> Path | None:
    """Консистентный онлайн-бэкап SQLite через sqlite3.backup (безопасно даже при WAL)."""
    src_path = _sqlite_db_path(database_url)
    if src_path is None:
        return None
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    dst_path = src_path.with_name(f"{src_path.name}.bak-{stamp}")
    try:
        with sqlite3.connect(str(src_path)) as src_conn, sqlite3.connect(str(dst_path)) as dst_conn:
            src_conn.backup(dst_conn)
    except Exception:
        shutil.copy2(src_path, dst_path)
    return dst_path


def preview_llm_reset(session: Session) -> dict:
    """Точная сводка перед сбросом: сколько задач сохранится и сколько неподтверждённых карточек удалится."""
    manual_tasks = 0
    confirmed_llm_tasks = 0
    unconfirmed_llm_tasks = 0
    for task in session.scalars(select(Task)):
        origin = (task.meta_json or {}).get("origin", "manual")
        if origin == "manual":
            manual_tasks += 1
        elif is_confirmed(task):
            confirmed_llm_tasks += 1
        else:
            unconfirmed_llm_tasks += 1

    analyzed_items = sum(1 for it in session.scalars(select(Item)) if it.analysis_json is not None)
    analyzed_recordings = 0
    analyzed_documents = 0
    for art in session.scalars(select(Artifact)):
        meta = art.meta_json or {}
        if art.kind == "folder" and is_pair_recording(art):
            info = recording_info(art) or {}
            if (info.get("transcript") or {}).get("llm"):
                analyzed_recordings += 1
        elif meta.get("doc_llm"):
            analyzed_documents += 1

    cached_runs = len(
        list(session.scalars(select(LlmRun.id).where(LlmRun.task.in_(RESET_LLM_TASKS))))
    )
    return {
        "manual_tasks": manual_tasks,
        "confirmed_llm_tasks": confirmed_llm_tasks,
        "kept_total": manual_tasks + confirmed_llm_tasks,
        "unconfirmed_llm_tasks": unconfirmed_llm_tasks,
        "analyzed_items": analyzed_items,
        "analyzed_recordings": analyzed_recordings,
        "analyzed_documents": analyzed_documents,
        "cached_runs": cached_runs,
    }


def reset_llm_analysis(
    session: Session,
    settings: Settings,
    *,
    force_all_llm: bool = False,
    clear_cache: bool = True,
    make_backup: bool = True,
) -> ResetStats:
    """Сбрасывает разбор нейронки, сохраняя все собранные материалы, ручные и подтверждённые задачи."""
    stats = ResetStats()
    if make_backup:
        bak = backup_sqlite_db(settings.database_url)
        stats.backup_path = str(bak) if bak is not None else None

    to_delete_ids: list[int] = []
    for task in session.scalars(select(Task)):
        meta = task.meta_json or {}
        origin = meta.get("origin", "manual")
        if origin == "manual":
            stats.kept_manual_tasks += 1
            continue
        if is_confirmed(task) and not force_all_llm:
            stats.kept_confirmed_tasks += 1
            continue
        to_delete_ids.append(task.id)

    if to_delete_ids:
        # Отвязываем официальные события (например eLearn дедлайны) от удаляемых задач
        for ev in session.scalars(select(Event).where(Event.task_id.in_(to_delete_ids))):
            ev.task_id = None
        session.execute(delete(TaskSource).where(TaskSource.task_id.in_(to_delete_ids)))
        session.execute(delete(ChecklistItem).where(ChecklistItem.task_id.in_(to_delete_ids)))
        session.execute(delete(Reminder).where(Reminder.task_id.in_(to_delete_ids)))
        session.execute(delete(TaskState).where(TaskState.task_id.in_(to_delete_ids)))
        session.execute(
            delete(ChangeRequest).where(ChangeRequest.target == "task", ChangeRequest.target_id.in_(to_delete_ids))
        )
        session.execute(delete(Task).where(Task.id.in_(to_delete_ids)))
        stats.deleted_tasks = len(to_delete_ids)

    # Очищаем события календаря от технического источника Source(type="llm"), затем перестроим для подтверждённых задач
    llm_sources = list(session.scalars(select(Source).where(Source.type == "llm")))
    if llm_sources:
        llm_src_ids = [s.id for s in llm_sources]
        llm_event_ids = list(session.scalars(select(Event.id).where(Event.source_id.in_(llm_src_ids))))
        if llm_event_ids:
            session.execute(delete(EventOverride).where(EventOverride.event_id.in_(llm_event_ids)))
            session.execute(delete(Event).where(Event.id.in_(llm_event_ids)))
            stats.deleted_llm_events = len(llm_event_ids)
        for s in llm_sources:
            s.last_synced_at = None
            s.last_status = None

    # Сбрасываем items.analysis_json и только угаданные нейронкой item.course_id
    for item in session.scalars(select(Item)):
        if item.analysis_json is None:
            continue
        guessed_course = item.analysis_json.get("course_id")
        if guessed_course is not None and item.course_id == guessed_course:
            item.course_id = None
        item.analysis_json = None
        stats.reset_items += 1

    # Сбрасываем результаты LLM-разбора расшифровок и отдельных документов (сами тексты и расшифровки сохраняем!)
    for art in session.scalars(select(Artifact)):
        meta = dict(art.meta_json or {})
        changed = False
        if art.kind == "folder" and is_pair_recording(art):
            rec = dict(recording_info(art) or {})
            tr = dict(rec.get("transcript") or {})
            if "llm" in tr:
                tr.pop("llm", None)
                rec["transcript"] = tr
                meta["recording"] = rec
                stats.reset_recordings += 1
                changed = True
        if "doc_llm" in meta:
            meta.pop("doc_llm", None)
            stats.reset_documents += 1
            changed = True
        if changed:
            art.meta_json = meta

    if clear_cache:
        res = session.execute(delete(LlmRun).where(LlmRun.task.in_(RESET_LLM_TASKS)))
        stats.deleted_llm_runs = int(res.rowcount or 0)

    session.flush()
    # Восстанавливаем в календаре сроки оставшихся подтверждённых и ручных задач
    for user_id in session.scalars(select(User.id)):
        sync_deadlines(session, user_id)
    session.flush()
    return stats
