"""Верификация и валидация ДЗ (В&В) по требованиям задания и глоссарию курса (CONCEPT.md §6.11).

Студент загружает черновик (.docx, .pdf, .md, .txt) или вставляет текст на странице задачи /tasks/{id}:
1. Извлекаем текст черновика штатными экстракторами monitor.normalize.
2. Собираем требования задания: описание, чек-лист шагов, исходные посты/таймкоды лекций,
   релевантные чанки курса (гибридный поиск FTS5 + bge-m3) и глоссарий именно этого курса.
3. Вызываем LLM и возвращаем структурированную матрицу соответствия требованиям + сверку терминов
   + конкретные правки перед сдачей (без выставления оценки).
"""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.agent.knowledge import load_glossaries
from monitor.agent.providers import resolve_provider
from monitor.config import Settings
from monitor.models import Artifact, ChecklistItem, Course, Item, Task, TaskSource
from monitor.normalize import extractor_for
from monitor.normalize.base import Context
from monitor.search import search as hybrid_search

_THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)


def extract_draft_text(filename: str, raw_bytes: bytes) -> str:
    """Достаёт текст из загруженного черновика (.docx, .pdf, .pptx, .md, .txt)."""
    name = (filename or "draft.txt").strip()
    ext = Path(name).suffix.lower()
    if ext in ("", ".txt", ".md", ".markdown", ".csv", ".json", ".py", ".yaml", ".yml"):
        return raw_bytes.decode("utf-8", errors="replace").strip()

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / (Path(name).name or f"draft{ext}")
        p.write_bytes(raw_bytes)
        ext_fn = extractor_for("document", p.name, None)
        chunks = ext_fn(p, Context(ocr=None))
        return "\n\n".join(c.text.strip() for c in chunks if c.text and c.text.strip()).strip()


def _parse_json_object(raw: str) -> dict[str, Any]:
    cleaned = _THINK_RE.sub("", raw or "").strip()
    m = _FENCE_RE.search(cleaned)
    if m:
        cleaned = m.group(1).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        cleaned = cleaned[start : end + 1]
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Ожидался JSON-объект")
    return data


def _build_task_context(session: Session, settings: Settings, task: Task) -> tuple[str, list[dict[str, Any]]]:
    course = session.get(Course, task.course_id) if task.course_id else None
    steps = list(
        session.scalars(select(ChecklistItem).where(ChecklistItem.task_id == task.id).order_by(ChecklistItem.position))
    )
    sources = list(session.scalars(select(TaskSource).where(TaskSource.task_id == task.id).order_by(TaskSource.id)))

    citations: list[dict[str, Any]] = []
    ctx_parts: list[str] = [
        f"Задача: {task.title}",
        f"Курс: {course.name} ({course.short_name or course.key})" if course else "Курс: не указан",
    ]
    if task.deadline:
        ctx_parts.append(f"Срок сдачи: {task.deadline.strftime('%Y-%m-%d %H:%M')}")
    if task.description:
        ctx_parts.append(f"Описание и требования:\n{task.description}")
    if steps:
        ctx_parts.append("Чек-лист шагов:\n" + "\n".join(f"- [{'x' if st.done else ' '}] {st.text}" for st in steps))

    # Источники самой задачи (посты, цитаты с пар)
    if sources:
        src_lines = []
        for ts in sources[:6]:
            sid = f"S{len(citations) + 1}"
            if ts.item_id:
                item = session.get(Item, ts.item_id)
                quote = (ts.quote or (item.text if item else "") or "")[:400]
                citations.append(
                    {
                        "id": sid,
                        "kind": "item",
                        "title": f"Пост #{ts.item_id}",
                        "url": f"/posts/{ts.item_id}",
                        "snippet": quote[:160],
                    }
                )
                src_lines.append(f"[{sid}] Пост: {quote}")
            elif ts.artifact_id:
                art = session.get(Artifact, ts.artifact_id)
                t_sec = int((ts.locator or {}).get("t") or 0)
                quote = (ts.quote or "")[:400]
                citations.append(
                    {
                        "id": sid,
                        "kind": "transcript",
                        "title": f"{art.title if art else 'Запись'} ({t_sec // 60:02d}:{t_sec % 60:02d})",
                        "url": f"/recordings/{ts.artifact_id}?t={t_sec}",
                        "snippet": quote[:160],
                    }
                )
                src_lines.append(f"[{sid}] Сказано на паре: {quote}")
        if src_lines:
            ctx_parts.append("Первоисточники задания:\n" + "\n".join(src_lines))

    # Дополнительный гибридный поиск по материалам курса (уточнения критериев и лекций)
    hits = hybrid_search(session, task.title, course_id=task.course_id, limit=5, settings=settings)
    if hits:
        hit_lines = []
        for h in hits:
            sid = f"S{len(citations) + 1}"
            if h.kind == "item":
                url = f"/posts/{h.target_id}"
            elif h.locator and "t_start" in h.locator:
                url = f"/recordings/{h.target_id}?t={int(h.locator['t_start'])}"
            else:
                url = f"/documents/{h.target_id}"
            citations.append(
                {
                    "id": sid,
                    "kind": h.kind,
                    "title": h.title or f"Материал #{h.target_id}",
                    "url": url,
                    "snippet": (h.snippet or "")[:160],
                }
            )
            hit_lines.append(f"[{sid}] {h.title}: {(h.snippet or '')[:320]}")
        ctx_parts.append("Связанные материалы и лекции курса:\n" + "\n".join(hit_lines))

    # Глоссарий именно этого курса (чтобы ловить терминологические расхождения!)
    if course:
        all_terms = load_glossaries(settings)
        c_terms = [
            t
            for t in all_terms
            if t["course_id"] == course.id
            or (course.short_name and t["course_short"].lower() == course.short_name.lower())
        ]
        if c_terms:
            gl = "\n".join(f"- {t['term']}: {t['definition']}" for t in c_terms[:22])
            ctx_parts.append(f"Глоссарий курса ({course.short_name or course.name}):\n{gl}")

    return "\n\n".join(ctx_parts), citations


async def audit_homework(
    session: Session,
    settings: Settings,
    task: Task,
    *,
    filename: str = "draft.md",
    draft_text: str,
    provider_id: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Сверяет черновик работы с требованиями задания и глоссарием курса. Оценку не выставляет."""
    draft = (draft_text or "").strip()
    if len(draft) < 20:
        raise ValueError("Текст черновика слишком короткий (нужно минимум 20 символов)")

    context_text, citations = _build_task_context(session, settings, task)
    client, spec, model_name = await resolve_provider(settings, provider_id=provider_id, model=model, prefer_pro=True)

    system_prompt = (
        "Ты — инженер-верификатор учебных работ (В&В по системной инженерии). "
        "Твоя задача — проверить черновик студента на соответствие требованиям задания и глоссарию конкретного курса. "
        "Оценку в баллах НЕ выставляй. Будь честным, конкретным и опирайся только на переданный контекст.\n"
        "Верни СТРОГО один JSON-объект без пояснений вокруг него:\n"
        "{\n"
        '  "summary": "2-3 предложения: общая готовность работы к сдаче и главный риск",\n'
        '  "requirements": [\n'
        '    {"criterion": "требование из задания/чек-листа", "status": "ok|partial|missing", "evidence": "цитата или факт из черновика", "advice": "что дописать если partial/missing"}\n'
        "  ],\n"
        '  "terminology_checks": [\n'
        '    {"term": "термин курса", "status": "ok|warning", "comment": "соответствует ли формулировке данного курса или есть расхождение"}\n'
        "  ],\n"
        '  "next_steps": ["конкретная правка 1 перед сдачей", "правка 2"]\n'
        "}"
    )
    user_prompt = (
        f"=== ТРЕБОВАНИЯ И КОНТЕКСТ КУРСА ===\n{context_text[:9000]}\n\n"
        f"=== ЧЕРНОВИК СТУДЕНТА ({filename}) ===\n{draft[:12000]}"
    )

    resp = await client.chat.completions.create(
        model=model_name,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.2,
    )
    raw = (resp.choices[0].message.content or "").strip()
    try:
        parsed = _parse_json_object(raw)
    except Exception:
        parsed = {
            "summary": _THINK_RE.sub("", raw).strip()[:1200] or "Не удалось разобрать структурированный ответ модели.",
            "requirements": [],
            "terminology_checks": [],
            "next_steps": [],
        }

    reqs = parsed.get("requirements") if isinstance(parsed.get("requirements"), list) else []
    norm_reqs = []
    for r in reqs:
        if not isinstance(r, dict):
            continue
        st = str(r.get("status") or "partial").lower()
        if st not in ("ok", "partial", "missing"):
            st = "partial"
        norm_reqs.append(
            {
                "criterion": str(r.get("criterion") or "").strip(),
                "status": st,
                "evidence": str(r.get("evidence") or "").strip(),
                "advice": str(r.get("advice") or "").strip(),
            }
        )

    terms_raw = parsed.get("terminology_checks") if isinstance(parsed.get("terminology_checks"), list) else []
    norm_terms = [
        {
            "term": str(x.get("term") or "").strip(),
            "status": "warning" if str(x.get("status") or "").lower() == "warning" else "ok",
            "comment": str(x.get("comment") or "").strip(),
        }
        for x in terms_raw
        if isinstance(x, dict) and str(x.get("term") or "").strip()
    ]

    next_steps = [str(s).strip() for s in (parsed.get("next_steps") or []) if str(s).strip()][:8]

    return {
        "task_id": task.id,
        "task_title": task.title,
        "filename": filename,
        "draft_chars": len(draft),
        "provider": spec.name,
        "model": model_name,
        "summary": str(parsed.get("summary") or "").strip(),
        "requirements": norm_reqs,
        "terminology_checks": norm_terms,
        "next_steps": next_steps,
        "citations": citations,
    }
