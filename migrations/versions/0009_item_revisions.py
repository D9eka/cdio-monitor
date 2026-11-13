"""версии постов (revision_key) и пометка правки на месте (edited_at)

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-13 12:00:00

"""
import json
from datetime import UTC, datetime
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0009'
down_revision: Union[str, Sequence[str], None] = '0008'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('items', schema=None) as batch_op:
        batch_op.add_column(sa.Column('revision_key', sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column('edited_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.create_index(batch_op.f('ix_items_revision_key'), ['revision_key'], unique=False)

    # У eLearn ключом версий и был thread_id (mod:<cmid>, discussion:<id>); у Telegram thread_id — тема, не версия
    op.execute(
        "UPDATE items SET revision_key = thread_id "
        "WHERE source_id IN (SELECT id FROM sources WHERE type = 'elearn')"
    )

    # Экспорт Telegram хранит время правки сообщения (edited_unixtime) в сыром виде
    bind = op.get_bind()
    rows = bind.execute(sa.text(
        "SELECT id, raw_json FROM items WHERE source_id IN (SELECT id FROM sources WHERE type = 'telegram')"
    )).all()
    for item_id, raw in rows:
        raw = json.loads(raw) if isinstance(raw, str) else (raw or {})
        edited = ((raw or {}).get("export") or {}).get("edited_unixtime")
        if edited:
            bind.execute(sa.text("UPDATE items SET edited_at = :t WHERE id = :id"),
                         {"t": datetime.fromtimestamp(int(edited), UTC).strftime("%Y-%m-%d %H:%M:%S.%f"), "id": item_id})


def downgrade() -> None:
    with op.batch_alter_table('items', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_items_revision_key'))
        batch_op.drop_column('edited_at')
        batch_op.drop_column('revision_key')
