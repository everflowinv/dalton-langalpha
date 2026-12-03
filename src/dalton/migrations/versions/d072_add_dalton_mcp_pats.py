"""Dalton d072: Personal Access Tokens (PAT) for remote MCP gateway clients.

Creates:
- ``dalton_mcp_pats`` (SHA-256 hashed static Bearer tokens scoped to ``/mcp``)

Follows ``d071`` (MCP gateway audit logs).
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d072"
down_revision: str | None = "d071"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_mcp_pats (
            id UUID PRIMARY KEY,
            user_id VARCHAR(255) NOT NULL,
            name VARCHAR(120) NOT NULL,
            token_hash VARCHAR(64) NOT NULL UNIQUE,
            token_prefix VARCHAR(16) NOT NULL,
            scopes TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_used_at TIMESTAMPTZ NULL,
            expires_at TIMESTAMPTZ NULL,
            revoked_at TIMESTAMPTZ NULL
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dalton_mcp_pats_user_active
            ON dalton_mcp_pats (user_id, created_at DESC)
            WHERE revoked_at IS NULL
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP INDEX IF EXISTS idx_dalton_mcp_pats_user_active")
    op.execute("DROP TABLE IF EXISTS dalton_mcp_pats")
