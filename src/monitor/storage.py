"""Хранилище файлов по хешу содержимого. В БД — только метаданные (таблица blobs)."""

import hashlib
import os
import shutil
import tempfile
from pathlib import Path
from typing import BinaryIO

_CHUNK = 1024 * 1024


class BlobStore:
    """Файлы лежат в root/ab/cd/<sha256>. Одинаковое содержимое хранится один раз."""

    def __init__(self, root: Path):
        self.root = root

    def path_for(self, sha256: str) -> Path:
        return self.root / sha256[:2] / sha256[2:4] / sha256

    def put_bytes(self, data: bytes) -> tuple[str, Path]:
        sha = hashlib.sha256(data).hexdigest()
        target = self.path_for(sha)
        if not target.exists():
            self._write_atomic(target, lambda f: f.write(data))
        return sha, target

    def put_file(self, src: Path, move: bool = False) -> tuple[str, Path]:
        """Кладёт файл в хранилище, хеш считается потоково: годится и для многогигабайтного видео.

        move=True — временный файл переносится, а не копируется (или удаляется, если такой уже есть).
        """
        sha = file_sha256(src)
        target = self.path_for(sha)
        if target.exists():
            if move:
                src.unlink()
        elif move:
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.replace(src, target)
            except OSError:  # другой диск: переносим копированием
                self._write_atomic(target, lambda f: _copy(src, f))
                src.unlink()
        else:
            self._write_atomic(target, lambda f: _copy(src, f))
        return sha, target

    def open(self, sha256: str) -> BinaryIO:
        return self.path_for(sha256).open("rb")

    def exists(self, sha256: str) -> bool:
        return self.path_for(sha256).exists()

    def _write_atomic(self, target: Path, write) -> None:
        # Пишем во временный файл рядом и переименовываем: недописанный файл не попадёт в хранилище
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                write(f)
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(_CHUNK):
            h.update(block)
    return h.hexdigest()


def _copy(src: Path, dst: BinaryIO) -> None:
    with src.open("rb") as f:
        shutil.copyfileobj(f, dst, _CHUNK)
