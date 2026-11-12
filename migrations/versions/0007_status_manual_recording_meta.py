"""status_manual у курсов, признак записи пары в meta документов

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-12 18:00:00

"""
import json
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0007'
down_revision: Union[str, Sequence[str], None] = '0006'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

RECORDING_KEYS = ("start", "end", "duration_s")


def upgrade() -> None:
    with op.batch_alter_table('courses', schema=None) as batch_op:
        batch_op.add_column(sa.Column('status_manual', sa.String(length=20), nullable=True))

    # Записи пар раньше узнавались по префиксу ключа (bbb:, tolk:). Теперь — по meta.recording,
    # который ставит любой резолвер записей
    bind = op.get_bind()
    rows = bind.execute(sa.text(
        "SELECT id, meta_json FROM artifacts WHERE kind = 'folder' "
        "AND (external_key LIKE 'bbb:%' OR external_key LIKE 'tolk:%')"
    )).all()
    for art_id, meta in rows:
        meta = json.loads(meta) if isinstance(meta, str) else dict(meta or {})
        if "recording" in meta:
            continue
        meta["recording"] = {k: meta.get(k) for k in RECORDING_KEYS}
        bind.execute(sa.text("UPDATE artifacts SET meta_json = :m WHERE id = :id"),
                     {"m": json.dumps(meta, ensure_ascii=False), "id": art_id})


def downgrade() -> None:
    with op.batch_alter_table('courses', schema=None) as batch_op:
        batch_op.drop_column('status_manual')
