"""Финальный проход консолидации задач нейронкой: склейка дублей, привязка курса и отсев организационного шума.

- Видит сразу весь список открытых/сомнительных задач студента вместе с их источниками (чат, PDF/DOCX, лекция, eLearn).
- Склеивает дубли одного и того же задания (перенося ВСЕ task_sources в оставшуюся карточку, чтобы студент видел все источники сразу).
- Назначает курс задачам с `course_id = None`, если предмет очевиден из названия/описания/источника.
- Отклоняет (`dismissed`) случайный организационный мусор («Сдать задания до 23 декабря», «Проверить баллы», «Прийти на встречу»).
- ЖЁСТКИЙ ИНВАРИАНТ: подтверждённые пользователем (`confirmed=True`) и ручные (`origin="manual"`) задачи НИКОГДА не удаляются,
  не отклоняются и не теряют своих заголовков/сроков.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from monitor.config import Settings
from monitor.llm import Llm, schema_hint
from monitor.models import (
    ChangeRequest,
    ChecklistItem,
    Course,
    Event,
    Item,
    Reminder,
    Source,
    Task,
    TaskSource,
    TaskState,
    User,
)
from monitor.processing.tasks import LOCAL_TZ, aware, edited, is_confirmed, parse_deadline, sync_deadlines

VERSION = 1
TASK = "consolidate"
BATCH_LIMIT = 45


class MergeAction(BaseModel):
    model_config = ConfigDict(extra="ignore")

    keep_id: int = Field(description="id основной задачи, которую оставляем")
    drop_ids: list[int] = Field(default_factory=list, description="id задач-дублей того же задания, которые вливаем в keep_id")
    merged_title: str | None = Field(None, description="уточнённое самодостаточное название объединённой задачи")
    merged_description: str | None = Field(None, description="объединённое описание без повторов")
    deadline: str | None = Field(None, description="актуальный срок YYYY-MM-DDTHH:MM, если в одном из дублей он указан")


class AssignCourseAction(BaseModel):
    model_config = ConfigDict(extra="ignore")

    task_id: int
    course_key: str = Field(description="ключ курса из списка курсов")


class DismissAction(BaseModel):
    model_config = ConfigDict(extra="ignore")

    task_id: int
    reason: str = Field("", description="кратко, почему это не учебное задание")


class ConsolidationPlan(BaseModel):
    model_config = ConfigDict(extra="ignore")

    merges: list[MergeAction] = Field(default_factory=list)
    assign_course: list[AssignCourseAction] = Field(default_factory=list)
    dismiss: list[DismissAction] = Field(default_factory=list)


@dataclass
class ConsolidateStats:
    inspected: int = 0
    merged_dropped: int = 0
    assigned_courses: int = 0
    dismissed: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


SYSTEM = f"""Ты наводишь финальный порядок в списке учебных задач студента магистратуры после автоматического парсинга чатов, документов и лекций.

Ответь строго JSON по схеме:
{schema_hint(ConsolidationPlan)}

Твои 3 задачи:
1. merges — объедини явные дубли одного и того же учебного задания (например, одно задание пришло из чата, из PDF-файла и с лекции, либо разбилось на «сделать задание» и «сдать до 23 декабря»).
   - НЕ объединяй РАЗНЫЕ задания одного курса (например «Задание 1: тест Белбина» и «Задание 2: таблица ИПР» — это разные работы, они должны остаться отдельными!).
   - Если среди дублей есть задача с пометкой [ПОДТВЕРЖДЕНА], обязательно выбирай её как keep_id.
2. assign_course — для задач с `курс: НЕ УКАЗАН` определи точный `course_key` из списка курсов, если по теме, файлу, преподавателю или соседним задачам предмет понятен (например: Белбин / ИПР / команды / Киреева -> ekis; BPMN / требования / коллоквиум ПСС -> pss; чёрный/белый ящик / стейкхолдеры / системное мышление -> psi или sa). Не угадывай наугад, если совсем неясно.
3. dismiss — отклони карточки, которые НЕ являются сдаваемой учебной работой:
   - организационные действия: «прийти на пару/встречу-оценивание», «проверить свои баллы», «посмотреть доп. мастер-класс для кругозора», «подключиться к созвону»;
   - пустые обрывки сроков («Сдать задания до 23 декабря»), которые не удалось привязать ни к одному конкретному заданию;
   - оглавления и таймкоды лекций, ошибочно принятые за ДЗ.
   - НИКОГДА не добавляй в dismiss задачи с пометкой [ПОДТВЕРЖДЕНА]."""


def _task_sources_summary(session: Session, task_id: int) -> str:
    parts: list[str] = []
    for s in session.scalars(select(TaskSource).where(TaskSource.task_id == task_id).order_by(TaskSource.id)):
        if s.item_id and not s.artifact_id:
            it = session.get(Item, s.item_id)
            src = session.get(Source, it.source_id) if it else None
            parts.append(f"{src.type if src else 'post'}:{src.name if src else ''}")
        elif s.artifact_id:
            from monitor.models import Artifact

            art = session.get(Artifact, s.artifact_id)
            parts.append(f"файл/запись:«{(art.title or '')[:40]}»" if art else f"art:{s.artifact_id}")
    return ", ".join(parts[:4]) or "вручную"


def build_messages(session: Session, tasks: list[Task], courses: list[Course]) -> list[dict]:
    by_id = {c.id: c for c in courses}
    lines = [
        "Активные курсы:",
        *[
            f"- {c.key} = {c.name}"
            + (f" ({c.short_name})" if c.short_name else "")
            + (f", преп. {c.teacher}" if c.teacher else "")
            for c in courses
        ],
        "\nТекущие открытые и сомнительные задачи:",
    ]
    for t in tasks:
        c = by_id.get(t.course_id) if t.course_id else None
        c_label = f"{c.key} ({c.short_name or c.name})" if c else "НЕ УКАЗАН"
        dl = aware(t.deadline).astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M") if t.deadline else "нет"
        conf_tag = " [ПОДТВЕРЖДЕНА]" if is_confirmed(t) else f" [{t.status}, conf={round(t.confidence or 0, 2)}]"
        desc = " ".join((t.description or "").split())[:180]
        srcs = _task_sources_summary(session, t.id)
        line = f"- id {t.id}{conf_tag} | курс: {c_label} | срок: {dl} | источники: {srcs}\n  название: {t.title}"
        if desc:
            line += f"\n  описание: {desc}"
        lines.append(line)
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": "\n".join(lines)}]


def apply_plan(session: Session, plan: ConsolidationPlan, allowed_ids: set[int], courses: list[Course]) -> ConsolidateStats:
    stats = ConsolidateStats(inspected=len(allowed_ids))
    by_key = {c.key: c for c in courses if c.key}
    dropped: set[int] = set()

    # 1. Слияние дублей с жёсткой защитой подтверждённых задач и сохранением ВСЕХ источников
    for m in plan.merges:
        group_ids = [tid for tid in [m.keep_id, *m.drop_ids] if tid in allowed_ids and tid not in dropped]
        unique_ids: list[int] = []
        for tid in group_ids:
            if tid not in unique_ids:
                unique_ids.append(tid)
        if len(unique_ids) < 2:
            continue
        objs = [session.get(Task, tid) for tid in unique_ids]
        objs = [t for t in objs if t is not None]
        if len(objs) < 2:
            continue

        confirmed_objs = [t for t in objs if is_confirmed(t)]
        if len(confirmed_objs) > 1:
            # Две явно подтверждённые пользователем задачи не сливаем между собой
            objs = [confirmed_objs[0], *[t for t in objs if not is_confirmed(t)]]
            if len(objs) < 2:
                continue
        keep = confirmed_objs[0] if confirmed_objs else objs[0]
        to_drop = [t for t in objs if t.id != keep.id and not is_confirmed(t)]
        if not to_drop:
            continue

        keep_manual = edited(keep)
        keep_conf = is_confirmed(keep)
        if m.merged_title and m.merged_title.strip() and "title" not in keep_manual and not keep_conf:
            keep.title = m.merged_title.strip()[:500]
        if m.merged_description and m.merged_description.strip() and "description" not in keep_manual:
            if not keep_conf or not keep.description:
                keep.description = m.merged_description.strip()
        parsed_dl = parse_deadline(m.deadline)
        official_set = (keep.meta_json or {}).get("deadline_from") == "elearn"
        if "deadline" not in keep_manual and not official_set:
            if parsed_dl and (not keep_conf or keep.deadline is None):
                keep.deadline = parsed_dl
                keep.meta_json = {**(keep.meta_json or {}), "deadline_from": keep.meta_json.get("deadline_from") or "llm"}
            elif keep.deadline is None:
                donor_dl = next((d.deadline for d in to_drop if d.deadline is not None), None)
                if donor_dl is not None:
                    keep.deadline = donor_dl
        if keep.course_id is None and "course_id" not in keep_manual:
            donor_course = next((d.course_id for d in to_drop if d.course_id is not None), None)
            if donor_course is not None:
                keep.course_id = donor_course
        if keep.status == "maybe" and any(d.status == "open" for d in to_drop) and "status" not in keep_manual:
            keep.status = "open"

        existing_sources = list(session.scalars(select(TaskSource).where(TaskSource.task_id == keep.id)))
        existing_keys = {
            (s.item_id, s.artifact_id, (s.locator or {}).get("t")) for s in existing_sources
        }
        existing_steps = [
            st.text.strip().lower()
            for st in session.scalars(select(ChecklistItem).where(ChecklistItem.task_id == keep.id).order_by(ChecklistItem.position))
        ]
        next_pos = len(existing_steps)

        for drop in to_drop:
            for s in list(session.scalars(select(TaskSource).where(TaskSource.task_id == drop.id))):
                s_key = (s.item_id, s.artifact_id, (s.locator or {}).get("t"))
                if s_key not in existing_keys:
                    s.task_id = keep.id
                    existing_keys.add(s_key)
                else:
                    session.delete(s)
            if "steps" not in keep_manual and not keep_conf:
                for st in list(
                    session.scalars(select(ChecklistItem).where(ChecklistItem.task_id == drop.id).order_by(ChecklistItem.position))
                ):
                    if st.text.strip().lower() not in existing_steps and next_pos < 12:
                        st.task_id = keep.id
                        st.position = next_pos
                        next_pos += 1
                        existing_steps.append(st.text.strip().lower())
                    else:
                        session.delete(st)
            else:
                session.execute(delete(ChecklistItem).where(ChecklistItem.task_id == drop.id))

            llm_src_ids = set(session.scalars(select(Source.id).where(Source.type == "llm")))
            for ev in session.scalars(select(Event).where(Event.task_id == drop.id)):
                if ev.source_id is not None and ev.source_id not in llm_src_ids:
                    ev.task_id = keep.id
                else:
                    ev.task_id = None
            # Обновляем ссылки items.analysis_json["tasks"], чтобы повторный прогон поста знал про keep.id
            for it in session.scalars(select(Item).where(Item.analysis_json.is_not(None))):
                t_list = (it.analysis_json or {}).get("tasks")
                if t_list and drop.id in t_list:
                    replaced = []
                    for tid in t_list:
                        val = keep.id if tid == drop.id else tid
                        if val not in replaced:
                            replaced.append(val)
                    it.analysis_json = {**it.analysis_json, "tasks": replaced}

            session.execute(delete(Reminder).where(Reminder.task_id == drop.id))
            session.execute(delete(TaskState).where(TaskState.task_id == drop.id))
            session.execute(delete(ChangeRequest).where(ChangeRequest.target == "task", ChangeRequest.target_id == drop.id))
            session.flush()
            session.delete(drop)
            dropped.add(drop.id)
            stats.merged_dropped += 1

    # 2. Привязка курса задачам без курса
    for ac in plan.assign_course:
        if ac.task_id not in allowed_ids or ac.task_id in dropped:
            continue
        course = by_key.get(ac.course_key)
        if course is None:
            continue
        task = session.get(Task, ac.task_id)
        if task is None or task.course_id is not None or "course_id" in edited(task):
            continue
        task.course_id = course.id
        stats.assigned_courses += 1

    # 3. Отсев явного не-задания (никогда не трогает подтверждённые или правленные по статусу задачи)
    for dm in plan.dismiss:
        if dm.task_id not in allowed_ids or dm.task_id in dropped:
            continue
        task = session.get(Task, dm.task_id)
        if task is None or is_confirmed(task) or "status" in edited(task) or task.status == "done":
            continue
        task.status = "dismissed"
        task.meta_json = {**(task.meta_json or {}), "dismissed_reason": (dm.reason or "отсеяно при консолидации")[:300]}
        stats.dismissed += 1

    session.flush()
    for user_id in session.scalars(select(User.id)):
        sync_deadlines(session, user_id)
    session.flush()
    return stats


async def consolidate_tasks(
    factory: sessionmaker[Session],
    settings: Settings,
    llm: Llm | None = None,
) -> ConsolidateStats:
    """Проводит консолидацию активных задач по батчам."""
    llm = llm or Llm(settings)
    total = ConsolidateStats()
    with factory() as session:
        courses = [c for c in session.scalars(select(Course).order_by(Course.id)) if c.key and c.current_status != "ignore"]
        hidden = {c.id for c in session.scalars(select(Course)) if c.current_status != "active"}
        owner_id = session.scalar(select(User.id).order_by(User.id).limit(1))
        if owner_id is None:
            return total
        candidates = [
            t
            for t in session.scalars(
                select(Task)
                .where(Task.user_id == owner_id, Task.status.in_(("open", "maybe")))
                .order_by(Task.course_id.is_(None).desc(), Task.course_id, Task.id)
            )
            if t.course_id not in hidden
        ]
        if len(candidates) < 2 and not any(t.course_id is None for t in candidates):
            total.inspected = len(candidates)
            return total

        # Если задач <= 45 — разбираем единым списком (так дубли с course=None сливаются с курсовыми задачами!).
        # Если больше — делим по курсам, каждый раз подмешивая задачи без курса.
        if len(candidates) <= BATCH_LIMIT:
            batches = [candidates]
        else:
            unassigned = [t for t in candidates if t.course_id is None]
            by_course: dict[int, list[Task]] = {}
            for t in candidates:
                if t.course_id is not None:
                    by_course.setdefault(t.course_id, []).append(t)
            batches = []
            for group in by_course.values():
                combined = group + unassigned
                if len(combined) < 2:
                    continue
                for i in range(0, len(combined), BATCH_LIMIT):
                    chunk = combined[i : i + BATCH_LIMIT]
                    if len(chunk) >= 2 or any(t.course_id is None for t in chunk):
                        batches.append(chunk)
            if not batches and unassigned:
                batches = [unassigned[i : i + BATCH_LIMIT] for i in range(0, len(unassigned), BATCH_LIMIT)]

        for batch in batches:
            live = [session.get(Task, t.id) for t in batch]
            live = [t for t in live if t is not None and t.status in ("open", "maybe")]
            if not live:
                continue
            messages = build_messages(session, live, courses)
            plan = await llm.ask(session, TASK, VERSION, messages, ConsolidationPlan)
            st = apply_plan(session, plan, {t.id for t in live}, courses)
            total.inspected += st.inspected
            total.merged_dropped += st.merged_dropped
            total.assigned_courses += st.assigned_courses
            total.dismissed += st.dismissed
            session.commit()
    return total
