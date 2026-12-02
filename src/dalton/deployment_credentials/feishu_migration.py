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

from src.dalton.access_tiers import (
    _fetch_local_primary_admin_on_sa_conn,
    get_primary_admin_user_id_sync,
)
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


def _decode_decrypted_text(value: Any) -> str | None:
    """Decode pgp_sym_decrypt output (str / bytes / bytearray / memoryview) as UTF-8."""
    if value is None:
        return None
    if isinstance(value, memoryview):
        value = value.tobytes()
    if isinstance(value, (bytes, bytearray)):
        try:
            return bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(value, str):
        return value
    return None


def _resolve_primary_admin_sync(
    conn: Any,
    *,
    pm_user_ids: Sequence[str] | None = None,
    local_auth: bool | None = None,
) -> str | None:
    """Resolve the primary administrator user ID using the same logic as ``access_tiers``.

    Strictly matches ``get_primary_admin_user_id_strict`` / ``get_primary_admin_user_id_sync``:
    non-local auth never falls back to ``dalton_credential_holder`` / ``dalton_user_roles``.
    """
    if pm_user_ids is None and local_auth is None:
        return get_primary_admin_user_id_sync(sa_conn=conn)

    is_local = is_dalton_local_auth_enabled() if local_auth is None else bool(local_auth)
    if is_local:
        return _fetch_local_primary_admin_on_sa_conn(conn)

    configured_pms = (
        list(pm_user_ids) if pm_user_ids is not None else list(get_configured_pm_user_ids())
    )
    for raw_uid in configured_pms:
        uid = str(raw_uid or "").strip()
        if uid:
            return uid
    return None


def _read_vault_feishu_pair_sync(
    conn: Any,
    *,
    user_id: str,
    enc_key: str,
) -> dict[str, str]:
    """Read both Feishu Vault keys in one statement (sync equivalent of ``get_user_secrets_decrypted``)."""
    rows = conn.execute(
        sa.text(
            "SELECT name, pgp_sym_decrypt(value, :enc_key) AS plaintext "
            "FROM user_vault_secrets "
            "WHERE user_id = :user_id AND name IN (:k_id, :k_secret)"
        ),
        {
            "enc_key": enc_key,
            "user_id": user_id,
            "k_id": FEISHU_APP_ID_KEY,
            "k_secret": FEISHU_APP_SECRET_KEY,
        },
    ).fetchall()
    decrypted: dict[str, str] = {}
    for row in rows:
        key_name = str(_col(row, 0, "name") or "").strip()
        decoded = _decode_decrypted_text(_col(row, 1, "plaintext"))
        if key_name in _FEISHU_KEYS and decoded is not None:
            decrypted[key_name] = decoded
    return decrypted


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

    # Step 4: resolve primary administrator user ID (matches get_primary_admin_user_id_strict).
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

    # Step 5: check whether Vault holds a complete Feishu pair before requiring BYOK_ENCRYPTION_KEY
    # (empty DB, no Vault rows, or half-pair skip cleanly even when encryption key is unset).
    vault_name_rows = conn.execute(
        sa.text(
            "SELECT name FROM user_vault_secrets "
            "WHERE user_id = :user_id AND name IN (:k_id, :k_secret)"
        ),
        {
            "user_id": owner_user_id,
            "k_id": FEISHU_APP_ID_KEY,
            "k_secret": FEISHU_APP_SECRET_KEY,
        },
    ).fetchall()
    present_vault_keys = {str(_col(r, 0, "name") or "").strip() for r in vault_name_rows}
    if not set(_FEISHU_KEYS).issubset(present_vault_keys):
        return FeishuVaultMigrationResult(
            migrated=False,
            reason="vault_credentials_missing_or_invalid",
            revision=current_revision,
        )

    # Step 6: require BYOK_ENCRYPTION_KEY when Vault holds a complete Feishu pair so d068 is not
    # silently marked applied without migrating existing credentials.
    effective_key = enc_key
    if effective_key is None and encryption_configured():
        effective_key = get_encryption_key()
    if not effective_key:
        raise RuntimeError(
            "d068 migration failed: primary administrator Vault contains a Feishu "
            "credential pair but BYOK_ENCRYPTION_KEY is not configured; configure "
            "BYOK_ENCRYPTION_KEY and re-run migrations."
        )

    # Step 7: decrypt both Vault keys in a single query inside a SAVEPOINT so bad ciphertext
    # never aborts the surrounding Alembic transaction and both keys come from one snapshot.
    begin_nested = getattr(conn, "begin_nested", None)
    try:
        if callable(begin_nested):
            with begin_nested():
                decrypted = _read_vault_feishu_pair_sync(
                    conn,
                    user_id=owner_user_id,
                    enc_key=effective_key,
                )
        else:
            decrypted = _read_vault_feishu_pair_sync(
                conn,
                user_id=owner_user_id,
                enc_key=effective_key,
            )
    except Exception as exc:
        logger.warning(
            "d068 Feishu Vault decryption skipped (%s)",
            type(exc).__name__,
        )
        return FeishuVaultMigrationResult(
            migrated=False,
            reason="vault_decrypt_failed",
            revision=current_revision,
        )

    app_id, id_invalid = _validate_credential_value(decrypted.get(FEISHU_APP_ID_KEY))
    app_secret, sec_invalid = _validate_credential_value(decrypted.get(FEISHU_APP_SECRET_KEY))
    if id_invalid or sec_invalid or not app_id or not app_secret:
        return FeishuVaultMigrationResult(
            migrated=False,
            reason="vault_credentials_missing_or_invalid",
            revision=current_revision,
        )

    # Step 8: insert encrypted pair with ON CONFLICT DO NOTHING, bump revision, append audit.
    # Catch any DB/encryption error and re-raise without bound parameters so secrets never leak.
    write_step = "insert_deployment_settings"
    try:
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

        write_step = "update_settings_meta"
        new_revision = current_revision + 1
        conn.execute(
            sa.text(
                "UPDATE dalton_deployment_settings_meta "
                "SET revision = :revision, updated_at = NOW(), updated_by = :actor "
                "WHERE singleton = TRUE"
            ),
            {"revision": new_revision, "actor": MIGRATION_D068_ACTOR},
        )

        write_step = "insert_settings_audit"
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
    except Exception as exc:
        raise RuntimeError(
            f"d068 migration failed at step={write_step} ({type(exc).__name__})"
        ) from None

    logger.info(
        "d068 migrated dedicated Feishu credentials into deployment_settings (revision=%s)",
        new_revision,
    )
    return FeishuVaultMigrationResult(
        migrated=True,
        reason="migrated",
        revision=new_revision,
    )
