"""Dalton d081: drop ``dalton_conversation_digest_versions``.

Personal-integration purge now rewrites or removes affected daily conversation
digest Markdown files directly without cross-process version/lease coordination
(the table has always had 0 rows in production and conversation archive has been
read-only since 2026-11-18).

Downgrade recreates the table identically to d065.

Revision ID: d081
Revises: d080
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d081"
down_revision: str | None = "d080"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE IF EXISTS dalton_conversation_digest_versions")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_conversation_digest_versions (
            user_id TEXT NOT NULL,
            date_et DATE NOT NULL,
            version BIGINT NOT NULL DEFAULT 0,
            rendered_version BIGINT NOT NULL DEFAULT 0,
            writer_gen BIGINT NOT NULL DEFAULT 0,
            inflight_until TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (user_id, date_et)
        )
        """
    )
