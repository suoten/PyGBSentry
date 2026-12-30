"""Add persistent embed token revocations.

Revision ID: n6o7p8q9r0s1
Revises: m5n6o7p8q9r0
Create Date: 2026-12-30
"""

from alembic import op
import sqlalchemy as sa

revision = "n6o7p8q9r0s1"
down_revision = "m5n6o7p8q9r0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "embed_token_revocations",
        sa.Column("jti", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("channel_id", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_by", sa.String(length=64), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("jti"),
    )
    op.create_index("ix_embed_token_revocations_tenant_id", "embed_token_revocations", ["tenant_id"])
    op.create_index("ix_embed_token_revocations_channel_id", "embed_token_revocations", ["channel_id"])
    op.create_index("ix_embed_token_revocations_expires_at", "embed_token_revocations", ["expires_at"])
    op.create_index(
        "ix_embed_token_revocations_expires_tenant",
        "embed_token_revocations",
        ["expires_at", "tenant_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_embed_token_revocations_expires_tenant", table_name="embed_token_revocations")
    op.drop_index("ix_embed_token_revocations_expires_at", table_name="embed_token_revocations")
    op.drop_index("ix_embed_token_revocations_channel_id", table_name="embed_token_revocations")
    op.drop_index("ix_embed_token_revocations_tenant_id", table_name="embed_token_revocations")
    op.drop_table("embed_token_revocations")
