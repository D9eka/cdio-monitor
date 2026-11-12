"""Полнотекстовый индекс по chunks. Пока SQLite FTS5, при переезде на Postgres — tsvector.

Индекс обновляется триггерами: кто бы ни писал chunks (разбор документов, сообщения), поиск
сразу это видит. DDL только для SQLite, на других базах ничего не создаётся.
"""

FTS_TABLE = "chunks_fts"

SQLITE_DDL = [
    f"CREATE VIRTUAL TABLE IF NOT EXISTS {FTS_TABLE} USING fts5("
    "text, content='chunks', content_rowid='id', tokenize='unicode61 remove_diacritics 2')",
    f"CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN "
    f"INSERT INTO {FTS_TABLE}(rowid, text) VALUES (new.id, new.text); END",
    f"CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN "
    f"INSERT INTO {FTS_TABLE}({FTS_TABLE}, rowid, text) VALUES ('delete', old.id, old.text); END",
    f"CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks BEGIN "
    f"INSERT INTO {FTS_TABLE}({FTS_TABLE}, rowid, text) VALUES ('delete', old.id, old.text); "
    f"INSERT INTO {FTS_TABLE}(rowid, text) VALUES (new.id, new.text); END",
]
SQLITE_DROP = ["DROP TRIGGER IF EXISTS chunks_au", "DROP TRIGGER IF EXISTS chunks_ad",
               "DROP TRIGGER IF EXISTS chunks_ai", f"DROP TABLE IF EXISTS {FTS_TABLE}"]


def create_index(connection) -> None:
    """Создаёт индекс и заполняет его тем, что уже есть в chunks."""
    if connection.dialect.name != "sqlite":
        return
    for statement in SQLITE_DDL:
        connection.exec_driver_sql(statement)
    connection.exec_driver_sql(f"INSERT INTO {FTS_TABLE}({FTS_TABLE}) VALUES ('rebuild')")
