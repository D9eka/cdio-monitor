import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from fake_telegram import FakeClient, make_message

from monitor.connectors.base import Status
from monitor.connectors.telegram import TelegramConnector, message_to_raw, message_url, next_cursor

NOW = datetime(2026, 11, 7, tzinfo=UTC)


def run(coro):
    return asyncio.run(coro)


def connector(client, days=30):
    return TelegramConnector(client, chat_id=-1001234567890, history_days=days, now=NOW)


# --- курсор ---


def test_next_cursor():
    assert next_cursor(None, [5, 9, 7]) == {"max_id": 9}
    assert next_cursor({"max_id": 9}, []) == {"max_id": 9}
    assert next_cursor({"max_id": 9}, [3]) == {"max_id": 9}
    assert next_cursor(None, []) == {}


def test_first_run_takes_history_window():
    client = FakeClient()
    items, cursor = run(connector(client).fetch_new(None))

    assert client.calls[0]["offset_date"] == NOW - timedelta(days=30)
    assert client.calls[0]["reverse"] is True
    ids = [i.external_id for i in items]
    assert "100" not in ids  # старше окна истории
    assert "201" not in ids  # служебное (закреп)
    assert ids == ["200", "202", "203", "204", "205"]
    assert cursor == {"max_id": 205}


def test_next_run_takes_only_new():
    client = FakeClient()
    conn = connector(client)
    _, cursor = run(conn.fetch_new(None))

    items, cursor2 = run(conn.fetch_new(cursor))
    assert items == []
    assert cursor2 == cursor
    assert client.calls[-1]["min_id"] == 205

    client.add_message({"id": 206, "date": "2026-11-07T10:00:00+00:00", "message": "новое", "sender_id": 1})
    items, cursor3 = run(conn.fetch_new(cursor2))
    assert [i.external_id for i in items] == ["206"]
    assert cursor3 == {"max_id": 206}


def test_service_message_still_moves_cursor():
    client = FakeClient()
    client.messages = [m for m in client.messages if m.id <= 201]
    items, cursor = run(connector(client).fetch_new({"max_id": 200}))
    assert items == []
    assert cursor == {"max_id": 201}


def test_health():
    assert run(connector(FakeClient()).health()) == Status.OK
    assert run(connector(FakeClient(authorized=False)).health()) == Status.AUTH_EXPIRED


# --- сообщение → RawItem ---


def _by_id(client, msg_id):
    return next(m for m in client.messages if m.id == msg_id)


def test_message_fields():
    client = FakeClient()
    raw = message_to_raw(_by_id(client, 203), client.chat, -1001234567890)

    assert raw.author == "Анна Петрова"
    assert raw.author_id == "11"
    assert raw.reply_to_external_id == "202"
    assert raw.url == "https://t.me/c/1234567890/203"
    assert raw.extra_urls == ["https://elearn.urfu.ru/mod/resource/view.php?id=42"]
    assert raw.created_at.tzinfo is not None

    [att] = raw.attachments
    assert (att.kind, att.file_name, att.mime, att.size) == (
        "document",
        "Эссе — требования.pdf",
        "application/pdf",
        524288,
    )
    assert att.meta["tg"] == {"chat_id": -1001234567890, "message_id": 203}


def test_author_falls_back_to_username():
    client = FakeClient()
    assert message_to_raw(_by_id(client, 202), client.chat, 1).author == "Иван"
    nameless = make_message({"id": 1, "date": "2026-11-01T00:00:00+00:00", "sender": {"username": "anon"}})
    assert message_to_raw(nameless, client.chat, 1).author == "anon"


def test_sticker_skipped_voice_kept():
    client = FakeClient()
    assert message_to_raw(_by_id(client, 204), client.chat, 1).attachments == []
    [voice] = message_to_raw(_by_id(client, 205), client.chat, 1).attachments
    assert voice.kind == "voice"
    assert voice.meta["duration"] == 37


def test_message_url_variants():
    assert message_url(SimpleNamespace(id=5, username="cdio_urfu"), 10) == "https://t.me/cdio_urfu/10"
    assert message_url(SimpleNamespace(id=5, username=None, megagroup=True), 10) == "https://t.me/c/5/10"
    # обычная группа (не супергруппа): ссылок на сообщения нет
    assert message_url(SimpleNamespace(id=5, username=None), 10) is None
