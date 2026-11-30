"""Backend drain mode CLI (`python -m src.server.ops.drain`).

Usage:
    python -m src.server.ops.drain start --deadline-minutes 15 --reason "deploy ..."
    python -m src.server.ops.drain mark-restarting [--drain-id ID]
    python -m src.server.ops.drain status
    python -m src.server.ops.drain stop [--drain-id ID]

Exit codes:
    0: success (JSON written to stdout)
    1: runtime / database error
    2: invalid CLI arguments
    3: dalton_backend_drain table not yet migrated (first rollout before d066)
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sys
from typing import Any, Callable, Optional, Sequence

import psycopg

from src.server.database.backend_drain import (
    DEFAULT_LEASE_GRACE_MINUTES,
    DrainTableMissingError,
    get_drain_status,
    mark_drain_restarting,
    resolve_drain_target,
    start_drain,
    stop_drain,
)
from src.server.database.pool import _CONNECTION_KWARGS, get_db_connection_string

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_TABLE_MISSING = 3

DEFAULT_TIMEOUT_SECONDS = 15


def _default_initiator() -> str:
    env_user = (os.environ.get("USER") or "").strip()
    if env_user:
        return env_user
    try:
        return getpass.getuser()
    except Exception:
        return "operator"


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"expected a positive integer, got {value!r}"
        ) from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError(
            f"expected a positive integer (> 0), got {parsed}"
        )
    return parsed


def build_parser() -> argparse.ArgumentParser:
    default_target = resolve_drain_target()
    parser = argparse.ArgumentParser(
        prog="python -m src.server.ops.drain",
        description="Manage Postgres-backed backend drain mode for deployments.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    def _add_common(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--target",
            default=default_target,
            help=f"Drain target slot (default: {default_target}).",
        )
        sub.add_argument(
            "--dsn",
            default=None,
            help="Optional PostgreSQL DSN override (defaults to DB_* / DATABASE_URL).",
        )
        sub.add_argument(
            "--timeout-seconds",
            type=_positive_int,
            default=DEFAULT_TIMEOUT_SECONDS,
            help=f"Bounded connect & statement timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS}).",
        )

    p_start = subparsers.add_parser("start", help="Enable backend drain mode.")
    p_start.add_argument(
        "--deadline-minutes",
        type=_positive_int,
        required=True,
        help="Maximum drain duration in minutes (positive integer).",
    )
    p_start.add_argument(
        "--reason",
        default="",
        help="Human-readable reason for entering drain mode.",
    )
    p_start.add_argument(
        "--initiator",
        default=None,
        help="Actor or script initiating drain (defaults to current user).",
    )
    p_start.add_argument(
        "--drain-id",
        default=None,
        help="Optional caller-chosen drain identifier (auto-generated UUID if omitted).",
    )
    p_start.add_argument(
        "--lease-grace-minutes",
        type=_positive_int,
        default=DEFAULT_LEASE_GRACE_MINUTES,
        help=f"Extra minutes past deadline_minutes that claims stay blocked during restart handoff (default: {DEFAULT_LEASE_GRACE_MINUTES}).",
    )
    p_start.add_argument(
        "--heartbeat-ttl-seconds",
        type=_positive_int,
        default=None,
        help="Optional liveness TTL in seconds for automated deploy scripts (refreshed by status --heartbeat-drain-id).",
    )
    _add_common(p_start)

    p_restarting = subparsers.add_parser(
        "mark-restarting",
        help="Mark active drain row as restarting right before backend restart.",
    )
    p_restarting.add_argument(
        "--drain-id",
        default=None,
        help="Only mark the row if its drain_id matches.",
    )
    _add_common(p_restarting)

    p_status = subparsers.add_parser(
        "status", help="Print JSON drain status and live workload counts."
    )
    p_status.add_argument(
        "--heartbeat-drain-id",
        default=None,
        help="Refresh heartbeat_at for this drain_id while reading status.",
    )
    _add_common(p_status)

    p_stop = subparsers.add_parser("stop", help="Clear backend drain mode.")
    p_stop.add_argument(
        "--drain-id",
        default=None,
        help="Only clear the row if its drain_id matches.",
    )
    _add_common(p_stop)

    return parser


async def _connect_direct(
    dsn: Optional[str],
    *,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> psycopg.AsyncConnection[Any]:
    conn_str = dsn or get_db_connection_string()
    kwargs = dict(_CONNECTION_KWARGS)
    kwargs["connect_timeout"] = max(1, int(timeout_seconds))
    stmt_ms = max(1000, int(timeout_seconds) * 1000)
    kwargs["options"] = f"-c statement_timeout={stmt_ms} -c lock_timeout={stmt_ms}"
    return await psycopg.AsyncConnection.connect(
        conn_str,
        autocommit=True,
        prepare_threshold=None,
        **kwargs,
    )


async def run_cli_async(
    argv: Optional[Sequence[str]] = None,
    *,
    conn_factory: Optional[Callable[[Optional[str]], Any]] = None,
) -> tuple[int, str, str]:
    """Execute the drain CLI and return ``(exit_code, stdout, stderr)``."""
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else EXIT_USAGE
        return code, "", ""

    timeout_s = int(getattr(args, "timeout_seconds", DEFAULT_TIMEOUT_SECONDS))

    async def _open_conn() -> Any:
        if conn_factory is not None:
            return await conn_factory(args.dsn)
        return await _connect_direct(args.dsn, timeout_seconds=timeout_s)

    try:
        async with await _open_conn() as conn:
            if args.command == "start":
                initiator = (
                    args.initiator
                    if args.initiator is not None and str(args.initiator).strip()
                    else _default_initiator()
                )
                payload = await start_drain(
                    deadline_minutes=args.deadline_minutes,
                    lease_grace_minutes=args.lease_grace_minutes,
                    heartbeat_ttl_seconds=args.heartbeat_ttl_seconds,
                    reason=args.reason,
                    initiator=initiator,
                    drain_id=args.drain_id,
                    target=args.target,
                    conn=conn,
                )
            elif args.command == "mark-restarting":
                payload = await mark_drain_restarting(
                    drain_id=args.drain_id,
                    target=args.target,
                    conn=conn,
                )
            elif args.command == "status":
                payload = await get_drain_status(
                    target=args.target,
                    include_items=True,
                    heartbeat_drain_id=args.heartbeat_drain_id,
                    conn=conn,
                )
            elif args.command == "stop":
                payload = await stop_drain(
                    drain_id=args.drain_id,
                    target=args.target,
                    conn=conn,
                )
            else:
                return EXIT_USAGE, "", f"ERROR: unknown command: {args.command}\n"
    except DrainTableMissingError as exc:
        return EXIT_TABLE_MISSING, "", f"ERROR: {exc}\n"
    except ValueError as exc:
        return EXIT_USAGE, "", f"ERROR: {exc}\n"
    except Exception as exc:
        return EXIT_ERROR, "", f"ERROR: drain {args.command} failed: {exc}\n"

    return EXIT_OK, json.dumps(payload, ensure_ascii=False) + "\n", ""


def main(argv: Optional[Sequence[str]] = None) -> int:
    code, out, err = asyncio.run(run_cli_async(argv))
    if out:
        sys.stdout.write(out)
    if err:
        sys.stderr.write(err)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
