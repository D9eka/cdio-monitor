"""Контракт извлечения текста: файл → куски «текст + где он в оригинале».

Модуль формата знает только свой формат. Что разбирать, куда класть и что делать с дубликатами,
решает normalize/run.py.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from monitor.ocr import Ocr

PART_CHARS = 2000  # длинный текст режется на части такого размера по границам абзацев


@dataclass
class ChunkIn:
    text: str
    # {"page": 3}, {"slide": 7}, {"sheet": "Лист1"}, {"part": 2}; для слайдов записи ещё {"t": 812.5}
    locator: dict[str, Any] = field(default_factory=dict)


@dataclass
class Context:
    ocr: Ocr | None = None
    max_ocr_pages: int = 60  # сканы на сотни страниц не распознаём целиком
    max_text_bytes: int = 5 * 1024 * 1024
    max_rows: int = 2000
    ocr_used: int = 0  # сколько раз понадобился OCR: для статистики и no_ocr

    def need_ocr(self) -> Ocr:
        if self.ocr is None:
            raise OcrUnavailable()
        self.ocr_used += 1
        return self.ocr


Extractor = Callable[[Path, Context], list[ChunkIn]]


class Unsupported(Exception):
    """Формат с текстом, который не разбираем (старые .doc и .ppt)."""


class NotText(Exception):
    """В файле нет текста по природе: видео, SVG-слайды, архивы."""


class OcrUnavailable(Exception):
    """Нужен OCR, а Tesseract не установлен."""


def split_parts(text: str, size: int = PART_CHARS, key: str = "part") -> list[ChunkIn]:
    """Режет текст на части по абзацам; locator — номер части с 1."""
    paragraphs = [p for p in text.replace("\r\n", "\n").split("\n")]
    parts: list[str] = []
    current: list[str] = []
    length = 0
    for p in paragraphs:
        if current and length + len(p) > size:
            parts.append("\n".join(current))
            current, length = [], 0
        while len(p) > size:  # абзац длиннее части: режем по словам
            cut = p.rfind(" ", 0, size)
            cut = cut if cut > size // 2 else size
            parts.append(p[:cut])
            p = p[cut:].lstrip()
        current.append(p)
        length += len(p) + 1
    if current:
        parts.append("\n".join(current))
    chunks = [ChunkIn(t.strip(), {key: i}) for i, t in enumerate((x for x in parts if x.strip()), start=1)]
    return chunks


def clean(text: str) -> str:
    """Убирает пустые строки подряд и пробелы по краям строк."""
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    out: list[str] = []
    for line in lines:
        if line.strip() or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()
