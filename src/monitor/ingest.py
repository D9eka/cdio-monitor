"""Сохранение записей из коннекторов в БД. Идемпотентно: повторное сохранение не создаёт дублей."""

import hashlib
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.connectors.base import RawAttachment, RawItem
from monitor.links import classify, extract_urls
from monitor.models import Artifact, ArtifactSource, CourseSource, Item, Link, Source, utcnow

_IN_BATCH = 500


@dataclass
class IngestStats:
    items: int = 0
    links: int = 0
    attachments: int = 0


def save_items(session: Session, source: Source, raw_items: list[RawItem]) -> IngestStats:
    """Добавляет новые items с их ссылками и вложениями (artifacts со статусом pending).

    Уже сохранённые (source_id, external_id) пропускаются. Коммит делает вызывающий код,
    чтобы записи и новый курсор попали в одну транзакцию.
    """
    stats = IngestStats()
    if not raw_items:
        return stats

    known = _existing_ids(session, source.id, [r.external_id for r in raw_items])
    course_id = _single_course(session, source.id)

    fresh: list[tuple[Item, RawItem]] = []
    for raw in raw_items:
        if raw.external_id in known:
            continue
        known.add(raw.external_id)  # дубли внутри одной пачки тоже пропускаем

        item = Item(
            source_id=source.id,
            course_id=course_id,
            external_id=raw.external_id,
            author=raw.author,
            author_id=raw.author_id,
            text=raw.text,
            url=raw.url,
            created_at=raw.created_at,
            reply_to_external_id=raw.reply_to_external_id,
            raw_json=raw.raw,
            hash=item_hash(raw.text, raw.attachments),
        )
        for url in extract_urls(raw.text, raw.extra_urls):
            item.links.append(Link(url=url, kind=classify(url)))
            stats.links += 1
        session.add(item)
        fresh.append((item, raw))
        stats.items += 1

    session.flush()  # нужны id новых items для provenance вложений

    for item, raw in fresh:
        for att in raw.attachments:
            artifact = Artifact(
                kind=att.kind,
                title=att.file_name,
                mime=att.mime,
                size=att.size,
                course_id=course_id,
                status="pending",
                modified_at=raw.created_at,
                meta_json=att.meta,
            )
            artifact.sources.append(ArtifactSource(source_id=source.id, item_id=item.id))
            session.add(artifact)
            stats.attachments += 1

    session.flush()
    return stats


def store_batch(session: Session, source: Source, raw_items: list[RawItem], cursor: dict) -> IngestStats:
    """Сохраняет пачку и новый курсор одной транзакцией: упали посреди — курсор не сдвинулся."""
    stats = save_items(session, source, raw_items)
    source.cursor = cursor
    source.last_synced_at = utcnow()
    source.last_status = "ok"
    session.commit()
    return stats


def item_hash(text: str | None, attachments: list[RawAttachment]) -> str:
    """Хеш содержимого записи: пригодится, чтобы узнавать одно и то же из разных каналов."""
    h = hashlib.sha256((text or "").encode("utf-8"))
    for a in attachments:
        h.update(f"|{a.kind}:{a.file_name}:{a.size}".encode())
    return h.hexdigest()


def _existing_ids(session: Session, source_id: int, external_ids: list[str]) -> set[str]:
    found: set[str] = set()
    for i in range(0, len(external_ids), _IN_BATCH):
        batch = external_ids[i : i + _IN_BATCH]
        found.update(
            session.scalars(
                select(Item.external_id).where(Item.source_id == source_id, Item.external_id.in_(batch))
            )
        )
    return found


def _single_course(session: Session, source_id: int) -> int | None:
    """Курс источника, если он ровно один. Общий источник → None (разберёт LLM или Inbox)."""
    ids = list(session.scalars(select(CourseSource.course_id).where(CourseSource.source_id == source_id)))
    return ids[0] if len(ids) == 1 else None
