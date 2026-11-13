"""Импорт экспорта Telegram Desktop (JSON) — ступень 3 лестницы доступа, когда API недоступен.

Сообщения сохраняются в тот же источник и с теми же external_id, что и у живого коннектора,
поэтому импорт и `monitor sync telegram` дополняют друг друга без дублей.
"""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.artifacts import ArtifactSync, Origin, SyncStats, local_copy
from monitor.config import Settings
from monitor.connectors.base import RawAttachment, RawItem
from monitor.connectors.telegram import next_cursor
from monitor.ingest import IngestStats, store_batch
from monitor.models import Artifact, ArtifactSource, Source
from monitor.sources_config import SourcesFile, apply_sources

_NOT_INCLUDED = "(File not included"
_CHANNEL_TYPES = {"private_supergroup", "public_supergroup", "private_channel", "public_channel"}

# media_type из экспорта → kind вложения; None — пропускаем как шум
_MEDIA_KINDS: dict[str, str | None] = {
    "voice_message": "voice",
    "video_file": "video",
    "video_message": "video",
    "audio_file": "audio",
    "sticker": None,
    "animation": None,
}


class Fields(BaseModel):
    """Чат Telegram, добавленный с сайта: новое приходит загрузкой экспорта (или живым API, когда есть ключи)."""

    name: str = Field(title="Название", description="Как чат будет называться на сайте")
    chat_id: int | None = Field(None, title="id чата", description="Можно не заполнять: возьмётся из первого экспорта")


@dataclass
class ExportedChat:
    id: int  # как в экспорте: без префикса -100
    name: str
    type: str
    items: list[RawItem]
    message_ids: list[int]  # все id, включая служебные: для курсора
    topics: dict[int, str] = field(default_factory=dict)  # темы форума: id → название
    root: Path | None = None  # папка экспорта: в ней лежат выгруженные файлы


def load_export(path: Path) -> ExportedChat:
    """path — result.json или папка экспорта, в которой он лежит."""
    if path.is_dir():
        path = path / "result.json"
    with path.open(encoding="utf-8") as f:
        data = json.load(f)
    if "messages" not in data:
        raise ValueError(
            "Это не экспорт одного чата. В Telegram Desktop откройте чат → ⋮ → «Экспорт истории чата», формат JSON."
        )

    chat_id = int(data["id"])
    chat_type = data.get("type", "")
    messages = data["messages"]
    topics = _topics(messages)
    by_id = {m["id"]: m for m in messages}
    items = [
        export_message_to_raw(m, chat_id, chat_type, _thread_of(m, by_id, topics), topics)
        for m in messages
        if m.get("type") == "message"
    ]
    return ExportedChat(
        id=chat_id,
        name=data.get("name") or "",
        type=chat_type,
        items=items,
        message_ids=[int(m["id"]) for m in messages],
        topics=topics,
        root=path.parent,
    )


def _topics(messages: list[dict[str, Any]]) -> dict[int, str]:
    """Темы форума: id служебного сообщения «тема создана» → актуальное название."""
    topics = {m["id"]: m.get("title") or "" for m in messages if m.get("action") == "topic_created"}
    for m in messages:
        if m.get("action") == "topic_edit" and m.get("new_title") and m.get("reply_to_message_id") in topics:
            topics[m["reply_to_message_id"]] = m["new_title"]
    return topics


def _thread_of(m: dict[str, Any], by_id: dict[int, dict], topics: dict[int, str]) -> int | None:
    """Тема сообщения. В экспорте её нет явно: сообщение в теме отвечает на её корень,
    а ответ внутри темы — на другое сообщение темы. Идём по цепочке ответов вверх.
    """
    current = m
    for _ in range(1000):  # защита от циклов в битом экспорте
        parent_id = current.get("reply_to_message_id")
        if parent_id is None or current.get("reply_to_peer_id"):
            return None
        if parent_id in topics:
            return parent_id
        current = by_id.get(parent_id)
        if current is None:
            return None  # исходное сообщение не попало в экспорт
    return None


def bare_chat_id(chat_id: int) -> int:
    """-1001234567890 (Telethon), 1234567890 (экспорт) → 1234567890; -4567 (обычная группа) → 4567."""
    s = str(abs(int(chat_id)))
    if s.startswith("100") and len(s) >= 13:
        s = s[3:]
    return int(s)


def api_chat_id(chat_id: int, chat_type: str) -> int:
    """Как чат выглядит в Telethon, `monitor list-chats` и sources.yaml."""
    if chat_type in _CHANNEL_TYPES:
        return int(f"-100{chat_id}")
    if chat_type == "private_group":
        return -chat_id
    return chat_id


def import_export(
    session: Session,
    cfg: SourcesFile,
    chat: ExportedChat,
    source_name: str | None = None,
    owner_tg_id: int | None = None,
) -> tuple[Source, IngestStats]:
    """Кладёт экспорт в Telegram-источник из sources.yaml (по имени или по id чата) и сдвигает курсор.

    Источник не нашёлся или нашлось несколько — LookupError.
    """
    sources = [s for s in apply_sources(session, cfg, owner_tg_id) if s.type == "telegram"]
    session.commit()
    if source_name is not None:
        matches = [s for s in sources if s.name == source_name]
    else:
        matches = [
            s
            for s in sources
            if s.config_json.get("chat_id") is not None
            and bare_chat_id(s.config_json["chat_id"]) == bare_chat_id(chat.id)
        ]
    if len(matches) != 1:
        raise LookupError(source_name or chat.id)

    source = matches[0]
    # Курсор — максимум из уже известного и экспорта: живой `sync telegram` продолжит отсюда
    return source, store_batch(session, source, chat.items, next_cursor(source.cursor, chat.message_ids))


def import_into(session: Session, source: Source, chat: ExportedChat) -> IngestStats:
    """Экспорт в заранее выбранный источник (загрузка с сайта). id чата запоминается при первой загрузке."""
    known = (source.config_json or {}).get("chat_id")
    if known is not None and bare_chat_id(int(known)) != bare_chat_id(chat.id):
        raise ValueError(f"Это экспорт другого чата: «{chat.name}»")
    if known is None:
        source.config_json = {**(source.config_json or {}), "chat_id": api_chat_id(chat.id, chat.type)}
    return store_batch(session, source, chat.items, next_cursor(source.cursor, chat.message_ids))


async def load_export_files(session: Session, settings: Settings, source: Source, root: Path) -> SyncStats:
    """Вложения, выгруженные вместе с экспортом, кладутся в хранилище файлов.

    Ищутся вложения источника, которые ещё не скачаны и у которых есть путь в папке экспорта.
    Путь берётся из файла экспорта, поэтому выход за пределы папки не допускается.
    """
    stats = SyncStats()
    sync = ArtifactSync(session, settings, stats)
    root = root.resolve()
    rows = session.execute(
        select(Artifact, ArtifactSource.item_id).join(ArtifactSource, ArtifactSource.artifact_id == Artifact.id)
        .where(ArtifactSource.source_id == source.id, Artifact.status.in_(("pending", "failed")), Artifact.blob_id.is_(None))
    ).all()
    for art, item_id in rows:
        rel = (art.meta_json or {}).get("export_path")
        if not rel:
            continue
        path = (root / rel).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            continue
        if not art.title:
            art.title = path.name  # у фото в экспорте нет имени файла
        origin = Origin(source_id=source.id, item_id=item_id, course_id=art.course_id)
        await sync.fill(art, local_copy(path), origin, size=path.stat().st_size)
    session.flush()
    return stats


def export_message_to_raw(
    m: dict[str, Any],
    chat_id: int,
    chat_type: str,
    thread_id: int | None = None,
    topics: dict[int, str] | None = None,
) -> RawItem:
    text, extra_urls = _text(m)
    from_id = m.get("from_id") or ""
    author_id = "".join(ch for ch in from_id if ch.isdigit()) or None
    # reply_to_peer_id — ответ на сообщение из другого чата: его id в этом чате ничего не значит.
    # Ответ на корень темы — это просто сообщение в теме, а не ответ кому-то.
    reply_id = m.get("reply_to_message_id")
    if m.get("reply_to_peer_id") or reply_id in (topics or {}):
        reply_id = None
    return RawItem(
        external_id=str(m["id"]),
        created_at=_date(m),
        text=text or None,
        html=entities_html(m),
        author=m.get("author") or m.get("from"),
        author_id=author_id,
        url=f"https://t.me/c/{chat_id}/{m['id']}" if chat_type in _CHANNEL_TYPES else None,
        reply_to_external_id=str(reply_id) if reply_id else None,
        thread_id=str(thread_id) if thread_id else None,
        edited_at=datetime.fromtimestamp(int(m["edited_unixtime"]), UTC) if m.get("edited_unixtime") else None,
        attachments=_attachments(m, api_chat_id(chat_id, chat_type)),
        extra_urls=extra_urls,
        raw={"export": m},
    )


def _text(m: dict[str, Any]) -> tuple[str, list[str]]:
    parts = m.get("text_entities")
    if parts is None:
        raw = m.get("text", "")
        parts = [raw] if isinstance(raw, str) else raw
    text, urls = [], []
    for p in parts:
        if isinstance(p, str):
            text.append(p)
            continue
        text.append(p.get("text", ""))
        if p.get("type") == "text_link" and p.get("href"):
            urls.append(p["href"])  # скрытая ссылка: «методичка» → URL
    return "".join(text), urls


def _date(m: dict[str, Any]) -> datetime:
    if m.get("date_unixtime"):
        return datetime.fromtimestamp(int(m["date_unixtime"]), UTC)
    # Старые экспорты: местное время без часового пояса
    return datetime.fromisoformat(m["date"]).astimezone(UTC)


def _attachments(m: dict[str, Any], chat_id: int) -> list[RawAttachment]:
    meta: dict[str, Any] = {"tg": {"chat_id": chat_id, "message_id": m["id"]}}
    for src, dst in (("duration_seconds", "duration"), ("width", "width"), ("height", "height")):
        if m.get(src) is not None:
            meta[dst] = m[src]

    if "photo" in m:
        _keep_local_path(meta, m["photo"])
        return [RawAttachment(kind="photo", size=m.get("photo_file_size"), meta=meta)]
    if "file" not in m and "media_type" not in m:
        return []

    media_type = m.get("media_type")
    kind = _MEDIA_KINDS.get(media_type, "document") if media_type else "document"
    if kind is None:
        return []
    _keep_local_path(meta, m.get("file"))
    return [
        RawAttachment(
            kind=kind,
            file_name=m.get("file_name"),
            mime=m.get("mime_type"),
            size=m.get("file_size"),
            meta=meta,
        )
    ]


def _keep_local_path(meta: dict[str, Any], value: str | None) -> None:
    # Если файл выгружен вместе с экспортом, запоминаем путь: пригодится загрузчику на этапе 2–3
    if value and not value.startswith(_NOT_INCLUDED):
        meta["export_path"] = value


# Оформление из экспорта (text_entities) → разметка поста; остальные типы — просто текст
_ENTITY_TAGS = {"bold": "b", "italic": "i", "underline": "u", "strikethrough": "s", "code": "code",
                "pre": "pre", "blockquote": "blockquote", "spoiler": "span"}


def entities_html(m: dict[str, Any]) -> str | None:
    """Разметка сообщения из text_entities экспорта: жирный, курсив, код, цитаты, ссылки (и скрытые)."""
    parts = m.get("text_entities")
    if not parts:
        return None
    out = []
    for p in parts:
        text = p.get("text", "") if isinstance(p, dict) else str(p)
        body = escape(text).replace("\n", "<br>")
        kind = p.get("type") if isinstance(p, dict) else "plain"
        if kind == "text_link" and p.get("href"):
            body = f'<a href="{escape(p["href"])}">{body}</a>'
        elif kind in ("link", "email") and text:
            href = text if kind == "link" else f"mailto:{text}"
            href = href if href.startswith(("http://", "https://", "mailto:")) else f"https://{href}"
            body = f'<a href="{escape(href)}">{body}</a>'
        elif kind in _ENTITY_TAGS:
            tag = _ENTITY_TAGS[kind]
            body = f"<{tag}>{body}</{tag}>"
        out.append(body)
    return f"<p>{''.join(out)}</p>"
