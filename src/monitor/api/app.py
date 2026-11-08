"""Сайт: API и собранный фронтенд из web/dist одним сервером.

Только для этого компьютера: сервер слушает 127.0.0.1 (см. HOST), входа пока нет.
Вход через Telegram и доступ снаружи появятся в сайте v1.
"""

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from monitor.api import files, routes

# Жёстко, не настройкой: без входа сайт не должен быть доступен из сети
HOST = "127.0.0.1"
WEB_DIST = Path(__file__).resolve().parents[3] / "web" / "dist"

app = FastAPI(title="Монитор")
app.include_router(routes.router)
app.include_router(files.router)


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
    return FileResponse(index)
