"""Задачи на сайте: список, карточка, правки, чек-лист. Правка помечает поле: повторный разбор его не трогает."""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.api.deps import current_user, get_session
from monitor.artifacts import recording_info
from monitor.models import Artifact, ChecklistItem, Course, Item, Source, Task, TaskSource, User
from monitor.processing.tasks import sync_deadlines

router = APIRouter(prefix="/api")

STATUSES = ("open", "maybe", "done", "dismissed")


def _aware(dt: datetime | None) -> datetime | None:
    return None if dt is None else dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def _course(c: Course | None) -> dict | None:
    return {"id": c.id, "key": c.key, "name": c.name, "short": c.short_name or c.name} if c else None


def _sources(session: Session, task: Task) -> list[dict]:
    result = []
    for s in session.scalars(select(TaskSource).where(TaskSource.task_id == task.id).order_by(TaskSource.id)):
        if s.item_id:
            item = session.get(Item, s.item_id)
            src = session.get(Source, item.source_id) if item else None
            result.append({"kind": "post", "item_id": s.item_id, "quote": s.quote,
                           "where": src.name if src else None, "author": item.author if item else None,
                           "at": _aware(item.created_at) if item else None, "url": item.url if item else None})
        elif s.artifact_id:
            art = session.get(Artifact, s.artifact_id)
            info = recording_info(art) if art else None
            result.append({"kind": "recording", "artifact_id": s.artifact_id, "t": (s.locator or {}).get("t"),
                           "quote": s.quote, "where": art.title if art else None,
                           "at": (info or {}).get("start")})
    return result


def task_dict(session: Session, task: Task, full: bool = False) -> dict:
    meta = task.meta_json or {}
    deadline = _aware(task.deadline)
    steps = list(session.scalars(select(ChecklistItem).where(ChecklistItem.task_id == task.id).order_by(ChecklistItem.position)))
    out = {
        "id": task.id, "title": task.title, "status": task.status, "confidence": task.confidence,
        "course": _course(session.get(Course, task.course_id) if task.course_id else None),
        "deadline": deadline, "passed": bool(deadline and deadline <= datetime.now(UTC)),
        "deadline_text": meta.get("deadline_text"), "deadline_from": meta.get("deadline_from"),
        "submit": meta.get("submit"), "edited": meta.get("edited", []), "origin": meta.get("origin", "manual"),
        "steps_done": sum(s.done for s in steps), "steps_total": len(steps),
        "created_at": _aware(task.created_at),
    }
    if full:
        out["description"] = task.description
        out["steps"] = [{"id": s.id, "text": s.text, "done": s.done} for s in steps]
        out["sources"] = _sources(session, task)
    else:
        first = session.scalar(select(TaskSource).where(TaskSource.task_id == task.id).order_by(TaskSource.id).limit(1))
        out["sources_count"] = session.query(TaskSource).filter(TaskSource.task_id == task.id).count()
        out["source_at"] = _source_at(session, first)
        out["first_source"] = ({"kind": "post", "item_id": first.item_id} if first and first.item_id else
                               {"kind": "recording", "artifact_id": first.artifact_id, "t": (first.locator or {}).get("t")}
                               if first else None)
    return out


def _source_at(session: Session, s: TaskSource | None) -> datetime | None:
    """Когда задачу дали: дата поста или пары (не дата разбора — при первом прогоне она у всех сегодня)."""
    if s is None:
        return None
    if s.item_id:
        item = session.get(Item, s.item_id)
        return _aware(item.created_at) if item else None
    art = session.get(Artifact, s.artifact_id)
    start = (recording_info(art) or {}).get("start") if art else None
    return datetime.fromisoformat(start) if start else None


def _hidden_courses(session: Session) -> set[int]:
    return {c.id for c in session.scalars(select(Course)) if c.current_status != "active"}


@router.get("/tasks")
def tasks_list(course_id: int | None = None, status: str | None = None, session: Session = Depends(get_session),
               user: User = Depends(current_user)) -> list[dict]:
    """Задачи: по курсу и статусу. Без курса — только активные курсы (и задачи без курса)."""
    q = select(Task).where(Task.user_id == user.id)
    if course_id is not None:
        q = q.where(Task.course_id == course_id)
    if status:
        q = q.where(Task.status.in_(status.split(",")))
    hidden = set() if course_id is not None else _hidden_courses(session)
    return [task_dict(session, t) for t in session.scalars(q.order_by(Task.deadline.is_(None), Task.deadline, Task.id.desc()))
            if t.course_id not in hidden]


def _own(session: Session, user: User, task_id: int) -> Task:
    task = session.get(Task, task_id)
    if task is None or task.user_id != user.id:
        raise HTTPException(404, "Задачи нет")
    return task


@router.get("/tasks/{task_id}")
def task_detail(task_id: int, session: Session = Depends(get_session), user: User = Depends(current_user)) -> dict:
    return task_dict(session, _own(session, user, task_id), full=True)


class TaskEdit(BaseModel):
    title: str | None = None
    description: str | None = None
    deadline: datetime | None = None
    clear_deadline: bool = False
    status: str | None = None
    course_id: int | None = None


def _mark(task: Task, *fields: str) -> None:
    meta = dict(task.meta_json or {})
    meta["edited"] = sorted(set(meta.get("edited", [])) | set(fields))
    task.meta_json = meta


@router.patch("/tasks/{task_id}")
def task_edit(task_id: int, body: TaskEdit, session: Session = Depends(get_session), user: User = Depends(current_user)) -> dict:
    task = _own(session, user, task_id)
    changed = []
    if body.title is not None and body.title.strip():
        task.title, _ = body.title.strip()[:500], changed.append("title")
    if body.description is not None:
        task.description, _ = body.description.strip() or None, changed.append("description")
    if body.deadline is not None or body.clear_deadline:
        task.deadline = body.deadline.astimezone(UTC) if body.deadline else None
        task.meta_json = {**(task.meta_json or {}), "deadline_from": "manual" if body.deadline else None}
        changed.append("deadline")
    if body.status is not None:
        if body.status not in STATUSES:
            raise HTTPException(400, "Неизвестный статус")
        task.status, _ = body.status, changed.append("status")
    if body.course_id is not None:
        task.course_id, _ = body.course_id or None, changed.append("course_id")
    _mark(task, *changed)
    sync_deadlines(session, user.id)
    session.commit()
    return task_dict(session, task, full=True)


class NewTask(BaseModel):
    title: str
    course_id: int | None = None
    deadline: datetime | None = None
    description: str | None = None


@router.post("/tasks")
def task_create(body: NewTask, session: Session = Depends(get_session), user: User = Depends(current_user)) -> dict:
    if not body.title.strip():
        raise HTTPException(400, "Нужно название")
    task = Task(user_id=user.id, course_id=body.course_id, title=body.title.strip()[:500], description=body.description,
                deadline=body.deadline.astimezone(UTC) if body.deadline else None, status="open", confidence=1.0,
                meta_json={"origin": "manual", "deadline_from": "manual" if body.deadline else None,
                           "edited": ["title", "description", "deadline", "status", "course_id", "steps"]})
    session.add(task)
    session.flush()
    sync_deadlines(session, user.id)
    session.commit()
    return task_dict(session, task, full=True)


class StepBody(BaseModel):
    text: str | None = None
    done: bool | None = None


@router.post("/tasks/{task_id}/steps")
def step_add(task_id: int, body: StepBody, session: Session = Depends(get_session), user: User = Depends(current_user)) -> dict:
    task = _own(session, user, task_id)
    if not (body.text or "").strip():
        raise HTTPException(400, "Пустой шаг")
    last = session.scalar(select(ChecklistItem.position).where(ChecklistItem.task_id == task.id)
                          .order_by(ChecklistItem.position.desc()).limit(1))
    session.add(ChecklistItem(task_id=task.id, text=body.text.strip(), position=(last or 0) + 1))
    _mark(task, "steps")
    session.commit()
    return task_dict(session, task, full=True)


def _own_step(session: Session, user: User, step_id: int) -> tuple[ChecklistItem, Task]:
    step = session.get(ChecklistItem, step_id)
    if step is None:
        raise HTTPException(404, "Шага нет")
    return step, _own(session, user, step.task_id)


@router.patch("/steps/{step_id}")
def step_edit(step_id: int, body: StepBody, session: Session = Depends(get_session), user: User = Depends(current_user)) -> dict:
    step, task = _own_step(session, user, step_id)
    if body.done is not None:
        step.done = body.done  # отметки тоже правка: повторный разбор не пересоздаёт шаги
    if body.done is not None or (body.text or "").strip():
        _mark(task, "steps")
    if body.text is not None and body.text.strip():
        step.text = body.text.strip()
    session.commit()
    return task_dict(session, task, full=True)


@router.delete("/steps/{step_id}")
def step_delete(step_id: int, session: Session = Depends(get_session), user: User = Depends(current_user)) -> dict:
    step, task = _own_step(session, user, step_id)
    session.delete(step)
    _mark(task, "steps")
    session.commit()
    return task_dict(session, task, full=True)
