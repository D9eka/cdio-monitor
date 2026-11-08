"""Общая HTTP-обвязка источников: повторы, потоковое скачивание, понятные ошибки.

Каждый источник (Диск, eLearn, BBB, Толк) раньше повторял это у себя. Здесь одно место:
- повтор на 429 и 5xx с нарастающей паузой (или сколько просит Retry-After);
- 403 и 404 — отдельное исключение Forbidden: «нет доступа», а не сбой;
- страница HTML вместо ожидаемого файла (так серверы отдают вход или ошибку) — тоже Forbidden;
- секреты (токены) вырезаются из текстов ошибок.
"""

import asyncio
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import httpx

RETRY_STATUSES = (429, 500, 502, 503, 504)


class HttpError(Exception):
    def __init__(self, message: str, status: int | None = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


class Forbidden(HttpError):
    """403/404 или страница входа вместо файла: доступа нет, повторять бесполезно."""


class HttpSource:
    def __init__(
        self,
        http: httpx.AsyncClient,
        retries: int = 3,
        retry_delay: float = 2.0,
        retry_statuses: Iterable[int] = RETRY_STATUSES,
        secrets: Iterable[str] = (),
    ):
        self.http = http
        self.retries = retries
        self.retry_delay = retry_delay
        self.retry_statuses = set(retry_statuses)
        self.secrets = [s for s in secrets if s]

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        for attempt in range(self.retries + 1):
            try:
                resp = await self.http.request(method, url, **kwargs)
            except httpx.HTTPError as exc:
                if attempt < self.retries:
                    await asyncio.sleep(self.retry_delay * 2**attempt)
                    continue
                raise HttpError(self.redact(f"{type(exc).__name__}: {exc}")) from None
            if resp.status_code in self.retry_statuses and attempt < self.retries:
                await self._wait(resp, attempt)
                continue
            self._check(resp, resp.text)
            return resp
        raise RuntimeError("недостижимо")

    async def get_json(self, url: str, **kwargs: Any) -> Any:
        return (await self.request("GET", url, **kwargs)).json()

    async def get_text(self, url: str, **kwargs: Any) -> str:
        return (await self.request("GET", url, **kwargs)).text

    async def download(self, url: str, target: Path, params: dict | None = None, expect_html: bool = False) -> None:
        """Потоковое скачивание в файл: годится для видео на сотни мегабайт."""
        for attempt in range(self.retries + 1):
            try:
                async with self.http.stream("GET", url, params=params, follow_redirects=True) as resp:
                    if resp.status_code in self.retry_statuses and attempt < self.retries:
                        await self._wait(resp, attempt)
                        continue
                    if resp.status_code >= 400:
                        self._check(resp, "")
                    if resp.headers.get("content-type", "").startswith("text/html") and not expect_html:
                        raise Forbidden("вместо файла пришла страница (вход или ошибка): 403", 403)
                    with target.open("wb") as f:
                        async for chunk in resp.aiter_bytes(1024 * 1024):
                            f.write(chunk)
                    return
            except httpx.HTTPError as exc:
                if attempt < self.retries:
                    await asyncio.sleep(self.retry_delay * 2**attempt)
                    continue
                raise HttpError(self.redact(f"{type(exc).__name__}: {exc}")) from None
        raise RuntimeError("недостижимо")

    def redact(self, text: str) -> str:
        text = re.sub(r"(?i)(token=)[^&\s'\"]+", r"\1***", text)
        for secret in self.secrets:
            text = text.replace(secret, "***")
        return text

    def _check(self, resp: httpx.Response, body: str) -> None:
        if resp.status_code < 400:
            return
        cls = Forbidden if resp.status_code in (403, 404) else HttpError
        raise cls(self.redact(f"сервер ответил {resp.status_code}"), resp.status_code, self.redact(body[:500]))

    async def _wait(self, resp: httpx.Response, attempt: int) -> None:
        await asyncio.sleep(float(resp.headers.get("Retry-After", self.retry_delay * 2**attempt)))
