"""Нормализация: текст из разных форматов («текст + где он в оригинале»), см. base.py.

Реестр: формат → функция извлечения. Новый формат = функция и строка здесь.
Сначала смотрим на mime, если он ничего не сказал, — на расширение.
"""

import importlib
import mimetypes
from pathlib import PurePath

from monitor.normalize.base import Extractor, Unsupported

# "модуль:функция", чтобы тяжёлые библиотеки грузились только когда нужны
BY_MIME = {
    "application/pdf": "pdf:extract",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "office:extract_docx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "office:extract_pptx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "office:extract_xlsx",
    "application/epub+zip": "text:extract_epub",
    "text/html": "text:extract_html",
    "application/xhtml+xml": "text:extract_html",
    "application/json": "text:extract_plain",
    "image/jpeg": "text:extract_image",
    "image/png": "text:extract_image",
    "image/webp": "text:extract_image",
    "image/bmp": "text:extract_image",
    "image/gif": "text:extract_image",
    "image/tiff": "text:extract_image",
    "image/svg+xml": "text:not_text",  # слайды BBB: их текст лежит рядом отдельными .txt
}
BY_SUFFIX = {
    ".pdf": "pdf:extract",
    ".docx": "office:extract_docx",
    ".pptx": "office:extract_pptx",
    ".xlsx": "office:extract_xlsx",
    ".epub": "text:extract_epub",
    ".html": "text:extract_html",
    ".htm": "text:extract_html",
    ".jpg": "text:extract_image",
    ".jpeg": "text:extract_image",
    ".png": "text:extract_image",
    ".webp": "text:extract_image",
    ".svg": "text:not_text",
    ".md": "text:extract_plain",
    ".puml": "text:extract_plain",
    ".csv": "text:extract_plain",
}
# Текст есть, но разбирать не умеем: старые двоичные форматы Office
UNSUPPORTED = {"application/msword", "application/vnd.ms-powerpoint", "application/vnd.ms-excel", ".doc", ".ppt", ".xls"}
NOT_TEXT_KINDS = {"video", "audio", "voice", "archive", "folder"}


def extractor_for(kind: str, title: str | None, mime: str | None) -> Extractor:
    """Функция извлечения для документа. Unsupported — формат с текстом, который не разбираем;
    функция not_text — текста по природе нет."""
    suffix = PurePath(title or "").suffix.lower()
    mime = (mime or mimetypes.guess_type(title or "")[0] or "").lower()
    if kind in NOT_TEXT_KINDS:
        return _load("text:not_text")
    if mime in UNSUPPORTED or suffix in UNSUPPORTED:
        raise Unsupported(f"формат {suffix or mime} не разбирается")
    target = BY_MIME.get(mime) or BY_SUFFIX.get(suffix)
    if target is None and mime.startswith("text/"):
        target = "text:extract_plain"  # txt, код, css, csv
    if target is None:
        raise Unsupported(f"формат {suffix or mime or 'без расширения'} не разбирается")
    return _load(target)


def _load(target: str) -> Extractor:
    module, func = target.split(":")
    return getattr(importlib.import_module(f"monitor.normalize.{module}"), func)
