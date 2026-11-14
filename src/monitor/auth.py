"""Вход на сайт через VK ID и сессии (этап 12).

- Сайт без PUBLIC_URL — только этот ПК, входа нет: пользователь — владелец базы, как раньше.
- С PUBLIC_URL (туннель) вход обязателен: VK ID (OAuth 2.1 + PKCE, только имя и фото), дальше подписанная
  httpOnly-кука. Через туннель запросы приходят с localhost, поэтому локальность доверием не считается.
- Группа: общие данные хранятся под владельцем данных группы (Group.owner_id), участник читает их и
  правит у себя; ответственный (steward) правит для всех и подключает источники.
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.config import Settings
from monitor.models import Group, Invite, Membership, User

SESSION_COOKIE = "monitor_session"
LOGIN_COOKIE = "monitor_login"  # на время входа: state, verifier PKCE, куда вернуться
USER_INFO = "https://id.vk.com/oauth2/user_info"
CALLBACK = "/auth/vk/callback"


class AuthError(Exception):
    pass


def public(settings: Settings) -> bool:
    return bool(settings.public_url)


def _secret(settings: Settings) -> bytes:
    key = settings.session_secret or settings.secret_key
    if not key:
        raise AuthError("Нет ключа подписи: задайте SESSION_SECRET или SECRET_KEY в .env")
    return key.encode()


def sign(settings: Settings, payload: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).rstrip(b"=")
    mac = hmac.new(_secret(settings), body, hashlib.sha256).digest()
    return (body + b"." + base64.urlsafe_b64encode(mac).rstrip(b"=")).decode()


def unsign(settings: Settings, token: str | None) -> dict | None:
    """Содержимое подписанной куки или None (подделка, истекла, мусор)."""
    if not token or "." not in token:
        return None
    body, mac = token.rsplit(".", 1)
    try:
        expected = base64.urlsafe_b64encode(hmac.new(_secret(settings), body.encode(), hashlib.sha256).digest()).rstrip(b"=")
        if not hmac.compare_digest(expected.decode(), mac):
            return None
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, AuthError):
        return None
    if data.get("exp", 0) < time.time():
        return None
    return data


def session_token(settings: Settings, user: User) -> str:
    return sign(settings, {"uid": user.id, "exp": int(time.time() + settings.session_days * 86400)})


def redirect_uri(settings: Settings) -> str:
    return settings.public_url.rstrip("/") + CALLBACK


def start_login(settings: Settings, app_id: str, next_path: str = "/") -> tuple[str, str]:
    """(адрес VK ID, кука входа). Кука хранит verifier PKCE и state, чтобы проверить возврат."""
    from monitor.connectors.vk_auth import pkce

    verifier, challenge = pkce()
    state = secrets.token_urlsafe(24)
    url = "https://id.vk.com/authorize?" + urlencode({
        "response_type": "code", "client_id": app_id, "redirect_uri": redirect_uri(settings),
        "scope": "vkid.personal_info", "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
    })
    cookie = sign(settings, {"state": state, "verifier": verifier, "next": _safe_next(next_path),
                             "exp": int(time.time() + 900)})
    return url, cookie


def _safe_next(path: str | None) -> str:
    # Только свой путь: «//evil.com» и полные адреса не принимаем
    return path if path and path.startswith("/") and not path.startswith("//") else "/"


@dataclass
class VkProfile:
    vk_id: int
    name: str | None
    photo: str | None


async def finish_login(settings: Settings, app_id: str, login_cookie: str | None, code: str, state: str,
                       device_id: str, http: httpx.AsyncClient | None = None) -> tuple[VkProfile, str]:
    """Обмен кода на ключ и профиль ВК. Возвращает (профиль, куда вернуться)."""
    login = unsign(settings, login_cookie)
    if not login or not hmac.compare_digest(login.get("state", "").encode(), (state or "").encode()):
        raise AuthError("Вход устарел или начат в другом окне: начните заново")
    own = http is None
    http = http or httpx.AsyncClient(timeout=30)
    try:
        resp = await http.post("https://id.vk.com/oauth2/auth", data={
            "grant_type": "authorization_code", "code": code, "code_verifier": login["verifier"], "client_id": app_id,
            "device_id": device_id, "redirect_uri": redirect_uri(settings), "state": state,
        })
        token = resp.json()
        if "access_token" not in token:
            raise AuthError(f"ВК не выдал вход: {token.get('error_description') or token.get('error') or resp.status_code}")
        info = (await http.post(USER_INFO, data={"client_id": app_id, "access_token": token["access_token"]})).json()
    except (httpx.HTTPError, ValueError) as exc:
        raise AuthError(f"ВК не ответил: {type(exc).__name__}") from exc
    finally:
        if own:
            await http.aclose()
    user = info.get("user") or {}
    vk_id = user.get("user_id") or token.get("user_id")
    if not vk_id:
        raise AuthError("ВК не сообщил, кто вошёл")
    name = " ".join(p for p in (user.get("first_name"), user.get("last_name")) if p) or None
    return VkProfile(int(vk_id), name, user.get("avatar")), login.get("next") or "/"


def upsert_user(session: Session, profile: VkProfile) -> User:
    """Пользователь по vk_id. Имя и фото из ВК только пока человек не поменял их на сайте."""
    user = session.scalar(select(User).where(User.vk_id == profile.vk_id))
    if user is None:
        user = User(vk_id=profile.vk_id, role="student", settings_json={})
        session.add(user)
    if not user.profile_edited:
        user.name = profile.name or user.name
        user.photo_url = profile.photo or user.photo_url
    user.last_login_at = datetime.now(UTC)
    session.flush()
    return user


# --- группа ---


def owner(session: Session) -> User | None:
    return session.scalar(select(User).order_by(User.id))


def membership(session: Session, user: User) -> Membership | None:
    return session.scalar(select(Membership).where(Membership.user_id == user.id).order_by(Membership.id))


def group_of(session: Session, user: User) -> Group | None:
    m = membership(session, user)
    return session.get(Group, m.group_id) if m else None


def ensure_group(session: Session, steward: User) -> Group:
    """Группа владельца базы: создаётся при первом обращении, он в ней ответственный."""
    m = membership(session, steward)
    if m is not None:
        return session.get(Group, m.group_id)
    group = Group(name="Моя группа", owner_id=steward.id)
    session.add(group)
    session.flush()
    session.add(Membership(group_id=group.id, user_id=steward.id, role="steward"))
    session.flush()
    return group


def create_invite(session: Session, group: Group, by: User, role: str = "student", days: int = 14,
                  max_uses: int = 50) -> Invite:
    if role not in ("student", "steward"):
        raise AuthError("Неизвестная роль")
    invite = Invite(code=secrets.token_urlsafe(12), group_id=group.id, role=role, created_by=by.id,
                    expires_at=datetime.now(UTC) + timedelta(days=days), max_uses=max_uses)
    session.add(invite)
    session.flush()
    return invite


def join(session: Session, user: User, code: str) -> Membership:
    invite = session.scalar(select(Invite).where(Invite.code == code))
    if invite is None or invite.revoked:
        raise AuthError("Приглашение не найдено или отозвано")
    expires = invite.expires_at.replace(tzinfo=UTC) if invite.expires_at.tzinfo is None else invite.expires_at
    if expires < datetime.now(UTC):
        raise AuthError("Приглашение просрочено: попросите у старосты новое")
    existing = session.scalar(select(Membership).where(Membership.group_id == invite.group_id,
                                                       Membership.user_id == user.id))
    if existing is not None:
        return existing  # повторный переход по ссылке ничего не ломает
    if invite.uses >= invite.max_uses:
        raise AuthError("Приглашение уже использовано максимальное число раз")
    other = membership(session, user)
    if other is not None:
        raise AuthError("Вы уже в другой группе")
    invite.uses += 1
    m = Membership(group_id=invite.group_id, user_id=user.id, role=invite.role)
    session.add(m)
    session.flush()
    return m
