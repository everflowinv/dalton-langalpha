"""Backend drain mode CLI (`python -m src.server.ops.drain`).

Usage:
    python -m src.server.ops.drain start --deadline-minutes 15 --reason "deploy ..."
    python -m src.server.ops.drain status
    python -m src.server.ops.drain stop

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
    DEFAULT_DRAIN_TARGET,
    DrainTableMissingError,
    get_drain_status,
    start_drain,
    stop_drain,
)
from src.server.database.pool import _CONNECTION_KWARGS, get_db_connection_string

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_TABLE_MISSING = 3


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
    parser = argparse.ArgumentParser(
        prog="python -m src.server.ops.drain",
        description="Manage Postgres-backed backend drain mode for deployments.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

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
        "--target",
        default=DEFAULT_DRAIN_TARGET,
        help=f"Drain target slot (default: {DEFAULT_DRAIN_TARGET}).",
    )
    p_start.add_argument(
        "--dsn",
        default=None,
        help="Optional PostgreSQL DSN override (defaults to DB_* / DATABASE_URL).",
    )

    p_status = subparsers.add_parser(
        "status", help="Print JSON drain status and live workload counts."
    )
    p_status.add_argument(
        "--target",
        default=DEFAULT_DRAIN_TARGET,
        help=f"Drain target slot (default: {DEFAULT_DRAIN_TARGET}).",
    )
    p_status.add_argument(
        "--dsn",
        default=None,
        help="Optional PostgreSQL DSN override (defaults to DB_* / DATABASE_URL).",
    )

    p_stop = subparsers.add_parser("stop", help="Clear backend drain mode.")
    p_stop.add_argument(
        "--target",
        default=DEFAULT_DRAIN_TARGET,
        help=f"Drain target slot (default: {DEFAULT_DRAIN_TARGET}).",
    )
    p_stop.add_argument(
        "--dsn",
        default=None,
        help="Optional PostgreSQL DSN override (defaults to DB_* / DATABASE_URL).",
    )

    return parser


async def _connect_direct(dsn: Optional[str]) -> psycopg.AsyncConnection[Any]:
    conn_str = dsn or get_db_connection_string()
    return await psycopg.AsyncConnection.connect(
        conn_str,
        autocommit=True,
        prepare_threshold=None,
        **_CONNECTION_KWARGS,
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

    factory = conn_factory or _connect_direct
    try:
        async with await factory(args.dsn) as conn:
            if args.command == "start":
                initiator = (
                    args.initiator
                    if args.initiator is not None and str(args.initiator).strip()
                    else _default_initiator()
                )
                payload = await start_drain(
                    deadline_minutes=args.deadline_minutes,
                    reason=args.reason,
                    initiator=initiator,
                    target=args.target,
                    conn=conn,
                )
            elif args.command == "status":
                payload = await get_drain_status(
                    target=args.target,
                    include_items=True,
                    conn=conn,
                )
            elif args.command == "stop":
                payload = await stop_drain(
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
