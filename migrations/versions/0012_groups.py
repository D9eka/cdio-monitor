"""группы со старостой: вход через VK ID, участники, приглашения, личный слой правок

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-14 12:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0012'
down_revision: Union[str, Sequence[str], None] = '0011'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.add_column(sa.Column('vk_id', sa.BigInteger(), nullable=True))
        batch_op.add_column(sa.Column('name', sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column('photo_url', sa.String(length=1024), nullable=True))
        batch_op.add_column(sa.Column('photo_blob_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('profile_edited', sa.Boolean(), nullable=False, server_default=sa.false()))
        batch_op.add_column(sa.Column('last_login_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.create_unique_constraint(batch_op.f('uq_users_vk_id'), ['vk_id'])
        batch_op.create_foreign_key(batch_op.f('fk_users_photo_blob_id_blobs'), 'blobs', ['photo_blob_id'], ['id'])

    with op.batch_alter_table('event_overrides', schema=None) as batch_op:
        batch_op.add_column(sa.Column('user_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_event_overrides_user_id'), ['user_id'], unique=False)
        batch_op.create_foreign_key(batch_op.f('fk_event_overrides_user_id_users'), 'users', ['user_id'], ['id'])

    op.create_table('groups',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=255), nullable=False),
    sa.Column('owner_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['owner_id'], ['users.id'], name=op.f('fk_groups_owner_id_users')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_groups'))
    )
    op.create_index(op.f('ix_groups_owner_id'), 'groups', ['owner_id'], unique=False)

    op.create_table('memberships',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('group_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('role', sa.String(length=20), nullable=False),
    sa.Column('joined_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['group_id'], ['groups.id'], name=op.f('fk_memberships_group_id_groups')),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_memberships_user_id_users')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_memberships')),
    sa.UniqueConstraint('group_id', 'user_id', name=op.f('uq_memberships_group_id'))
    )
    op.create_index(op.f('ix_memberships_group_id'), 'memberships', ['group_id'], unique=False)
    op.create_index(op.f('ix_memberships_user_id'), 'memberships', ['user_id'], unique=False)

    op.create_table('invites',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('code', sa.String(length=64), nullable=False),
    sa.Column('group_id', sa.Integer(), nullable=False),
    sa.Column('role', sa.String(length=20), nullable=False),
    sa.Column('created_by', sa.Integer(), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('max_uses', sa.Integer(), nullable=False),
    sa.Column('uses', sa.Integer(), nullable=False),
    sa.Column('revoked', sa.Boolean(), nullable=False),
    sa.ForeignKeyConstraint(['group_id'], ['groups.id'], name=op.f('fk_invites_group_id_groups')),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], name=op.f('fk_invites_created_by_users')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_invites')),
    sa.UniqueConstraint('code', name=op.f('uq_invites_code'))
    )
    op.create_index(op.f('ix_invites_group_id'), 'invites', ['group_id'], unique=False)

    op.create_table('task_states',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('task_id', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=True),
    sa.Column('fields_json', sa.JSON(), nullable=False),
    sa.Column('steps_done', sa.JSON(), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_task_states_user_id_users')),
    sa.ForeignKeyConstraint(['task_id'], ['tasks.id'], name=op.f('fk_task_states_task_id_tasks')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_task_states')),
    sa.UniqueConstraint('user_id', 'task_id', name=op.f('uq_task_states_user_id'))
    )
    op.create_index(op.f('ix_task_states_user_id'), 'task_states', ['user_id'], unique=False)
    op.create_index(op.f('ix_task_states_task_id'), 'task_states', ['task_id'], unique=False)

    op.create_table('change_requests',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('group_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('target', sa.String(length=20), nullable=False),
    sa.Column('target_id', sa.Integer(), nullable=False),
    sa.Column('fields_json', sa.JSON(), nullable=False),
    sa.Column('base_json', sa.JSON(), nullable=False),
    sa.Column('note', sa.Text(), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('decided_by', sa.Integer(), nullable=True),
    sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['group_id'], ['groups.id'], name=op.f('fk_change_requests_group_id_groups')),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_change_requests_user_id_users')),
    sa.ForeignKeyConstraint(['decided_by'], ['users.id'], name=op.f('fk_change_requests_decided_by_users')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_change_requests'))
    )
    op.create_index(op.f('ix_change_requests_group_id'), 'change_requests', ['group_id'], unique=False)
    op.create_index(op.f('ix_change_requests_user_id'), 'change_requests', ['user_id'], unique=False)

    # Нынешний владелец базы становится ответственным первой группы; его данные — данные группы
    conn = op.get_bind()
    owner = conn.execute(sa.text("SELECT id FROM users ORDER BY id LIMIT 1")).scalar()
    if owner is not None:
        conn.execute(sa.text("INSERT INTO groups (name, owner_id, created_at) VALUES ('Моя группа', :o, CURRENT_TIMESTAMP)"),
                     {"o": owner})
        group = conn.execute(sa.text("SELECT id FROM groups ORDER BY id LIMIT 1")).scalar()
        conn.execute(sa.text("INSERT INTO memberships (group_id, user_id, role, joined_at) "
                             "VALUES (:g, :o, 'steward', CURRENT_TIMESTAMP)"), {"g": group, "o": owner})


def downgrade() -> None:
    op.drop_table('change_requests')
    op.drop_table('task_states')
    op.drop_table('invites')
    op.drop_table('memberships')
    op.drop_table('groups')
    with op.batch_alter_table('event_overrides', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_event_overrides_user_id_users'), type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_event_overrides_user_id'))
        batch_op.drop_column('user_id')
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_users_photo_blob_id_blobs'), type_='foreignkey')
        batch_op.drop_constraint(batch_op.f('uq_users_vk_id'), type_='unique')
        for col in ('last_login_at', 'profile_edited', 'photo_blob_id', 'photo_url', 'name', 'vk_id'):
            batch_op.drop_column(col)
