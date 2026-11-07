"""Архивы: распаковка с лимитами и превращение файлов архива в документы."""

import asyncio
import io
import zipfile
from datetime import UTC, datetime

import py7zr
import pytest
from fake_yadisk import FakeDisk
from sqlalchemy import select

from monitor.archives import Limits, LimitExceeded, PasswordRequired, Unsupported, archive_format, extract
from monitor.config import Settings
from monitor.connectors.base import RawItem
from monitor.db import make_session_factory
from monitor.ingest import save_items
from monitor.models import Artifact
from monitor.resolvers import resolve_links
from monitor.sources_config import SourcesFile, apply_sources

BIG = Limits(max_total_bytes=10**9, max_files=1000)


def make_zip(files: dict[str, bytes], encrypted: bool = False) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    data = bytearray(buf.getvalue())
    if encrypted:
        # zipfile не умеет шифровать, поэтому ставим бит «зашифровано» прямо в заголовках
        for signature, flag_offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
            pos = data.find(signature)
            while pos != -1:
                data[pos + flag_offset] |= 0x1
                pos = data.find(signature, pos + 4)
    return bytes(data)


def test_archive_format():
    assert archive_format("лекции.ZIP", None) == "zip"
    assert archive_format("x.bin", "application/x-7z-compressed") == "7z"
    assert archive_format("a.rar", None) == "rar"
    assert archive_format("a.pdf", "application/pdf") is None


def test_zip_skips_junk_and_unsafe_paths(tmp_path):
    src = tmp_path / "a.zip"
    src.write_bytes(
        make_zip(
            {
                "Лекции/1.pdf": b"one",
                "__MACOSX/Лекции/._1.pdf": b"junk",
                "Лекции/.DS_Store": b"junk",
                "../../evil.txt": b"evil",
            }
        )
    )
    files = extract(src, "zip", tmp_path / "out", BIG)
    assert [f.inner_path for f in files] == ["Лекции/1.pdf"]
    assert (tmp_path / "out" / "Лекции" / "1.pdf").read_bytes() == b"one"
    assert not (tmp_path / "evil.txt").exists()


def test_zip_limits(tmp_path):
    src = tmp_path / "bomb.zip"
    src.write_bytes(make_zip({"a.txt": b"0" * 1000, "b.txt": b"0" * 1000}))
    with pytest.raises(LimitExceeded):
        extract(src, "zip", tmp_path / "o1", Limits(max_total_bytes=1500, max_files=10))
    with pytest.raises(LimitExceeded):
        extract(src, "zip", tmp_path / "o2", Limits(max_total_bytes=10**6, max_files=1))


def test_zip_with_password(tmp_path):
    src = tmp_path / "secret.zip"
    src.write_bytes(make_zip({"a.txt": b"a"}, encrypted=True))
    with pytest.raises(PasswordRequired):
        extract(src, "zip", tmp_path / "out", BIG)


def test_7z(tmp_path):
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "конспект.txt").write_bytes("текст".encode())
    src = tmp_path / "a.7z"
    with py7zr.SevenZipFile(src, "w") as zf:
        zf.write(tmp_path / "in" / "конспект.txt", "Папка/конспект.txt")
    files = extract(src, "7z", tmp_path / "out", BIG)
    assert [(f.inner_path, f.path.read_bytes()) for f in files] == [("Папка/конспект.txt", "текст".encode())]


def test_rar_is_unsupported(tmp_path):
    with pytest.raises(Unsupported):
        extract(tmp_path / "a.rar", "rar", tmp_path / "out", BIG)


# --- архив с Диска → документы ---


def test_archive_from_disk_becomes_documents(engine, tmp_path):
    inner = make_zip({"задание.pdf": b"task"})
    disk = FakeDisk()
    disk.folder(
        "https://disk.yandex.ru/d/Z",
        {
            "/материалы.zip": make_zip({"Лекции/1.pdf": b"one", "вложенный.zip": inner}),
            "/секрет.zip": make_zip({"a.txt": b"a"}, encrypted=True),
        },
    )
    factory = make_session_factory(engine)
    cfg = SourcesFile.model_validate(
        {"program": {"code": "x", "name": "x"}, "sources": [{"type": "telegram", "name": "Чат", "chat_id": 1}]}
    )
    with factory() as s:
        [src] = apply_sources(s, cfg)
        save_items(s, src, [RawItem("1", datetime(2026, 11, 1, tzinfo=UTC), text="https://disk.yandex.ru/d/Z")])
        s.commit()

    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    asyncio.run(resolve_links("yadisk", factory, settings, transport=disk.transport(), retry_delay=0))

    with factory() as s:
        by_title = {a.title: a for a in s.scalars(select(Artifact))}
    archive, nested = by_title["материалы.zip"], by_title["вложенный.zip"]
    assert archive.kind == nested.kind == "archive"
    assert by_title["1.pdf"].parent_id == archive.id
    assert nested.parent_id == archive.id
    assert by_title["задание.pdf"].parent_id == nested.id  # вложенный архив тоже раскрыт
    assert by_title["задание.pdf"].status == "stored"
    assert by_title["секрет.zip"].status == "needs_password"
    assert not list((settings.tmp_dir).iterdir())  # временные файлы убраны

    # перепроверка: в архиве ничего не изменилось, новых документов нет
    before = len(by_title)
    asyncio.run(resolve_links("yadisk", factory, settings, recheck=True, transport=disk.transport(), retry_delay=0))
    with factory() as s:
        assert len(list(s.scalars(select(Artifact)))) == before
