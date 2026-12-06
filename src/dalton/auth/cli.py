"""Server-side operator CLI for authentication recovery, roles, and credential holder management.

Usage::

    python -m src.dalton.auth.cli reset-password --email admin@example.com
    python -m src.dalton.auth.cli grant-admin --email member@example.com
    python -m src.dalton.auth.cli grant-admin --user-id <user-id> [--set-credential-holder]
    python -m src.dalton.auth.cli set-credential-holder --user-id <user-id>
    python -m src.dalton.auth.cli reissue-bootstrap-token

Works across both ``local`` and ``supabase`` authentication modes. Opens and closes
the shared PostgreSQL async connection pool inside its own event loop so every command
runs cleanly as a standalone process.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
from collections.abc import Callable, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import HTTPException
from psycopg.rows import dict_row

from src.dalton.auth.bootstrap import reissue_bootstrap_token
from src.dalton.auth.passwords import hash_password_async, validate_password_policy
from src.dalton.auth.roles import (
    get_user_role,
    set_credential_holder_id,
    set_user_role,
)
from src.dalton.auth.sessions import (
    account_advisory_lock_key,
    account_attempt_key_hash,
    hash_attempt_key,
    revoke_all_user_sessions,
)
from src.dalton.company_identity import (
    COMPANY_SYSTEM_EMAIL,
    is_company_system_user,
)
from src.dalton.settings import (
    is_dalton_local_auth_enabled,
    is_dalton_supabase_auth_enabled,
)
from src.server.database.pool import get_db_connection, get_or_create_pool


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@asynccontextmanager
async def _cli_db_pool():
    """Open the shared conversation DB pool on entry and close it cleanly on exit."""
    pool = get_or_create_pool()
    await pool.open()
    try:
        yield pool
    finally:
        await pool.close()


def _prompt_new_password(
    prompt_fn: Callable[[str], str] | None = None,
    *,
    password_stdin: bool = False,
    stdin: object = None,
) -> str:
    """Read and validate a new password from stdin (``--password-stdin``) or interactive TTY."""
    in_stream = sys.stdin if stdin is None else stdin
    if password_stdin:
        raw_line = in_stream.readline()  # type: ignore[attr-defined]
        password = raw_line.rstrip("\r\n") if isinstance(raw_line, str) else ""
        if not password:
            raise ValueError("No password received on standard input")
        validate_password_policy(password)
        return password

    if prompt_fn is None:
        isatty = getattr(in_stream, "isatty", None)
        if not callable(isatty) or not isatty():
            raise ValueError(
                "Standard input is not a TTY; pass --password-stdin to read password from stdin"
            )
        prompt_fn = getpass.getpass

    first = prompt_fn("New password: ")
    validate_password_policy(first)
    second = prompt_fn("Confirm new password: ")
    if first != second:
        raise ValueError("Passwords do not match")
    return first


async def reset_password_for_email(
    email: str,
    new_password: str,
    *,
    now: datetime | None = None,
) -> tuple[str, int]:
    """Reset password for ``email`` under the per-account lock and revoke ALL active sessions.

    Returns ``(user_id, revoked_sessions_count)``.
    """
    clean_email = str(email or "").strip().lower()
    if not clean_email:
        raise ValueError("Email is required")
    if clean_email == COMPANY_SYSTEM_EMAIL:
        raise ValueError("Cannot reset password for the company system identity")
    validate_password_policy(new_password)

    ts = now or _utcnow()
    new_hash = await hash_password_async(new_password)

    # Locate user_id first without holding row locks so the write transaction acquires
    # locks strictly in unified order: account advisory lock -> credentials row -> attempts row.
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT user_id, email, username
                FROM dalton_local_credentials
                WHERE email = %s
                """,
                (clean_email,),
            )
            cred = await cur.fetchone()
    if cred is None:
        raise LookupError(f"No local account found for email {clean_email!r}")
    user_id = str(cred["user_id"]).strip()
    if is_company_system_user(user_id):
        raise ValueError("Cannot reset password for the company system identity")

    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                # 1. Per-account advisory lock (same order as login / change-password / rate-limit).
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (account_advisory_lock_key(user_id),),
                )
                # 2. Lock credentials row BEFORE rate-limit attempts row.
                await cur.execute(
                    """
                    SELECT user_id, email, username
                    FROM dalton_local_credentials
                    WHERE user_id = %s
                    FOR UPDATE
                    """,
                    (user_id,),
                )
                locked_cred = await cur.fetchone()
                if locked_cred is None:
                    raise LookupError(f"No local account found for email {clean_email!r}")
                await cur.execute(
                    """
                    UPDATE dalton_local_credentials
                    SET password_hash = %s,
                        password_changed_at = %s,
                        failed_attempts = 0,
                        locked_until = NULL,
                        updated_at = %s
                    WHERE user_id = %s
                    """,
                    (new_hash, ts, ts, user_id),
                )
                # 3. Clear account rate-limit rows AFTER credentials row lock.
                keys = [
                    account_attempt_key_hash(user_id=user_id),
                    hash_attempt_key(clean_email),
                ]
                if locked_cred.get("username"):
                    keys.append(hash_attempt_key(str(locked_cred["username"])))
                for key_hash in keys:
                    await cur.execute(
                        """
                        DELETE FROM dalton_auth_attempts
                        WHERE dimension = 'account' AND key_hash = %s
                        """,
                        (key_hash,),
                    )
            revoked = await revoke_all_user_sessions(
                user_id, reason="admin_reset", conn=conn, now=ts
            )
    return user_id, revoked


async def _resolve_target_user_id(
    cur: object,
    *,
    email: str | None = None,
    user_id: str | None = None,
) -> str:
    """Resolve and validate a target user in PostgreSQL by ``user_id`` or ``email``."""
    if user_id is not None:
        uid = str(user_id or "").strip()
        if not uid:
            raise ValueError("User ID is required")
        if is_company_system_user(uid):
            raise ValueError("Cannot grant admin or credential holder to the company system identity")
        await cur.execute(  # type: ignore[attr-defined]
            "SELECT user_id FROM users WHERE user_id = %s LIMIT 1",
            (uid,),
        )
        row = await cur.fetchone()  # type: ignore[attr-defined]
        if row is None or not row.get("user_id"):
            raise LookupError(f"No user found for user_id {uid!r}")
        return str(row["user_id"]).strip()

    clean_email = str(email or "").strip().lower()
    if not clean_email:
        raise ValueError("Email is required")
    if clean_email == COMPANY_SYSTEM_EMAIL:
        raise ValueError("Cannot grant admin or credential holder to the company system identity")
    await cur.execute(  # type: ignore[attr-defined]
        "SELECT user_id FROM dalton_local_credentials WHERE email = %s LIMIT 1",
        (clean_email,),
    )
    row = await cur.fetchone()  # type: ignore[attr-defined]
    if row is None:
        await cur.execute(  # type: ignore[attr-defined]
            "SELECT user_id FROM users WHERE LOWER(email) = %s LIMIT 1",
            (clean_email,),
        )
        row = await cur.fetchone()  # type: ignore[attr-defined]
    if row is None or not row.get("user_id"):
        raise LookupError(f"No user found for email {clean_email!r}")
    resolved = str(row["user_id"]).strip()
    if is_company_system_user(resolved):
        raise ValueError("Cannot grant admin or credential holder to the company system identity")
    return resolved


async def grant_admin_for_email(
    email: str,
    *,
    set_credential_holder: bool = False,
) -> str:
    """Grant ``admin`` role in ``dalton_user_roles`` to the user with ``email``."""
    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                user_id = await _resolve_target_user_id(cur, email=email)
            await set_user_role(user_id, "admin", granted_by="cli", conn=conn)
            if set_credential_holder:
                await set_credential_holder_id(user_id, updated_by="cli", conn=conn)
    return user_id


async def _grant_admin_for_user_id_with_state(
    user_id: str,
    *,
    set_credential_holder: bool = False,
) -> tuple[str, bool]:
    """Grant ``admin`` role by ``user_id``, staging into ``dalton_pending_roles_by_uuid`` if unseen.

    Returns ``(resolved_user_id, is_pending)``.
    """
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("User ID is required")
    if is_company_system_user(uid):
        raise ValueError(
            "Cannot grant admin or credential holder to the company system identity"
        )

    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT user_id FROM users WHERE user_id = %s LIMIT 1",
                    (uid,),
                )
                row = await cur.fetchone()
            if row is not None and row.get("user_id"):
                resolved_uid = str(row["user_id"]).strip()
                await set_user_role(resolved_uid, "admin", granted_by="cli", conn=conn)
                if set_credential_holder:
                    await set_credential_holder_id(
                        resolved_uid, updated_by="cli", conn=conn
                    )
                return resolved_uid, False

            if not is_dalton_supabase_auth_enabled():
                if is_dalton_local_auth_enabled():
                    raise LookupError("用户不存在，先创建账号或用 --email")
                raise LookupError(f"No user found for user_id {uid!r}")

            if set_credential_holder:
                raise ValueError("用户尚未登录：先不带 --set-credential-holder 运行 grant-admin，登录一次后再运行 set-credential-holder")

            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    INSERT INTO dalton_pending_roles_by_uuid (
                        user_id, tier, source, granted_by, created_at, updated_at
                    )
                    VALUES (%s, 'admin', 'pending_pm', 'cli', NOW(), NOW())
                    ON CONFLICT (user_id) DO UPDATE
                    SET tier = 'admin',
                        source = 'pending_pm',
                        granted_by = 'cli',
                        updated_at = NOW()
                    """,
                    (uid,),
                )
            return uid, True


async def grant_admin_for_user_id(
    user_id: str,
    *,
    set_credential_holder: bool = False,
) -> str:
    """Grant ``admin`` role in ``dalton_user_roles`` (or stage in ``dalton_pending_roles_by_uuid`` if unseen)."""
    resolved_uid, _pending = await _grant_admin_for_user_id_with_state(
        user_id,
        set_credential_holder=set_credential_holder,
    )
    return resolved_uid


async def set_credential_holder(
    *,
    user_id: str | None = None,
    email: str | None = None,
) -> str:
    """Set ``dalton_credential_holder`` to an existing administrator by ``user_id`` or ``email``."""
    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                resolved_uid = await _resolve_target_user_id(
                    cur,
                    email=email,
                    user_id=user_id,
                )
            tier = await get_user_role(resolved_uid, conn=conn)
            if tier != "admin":
                raise ValueError(
                    f"User {resolved_uid!r} must have admin role before becoming credential holder; "
                    "run grant-admin first"
                )
            await set_credential_holder_id(resolved_uid, updated_by="cli", conn=conn)
    return resolved_uid


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.dalton.auth.cli",
        description="Server-side authentication and role operator commands.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_reset = sub.add_parser(
        "reset-password",
        help="Set a new password for a local user and revoke all sessions.",
    )
    p_reset.add_argument("--email", required=True, help="Account email address")
    p_reset.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the new password from a single line on stdin instead of prompting a TTY.",
    )

    p_grant = sub.add_parser(
        "grant-admin",
        help="Grant the admin role in dalton_user_roles by --user-id or --email.",
    )
    grant_target = p_grant.add_mutually_exclusive_group(required=True)
    grant_target.add_argument("--email", help="Account email address")
    grant_target.add_argument("--user-id", help="Account user ID (e.g. Supabase UUID)")
    p_grant.add_argument(
        "--set-credential-holder",
        action="store_true",
        help="Also set this user as the team credential holder in dalton_credential_holder.",
    )

    p_holder = sub.add_parser(
        "set-credential-holder",
        help="Set the team credential holder in dalton_credential_holder by --user-id or --email.",
    )
    holder_target = p_holder.add_mutually_exclusive_group(required=True)
    holder_target.add_argument("--user-id", help="Administrator user ID (e.g. Supabase UUID)")
    holder_target.add_argument("--email", help="Administrator email address")

    sub.add_parser(
        "reissue-bootstrap-token",
        help="Reissue a 24h bootstrap token and reset failure count (only before bootstrap completes).",
    )
    return parser


async def _run_command(
    args: argparse.Namespace,
    *,
    prompt_fn: Callable[[str], str] | None = None,
    stdin: object = None,
    out: object = None,
    err: object = None,
    manage_pool: bool = True,
) -> int:
    stdout = sys.stdout if out is None else out
    stderr = sys.stderr if err is None else err

    async def _dispatch() -> int:
        if args.command == "reset-password":
            new_password = _prompt_new_password(
                prompt_fn=prompt_fn,
                password_stdin=bool(getattr(args, "password_stdin", False)),
                stdin=stdin,
            )
            user_id, revoked = await reset_password_for_email(args.email, new_password)
            print(
                f"Password reset for {args.email.strip().lower()} "
                f"(user_id={user_id}); revoked {revoked} active session(s).",
                file=stdout,  # type: ignore[arg-type]
            )
            return 0

        if args.command == "grant-admin":
            also_holder = bool(getattr(args, "set_credential_holder", False))
            if getattr(args, "user_id", None):
                user_id, is_pending = await _grant_admin_for_user_id_with_state(
                    args.user_id,
                    set_credential_holder=also_holder,
                )
                if is_pending:
                    print(
                        f"Staged pending admin role for user_id={user_id}; will activate on first login.",
                        file=stdout,  # type: ignore[arg-type]
                    )
                else:
                    suffix = " Set as team credential holder." if also_holder else ""
                    print(
                        f"Granted admin role to user_id={user_id}.{suffix}",
                        file=stdout,  # type: ignore[arg-type]
                    )
            else:
                user_id = await grant_admin_for_email(
                    args.email,
                    set_credential_holder=also_holder,
                )
                suffix = " Set as team credential holder." if also_holder else ""
                print(
                    f"Granted admin role to {args.email.strip().lower()} (user_id={user_id}).{suffix}",
                    file=stdout,  # type: ignore[arg-type]
                )
            return 0

        if args.command == "set-credential-holder":
            user_id = await set_credential_holder(
                user_id=getattr(args, "user_id", None),
                email=getattr(args, "email", None),
            )
            print(
                f"Set team credential holder to user_id={user_id}.",
                file=stdout,  # type: ignore[arg-type]
            )
            return 0

        if args.command == "reissue-bootstrap-token":
            token, expires_at = await reissue_bootstrap_token()
            print(
                f"BOOTSTRAP_SETUP_TOKEN={token}\n"
                f"Expires at (UTC): {expires_at.isoformat()}\n"
                "Failed bootstrap attempts reset to 0.",
                file=stdout,  # type: ignore[arg-type]
            )
            return 0

        print(f"Error: unknown command {args.command!r}", file=stderr)  # type: ignore[arg-type]
        return 2

    try:
        if manage_pool:
            async with _cli_db_pool():
                return await _dispatch()
        return await _dispatch()
    except HTTPException as exc:
        print(f"Error ({exc.status_code}): {exc.detail}", file=stderr)  # type: ignore[arg-type]
        return 1
    except (ValueError, LookupError) as exc:
        print(f"Error: {exc}", file=stderr)  # type: ignore[arg-type]
        return 1


def main(
    argv: Sequence[str] | None = None,
    *,
    prompt_fn: Callable[[str], str] | None = None,
    stdin: object = None,
    out: object = None,
    err: object = None,
    manage_pool: bool = True,
) -> int:
    """CLI entry point returning an integer exit code."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return asyncio.run(
        _run_command(
            args,
            prompt_fn=prompt_fn,
            stdin=stdin,
            out=out,
            err=err,
            manage_pool=manage_pool,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
