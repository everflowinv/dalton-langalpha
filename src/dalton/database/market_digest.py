"""Authorize a running market-digest execution to read its prepared batch.

The caller is the server identity. A report profile on the task is necessary
and not sufficient: the locked execution must belong to that same owner,
workspace, thread, and run, and it must still be running. This read does not
check delivery preferences and does not write.
"""

from __future__ import annotations

import re
from typing import Any

from psycopg.rows import dict_row

from src.dalton.database.automation_reports import (
    _clean_identity,
    _early_identity_code,
    _identity_code,
    lock_report_execution,
    parse_report_profile,
)
from src.server.database.pool import get_db_connection

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_PERIOD_PROFILE = {"AM": "market-digest-am", "PM": "market-digest-pm"}
_MESSAGES = {
    "not_automation_run": "This turn is not a server-started automation run.",
    "invalid_execution": "Server run identity does not match a running automation execution.",
    "owner_mismatch": "Server run identity does not match this execution.",
    "workspace_mismatch": "Server run identity does not match this execution.",
    "thread_mismatch": "Server run identity does not match this execution.",
    "run_mismatch": "Server run identity does not match this execution.",
    "execution_not_running": "This automation execution is not running.",
    "profile_invalid": "This automation has no market-digest report profile.",
    "profile_mismatch": "This automation profile does not match the requested period.",
    "invalid_period": "period must be AM or PM.",
}


def _deny(code: str) -> dict[str, Any]:
    return {
        "ok": False,
        "code": code,
        "error": _MESSAGES.get(code, "This turn cannot read market-digest inputs."),
    }


async def authorize_market_digest_execution(
    *,
    user_id: str,
    workspace_id: str,
    thread_id: str,
    run_id: str,
    automation_id: str,
    execution_id: str,
    period: str,
    conn: Any = None,
) -> dict[str, Any]:
    """Return ``ok`` only for this running market-digest execution.

    Malformed ids are refused before any UUID cast. The transaction ends
    before this function returns.
    """
    if period not in _PERIOD_PROFILE:
        return _deny("invalid_period")
    identity = _clean_identity(
        user_id=user_id,
        workspace_id=workspace_id,
        thread_id=thread_id,
        run_id=run_id,
        automation_id=automation_id,
        execution_id=execution_id,
    )
    early = _early_identity_code(identity)
    if early:
        return _deny(early)
    if not _UUID_RE.fullmatch(identity["automation_id"]):
        return _deny("not_automation_run")
    missing_profile_ctx: dict[str, Any] | None = None
    async with get_db_connection(conn) as owned:
        async with owned.transaction():
            async with owned.cursor(row_factory=dict_row) as cur:
                row = await lock_report_execution(
                    cur,
                    identity["execution_id"],
                    for_update=False,
                )
                code = _identity_code(row, identity)
                if code:
                    return _deny(code)
                assert row is not None
                parsed, profile_err = parse_report_profile(row.get("metadata"))
                if profile_err or parsed is None:
                    missing_profile_ctx = {
                        "owner_user_id": str(row.get("user_id") or "").strip(),
                        "automation_id": str(row.get("automation_id") or "").strip(),
                        "automation_name": row.get("name"),
                        "execution_id": str(
                            row.get("automation_execution_id")
                            or identity.get("execution_id")
                            or ""
                        ).strip(),
                    }
                else:
                    expected = _PERIOD_PROFILE[period]
                    if parsed.get("profile") != expected:
                        return _deny("profile_mismatch")
                    return {
                        "ok": True,
                        "code": "ok",
                        "profile": expected,
                        "period": period,
                    }

    if missing_profile_ctx is not None:
        try:
            from src.dalton.services.report_delivery import (
                handle_missing_report_profile_rejection,
            )

            await handle_missing_report_profile_rejection(**missing_profile_ctx, conn=conn)
        except Exception:
            pass
    return _deny("profile_invalid")


async def bind_market_digest_execution_epoch(
    *,
    execution_id: str,
    user_id: str,
    ingest_backend: str,
    mode: str,
    run_mode: str,
    bound_provider_account_id: str,
    bound_auth_epoch: int,
    conn: Any = None,
) -> dict[str, Any]:
    """Immutably bind a market-digest execution to its initial account & auth epoch.

    Uses ``INSERT ... ON CONFLICT (execution_id) DO NOTHING`` followed by ``SELECT``
    inside one transaction so retrying ``prepare`` can NEVER overwrite the first
    snapshot's bound account/epoch.
    """
    eff_exec = str(execution_id or "").strip()
    eff_uid = str(user_id or "").strip()
    eff_acct = str(bound_provider_account_id or "").strip()
    eff_epoch = int(bound_auth_epoch)
    async with get_db_connection(conn) as owned:
        async with owned.transaction():
            async with owned.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    INSERT INTO dalton_market_digest_epoch_bindings (
                        execution_id, user_id, ingest_backend, mode, run_mode,
                        bound_provider_account_id, bound_auth_epoch, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (execution_id) DO NOTHING
                    """,
                    (
                        eff_exec,
                        eff_uid,
                        str(ingest_backend or "").strip(),
                        str(mode or "").strip(),
                        str(run_mode or "").strip(),
                        eff_acct,
                        eff_epoch,
                    ),
                )
                await cur.execute(
                    """
                    SELECT execution_id, user_id, ingest_backend, mode, run_mode,
                           bound_provider_account_id, bound_auth_epoch, created_at
                    FROM dalton_market_digest_epoch_bindings
                    WHERE execution_id = %s
                    """,
                    (eff_exec,),
                )
                row = await cur.fetchone()
                assert row is not None
                return dict(row)


async def get_market_digest_execution_epoch_binding(
    execution_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Load the persisted account & auth epoch binding for ``execution_id``, or ``None``."""
    eff_exec = str(execution_id or "").strip()
    if not eff_exec:
        return None
    async with get_db_connection(conn) as owned:
        async with owned.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT execution_id, user_id, ingest_backend, mode, run_mode,
                       bound_provider_account_id, bound_auth_epoch, created_at
                FROM dalton_market_digest_epoch_bindings
                WHERE execution_id = %s
                """,
                (eff_exec,),
            )
            row = await cur.fetchone()
            return dict(row) if row is not None else None


__all__ = [
    "authorize_market_digest_execution",
    "bind_market_digest_execution_epoch",
    "get_market_digest_execution_epoch_binding",
]
