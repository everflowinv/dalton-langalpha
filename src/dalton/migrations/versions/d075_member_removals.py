"""Dalton d075: member removal ledger table and drop dalton_bootstrap_state user FK.

Adds ``dalton_member_removals`` as the single authoritative Postgres ledger for
member removal, external sealing, 30-day trash retention, and internal asset
transfer workflows.

Also drops the ``ON DELETE RESTRICT`` foreign key on
``dalton_bootstrap_state.completed_by_user_id`` (while preserving the column as
``TEXT NOT NULL`` and leaving ``dalton_credential_holder.holder_user_id``
protected by its own ``ON DELETE RESTRICT`` FK) so a former bootstrap admin who
is no longer the credential holder or sole admin can be hard-deleted after
transfer or 30-day expiry.

Downgrade verifies that every ``dalton_bootstrap_state.completed_by_user_id``
still exists in ``users(user_id)`` before restoring the FK and dropping
``dalton_member_removals``; if the original bootstrap user was hard-deleted,
downgrade raises an exception and refuses to run.

Revision ID: d075
Revises: d074
Create Date: 2026-12-06
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "d075"
down_revision: Union[str, None] = "d074"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")

    # 1. Drop ON DELETE RESTRICT FK on dalton_bootstrap_state.completed_by_user_id
    #    (keep the column TEXT NOT NULL to preserve historical audit identity).
    op.execute(
        """
        DO $$
        DECLARE
            _conname TEXT;
        BEGIN
            IF to_regclass('public.dalton_bootstrap_state') IS NOT NULL THEN
                FOR _conname IN
                    SELECT c.conname
                    FROM pg_constraint c
                    JOIN pg_class rel ON rel.oid = c.conrelid
                    JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
                    JOIN pg_attribute a
                      ON a.attrelid = c.conrelid
                     AND a.attnum = ANY(c.conkey)
                    WHERE nsp.nspname = 'public'
                      AND rel.relname = 'dalton_bootstrap_state'
                      AND c.contype = 'f'
                      AND a.attname = 'completed_by_user_id'
                LOOP
                    EXECUTE format(
                        'ALTER TABLE public.dalton_bootstrap_state DROP CONSTRAINT IF EXISTS %I',
                        _conname
                    );
                END LOOP;
            END IF;
        END $$;
        """
    )

    # 2. Create dalton_member_removals authoritative ledger (no FK to users so
    #    ledger history survives hard user deletion).
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_member_removals (
            removal_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            target_user_id VARCHAR(255) NOT NULL,
            actor_user_id VARCHAR(255) NOT NULL,
            mode TEXT NOT NULL CHECK (
                mode IN ('transfer_to_admin', 'seal_external', 'trash_30d')
            ),
            phase TEXT NOT NULL CHECK (
                phase IN (
                    'transferring',
                    'completed',
                    'sealed',
                    'trashed',
                    'restored',
                    'purging',
                    'purged'
                )
            ),
            step TEXT NOT NULL DEFAULT 'pending_ops' CHECK (
                step IN (
                    'pending_ops',
                    'purge_prepare',
                    'purge_sandboxes',
                    'purge_checkpoints',
                    'purge_db',
                    'purge_storage',
                    'purge_auth',
                    'stop_and_backup',
                    'copy_ws_blobs',
                    'transfer_db',
                    'transfer_store',
                    'retire_source_user',
                    'done'
                )
            ),
            previous_tier TEXT NOT NULL CHECK (
                previous_tier IN ('admin', 'internal', 'external')
            ),
            email_snapshot TEXT NOT NULL CHECK (
                email_snapshot = LOWER(BTRIM(email_snapshot))
            ),
            name_snapshot TEXT NULL,
            removed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            purge_after TIMESTAMPTZ NULL,
            settled_at TIMESTAMPTZ NULL,
            restored_by_user_id VARCHAR(255) NULL,
            restored_at TIMESTAMPTZ NULL,
            runtime_stopped BOOLEAN NOT NULL DEFAULT FALSE,
            supabase_synced BOOLEAN NOT NULL DEFAULT FALSE,
            coverage_unbound BOOLEAN NOT NULL DEFAULT FALSE,
            coverage_restored BOOLEAN NOT NULL DEFAULT TRUE,
            attempt_gen BIGINT NOT NULL DEFAULT 0,
            lease_owner TEXT NULL,
            lease_expires_at TIMESTAMPTZ NULL,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            next_retry_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_error TEXT NULL,
            automation_snapshot JSONB NOT NULL DEFAULT '[]'::jsonb,
            summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )

    # 3. Indexes per design §2.1
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_dalton_member_removals_active_user
            ON dalton_member_removals (target_user_id)
            WHERE phase IN ('transferring', 'sealed', 'trashed', 'purging');

        CREATE INDEX IF NOT EXISTS idx_dalton_member_removals_email_active
            ON dalton_member_removals (email_snapshot)
            WHERE phase IN ('transferring', 'sealed', 'trashed', 'purging');

        CREATE INDEX IF NOT EXISTS idx_dalton_member_removals_worker_due
            ON dalton_member_removals (next_retry_at, removal_id)
            WHERE phase IN ('transferring', 'purging')
               OR NOT runtime_stopped
               OR NOT supabase_synced
               OR NOT coverage_unbound
               OR NOT coverage_restored;

        CREATE INDEX IF NOT EXISTS idx_dalton_member_removals_trash_expiry
            ON dalton_member_removals (purge_after, removal_id)
            WHERE phase = 'trashed';
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")

    # Refuse downgrade BEFORE dropping anything if dalton_bootstrap_state references
    # a user_id that has already been hard-deleted from users.
    op.execute(
        """
        DO $$
        BEGIN
            IF to_regclass('public.dalton_bootstrap_state') IS NOT NULL THEN
                IF EXISTS (
                    SELECT 1
                    FROM dalton_bootstrap_state b
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM users u
                        WHERE u.user_id = b.completed_by_user_id
                    )
                ) THEN
                    RAISE EXCEPTION
                        'Refusing to downgrade d075: dalton_bootstrap_state.completed_by_user_id '
                        'references a hard-deleted user missing from users; preserving historical '
                        'completed_by_user_id value and aborting downgrade.';
                END IF;

                IF NOT EXISTS (
                    SELECT 1
                    FROM pg_constraint c
                    JOIN pg_class rel ON rel.oid = c.conrelid
                    JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
                    JOIN pg_attribute a
                      ON a.attrelid = c.conrelid
                     AND a.attnum = ANY(c.conkey)
                    WHERE nsp.nspname = 'public'
                      AND rel.relname = 'dalton_bootstrap_state'
                      AND c.contype = 'f'
                      AND a.attname = 'completed_by_user_id'
                ) THEN
                    ALTER TABLE public.dalton_bootstrap_state
                        ADD CONSTRAINT dalton_bootstrap_state_completed_by_user_id_fkey
                        FOREIGN KEY (completed_by_user_id)
                        REFERENCES users(user_id)
                        ON DELETE RESTRICT;
                END IF;
            END IF;
        END $$;
        """
    )

    op.execute("DROP TABLE IF EXISTS dalton_member_removals;")
