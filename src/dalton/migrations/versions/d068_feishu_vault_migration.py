"""Dalton d068: migrate primary administrator Feishu Vault credentials into deployment_settings.

Idempotently copies ``DALTON_FEISHU_APP_ID`` and ``DALTON_FEISHU_APP_SECRET`` from
the primary administrator's ``user_vault_secrets`` into ``deployment_settings``,
increments ``dalton_deployment_settings_meta.revision``, and appends two ``set``
audit rows (``actor_user_id='system:migration_d068'``). Original rows in
``user_vault_secrets`` are preserved intact so rollback is lossless, and
``downgrade()`` is a no-op.

When the primary administrator's Vault contains a complete Feishu credential pair
but ``BYOK_ENCRYPTION_KEY`` is missing, ``upgrade()`` raises so Alembic does not
mark ``d068`` applied. Offline ``--sql`` mode skips data migration to avoid
writing secrets into generated SQL scripts.

Revision ID: d068
Revises: d067
Create Date: 2026-12-01
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from src.dalton.deployment_credentials.feishu_migration import (
    MIGRATION_D068_ACTOR,
    FeishuVaultMigrationResult,
    migrate_feishu_vault_credentials,
)

revision: str = "d068"
down_revision: str | None = "d067"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

__all__ = [
    "FeishuVaultMigrationResult",
    "MIGRATION_D068_ACTOR",
    "downgrade",
    "migrate_feishu_vault_credentials",
    "upgrade",
]


def upgrade() -> None:
    ctx = op.get_context()
    if getattr(ctx, "as_sql", False):
        return
    op.execute("SET LOCAL lock_timeout = '5s'")
    conn = op.get_bind()
    result = migrate_feishu_vault_credentials(conn)
    if getattr(result, "reason", None) == "vault_decrypt_failed":
        # The Vault holds a full pair this key cannot read: recording d068 would
        # leave Feishu unconfigured (the Vault fallback is gone) with no rerun.
        raise RuntimeError(
            "d068: the primary admin's Feishu Vault pair could not be decrypted with "
            "BYOK_ENCRYPTION_KEY; fix the key and rerun the upgrade"
        )


def downgrade() -> None:
    # No-op: original user_vault_secrets rows are preserved intact for lossless rollback.
    pass
