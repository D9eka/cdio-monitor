"""нейронка: разбор записей, вызовы LLM, задачи с источниками из постов и пар

Revision ID: 0011
Revises: 0010
Create Date: 2026-11-13 22:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0011'
down_revision: Union[str, Sequence[str], None] = '0010'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('items', schema=None) as batch_op:
        batch_op.add_column(sa.Column('analysis_json', sa.JSON(), nullable=True))

    with op.batch_alter_table('tasks', schema=None) as batch_op:
        batch_op.add_column(sa.Column('meta_json', sa.JSON(), nullable=False, server_default='{}'))
        batch_op.add_column(sa.Column('created_at', sa.DateTime(timezone=True), nullable=False,
                                      server_default=sa.text('CURRENT_TIMESTAMP')))
        batch_op.add_column(sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False,
                                      server_default=sa.text('CURRENT_TIMESTAMP')))

    # Таблица была пустой: задачи появляются только сейчас. Источник теперь — пост или место на паре
    op.drop_table('task_sources')
    op.create_table('task_sources',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('task_id', sa.Integer(), nullable=False),
    sa.Column('item_id', sa.Integer(), nullable=True),
    sa.Column('artifact_id', sa.Integer(), nullable=True),
    sa.Column('locator', sa.JSON(), nullable=True),
    sa.Column('quote', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['task_id'], ['tasks.id'], name=op.f('fk_task_sources_task_id_tasks')),
    sa.ForeignKeyConstraint(['item_id'], ['items.id'], name=op.f('fk_task_sources_item_id_items')),
    sa.ForeignKeyConstraint(['artifact_id'], ['artifacts.id'], name=op.f('fk_task_sources_artifact_id_artifacts')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_task_sources'))
    )
    with op.batch_alter_table('task_sources', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_task_sources_task_id'), ['task_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_task_sources_item_id'), ['item_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_task_sources_artifact_id'), ['artifact_id'], unique=False)

    op.create_table('llm_runs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('key', sa.String(length=64), nullable=False),
    sa.Column('task', sa.String(length=50), nullable=False),
    sa.Column('model', sa.String(length=100), nullable=False),
    sa.Column('request_json', sa.JSON(), nullable=False),
    sa.Column('response_json', sa.JSON(), nullable=True),
    sa.Column('prompt_tokens', sa.Integer(), nullable=False),
    sa.Column('cached_tokens', sa.Integer(), nullable=False),
    sa.Column('completion_tokens', sa.Integer(), nullable=False),
    sa.Column('took_s', sa.Float(), nullable=True),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_llm_runs')),
    sa.UniqueConstraint('key', name=op.f('uq_llm_runs_key'))
    )
    with op.batch_alter_table('llm_runs', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_llm_runs_task'), ['task'], unique=False)


def downgrade() -> None:
    op.drop_table('llm_runs')
    op.drop_table('task_sources')
    op.create_table('task_sources',
    sa.Column('task_id', sa.Integer(), nullable=False),
    sa.Column('item_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['item_id'], ['items.id'], name=op.f('fk_task_sources_item_id_items')),
    sa.ForeignKeyConstraint(['task_id'], ['tasks.id'], name=op.f('fk_task_sources_task_id_tasks')),
    sa.PrimaryKeyConstraint('task_id', 'item_id', name=op.f('pk_task_sources'))
    )
    with op.batch_alter_table('tasks', schema=None) as batch_op:
        batch_op.drop_column('updated_at')
        batch_op.drop_column('created_at')
        batch_op.drop_column('meta_json')
    with op.batch_alter_table('items', schema=None) as batch_op:
        batch_op.drop_column('analysis_json')
