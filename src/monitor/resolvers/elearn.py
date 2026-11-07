"""Ссылки на eLearn (из чатов и из самих курсов) → модули, курсы и файлы.

Модули и курсы ищутся среди уже синхронизированного (monitor sync elearn), документы модуля
получают ещё один источник: сообщение со ссылкой. Файл по прямой ссылке (pluginfile), которого
ещё нет, скачивается: так попадают файлы, вставленные прямо в текст задания.
"""

import mimetypes
from contextlib import asynccontextmanager
from pathlib import PurePosixPath
from urllib.parse import parse_qs, quote, unquote, urlsplit

from sqlalchemy import select

from monitor.artifacts import ArtifactSync, Origin, RemoteFile
from monitor.models import Artifact, Item, Source
from monitor.resolvers.base import NoAccess

COURSE_PAGES = ("/course/view.php", "/enrol/index.php", "/user/index.php", "/grade/report/user/index.php")


def target(url: str) -> tuple[str, str] | None:
    """(вид, id): ("mod", cmid), ("course", id) или ("file", путь pluginfile)."""
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    query = parse_qs(parts.query)
    if "pluginfile.php/" in path:
        return "file", path.replace("/webservice/pluginfile.php", "/pluginfile.php", 1)
    if path.startswith("/mod/") and path.endswith("/view.php") and query.get("id"):
        return "mod", query["id"][0]
    if path in COURSE_PAGES and query.get("id"):
        return "course", query["id"][0]
    return None


@asynccontextmanager
async def open_resolver(settings, session, transport=None, retry_delay: float = 2.0):
    from monitor.connectors.elearn import open_client

    host = urlsplit(settings.elearn_url).hostname or ""
    sources = list(session.scalars(select(Source).where(Source.type == "elearn")))
    synced_courses = {int(s.config_json.get("course_id", 0)) for s in sources if s.cursor}
    known_modules = {m for s in sources for m in (s.cursor or {}).get("modules", [])}

    async with open_client(settings, session, transport) as (client, _user):

        async def resolve(sync: ArtifactSync, url: str, origin: Origin) -> None:
            if (urlsplit(url).hostname or "").lower() != host:
                raise NoAccess("ссылка не на этот eLearn")
            found = target(url)
            if found is None:
                raise LookupError("ссылка не на модуль, курс или файл eLearn")
            kind, key = found

            if kind == "course":
                if int(key) not in synced_courses:
                    raise NoAccess(f"курс {key}: вы на нём не записаны или он в архиве")
                return

            if kind == "mod":
                art = _artifact(sync, f"elearn:{host}:mod:{key}")
                if art is not None:
                    sync.add_source(art, origin)
                    return
                in_items = sync.session.scalar(select(Item.id).where(Item.thread_id == f"mod:{key}").limit(1))
                if in_items or int(key) in known_modules:
                    return  # задание, страница, форум и т. п.: содержимое уже в записях курса
                raise NoAccess("модуль не из ваших синхронизируемых курсов")

            # Файл: ключ строится из адреса, кодировка в ссылке и в API может отличаться
            candidates = [f"elearn:{host}{key}", f"elearn:{host}{quote(unquote(key), safe='/')}"]
            for art_key in candidates:
                art = _artifact(sync, art_key)
                if art is not None:
                    sync.add_source(art, origin)
                    return
            name = unquote(PurePosixPath(key).name)
            rf = RemoteFile(
                external_key=candidates[0], title=name, path=unquote(key), mime=mimetypes.guess_type(name)[0]
            )
            art = await sync.file(rf, origin, _downloader(client, url))
            error = (art.meta_json or {}).get("error", "")
            if art.status == "failed" and ("403" in error or "404" in error):
                raise NoAccess("нет доступа к файлу (он в курсе, где вас нет)")

        yield resolve


def _artifact(sync: ArtifactSync, key: str) -> Artifact | None:
    return sync.session.scalar(select(Artifact).where(Artifact.external_key == key))


def _downloader(client, url: str):
    async def download(target_path) -> None:
        await client.download(url, target_path)

    return download
