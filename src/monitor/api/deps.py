"""Общие зависимости API: сессия БД, настройки, текущий пользователь."""

from collections.abc import Iterator
from functools import lru_cache

from fastapi import Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from monitor.config import Settings, get_settings
from monitor.db import make_session_factory
from monitor.models import User


@lru_cache
def _factory() -> sessionmaker[Session]:
    return make_session_factory()


def get_session() -> Iterator[Session]:
    with _factory()() as session:
        yield session


def current_user(session: Session = Depends(get_session)) -> User:
    # Пока пользователь один и сайт открыт только на этом компьютере; вход через Telegram — в сайте v1
    user = session.scalar(select(User).order_by(User.id))
    if user is None:
        raise HTTPException(404, "В БД ещё нет данных: выполните синхронизацию")
    return user


def settings() -> Settings:
    return get_settings()
