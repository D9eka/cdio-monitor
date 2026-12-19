"""Задачи из ответов нейронки: создать, склеить с уже известной, обновить, не трогая ручных правок.

Задача из поста и задача с пары устроены одинаково: отличается только источник (task_sources).
Срок задачи — событие календаря kind="deadline" (deadlines.py): так он сам виден в расписании, на главной
и в курсе. Если у задания уже есть официальный срок (eLearn), задача привязывается к нему, своего нет.
"""

from datetime import UTC, datetime
import re

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.deadlines import KIND, DeadlineIn, upsert_deadlines
from monitor.models import ChecklistItem, Event, Source, Task, TaskSource
from monitor.schedule import LOCAL_TZ

SURE = 0.7  # ниже — задача «возможно, проверь», срок помечен «проверь»
EDITABLE = ("title", "description", "deadline", "status", "course_id", "steps")

# Голые фразы-сроки без самого задания («Сдать задания до 23 декабря», «Дедлайн в пятницу»)
_BARE_DEADLINE_TITLE_RE = re.compile(
    r"^(?:нужно\s+|надо\s+)?(?:сдать|отправить|прислать|загрузить|выполнить|закрыть)?\s*"
    r"(?:все\s+|эти\s+|свои\s+|оставшиеся\s+)?(?:задани[яе]|работ[ыу]|дз|долги|хвосты)?\s*"
    r"(?:до|к|в|на|срок|дедлайн)\s+[\d\w\s.:,-]{2,35}$",
    re.I,
)


class TaskOut(BaseModel):
    """Задача в ответе нейронки (общая для постов, документов и пар)."""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(description="коротко и самодостаточно, ЧТО именно сделать/сдать, 3–10 слов")
    description: str = Field("", description="подробности: что именно, объём, формат, требования")
    deadline: str | None = Field(None, description="срок, местное время, формат YYYY-MM-DDTHH:MM; без времени — T23:59; нет срока — null")
    deadline_text: str | None = Field(None, description="срок словами, как в источнике")
    submit: str | None = Field(None, description="как и куда сдавать")
    steps: list[str] = Field(default_factory=list, description="шаги чек-листа, 0–7")
    same_as: int | None = Field(None, description="id уже известной задачи, если это она же или перенос её срока")
    source_files: list[int] = Field(
        default_factory=list,
        description="список целочисленных ID документов из маркеров [doc:ID] поста, в которых сформулировано задание",
    )
    confidence: float = Field(0.5, ge=0, le=1, description="уверенность, что это реальное учебное задание студенту")
    quote: str = Field("", description="дословный кусок текста, где задано")

    @field_validator("confidence", mode="before")
    @classmethod
    def _clamp(cls, value):
        try:
            return min(1.0, max(0.0, float(value)))
        except (TypeError, ValueError):
            return 0.5

    @field_validator("source_files", mode="before")
    @classmethod
    def _clean_source_files(cls, value):
        if not value:
            return []
        if isinstance(value, (int, str)):
            value = [value]
        out: list[int] = []
        for item in value:
            if isinstance(item, int):
                out.append(item)
            elif isinstance(item, str):
                m = re.search(r"\d+", item)
                if m:
                    out.append(int(m.group(0)))
        return out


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


def is_confirmed(task: Task) -> bool:
    """Подтверждено ли задание пользователем (или создано им вручную): такие задачи защищены при сбросе и консолидации."""
    meta = task.meta_json or {}
    return bool(meta.get("confirmed") or meta.get("origin") == "manual")


def is_bare_deadline_task(out: TaskOut) -> bool:
    """Пустая задача вида «Сдать задания до 23 декабря» без указания самого задания и без привязки same_as."""
    if out.same_as is not None:
        return False
    title = (out.title or "").strip()
    if not title or not _BARE_DEADLINE_TITLE_RE.match(title):
        return False
    desc = (out.description or "").strip()
    return len(desc) < 40 and not out.steps


def open_tasks(session: Session, user_id: int, course_id: int | None, limit: int = 40,
               exclude: list[int] | tuple = ()) -> list[Task]:
    """Задачи, с которыми нейронка может склеить новую: того же курса (+ свежие без курса), не отклонённые.

    exclude — задачи из прошлого разбора того же поста: их обновляем и так, а в промпте они меняли бы
    вход и сбивали кэш.
    """
    base = select(Task).where(Task.user_id == user_id, Task.status != "dismissed")
    if exclude:
        base = base.where(Task.id.not_in(list(exclude)))
    if course_id is None:
        return list(session.scalars(base.order_by(Task.created_at.desc(), Task.id.desc()).limit(limit)))
    same_course = list(
        session.scalars(
            base.where(Task.course_id == course_id).order_by(Task.created_at.desc(), Task.id.desc()).limit(limit)
        )
    )
    unassigned = list(
        session.scalars(
            base.where(Task.course_id.is_(None)).order_by(Task.created_at.desc(), Task.id.desc()).limit(10)
        )
    )
    seen = {t.id for t in same_course}
    return same_course + [t for t in unassigned if t.id not in seen]


def aware(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def brief(task: Task) -> dict:
    deadline = aware(task.deadline).astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M") if task.deadline else None
    snippet = " ".join((task.description or "").split())[:120] or None
    return {
        "id": task.id,
        "title": task.title,
        "deadline": deadline,
        "snippet": snippet,
        "course_id": task.course_id,
        "confirmed": is_confirmed(task),
    }


def brief_line(b: dict) -> str:
    line = f"- id {b['id']}: {b['title']}"
    if b.get("deadline"):
        line += f", срок {b['deadline']}"
    if b.get("course_id") is None:
        line += " [курс ещё не определён]"
    if b.get("snippet"):
        line += f" — {b['snippet']}"
    return line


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
                    meta_json={**meta, "origin": "llm", "confirmed": False})
        session.add(task)
        session.flush()
        _set_steps(session, task, out.steps)
    else:
        manual = edited(task)
        confirmed = is_confirmed(task)
        fresh = reuse is not None and not confirmed  # подтверждённую пользователем задачу не перезаписываем заголовком
        if "title" not in manual and fresh:
            task.title = out.title[:500]
        if "description" not in manual and (fresh or not task.description):
            task.description = out.description or task.description
        # Посты разбираются по времени: более поздний срок («перенесли на …») главнее. Официальный срок
        # (eLearn) меняет только сам источник
        official_set = (task.meta_json or {}).get("deadline_from") == "elearn"
        if "deadline" not in manual and deadline and (official_deadline or not official_set):
            if not confirmed or task.deadline is None or official_deadline:
                task.deadline = deadline
        if "course_id" not in manual and task.course_id is None and course_id is not None:
            task.course_id = course_id
        if "status" not in manual and task.status == "maybe" and status == "open":
            task.status = "open"
        task.confidence = max(task.confidence or 0, out.confidence)
        if official_set and not official_deadline:
            meta["deadline_from"] = "elearn"
        task.meta_json = {**(task.meta_json or {}), **{k: v for k, v in meta.items() if v}}
        if "steps" not in manual and (fresh or not _has_steps(session, task)):
            _set_steps(session, task, out.steps)
    if item_id is not None or artifact_id is not None:
        add_task_source(session, task, item_id=item_id, artifact_id=artifact_id, locator=locator, quote=out.quote)
    return task


def _has_steps(session: Session, task: Task) -> bool:
    return session.scalar(select(ChecklistItem.id).where(ChecklistItem.task_id == task.id).limit(1)) is not None


def _set_steps(session: Session, task: Task, steps: list[str]) -> None:
    for old in session.scalars(select(ChecklistItem).where(ChecklistItem.task_id == task.id)):
        session.delete(old)
    session.add_all(ChecklistItem(task_id=task.id, text=s[:1000], position=i) for i, s in enumerate(steps[:12]) if s.strip())


def add_task_source(
    session: Session,
    task: Task,
    *,
    item_id: int | None = None,
    artifact_id: int | None = None,
    locator: dict | None = None,
    quote: str | None = None,
) -> None:
    if item_id is None and artifact_id is None:
        return
    q = select(TaskSource).where(TaskSource.task_id == task.id)
    if item_id is not None and artifact_id is None:
        q = q.where(TaskSource.item_id == item_id, TaskSource.artifact_id.is_(None))
        existing = list(session.scalars(q))
    else:
        q = q.where(TaskSource.artifact_id == artifact_id)
        target_t = (locator or {}).get("t")
        existing = [s for s in session.scalars(q) if (s.locator or {}).get("t") == target_t]
    if existing:
        existing[0].quote = quote or existing[0].quote
        if locator:
            existing[0].locator = {**(existing[0].locator or {}), **locator}
        return
    session.add(
        TaskSource(
            task_id=task.id,
            item_id=item_id,
            artifact_id=artifact_id,
            locator=locator,
            quote=(quote or None) and quote[:2000],
        )
    )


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
    from monitor.artifacts import is_pair_recording
    from monitor.models import Artifact

    src = llm_source(session, user_id)
    official = {e.task_id for e in session.scalars(
        select(Event).where(Event.kind == KIND, Event.task_id.is_not(None), Event.source_id != src.id))}
    tasks = [t for t in session.scalars(select(Task).where(Task.user_id == user_id, Task.deadline.is_not(None),
                                                           Task.status.in_(("open", "maybe"))))
             if t.id not in official]
    first_item: dict[int, TaskSource | None] = {}
    for t in tasks:
        sources = list(session.scalars(select(TaskSource).where(TaskSource.task_id == t.id).order_by(TaskSource.id)))
        first_item[t.id] = sources[0] if sources else None
    upsert_deadlines(session, src, [DeadlineIn(f"task:{t.id}", t.title, t.deadline, course_id=t.course_id) for t in tasks])
    by_ext = {e.external_id: e for e in session.scalars(select(Event).where(Event.source_id == src.id, Event.kind == KIND))}
    for t in tasks:
        event = by_ext[f"task:{t.id}"]
        event.task_id = t.id
        event.course_id = t.course_id
        s = first_item[t.id]
        rec = None
        if s and s.artifact_id:
            art = session.get(Artifact, s.artifact_id)
            if art is not None and is_pair_recording(art):
                rec = {"id": s.artifact_id, "t": (s.locator or {}).get("t")}
        check = not is_confirmed(t) and (t.confidence or 0) < SURE and "deadline" not in edited(t)
        event.meta_json = {**(event.meta_json or {}), "check": check,
                           "item_id": s.item_id if s else None,
                           "recording": rec}
    session.flush()
