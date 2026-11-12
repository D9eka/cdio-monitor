"""PDF: текст по страницам. Страница без текстового слоя, но с картинкой (скан) — рендер и OCR."""

import tempfile
from pathlib import Path

import pymupdf

from monitor.normalize.base import ChunkIn, Context, OcrUnavailable, clean

MIN_TEXT = 20  # меньше — считаем, что текстового слоя нет
OCR_DPI = 200


def extract(path: Path, ctx: Context) -> list[ChunkIn]:
    chunks = []
    ocr_pages = 0
    with pymupdf.open(path) as doc:
        for n, page in enumerate(doc, start=1):
            text = clean(page.get_text())
            if len(text) < MIN_TEXT and page.get_images() and ocr_pages < ctx.max_ocr_pages:
                try:
                    text = clean(_ocr_page(page, ctx)) or text
                    ocr_pages += 1
                except OcrUnavailable:
                    if not chunks and n == len(doc):
                        raise  # весь документ — скан, а OCR нет: пусть подождёт Tesseract
            if text:
                chunks.append(ChunkIn(text, {"page": n}))
    return chunks


def _ocr_page(page: "pymupdf.Page", ctx: Context) -> str:
    ocr = ctx.need_ocr()
    pix = page.get_pixmap(dpi=OCR_DPI)
    with tempfile.TemporaryDirectory() as tmp:
        img = Path(tmp) / "page.png"
        pix.save(img)
        return ocr.image_to_text(img)
