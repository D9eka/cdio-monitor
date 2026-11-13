"""Полная копия поста: очистка разметки, разметка Telegram, наши адреса вместо внешних, дописывание, API."""

import warnings
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from monitor.api import deps
from monitor.api.app import app
from monitor.connectors.base import RawItem
from monitor.connectors.telegram_export import entities_html
from monitor.db import Base, make_engine, make_session_factory
from monitor.ingest import save_items
from monitor.models import Artifact, ArtifactSource, Blob, Item, Link
from monitor.normalize.html import html_to_text, sanitize_html
from monitor.posts import local_targets, rewrite_html
from monitor.sources_config import SourcesFile, apply_sources, ensure_owner

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    from fastapi.testclient import TestClient

NOW = datetime(2026, 11, 13, 9, 0, tzinfo=UTC)
CFG = {"program": {"code": "x", "name": "x"}, "sources": [{"type": "telegram", "name": "Чат", "chat_id": 1}]}


def test_sanitize_keeps_markup_and_drops_danger():
    html = ('<p onclick="steal()">Текст <b>жирный</b> <a href="javascript:alert(1)">x</a>'
            '<a href="https://disk.yandex.ru/d/A">папка</a></p><script>alert(1)</script>'
            '<style>p{}</style><ul><li>раз</li></ul><img src="https://e/pluginfile.php/1/a.png" onerror="x()">')
    clean = sanitize_html(html)
    for bad in ("onclick", "javascript:", "<script", "<style", "onerror"):
        assert bad not in clean
    for good in ("<b>жирный</b>", 'href="https://disk.yandex.ru/d/A"', "<li>раз</li>", 'src="https://e/pluginfile.php/1/a.png"'):
        assert good in clean
    assert sanitize_html("  ") is None


def test_images_in_text_become_links():
    _, urls = html_to_text('<p>Схема:<img src="https://elearn.urfu.ru/pluginfile.php/9/mod_assign/intro/s.png"></p>')
    assert urls == ["https://elearn.urfu.ru/pluginfile.php/9/mod_assign/intro/s.png"]


def test_telegram_entities_to_html():
    m = {"text_entities": [{"type": "bold", "text": "Дедлайн"}, {"type": "plain", "text": " по эссе\n"},
                           {"type": "text_link", "text": "методичка", "href": "https://disk.yandex.ru/d/A"},
                           {"type": "plain", "text": " и "}, {"type": "code", "text": "<x>"},
                           {"type": "link", "text": "elearn.urfu.ru/mod/assign/view.php?id=5"}]}
    html = entities_html(m)
    assert html.startswith("<p><b>Дедлайн</b> по эссе<br>")
    assert '<a href="https://disk.yandex.ru/d/A">методичка</a>' in html and "<code>&lt;x&gt;</code>" in html
    assert 'href="https://elearn.urfu.ru/mod/assign/view.php?id=5"' in html
    assert entities_html({"text": "просто"}) is None


@pytest.fixture
def db(session):
    [chat] = apply_sources(session, SourcesFile.model_validate(CFG))
    ensure_owner(session, None)
    session.commit()
    return session, chat


def blob(session, sha):
    b = Blob(sha256=sha * 64, size=1, storage_path="x")
    session.add(b)
    session.flush()
    return b.id


def test_enrich_existing_item_without_new_version(db):
    session, chat = db
    save_items(session, chat, [RawItem("1", NOW, text="Схема")])
    session.commit()
    again = RawItem("1", NOW, text="Схема", html="<p><b>Схема</b></p>", extra_urls=["https://e/pluginfile.php/1/s.png"])
    stats = save_items(session, chat, [again])
    assert stats.items == 0 and stats.links == 1
    [item] = session.scalars(select(Item))
    assert item.html == "<p><b>Схема</b></p>" and [link.url for link in item.links] == ["https://e/pluginfile.php/1/s.png"]
    assert save_items(session, chat, [again]).links == 0  # повтор ничего не добавляет


def test_links_point_to_our_copies(db):
    session, chat = db
    save_items(session, chat, [
        RawItem("other", NOW - timedelta(days=1), text="Задание «Эссе»", url="https://elearn.urfu.ru/mod/assign/view.php?id=5"),
        RawItem("1", NOW, text="Всё по паре", html=(
            '<p><a href="https://elearn.urfu.ru/mod/assign/view.php?id=5">задание</a> '
            '<a href="https://bbb.urfu.ru/playback/presentation/2.3/R">запись</a> '
            '<a href="https://disk.yandex.ru/d/F">папка</a> '
            '<a href="https://disk.yandex.ru/i/T">файл</a> '
            '<a href="https://example.com/x">чужое</a>'
            '<img src="https://e/pluginfile.php/1/s.png"></p>'),
            extra_urls=["https://elearn.urfu.ru/mod/assign/view.php?id=5", "https://bbb.urfu.ru/playback/presentation/2.3/R",
                        "https://disk.yandex.ru/d/F", "https://disk.yandex.ru/i/T", "https://example.com/x",
                        "https://e/pluginfile.php/1/s.png"]),
    ])
    item = session.scalar(select(Item).where(Item.external_id == "1"))
    other = session.scalar(select(Item).where(Item.external_id == "other"))
    links = {link.url: link for link in item.links}

    def downloaded(url, **fields):
        art = Artifact(status="stored", **{"meta_json": {}, **fields})
        session.add(art)
        session.flush()
        session.add(ArtifactSource(artifact_id=art.id, source_id=chat.id, item_id=item.id, link_id=links[url].id))
        return art

    rec = downloaded("https://bbb.urfu.ru/playback/presentation/2.3/R", kind="folder", title="Пара",
                     meta_json={"recording": {"start": None}})
    folder = downloaded("https://disk.yandex.ru/d/F", kind="folder", title="Материалы")
    inner = downloaded("https://disk.yandex.ru/d/F", kind="document", title="внутри.pdf", parent_id=folder.id, blob_id=blob(session, "a"))
    doc = downloaded("https://disk.yandex.ru/i/T", kind="document", title="ТЗ.pdf", blob_id=blob(session, "b"),
                     meta_json={"normalized": {"status": "ok"}})
    img = downloaded("https://e/pluginfile.php/1/s.png", kind="photo", title="s.png", blob_id=blob(session, "c"))
    session.flush()

    targets = local_targets(session, item)
    assert targets["https://elearn.urfu.ru/mod/assign/view.php?id=5"].href == f"/posts/{other.id}"
    assert targets["https://bbb.urfu.ru/playback/presentation/2.3/R"].href == f"/recordings/{rec.id}"
    assert targets["https://disk.yandex.ru/d/F"].href == f"/folders/{folder.id}"  # папка, а не файл внутри
    assert targets["https://disk.yandex.ru/i/T"].href == f"/documents/{doc.id}"
    assert "https://example.com/x" not in targets
    assert inner.id != folder.id

    html = rewrite_html(item.html, targets)
    assert f'href="/recordings/{rec.id}"' in html and 'data-local="recording"' in html
    assert 'href="https://example.com/x"' in html and 'target="_blank">чужое' in html  # чужое остаётся внешним
    assert f'src="/api/files/{img.id}"' in html
    assert "Оригинал: https://disk.yandex.ru/d/F" in html  # оригинальный адрес виден в подсказке


def test_post_and_folder_api(tmp_path):
    engine = make_engine(f"sqlite:///{(tmp_path / 'api.db').as_posix()}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as s:
        [chat] = apply_sources(s, SourcesFile.model_validate(CFG))
        ensure_owner(s, None)
        save_items(s, chat, [RawItem("1", NOW, text="Папка", html='<p><a href="https://disk.yandex.ru/d/F">папка</a></p>',
                                     url="https://t.me/c/1/1", extra_urls=["https://disk.yandex.ru/d/F"])])
        item = s.scalar(select(Item))
        folder = Artifact(kind="folder", title="Материалы", status="stored", meta_json={"public_url": "https://disk.yandex.ru/d/F"})
        s.add(folder)
        s.flush()
        sub = Artifact(kind="folder", title="Лекции", status="stored", parent_id=folder.id, meta_json={})
        file = Artifact(kind="document", title="ТЗ.pdf", status="stored", parent_id=folder.id, meta_json={})
        s.add_all([sub, file, ArtifactSource(artifact_id=folder.id, source_id=chat.id, item_id=item.id,
                                             link_id=s.scalar(select(Link.id)))])
        s.commit()
        ids = (item.id, folder.id, sub.id)

    def session_override():
        with factory() as session:
            yield session

    app.dependency_overrides[deps.get_session] = session_override
    try:
        c = TestClient(app)
        post = c.get(f"/api/items/{ids[0]}").json()
        assert f'href="/folders/{ids[1]}"' in post["html"] and post["url"] == "https://t.me/c/1/1"
        assert post["links"][0]["local"] == {"href": f"/folders/{ids[1]}", "kind": "folder", "title": "Материалы"}
        folder = c.get(f"/api/folders/{ids[1]}").json()
        assert [f["title"] for f in folder["folders"]] == ["Лекции"] and [f["title"] for f in folder["files"]] == ["ТЗ.pdf"]
        assert folder["external_url"] == "https://disk.yandex.ru/d/F"
        assert c.get("/api/folders/999999").status_code == 404
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
