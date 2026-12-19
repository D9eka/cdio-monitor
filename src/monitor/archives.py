"""Распаковка архивов с защитой от zip-бомб. О БД ничего не знает: только файлы.

Вложенные архивы здесь не раскрываются: каждый файл из архива становится документом,
и если он сам архив, его распакует тот же механизм на следующем уровне (artifacts.py).
"""

import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

JUNK_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}
JUNK_DIRS = {"__MACOSX"}

ARCHIVE_EXTENSIONS = {".zip": "zip", ".7z": "7z", ".rar": "rar"}
ARCHIVE_MIMES = {
    "application/zip": "zip",
    "application/x-zip-compressed": "zip",
    "application/x-7z-compressed": "7z",
    "application/vnd.rar": "rar",
    "application/x-rar-compressed": "rar",
    "application/x-rar": "rar",
}


class ArchiveError(Exception):
    pass


class PasswordRequired(ArchiveError):
    pass


class Unsupported(ArchiveError):
    pass


class LimitExceeded(ArchiveError):
    pass


@dataclass
class Limits:
    max_total_bytes: int
    max_files: int


@dataclass
class ExtractedFile:
    inner_path: str  # путь внутри архива, через «/»
    path: Path  # куда распакован
    size: int


def archive_format(name: str | None, mime: str | None) -> str | None:
    """zip / 7z / rar или None, если это не архив."""
    if mime and mime in ARCHIVE_MIMES:
        return ARCHIVE_MIMES[mime]
    if name:
        return ARCHIVE_EXTENSIONS.get(PurePosixPath(name).suffix.lower())
    return None


def extract(path: Path, fmt: str, dest: Path, limits: Limits) -> list[ExtractedFile]:
    if fmt == "zip":
        return _extract_zip(path, dest, limits)
    if fmt == "7z":
        return _extract_7z(path, dest, limits)
    raise Unsupported(f"формат {fmt} пока не поддерживается")


def _is_junk(inner: str) -> bool:
    parts = PurePosixPath(inner).parts
    return bool(set(parts) & JUNK_DIRS) or (parts and parts[-1] in JUNK_NAMES)


def _safe_inner(inner: str) -> str | None:
    """Путь внутри архива без «..» и абсолютных путей: архив не должен писать за пределы папки."""
    parts = [p for p in PurePosixPath(inner.replace("\\", "/")).parts if p not in ("", ".", "/")]
    if not parts or any(p == ".." for p in parts) or ":" in parts[0]:
        return None
    return "/".join(parts)


def _check_limits(sizes: list[int], limits: Limits) -> None:
    if len(sizes) > limits.max_files:
        raise LimitExceeded(f"в архиве {len(sizes)} файлов, лимит {limits.max_files}")
    total = sum(sizes)
    if total > limits.max_total_bytes:
        raise LimitExceeded(f"распакованный размер {total} байт больше лимита {limits.max_total_bytes}")


def _zip_name(info: zipfile.ZipInfo) -> str:
    # Архивы без флага UTF-8 (0x800): macOS/Linux часто пишут UTF-8, русская Windows — cp866
    if info.flag_bits & 0x800:
        return info.filename
    try:
        raw = info.filename.encode("cp437")
    except UnicodeEncodeError:
        return info.filename
    for enc in ("utf-8", "cp866"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return info.filename


def _extract_zip(path: Path, dest: Path, limits: Limits) -> list[ExtractedFile]:
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        raise ArchiveError(f"повреждённый zip: {exc}") from exc
    with zf:
        members = []
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = _safe_inner(_zip_name(info))
            if name is None or _is_junk(name):
                continue
            if info.flag_bits & 0x1:
                raise PasswordRequired("zip защищён паролем")
            members.append((info, name))
        # Размеры из заголовков: проверяем до распаковки
        _check_limits([info.file_size for info, _ in members], limits)

        result = []
        written = 0
        dest.mkdir(parents=True, exist_ok=True)
        for idx, (info, name) in enumerate(members):
            target = dest / name
            # На Windows для очень длинных путей (>= 240 символов) используем короткое временное имя,
            # чтобы не упираться в лимит MAX_PATH (260), сохраняя настоящее имя в ExtractedFile.name
            if len(str(target.resolve())) >= 240:
                suffix = PurePosixPath(name).suffix[:16]
                target = dest / f"f_{idx:05d}{suffix}"
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, target.open("wb") as out:
                # Заголовкам архива верить нельзя: считаем реально распакованное
                while block := src.read(1024 * 1024):
                    written += len(block)
                    if written > limits.max_total_bytes:
                        raise LimitExceeded("распакованный размер больше лимита")
                    out.write(block)
            result.append(ExtractedFile(name, target, target.stat().st_size))
        return result


def _extract_7z(path: Path, dest: Path, limits: Limits) -> list[ExtractedFile]:
    import py7zr

    try:
        with py7zr.SevenZipFile(path) as zf:
            if zf.needs_password():
                raise PasswordRequired("7z защищён паролем")
            infos = [i for i in zf.list() if not i.is_directory]
    except py7zr.exceptions.ArchiveError as exc:
        raise ArchiveError(f"повреждённый 7z: {exc}") from exc

    wanted = {}
    for info in infos:
        name = _safe_inner(info.filename)
        if name is not None and not _is_junk(name):
            wanted[info.filename] = (name, info.uncompressed or 0)
    _check_limits([size for _, size in wanted.values()], limits)

    raw_dir = dest / ".7z"
    with py7zr.SevenZipFile(path) as zf:
        zf.extract(path=raw_dir, targets=list(wanted))
    result = []
    for original, (name, _) in wanted.items():
        src = raw_dir / original
        if not src.is_file():
            continue
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        src.replace(target)
        result.append(ExtractedFile(name, target, target.stat().st_size))
    return result
