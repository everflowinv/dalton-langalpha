"""Dalton d073: member tier import state, pending role tables, and append-only role audit.

Expand-only migration touching only Dalton-owned tables (never upstream ``users`` and
never writing env rosters into ``dalton_members``):
- ``dalton_roster_import_state``: singleton sealing state (``roles_sealed``, ``holder_sealed``)
- ``dalton_roster_pending``: normalized allowlist emails awaiting first login
  (``initial_tier`` strictly constrained to ``('internal', 'external')`` — never ``'admin'``),
  completely isolated from ``dalton_members`` so rollback leaves old admission untouched
- ``dalton_pending_roles_by_uuid``: UUID-bound pending roles for unseen PMs
  (``source='pending_pm'``) and redeemed Supabase invites (``source='invite_redeem'``),
  consumed on first ``/auth/sync`` without pre-creating ``users`` rows
- ``dalton_user_role_audit``: append-only audit log with ``BEFORE UPDATE OR DELETE OR TRUNCATE``
  tamper-prevention trigger (isomorphic to ``d063``).

Revision ID: d073
Revises: d072
Create Date: 2026-12-04
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d073"
down_revision: str | None = "d072"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")

    # 1. Singleton roster import sealing state (unsealed in Step 1)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_roster_import_state (
            singleton_id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (singleton_id = 1),
            roles_sealed BOOLEAN NOT NULL DEFAULT FALSE,
            holder_sealed BOOLEAN NOT NULL DEFAULT FALSE,
            imported_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    # 2. Dedicated allowlist email staging table (isolated from dalton_members)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_roster_pending (
            email_norm TEXT PRIMARY KEY CHECK (
                email_norm = LOWER(BTRIM(email_norm)) AND email_norm <> ''
            ),
            initial_tier TEXT NOT NULL DEFAULT 'internal' CHECK (
                initial_tier IN ('internal', 'external')
            ),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    # 3. Dedicated UUID-bound pending roles (unseen PMs + redeemed Supabase invites)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_pending_roles_by_uuid (
            user_id TEXT PRIMARY KEY,
            tier TEXT NOT NULL CHECK (tier IN ('admin', 'internal', 'external')),
            source TEXT NOT NULL CHECK (source IN ('pending_pm', 'invite_redeem')),
            granted_by TEXT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_dalton_pending_roles_by_uuid_source
            ON dalton_pending_roles_by_uuid (source)
        """
    )

    # 4. Append-only role change audit table + tamper-prevention trigger (isomorphic to d063)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_user_role_audit (
            audit_id BIGSERIAL PRIMARY KEY,
            target_user_id TEXT NOT NULL,
            actor_user_id TEXT NOT NULL,
            action TEXT NOT NULL CHECK (
                action IN (
                    'env_import',
                    'bootstrap',
                    'invite_redeem',
                    'member_seed',
                    'set_tier',
                    'remove_member',
                    'cli_grant'
                )
            ),
            previous_tier TEXT NULL,
            new_tier TEXT NULL,
            client_ip TEXT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_dalton_user_role_audit_target_created
            ON dalton_user_role_audit (target_user_id, created_at DESC)
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION dalton_user_role_audit_append_only()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'dalton_user_role_audit is append-only (% is forbidden)', TG_OP;
        END;
        $$
        """
    )
    op.execute(
        """
        DROP TRIGGER IF EXISTS trg_dalton_user_role_audit_append_only
            ON dalton_user_role_audit
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_dalton_user_role_audit_append_only
            BEFORE UPDATE OR DELETE OR TRUNCATE
            ON dalton_user_role_audit
            FOR EACH STATEMENT
            EXECUTE FUNCTION dalton_user_role_audit_append_only()
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_dalton_user_role_audit_append_only "
        "ON dalton_user_role_audit"
    )
    op.execute("DROP FUNCTION IF EXISTS dalton_user_role_audit_append_only()")
    op.execute("DROP INDEX IF EXISTS ix_dalton_user_role_audit_target_created")
    op.execute("DROP TABLE IF EXISTS dalton_user_role_audit")
    op.execute("DROP INDEX IF EXISTS ix_dalton_pending_roles_by_uuid_source")
    op.execute("DROP TABLE IF EXISTS dalton_pending_roles_by_uuid")
    op.execute("DROP TABLE IF EXISTS dalton_roster_pending")
    op.execute("DROP TABLE IF EXISTS dalton_roster_import_state")
