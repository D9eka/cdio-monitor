"""Подключение к БД и базовый класс моделей."""

from pathlib import Path

from sqlalchemy import MetaData, create_engine, event
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from monitor.config import get_settings

# Явные имена ограничений: без них Alembic не сможет менять их в SQLite и Postgres одинаково
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def make_engine(url: str | None = None, foreign_keys: bool = True) -> Engine:
    """foreign_keys=False — только для миграций: SQLite пересоздаёт таблицу при ALTER,
    и с включённой проверкой нельзя удалить старую таблицу, на которую ссылаются другие."""
    url = url or get_settings().database_url
    parsed = make_url(url)
    if parsed.drivername.startswith("sqlite"):
        if parsed.database and parsed.database != ":memory:":
            Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(url)
        if foreign_keys:
            event.listen(engine, "connect", _sqlite_pragmas)
        return engine
    return create_engine(url)


def _sqlite_pragmas(dbapi_conn, _record) -> None:
    # SQLite по умолчанию не проверяет внешние ключи.
    # WAL: сайт читает, пока автообновление пишет; busy_timeout — подождать чужую запись, а не упасть
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA busy_timeout=10000")
    cur.close()


def upgrade_db(url: str | None = None) -> None:
    """Применяет миграции Alembic до последней версии."""
    from alembic import command
    from alembic.config import Config

    root = Path(__file__).resolve().parents[2]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.attributes["configure_logger"] = False
    if url:
        cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")


def make_session_factory(engine: Engine | None = None) -> sessionmaker[Session]:
    return sessionmaker(bind=engine or make_engine(), expire_on_commit=False)
