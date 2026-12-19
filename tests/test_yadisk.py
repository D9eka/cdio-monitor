"""Яндекс.Диск: раскрытие ссылок, обновления файлов, места и содержимое."""

import asyncio
from datetime import UTC, datetime

import pytest
from fake_yadisk import FakeDisk
from sqlalchemy import func, select

from monitor.config import Settings
from monitor.connectors.base import RawItem
from monitor.db import make_session_factory
from monitor.ingest import save_items
from monitor.models import Artifact, ArtifactEvent, ArtifactSource, ArtifactVersion, Blob, Course, Link
from monitor.resolvers import resolve_links
from monitor.resolvers.yadisk import NoAccess, parse_link
from monitor.sources_config import SourcesFile, apply_sources

FOLDER = "https://disk.yandex.ru/d/FOLDER"
OTHER = "https://disk.yandex.ru/d/OTHER"
FILE = "https://disk.yandex.ru/i/FILE"


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, data_dir=tmp_path / "data", download_max_mb=1)


@pytest.fixture
def disk():
    return FakeDisk()


@pytest.fixture
def factory(engine):
    return make_session_factory(engine)


def post(factory, *texts):
    """Сообщения со ссылками в чате курса ПСС."""
    cfg = SourcesFile.model_validate(
        {
            "program": {"code": "27.04.03", "name": "САУ"},
            "courses": [{"key": "pss", "name": "ПСС"}],
            "sources": [{"type": "telegram", "name": "Чат", "chat_id": -1001, "courses": ["pss"]}],
        }
    )
    with factory() as s:
        [src] = apply_sources(s, cfg)
        start = s.scalar(select(func.count()).select_from(Link))
        items = [
            RawItem(external_id=f"m{start + i}", created_at=datetime(2026, 11, 1, tzinfo=UTC), text=t)
            for i, t in enumerate(texts)
        ]
        save_items(s, src, items)
        s.commit()


def run(factory, settings, disk, recheck=False, retry_failed=False):
    return asyncio.run(
        resolve_links(
            "yadisk",
            factory,
            settings,
            recheck=recheck,
            retry_failed=retry_failed,
            transport=disk.transport(),
            retry_delay=0,
        )
    )


def count(factory, model, *where):
    with factory() as s:
        return s.scalar(select(func.count()).select_from(model).where(*where))


def events(factory):
    with factory() as s:
        return sorted(s.scalars(select(ArtifactEvent.kind)))


def art(factory, title):
    with factory() as s:
        return s.scalar(select(Artifact).where(Artifact.title == title))


# --- разбор ссылок ---


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://disk.yandex.ru/i/AbC", ("https://disk.yandex.ru/i/AbC", None)),
        ("https://disk.yandex.ru/d/AbC", ("https://disk.yandex.ru/d/AbC", None)),
        ("https://disk.yandex.ru/d/AbC/Лекции/1.pdf", ("https://disk.yandex.ru/d/AbC", "/Лекции/1.pdf")),
        ("https://yadi.sk/d/old", ("https://yadi.sk/d/old", None)),
        ("https://yadi.sk/abc", ("https://yadi.sk/abc", None)),
    ],
)
def test_parse_link(url, expected):
    assert parse_link(url) == expected


def test_private_client_link_is_no_access():
    with pytest.raises(NoAccess):
        parse_link("https://disk.yandex.ru/client/disk/Учёба")


# --- раскрытие ---


def test_single_file(factory, settings, disk):
    disk.file(FILE, b"%PDF requirements", name="ТЗ.pdf")
    post(factory, f"ТЗ тут {FILE}")
    report = run(factory, settings, disk)

    assert report.links == {"resolved": 1}
    tz = art(factory, "ТЗ.pdf")
    assert (tz.status, tz.kind) == ("stored", "document")
    with factory() as s:
        assert s.get(Course, tz.course_id).key == "pss"
        blob = s.get(Blob, tz.blob_id)
        assert (settings.blobs_dir / blob.sha256[:2] / blob.sha256[2:4] / blob.sha256).read_bytes() == b"%PDF requirements"
        [prov] = s.scalars(select(ArtifactSource).where(ArtifactSource.artifact_id == tz.id))
        assert prov.link_id is not None and prov.item_id is not None

    # без --recheck раскрытые ссылки не трогаются
    assert run(factory, settings, disk).links == {}
    # перепроверка без изменений: ни скачиваний, ни событий, ни версий
    run(factory, settings, disk, recheck=True)
    assert disk.downloads == 1
    assert events(factory) == ["added"]
    assert count(factory, ArtifactVersion) == 1


def test_folder_with_subfolder_and_pagination(factory, settings, disk):
    files = {f"/f{i:03}.txt": f"файл {i}".encode() for i in range(130)}  # больше страницы API
    files["/Лекции/1.pdf"] = b"lecture 1"
    disk.folder(FOLDER, files, dirs=("/Лекции",))
    post(factory, FOLDER)
    report = run(factory, settings, disk)

    assert report.links == {"resolved": 1}
    assert count(factory, Artifact) == 1 + 1 + 131  # корень, подпапка, файлы
    root, sub, lecture = art(factory, "Папка"), art(factory, "Лекции"), art(factory, "1.pdf")
    assert root.kind == sub.kind == "folder"
    assert (sub.parent_id, lecture.parent_id) == (root.id, sub.id)
    assert disk.downloads == 131


# --- обновления ---


def test_updates_on_recheck(factory, settings, disk):
    disk.folder(FOLDER, {"/ТЗ.pdf": b"v1", "/старое.txt": b"old", "/план.docx": b"plan"})
    post(factory, FOLDER)
    run(factory, settings, disk)
    with factory() as s:
        s.execute(ArtifactEvent.__table__.delete())  # интересуют только изменения
        s.commit()

    disk.put(FOLDER, "/новое.pdf", b"new")
    disk.put(FOLDER, "/ТЗ.pdf", b"v2")
    disk.rename(FOLDER, "/план.docx", "/План курса.docx")
    disk.delete(FOLDER, "/старое.txt")
    downloads = disk.downloads
    run(factory, settings, disk, recheck=True)

    assert events(factory) == ["added", "removed", "renamed", "updated"]
    assert disk.downloads - downloads == 2  # новое и ТЗ; переименование без скачивания
    tz = art(factory, "ТЗ.pdf")
    with factory() as s:
        versions = list(s.scalars(select(ArtifactVersion).where(ArtifactVersion.artifact_id == tz.id)))
        assert len(versions) == 2
        assert s.get(Blob, versions[0].blob_id) is not None  # старая версия на месте
    assert art(factory, "старое.txt").removed_at is not None

    disk.put(FOLDER, "/старое.txt", b"old")  # вернули (новый resource_id, тот же путь и байты)
    run(factory, settings, disk, recheck=True)
    old = art(factory, "старое.txt")
    assert old.removed_at is None
    assert count(factory, Artifact, Artifact.title == "старое.txt") == 1


def test_reupload_with_same_path_is_update(factory, settings, disk):
    disk.folder(FOLDER, {"/ТЗ.pdf": b"v1"})
    post(factory, FOLDER)
    run(factory, settings, disk)
    disk.put(FOLDER, "/ТЗ.pdf", b"v2", new_rid=True)  # удалили и залили заново
    run(factory, settings, disk, recheck=True)

    assert count(factory, Artifact, Artifact.title == "ТЗ.pdf") == 1
    with factory() as s:
        kinds = list(s.scalars(select(ArtifactEvent.kind).where(ArtifactEvent.kind != "added")))
    assert kinds == ["updated"]


def test_closed_link(factory, settings, disk):
    disk.folder(FOLDER, {"/a.txt": b"a"})
    post(factory, FOLDER)
    run(factory, settings, disk)
    disk.close(FOLDER)
    report = run(factory, settings, disk, recheck=True)

    assert report.links == {"no_access": 1}
    root = art(factory, "Папка")
    assert root.removed_at is not None
    assert art(factory, "a.txt").removed_at is not None  # содержимое тоже
    assert events(factory).count("removed") == 1
    # повторная перепроверка ничего не добавляет
    run(factory, settings, disk, recheck=True)
    assert events(factory).count("removed") == 1


# --- место и содержимое ---


def test_same_location_from_two_messages(factory, settings, disk):
    disk.file(FILE, b"x", name="ТЗ.pdf")
    post(factory, f"вот {FILE}", f"ещё раз {FILE}")
    run(factory, settings, disk)

    assert count(factory, Artifact) == 1
    assert count(factory, ArtifactSource) == 2
    assert disk.downloads == 1


def test_same_content_in_two_places_updates_independently(factory, settings, disk):
    disk.folder(FOLDER, {"/ТЗ.pdf": b"same"})
    disk.folder(OTHER, {"/ТЗ копия.pdf": b"same"})
    post(factory, FOLDER, OTHER)
    run(factory, settings, disk)

    a, b = art(factory, "ТЗ.pdf"), art(factory, "ТЗ копия.pdf")
    assert a.id != b.id and a.blob_id == b.blob_id
    assert disk.downloads == 1  # второй раз по sha256 не качали

    disk.put(FOLDER, "/ТЗ.pdf", b"changed")
    run(factory, settings, disk, recheck=True)
    a2, b2 = art(factory, "ТЗ.pdf"), art(factory, "ТЗ копия.pdf")
    assert a2.blob_id != b2.blob_id
    assert b2.blob_id == b.blob_id  # копия осталась на старой версии


# --- ограничения и ошибки ---


def test_too_large_is_not_downloaded(factory, settings, disk):
    disk.folder(FOLDER, {"/видео.mp4": b"0" * (2 * 1024 * 1024), "/a.txt": b"a"})
    post(factory, FOLDER)
    report = run(factory, settings, disk)

    assert art(factory, "видео.mp4").status == "too_large"
    assert art(factory, "a.txt").status == "stored"
    assert disk.downloads == 1
    assert report.stats.statuses["too_large"] == 1


def test_api_error_on_one_link_does_not_stop_others(factory, settings, disk):
    disk.folder(FOLDER, {"/a.txt": b"a"})
    disk.folder(OTHER, {"/b.txt": b"b"})
    disk.fail_500.add(OTHER)
    post(factory, FOLDER, OTHER)
    report = run(factory, settings, disk)

    assert report.links == {"resolved": 1, "failed": 1}
    with factory() as s:
        failed = s.scalar(select(Link).where(Link.status == "failed"))
        assert "500" in failed.error
    # ошибочная ссылка НЕ повторяется сама, а повторяется при явном retry_failed=True
    disk.fail_500.clear()
    assert run(factory, settings, disk).links == {}
    assert run(factory, settings, disk, retry_failed=True).links == {"resolved": 1}


def test_rate_limit_is_retried(factory, settings, disk):
    disk.file(FILE, b"x")
    disk.fail_429 = 2  # на запросе метаданных
    disk.download_errors = [429, 429]  # и на самом скачивании
    post(factory, FILE)
    assert run(factory, settings, disk).links == {"resolved": 1}
    assert disk.downloads == 1


def test_failed_download_is_retried_without_recheck(factory, settings, disk):
    disk.folder(FOLDER, {"/a.txt": b"a", "/b.txt": b"b"})
    disk.download_errors = [500] * 6  # больше, чем повторов: сбой стойкий
    post(factory, FOLDER)
    report = run(factory, settings, disk)

    assert report.links == {"failed": 1}
    assert report.stats.downloaded_files == 1
    with factory() as s:
        assert s.scalar(select(Link.error)) == "не скачано файлов: 1"
    [broken] = [a for a in (art(factory, "a.txt"), art(factory, "b.txt")) if a.status == "failed"]
    assert "500" in broken.meta_json["error"]

    assert run(factory, settings, disk).links == {}  # обычный прогон без retry_failed не трогает failed
    report = run(factory, settings, disk, retry_failed=True)  # явный повтор упавших
    assert report.links == {"resolved": 1}
    assert report.stats.downloaded_files == 1
    fixed = art(factory, broken.title)
    assert fixed.status == "stored" and "error" not in fixed.meta_json
    assert events(factory) == ["added", "added", "added"]  # папка и два файла, без лишних updated


def test_old_messages_are_skipped_with_since(factory, settings, disk):
    disk.file(FILE, b"%PDF old", name="Старое.pdf")
    post(factory, f"Записи прошлых лет {FILE}")  # сообщение от 1 ноября 2026
    report = asyncio.run(resolve_links("yadisk", factory, settings, transport=disk.transport(), retry_delay=0,
                                       since=datetime(2026, 11, 5, tzinfo=UTC)))
    assert report.links == {} and count(factory, Link, Link.status == "new") == 1
    assert run(factory, settings, disk).links == {"resolved": 1}  # вручную, без since, раскрывается
