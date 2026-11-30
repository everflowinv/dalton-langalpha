"""Dalton d066: Postgres-backed backend drain state & deferred price-trigger queue.

Stores the active drain window (drain_id, phase, started_at, deadline_at,
lease_expires_at, heartbeat_at, heartbeat_ttl_seconds, initiator, reason) in
PostgreSQL so every backend worker and deployment script shares one source of
truth. Keyed by ``target`` (default ``'default'``) so future blue/green slots
can reuse the same table and CLI without schema changes.

Also creates ``dalton_drain_deferred_triggers`` so valid price-automation hits
observed while draining survive price pullbacks and backend restarts and are
replayed once through the atomic claim path after drain ends.

Revision ID: d066
Revises: d065
Create Date: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d066"
down_revision: str | None = "d065"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_backend_drain (
            target TEXT PRIMARY KEY DEFAULT 'default',
            draining BOOLEAN NOT NULL DEFAULT FALSE,
            drain_id TEXT NULL,
            phase TEXT NOT NULL DEFAULT 'draining'
                CHECK (phase IN ('draining', 'restarting')),
            started_at TIMESTAMPTZ NULL,
            deadline_at TIMESTAMPTZ NULL,
            lease_expires_at TIMESTAMPTZ NULL,
            heartbeat_at TIMESTAMPTZ NULL,
            heartbeat_ttl_seconds INTEGER NULL
                CHECK (heartbeat_ttl_seconds IS NULL OR heartbeat_ttl_seconds > 0),
            initiator TEXT NULL,
            reason TEXT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        INSERT INTO dalton_backend_drain (target, draining, phase)
        VALUES ('default', FALSE, 'draining')
        ON CONFLICT (target) DO NOTHING
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_drain_deferred_triggers (
            automation_id UUID PRIMARY KEY REFERENCES automations(automation_id) ON DELETE CASCADE,
            symbol TEXT NOT NULL,
            triggered_price DOUBLE PRECISION NOT NULL,
            hit_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            expires_at TIMESTAMPTZ NOT NULL
        )
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE IF EXISTS dalton_drain_deferred_triggers")
    op.execute("DROP TABLE IF EXISTS dalton_backend_drain")
