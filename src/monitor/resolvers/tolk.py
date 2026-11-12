"""Контур.Толк: записи пар по ссылкам /recordings/<key>. Публичный JSON записи без входа.

GET /api/recordings/<key> отдаёт название, дату, длительность и видео в нескольких качествах;
берём лучшее. Ссылка на готовую расшифровку Контура сохраняется в метаданных: её данные
закрыты (нужен вход в Контур и CSRF-токен), обходить это не будем — расшифровка через Whisper.
"""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from monitor.artifacts import ArtifactSync, Origin, Recording, RemoteFile
from monitor.http import Forbidden, HttpSource
from monitor.resolvers.base import NoAccess, NotARecording


def parse_link(url: str) -> tuple[str, str]:
    """(хост, ключ записи). /recordings/<key>:11 — тот же ключ, хвост это время в записи."""
    parts = urlsplit(url)
    segments = [s for s in parts.path.split("/") if s]
    if len(segments) >= 2 and segments[0] == "recordings":
        return (parts.hostname or "").lower(), segments[1].split(":")[0]
    raise NotARecording("ссылка на комнату встречи Толка, а не на запись")


def best_quality(data: dict) -> dict | None:
    ready = [q for q in data.get("qualities") or [] if q.get("fileUrl") and q.get("status", "complete") == "complete"]
    return max(ready, key=lambda q: (q.get("size") or {}).get("height") or 0, default=None)


@asynccontextmanager
async def open_resolver(settings, session, transport=None, retry_delay: float = 2.0):
    async with httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(60, read=300)) as http:
        src = HttpSource(http, retry_delay=retry_delay)

        async def resolve(sync: ArtifactSync, url: str, origin: Origin) -> None:
            host, key = parse_link(url)
            base = f"https://{host}"
            try:
                data = await src.get_json(f"{base}/api/recordings/{key}")
            except Forbidden as exc:
                raise NoAccess("запись закрыта или удалена") from exc
            if data.get("status") not in (None, "complete"):
                # Ошибка, а не no_access: запись ещё обрабатывается, повторим при следующем запуске
                raise LookupError(f"запись ещё обрабатывается ({data.get('status')})")

            created = datetime.fromisoformat(data["createdDate"].replace("Z", "+00:00")) if data.get("createdDate") else None
            folder = RemoteFile(
                external_key=f"tolk:{host}:{key}",
                title=data.get("title") or key,
                path="/",
                is_folder=True,
                modified_at=created,
                meta={
                    "start": created.isoformat() if created else None,
                    "duration_s": data.get("duration"),
                    "playback": f"{base}/recordings/{key}",
                    "transcription_url": (data.get("transcription") or {}).get("transcriptionUrl"),
                },
            )
            files = []
            quality = best_quality(data)
            if quality:
                height = (quality.get("size") or {}).get("height")
                name = f"video-{height}p.mp4" if height else "video.mp4"
                file_url = f"{base}{quality['fileUrl']}"
                files.append(
                    (
                        RemoteFile(f"tolk:{host}:{key}:{name}", name, f"/{name}", mime="video/mp4",
                                   size=await _size(src, file_url), modified_at=created),
                        _download(src, file_url),
                    )
                )
            duration = data.get("duration")
            end = created + timedelta(seconds=duration) if created and duration else None
            await sync.bundle(folder, files, origin, recording=Recording(created, end, duration))

        yield resolve


async def _size(src: HttpSource, url: str) -> int | None:
    # HEAD Толк не поддерживает (405): размер узнаём из ответа на запрос первого байта
    resp = await src.request("GET", url, headers={"Range": "bytes=0-0"})
    total = resp.headers.get("content-range", "").rsplit("/", 1)[-1]
    return int(total) if total.isdigit() else None


def _download(src: HttpSource, url: str):
    async def download(target: Path) -> None:
        await src.download(url, target)

    return download
