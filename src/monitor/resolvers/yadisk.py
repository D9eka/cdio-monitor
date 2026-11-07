"""Яндекс.Диск: публичные ссылки через REST API без OAuth.

https://yandex.ru/dev/disk-api/doc/ru/reference/public
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from monitor.artifacts import ArtifactSync, Origin, RemoteFile
from monitor.models import Artifact
from monitor.resolvers.base import NoAccess

API = "https://cloud-api.yandex.net/v1/disk/public/resources"
PAGE = 100
MAX_ENTRIES = 5000  # на одну ссылку: защита от гигантских папок
MAX_DEPTH = 10



def parse_link(url: str) -> tuple[str, str | None]:
    """URL → (public_key, путь внутри публичной папки).

    disk.yandex.ru/d/<ключ>/Лекции/1.pdf → ("https://disk.yandex.ru/d/<ключ>", "/Лекции/1.pdf").
    """
    parts = urlsplit(url)
    segments = [s for s in parts.path.split("/") if s]
    host = (parts.hostname or "").lower()
    if segments[:1] == ["client"]:
        raise NoAccess("ссылка на личный диск владельца, а не публичная")
    if len(segments) < 2 or segments[0] not in ("d", "i"):
        # Старые короткие ссылки yadi.sk/xxx и прочее — отдаём API как есть
        return url, None
    public_key = f"https://{host}/{segments[0]}/{segments[1]}"
    inner = "/" + "/".join(segments[2:]) if len(segments) > 2 else None
    return public_key, inner


class YaDiskClient:
    def __init__(self, http: httpx.AsyncClient, retries: int = 5, retry_delay: float = 2.0):
        self.http = http
        self.retries = retries
        self.retry_delay = retry_delay

    async def meta(self, public_key: str, path: str | None = None, offset: int = 0) -> dict[str, Any]:
        params = {"public_key": public_key, "limit": PAGE, "offset": offset}
        if path:
            params["path"] = path
        return (await self._get(API, params)).json()

    async def list_dir(self, public_key: str, path: str | None) -> AsyncIterator[dict[str, Any]]:
        offset = 0
        while True:
            data = await self.meta(public_key, path, offset)
            embedded = data.get("_embedded") or {}
            items = embedded.get("items") or []
            for item in items:
                yield item
            offset += len(items)
            if not items or offset >= embedded.get("total", 0):
                return

    async def download(self, public_key: str, path: str | None, target: Path) -> None:
        params = {"public_key": public_key}
        if path:
            params["path"] = path
        href = (await self._get(f"{API}/download", params)).json()["href"]
        for attempt in range(self.retries + 1):
            async with self.http.stream("GET", href, follow_redirects=True) as resp:
                if resp.status_code == 429 and attempt < self.retries:
                    await self._wait(resp, attempt)
                    continue
                resp.raise_for_status()
                with target.open("wb") as f:
                    async for chunk in resp.aiter_bytes(1024 * 1024):
                        f.write(chunk)
                return

    async def _get(self, url: str, params: dict) -> httpx.Response:
        for attempt in range(self.retries + 1):
            resp = await self.http.get(url, params=params)
            if resp.status_code == 429 and attempt < self.retries:
                await self._wait(resp, attempt)
                continue
            if resp.status_code in (403, 404):
                raise NoAccess(_error_text(resp))
            resp.raise_for_status()
            return resp
        raise RuntimeError("недостижимо")

    async def _wait(self, resp: httpx.Response, attempt: int) -> None:
        # Диск ограничивает частоту, особенно скачиваний: ждём, сколько просят, иначе 2, 4, 8, 16... с
        await asyncio.sleep(float(resp.headers.get("Retry-After", self.retry_delay * 2**attempt)))


async def resolve_link(client: YaDiskClient, sync: ArtifactSync, url: str, origin: Origin) -> Artifact:
    """Раскрывает ссылку: файл или папку со всем содержимым. Возвращает верхний документ."""
    public_key, inner = parse_link(url)
    root = await client.meta(public_key, inner)
    if root.get("type") != "dir":
        return await sync.file(_remote(root, public_key), origin, _downloader(client, public_key, root))

    folder = sync.folder(_remote(root, public_key), origin)
    counter = [0]
    await _walk(client, sync, public_key, root.get("path"), folder, origin, depth=0, counter=counter)
    return folder


async def _walk(client, sync, public_key, path, folder, origin, depth, counter) -> None:
    entries = [e async for e in client.list_dir(public_key, path)]
    counter[0] += len(entries)
    if counter[0] > MAX_ENTRIES:
        raise RuntimeError(f"в папке больше {MAX_ENTRIES} файлов, раскрытие остановлено")

    listing = [_remote(e, public_key) for e in entries]
    sync.rebind_reuploads(folder, listing)
    for entry, rf in zip(entries, listing, strict=True):
        if rf.is_folder:
            sub = sync.folder(rf, origin, parent=folder)
            if depth + 1 < MAX_DEPTH:
                await _walk(client, sync, public_key, entry.get("path"), sub, origin, depth + 1, counter)
        else:
            await sync.file(rf, origin, _downloader(client, public_key, entry), parent=folder)
    # Листинг получен целиком (иначе было бы исключение) — можно отмечать исчезнувшее
    sync.missing(folder, {rf.external_key for rf in listing})


def _remote(res: dict[str, Any], public_key: str) -> RemoteFile:
    is_folder = res.get("type") == "dir"
    # resource_id не меняется при переименовании и перемещении; без него — ключ по пути
    rid = res.get("resource_id") or f"{public_key}:{res.get('path', '/')}"
    return RemoteFile(
        external_key=f"yadisk:{rid}",
        title=res.get("name") or "",
        path=res.get("path") or "/",
        is_folder=is_folder,
        mime=res.get("mime_type"),
        size=res.get("size"),
        sha256=res.get("sha256"),
        modified_at=datetime.fromisoformat(res["modified"]) if res.get("modified") else None,
        meta={"public_key": public_key, "public_url": res.get("public_url")},
    )


def _downloader(client: YaDiskClient, public_key: str, res: dict[str, Any]):
    path = res.get("path")
    inner = path if path and path != "/" else None

    async def download(target: Path) -> None:
        await client.download(public_key, inner, target)

    return download


def _error_text(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        return data.get("description") or data.get("message") or resp.text
    except ValueError:
        return resp.text


@asynccontextmanager
async def open_resolver(settings, session, transport=None, retry_delay: float = 2.0):
    """Один HTTP-клиент на прогон; ядро получает функцию «ссылка → документы»."""
    async with httpx.AsyncClient(transport=transport, timeout=60) as http:
        client = YaDiskClient(http, retry_delay=retry_delay)

        async def resolve(sync: ArtifactSync, url: str, origin: Origin) -> None:
            await resolve_link(client, sync, url, origin)

        yield resolve
