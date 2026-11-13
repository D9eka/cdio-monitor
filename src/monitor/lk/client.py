"""ЛК УрФУ: вход через окно браузера и чтение страниц только GET.

Вход — Keycloak УрФУ (keys.urfu.ru). Сохраняются только куки сессии ЛК, зашифрованные в
credentials, пароль программа не видит. Формы не отправляются: только чтение.
"""

import json
from urllib.parse import urlsplit

import httpx

from monitor.browser_login import LoginError, wait_for_login
from monitor.http import HttpError, HttpSource

LK_URL = "https://istudent.urfu.ru"
LOGIN_PATH = "/student/keycloak-login"
COOKIES_KIND = "lk_cookies"
SSO_HOST = "keys.urfu.ru"


class SessionExpired(Exception):
    """Сессия ЛК истекла: нужен monitor lk login."""


async def login_browser(channel: str = "auto") -> str:
    """Окно браузера на входе в ЛК; когда вход завершён, возвращает куки ЛК в JSON."""

    seen_sso = False

    async def logged_in(page) -> bool:
        nonlocal seen_sso
        host = urlsplit(page.url).hostname
        if host == SSO_HOST:
            seen_sso = True  # пользователь на странице входа УрФУ
            return False
        # Вход завершён, только когда побывали на SSO и вернулись в ЛК на загруженную страницу без «Вход»;
        # иначе промежуточная страница перенаправления выглядит как вошедший ЛК
        if not seen_sso or host != urlsplit(LK_URL).hostname:
            return False
        await page.wait_for_load_state("load")
        return LOGIN_PATH not in await page.content()

    cookies = await wait_for_login(LK_URL + LOGIN_PATH, logged_in, channel)
    # Куки SSO (keys.urfu.ru) не храним: они дают вход во все сервисы УрФУ, нам нужен только ЛК
    own = [c for c in cookies if c["domain"].lstrip(".").endswith("urfu.ru") and SSO_HOST not in c["domain"]]
    if not own:
        raise LoginError("После входа у ЛК нет куки сессии: вход не завершился")
    return json.dumps([{k: c[k] for k in ("name", "value", "domain", "path")} for c in own])


def cookie_jar(cookies_json: str) -> httpx.Cookies:
    jar = httpx.Cookies()
    for c in json.loads(cookies_json):
        jar.set(c["name"], c["value"], domain=c["domain"], path=c.get("path", "/"))
    return jar


class LkClient:
    def __init__(self, http: httpx.AsyncClient, retry_delay: float = 2.0):
        self.src = HttpSource(http, retry_delay=retry_delay)

    async def page(self, path: str, xhr: bool = False) -> tuple[str, str]:
        """(итоговый адрес, HTML). Перенаправление на вход значит, что сессия истекла.

        xhr=True — запрос как у самой страницы (AJAX): фрагменты вроде расписания ЛК отдаёт только так.
        """
        headers = {"X-Requested-With": "XMLHttpRequest"} if xhr else None
        try:
            resp = await self.src.request("GET", LK_URL + path, follow_redirects=True, headers=headers)
        except HttpError as exc:
            if exc.status == 401:  # сессия ЛК истекла: не ошибка сервера, а нужен вход
                raise SessionExpired("Сессия ЛК истекла. Выполните: monitor lk login") from exc
            raise
        final = str(resp.url)
        if LOGIN_PATH in final or urlsplit(final).hostname == SSO_HOST:
            raise SessionExpired("Сессия ЛК истекла. Выполните: monitor lk login")
        return final, resp.text


def make_http(cookies_json: str, transport=None) -> httpx.AsyncClient:
    return httpx.AsyncClient(cookies=cookie_jar(cookies_json), timeout=60, transport=transport)
