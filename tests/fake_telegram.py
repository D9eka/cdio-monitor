"""Фейковый Telethon-клиент: те же методы, что использует коннектор, данные из фикстуры."""

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

FIXTURE = Path(__file__).parent / "fixtures" / "telegram_messages.json"

MEDIA_FLAGS = ("photo", "document", "video", "video_note", "voice", "audio", "sticker", "gif", "web_preview")


def make_message(d: dict) -> SimpleNamespace:
    media = d.get("media") or {}
    file = media.get("file")
    msg = SimpleNamespace(
        id=d["id"],
        date=datetime.fromisoformat(d["date"]),
        message=d.get("message"),
        sender_id=d.get("sender_id"),
        sender=SimpleNamespace(**d["sender"]) if d.get("sender") else None,
        post_author=d.get("post_author"),
        post=d.get("post", False),
        action=SimpleNamespace(**d["action"]) if d.get("action") else None,
        reply_to=SimpleNamespace(
            reply_to_msg_id=d["reply_to_msg_id"],
            forum_topic=d.get("forum_topic", False),
            reply_to_top_id=d.get("reply_to_top_id"),
        )
        if d.get("reply_to_msg_id")
        else None,
        entities=[SimpleNamespace(**e) for e in d.get("entities", [])],
        media=SimpleNamespace() if media else None,
        file=SimpleNamespace(**file) if file else None,
    )
    for flag in MEDIA_FLAGS:
        setattr(msg, flag, media.get(flag))
    return msg


class FakeClient:
    def __init__(self, fixture: Path = FIXTURE, authorized: bool = True):
        data = json.loads(fixture.read_text(encoding="utf-8"))
        self.chat = SimpleNamespace(**data["chat"])
        self.messages = [make_message(m) for m in data["messages"]]
        self.authorized = authorized
        self.calls: list[dict] = []

    def add_message(self, d: dict) -> None:
        self.messages.append(make_message(d))

    async def is_user_authorized(self) -> bool:
        return self.authorized

    async def get_entity(self, chat_id):
        return self.chat

    async def get_dialogs(self):
        return []

    async def _iter(self, items):
        for m in items:
            yield m

    def iter_messages(self, entity, reverse=False, min_id=0, offset_date=None):
        self.calls.append({"min_id": min_id, "offset_date": offset_date, "reverse": reverse})
        result = sorted(self.messages, key=lambda m: m.id, reverse=not reverse)
        if min_id:
            result = [m for m in result if m.id > min_id]
        if offset_date is not None:
            result = [m for m in result if m.date >= offset_date]
        return self._iter(result)
