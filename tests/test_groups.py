"""Группа со старостой: вход по куке, приглашение, права, личные правки и «предложить группе», вход через VK ID."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select

from monitor import auth
from monitor.api import deps
from monitor.api.app import app
from monitor.config import Settings
from monitor.db import Base, make_engine, make_session_factory
from monitor.models import Event, Membership, Source, Task, User
from monitor.sources_config import ensure_owner

PUBLIC = "https://pc.example.ts.net"


@pytest.fixture
def env(tmp_path):
    engine = make_engine(f"sqlite:///{(tmp_path / 'g.db').as_posix()}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", public_url=PUBLIC,
                        secret_key=Fernet.generate_key().decode())
    with factory() as s:
        owner = ensure_owner(s, None)
        owner.name = "Староста"
        group = auth.ensure_group(s, owner)
        student = User(vk_id=111, name="Студент", settings_json={})
        s.add(student)
        s.flush()
        src = Source(user_id=owner.id, type="telegram", name="Чат")
        s.add(src)
        start = datetime.now(UTC) + timedelta(days=2)
        s.add(Event(user_id=owner.id, source_id=None, kind="class", title="ПСИ", starts_at=start,
                    ends_at=start + timedelta(minutes=90), meta_json={}))
        s.add(Task(user_id=owner.id, title="Эссе", status="open", deadline=start + timedelta(days=3), meta_json={}))
        invite = auth.create_invite(s, group, owner)
        s.commit()
        ids = {"owner": owner.id, "student": student.id, "invite": invite.code, "group": group.id}

    def session_override():
        with factory() as session:
            yield session

    app.dependency_overrides[deps.get_session] = session_override
    app.dependency_overrides[deps.settings] = lambda: settings
    client = TestClient(app, base_url=PUBLIC, headers={"origin": PUBLIC})
    yield client, factory, settings, ids
    app.dependency_overrides.clear()
    engine.dispose()


def login(client, settings, factory, user_id):
    with factory() as s:
        client.cookies.set(auth.SESSION_COOKIE, auth.session_token(settings, s.get(User, user_id)))


def test_without_login_api_is_closed(env):
    client, *_ = env
    assert client.get("/api/tasks").status_code == 401
    assert client.get("/api/files/1").status_code == 401
    assert client.get("/api/me").json()["user"] is None
    client.cookies.set(auth.SESSION_COOKIE, "forged.signature")
    assert client.get("/api/tasks").status_code == 401


def test_invite_join_and_roles(env):
    client, factory, settings, ids = env
    login(client, settings, factory, ids["student"])
    assert client.get("/api/tasks").json()["detail"] == "no_group"  # вошёл, но ещё не в группе
    assert client.post(f"/api/join/{ids['invite']}").json()["role"] == "student"
    assert client.post(f"/api/join/{ids['invite']}").status_code == 200  # повторный переход не ломает
    me = client.get("/api/me").json()
    assert me["role"] == "student" and me["group"]["name"] == "Моя группа"
    # Студент не трогает источники, доступы, обновление и статусы курсов
    assert client.post("/api/sources", json={"type": "vk", "fields": {"group": "x"}}).status_code == 403
    assert client.post("/api/sync").status_code == 403
    assert client.get("/api/access").json() == []
    assert "invites" not in client.get("/api/group").json()
    # Без своего адреса в Origin изменения не принимаются
    assert client.post("/api/sync", headers={"origin": "https://evil.example"}).status_code == 403


def test_expired_invite(env):
    client, factory, settings, ids = env
    with factory() as s:
        invite = auth.create_invite(s, s.get(auth.Group, ids["group"]), s.get(User, ids["owner"]), days=1)
        invite.expires_at = datetime.now(UTC) - timedelta(hours=1)
        s.commit()
        code = invite.code
    login(client, settings, factory, ids["student"])
    assert "просрочено" in client.post(f"/api/join/{code}").json()["detail"]


def test_personal_edits_and_proposal_flow(env):
    client, factory, settings, ids = env
    login(client, settings, factory, ids["student"])
    client.post(f"/api/join/{ids['invite']}")
    [task] = client.get("/api/tasks").json()
    new_deadline = (datetime.now(UTC) + timedelta(days=10)).replace(microsecond=0)

    # Студент меняет срок и отмечает «сделано» только у себя
    mine = client.patch(f"/api/tasks/{task['id']}", json={"deadline": new_deadline.isoformat(), "status": "done"}).json()
    assert mine["status"] == "done" and set(mine["mine"]) == {"deadline", "status"}
    with factory() as s:
        assert s.get(Task, task["id"]).status == "open"  # у группы без изменений
    # Шаги и поля группы — только ответственный
    assert client.post(f"/api/tasks/{task['id']}/steps", json={"text": "x"}).status_code == 403

    # Пару отменил у себя: у студента «отменена», у старосты нет
    [pair] = client.get("/api/schedule?days=14").json()["pairs"]
    assert client.post(f"/api/schedule/{pair['id']}/cancel", json={}).json()["personal"] is True
    assert client.get("/api/schedule?days=14").json()["pairs"][0]["status"] == "cancelled"

    # Предложил группе новый срок
    proposal = client.post("/api/changes", json={"target": "task", "target_id": task["id"],
                                                 "fields": {"deadline": new_deadline.isoformat()}}).json()
    assert proposal["status"] == "open" and proposal["author"]["name"] == "Студент"

    login(client, settings, factory, ids["owner"])
    assert client.get("/api/schedule?days=14").json()["pairs"][0]["status"] == "ok"
    group = client.get("/api/group").json()
    assert [r["id"] for r in group["requests"]] == [proposal["id"]] and len(group["members"]) == 2
    client.post(f"/api/changes/{proposal['id']}/accept")
    with factory() as s:
        assert s.get(Task, task["id"]).deadline.replace(tzinfo=UTC) == new_deadline  # теперь у всей группы

    login(client, settings, factory, ids["student"])
    after = client.get(f"/api/tasks/{task['id']}").json()
    assert after["mine"] == ["status"]  # срок снова «как у группы», своё «сделано» осталось


def test_profile_name_survives_next_login(env):
    client, factory, settings, ids = env
    login(client, settings, factory, ids["student"])
    assert client.patch("/api/me", json={"name": "Даня"}).json()["name"] == "Даня"
    with factory() as s:
        auth.upsert_user(s, auth.VkProfile(111, "Даниил Иванов", "https://vk/photo.jpg"))
        s.commit()
        assert s.scalar(select(User).where(User.vk_id == 111)).name == "Даня"


def test_vk_id_login_flow(env):
    client, factory, settings, ids = env
    url, cookie = auth.start_login(settings, "54000000", "/join/abc")
    assert "redirect_uri=https%3A%2F%2Fpc.example.ts.net%2Fauth%2Fvk%2Fcallback" in url
    state = auth.unsign(settings, cookie)["state"]

    def handler(request):
        if request.url.path.endswith("/oauth2/auth"):
            return httpx.Response(200, json={"access_token": "t", "user_id": 222})
        return httpx.Response(200, json={"user": {"user_id": 222, "first_name": "Анна", "last_name": "Ли",
                                                  "avatar": "https://vk/a.jpg"}})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await auth.finish_login(settings, "54000000", cookie, "code", state, "dev", http)

    profile, next_path = asyncio.run(go())
    assert (profile.vk_id, profile.name, next_path) == (222, "Анна Ли", "/join/abc")
    with pytest.raises(auth.AuthError):
        asyncio.run(auth.finish_login(settings, "54000000", cookie, "code", "чужой state", "dev"))
    assert auth._safe_next("//evil.com") == "/" and auth._safe_next("https://evil.com") == "/"


def test_local_mode_unchanged(env, tmp_path):
    client, factory, settings, ids = env
    app.dependency_overrides[deps.settings] = lambda: Settings(_env_file=None, data_dir=tmp_path / "d2")
    local = TestClient(app)
    assert local.get("/api/tasks").status_code == 200  # без PUBLIC_URL вход не нужен, как раньше
    assert local.get("/api/me").json()["role"] == "steward"
