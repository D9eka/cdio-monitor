"""Реестр коннекторов: тип источника → фабрика.

Фабрика — асинхронный контекстный менеджер: открывает общее подключение (клиент, HTTP-сессию)
и отдаёт сеанс с методом connector(source). Необязательные расширения, которые ядро вызывает,
если они есть:
- сеанс: async discover(session, cfg) -> list[Source] — источник сам находит свои ленты (курсы eLearn);
- коннектор: async deadlines() -> list[DeadlineIn] — сроки источника (полный список), см. deadlines.py;
- коннектор: async sync_files(sync, source) — файлы источника через общий ArtifactSync.
- коннектор: async describe() -> dict — что нашлось по введённым данным (название группы), для сайта.
Новый источник = новый файл здесь и строка в реестре TYPES. Если у файла есть модель Fields, источник
этого типа можно добавить с сайта: форма строится по её полям.
"""

import importlib
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.orm import Session

from monitor.config import Settings
from monitor.connectors.base import Connector
from monitor.models import Source


class ConnectorSession(Protocol):
    def connector(self, source: Source) -> Connector: ...


ConnectorFactory = Callable[[Settings, Session], AbstractAsyncContextManager[ConnectorSession]]


@dataclass(frozen=True)
class SourceType:
    type: str
    title: str
    module: str
    # Как получить доступ: browser — вход в окне браузера, token — ключ в «Доступах», command — команда
    access: str | None = None
    help: str = ""


TYPES: dict[str, SourceType] = {t.type: t for t in [
    SourceType("telegram", "Telegram", "monitor.connectors.telegram", "command",
               "Чат из Telegram. Пока нет ключей API, новое загружается экспортом Telegram Desktop."),
    SourceType("elearn", "eLearn", "monitor.connectors.elearn", "browser",
               "Курсы eLearn находятся сами после входа."),
    SourceType("vk", "ВКонтакте", "monitor.connectors.vk", "token",
               "Открытая группа: посты со стены и видео из раздела «Видео»."),
]}


def get_factory(source_type: str) -> ConnectorFactory:
    if source_type not in TYPES:
        raise KeyError(f"Неизвестный тип источника: {source_type}")
    return importlib.import_module(TYPES[source_type].module).connector_factory


def fields_model(source_type: str):
    """Поля формы «Добавить источник» (pydantic-модель Fields коннектора) или None, если с сайта не добавить."""
    if source_type not in TYPES:
        return None
    if source_type == "telegram":
        from monitor.connectors.telegram_export import Fields

        return Fields
    return getattr(importlib.import_module(TYPES[source_type].module), "Fields", None)
