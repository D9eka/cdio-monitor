"""split glued links

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-08 20:18:20.423596

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0005'
down_revision: Union[str, Sequence[str], None] = '0004'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Ссылки, склеенные из нескольких адресов через пробел, разбиваются на отдельные строки links.

    Так их сохраняли до исправления: в HTML eLearn в одном href бывает два адреса.
    """
    from monitor.links import classify

    conn = op.get_bind()
    links = sa.table(
        "links",
        sa.column("id", sa.Integer),
        sa.column("item_id", sa.Integer),
        sa.column("url", sa.String),
        sa.column("kind", sa.String),
        sa.column("status", sa.String),
    )
    sources = sa.table("artifact_sources", sa.column("link_id", sa.Integer))
    rows = conn.execute(
        sa.select(links.c.id, links.c.item_id, links.c.url).where(
            links.c.url.like("% %"),
            # На ссылку уже ссылаются документы: не трогаем, чтобы не оборвать provenance
            ~links.c.id.in_(sa.select(sources.c.link_id).where(sources.c.link_id.is_not(None))),
        )
    ).all()
    for link_id, item_id, url in rows:
        parts = [u for u in url.split() if u.startswith(("http://", "https://"))]
        existing = {
            u for (u,) in conn.execute(sa.select(links.c.url).where(links.c.item_id == item_id))
        }
        conn.execute(links.delete().where(links.c.id == link_id))
        for part in dict.fromkeys(parts):
            if part not in existing:
                conn.execute(links.insert().values(item_id=item_id, url=part, kind=classify(part), status="new"))
                existing.add(part)


def downgrade() -> None:
    """Обратно не склеиваем: разбитые ссылки корректны."""
