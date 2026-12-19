"""Потоковый цикл ИИ-агента (SSE) с поддержкой tool-calling, авто-RAG, <think>, MCP и навыков.

Важно для SQLite:
- Во время ожидания ответа LLM транзакция БД не держится открытой (иначе фоновый планировщик
  ловит «database is locked»).
- Если модель поддерживает нативные `tools` (DeepSeek, Qwen3, Gemma 4) — работает полноценный
  многошаговый агентский цикл.
- Если локальная модель НЕ поддерживает `tools` (например `capabilities: ['completion']`) —
  включается умный режим **Авто-RAG**: бэкенд сам собирает реальный контекст из Wiki,
  гибридного поиска (FTS5 + эмбеддинги), расписания/задач и прикреплённых файлов,
  так что модель отвечает предметно и со ссылками `[S1]`.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from monitor.agent import skills as skills_mod
from monitor.agent import workspace as ws
from monitor.agent.mcp import McpToolBridge
from monitor.agent.providers import ProviderError, resolve_provider
from monitor.agent.tools import CitationBook, ToolContext, get_tool, list_tools
from monitor.api.deps import Viewer
from monitor.config import Settings
from monitor.models import Artifact, ChatMessage, ChatThread, Course, LlmRun, Task
from monitor.schedule import LOCAL_TZ

HISTORY_LIMIT = 14
KEEP_RECENT = 6
LOCAL_TOKEN_BUDGET = 11500
CLOUD_TOKEN_BUDGET = 32000
THREAD_TAGS_FILE = "thread_tags.json"
THREAD_SUMMARIES_FILE = "thread_summaries.json"

_SEARCH_SKIP_RE = re.compile(
    r"^(?:привет|здравствуй\w*|спасибо\w*|ок(?:ей)?|понял\w*|ясно|хорошо|ага|угу|да|нет|дальше|продолж\w*|ещ[её]|"
    r"круто|класс|супер|отлично|хм+|ну\s+(?:реальный|да|нет|ладно|понятно|вот))",
    re.I,
)
_SEARCH_INTENT_RE = re.compile(
    r"(?:лекци|конспект|курс|задани|дз\b|домашк|срок|дедлайн|расписан|пар[ауые]|экзамен|зачет|зачёт|билет|слайд|"
    r"документ|файл|pdf|pptx|docx|термин|определени|гост|bpmn|idef|uml|система|модел|требован|найди|поищи|что\s+такое|"
    r"в\s+материал|на\s+паре|преподавател|пример\s+из|ссылк|источник|\?)",
    re.I,
)


def _tags_path(settings: Settings) -> Path:
    return settings.agent_dir / THREAD_TAGS_FILE


def load_thread_tags(settings: Settings) -> dict[str, str]:
    path = _tags_path(settings)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in raw.items() if v} if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def get_thread_tag(settings: Settings, thread_id: int) -> str | None:
    return load_thread_tags(settings).get(str(thread_id))


def set_thread_tag(settings: Settings, thread_id: int, tag: str) -> None:
    clean = re.sub(r"\s+", " ", (tag or "").strip())[:24]
    if not clean:
        return
    data = load_thread_tags(settings)
    data[str(thread_id)] = clean
    path = _tags_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def delete_thread_tag(settings: Settings, thread_id: int) -> None:
    data = load_thread_tags(settings)
    if str(thread_id) in data:
        data.pop(str(thread_id), None)
        path = _tags_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _summaries_path(settings: Settings) -> Path:
    return settings.agent_dir / THREAD_SUMMARIES_FILE


def _load_thread_summary(settings: Settings, thread_id: int) -> dict[str, Any] | None:
    path = _summaries_path(settings)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        item = raw.get(str(thread_id)) if isinstance(raw, dict) else None
        return item if isinstance(item, dict) else None
    except (OSError, ValueError):
        return None


def _save_thread_summary(settings: Settings, thread_id: int, upto_id: int, summary: str) -> None:
    path = _summaries_path(settings)
    raw: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        except (OSError, ValueError):
            raw = {}
    raw[str(thread_id)] = {"upto_id": upto_id, "summary": summary[:1800]}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")


def _estimate_msgs_tokens(messages: list[dict[str, Any]]) -> int:
    total = 0
    for m in messages:
        total += len(str(m.get("content") or "")) // 3 + 6
    return total


def _fallback_summary(rows: list[ChatMessage]) -> str:
    lines: list[str] = []
    for m in rows[-12:]:
        role = "Студент" if m.role == "user" else "Агент"
        snippet = re.sub(r"\s+", " ", (m.content or "").strip())[:160]
        if snippet:
            lines.append(f"- {role}: {snippet}")
    return "\n".join(lines)[:1400]


async def _compact_history(
    settings: Settings,
    thread_id: int,
    history_rows: list[ChatMessage],
    system_prompt: str,
    client: Any,
    model: str,
    *,
    is_local: bool,
) -> tuple[list[dict[str, Any]], bool]:
    """Сжимает старые сообщения диалога в кэшируемую сводку, когда история выходит за бюджет токенов."""
    budget = LOCAL_TOKEN_BUDGET if is_local else CLOUD_TOKEN_BUDGET
    raw_msgs = [{"role": m.role, "content": m.content} for m in history_rows]
    est = len(system_prompt) // 3 + _estimate_msgs_tokens(raw_msgs)
    if est <= budget and len(history_rows) <= HISTORY_LIMIT:
        return raw_msgs, False
    if len(history_rows) <= KEEP_RECENT:
        return raw_msgs, False

    older = history_rows[:-KEEP_RECENT]
    recent = history_rows[-KEEP_RECENT:]
    upto_id = older[-1].id
    cached = _load_thread_summary(settings, thread_id)
    summary_text = ""
    if cached and cached.get("upto_id") == upto_id and cached.get("summary"):
        summary_text = str(cached["summary"])
    else:
        transcript = "\n".join(
            f"{'Студент' if m.role == 'user' else 'Агент'}: {re.sub(r'\\s+', ' ', (m.content or '').strip())[:320]}"
            for m in older[-18:]
        )
        prev = f"Предыдущая сводка:\n{cached['summary']}\n\n" if cached and cached.get("summary") else ""
        try:
            resp = await client.chat.completions.create(
                model=model,
                messages=[
                    {
                        "role": "system",
                        "content": "Кратко сожми историю учебного диалога (до 6 маркированных строк по-русски): "
                        "ключевые термины, задачи, решения и открытые вопросы. Без воды.",
                    },
                    {"role": "user", "content": f"{prev}Новые реплики:\n{transcript}"},
                ],
                max_tokens=260,
                temperature=0.1,
            )
            summary_text = (resp.choices[0].message.content or "").strip()
        except Exception:
            summary_text = ""
        if not summary_text:
            summary_text = _fallback_summary(older)
        _save_thread_summary(settings, thread_id, upto_id, summary_text)

    compacted: list[dict[str, Any]] = [
        {"role": "system", "content": f"<conversation_summary>\n{summary_text}\n</conversation_summary>"},
        *[{"role": m.role, "content": m.content} for m in recent],
    ]
    while len(compacted) > 3 and len(system_prompt) // 3 + _estimate_msgs_tokens(compacted) > budget:
        compacted.pop(1)
    return compacted, True


async def _generate_thread_title_and_tag(
    client: Any,
    model: str,
    user_text: str,
    assistant_text: str,
) -> tuple[str | None, str | None]:
    """Придумывает короткое название (3–5 слов) и 1-словный тег диалога после первого ответа."""
    prompt = (
        "Придумай короткое название (3–5 слов, без кавычек и точки в конце) и один тег-категорию "
        "(одно слово из: ДЗ, Экзамен, Лекция, Теория, Код, План, Черновик, Общее) для учебного чата. "
        'Ответь строго JSON: {"title": "...", "tag": "..."}\n\n'
        f"Вопрос: {user_text[:400]}\nОтвет: {assistant_text[:500]}"
    )
    try:
        resp = await client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=80,
            temperature=0.2,
        )
        raw = (resp.choices[0].message.content or "").strip()
        start, end = raw.find("{"), raw.rfind("}")
        if start >= 0 and end > start:
            parsed = json.loads(raw[start : end + 1])
            title = re.sub(r"\s+", " ", str(parsed.get("title") or "").strip()).strip('"\'«».')[:80]
            tag = re.sub(r"\s+", " ", str(parsed.get("tag") or "").strip()).strip('"\'«».')[:24]
            return (title or None, tag or None)
    except Exception:
        return None, None
    return None, None
OVERVIEW_RE = re.compile(r"(оцен|материал|курс|обзор|качеств|полнот|темы|конспект|лекци|программ|сравн)", re.IGNORECASE)
SCHEDULE_RE = re.compile(r"(расписан|пар[аыуе]|завтра|сегодня|недел|дедлайн|задач|сдат|срок|долг)", re.IGNORECASE)


class ThinkStreamSplitter:
    """Потоковый парсер тегов <think>...</think> (для Qwen3 / DeepSeek-R1 в LM Studio и Ollama)."""

    OPEN_TAG = "<think>"
    CLOSE_TAG = "</think>"

    def __init__(self) -> None:
        self.in_think = False
        self._buf = ""

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        """Возвращает список событий ('think' | 'text', fragment)."""
        self._buf += chunk
        out: list[tuple[str, str]] = []
        while self._buf:
            tag = self.CLOSE_TAG if self.in_think else self.OPEN_TAG
            idx = self._buf.find(tag)
            if idx != -1:
                if idx > 0:
                    out.append(("think" if self.in_think else "text", self._buf[:idx]))
                self._buf = self._buf[idx + len(tag) :]
                self.in_think = not self.in_think
                continue
            # Сохраняем потенциальный хвост незавершённого тега (до len(tag)-1 символов)
            keep = 0
            for k in range(1, min(len(tag), len(self._buf) + 1)):
                if self._buf.endswith(tag[:k]):
                    keep = k
            emit_len = len(self._buf) - keep
            if emit_len > 0:
                out.append(("think" if self.in_think else "text", self._buf[:emit_len]))
                self._buf = self._buf[emit_len:]
            break
        return out

    def flush(self) -> list[tuple[str, str]]:
        if not self._buf:
            return []
        rem = self._buf
        self._buf = ""
        return [("think" if self.in_think else "text", rem)]


def _build_system_prompt(
    session: Session,
    settings: Settings,
    thread: ChatThread,
    *,
    has_tools: bool,
) -> str:
    now = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M (Екатеринбург, UTC+5)")
    parts = [
        f"Ты — учебный наставник и аналитик студента магистратуры (УрФУ, Системная инженерия). Сейчас: {now}.",
        "",
        "АКАДЕМИЧЕСКИЙ РЕЖИМ НАСТАВНИКА (СТРОГОЕ И НЕОТКЛЮЧАЕМОЕ ПРАВИЛО СИСТЕМЫ):",
        "- Ты помогаешь студенту УЧИТЬСЯ и разбираться в материалах, но НИКОГДА не делаешь учебную работу вместо него.",
        "- СТРОГО ЗАПРЕЩЕНО: писать за студента готовые эссе, рефераты, разделы отчётов, готовые развёрнутые ответы на экзаменационные билеты «под копирку», готовый код для сдачи ДЗ/лабораторных и любые тексты «на сдачу»; также ЗАПРЕЩЕНО выставлять итоговые оценки в баллах.",
        "- Если студент просит «напиши эссе / реши ДЗ / сделай отчёт / дай готовый ответ на билет за меня»: вежливо и прямо откажи (1–2 предложения), затем предложи: (1) 2–3 наводящих вопроса по методу Сократа, чтобы студент сформулировал тезис сам; (2) чек-лист требований преподавателя со ссылками `[S1]`, `[S2]` на таймкоды лекций и документы; (3) прислать собственный черновик на конструктивную проверку (В&В).",
        "- РАЗРЕШЕНО И ПРИВЕТСТВУЕТСЯ: фактологический поиск по базе («где файл», «что задали», «когда дедлайн», «что сказал преподаватель на паре»), сравнение определений терминов между курсами с `[S1]`, объяснение сложного принципа с наводящим вопросом для самопроверки, аудит собственного черновика студента по критериям курса.",
        "",
        "Стиль и правила:",
        "- Отвечай сразу по делу, живо, конкретно и критично. НИКОГДА не начинай с самопрезентации («Я — ИИ-ассистент Монитор…») и не перечисляй свои возможности списком с галочками.",
        "- Опирайся только на реальные данные из материалов и базы знаний, не выдумывай факты и даты. Ставь ссылки `[S1]`, `[S2]` рядом с фактами.",
        "- Если студент просит оценить материалы или курс — опирайся на реальные обзоры (`overview.md`), списки файлов (`materials_index.md`) и расхождения терминов (`glossary_conflicts.md`): разбери сильные стороны, пробелы и что стоит доработать.",
        "- Визуализации (когда реально уместно): схемы в ```mermaid, графики шкал/профиля теста в ```chart (`{\"type\":\"radar\"|\"scale\"|\"bar\",\"title\":\"...\",\"max\":10,\"items\":[{\"label\":\"...\",\"value\":7}]}`), интерактивные вопросы теста в ```choice (`{\"question\":\"...\",\"mode\":\"single\",\"options\":[...]}`).",
    ]

    if has_tools:
        parts.append(
            "- Исходные данные Монитора — только чтение; в `workspace/` (`workspace_write`, `workspace_sql`) и `memory/` можно свободно создавать билеты, конспекты, HTML-виджеты и SQLite-базы."
        )

    if thread.course_id:
        c = session.get(Course, thread.course_id)
        if c:
            parts.append(f"\nВыбранный курс: ID={c.id}, {c.name} ({c.short_name or c.key}), преп. {c.teacher or '—'}.")

    pinned = thread.pinned_context_json or []
    if pinned:
        pin_lines = []
        for p in pinned[:8]:
            kind, pid, title = p.get("kind"), p.get("id"), p.get("title") or str(p.get("id"))
            if kind == "recording" and isinstance(pid, int):
                art = session.get(Artifact, pid)
                pin_lines.append(f"- Запись `recording_id={pid}`: {art.title if art else title}")
            elif kind == "document" and isinstance(pid, int):
                art = session.get(Artifact, pid)
                pin_lines.append(f"- Документ `artifact_id={pid}`: {art.title if art else title}")
            elif kind == "task" and isinstance(pid, int):
                t = session.get(Task, pid)
                pin_lines.append(f"- Задача `task_id={pid}`: {t.title if t else title}")
            elif kind == "workspace":
                pin_lines.append(f"- Файл `workspace/{pid}`")
        if pin_lines:
            parts.append("\nПрикреплённый контекст:\n" + "\n".join(pin_lines))

    # Сжатая карта Wiki (для моделей с tools — чтобы знали пути к файлам)
    if has_tools:
        try:
            idx_text = ws.read_text(settings, "knowledge", "index.md", max_chars=1800)
            parts.append("\nКарта Wiki (`read_wiki`):\n" + idx_text)
        except ws.WorkspaceError:
            pass

    try:
        mem_text = ws.read_text(settings, "memory", "profile.md", max_chars=900)
        if mem_text.strip():
            parts.append("\nПамять о студенте:\n" + mem_text)
    except ws.WorkspaceError:
        pass

    if thread.skill_name:
        sk = skills_mod.get_skill(settings, thread.skill_name)
        if sk:
            parts.append(f"\nАктивный навык «{sk.title}»:\n{sk.instructions}")

    parts.append(
        "\nФорматирование: для стрелок и простых символов в тексте используй Unicode (`→`, `⇒`, `≤`, `≥`, `≠`) "
        "и НЕ оборачивай `$\\to$` в обратные кавычки. Настоящие математические формулы пиши через `$...$` или `$$...$$`."
    )

    return "\n".join(parts)


def _prefetch_auto_rag(
    session: Session,
    settings: Settings,
    viewer: Viewer,
    thread: ChatThread,
    user_content: str,
    citations: CitationBook,
) -> tuple[str, list[dict[str, Any]]]:
    """Авто-контекст для локальных моделей без нативного tool-calling (например skaz-gm)."""
    tctx = ToolContext(
        session=session,
        settings=settings,
        viewer=viewer,
        default_course_id=thread.course_id,
        citations=citations,
    )
    sections: list[str] = []
    steps: list[dict[str, Any]] = []

    def _run(name: str, label: str, args: dict[str, Any], max_len: int = 2400) -> None:
        tool = get_tool(name)
        if tool is None:
            return
        t0 = time.monotonic()
        try:
            res = tool.handler(tctx, args)
            ok = True
        except Exception as exc:
            res = f"Ошибка: {exc}"
            ok = False
        steps.append({"name": name, "label": f"Авто-RAG · {label}", "ok": ok, "took_ms": int((time.monotonic() - t0) * 1000)})
        if ok and res and "не найдено" not in res.lower():
            sections.append(f"### {label}\n{res[:max_len]}")

    # 1. Прикреплённые материалы
    for p in (thread.pinned_context_json or [])[:3]:
        kind, pid = p.get("kind"), p.get("id")
        if kind == "recording" and isinstance(pid, int):
            _run("read_recording", f"Запись #{pid}", {"recording_id": pid}, max_len=2500)
        elif kind == "document" and isinstance(pid, int):
            _run("read_document", f"Документ #{pid}", {"artifact_id": pid, "count": 6}, max_len=2500)
        elif kind == "workspace":
            _run("workspace_read", f"Файл {pid}", {"path": str(pid)}, max_len=2500)

    # 2. Обзор курсов / Wiki при обзорных и оценочных вопросах
    if OVERVIEW_RE.search(user_content) or len(user_content) < 60:
        t0 = time.monotonic()
        wiki_parts: list[str] = []
        if thread.course_id:
            c = session.get(Course, thread.course_id)
            if c:
                from monitor.agent.digest import _course_slug

                slug = _course_slug(c)
                for fname in ("overview.md", "materials_index.md", "glossary.md"):
                    try:
                        wiki_parts.append(ws.read_text(settings, "knowledge", f"courses/{slug}/{fname}", max_chars=2000))
                    except ws.WorkspaceError:
                        pass
        else:
            for f in ws.list_files(settings, "knowledge"):
                if f.path.endswith("/overview.md"):
                    try:
                        wiki_parts.append(ws.read_text(settings, "knowledge", f.path, max_chars=950))
                    except ws.WorkspaceError:
                        pass
            try:
                wiki_parts.append(ws.read_text(settings, "knowledge", "glossary_conflicts.md", max_chars=1500))
            except ws.WorkspaceError:
                pass
        if wiki_parts:
            steps.append({"name": "read_wiki", "label": "Авто-RAG · обзоры курсов и Wiki", "ok": True, "took_ms": int((time.monotonic() - t0) * 1000)})
            sections.append("### Обзоры курсов из базы знаний (Wiki)\n" + "\n\n---\n\n".join(wiki_parts)[:6500])

    # 3. Расписание и задачи
    if SCHEDULE_RE.search(user_content):
        _run("list_tasks", "Задачи и дедлайны", {"status": "open", "limit": 15}, max_len=2000)
        _run("get_schedule", "Ближайшие пары", {}, max_len=2000)

    # 4. Гибридный поиск — только если вопрос похож на обращение к учебным материалам
    q_text = re.sub(r"\s+", " ", user_content.strip())
    need_search = bool(_SEARCH_INTENT_RE.search(q_text)) or (
        len(q_text) >= 18 and not _SEARCH_SKIP_RE.match(q_text) and not (thread.pinned_context_json or [])
    )
    if need_search:
        _run("search_materials", "поиск по материалам", {"query": q_text[:200], "limit": 5}, max_len=2400)

    return "\n\n".join(sections), steps


def _format_tool_label(tool_name: str, args: dict[str, Any]) -> str:
    t = get_tool(tool_name)
    base = t.label if t else f"MCP: {tool_name}"
    if tool_name == "search_materials" and args.get("query"):
        return f"Ищу в материалах: «{str(args['query'])[:50]}»"
    if tool_name in ("read_wiki", "workspace_read", "workspace_write", "workspace_edit") and args.get("path"):
        return f"{base}: {args['path']}"
    if tool_name == "workspace_sql":
        return f"SQLite ({args.get('db_name') or 'study.db'})"
    if tool_name == "load_skill" and args.get("name"):
        return f"Подключаю навык: {args['name']}"
    return base


async def run_agent_stream(
    session_factory: sessionmaker[Session],
    settings: Settings,
    viewer: Viewer,
    thread_id: int,
    user_content: str,
    *,
    provider_id: str | None = None,
    model: str | None = None,
    skill_name: str | None = None,
    course_id: int | None = None,
    set_course: bool = False,
    client_override: Any = None,
) -> AsyncIterator[dict[str, Any]]:
    """Запускает ход агента и отдаёт структурированные события для SSE."""
    started = time.monotonic()

    # 1. Сохраняем сообщение пользователя и собираем историю в короткой транзакции
    with session_factory() as s:
        thread = s.get(ChatThread, thread_id)
        if thread is None or thread.user_id != viewer.user.id:
            yield {"event": "error", "data": {"detail": "Диалог не найден"}}
            return
        if provider_id is not None:
            thread.provider_id = provider_id or None
        if model is not None:
            thread.model = model or None
        if skill_name is not None:
            thread.skill_name = skill_name or None
        if set_course:
            thread.course_id = course_id

        existing_count = len(thread.messages)
        is_first_turn = existing_count == 0
        if existing_count == 0 or thread.title in ("Новый чат", ""):
            clean_title = re.sub(r"\s+", " ", user_content.strip())[:72]
            thread.title = clean_title or "Новый чат"

        user_msg = ChatMessage(thread_id=thread.id, role="user", content=user_content)
        s.add(user_msg)
        thread.updated_at = datetime.now(UTC)
        s.commit()

        eff_provider = thread.provider_id
        eff_model = thread.model
        eff_course_id = thread.course_id
        thread_title = thread.title

        history_rows = list(
            s.scalars(
                select(ChatMessage)
                .where(ChatMessage.thread_id == thread.id)
                .order_by(ChatMessage.id.desc())
                .limit(60)
            )
        )
        history_rows.reverse()

    # 2. Инициализируем провайдер LLM и определяем поддержку tools конкретной моделью
    try:
        if client_override is not None:
            client, spec, resolved_model = client_override
        else:
            client, spec, resolved_model = await resolve_provider(settings, eff_provider, eff_model, prefer_pro=True)
    except ProviderError as exc:
        yield {"event": "error", "data": {"detail": str(exc)}}
        return

    use_native_tools = spec.model_supports_tools(resolved_model)
    mcp_bridge = McpToolBridge(settings)
    mcp_schemas = await mcp_bridge.discover_openai_tools() if use_native_tools else []
    openai_tools = ([t.openai_schema() for t in list_tools()] + mcp_schemas) if use_native_tools else []

    citations = CitationBook()
    tool_log: list[dict[str, Any]] = []
    artifacts_touched: list[dict[str, str]] = []

    with session_factory() as s:
        thread = s.get(ChatThread, thread_id)
        system_prompt = _build_system_prompt(s, settings, thread, has_tools=use_native_tools)
        auto_rag_block = ""
        auto_steps: list[dict[str, Any]] = []
        if not use_native_tools:
            auto_rag_block, auto_steps = _prefetch_auto_rag(s, settings, viewer, thread, user_content, citations)

    for st in auto_steps:
        yield {"event": "tool_start", "data": {"name": st["name"], "label": st["label"]}}
        yield {"event": "tool_end", "data": st}
        tool_log.append(st)

    from monitor.agent.providers import is_local_provider

    is_local_model = is_local_provider(spec.kind, spec.base_url)
    dialog_history, context_compacted = await _compact_history(
        settings, thread_id, history_rows, system_prompt, client, resolved_model, is_local=is_local_model
    )

    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}, *dialog_history]
    if auto_rag_block and messages[-1]["role"] == "user":
        messages[-1] = {
            "role": "user",
            "content": (
                f"{messages[-1]['content']}\n\n"
                f"<context>\n{auto_rag_block}\n</context>\n"
                "Ответь на вопрос выше, опираясь на эти реальные данные из <context> и ставя ссылки [S1], [S2]."
            ),
        }

    final_content = ""
    final_thinking = ""
    usage = {"prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0}
    max_steps = max(2, settings.chat_max_steps) if use_native_tools else 1

    extra: dict[str, Any] = {}
    if spec.thinking is not None:
        extra["extra_body"] = {"thinking": {"type": "enabled" if spec.thinking else "disabled"}}

    try:
        for step in range(max_steps):
            last_step = step == max_steps - 1
            step_content = ""
            pending_calls: dict[int, dict[str, str]] = {}
            splitter = ThinkStreamSplitter()

            kwargs: dict[str, Any] = {
                "model": resolved_model,
                "messages": messages,
                "stream": True,
                "temperature": 0.3,
                **extra,
            }
            if use_native_tools and not last_step and openai_tools:
                kwargs["tools"] = openai_tools
                kwargs["tool_choice"] = "auto"

            try:
                stream = await client.chat.completions.create(stream_options={"include_usage": True}, **kwargs)
            except Exception as exc:
                msg_err = str(exc).lower()
                if "tool" in msg_err and use_native_tools:
                    # Модель всё же отвергла tools: переключаемся на авто-RAG на лету
                    use_native_tools = False
                    kwargs.pop("tools", None)
                    kwargs.pop("tool_choice", None)
                    with session_factory() as s:
                        thread = s.get(ChatThread, thread_id)
                        block, st_list = _prefetch_auto_rag(s, settings, viewer, thread, user_content, citations)
                    for st in st_list:
                        yield {"event": "tool_start", "data": {"name": st["name"], "label": st["label"]}}
                        yield {"event": "tool_end", "data": st}
                        tool_log.append(st)
                    if block and messages[-1]["role"] == "user":
                        messages[-1] = {"role": "user", "content": f"{messages[-1]['content']}\n\n<context>\n{block}\n</context>"}
                stream = await client.chat.completions.create(**kwargs)

            async for chunk in stream:
                u = getattr(chunk, "usage", None)
                if u is not None:
                    usage["prompt_tokens"] += u.prompt_tokens or 0
                    usage["completion_tokens"] += u.completion_tokens or 0
                    details = getattr(u, "prompt_tokens_details", None)
                    usage["cached_tokens"] += (
                        getattr(u, "prompt_cache_hit_tokens", None)
                        or (getattr(details, "cached_tokens", None) if details else 0)
                        or 0
                    )
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                rc = getattr(delta, "reasoning_content", None)
                if rc:
                    final_thinking += rc
                    yield {"event": "thinking_delta", "data": {"text": rc}}
                txt = getattr(delta, "content", None)
                if txt:
                    for kind_ev, frag in splitter.feed(txt):
                        if kind_ev == "think":
                            final_thinking += frag
                            yield {"event": "thinking_delta", "data": {"text": frag}}
                        else:
                            step_content += frag
                            yield {"event": "delta", "data": {"text": frag}}
                for tc in getattr(delta, "tool_calls", None) or []:
                    idx = tc.index if tc.index is not None else 0
                    slot = pending_calls.setdefault(idx, {"id": tc.id or f"call_{step}_{idx}", "name": "", "arguments": ""})
                    if tc.id:
                        slot["id"] = tc.id
                    if tc.function and tc.function.name:
                        slot["name"] += tc.function.name
                    if tc.function and tc.function.arguments:
                        slot["arguments"] += tc.function.arguments

            for kind_ev, frag in splitter.flush():
                if kind_ev == "think":
                    final_thinking += frag
                    yield {"event": "thinking_delta", "data": {"text": frag}}
                else:
                    step_content += frag
                    yield {"event": "delta", "data": {"text": frag}}

            parsed_calls: list[dict[str, Any]] = []
            for idx in sorted(pending_calls):
                slot = pending_calls[idx]
                try:
                    parsed_args = json.loads(slot["arguments"] or "{}")
                    if not isinstance(parsed_args, dict):
                        parsed_args = {}
                except ValueError:
                    parsed_args = {}
                parsed_calls.append({"id": slot["id"], "name": slot["name"], "arguments": parsed_args, "raw_args": slot["arguments"]})

            if not parsed_calls:
                final_content = (final_content + step_content).strip()
                break

            if step_content.strip():
                final_content += step_content + "\n\n"
                yield {"event": "delta", "data": {"text": "\n\n"}}

            messages.append({
                "role": "assistant",
                "content": step_content or None,
                "tool_calls": [
                    {
                        "id": pc["id"],
                        "type": "function",
                        "function": {"name": pc["name"], "arguments": pc["raw_args"] or "{}"},
                    }
                    for pc in parsed_calls
                ],
            })

            for pc in parsed_calls:
                tname = pc["name"]
                targs = pc["arguments"]
                label = _format_tool_label(tname, targs)
                yield {"event": "tool_start", "data": {"name": tname, "label": label}}
                t0 = time.monotonic()
                ok = True
                try:
                    if mcp_bridge.has_tool(tname):
                        result_text = await mcp_bridge.invoke(tname, targs)
                    else:
                        tool = get_tool(tname)
                        if tool is None:
                            ok = False
                            result_text = f"Неизвестный инструмент: {tname}"
                        else:
                            with session_factory() as s:
                                before_art = len(artifacts_touched)
                                tctx = ToolContext(
                                    session=s,
                                    settings=settings,
                                    viewer=viewer,
                                    default_course_id=eff_course_id,
                                    citations=citations,
                                    artifacts_touched=artifacts_touched,
                                )
                                result_text = tool.handler(tctx, targs)
                                for art_ev in artifacts_touched[before_art:]:
                                    yield {"event": "artifact_updated", "data": art_ev}
                except Exception as exc:
                    ok = False
                    result_text = f"Ошибка инструмента {tname}: {type(exc).__name__}: {exc}"

                took_ms = int((time.monotonic() - t0) * 1000)
                step_entry = {"name": tname, "label": label, "ok": ok, "took_ms": took_ms}
                tool_log.append(step_entry)
                yield {"event": "tool_end", "data": step_entry}
                messages.append({"role": "tool", "tool_call_id": pc["id"], "content": result_text})
    except Exception as exc:
        yield {"event": "error", "data": {"detail": f"Ошибка LLM ({resolved_model}): {type(exc).__name__}: {exc}"}}
        return

    # 3. Сохраняем финальный ответ ассистента и статистику токенов
    cites = citations.list()
    with session_factory() as s:
        assistant_msg = ChatMessage(
            thread_id=thread_id,
            role="assistant",
            content=final_content,
            thinking=final_thinking.strip() or None,
            citations_json=cites,
            tool_calls_json=tool_log,
            artifacts_json=artifacts_touched,
            model=resolved_model,
            prompt_tokens=usage["prompt_tokens"],
            cached_tokens=usage["cached_tokens"],
            completion_tokens=usage["completion_tokens"],
        )
        s.add(assistant_msg)
        thread = s.get(ChatThread, thread_id)
        if thread is not None:
            thread.updated_at = datetime.now(UTC)
            thread_title = thread.title
        if usage["prompt_tokens"] or usage["completion_tokens"]:
            run_key = hashlib.sha256(f"chat:{thread_id}:{time.time()}".encode()).hexdigest()
            s.add(
                LlmRun(
                    key=run_key,
                    task="chat",
                    model=resolved_model,
                    request_json=[{"role": "user", "content": user_content[:400]}],
                    response_json={"preview": final_content[:400]},
                    prompt_tokens=usage["prompt_tokens"],
                    cached_tokens=usage["cached_tokens"],
                    completion_tokens=usage["completion_tokens"],
                    took_s=round(time.monotonic() - started, 2),
                )
            )
        s.commit()
        s.refresh(assistant_msg)
        msg_payload = {
            "id": assistant_msg.id,
            "role": assistant_msg.role,
            "content": assistant_msg.content,
            "thinking": assistant_msg.thinking,
            "citations": assistant_msg.citations_json,
            "tool_calls": assistant_msg.tool_calls_json,
            "artifacts": assistant_msg.artifacts_json,
            "model": assistant_msg.model,
            "usage": usage,
            "created_at": assistant_msg.created_at.isoformat(),
        }

    thread_tag = get_thread_tag(settings, thread_id)
    if is_first_turn and final_content.strip():
        gen_title, gen_tag = await _generate_thread_title_and_tag(client, resolved_model, user_content, final_content)
        if gen_title:
            with session_factory() as s_t:
                tr = s_t.get(ChatThread, thread_id)
                if tr is not None:
                    tr.title = gen_title
                    thread_title = gen_title
                    s_t.commit()
        if gen_tag:
            set_thread_tag(settings, thread_id, gen_tag)
            thread_tag = gen_tag

    yield {
        "event": "done",
        "data": {
            "message": msg_payload,
            "thread_title": thread_title,
            "thread_tag": thread_tag,
            "context_compacted": context_compacted,
        },
    }
