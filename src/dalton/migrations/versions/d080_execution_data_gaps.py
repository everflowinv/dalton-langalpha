"""Dalton d080: nullable ``data_gaps`` JSONB column on execution run tables.

Records structured missing/degraded data items (``[{"item", "reason", "source?"}]``)
reported by an automation execution or a data-task run without changing its
terminal status (``completed`` / ``succeeded``). ``NULL`` means no data gaps
were reported.

Revision ID: d080
Revises: d079
Create Date: 2026-12-10
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "d080"
down_revision: Union[str, None] = "d079"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE automation_executions
            ADD COLUMN IF NOT EXISTS data_gaps JSONB
        """
    )
    op.execute(
        """
        ALTER TABLE dalton_data_task_runs
            ADD COLUMN IF NOT EXISTS data_gaps JSONB
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE dalton_data_task_runs
            DROP COLUMN IF EXISTS data_gaps
        """
    )
    op.execute(
        """
        ALTER TABLE automation_executions
            DROP COLUMN IF EXISTS data_gaps
        """
    )
