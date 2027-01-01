"""Add MP4 VOD two-person deletion approval governance records.

Revision ID: r2s3t4u5v6w7
Revises: q1r2s3t4u5v6
Create Date: 2027-01-01
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "r2s3t4u5v6w7"
down_revision: Union[str, None] = "q1r2s3t4u5v6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "mp4_vod_deletion_approval_requests",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("candidate_key", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("file_name", sa.String(length=256), nullable=False),
        sa.Column("candidate_snapshot", sa.Text(), nullable=False),
        sa.Column("requester_id", sa.String(length=32), nullable=False),
        sa.Column("requester_username", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column("required_approvals", sa.Integer(), server_default="2", nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("status IN ('pending', 'approved', 'rejected', 'cancelled')", name="ck_mp4_vod_deletion_request_status"),
        sa.CheckConstraint("required_approvals = 2", name="ck_mp4_vod_required_approvals"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_mp4_vod_deletion_request_tenant_created", "mp4_vod_deletion_approval_requests", ["tenant_id", "created_at"])
    op.create_index("ix_mp4_vod_deletion_request_candidate_created", "mp4_vod_deletion_approval_requests", ["candidate_key", "created_at"])

    op.create_table(
        "mp4_vod_deletion_approval_events",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("request_id", sa.String(length=32), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("approver_id", sa.String(length=32), nullable=False),
        sa.Column("approver_username", sa.String(length=64), nullable=False),
        sa.Column("decision", sa.String(length=8), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("decision IN ('approve', 'reject')", name="ck_mp4_vod_approval_decision"),
        sa.ForeignKeyConstraint(["request_id"], ["mp4_vod_deletion_approval_requests.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("request_id", "approver_id", name="uq_mp4_vod_approval_request_actor"),
    )
    op.create_index("ix_mp4_vod_approval_event_request_created", "mp4_vod_deletion_approval_events", ["request_id", "created_at"])
    op.create_index("ix_mp4_vod_approval_event_tenant_created", "mp4_vod_deletion_approval_events", ["tenant_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_mp4_vod_approval_event_tenant_created", table_name="mp4_vod_deletion_approval_events")
    op.drop_index("ix_mp4_vod_approval_event_request_created", table_name="mp4_vod_deletion_approval_events")
    op.drop_table("mp4_vod_deletion_approval_events")
    op.drop_index("ix_mp4_vod_deletion_request_candidate_created", table_name="mp4_vod_deletion_approval_requests")
    op.drop_index("ix_mp4_vod_deletion_request_tenant_created", table_name="mp4_vod_deletion_approval_requests")
    op.drop_table("mp4_vod_deletion_approval_requests")
