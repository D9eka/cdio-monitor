"""полнотекстовый поиск по chunks (SQLite FTS5)

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-12 22:00:00

"""
from typing import Sequence, Union

from alembic import op

from monitor.search_index import SQLITE_DROP, create_index


revision: str = '0008'
down_revision: Union[str, Sequence[str], None] = '0007'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    create_index(op.get_bind())


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        for statement in SQLITE_DROP:
            bind.exec_driver_sql(statement)
