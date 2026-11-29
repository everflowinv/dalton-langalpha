"""Dalton d065: per-(user_id, date_et) conversation digest version & writer lease table.

Coordinates concurrent personal-integration purges for the same member that hit
the same daily conversation digest report without holding PostgreSQL advisory
locks across sandbox I/O (Batch 1 leftover).

Revision ID: d065
Revises: d064
Create Date: 2026-11-28
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d065"
down_revision: str | None = "d064"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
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
    op.execute(
        """
        ALTER TABLE dalton_integration_purge_ledger
        ADD COLUMN IF NOT EXISTS tracker_calendar_id TEXT NULL
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_tracker_calendar_delete_leases (
            lease_id UUID PRIMARY KEY,
            calendar_id TEXT NOT NULL,
            owner_user_id TEXT NOT NULL,
            event_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'executing', 'revoked', 'released')),
            started_at TIMESTAMPTZ NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_tracker_cal_delete_leases_active
        ON dalton_tracker_calendar_delete_leases (owner_user_id, calendar_id, expires_at)
        WHERE status IN ('active', 'executing', 'revoked')
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_market_digest_epoch_bindings (
            execution_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            ingest_backend TEXT NOT NULL,
            mode TEXT NOT NULL,
            run_mode TEXT NOT NULL,
            bound_provider_account_id TEXT NOT NULL DEFAULT '',
            bound_auth_epoch BIGINT NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE IF EXISTS dalton_market_digest_epoch_bindings")
    op.execute("DROP INDEX IF EXISTS idx_tracker_cal_delete_leases_active")
    op.execute("DROP TABLE IF EXISTS dalton_tracker_calendar_delete_leases")
    op.execute(
        """
        ALTER TABLE dalton_integration_purge_ledger
        DROP COLUMN IF EXISTS tracker_calendar_id
        """
    )
    op.execute("DROP TABLE IF EXISTS dalton_conversation_digest_versions")
