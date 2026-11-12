"""Текст из документов: форматы, OCR, повторы, дубликаты, обновления, статусы."""

import io
import zipfile
from pathlib import Path

import pymupdf
import pytest
from sqlalchemy import select

from monitor.config import Settings
from monitor.db import make_session_factory
from monitor.models import Artifact, Blob, Chunk
from monitor.normalize.base import split_parts
from monitor.normalize.run import index_items, normalize_pending
from monitor.ocr import find_ocr
from monitor.storage import BlobStore


class FakeOcr:
    def __init__(self, text="Распознанный текст со схемы"):
        self.text = text
        self.calls = 0

    def image_to_text(self, path: Path) -> str:
        self.calls += 1
        return self.text


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, data_dir=tmp_path / "data")


@pytest.fixture
def factory(engine):
    return make_session_factory(engine)


def add(factory, settings, title, data: bytes, kind="document", mime=None, meta=None, parent_id=None) -> int:
    store = BlobStore(settings.blobs_dir)
    sha, path = store.put_bytes(data)
    with factory() as s:
        blob = s.scalar(select(Blob).where(Blob.sha256 == sha))
        if blob is None:
            blob = Blob(sha256=sha, size=len(data), mime=mime, storage_path=str(path))
            s.add(blob)
            s.flush()
        art = Artifact(kind=kind, title=title, mime=mime, size=len(data), blob_id=blob.id, status="stored",
                       parent_id=parent_id, meta_json=meta or {})
        s.add(art)
        s.commit()
        return art.id


def chunks(factory, art_id) -> list[Chunk]:
    with factory() as s:
        return list(s.scalars(select(Chunk).where(Chunk.artifact_id == art_id).order_by(Chunk.position)))


def status(factory, art_id) -> dict:
    with factory() as s:
        return s.get(Artifact, art_id).meta_json["normalized"]


# --- файлы в тестах создаются самими библиотеками ---


def make_pdf(scan_page=True) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Requirements for the essay: 5 pages, deadline Friday.")
    if scan_page:
        # Страница-«скан»: только картинка, текстового слоя нет
        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 40), False)
        pix.clear_with(200)
        doc.new_page().insert_image(pymupdf.Rect(50, 50, 300, 300), pixmap=pix)
    data = doc.tobytes()
    doc.close()
    return data


def make_docx() -> bytes:
    import docx

    d = docx.Document()
    d.add_heading("Эссе по системной инженерии", 1)
    d.add_paragraph("Объём 5 страниц.")
    table = d.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "Срок"
    table.rows[0].cells[1].text = "16 октября"
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def make_pptx() -> bytes:
    from pptx import Presentation

    prs = Presentation()
    for title, notes in (("V-модель", "Сказать про верификацию"), ("Жизненный цикл", "")):
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = title
        if notes:
            slide.notes_slide.notes_text_frame.text = notes
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def make_xlsx() -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    wb.active.title = "Оценки"
    wb.active.append(["ФИО", "Эссе"])
    wb.active.append(["Иванов", 5])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def make_epub() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("META-INF/container.xml", '<container><rootfiles><rootfile full-path="OEBPS/c.opf"/></rootfiles></container>')
        zf.writestr("OEBPS/c.opf", '<package><manifest><item id="a" href="one.xhtml"/><item id="b" href="two.xhtml"/>'
                                   '</manifest><spine><itemref idref="b"/><itemref idref="a"/></spine></package>')
        zf.writestr("OEBPS/one.xhtml", "<html><body><p>Вторая глава</p></body></html>")
        zf.writestr("OEBPS/two.xhtml", "<html><body><h1>Первая глава</h1><p>Медоуз</p></body></html>")
    return buf.getvalue()


# --- форматы ---


def test_formats_with_locators(factory, settings):
    ids = {
        "pdf": add(factory, settings, "ТЗ.pdf", make_pdf(), mime="application/pdf"),
        "docx": add(factory, settings, "Эссе.docx", make_docx()),
        "pptx": add(factory, settings, "Лекция.pptx", make_pptx()),
        "xlsx": add(factory, settings, "Оценки.xlsx", make_xlsx()),
        "epub": add(factory, settings, "Книга.epub", make_epub(), mime="application/epub+zip"),
        "html": add(factory, settings, "page.html", b"<html><body><h1>Title</h1><script>x()</script><p>Body</p></body></html>",
                    mime="text/html"),
        "cp1251": add(factory, settings, "readme.txt", "Методичка по курсу".encode("cp1251"), mime="text/plain"),
    }
    ocr = FakeOcr()
    stats = normalize_pending(factory, settings, ocr=ocr)
    assert stats.statuses == {"ok": 7}

    pdf = chunks(factory, ids["pdf"])
    assert [c.locator for c in pdf] == [{"page": 1}, {"page": 2}]
    assert "essay" in pdf[0].text and pdf[1].text == "Распознанный текст со схемы"  # скан ушёл в OCR
    assert ocr.calls == 1

    docx_text = chunks(factory, ids["docx"])[0].text
    assert "Эссе по системной инженерии" in docx_text and "Срок | 16 октября" in docx_text

    slides = chunks(factory, ids["pptx"])
    assert [c.locator for c in slides] == [{"slide": 1}, {"slide": 2}]
    assert "Заметки: Сказать про верификацию" in slides[0].text

    [sheet] = chunks(factory, ids["xlsx"])
    assert sheet.locator == {"sheet": "Оценки"} and "Иванов\t5" in sheet.text

    assert [(c.locator, c.text.split("\n")[0]) for c in chunks(factory, ids["epub"])] == [
        ({"chapter": 1}, "Первая глава"), ({"chapter": 2}, "Вторая глава")]  # порядок по spine
    assert chunks(factory, ids["html"])[0].text == "Title\n\nBody"  # скрипт выброшен
    assert chunks(factory, ids["cp1251"])[0].text == "Методичка по курсу"

    # Повтор ничего не делает
    assert sum(normalize_pending(factory, settings, ocr=ocr).statuses.values()) == 0


def test_statuses_and_waiting_for_ocr(factory, settings):
    doc = add(factory, settings, "Старый.doc", b"\xd0\xcf\x11\xe0 old word", mime="application/msword")
    svg = add(factory, settings, "slide-1.svg", b"<svg/>", kind="photo", mime="image/svg+xml")
    photo = add(factory, settings, "photo_1.jpg", b"\xff\xd8 jpeg", kind="photo")

    stats = normalize_pending(factory, settings, ocr=None)
    assert stats.statuses == {"unsupported": 1, "not_text": 1, "no_ocr": 1}
    assert status(factory, doc)["status"] == "unsupported" and status(factory, svg)["status"] == "not_text"

    # Поставили Tesseract — картинка разбирается, остальное не трогается
    stats = normalize_pending(factory, settings, ocr=FakeOcr())
    assert stats.statuses == {"ok": 1}
    assert chunks(factory, photo)[0].text == "Распознанный текст со схемы"


def test_photo_without_text_is_empty(factory, settings):
    photo = add(factory, settings, "cat.jpg", b"\xff\xd8 cat", kind="photo")
    normalize_pending(factory, settings, ocr=FakeOcr(" ~ |\n"))
    assert status(factory, photo)["status"] == "empty" and chunks(factory, photo) == []


def test_same_file_in_two_places_is_read_once(factory, settings):
    data = b"\xff\xd8 same photo"
    first = add(factory, settings, "a.jpg", data, kind="photo")
    second = add(factory, settings, "b.jpg", data, kind="photo")
    ocr = FakeOcr()
    stats = normalize_pending(factory, settings, ocr=ocr)
    assert ocr.calls == 1 and stats.copied == 1
    assert [c.text for c in chunks(factory, first)] == [c.text for c in chunks(factory, second)]


def test_updated_file_is_read_again(factory, settings):
    art = add(factory, settings, "notes.txt", b"version one", mime="text/plain")
    normalize_pending(factory, settings, ocr=None)
    store = BlobStore(settings.blobs_dir)
    sha, path = store.put_bytes(b"version two")
    with factory() as s:
        blob = Blob(sha256=sha, size=11, storage_path=str(path))
        s.add(blob)
        s.flush()
        s.get(Artifact, art).blob_id = blob.id
        s.commit()
    normalize_pending(factory, settings, ocr=None)
    assert [c.text for c in chunks(factory, art)] == ["version two"]


def test_broken_file_does_not_stop_others(factory, settings):
    broken = add(factory, settings, "broken.pdf", b"not a pdf at all", mime="application/pdf")
    fine = add(factory, settings, "fine.txt", b"fine", mime="text/plain")
    stats = normalize_pending(factory, settings, ocr=None)
    assert stats.statuses == {"failed": 1, "ok": 1}
    assert status(factory, broken)["error"] and chunks(factory, fine)[0].text == "fine"


def test_recording_slide_text_points_to_time(factory, settings):
    with factory() as s:
        rec = Artifact(kind="folder", title="Пара", status="stored", meta_json={"recording": {"start": None}})
        s.add(rec)
        s.commit()
        rec_id = rec.id
    slide = add(factory, settings, "slide-3.txt", b"V-model", mime="text/plain", parent_id=rec_id,
                meta={"slide": 3, "shown": [[812.5, 900.0], [1500.0, 1600.0]]})
    normalize_pending(factory, settings, ocr=None)
    assert chunks(factory, slide)[0].locator == {"slide": 3, "t": 812.5}


def test_items_get_one_chunk(session):
    from datetime import UTC, datetime

    from monitor.connectors.base import RawItem
    from monitor.ingest import save_items
    from monitor.sources_config import SourcesFile, apply_sources

    [chat] = apply_sources(session, SourcesFile.model_validate(
        {"program": {"code": "x", "name": "x"}, "sources": [{"type": "telegram", "name": "Чат", "chat_id": 1}]}))
    now = datetime.now(UTC)
    save_items(session, chat, [RawItem("1", now, text="Эссе до пятницы"), RawItem("2", now, text=None)])
    assert index_items(session) == 1
    assert index_items(session) == 0


def test_split_parts_keeps_paragraphs():
    text = "\n".join(f"Абзац {i} " + "слово " * 50 for i in range(20))
    parts = split_parts(text, size=1000)
    assert len(parts) > 3 and all(len(p.text) <= 1000 for p in parts)
    assert [p.locator["part"] for p in parts] == list(range(1, len(parts) + 1))
    assert all(p.text.startswith("Абзац") for p in parts)


# --- настоящий Tesseract: только если он установлен ---


def test_real_tesseract_reads_russian(tmp_path):
    ocr = find_ocr(Settings(_env_file=None))
    font = Path("C:/Windows/Fonts/arial.ttf")
    if ocr is None or not font.exists():
        pytest.skip("Tesseract или шрифт с кириллицей не найден")
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=200)
    page.insert_text((30, 100), "Постановка задачи", fontsize=36, fontfile=str(font), fontname="arial")
    img = tmp_path / "text.png"
    page.get_pixmap(dpi=150).save(img)
    assert "Постановка задачи" in ocr.image_to_text(img)
