import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fake_telegram import FakeClient
from sqlalchemy import func, select

from monitor.connectors.telegram import TelegramConnector
from monitor.connectors.telegram_export import (
    api_chat_id,
    bare_chat_id,
    export_message_to_raw,
    import_export,
    load_export,
)
from monitor.models import Artifact, Item, Link, Source
from monitor.sources_config import SourcesFile

EXPORT_DIR = Path(__file__).parent / "fixtures" / "telegram_export"

CFG = SourcesFile.model_validate(
    {
        "program": {"code": "27.04.03", "name": "САУ"},
        "courses": [{"key": "cdio", "name": "CDIO"}],
        "sources": [
            {"type": "telegram", "name": "Студенты", "chat_id": -1001234567890, "courses": ["cdio"]},
            {"type": "telegram", "name": "Поток", "chat_id": -1009999999999, "courses": []},
        ],
    }
)


def count(session, model):
    return session.scalar(select(func.count()).select_from(model))


# --- разбор экспорта ---


def test_load_export_fields():
    chat = load_export(EXPORT_DIR)  # папка тоже подходит
    assert (chat.id, chat.type) == (1234567890, "private_supergroup")
    assert chat.message_ids == [199, 200, 202, 203, 204, 205, 206]
    by_id = {i.external_id: i for i in chat.items}
    assert "199" not in by_id  # служебное

    m200 = by_id["200"]
    assert m200.text.startswith("Материалы к паре: https://disk.yandex.ru/d/AbCdEf123")
    assert m200.author == "Анна Петрова" and m200.author_id == "11"
    assert m200.created_at == datetime(2026, 10, 20, 9, 15, tzinfo=UTC)
    assert m200.url == "https://t.me/c/1234567890/200"

    m203 = by_id["203"]
    assert m203.text == "Вот методичка"
    assert m203.extra_urls == ["https://elearn.urfu.ru/mod/resource/view.php?id=42"]
    assert m203.reply_to_external_id == "202"
    [pdf] = m203.attachments
    assert (pdf.kind, pdf.file_name, pdf.size) == ("document", "Эссе — требования.pdf", 524288)
    assert pdf.meta["tg"]["chat_id"] == -1001234567890
    assert "export_path" not in pdf.meta  # файл не выгружали

    assert by_id["204"].attachments == []  # стикер
    [voice] = by_id["205"].attachments
    assert voice.kind == "voice" and voice.meta["duration"] == 37
    assert voice.meta["export_path"].startswith("voice_messages/")
    [photo] = by_id["206"].attachments
    assert (photo.kind, photo.size, photo.meta["width"]) == ("photo", 120000, 1280)


def test_reply_to_other_chat_is_ignored():
    m = {"id": 1, "type": "message", "date_unixtime": "1792487700", "text": "ok",
         "reply_to_message_id": 77, "reply_to_peer_id": "channel555"}
    assert export_message_to_raw(m, 1234567890, "private_supergroup").reply_to_external_id is None


def test_not_a_chat_export(tmp_path):
    (tmp_path / "result.json").write_text(json.dumps({"chats": {"list": []}}), encoding="utf-8")
    with pytest.raises(ValueError, match="Экспорт истории чата"):
        load_export(tmp_path)


@pytest.mark.parametrize(
    ("value", "bare"),
    [(-1001234567890, 1234567890), (1234567890, 1234567890), (-4567, 4567), (4567, 4567)],
)
def test_bare_chat_id(value, bare):
    assert bare_chat_id(value) == bare


def test_api_chat_id():
    assert api_chat_id(1234567890, "private_supergroup") == -1001234567890
    assert api_chat_id(4567, "private_group") == -4567


# --- импорт в БД ---


def test_import_finds_source_by_chat_id_and_is_idempotent(session):
    chat = load_export(EXPORT_DIR)
    src, first = import_export(session, CFG, chat)
    assert src.name == "Студенты"
    assert (first.items, first.links, first.attachments) == (6, 3, 3)
    assert src.cursor == {"max_id": 206}

    _, second = import_export(session, CFG, chat)
    assert second.items == 0
    assert count(session, Item) == 6
    assert count(session, Link) == 3
    assert count(session, Artifact) == 3


def test_import_by_source_name(session):
    src, stats = import_export(session, CFG, load_export(EXPORT_DIR), source_name="Поток")
    assert src.name == "Поток" and stats.items == 6


def test_unknown_chat(session):
    chat = load_export(EXPORT_DIR)
    chat.id = 42
    with pytest.raises(LookupError):
        import_export(session, CFG, chat)


def test_live_sync_continues_after_import_without_duplicates(session):
    """Экспорт и живой коннектор дают одни и те же external_id: после импорта sync берёт только новое."""
    src, _ = import_export(session, CFG, load_export(EXPORT_DIR))

    client = FakeClient()
    client.add_message({"id": 207, "date": "2026-11-07T10:00:00+00:00", "message": "свежее", "sender_id": 1})
    conn = TelegramConnector(client, -1001234567890, 30, now=datetime(2026, 11, 7, tzinfo=UTC))
    items, cursor = asyncio.run(conn.fetch_new(src.cursor))

    assert client.calls[-1]["min_id"] == 206
    assert [i.external_id for i in items] == ["207"]
    assert cursor == {"max_id": 207}


def test_older_export_does_not_move_cursor_back(session):
    chat = load_export(EXPORT_DIR)
    src, _ = import_export(session, CFG, chat)
    session.get(Source, src.id).cursor = {"max_id": 500}
    session.commit()

    src, stats = import_export(session, CFG, chat)
    assert src.cursor == {"max_id": 500}
    assert stats.items == 0


def test_exported_files_go_to_store(session, tmp_path):
    import shutil

    from monitor.config import Settings
    from monitor.connectors.telegram_export import load_export_files

    export = tmp_path / "export"
    shutil.copytree(EXPORT_DIR, export)
    voice_file = export / "voice_messages" / "audio_1@22-10-2026_13-00-00.ogg"
    voice_file.parent.mkdir()
    voice_file.write_bytes(b"OggS voice")
    settings = Settings(_env_file=None, data_dir=tmp_path / "data")

    chat = load_export(export)
    assert chat.root == export
    src, _ = import_export(session, CFG, chat)
    stats = asyncio.run(load_export_files(session, settings, src, chat.root))
    assert stats.statuses["stored"] == 1
    by_kind = {a.kind: a for a in session.scalars(select(Artifact))}
    assert by_kind["voice"].status == "stored" and by_kind["voice"].title == voice_file.name
    assert by_kind["document"].status == "pending"  # файла в экспорте нет

    # Повтор ничего не делает; путь из экспорта за пределы папки не читается
    assert asyncio.run(load_export_files(session, settings, src, chat.root)).statuses == {}
    by_kind["document"].meta_json = {**by_kind["document"].meta_json, "export_path": "../outside.pdf"}
    (tmp_path / "outside.pdf").write_bytes(b"secret")
    assert asyncio.run(load_export_files(session, settings, src, chat.root)).statuses == {}
