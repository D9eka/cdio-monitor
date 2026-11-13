"""Контракт коннектора. Ядро работает только с ним и ничего не знает о конкретных источниках."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol


class Status(StrEnum):
    OK = "ok"
    AUTH_EXPIRED = "auth_expired"
    NO_ACCESS = "no_access"
    ERROR = "error"


@dataclass
class RawAttachment:
    """Вложение: пока только метаданные, без скачивания."""

    kind: str  # photo / document / video / voice / audio
    file_name: str | None = None
    mime: str | None = None
    size: int | None = None
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class RawItem:
    """Запись из источника в едином виде, до сохранения в БД."""

    external_id: str
    created_at: datetime
    text: str | None = None
    html: str | None = None  # разметка поста, если источник её даёт; очищается при сохранении
    author: str | None = None
    author_id: str | None = None
    url: str | None = None
    reply_to_external_id: str | None = None
    thread_id: str | None = None  # тема форума / ветка
    # Ключ версий одного поста: правка приходит новой записью с тем же ключом (задание eLearn)
    revision_key: str | None = None
    edited_at: datetime | None = None  # правка на месте без прежнего текста (Telegram)
    attachments: list[RawAttachment] = field(default_factory=list)
    # URL, которых нет в тексте (скрытые ссылки в разметке и т. п.)
    extra_urls: list[str] = field(default_factory=list)
    raw: dict[str, Any] | None = None


class Connector(Protocol):
    type: str

    async def fetch_new(self, cursor: dict | None) -> tuple[list[RawItem], dict]: ...

    async def health(self) -> Status: ...
