"""Песочница рабочего пространства агента (data/agent/).

Исходные данные Монитора (eLearn, Telegram, VK, ЛК, monitor.db) — только на чтение.
Внутри data/agent/ агент свободно создаёт, редактирует и удаляет свои файлы, заметки,
билеты, HTML-виджеты, навыки и собственные SQLite-базы (data/agent/workspace/*.db).
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from monitor.config import Settings

SCOPES = ("workspace", "knowledge", "memory", "skills")
MAX_READ_CHARS = 32_000
MAX_WRITE_BYTES = 2 * 1024 * 1024  # 2 МБ на один текстовый файл
MAX_SQL_ROWS = 200
FORBIDDEN_SQL = re.compile(r"\b(attach|detach|load_extension)\b", re.IGNORECASE)


class WorkspaceError(Exception):
    pass


@dataclass
class WorkspaceFile:
    scope: str
    path: str  # posix-путь относительно папки scope
    size: int
    updated_at: str
    ext: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "path": self.path,
            "size": self.size,
            "updated_at": self.updated_at,
            "ext": self.ext,
        }


def scope_root(settings: Settings, scope: str) -> Path:
    if scope not in SCOPES:
        raise WorkspaceError(f"Неизвестная область «{scope}». Допустимы: {', '.join(SCOPES)}")
    root = (settings.agent_dir / scope).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def safe_path(settings: Settings, scope: str, rel_path: str) -> Path:
    """Гарантирует, что путь лежит строго внутри data/agent/<scope>/ без path traversal."""
    root = scope_root(settings, scope)
    clean = (rel_path or "").strip().replace("\\", "/").lstrip("/")
    if not clean or clean in (".", ".."):
        raise WorkspaceError("Пустой или некорректный путь к файлу")
    if ":" in clean.split("/")[0]:
        raise WorkspaceError("Абсолютные пути запрещены")
    target = (root / clean).resolve()
    if not target.is_relative_to(root):
        raise WorkspaceError("Выход за пределы рабочего пространства агента запрещён")
    return target


def list_files(settings: Settings, scope: str = "workspace", prefix: str = "") -> list[WorkspaceFile]:
    root = scope_root(settings, scope)
    base = safe_path(settings, scope, prefix) if prefix.strip() else root
    if not base.exists():
        return []
    out: list[WorkspaceFile] = []
    for p in sorted(base.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if any(part.startswith(".") for part in p.relative_to(root).parts):
            continue
        st = p.stat()
        out.append(
            WorkspaceFile(
                scope=scope,
                path=rel,
                size=st.st_size,
                updated_at=datetime.fromtimestamp(st.st_mtime, UTC).isoformat(),
                ext=p.suffix.lower(),
            )
        )
    return out


def read_text(settings: Settings, scope: str, rel_path: str, *, max_chars: int = MAX_READ_CHARS) -> str:
    target = safe_path(settings, scope, rel_path)
    if not target.exists() or not target.is_file():
        raise WorkspaceError(f"Файл не найден: {scope}/{rel_path}")
    if target.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
        return describe_sqlite(settings, target.relative_to(scope_root(settings, scope)).as_posix())
    data = target.read_text(encoding="utf-8", errors="replace")
    if len(data) > max_chars:
        return data[:max_chars] + f"\n\n... [обрезано, всего {len(data)} символов]"
    return data


def write_text(settings: Settings, scope: str, rel_path: str, content: str, *, append: bool = False) -> WorkspaceFile:
    if scope not in ("workspace", "memory", "skills", "knowledge"):
        raise WorkspaceError(f"Запись в «{scope}» не разрешена")
    raw = content.encode("utf-8")
    if len(raw) > MAX_WRITE_BYTES:
        raise WorkspaceError("Файл слишком большой (максимум 2 МБ)")
    target = safe_path(settings, scope, rel_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if append and target.exists():
        with target.open("a", encoding="utf-8") as f:
            f.write(content)
    else:
        target.write_text(content, encoding="utf-8")
    st = target.stat()
    rel = target.relative_to(scope_root(settings, scope)).as_posix()
    return WorkspaceFile(
        scope=scope,
        path=rel,
        size=st.st_size,
        updated_at=datetime.fromtimestamp(st.st_mtime, UTC).isoformat(),
        ext=target.suffix.lower(),
    )


def edit_text(settings: Settings, scope: str, rel_path: str, old_text: str, new_text: str) -> WorkspaceFile:
    target = safe_path(settings, scope, rel_path)
    if not target.exists() or not target.is_file():
        raise WorkspaceError(f"Файл не найден: {scope}/{rel_path}")
    current = target.read_text(encoding="utf-8")
    if old_text not in current:
        raise WorkspaceError("Указанный фрагмент old_text не найден в файле")
    updated = current.replace(old_text, new_text, 1)
    return write_text(settings, scope, rel_path, updated)


def delete_file(settings: Settings, scope: str, rel_path: str) -> bool:
    target = safe_path(settings, scope, rel_path)
    if not target.exists() or not target.is_file():
        return False
    target.unlink()
    return True


def search_files(settings: Settings, scope: str, query: str, limit: int = 12) -> list[dict[str, Any]]:
    q = (query or "").strip().lower()
    if not q:
        return []
    words = [w for w in re.findall(r"\w+", q) if len(w) > 1] or [q]
    root = scope_root(settings, scope)
    hits: list[dict[str, Any]] = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix.lower() in (".db", ".sqlite", ".sqlite3", ".png", ".jpg", ".pdf"):
            continue
        if any(part.startswith(".") for part in p.relative_to(root).parts):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        low = text.lower()
        score = sum(low.count(w) for w in words)
        if score == 0:
            continue
        idx = min((low.find(w) for w in words if w in low), default=0)
        start = max(0, idx - 120)
        end = min(len(text), idx + 320)
        hits.append({
            "scope": scope,
            "path": p.relative_to(root).as_posix(),
            "score": score,
            "snippet": text[start:end].strip(),
        })
    hits.sort(key=lambda x: x["score"], reverse=True)
    return hits[:limit]


def _db_path(settings: Settings, db_name: str) -> Path:
    clean = (db_name or "study.db").strip()
    if not clean.endswith((".db", ".sqlite", ".sqlite3")):
        clean += ".db"
    target = safe_path(settings, "workspace", clean)
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def describe_sqlite(settings: Settings, db_name: str) -> str:
    path = _db_path(settings, db_name)
    if not path.exists():
        return f"База {db_name} ещё не создана."
    conn = sqlite3.connect(str(path), timeout=5)
    try:
        tables = conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        if not tables:
            return f"База {db_name} пустая (таблиц нет)."
        lines = [f"# SQLite база: {db_name}\n"]
        for name, ddl in tables:
            count = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            lines.append(f"## Таблица `{name}` ({count} строк)\n```sql\n{ddl}\n```")
            rows = conn.execute(f'SELECT * FROM "{name}" LIMIT 15').fetchall()
            if rows:
                cols = [d[0] for d in conn.execute(f'SELECT * FROM "{name}" LIMIT 1').description]
                lines.append("| " + " | ".join(cols) + " |")
                lines.append("| " + " | ".join("---" for _ in cols) + " |")
                for row in rows:
                    lines.append("| " + " | ".join(str(v).replace("\n", " ")[:80] for v in row) + " |")
            lines.append("")
        return "\n".join(lines)
    finally:
        conn.close()


def run_workspace_sql(
    settings: Settings,
    db_name: str,
    sql: str,
    params: list[Any] | None = None,
) -> dict[str, Any]:
    """Создаёт/запрашивает изолированную SQLite-базу строго внутри data/agent/workspace/."""
    stmt = (sql or "").strip()
    if not stmt:
        raise WorkspaceError("Пустой SQL-запрос")
    if FORBIDDEN_SQL.search(stmt):
        raise WorkspaceError("Команды ATTACH/DETACH/LOAD_EXTENSION запрещены в песочнице")
    path = _db_path(settings, db_name)
    conn = sqlite3.connect(str(path), timeout=5)
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        cur = conn.cursor()
        # Поддерживаем мульти-выражения без параметров (например, CREATE TABLE ...; INSERT ...)
        if params is None and ";" in stmt.rstrip(";"):
            cur.executescript(stmt)
            conn.commit()
            return {"ok": True, "db": path.relative_to(scope_root(settings, "workspace")).as_posix(), "rows": [], "columns": [], "rowcount": cur.rowcount}
        cur.execute(stmt, params or [])
        if cur.description is not None:
            cols = [d[0] for d in cur.description]
            rows = cur.fetchmany(MAX_SQL_ROWS)
            truncated = cur.fetchone() is not None
            return {
                "ok": True,
                "db": path.relative_to(scope_root(settings, "workspace")).as_posix(),
                "columns": cols,
                "rows": [list(r) for r in rows],
                "truncated": truncated,
            }
        conn.commit()
        return {
            "ok": True,
            "db": path.relative_to(scope_root(settings, "workspace")).as_posix(),
            "columns": [],
            "rows": [],
            "rowcount": cur.rowcount,
            "lastrowid": cur.lastrowid,
        }
    except sqlite3.Error as exc:
        raise WorkspaceError(f"Ошибка SQLite: {exc}") from exc
    finally:
        conn.close()
