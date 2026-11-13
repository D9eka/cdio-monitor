"""Задачи из ответов нейронки: создать, склеить с уже известной, обновить, не трогая ручных правок.

Задача из поста и задача с пары устроены одинаково: отличается только источник (task_sources).
Срок задачи — событие календаря kind="deadline" (deadlines.py): так он сам виден в расписании, на главной
и в курсе. Если у задания уже есть официальный срок (eLearn), задача привязывается к нему, своего нет.
"""

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.deadlines import KIND, DeadlineIn, upsert_deadlines
from monitor.models import ChecklistItem, Event, Source, Task, TaskSource
from monitor.schedule import LOCAL_TZ

SURE = 0.7  # ниже — задача «возможно, проверь», срок помечен «проверь»
EDITABLE = ("title", "description", "deadline", "status", "course_id", "steps")


class TaskOut(BaseModel):
    """Задача в ответе нейронки (общая для постов и пар)."""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(description="коротко, что сделать, 3–10 слов")
    description: str = Field("", description="подробности: что именно, объём, требования")
    deadline: str | None = Field(None, description="срок, местное время, формат YYYY-MM-DDTHH:MM; без времени — T23:59; нет срока — null")
    deadline_text: str | None = Field(None, description="срок словами, как в источнике")
    submit: str | None = Field(None, description="как и куда сдавать")
    steps: list[str] = Field(default_factory=list, description="шаги чек-листа, 0–7")
    same_as: int | None = Field(None, description="id уже известной задачи, если это она же")
    confidence: float = Field(0.5, ge=0, le=1, description="уверенность, что это задание студенту")
    quote: str = Field("", description="дословный кусок, где задано")

    @field_validator("confidence", mode="before")
    @classmethod
    def _clamp(cls, value):
        try:
            return min(1.0, max(0.0, float(value)))
        except (TypeError, ValueError):
            return 0.5


def parse_deadline(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.fromisoformat(text.strip()[:10] + "T23:59")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=LOCAL_TZ)
    return dt.astimezone(UTC)


def edited(task: Task) -> set[str]:
    return set((task.meta_json or {}).get("edited", []))


def open_tasks(session: Session, user_id: int, course_id: int | None, limit: int = 40,
               exclude: list[int] | tuple = ()) -> list[Task]:
    """Задачи, с которыми нейронка может склеить новую: того же курса, не отклонённые, свежие первыми.

    exclude — задачи из прошлого разбора того же поста: их обновляем и так, а в промпте они меняли бы
    вход и сбивали кэш.
    """
    q = select(Task).where(Task.user_id == user_id, Task.status != "dismissed")
    if exclude:
        q = q.where(Task.id.not_in(list(exclude)))
    if course_id is not None:
        q = q.where(Task.course_id == course_id)
    return list(session.scalars(q.order_by(Task.created_at.desc(), Task.id.desc()).limit(limit)))


def aware(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def brief(task: Task) -> dict:
    deadline = aware(task.deadline).astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M") if task.deadline else None
    return {"id": task.id, "title": task.title, "deadline": deadline}


def apply_task(session: Session, out: TaskOut, *, user_id: int, course_id: int | None, allowed_same: set[int],
               reuse: Task | None = None, item_id: int | None = None, artifact_id: int | None = None,
               locator: dict | None = None, official_deadline: datetime | None = None) -> Task:
    """Создаёт задачу или дополняет известную. reuse — задача из прошлого разбора того же поста."""
    task = reuse
    if task is None and out.same_as in allowed_same:
        task = session.get(Task, out.same_as)
    deadline = official_deadline or parse_deadline(out.deadline)
    status = "open" if out.confidence >= SURE else "maybe"
    meta = {"submit": out.submit, "deadline_text": out.deadline_text,
            "deadline_from": "elearn" if official_deadline else ("llm" if deadline else None)}
    if task is None:
        task = Task(user_id=user_id, course_id=course_id, title=out.title[:500], description=out.description or None,
                    deadline=deadline, status=status, confidence=out.confidence,
                    meta_json={**meta, "origin": "llm"})
        session.add(task)
        session.flush()
        _set_steps(session, task, out.steps)
    else:
        manual = edited(task)
        fresh = reuse is not None  # тот же пост разобран заново: его ответ главнее прежнего
        if "title" not in manual and fresh:
            task.title = out.title[:500]
        if "description" not in manual and (fresh or not task.description):
            task.description = out.description or task.description
        # Посты разбираются по времени: более поздний срок («перенесли на …») главнее. Официальный срок
        # (eLearn) меняет только сам источник
        official_set = (task.meta_json or {}).get("deadline_from") == "elearn"
        if "deadline" not in manual and deadline and (official_deadline or not official_set):
            task.deadline = deadline
        if "course_id" not in manual and task.course_id is None:
            task.course_id = course_id
        if "status" not in manual and task.status == "maybe" and status == "open":
            task.status = "open"
        task.confidence = max(task.confidence or 0, out.confidence)
        if official_set and not official_deadline:
            meta["deadline_from"] = "elearn"
        task.meta_json = {**(task.meta_json or {}), **{k: v for k, v in meta.items() if v}}
        if "steps" not in manual and (fresh or not _has_steps(session, task)):
            _set_steps(session, task, out.steps)
    _add_source(session, task, item_id=item_id, artifact_id=artifact_id, locator=locator, quote=out.quote)
    return task


def _has_steps(session: Session, task: Task) -> bool:
    return session.scalar(select(ChecklistItem.id).where(ChecklistItem.task_id == task.id).limit(1)) is not None


def _set_steps(session: Session, task: Task, steps: list[str]) -> None:
    for old in session.scalars(select(ChecklistItem).where(ChecklistItem.task_id == task.id)):
        session.delete(old)
    session.add_all(ChecklistItem(task_id=task.id, text=s[:1000], position=i) for i, s in enumerate(steps[:12]) if s.strip())


def _add_source(session: Session, task: Task, *, item_id, artifact_id, locator, quote) -> None:
    q = select(TaskSource).where(TaskSource.task_id == task.id)
    q = q.where(TaskSource.item_id == item_id) if item_id else q.where(TaskSource.artifact_id == artifact_id)
    existing = [s for s in session.scalars(q) if item_id or (s.locator or {}).get("t") == (locator or {}).get("t")]
    if existing:
        existing[0].quote = quote or existing[0].quote
        return
    session.add(TaskSource(task_id=task.id, item_id=item_id, artifact_id=artifact_id, locator=locator,
                           quote=(quote or None) and quote[:2000]))


def llm_source(session: Session, user_id: int) -> Source:
    """Источник «Нейронка»: от него сроки задач, найденные в постах и на парах."""
    src = session.scalar(select(Source).where(Source.user_id == user_id, Source.type == "llm"))
    if src is None:
        src = Source(user_id=user_id, type="llm", name="Нейронка", config_json={})
        session.add(src)
        session.flush()
    return src


def sync_deadlines(session: Session, user_id: int) -> None:
    """Сроки задач в календаре: свой срок у задачи без официального. Сделанные, отклонённые и без срока убираются."""
    src = llm_source(session, user_id)
    official = {e.task_id for e in session.scalars(
        select(Event).where(Event.kind == KIND, Event.task_id.is_not(None), Event.source_id != src.id))}
    tasks = [t for t in session.scalars(select(Task).where(Task.user_id == user_id, Task.deadline.is_not(None),
                                                           Task.status.in_(("open", "maybe"))))
             if t.id not in official]
    first_item = {}
    for t in tasks:
        s = session.scalar(select(TaskSource).where(TaskSource.task_id == t.id).order_by(TaskSource.id).limit(1))
        first_item[t.id] = s
    upsert_deadlines(session, src, [DeadlineIn(f"task:{t.id}", t.title, t.deadline, course_id=t.course_id) for t in tasks])
    by_ext = {e.external_id: e for e in session.scalars(select(Event).where(Event.source_id == src.id, Event.kind == KIND))}
    for t in tasks:
        event = by_ext[f"task:{t.id}"]
        event.task_id = t.id
        event.course_id = t.course_id
        s = first_item[t.id]
        event.meta_json = {**(event.meta_json or {}), "check": (t.confidence or 0) < SURE and "deadline" not in edited(t),
                           "item_id": s.item_id if s else None,
                           "recording": {"id": s.artifact_id, "t": (s.locator or {}).get("t")} if s and s.artifact_id else None}
    session.flush()
