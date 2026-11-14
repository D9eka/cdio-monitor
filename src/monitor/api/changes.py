"""«Предложить группе»: личная правка участника уходит ответственному, он принимает (правка становится общей)
или отклоняет (остаётся личной у автора)."""

from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.api.deps import Viewer, get_session, require_steward, viewer
from monitor.models import ChangeRequest, Event, Task, TaskState, User
from monitor.schedule import add_override, snapshot

router = APIRouter(prefix="/api")


def request_dict(session: Session, r: ChangeRequest) -> dict:
    author = session.get(User, r.user_id)
    target = session.get(Task if r.target == "task" else Event, r.target_id)
    return {"id": r.id, "target": r.target, "target_id": r.target_id, "title": getattr(target, "title", None),
            "author": {"id": author.id, "name": author.name or "Без имени"} if author else None,
            "fields": r.fields_json, "base": r.base_json, "note": r.note, "status": r.status, "created_at": r.created_at}


class Proposal(BaseModel):
    target: Literal["task", "event"]
    target_id: int
    fields: dict[str, Any]
    note: str | None = None


def _task_base(task: Task) -> dict:
    return {"title": task.title, "description": task.description, "status": task.status,
            "deadline": task.deadline.isoformat() if task.deadline else None}


@router.post("/changes")
def propose(body: Proposal, session: Session = Depends(get_session), v: Viewer = Depends(viewer)) -> dict:
    if v.steward:
        raise HTTPException(400, "Ответственный правит для всех сразу, предлагать не нужно")
    if body.target == "task":
        from monitor.api.tasks import TaskEdit, edit_fields

        task = session.get(Task, body.target_id)
        if task is None or task.user_id != v.owner.id:
            raise HTTPException(404, "Задачи нет")
        fields, base = edit_fields(TaskEdit(**body.fields)), _task_base(task)
    else:
        from monitor.api.routes import MoveBody, move_fields

        event = session.get(Event, body.target_id)
        if event is None or event.user_id != v.owner.id:
            raise HTTPException(404, "События нет")
        action = body.fields.get("action", "edit")
        if action not in ("cancel", "edit"):
            raise HTTPException(400, "Неизвестное действие")
        moved = move_fields(event, MoveBody(**{k: x for k, x in body.fields.items() if k != "action"}))
        fields = {"action": action, **{k: (x.isoformat() if isinstance(x, datetime) else x) for k, x in moved.items()}}
        base = {k: (x.isoformat() if isinstance(x, datetime) else x) for k, x in snapshot(event).items()}
    if not fields or fields == {"action": "edit"}:
        raise HTTPException(422, "Нечего предлагать")
    r = ChangeRequest(group_id=v.group.id, user_id=v.user.id, target=body.target, target_id=body.target_id,
                      fields_json=fields, base_json=base, note=body.note)
    session.add(r)
    session.commit()
    return request_dict(session, r)


@router.get("/changes/mine")
def my_requests(session: Session = Depends(get_session), v: Viewer = Depends(viewer)) -> list[dict]:
    return [request_dict(session, r) for r in session.scalars(
        select(ChangeRequest).where(ChangeRequest.user_id == v.user.id).order_by(ChangeRequest.id.desc()).limit(50))]


def _open(session: Session, v: Viewer, request_id: int) -> ChangeRequest:
    r = session.get(ChangeRequest, request_id)
    if r is None or r.group_id != v.group.id:
        raise HTTPException(404, "Предложения нет")
    if r.status != "open":
        raise HTTPException(409, "Предложение уже рассмотрено")
    return r


@router.post("/changes/{request_id}/accept")
def accept(request_id: int, session: Session = Depends(get_session), v: Viewer = Depends(require_steward)) -> dict:
    """Правка становится общей; у автора эти поля снова «как у группы»."""
    r = _open(session, v, request_id)
    if r.target == "task":
        from monitor.api.tasks import apply_shared

        task = session.get(Task, r.target_id)
        apply_shared(session, task, r.fields_json)
        state = session.scalar(select(TaskState).where(TaskState.user_id == r.user_id, TaskState.task_id == task.id))
        if state is not None:
            mine = dict(state.fields_json or {})
            for key in r.fields_json:
                mine.pop(key, None)
                if key == "status":
                    state.status = None
            state.fields_json = mine
    else:
        event = session.get(Event, r.target_id)
        fields = {k: (datetime.fromisoformat(x) if k in ("starts_at", "ends_at") and x else x)
                  for k, x in r.fields_json.items() if k != "action"}
        add_override(session, event, r.fields_json.get("action", "edit"), fields or None,
                     note=f"предложил {session.get(User, r.user_id).name or 'участник'}")
    r.status, r.decided_by, r.decided_at = "accepted", v.user.id, datetime.now(UTC)
    session.commit()
    return request_dict(session, r)


@router.post("/changes/{request_id}/reject")
def reject(request_id: int, session: Session = Depends(get_session), v: Viewer = Depends(require_steward)) -> dict:
    r = _open(session, v, request_id)
    r.status, r.decided_by, r.decided_at = "rejected", v.user.id, datetime.now(UTC)
    session.commit()
    return request_dict(session, r)
