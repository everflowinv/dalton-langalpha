#!/usr/bin/env python3
"""Read-only pre-deploy / post-deploy verification for Dalton migration d082.

Strictly read-only (runs inside ``TRANSACTION READ ONLY``) and outputs ONLY
aggregate counts and timestamps — never tokens, keys, user IDs, or payloads.

All dropped table/column names, ``raw_payload`` secret key lists, and in-flight
row predicates are imported from
``src.dalton.migrations.versions.d082_drop_legacy_weixin_single_account`` so
migration DML/DDL and verification SQL share one single source of truth.

Scope note: d082 performs online DB logical cleanup only. Pre-deploy backups and
WAL still retain historical values; rolling back past d082 requires restoring
from the verified pre-deploy restore point.

Usage:
  # Print read-only SQL without connecting to any DB
  .venv/bin/python scripts/dalton/ops/prod/check_d082_legacy_weixin_readonly.py --phase pre --print-sql
  .venv/bin/python scripts/dalton/ops/prod/check_d082_legacy_weixin_readonly.py --phase post --print-sql

  # Execute read-only checks against PostgreSQL (counts/timestamps only)
  .venv/bin/python scripts/dalton/ops/prod/check_d082_legacy_weixin_readonly.py --phase pre --dsn "$DSN" --json
  .venv/bin/python scripts/dalton/ops/prod/check_d082_legacy_weixin_readonly.py --phase post --dsn "$DSN" --json
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.dalton.migrations.versions import (  # noqa: E402
    d082_drop_legacy_weixin_single_account as d082,
)


class DatabaseConnectionError(RuntimeError):
    """Raised when connecting to PostgreSQL fails, without echoing DSN or raw error details."""

    def __init__(self, cause_type: str) -> None:
        self.cause_type = cause_type
        super().__init__(f"database connection failed ({cause_type})")


def build_pre_deploy_queries() -> list[tuple[str, str]]:
    """Build ordered ``(section_name, sql)`` read-only queries for pre-deploy checks ①②③④."""
    path_preds = d082.build_raw_payload_path_predicates()
    any_secret = d082.build_raw_payload_has_any_secret_predicate()
    inflight_unenc = d082.build_inflight_unencrypted_media_predicate()

    return [
        (
            "gate_1_legacy_singleton_uncovered",
            """
SELECT COUNT(*) AS legacy_singleton_uncovered
FROM dalton_channel_weixin_state s
WHERE s.encrypted_bot_token IS NOT NULL
  AND NOT EXISTS (
      SELECT 1
      FROM dalton_channel_weixin_accounts a
      WHERE a.ilink_bot_id = s.ilink_bot_id
  )
  AND NOT EXISTS (
      SELECT 1
      FROM dalton_channel_weixin_accounts a
      WHERE a.user_id = s.owner_user_id
  )
""".strip(),
        ),
        (
            "gate_2_active_accounts_missing_token",
            """
SELECT COUNT(*) AS active_accounts_missing_token
FROM dalton_channel_weixin_accounts a
WHERE a.status = 'active'
  AND a.ilink_user_id IS NOT NULL
  AND NOT EXISTS (
      SELECT 1
      FROM dalton_channel_weixin_account_tokens t
      WHERE t.account_id = a.account_id
        AND t.bot_generation = a.bot_generation
        AND t.platform_user_id = a.ilink_user_id
  )
""".strip(),
        ),
        (
            "record_3_legacy_last_writes",
            """
SELECT
    (SELECT MAX(GREATEST(updated_at, login_updated_at)) FROM dalton_channel_weixin_state) AS state_last_write,
    (SELECT MAX(updated_at) FROM dalton_channel_weixin_context_tokens) AS ctx_tokens_last_write,
    (SELECT MAX(weixin_context_updated_at) FROM dalton_channel_identities WHERE platform = 'weixin') AS identity_ctx_last_write
""".strip(),
        ),
        (
            "record_4_identities_and_bind_codes",
            """
SELECT
    (SELECT COUNT(*) FROM dalton_channel_identities WHERE platform = 'weixin') AS weixin_identities,
    (SELECT COUNT(*) FROM dalton_channel_bind_codes WHERE platform = 'weixin') AS weixin_bind_codes,
    (
        SELECT COUNT(*)
        FROM dalton_channel_identities
        WHERE weixin_context_token IS NOT NULL
           OR encrypted_weixin_context_token IS NOT NULL
    ) AS identities_with_legacy_ctx,
    (SELECT COUNT(*) FROM dalton_channel_identities WHERE platform = 'feishu') AS feishu_identities,
    (SELECT COUNT(*) FROM dalton_channel_identities WHERE platform = 'discord') AS discord_identities,
    (SELECT COUNT(*) FROM dalton_channel_identities WHERE platform NOT IN ('weixin', 'feishu', 'discord')) AS other_non_weixin_identities,
    (SELECT COUNT(*) FROM dalton_channel_bind_codes WHERE platform = 'feishu') AS feishu_bind_codes,
    (SELECT COUNT(*) FROM dalton_channel_bind_codes WHERE platform = 'discord') AS discord_bind_codes,
    (SELECT COUNT(*) FROM dalton_channel_bind_codes WHERE platform NOT IN ('weixin', 'feishu', 'discord')) AS other_non_weixin_bind_codes
""".strip(),
        ),
        (
            "record_4_inbound_raw_payload_paths",
            f"""
SELECT
    COUNT(*) FILTER (WHERE {path_preds["top_level"]}) AS inbound_top_level_secret_rows,
    COUNT(*) FILTER (WHERE {path_preds["attachments"]}) AS inbound_attachments_secret_rows,
    COUNT(*) FILTER (WHERE {path_preds["raw_direct"]}) AS inbound_raw_direct_secret_rows,
    COUNT(*) FILTER (WHERE {path_preds["raw_attachments"]}) AS inbound_raw_attachments_secret_rows,
    COUNT(*) FILTER (WHERE {any_secret}) AS inbound_total_secret_rows,
    COUNT(*) FILTER (WHERE {any_secret} AND NOT {inflight_unenc}) AS inbound_scrub_eligible_rows,
    COUNT(*) FILTER (WHERE {any_secret} AND {inflight_unenc}) AS inflight_unencrypted_secret_rows,
    COUNT(*) FILTER (WHERE {inflight_unenc}) AS inflight_unencrypted_total_rows
FROM dalton_channel_inbound_events
WHERE platform = 'weixin'
""".strip(),
        ),
    ]


def build_post_deploy_queries() -> list[tuple[str, str]]:
    """Build ordered ``(section_name, sql)`` read-only queries for post-deploy logical cleanup checks."""
    tables_arr = d082.sql_text_array(d082.LEGACY_DROP_TABLES)
    cols_arr = d082.sql_text_array(d082.LEGACY_IDENTITY_DROP_COLUMNS)
    any_secret = d082.build_raw_payload_has_any_secret_predicate()
    inflight_unenc = d082.build_inflight_unencrypted_media_predicate()

    return [
        (
            "post_1_schema_cleanup",
            f"""
SELECT
    (
        SELECT COUNT(*)
        FROM unnest({tables_arr}::text[]) AS t(table_name)
        WHERE to_regclass('public.' || t.table_name) IS NOT NULL
    ) AS dropped_tables_remaining,
    (
        SELECT COUNT(*)
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'dalton_channel_identities'
          AND column_name = ANY({cols_arr}::text[])
    ) AS dropped_identity_columns_remaining
""".strip(),
        ),
        (
            "post_2_identities_and_bind_codes",
            """
SELECT
    (SELECT COUNT(*) FROM dalton_channel_identities WHERE platform = 'weixin') AS weixin_identities,
    (SELECT COUNT(*) FROM dalton_channel_bind_codes WHERE platform = 'weixin') AS weixin_bind_codes,
    (SELECT COUNT(*) FROM dalton_channel_identities WHERE platform = 'feishu') AS feishu_identities,
    (SELECT COUNT(*) FROM dalton_channel_identities WHERE platform = 'discord') AS discord_identities,
    (SELECT COUNT(*) FROM dalton_channel_identities WHERE platform NOT IN ('weixin', 'feishu', 'discord')) AS other_non_weixin_identities,
    (SELECT COUNT(*) FROM dalton_channel_bind_codes WHERE platform = 'feishu') AS feishu_bind_codes,
    (SELECT COUNT(*) FROM dalton_channel_bind_codes WHERE platform = 'discord') AS discord_bind_codes,
    (SELECT COUNT(*) FROM dalton_channel_bind_codes WHERE platform NOT IN ('weixin', 'feishu', 'discord')) AS other_non_weixin_bind_codes
""".strip(),
        ),
        (
            "post_3_inbound_raw_payload_cleanup",
            f"""
SELECT
    COUNT(*) FILTER (WHERE {any_secret} AND NOT {inflight_unenc}) AS inbound_scrub_eligible_remaining,
    COUNT(*) FILTER (WHERE {any_secret} AND {inflight_unenc}) AS inbound_skipped_inflight_secret_rows
FROM dalton_channel_inbound_events
WHERE platform = 'weixin'
""".strip(),
        ),
    ]


def format_readonly_sql_script(phase: str) -> str:
    """Format the full read-only SQL script for inspection or ``psql`` execution."""
    queries = build_pre_deploy_queries() if phase == "pre" else build_post_deploy_queries()
    lines = [
        f"-- Read-only d082 {phase}-deploy verification (counts and timestamps only; no values)",
        "BEGIN TRANSACTION READ ONLY;",
        "SET LOCAL lock_timeout = '5s';",
        "",
    ]
    for name, query in queries:
        lines.append(f"-- {name}")
        lines.append(query + ";")
        lines.append("")
    lines.append("COMMIT;")
    return "\n".join(lines) + "\n"


def evaluate_gates(phase: str, metrics: dict[str, Any]) -> tuple[bool, list[str]]:
    """Evaluate deployment gate counts; return ``(ok, failure_reasons)``."""
    failures: list[str] = []
    if phase == "pre":
        if int(metrics.get("legacy_singleton_uncovered") or 0) != 0:
            failures.append(
                f"gate ① failed: legacy_singleton_uncovered={metrics.get('legacy_singleton_uncovered')} (must be 0)"
            )
        if int(metrics.get("active_accounts_missing_token") or 0) != 0:
            failures.append(
                f"gate ② failed: active_accounts_missing_token={metrics.get('active_accounts_missing_token')} (must be 0)"
            )
        if int(metrics.get("inflight_unencrypted_secret_rows") or 0) != 0:
            failures.append(
                "review required: "
                f"inflight_unencrypted_secret_rows={metrics.get('inflight_unencrypted_secret_rows')} "
                "(d082 will skip these rows; inspect ownership before deploying)"
            )
    else:
        for key in (
            "dropped_tables_remaining",
            "dropped_identity_columns_remaining",
            "weixin_identities",
            "weixin_bind_codes",
            "inbound_scrub_eligible_remaining",
        ):
            if int(metrics.get(key) or 0) != 0:
                failures.append(f"post gate failed: {key}={metrics.get(key)} (must be 0)")
    return (len(failures) == 0, failures)


def _json_safe_metric(val: Any) -> Any:
    if isinstance(val, datetime):
        return val.isoformat()
    if isinstance(val, int) or val is None:
        return val
    return str(val)


def run_readonly_checks(dsn: str, *, phase: str) -> dict[str, Any]:
    """Run all read-only queries for ``phase`` in a single READ ONLY transaction."""
    import psycopg
    from psycopg.rows import dict_row

    queries = build_pre_deploy_queries() if phase == "pre" else build_post_deploy_queries()
    metrics: dict[str, Any] = {}
    try:
        conn = psycopg.connect(dsn, autocommit=False, row_factory=dict_row)
    except Exception as exc:
        raise DatabaseConnectionError(type(exc).__name__) from None

    with conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL lock_timeout = '5s'")
            for _name, query in queries:
                cur.execute(query)
                row = cur.fetchone()
                if row is not None:
                    for key, val in row.items():
                        metrics[str(key)] = _json_safe_metric(val)
        conn.rollback()

    ok, failures = evaluate_gates(phase, metrics)
    return {
        "phase": phase,
        "ok": ok,
        "failures": failures,
        "metrics": metrics,
    }


def _resolve_dsn(explicit_dsn: str | None) -> str:
    if explicit_dsn and explicit_dsn.strip():
        return explicit_dsn.strip()
    env_dsn = os.getenv("DALTON_D082_CHECK_DSN", "").strip()
    if env_dsn:
        return env_dsn
    from src.dalton.pg_config import resolve_pg_dsn

    return resolve_pg_dsn(default_host="localhost", default_sslmode=os.getenv("DB_SSLMODE", "prefer"))


def _resolve_dsn_or_fail(explicit_dsn: str | None) -> str:
    try:
        return _resolve_dsn(explicit_dsn)
    except Exception as exc:
        raise DatabaseConnectionError(type(exc).__name__) from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only pre/post-deploy verification for Dalton migration d082 (counts/timestamps only)."
    )
    parser.add_argument(
        "--phase",
        choices=("pre", "post"),
        default="pre",
        help="Verification phase: pre (before d082) or post (after d082).",
    )
    parser.add_argument(
        "--print-sql",
        action="store_true",
        help="Print the generated read-only SQL script and exit without connecting to PostgreSQL.",
    )
    parser.add_argument(
        "--dsn",
        default=None,
        help="PostgreSQL DSN (defaults to DALTON_D082_CHECK_DSN or DB_* env via resolve_pg_dsn).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    args = parser.parse_args(argv)

    if args.print_sql:
        sys.stdout.write(format_readonly_sql_script(args.phase))
        return 0

    try:
        report = run_readonly_checks(_resolve_dsn_or_fail(args.dsn), phase=args.phase)
    except DatabaseConnectionError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    if args.json:
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(f"d082 {args.phase}-deploy readonly check: {'PASS' if report['ok'] else 'FAIL'}\n")
        for key, val in report["metrics"].items():
            sys.stdout.write(f"  {key}: {val}\n")
        for failure in report["failures"]:
            sys.stdout.write(f"  [!] {failure}\n")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
