"""Вход в eLearn тем же путём, что у мобильного приложения Moodle. Пароль программа не видит и не хранит.

launch.php проводит через обычный вход SSO УрФУ и в конце перенаправляет на
moodlemobile://token=<base64(подпись:::токен[:::приватный токен])>. Подпись = md5(wwwroot + passport):
по ней проверяем, что токен выдан в ответ именно на наш запрос.
"""

import asyncio
import base64
import binascii
import hashlib
import re
import secrets
from urllib.parse import unquote, urlencode

import httpx

TOKEN_RE = re.compile(r"moodlemobile://token=([A-Za-z0-9+/=_-]+)")
SERVICE = "moodle_mobile_app"


class AuthError(Exception):
    pass


def make_passport() -> str:
    return secrets.token_hex(16)


def launch_url(base_url: str, passport: str) -> str:
    query = urlencode({"service": SERVICE, "passport": passport, "urlscheme": "moodlemobile"})
    return f"{base_url.rstrip('/')}/admin/tool/mobile/launch.php?{query}"


def parse_token_url(text: str, base_url: str, passport: str) -> str:
    """Достаёт токен из moodlemobile://token=... (адрес, заголовок Location или строка из консоли браузера).

    Приватный токен из ответа отбрасывается: он даёт вход в браузерную сессию, нам он не нужен.
    """
    # Адрес мог быть скопирован в закодированном виде (token%3D...): раскодируем целиком
    match = TOKEN_RE.search(unquote(text or ""))
    if not match:
        raise AuthError("Не найден адрес вида moodlemobile://token=...")
    raw = match.group(1)
    try:
        decoded = base64.b64decode(raw + "=" * (-len(raw) % 4)).decode()
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise AuthError("Адрес с токеном повреждён") from exc
    parts = decoded.split(":::")
    if len(parts) < 2 or not parts[1]:
        raise AuthError("Адрес с токеном повреждён")
    expected = hashlib.md5((base_url.rstrip("/") + passport).encode()).hexdigest()
    if parts[0] != expected:
        raise AuthError("Подпись не совпала: токен выдан не на этот запрос входа. Запустите вход заново")
    return parts[1]


async def login_browser(base_url: str, channel: str = "auto", timeout: float = 600) -> str:
    """Открывает окно браузера на странице входа и сам забирает токен, когда вход завершён.

    Профиль браузера временный: после закрытия куки SSO не остаются.
    """
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import async_playwright

    passport = make_passport()
    loop = asyncio.get_running_loop()
    found: asyncio.Future[str] = loop.create_future()

    def check(text: str | None) -> None:
        if text and not found.done() and TOKEN_RE.search(text):
            found.set_result(text)

    def closed(*_) -> None:
        if not found.done():
            found.set_exception(AuthError("Окно входа закрыто до завершения входа"))

    async with async_playwright() as p:
        # Используем установленный браузер, ничего не скачиваем: auto пробует Chrome, затем Edge
        browser = None
        for candidate in ("chrome", "msedge") if channel == "auto" else (channel,):
            try:
                browser = await p.chromium.launch(channel=candidate, headless=False)
                break
            except PlaywrightError:
                continue
        if browser is None:
            raise AuthError(
                "Не найден установленный Chrome или Edge. Войдите вручную: monitor elearn login --manual"
            )
        try:
            context = await browser.new_context()

            async def on_launch(route) -> None:
                # Ответ launch.php смотрим сами: после входа в нём перенаправление на moodlemobile://
                resp = await route.fetch(max_redirects=0)
                check(resp.headers.get("location"))
                if not found.done() and "text" in resp.headers.get("content-type", ""):
                    check(await resp.text())
                if found.done():
                    await route.fulfill(
                        status=200,
                        content_type="text/html; charset=utf-8",
                        body="<p style='font:16px sans-serif'>Вход выполнен, окно закроется само.</p>",
                    )
                else:
                    await route.fulfill(response=resp)

            await context.route("**/admin/tool/mobile/launch.php*", on_launch)
            page = await context.new_page()
            # Запасные места, где может показаться адрес: переход по ссылке и сообщение в консоли
            page.on("request", lambda r: check(r.url))
            page.on("console", lambda m: check(m.text))
            page.on("close", closed)
            browser.on("disconnected", closed)

            await page.goto(launch_url(base_url, passport))
            text = await asyncio.wait_for(found, timeout)
        except TimeoutError as exc:
            raise AuthError("Вход не завершён за отведённое время") from exc
        finally:
            await browser.close()
    return parse_token_url(text, base_url, passport)


async def login_password(http: httpx.AsyncClient, base_url: str, username: str, password: str) -> str:
    """Запасной вход логином и паролем. Пароль сразу меняется на токен и дальше не используется."""
    resp = await http.post(
        f"{base_url.rstrip('/')}/login/token.php",
        data={"username": username, "password": password, "service": SERVICE},
    )
    data = resp.json() if resp.status_code < 400 else {}
    if not data.get("token"):
        raise AuthError(data.get("error") or f"eLearn ответил {resp.status_code}")
    return data["token"]
