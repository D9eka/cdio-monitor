"""Автообновление на сайте: что и когда обновлялось, кнопка «Обновить сейчас»."""

from fastapi import APIRouter, HTTPException, Request

router = APIRouter(prefix="/api")


@router.get("/sync")
def sync_status(request: Request) -> dict:
    autosync = getattr(request.app.state, "autosync", None)
    if autosync is None:
        return {"enabled": False, "jobs": []}
    return {"enabled": True, "jobs": autosync.status()}


@router.post("/sync")
def sync_now(request: Request) -> dict:
    autosync = getattr(request.app.state, "autosync", None)
    if autosync is None:
        raise HTTPException(409, "Автообновление выключено (AUTO_SYNC_MINUTES=0)")
    autosync.run_all_now()
    return {"ok": True}
