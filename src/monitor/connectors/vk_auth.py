"""Вход через VK ID в своё приложение ВК: ключ пользователя, чтобы читать стену групп.

Стену ВК не отдаёт сервисным ключам приложений VK ID, поэтому для постов нужен ключ пользователя.
Это штатная авторизация VK ID (OAuth 2.1 с PKCE): окно ВК открывается на этом компьютере, пользователь
сам входит и подтверждает доступ «стена, видео»; пароль программа не видит. Окно перенаправляет на
доверенный адрес приложения (http://localhost) — этот переход перехватывается, сайт там не нужен.

Ключ живёт около часа, его продлевает refresh_token (он одноразовый: каждое продление выдаёт новый).
Всё хранится зашифрованным в credentials.
"""

import asyncio
import base64
import hashlib
import json
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from sqlalchemy.orm import Session

from monitor.config import Settings
from monitor.secrets import get_secret, put_secret
from monitor.sources_config import ensure_owner

AUTHORIZE = "https://id.vk.com/authorize"
TOKEN_URL = "https://id.vk.com/oauth2/auth"
SCOPE = "wall video groups"
KIND = "vk"
USER = "user_token"
APP = "app"
DEFAULT_REDIRECT = "http://localhost"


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


async def login(session_factory, settings: Settings, channel: str = "auto", timeout: float = 600) -> dict:
    """Окно входа VK ID; ключ пользователя сохраняется зашифрованным. Возвращает {user_id, scope}."""
    from playwright.async_api import async_playwright

    from monitor.browser_login import launch

    with session_factory() as session:
        app = app_settings(session, settings)
    if not app.get("app_id"):
        raise VkAuthError("Сначала впишите ID приложения ВК")
    redirect = app.get("redirect_uri") or DEFAULT_REDIRECT
    verifier, challenge = pkce()
    state = secrets.token_urlsafe(24)
    loop = asyncio.get_running_loop()
    got: asyncio.Future[str] = loop.create_future()

    async with async_playwright() as p:
        browser, context = await launch(p, channel)
        try:
            host = urlsplit(redirect).netloc

            async def catch(route) -> None:
                # Переход на доверенный адрес с кодом: забираем адрес, саму страницу не открываем
                if not got.done():
                    got.set_result(route.request.url)
                await route.fulfill(status=200, content_type="text/html; charset=utf-8",
                                    body="<p>Вход выполнен, окно можно закрыть.</p>")

            await context.route(lambda url: urlsplit(url).netloc == host and "code=" in url, catch)
            page = await context.new_page()
            page.on("close", lambda *_: got.done() or got.set_exception(VkAuthError("Окно входа закрыто до завершения входа")))
            await page.goto(authorize_url(app["app_id"], redirect, challenge, state))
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
        _put(session, settings, USER, json.dumps(token))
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


def user_token(session: Session, settings: Settings, http: httpx.Client | None = None) -> str | None:
    """Действующий ключ пользователя; истекает — продлевается refresh_token. None — входа не было или он отозван."""
    try:
        raw = _get(session, settings, USER)
    except Exception:
        return None
    if not raw:
        return None
    token = json.loads(raw)
    if token.get("expires_at", 0) - time.time() > 120:
        return token["access_token"]
    app = app_settings(session, settings)
    if not token.get("refresh_token") or not app.get("app_id"):
        return None
    own = http is None
    http = http or httpx.Client(timeout=30)
    try:
        resp = http.post(TOKEN_URL, data={"grant_type": "refresh_token", "refresh_token": token["refresh_token"],
                                          "client_id": app["app_id"], "device_id": token.get("device_id", ""),
                                          "state": secrets.token_urlsafe(16)})
        fresh = _token(resp, token.get("device_id", ""))
    except (httpx.HTTPError, VkAuthError):
        return None
    finally:
        if own:
            http.close()
    fresh["user_id"] = fresh.get("user_id") or token.get("user_id")
    _put(session, settings, USER, json.dumps(fresh))
    session.commit()  # refresh_token одноразовый: новый нужно сохранить сразу
    return fresh["access_token"]
