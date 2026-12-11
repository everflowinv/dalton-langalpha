"""Dalton d084: add nullable ``authorization_id`` column to MCP OAuth refresh tokens.

Tags every refresh token with the authorization flow that originally minted it
(copied across refresh rotations) so authorization-code replay revokes only the
tokens from that authorization instead of revoking the entire grant.

Revision ID: d084
Revises: d083
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d084"
down_revision: str | None = "d083"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE dalton_mcp_oauth_refresh_tokens
            ADD COLUMN IF NOT EXISTS authorization_id UUID NULL
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE dalton_mcp_oauth_refresh_tokens
            DROP COLUMN IF EXISTS authorization_id
        """
    )
