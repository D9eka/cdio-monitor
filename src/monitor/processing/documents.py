"""Разбор самостоятельных учебных документов (PDF / DOCX / PPTX) без привязанного поста.

Файлы, прикреплённые к сообщениям или ссылкам в чатах/eLearn, уже разбираются в контексте поста (posts.py).
Этот модуль проверяет документы текущего семестра, попавшие напрямую из папок Яндекс.Диска или архивов,
у которых в названии или начале текста есть признаки учебного задания.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.llm import Llm, schema_hint
from monitor.models import Artifact, ArtifactSource, Chunk, Course, Task, User
from monitor.processing.posts import _aware, _when, best_document_locator, semester_start
from monitor.processing.tasks import TaskOut, apply_task, brief, brief_line, is_bare_deadline_task, open_tasks

VERSION = 1
TASK = "document"
_TASK_HINT_RE = re.compile(
    r"(?:задани[еяй]|лабораторн|практическ\w+\s+работ|кейс|домашн\w+\s+работ|контрольн|эссе|ипр\b|белбин|коллоквиум)",
    re.I,
)
_SKIP_TITLE_RE = re.compile(r"(?:билет[ыо]|вопрос[ыо]\s+к\s+(?:экзамен|зачет|зачёт)|презентац|лекци[яи])", re.I)


class DocumentAnalysis(BaseModel):
    model_config = ConfigDict(extra="ignore")

    course: str | None = Field(None, description="ключ курса из списка, если понятен по тексту файла; иначе null")
    tasks: list[TaskOut] = Field(default_factory=list)


SYSTEM = f"""Ты помогаешь студенту магистратуры найти реальные учебные задания внутри отдельного документа (PDF, DOCX, PPTX) из папки курса.

Ответь строго JSON по схеме:
{schema_hint(DocumentAnalysis)}

Правила:
- Создавай задачу ТОЛЬКО если документ представляет собой конкретное домашнее/практическое задание, лабораторную работу, кейс или тест, который студент должен выполнить и сдать.
- Если это обычная лекция, методичка для чтения, список экзаменационных билетов или пример чужой работы — верни tasks: [].
- Одно цельное задание (даже из нескольких пунктов/шагов) = ОДНА задача со списком шагов в steps.
- Если это задание уже есть в списке «Известные задачи», обязательно укажи его id в same_as (чтобы привязать PDF/DOCX-файл как источник к существующей задаче, не создавая дубль!).
- Пиши по-русски, коротко и конкретно."""


def _is_post_linked(session: Session, artifact_id: int) -> bool:
    for src in session.scalars(select(ArtifactSource).where(ArtifactSource.artifact_id == artifact_id)):
        if src.item_id is not None or src.link_id is not None:
            return True
    return False


def pending(session: Session, limit: int = 0) -> list[Artifact]:
    start = semester_start(datetime.now(UTC))
    hidden = {c.id for c in session.scalars(select(Course)) if c.current_status != "active"}
    result: list[Artifact] = []
    q = select(Artifact).where(
        Artifact.kind == "document",
        Artifact.removed_at.is_(None),
        Artifact.blob_id.is_not(None),
    ).order_by(Artifact.id)
    for art in session.scalars(q):
        if art.course_id in hidden:
            continue
        dt = art.modified_at or art.created_at
        if dt is not None and _aware(dt) < start:
            continue
        done = (art.meta_json or {}).get("doc_llm") or {}
        if done.get("v") == VERSION and done.get("blob_id") == art.blob_id:
            continue
        if _is_post_linked(session, art.id):
            continue
        title = art.title or ""
        if _SKIP_TITLE_RE.search(title) and not _TASK_HINT_RE.search(title):
            continue
        chunks = list(
            session.scalars(select(Chunk).where(Chunk.artifact_id == art.id).order_by(Chunk.position).limit(2))
        )
        if not chunks:
            continue
        head_text = title + "\n" + " ".join((c.text or "")[:600] for c in chunks)
        if not _TASK_HINT_RE.search(head_text):
            continue
        result.append(art)
    return result[:limit] if limit else result


def build_messages(session: Session, art: Artifact, courses: list[Course], user_id: int) -> list[dict]:
    course = session.get(Course, art.course_id) if art.course_id else None
    chunks = list(
        session.scalars(select(Chunk).where(Chunk.artifact_id == art.id).order_by(Chunk.position).limit(6))
    )
    text = "\n\n".join((c.text or "").strip() for c in chunks if (c.text or "").strip())[:5000]
    lines = [
        f"Документ [doc:{art.id}]: «{art.title or 'без названия'}»",
        f"Дата файла: {_when(art.modified_at or art.created_at)}",
    ]
    if course:
        lines.append(f"Курс папки (точно): {course.key} — {course.name}")
    lines.append(
        "Курсы: "
        + "; ".join(
            f"{c.key} = {c.name}" + (f" ({c.short_name})" if c.short_name else "")
            for c in courses
        )
    )
    known = open_tasks(session, user_id, art.course_id)
    if known:
        lines.append("\nИзвестные задачи:")
        lines += [brief_line(brief(t)) for t in known]
    lines.append(f"\nСодержимое документа:\n{text or '(пусто)'}")
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": "\n".join(lines)}]


async def analyze(session: Session, llm: Llm, art: Artifact, courses: list[Course]) -> dict:
    user_id = session.scalar(select(User.id).order_by(User.id).limit(1))
    by_key = {c.key: c for c in courses}
    previous_ids = list(((art.meta_json or {}).get("doc_llm") or {}).get("tasks") or [])
    messages = build_messages(session, art, courses, user_id)
    result = await llm.ask(session, TASK, VERSION, messages, DocumentAnalysis)

    course_id = art.course_id
    if course_id is None and result.course in by_key:
        course_id = by_key[result.course].id
        art.course_id = course_id

    allowed = {t.id for t in open_tasks(session, user_id, course_id, exclude=previous_ids)}

    task_ids: list[int] = []
    valid = [out for out in result.tasks if not (is_bare_deadline_task(out) and out.same_as not in allowed)]
    for i, out in enumerate(valid):
        reuse = session.get(Task, previous_ids[i]) if i < len(previous_ids) else None
        loc = best_document_locator(session, art.id, quote=out.quote, title=out.title)
        task = apply_task(
            session,
            out,
            user_id=user_id,
            course_id=course_id,
            allowed_same=allowed,
            reuse=reuse,
            artifact_id=art.id,
            locator=loc,
        )
        task_ids.append(task.id)

    art.meta_json = {
        **(art.meta_json or {}),
        "doc_llm": {
            "v": VERSION,
            "blob_id": art.blob_id,
            "tasks": task_ids,
            "at": datetime.now(UTC).isoformat(),
        },
    }
    session.flush()
    return {"tasks": len(task_ids)}
