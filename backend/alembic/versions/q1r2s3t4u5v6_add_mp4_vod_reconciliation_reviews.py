"""Create append-only MP4 VOD reconciliation review events.

Revision ID: q1r2s3t4u5v6
Revises: p9q0r1s2t3u4
Create Date: 2027-01-01
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "q1r2s3t4u5v6"
down_revision: Union[str, None] = "p9q0r1s2t3u4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "mp4_vod_reconciliation_reviews",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("candidate_key", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("file_name", sa.String(length=256), nullable=False),
        sa.Column("candidate_status", sa.String(length=32), nullable=False),
        sa.Column("decision", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("reviewer_id", sa.String(length=32), nullable=False),
        sa.Column("reviewer_username", sa.String(length=64), nullable=False),
        sa.Column("candidate_snapshot", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "decision IN ('confirmed_orphan', 'not_orphan', 'needs_investigation')",
            name="ck_mp4_vod_review_decision",
        ),
        sa.CheckConstraint(
            "candidate_status = 'orphan_candidate'",
            name="ck_mp4_vod_review_candidate_status",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_mp4_vod_reconciliation_reviews_tenant_id",
        "mp4_vod_reconciliation_reviews",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        "ix_mp4_vod_reconciliation_reviews_created_at",
        "mp4_vod_reconciliation_reviews",
        ["created_at"],
        unique=False,
    )
    op.create_index(
        "ix_mp4_vod_review_tenant_created",
        "mp4_vod_reconciliation_reviews",
        ["tenant_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_mp4_vod_review_candidate_created",
        "mp4_vod_reconciliation_reviews",
        ["candidate_key", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_mp4_vod_review_candidate_created", table_name="mp4_vod_reconciliation_reviews")
    op.drop_index("ix_mp4_vod_review_tenant_created", table_name="mp4_vod_reconciliation_reviews")
    op.drop_index("ix_mp4_vod_reconciliation_reviews_created_at", table_name="mp4_vod_reconciliation_reviews")
    op.drop_index("ix_mp4_vod_reconciliation_reviews_tenant_id", table_name="mp4_vod_reconciliation_reviews")
    op.drop_table("mp4_vod_reconciliation_reviews")
