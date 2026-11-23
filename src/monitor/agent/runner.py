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

    # 4. Гибридный поиск по вопросу (FTS5 + локальные эмбеддинги)
    _run("search_materials", f"Гибридный поиск: «{user_content[:40]}»", {"query": user_content, "limit": 6}, max_len=3200)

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
                .limit(HISTORY_LIMIT)
            )
        )
        history_rows.reverse()
        dialog_history = [{"role": m.role, "content": m.content} for m in history_rows]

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

    yield {"event": "done", "data": {"message": msg_payload, "thread_title": thread_title}}
