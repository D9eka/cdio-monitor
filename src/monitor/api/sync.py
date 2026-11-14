"""Автообновление на сайте: что и когда обновлялось, кнопка «Обновить сейчас»."""

from fastapi import APIRouter, Depends, HTTPException, Request

from monitor.api.deps import require_steward

router = APIRouter(prefix="/api")
STEWARD = [Depends(require_steward)]


@router.get("/sync")
def sync_status(request: Request) -> dict:
    autosync = getattr(request.app.state, "autosync", None)
    if autosync is None:
        return {"enabled": False, "jobs": []}
    return {"enabled": True, "jobs": autosync.status()}


@router.post("/sync", dependencies=STEWARD)
def sync_now(request: Request) -> dict:
    autosync = getattr(request.app.state, "autosync", None)
    if autosync is None:
        raise HTTPException(409, "Автообновление выключено (AUTO_SYNC_MINUTES=0)")
    autosync.run_all_now()
    return {"ok": True}
