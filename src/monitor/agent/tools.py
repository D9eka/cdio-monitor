"""Единый реестр инструментов ИИ-агента и книга цитат [S1]..[Sn].

Принцип прав доступа:
- Все данные Монитора (курсы, 28 863 чанка, расшифровки, документы, задачи, расписание, посты) —
  строго на ЧТЕНИЕ.
- Песочница data/agent/ (workspace, memory, skills, собственные SQLite-базы workspace/*.db) —
  полная свобода создания, редактирования и запросов.
- Новые инструменты (или внешние модули) подключаются через register_tool(tool).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from monitor.agent import skills as skills_mod
from monitor.agent import workspace as ws
from monitor.api.deps import Viewer
from monitor.api.tasks import task_dict
from monitor.artifacts import recording_info
from monitor.config import Settings
from monitor.models import Artifact, Chunk, Course, Item, Source, Task
from monitor.processing.transcripts import clock
from monitor.schedule import LOCAL_TZ, effective
from monitor.search import fts_query
from monitor.search_index import FTS_TABLE
from monitor.transcribe.run import transcript_of

MAX_TOOL_OUTPUT = 6000


@dataclass
class Citation:
    key: str  # "S1", "S2", ...
    kind: str  # transcript | slide | document | item | task | course
    id: int
    title: str
    href: str
    course: str | None = None
    where: str | None = None
    snippet: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "id": self.id,
            "title": self.title,
            "href": self.href,
            "course": self.course,
            "where": self.where,
            "snippet": self.snippet,
        }


class CitationBook:
    """Хранит проверенные ссылки-источники в рамках одного ответа агента и дедуплицирует повторы."""

    def __init__(self) -> None:
        self._items: list[Citation] = []
        self._index: dict[tuple[str, int, str], Citation] = {}

    def add(
        self,
        *,
        kind: str,
        id: int,
        title: str,
        href: str,
        course: str | None = None,
        where: str | None = None,
        snippet: str | None = None,
    ) -> str:
        dedup = (kind, id, href)
        if dedup in self._index:
            return self._index[dedup].key
        key = f"S{len(self._items) + 1}"
        c = Citation(
            key=key,
            kind=kind,
            id=id,
            title=title[:140],
            href=href,
            course=course,
            where=where,
            snippet=(snippet[:200] if snippet else None),
        )
        self._items.append(c)
        self._index[dedup] = c
        return key

    def list(self) -> list[dict[str, Any]]:
        return [c.to_dict() for c in self._items]


@dataclass
class ToolContext:
    session: Session
    settings: Settings
    viewer: Viewer
    default_course_id: int | None
    citations: CitationBook
    artifacts_touched: list[dict[str, str]] = field(default_factory=list)

    def mark_artifact(self, scope: str, path: str, action: str = "updated") -> None:
        entry = {"scope": scope, "path": path, "action": action}
        if entry not in self.artifacts_touched:
            self.artifacts_touched.append(entry)


@dataclass
class AgentTool:
    name: str
    description: str
    parameters: dict[str, Any]
    label: str  # человекочитаемое описание шага в UI
    handler: Callable[[ToolContext, dict[str, Any]], str]

    def openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


TOOLS: dict[str, AgentTool] = {}
_BUILTINS_LOADED = False


def register_tool(tool: AgentTool) -> None:
    TOOLS[tool.name] = tool


def unregister_tool(name: str) -> None:
    TOOLS.pop(name, None)


def list_tools() -> list[AgentTool]:
    ensure_builtin_tools()
    return list(TOOLS.values())


def get_tool(name: str) -> AgentTool | None:
    ensure_builtin_tools()
    return TOOLS.get(name)


def _clip(text_val: str, limit: int = MAX_TOOL_OUTPUT) -> str:
    if len(text_val) <= limit:
        return text_val
    return text_val[:limit] + f"\n... [обрезано, всего {len(text_val)} симв.]"


def _fts_or_query(q: str) -> str | None:
    base = fts_query(q)
    if not base:
        return None
    parts = base.split()
    return " OR ".join(parts) if len(parts) > 1 else base


def _locator_anchor(loc: dict | None) -> str:
    if not loc:
        return ""
    if loc.get("page") is not None:
        return f"#page-{loc['page']}"
    if loc.get("slide") is not None:
        return f"#slide-{loc['slide']}"
    return ""


def _locator_text(loc: dict | None) -> str | None:
    if not loc:
        return None
    if loc.get("t") is not None:
        return f"на {clock(float(loc['t']))}"
    if loc.get("page") is not None:
        return f"стр. {loc['page']}"
    if loc.get("slide") is not None:
        return f"слайд {loc['slide']}"
    if loc.get("sheet"):
        return f"лист {loc['sheet']}"
    return None


# --- Встроенные инструменты чтения Монитора (Read-Only) ---


def _tool_list_courses(ctx: ToolContext, args: dict[str, Any]) -> str:
    include_archived = bool(args.get("include_archived", False))
    courses = list(ctx.session.scalars(select(Course).order_by(Course.id)))
    lines: list[str] = []
    for c in courses:
        st = c.current_status
        if st == "ignore" or (not include_archived and st == "archive"):
            continue
        recs = sum(
            1
            for a in ctx.session.scalars(select(Artifact).where(Artifact.course_id == c.id, Artifact.kind == "folder", Artifact.removed_at.is_(None)))
            if recording_info(a) is not None
        )
        open_tasks = ctx.session.scalar(
            select(func.count(Task.id)).where(Task.course_id == c.id, Task.status.in_(("open", "maybe")))
        ) or 0
        key = ctx.citations.add(kind="course", id=c.id, title=c.name, href=f"/courses/{c.id}", course=c.short_name or c.name)
        lines.append(
            f"- [{key}] id={c.id} | **{c.short_name or c.name}** ({c.name}) | статус: {st} | преп.: {c.teacher or '—'} "
            f"| записей: {recs} | открытых задач: {open_tasks}"
        )
    return "\n".join(lines) or "Курсов не найдено."


def _tool_search_materials(ctx: ToolContext, args: dict[str, Any]) -> str:
    from monitor.agent.embeddings import hybrid_search_chunks

    q = str(args.get("query") or "").strip()
    if not q:
        return "Пустой поисковый запрос."
    course_id = args.get("course_id")
    if course_id is None:
        course_id = ctx.default_course_id
    kind_filter = (args.get("kind") or "").strip().lower() or None
    limit = min(max(int(args.get("limit") or 8), 1), 15)

    ranked = hybrid_search_chunks(ctx.session, ctx.settings, q, limit=120, use_vectors=True)
    if not ranked:
        return f"По запросу «{q}» ничего не найдено (попробуй другие слова или сними фильтр course_id)."

    chunk_ids = [cid for cid, _, _ in ranked]
    chunks_map = {
        c.id: c
        for c in ctx.session.scalars(select(Chunk).where(Chunk.id.in_(chunk_ids)))
    }
    courses = {c.id: c for c in ctx.session.scalars(select(Course))}
    results: list[str] = []
    seen_groups: set[tuple[Any, ...]] = set()
    used_vec = False

    for chunk_id, _score, match_src in ranked:
        if len(results) >= limit:
            break
        ch = chunks_map.get(chunk_id)
        if ch is None:
            continue
        if match_src in ("vector", "hybrid"):
            used_vec = True
        art_id, item_id, pos, loc, chunk_text = ch.artifact_id, ch.item_id, ch.position, ch.locator, ch.text or ""
        if art_id is not None:
            art = ctx.session.get(Artifact, art_id)
            if art is None or art.removed_at is not None:
                continue
            if course_id is not None and art.course_id != int(course_id):
                continue
            parent = ctx.session.get(Artifact, art.parent_id) if art.parent_id else None
            if recording_info(art) is not None:
                kind = "transcript"
                rec_id = art.id
                title = art.title or f"Запись #{art.id}"
                t_val = int(float((loc or {}).get("t") or 0))
                href = f"/recordings/{rec_id}?t={t_val}"
            elif parent is not None and recording_info(parent) is not None:
                kind = "slide"
                title = parent.title or f"Запись #{parent.id}"
                t_val = int(float((loc or {}).get("t") or 0))
                href = f"/recordings/{parent.id}?t={t_val}"
            else:
                kind = "document"
                title = art.title or f"Документ #{art.id}"
                href = f"/documents/{art.id}{_locator_anchor(loc)}"

            if kind_filter and kind != kind_filter:
                continue
            group_key = ("blob", art.blob_id, pos // 3) if art.blob_id else ("art", art.id, pos // 3)
            if group_key in seen_groups:
                continue
            seen_groups.add(group_key)

            # Расширяем контекст соседними чанками (position - 1 .. position + 1)
            neighbors = list(
                ctx.session.scalars(
                    select(Chunk)
                    .where(Chunk.artifact_id == art.id, Chunk.position >= max(0, pos - 1), Chunk.position <= pos + 1)
                    .order_by(Chunk.position)
                )
            )
            full_text = "\n".join((n.text or "").strip() for n in neighbors if (n.text or "").strip())[:950]
            c_obj = courses.get(art.course_id)
            c_short = (c_obj.short_name or c_obj.name) if c_obj else None
            where = _locator_text(loc)
            cite_key = ctx.citations.add(
                kind=kind,
                id=art.id,
                title=title,
                href=href,
                course=c_short,
                where=where,
                snippet=chunk_text[:180],
            )
            src_tag = " · по смыслу" if match_src == "vector" else ""
            results.append(
                f"[{cite_key}] ({kind}, id={art.id}"
                + (f", курс {c_short}" if c_short else "")
                + (f", {where}" if where else "")
                + f"{src_tag}) **{title}**\n{full_text}"
            )
        elif item_id is not None:
            if kind_filter and kind_filter != "item":
                continue
            item = ctx.session.get(Item, item_id)
            if item is None:
                continue
            if course_id is not None and item.course_id != int(course_id):
                continue
            group_key = ("item", item.source_id, item.revision_key or item.id)
            if group_key in seen_groups:
                continue
            seen_groups.add(group_key)
            src = ctx.session.get(Source, item.source_id)
            c_obj = courses.get(item.course_id)
            c_short = (c_obj.short_name or c_obj.name) if c_obj else None
            dt = item.created_at.strftime("%Y-%m-%d") if item.created_at else ""
            title = (item.text or "").strip().split("\n", 1)[0][:100] or f"Сообщение #{item.id}"
            where = " · ".join(x for x in (src.name if src else None, item.author, dt) if x)
            cite_key = ctx.citations.add(
                kind="item",
                id=item.id,
                title=title,
                href=f"/posts/{item.id}",
                course=c_short,
                where=where,
                snippet=(item.text or "")[:180],
            )
            results.append(f"[{cite_key}] (пост id={item.id}, {where})\n{(item.text or '')[:900]}")

    if not results:
        return f"По запросу «{q}» ничего не найдено (попробуй другие слова или сними фильтр course_id)."
    header = f"Найдено фрагментов: {len(results)}" + (" (гибридный поиск: текст + смысл)" if used_vec else "") + "\n\n"
    return _clip(header + "\n\n---\n\n".join(results))


def _tool_list_tasks(ctx: ToolContext, args: dict[str, Any]) -> str:
    course_id = args.get("course_id")
    if course_id is None:
        course_id = ctx.default_course_id
    status_filter = (args.get("status") or "open").strip().lower()
    limit = min(max(int(args.get("limit") or 25), 1), 60)

    q = select(Task).where(Task.user_id == ctx.viewer.owner.id).order_by(Task.deadline.is_(None), Task.deadline, Task.id.desc())
    if course_id is not None:
        q = q.where(Task.course_id == int(course_id))
    rows = [task_dict(ctx.session, t, full=True, v=ctx.viewer) for t in ctx.session.scalars(q)]
    if status_filter != "all":
        allowed = {"open", "maybe"} if status_filter == "open" else {status_filter}
        rows = [r for r in rows if r["status"] in allowed]
    rows = rows[:limit]
    if not rows:
        return "Подходящих задач не найдено."

    out: list[str] = []
    for r in rows:
        c_short = (r.get("course") or {}).get("short")
        dl = r["deadline"].astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M") if r.get("deadline") else (r.get("deadline_text") or "без срока")
        cite = ctx.citations.add(
            kind="task",
            id=r["id"],
            title=r["title"],
            href=f"/tasks/{r['id']}",
            course=c_short,
            where=f"до {dl}",
        )
        steps = r.get("steps") or []
        steps_s = ""
        if steps:
            done_n = sum(1 for st in steps if st.get("done"))
            steps_s = f"\n  Чек-лист ({done_n}/{len(steps)}): " + "; ".join(
                f"{'✓' if st.get('done') else '○'} {st['text']}" for st in steps[:8]
            )
        desc = (r.get("description") or "").strip()[:300]
        out.append(
            f"- [{cite}] [{r['status']}] **{r['title']}** | курс: {c_short or '—'} | срок: {dl}"
            + (f"\n  Описание: {desc}" if desc else "")
            + steps_s
        )
    return _clip("\n".join(out))


def _tool_get_schedule(ctx: ToolContext, args: dict[str, Any]) -> str:
    now_local = datetime.now(LOCAL_TZ)
    from_str = str(args.get("from_date") or "").strip()
    to_str = str(args.get("to_date") or "").strip()
    course_id = args.get("course_id")
    if course_id is None:
        course_id = ctx.default_course_id

    try:
        start_local = datetime.strptime(from_str, "%Y-%m-%d").replace(tzinfo=LOCAL_TZ) if from_str else now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    except ValueError:
        start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        end_local = (datetime.strptime(to_str, "%Y-%m-%d").replace(tzinfo=LOCAL_TZ) + timedelta(days=1)) if to_str else (start_local + timedelta(days=14))
    except ValueError:
        end_local = start_local + timedelta(days=14)

    classes = effective(ctx.session, ctx.viewer.owner, start_local.astimezone(UTC), end_local.astimezone(UTC), kind="class", viewer_id=ctx.viewer.user.id)
    deadlines = effective(ctx.session, ctx.viewer.owner, start_local.astimezone(UTC), end_local.astimezone(UTC), kind="deadline", viewer_id=ctx.viewer.user.id)
    if course_id is not None:
        classes = [e for e in classes if e.get("course_id") == int(course_id)]
        deadlines = [e for e in deadlines if e.get("course_id") == int(course_id)]

    courses = {c.id: c.short_name or c.name for c in ctx.session.scalars(select(Course))}
    lines = [f"Период: {start_local.strftime('%Y-%m-%d')} .. {(end_local - timedelta(days=1)).strftime('%Y-%m-%d')} (Екатеринбург UTC+5)\n"]
    lines.append("## Пары")
    if not classes:
        lines.append("_Пар за этот период нет._")
    else:
        for e in classes[:40]:
            st = e["starts_at"].astimezone(LOCAL_TZ)
            en = e["ends_at"].astimezone(LOCAL_TZ) if e.get("ends_at") else None
            tm = f"{st.strftime('%Y-%m-%d (%a) %H:%M')}" + (f"-{en.strftime('%H:%M')}" if en else "")
            c_name = courses.get(e.get("course_id")) or ""
            status_tag = f" [{e['status']}]" if e.get("status") != "ok" else ""
            lines.append(f"- {tm}{status_tag} **{e['title']}** ({c_name}) | {e.get('location') or '—'} | {e.get('teacher') or '—'}")

    lines.append("\n## Дедлайны")
    if not deadlines:
        lines.append("_Дедлайнов за этот период нет._")
    else:
        for e in deadlines[:30]:
            st = e["starts_at"].astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
            c_name = courses.get(e.get("course_id")) or ""
            lines.append(f"- {st} **{e['title']}** ({c_name})")
    return _clip("\n".join(lines))


def _tool_list_recordings(ctx: ToolContext, args: dict[str, Any]) -> str:
    course_id = args.get("course_id")
    if course_id is None:
        course_id = ctx.default_course_id
    limit = min(max(int(args.get("limit") or 25), 1), 60)

    q = select(Artifact).where(Artifact.kind == "folder", Artifact.removed_at.is_(None)).order_by(Artifact.id.desc())
    if course_id is not None:
        q = q.where(Artifact.course_id == int(course_id))
    courses = {c.id: c.short_name or c.name for c in ctx.session.scalars(select(Course))}
    lines: list[str] = []
    for a in ctx.session.scalars(q):
        info = recording_info(a)
        if info is None:
            continue
        tr = transcript_of(a)
        c_short = courses.get(a.course_id)
        dur = f"{int(info['duration_s'] // 60)} мин" if info.get("duration_s") else "?"
        dt = str(info.get("start") or "")[:10]
        cite = ctx.citations.add(
            kind="transcript",
            id=a.id,
            title=a.title or f"Запись #{a.id}",
            href=f"/recordings/{a.id}",
            course=c_short,
            where=dt or dur,
        )
        summary = info.get("summary") or {}
        ov = (summary.get("overview") or "")[:180]
        lines.append(
            f"- [{cite}] recording_id={a.id} | **{a.title or 'Без названия'}** | курс: {c_short or '—'} | {dt} | {dur} | расшифровка: {tr.get('status') or 'нет'}"
            + (f"\n  Кратко: {ov}" if ov else "")
        )
        if len(lines) >= limit:
            break
    return _clip("\n".join(lines) or "Записей пар не найдено.")


def _tool_read_recording(ctx: ToolContext, args: dict[str, Any]) -> str:
    rec_id = int(args["recording_id"])
    art = ctx.session.get(Artifact, rec_id)
    if art is None or recording_info(art) is None:
        return f"Запись #{rec_id} не найдена."
    info = recording_info(art) or {}
    c_obj = ctx.session.get(Course, art.course_id) if art.course_id else None
    c_short = (c_obj.short_name or c_obj.name) if c_obj else None

    chunks = list(ctx.session.scalars(select(Chunk).where(Chunk.artifact_id == rec_id).order_by(Chunk.position)))
    if not chunks:
        return f"У записи #{rec_id} ({art.title}) нет текста расшифровки."

    from_sec = args.get("from_sec")
    to_sec = args.get("to_sec")
    tail_min = args.get("tail_minutes")
    if tail_min is not None:
        max_t = max(float((c.locator or {}).get("t") or 0) for c in chunks)
        from_sec = max(0.0, max_t - float(tail_min) * 60.0)
        to_sec = None

    filtered: list[tuple[float, str]] = []
    for c in chunks:
        t = float((c.locator or {}).get("t") or 0)
        if from_sec is not None and t < float(from_sec):
            continue
        if to_sec is not None and t > float(to_sec):
            continue
        if (c.text or "").strip():
            filtered.append((t, c.text.strip()))

    first_t = int(filtered[0][0]) if filtered else 0
    cite = ctx.citations.add(
        kind="transcript",
        id=art.id,
        title=art.title or f"Запись #{art.id}",
        href=f"/recordings/{art.id}?t={first_t}",
        course=c_short,
        where=f"с {clock(first_t)}",
    )
    summary = info.get("summary") or {}
    head = [f"[{cite}] Запись #{art.id}: **{art.title}** (курс: {c_short or '—'})"]
    if summary.get("overview") and from_sec is None and tail_min is None:
        head.append(f"Краткий обзор: {summary['overview']}")
    body = "\n".join(f"[{clock(t)}] {txt}" for t, txt in filtered)
    return _clip("\n\n".join(head) + "\n\n" + body)


def _tool_read_document(ctx: ToolContext, args: dict[str, Any]) -> str:
    art_id = int(args["artifact_id"])
    start_pos = max(0, int(args.get("start_pos") or 0))
    count = min(max(int(args.get("count") or 10), 1), 25)
    art = ctx.session.get(Artifact, art_id)
    if art is None or art.removed_at is not None:
        return f"Документ #{art_id} не найден."
    total = ctx.session.scalar(select(func.count(Chunk.id)).where(Chunk.artifact_id == art_id)) or 0
    chunks = list(
        ctx.session.scalars(
            select(Chunk)
            .where(Chunk.artifact_id == art_id, Chunk.position >= start_pos)
            .order_by(Chunk.position)
            .limit(count)
        )
    )
    if not chunks:
        return f"В документе #{art_id} ({art.title}) нет текста с позиции {start_pos} (всего чанков: {total})."
    c_obj = ctx.session.get(Course, art.course_id) if art.course_id else None
    c_short = (c_obj.short_name or c_obj.name) if c_obj else None
    first_loc = chunks[0].locator
    cite = ctx.citations.add(
        kind="document",
        id=art.id,
        title=art.title or f"Документ #{art.id}",
        href=f"/documents/{art.id}{_locator_anchor(first_loc)}",
        course=c_short,
        where=_locator_text(first_loc),
    )
    parts = [f"[{cite}] Документ #{art.id}: **{art.title}** (чанки {start_pos}..{start_pos + len(chunks) - 1} из {total})"]
    for ch in chunks:
        loc_lbl = _locator_text(ch.locator)
        parts.append((f"### {loc_lbl}\n" if loc_lbl else "") + (ch.text or "").strip())
    return _clip("\n\n".join(parts))


def _tool_get_recent_posts(ctx: ToolContext, args: dict[str, Any]) -> str:
    course_id = args.get("course_id")
    if course_id is None:
        course_id = ctx.default_course_id
    days = min(max(int(args.get("days") or 14), 1), 180)
    limit = min(max(int(args.get("limit") or 20), 1), 40)
    since = datetime.now(UTC) - timedelta(days=days)
    q = select(Item).where(Item.created_at >= since).order_by(Item.created_at.desc()).limit(limit)
    if course_id is not None:
        q = q.where(Item.course_id == int(course_id))
    courses = {c.id: c.short_name or c.name for c in ctx.session.scalars(select(Course))}
    lines: list[str] = []
    for item in ctx.session.scalars(q):
        src = ctx.session.get(Source, item.source_id)
        c_short = courses.get(item.course_id)
        dt = item.created_at.strftime("%Y-%m-%d %H:%M") if item.created_at else ""
        title = (item.text or "").strip().split("\n", 1)[0][:100] or f"Пост #{item.id}"
        cite = ctx.citations.add(
            kind="item",
            id=item.id,
            title=title,
            href=f"/posts/{item.id}",
            course=c_short,
            where=f"{src.name if src else ''} · {dt}".strip(" ·"),
        )
        lines.append(f"- [{cite}] ({dt}, {c_short or 'без курса'}, {item.author or '—'}): {(item.text or '').strip()[:350]}")
    return _clip("\n".join(lines) or f"За последние {days} дней сообщений нет.")


# --- Инструменты Wiki, памяти, песочницы Workspace и навыков ---


def _tool_list_wiki(ctx: ToolContext, args: dict[str, Any]) -> str:
    files = ws.list_files(ctx.settings, "knowledge", str(args.get("prefix") or ""))
    if not files:
        return "База знаний (Wiki) ещё не переварена. Используй search_materials или предложи пользователю запустить «Переварить базу знаний»."
    return _clip("\n".join(f"- `knowledge/{f.path}` ({f.size} байт)" for f in files))


def _tool_read_wiki(ctx: ToolContext, args: dict[str, Any]) -> str:
    rel = str(args["path"]).removeprefix("knowledge/").lstrip("/")
    return _clip(ws.read_text(ctx.settings, "knowledge", rel, max_chars=MAX_TOOL_OUTPUT))


def _tool_search_wiki(ctx: ToolContext, args: dict[str, Any]) -> str:
    hits = ws.search_files(ctx.settings, "knowledge", str(args.get("query") or ""), limit=int(args.get("limit") or 8))
    if not hits:
        return "В Wiki ничего не найдено."
    return _clip("\n\n".join(f"**`knowledge/{h['path']}`** (совпадений: {h['score']})\n{h['snippet']}" for h in hits))


def _tool_read_memory(ctx: ToolContext, args: dict[str, Any]) -> str:
    files = ws.list_files(ctx.settings, "memory")
    if not files:
        return "Память агента пока пуста."
    name = str(args.get("path") or "").strip()
    if name:
        return _clip(ws.read_text(ctx.settings, "memory", name, max_chars=MAX_TOOL_OUTPUT))
    parts = [f"### memory/{f.path}\n{ws.read_text(ctx.settings, 'memory', f.path, max_chars=2000)}" for f in files[:6]]
    return _clip("\n\n".join(parts))


def _tool_update_memory(ctx: ToolContext, args: dict[str, Any]) -> str:
    path = str(args.get("path") or "profile.md").strip()
    content = str(args.get("content") or "")
    append = bool(args.get("append", False))
    wf = ws.write_text(ctx.settings, "memory", path, content, append=append)
    ctx.mark_artifact("memory", wf.path, "updated")
    return f"Сохранено в memory/{wf.path} ({wf.size} байт)."


def _tool_workspace_list(ctx: ToolContext, args: dict[str, Any]) -> str:
    files = ws.list_files(ctx.settings, "workspace", str(args.get("prefix") or ""))
    if not files:
        return "Рабочее пространство workspace/ пока пусто."
    return _clip("\n".join(f"- `workspace/{f.path}` ({f.size} байт)" for f in files))


def _tool_workspace_read(ctx: ToolContext, args: dict[str, Any]) -> str:
    rel = str(args["path"]).removeprefix("workspace/").lstrip("/")
    return _clip(ws.read_text(ctx.settings, "workspace", rel, max_chars=MAX_TOOL_OUTPUT))


def _tool_workspace_write(ctx: ToolContext, args: dict[str, Any]) -> str:
    rel = str(args["path"]).removeprefix("workspace/").lstrip("/")
    content = str(args.get("content") or "")
    append = bool(args.get("append", False))
    wf = ws.write_text(ctx.settings, "workspace", rel, content, append=append)
    ctx.mark_artifact("workspace", wf.path, "updated")
    return f"Файл сохранён: workspace/{wf.path} ({wf.size} байт). Пользователь может открыть его в правой панели Canvas."


def _tool_workspace_edit(ctx: ToolContext, args: dict[str, Any]) -> str:
    rel = str(args["path"]).removeprefix("workspace/").lstrip("/")
    wf = ws.edit_text(ctx.settings, "workspace", rel, str(args["old_text"]), str(args["new_text"]))
    ctx.mark_artifact("workspace", wf.path, "updated")
    return f"Файл обновлён: workspace/{wf.path} ({wf.size} байт)."


def _tool_workspace_delete(ctx: ToolContext, args: dict[str, Any]) -> str:
    rel = str(args["path"]).removeprefix("workspace/").lstrip("/")
    ok = ws.delete_file(ctx.settings, "workspace", rel)
    return f"Удалён файл workspace/{rel}." if ok else f"Файл workspace/{rel} не найден."


def _tool_workspace_sql(ctx: ToolContext, args: dict[str, Any]) -> str:
    db_name = str(args.get("db_name") or "study.db")
    sql = str(args["sql"])
    params = args.get("params")
    res = ws.run_workspace_sql(ctx.settings, db_name, sql, params=params if isinstance(params, list) else None)
    if res.get("db"):
        ctx.mark_artifact("workspace", res["db"], "updated")
    return _clip(json.dumps(res, ensure_ascii=False, indent=2))


def _tool_load_skill(ctx: ToolContext, args: dict[str, Any]) -> str:
    sk = skills_mod.get_skill(ctx.settings, str(args["name"]))
    if sk is None:
        avail = ", ".join(s.name for s in skills_mod.list_skills(ctx.settings))
        return f"Навык не найден. Доступные навыки: {avail}"
    return f"# Навык: {sk.title} ({sk.name})\n\n{sk.instructions}"


def _tool_create_skill(ctx: ToolContext, args: dict[str, Any]) -> str:
    sk = skills_mod.save_skill(
        ctx.settings,
        str(args["name"]),
        title=str(args.get("title") or args["name"]),
        description=str(args.get("description") or ""),
        instructions=str(args["instructions"]),
        icon=str(args.get("icon") or "⚡"),
        prompts=args.get("prompts") if isinstance(args.get("prompts"), list) else [],
    )
    ctx.mark_artifact("skills", f"{sk.name}/SKILL.md", "created")
    return f"Создан новый навык «{sk.title}» (`{sk.name}`) в data/agent/skills/{sk.name}/SKILL.md."


def ensure_builtin_tools() -> None:
    global _BUILTINS_LOADED
    if _BUILTINS_LOADED:
        return
    _BUILTINS_LOADED = True
    builtins = [
        AgentTool(
            "list_courses",
            "Список всех учебных курсов (ID, короткое имя, преподаватель, статус, число записей и задач).",
            {"type": "object", "properties": {"include_archived": {"type": "boolean"}}},
            "Смотрю список курсов",
            _tool_list_courses,
        ),
        AgentTool(
            "search_materials",
            "Полнотекстовый поиск по всем 28 000+ чанкам базы (расшифровки лекций, PDF/DOCX/PPTX, слайды, сообщения Telegram/VK/eLearn). Возвращает расширенный контекст и проверенные метки [S1].",
            {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Ключевые слова для поиска (2-5 слов)"},
                    "course_id": {"type": "integer", "description": "Опционально: ID курса для фильтра"},
                    "kind": {"type": "string", "enum": ["transcript", "document", "slide", "item"]},
                    "limit": {"type": "integer", "default": 8},
                },
                "required": ["query"],
            },
            "Ищу в материалах",
            _tool_search_materials,
        ),
        AgentTool(
            "list_tasks",
            "Список задач и дедлайнов с чек-листами и личным прогрессом студента.",
            {
                "type": "object",
                "properties": {
                    "course_id": {"type": "integer"},
                    "status": {"type": "string", "enum": ["open", "done", "maybe", "dismissed", "all"], "default": "open"},
                    "limit": {"type": "integer", "default": 25},
                },
            },
            "Смотрю задачи и дедлайны",
            _tool_list_tasks,
        ),
        AgentTool(
            "get_schedule",
            "Расписание пар и дедлайнов за период (учитывает переносы и отмены).",
            {
                "type": "object",
                "properties": {
                    "from_date": {"type": "string", "description": "YYYY-MM-DD (по умолчанию сегодня)"},
                    "to_date": {"type": "string", "description": "YYYY-MM-DD (по умолчанию +14 дней)"},
                    "course_id": {"type": "integer"},
                },
            },
            "Смотрю расписание",
            _tool_get_schedule,
        ),
        AgentTool(
            "list_recordings",
            "Список видеозаписей пар (ID, название, курс, дата, длительность, наличие расшифровки и краткого обзора).",
            {
                "type": "object",
                "properties": {"course_id": {"type": "integer"}, "limit": {"type": "integer", "default": 25}},
            },
            "Смотрю список записей пар",
            _tool_list_recordings,
        ),
        AgentTool(
            "read_recording",
            "Прочитать фрагмент расшифровки конкретной записи пары по времени (from_sec..to_sec или последние tail_minutes минут).",
            {
                "type": "object",
                "properties": {
                    "recording_id": {"type": "integer"},
                    "from_sec": {"type": "number"},
                    "to_sec": {"type": "number"},
                    "tail_minutes": {"type": "number", "description": "Прочитать последние N минут лекции"},
                },
                "required": ["recording_id"],
            },
            "Читаю расшифровку пары",
            _tool_read_recording,
        ),
        AgentTool(
            "read_document",
            "Прочитать последовательные фрагменты (чанки) конкретного PDF/DOCX/PPTX документа.",
            {
                "type": "object",
                "properties": {
                    "artifact_id": {"type": "integer"},
                    "start_pos": {"type": "integer", "default": 0},
                    "count": {"type": "integer", "default": 10},
                },
                "required": ["artifact_id"],
            },
            "Читаю документ",
            _tool_read_document,
        ),
        AgentTool(
            "get_recent_posts",
            "Последние сообщения и объявления из Telegram, VK и eLearn за N дней.",
            {
                "type": "object",
                "properties": {
                    "course_id": {"type": "integer"},
                    "days": {"type": "integer", "default": 14},
                    "limit": {"type": "integer", "default": 20},
                },
            },
            "Читаю свежие сообщения",
            _tool_get_recent_posts,
        ),
        AgentTool(
            "list_wiki",
            "Список файлов в «переваренной» базе знаний (data/agent/knowledge/: обзоры курсов, конспекты лекций, глоссарии, карты материалов).",
            {"type": "object", "properties": {"prefix": {"type": "string"}}},
            "Смотрю карту базы знаний",
            _tool_list_wiki,
        ),
        AgentTool(
            "read_wiki",
            "Прочитать файл из базы знаний Wiki (например, index.md, glossary_conflicts.md, courses/<slug>/overview.md, courses/<slug>/glossary.md, courses/<slug>/materials_index.md).",
            {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            "Читаю базу знаний (Wiki)",
            _tool_read_wiki,
        ),
        AgentTool(
            "search_wiki",
            "Быстрый поиск по файлам базы знаний Wiki.",
            {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer", "default": 8}}, "required": ["query"]},
            "Ищу в базе знаний (Wiki)",
            _tool_search_wiki,
        ),
        AgentTool(
            "read_memory",
            "Прочитать долгосрочную память агента о студенте (слабые темы, предпочтения, результаты тестов).",
            {"type": "object", "properties": {"path": {"type": "string"}}},
            "Читаю память агента",
            _tool_read_memory,
        ),
        AgentTool(
            "update_memory",
            "Записать или дополнить файл в долгосрочной памяти агента (data/agent/memory/, по умолчанию profile.md).",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "default": "profile.md"},
                    "content": {"type": "string"},
                    "append": {"type": "boolean", "default": False},
                },
                "required": ["content"],
            },
            "Обновляю память агента",
            _tool_update_memory,
        ),
        AgentTool(
            "workspace_list",
            "Список файлов, созданных агентом в рабочем пространстве (workspace/).",
            {"type": "object", "properties": {"prefix": {"type": "string"}}},
            "Смотрю файлы workspace",
            _tool_workspace_list,
        ),
        AgentTool(
            "workspace_read",
            "Прочитать файл из рабочего пространства агента (workspace/).",
            {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            "Читаю файл workspace",
            _tool_workspace_read,
        ),
        AgentTool(
            "workspace_write",
            "Создать или перезаписать файл в рабочем пространстве агента (Markdown, JSON, CSV, HTML-виджеты для Canvas и т.д.).",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Например exams/psi_tickets.md или tests/quiz.html"},
                    "content": {"type": "string"},
                    "append": {"type": "boolean", "default": False},
                },
                "required": ["path", "content"],
            },
            "Сохраняю файл в workspace",
            _tool_workspace_write,
        ),
        AgentTool(
            "workspace_edit",
            "Точечно заменить фрагмент текста в файле внутри workspace/.",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                },
                "required": ["path", "old_text", "new_text"],
            },
            "Редактирую файл workspace",
            _tool_workspace_edit,
        ),
        AgentTool(
            "workspace_delete",
            "Удалить файл из рабочего пространства агента (workspace/).",
            {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            "Удаляю файл workspace",
            _tool_workspace_delete,
        ),
        AgentTool(
            "workspace_sql",
            "Создавать таблицы и выполнять SQL-запросы в собственной SQLite-базе агента (workspace/<db_name>.db, по умолчанию study.db — для билетов, карточек SRS, результатов тестов и любых данных).",
            {
                "type": "object",
                "properties": {
                    "db_name": {"type": "string", "default": "study.db"},
                    "sql": {"type": "string"},
                    "params": {"type": "array", "items": {}},
                },
                "required": ["sql"],
            },
            "Работаю с базой workspace SQLite",
            _tool_workspace_sql,
        ),
        AgentTool(
            "load_skill",
            "Загрузить подробную инструкцию навыка (SKILL.md) по его имени (например exam-prep, interactive-test, flashcards, homework-coach).",
            {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
            "Загружаю навык",
            _tool_load_skill,
        ),
        AgentTool(
            "create_skill",
            "Создать новый пользовательский навык (SKILL.md) в data/agent/skills/, чтобы он стал доступен в интерфейсе чата.",
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Латиница в нижнем регистре, например case-review"},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "instructions": {"type": "string"},
                    "icon": {"type": "string", "default": "⚡"},
                    "prompts": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["name", "title", "instructions"],
            },
            "Создаю новый навык",
            _tool_create_skill,
        ),
    ]
    for t in builtins:
        TOOLS.setdefault(t.name, t)
