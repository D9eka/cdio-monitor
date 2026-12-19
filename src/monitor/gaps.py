"""Детектор пробелов и рисков (реализация проверочного кейса «эссе Кулемину» из docs/CONCEPT.md).

Детерминированный анализатор без вызовов LLM:
1. incomplete_tasks — задания активных курсов без дедлайна или без подробного описания/источника;
2. missing_recordings — прошедшие пары по расписанию (за последние 28 дней), у которых нет записи;
3. unverified_tasks — «возможно, задания» (status=maybe), ждущие подтверждения студента;
4. stale_sources — источники с истёкшим входом, ошибкой или без обновлений дольше 7 дней.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.artifacts import is_recording
from monitor.models import Artifact, Course, Event, EventOverride, Source, Task, TaskSource
from monitor.sync import active as source_active


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def _course_ref(c: Course | None) -> dict[str, Any] | None:
    if c is None:
        return None
    return {"id": c.id, "key": c.key, "name": c.name, "short": c.short_name or c.name}


def detect_gaps(session: Session, *, recording_days: int = 28, stale_days: int = 7) -> dict[str, Any]:
    now = datetime.now(UTC)
    courses = {c.id: c for c in session.scalars(select(Course))}
    hidden_course_ids = {c.id for c in courses.values() if c.current_status != "active"}

    # 1. Задания без срока или без деталей (кейс «эссе Кулемину»)
    tasks = list(
        session.scalars(
            select(Task)
            .where(Task.status.in_(("open", "maybe")))
            .order_by(Task.deadline.asc().nullslast(), Task.id.desc())
        )
    )
    src_counts: dict[int, int] = {}
    for ts in session.scalars(select(TaskSource)):
        src_counts[ts.task_id] = src_counts.get(ts.task_id, 0) + 1

    incomplete_tasks: list[dict[str, Any]] = []
    unverified_tasks: list[dict[str, Any]] = []

    for t in tasks:
        if t.course_id in hidden_course_ids:
            continue
        c = courses.get(t.course_id) if t.course_id else None
        if t.status == "maybe":
            unverified_tasks.append(
                {
                    "id": t.id,
                    "title": t.title,
                    "course": _course_ref(c),
                    "confidence": t.confidence,
                    "deadline": _aware(t.deadline),
                }
            )
        reasons: list[str] = []
        desc = (t.description or "").strip()
        if t.deadline is None:
            reasons.append("нет дедлайна")
        if len(desc) < 60:
            reasons.append("нет подробных требований")
        if src_counts.get(t.id, 0) == 0 and (t.meta_json or {}).get("origin") != "manual":
            reasons.append("нет ссылки на источник")

        if reasons:
            incomplete_tasks.append(
                {
                    "id": t.id,
                    "title": t.title,
                    "status": t.status,
                    "course": _course_ref(c),
                    "deadline": _aware(t.deadline),
                    "reasons": reasons,
                    "severity": "high" if len(reasons) >= 2 else "medium",
                }
            )

    # 2. Прошедшие пары без записи/расшифровки (пока одногруппники ещё помнят!)
    cancelled_ids = {
        ov.event_id
        for ov in session.scalars(
            select(EventOverride).where(EventOverride.action == "cancel", EventOverride.status == "active")
        )
    }
    rec_event_ids: set[int] = set()
    rec_course_days: set[tuple[int | None, str]] = set()
    for a in session.scalars(select(Artifact).where(Artifact.removed_at.is_(None))):
        if not is_recording(a):
            continue
        rec_meta = (a.meta_json or {}).get("recording") or {}
        if rec_meta.get("event_id"):
            rec_event_ids.add(int(rec_meta["event_id"]))
        start_s = rec_meta.get("start")
        if isinstance(start_s, str) and len(start_s) >= 10:
            rec_course_days.add((a.course_id, start_s[:10]))

    since = now - timedelta(days=recording_days)
    past_classes = list(
        session.scalars(
            select(Event)
            .where(
                Event.kind == "class",
                Event.removed_at.is_(None),
                Event.starts_at < now,
                Event.starts_at >= since,
            )
            .order_by(Event.starts_at.desc())
        )
    )
    missing_recordings: list[dict[str, Any]] = []
    for ev in past_classes:
        if ev.id in cancelled_ids or ev.course_id in hidden_course_ids:
            continue
        ev_start = _aware(ev.starts_at)
        day_key = ev_start.strftime("%Y-%m-%d") if ev_start else ""
        if ev.id in rec_event_ids or (ev.course_id, day_key) in rec_course_days:
            continue
        missing_recordings.append(
            {
                "id": ev.id,
                "title": ev.title,
                "starts_at": ev_start,
                "teacher": ev.teacher,
                "location": ev.location,
                "course": _course_ref(courses.get(ev.course_id) if ev.course_id else None),
            }
        )

    # 3. Протухшие или давно не обновлявшиеся источники
    stale_cutoff = now - timedelta(days=stale_days)
    stale_sources: list[dict[str, Any]] = []
    for src in session.scalars(select(Source).order_by(Source.id)):
        if not source_active(src) or src.type == "llm":
            continue
        # Не ругаемся на архивные курсы eLearn
        if src.type == "elearn" and src.last_synced_at is None and src.last_status is None:
            continue
        synced = _aware(src.last_synced_at)
        reason: str | None = None
        if src.last_status == "auth_expired":
            reason = "сессия истекла — нужен повторный вход"
        elif src.last_status in ("error", "no_access"):
            reason = f"ошибка доступа ({src.last_status})"
        elif synced is not None and synced < stale_cutoff:
            days_ago = max(1, int((now - synced).total_seconds() // 86400))
            reason = f"не обновлялся {days_ago} дн."
        if reason:
            stale_sources.append(
                {
                    "id": src.id,
                    "type": src.type,
                    "name": src.name,
                    "status": src.last_status,
                    "last_synced_at": synced,
                    "reason": reason,
                }
            )

    from monitor.models import LlmRun
    from monitor.processing import posts as proc_posts, transcripts as proc_transcripts

    pending_posts_list = proc_posts.pending(session)
    pending_posts_meaningful = sum(1 for it in pending_posts_list if not proc_posts.is_noise(it))
    pending_transcripts = len(proc_transcripts.pending(session))
    llm_srcs = list(session.scalars(select(Source).where(Source.type == "llm")))
    llm_times = [_aware(s.last_synced_at) for s in llm_srcs if s.last_synced_at is not None]
    last_llm_run = session.scalar(
        select(LlmRun.created_at)
        .where(LlmRun.task.in_(("post", "transcript")), LlmRun.error.is_(None))
        .order_by(LlmRun.created_at.desc())
        .limit(1)
    )
    if last_llm_run is not None:
        llm_times.append(_aware(last_llm_run))
    last_llm_at = max((t for t in llm_times if t is not None), default=None)
    llm_pending = {
        "needs_run": pending_posts_meaningful > 0 or pending_transcripts > 0,
        "pending_posts": len(pending_posts_list),
        "pending_posts_meaningful": pending_posts_meaningful,
        "pending_transcripts": pending_transcripts,
        "last_checked_at": last_llm_at,
    }

    summary = {
        "incomplete_tasks": len(incomplete_tasks),
        "missing_recordings": len(missing_recordings),
        "unverified_tasks": len(unverified_tasks),
        "stale_sources": len(stale_sources),
        "total": len(incomplete_tasks) + len(missing_recordings) + len(unverified_tasks) + len(stale_sources),
    }

    return {
        "summary": summary,
        "llm_pending": llm_pending,
        "incomplete_tasks": incomplete_tasks[:25],
        "missing_recordings": missing_recordings[:15],
        "unverified_tasks": unverified_tasks[:15],
        "stale_sources": stale_sources,
    }
