"""Idempotent one-time migration helper for primary admin Feishu Vault credentials (d068).

Copies the primary administrator's ``DALTON_FEISHU_APP_ID`` and
``DALTON_FEISHU_APP_SECRET`` from ``user_vault_secrets`` into ``deployment_settings``,
bumps ``dalton_deployment_settings_meta.revision``, and appends two ``action='set'``
audit rows (``actor_user_id='system:migration_d068'``), while leaving the original
``user_vault_secrets`` rows untouched for lossless rollback (§5.3.1).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa

from src.dalton.deployment_credentials.catalog import (
    FEISHU_APP_ID_KEY,
    FEISHU_APP_SECRET_KEY,
)
from src.dalton.deployment_credentials.snapshot import _validate_credential_value
from src.dalton.deployment_credentials.store import _ADVISORY_LOCK_KEY, _secret_fingerprint
from src.dalton.settings import get_configured_pm_user_ids, is_dalton_local_auth_enabled
from src.server.database.encryption import encryption_configured, get_encryption_key

logger = logging.getLogger(__name__)

MIGRATION_D068_ACTOR = "system:migration_d068"
_FEISHU_KEYS: tuple[str, str] = (FEISHU_APP_ID_KEY, FEISHU_APP_SECRET_KEY)


@dataclass(frozen=True)
class FeishuVaultMigrationResult:
    """Outcome of a single ``migrate_feishu_vault_credentials`` execution."""

    migrated: bool
    reason: str
    revision: int | None = None


def _col(row: Any, index: int, key: str) -> Any:
    if isinstance(row, Mapping):
        return row.get(key)
    mapping = getattr(row, "_mapping", None)
    if mapping is not None and key in mapping:
        return mapping[key]
    return row[index]


def _table_exists(conn: Any, table_name: str) -> bool:
    row = conn.execute(
        sa.text("SELECT to_regclass(:name)"),
        {"name": f"public.{table_name}"},
    ).fetchone()
    return row is not None and _col(row, 0, "to_regclass") is not None


def _resolve_primary_admin_sync(
    conn: Any,
    *,
    pm_user_ids: Sequence[str] | None = None,
    local_auth: bool | None = None,
) -> str | None:
    """Resolve the primary administrator user ID using the active auth mode inside ``conn``."""
    is_local = is_dalton_local_auth_enabled() if local_auth is None else bool(local_auth)

    def _query_local_admin() -> str | None:
        if _table_exists(conn, "dalton_credential_holder") and _table_exists(
            conn, "dalton_user_roles"
        ):
            holder = conn.execute(
                sa.text(
                    "SELECT h.holder_user_id "
                    "FROM dalton_credential_holder h "
                    "JOIN dalton_user_roles r ON r.user_id = h.holder_user_id "
                    "WHERE h.singleton_id = 1 AND r.tier = 'admin'"
                )
            ).fetchone()
            if holder is not None:
                val = str(_col(holder, 0, "holder_user_id") or "").strip()
                if val:
                    return val
        if _table_exists(conn, "dalton_user_roles"):
            row = conn.execute(
                sa.text(
                    "SELECT user_id FROM dalton_user_roles "
                    "WHERE tier = 'admin' ORDER BY created_at ASC, user_id ASC LIMIT 1"
                )
            ).fetchone()
            if row is not None:
                val = str(_col(row, 0, "user_id") or "").strip()
                if val:
                    return val
        return None

    if is_local:
        return _query_local_admin()

    configured_pms = (
        list(pm_user_ids) if pm_user_ids is not None else list(get_configured_pm_user_ids())
    )
    for raw_uid in configured_pms:
        uid = str(raw_uid or "").strip()
        if uid:
            return uid

    return _query_local_admin()


def migrate_feishu_vault_credentials(
    conn: Any,
    *,
    enc_key: str | None = None,
    pm_user_ids: Sequence[str] | None = None,
    local_auth: bool | None = None,
) -> FeishuVaultMigrationResult:
    """Idempotently migrate primary admin Feishu Vault credentials into ``deployment_settings``.

    Safe to run on empty databases or repeat multiple times. Preserves original
    ``user_vault_secrets`` rows intact.
    """
    required_tables = (
        "deployment_settings",
        "dalton_deployment_settings_meta",
        "dalton_deployment_settings_audit",
        "user_vault_secrets",
    )
    for tbl in required_tables:
        if not _table_exists(conn, tbl):
            return FeishuVaultMigrationResult(migrated=False, reason=f"missing_table:{tbl}")

    # Step 1: serialize with live deployment_settings writers under the same advisory lock.
    conn.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
        {"lock_key": _ADVISORY_LOCK_KEY},
    )

    # Step 2: lock singleton meta row FOR UPDATE.
    conn.execute(
        sa.text(
            "INSERT INTO dalton_deployment_settings_meta (singleton, revision) "
            "VALUES (TRUE, 0) ON CONFLICT DO NOTHING"
        )
    )
    meta_row = conn.execute(
        sa.text(
            "SELECT revision FROM dalton_deployment_settings_meta "
            "WHERE singleton = TRUE FOR UPDATE"
        )
    ).fetchone()
    current_revision = int(_col(meta_row, 0, "revision")) if meta_row is not None else 0

    # Step 3: skip if either Feishu app key already exists in deployment_settings.
    existing_rows = conn.execute(
        sa.text(
            "SELECT name FROM deployment_settings "
            "WHERE name IN (:k_id, :k_secret)"
        ),
        {"k_id": FEISHU_APP_ID_KEY, "k_secret": FEISHU_APP_SECRET_KEY},
    ).fetchall()
    if existing_rows:
        return FeishuVaultMigrationResult(
            migrated=False,
            reason="already_present",
            revision=current_revision,
        )

    # Step 4: require encryption key to decrypt Vault and re-encrypt into deployment_settings.
    effective_key = enc_key
    if effective_key is None:
        if not encryption_configured():
            return FeishuVaultMigrationResult(
                migrated=False,
                reason="encryption_unconfigured",
                revision=current_revision,
            )
        effective_key = get_encryption_key()
    if not effective_key:
        return FeishuVaultMigrationResult(
            migrated=False,
            reason="encryption_unconfigured",
            revision=current_revision,
        )

    # Step 5: resolve primary administrator user ID.
    owner_user_id = _resolve_primary_admin_sync(
        conn,
        pm_user_ids=pm_user_ids,
        local_auth=local_auth,
    )
    if not owner_user_id or any(ch.isspace() or ch == "\x00" for ch in owner_user_id):
        return FeishuVaultMigrationResult(
            migrated=False,
            reason="owner_unconfigured",
            revision=current_revision,
        )

    # Step 6: decrypt primary admin's Feishu Vault pair inside a SAVEPOINT so bad ciphertext
    # never aborts the surrounding Alembic transaction.
    decrypted: dict[str, str] = {}
    for key_name in _FEISHU_KEYS:
        begin_nested = getattr(conn, "begin_nested", None)
        try:
            if callable(begin_nested):
                with begin_nested():
                    row = conn.execute(
                        sa.text(
                            "SELECT pgp_sym_decrypt(value, :enc_key) AS plaintext "
                            "FROM user_vault_secrets "
                            "WHERE user_id = :user_id AND name = :name"
                        ),
                        {
                            "enc_key": effective_key,
                            "user_id": owner_user_id,
                            "name": key_name,
                        },
                    ).fetchone()
            else:
                row = conn.execute(
                    sa.text(
                        "SELECT pgp_sym_decrypt(value, :enc_key) AS plaintext "
                        "FROM user_vault_secrets "
                        "WHERE user_id = :user_id AND name = :name"
                    ),
                    {
                        "enc_key": effective_key,
                        "user_id": owner_user_id,
                        "name": key_name,
                    },
                ).fetchone()
        except Exception as exc:
            logger.warning(
                "d068 Feishu Vault decryption skipped for %s (%s)",
                key_name,
                type(exc).__name__,
            )
            return FeishuVaultMigrationResult(
                migrated=False,
                reason="vault_decrypt_failed",
                revision=current_revision,
            )
        if row is not None:
            raw_val = _col(row, 0, "plaintext")
            if isinstance(raw_val, str):
                decrypted[key_name] = raw_val

    app_id, id_invalid = _validate_credential_value(decrypted.get(FEISHU_APP_ID_KEY))
    app_secret, sec_invalid = _validate_credential_value(decrypted.get(FEISHU_APP_SECRET_KEY))
    if id_invalid or sec_invalid or not app_id or not app_secret:
        return FeishuVaultMigrationResult(
            migrated=False,
            reason="vault_credentials_missing_or_invalid",
            revision=current_revision,
        )

    # Step 7: insert encrypted pair with ON CONFLICT DO NOTHING, bump revision, append audit.
    inserted_names: list[str] = []
    for key_name, plaintext in (
        (FEISHU_APP_ID_KEY, app_id),
        (FEISHU_APP_SECRET_KEY, app_secret),
    ):
        res = conn.execute(
            sa.text(
                "INSERT INTO deployment_settings (name, value, updated_at) "
                "VALUES (:name, pgp_sym_encrypt(:plaintext, :enc_key), NOW()) "
                "ON CONFLICT (name) DO NOTHING"
            ),
            {"name": key_name, "plaintext": plaintext, "enc_key": effective_key},
        )
        rowcount = getattr(res, "rowcount", 1)
        if rowcount is None or rowcount > 0:
            inserted_names.append(key_name)

    if not inserted_names:
        return FeishuVaultMigrationResult(
            migrated=False,
            reason="already_present",
            revision=current_revision,
        )

    new_revision = current_revision + 1
    conn.execute(
        sa.text(
            "UPDATE dalton_deployment_settings_meta "
            "SET revision = :revision, updated_at = NOW(), updated_by = :actor "
            "WHERE singleton = TRUE"
        ),
        {"revision": new_revision, "actor": MIGRATION_D068_ACTOR},
    )

    audit_rows = (
        (FEISHU_APP_ID_KEY, app_id[:200]),
        (FEISHU_APP_SECRET_KEY, _secret_fingerprint(effective_key, app_secret)),
    )
    for key_name, fingerprint in audit_rows:
        if key_name not in inserted_names:
            continue
        conn.execute(
            sa.text(
                "INSERT INTO dalton_deployment_settings_audit ("
                "    revision, actor_user_id, setting_name, action, "
                "    previous_source, value_fingerprint, client_ip"
                ") VALUES ("
                "    :revision, :actor, :name, 'set', 'unset', :fingerprint, NULL"
                ")"
            ),
            {
                "revision": new_revision,
                "actor": MIGRATION_D068_ACTOR,
                "name": key_name,
                "fingerprint": fingerprint,
            },
        )

    logger.info(
        "d068 migrated dedicated Feishu credentials into deployment_settings (revision=%s)",
        new_revision,
    )
    return FeishuVaultMigrationResult(
        migrated=True,
        reason="migrated",
        revision=new_revision,
    )
