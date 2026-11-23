"""Пайплайн «переваривания» базы знаний в структурированную Wiki (data/agent/knowledge/).

Инкрементально (по sha256) обрабатывает курсы, расшифровки лекций, документы и задачи,
собирая для ИИ-агента чистый структурированный контекст:
- index.md                              — карта всей программы и курсов
- courses/<key>/overview.md             — суть курса, преподаватель, темы, открытые задачи
- courses/<key>/materials_index.md      — каталог всех файлов/PDF/слайдов и постов курса с ID
- courses/<key>/lectures/<id>.md        — выжимка лекции: обзор, главы [мм:сс], тезисы, определения
- courses/<key>/glossary.md             — глоссарий терминов именно этого курса
- glossary_conflicts.md                 — расхождения определений общих терминов между курсами

Поддерживает любую модель (DeepSeek deepseek-v4-pro / deepseek-flash / локальная LM Studio / Ollama).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from monitor.agent.providers import resolve_provider
from monitor.agent.workspace import scope_root, write_text
from monitor.artifacts import recording_info
from monitor.config import Settings
from monitor.models import Artifact, Chunk, Course, Item, LlmRun, Task
from monitor.processing.transcripts import clock
from monitor.transcribe.run import transcript_of

STATE_FILE = ".state.json"
LECTURE_MAX_CHARS = 70_000


@dataclass
class DigestStatus:
    running: bool = False
    phase: str = "idle"
    current: str = ""
    done: int = 0
    total: int = 0
    provider_id: str | None = None
    model: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "phase": self.phase,
            "current": self.current,
            "done": self.done,
            "total": self.total,
            "provider_id": self.provider_id,
            "model": self.model,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "summary": self.summary,
        }


DIGEST_STATUS = DigestStatus()
_DIGEST_LOCK = threading.Lock()


def _course_slug(course: Course) -> str:
    base = (course.key or course.short_name or f"course-{course.id}").strip().lower()
    slug = re.sub(r"[^a-z0-9а-яё_-]+", "-", base, flags=re.IGNORECASE).strip("-")
    return slug or f"course-{course.id}"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _load_state(settings: Settings) -> dict[str, Any]:
    path = scope_root(settings, "knowledge") / STATE_FILE
    if not path.exists():
        return {"lectures": {}, "courses": {}, "conflicts_sha": None, "updated_at": None}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"lectures": {}, "courses": {}, "conflicts_sha": None, "updated_at": None}


def _save_state(settings: Settings, state: dict[str, Any]) -> None:
    state["updated_at"] = datetime.now(UTC).isoformat()
    path = scope_root(settings, "knowledge") / STATE_FILE
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def wiki_overview_stats(session: Session, settings: Settings) -> dict[str, Any]:
    """Статус готовности базы знаний: сколько курсов и лекций уже переварено."""
    state = _load_state(settings)
    courses = [c for c in session.scalars(select(Course).order_by(Course.id)) if c.current_status != "ignore"]
    recordings = [
        a
        for a in session.scalars(select(Artifact).where(Artifact.kind == "folder", Artifact.removed_at.is_(None)))
        if recording_info(a) is not None and transcript_of(a).get("status") == "ok"
    ]
    done_lectures = {int(k) for k in state.get("lectures", {}).keys() if str(k).isdigit()}
    done_courses = set(state.get("courses", {}).keys())
    per_course = []
    for c in courses:
        c_recs = [r for r in recordings if r.course_id == c.id]
        c_done = sum(1 for r in c_recs if r.id in done_lectures)
        slug = _course_slug(c)
        per_course.append({
            "id": c.id,
            "key": slug,
            "name": c.name,
            "short": c.short_name or c.name,
            "status": c.current_status,
            "lectures_total": len(c_recs),
            "lectures_done": c_done,
            "overview_ready": slug in done_courses,
        })
    return {
        "updated_at": state.get("updated_at"),
        "lectures_total": len(recordings),
        "lectures_done": sum(1 for r in recordings if r.id in done_lectures),
        "courses_total": len(courses),
        "courses_done": sum(1 for c in per_course if c["overview_ready"]),
        "conflicts_ready": bool(state.get("conflicts_sha")),
        "courses": per_course,
        "job": DIGEST_STATUS.to_dict(),
    }


def _extract_json(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except ValueError:
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        if m:
            try:
                data = json.loads(m.group(0))
                return data if isinstance(data, dict) else {}
            except ValueError:
                pass
    return {}


async def _llm_json(
    client: Any,
    model: str,
    thinking: bool | None,
    system: str,
    user_text: str,
    session_factory: sessionmaker[Session],
    task_name: str,
) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    if thinking is not None:
        extra["extra_body"] = {"thinking": {"type": "enabled" if thinking else "disabled"}}
    kwargs: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user_text},
        ],
        "temperature": 0.1,
        **extra,
    }
    try:
        resp = await client.chat.completions.create(response_format={"type": "json_object"}, **kwargs)
    except Exception:
        # Некоторые локальные модели не поддерживают response_format=json_object
        resp = await client.chat.completions.create(**kwargs)
    content = resp.choices[0].message.content or ""
    u = getattr(resp, "usage", None)
    if u is not None:
        details = getattr(u, "prompt_tokens_details", None)
        cached = getattr(u, "prompt_cache_hit_tokens", None) or (getattr(details, "cached_tokens", None) if details else 0) or 0
        key = hashlib.sha256(f"{model}:{task_name}:{_sha(user_text)}:{datetime.now(UTC).timestamp()}".encode()).hexdigest()
        with session_factory() as s:
            s.add(
                LlmRun(
                    key=key,
                    task=task_name,
                    model=model,
                    request_json=[{"role": "user", "content": user_text[:500]}],
                    response_json={"preview": content[:500]},
                    prompt_tokens=u.prompt_tokens or 0,
                    cached_tokens=cached,
                    completion_tokens=u.completion_tokens or 0,
                )
            )
            s.commit()
    return _extract_json(content)


def _build_transcript_text(segments: list[tuple[float, str]]) -> str:
    lines = [f"[{clock(t)}] {text}" for t, text in segments if text.strip()]
    joined = "\n".join(lines)
    if len(joined) <= LECTURE_MAX_CHARS:
        return joined
    budget = max(80, LECTURE_MAX_CHARS // max(1, len(lines)) - 12)
    return "\n".join(f"[{clock(t)}] {text[:budget]}" for t, text in segments if text.strip())


LECTURE_SYSTEM = """Ты — академический ассистент, который готовит конспект лекции/пары для личной базы знаний студента (Wiki).
Ответь строго валидным JSON с полями:
{
  "overview": "3-5 связных предложений о сути лекции без воды",
  "chapters": [{"t": 0, "title": "короткое название смысловой главы"}],
  "key_points": ["главные тезисы, выводы, модели, примеры (6-12 пунктов)"],
  "definitions": [{"term": "Термин", "definition": "Определение в формулировке именно этого преподавателя/курса", "t": 120}],
  "exam_hints": ["что может быть на экзамене, задания, требования к работам, акценты преподавателя"]
}
Правила:
- t указывай в секундах по меткам [мм:сс] или [ч:мм:сс].
- Исправляй очевидные опечатки распознавания речи.
- Пиши по-русски, конкретно, без общих фраз."""


COURSE_SYSTEM = """Ты собираешь обзор и глоссарий учебного курса для базы знаний студента (Wiki).
На основе конспектов лекций, списка материалов и открытых задач ответь строго JSON:
{
  "overview": "Цельный обзор курса (1-2 абзаца): чему учит, ключевые рамки/методологии, логика курса",
  "main_topics": ["список 6-12 сквозных тем курса"],
  "exam_focus": ["на что обратить внимание при подготовке к зачёту/экзамену и работам"],
  "glossary": [{"term": "Термин", "definition": "Точное определение в контексте именно этого курса", "source": "лекция или файл"}]
}
Пиши по-русски, лаконично и точно."""


CONFLICTS_SYSTEM = """Ты сравниваешь глоссарии разных курсов одной магистерской программы (Системная инженерия).
Найди термины, которые встречаются в 2+ курсах и имеют различающиеся, более узкие или конфликтующие определения.
Ответь строго JSON:
{
  "conflicts": [
    {
      "term": "Термин",
      "kind": "другое определение | более узкое | разные акценты | противоречие",
      "comparison": "Кратко, в чём разница",
      "by_course": [{"course": "Короткое имя курса", "definition": "Как определяют здесь"}]
    }
  ]
}
Если серьёзных расхождений мало, выдели 5-10 самых показательных понятий программы."""


def _build_materials_index(session: Session, course: Course, settings: Settings) -> str:
    """Детерминированная карта всех файлов, документов и свежих постов курса (без вызова LLM)."""
    slug = _course_slug(course)
    docs = list(
        session.scalars(
            select(Artifact)
            .where(Artifact.course_id == course.id, Artifact.removed_at.is_(None), Artifact.kind != "folder")
            .order_by(Artifact.id.desc())
            .limit(120)
        )
    )
    chunk_counts = dict(
        session.execute(
            select(Chunk.artifact_id, func.count(Chunk.id))
            .where(Chunk.artifact_id.in_([d.id for d in docs] or [-1]))
            .group_by(Chunk.artifact_id)
        ).all()
    )
    lines = [
        f"# Материалы курса: {course.name} ({course.short_name or slug})",
        f"- ID курса: `{course.id}` | Преподаватель: {course.teacher or 'не указан'} | Статус: `{course.current_status}`\n",
        "## Документы и файлы",
    ]
    if not docs:
        lines.append("_Файлов пока нет._")
    else:
        seen_blobs: set[int] = set()
        for d in docs:
            if d.blob_id and d.blob_id in seen_blobs:
                continue
            if d.blob_id:
                seen_blobs.add(d.blob_id)
            if d.kind == "image" and not chunk_counts.get(d.id):
                continue
            first_chunk = session.scalar(
                select(Chunk.text).where(Chunk.artifact_id == d.id).order_by(Chunk.position).limit(1)
            )
            preview = re.sub(r"\s+", " ", (first_chunk or "").strip())[:160]
            cnt = chunk_counts.get(d.id, 0)
            lines.append(
                f"- `doc:{d.id}` **{d.title or 'Без названия'}** (`{d.kind}`, чанков: {cnt})"
                + (f" — {preview}" if preview else "")
            )

    posts = list(
        session.scalars(
            select(Item)
            .where(Item.course_id == course.id)
            .order_by(Item.created_at.desc())
            .limit(35)
        )
    )
    lines.append("\n## Последние сообщения и объявления")
    if not posts:
        lines.append("_Сообщений нет._")
    else:
        for p in posts:
            dt = p.created_at.strftime("%Y-%m-%d") if p.created_at else ""
            text = re.sub(r"\s+", " ", (p.text or "").strip())[:180]
            if text:
                lines.append(f"- `post:{p.id}` ({dt}, {p.author or 'автор'}): {text}")

    content = "\n".join(lines) + "\n"
    write_text(settings, "knowledge", f"courses/{slug}/materials_index.md", content)
    return content


def _render_lecture_md(folder: Artifact, course: Course | None, data: dict[str, Any]) -> str:
    rec = recording_info(folder) or {}
    lines = [
        f"# {folder.title or f'Запись #{folder.id}'}",
        f"- ID записи: `recording:{folder.id}`"
        + (f" | Курс: {course.short_name or course.name}" if course else "")
        + (f" | Дата: {rec.get('start')[:10]}" if rec.get("start") else "")
        + (f" | Длительность: {int(rec['duration_s'] // 60)} мин" if rec.get("duration_s") else ""),
        "",
        "## Суть лекции",
        data.get("overview") or "_Нет обзора._",
        "",
    ]
    chapters = data.get("chapters") or []
    if chapters:
        lines.append("## Главы и таймкоды")
        for c in chapters:
            t = float(c.get("t", 0) or 0)
            lines.append(f"- `[{clock(t)}]` (/recordings/{folder.id}?t={int(t)}) {c.get('title', '').strip()}")
        lines.append("")
    points = data.get("key_points") or []
    if points:
        lines.append("## Главные тезисы")
        for p in points:
            lines.append(f"- {p}")
        lines.append("")
    defs = data.get("definitions") or []
    if defs:
        lines.append("## Определения и понятия")
        for d in defs:
            term = str(d.get("term") or "").strip()
            defn = str(d.get("definition") or "").strip()
            t = d.get("t")
            ts = f" `[{clock(float(t))}]`" if t is not None else ""
            if term and defn:
                lines.append(f"- **{term}**{ts}: {defn}")
        lines.append("")
    hints = data.get("exam_hints") or []
    if hints:
        lines.append("## Акценты, задания и подсказки к экзамену")
        for h in hints:
            lines.append(f"- {h}")
        lines.append("")
    return "\n".join(lines)


async def run_digest(
    session_factory: sessionmaker[Session],
    settings: Settings,
    *,
    course_key: str | None = None,
    provider_id: str | None = None,
    model: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Инкрементально «переваривает» базу знаний в data/agent/knowledge/."""
    client, spec, resolved_model = await resolve_provider(settings, provider_id, model, prefer_pro=True)
    state = _load_state(settings)

    with session_factory() as s:
        all_courses = [c for c in s.scalars(select(Course).order_by(Course.id)) if c.current_status != "ignore"]
        if course_key:
            ck = course_key.strip().lower()
            target_courses = [
                c for c in all_courses
                if ck in ((c.key or "").lower(), (c.short_name or "").lower(), _course_slug(c), str(c.id))
            ]
        else:
            target_courses = all_courses
        target_ids = {c.id for c in target_courses}
        all_recordings = [
            a
            for a in s.scalars(select(Artifact).where(Artifact.kind == "folder", Artifact.removed_at.is_(None)).order_by(Artifact.id))
            if recording_info(a) is not None and transcript_of(a).get("status") == "ok"
        ]
        target_recordings = [r for r in all_recordings if (not course_key or r.course_id in target_ids)]
        courses_by_id = {c.id: c for c in all_courses}

    total_steps = len(target_recordings) + len(target_courses) + 2
    DIGEST_STATUS.running = True
    DIGEST_STATUS.phase = "lectures"
    DIGEST_STATUS.done = 0
    DIGEST_STATUS.total = total_steps
    DIGEST_STATUS.provider_id = spec.id
    DIGEST_STATUS.model = resolved_model
    DIGEST_STATUS.started_at = datetime.now(UTC).isoformat()
    DIGEST_STATUS.finished_at = None
    DIGEST_STATUS.error = None

    processed_lectures = 0
    skipped_lectures = 0
    processed_courses = 0
    errors: list[str] = []

    try:
        # 1. Каталоги материалов для каждого курса (мгновенно, без LLM)
        with session_factory() as s:
            for c in target_courses:
                _build_materials_index(s, c, settings)

        # 2. Лекции (параллельно до 3 запросов для облака, по 1 для локалки)
        sem = asyncio.Semaphore(1 if spec.kind in ("lmstudio", "ollama") else 3)

        async def process_one_lecture(rec: Artifact) -> None:
            nonlocal processed_lectures, skipped_lectures
            t_meta = transcript_of(rec)
            sig = f"{t_meta.get('sha') or rec.id}:v2"
            course = courses_by_id.get(rec.course_id) if rec.course_id else None
            slug = _course_slug(course) if course else "general"
            rel_md = f"courses/{slug}/lectures/{rec.id}.md"
            md_path = scope_root(settings, "knowledge") / rel_md
            if not force and state["lectures"].get(str(rec.id)) == sig and md_path.exists():
                skipped_lectures += 1
                DIGEST_STATUS.done += 1
                return

            async with sem:
                DIGEST_STATUS.current = f"Лекция: {rec.title or rec.id}"
                with session_factory() as s:
                    chunks = list(s.scalars(select(Chunk).where(Chunk.artifact_id == rec.id).order_by(Chunk.position)))
                    segments = [((ch.locator or {}).get("t", 0.0), ch.text or "") for ch in chunks]
                if not segments:
                    DIGEST_STATUS.done += 1
                    return
                header = [f"Запись: {rec.title or f'#{rec.id}'}"]
                if course:
                    header.append(f"Курс: {course.name} ({course.short_name or slug}), преподаватель: {course.teacher or 'не указан'}")
                header.append("\nРасшифровка:\n" + _build_transcript_text(segments))
                try:
                    data = await _llm_json(
                        client, resolved_model, spec.thinking, LECTURE_SYSTEM, "\n".join(header), session_factory, "wiki_lecture"
                    )
                    md = _render_lecture_md(rec, course, data)
                    write_text(settings, "knowledge", rel_md, md)
                    # Заодно сохраняем краткий конспект в meta.recording.summary для вкладки «Кратко»
                    chapters = sorted(
                        [
                            {"t": round(max(0.0, float(ch.get("t", 0) or 0)), 1), "title": str(ch.get("title", "")).strip()}
                            for ch in (data.get("chapters") or [])
                            if str(ch.get("title", "")).strip()
                        ],
                        key=lambda x: x["t"],
                    )
                    terms = [
                        str(d.get("term") or "").strip()
                        for d in (data.get("definitions") or [])
                        if isinstance(d, dict) and str(d.get("term") or "").strip()
                    ]
                    with session_factory() as s:
                        art = s.get(Artifact, rec.id)
                        if art is not None:
                            info = dict(recording_info(art) or {})
                            info["summary"] = {
                                "v": 1,
                                "sha": t_meta.get("sha"),
                                "model": resolved_model,
                                "overview": str(data.get("overview") or "").strip(),
                                "chapters": chapters,
                                "key_points": [str(p).strip() for p in (data.get("key_points") or []) if str(p).strip()],
                                "terms": terms[:12],
                                "at": datetime.now(UTC).isoformat(),
                            }
                            art.meta_json = {**(art.meta_json or {}), "recording": info}
                            s.commit()
                    state["lectures"][str(rec.id)] = sig
                    _save_state(settings, state)
                    processed_lectures += 1
                except Exception as exc:
                    errors.append(f"Лекция #{rec.id}: {type(exc).__name__}: {exc}")
                finally:
                    DIGEST_STATUS.done += 1

        await asyncio.gather(*(process_one_lecture(r) for r in target_recordings))

        # 3. Обзоры курсов и глоссарии
        DIGEST_STATUS.phase = "courses"
        all_glossaries: list[str] = []
        for c in target_courses:
            slug = _course_slug(c)
            DIGEST_STATUS.current = f"Курс: {c.short_name or c.name}"
            lec_dir = scope_root(settings, "knowledge") / "courses" / slug / "lectures"
            lec_texts: list[str] = []
            if lec_dir.exists():
                for p in sorted(lec_dir.glob("*.md")):
                    lec_texts.append(p.read_text(encoding="utf-8", errors="ignore")[:3000])
            mat_path = scope_root(settings, "knowledge") / "courses" / slug / "materials_index.md"
            mat_text = mat_path.read_text(encoding="utf-8", errors="ignore")[:6000] if mat_path.exists() else ""
            with session_factory() as s:
                tasks = list(s.scalars(select(Task).where(Task.course_id == c.id, Task.status.in_(("open", "maybe"))).limit(20)))
            tasks_text = "\n".join(
                f"- [{t.status}] {t.title}" + (f" (до {t.deadline.strftime('%Y-%m-%d')})" if t.deadline else "")
                for t in tasks
            )
            payload = (
                f"Курс: {c.name} ({c.short_name or slug}), преподаватель: {c.teacher or 'не указан'}, статус: {c.current_status}\n\n"
                f"Открытые задачи:\n{tasks_text or 'нет'}\n\n"
                f"Конспекты лекций ({len(lec_texts)}):\n" + "\n---\n".join(lec_texts)[:28_000] + "\n\n"
                f"Материалы:\n{mat_text}"
            )
            course_sig = _sha(payload)
            ov_path = scope_root(settings, "knowledge") / "courses" / slug / "overview.md"
            gl_path = scope_root(settings, "knowledge") / "courses" / slug / "glossary.md"
            if not force and state["courses"].get(slug) == course_sig and ov_path.exists() and gl_path.exists():
                all_glossaries.append(f"## {c.short_name or c.name}\n" + gl_path.read_text(encoding="utf-8")[:5000])
                DIGEST_STATUS.done += 1
                continue
            try:
                data = await _llm_json(
                    client, resolved_model, spec.thinking, COURSE_SYSTEM, payload, session_factory, "wiki_course"
                )
                ov_lines = [
                    f"# {c.name} ({c.short_name or slug})",
                    f"- ID курса: `{c.id}` | Преподаватель: {c.teacher or 'не указан'} | Статус: `{c.current_status}`",
                    f"- Лекций в Wiki: {len(lec_texts)} | Открытых задач: {len(tasks)}",
                    "",
                    "## Обзор",
                    str(data.get("overview") or "_Нет обзора._"),
                    "",
                ]
                if data.get("main_topics"):
                    ov_lines.append("## Ключевые темы")
                    ov_lines.extend(f"- {t}" for t in data["main_topics"])
                    ov_lines.append("")
                if data.get("exam_focus"):
                    ov_lines.append("## На что обратить внимание к зачёту/экзамену")
                    ov_lines.extend(f"- {t}" for t in data["exam_focus"])
                    ov_lines.append("")
                if tasks_text:
                    ov_lines.append("## Актуальные задачи")
                    ov_lines.append(tasks_text)
                    ov_lines.append("")
                write_text(settings, "knowledge", f"courses/{slug}/overview.md", "\n".join(ov_lines))

                gl_lines = [f"# Глоссарий курса: {c.name} ({c.short_name or slug})\n"]
                for item in data.get("glossary") or []:
                    if not isinstance(item, dict):
                        continue
                    term = str(item.get("term") or "").strip()
                    defn = str(item.get("definition") or "").strip()
                    src = str(item.get("source") or "").strip()
                    if term and defn:
                        gl_lines.append(f"- **{term}**: {defn}" + (f" _({src})_" if src else ""))
                gl_md = "\n".join(gl_lines) + "\n"
                write_text(settings, "knowledge", f"courses/{slug}/glossary.md", gl_md)
                all_glossaries.append(f"## {c.short_name or c.name}\n" + gl_md[:5000])

                state["courses"][slug] = course_sig
                _save_state(settings, state)
                processed_courses += 1
            except Exception as exc:
                errors.append(f"Курс {slug}: {type(exc).__name__}: {exc}")
            finally:
                DIGEST_STATUS.done += 1

        # 4. Межкурсовые расхождения терминов
        DIGEST_STATUS.phase = "conflicts"
        DIGEST_STATUS.current = "Сравнение терминов между курсами"
        if len(all_glossaries) >= 2:
            combined_gl = "\n\n".join(all_glossaries)[:35_000]
            c_sha = _sha(combined_gl)
            cf_path = scope_root(settings, "knowledge") / "glossary_conflicts.md"
            if force or state.get("conflicts_sha") != c_sha or not cf_path.exists():
                try:
                    cdata = await _llm_json(
                        client, resolved_model, spec.thinking, CONFLICTS_SYSTEM, combined_gl, session_factory, "wiki_conflicts"
                    )
                    cf_lines = ["# Сравнение и расхождения терминов между курсами\n"]
                    for cf in cdata.get("conflicts") or []:
                        if not isinstance(cf, dict) or not cf.get("term"):
                            continue
                        cf_lines.append(f"## {cf['term']} ({cf.get('kind') or 'разные акценты'})")
                        if cf.get("comparison"):
                            cf_lines.append(str(cf["comparison"]))
                        for bc in cf.get("by_course") or []:
                            if isinstance(bc, dict) and bc.get("course"):
                                cf_lines.append(f"- **{bc['course']}**: {bc.get('definition', '')}")
                        cf_lines.append("")
                    write_text(settings, "knowledge", "glossary_conflicts.md", "\n".join(cf_lines))
                    state["conflicts_sha"] = c_sha
                    _save_state(settings, state)
                except Exception as exc:
                    errors.append(f"Сравнение терминов: {type(exc).__name__}: {exc}")
        DIGEST_STATUS.done += 1

        # 5. Главная карта программы index.md (детерминированная)
        DIGEST_STATUS.phase = "index"
        DIGEST_STATUS.current = "Сборка index.md"
        idx_lines = [
            "# Карта базы знаний программы",
            f"_Обновлено: {datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')}, модель: {resolved_model}_\n",
            "## Курсы",
        ]
        for c in all_courses:
            slug = _course_slug(c)
            lec_count = len(list((scope_root(settings, "knowledge") / "courses" / slug / "lectures").glob("*.md"))) if (scope_root(settings, "knowledge") / "courses" / slug / "lectures").exists() else 0
            idx_lines.append(
                f"- **{c.short_name or c.name}** (`id={c.id}`, `courses/{slug}/overview.md`, статус `{c.current_status}`): "
                f"{c.name} — преп. {c.teacher or 'не указан'}, лекций в Wiki: {lec_count}"
            )
        idx_lines.append("\n## Навигация для агента")
        idx_lines.append("- `courses/<slug>/overview.md` — обзор и ключевые темы курса")
        idx_lines.append("- `courses/<slug>/glossary.md` — определения терминов в контексте курса")
        idx_lines.append("- `courses/<slug>/materials_index.md` — список всех PDF/DOCX/PPTX и постов курса с их ID")
        idx_lines.append("- `courses/<slug>/lectures/<recording_id>.md` — конспект лекции с таймкодами")
        idx_lines.append("- `glossary_conflicts.md` — расхождения терминов между курсами")
        write_text(settings, "knowledge", "index.md", "\n".join(idx_lines) + "\n")
        DIGEST_STATUS.done = total_steps

        summary = {
            "processed_lectures": processed_lectures,
            "skipped_lectures": skipped_lectures,
            "processed_courses": processed_courses,
            "errors": errors,
            "model": resolved_model,
        }
        DIGEST_STATUS.summary = summary
        DIGEST_STATUS.phase = "done"
        DIGEST_STATUS.current = ""
        DIGEST_STATUS.finished_at = datetime.now(UTC).isoformat()
        if errors:
            DIGEST_STATUS.error = "; ".join(errors[:3])
        return summary
    except Exception as exc:
        DIGEST_STATUS.phase = "failed"
        DIGEST_STATUS.error = f"{type(exc).__name__}: {exc}"
        DIGEST_STATUS.finished_at = datetime.now(UTC).isoformat()
        raise
    finally:
        DIGEST_STATUS.running = False


def start_digest_background(
    session_factory: sessionmaker[Session],
    settings: Settings,
    *,
    course_key: str | None = None,
    provider_id: str | None = None,
    model: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    with _DIGEST_LOCK:
        if DIGEST_STATUS.running:
            return DIGEST_STATUS.to_dict()
        DIGEST_STATUS.running = True
        DIGEST_STATUS.phase = "starting"
        DIGEST_STATUS.error = None

    def _run() -> None:
        try:
            asyncio.run(
                run_digest(
                    session_factory,
                    settings,
                    course_key=course_key,
                    provider_id=provider_id,
                    model=model,
                    force=force,
                )
            )
        except Exception:
            pass  # ошибка уже записана в DIGEST_STATUS

    threading.Thread(target=_run, daemon=True).start()
    return DIGEST_STATUS.to_dict()
