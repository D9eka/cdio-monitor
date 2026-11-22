"""Документы из файловых источников (Диск, eLearn, архивы): места, версии, лента изменений.

Документ = место (external_key), содержимое = блоб (sha256). Два места с одинаковыми байтами
делят блоб, но обновляются независимо. Резолверы источников описывают найденное через RemoteFile,
а всё остальное (что новое, что изменилось, что исчезло, что скачать) решается здесь.
"""

import logging
import mimetypes
import shutil
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.archives import (
    ArchiveError,
    LimitExceeded,
    Limits,
    PasswordRequired,
    Unsupported,
    archive_format,
    extract,
)
from monitor.config import Settings
from monitor.models import Artifact, ArtifactEvent, ArtifactSource, ArtifactVersion, Blob, utcnow
from monitor.storage import BlobStore, file_sha256

log = logging.getLogger(__name__)

# Скачать содержимое в указанный путь
Download = Callable[[Path], Awaitable[None]]


@dataclass
class RemoteFile:
    """Файл или папка, как их видит источник."""

    external_key: str  # постоянный ключ места: yadisk:<resource_id>
    title: str
    path: str  # путь внутри источника: по нему склеиваются «удалён и залит заново»
    is_folder: bool = False
    mime: str | None = None
    size: int | None = None
    sha256: str | None = None  # если источник отдаёт хеш заранее, лишний раз не скачиваем
    modified_at: datetime | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        return self.sha256 or f"{self.size}:{self.modified_at.isoformat() if self.modified_at else ''}"


@dataclass
class Origin:
    """Откуда пришли: источник, сообщение и ссылка в нём, курс."""

    source_id: int
    item_id: int | None = None
    link_id: int | None = None
    course_id: int | None = None


@dataclass
class Recording:
    """Запись пары: когда шла. По времени и курсу запись находит свою пару в расписании."""

    start: datetime | None
    end: datetime | None = None
    duration_s: int | None = None

    def as_meta(self) -> dict[str, Any]:
        return {"start": self.start.isoformat() if self.start else None,
                "end": self.end.isoformat() if self.end else None,
                "duration_s": self.duration_s}


def recording_info(art: Artifact) -> dict[str, Any] | None:
    """meta.recording документа-записи ({start, end, duration_s}) или None, если это не запись."""
    if art.kind != "folder":
        return None
    return (art.meta_json or {}).get("recording")


def is_recording(art: Artifact) -> bool:
    """Открывается в плеере: запись пары или видео по ссылке."""
    return recording_info(art) is not None


VIDEO_CATEGORIES = ("pair", "material", "consultation", "other")


def is_pair_recording(art: Artifact) -> bool:
    """Запись самой пары (BBB, Толк или загруженная с категорией pair), а не доп. видео."""
    info = recording_info(art)
    if info is None:
        return False
    cat = info.get("category")
    if cat is not None:
        return cat == "pair"
    return "external_video" not in (art.meta_json or {})


def recording_videos(session: Session, folder: Artifact) -> list[Artifact]:
    """Видео и аудио записи в порядке для плеера и расшифровки: сначала то, где есть звук.

    У BBB звук идёт с камерой (video-0, webcams), а демонстрация экрана (deskshare) беззвучная.
    Есть ли звук, выясняет расшифровка и запоминает в meta.audio; до этого решает имя файла.
    """
    videos = [a for a in session.scalars(select(Artifact).where(
        Artifact.parent_id == folder.id, Artifact.kind.in_(("video", "audio"))))
              if a.blob_id is not None and a.removed_at is None]
    videos.sort(key=lambda a: ((a.meta_json or {}).get("audio") is False, not (a.title or "").startswith("video-0"),
                               "deskshare" in (a.title or ""), a.title or ""))
    return videos


@dataclass
class SyncStats:
    events: Counter = field(default_factory=Counter)
    statuses: Counter = field(default_factory=Counter)
    downloaded_files: int = 0
    downloaded_bytes: int = 0


class ArtifactSync:
    def __init__(self, session: Session, settings: Settings, stats: SyncStats | None = None):
        self.session = session
        self.settings = settings
        self.store = BlobStore(settings.blobs_dir)
        self.stats = stats or SyncStats()
        self.max_bytes = settings.download_max_mb * 1024 * 1024
        self.limits = Limits(
            max_total_bytes=settings.archive_max_total_mb * 1024 * 1024,
            max_files=settings.archive_max_files,
        )

    # --- папки ---

    def folder(self, rf: RemoteFile, origin: Origin, parent: Artifact | None = None) -> Artifact:
        art, _ = self._locate(rf, origin, parent)
        art.status = "stored"
        self.checkpoint()  # дальше обычно сеть: список файлов папки
        return art

    def checkpoint(self) -> None:
        """Сохранить сделанное перед долгой сетевой операцией.

        Открытая запись держит SQLite: пока качается файл, ни сайт, ни другие задачи не могут писать
        («database is locked»). Сохранённый документ без содержимого остаётся pending и докачается
        при следующем прогоне, так что потерять тут нечего.
        """
        if self.session.in_transaction():
            self.session.commit()

    async def bundle(
        self,
        folder: RemoteFile,
        files: list[tuple[RemoteFile, Download]],
        origin: Origin,
        parent: Artifact | None = None,
        recording: Recording | None = None,
    ) -> Artifact:
        """Папка с файлами за один вызов: запись пары, модуль курса, папка Диска.

        Файлы, которых больше нет в списке, помечаются удалёнными. Список должен быть полным.
        recording — папка является записью пары: так её узнают сайт и расписание, из какого бы
        источника она ни пришла.
        """
        art = self.folder(folder, origin, parent)
        if recording is not None:
            self._meta(art, recording=recording.as_meta())
        for rf, download in files:
            await self.file(rf, origin, download, parent=art)
        self.missing(art, {rf.external_key for rf, _ in files})
        return art

    def rebind_reuploads(self, parent: Artifact, listing: list[RemoteFile]) -> None:
        """Файл удалили и залили заново с тем же путём: у него новый ключ, но для нас это новая версия.

        Старый документ получает новый ключ, и дальше file() увидит обновление, а не удаление и добавление.
        """
        keys = {rf.external_key for rf in listing}
        known = set(
            self.session.scalars(select(Artifact.external_key).where(Artifact.external_key.in_(keys)))
        )
        orphans = {
            (a.meta_json or {}).get("path"): a
            for a in self._children(parent)
            if a.external_key not in keys and a.kind != "folder"
        }
        for rf in listing:
            if rf.is_folder or rf.external_key in known:
                continue
            old = orphans.pop(rf.path, None)
            if old is not None:
                self._meta(old, previous_key=old.external_key)
                old.external_key = rf.external_key

    def missing(self, parent: Artifact, seen_keys: set[str]) -> None:
        """Всё, что раньше лежало в папке и не встретилось сейчас, помечается удалённым."""
        for child in self._children(parent):
            if child.removed_at is None and child.external_key not in seen_keys:
                self.remove(child)

    def remove(self, art: Artifact) -> None:
        """Место исчезло. Документ и его версии остаются: может пригодиться и может вернуться."""
        if art.removed_at is not None:
            return
        now = utcnow()
        art.removed_at = now
        self._event(art, "removed")
        stack = list(self._children(art))
        while stack:  # содержимое удалённой папки тоже исчезло, но события достаточно одного
            child = stack.pop()
            if child.removed_at is None:
                child.removed_at = now
                stack.extend(self._children(child))

    # --- файлы ---

    async def file(
        self, rf: RemoteFile, origin: Origin, download: Download, parent: Artifact | None = None
    ) -> Artifact:
        # Сначала решаем, нужно ли качать, и качаем, а уже потом пишем документ в базу:
        # так во время скачивания база свободна, а при ошибке не остаётся пустого документа
        known = self.session.scalar(select(Artifact).where(Artifact.external_key == rf.external_key))
        fingerprint = rf.fingerprint
        changed = known is not None and fingerprint != (known.meta_json or {}).get("fingerprint")
        needed = known is None or changed or known.status in ("pending", "failed", "too_large")

        blob, error = None, None
        too_large = needed and rf.size is not None and rf.size > self.max_bytes
        if needed and not too_large:
            blob = self._blob_by_sha(rf.sha256) if rf.sha256 else None
            if blob is None:
                try:
                    blob = await self._download(download, rf.mime)
                except Exception as exc:
                    log.warning("Не удалось скачать %s: %s", rf.title, exc)
                    error = exc

        art, _ = self._locate(rf, origin, parent)
        self._meta(art, fingerprint=fingerprint)
        if not needed:
            return art
        if too_large:
            if changed:
                self._event(art, "updated", too_large=True)
            art.status = "too_large"
            self.stats.statuses["too_large"] += 1
            return art
        if error is not None:
            art.status = "failed"
            self._meta(art, error=f"{type(error).__name__}: {error}")
            self.stats.statuses["failed"] += 1
            return art

        if art.blob_id == blob.id and art.status == "stored":
            return art  # отпечаток изменился, а байты те же
        had_content = art.blob_id is not None
        self._new_version(art, blob, rf.modified_at)
        if had_content:
            self._event(art, "updated")
        await self._unpack(art, blob, origin)
        return art

    async def fill(self, art: Artifact, download: Download, origin: Origin, size: int | None = None) -> Artifact:
        """Содержимое для уже известного документа без постоянного ключа места: вложение сообщения,
        которое пришло без файла и догружается позже (из папки экспорта, через API)."""
        if size is not None and size > self.max_bytes:
            art.status = "too_large"
            self.stats.statuses["too_large"] += 1
            return art
        try:
            blob = await self._download(download, art.mime or mimetypes.guess_type(art.title or "")[0])
        except Exception as exc:
            log.warning("Не удалось получить %s: %s", art.title, exc)
            art.status = "failed"
            self._meta(art, error=f"{type(exc).__name__}: {exc}")
            self.stats.statuses["failed"] += 1
            return art
        if art.blob_id != blob.id:
            self._new_version(art, blob, art.modified_at)
            await self._unpack(art, blob, origin)
        return art

    # --- внутреннее ---

    def _locate(self, rf: RemoteFile, origin: Origin, parent: Artifact | None) -> tuple[Artifact, bool]:
        art = self.session.scalar(select(Artifact).where(Artifact.external_key == rf.external_key))
        created = art is None
        if created:
            art = Artifact(
                external_key=rf.external_key,
                kind=_kind(rf),
                title=rf.title,
                mime=rf.mime,
                size=rf.size,
                parent_id=parent.id if parent else None,
                course_id=origin.course_id,
                status="pending",
                modified_at=rf.modified_at,
                meta_json={"path": rf.path, **rf.meta},
            )
            self.session.add(art)
            self.session.flush()
            self._event(art, "added")
        else:
            if art.removed_at is not None:
                art.removed_at = None
                self._event(art, "restored")
            old_path = (art.meta_json or {}).get("path")
            if art.title != rf.title or old_path != rf.path:
                self._event(art, "renamed", old_title=art.title, old_path=old_path, path=rf.path)
                art.title = rf.title
                self._meta(art, path=rf.path)
            if parent is not None:
                art.parent_id = parent.id
            art.mime = rf.mime or art.mime
            art.modified_at = rf.modified_at or art.modified_at
        self.add_source(art, origin)
        return art, created

    def add_source(self, art: Artifact, origin: Origin) -> None:
        """Ещё одно место, откуда пришёл документ (сообщение, ссылка). Повторы не дублируются."""
        exists = self.session.scalar(
            select(ArtifactSource.id).where(
                ArtifactSource.artifact_id == art.id,
                ArtifactSource.source_id == origin.source_id,
                _eq_or_null(ArtifactSource.item_id, origin.item_id),
                _eq_or_null(ArtifactSource.link_id, origin.link_id),
            )
        )
        if exists is None:
            self.session.add(
                ArtifactSource(
                    artifact_id=art.id,
                    source_id=origin.source_id,
                    item_id=origin.item_id,
                    link_id=origin.link_id,
                )
            )

    def _children(self, parent: Artifact) -> list[Artifact]:
        return list(self.session.scalars(select(Artifact).where(Artifact.parent_id == parent.id)))

    def _blob_by_sha(self, sha: str) -> Blob | None:
        blob = self.session.scalar(select(Blob).where(Blob.sha256 == sha))
        # Строка есть, а файла нет (папку data чистили) — скачаем заново
        return blob if blob is not None and self.store.exists(sha) else None

    async def _download(self, download: Download, mime: str | None) -> Blob:
        self.settings.tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.settings.tmp_dir / f"dl-{uuid.uuid4().hex}"
        self.checkpoint()
        try:
            await download(tmp)
            size = tmp.stat().st_size
            sha, target = self.store.put_file(tmp, move=True)
        finally:
            tmp.unlink(missing_ok=True)
        self.stats.downloaded_files += 1
        self.stats.downloaded_bytes += size
        return self._blob_row(sha, target, size, mime)

    def _blob_row(self, sha: str, target: Path, size: int, mime: str | None) -> Blob:
        blob = self.session.scalar(select(Blob).where(Blob.sha256 == sha))
        if blob is None:
            blob = Blob(sha256=sha, size=size, mime=mime, storage_path=str(target))
            self.session.add(blob)
            self.session.flush()
        return blob

    def _new_version(self, art: Artifact, blob: Blob, modified_at: datetime | None) -> None:
        self.session.add(
            ArtifactVersion(
                artifact_id=art.id, blob_id=blob.id, sha256=blob.sha256, size=blob.size, modified_at=modified_at
            )
        )
        art.blob_id = blob.id
        art.size = blob.size
        art.status = "stored"
        if (art.meta_json or {}).get("error"):
            art.meta_json = {k: v for k, v in art.meta_json.items() if k != "error"}
        self.stats.statuses["stored"] += 1

    async def _unpack(self, art: Artifact, blob: Blob, origin: Origin) -> None:
        fmt = archive_format(art.title, art.mime)
        if fmt is None:
            return
        depth = (art.meta_json or {}).get("archive_depth", 0)
        if depth >= self.settings.archive_max_depth:
            self._meta(art, unpack_error="слишком глубокая вложенность архивов")
            return

        dest = self.settings.tmp_dir / f"unpack-{uuid.uuid4().hex}"
        try:
            try:
                files = extract(self.store.path_for(blob.sha256), fmt, dest, self.limits)
            except PasswordRequired:
                art.status = "needs_password"
                self.stats.statuses["needs_password"] += 1
                return
            except Unsupported as exc:
                art.status = "unsupported"
                self._meta(art, unpack_error=str(exc))
                self.stats.statuses["unsupported"] += 1
                return
            except (LimitExceeded, ArchiveError) as exc:
                self._meta(art, unpack_error=str(exc))
                self.stats.statuses["unpack_failed"] += 1
                return

            base = art.external_key or f"artifact:{art.id}"
            seen = set()
            for f in files:
                rf = RemoteFile(
                    external_key=f"{base}::{f.inner_path}",
                    title=Path(f.inner_path).name,
                    path=f.inner_path,
                    mime=mimetypes.guess_type(f.inner_path)[0],
                    size=f.size,
                    sha256=file_sha256(f.path),
                    meta={"archive_depth": depth + 1},
                )
                seen.add(rf.external_key)
                await self.file(rf, origin, local_copy(f.path), parent=art)
            self.missing(art, seen)
        finally:
            shutil.rmtree(dest, ignore_errors=True)

    def _event(self, art: Artifact, kind: str, **details: Any) -> None:
        self.session.add(ArtifactEvent(artifact_id=art.id, kind=kind, details_json=details))
        self.stats.events[kind] += 1

    @staticmethod
    def _meta(art: Artifact, **values: Any) -> None:
        # Новый словарь, а не правка на месте: иначе SQLAlchemy не заметит изменение JSON
        art.meta_json = {**(art.meta_json or {}), **values}


def _kind(rf: RemoteFile) -> str:
    if rf.is_folder:
        return "folder"
    if archive_format(rf.title, rf.mime):
        return "archive"
    mime = rf.mime or mimetypes.guess_type(rf.title)[0] or ""
    for prefix, kind in (("image/", "photo"), ("video/", "video"), ("audio/", "audio")):
        if mime.startswith(prefix):
            return kind
    return "document"


def _eq_or_null(column, value):
    return column.is_(None) if value is None else column == value


def local_copy(path: Path) -> Download:
    async def copy(target: Path) -> None:
        shutil.copyfile(path, target)

    return copy
