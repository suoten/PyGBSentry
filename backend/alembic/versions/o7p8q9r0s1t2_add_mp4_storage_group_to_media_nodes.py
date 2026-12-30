"""Add MP4 storage group assignment to media nodes.

Revision ID: o7p8q9r0s1t2
Revises: n6o7p8q9r0s1
Create Date: 2026-12-30
"""

from alembic import op
import sqlalchemy as sa

revision = "o7p8q9r0s1t2"
down_revision = "n6o7p8q9r0s1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("media_nodes", sa.Column("mp4_storage_group", sa.String(length=64), nullable=True))
    op.create_index("ix_media_nodes_mp4_storage_group", "media_nodes", ["mp4_storage_group"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_media_nodes_mp4_storage_group", table_name="media_nodes")
    op.drop_column("media_nodes", "mp4_storage_group")
