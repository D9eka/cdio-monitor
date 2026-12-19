"""Сайт: API и собранный фронтенд из web/dist одним сервером.

Сервер всегда слушает 127.0.0.1 (см. HOST). Без PUBLIC_URL сайт только для этого компьютера и без входа.
С PUBLIC_URL наружу его выпускает туннель (Tailscale Funnel), и тогда всё API — только после входа через VK ID
и только участникам группы; изменения принимаются только со своего адреса (проверка Origin против CSRF).

Пока сервер работает, источники обновляются сами (scheduler.AutoSync), если это не выключено в .env.
"""

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import OperationalError

from monitor import auth
from monitor.api import auth as auth_api
from monitor.api import changes, chat, documents, exam, files, knowledge, origin, posts, recordings, routes, sources, sync, tasks

# Жёстко, не настройкой: без входа сайт не должен быть доступен из сети
HOST = "127.0.0.1"
WEB_DIST = Path(__file__).resolve().parents[3] / "web" / "dist"


@asynccontextmanager
async def lifespan(app: FastAPI):
    from monitor.config import get_settings
    from monitor.db import make_session_factory
    from monitor.scheduler import AutoSync

    settings = get_settings()
    autosync = None
    if settings.auto_sync_minutes > 0:
        autosync = AutoSync(settings, make_session_factory())
        autosync.start()
    app.state.autosync = autosync
    yield
    if autosync is not None:
        autosync.shutdown()


app = FastAPI(title="Монитор", lifespan=lifespan)


@app.exception_handler(OperationalError)
def database_busy(request, exc: OperationalError):
    # Автообновление пишет в SQLite: если запись затянулась дольше ожидания, говорим это, а не «Internal Server Error»
    if "locked" in str(exc).lower():
        return JSONResponse({"detail": "База занята автообновлением. Повторите через минуту"}, status_code=503)
    raise exc
# Без входа доступно только это: вход, «кто я» (отвечает «не вошли»), вступление по приглашению после входа
OPEN_API = ("/api/me", "/api/auth/")
NO_GROUP_API = ("/api/me", "/api/join/", "/api/auth/")


def _origin_tuple(url: str) -> tuple[str, str, int | None] | None:
    from urllib.parse import urlsplit

    if not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if not parts.scheme or not parts.hostname:
        return None
    port = parts.port
    if port is None:
        port = 443 if parts.scheme.lower() == "https" else 80 if parts.scheme.lower() == "http" else None
    return parts.scheme.lower(), parts.hostname.lower(), port


_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testserver", "test"})


@app.middleware("http")
async def guard(request: Request, call_next):
    """Режим с доступом из интернета: вход и группа обязательны для всего API, изменения — только со своего адреса.
    В локальном режиме защищаем API от DNS-rebinding и межсайтовых CSRF-запросов."""
    from monitor.api import deps

    # Через те же зависимости, что у API: тесты подменяют настройки и базу в одном месте
    overrides = request.app.dependency_overrides
    cfg = overrides.get(deps.settings, deps.settings)()
    path = request.url.path
    if not auth.public(cfg):
        if path.startswith("/api/"):
            raw_host = (request.headers.get("host") or "").split(":", 1)[0].strip("[]").lower()
            if raw_host and raw_host not in _LOCAL_HOSTS:
                return JSONResponse({"detail": "Недопустимый Host в локальном режиме"}, status_code=403)
            if request.method not in ("GET", "HEAD", "OPTIONS"):
                origin = request.headers.get("origin") or ""
                if origin:
                    orig = _origin_tuple(origin)
                    if orig is None or orig[1] not in _LOCAL_HOSTS:
                        return JSONResponse({"detail": "Запрос не с локального сайта Монитора"}, status_code=403)
        return await call_next(request)
    if not path.startswith("/api/"):
        return await call_next(request)
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin") or request.headers.get("referer") or ""
        expected = _origin_tuple(cfg.public_url)
        actual = _origin_tuple(origin)
        if expected is None or actual != expected:
            return JSONResponse({"detail": "Запрос не с сайта Монитора"}, status_code=403)
    if path.startswith(OPEN_API):
        return await call_next(request)
    data = auth.unsign(cfg, request.cookies.get(auth.SESSION_COOKIE))
    if not data:
        return JSONResponse({"detail": "Нужно войти"}, status_code=401)
    if not path.startswith(NO_GROUP_API):
        from sqlalchemy import select

        from monitor.models import Membership

        sessions = overrides.get(deps.get_session, deps.get_session)()
        session = next(sessions)
        try:
            member = session.scalar(select(Membership.id).where(Membership.user_id == data["uid"]).limit(1))
        finally:
            sessions.close()
        if member is None:
            return JSONResponse({"detail": "no_group"}, status_code=403)
    return await call_next(request)


app.include_router(auth_api.router)
app.include_router(changes.router)
app.include_router(routes.router)
app.include_router(recordings.router)
app.include_router(files.router)
app.include_router(sync.router)
app.include_router(documents.router)
app.include_router(origin.router)
app.include_router(posts.router)
app.include_router(tasks.router)
app.include_router(sources.router)
app.include_router(chat.router)
app.include_router(knowledge.router)
app.include_router(exam.router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


if (WEB_DIST / "assets").exists():
    app.mount("/assets", StaticFiles(directory=WEB_DIST / "assets"), name="assets")


@app.get("/{path:path}", include_in_schema=False)
def spa(path: str):
    """Все адреса, кроме /api, отдают приложение: маршруты разбирает React Router."""
    if path.startswith("api/"):
        return JSONResponse({"detail": "Нет такого адреса API"}, status_code=404)
    base = WEB_DIST.resolve()
    target = (WEB_DIST / path).resolve()
    if path and target.is_relative_to(base) and target.is_file():
        return FileResponse(target)
    index = WEB_DIST / "index.html"
    if not index.exists():
        return JSONResponse({"detail": "Фронтенд не собран: cd web && npm install && npm run build"}, status_code=503)
    # Без кэша: после пересборки страница должна сразу взять новые assets (их имена меняются при каждой сборке)
    return FileResponse(index, headers={"Cache-Control": "no-cache"})
