"""Тренажёр к экзамену и коллоквиуму по реальным билетам, формам и Wiki курса + радар готовности.

- Собирает каталог вопросов по каждому активному курсу из:
  1) чистых экзаменационных PDF/DOCX и Яндекс.Форм в data/monitor.db (с фильтром от битых PDF-таблиц);
  2) экзаменационных тем из data/agent/knowledge/courses/*/overview.md;
  3) терминов глоссария и межкурсовых конфликтов (блиц-вопросы).
- Оценивает ответ студента строго по лекциям и материалам выбранного курса (гибридный поиск FTS5 + bge-m3 RRF)
  с кликабельными цитатами [S1..Sn] на таймкоды записей и документы.
- Сохраняет прогресс в собственной SQLite-базе песочницы агента data/agent/workspace/exam_progress.db
  и строит данные для радар-диаграммы готовности по темам курса.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.agent.knowledge import load_conflicts, load_courses_wiki, load_glossaries
from monitor.agent.providers import resolve_provider
from monitor.config import Settings
from monitor.models import Artifact, Chunk, Course
from monitor.search import search as hybrid_search

_THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)
_NUM_Q_RE = re.compile(r"^\s*(?:[0-9]{1,2}(?:\.[0-9]{1,2}){0,2}[\.\)]?\s+|[-•]\s+)(.{20,320})$")
_EXAM_TITLE_KEYS = ("экзамен", "билет", "коллок", "колок", "зачёт", "зачет", "вопрос", "форма", "тест", "квалификация")


def _progress_db(settings: Settings) -> Path:
    p = settings.agent_dir / "workspace" / "exam_progress.db"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _open_progress(settings: Settings) -> sqlite3.Connection:
    conn = sqlite3.connect(_progress_db(settings))
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS exam_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            course_id INTEGER NOT NULL,
            question_id TEXT NOT NULL,
            topic TEXT NOT NULL,
            question TEXT NOT NULL,
            answer TEXT NOT NULL,
            score INTEGER NOT NULL,
            verdict TEXT NOT NULL,
            feedback_json TEXT NOT NULL,
            provider TEXT,
            model TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_exam_course ON exam_attempts(course_id, created_at)")
    conn.commit()
    return conn


def _qid(course_id: int, text: str) -> str:
    return hashlib.sha1(f"{course_id}:{text.strip().lower()}".encode("utf-8")).hexdigest()[:12]


def _extract_questions_from_text(text: str, *, is_form: bool = False) -> list[str]:
    """Извлекает читаемые вопросы из текста файла или формы, отбрасывая битые 1-словные PDF-колонки."""
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in (text or "").splitlines()]
    lines = [ln for ln in lines if ln]
    if not lines:
        return []
    # Защита от битых PDF-таблиц, где каждое слово попало на отдельную строку
    avg_len = sum(len(ln) for ln in lines) / len(lines)
    if avg_len < 16 and len(lines) > 15:
        return []

    found: list[str] = []
    seen: set[str] = set()
    noise_prefixes = (
        "укажите свое фио",
        "укажите своё фио",
        "фамилия",
        "имя",
        "группа",
        "далее",
        "отключить рекламу",
        "создано пользователем",
        "обратная связь",
        "конфиденциальность",
        "© ",
        "http://",
        "https://",
        "оценка",
    )

    noise_substrings = (
        "подозрительн",
        "пожаловаться",
        "связаться с владельцем",
        "яндекс.форм",
        "пользовательское соглашение",
        "политика конфиденциальности",
        "http://",
        "https://",
        "укажите свое фио",
        "укажите своё фио",
    )

    for ln in lines:
        low = ln.lower()
        if any(low.startswith(p) for p in noise_prefixes):
            continue
        if any(sub in low for sub in noise_substrings):
            continue
        candidate: str | None = None
        m = _NUM_Q_RE.match(ln)
        if m:
            candidate = m.group(1).strip()
        elif ("?" in ln or is_form) and 24 <= len(ln) <= 280:
            if "?" in ln or any(
                w in low
                for w in (
                    "сформулир",
                    "определите",
                    "опишите",
                    "объясните",
                    "перечислите",
                    "выберите",
                    "сравните",
                    "приведите",
                    "изложите",
                    "предложите",
                    "сделайте различие",
                    "раскройте",
                )
            ):
                candidate = ln
        if candidate:
            # Отсекаем короткие обрывки или перенесённые строки, обрывающиеся на запятой/двоеточии
            if len(candidate) < 24 or candidate.endswith((":", "...", ",", ";", "-")):
                continue
            key = candidate.lower()[:70]
            if key not in seen:
                seen.add(key)
                found.append(candidate)
    return found[:35]


def build_course_questions(session: Session, settings: Settings, course: Course) -> list[dict[str, Any]]:
    """Собирает банк вопросов по курсу: из файлов/форм БД + тем Wiki + терминов и конфликтов."""
    questions: list[dict[str, Any]] = []
    seen_q: set[str] = set()

    def _add(
        text: str,
        *,
        topic: str,
        kind: str,
        source_title: str,
        artifact_id: int | None = None,
    ) -> None:
        clean = re.sub(r"\s+", " ", text).strip()
        if not clean:
            return
        k = clean.lower()[:70]
        if k in seen_q:
            return
        seen_q.add(k)
        questions.append(
            {
                "id": _qid(course.id, clean),
                "course_id": course.id,
                "topic": topic[:48],
                "kind": kind,  # ticket | form | wiki_topic | glossary | conflict
                "question": clean,
                "source_title": source_title,
                "artifact_id": artifact_id,
            }
        )

    # 1. Реальные файлы билетов, коллоквиумов (приоритет выше форм!) и Яндекс.Формы этого курса из БД
    arts = list(
        session.scalars(
            select(Artifact)
            .where(Artifact.course_id == course.id, Artifact.removed_at.is_(None))
            .order_by(Artifact.id.desc())
        )
    )
    # Сортируем так, чтобы реальные файлы билетов/коллоквиумов (не формы) всегда шли первыми
    def _art_priority(a: Artifact) -> tuple[int, int]:
        tl = (a.title or "").lower()
        is_f = ((a.meta_json or {}).get("web") or {}).get("kind") == "form"
        is_direct_ticket = any(k in tl for k in ("билет", "колок", "коллок", "вопрос", "экзамен", "зачёт", "зачет"))
        return (0 if (not is_f and is_direct_ticket) else 1 if not is_f else 2, -a.id)

    for art in sorted(arts, key=_art_priority):
        title_l = (art.title or "").lower()
        web_meta = (art.meta_json or {}).get("web") or {}
        is_form = web_meta.get("kind") == "form"
        is_exam_doc = is_form or any(k in title_l for k in _EXAM_TITLE_KEYS)
        if not is_exam_doc:
            continue
        chunks = list(session.scalars(select(Chunk).where(Chunk.artifact_id == art.id).order_by(Chunk.position)))
        if not chunks:
            continue
        full_txt = "\n".join(c.text or "" for c in chunks)
        # Особый случай: файл с билетами ЦТУП (или похожий) может лежать по title doc...pdf, но содержать «Экзамен» в тексте
        extracted = _extract_questions_from_text(full_txt, is_form=is_form)
        topic_label = (art.title or "Билеты")[:42]
        for q_text in extracted:
            _add(
                q_text,
                topic=topic_label,
                kind="form" if is_form else "ticket",
                source_title=art.title or f"Документ #{art.id}",
                artifact_id=art.id,
            )

    # Также подхватим экзаменационные PDF по содержимому первого чанка (например doc7695251_709189054.pdf — Экзамен ЦТУП)
    for art in arts:
        if any(q.get("artifact_id") == art.id for q in questions):
            continue
        first = session.scalar(
            select(Chunk).where(Chunk.artifact_id == art.id).order_by(Chunk.position).limit(1)
        )
        if not first or not first.text:
            continue
        head_l = first.text[:250].lower()
        if "экзамен." in head_l or "в билете" in head_l or "вопросы к коллоквиуму" in head_l:
            chunks = list(session.scalars(select(Chunk).where(Chunk.artifact_id == art.id).order_by(Chunk.position)))
            full_txt = "\n".join(c.text or "" for c in chunks)
            for q_text in _extract_questions_from_text(full_txt, is_form=False):
                _add(
                    q_text,
                    topic="Экзаменационные билеты",
                    kind="ticket",
                    source_title=art.title or f"Документ #{art.id}",
                    artifact_id=art.id,
                )

    # 2. Экзаменационные пункты и ключевые темы из Wiki курса (overview.md)
    wiki_courses = load_courses_wiki(settings)
    c_wiki = next(
        (
            w
            for w in wiki_courses
            if w["course_id"] == course.id
            or (course.short_name and w["short"].lower() == course.short_name.lower())
        ),
        None,
    )
    if c_wiki:
        topics = c_wiki.get("topics") or []
        for idx, note in enumerate(c_wiki.get("exam_notes") or []):
            topic = topics[idx % len(topics)] if topics else "Экзамен и зачёт"
            _add(
                f"Раскройте тему и приведите пример из курса: {note}",
                topic=topic,
                kind="wiki_topic",
                source_title=f"Wiki курса {c_wiki['short']} (к зачёту/экзамену)",
            )
        for topic in topics[:8]:
            _add(
                f"Объясните ключевую тему курса «{topic}»: основные понятия, методы и практическое применение.",
                topic=topic,
                kind="wiki_topic",
                source_title=f"Wiki курса {c_wiki['short']} (темы)",
            )

    # 3. Межкурсовые конфликты терминов, затрагивающие этот курс
    short_l = (course.short_name or course.name or "").lower()
    for cf in load_conflicts(settings):
        involved = [x["course"] for x in cf["by_course"]]
        if any(x.lower() == short_l for x in involved):
            others = [x for x in involved if x.lower() != short_l]
            others_s = ", ".join(others) if others else "других курсах"
            _add(
                f"Как термин «{cf['term']}» определяется в курсе {course.short_name or course.name} и чем эта трактовка отличается от {others_s}?",
                topic="Терминология и онтология",
                kind="conflict",
                source_title="Конфликты терминов (Wiki)",
            )

    # 4. Блиц по терминам глоссария курса
    for t in load_glossaries(settings):
        if t["course_id"] == course.id or (short_l and t["course_short"].lower() == short_l):
            _add(
                f"Дайте определение понятию «{t['term']}» в формулировке курса {t['course_short']} и объясните его роль.",
                topic="Глоссарий курса",
                kind="glossary",
                source_title=t["source"] or f"Глоссарий {t['course_short']}",
            )

    return questions


def get_course_progress(session: Session, settings: Settings, course: Course) -> dict[str, Any]:
    """Возвращает прогресс по курсу + данные для радар-диаграммы готовности по темам."""
    questions = build_course_questions(session, settings, course)
    with _open_progress(settings) as conn:
        rows = conn.execute(
            """
            SELECT id, question_id, topic, question, answer, score, verdict, feedback_json, provider, model, created_at
            FROM exam_attempts
            WHERE course_id = ?
            ORDER BY id DESC
            """,
            (course.id,),
        ).fetchall()

    attempts: list[dict[str, Any]] = []
    by_topic: dict[str, list[int]] = {}
    best_by_q: dict[str, int] = {}

    for r in rows:
        fb = {}
        try:
            fb = json.loads(r["feedback_json"])
        except Exception:
            pass
        score = int(r["score"])
        best_by_q[r["question_id"]] = max(best_by_q.get(r["question_id"], 0), score)
        by_topic.setdefault(r["topic"], []).append(score)
        attempts.append(
            {
                "id": r["id"],
                "question_id": r["question_id"],
                "topic": r["topic"],
                "question": r["question"],
                "answer": r["answer"],
                "score": score,
                "verdict": r["verdict"],
                "feedback": fb,
                "provider": r["provider"],
                "model": r["model"],
                "created_at": r["created_at"],
            }
        )

    # Формируем 5-8 осей для радар-диаграммы из реальных тем курса (короткие подписи без обрезки по краям)
    all_topics = list(dict.fromkeys([q["topic"] for q in questions] + list(by_topic.keys())))[:7]
    radar_labels = [(t[:17].rstrip() + "…") if len(t) > 18 else t for t in all_topics]
    radar_values = [
        round(sum(by_topic[t]) / len(by_topic[t])) if t in by_topic and by_topic[t] else 0
        for t in all_topics
    ]

    avg_score = round(sum(a["score"] for a in attempts) / len(attempts)) if attempts else 0
    return {
        "course_id": course.id,
        "course_short": course.short_name or course.name,
        "course_name": course.name,
        "questions_total": len(questions),
        "answered_unique": len(best_by_q),
        "attempts_total": len(attempts),
        "avg_score": avg_score,
        "best_by_question": best_by_q,
        "radar": {
            "type": "radar",
            "title": f"Готовность по темам: {course.short_name or course.name}",
            "max": 100,
            "labels": radar_labels,
            "values": radar_values,
        },
        "recent_attempts": attempts[:20],
    }


def list_exam_courses(session: Session, settings: Settings) -> list[dict[str, Any]]:
    courses = list(session.scalars(select(Course).order_by(Course.id)))
    out = []
    for c in courses:
        if c.current_status != "active":
            continue
        qs = build_course_questions(session, settings, c)
        prog = get_course_progress(session, settings, c)
        out.append(
            {
                "id": c.id,
                "key": c.key,
                "name": c.name,
                "short": c.short_name or c.name,
                "teacher": c.teacher,
                "questions_total": len(qs),
                "ticket_questions": sum(1 for q in qs if q["kind"] in ("ticket", "form")),
                "answered_unique": prog["answered_unique"],
                "attempts_total": prog["attempts_total"],
                "avg_score": prog["avg_score"],
            }
        )
    return out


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


async def evaluate_exam_answer(
    session: Session,
    settings: Settings,
    course: Course,
    *,
    question: str,
    topic: str = "Общие вопросы",
    question_id: str | None = None,
    answer: str,
    provider_id: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Проверяет ответ студента по материалам и лекциям курса и сохраняет попытку в exam_progress.db."""
    ans = (answer or "").strip()
    q_clean = (question or "").strip()
    if len(q_clean) < 5:
        raise ValueError("Пустой вопрос")
    if len(ans) < 10:
        raise ValueError("Ответ слишком короткий (напишите хотя бы пару фраз)")

    qid = question_id or _qid(course.id, q_clean)
    hits = hybrid_search(session, f"{q_clean} {topic}", course_id=course.id, limit=6, settings=settings)

    citations: list[dict[str, Any]] = []
    ctx_lines: list[str] = [f"Курс: {course.name} ({course.short_name or course.key})"]
    for h in hits:
        sid = f"S{len(citations) + 1}"
        if h.type == "item":
            url = f"/posts/{h.id}"
        elif h.locator and h.locator.get("t") is not None:
            url = f"/recordings/{h.id}?t={int(h.locator['t'])}"
        else:
            url = f"/documents/{h.id}"
        citations.append(
            {
                "id": sid,
                "kind": h.type,
                "title": h.title or f"Материал #{h.id}",
                "url": url,
                "snippet": (h.snippet or "")[:180],
            }
        )
        ctx_lines.append(f"[{sid}] {h.title}: {(h.snippet or '')[:360]}")

    short_l = (course.short_name or "").lower()
    c_terms = [
        t for t in load_glossaries(settings) if t["course_id"] == course.id or (short_l and t["course_short"].lower() == short_l)
    ]
    if c_terms:
        ctx_lines.append("Глоссарий курса:\n" + "\n".join(f"- {t['term']}: {t['definition']}" for t in c_terms[:20]))

    client, spec, model_name = await resolve_provider(settings, provider_id=provider_id, model=model, prefer_pro=True)
    system_prompt = (
        "Ты — строгий, но доброжелательный учебный наставник по курсу магистратуры CDIO SE. "
        "Проверь собственный ответ студента строго по приведённым лекциям, документам и глоссарию ЭТОГО курса. "
        "Ссылайся на источники в формате [S1], [S2]. "
        "НЕ пиши готовый текст ответа «под копирку» — вместо этого в поле study_hint дай наводящую подсказку "
        "и укажи, какие ключевые понятия и таймкоды лекций [S1] стоит пересмотреть, чтобы студент сам усилил ответ.\n"
        "Верни СТРОГО один JSON-объект без лишнего текста:\n"
        "{\n"
        '  "score": 0-100,\n'
        '  "verdict": "strong|partial|weak",\n'
        '  "summary": "1-2 предложения: краткий разбор ответа",\n'
        '  "correct_points": ["что сказано точно и по делу"],\n'
        '  "missing_points": ["что упущено или неточно по материалам курса [S1]"],\n'
        '  "study_hint": "наводящая подсказка (2-3 предложения): на что обратить внимание и что пересмотреть в [S1], без готового ответа под копирку"\n'
        "}"
    )
    user_prompt = (
        f"=== МАТЕРИАЛЫ КУРСА ===\n" + "\n\n".join(ctx_lines)[:8500]
        + f"\n\n=== ВОПРОС БИЛЕТА ===\nТема: {topic}\nВопрос: {q_clean}"
        + f"\n\n=== ОТВЕТ СТУДЕНТА ===\n{ans[:6000]}"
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
    parse_failed = False
    try:
        parsed = _parse_json_object(raw)
    except Exception:
        parse_failed = True
        parsed = {
            "score": None,
            "verdict": "unscored",
            "summary": _THINK_RE.sub("", raw).strip()[:800],
            "correct_points": [],
            "missing_points": [],
            "study_hint": "",
        }

    if parse_failed:
        feedback = {
            "summary": str(parsed.get("summary") or "").strip(),
            "correct_points": [],
            "missing_points": [],
            "study_hint": "",
            "model_answer": "",
            "citations": citations,
        }
        return {
            "id": None,
            "course_id": course.id,
            "question_id": qid,
            "topic": topic,
            "question": q_clean,
            "answer": ans,
            "score": None,
            "verdict": "unscored",
            "feedback": feedback,
            "provider": spec.id,
            "model": model_name,
            "created_at": datetime.now(UTC).isoformat(),
        }

    score = max(0, min(100, int(parsed.get("score") or 0)))
    verdict = str(parsed.get("verdict") or "").lower()
    if verdict not in ("strong", "partial", "weak"):
        verdict = "strong" if score >= 75 else "partial" if score >= 45 else "weak"

    hint = str(parsed.get("study_hint") or "").strip()
    feedback = {
        "summary": str(parsed.get("summary") or "").strip(),
        "correct_points": [str(x).strip() for x in (parsed.get("correct_points") or []) if str(x).strip()],
        "missing_points": [str(x).strip() for x in (parsed.get("missing_points") or []) if str(x).strip()],
        "study_hint": hint,
        "model_answer": hint,
        "citations": citations,
    }

    now_iso = datetime.now(UTC).isoformat()
    with _open_progress(settings) as conn:
        cur = conn.execute(
            """
            INSERT INTO exam_attempts
                (course_id, question_id, topic, question, answer, score, verdict, feedback_json, provider, model, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                course.id,
                qid,
                topic,
                q_clean,
                ans,
                score,
                verdict,
                json.dumps(feedback, ensure_ascii=False),
                spec.name,
                model_name,
                now_iso,
            ),
        )
        attempt_id = cur.lastrowid
        conn.commit()

    return {
        "id": attempt_id,
        "course_id": course.id,
        "question_id": qid,
        "topic": topic,
        "question": q_clean,
        "score": score,
        "verdict": verdict,
        "provider": spec.name,
        "model": model_name,
        "created_at": now_iso,
        **feedback,
    }
