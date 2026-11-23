"""Поиск по всему собранному: тексты документов, слайды записей, сообщения и задания.

Запрос превращается в префиксы слов с грубым отсечением русских окончаний: «системная инженерия»
находит «системной инженерии». Результаты собираются по документу или записи (лучший кусок
с фрагментом), одинаковые файлы и версии одного задания показываются один раз.
"""

import json
import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from monitor.artifacts import recording_info
from monitor.models import Artifact, Course, Item, Source
from monitor.search_index import FTS_TABLE

MARK_START, MARK_END = "\x02", "\x03"  # границы подсветки в фрагменте: сайт превращает их в <mark>
ENDINGS = re.compile(
    r"(иями|ями|ами|ого|его|ому|ему|ыми|ими|ией|ия|ии|ию|ие|ий|ый|ой|ая|яя|ое|ее|ые|ую|юю|ов|ев|ам|ям|ах|ях|ом|ем|ых|их|а|я|ы|и|у|ю|е|о|ь)$"
)
MIN_STEM = 4


@dataclass
class Hit:
    type: str  # document / slide / transcript / item
    id: int  # документ или запись
    title: str
    course: dict | None
    snippet: str
    locator: dict[str, Any] | None
    rank: float
    hits: int = 1
    extra: dict[str, Any] = field(default_factory=dict)


def fts_query(q: str) -> str | None:
    terms = []
    words = re.findall(r"\w+", q.lower())
    # Одна буква («V-модель») как префикс совпадёт почти со всем: её пропускаем, если есть другие слова
    words = [w for w in words if len(w) > 1] or words
    for word in words:
        stem = ENDINGS.sub("", word) if len(word) > MIN_STEM + 1 else word
        stem = stem if len(stem) >= MIN_STEM or len(word) <= MIN_STEM else word
        terms.append(f'"{stem}"*')
    return " ".join(terms) or None


def search(
    session: Session,
    q: str,
    course_id: int | None = None,
    limit: int = 30,
    *,
    settings=None,
) -> list[Hit]:
    query = fts_query(q)
    if session.bind.dialect.name != "sqlite":
        return []
    rows = (
        list(
            session.execute(
                text(
                    f"SELECT c.id, c.artifact_id, c.item_id, c.locator, "
                    f"snippet({FTS_TABLE}, 0, :a, :b, '…', 14) AS snip, bm25({FTS_TABLE}) AS rank "
                    f"FROM {FTS_TABLE} JOIN chunks c ON c.id = {FTS_TABLE}.rowid "
                    f"WHERE {FTS_TABLE} MATCH :q ORDER BY rank LIMIT 400"
                ),
                {"q": query, "a": MARK_START, "b": MARK_END},
            ).all()
        )
        if query is not None
        else []
    )

    courses = {c.id: c for c in session.scalars(select(Course))}
    groups: dict[tuple, Hit] = {}
    for _, art_id, item_id, locator, snip, rank in rows:
        locator = json.loads(locator) if isinstance(locator, str) else locator  # сырой SQL отдаёт JSON строкой
        if art_id is not None:
            art = session.get(Artifact, art_id)
            if art is None or art.removed_at is not None:
                continue
            if course_id is not None and art.course_id != course_id:
                continue
            # Один и тот же файл в разных местах — одна группа (первым идёт место с лучшим совпадением)
            key = ("blob", art.blob_id) if art.blob_id else ("artifact", art_id)
            hit = groups.get(key)
            if hit is None:
                groups[key] = _artifact_hit(session, art, courses, snip, locator, rank)
            else:
                hit.hits += 1
        else:
            item = session.get(Item, item_id)
            if item is None or course_id is not None and item.course_id != course_id:
                continue
            # Версии одного поста (задание правили) — одна группа; темы чата тут ни при чём
            key = ("revision", item.source_id, item.revision_key) if item.revision_key else ("item", item.id)
            hit = groups.get(key)
            if hit is None:
                groups[key] = _item_hit(session, item, courses, snip, rank)
            elif _aware_ts(item) > hit.extra.get("ts", 0):
                # Несколько версий задания: показываем последнюю
                groups[key] = _item_hit(session, item, courses, snip, rank)

    # Семантическое дополнение из локального векторного индекса (если индекс построен и сервер онлайн)
    if settings is not None and q.strip():
        from monitor.agent.embeddings import vector_search_chunks
        from monitor.models import Chunk

        vec_hits = vector_search_chunks(settings, q, top_k=50, min_score=0.35)
        if vec_hits:
            c_map = {c.id: c for c in session.scalars(select(Chunk).where(Chunk.id.in_([cid for cid, _ in vec_hits])))}
            for idx, (cid, vscore) in enumerate(vec_hits):
                ch = c_map.get(cid)
                if ch is None:
                    continue
                snip_plain = (ch.text or "").strip()[:220]
                pseudo_rank = 1.0 - vscore + idx * 0.02  # ниже точных FTS-совпадений, но выше шума
                if ch.artifact_id is not None:
                    art = session.get(Artifact, ch.artifact_id)
                    if art is None or art.removed_at is not None or (course_id is not None and art.course_id != course_id):
                        continue
                    key = ("blob", art.blob_id) if art.blob_id else ("artifact", art.id)
                    if key not in groups:
                        groups[key] = _artifact_hit(session, art, courses, snip_plain, ch.locator, pseudo_rank)
                elif ch.item_id is not None:
                    item = session.get(Item, ch.item_id)
                    if item is None or (course_id is not None and item.course_id != course_id):
                        continue
                    key = ("revision", item.source_id, item.revision_key) if item.revision_key else ("item", item.id)
                    if key not in groups:
                        groups[key] = _item_hit(session, item, courses, snip_plain, pseudo_rank)

    hits = list(groups.values())
    # Активные курсы выше архивных при прочих равных; bm25 — чем меньше, тем лучше
    hits.sort(key=lambda h: (h.rank + (0 if not h.course or h.course.get("active", True) else 5)))
    return hits[:limit]


def _course(c: Course | None) -> dict | None:
    if c is None:
        return None
    return {"id": c.id, "name": c.name, "short": c.short_name or c.name, "active": c.current_status == "active"}


def _artifact_hit(session: Session, art: Artifact, courses: dict, snip: str, locator: dict | None, rank: float) -> Hit:
    if recording_info(art) is not None:  # расшифровка пары: куски самой записи с таймкодом
        return Hit("transcript", art.id, art.title or "Запись пары", _course(courses.get(art.course_id)), snip, locator,
                   rank, extra={"recording_id": art.id})
    parent = session.get(Artifact, art.parent_id) if art.parent_id else None
    if parent is not None and recording_info(parent) is not None:
        return Hit("slide", art.id, parent.title or "Запись пары", _course(courses.get(art.course_id)), snip, locator, rank,
                   extra={"recording_id": parent.id})
    return Hit("document", art.id, art.title or "Документ", _course(courses.get(art.course_id)), snip, locator, rank,
               extra={"kind": art.kind, "folder": parent.title if parent else None})


def _item_hit(session: Session, item: Item, courses: dict, snip: str, rank: float) -> Hit:
    source = session.get(Source, item.source_id)
    first_line = (item.text or "").strip().split("\n", 1)[0][:120]
    return Hit("item", item.id, first_line or "Сообщение", _course(courses.get(item.course_id)), snip, None, rank,
               extra={"url": item.url, "author": item.author, "source": source.type if source else None,
                      "at": item.created_at.isoformat() if item.created_at else None, "ts": _aware_ts(item)})


def _aware_ts(item: Item) -> float:
    return item.created_at.timestamp() if item.created_at else 0.0
