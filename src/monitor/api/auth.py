"""Вход через VK ID, профиль, группа: участники, приглашения, очередь предложенных правок."""

import time
from collections import defaultdict, deque
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor import auth
from monitor.api.deps import Viewer, get_session, logged_in, require_steward, settings, viewer
from monitor.config import Settings
from monitor.models import Blob, ChangeRequest, Invite, Membership, User
from monitor.storage import BlobStore

router = APIRouter()

# Не больше 20 начатых входов за 10 минут с одного адреса
_ATTEMPTS: dict[str, deque] = defaultdict(deque)
LIMIT, WINDOW = 20, 600


def _https(cfg: Settings) -> bool:
    # Кука входа только по HTTPS (туннель даёт HTTPS); http — только для проверки на этом ПК
    return (cfg.public_url or "").startswith("https://")


def _client(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    return forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else "?")


def _rate_limit(request: Request) -> None:
    q = _ATTEMPTS[_client(request)]
    now = time.monotonic()
    while q and now - q[0] > WINDOW:
        q.popleft()
    if len(q) >= LIMIT:
        raise HTTPException(429, "Слишком много попыток входа, подождите несколько минут")
    q.append(now)


def _app_id(session: Session, cfg: Settings) -> str:
    from monitor.connectors.vk_auth import app_settings

    owner = auth.owner(session)
    app = app_settings(session, cfg) if owner else {}
    if not app.get("app_id"):
        raise HTTPException(503, "Вход не настроен: ответственный должен указать ID приложения ВК в «Доступах»")
    return app["app_id"]


@router.get("/auth/vk/login")
def vk_login(request: Request, next: str = "/", session: Session = Depends(get_session),
             cfg: Settings = Depends(settings)):
    if not auth.public(cfg):
        return RedirectResponse("/")
    _rate_limit(request)
    url, cookie = auth.start_login(cfg, _app_id(session, cfg), next)
    resp = RedirectResponse(url)
    resp.set_cookie(auth.LOGIN_COOKIE, cookie, max_age=900, httponly=True, secure=_https(cfg), samesite="lax")
    return resp


@router.get(auth.CALLBACK)
async def vk_callback(request: Request, code: str = "", state: str = "", device_id: str = "",
                      session: Session = Depends(get_session), cfg: Settings = Depends(settings)):
    _rate_limit(request)
    try:
        profile, next_path = await auth.finish_login(cfg, _app_id(session, cfg), request.cookies.get(auth.LOGIN_COOKIE),
                                                     code, state, device_id)
    except auth.AuthError as exc:
        return RedirectResponse(f"/login?error={str(exc)[:200]}")
    user = auth.upsert_user(session, profile)
    session.commit()
    resp = RedirectResponse(next_path)
    resp.delete_cookie(auth.LOGIN_COOKIE)
    resp.set_cookie(auth.SESSION_COOKIE, auth.session_token(cfg, user), max_age=cfg.session_days * 86400,
                    httponly=True, secure=_https(cfg), samesite="lax")
    return resp


@router.post("/api/auth/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(auth.SESSION_COOKIE)
    return resp


def user_dict(u: User) -> dict:
    photo = f"/api/users/{u.id}/photo" if u.photo_blob_id else u.photo_url
    return {"id": u.id, "name": u.name or "Без имени", "photo": photo}


@router.get("/api/me")
def me(request: Request, session: Session = Depends(get_session), cfg: Settings = Depends(settings)) -> dict:
    """Кто вошёл и в какой группе. Без входа — 401 с адресом входа."""
    try:
        user = logged_in(request, session, cfg)
    except HTTPException:
        return {"user": None, "public": True, "login": "/auth/vk/login"}
    m = auth.membership(session, user) if auth.public(cfg) else None
    if not auth.public(cfg):
        group = auth.ensure_group(session, user)
        session.commit()
        return {"user": user_dict(user), "public": False, "group": {"id": group.id, "name": group.name}, "role": "steward"}
    group = auth.group_of(session, user)
    return {"user": user_dict(user), "public": True, "role": m.role if m else None,
            "group": {"id": group.id, "name": group.name} if group else None}


class ProfileEdit(BaseModel):
    name: str


@router.patch("/api/me")
def edit_me(body: ProfileEdit, user: User = Depends(logged_in), session: Session = Depends(get_session)) -> dict:
    name = body.name.strip()
    if not name or len(name) > 100:
        raise HTTPException(400, "Имя: от 1 до 100 символов")
    user = session.get(User, user.id)
    user.name, user.profile_edited = name, True
    session.commit()
    return user_dict(user)


@router.post("/api/me/photo")
def edit_photo(file: UploadFile = File(...), user: User = Depends(logged_in), session: Session = Depends(get_session),
               cfg: Settings = Depends(settings)) -> dict:
    if not (file.content_type or "").startswith("image/"):
        raise HTTPException(400, "Нужна картинка")
    data = file.file.read(5 * 1024 * 1024 + 1)
    if len(data) > 5 * 1024 * 1024:
        raise HTTPException(400, "Картинка больше 5 МБ")
    store = BlobStore(cfg.blobs_dir)
    sha, path = store.put_bytes(data)
    blob = session.scalar(select(Blob).where(Blob.sha256 == sha))
    if blob is None:
        blob = Blob(sha256=sha, size=len(data), mime=file.content_type, storage_path=str(path))
        session.add(blob)
        session.flush()
    user = session.get(User, user.id)
    user.photo_blob_id, user.profile_edited = blob.id, True
    session.commit()
    return user_dict(user)


@router.get("/api/users/{user_id}/photo")
def user_photo(user_id: int, session: Session = Depends(get_session), v: Viewer = Depends(viewer),
               cfg: Settings = Depends(settings)):
    u = session.get(User, user_id)
    if u is None or u.photo_blob_id is None or not _same_group(session, v, u):
        raise HTTPException(404, "Фото нет")
    blob = session.get(Blob, u.photo_blob_id)
    return FileResponse(BlobStore(cfg.blobs_dir).path_for(blob.sha256), media_type=blob.mime or "image/jpeg")


def _same_group(session: Session, v: Viewer, u: User) -> bool:
    return session.scalar(select(Membership.id).where(Membership.group_id == v.group.id, Membership.user_id == u.id)) is not None


# --- группа ---


@router.post("/api/join/{code}")
def join(code: str, user: User = Depends(logged_in), session: Session = Depends(get_session)) -> dict:
    try:
        m = auth.join(session, user, code)
    except auth.AuthError as exc:
        raise HTTPException(400, str(exc)) from exc
    session.commit()
    return {"group_id": m.group_id, "role": m.role}


@router.get("/api/group")
def group_info(request: Request, v: Viewer = Depends(viewer), session: Session = Depends(get_session),
               cfg: Settings = Depends(settings)) -> dict:
    members = session.execute(select(Membership, User).join(User, User.id == Membership.user_id)
                              .where(Membership.group_id == v.group.id).order_by(Membership.id)).all()
    out = {"id": v.group.id, "name": v.group.name, "role": v.role, "me": v.user.id,
           "members": [{**user_dict(u), "role": m.role, "joined_at": m.joined_at} for m, u in members],
           "public": auth.public(cfg)}
    if v.steward:
        base = (cfg.public_url or str(request.base_url)).rstrip("/")
        out["invites"] = [{"code": i.code, "url": f"{base}/join/{i.code}", "role": i.role, "expires_at": i.expires_at,
                           "uses": i.uses, "max_uses": i.max_uses}
                          for i in session.scalars(select(Invite).where(Invite.group_id == v.group.id,
                                                                        Invite.revoked.is_(False)).order_by(Invite.id.desc()))]
        from monitor.api.changes import request_dict

        out["requests"] = [request_dict(session, r) for r in session.scalars(
            select(ChangeRequest).where(ChangeRequest.group_id == v.group.id, ChangeRequest.status == "open")
            .order_by(ChangeRequest.id))]
    return out


class GroupEdit(BaseModel):
    name: str


@router.patch("/api/group")
def group_edit(body: GroupEdit, v: Viewer = Depends(require_steward), session: Session = Depends(get_session)) -> dict:
    group = session.merge(v.group)
    group.name = body.name.strip()[:255] or group.name
    session.commit()
    return {"ok": True}


class InviteBody(BaseModel):
    role: str = "student"
    days: int = 14


@router.post("/api/group/invites")
def invite_create(body: InviteBody, v: Viewer = Depends(require_steward), session: Session = Depends(get_session)) -> dict:
    try:
        invite = auth.create_invite(session, session.merge(v.group), v.user, body.role, max(1, min(body.days, 90)))
    except auth.AuthError as exc:
        raise HTTPException(400, str(exc)) from exc
    session.commit()
    return {"code": invite.code}


@router.delete("/api/group/invites/{code}")
def invite_revoke(code: str, v: Viewer = Depends(require_steward), session: Session = Depends(get_session)) -> dict:
    invite = session.scalar(select(Invite).where(Invite.code == code, Invite.group_id == v.group.id))
    if invite is None:
        raise HTTPException(404, "Приглашения нет")
    invite.revoked = True
    session.commit()
    return {"ok": True}


class RoleBody(BaseModel):
    role: str


@router.patch("/api/group/members/{user_id}")
def member_role(user_id: int, body: RoleBody, v: Viewer = Depends(require_steward),
                session: Session = Depends(get_session)) -> dict:
    if body.role not in ("steward", "student"):
        raise HTTPException(400, "Неизвестная роль")
    m = session.scalar(select(Membership).where(Membership.group_id == v.group.id, Membership.user_id == user_id))
    if m is None:
        raise HTTPException(404, "Нет такого участника")
    if user_id == v.group.owner_id and body.role != "steward":
        raise HTTPException(400, "Владелец данных группы остаётся ответственным")
    m.role = body.role
    session.commit()
    return {"ok": True}


@router.delete("/api/group/members/{user_id}")
def member_remove(user_id: int, v: Viewer = Depends(require_steward), session: Session = Depends(get_session)) -> dict:
    if user_id == v.group.owner_id:
        raise HTTPException(400, "Владельца данных группы удалить нельзя")
    m = session.scalar(select(Membership).where(Membership.group_id == v.group.id, Membership.user_id == user_id))
    if m is None:
        raise HTTPException(404, "Нет такого участника")
    session.delete(m)
    session.commit()
    return {"ok": True, "at": datetime.now(UTC).isoformat()}
