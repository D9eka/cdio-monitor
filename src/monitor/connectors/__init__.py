"""Реестр коннекторов: тип источника → фабрика.

Фабрика — асинхронный контекстный менеджер: открывает общее подключение (клиент, HTTP-сессию)
и отдаёт функцию «источник → коннектор». Новый источник = новый файл здесь и строка в реестре.
"""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from monitor.config import Settings
from monitor.connectors.base import Connector
from monitor.models import Source

ConnectorFactory = Callable[[Settings], AbstractAsyncContextManager[Callable[[Source], Connector]]]


def get_factory(source_type: str) -> ConnectorFactory:
    if source_type == "telegram":
        from monitor.connectors.telegram import connector_factory

        return connector_factory
    raise KeyError(f"Неизвестный тип источника: {source_type}")
