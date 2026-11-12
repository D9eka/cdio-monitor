"""OCR через Tesseract (русский и английский). Вызывается как программа, без обёрток.

Нет Tesseract — OCR недоступен, а не ошибка: картинки ждут, пока его поставят (статус no_ocr).
"""

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from monitor.config import Settings

WINDOWS_DEFAULT = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")


class Ocr(Protocol):
    def image_to_text(self, path: Path) -> str: ...


class OcrError(Exception):
    pass


@dataclass
class Tesseract:
    cmd: Path
    langs: str = "rus+eng"
    tessdata: Path | None = None
    timeout: int = 120

    def image_to_text(self, path: Path) -> str:
        args = [str(self.cmd), str(path), "stdout", "-l", self.langs, "--psm", "3"]
        if self.tessdata is not None:
            args += ["--tessdata-dir", str(self.tessdata)]
        try:
            done = subprocess.run(args, capture_output=True, timeout=self.timeout)
        except subprocess.TimeoutExpired as exc:
            raise OcrError(f"OCR дольше {self.timeout} с") from exc
        if done.returncode != 0:
            raise OcrError(done.stderr.decode("utf-8", "replace").strip()[-300:] or f"код {done.returncode}")
        return done.stdout.decode("utf-8", "replace")


def find_ocr(settings: Settings) -> Ocr | None:
    """Tesseract из настроек, из PATH или из стандартной папки Windows; None — не установлен."""
    cmd = settings.tesseract_cmd
    if cmd is None:
        found = shutil.which("tesseract")
        cmd = Path(found) if found else WINDOWS_DEFAULT
    if not cmd.exists():
        return None
    tessdata = settings.tessdata_dir if settings.tessdata_dir.exists() else None
    return Tesseract(cmd, settings.ocr_langs, tessdata)
