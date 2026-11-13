"""ВКонтакте без сети: ответы API подменены. Посты, вложения, репост, закреплённый пост, курсор, видео группы."""

import asyncio
import json
from urllib.parse import parse_qs

import httpx
from sqlalchemy import select

from monitor.config import Settings
from monitor.connectors import vk
from monitor.connectors.base import Status
from monitor.ingest import store_batch
from monitor.models import Item, Link, Source
from monitor.sources_config import ensure_owner

GROUP = {"id": 123, "name": "Системная инженерия УрФУ", "screen_name": "se_urfu", "is_closed": 0}
PHOTO = {"type": "photo", "photo": {"sizes": [{"width": 130, "height": 100, "url": "https://sun.userapi.com/s.jpg"},
                                               {"width": 1280, "height": 960, "url": "https://sun.userapi.com/big.jpg"}]}}
VIDEO = {"type": "video", "video": {"owner_id": -123, "id": 456}}
DOC = {"type": "doc", "doc": {"url": "https://vk.com/doc-123_9?hash=x", "title": "Задание.pdf"}}
POSTS = [
    {"id": 1, "date": 1600000000, "text": "Старый закреплённый", "is_pinned": 1},
    {"id": 12, "date": 1762900000, "text": "Лекция 5: запись и слайды", "attachments": [VIDEO, PHOTO], "edited": 1762903600},
    {"id": 11, "date": 1762800000, "text": "", "copy_history": [{"text": "Конференция по ИИ", "attachments": [DOC]}]},
    {"id": 10, "date": 1762700000, "text": "Домашнее задание к пятнице https://forms.yandex.ru/u/abc"},
]
VIDEOS = [{"id": 456, "date": 1762900000, "title": "Лекция 5", "duration": 5400},
          {"id": 457, "date": 1762950000, "title": "Лекция 6", "description": "Онтологии", "duration": 5000}]


def api(posts=POSTS, videos=VIDEOS, error=None, calls=None):
    def handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        params = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if calls is not None:
            calls.append((method, params))
        if error:
            return httpx.Response(200, json={"error": {"error_code": error, "error_msg": "fail"}})
        if method == "groups.getById":
            return httpx.Response(200, json={"response": {"groups": [GROUP]}})
        if method == "wall.get":
            offset = int(params.get("offset", 0))
            return httpx.Response(200, json={"response": {"count": len(posts), "items": posts[offset:offset + 100]}})
        if method == "video.get":
            return httpx.Response(200, json={"response": {"count": len(videos), "items": videos}})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def source(session, group="https://vk.com/se_urfu") -> Source:
    user = ensure_owner(session, None)
    src = Source(user_id=user.id, type="vk", name="ВК", config_json={"group": group, "origin": "site"})
    session.add(src)
    session.flush()
    return src


def fetch(session, src, transport, cursor=None):
    settings = Settings(_env_file=None, vk_service_token="t")

    async def go():
        async with vk.connector_factory(settings, None, transport=transport) as cs:
            c = cs.connector(src)
            return await c.health(), await c.fetch_new(cursor)

    return asyncio.run(go())


def test_group_ref():
    assert vk.group_ref("https://vk.com/se_urfu") == "se_urfu"
    assert vk.group_ref("vk.com/club123") == "123"
    assert vk.group_ref("@se_urfu") == "se_urfu"
    assert vk.group_ref("-123") == "123"
    assert vk.group_ref("https://vk.com/public777?w=wall") == "777"


def test_posts_attachments_repost_and_videos(session):
    src = source(session)
    status, (items, cursor) = fetch(session, src, api())
    assert status == Status.OK
    assert cursor == {"last_post_id": 12, "last_video_id": 457, "group_id": 123}
    by_id = {i.external_id: i for i in items}
    assert set(by_id) == {"wall-123_1", "wall-123_10", "wall-123_11", "wall-123_12", "video-123_456", "video-123_457"}
    lecture = by_id["wall-123_12"]
    assert lecture.url == "https://vk.com/wall-123_12" and lecture.edited_at is not None
    assert lecture.extra_urls == ["https://vk.com/video-123_456", "https://sun.userapi.com/big.jpg"]
    repost = by_id["wall-123_11"]
    assert repost.text == "Репост:\nКонференция по ИИ" and repost.extra_urls == ["https://vk.com/doc-123_9?hash=x"]
    assert by_id["video-123_457"].text == "Лекция 6\n\nОнтологии" and by_id["video-123_457"].thread_id == "videos"
    assert [i.created_at for i in items] == sorted(i.created_at for i in items)

    store_batch(session, src, items, cursor)
    links = {link.url: link.kind for link in session.scalars(select(Link))}
    assert links["https://vk.com/video-123_456"] == "video" and links["https://forms.yandex.ru/u/abc"] == "other"


def test_cursor_takes_only_new_and_pinned_does_not_stop(session):
    src = source(session)
    newer = [POSTS[0], {"id": 13, "date": 1763000000, "text": "Новое"}] + POSTS[1:]
    _, (items, cursor) = fetch(session, src, api(posts=newer), {"last_post_id": 12, "last_video_id": 457})
    assert [i.external_id for i in items] == ["wall-123_13"] and cursor["last_post_id"] == 13

    _, (items, _) = fetch(session, src, api(), {"last_post_id": 12, "last_video_id": 457})
    assert items == []


def test_bad_token_and_closed_group(session):
    src = source(session)
    status, _ = asyncio.run(_health(src, api(error=5)))
    assert status == Status.AUTH_EXPIRED
    status, _ = asyncio.run(_health(src, api(error=15)))
    assert status == Status.NO_ACCESS


async def _health(src, transport):
    async with vk.connector_factory(Settings(_env_file=None, vk_service_token="t"), None, transport=transport) as cs:
        return await cs.connector(src).health(), None


def test_repeat_sync_no_duplicates(session):
    src = source(session)
    _, (items, cursor) = fetch(session, src, api())
    store_batch(session, src, items, cursor)
    _, (items2, cursor2) = fetch(session, src, api(), src.cursor)
    store_batch(session, src, items2, cursor2)
    assert len(session.scalars(select(Item)).all()) == 6


def test_video_info_via_api_like_ytdlp():
    def handler(request):
        params = parse_qs(request.content.decode())
        assert params["videos"] == ["-123_456"]
        return httpx.Response(200, json={"response": {
            "items": [{"owner_id": -123, "id": 456, "title": "Лекция 5", "duration": 5400, "date": 1762900000,
                       "description": "Онтологии", "image": [{"width": 320, "url": "https://i/s.jpg"},
                                                             {"width": 1280, "url": "https://i/b.jpg"}]}],
            "groups": [{"id": 123, "name": "Системная инженерия УрФУ"}]}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        info = vk.video_info("https://vkvideo.ru/video-123_456", "t", http)
    assert info["id"] == "-123_456" and info["extractor_key"] == "VK" and info["uploader"] == "Системная инженерия УрФУ"
    assert info["thumbnail"] == "https://i/b.jpg" and info["upload_date"] == "20251111" and info["duration"] == 5400
    assert vk.video_info("https://youtube.com/watch?v=x", "t") is None


def test_check_token_rejects_pasted_text_and_bad_key():
    assert "без пробелов" in vk.check_token("Ключи доступа Защищённый ключ ****")

    def bad(request):
        return httpx.Response(200, json={"error": {"error_code": 5, "error_msg": "invalid access_token"}})

    with httpx.Client(transport=httpx.MockTransport(bad)) as http:
        assert "не принял" in vk.check_token("abc123", http)
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"response": {"type": "group"}}))) as http:
        assert vk.check_token("abc123", http) is None


def test_check_token_accepts_key_when_method_unavailable():
    unavailable = httpx.Response(200, json={"error": {"error_code": 1051, "error_msg": "Method is not available for this profile type"}})
    with httpx.Client(transport=httpx.MockTransport(lambda r: unavailable)) as http:
        assert vk.check_token("abc123", http) is None


def test_wall_closed_for_service_key_keeps_videos(session):
    src = source(session)

    def handler(request):
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "groups.getById":
            return httpx.Response(200, json={"response": {"groups": [GROUP]}})
        if method == "wall.get":
            return httpx.Response(200, json={"error": {"error_code": 28, "error_msg": "access_token has expired"}})
        return httpx.Response(200, json={"response": {"count": 2, "items": VIDEOS}})

    status, (items, cursor) = fetch(session, src, httpx.MockTransport(handler))
    assert status == Status.OK and [i.external_id for i in items] == ["video-123_456", "video-123_457"]
    assert "expired" in cursor["wall_closed"]


def test_vk_id_pkce_and_token_refresh(session, tmp_path):
    import base64
    import hashlib
    import json as _json
    import time

    from cryptography.fernet import Fernet

    from monitor.connectors import vk_auth

    verifier, challenge = vk_auth.pkce()
    assert challenge == base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    url = vk_auth.authorize_url("54000000", "http://localhost", challenge, "st")
    assert "client_id=54000000" in url and "code_challenge_method=S256" in url and "scope=wall+video+groups" in url

    settings = Settings(_env_file=None, secret_key=Fernet.generate_key().decode(), data_dir=tmp_path)
    ensure_owner(session, None)
    vk_auth.save_app(session, settings, "54000000")
    vk_auth._put(session, settings, vk_auth.USER, _json.dumps(
        {"access_token": "old", "refresh_token": "r1", "expires_at": time.time() - 10, "device_id": "d"}))
    sent = {}

    def handler(request):
        sent.update(parse_qs(request.content.decode()))
        return httpx.Response(200, json={"access_token": "new", "refresh_token": "r2", "expires_in": 3600, "user_id": 7})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        assert vk_auth.user_token(session, settings, http) == "new"
    assert sent["grant_type"] == ["refresh_token"] and sent["refresh_token"] == ["r1"] and sent["device_id"] == ["d"]
    saved = _json.loads(vk_auth._get(session, settings, vk_auth.USER))
    assert saved["refresh_token"] == "r2"  # одноразовый: новый сохранён
    assert vk_auth.user_token(session, settings) == "new"  # свежий, без запроса
