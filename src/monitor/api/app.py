"""Сайт: API и собранный фронтенд из web/dist одним сервером.

Только для этого компьютера: сервер слушает 127.0.0.1 (см. HOST), входа пока нет.
Вход через Telegram и доступ снаружи появятся в сайте v1.

Пока сервер работает, источники обновляются сами (scheduler.AutoSync), если это не выключено в .env.
"""

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import OperationalError

from monitor.api import documents, files, origin, posts, routes, sources, sync, tasks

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
app.include_router(routes.router)
app.include_router(files.router)
app.include_router(sync.router)
app.include_router(documents.router)
app.include_router(origin.router)
app.include_router(posts.router)
app.include_router(tasks.router)
app.include_router(sources.router)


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
    target = WEB_DIST / path
    if path and target.is_file():
        return FileResponse(target)
    index = WEB_DIST / "index.html"
    if not index.exists():
        return JSONResponse({"detail": "Фронтенд не собран: cd web && npm install && npm run build"}, status_code=503)
    # Без кэша: после пересборки страница должна сразу взять новые assets (их имена меняются при каждой сборке)
    return FileResponse(index, headers={"Cache-Control": "no-cache"})
