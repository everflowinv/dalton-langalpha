"""Team-level budget defaults saved by an administrator on the budget page.

The new-member default daily cap is what a member without a saved budget row
gets. Layers, later wins:

1. ``dalton.yaml`` ``budget.default_daily_cap_usd``;
2. the team value saved in ``deployment_settings`` under
   ``DALTON_BUDGET_NEW_MEMBER_DAILY_CAP_USD`` (same store, revision counter and
   audit trail as the team mandate in ``src.dalton.mandate``).

A saved row that cannot be decrypted or parsed fails closed ($0) until the next
save replaces it.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from psycopg.errors import ExternalRoutineInvocationException

from src.config.encryption import encryption_configured, get_encryption_key
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

NEW_MEMBER_DAILY_CAP_SETTING_KEY = "DALTON_BUDGET_NEW_MEMBER_DAILY_CAP_USD"


def _first_col(row: Any) -> Any:
    if isinstance(row, Mapping):
        return next(iter(row.values()), None)
    return row[0]


def _parse_cap(raw: Any) -> Decimal:
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8")
    value = Decimal(str(raw).strip())
    if value.is_nan() or value.is_infinite() or value < 0:
        raise ValueError(f"invalid {NEW_MEMBER_DAILY_CAP_SETTING_KEY}={raw!r}")
    return value


async def read_team_new_member_daily_cap(conn: Any) -> Decimal | None:
    """The saved team value; ``None`` when nothing is saved.

    A saved row that cannot be read (no encryption key, decryption or parse failure)
    returns ``Decimal("0")``: members without their own row are refused until an
    admin saves the value again. Raising would not refuse, because the budget port
    lets a run through when its check raises.
    """
    name = NEW_MEMBER_DAILY_CAP_SETTING_KEY
    try:
        async with conn.transaction():
            async with conn.cursor() as cur:
                await cur.execute("SELECT 1 FROM deployment_settings WHERE name = %s", (name,))
                if await cur.fetchone() is None:
                    return None
                if not encryption_configured():
                    raise ValueError("encryption key unavailable")
                await cur.execute(
                    "SELECT pgp_sym_decrypt(value, %s) FROM deployment_settings WHERE name = %s",
                    (get_encryption_key(), name),
                )
                row = await cur.fetchone()
        if row is None:
            return None
        return _parse_cap(_first_col(row))
    except (ExternalRoutineInvocationException, InvalidOperation, ValueError) as exc:
        logger.error(
            "Saved %s is unreadable (%s); members without their own budget get $0 until an admin saves it again",
            name,
            type(exc).__name__,
        )
        return Decimal("0")


async def write_team_new_member_daily_cap(
    cap_usd: float | Decimal | None,
    *,
    actor_user_id: str,
) -> None:
    """Save the team value (admin only); ``None`` removes it so ``dalton.yaml`` applies."""
    from src.dalton.deployment_credentials.store import (
        _ADVISORY_LOCK_KEY,
        DeploymentSettingEncryptionUnavailableError,
    )

    value = None if cap_usd is None else _parse_cap(cap_usd)
    if not encryption_configured():
        raise DeploymentSettingEncryptionUnavailableError(
            "服务器未配置加密密钥，无法保存「新成员默认日预算」"
        )
    name = NEW_MEMBER_DAILY_CAP_SETTING_KEY
    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))", (_ADVISORY_LOCK_KEY,)
                )
                await cur.execute(
                    "INSERT INTO dalton_deployment_settings_meta (singleton, revision) "
                    "VALUES (TRUE, 0) ON CONFLICT DO NOTHING"
                )
                await cur.execute(
                    "SELECT 1 FROM deployment_settings WHERE name = %s", (name,)
                )
                had_row = await cur.fetchone() is not None
                if value is None:
                    if not had_row:
                        return
                    await cur.execute("DELETE FROM deployment_settings WHERE name = %s", (name,))
                    action = "clear"
                else:
                    await cur.execute(
                        """
                        INSERT INTO deployment_settings (name, value, updated_at)
                        VALUES (%s, pgp_sym_encrypt(%s, %s), NOW())
                        ON CONFLICT (name) DO UPDATE
                        SET value = EXCLUDED.value, updated_at = NOW()
                        """,
                        (name, str(value), get_encryption_key()),
                    )
                    action = "rotate" if had_row else "set"
                await cur.execute(
                    """
                    UPDATE dalton_deployment_settings_meta
                    SET revision = revision + 1, updated_at = NOW(), updated_by = %s
                    WHERE singleton = TRUE
                    RETURNING revision
                    """,
                    (actor_user_id,),
                )
                revision = _first_col(await cur.fetchone())
                await cur.execute(
                    """
                    INSERT INTO dalton_deployment_settings_audit (
                        revision, actor_user_id, setting_name, action,
                        previous_source, value_fingerprint, client_ip
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, NULL)
                    """,
                    (
                        revision,
                        actor_user_id,
                        name,
                        action,
                        "saved" if had_row else "unset",
                        None if value is None else str(value),
                    ),
                )
