"""Dalton d076: record on each OAuth state whether this request explicitly asked for calendar write.

The callback decides whether a newly connected account keeps calendar write scopes by
reading only this column, instead of the connection row that may change concurrently.
Rows created before this migration default to FALSE (the new account starts read-only).

Revision ID: d076
Revises: d075
Create Date: 2026-12-09
"""

from typing import Sequence, Union

from alembic import op

revision: str = "d076"
down_revision: Union[str, None] = "d075"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE dalton_user_integration_oauth_states
            ADD COLUMN IF NOT EXISTS calendar_write_requested BOOLEAN NOT NULL DEFAULT FALSE
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE dalton_user_integration_oauth_states
            DROP COLUMN IF EXISTS calendar_write_requested
        """
    )
