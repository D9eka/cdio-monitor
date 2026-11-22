"""ВКонтакте: открытая группа — посты со стены и видео из раздела «Видео».

Доступ: сервисный ключ приложения VK (id.vk.com → своё приложение → «Сервисный ключ доступа»). Вход в
аккаунт не нужен, ключ даёт только чтение открытого. Хранится зашифрованным (раздел «Доступы» на сайте)
или в .env как VK_SERVICE_TOKEN.

- Посты: wall.get, курсор — id последнего поста (закреплённый пост бывает старым, курсор он не двигает).
- Фото, документы, видео и ссылки из вложений уходят в extra_urls: их раскрывают общие резолверы
  (файл по прямой ссылке, видео со сведениями и субтитрами, копия страницы).
- Видео группы, которых нет в постах (записи лекций): video.get, каждое — запись со ссылкой на видео.
- Только чтение: никаких действий от имени пользователя.
"""

import asyncio
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from monitor.config import Settings
from monitor.connectors.base import RawItem, Status
from monitor.models import Source

API = "https://api.vk.com/method"
VERSION = "5.199"
TOKEN_KIND = "vk"
TOKEN_NAME = "service_token"
MAX_POSTS = 1000  # первый прогон: не дальше этого в историю
PAGE = 100

# Коды ошибок API: ключ неверный или отозван; группа закрыта или удалена
AUTH_ERRORS = {5, 28}
ACCESS_ERRORS = {15, 18, 30, 100, 203}
# wall.get с сервисным ключом приложения VK ID: «access_token has expired» (28) или «доступ запрещён» (15)
WALL_CLOSED = {15, 28}


class Fields(BaseModel):
    """Поля формы «Добавить источник» на сайте."""

    group: str = Field(title="Группа", description="Ссылка на группу: vk.com/имя или vk.com/club123")


class VkError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


def group_ref(text: str) -> str:
    """«https://vk.com/club123», «vk.com/sea_urfu», «@sea_urfu», «-123» → имя или id для groups.getById."""
    text = text.strip()
    if "/" in text or "." in text:
        text = urlsplit(text if "://" in text else "https://" + text).path.strip("/").split("/")[0]
    text = text.lstrip("@")
    m = re.fullmatch(r"(?:club|public|event)(\d+)|-?(\d+)", text)
    return (m.group(1) or m.group(2)) if m else text


class VkApi:
    def __init__(self, http: httpx.AsyncClient, token: str, delay: float = 0.35):
        self.http = http
        self.token = token
        self.delay = delay  # сервисный ключ: не больше 3 запросов в секунду

    async def call(self, method: str, **params: Any) -> Any:
        for attempt in range(4):
            resp = await self.http.post(f"{API}/{method}", data={**params, "access_token": self.token, "v": VERSION})
            resp.raise_for_status()
            data = resp.json()
            await asyncio.sleep(self.delay)
            if "error" not in data:
                return data["response"]
            err = data["error"]
            if err.get("error_code") == 6 and attempt < 3:  # слишком часто
                await asyncio.sleep(1 + attempt)
                continue
            raise VkError(err.get("error_code", 0), err.get("error_msg", ""))
        raise VkError(6, "слишком много запросов")


def _ts(value: int | None) -> datetime | None:
    return datetime.fromtimestamp(value, UTC) if value else None


def attachment_urls(attachments: list[dict]) -> list[str]:
    """Ссылки на то, что приложено к посту: их раскроют общие резолверы."""
    urls = []
    for a in attachments or []:
        kind, body = a.get("type"), a.get(a.get("type"), {}) or {}
        if kind == "photo":
            sizes = sorted(body.get("sizes") or [], key=lambda s: s.get("width", 0) * s.get("height", 0))
            if sizes:
                urls.append(sizes[-1]["url"])
        elif kind == "doc" and body.get("url"):
            urls.append(body["url"])
        elif kind == "video":
            urls.append(f"https://vk.com/video{body.get('owner_id')}_{body.get('id')}")
        elif kind == "link" and body.get("url"):
            urls.append(body["url"])
        elif kind == "video_playlist" and body.get("owner_id") is not None:
            urls.append(f"https://vk.com/video/playlist/{body['owner_id']}_{body.get('id')}")
    return urls


def post_item(post: dict, group: dict) -> RawItem:
    gid = abs(group["id"])
    text = post.get("text") or ""
    urls = attachment_urls(post.get("attachments") or [])
    for repost in post.get("copy_history") or []:
        # Репост: текст и вложения исходного поста
        quoted = repost.get("text") or ""
        if quoted:
            text = (text + "\n\n" if text else "") + "Репост:\n" + quoted
        urls += attachment_urls(repost.get("attachments") or [])
    author = None
    if post.get("signer_id"):
        author = f"id{post['signer_id']}"
    return RawItem(
        external_id=f"wall-{gid}_{post['id']}",
        created_at=_ts(post["date"]),
        text=text or None,
        author=author or group.get("name"),
        author_id=str(post.get("from_id")) if post.get("from_id") else None,
        url=f"https://vk.com/wall-{gid}_{post['id']}",
        edited_at=_ts(post.get("edited")),
        extra_urls=list(dict.fromkeys(urls)),
        raw={k: post.get(k) for k in ("id", "date", "edited", "is_pinned", "post_type", "views")},
    )


def video_item(video: dict, group: dict) -> RawItem:
    gid = abs(group["id"])
    url = f"https://vk.com/video-{gid}_{video['id']}"
    text = video.get("title") or "Видео"
    if video.get("description"):
        text += "\n\n" + video["description"]
    return RawItem(
        external_id=f"video-{gid}_{video['id']}",
        created_at=_ts(video.get("date")) or datetime.now(UTC),
        text=text,
        author=group.get("name"),
        url=url,
        thread_id="videos",  # раздел «Видео» группы
        extra_urls=[url],
        raw={k: video.get(k) for k in ("id", "date", "duration", "views")},
    )


class VkConnector:
    type = "vk"

    def __init__(self, api: VkApi, source: Source):
        self.api = api
        self.source = source
        self.ref = group_ref(str((source.config_json or {}).get("group", "")))
        self._group: dict | None = None

    async def group(self) -> dict:
        if self._group is None:
            data = await self.api.call("groups.getById", group_id=self.ref)
            groups = data.get("groups", data) if isinstance(data, dict) else data
            self._group = groups[0]
        return self._group

    async def health(self) -> Status:
        if not self.api.token:
            return Status.AUTH_EXPIRED
        try:
            group = await self.group()
        except VkError as exc:
            return Status.AUTH_EXPIRED if exc.code in AUTH_ERRORS else Status.NO_ACCESS if exc.code in ACCESS_ERRORS else Status.ERROR
        return Status.NO_ACCESS if group.get("is_closed") else Status.OK

    async def fetch_new(self, cursor: dict | None) -> tuple[list[RawItem], dict]:
        cursor = dict(cursor or {})
        group = await self.group()
        owner = -abs(group["id"])
        last_post = cursor.get("last_post_id", 0)
        items: list[RawItem] = []
        offset, newest = 0, last_post
        cursor.pop("wall_closed", None)
        while offset < MAX_POSTS:
            try:
                page = await self.api.call("wall.get", owner_id=owner, count=PAGE, offset=offset)
            except VkError as exc:
                if exc.code not in WALL_CLOSED:
                    raise
                # Стену ВК не отдаёт сервисным ключам приложений VK ID: остаются видео группы
                cursor["wall_closed"] = str(exc)
                break
            posts = page.get("items") or []
            fresh = [p for p in posts if p["id"] > last_post]
            items += [post_item(p, group) for p in fresh]
            newest = max([newest] + [p["id"] for p in fresh])
            # Дальше только старое: закреплённый пост может стоять первым, его не считаем
            if not posts or any(p["id"] <= last_post and not p.get("is_pinned") for p in posts):
                break
            offset += PAGE
        cursor["last_post_id"] = newest

        last_video = cursor.get("last_video_id", 0)
        try:
            videos = (await self.api.call("video.get", owner_id=owner, count=200)).get("items") or []
        except VkError as exc:
            if exc.code not in ACCESS_ERRORS and exc.code not in {15, 27}:
                raise
            videos = []  # видео группы закрыты для сервисного ключа: остаются видео из постов
        fresh_videos = [v for v in videos if v["id"] > last_video]
        items += [video_item(v, group) for v in fresh_videos]
        cursor["last_video_id"] = max([last_video] + [v["id"] for v in fresh_videos])
        cursor["group_id"] = group["id"]
        items.sort(key=lambda i: i.created_at)
        return items, cursor

    async def describe(self) -> dict:
        """Что нашлось по ссылке: для формы «Добавить источник»."""
        g = await self.group()
        return {"name": g.get("name"), "id": g.get("id"), "closed": bool(g.get("is_closed")),
                "url": f"https://vk.com/{g.get('screen_name') or 'club' + str(g.get('id'))}"}


_VIDEO_RE = re.compile(r"(?:video|clip)(-?\d+)_(\d+)")


def video_info(url: str, token: str, http: httpx.Client | None = None) -> dict | None:
    """Сведения о видео ВК через API (в том же виде, что у yt-dlp): VK Видео бывает недоступно из сети,
    а api.vk.com отвечает. None — не видео ВК или API его не отдал (тогда пробуем yt-dlp)."""
    m = _VIDEO_RE.search(url)
    if not m or not token:
        return None
    owner, vid = m.group(1), m.group(2)
    own = http is None
    http = http or httpx.Client(timeout=30)
    try:
        resp = http.post(f"{API}/video.get", data={"videos": f"{owner}_{vid}", "extended": 1,
                                                   "access_token": token, "v": VERSION})
        data = resp.json()
    except (httpx.HTTPError, ValueError):
        return None
    finally:
        if own:
            http.close()
    items = (data.get("response") or {}).get("items") or []
    if not items:
        return None
    v = items[0]
    groups = {-g["id"]: g.get("name") for g in (data["response"].get("groups") or [])}
    images = sorted(v.get("image") or [], key=lambda i: i.get("width", 0))
    date = datetime.fromtimestamp(v["date"], UTC).strftime("%Y%m%d") if v.get("date") else None
    return {"id": f"{v['owner_id']}_{v['id']}", "extractor_key": "VK", "title": v.get("title"),
            "description": v.get("description"), "duration": v.get("duration"), "upload_date": date,
            "uploader": groups.get(v.get("owner_id")), "webpage_url": f"https://vk.com/video{v['owner_id']}_{v['id']}",
            "thumbnail": images[-1]["url"] if images else None, "subtitles": {}, "automatic_captions": {},
            "language": None}


def check_token(token: str, http: httpx.Client | None = None) -> str | None:
    """Проверка ключа перед сохранением. None — ключ рабочий, иначе понятная причина."""
    token = token.strip()
    if not token or len(token) > 1000 or any(c.isspace() for c in token):
        return "это не похоже на ключ: сервисный ключ — одна строка без пробелов. Скопируйте его ещё раз (значок глаза, затем копировать)"
    own = http is None
    http = http or httpx.Client(timeout=30)
    try:
        data = http.post(f"{API}/utils.resolveScreenName", data={"screen_name": "vk", "access_token": token,
                                                                 "v": VERSION}).json()
    except (httpx.HTTPError, ValueError) as exc:
        return f"ВК не ответил: {type(exc).__name__}"
    finally:
        if own:
            http.close()
    err = data.get("error")
    # Отказываем только при неверном ключе: другие ошибки (метод недоступен ключу VK ID) значат, что ключ ВК узнал
    if err and err.get("error_code") in AUTH_ERRORS:
        return f"ВК не принял ключ: {err.get('error_msg', err.get('error_code'))}"
    return None


def vk_token(session: Session | None, settings: Settings, user: bool = True, *, raise_transient: bool = False) -> str | None:
    """Ключ для API ВК: после «Войти через ВК» — ключ пользователя (он читает и стену), иначе сервисный."""
    if session is not None and settings.secret_key and user:
        from monitor.connectors.vk_auth import user_token

        token = user_token(session, settings, raise_transient=raise_transient)
        if token:
            return token
    if session is not None and settings.secret_key:
        from monitor.secrets import get_secret
        from monitor.sources_config import ensure_owner

        try:
            token = get_secret(session, settings, ensure_owner(session, settings.owner_tg_id).id, TOKEN_KIND, TOKEN_NAME)
        except Exception:
            token = None
        if token:
            return token
    return settings.vk_service_token


class VkSession:
    def __init__(self, api: VkApi):
        self.api = api

    def connector(self, source: Source) -> VkConnector:
        return VkConnector(self.api, source)


@asynccontextmanager
async def connector_factory(settings: Settings, session: Session | None = None, transport=None):
    async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=10), transport=transport) as http:
        yield VkSession(VkApi(http, vk_token(session, settings, raise_transient=True) or "", delay=0 if transport else 0.35))
