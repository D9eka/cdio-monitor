"""Общие зависимости API: сессия БД, настройки, кто смотрит и чьи данные показывать.

- viewer: кто вошёл (или владелец базы, если сайт только для этого ПК), его группа и роль.
- current_user: владелец данных группы. Общие источники, пары, сроки и задачи хранятся под ним,
  поэтому все чтения «общего» по-прежнему идут через current_user.
- require_steward: менять общее (источники, доступы, курсы, правки для всех) может только ответственный.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session, sessionmaker

from monitor import auth
from monitor.config import Settings, get_settings
from monitor.db import make_session_factory
from monitor.models import Group, User


@lru_cache
def _factory() -> sessionmaker[Session]:
    return make_session_factory()


def get_session() -> Iterator[Session]:
    with _factory()() as session:
        yield session


def settings() -> Settings:
    return get_settings()


@dataclass
class Viewer:
    user: User  # кто смотрит
    group: Group
    role: str  # steward / student
    owner: User  # владелец данных группы

    @property
    def steward(self) -> bool:
        return self.role == "steward"

    @property
    def personal(self) -> bool:
        """Правки этого человека — только для него (участник), а не для всей группы."""
        return not self.steward


def logged_in(request: Request, session: Session = Depends(get_session), cfg: Settings = Depends(settings)) -> User:
    """Кто вошёл. Без PUBLIC_URL сайт только для этого ПК: это владелец базы."""
    if not auth.public(cfg):
        user = auth.owner(session)
        if user is None:
            raise HTTPException(404, "В БД ещё нет данных: выполните синхронизацию")
        return user
    data = auth.unsign(cfg, request.cookies.get(auth.SESSION_COOKIE))
    user = session.get(User, data["uid"]) if data else None
    if user is None:
        raise HTTPException(401, "Нужно войти")
    return user


def viewer(user: User = Depends(logged_in), session: Session = Depends(get_session),
           cfg: Settings = Depends(settings)) -> Viewer:
    if not auth.public(cfg):
        group = auth.ensure_group(session, user)
        session.commit()
        return Viewer(user, group, "steward", user)
    m = auth.membership(session, user)
    if m is None:
        raise HTTPException(403, "no_group")
    group = session.get(Group, m.group_id)
    return Viewer(user, group, m.role, session.get(User, group.owner_id))


def current_user(v: Viewer = Depends(viewer)) -> User:
    return v.owner


def require_steward(v: Viewer = Depends(viewer)) -> Viewer:
    if not v.steward:
        raise HTTPException(403, "Это может только ответственный за группу")
    return v
