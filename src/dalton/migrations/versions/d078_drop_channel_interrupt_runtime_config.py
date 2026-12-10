"""Dalton d078: drop ``dalton_channel_interrupt_runtime_config``.

The channel button / interrupt-ledger / BT2 link-recovery switches now come only from
deployment environment variables (``DALTON_CHANNEL_INTERACTIVE_ACTIONS_ENABLED``,
``DALTON_CHANNEL_INTERRUPT_LEDGER_ENABLED``, ``DALTON_CHANNEL_BT2_LINK_RECOVERY_ENABLED``,
all on by default), so outbound claims no longer read or lock this single-row table.

Downgrade recreates the table (as created by d058) with its default row, all switches on.

Revision ID: d078
Revises: d077
Create Date: 2026-12-10
"""

from typing import Sequence, Union

from alembic import op

revision: str = "d078"
down_revision: Union[str, None] = "d077"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE IF EXISTS dalton_channel_interrupt_runtime_config")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_channel_interrupt_runtime_config (
            singleton_id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (singleton_id = 1),
            interactive_actions_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            interrupt_ledger_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            bt2_link_recovery_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            config_revision BIGINT NOT NULL DEFAULT 1,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CHECK (interrupt_ledger_enabled = TRUE OR interactive_actions_enabled = FALSE)
        )
        """
    )
    op.execute(
        """
        INSERT INTO dalton_channel_interrupt_runtime_config (singleton_id)
        VALUES (1)
        ON CONFLICT (singleton_id) DO NOTHING
        """
    )
