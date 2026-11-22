"""Универсальный контракт провайдеров доступа и сессий.

Ядро (access.py, api/sources.py, scheduler.py) работает только с этим контрактом и реестром
sessions.registry, ничего не зная о конкретных платформах. Новый источник или внешняя система
со своим кодом подключается регистрацией своего AccessProvider и получает:
- отображение статуса на сайте;
- вход через браузер или токен с сайта;
- автоматическое поддержание сессии/токена в фоновом планировщике (keepalive).
"""

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from sqlalchemy.orm import Session, sessionmaker

from monitor.config import Settings


class TransientAuthError(Exception):
    """Временный сбой сети или сервера при продлении доступа.

    Не означает, что токен отозван: источник не сбрасывается в auth_expired,
    а сохранённый refresh_token остаётся нетронутым до следующей попытки.
    """


class AuthRevokedError(Exception):
    """Токен или долгоживущая сессия реально отозваны или истекли: нужен повторный вход."""


@dataclass
class AccessInfo:
    """Текущее состояние доступа для сайта и CLI (read-only, без секретов)."""

    kind: str
    title: str
    state: Literal["ok", "expired", "missing"]
    method: Literal["browser", "token", "command", "vk_login"]
    needed: bool = True
    note: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self, login_status: str = "idle", login_error: str | None = None) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "title": self.title,
            "state": self.state,
            "method": self.method,
            "note": self.note,
            "needed": self.needed,
            "login": {"status": login_status, "error": login_error},
            **self.extra,
        }


class AccessProvider(Protocol):
    """Провайдер доступа к внешнему сервису."""

    kind: str
    title: str
    method: Literal["browser", "token", "command", "vk_login"]
    sync_job: str | None  # какая задача AutoSync запускается сразу после успешного входа

    def inspect(self, session: Session, settings: Settings) -> AccessInfo | None:
        """Безопасная проверка состояния (только БД/диск, без сетевых запросов). None — не показывать."""

    async def login(self, session_factory: sessionmaker[Session], settings: Settings) -> None:
        """Интерактивный вход (например, окно браузера)."""

    async def keepalive(self, session_factory: sessionmaker[Session], settings: Settings) -> str | None:
        """Превентивное продление токена/сессии. None — нечего продлевать или не требуется."""
