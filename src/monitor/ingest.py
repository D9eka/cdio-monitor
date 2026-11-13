"""Сохранение записей из коннекторов в БД. Идемпотентно: повторное сохранение не создаёт дублей."""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.connectors.base import RawAttachment, RawItem
from monitor.links import classify, extract_urls
from monitor.normalize.html import sanitize_html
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
    course_for = course_resolver(session, source.id)
    enrich(session, source, [r for r in raw_items if r.external_id in known], stats)

    fresh: list[tuple[Item, RawItem]] = []
    for raw in raw_items:
        if raw.external_id in known:
            continue
        known.add(raw.external_id)  # дубли внутри одной пачки тоже пропускаем

        item = Item(
            source_id=source.id,
            course_id=course_for(raw.thread_id),
            thread_id=raw.thread_id,
            revision_key=raw.revision_key,
            edited_at=raw.edited_at,
            external_id=raw.external_id,
            author=raw.author,
            author_id=raw.author_id,
            text=raw.text,
            html=sanitize_html(raw.html),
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
                course_id=item.course_id,
                status="pending",
                modified_at=raw.created_at,
                meta_json=att.meta,
            )
            artifact.sources.append(ArtifactSource(source_id=source.id, item_id=item.id))
            session.add(artifact)
            stats.attachments += 1

    session.flush()
    return stats


def enrich(session: Session, source: Source, raw_items: list[RawItem], stats: IngestStats) -> None:
    """Дописывает к уже сохранённым записям то, чего у них не было: разметку и ссылки (картинки из текста).

    Это не новая версия: текст тот же, просто раньше мы сохраняли из него меньше (или строили разметку иначе).
    """
    for i in range(0, len(raw_items), _IN_BATCH):
        batch = {r.external_id: r for r in raw_items[i : i + _IN_BATCH]}
        for item in session.scalars(select(Item).where(Item.source_id == source.id, Item.external_id.in_(batch))):
            raw = batch[item.external_id]
            # Разметка выводится из того же сообщения, поэтому её можно пересобрать, если мы стали строить её иначе
            html = sanitize_html(raw.html)
            if html and item.html != html:
                item.html = html
            have = {link.url for link in item.links}
            for url in extract_urls(raw.text, raw.extra_urls):
                if url not in have:
                    item.links.append(Link(url=url, kind=classify(url)))
                    stats.links += 1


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


def latest_item(session: Session, source_id: int, thread_id: str) -> Item | None:
    """Последняя версия элемента источника (задания, страницы): записи неизменяемы, правка — новая запись."""
    return session.scalar(select(Item).where(Item.source_id == source_id, Item.thread_id == thread_id)
                          .order_by(Item.created_at.desc(), Item.id.desc()).limit(1))


def course_resolver(session: Session, source_id: int) -> Callable[[str | None], int | None]:
    """Функция «тема → курс» по course_sources источника.

    Тема замаплена — её курс. Иначе курс всего источника, если он ровно один.
    Общий источник → None (разберёт LLM или пользователь в Inbox).
    """
    by_thread: dict[str, int] = {}
    whole: list[int] = []
    for cs in session.scalars(select(CourseSource).where(CourseSource.source_id == source_id)):
        threads = (cs.filter_json or {}).get("thread_ids")
        if threads:
            by_thread.update({t: cs.course_id for t in threads})
        else:
            whole.append(cs.course_id)
    default = whole[0] if len(whole) == 1 else None
    return lambda thread_id: by_thread.get(thread_id, default) if thread_id else default


def reassign_courses(session: Session, source: Source) -> int:
    """Пересчитывает курс у уже сохранённых записей и их вложений после смены маппинга.

    Курс из конфига главнее. Если конфиг курса не даёт, остаётся курс, который угадала нейронка
    (analysis_json.course_id, processing/posts.py).
    """
    course_for = course_resolver(session, source.id)
    changed = 0
    for item in session.scalars(select(Item).where(Item.source_id == source.id)):
        course_id = course_for(item.thread_id) or (item.analysis_json or {}).get("course_id")
        if item.course_id != course_id:
            item.course_id = course_id
            changed += 1
            for artifact in session.scalars(
                select(Artifact).join(ArtifactSource).where(ArtifactSource.item_id == item.id)
            ):
                artifact.course_id = course_id
    return changed
