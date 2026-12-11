"""Dalton d083: drop the unread ``dalton_budget_config.timezone`` column.

The budget day follows the deployment timezone (``DALTON_TIMEZONE``); no code
reads or writes this per-user column any more. Downgrade adds it back as a
nullable column with the original type and default.

Revision ID: d083
Revises: d082
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d083"
down_revision: str | None = "d082"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE dalton_budget_config DROP COLUMN IF EXISTS timezone")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE dalton_budget_config "
        "ADD COLUMN IF NOT EXISTS timezone TEXT DEFAULT 'Asia/Shanghai'"
    )
