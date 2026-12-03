"""Dalton d071: ensure ``dalton_mcp_audit_logs`` table and indexes exist.

Idempotently ensures ``dalton_mcp_audit_logs`` and its two query indexes
(``(user_id, created_at DESC)`` and ``(tool_name, created_at DESC)``) exist
in the Dalton migration chain.

Follows ``d070`` (MCP gateway OAuth 2.1 tables).
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d071"
down_revision: str | None = "d070"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_mcp_audit_logs (
            id UUID PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            user_id VARCHAR(255) NOT NULL,
            user_tier VARCHAR(32) NOT NULL,
            grant_id UUID NULL,
            client_id TEXT NULL,
            caller_ip VARCHAR(128) NULL,
            tool_name VARCHAR(128) NOT NULL,
            args_summary JSONB NOT NULL DEFAULT '{}'::jsonb,
            status VARCHAR(32) NOT NULL,
            error_code VARCHAR(64) NULL,
            duration_ms INTEGER NOT NULL DEFAULT 0,
            response_chars INTEGER NOT NULL DEFAULT 0,
            deduplicated BOOLEAN NOT NULL DEFAULT FALSE,
            upstream_sources TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[]
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dalton_mcp_audit_logs_user_created
            ON dalton_mcp_audit_logs (user_id, created_at DESC)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dalton_mcp_audit_logs_tool_created
            ON dalton_mcp_audit_logs (tool_name, created_at DESC)
        """
    )


def downgrade() -> None:
    # d070 also defines dalton_mcp_audit_logs with IF NOT EXISTS and drops it
    # on d070 downgrade; keep d071 -> d070 downgrade non-destructive.
    op.execute("SET LOCAL lock_timeout = '5s'")
