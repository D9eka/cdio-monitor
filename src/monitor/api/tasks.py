"""Задачи на сайте: список, карточка, правки, чек-лист. Правка помечает поле: повторный разбор его не трогает."""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.api.deps import Viewer, get_session, viewer
from monitor.artifacts import recording_info
from monitor.models import Artifact, ChecklistItem, Course, Item, Source, Task, TaskSource, TaskState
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


def task_dict(session: Session, task: Task, full: bool = False, v: Viewer | None = None) -> dict:
    """Задача как её видит v: общая задача группы с наложением его личных правок (task_states)."""
    meta = task.meta_json or {}
    state = _state(session, v, task)
    mine = (state.fields_json or {}) if state else {}
    if "deadline" in mine:
        deadline = _aware(datetime.fromisoformat(mine["deadline"])) if mine["deadline"] else None
    else:
        deadline = _aware(task.deadline)
    steps = list(session.scalars(select(ChecklistItem).where(ChecklistItem.task_id == task.id).order_by(ChecklistItem.position)))
    done = set(state.steps_done or []) if state else None

    def is_done(st: ChecklistItem) -> bool:
        return st.id in done if done is not None else st.done

    out = {
        "id": task.id, "title": mine.get("title") or task.title,
        "status": state.status if state and state.status else task.status,
        "confidence": task.confidence,
        "course": _course(session.get(Course, task.course_id) if task.course_id else None),
        "deadline": deadline, "passed": bool(deadline and deadline <= datetime.now(UTC)),
        "deadline_text": meta.get("deadline_text"), "deadline_from": "mine" if "deadline" in mine else meta.get("deadline_from"),
        "submit": meta.get("submit"), "edited": meta.get("edited", []), "origin": meta.get("origin", "manual"),
        "steps_done": sum(1 for st in steps if is_done(st)), "steps_total": len(steps),
        "created_at": _aware(task.created_at),
        # Чья задача и что поправлено у себя: сайт показывает «изменено у вас» и «предложить группе»
        "personal": bool(v and task.user_id == v.user.id and v.user.id != v.owner.id),
        "mine": sorted(set(mine) | ({"status"} if state and state.status else set())),
        "group_status": task.status,
    }
    if full:
        out["description"] = mine.get("description", task.description)
        out["steps"] = [{"id": st.id, "text": st.text, "done": is_done(st)} for st in steps]
        out["sources"] = _sources(session, task)
    else:
        first = session.scalar(select(TaskSource).where(TaskSource.task_id == task.id).order_by(TaskSource.id).limit(1))
        out["sources_count"] = session.query(TaskSource).filter(TaskSource.task_id == task.id).count()
        out["source_at"] = _source_at(session, first)
        out["first_source"] = ({"kind": "post", "item_id": first.item_id} if first and first.item_id else
                               {"kind": "recording", "artifact_id": first.artifact_id, "t": (first.locator or {}).get("t")}
                               if first else None)
    return out


def _state(session: Session, v: Viewer | None, task: Task) -> TaskState | None:
    """Личные правки участника; у ответственного и у своих задач их нет — он правит саму задачу."""
    if v is None or not v.personal or task.user_id != v.owner.id:
        return None
    return session.scalar(select(TaskState).where(TaskState.user_id == v.user.id, TaskState.task_id == task.id))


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
               v: Viewer = Depends(viewer)) -> list[dict]:
    """Задачи группы и свои: по курсу и статусу. Без курса — только активные курсы (и задачи без курса)."""
    q = select(Task).where(Task.user_id.in_({v.owner.id, v.user.id}))
    if course_id is not None:
        q = q.where(Task.course_id == course_id)
    hidden = set() if course_id is not None else _hidden_courses(session)
    rows = [task_dict(session, t, v=v) for t in session.scalars(q.order_by(Task.deadline.is_(None), Task.deadline, Task.id.desc()))
            if t.course_id not in hidden]
    return [r for r in rows if not status or r["status"] in status.split(",")]


def _own(session: Session, v: Viewer, task_id: int) -> Task:
    task = session.get(Task, task_id)
    if task is None or task.user_id not in (v.owner.id, v.user.id):
        raise HTTPException(404, "Задачи нет")
    return task


def shared_for_me(v: Viewer, task: Task) -> bool:
    """Правка участника по общей задаче — только для него."""
    return v.personal and task.user_id == v.owner.id


@router.get("/tasks/{task_id}")
def task_detail(task_id: int, session: Session = Depends(get_session), v: Viewer = Depends(viewer)) -> dict:
    return task_dict(session, _own(session, v, task_id), full=True, v=v)


class TaskEdit(BaseModel):
    title: str | None = None
    description: str | None = None
    deadline: datetime | None = None
    clear_deadline: bool = False
    status: str | None = None
    course_id: int | None = None
    # Участник: вернуть как у группы (снять свои правки этих полей)
    reset: list[str] = []


def _mark(task: Task, *fields: str) -> None:
    meta = dict(task.meta_json or {})
    meta["edited"] = sorted(set(meta.get("edited", [])) | set(fields))
    task.meta_json = meta


def edit_fields(body: TaskEdit) -> dict:
    """Правка в виде словаря: так её можно сохранить у себя, предложить группе и применить потом."""
    fields: dict = {}
    if body.title is not None and body.title.strip():
        fields["title"] = body.title.strip()[:500]
    if body.description is not None:
        fields["description"] = body.description.strip() or None
    if body.deadline is not None or body.clear_deadline:
        fields["deadline"] = body.deadline.astimezone(UTC).isoformat() if body.deadline else None
    if body.status is not None:
        if body.status not in STATUSES:
            raise HTTPException(400, "Неизвестный статус")
        fields["status"] = body.status
    if body.course_id is not None:
        fields["course_id"] = body.course_id or None
    return fields


def apply_shared(session: Session, task: Task, fields: dict) -> None:
    """Правка самой задачи (для всей группы): поля помечаются, повторный разбор их не тронет."""
    for key, value in fields.items():
        if key == "deadline":
            task.deadline = datetime.fromisoformat(value) if value else None
            task.meta_json = {**(task.meta_json or {}), "deadline_from": "manual" if value else None}
        elif key in ("title", "description", "status", "course_id"):
            setattr(task, key, value)
    _mark(task, *fields)
    sync_deadlines(session, task.user_id)


def apply_personal(session: Session, v: Viewer, task: Task, fields: dict, reset: list[str] = ()) -> TaskState:
    state = _state(session, v, task)
    if state is None:
        done = [st.id for st in session.scalars(select(ChecklistItem).where(ChecklistItem.task_id == task.id)) if st.done]
        state = TaskState(user_id=v.user.id, task_id=task.id, fields_json={}, steps_done=done)
        session.add(state)
    mine = dict(state.fields_json or {})
    for key in reset:
        mine.pop(key, None)
        if key == "status":
            state.status = None
    for key, value in fields.items():
        if key == "status":
            state.status = value
        elif key in ("title", "description", "deadline"):
            mine[key] = value
        else:
            raise HTTPException(403, "Это поле меняет только ответственный: предложите правку группе")
    state.fields_json = mine
    session.flush()
    return state


@router.patch("/tasks/{task_id}")
def task_edit(task_id: int, body: TaskEdit, session: Session = Depends(get_session), v: Viewer = Depends(viewer)) -> dict:
    task = _own(session, v, task_id)
    fields = edit_fields(body)
    if shared_for_me(v, task):
        apply_personal(session, v, task, fields, body.reset)
    else:
        apply_shared(session, task, fields)
    session.commit()
    return task_dict(session, task, full=True, v=v)


class NewTask(BaseModel):
    title: str
    course_id: int | None = None
    deadline: datetime | None = None
    description: str | None = None


@router.post("/tasks")
def task_create(body: NewTask, session: Session = Depends(get_session), v: Viewer = Depends(viewer)) -> dict:
    """Ответственный добавляет задачу группе, участник — себе."""
    if not body.title.strip():
        raise HTTPException(400, "Нужно название")
    owner_id = v.owner.id if v.steward else v.user.id
    task = Task(user_id=owner_id, course_id=body.course_id, title=body.title.strip()[:500], description=body.description,
                deadline=body.deadline.astimezone(UTC) if body.deadline else None, status="open", confidence=1.0,
                meta_json={"origin": "manual", "deadline_from": "manual" if body.deadline else None,
                           "edited": ["title", "description", "deadline", "status", "course_id", "steps"]})
    session.add(task)
    session.flush()
    if owner_id == v.owner.id:
        sync_deadlines(session, owner_id)
    session.commit()
    return task_dict(session, task, full=True, v=v)


class StepBody(BaseModel):
    text: str | None = None
    done: bool | None = None


SHARED_STEPS = "Шаги общей задачи меняет ответственный: предложите правку группе"


@router.post("/tasks/{task_id}/steps")
def step_add(task_id: int, body: StepBody, session: Session = Depends(get_session), v: Viewer = Depends(viewer)) -> dict:
    task = _own(session, v, task_id)
    if shared_for_me(v, task):
        raise HTTPException(403, SHARED_STEPS)
    if not (body.text or "").strip():
        raise HTTPException(400, "Пустой шаг")
    last = session.scalar(select(ChecklistItem.position).where(ChecklistItem.task_id == task.id)
                          .order_by(ChecklistItem.position.desc()).limit(1))
    session.add(ChecklistItem(task_id=task.id, text=body.text.strip(), position=(last or 0) + 1))
    _mark(task, "steps")
    session.commit()
    return task_dict(session, task, full=True, v=v)


def _own_step(session: Session, v: Viewer, step_id: int) -> tuple[ChecklistItem, Task]:
    step = session.get(ChecklistItem, step_id)
    if step is None:
        raise HTTPException(404, "Шага нет")
    return step, _own(session, v, step.task_id)


@router.patch("/steps/{step_id}")
def step_edit(step_id: int, body: StepBody, session: Session = Depends(get_session), v: Viewer = Depends(viewer)) -> dict:
    step, task = _own_step(session, v, step_id)
    if shared_for_me(v, task):
        # Участник отмечает шаги только у себя; текст шага меняет ответственный
        if (body.text or "").strip():
            raise HTTPException(403, SHARED_STEPS)
        if body.done is not None:
            state = apply_personal(session, v, task, {})
            done = set(state.steps_done or [])
            if body.done:
                done.add(step.id)
            else:
                done.discard(step.id)
            state.steps_done = sorted(done)
        session.commit()
        return task_dict(session, task, full=True, v=v)
    if body.done is not None:
        step.done = body.done  # отметки тоже правка: повторный разбор не пересоздаёт шаги
    if body.done is not None or (body.text or "").strip():
        _mark(task, "steps")
    if body.text is not None and body.text.strip():
        step.text = body.text.strip()
    session.commit()
    return task_dict(session, task, full=True, v=v)


@router.delete("/steps/{step_id}")
def step_delete(step_id: int, session: Session = Depends(get_session), v: Viewer = Depends(viewer)) -> dict:
    step, task = _own_step(session, v, step_id)
    if shared_for_me(v, task):
        raise HTTPException(403, SHARED_STEPS)
    session.delete(step)
    _mark(task, "steps")
    session.commit()
    return task_dict(session, task, full=True, v=v)
