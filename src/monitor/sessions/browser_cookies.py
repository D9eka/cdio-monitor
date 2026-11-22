"""Универсальная cookie-сессия для веб-сервисов с SSO/браузерным входом.

Подходит для ЛК УрФУ (Keycloak), Modeus, БРС, Контура и любых других сайтов, где нет OAuth API:
1. Хранит зашифрованные куки в таблице credentials.
2. Постоянный профиль браузера data/browser/<profile_name> сохраняет долгоживущую SSO-сессию
   (например, галочка «Запомнить меня» в Keycloak).
3. После каждого HTTP-запроса сохраняет обновлённые Set-Cookie обратно в credentials (скользящая сессия).
4. При протухании куки (SessionExpired) потокобезопасно запускает тихий headless-вход в постоянном
   профиле, забирает свежие куки и прозрачно повторяет запрос — без участия пользователя.
"""

from collections.abc import Awaitable, Callable
import json
import logging
from pathlib import Path
import threading
from typing import Any, TypeVar
from urllib.parse import urlsplit

import httpx
from sqlalchemy.orm import Session, sessionmaker

from monitor.browser_login import LoginError, launch, wait_for_login
from monitor.config import Settings
from monitor.secrets import SecretsError, get_secret, put_secret
from monitor.sources_config import ensure_owner

log = logging.getLogger(__name__)
T = TypeVar("T")

_PROFILE_GUARD = threading.Lock()
_PROFILE_LOCKS: dict[str, threading.Lock] = {}


def _profile_lock(name: str) -> threading.Lock:
    with _PROFILE_GUARD:
        lock = _PROFILE_LOCKS.get(name)
        if lock is None:
            lock = threading.Lock()
            _PROFILE_LOCKS[name] = lock
        return lock


class CookieSessionExpired(Exception):
    """Cookie-сессия истекла (401 или редирект на страницу входа)."""


def cookies_to_jar(cookies_json: str) -> httpx.Cookies:
    jar = httpx.Cookies()
    for c in json.loads(cookies_json):
        jar.set(c["name"], c["value"], domain=c["domain"], path=c.get("path", "/"))
    return jar


def dump_httpx_cookies(http: httpx.AsyncClient, domain_filter: Callable[[str], bool]) -> str:
    """Выгружает актуальные куки из httpx-клиента (включая свежие Set-Cookie) в том же JSON-формате."""
    items: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for c in http.cookies.jar:
        domain = (c.domain or "").strip()
        if not domain_filter(domain):
            continue
        key = (c.name, domain, c.path or "/")
        if key in seen:
            continue
        seen.add(key)
        items.append({"name": c.name, "value": c.value or "", "domain": domain, "path": c.path or "/"})
    items.sort(key=lambda x: (x["domain"], x["path"], x["name"]))
    return json.dumps(items)


class BrowserCookieSession:
    """Переиспользуемая стратегия cookie-сессии с постоянным профилем и тихим headless-продлением."""

    def __init__(
        self,
        *,
        cred_kind: str,
        cred_name: str,
        profile_name: str,
        base_url: str,
        login_url: str,
        cookie_filter: Callable[[str], bool],
        is_logged_in: Callable[[Any], Awaitable[bool]],
        ping_path: str = "/",
        ping_xhr: bool = False,
        expired_exc: type[Exception] = CookieSessionExpired,
        sso_hosts: tuple[str, ...] = (),
        persistent_enabled: Callable[[Settings], bool] | None = None,
    ):
        self.cred_kind = cred_kind
        self.cred_name = cred_name
        self.profile_name = profile_name
        self.base_url = base_url.rstrip("/")
        self.login_url = login_url
        self.cookie_filter = cookie_filter
        self.is_logged_in = is_logged_in
        self.ping_path = ping_path
        self.ping_xhr = ping_xhr
        self.expired_exc = expired_exc
        self.sso_hosts = sso_hosts
        self.persistent_enabled = persistent_enabled or (lambda _: True)

    def profile_dir(self, settings: Settings) -> Path:
        return settings.data_dir / "browser" / self.profile_name

    def has_profile(self, settings: Settings) -> bool:
        d = self.profile_dir(settings)
        return self.persistent_enabled(settings) and d.exists() and any(d.iterdir())

    def get_cookies(self, session: Session, settings: Settings, user_id: int | None = None) -> str | None:
        uid = user_id if user_id is not None else ensure_owner(session, settings.owner_tg_id).id
        try:
            return get_secret(session, settings, uid, self.cred_kind, self.cred_name)
        except SecretsError:
            return None

    def save_cookies(self, session: Session, settings: Settings, cookies_json: str, user_id: int | None = None) -> None:
        uid = user_id if user_id is not None else ensure_owner(session, settings.owner_tg_id).id
        put_secret(session, settings, uid, self.cred_kind, self.cred_name, cookies_json)

    def _extract_browser_cookies(self, cookies: list[dict[str, Any]]) -> str:
        own = [c for c in cookies if self.cookie_filter(c.get("domain", ""))]
        if not own:
            raise LoginError(f"После входа нет куки сессии ({self.cred_name}): вход не завершился")
        own.sort(key=lambda c: (c.get("domain", ""), c.get("path", "/"), c.get("name", "")))
        return json.dumps([{k: c[k] for k in ("name", "value", "domain", "path")} for c in own])

    async def interactive_login(
        self,
        settings: Settings | None = None,
        channel: str = "auto",
        timeout: float = 600,
    ) -> str:
        """Открывает видимое окно браузера (с постоянным профилем, если включён) и возвращает куки в JSON."""
        profile = self.profile_dir(settings) if (settings is not None and self.persistent_enabled(settings)) else None
        cookies = await wait_for_login(self.login_url, self.is_logged_in, channel, timeout=timeout, user_data_dir=profile)
        return self._extract_browser_cookies(cookies)

    async def silent_refresh(self, settings: Settings, channel: str = "auto", timeout: float = 30) -> str | None:
        """Тихое продление куки без окна браузера через сохранённую SSO-сессию в постоянном профиле.

        Возвращает свежий JSON куки или None, если долгоживущая сессия истекла и нужна форма входа.
        """
        if not self.has_profile(settings):
            return None
        from playwright.async_api import async_playwright

        # Блокировка защищает один и тот же Chrome/Edge user_data_dir от одновременного запуска двух браузеров
        lock = _profile_lock(self.profile_name)
        if not lock.acquire(blocking=False):
            return None
        try:
            async with async_playwright() as p:
                _, context = await launch(p, channel, headless=True, user_data_dir=self.profile_dir(settings))
                try:
                    page = context.pages[0] if context.pages else await context.new_page()
                    try:
                        await page.goto(self.login_url, wait_until="domcontentloaded", timeout=int(timeout * 1000))
                        await page.wait_for_load_state("networkidle", timeout=int(min(timeout, 15) * 1000))
                    except Exception:
                        pass
                    # Если после редиректов мы на целевом хосте и прошли проверку входа — забираем свежие куки
                    host = urlsplit(page.url).hostname or ""
                    if host in self.sso_hosts:
                        return None
                    try:
                        if await self.is_logged_in(page):
                            cookies = await context.cookies()
                            return self._extract_browser_cookies(cookies)
                    except Exception:
                        return None
                    return None
                finally:
                    await context.close()
        except Exception as exc:
            log.info("Тихое продление %s не удалось: %s", self.cred_name, exc)
            return None
        finally:
            lock.release()

    def make_http(self, cookies_json: str, transport=None) -> httpx.AsyncClient:
        return httpx.AsyncClient(cookies=cookies_to_jar(cookies_json), timeout=60, transport=transport)

    def _persist_if_changed(self, session: Session, settings: Settings, http: httpx.AsyncClient,
                            prev_json: str, user_id: int | None) -> None:
        fresh = dump_httpx_cookies(http, self.cookie_filter)
        if fresh != "[]" and fresh != prev_json:
            self.save_cookies(session, settings, fresh, user_id=user_id)

    async def run_with_refresh(
        self,
        session: Session,
        settings: Settings,
        fn: Callable[[httpx.AsyncClient], Awaitable[T]],
        *,
        user_id: int | None = None,
        transport=None,
        allow_silent: bool = True,
    ) -> T:
        """Выполняет fn(http), сохраняет свежие Set-Cookie; при протухании тихо обновляет сессию и повторяет 1 раз."""
        cookies_json = self.get_cookies(session, settings, user_id=user_id)
        if cookies_json is None:
            if allow_silent and self.has_profile(settings):
                cookies_json = await self.silent_refresh(settings)
                if cookies_json:
                    self.save_cookies(session, settings, cookies_json, user_id=user_id)
                    session.commit()
        if cookies_json is None:
            raise RuntimeError(f"Нет входа ({self.cred_name})")

        try:
            async with self.make_http(cookies_json, transport=transport) as http:
                result = await fn(http)
                self._persist_if_changed(session, settings, http, cookies_json, user_id)
                return result
        except (CookieSessionExpired, self.expired_exc):
            if not allow_silent or not self.has_profile(settings):
                raise
            # Сбрасываем открытую транзакцию на время работы headless-браузера
            session.rollback()
            fresh = await self.silent_refresh(settings)
            if not fresh:
                raise
            self.save_cookies(session, settings, fresh, user_id=user_id)
            session.commit()
            async with self.make_http(fresh, transport=transport) as http:
                result = await fn(http)
                self._persist_if_changed(session, settings, http, fresh, user_id)
                return result

    async def keepalive(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        *,
        transport=None,
    ) -> str | None:
        """Лёгкий пинг для продления скользящей сессии и тихого авто-перелогина при необходимости."""
        with session_factory() as session:
            has_cookies = self.get_cookies(session, settings) is not None
            if not has_cookies and not self.has_profile(settings):
                return None

            async def ping(http: httpx.AsyncClient) -> None:
                headers = {"X-Requested-With": "XMLHttpRequest"} if self.ping_xhr else None
                resp = await http.get(self.base_url + self.ping_path, follow_redirects=True, headers=headers)
                final = str(resp.url)
                if resp.status_code == 401 or (urlsplit(final).hostname in self.sso_hosts) or (self.login_url in final):
                    raise self.expired_exc("Сессия истекла")

            try:
                await self.run_with_refresh(session, settings, ping, transport=transport)
                session.commit()
                return "ок"
            except (CookieSessionExpired, self.expired_exc):
                return "нужен повторный вход"
            except Exception as exc:
                log.warning("Keepalive %s: временная ошибка: %s", self.cred_name, exc)
                return f"сеть ({type(exc).__name__})"
