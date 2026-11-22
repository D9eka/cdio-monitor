"""Вход через VK ID в своё приложение ВК: ключ пользователя, чтобы читать стену групп.

Построен на универсальном OAuthRefreshStore (src/monitor/sessions/oauth.py):
- потокобезопасное обновление одноразового refresh_token (double-checked locking);
- разделение временных сетевых сбоев (TransientAuthError) и реального отзыва токена;
- превентивное продление через фоновый keepalive и безопасная проверка scope без сетевых запросов.
"""

import asyncio
import base64
import hashlib
import json
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from sqlalchemy.orm import Session, sessionmaker

from monitor.config import Settings
from monitor.secrets import get_secret, put_secret
from monitor.sessions.base import AuthRevokedError, TransientAuthError
from monitor.sessions.oauth import OAuthRefreshStore
from monitor.sources_config import ensure_owner

AUTHORIZE = "https://id.vk.com/authorize"
TOKEN_URL = "https://id.vk.com/oauth2/auth"
SCOPE = "wall video groups"
KIND = "vk"
USER = "user_token"
APP = "app"
DEFAULT_REDIRECT = "https://localhost"


class VkAuthError(Exception):
    pass


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def authorize_url(app_id: str, redirect_uri: str, challenge: str, state: str) -> str:
    return AUTHORIZE + "?" + urlencode({
        "response_type": "code", "client_id": app_id, "redirect_uri": redirect_uri, "scope": SCOPE,
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
    })


def app_settings(session: Session, settings: Settings) -> dict:
    """ID приложения и доверенный адрес: не секрет, но хранятся рядом с ключом."""
    raw = _get(session, settings, APP)
    return json.loads(raw) if raw else {}


def save_app(session: Session, settings: Settings, app_id: str, redirect_uri: str | None = None) -> None:
    app_id = app_id.strip()
    if not app_id.isdigit():
        raise ValueError("ID приложения — число со страницы приложения ВК")
    _put(session, settings, APP, json.dumps({"app_id": app_id, "redirect_uri": (redirect_uri or DEFAULT_REDIRECT).strip()}))


def _get(session: Session, settings: Settings, name: str) -> str | None:
    return get_secret(session, settings, ensure_owner(session, settings.owner_tg_id).id, KIND, name)


def _put(session: Session, settings: Settings, name: str, value: str) -> None:
    put_secret(session, settings, ensure_owner(session, settings.owner_tg_id).id, KIND, name, value)


def _refresh_vk(token: dict[str, Any], session: Session, settings: Settings, http: httpx.Client) -> dict[str, Any]:
    app = app_settings(session, settings)
    if not app.get("app_id"):
        raise AuthRevokedError("не указан ID приложения ВК")
    resp = http.post(
        TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "refresh_token": token["refresh_token"],
            "client_id": app["app_id"],
            "device_id": token.get("device_id", ""),
            "state": secrets.token_urlsafe(16),
        },
    )
    if resp.status_code >= 500 or resp.status_code == 429:
        raise TransientAuthError(f"ВК временно ответил {resp.status_code}")
    try:
        fresh = _token(resp, token.get("device_id", ""))
    except VkAuthError as exc:
        raise AuthRevokedError(str(exc)) from exc
    fresh["user_id"] = fresh.get("user_id") or token.get("user_id")
    return fresh


VK_OAUTH = OAuthRefreshStore(KIND, USER, _refresh_vk, leeway_s=600)
_PENDING_WEB: dict[str, tuple[str, str, str, float]] = {}  # state -> (app_id, redirect_uri, verifier, ts)


def begin_web_login(app_id: str, redirect_uri: str) -> str:
    """Начать OAuth VK ID в текущем браузере пользователя (без Playwright): возвращает URL для редиректа."""
    now = time.time()
    for k in [k for k, v in _PENDING_WEB.items() if now - v[3] > 900]:
        _PENDING_WEB.pop(k, None)
    verifier, challenge = pkce()
    state = secrets.token_urlsafe(24)
    _PENDING_WEB[state] = (app_id.strip(), redirect_uri.strip(), verifier, now)
    return authorize_url(app_id.strip(), redirect_uri.strip(), challenge, state)


async def finish_web_login(
    session: Session,
    settings: Settings,
    *,
    code: str | None,
    state: str | None,
    device_id: str = "",
    error: str | None = None,
    error_description: str | None = None,
) -> dict:
    """Завершить OAuth VK ID после возврата браузера на /api/access/vk_user/callback."""
    if error:
        raise VkAuthError(f"ВК отказал: {error_description or error}")
    if not state or state not in _PENDING_WEB:
        raise VkAuthError("Запрос входа устарел или не найден: нажмите «Войти через ВК» ещё раз")
    if not code:
        raise VkAuthError("ВК не передал код авторизации")
    app_id, redirect_uri, verifier, _ = _PENDING_WEB.pop(state)
    async with httpx.AsyncClient(timeout=30) as http:
        resp = await http.post(TOKEN_URL, data={
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "client_id": app_id,
            "device_id": device_id,
            "redirect_uri": redirect_uri,
            "state": state,
        })
    token = _token(resp, device_id)
    VK_OAUTH.save(session, settings, token)
    from sqlalchemy import select
    from monitor.models import Source

    for s in session.scalars(select(Source).where(Source.type == "vk")):
        s.cursor = {k: v for k, v in (s.cursor or {}).items() if k != "wall_closed"}
        if s.last_status == "auth_expired":
            s.last_status = None
    session.commit()
    return {"user_id": token.get("user_id"), "scope": token.get("scope")}


async def finish_pasted_url(session: Session, settings: Settings, url: str) -> dict:
    """Завершить OAuth VK ID, когда пользователь открыл вход в своём браузере и вставил итоговый URL с code=."""
    q = {k: v[0] for k, v in parse_qs(urlsplit(url.strip()).query).items()}
    return await finish_web_login(
        session,
        settings,
        code=q.get("code"),
        state=q.get("state"),
        device_id=q.get("device_id", ""),
        error=q.get("error"),
        error_description=q.get("error_description"),
    )


async def login(session_factory, settings: Settings, channel: str = "auto", timeout: float = 600) -> dict:
    """Окно входа VK ID; ключ пользователя сохраняется зашифрованным. Возвращает {user_id, scope}."""
    from playwright.async_api import async_playwright

    from monitor.browser_login import _bring_windows_to_front, launch

    with session_factory() as session:
        app = app_settings(session, settings)
    if not app.get("app_id"):
        raise VkAuthError("Сначала впишите ID приложения ВК")
    redirect = app.get("redirect_uri") or DEFAULT_REDIRECT
    if redirect == "http://localhost":
        redirect = DEFAULT_REDIRECT
    verifier, challenge = pkce()
    state = secrets.token_urlsafe(24)
    loop = asyncio.get_running_loop()
    got: asyncio.Future[str] = loop.create_future()
    profile = settings.data_dir / "browser" / "vk" if settings.lk_persistent_profile else None

    async with async_playwright() as p:
        browser, context = await launch(p, channel, user_data_dir=profile)
        try:
            host = urlsplit(redirect).netloc

            async def catch(route) -> None:
                # Переход на доверенный адрес с кодом: забираем адрес, саму страницу не открываем
                if not got.done():
                    got.set_result(route.request.url)
                await route.fulfill(status=200, content_type="text/html; charset=utf-8",
                                    body="<p>Вход выполнен, окно можно закрыть.</p>")

            await context.route(lambda url: urlsplit(url).netloc == host and ("code=" in url or "error=" in url), catch)
            page = context.pages[0] if context.pages else await context.new_page()
            await page.bring_to_front()
            _bring_windows_to_front(profile)

            def on_closed(*_):
                if not got.done():
                    got.set_exception(VkAuthError("Окно входа закрыто до завершения входа"))

            page.on("close", on_closed)
            if browser is not None:
                browser.on("disconnected", on_closed)
            else:
                context.on("close", on_closed)
            try:
                await page.goto(authorize_url(app["app_id"], redirect, challenge, state),
                                wait_until="domcontentloaded", timeout=60_000)
            except Exception as exc:
                if not got.done():
                    raise VkAuthError(f"Не удалось открыть страницу входа ВК ({exc}). Проверьте сеть/VPN.") from exc
            url = await asyncio.wait_for(got, timeout)
        except TimeoutError as exc:
            raise VkAuthError("Вход не завершён за отведённое время") from exc
        finally:
            await (browser.close() if browser else context.close())

    q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    if q.get("state") != state:
        raise VkAuthError("Ответ ВК не на этот запрос входа: начните вход заново")
    if "error" in q:
        raise VkAuthError(f"ВК отказал: {q.get('error_description') or q['error']}")
    async with httpx.AsyncClient(timeout=30) as http:
        resp = await http.post(TOKEN_URL, data={
            "grant_type": "authorization_code", "code": q["code"], "code_verifier": verifier,
            "client_id": app["app_id"], "device_id": q.get("device_id", ""), "redirect_uri": redirect, "state": state,
        })
    token = _token(resp, q.get("device_id", ""))
    with session_factory() as session:
        VK_OAUTH.save(session, settings, token)
        session.commit()
    return {"user_id": token.get("user_id"), "scope": token.get("scope")}


def _token(resp: httpx.Response, device_id: str) -> dict:
    try:
        data = resp.json()
    except ValueError as exc:
        raise VkAuthError(f"ВК ответил не JSON ({resp.status_code})") from exc
    if "access_token" not in data:
        raise VkAuthError(f"ВК не выдал ключ: {data.get('error_description') or data.get('error') or data}")
    return {"access_token": data["access_token"], "refresh_token": data.get("refresh_token"),
            "expires_at": time.time() + int(data.get("expires_in") or 3600), "device_id": device_id,
            "user_id": data.get("user_id"), "scope": data.get("scope")}


def token_info(session: Session, settings: Settings) -> dict[str, Any] | None:
    """Безопасные метаданные ключа пользователя ВК без сетевых запросов."""
    meta = VK_OAUTH.inspect_meta(session, settings)
    if meta is None:
        return None
    scopes = set((meta.get("scope") or "").replace(",", " ").split())
    return {**meta, "has_wall": "wall" in scopes}


def user_token(
    session: Session,
    settings: Settings,
    http: httpx.Client | None = None,
    *,
    raise_transient: bool = False,
) -> str | None:
    """Действующий ключ пользователя; при истечении потокобезопасно продлевается через refresh_token."""
    return VK_OAUTH.get_access_token(session, settings, http=http, raise_transient=raise_transient)


def keepalive(session_factory: sessionmaker[Session], settings: Settings, http: httpx.Client | None = None) -> str | None:
    return VK_OAUTH.keepalive(session_factory, settings, http=http)
