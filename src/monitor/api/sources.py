"""Источники и доступы с сайта: добавить, сменить курс, пауза, удалить, обновить, загрузить экспорт, войти.

Источник, добавленный на сайте, живёт в БД (config_json.origin = "site"), sources.yaml его не трогает.
Поля формы берутся из модели Fields коннектора: новый тип источника появляется на сайте сам.
"""

import asyncio
import shutil
import threading
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor import access
from monitor.api.deps import Viewer, current_user, get_session, require_steward, settings as get_settings, viewer

# Источники, доступы и обновление меняет только ответственный за группу
STEWARD = [Depends(require_steward)]
from monitor.config import Settings
from monitor.connectors import TYPES, fields_model, get_factory
from monitor.ingest import reassign_courses
from monitor.models import Course, CourseSource, Source, User
from monitor.secrets import SecretsError

router = APIRouter(prefix="/api")


def _factory(request: Request):
    from monitor.db import make_session_factory

    autosync = getattr(request.app.state, "autosync", None)
    return autosync.session_factory if autosync else make_session_factory()


@router.get("/source-types")
def source_types() -> list[dict]:
    """Типы, которые можно добавить с сайта, и поля их форм."""
    result = []
    for t in TYPES.values():
        model = fields_model(t.type)
        if model is None:
            continue
        schema = model.model_json_schema()
        required = set(schema.get("required", []))
        fields = [{"name": name, "title": p.get("title", name), "description": p.get("description"),
                   "required": name in required,
                   "type": "number" if "integer" in str(p.get("type", p.get("anyOf"))) else "text"}
                  for name, p in schema["properties"].items()]
        result.append({"type": t.type, "title": t.title, "help": t.help, "access": t.access, "fields": fields})
    return result


class NewSource(BaseModel):
    type: str
    fields: dict[str, Any]
    course_id: int | None = None


async def _describe(settings: Settings, session: Session, source: Source) -> dict | None:
    """Проверить, что источник открывается, и узнать его название (группа ВК)."""
    async with get_factory(source.type)(settings, session) as cs:
        connector = cs.connector(source)
        status = await connector.health()
        if status != "ok":
            messages = {"auth_expired": "нужен доступ: проверьте ключ в «Доступах»", "no_access": "закрыто или не найдено"}
            raise HTTPException(400, f"Источник не открывается: {messages.get(status, status)}")
        describe = getattr(connector, "describe", None)
        return await describe() if describe else None


@router.post("/sources", dependencies=STEWARD)
def source_create(body: NewSource, request: Request, session: Session = Depends(get_session),
                  user: User = Depends(current_user), settings: Settings = Depends(get_settings)) -> dict:
    model = fields_model(body.type)
    if model is None:
        raise HTTPException(400, "Этот тип источника с сайта не добавить")
    try:
        fields = model.model_validate({k: v for k, v in body.fields.items() if v not in ("", None)})
    except ValidationError as exc:
        raise HTTPException(400, "Проверьте поля: " + "; ".join(e["msg"] for e in exc.errors())) from exc
    config = {**fields.model_dump(exclude_none=True), "origin": "site"}
    draft = Source(user_id=user.id, type=body.type, name=config.get("name") or "новый источник", config_json=config)
    info = None
    if body.type != "telegram":  # чат Telegram без живого API проверить нечем: он наполняется экспортом
        info = asyncio.run(_describe(settings, session, draft))
    name = (info or {}).get("name") or config.get("name") or body.type
    duplicate = session.scalar(select(Source).where(Source.user_id == user.id, Source.type == body.type, Source.name == name))
    if duplicate is not None and not (duplicate.config_json or {}).get("removed"):
        raise HTTPException(409, f"Такой источник уже есть: {name}")
    source = duplicate or Source(user_id=user.id, type=body.type, name=name)
    source.config_json = config
    if duplicate is None:
        session.add(source)
    session.flush()
    _set_course(session, source, body.course_id)
    session.commit()
    if body.type != "telegram":
        _sync_in_background(request, source.id)
    return {"id": source.id, "name": source.name, "info": info}


def _set_course(session: Session, source: Source, course_id: int | None) -> None:
    if course_id is not None and session.get(Course, course_id) is None:
        raise HTTPException(400, "Нет такого курса")
    source.course_links = [CourseSource(course_id=course_id)] if course_id else []
    session.flush()
    reassign_courses(session, source)


class SourceEdit(BaseModel):
    course_id: int | None = None
    clear_course: bool = False
    paused: bool | None = None


@router.patch("/sources/{source_id}", dependencies=STEWARD)
def source_edit(source_id: int, body: SourceEdit, session: Session = Depends(get_session),
                user: User = Depends(current_user)) -> dict:
    source = _own(session, user, source_id)
    config = dict(source.config_json or {})
    if body.course_id is not None or body.clear_course:
        _set_course(session, source, None if body.clear_course else body.course_id)
        config["course_override"] = None if body.clear_course else body.course_id  # sources.yaml не перетрёт
    if body.paused is not None:
        config["paused"] = body.paused
    source.config_json = config
    session.commit()
    return {"ok": True}


@router.delete("/sources/{source_id}", dependencies=STEWARD)
def source_delete(source_id: int, session: Session = Depends(get_session), user: User = Depends(current_user)) -> dict:
    """Источник больше не обновляется и не виден в списке; собранное остаётся в курсах и поиске."""
    source = _own(session, user, source_id)
    source.config_json = {**(source.config_json or {}), "removed": True, "paused": True}
    session.commit()
    return {"ok": True}


def _own(session: Session, user: User, source_id: int) -> Source:
    source = session.get(Source, source_id)
    if source is None or source.user_id != user.id:
        raise HTTPException(404, "Источника нет")
    return source


SYNCING: dict[int, dict] = {}
LLM_JOB: dict[str, Any] | None = None
_LLM_LOCK = threading.Lock()
LINKS_JOB: dict[str, Any] | None = None
_LINKS_LOCK = threading.Lock()


def links_job_state() -> dict[str, Any] | None:
    return dict(LINKS_JOB) if LINKS_JOB is not None else None


class LinksResolveBody(BaseModel):
    kinds: list[str] | None = None
    retry_failed: bool = False
    recheck: bool = False


class LinksSkipBody(BaseModel):
    statuses: list[str] = ["new", "failed"]
    kinds: list[str] | None = None


@router.post("/links/resolve", dependencies=STEWARD)
def links_resolve_now(
    request: Request,
    body: LinksResolveBody | None = None,
    settings: Settings = Depends(get_settings),
) -> dict:
    """Запускает проверку ссылок в фоне по явному запросу пользователя."""
    global LINKS_JOB
    from monitor.resolvers import RESOLVERS, resolve_links
    from monitor.scheduler import LINK_KINDS, fresh_since

    payload = body or LinksResolveBody()
    kinds = [k for k in (payload.kinds or list(LINK_KINDS)) if k in RESOLVERS]
    with _LINKS_LOCK:
        if LINKS_JOB is not None and LINKS_JOB.get("status") == "running":
            return dict(LINKS_JOB)
        LINKS_JOB = {
            "status": "running",
            "stage": kinds[0] if kinds else "done",
            "resolved": 0,
            "failed": 0,
            "skipped": 0,
            "started_at": datetime.now(UTC).isoformat(),
            "finished_at": None,
            "error": None,
        }

    factory = _factory(request)
    since = fresh_since(settings)

    def _run() -> None:
        global LINKS_JOB
        try:
            async def _all():
                resolved = failed = skipped = 0
                errors: list[str] = []
                for kind in kinds:
                    if LINKS_JOB is not None:
                        LINKS_JOB.update({"stage": kind})
                    rep = await resolve_links(
                        kind,
                        factory,
                        settings,
                        recheck=payload.recheck,
                        retry_failed=payload.retry_failed,
                        since=since,
                    )
                    resolved += rep.links.get("resolved", 0)
                    failed += rep.links.get("failed", 0)
                    skipped += rep.links.get("skipped", 0) + rep.links.get("no_access", 0)
                    errors.extend(rep.errors[:2])
                return resolved, failed, skipped, errors

            resolved, failed, skipped, errors = asyncio.run(_all())
            LINKS_JOB = {
                **(LINKS_JOB or {}),
                "status": "done",
                "stage": "done",
                "resolved": resolved,
                "failed": failed,
                "skipped": skipped,
                "finished_at": datetime.now(UTC).isoformat(),
                "error": "; ".join(errors[:2]) if errors else None,
            }
        except Exception as exc:
            LINKS_JOB = {
                **(LINKS_JOB or {}),
                "status": "failed",
                "stage": "failed",
                "finished_at": datetime.now(UTC).isoformat(),
                "error": f"{type(exc).__name__}: {exc}"[:300],
            }

    threading.Thread(target=_run, daemon=True).start()
    return dict(LINKS_JOB)


@router.post("/links/skip", dependencies=STEWARD)
def links_skip_now(
    body: LinksSkipBody | None = None,
    session: Session = Depends(get_session),
) -> dict:
    """Помечает указанные ссылки как skipped, чтобы сайт больше о них не спрашивал."""
    from monitor.models import Link

    payload = body or LinksSkipBody()
    allowed = [st for st in payload.statuses if st in ("new", "failed")]
    if not allowed:
        return {"skipped": 0}
    q = select(Link).where(Link.status.in_(allowed))
    if payload.kinds:
        q = q.where(Link.kind.in_(payload.kinds))
    count = 0
    for link in session.scalars(q):
        link.status = "skipped"
        link.error = "пропущено пользователем"
        count += 1
    session.commit()
    return {"skipped": count}


def llm_job_state() -> dict[str, Any] | None:
    return dict(LLM_JOB) if LLM_JOB is not None else None


@router.post("/llm/analyze", dependencies=STEWARD)
def llm_analyze_now(request: Request, settings: Settings = Depends(get_settings)) -> dict:
    """Запустить разбор новых постов, документов, расшифровок пар и финальную консолидацию задач в фоне."""
    global LLM_JOB
    from monitor.llm import configured as llm_configured
    from monitor.processing.consolidate import consolidate_tasks
    from monitor.processing.run import analyze_documents, analyze_posts, analyze_transcripts

    llm_factory = getattr(request.app.state, "llm_factory", None)
    if llm_factory is None and not llm_configured(settings):
        raise HTTPException(400, "Нейронка не настроена: выберите локальную модель или укажите LLM_API_KEY в .env")

    with _LLM_LOCK:
        if LLM_JOB is not None and LLM_JOB.get("status") == "running":
            return dict(LLM_JOB)
        LLM_JOB = {
            "status": "running",
            "stage": "posts",
            "done": 0,
            "total": 0,
            "posts_done": 0,
            "documents_done": 0,
            "transcripts_done": 0,
            "tasks": 0,
            "failed": 0,
            "started_at": datetime.now(UTC).isoformat(),
            "finished_at": None,
            "error": None,
        }

    factory = _factory(request)
    cfg = settings

    def _run() -> None:
        global LLM_JOB
        try:
            from monitor.llm import Llm

            async def _run_all():
                llm_client = llm_factory() if llm_factory is not None else Llm(cfg)

                def _on_posts(done: int, total: int) -> None:
                    if LLM_JOB is not None:
                        LLM_JOB.update({"stage": "posts", "done": done, "total": total})

                p_stats = await analyze_posts(factory, cfg, llm=llm_client, progress=_on_posts)

                def _on_docs(done: int, total: int) -> None:
                    if LLM_JOB is not None:
                        LLM_JOB.update({"stage": "documents", "done": done, "total": total})

                if LLM_JOB is not None:
                    LLM_JOB.update({"stage": "documents", "done": 0, "total": 0})
                d_stats = await analyze_documents(factory, cfg, llm=llm_client, progress=_on_docs)

                def _on_pairs(done: int, total: int) -> None:
                    if LLM_JOB is not None:
                        LLM_JOB.update({"stage": "transcripts", "done": done, "total": total})

                if LLM_JOB is not None:
                    LLM_JOB.update({"stage": "transcripts", "done": 0, "total": 0})
                t_stats = await analyze_transcripts(factory, cfg, llm=llm_client, progress=_on_pairs)

                total_tasks = p_stats.tasks + d_stats.tasks + t_stats.tasks
                c_stats = None
                if total_tasks > 0 or p_stats.done + d_stats.done + t_stats.done > 0:
                    if LLM_JOB is not None:
                        LLM_JOB.update({"stage": "consolidate", "done": 0, "total": 1})
                    try:
                        c_stats = await consolidate_tasks(factory, cfg, llm=llm_client)
                    except Exception as exc:
                        import logging

                        logging.getLogger(__name__).warning("Ошибка консолидации задач: %s", exc)
                return p_stats, d_stats, t_stats, c_stats, total_tasks

            p_stats, d_stats, t_stats, c_stats, total_tasks = asyncio.run(_run_all())

            failed = p_stats.failed + d_stats.failed + t_stats.failed
            errors = (p_stats.errors + d_stats.errors + t_stats.errors)[:3]
            LLM_JOB = {
                **(LLM_JOB or {}),
                "status": "failed" if failed and (p_stats.done + d_stats.done + t_stats.done) == 0 else "done",
                "stage": "done",
                "posts_done": p_stats.done,
                "documents_done": d_stats.done,
                "transcripts_done": t_stats.done,
                "tasks": total_tasks,
                "merged_dropped": c_stats.merged_dropped if c_stats else 0,
                "assigned_courses": c_stats.assigned_courses if c_stats else 0,
                "dismissed": c_stats.dismissed if c_stats else 0,
                "failed": failed,
                "finished_at": datetime.now(UTC).isoformat(),
                "error": "; ".join(errors) if errors else None,
            }
        except Exception as exc:
            LLM_JOB = {
                **(LLM_JOB or {}),
                "status": "failed",
                "stage": "failed",
                "finished_at": datetime.now(UTC).isoformat(),
                "error": f"{type(exc).__name__}: {exc}"[:300],
            }

    threading.Thread(target=_run, daemon=True).start()
    return dict(LLM_JOB)


class LlmResetBody(BaseModel):
    force_all_llm: bool = False
    clear_cache: bool = True
    make_backup: bool = True


@router.post("/llm/reset", dependencies=STEWARD)
def llm_reset_now(
    body: LlmResetBody | None = None,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Безопасный сброс неподтверждённых результатов нейронки с автобэкапом SQLite."""
    global LLM_JOB
    from monitor.processing.reset import reset_llm_analysis

    with _LLM_LOCK:
        if LLM_JOB is not None and LLM_JOB.get("status") == "running":
            raise HTTPException(409, "Дождитесь окончания текущего прогона нейронки перед сбросом")
        LLM_JOB = None

    opts = body or LlmResetBody()
    stats = reset_llm_analysis(
        session,
        settings,
        force_all_llm=opts.force_all_llm,
        clear_cache=opts.clear_cache,
        make_backup=opts.make_backup,
    )
    session.commit()
    return stats.to_dict()


def _sync_in_background(request: Request, source_id: int) -> None:
    from monitor.sync import sync_one

    from monitor.config import get_settings as load

    settings, factory = load(), _factory(request)
    SYNCING[source_id] = {"status": "running", "started_at": datetime.now(UTC).isoformat()}

    def run():
        try:
            with factory() as session:
                report = asyncio.run(sync_one(session, settings, session.get(Source, source_id)))
            SYNCING[source_id] = {"status": "done" if report.status == "ok" and not report.error else "failed",
                                  "items": report.stats.items, "error": report.error or (None if report.status == "ok" else report.status)}
        except Exception as exc:
            SYNCING[source_id] = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:300]}
        autosync = getattr(request.app.state, "autosync", None)
        if autosync is not None:
            # Новые посты сразу дальше: ссылки (видео, страницы) и нейронка
            autosync.run_soon("links")
            autosync.run_soon("llm")

    threading.Thread(target=run, daemon=True).start()


@router.post("/sources/{source_id}/sync", dependencies=STEWARD)
def source_sync(source_id: int, request: Request, session: Session = Depends(get_session),
                user: User = Depends(current_user)) -> dict:
    source = _own(session, user, source_id)
    if source.type not in TYPES or source.type == "telegram" and not _live_telegram(request):
        raise HTTPException(400, "Этот источник обновляется загрузкой экспорта")
    if SYNCING.get(source_id, {}).get("status") != "running":
        _sync_in_background(request, source_id)
    return SYNCING[source_id]


def _live_telegram(request: Request) -> bool:
    from monitor.config import get_settings as load

    s = load()
    return bool(s.tg_api_id and s.tg_session_path.with_suffix(".session").exists())


@router.post("/sources/{source_id}/telegram-export", dependencies=STEWARD)
async def telegram_export(source_id: int, request: Request, files: list[UploadFile] = File(...),
                          session: Session = Depends(get_session), user: User = Depends(current_user),
                          settings: Settings = Depends(get_settings)) -> dict:
    """Экспорт Telegram Desktop: папка целиком (файлы с путями), zip или один result.json."""
    from monitor.connectors.telegram_export import import_into, load_export, load_export_files

    source = _own(session, user, source_id)
    if source.type != "telegram":
        raise HTTPException(400, "Экспорт Telegram загружается только в чат Telegram")
    # Каждая загрузка в свою папку: старый экспорт не подмешивается к новому
    root = settings.data_dir / "imports" / "telegram" / f"{source.id}-{datetime.now(UTC):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:6]}"
    root.mkdir(parents=True, exist_ok=True)
    for f in files:
        target = root / _safe_rel(f.filename or "file")
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as out:
            shutil.copyfileobj(f.file, out)
        if target.suffix.lower() == ".zip":
            _unzip(target, root)
    found = sorted(root.rglob("result.json"), key=lambda p: len(p.parts))
    if not found:
        raise HTTPException(400, "В загрузке нет result.json: выберите папку экспорта Telegram Desktop (формат JSON)")
    chat = load_export(found[0])
    try:
        stats = import_into(session, source, chat)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    files_stats = await load_export_files(session, settings, source, chat.root)
    session.commit()
    autosync = getattr(request.app.state, "autosync", None)
    if autosync is not None:
        autosync.run_soon("links")
        autosync.run_soon("llm")
    return {"chat": chat.name, "messages": len(chat.items), "new": stats.items, "links": stats.links,
            "files": files_stats.statuses}


def _safe_rel(name: str) -> Path:
    """Путь файла из загрузки без выхода за папку: «../» и диски отбрасываются."""
    parts = [p for p in PurePosixPath(name.replace("\\", "/")).parts if p not in ("", ".", "..", "/") and ":" not in p]
    return Path(*parts) if parts else Path("file")


def _unzip(path: Path, root: Path) -> None:
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            target = root / _safe_rel(info.filename)
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)
    path.unlink()


# --- доступы ---


@router.get("/access")
def access_status(session: Session = Depends(get_session), settings: Settings = Depends(get_settings),
                  v: Viewer = Depends(viewer)) -> list[dict]:
    """Доступы видит только ответственный: входы и ключи — его, участникам с ними делать нечего."""
    return access.status(session, settings) if v.steward else []


class TokenBody(BaseModel):
    token: str


@router.put("/access/vk", dependencies=STEWARD)
def access_vk(body: TokenBody, request: Request, session: Session = Depends(get_session),
              settings: Settings = Depends(get_settings)) -> dict:
    if not body.token.strip():
        raise HTTPException(400, "Пустой ключ")
    try:
        access.save_vk_token(session, settings, body.token)
    except (SecretsError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    session.commit()
    autosync = getattr(request.app.state, "autosync", None)
    if autosync is not None:
        autosync.run_soon("sources")
    return {"ok": True}


class AppBody(BaseModel):
    app_id: str
    redirect_uri: str | None = None


@router.put("/access/vk_user/app", dependencies=STEWARD)
def access_vk_app(body: AppBody, session: Session = Depends(get_session), settings: Settings = Depends(get_settings)) -> dict:
    """ID приложения ВК для «Войти через ВК»."""
    from monitor.connectors.vk_auth import save_app

    try:
        save_app(session, settings, body.app_id, body.redirect_uri)
    except (SecretsError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    session.commit()
    return {"ok": True}


@router.post("/access/{kind}/login", dependencies=STEWARD)
def access_login(kind: str, request: Request, settings: Settings = Depends(get_settings)) -> dict:
    from monitor.sessions import get_provider

    provider = get_provider(kind)
    if provider is None or provider.method not in ("browser", "vk_login"):
        raise HTTPException(400, "С сайта так не войти")
    autosync = getattr(request.app.state, "autosync", None)

    def done(k: str) -> None:
        if autosync is not None and provider.sync_job:
            autosync.run_soon(provider.sync_job)

    try:
        state = access.start_login(kind, settings, _factory(request), on_done=done)
    except (SecretsError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"status": state.status, "error": state.error}


@router.post("/access/{kind}/reset", dependencies=STEWARD)
def access_reset(kind: str) -> dict:
    """Сбросить зависший статус окна входа, чтобы можно было запустить вход заново."""
    st = access.LOGINS.state(kind)
    st.status, st.error = "idle", None
    return {"status": "idle", "error": None}


@router.get("/access/vk_user/start", dependencies=STEWARD)
def access_vk_user_start(
    request: Request,
    app_id: str | None = None,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    """Вход ВК прямо в текущем браузере пользователя: через PUBLIC_URL (HTTPS) или https://localhost."""
    from monitor.connectors.vk_auth import DEFAULT_REDIRECT, app_settings, begin_web_login, save_app

    if app_id:
        try:
            save_app(session, settings, app_id)
            session.commit()
        except (SecretsError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
    app = app_settings(session, settings)
    if not app.get("app_id"):
        raise HTTPException(400, "Сначала впишите ID приложения ВК")
    if settings.public_url and settings.public_url.startswith("https://"):
        redirect_uri = f"{settings.public_url.rstrip('/')}/api/access/vk_user/callback"
    else:
        # VK ID принимает только https:// в доверенных Redirect URL
        saved_redir = app.get("redirect_uri") or ""
        redirect_uri = saved_redir if saved_redir.startswith("https://") else DEFAULT_REDIRECT
    return RedirectResponse(begin_web_login(app["app_id"], redirect_uri), status_code=302)


class VkFinishBody(BaseModel):
    url: str


@router.post("/access/vk_user/finish", dependencies=STEWARD)
async def access_vk_user_finish(
    body: VkFinishBody,
    request: Request,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Завершить вход ВК из текущего браузера, вставив итоговый URL https://localhost/?code=..."""
    from monitor.connectors.vk_auth import VkAuthError, finish_pasted_url

    try:
        info = await finish_pasted_url(session, settings, body.url)
    except (VkAuthError, SecretsError) as exc:
        raise HTTPException(400, str(exc)) from exc
    autosync = getattr(request.app.state, "autosync", None)
    if autosync is not None:
        autosync.run_soon("sources")
    return {"ok": True, **info}


@router.get("/access/vk_user/callback")
async def access_vk_user_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    device_id: str = "",
    error: str | None = None,
    error_description: str | None = None,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    """Возврат браузера от id.vk.com после подтверждения доступа: сохраняем токен и возвращаемся на /sources."""
    from urllib.parse import quote

    from monitor.connectors.vk_auth import VkAuthError, finish_web_login

    try:
        await finish_web_login(
            session,
            settings,
            code=code,
            state=state,
            device_id=device_id,
            error=error,
            error_description=error_description,
        )
    except (VkAuthError, SecretsError) as exc:
        return RedirectResponse(f"/sources?vk_error={quote(str(exc)[:250])}", status_code=302)
    autosync = getattr(request.app.state, "autosync", None)
    if autosync is not None:
        autosync.run_soon("sources")
    return RedirectResponse("/sources?vk=ok", status_code=302)


class CookiesBody(BaseModel):
    cookies: str


@router.put("/access/lk", dependencies=STEWARD)
def access_lk_manual(
    body: CookiesBody,
    request: Request,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Запасной вход в ЛК УрФУ прямо из текущего браузера: вставить Cookie или keycloakAccessToken."""
    from monitor.lk.client import COOKIES_KIND, LK_URL, parse_manual_cookies
    from monitor.models import Source
    from monitor.secrets import check_key, put_secret
    from monitor.sources_config import ensure_owner

    try:
        check_key(settings)
        cookies_json = parse_manual_cookies(body.cookies)
    except (SecretsError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    put_secret(session, settings, ensure_owner(session, settings.owner_tg_id).id, COOKIES_KIND, LK_URL, cookies_json)
    for s in session.scalars(select(Source).where(Source.type == "lk", Source.last_status == "auth_expired")):
        s.last_status = None
    session.commit()
    autosync = getattr(request.app.state, "autosync", None)
    if autosync is not None:
        autosync.run_soon("schedule")
    return {"ok": True}
