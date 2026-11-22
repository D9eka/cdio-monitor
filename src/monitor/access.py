"""Доступы к источникам: фасад поверх универсального реестра monitor.sessions.

Конкретные сервисы не зашиты здесь: status() и start_login() работают со всеми провайдерами,
зарегистрированными в monitor.sessions.registry (встроенными и внешними).
"""

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
import logging
import threading

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from monitor.config import Settings
from monitor.models import Source
from monitor.secrets import check_key, put_secret
from monitor.sessions.registry import get_provider, list_providers
from monitor.sources_config import ensure_owner

log = logging.getLogger(__name__)


@dataclass
class LoginState:
    status: str = "idle"  # idle / running / done / failed
    error: str | None = None
    started_at: datetime | None = None


@dataclass
class Logins:
    """Входы, запущенные с сайта: по одному на доступ, статус опрашивает страница."""

    states: dict[str, LoginState] = field(default_factory=dict)

    def state(self, kind: str) -> LoginState:
        return self.states.setdefault(kind, LoginState())


LOGINS = Logins()


def status(session: Session, settings: Settings) -> list[dict]:
    """Доступы из реестра провайдеров: ok / expired / missing (без сетевых вызовов)."""
    out = []
    for provider in list_providers():
        info = provider.inspect(session, settings)
        if info is None:
            continue
        login = LOGINS.state(info.kind)
        out.append(info.as_dict(login.status, login.error))
    return out


def problems(session: Session, settings: Settings) -> list[dict]:
    return [a for a in status(session, settings) if a["state"] != "ok" and a["needed"]]


def save_vk_token(session: Session, settings: Settings, token: str) -> None:
    from monitor.connectors.vk import TOKEN_KIND, TOKEN_NAME, check_token

    check_key(settings)
    problem = check_token(token)
    if problem:
        raise ValueError(problem)
    put_secret(session, settings, ensure_owner(session, settings.owner_tg_id).id, TOKEN_KIND, TOKEN_NAME, token.strip())
    for s in session.scalars(select(Source).where(Source.type == "vk", Source.last_status == "auth_expired")):
        s.last_status = None


def start_login(kind: str, settings: Settings, factory: sessionmaker[Session], on_done=None) -> LoginState:
    """Вход в окне браузера в фоне для любого зарегистрированного провайдера."""
    provider = get_provider(kind)
    if provider is None or provider.method not in ("browser", "vk_login"):
        raise ValueError(f"С сайта так не войти: {kind}")
    state = LOGINS.state(kind)
    if state.status == "running":
        return state
    check_key(settings)  # без ключа шифрования сохранить вход некуда: сразу понятная ошибка
    state.status, state.error, state.started_at = "running", None, datetime.now(UTC)

    def run():
        try:
            asyncio.run(provider.login(factory, settings))
            state.status = "done"
            if on_done:
                on_done(kind)
        except Exception as exc:
            log.exception("Вход %s не выполнен", kind)
            state.status, state.error = "failed", str(exc)[:300]

    threading.Thread(target=run, daemon=True).start()
    return state
