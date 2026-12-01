"""Dalton d067: unattended cash fallback daily cap and reservation flag."""

from typing import Sequence, Union

from alembic import op

revision: str = "d067"
down_revision: Union[str, None] = "d066"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE dalton_budget_config
            ADD COLUMN IF NOT EXISTS unattended_cash_daily_cap_usd NUMERIC(12, 6) NULL
            CHECK (unattended_cash_daily_cap_usd >= 0)
        """
    )
    op.execute(
        """
        ALTER TABLE dalton_budget_reservations
            ADD COLUMN IF NOT EXISTS is_unattended_fallback BOOLEAN NOT NULL DEFAULT FALSE
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE dalton_budget_reservations
            DROP COLUMN IF EXISTS is_unattended_fallback
        """
    )
    op.execute(
        """
        ALTER TABLE dalton_budget_config
            DROP COLUMN IF EXISTS unattended_cash_daily_cap_usd
        """
    )
