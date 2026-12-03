"""Dalton d070: MCP gateway OAuth 2.1 clients, grants, refresh tokens, and audit logs.

Creates:
- ``dalton_mcp_oauth_clients`` (DCR / cached client registrations)
- ``dalton_mcp_oauth_grants`` (per-user OAuth grants checked via JWT ``sid``)
- ``dalton_mcp_oauth_refresh_tokens`` (rotating single-use opaque refresh tokens)
- ``dalton_mcp_audit_logs`` (per-call MCP gateway audit log)

Follows ``d069`` (Discord message context menu draft tokens).
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d070"
down_revision: str | None = "d069"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_mcp_oauth_clients (
            client_id TEXT PRIMARY KEY,
            client_name TEXT NOT NULL,
            client_secret_hash VARCHAR(64) NULL,
            token_endpoint_auth_method VARCHAR(32) NOT NULL DEFAULT 'none',
            redirect_uris JSONB NOT NULL DEFAULT '[]'::jsonb,
            grant_types JSONB NOT NULL DEFAULT '["authorization_code", "refresh_token"]'::jsonb,
            response_types JSONB NOT NULL DEFAULT '["code"]'::jsonb,
            scope TEXT NULL,
            registration_source VARCHAR(16) NOT NULL DEFAULT 'dcr'
                CHECK (registration_source IN ('dcr', 'cimd')),
            metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_mcp_oauth_grants (
            id UUID PRIMARY KEY,
            user_id VARCHAR(255) NOT NULL,
            client_id TEXT NOT NULL,
            client_name TEXT NOT NULL,
            scopes TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
            resource TEXT NOT NULL,
            version BIGINT NOT NULL DEFAULT 1,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_used_at TIMESTAMPTZ NULL,
            revoked_at TIMESTAMPTZ NULL,
            revoked_reason VARCHAR(64) NULL
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dalton_mcp_oauth_grants_user_active
            ON dalton_mcp_oauth_grants (user_id, created_at DESC)
            WHERE revoked_at IS NULL
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dalton_mcp_oauth_grants_user_client
            ON dalton_mcp_oauth_grants (user_id, client_id)
            WHERE revoked_at IS NULL
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_mcp_oauth_refresh_tokens (
            id UUID PRIMARY KEY,
            grant_id UUID NOT NULL REFERENCES dalton_mcp_oauth_grants(id) ON DELETE CASCADE,
            user_id VARCHAR(255) NOT NULL,
            client_id TEXT NOT NULL,
            token_hash VARCHAR(64) NOT NULL UNIQUE,
            scopes TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
            resource TEXT NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            used_at TIMESTAMPTZ NULL,
            replaced_by_id UUID NULL,
            revoked_at TIMESTAMPTZ NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dalton_mcp_oauth_rt_grant
            ON dalton_mcp_oauth_refresh_tokens (grant_id)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dalton_mcp_oauth_rt_expires
            ON dalton_mcp_oauth_refresh_tokens (expires_at)
            WHERE revoked_at IS NULL
        """
    )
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
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP INDEX IF EXISTS idx_dalton_mcp_audit_logs_tool_created")
    op.execute("DROP INDEX IF EXISTS idx_dalton_mcp_audit_logs_user_created")
    op.execute("DROP TABLE IF EXISTS dalton_mcp_audit_logs")
    op.execute("DROP INDEX IF EXISTS idx_dalton_mcp_oauth_rt_expires")
    op.execute("DROP INDEX IF EXISTS idx_dalton_mcp_oauth_rt_grant")
    op.execute("DROP TABLE IF EXISTS dalton_mcp_oauth_refresh_tokens")
    op.execute("DROP INDEX IF EXISTS idx_dalton_mcp_oauth_grants_user_client")
    op.execute("DROP INDEX IF EXISTS idx_dalton_mcp_oauth_grants_user_active")
    op.execute("DROP TABLE IF EXISTS dalton_mcp_oauth_grants")
    op.execute("DROP TABLE IF EXISTS dalton_mcp_oauth_clients")
