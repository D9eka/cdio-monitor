"""Копии внешних ссылок: страницы, формы, файлы по прямой ссылке, видео со сведениями и копией по просьбе."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest
from sqlalchemy import select

from monitor.artifacts import ArtifactSync, Origin, is_pair_recording, is_recording
from monitor.config import Settings
from monitor.connectors.base import RawItem
from monitor.db import make_session_factory
from monitor.ingest import save_items
from monitor.models import Artifact, Blob, Chunk, Item, Link, Source
from monitor.resolvers import resolve_links, video, web
from monitor.resolvers.base import NotARecording
from monitor.sources_config import SourcesFile, apply_sources, ensure_owner
from monitor.storage import BlobStore
from monitor.transcribe.run import pending, transcript_of

FIXTURES = Path(__file__).parent / "fixtures"
ARTICLE = (FIXTURES / "web_article.html").read_text(encoding="utf-8")
NOW = datetime(2026, 11, 13, 9, 0, tzinfo=UTC)
CFG = {"program": {"code": "x", "name": "x"}, "sources": [{"type": "telegram", "name": "Чат", "chat_id": 1}]}


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, data_dir=tmp_path / "data")


@pytest.fixture
def factory(engine):
    f = make_session_factory(engine)
    with f() as s:
        apply_sources(s, SourcesFile.model_validate(CFG))
        ensure_owner(s, None)
        s.commit()
    return f


def post(factory, *urls) -> None:
    with factory() as s:
        src = s.scalar(select(Source).where(Source.type == "telegram"))
        save_items(s, src, [RawItem(f"m{i}", NOW, text=f"Смотрите {u}") for i, u in enumerate(urls)])
        s.commit()


def transport(routes: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        for prefix, response in routes.items():
            if unquote(str(request.url)).startswith(prefix):
                return response() if callable(response) else response
        return httpx.Response(404, text="нет")

    return httpx.MockTransport(handler)


def run(factory, settings, kind, routes):
    return asyncio.run(resolve_links(kind, factory, settings, transport=transport(routes), retry_delay=0))


def arts(factory) -> dict[str, Artifact]:
    with factory() as s:
        return {a.external_key: a for a in s.scalars(select(Artifact))}


# --- страницы ---


def test_article_copy_without_menu_and_ads(factory, settings):
    url = "https://sebokwiki.org/wiki/V-model"
    post(factory, url)
    html = httpx.Response(200, text=ARTICLE, headers={"content-type": "text/html; charset=utf-8"})
    report = run(factory, settings, "other", {url: html})
    assert report.links == {"resolved": 1}
    art = arts(factory)[f"web:{url}"]
    copy = BlobStore(settings.blobs_dir).path_for(_sha(factory, art)).read_text(encoding="utf-8")
    assert "Верификация отвечает" in copy and "<li>Архитектура системы</li>" in copy
    for junk in ("Купите курс", "Войти", "Политика конфиденциальности"):
        assert junk not in copy
    assert art.meta_json["web"]["kind"] == "page" and art.meta_json["web"]["site"] == "SEBoK"
    assert art.title.startswith("V-модель")

    # Повтор без изменений ничего не качает, изменённая страница — новая версия
    assert run(factory, settings, "other", {url: html}).stats.events == {}
    changed = httpx.Response(200, text=ARTICLE.replace("широко применяется", "применяется повсеместно"),
                             headers={"content-type": "text/html"})
    report = asyncio.run(resolve_links("other", factory, settings, recheck=True, transport=transport({url: changed}),
                                       retry_delay=0))
    assert report.stats.events["updated"] == 1


def _sha(factory, art: Artifact) -> str:
    with factory() as s:
        return s.get(Blob, s.get(Artifact, art.id).blob_id).sha256


def test_direct_file_link_becomes_file(factory, settings):
    url = "https://example.org/files/Требования.pdf"
    post(factory, url)
    pdf = httpx.Response(200, content=b"%PDF-1.4 test", headers={"content-type": "application/pdf"})
    assert run(factory, settings, "other", {url: pdf}).links == {"resolved": 1}
    art = arts(factory)[f"web:{url}"]
    assert (art.title, art.mime, art.status) == ("Требования.pdf", "application/pdf", "stored")


def test_meeting_rooms_and_invites_have_nothing_to_copy(factory, settings):
    post(factory, "https://telemost.yandex.ru/j/123", "https://max.ru/join/abc")
    report = run(factory, settings, "other", {})
    assert report.links == {"skipped": 2}
    with factory() as s:
        assert {link.error for link in s.scalars(select(Link))} == {"нечего копировать: комната встречи",
                                                                    "нечего копировать: приглашение в чат MAX"}


def test_form_and_js_page_go_through_browser(session, settings):
    [chat] = apply_sources(session, SourcesFile.model_validate(CFG))
    session.flush()
    rendered = []

    async def render(url):
        rendered.append(url)
        if "forms" in url:
            return "<html><body><h1>Анкета</h1></body></html>", "Анкета по курсу\nКакая тема эссе?\nВариант 1\nВариант 2"
        return f"<html><head><title>Событие</title></head><body><article><p>{'Программа конференции. ' * 30}</p></article></body></html>", ""

    async def go():
        stub = httpx.MockTransport(lambda r: httpx.Response(200, text="<html><body><div id=app></div></body></html>",
                                                            headers={"content-type": "text/html"}))
        async with web.open_resolver(settings, session, transport=stub, retry_delay=0, render=render) as resolve:
            sync = ArtifactSync(session, settings)
            origin = Origin(source_id=chat.id)
            await resolve(sync, "https://forms.yandex.ru/u/abc/", origin)
            await resolve(sync, "https://yace.yandex.ru/event", origin)
            with pytest.raises(NotARecording):
                await resolve(sync, "https://telemost.yandex.ru/j/1", origin)

    asyncio.run(go())
    assert rendered == ["https://forms.yandex.ru/u/abc/", "https://yace.yandex.ru/event"]
    forms = session.scalar(select(Artifact).where(Artifact.external_key == "web:https://forms.yandex.ru/u/abc/"))
    assert forms.meta_json["web"]["kind"] == "form" and forms.meta_json["web"]["rendered"] is True
    event = session.scalar(select(Artifact).where(Artifact.external_key == "web:https://yace.yandex.ru/event"))
    assert event.meta_json["web"]["kind"] == "page" and event.meta_json["web"]["rendered"] is True


def test_site_not_answering_is_retried_and_bad_address_skipped(session, settings):
    [chat] = apply_sources(session, SourcesFile.model_validate(CFG))
    session.flush()

    async def render(url):
        raise AssertionError("браузер не нужен: сайт не принял соединение")

    def handler(request):
        raise httpx.ConnectTimeout("_ssl.c:989: The handshake operation timed out")

    async def go():
        async with web.open_resolver(settings, session, transport=httpx.MockTransport(handler), retry_delay=0,
                                     render=render) as resolve:
            sync = ArtifactSync(session, settings)
            origin = Origin(source_id=chat.id)
            # Соединение не установилось: обычная ошибка (повторится), а не «нет доступа», браузер не ждём
            with pytest.raises(RuntimeError, match="сайт не ответил: ConnectTimeout"):
                await resolve(sync, "https://ict.moscow/news", origin)
            with pytest.raises(NotARecording, match="адрес с ошибкой"):
                await resolve(sync, "https://mizgulin.beget.tech›2024/lab", origin)

    asyncio.run(go())


def test_web_parser_rejects_captcha_login_and_cleans_reader_html(factory, settings):
    from monitor.links import canonical_url, classify, extract_urls
    from monitor.resolvers.base import NoAccess

    # Канонизация убирает UTM, ysclid, etext, doing_wp_cron и #:~:text=...
    assert canonical_url("https://sewiki.ru/OPM#:~:text=abc") == "https://sewiki.ru/OPM"
    assert canonical_url("https://yace.yandex.ru/?ysclid=123&utm_source=vk") == "https://yace.yandex.ru/"
    assert canonical_url("https://baguzin.ru/wp/donella/?doing_wp_cron=123&etext=456") == "https://baguzin.ru/wp/donella/"
    assert web._dedup_url_key("https://forms.yandex.ru/u/abc/") == web._dedup_url_key("http://www.forms.yandex.ru/u/abc")

    # Битые хосты без домена отбрасываются, а VK ?z=video и Яндекс.Видео классифицируются как video
    assert extract_urls("сломано https://www и http://techinvestlab но https://sewiki.ru/OPM ок") == ["https://sewiki.ru/OPM"]
    assert classify("https://vk.com/sber_university?z=video-184379939_456239653") == "video"
    assert classify("https://yandex.ru/video/preview/13893923998867635444") == "video"

    # Детектор капч, WAF и экранов входа
    assert web.detect_garbage_page("Яндекс", "Подтвердите, что запросы отправляли вы, а не робот") is not None
    assert web.detect_garbage_page("www.incose.org", "Выполнение проверки безопасности. Этот веб-сайт использует сервис безопасности для защиты от вредоносных ботов.") is not None
    assert web.detect_garbage_page("Access Denied", "You don't have permission to access http://www.mitre.org/ on this server.") is not None
    assert web.detect_garbage_page("Ошибка", "Информация о контенте Ошибка Файл недоступен", "https://vk.ru/doc1_2") is not None
    assert web.detect_garbage_page("Вход", "Выполнить вход, используя учетную запись организации", "https://keys.urfu.ru/auth") is not None
    assert web.detect_garbage_page("Вход ВКонтакте", "Наведите камеру устройства на QR-код") is not None

    # Упрощённый HTML вырезает пустые ссылки, BOM, JSON-дампы, cookie-баннеры и фоны
    dirty = (
        '<p>\ufeffJump to navigation</p>'
        '<a href=""><h1>Заголовок статьи</h1></a>'
        '<img src="https://ex.ru/main_bg.webp" alt="Фон">'
        '<p>На этом сайте используются Cookies. Условия читайте здесь.</p>'
        '<p>{"pages":{"search":{"query":"videoid:123","originalQuery":"","serpid":"999","a":1,"b":2,"c":3,"d":4,"e":5}}}</p>'
        '<p>Полезный текст о системной инженерии и моделях.</p>'
    )
    clean = web.simplify_article_html(dirty, "https://ex.ru/page")
    assert "Заголовок статьи" in clean and "Полезный текст" in clean
    assert "Jump to navigation" not in clean
    assert "Cookies" not in clean
    assert '"pages"' not in clean
    assert "main_bg.webp" not in clean
    assert 'href=""' not in clean

    # Яндекс.Форма получает реальное название вместо «Яндекс Формы»
    title, html, plain = web.build_form_snapshot(
        "Яндекс Формы",
        "Яндекс Формы\nВойти\nФорма два Онтология\n*\nУкажите пять ключевых концептов\nОтправить",
    )
    assert title == "Форма два Онтология"
    assert "Войти" not in html and "Отправить" not in plain

    # Google Таблица экспортируется в чистый XLSX
    sheet_url = "https://docs.google.com/spreadsheets/d/1CLS3zlltvaacyhLJnyN70nXvwxYqy7ilsYdAsG0PDUA/edit?usp=sharing"
    xlsx_url = web.google_sheet_export_url(sheet_url)
    assert xlsx_url == "https://docs.google.com/spreadsheets/d/1CLS3zlltvaacyhLJnyN70nXvwxYqy7ilsYdAsG0PDUA/export?format=xlsx"
    post(factory, sheet_url)
    xlsx_resp = httpx.Response(
        200,
        content=b"PK\x03\x04fake-xlsx",
        headers={
            "content-type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "content-disposition": 'attachment; filename="Grades.xlsx"',
        },
    )
    report = run(factory, settings, "other", {xlsx_url: xlsx_resp})
    assert report.links == {"resolved": 1}
    art = arts(factory)[f"web:{canonical_url(sheet_url)}"]
    assert art.title == "Grades.xlsx" and art.meta_json["web"]["kind"] == "file"

    # Крупный PDF (> 5 МБ) больше не отбрасывается 5-мегабайтным лимитом HTML
    pdf_url = "https://example.org/big_book.pdf"
    post(factory, pdf_url)
    big_pdf = httpx.Response(200, content=b"%PDF-1.4\n" + b"0" * (6 * 1024 * 1024), headers={"content-type": "application/pdf"})
    report2 = run(factory, settings, "other", {pdf_url: big_pdf})
    assert report2.links == {"resolved": 1}

    # Страница с капчей честно получает no_access и не сохраняется
    cap_url = "https://scale.yandex.cloud/event"
    post(factory, cap_url)
    cap_html = httpx.Response(
        200,
        text="<html><head><title>Яндекс</title></head><body><p>Подтвердите, что запросы отправляли вы, а не робот. " * 10 + "</p></body></html>",
        headers={"content-type": "text/html; charset=utf-8"},
    )
    report3 = run(factory, settings, "other", {cap_url: cap_html})
    assert report3.links == {"no_access": 1}
    assert f"web:{cap_url}" not in arts(factory)


# --- видео ---

INFO = {
    "id": "abc123", "extractor_key": "Youtube", "title": "Системное мышление за 10 минут", "uploader": "Канал",
    "upload_date": "20260920", "duration": 600, "description": "Описание видео", "language": "ru",
    "webpage_url": "https://www.youtube.com/watch?v=abc123", "thumbnail": "https://i.ytimg.com/vi/abc123/hq.jpg",
    "subtitles": {},
    "automatic_captions": {"ru-orig": [{"ext": "json3", "url": "https://subs.example/ru.json3"}],
                           "en": [{"ext": "vtt", "url": "https://subs.example/en.vtt"}]},
}
JSON3 = '{"events": [{"tStartMs": 0, "dDurationMs": 3000, "segs": [{"utf8": "Сегодня про системы"}]},' \
        ' {"tStartMs": 61000, "dDurationMs": 4000, "segs": [{"utf8": "Задание: эссе к пятнице"}]}]}'


def test_video_card_with_site_subtitles(factory, settings):
    url = "https://www.youtube.com/watch?v=abc123"
    post(factory, url)

    async def go():
        with factory() as s:
            async with video.open_resolver(settings, s, transport=transport({
                "https://i.ytimg.com": httpx.Response(200, content=b"jpeg", headers={"content-type": "image/jpeg"}),
                "https://subs.example/ru.json3": httpx.Response(200, text=JSON3),
            }), retry_delay=0, extract=lambda u: INFO) as resolve:
                link = s.scalar(select(Link))
                item = s.get(Item, link.item_id)
                await resolve(ArtifactSync(s, settings), url, Origin(item.source_id, item.id, link.id))
                s.commit()

    asyncio.run(go())
    with factory() as s:
        folder = s.scalar(select(Artifact).where(Artifact.external_key == "video:youtube:abc123"))
        assert is_recording(folder) and not is_pair_recording(folder)
        assert folder.meta_json["recording"]["start"] is None and folder.meta_json["recording"]["duration_s"] == 600
        assert folder.meta_json["external_video"]["uploader"] == "Канал"
        t = transcript_of(folder)
        assert (t["source"], t["model"]) == ("site_subtitles", "субтитры Youtube (автоматические)")
        assert [c.text for c in s.scalars(select(Chunk).where(Chunk.artifact_id == folder.id))] == [
            "Сегодня про системы", "Задание: эссе к пятнице"]
        assert pending(s) == []  # копии нет — расшифровывать нечего, субтитры пока остаются


def test_vtt_without_repeats():
    vtt = ("WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nпривет <c>всем</c>\n\n"
           "00:00:03.000 --> 00:00:05.000\nпривет всем\nсегодня лекция\n\n00:01:00.500 --> 00:01:02.000\nзадание\n")
    assert [(s.start, s.text) for s in video.parse_vtt(vtt)] == [(1.0, "привет всем"), (3.0, "сегодня лекция"),
                                                                  (60.5, "задание")]


def test_copy_queue_and_whisper_replaces_subtitles(factory, settings, tmp_path):
    test_video_card_with_site_subtitles(factory, settings)
    with factory() as s:
        folder = s.scalar(select(Artifact).where(Artifact.external_key == "video:youtube:abc123"))
        assert video.queue_copy(s, folder)["status"] == "queued"
        assert video.queue_copy(s, folder)["status"] == "queued"  # повторное нажатие не дублирует
        s.commit()
        folder_id = folder.id

    def fake_download(url, folder, max_bytes):
        path = folder / "video.mp4"
        path.write_bytes(b"not really a video, but stored")
        return path

    assert video.save_queued(factory, settings, download=fake_download) == {"done": 1}
    with factory() as s:
        folder = s.get(Artifact, folder_id)
        assert folder.meta_json["save"]["status"] == "done"
        child = s.scalar(select(Artifact).where(Artifact.parent_id == folder_id, Artifact.kind == "video"))
        assert child is not None and child.blob_id is not None
        assert pending(s) == [folder_id]  # есть копия — наш Whisper заменит субтитры сайта


def test_remux_ts_to_mp4(tmp_path):
    import av
    import numpy as np

    ts = tmp_path / "clip.ts"
    with av.open(str(ts), "w", format="mpegts") as out:
        stream = out.add_stream("mpeg2video", rate=10)
        stream.width, stream.height, stream.pix_fmt = 64, 48, "yuv420p"
        for i in range(10):
            frame = av.VideoFrame.from_ndarray(np.full((48, 64, 3), i * 20, dtype=np.uint8), format="rgb24")
            for packet in stream.encode(frame):
                out.mux(packet)
        for packet in stream.encode():
            out.mux(packet)
    assert video.needs_remux(ts)
    mp4 = video.remux_to_mp4(ts, tmp_path / "clip.mp4")
    with av.open(str(mp4)) as check:
        assert "mp4" in check.format.name and check.streams.video[0].frames in (0, 10)
    assert not video.needs_remux(mp4)
