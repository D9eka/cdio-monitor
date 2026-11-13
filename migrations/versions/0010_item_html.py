"""разметка постов для полной копии на сайте

Revision ID: 0010
Revises: 0009
Create Date: 2026-11-13 18:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0010'
down_revision: Union[str, Sequence[str], None] = '0009'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Уже сохранённые записи получат разметку при следующем sync или импорте (ingest.save_items дописывает)
    with op.batch_alter_table('items', schema=None) as batch_op:
        batch_op.add_column(sa.Column('html', sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('items', schema=None) as batch_op:
        batch_op.drop_column('html')
