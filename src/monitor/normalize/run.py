"""Разбор всего, что ещё без текста: документы → chunks, сообщения → chunks.

Документ разбирается, если у него есть содержимое (блоб), а разбор отсутствует или устарел:
другой sha (файл обновился) или другая NORMALIZE_VERSION (улучшили извлечение).
Итог разбора лежит в meta.normalized: {sha, version, status, chunks, error}.
Один и тот же файл в разных местах разбирается один раз: куски копируются.
"""

import logging
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from monitor.artifacts import recording_info
from monitor.config import Settings
from monitor.models import Artifact, Blob, Chunk, Item
from monitor.normalize import extractor_for
from monitor.normalize.base import ChunkIn, Context, NotText, OcrUnavailable, Unsupported
from monitor.ocr import Ocr, find_ocr
from monitor.storage import BlobStore

log = logging.getLogger(__name__)

NORMALIZE_VERSION = 1
_AUTO = object()


@dataclass
class NormalizeStats:
    statuses: Counter = field(default_factory=Counter)
    chunks: int = 0
    items: int = 0
    copied: int = 0
    ocr_calls: int = 0
    ocr_seconds: float = 0.0
    stopped_early: bool = False  # кончилось время или лимит, остальное — в следующий раз


def normalize_pending(
    session_factory: sessionmaker[Session],
    settings: Settings,
    limit: int | None = None,
    time_budget: float | None = None,
    ocr: Ocr | None | object = _AUTO,
    progress: Callable[[int, int], None] | None = None,
) -> NormalizeStats:
    stats = NormalizeStats()
    started = time.monotonic()
    ocr = find_ocr(settings) if ocr is _AUTO else ocr
    with session_factory() as session:
        stats.items = index_items(session)
        session.commit()

        todo = _pending(session, ocr_available=ocr is not None)
        done_by_sha = _done_by_sha(session)
        store = BlobStore(settings.blobs_dir)
        for i, (art_id, sha) in enumerate(todo):
            if limit is not None and i >= limit or time_budget is not None and time.monotonic() - started > time_budget:
                stats.stopped_early = True
                break
            if progress:
                progress(i, len(todo))
            art = session.get(Artifact, art_id)
            try:
                status = _normalize_one(session, store, art, sha, done_by_sha, ocr, stats)
                session.commit()
            except Exception as exc:  # один битый файл не останавливает разбор
                session.rollback()
                log.warning("Не удалось разобрать %s: %s", art_id, exc)
                art = session.get(Artifact, art_id)
                _mark(art, sha, "failed", 0, f"{type(exc).__name__}: {exc}"[:500])
                session.commit()
                status = "failed"
            stats.statuses[status] += 1
    return stats


def index_items(session: Session) -> int:
    """Сообщения и записи с текстом получают по куску: поиск и LLM работают с одной таблицей."""
    rows = session.execute(
        select(Item.id, Item.text).outerjoin(Chunk, Chunk.item_id == Item.id)
        .where(Chunk.id.is_(None), Item.text.is_not(None), Item.text != "")
    ).all()
    session.add_all(Chunk(item_id=item_id, position=0, text=text) for item_id, text in rows)
    session.flush()
    return len(rows)


def _pending(session: Session, ocr_available: bool) -> list[tuple[int, str]]:
    rows = session.execute(
        select(Artifact.id, Artifact.meta_json, Blob.sha256).join(Blob, Blob.id == Artifact.blob_id)
        .where(Artifact.kind != "folder", Artifact.removed_at.is_(None)).order_by(Artifact.id)
    ).all()
    todo = []
    for art_id, meta, sha in rows:
        norm = (meta or {}).get("normalized") or {}
        if norm.get("sha") == sha and norm.get("version") == NORMALIZE_VERSION:
            if not (norm.get("status") == "no_ocr" and ocr_available):
                continue  # уже разобран; картинки без OCR ждут, пока Tesseract появится
        todo.append((art_id, sha))
    return todo


def _done_by_sha(session: Session) -> dict[str, int]:
    """sha → документ, у которого этот файл уже разобран текущей версией (для копирования кусков)."""
    result = {}
    for art_id, meta in session.execute(select(Artifact.id, Artifact.meta_json).where(Artifact.kind != "folder")):
        norm = (meta or {}).get("normalized") or {}
        if norm.get("version") == NORMALIZE_VERSION and norm.get("status") in ("ok", "empty", "not_text", "unsupported"):
            result.setdefault(norm["sha"], art_id)
    return result


def _normalize_one(session: Session, store: BlobStore, art: Artifact, sha: str, done_by_sha: dict[str, int],
                   ocr: Ocr | None, stats: NormalizeStats) -> str:
    session.execute(delete(Chunk).where(Chunk.artifact_id == art.id))

    twin_id = done_by_sha.get(sha)
    if twin_id is not None and twin_id != art.id:
        twin = session.get(Artifact, twin_id)
        twin_norm = (twin.meta_json or {}).get("normalized") or {}
        chunks = [ChunkIn(c.text or "", c.locator or {}) for c in
                  session.scalars(select(Chunk).where(Chunk.artifact_id == twin_id).order_by(Chunk.position))]
        status = twin_norm.get("status", "ok")
        _store(session, art, _with_slide_time(session, art, chunks))
        _mark(art, sha, status, len(chunks))
        stats.copied += 1
        stats.chunks += len(chunks)
        return status

    path = store.path_for(sha)
    if not path.exists():
        _mark(art, sha, "failed", 0, "файла нет в хранилище")
        return "failed"

    ctx = Context(ocr=_TimedOcr(ocr, stats) if ocr else None)
    try:
        chunks = extractor_for(art.kind, art.title, art.mime)(path, ctx)
    except Unsupported as exc:
        _mark(art, sha, "unsupported", 0, str(exc) or None)
        done_by_sha.setdefault(sha, art.id)
        return "unsupported"
    except NotText:
        _mark(art, sha, "not_text", 0)
        done_by_sha.setdefault(sha, art.id)
        return "not_text"
    except OcrUnavailable:
        _mark(art, sha, "no_ocr", 0, "нужен OCR: установите Tesseract")
        return "no_ocr"

    chunks = [c for c in chunks if c.text.strip()]
    _store(session, art, _with_slide_time(session, art, chunks))
    status = "ok" if chunks else "empty"
    _mark(art, sha, status, len(chunks))
    done_by_sha.setdefault(sha, art.id)
    stats.chunks += len(chunks)
    return status


def _with_slide_time(session: Session, art: Artifact, chunks: list[ChunkIn]) -> list[ChunkIn]:
    """Текст слайда записи пары: locator — номер слайда и когда его впервые показали (для плеера)."""
    meta = art.meta_json or {}
    if "slide" not in meta or art.parent_id is None:
        return chunks
    parent = session.get(Artifact, art.parent_id)
    if parent is None or recording_info(parent) is None:
        return chunks
    shown = meta.get("shown") or []
    locator: dict[str, Any] = {"slide": meta["slide"], **({"t": shown[0][0]} if shown else {})}
    return [ChunkIn(c.text, {**locator, **({"part": c.locator["part"]} if c.locator.get("part", 1) > 1 else {})})
            for c in chunks]


def _store(session: Session, art: Artifact, chunks: list[ChunkIn]) -> None:
    session.add_all(Chunk(artifact_id=art.id, position=i, locator=c.locator or None, text=c.text)
                    for i, c in enumerate(chunks))
    session.flush()


def _mark(art: Artifact, sha: str, status: str, chunks: int, error: str | None = None) -> None:
    norm = {"sha": sha, "version": NORMALIZE_VERSION, "status": status, "chunks": chunks}
    if error:
        norm["error"] = error
    art.meta_json = {**(art.meta_json or {}), "normalized": norm}


@dataclass
class _TimedOcr:
    inner: Ocr
    stats: NormalizeStats

    def image_to_text(self, path):
        started = time.monotonic()
        try:
            return self.inner.image_to_text(path)
        finally:
            self.stats.ocr_calls += 1
            self.stats.ocr_seconds += time.monotonic() - started
