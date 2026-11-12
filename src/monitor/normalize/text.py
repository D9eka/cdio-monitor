"""Текстовые форматы: HTML, обычный текст, Markdown, код, JSON, EPUB (это zip с HTML) и картинки через OCR."""

import re
import zipfile
from pathlib import Path

from monitor.normalize.base import ChunkIn, Context, NotText, clean, split_parts
from monitor.normalize.html import html_to_text

ENCODINGS = ("utf-8-sig", "cp1251")


def read_text(path: Path, ctx: Context) -> str:
    data = path.read_bytes()[: ctx.max_text_bytes]
    if b"\x00" in data[:4096]:
        raise NotText("двоичный файл")
    for enc in ENCODINGS:
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def extract_plain(path: Path, ctx: Context) -> list[ChunkIn]:
    return split_parts(clean(read_text(path, ctx)))


def extract_html(path: Path, ctx: Context) -> list[ChunkIn]:
    text, _ = html_to_text(read_text(path, ctx))
    return split_parts(clean(text))


def extract_epub(path: Path, ctx: Context) -> list[ChunkIn]:
    """Главы по порядку из оглавления (spine); у каждой части locator {"chapter": n}."""
    with zipfile.ZipFile(path) as zf:
        names = _spine(zf) or sorted(n for n in zf.namelist() if n.lower().endswith((".xhtml", ".html", ".htm")))
        chunks = []
        for n, name in enumerate(names, start=1):
            try:
                raw = zf.read(name)[: ctx.max_text_bytes].decode("utf-8", "replace")
            except KeyError:
                continue
            text, _ = html_to_text(raw)
            for part in split_parts(clean(text)):
                part.locator = {"chapter": n, **({"part": part.locator["part"]} if part.locator["part"] > 1 else {})}
                chunks.append(part)
    return chunks


def _spine(zf: zipfile.ZipFile) -> list[str]:
    try:
        container = zf.read("META-INF/container.xml").decode("utf-8", "replace")
        opf_path = re.search(r'full-path="([^"]+)"', container).group(1)
        opf = zf.read(opf_path).decode("utf-8", "replace")
    except (KeyError, AttributeError):
        return []
    base = opf_path.rsplit("/", 1)[0] + "/" if "/" in opf_path else ""
    hrefs = dict(re.findall(r'<item\b[^>]*\bid="([^"]+)"[^>]*\bhref="([^"]+)"', opf))
    hrefs.update({i: h for h, i in re.findall(r'<item\b[^>]*\bhref="([^"]+)"[^>]*\bid="([^"]+)"', opf)})
    return [base + hrefs[i] for i in re.findall(r'<itemref\b[^>]*\bidref="([^"]+)"', opf) if i in hrefs]


def extract_image(path: Path, ctx: Context) -> list[ChunkIn]:
    text = clean(ctx.need_ocr().image_to_text(path))
    # Шум OCR на фотографиях без текста: пара случайных символов
    if len(re.findall(r"\w", text)) < 4:
        return []
    return [ChunkIn(text, {})]


def not_text(path: Path, ctx: Context) -> list[ChunkIn]:
    raise NotText()
