"""Клиент REST API Moodle. Только чтение: функции вне белого списка не отправляются вовсе.

Токен мобильного приложения технически позволяет сдавать задания и писать на форум,
поэтому ограничение стоит в коде, а не в надежде на аккуратность вызывающих.
"""

import asyncio
import re
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any

import httpx

READ_ONLY = frozenset(
    {
        "core_webservice_get_site_info",
        "core_enrol_get_users_courses",
        "core_course_get_contents",
        "mod_assign_get_assignments",
        "mod_forum_get_forums_by_courses",
        "mod_forum_get_forum_discussions",
        "mod_page_get_pages_by_courses",
        "mod_resource_get_resources_by_courses",
        "mod_url_get_urls_by_courses",
        "mod_folder_get_folders_by_courses",
    }
)


class ElearnError(Exception):
    pass


class InvalidToken(ElearnError):
    """Токен отозван или истёк: нужен monitor elearn login."""


class NotAllowed(ElearnError):
    """Попытка вызвать функцию не из белого списка."""


def redact(text: str, token: str | None) -> str:
    """Убирает токен из текста ошибок и адресов."""
    text = re.sub(r"(?i)(token=)[^&\s'\"]+", r"\1***", text)
    return text.replace(token, "***") if token else text


class ElearnClient:
    def __init__(self, http: httpx.AsyncClient, base_url: str, token: str, retries: int = 3, retry_delay: float = 2.0):
        self.http = http
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.retries = retries
        self.retry_delay = retry_delay

    async def call(self, function: str, **params: Any) -> Any:
        if function not in READ_ONLY:
            raise NotAllowed(f"Функция {function} не входит в список разрешённых (только чтение)")
        # Токен в теле POST, а не в адресе: адреса попадают в логи и тексты ошибок
        data = {"wstoken": self._token, "wsfunction": function, "moodlewsrestformat": "json", **flatten(params)}
        url = f"{self.base_url}/webservice/rest/server.php"
        for attempt in range(self.retries + 1):
            try:
                resp = await self.http.post(url, data=data)
            except httpx.HTTPError as exc:
                raise ElearnError(redact(f"{type(exc).__name__}: {exc}", self._token)) from None
            if resp.status_code in (429, 502, 503, 504) and attempt < self.retries:
                await asyncio.sleep(self.retry_delay * 2**attempt)
                continue
            if resp.status_code >= 400:
                raise ElearnError(f"eLearn ответил {resp.status_code} на {function}")
            payload = resp.json()
            if isinstance(payload, dict) and payload.get("exception"):
                code = payload.get("errorcode", "")
                message = redact(payload.get("message", code), self._token)
                if code == "invalidtoken":
                    raise InvalidToken(message)
                raise ElearnError(f"{function}: {message} ({code})")
            return payload
        raise RuntimeError("недостижимо")

    async def download(self, fileurl: str, target: Path) -> None:
        """Файлы курса (pluginfile). Здесь Moodle требует токен в адресе, поэтому ошибки чистятся."""
        url = fileurl
        if "/webservice/pluginfile.php/" not in url:
            # Обычный pluginfile требует браузерную сессию, с токеном работает только вариант webservice
            url = url.replace("/pluginfile.php/", "/webservice/pluginfile.php/", 1)
        try:
            async with self.http.stream("GET", url, params={"token": self._token}, follow_redirects=True) as resp:
                if resp.status_code >= 400:
                    raise ElearnError(f"eLearn ответил {resp.status_code} при скачивании файла")
                # Без доступа Moodle иногда отдаёт страницу входа с кодом 200: это не файл
                expects_html = urlsplit(fileurl).path.lower().endswith((".html", ".htm"))
                if resp.headers.get("content-type", "").startswith("text/html") and not expects_html:
                    raise ElearnError("eLearn ответил 403: вместо файла страница входа")
                with target.open("wb") as f:
                    async for chunk in resp.aiter_bytes(1024 * 1024):
                        f.write(chunk)
        except httpx.HTTPError as exc:
            raise ElearnError(redact(f"{type(exc).__name__}: {exc}", self._token)) from None


def flatten(params: dict[str, Any], prefix: str = "") -> dict[str, str]:
    """Параметры Moodle в форме: courseids[0]=5, options[0][name]=x."""
    out: dict[str, str] = {}
    for key, value in params.items():
        name = f"{prefix}[{key}]" if prefix else str(key)
        if isinstance(value, dict):
            out.update(flatten(value, name))
        elif isinstance(value, (list, tuple)):
            out.update(flatten({i: v for i, v in enumerate(value)}, name))
        elif isinstance(value, bool):
            out[name] = "1" if value else "0"
        elif value is not None:
            out[name] = str(value)
    return out
