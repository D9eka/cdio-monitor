"""ЛК УрФУ: вход через окно браузера и чтение страниц только GET.

Вход — Keycloak УрФУ (keys.urfu.ru). Построен на универсальной стратегии BrowserCookieSession:
- зашифрованные куки ЛК хранятся в credentials;
- постоянный профиль data/browser/lk (если включён LK_PERSISTENT_PROFILE) сохраняет долгоживущую
  сессию SSO («Запомнить меня») и позволяет тихо продлевать истёкшие куки в фоне без окна;
- свежие Set-Cookie от сервера автоматически сохраняются обратно в credentials.
"""

from urllib.parse import urlsplit

import httpx

from monitor.config import Settings
from monitor.http import HttpError, HttpSource
from monitor.sessions.browser_cookies import BrowserCookieSession, CookieSessionExpired, cookies_to_jar

LK_URL = "https://istudent.urfu.ru"
LOGIN_PATH = "/student/keycloak-login"
COOKIES_KIND = "lk_cookies"
SSO_HOST = "keys.urfu.ru"


class SessionExpired(CookieSessionExpired):
    """Сессия ЛК истекла: нужен monitor lk login."""


def _is_lk_cookie_domain(domain: str) -> bool:
    clean = (domain or "").lstrip(".")
    return clean.endswith("urfu.ru") and SSO_HOST not in clean


def _make_logged_in_checker(*, require_sso_visit: bool):
    seen_sso = False

    async def logged_in(page) -> bool:
        nonlocal seen_sso
        host = urlsplit(page.url).hostname
        if host == SSO_HOST:
            seen_sso = True
            return False
        if require_sso_visit and not seen_sso:
            return False
        if host != urlsplit(LK_URL).hostname or LOGIN_PATH in page.url:
            return False
        # Проверяем реальное наличие куки сессии: без неё окно не закроется на промежуточной странице
        cookies = await page.context.cookies([LK_URL])
        if not any(c.get("name") == "keycloakAccessToken" and c.get("value") for c in cookies):
            return False
        await page.wait_for_load_state("domcontentloaded")
        return LOGIN_PATH not in await page.content()

    return logged_in


LK_SESSION = BrowserCookieSession(
    cred_kind=COOKIES_KIND,
    cred_name=LK_URL,
    profile_name="urfu",
    base_url=LK_URL,
    login_url=LK_URL + LOGIN_PATH,
    cookie_filter=_is_lk_cookie_domain,
    is_logged_in=_make_logged_in_checker(require_sso_visit=False),
    ping_path="/s/schedule/schedule",
    ping_xhr=True,
    expired_exc=SessionExpired,
    sso_hosts=(SSO_HOST,),
    persistent_enabled=lambda s: s.lk_persistent_profile,
)


def parse_manual_cookies(raw: str) -> str:
    """Принимает строку Cookie из DevTools (keycloakAccessToken=...; PHPSESSID=...) или один токен."""
    import json

    text = raw.strip()
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
    if not text:
        raise ValueError("Пустая строка куки")
    if text.startswith("["):
        data = json.loads(text)
        if isinstance(data, list) and data and all(isinstance(x, dict) and "name" in x for x in data):
            return json.dumps(data)
    cookies = []
    if "=" in text:
        for part in text.split(";"):
            part = part.strip()
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if k in ("keycloakAccessToken", "PHPSESSID") and v:
                cookies.append({"name": k, "value": v, "domain": "istudent.urfu.ru", "path": "/"})
    else:
        cookies.append({"name": "keycloakAccessToken", "value": text, "domain": "istudent.urfu.ru", "path": "/"})
    if not cookies:
        raise ValueError("Не найдено keycloakAccessToken или PHPSESSID: скопируйте заголовок Cookie из F12 → Network → istudent.urfu.ru")
    return json.dumps(cookies)


async def login_browser(channel: str = "auto", settings: Settings | None = None) -> str:
    """Окно браузера на входе в ЛК; когда вход завершён, возвращает куки ЛК в JSON."""
    from monitor.browser_login import wait_for_login

    profile = LK_SESSION.profile_dir(settings) if (settings is not None and settings.lk_persistent_profile) else None
    # При наличии старого профиля SSO может пропустить сразу в ЛК, поэтому требуем посещение SSO только в чистом профиле
    checker = _make_logged_in_checker(require_sso_visit=profile is None)
    cookies = await wait_for_login(LK_URL + LOGIN_PATH, checker, channel, user_data_dir=profile)
    return LK_SESSION._extract_browser_cookies(cookies)


def cookie_jar(cookies_json: str) -> httpx.Cookies:
    return cookies_to_jar(cookies_json)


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
