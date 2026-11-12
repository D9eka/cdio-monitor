"""Реестр коннекторов: тип источника → фабрика.

Фабрика — асинхронный контекстный менеджер: открывает общее подключение (клиент, HTTP-сессию)
и отдаёт сеанс с методом connector(source). Необязательные расширения, которые ядро вызывает,
если они есть:
- сеанс: async discover(session, cfg) -> list[Source] — источник сам находит свои ленты (курсы eLearn);
- коннектор: async deadlines() -> list[DeadlineIn] — сроки источника (полный список), см. deadlines.py;
- коннектор: async sync_files(sync, source) — файлы источника через общий ArtifactSync.
Новый источник = новый файл здесь и строка в реестре.
"""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from sqlalchemy.orm import Session

from monitor.config import Settings
from monitor.connectors.base import Connector
from monitor.models import Source


class ConnectorSession(Protocol):
    def connector(self, source: Source) -> Connector: ...


ConnectorFactory = Callable[[Settings, Session], AbstractAsyncContextManager[ConnectorSession]]


def get_factory(source_type: str) -> ConnectorFactory:
    if source_type == "telegram":
        from monitor.connectors.telegram import connector_factory

        return connector_factory
    if source_type == "elearn":
        from monitor.connectors.elearn import connector_factory

        return connector_factory
    raise KeyError(f"Неизвестный тип источника: {source_type}")
