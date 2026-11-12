"""Записи пар (BBB и Толк), общий HTTP-слой, bundle() и склеенные ссылки."""

import asyncio
from datetime import UTC, datetime

import httpx
import pytest
from fake_recordings import BBB, RID, TOLK, FakeRecordings
from sqlalchemy import func, select

from monitor.artifacts import ArtifactSync, Origin, RemoteFile, is_recording
from monitor.config import Settings
from monitor.connectors.base import RawItem
from monitor.db import make_session_factory, upgrade_db
from monitor.http import Forbidden, HttpError, HttpSource
from monitor.ingest import save_items
from monitor.links import extract_urls
from monitor.models import Artifact, ArtifactSource, Course, Link
from monitor.normalize.html import html_to_text
from monitor.resolvers import resolve_links
from monitor.resolvers.base import NotARecording
from monitor.resolvers.bbb import parse_link as bbb_link
from monitor.resolvers.bbb import parse_metadata, parse_slides
from monitor.resolvers.tolk import best_quality
from monitor.resolvers.tolk import parse_link as tolk_link
from monitor.sources_config import SourcesFile, apply_sources

PRES_URL = f"https://{BBB}/playback/presentation/2.3/{RID}"
VIDEO_URL = f"https://{BBB}/playback/video/{RID}/"
TOLK_URL = f"https://{TOLK}/recordings/XnKvD9clQu6lgqKi7ses"


@pytest.fixture
def settings(tmp_path):
    # Свой sources.yaml, а не настоящий из корня проекта
    (tmp_path / "sources.yaml").write_text(
        "program: {code: x, name: x}\n"
        "courses:\n"
        "  - {key: ctup, name: Цифровые технологии управления предприятием, short_name: ЦТУП, teacher: Баженов О.В.}\n"
        "  - {key: psi, name: ПСИ}\n",
        encoding="utf-8",
    )
    return Settings(_env_file=None, data_dir=tmp_path / "data", sources_file=tmp_path / "sources.yaml")


@pytest.fixture
def rec():
    return FakeRecordings()


@pytest.fixture
def factory(engine):
    return make_session_factory(engine)


def post(factory, *texts):
    cfg = SourcesFile.model_validate(
        {
            "program": {"code": "x", "name": "x"},
            "courses": [{"key": "psi", "name": "ПСИ"}],
            "sources": [{"type": "telegram", "name": "Чат", "chat_id": 1, "courses": ["psi"]}],
        }
    )
    with factory() as s:
        [src] = apply_sources(s, cfg)
        start = s.scalar(select(func.count()).select_from(Link))
        save_items(s, src, [RawItem(f"m{start + i}", datetime.now(UTC), text=t) for i, t in enumerate(texts)])
        s.commit()


def resolve(factory, settings, rec, kind, recheck=False):
    return asyncio.run(resolve_links(kind, factory, settings, recheck=recheck, transport=rec.transport(), retry_delay=0))


def by_title(factory):
    with factory() as s:
        return {a.title: a for a in s.scalars(select(Artifact))}


# --- разбор ---


def test_bbb_links():
    assert bbb_link(PRES_URL) == (BBB, RID)
    assert bbb_link(VIDEO_URL) == (BBB, RID)
    assert bbb_link(f"https://{BBB}/playback/presentation/2.0/playback.html?meetingId={RID}") == (BBB, RID)
    for room in ("https://bbb.urfu.ru/rooms/gmw-ztb-upp-ntr/join", "https://lmsbbb19.dit.urfu.ru/html5client/"):
        with pytest.raises(NotARecording):
            bbb_link(room)


def test_tolk_links():
    assert tolk_link(TOLK_URL) == (TOLK, "XnKvD9clQu6lgqKi7ses")
    assert tolk_link(f"https://{TOLK}/recordings/peG7LCS7gQDi56dkGCRE16:11") == (TOLK, "peG7LCS7gQDi56dkGCRE16")
    with pytest.raises(NotARecording):
        tolk_link(f"https://{TOLK}/cdio-room")


def test_metadata_and_slides():
    from fake_recordings import METADATA, SHAPES

    meta = parse_metadata(METADATA.format(rid=RID, published="true"))
    assert meta["name"] == "Практики системной инженерии 2025"
    assert meta["duration_s"] == 4935 and meta["participants"] == 54
    slides = parse_slides(SHAPES)
    assert len(slides) == 2  # первый слайд показан дважды, демонстрация экрана не слайд
    assert slides[0]["shown"] == [[0.0, 14.2], [35.7, 50.0]]


def test_best_quality():
    from fake_recordings import FakeRecordings as F

    assert best_quality(F().tolk["XnKvD9clQu6lgqKi7ses"])["size"]["height"] == 900


# --- BBB ---


def test_bbb_recording(factory, settings, rec):
    post(factory, f"Запись: {PRES_URL}", f"Видео: {VIDEO_URL}")
    report = resolve(factory, settings, rec, "bbb")
    assert report.links == {"resolved": 2}

    arts = by_title(factory)
    folder = arts["Практики системной инженерии 2025"]
    assert folder.kind == "folder" and folder.meta_json["duration_s"] == 4935
    assert is_recording(folder) and folder.meta_json["recording"]["duration_s"] == 4935
    video = arts["video-0.m4v"]
    assert video.status == "stored" and video.kind == "video" and video.parent_id == folder.id
    assert "webcams.mp4" not in arts  # полное видео уже есть
    slide = arts["Слайд 1.svg"]
    assert slide.meta_json["shown"] == [[0.0, 14.2], [35.7, 50.0]]
    assert arts["Слайд 1.txt"].status == "stored"
    assert "Слайд 2.txt" not in arts  # текста второго слайда нет на сервере
    with factory() as s:
        assert s.get(Course, folder.course_id).key == "psi"
        assert s.scalar(select(func.count()).select_from(ArtifactSource).where(ArtifactSource.artifact_id == folder.id)) == 2

    downloads = len(rec.downloads)
    resolve(factory, settings, rec, "bbb", recheck=True)
    assert len(rec.downloads) == downloads  # повторно ничего не качается


def test_bbb_without_full_video_takes_webcams(factory, settings, rec):
    rec.full_video = False
    post(factory, PRES_URL)
    resolve(factory, settings, rec, "bbb")
    arts = by_title(factory)
    assert "video-0.m4v" not in arts and arts["webcams.mp4"].status == "stored"


def test_bbb_unpublished_and_rooms(factory, settings, rec):
    post(factory, PRES_URL, "https://bbb.urfu.ru/rooms/gmw-ztb-upp-ntr/join")
    assert resolve(factory, settings, rec, "bbb").links == {"resolved": 1, "skipped": 1}

    rec.published[RID] = "false"
    report = resolve(factory, settings, rec, "bbb", recheck=True)
    assert report.links == {"no_access": 1}  # комната skipped больше не повторяется
    assert by_title(factory)["Практики системной инженерии 2025"].removed_at is not None


# --- Толк ---


def test_tolk_recording(factory, settings, rec):
    post(factory, TOLK_URL, f"{TOLK_URL}:11", f"https://{TOLK}/recordings/closed", f"https://{TOLK}/cdio-room")
    report = resolve(factory, settings, rec, "tolk")
    assert report.links == {"resolved": 2, "no_access": 1, "skipped": 1}
    arts = by_title(factory)
    folder = arts["Запись Цифровые технологии управления предприятием (Баженов О.В. СБ 10:15)"]
    assert folder.meta_json["duration_s"] == 11354
    rec_info = folder.meta_json["recording"]
    assert rec_info["duration_s"] == 11354 and rec_info["end"] > rec_info["start"]
    assert folder.meta_json["transcription_url"].startswith("https://speechcore")
    assert arts["video-900p.mp4"].status == "stored"
    assert rec.downloads == ["/recording-blob/XnKvD9clQu6lgqKi7ses/900p"]  # одна запись, лучшее качество


# --- общий каркас ---


def test_http_source_retries_and_errors(tmp_path):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/flaky" and len(calls) < 3:
            return httpx.Response(503)
        if request.url.path == "/secret":
            raise httpx.ConnectError(f"сбой для {request.url}")
        if request.url.path == "/login":
            return httpx.Response(200, headers={"content-type": "text/html"}, text="<form>вход</form>")
        if request.url.path == "/gone":
            return httpx.Response(404)
        return httpx.Response(200, json={"ok": True})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            src = HttpSource(http, retries=3, retry_delay=0, secrets=["s3cr3t"])
            assert await src.get_json("https://x.test/flaky") == {"ok": True}
            with pytest.raises(Forbidden):
                await src.get_json("https://x.test/gone")
            with pytest.raises(Forbidden):
                await src.download("https://x.test/login", tmp_path / "f.pdf")
            with pytest.raises(HttpError) as err:
                await src.get_json("https://x.test/secret?token=s3cr3t")
            assert "s3cr3t" not in str(err.value)

    asyncio.run(go())
    assert calls.count("/flaky") == 3


def test_bundle_marks_missing_and_restored(session, settings):
    cfg = {"program": {"code": "x", "name": "x"}, "sources": [{"type": "telegram", "name": "Чат", "chat_id": 1}]}
    [src] = apply_sources(session, SourcesFile.model_validate(cfg))
    sync = ArtifactSync(session, settings)
    origin = Origin(source_id=src.id)

    async def write(target):
        target.write_bytes(b"x")

    folder = RemoteFile("t:folder", "Запись", "/", is_folder=True)
    a, b = RemoteFile("t:a", "a.txt", "/a.txt", size=1), RemoteFile("t:b", "b.txt", "/b.txt", size=1)
    asyncio.run(sync.bundle(folder, [(a, write), (b, write)], origin))
    asyncio.run(sync.bundle(folder, [(a, write)], origin))
    gone = session.scalar(select(Artifact).where(Artifact.external_key == "t:b"))
    assert gone.removed_at is not None
    asyncio.run(sync.bundle(folder, [(a, write), (b, write)], origin))
    assert gone.removed_at is None
    assert sorted(sync.stats.events.elements()) == ["added", "added", "added", "removed", "restored"]


# --- склеенные ссылки ---


def test_glued_links_are_split():
    html = f"<a href='{PRES_URL} {VIDEO_URL}'>запись</a>"
    _, urls = html_to_text(html)
    assert urls == [PRES_URL, VIDEO_URL]
    assert extract_urls(None, extra=[f"{PRES_URL} {VIDEO_URL}"]) == [PRES_URL, VIDEO_URL]


def test_migration_splits_glued_links(tmp_path):
    """Миграция 0005 на базе, где склеенная ссылка уже сохранена."""
    import sqlite3

    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    upgrade_db_to(url, "0004")
    con = sqlite3.connect(tmp_path / "m.db")
    con.execute("insert into users (id, role, settings_json) values (1, 'student', '{}')")
    con.execute("insert into sources (id, user_id, type, name, config_json) values (1, 1, 'telegram', 'Чат', '{}')")
    con.execute("insert into items (id, source_id, external_id, created_at, fetched_at) values (1, 1, 'm1', '2026-01-01', '2026-01-01')")
    con.execute("insert into links (item_id, url, kind, status) values (1, ?, 'bbb', 'new')", (f"{PRES_URL} {VIDEO_URL}",))
    con.commit()
    con.close()

    upgrade_db(url)
    con = sqlite3.connect(tmp_path / "m.db")
    rows = sorted(con.execute("select url, kind from links"))
    assert rows == sorted([(PRES_URL, "bbb"), (VIDEO_URL, "bbb")])


def test_migration_marks_old_recordings(tmp_path):
    """Миграция 0007: записи, скачанные до признака meta.recording, узнаются по-прежнему."""
    import json
    import sqlite3

    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    upgrade_db_to(url, "0006")
    con = sqlite3.connect(tmp_path / "m.db")
    meta = {"start": "2026-09-12T07:17:56+00:00", "duration_s": 4935}
    for key in ("bbb:h:r1", "yadisk:folder"):
        con.execute("insert into artifacts (external_key, kind, status, meta_json, created_at) values (?, 'folder', 'stored', ?, '2026-01-01')",
                    (key, json.dumps(meta)))
    con.commit()
    con.close()

    upgrade_db(url)
    con = sqlite3.connect(tmp_path / "m.db")
    rows = dict(con.execute("select external_key, meta_json from artifacts"))
    assert json.loads(rows["bbb:h:r1"])["recording"] == {"start": meta["start"], "end": None, "duration_s": 4935}
    assert "recording" not in json.loads(rows["yadisk:folder"])


def upgrade_db_to(url: str, revision: str) -> None:
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    cfg.attributes["configure_logger"] = False
    command.upgrade(cfg, revision)


def test_course_from_recording_title(engine, settings, rec):
    """Ссылка из общей ленты (без курса): курс угадывается по названию записи."""
    f = make_session_factory(engine)
    cfg = {"program": {"code": "x", "name": "x"}, "courses": [{"key": "ctup", "name": "ЦТУП"}],
           "sources": [{"type": "telegram", "name": "Общий", "chat_id": 2}]}
    with f() as s:
        [src] = apply_sources(s, SourcesFile.model_validate(cfg))
        save_items(s, src, [RawItem("x1", datetime.now(UTC), text=TOLK_URL)])
        s.commit()
    asyncio.run(resolve_links("tolk", f, settings, transport=rec.transport(), retry_delay=0))
    with f() as s:
        folder = s.scalar(select(Artifact).where(Artifact.kind == "folder"))
        video = s.scalar(select(Artifact).where(Artifact.kind == "video"))
        assert s.get(Course, folder.course_id).key == "ctup"
        assert video.course_id == folder.course_id
