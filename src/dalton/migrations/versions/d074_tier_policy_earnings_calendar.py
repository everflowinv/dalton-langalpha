"""Dalton d074: add earnings_calendar toggle column to dalton_watchlist_tier_policies."""

from typing import Sequence, Union

from alembic import op

revision: str = "d074"
down_revision: Union[str, None] = "d073"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE dalton_watchlist_tier_policies
            ADD COLUMN IF NOT EXISTS earnings_calendar BOOLEAN
        """
    )
    op.execute(
        """
        UPDATE dalton_watchlist_tier_policies
        SET earnings_calendar = (tier <> 'radar')
        WHERE earnings_calendar IS NULL
        """
    )
    op.execute(
        """
        ALTER TABLE dalton_watchlist_tier_policies
            ALTER COLUMN earnings_calendar SET DEFAULT TRUE,
            ALTER COLUMN earnings_calendar SET NOT NULL
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE dalton_watchlist_tier_policies
            DROP COLUMN IF EXISTS earnings_calendar
        """
    )
