"""История изменений постов: версии одного поста (одинаковый revision_key) и что между ними изменилось.

Сравнение построчное и не знает источников: срок сдачи виден как изменение, потому что это строка
текста «Срок сдачи: …». Метка строки до двоеточия идёт в краткую сводку («изменилось: Срок сдачи»).
"""

import difflib
import re
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.models import Item

LABEL = re.compile(r"^\s*([^:\n]{2,40}):\s")  # «Срок сдачи: 16.10.2026 23:59» → «Срок сдачи»


@dataclass
class Change:
    kind: str  # changed / added / removed
    before: str | None = None
    after: str | None = None
    label: str | None = None


@dataclass
class Version:
    id: int
    created_at: datetime
    text: str
    changes: list[Change] = field(default_factory=list)  # по сравнению с предыдущей версией
    summary: str | None = None


def versions(session: Session, item: Item) -> list[Item]:
    """Все версии поста по времени; у поста без ключа версий — только он сам."""
    if not item.revision_key:
        return [item]
    return list(session.scalars(
        select(Item).where(Item.source_id == item.source_id, Item.revision_key == item.revision_key)
        .order_by(Item.created_at, Item.id)
    ))


def history(session: Session, item: Item) -> list[Version]:
    result: list[Version] = []
    previous: Item | None = None
    for v in versions(session, item):
        version = Version(v.id, v.created_at, v.text or "")
        if previous is not None:
            version.changes = diff(previous.text or "", v.text or "")
            version.summary = summarize(version.changes)
        result.append(version)
        previous = v
    return result


def diff(old: str, new: str) -> list[Change]:
    """Построчно: изменённые строки (было → стало), добавленные и убранные."""
    a = [line for line in old.splitlines() if line.strip()]
    b = [line for line in new.splitlines() if line.strip()]
    changes: list[Change] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        old_lines, new_lines = a[i1:i2], b[j1:j2]
        if tag == "replace":
            # Парами: строка «Срок сдачи: …» стала другой — это изменение, а не удаление и добавление
            for k in range(max(len(old_lines), len(new_lines))):
                before = old_lines[k] if k < len(old_lines) else None
                after = new_lines[k] if k < len(new_lines) else None
                kind = "changed" if before is not None and after is not None else "removed" if after is None else "added"
                changes.append(Change(kind, before, after, _label(after or before)))
        elif tag == "delete":
            changes += [Change("removed", line, None, _label(line)) for line in old_lines]
        else:
            changes += [Change("added", None, line, _label(line)) for line in new_lines]
    return changes


def summarize(changes: list[Change]) -> str:
    """«изменилось: Срок сдачи; добавлено строк: 3» — для бейджа и ленты."""
    if not changes:
        return "текст не изменился"
    labels = list(dict.fromkeys(c.label for c in changes if c.kind == "changed" and c.label))
    parts = []
    if labels:
        parts.append("изменилось: " + ", ".join(labels))
    other_changed = sum(1 for c in changes if c.kind == "changed" and not c.label)
    if other_changed:
        parts.append(f"изменено строк: {other_changed}")
    added = sum(1 for c in changes if c.kind == "added")
    removed = sum(1 for c in changes if c.kind == "removed")
    if added:
        parts.append(f"добавлено строк: {added}")
    if removed:
        parts.append(f"убрано строк: {removed}")
    return "; ".join(parts)


def _label(line: str | None) -> str | None:
    m = LABEL.match(line or "")
    return m.group(1).strip() if m else None
