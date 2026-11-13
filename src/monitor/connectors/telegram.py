"""Коннектор Telegram на Telethon: только чтение и только чаты из sources.yaml.

Один источник = один чат. Курсор: {"max_id": <id последнего сохранённого сообщения>}.
Первый запуск забирает историю за HISTORY_DAYS дней, дальше только сообщения с id > max_id.
"""

import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from monitor.config import Settings
from monitor.connectors.base import RawAttachment, RawItem, Status
from monitor.models import Source


class TelegramConnector:
    type = "telegram"

    def __init__(self, client: Any, chat_id: int, history_days: int, now: datetime | None = None):
        self.client = client
        self.chat_id = chat_id
        self.history_days = history_days
        self._now = now
        self._entity: Any = None

    async def health(self) -> Status:
        from telethon import errors

        try:
            if not await self.client.is_user_authorized():
                return Status.AUTH_EXPIRED
            await self._resolve()
        except (errors.AuthKeyError, errors.SessionRevokedError, errors.UnauthorizedError):
            return Status.AUTH_EXPIRED
        except (ValueError, errors.ChannelPrivateError, errors.ChatForbiddenError, errors.ForbiddenError):
            return Status.NO_ACCESS
        except Exception:
            return Status.ERROR
        return Status.OK

    async def fetch_new(self, cursor: dict | None) -> tuple[list[RawItem], dict]:
        entity = await self._resolve()
        max_id = (cursor or {}).get("max_id")
        if max_id:
            messages = self.client.iter_messages(entity, reverse=True, min_id=max_id)
        else:
            since = (self._now or datetime.now(UTC)) - timedelta(days=self.history_days)
            messages = self.client.iter_messages(entity, reverse=True, offset_date=since)

        items: list[RawItem] = []
        ids: list[int] = []
        async for msg in messages:
            ids.append(msg.id)
            if getattr(msg, "action", None) is not None:
                continue  # служебное: вступил, закрепил, сменил название
            items.append(message_to_raw(msg, entity, self.chat_id))
        return items, next_cursor(cursor, ids)

    async def _resolve(self) -> Any:
        if self._entity is None:
            try:
                self._entity = await self.client.get_entity(self.chat_id)
            except ValueError:
                # Чата нет в кеше сессии: подгружаем список диалогов и пробуем ещё раз
                await self.client.get_dialogs()
                self._entity = await self.client.get_entity(self.chat_id)
        return self._entity


def next_cursor(cursor: dict | None, message_ids: list[int]) -> dict:
    """Новый курсор: максимальный id среди полученных. Пустая выборка курсор не меняет."""
    current = (cursor or {}).get("max_id") or 0
    best = max([current, *message_ids])
    return {"max_id": best} if best else dict(cursor or {})


def message_to_raw(msg: Any, chat: Any, chat_id: int) -> RawItem:
    text = msg.message or None
    attachments = _attachments(msg, chat_id)
    reply_id, thread_id = _reply_and_thread(getattr(msg, "reply_to", None))
    sender_id = getattr(msg, "sender_id", None)

    return RawItem(
        external_id=str(msg.id),
        created_at=_utc(msg.date),
        text=text,
        html=_html(msg),
        author=_author(msg, chat),
        author_id=str(sender_id) if sender_id is not None else None,
        url=message_url(chat, msg.id),
        reply_to_external_id=str(reply_id) if reply_id else None,
        thread_id=str(thread_id) if thread_id else None,
        edited_at=_utc(msg.edit_date) if getattr(msg, "edit_date", None) else None,
        attachments=attachments,
        extra_urls=_entity_urls(msg),
        raw=_raw(msg),
    )


def message_url(chat: Any, message_id: int) -> str | None:
    """Ссылка на сообщение. У обычных (не супер-) групп ссылок на сообщения нет."""
    username = getattr(chat, "username", None)
    if username:
        return f"https://t.me/{username}/{message_id}"
    if _is_channel(chat):
        return f"https://t.me/c/{chat.id}/{message_id}"
    return None


def _reply_and_thread(reply_to: Any) -> tuple[int | None, int | None]:
    """(на какое сообщение ответ, тема форума).

    В теме форума reply_to_top_id — корень темы, reply_to_msg_id — сообщение, на которое ответили.
    Если reply_to_top_id нет, сообщение просто лежит в теме и reply_to_msg_id — это её корень.
    """
    if reply_to is None:
        return None, None
    msg_id = getattr(reply_to, "reply_to_msg_id", None)
    if not getattr(reply_to, "forum_topic", False):
        return msg_id, None
    top_id = getattr(reply_to, "reply_to_top_id", None)
    if top_id:
        return msg_id, top_id
    return None, msg_id


def _is_channel(chat: Any) -> bool:
    # Telethon: Channel — и каналы, и супергруппы; Chat — старые обычные группы
    return type(chat).__name__ == "Channel" or getattr(chat, "megagroup", None) is not None


def _author(msg: Any, chat: Any) -> str | None:
    if getattr(msg, "post_author", None):
        return msg.post_author
    sender = getattr(msg, "sender", None)
    if sender is None:
        return getattr(chat, "title", None) if getattr(msg, "post", False) else None
    title = getattr(sender, "title", None)
    if title:
        return title
    name = " ".join(p for p in (getattr(sender, "first_name", None), getattr(sender, "last_name", None)) if p)
    return name or getattr(sender, "username", None)


def _attachments(msg: Any, chat_id: int) -> list[RawAttachment]:
    if getattr(msg, "media", None) is None:
        return []
    if getattr(msg, "sticker", None) or getattr(msg, "gif", None) or getattr(msg, "web_preview", None):
        return []  # стикеры и гифки — шум; у превью страницы URL уже есть в тексте

    if getattr(msg, "voice", None):
        kind = "voice"
    elif getattr(msg, "video", None) or getattr(msg, "video_note", None):
        kind = "video"
    elif getattr(msg, "audio", None):
        kind = "audio"
    elif getattr(msg, "photo", None):
        kind = "photo"
    elif getattr(msg, "document", None):
        kind = "document"
    else:
        return []  # опросы, геометки, контакты

    f = getattr(msg, "file", None)
    meta: dict[str, Any] = {"tg": {"chat_id": chat_id, "message_id": msg.id}}
    for key in ("duration", "width", "height"):
        value = getattr(f, key, None)
        if value is not None:
            meta[key] = value
    return [
        RawAttachment(
            kind=kind,
            file_name=getattr(f, "name", None),
            mime=getattr(f, "mime_type", None),
            size=getattr(f, "size", None),
            meta=meta,
        )
    ]


def _entity_urls(msg: Any) -> list[str]:
    """Скрытые ссылки: текст «методичка», а под ним URL (MessageEntityTextUrl)."""
    return [e.url for e in (getattr(msg, "entities", None) or []) if getattr(e, "url", None)]


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _raw(msg: Any) -> dict | None:
    to_dict = getattr(msg, "to_dict", None)
    return _jsonable(to_dict()) if callable(to_dict) else None


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bytes):
        # file_reference и т. п.: короткие оставляем, длинные (миниатюры) отбрасываем
        return base64.b64encode(value).decode() if len(value) <= 64 else None
    return value


# --- Клиент и фабрика для ядра ---


def make_client(settings: Settings):
    from telethon import TelegramClient

    if not settings.tg_api_id or not settings.tg_api_hash:
        raise RuntimeError("Заполните TG_API_ID и TG_API_HASH в .env (выдаются на https://my.telegram.org)")
    settings.tg_session_path.parent.mkdir(parents=True, exist_ok=True)
    return TelegramClient(
        str(settings.tg_session_path),
        settings.tg_api_id,
        settings.tg_api_hash,
        receive_updates=False,  # только читаем историю, обновления не нужны
        flood_sleep_threshold=300,  # FloodWait до 5 минут просто пережидаем
    )


class TelegramSession:
    def __init__(self, client: Any, settings: Settings):
        self.client = client
        self.settings = settings

    def connector(self, source: Source) -> TelegramConnector:
        return TelegramConnector(self.client, int(source.config_json["chat_id"]), self.settings.history_days)


@asynccontextmanager
async def connector_factory(settings: Settings, session: Any = None) -> AsyncIterator[TelegramSession]:
    """Одно подключение на все чаты."""
    client = make_client(settings)
    await client.connect()
    try:
        yield TelegramSession(client, settings)
    finally:
        await client.disconnect()


def _html(msg: Any) -> str | None:
    """Разметка сообщения из его сущностей (жирный, ссылки на словах): так же, как её показывает Telegram."""
    if not getattr(msg, "message", None) or not getattr(msg, "entities", None):
        return None
    try:
        from telethon.extensions import html

        return "<p>" + html.unparse(msg.message, msg.entities).replace("\n", "<br>") + "</p>"
    except Exception:  # сущности, которых telethon не знает, не повод терять сообщение
        return None
