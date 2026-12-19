"""REST и SSE API для чата с ИИ-агентом, базы знаний (Wiki), workspace, навыков и MCP."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from monitor.agent import digest as digest_mod
from monitor.agent import embeddings as embed_mod
from monitor.agent import mcp as mcp_mod
from monitor.agent import providers as prov_mod
from monitor.agent import skills as skills_mod
from monitor.agent import workspace as ws
from monitor.agent.runner import delete_thread_tag, get_thread_tag, run_agent_stream
from monitor.api.deps import Viewer, get_session, require_steward, settings as get_settings, viewer
from monitor.artifacts import recording_info
from monitor.config import Settings
from monitor.db import make_session_factory
from monitor.models import Artifact, ChatMessage, ChatThread, Course, Task

router = APIRouter(prefix="/api")


def _session_factory(request: Request):
    # В тестах может быть подменён deps.get_session — поддерживаем оба режима
    override = request.app.dependency_overrides.get(get_session)
    if override is not None:
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            gen = override()
            sess = next(gen)
            try:
                yield sess
            finally:
                try:
                    next(gen)
                except StopIteration:
                    pass

        return _cm

    autosync = getattr(request.app.state, "autosync", None)
    return autosync.session_factory if autosync else make_session_factory()


def _own_thread(session: Session, v: Viewer, thread_id: int) -> ChatThread:
    t = session.get(ChatThread, thread_id)
    if t is None or t.user_id != v.user.id:
        raise HTTPException(404, "Диалог не найден")
    return t


def _course_brief(session: Session, course_id: int | None) -> dict | None:
    if not course_id:
        return None
    c = session.get(Course, course_id)
    if c is None:
        return None
    return {"id": c.id, "key": c.key, "name": c.name, "short": c.short_name or c.name}


def _thread_dict(
    session: Session,
    t: ChatThread,
    *,
    msg_count: int | None = None,
    cfg: Settings | None = None,
) -> dict[str, Any]:
    return {
        "id": t.id,
        "title": t.title,
        "tag": get_thread_tag(cfg, t.id) if cfg is not None else None,
        "course_id": t.course_id,
        "course": _course_brief(session, t.course_id),
        "provider_id": t.provider_id,
        "model": t.model,
        "skill_name": t.skill_name,
        "pinned_context": t.pinned_context_json or [],
        "message_count": msg_count if msg_count is not None else len(t.messages),
        "created_at": t.created_at.isoformat(),
        "updated_at": t.updated_at.isoformat(),
    }


def _msg_dict(m: ChatMessage) -> dict[str, Any]:
    return {
        "id": m.id,
        "role": m.role,
        "content": m.content,
        "thinking": m.thinking,
        "citations": m.citations_json or [],
        "tool_calls": m.tool_calls_json or [],
        "artifacts": m.artifacts_json or [],
        "model": m.model,
        "usage": {
            "prompt_tokens": m.prompt_tokens,
            "cached_tokens": m.cached_tokens,
            "completion_tokens": m.completion_tokens,
        },
        "created_at": m.created_at.isoformat(),
    }


# --- Диалоги и сообщения ---


@router.get("/chat/threads")
def list_threads(
    session: Session = Depends(get_session),
    cfg: Settings = Depends(get_settings),
    v: Viewer = Depends(viewer),
) -> list[dict]:
    threads = list(
        session.scalars(
            select(ChatThread).where(ChatThread.user_id == v.user.id).order_by(ChatThread.updated_at.desc(), ChatThread.id.desc())
        )
    )
    counts = dict(
        session.execute(
            select(ChatMessage.thread_id, func.count(ChatMessage.id))
            .where(ChatMessage.thread_id.in_([t.id for t in threads] or [-1]))
            .group_by(ChatMessage.thread_id)
        ).all()
    )
    return [_thread_dict(session, t, msg_count=counts.get(t.id, 0), cfg=cfg) for t in threads]


class ThreadCreate(BaseModel):
    title: str | None = None
    course_id: int | None = None
    provider_id: str | None = None
    model: str | None = None
    skill_name: str | None = None
    pinned_context: list[dict[str, Any]] = []


@router.post("/chat/threads")
def create_thread(
    body: ThreadCreate,
    session: Session = Depends(get_session),
    cfg: Settings = Depends(get_settings),
    v: Viewer = Depends(viewer),
) -> dict:
    if body.course_id is not None and session.get(Course, body.course_id) is None:
        raise HTTPException(400, "Курс не найден")
    t = ChatThread(
        user_id=v.user.id,
        course_id=body.course_id,
        title=(body.title or "Новый чат").strip()[:250] or "Новый чат",
        provider_id=body.provider_id or None,
        model=body.model or None,
        skill_name=body.skill_name or None,
        pinned_context_json=body.pinned_context or [],
    )
    session.add(t)
    session.commit()
    session.refresh(t)
    return _thread_dict(session, t, msg_count=0, cfg=cfg)


@router.get("/chat/threads/{thread_id}")
def get_thread(
    thread_id: int,
    session: Session = Depends(get_session),
    cfg: Settings = Depends(get_settings),
    v: Viewer = Depends(viewer),
) -> dict:
    t = _own_thread(session, v, thread_id)
    msgs = list(session.scalars(select(ChatMessage).where(ChatMessage.thread_id == t.id).order_by(ChatMessage.id)))
    return {**_thread_dict(session, t, msg_count=len(msgs), cfg=cfg), "messages": [_msg_dict(m) for m in msgs]}


class ThreadPatch(BaseModel):
    title: str | None = None
    course_id: int | None = None
    clear_course: bool = False
    provider_id: str | None = None
    model: str | None = None
    skill_name: str | None = None
    clear_skill: bool = False
    pinned_context: list[dict[str, Any]] | None = None


@router.patch("/chat/threads/{thread_id}")
def patch_thread(
    thread_id: int,
    body: ThreadPatch,
    session: Session = Depends(get_session),
    cfg: Settings = Depends(get_settings),
    v: Viewer = Depends(viewer),
) -> dict:
    t = _own_thread(session, v, thread_id)
    if body.title is not None and body.title.strip():
        t.title = body.title.strip()[:250]
    if body.clear_course:
        t.course_id = None
    elif body.course_id is not None:
        if session.get(Course, body.course_id) is None:
            raise HTTPException(400, "Курс не найден")
        t.course_id = body.course_id
    if body.provider_id is not None:
        t.provider_id = body.provider_id or None
    if body.model is not None:
        t.model = body.model or None
    if body.clear_skill:
        t.skill_name = None
    elif body.skill_name is not None:
        t.skill_name = body.skill_name or None
    if body.pinned_context is not None:
        t.pinned_context_json = body.pinned_context
    t.updated_at = datetime.now(UTC)
    session.commit()
    return _thread_dict(session, t, cfg=cfg)


@router.delete("/chat/threads/{thread_id}")
def delete_thread(
    thread_id: int,
    session: Session = Depends(get_session),
    cfg: Settings = Depends(get_settings),
    v: Viewer = Depends(viewer),
) -> dict:
    t = _own_thread(session, v, thread_id)
    session.delete(t)
    session.commit()
    delete_thread_tag(cfg, thread_id)
    return {"ok": True}


class SendMessageBody(BaseModel):
    content: str
    provider_id: str | None = None
    model: str | None = None
    skill_name: str | None = None
    course_id: int | None = None
    set_course: bool = False


@router.post("/chat/threads/{thread_id}/messages")
async def send_message(
    thread_id: int,
    body: SendMessageBody,
    request: Request,
    session: Session = Depends(get_session),
    cfg: Settings = Depends(get_settings),
    v: Viewer = Depends(viewer),
):
    if not body.content.strip():
        raise HTTPException(400, "Пустое сообщение")
    _own_thread(session, v, thread_id)
    factory = _session_factory(request)
    client_override = getattr(request.app.state, "chat_client_override", None)

    async def event_gen():
        async for ev in run_agent_stream(
            factory,
            cfg,
            v,
            thread_id,
            body.content.strip(),
            provider_id=body.provider_id,
            model=body.model,
            skill_name=body.skill_name,
            course_id=body.course_id,
            set_course=body.set_course,
            client_override=client_override,
        ):
            payload = json.dumps(ev["data"], ensure_ascii=False)
            yield f"event: {ev['event']}\ndata: {payload}\n\n"

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/chat/threads/{thread_id}/upload")
async def upload_chat_file(
    thread_id: int,
    file: UploadFile = File(...),
    session: Session = Depends(get_session),
    cfg: Settings = Depends(get_settings),
    v: Viewer = Depends(viewer),
) -> dict:
    """Загрузить файл-черновик, текст теста или методичку в workspace/uploads/ и прикрепить к диалогу."""
    t = _own_thread(session, v, thread_id)
    orig = Path(file.filename or "upload.txt").name
    safe_name = re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ._-]+", "_", orig).strip("_") or "upload.txt"
    raw = await file.read()
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(400, "Файл больше 10 МБ")

    ext = Path(safe_name).suffix.lower()
    text_content: str
    if ext == ".pdf":
        import fitz

        doc = fitz.open(stream=raw, filetype="pdf")
        text_content = "\n\n".join(f"--- Стр. {i + 1} ---\n{p.get_text()}" for i, p in enumerate(doc))
        safe_name = Path(safe_name).stem + ".md"
    elif ext == ".docx":
        import io
        from docx import Document

        doc = Document(io.BytesIO(raw))
        text_content = "\n".join(p.text for p in doc.paragraphs if p.text.strip())
        safe_name = Path(safe_name).stem + ".md"
    else:
        text_content = raw.decode("utf-8", errors="replace")

    rel = f"uploads/{thread_id}_{safe_name}"
    wf = ws.write_text(cfg, "workspace", rel, text_content)
    pin = {"kind": "workspace", "id": wf.path, "title": orig}
    pinned = list(t.pinned_context_json or [])
    if pin not in pinned:
        pinned.append(pin)
    t.pinned_context_json = pinned
    session.commit()
    return {"file": wf.to_dict(), "pinned_context": pinned}


# --- Провайдеры LLM ---


@router.get("/agent/providers")
async def get_providers(
    probe: bool = Query(True),
    cfg: Settings = Depends(get_settings),
    _v: Viewer = Depends(viewer),
) -> list[dict]:
    specs = await prov_mod.discover_providers(cfg, probe=probe)
    return [s.public_dict() for s in specs]


class CustomProvidersBody(BaseModel):
    providers: list[dict[str, Any]]


@router.put("/agent/providers")
async def put_providers(
    body: CustomProvidersBody,
    cfg: Settings = Depends(get_settings),
    _v: Viewer = Depends(require_steward),
) -> list[dict]:
    prov_mod.save_custom_providers(cfg, body.providers)
    specs = await prov_mod.discover_providers(cfg, probe=True)
    return [s.public_dict() for s in specs]


@router.get("/agent/providers/hidden")
def get_hidden_providers(
    cfg: Settings = Depends(get_settings),
    _v: Viewer = Depends(viewer),
) -> dict:
    return {"hidden": prov_mod.load_hidden_providers(cfg)}


@router.delete("/agent/providers/{provider_id:path}")
async def delete_provider(
    provider_id: str,
    cfg: Settings = Depends(get_settings),
    _v: Viewer = Depends(require_steward),
) -> dict:
    mode = prov_mod.remove_provider(cfg, provider_id)
    specs = await prov_mod.discover_providers(cfg, probe=True)
    return {
        "mode": mode,
        "providers": [s.public_dict() for s in specs],
        "hidden": prov_mod.load_hidden_providers(cfg),
    }


@router.post("/agent/providers/{provider_id:path}/restore")
async def restore_provider(
    provider_id: str,
    cfg: Settings = Depends(get_settings),
    _v: Viewer = Depends(require_steward),
) -> dict:
    hidden = prov_mod.restore_hidden_provider(cfg, provider_id)
    specs = await prov_mod.discover_providers(cfg, probe=True)
    return {
        "providers": [s.public_dict() for s in specs],
        "hidden": hidden,
    }


class ModelSlotBody(BaseModel):
    provider_id: str | None = None
    model: str | None = None


class ModelPrefsBody(BaseModel):
    chat: ModelSlotBody | None = None
    processing: ModelSlotBody | None = None


@router.get("/agent/model-prefs")
async def get_model_prefs(
    probe: bool = Query(True),
    cfg: Settings = Depends(get_settings),
    _v: Viewer = Depends(viewer),
) -> dict:
    specs = await prov_mod.discover_providers(cfg, probe=probe)
    return prov_mod.describe_model_prefs(cfg, specs)


@router.put("/agent/model-prefs")
async def put_model_prefs(
    body: ModelPrefsBody,
    cfg: Settings = Depends(get_settings),
    _v: Viewer = Depends(require_steward),
) -> dict:
    prov_mod.save_model_prefs(
        cfg,
        chat=body.chat.model_dump() if body.chat is not None else None,
        processing=body.processing.model_dump() if body.processing is not None else None,
    )
    specs = await prov_mod.discover_providers(cfg, probe=True)
    return prov_mod.describe_model_prefs(cfg, specs)


# --- База знаний (Wiki) и переваривание ---


@router.get("/agent/digest")
def get_digest(session: Session = Depends(get_session), cfg: Settings = Depends(get_settings), _v: Viewer = Depends(viewer)) -> dict:
    return digest_mod.wiki_overview_stats(session, cfg)


class DigestStartBody(BaseModel):
    course_key: str | None = None
    provider_id: str | None = None
    model: str | None = None
    force: bool = False


@router.post("/agent/digest")
def post_digest(
    body: DigestStartBody,
    request: Request,
    cfg: Settings = Depends(get_settings),
    _v: Viewer = Depends(require_steward),
) -> dict:
    return digest_mod.start_digest_background(
        _session_factory(request),
        cfg,
        course_key=body.course_key,
        provider_id=body.provider_id,
        model=body.model,
        force=body.force,
    )


# --- Локальный векторный индекс (эмбеддинги) ---


@router.get("/agent/embeddings")
def get_embeddings(session: Session = Depends(get_session), cfg: Settings = Depends(get_settings), _v: Viewer = Depends(viewer)) -> dict:
    return embed_mod.embedding_stats(session, cfg)


class EmbedStartBody(BaseModel):
    model: str | None = None
    force: bool = False


@router.post("/agent/embeddings")
def post_embeddings(
    body: EmbedStartBody,
    request: Request,
    cfg: Settings = Depends(get_settings),
    _v: Viewer = Depends(require_steward),
) -> dict:
    return embed_mod.start_embedding_background(
        _session_factory(request),
        cfg,
        model=body.model,
        force=body.force,
    )


# --- Файлы агента (Workspace / Knowledge / Memory) ---


@router.get("/agent/files")
def get_agent_files(
    scope: str | None = None,
    cfg: Settings = Depends(get_settings),
    _v: Viewer = Depends(viewer),
) -> dict:
    scopes = (scope,) if scope in ws.SCOPES else ("workspace", "knowledge", "memory")
    return {sc: [f.to_dict() for f in ws.list_files(cfg, sc)] for sc in scopes}


@router.get("/agent/files/{scope}/{path:path}")
def read_agent_file(
    scope: str,
    path: str,
    download: bool = Query(False),
    cfg: Settings = Depends(get_settings),
    _v: Viewer = Depends(viewer),
):
    try:
        target = ws.safe_path(cfg, scope, path)
        if not target.exists() or not target.is_file():
            raise HTTPException(404, "Файл не найден")
        if download:
            media = "text/html; charset=utf-8" if target.suffix.lower() == ".html" else "application/octet-stream"
            return Response(
                content=target.read_bytes(),
                media_type=media,
                headers={"Content-Disposition": f'attachment; filename="{target.name}"'},
            )
        text = ws.read_text(cfg, scope, path, max_chars=250_000)
        return {"scope": scope, "path": path, "ext": target.suffix.lower(), "content": text}
    except ws.WorkspaceError as exc:
        raise HTTPException(400, str(exc)) from exc


class FileWriteBody(BaseModel):
    content: str


@router.put("/agent/files/{scope}/{path:path}")
def write_agent_file(
    scope: str,
    path: str,
    body: FileWriteBody,
    cfg: Settings = Depends(get_settings),
    _v: Viewer = Depends(require_steward),
) -> dict:
    try:
        wf = ws.write_text(cfg, scope, path, body.content)
        return wf.to_dict()
    except ws.WorkspaceError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/agent/files/{scope}/{path:path}")
def remove_agent_file(
    scope: str,
    path: str,
    cfg: Settings = Depends(get_settings),
    _v: Viewer = Depends(require_steward),
) -> dict:
    try:
        ok = ws.delete_file(cfg, scope, path)
        if not ok:
            raise HTTPException(404, "Файл не найден")
        return {"ok": True}
    except ws.WorkspaceError as exc:
        raise HTTPException(400, str(exc)) from exc


# --- Навыки (SKILL.md) ---


@router.get("/agent/skills")
def get_skills(
    include_body: bool = Query(False),
    cfg: Settings = Depends(get_settings),
    _v: Viewer = Depends(viewer),
) -> list[dict]:
    return [s.to_dict(include_body=include_body) for s in skills_mod.list_skills(cfg)]


class SkillBody(BaseModel):
    title: str
    description: str = ""
    instructions: str
    icon: str = "⚡"
    color: str = "blue"
    prompts: list[str] = []


@router.put("/agent/skills/{name}")
def put_skill(
    name: str,
    body: SkillBody,
    cfg: Settings = Depends(get_settings),
    _v: Viewer = Depends(require_steward),
) -> dict:
    try:
        sk = skills_mod.save_skill(
            cfg,
            name,
            title=body.title,
            description=body.description,
            instructions=body.instructions,
            icon=body.icon,
            color=body.color,
            prompts=body.prompts,
        )
        return sk.to_dict(include_body=True)
    except ws.WorkspaceError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/agent/skills/{name}")
def remove_skill(name: str, cfg: Settings = Depends(get_settings), _v: Viewer = Depends(require_steward)) -> dict:
    ok = skills_mod.delete_skill(cfg, name)
    if not ok:
        raise HTTPException(404, "Пользовательский навык не найден (встроенные нельзя удалить, только переопределить)")
    return {"ok": True}


# --- MCP-серверы ---


@router.get("/agent/mcp")
def get_mcp(cfg: Settings = Depends(get_settings), _v: Viewer = Depends(viewer)) -> dict:
    configs = mcp_mod.load_mcp_configs(cfg)
    return {"servers": {k: v.to_dict() for k, v in configs.items()}}


class McpBody(BaseModel):
    servers: dict[str, dict[str, Any]]


@router.put("/agent/mcp")
def put_mcp(body: McpBody, cfg: Settings = Depends(get_settings), _v: Viewer = Depends(require_steward)) -> dict:
    configs = mcp_mod.save_mcp_configs(cfg, body.servers)
    return {"servers": {k: v.to_dict() for k, v in configs.items()}}


@router.post("/agent/mcp/{name}/test")
async def test_mcp(name: str, cfg: Settings = Depends(get_settings), _v: Viewer = Depends(require_steward)) -> dict:
    configs = mcp_mod.load_mcp_configs(cfg)
    if name not in configs:
        raise HTTPException(404, f"MCP-сервер «{name}» не найден")
    return await mcp_mod.probe_mcp_server(configs[name], timeout=15.0)


# --- Выбор контекста (+ Контекст в поле ввода) ---


@router.get("/agent/context-picker")
def context_picker(
    course_id: int | None = None,
    session: Session = Depends(get_session),
    cfg: Settings = Depends(get_settings),
    v: Viewer = Depends(viewer),
) -> dict:
    courses = [
        {"id": c.id, "name": c.name, "short": c.short_name or c.name, "status": c.current_status}
        for c in session.scalars(select(Course).order_by(Course.id))
        if c.current_status != "ignore"
    ]
    rec_q = select(Artifact).where(Artifact.kind == "folder", Artifact.removed_at.is_(None)).order_by(Artifact.id.desc())
    if course_id:
        rec_q = rec_q.where(Artifact.course_id == course_id)
    recordings = []
    for a in session.scalars(rec_q):
        if recording_info(a) is not None:
            recordings.append({"id": a.id, "title": a.title or f"Запись #{a.id}", "course_id": a.course_id})
            if len(recordings) >= 35:
                break

    doc_q = select(Artifact).where(Artifact.kind != "folder", Artifact.kind != "image", Artifact.removed_at.is_(None)).order_by(Artifact.id.desc()).limit(40)
    if course_id:
        doc_q = doc_q.where(Artifact.course_id == course_id)
    documents = [{"id": a.id, "title": a.title or f"Документ #{a.id}", "course_id": a.course_id} for a in session.scalars(doc_q)]

    task_q = select(Task).where(Task.user_id == v.owner.id, Task.status.in_(("open", "maybe"))).order_by(Task.deadline.is_(None), Task.deadline).limit(30)
    if course_id:
        task_q = task_q.where(Task.course_id == course_id)
    tasks = [{"id": t.id, "title": t.title, "course_id": t.course_id} for t in session.scalars(task_q)]

    workspace_files = [f.to_dict() for f in ws.list_files(cfg, "workspace")]
    return {
        "courses": courses,
        "recordings": recordings,
        "documents": documents,
        "tasks": tasks,
        "workspace_files": workspace_files,
    }
