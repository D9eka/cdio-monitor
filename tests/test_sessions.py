"""Тесты универсального слоя доступов и автопродления (src/monitor/sessions/)."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import time

from cryptography.fernet import Fernet
import httpx
import pytest

from monitor import access
from monitor.config import Settings
from monitor.connectors.vk_auth import VK_OAUTH, save_app
from monitor.db import Base, make_engine, make_session_factory
from monitor.scheduler import keepalive_tokens
from monitor.sessions import (
    AccessInfo,
    AuthRevokedError,
    BrowserCookieSession,
    CookieSessionExpired,
    OAuthRefreshStore,
    TransientAuthError,
    register_provider,
    unregister_provider,
)
from monitor.sources_config import ensure_owner


@pytest.fixture
def db(tmp_path):
    engine = make_engine(f"sqlite:///{(tmp_path / 'sess.db').as_posix()}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", secret_key=Fernet.generate_key().decode())
    with factory() as s:
        ensure_owner(s, None)
        s.commit()
    yield factory, settings
    engine.dispose()


def test_oauth_store_concurrent_refresh_runs_once(db):
    factory, settings = db
    calls = []

    def refresh_fn(token, session, cfg, http):
        calls.append(token["refresh_token"])
        time.sleep(0.05)  # гарантируем перекрытие потоков
        return {
            "access_token": "at-2",
            "refresh_token": "rt-2",
            "expires_at": time.time() + 3600,
        }

    store = OAuthRefreshStore("demo_oauth", "user", refresh_fn, leeway_s=600, retry_delay=0)
    with factory() as s:
        store.save(s, settings, {"access_token": "at-1", "refresh_token": "rt-1", "expires_at": time.time() - 10})
        s.commit()

    def worker():
        with factory() as s:
            return store.get_access_token(s, settings)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: worker(), range(4)))

    assert results == ["at-2", "at-2", "at-2", "at-2"]
    assert calls == ["rt-1"]  # одноразовый refresh_token отправлен ровно 1 раз


def test_oauth_store_transient_network_error_preserves_refresh_token(db):
    factory, settings = db
    fail = {"on": True}

    def refresh_fn(token, session, cfg, http):
        if fail["on"]:
            raise httpx.ConnectTimeout("vpn blip")
        return {"access_token": "at-ok", "refresh_token": "rt-ok", "expires_at": time.time() + 3600}

    store = OAuthRefreshStore("demo_net", "user", refresh_fn, max_retries=2, retry_delay=0)
    with factory() as s:
        store.save(s, settings, {"access_token": "at-old", "refresh_token": "rt-1", "expires_at": time.time() - 50})
        s.commit()

    with factory() as s:
        with pytest.raises(TransientAuthError):
            store.get_access_token(s, settings, raise_transient=True)
        meta = store.inspect_meta(s, settings)
        assert meta["revoked"] is False and meta["has_refresh"] is True and "сеть" in (meta["last_error"] or "")

    # Сеть вернулась: сохранённый refresh_token успешно отрабатывает
    fail["on"] = False
    with factory() as s:
        assert store.get_access_token(s, settings, raise_transient=True) == "at-ok"
        assert store.inspect_meta(s, settings)["last_error"] is None


def test_oauth_store_revoked_marks_expired(db):
    factory, settings = db
    calls = 0

    def refresh_fn(token, session, cfg, http):
        nonlocal calls
        calls += 1
        raise AuthRevokedError("invalid_grant")

    store = OAuthRefreshStore("demo_rev", "user", refresh_fn, retry_delay=0)
    with factory() as s:
        store.save(s, settings, {"access_token": "at-1", "refresh_token": "rt-1", "expires_at": time.time() - 10})
        s.commit()

    with factory() as s:
        assert store.get_access_token(s, settings) is None
        assert store.get_access_token(s, settings) is None  # повторно не долбит сервер
        meta = store.inspect_meta(s, settings)
        assert calls == 1 and meta["revoked"] is True and "invalid_grant" in meta["last_error"]


def test_browser_cookie_session_persists_set_cookie_and_silent_refresh(db, monkeypatch):
    factory, settings = db
    sess_mgr = BrowserCookieSession(
        cred_kind="site_cookies",
        cred_name="https://portal.example",
        profile_name="portal",
        base_url="https://portal.example",
        login_url="https://portal.example/login",
        cookie_filter=lambda d: "portal.example" in d,
        is_logged_in=lambda page: asyncio.sleep(0, result=True),
        ping_path="/me",
    )
    # Имитируем существующий постоянный профиль
    prof = sess_mgr.profile_dir(settings)
    prof.mkdir(parents=True, exist_ok=True)
    (prof / "Cookies").write_bytes(b"x")

    initial = json.dumps([{"name": "SID", "value": "old", "domain": "portal.example", "path": "/"}])
    with factory() as s:
        sess_mgr.save_cookies(s, settings, initial)
        s.commit()

    # 1) Сервер присылает обновлённую Set-Cookie — она должна сохраниться в БД
    def handler_update(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="ok", headers={"Set-Cookie": "SID=rotated; Path=/; Domain=portal.example"})

    async def call_ok(http: httpx.AsyncClient) -> str:
        r = await http.get("https://portal.example/me")
        return r.text

    with factory() as s:
        res = asyncio.run(sess_mgr.run_with_refresh(s, settings, call_ok, transport=httpx.MockTransport(handler_update)))
        s.commit()
        assert res == "ok"
        saved = json.loads(sess_mgr.get_cookies(s, settings))
        assert any(c["name"] == "SID" and c["value"] == "rotated" for c in saved)

    # 2) Сервер возвращает 401 на старую куку -> silent_refresh выдаёт новую -> повторный запрос успешен
    refreshed = json.dumps([{"name": "SID", "value": "fresh_sso", "domain": "portal.example", "path": "/"}])

    async def fake_silent(cfg, channel="auto", timeout=30):
        return refreshed

    monkeypatch.setattr(sess_mgr, "silent_refresh", fake_silent)

    def handler_expired_then_ok(req: httpx.Request) -> httpx.Response:
        if "SID=fresh_sso" in req.headers.get("cookie", ""):
            return httpx.Response(200, text="recovered")
        return httpx.Response(401)

    async def call_checked(http: httpx.AsyncClient) -> str:
        r = await http.get("https://portal.example/me")
        if r.status_code == 401:
            raise CookieSessionExpired("expired")
        return r.text

    with factory() as s:
        res = asyncio.run(
            sess_mgr.run_with_refresh(s, settings, call_checked, transport=httpx.MockTransport(handler_expired_then_ok))
        )
        s.commit()
        assert res == "recovered"
        saved = json.loads(sess_mgr.get_cookies(s, settings))
        assert any(c["value"] == "fresh_sso" for c in saved)


def test_custom_external_provider_plugs_into_access_and_scheduler(db):
    factory, settings = db
    pinged = []

    class CustomExternalProvider:
        kind = "custom_ext"
        title = "Внешняя система"
        method = "browser"
        sync_job = None

        def inspect(self, session, cfg):
            return AccessInfo(self.kind, self.title, "ok", self.method, needed=True, note="внешний модуль")

        async def login(self, session_factory, cfg):
            pass

        async def keepalive(self, session_factory, cfg):
            pinged.append(True)
            return "ок"

    register_provider(CustomExternalProvider())
    try:
        with factory() as s:
            rows = access.status(s, settings)
        assert any(r["kind"] == "custom_ext" and r["note"] == "внешний модуль" for r in rows)
        summary = keepalive_tokens(settings, factory)
        assert pinged == [True] and "custom_ext: ок" in summary
    finally:
        unregister_provider("custom_ext")


def test_vk_user_provider_warns_when_missing_wall_scope(db):
    factory, settings = db
    with factory() as s:
        save_app(s, settings, "123456")
        VK_OAUTH.save(s, settings, {
            "access_token": "at",
            "refresh_token": "rt",
            "expires_at": time.time() + 3600,
            "scope": "vkid.personal_info",
        })
        s.commit()
        rows = access.status(s, settings)
    vk_u = next(r for r in rows if r["kind"] == "vk_user")
    assert vk_u["state"] == "ok"
    assert "без права «Стена»" in (vk_u["note"] or "")


def test_parse_manual_lk_cookies():
    from monitor.lk.client import parse_manual_cookies

    raw = json.loads(parse_manual_cookies("my_jwt_token_value"))
    assert raw == [{"name": "keycloakAccessToken", "value": "my_jwt_token_value", "domain": "istudent.urfu.ru", "path": "/"}]

    header = json.loads(parse_manual_cookies("Cookie: PHPSESSID=abc123; keycloakAccessToken=tok456; other=ignored"))
    assert {c["name"]: c["value"] for c in header} == {"PHPSESSID": "abc123", "keycloakAccessToken": "tok456"}

    as_list = json.loads(parse_manual_cookies('[{"name":"keycloakAccessToken","value":"x","domain":"istudent.urfu.ru"}]'))
    assert as_list[0]["value"] == "x"

    with pytest.raises(ValueError):
        parse_manual_cookies("   ")
    with pytest.raises(ValueError):
        parse_manual_cookies("foo=bar")


def test_vk_in_browser_oauth_and_access_endpoints(db, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from fastapi.testclient import TestClient

    from monitor.api import deps
    from monitor.api.app import app
    from monitor.connectors import vk_auth
    from monitor.lk.client import COOKIES_KIND, LK_URL
    from monitor.secrets import get_secret
    from monitor.sources_config import ensure_owner

    factory, settings = db

    def session_override():
        with factory() as session:
            yield session

    app.dependency_overrides[deps.get_session] = session_override
    app.dependency_overrides[deps.settings] = lambda: settings

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, data=None):
            assert data["grant_type"] == "authorization_code"
            assert data["client_id"] == "54895852"
            return httpx.Response(200, json={
                "access_token": "vk_web_access",
                "refresh_token": "vk_web_refresh",
                "expires_in": 3600,
                "user_id": 42,
                "scope": "wall video groups",
            })

    monkeypatch.setattr(vk_auth.httpx, "AsyncClient", FakeAsyncClient)

    try:
        client = TestClient(app)

        # 1. Start VK in-browser OAuth (local mode -> https://localhost, which VK ID accepts)
        r = client.get("/api/access/vk_user/start", params={"app_id": "54895852"}, follow_redirects=False)
        assert r.status_code == 302
        loc = r.headers["location"]
        assert loc.startswith("https://id.vk.com/authorize?")
        q = parse_qs(urlsplit(loc).query)
        state = q["state"][0]
        assert q["client_id"] == ["54895852"]
        assert q["redirect_uri"] == ["https://localhost"]

        # 2. Finish via pasted redirected URL (https://localhost/?code=...&state=...)
        r2 = client.post(
            "/api/access/vk_user/finish",
            json={"url": f"https://localhost/?code=auth_code_1&state={state}&device_id=dev1"},
        )
        assert r2.status_code == 200 and r2.json()["ok"] is True
        with factory() as s:
            meta = vk_auth.token_info(s, settings)
            assert meta is not None and meta["has_wall"] and meta["has_refresh"]

        # 2b. Callback route also works directly (when PUBLIC_URL is HTTPS)
        r_cb_start = client.get("/api/access/vk_user/start", follow_redirects=False)
        state2 = parse_qs(urlsplit(r_cb_start.headers["location"]).query)["state"][0]
        r_cb = client.get(
            "/api/access/vk_user/callback",
            params={"code": "auth_code_2", "state": state2, "device_id": "dev2"},
            follow_redirects=False,
        )
        assert r_cb.status_code == 302 and r_cb.headers["location"] == "/sources?vk=ok"

        # 3. Invalid/expired state redirects with error
        r3 = client.get("/api/access/vk_user/callback", params={"code": "x", "state": "bogus"}, follow_redirects=False)
        assert r3.status_code == 302
        assert "/sources?vk_error=" in r3.headers["location"]

        # 4. Manual LK cookies endpoint
        r4 = client.put("/api/access/lk", json={"cookies": "keycloakAccessToken=manual_lk_tok"})
        assert r4.status_code == 200
        with factory() as s:
            raw = get_secret(s, settings, ensure_owner(s, settings.owner_tg_id).id, COOKIES_KIND, LK_URL)
            assert raw is not None and "manual_lk_tok" in raw

        # 5. Reset stuck login state
        access.LOGINS.state("lk").status = "running"
        r5 = client.post("/api/access/lk/reset")
        assert r5.status_code == 200 and r5.json()["status"] == "idle"
        assert access.LOGINS.state("lk").status == "idle"
    finally:
        app.dependency_overrides.clear()
