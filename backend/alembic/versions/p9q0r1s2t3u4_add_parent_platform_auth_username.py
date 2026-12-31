"""add missing parent platform digest auth username column

The ORM and legacy schema upgrader already define this nullable field, but the
Alembic chain did not add it to existing parent_platforms tables.  Fresh
databases and upgraded installations therefore diverged when USE_ALEMBIC is
enabled.

Revision ID: p9q0r1s2t3u4
Revises: o7p8q9r0s1t2
Create Date: 2026-12-31
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "p9q0r1s2t3u4"
down_revision: Union[str, None] = "o7p8q9r0s1t2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _column_exists(table_name: str, column_name: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    try:
        return any(
            column["name"] == column_name
            for column in inspector.get_columns(table_name)
        )
    except sa.exc.NoSuchTableError:
        return False


def upgrade() -> None:
    if not _column_exists("parent_platforms", "auth_username"):
        op.add_column(
            "parent_platforms",
            sa.Column("auth_username", sa.String(length=64), nullable=True),
        )


def downgrade() -> None:
    # This migration adopts a column that may already have been created by the
    # legacy schema upgrader. We cannot distinguish that pre-existing column
    # from one created above, so dropping it could destroy stored SIP
    # authentication usernames on installations that already had the field.
    # Keep the column during downgrade; the upgrade remains safe to re-apply.
    pass
