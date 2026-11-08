"""Контракт резолвера ссылок: ссылка из сообщения → документы.

Новый источник со ссылками = модуль в resolvers/ с функцией open_resolver и строка в RESOLVERS
(resolvers/__init__.py). Ядро выбирает ссылки, пишет статусы и транзакции; резолвер только
раскрывает одну ссылку через ArtifactSync (папки, файлы, версии, изменения).
"""

from contextlib import AbstractAsyncContextManager
from typing import Protocol

import httpx
from sqlalchemy.orm import Session

from monitor.artifacts import ArtifactSync, Origin
from monitor.config import Settings


class NoAccess(Exception):
    """Ссылка закрыта, удалена или ведёт туда, куда у нас нет доступа. Статус no_access."""


class NotARecording(Exception):
    """Ссылка ведёт не на содержимое, а, например, на комнату встречи. Статус skipped, не повторяется."""


class Resolve(Protocol):
    async def __call__(self, sync: ArtifactSync, url: str, origin: Origin) -> None: ...


class OpenResolver(Protocol):
    """Открывает общее на прогон (HTTP-клиент, токен) и отдаёт функцию раскрытия одной ссылки."""

    def __call__(
        self,
        settings: Settings,
        session: Session,
        transport: httpx.AsyncBaseTransport | None = None,
        retry_delay: float = 2.0,
    ) -> AbstractAsyncContextManager[Resolve]: ...
