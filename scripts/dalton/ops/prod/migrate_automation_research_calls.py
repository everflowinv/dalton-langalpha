#!/usr/bin/env python3
"""Controlled production ops script for migrating automation instructions from legacy
`researchdata` calls (6 Batch 3b routes) to the dedicated split research connectors.

Target routes migrated (matching Step 1 replacement rules):
  - `guidepoint`   -> `dalton_guidepoint` (`search_library`)
  - `company-wiki` -> `dalton_company_wiki` (`search`, `read`, `list`, `topic`)
  - `sales-notes`  -> `dalton_sales_notes` (`search`, `read`, `list`)
  - `tmtb`         -> `dalton_tmtb` (`search`, `read`, `list`)
  - `funda-ai`     -> `dalton_funda_ai` (`search`, `read`, `list`)
  - `all`          -> `dalton_research_all` (`search`, `read`, `get_document`, `list`)

Unmigrated routes (`alphaengine`, `transcript`, `tmeet`, `gcal`, `discord-history`,
`estimates`, `cn-hk`, `sec`, `fred`, `treasury`, `market-regime`, `xueqiu`,
`employee`, `last30days`, `x-timeline`, etc.) are never modified.

Modes:
  Default (read-only, no `--apply`):
      Runs inside `SET TRANSACTION READ ONLY`. Scans all enabled automations
      (`deleted_at IS NULL AND status = 'active'`), computes old -> new diffs for
      both `instruction` and `additional_context`, and prints every planned diff
      without writing to the database. Optionally writes a 0600 JSON plan via
      `--out <plan.json>`.

  --apply [--archive-dir <dir>] [--archive-file <path>] [--batch-id <id>] [--plan <plan.json>]
      Runs inside a single database transaction (`FOR UPDATE` in `automation_id`
      order), skips already-migrated rows (idempotent / safely retryable),
      archives all pre-change original values to a 0600 JSON file BEFORE issuing
      any `UPDATE`, advances `config_version` / `active_version` / `audit_history`
      via `prepare_update_history_columns`, and asserts that the affected row
      count equals the planned diff count (rolling back the entire transaction on
      any mismatch).
"""

from __future__ import annotations

import argparse
import asyncio
import difflib
import json
import os
import re
import stat
import sys
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Json

from src.dalton.company_identity import is_company_system_user
from src.dalton.database.company_automations import prepare_update_history_columns
from src.server.database.pool import get_db_connection, get_or_create_pool
from src.server.database.user import lock_user_preferences

DEFAULT_ARCHIVE_DIR = Path("var/dalton/operator-records")
MIGRATION_ACTION = "migrate_automation_research_calls"
OPS_ACTOR_USER_ID = "system:ops-migrate-research-calls"

# Exact connector mapping & real MCP tool names for the 6 Batch 3b routes.
MIGRATED_ROUTE_SPECS: dict[str, dict[str, Any]] = {
    "guidepoint": {
        "server": "dalton_guidepoint",
        "default_tool": "search_library",
        "tools": frozenset({"search_library"}),
    },
    "company-wiki": {
        "server": "dalton_company_wiki",
        "default_tool": "search",
        "tools": frozenset({"search", "read", "list", "topic"}),
    },
    "sales-notes": {
        "server": "dalton_sales_notes",
        "default_tool": "search",
        "tools": frozenset({"search", "read", "list"}),
    },
    "tmtb": {
        "server": "dalton_tmtb",
        "default_tool": "search",
        "tools": frozenset({"search", "read", "list"}),
    },
    "funda-ai": {
        "server": "dalton_funda_ai",
        "default_tool": "search",
        "tools": frozenset({"search", "read", "list"}),
    },
    "all": {
        "server": "dalton_research_all",
        "default_tool": "search",
        "tools": frozenset({"search", "read", "get_document", "list"}),
    },
}

_ROW_SELECT_COLUMNS = """
    automation_id, user_id, name, file_name, description,
    trigger_type, cron_expression, timezone, trigger_config,
    next_run_at, last_run_at,
    instruction, workspace_id, llm_model, reasoning_effort, additional_context,
    thread_strategy, conversation_thread_id,
    status, max_failures, failure_count, disable_reason,
    delivery_config, metadata,
    scope, notify_enabled, notify_routes, notify_storage_mode,
    config_version, active_version, audit_history,
    created_by, updated_by, created_at, updated_at,
    deleted_at, deleted_by
"""

# Match call heads:
#   - `tools.researchdata.research(`
#   - `researchdata.research(`
#   - standalone `research(` (not preceded by `.`, alphanumeric, or `_`)
_CALL_HEAD_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(?:(?:tools\.)?researchdata\.)?research\s*\("
)
_KW_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$", re.DOTALL)
_STRING_LITERAL_RE = re.compile(r"""^(['"])([^'"\\]*)\1$""")
_JSON_ROUTE_OP_DICT_RE = re.compile(r"\{[^{}]*['\"]route['\"]\s*:[^{}]*\}", re.DOTALL)


class OpsRefusalError(RuntimeError):
    """Raised when a precondition, archive check, or rowcount assertion fails."""


def generate_batch_id(now: datetime | None = None) -> str:
    ts = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    return f"research-calls-{ts}-{uuid.uuid4().hex[:8]}"


def archive_path_for_batch(batch_id: str, archive_dir: Path = DEFAULT_ARCHIVE_DIR) -> Path:
    safe_id = batch_id.strip()
    if not safe_id or "/" in safe_id or "\\" in safe_id or ".." in safe_id:
        raise OpsRefusalError(f"Invalid batch_id {batch_id!r}")
    return archive_dir / f"automation-research-calls-{safe_id}.json"


def _write_secure_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    raw = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, default=str) + "\n"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(tmp_path, path)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


def _find_matching_paren(text: str, open_idx: int) -> int:
    """Return the index of the closing `)` matching `text[open_idx] == '('`, or -1."""
    depth = 0
    i = open_idx
    n = len(text)
    in_quote: str | None = None
    while i < n:
        ch = text[i]
        if in_quote is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if len(in_quote) == 3:
                if text[i : i + 3] == in_quote:
                    in_quote = None
                    i += 3
                    continue
            elif ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            if text[i : i + 3] in ("'''", '"""'):
                in_quote = text[i : i + 3]
                i += 3
                continue
            in_quote = ch
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_top_level_args(arg_blob: str) -> list[str]:
    """Split a Python-style call argument string on top-level commas."""
    parts: list[str] = []
    start = 0
    depth_paren = 0
    depth_bracket = 0
    depth_brace = 0
    in_quote: str | None = None
    i = 0
    n = len(arg_blob)
    while i < n:
        ch = arg_blob[i]
        if in_quote is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if len(in_quote) == 3:
                if arg_blob[i : i + 3] == in_quote:
                    in_quote = None
                    i += 3
                    continue
            elif ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            if arg_blob[i : i + 3] in ("'''", '"""'):
                in_quote = arg_blob[i : i + 3]
                i += 3
                continue
            in_quote = ch
            i += 1
            continue
        if ch == "(":
            depth_paren += 1
        elif ch == ")":
            depth_paren = max(0, depth_paren - 1)
        elif ch == "[":
            depth_bracket += 1
        elif ch == "]":
            depth_bracket = max(0, depth_bracket - 1)
        elif ch == "{":
            depth_brace += 1
        elif ch == "}":
            depth_brace = max(0, depth_brace - 1)
        elif ch == "," and depth_paren == 0 and depth_bracket == 0 and depth_brace == 0:
            parts.append(arg_blob[start:i])
            start = i + 1
        i += 1
    tail = arg_blob[start:]
    if tail.strip() or parts:
        parts.append(tail)
    return parts


def _parse_string_literal(raw: str) -> str | None:
    m = _STRING_LITERAL_RE.match(raw.strip())
    return m.group(2) if m else None


def _rebuild_args(arg_blob: str, kept_segments: list[str]) -> str:
    """Rejoin remaining call arguments, preserving single-line vs multi-line style."""
    cleaned = [seg.strip() for seg in kept_segments if seg.strip()]
    if not cleaned:
        return ""
    if "\n" not in arg_blob:
        return ", ".join(cleaned)
    # Preserve original indentation of the first remaining non-empty argument line.
    first_indent = "    "
    for seg in kept_segments:
        if not seg.strip():
            continue
        for line in seg.splitlines():
            if line.strip():
                first_indent = line[: len(line) - len(line.lstrip())]
                break
        break
    closing_indent = ""
    last_nl = arg_blob.rfind("\n")
    if last_nl >= 0:
        tail = arg_blob[last_nl + 1 :]
        if not tail.strip():
            closing_indent = tail
    body = ",\n".join(f"{first_indent}{seg}" for seg in cleaned)
    return f"\n{body},\n{closing_indent}"


def _rewrite_json_route_dict(match: re.Match[str]) -> str:
    """Rewrite JSON-formatted legacy bridge payload dicts for the 6 migrated routes."""
    snippet = match.group(0)
    try:
        parsed = json.loads(snippet)
    except (json.JSONDecodeError, ValueError):
        return snippet
    if not isinstance(parsed, dict):
        return snippet
    route = parsed.get("route")
    operation = parsed.get("operation")
    if not isinstance(route, str) or route not in MIGRATED_ROUTE_SPECS:
        return snippet
    spec = MIGRATED_ROUTE_SPECS[route]
    if operation is None:
        tool = str(spec["default_tool"])
    elif isinstance(operation, str) and operation in spec["tools"]:
        tool = operation
    else:
        return snippet
    remaining = {k: v for k, v in parsed.items() if k not in ("route", "operation")}
    rewritten = {
        "server": spec["server"],
        "tool": tool,
        "arguments": remaining,
    }
    return json.dumps(rewritten, ensure_ascii=False)


def rewrite_research_calls(text: str) -> str:
    """Rewrite legacy `researchdata.research(route=...)` / `research(route=...)` calls
    for the 6 migrated Batch 3b routes to their dedicated split connectors.

    Strictly idempotent and leaves all unmigrated routes untouched.
    """
    if not text:
        return text

    out: list[str] = []
    pos = 0
    n = len(text)

    while pos < n:
        match = _CALL_HEAD_RE.search(text, pos)
        if match is None:
            out.append(text[pos:])
            break
        call_start = match.start()
        open_paren = match.end() - 1
        close_paren = _find_matching_paren(text, open_paren)
        if close_paren < 0:
            out.append(text[pos : match.end()])
            pos = match.end()
            continue

        arg_blob = text[open_paren + 1 : close_paren]
        segments = _split_top_level_args(arg_blob)
        route_val: str | None = None
        op_val: str | None = None
        has_op_kw = False
        kept: list[str] = []

        for seg in segments:
            if not seg.strip():
                continue
            kw_m = _KW_RE.match(seg)
            if kw_m:
                key = kw_m.group(1)
                val_raw = kw_m.group(2)
                if key == "route":
                    route_val = _parse_string_literal(val_raw)
                    continue
                if key == "operation":
                    has_op_kw = True
                    op_val = _parse_string_literal(val_raw)
                    continue
            kept.append(seg)

        spec = MIGRATED_ROUTE_SPECS.get(route_val or "")
        if spec is None:
            # Unmigrated route (e.g. alphaengine, transcript, tmeet, gcal, ...) or dynamic expr:
            # emit call head as-is and advance past `(` so any nested calls are still scanned.
            out.append(text[pos : open_paren + 1])
            pos = open_paren + 1
            continue

        if has_op_kw:
            if op_val is None or op_val not in spec["tools"]:
                out.append(text[pos : open_paren + 1])
                pos = open_paren + 1
                continue
            tool_name = op_val
        else:
            tool_name = str(spec["default_tool"])

        rebuilt_args = _rebuild_args(arg_blob, kept)
        replacement = f"{spec['server']}.{tool_name}({rebuilt_args})"
        out.append(text[pos:call_start])
        out.append(replacement)
        pos = close_paren + 1

    stage1 = "".join(out)
    return _JSON_ROUTE_OP_DICT_RE.sub(_rewrite_json_route_dict, stage1)


def rewrite_additional_context(value: Any) -> Any:
    """Recursively rewrite string leaves inside an automation's `additional_context` JSONB value."""
    if value is None:
        return None
    if isinstance(value, str):
        return rewrite_research_calls(value)
    if isinstance(value, list):
        return [rewrite_additional_context(item) for item in value]
    if isinstance(value, dict):
        return {k: rewrite_additional_context(v) for k, v in value.items()}
    return value


def compute_row_migration(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return a diff record for an enabled automation row, or None if already migrated / unchanged."""
    before_instruction = row.get("instruction")
    after_instruction = (
        rewrite_research_calls(before_instruction)
        if isinstance(before_instruction, str)
        else before_instruction
    )
    before_ctx = row.get("additional_context")
    after_ctx = rewrite_additional_context(before_ctx)

    instruction_changed = after_instruction != before_instruction
    ctx_changed = after_ctx != before_ctx
    if not instruction_changed and not ctx_changed:
        return None

    return {
        "automation_id": str(row["automation_id"]),
        "name": str(row.get("name") or ""),
        "user_id": str(row.get("user_id") or ""),
        "status": str(row.get("status") or ""),
        "config_version": int(row.get("config_version") or 1),
        "instruction_changed": instruction_changed,
        "additional_context_changed": ctx_changed,
        "before_instruction": before_instruction,
        "after_instruction": after_instruction,
        "before_additional_context": before_ctx,
        "after_additional_context": after_ctx,
    }


def format_diff_report(plan: Mapping[str, Any]) -> str:
    """Render human-readable old -> new comparison for dry-run / plan review."""
    items = list(plan.get("diffs") or ())
    lines: list[str] = [
        f"Scanned enabled automations: {plan.get('scanned_count', 0)}",
        f"To migrate: {plan.get('expected_count', len(items))}",
        f"Already migrated / unchanged (skipped): {plan.get('skipped_count', 0)}",
    ]
    if not items:
        lines.append("No enabled automations require migration.")
        return "\n".join(lines)

    for idx, item in enumerate(items, start=1):
        lines.append("")
        lines.append(
            f"[{idx}] automation_id={item['automation_id']} "
            f"name={item['name']!r} user_id={item['user_id']} "
            f"config_version={item['config_version']}"
        )
        if item.get("instruction_changed"):
            lines.append("  --- instruction (old)")
            lines.append("  +++ instruction (new)")
            diff_lines = difflib.unified_diff(
                str(item.get("before_instruction") or "").splitlines(),
                str(item.get("after_instruction") or "").splitlines(),
                fromfile="old/instruction",
                tofile="new/instruction",
                lineterm="",
            )
            for dl in diff_lines:
                lines.append(f"  {dl}")
        if item.get("additional_context_changed"):
            lines.append("  --- additional_context (old)")
            lines.append("  +++ additional_context (new)")
            before_blob = json.dumps(
                item.get("before_additional_context"),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            after_blob = json.dumps(
                item.get("after_additional_context"),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            diff_lines = difflib.unified_diff(
                before_blob.splitlines(),
                after_blob.splitlines(),
                fromfile="old/additional_context",
                tofile="new/additional_context",
                lineterm="",
            )
            for dl in diff_lines:
                lines.append(f"  {dl}")
    return "\n".join(lines)


async def _fetch_pref_rows_for_locked_users(
    conn: Any, user_ids: Sequence[str]
) -> dict[str, dict[str, Any]]:
    prefs: dict[str, dict[str, Any]] = {}
    for uid in sorted({str(u) for u in user_ids if u and not is_company_system_user(str(u))}):
        await lock_user_preferences(uid, conn=conn)
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT user_id, model_preference, other_preference
                FROM user_preferences
                WHERE user_id = %s
                """,
                (uid,),
            )
            row = await cur.fetchone()
        prefs[uid] = dict(row) if isinstance(row, Mapping) else {}
    return prefs


async def run_dry_run(
    *,
    conn: Any = None,
    out_path: Path | None = None,
) -> dict[str, Any]:
    """Read-only scan of all enabled automations, returning old -> new diffs without DB writes."""
    diffs: list[dict[str, Any]] = []
    skipped_ids: list[str] = []

    async with get_db_connection(conn) as db_conn:
        async with db_conn.transaction():
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SET TRANSACTION READ ONLY")
                await cur.execute(
                    f"""
                    SELECT {_ROW_SELECT_COLUMNS}
                    FROM automations
                    WHERE deleted_at IS NULL
                      AND status = 'active'
                    ORDER BY automation_id
                    """
                )
                rows = [dict(r) for r in (await cur.fetchall() or ())]

    for row in rows:
        diff = compute_row_migration(row)
        if diff is None:
            skipped_ids.append(str(row["automation_id"]))
        else:
            diffs.append(diff)

    plan: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "action": MIGRATION_ACTION,
        "scanned_count": len(rows),
        "expected_count": len(diffs),
        "skipped_count": len(skipped_ids),
        "diffs": diffs,
        "skipped_automation_ids": skipped_ids,
    }
    if out_path is not None:
        _write_secure_json(out_path, plan)
    return plan


async def run_apply(
    *,
    plan_path: Path | None = None,
    plan_data: Mapping[str, Any] | None = None,
    batch_id: str | None = None,
    archive_dir: Path = DEFAULT_ARCHIVE_DIR,
    archive_file: Path | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Apply planned research-connector rewrites in a single DB transaction.

    - Skips already-migrated rows cleanly (idempotent / retryable).
    - Writes a 0600 JSON archive of all pre-change original values BEFORE any UPDATE.
    - Advances `config_version`, `active_version`, `updated_by`, and `audit_history`
      via `prepare_update_history_columns`.
    - Asserts `cur.rowcount == 1` per row and total affected rows == staged diff count,
      rolling back the entire transaction on mismatch.
    """
    explicit_plan: dict[str, Any] | None = None
    if plan_data is not None:
        explicit_plan = dict(plan_data)
    elif plan_path is not None:
        if not plan_path.exists():
            raise OpsRefusalError(f"Plan file not found: {plan_path}")
        explicit_plan = json.loads(plan_path.read_text(encoding="utf-8"))

    eff_batch_id = batch_id or generate_batch_id()
    archive_path = archive_file or archive_path_for_batch(eff_batch_id, archive_dir)
    if archive_path.exists():
        raise OpsRefusalError(
            f"Archive for batch_id={eff_batch_id!r} already exists at {archive_path}"
        )

    now_iso = datetime.now(UTC).isoformat()
    archive_rows: list[dict[str, Any]] = []
    skipped_already_migrated: list[str] = []
    updated_count = 0

    async with get_db_connection(conn) as db_conn:
        async with db_conn.transaction():
            async with db_conn.cursor(row_factory=dict_row) as cur:
                if explicit_plan is not None:
                    planned_diffs = [dict(d) for d in (explicit_plan.get("diffs") or ())]
                    expected_plan_count = int(
                        explicit_plan.get("expected_count", len(planned_diffs))
                    )
                    if expected_plan_count != len(planned_diffs):
                        raise OpsRefusalError(
                            f"Plan expected_count={expected_plan_count} != len(diffs)={len(planned_diffs)}"
                        )
                    target_ids = sorted({str(d["automation_id"]) for d in planned_diffs})
                    if len(target_ids) != len(planned_diffs):
                        raise OpsRefusalError("Plan contains duplicate automation_id entries")
                    if target_ids:
                        await cur.execute(
                            f"""
                            SELECT {_ROW_SELECT_COLUMNS}
                            FROM automations
                            WHERE automation_id = ANY(%s::uuid[])
                              AND deleted_at IS NULL
                              AND status = 'active'
                            ORDER BY automation_id
                            FOR UPDATE
                            """,
                            (target_ids,),
                        )
                        locked_rows = [dict(r) for r in (await cur.fetchall() or ())]
                    else:
                        locked_rows = []
                else:
                    await cur.execute(
                        f"""
                        SELECT {_ROW_SELECT_COLUMNS}
                        FROM automations
                        WHERE deleted_at IS NULL
                          AND status = 'active'
                        ORDER BY automation_id
                        FOR UPDATE
                        """
                    )
                    locked_rows = [dict(r) for r in (await cur.fetchall() or ())]

            # Lock user_preferences for owners of rows that actually need migration.
            pending_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for locked in locked_rows:
                diff = compute_row_migration(locked)
                if diff is None:
                    skipped_already_migrated.append(str(locked["automation_id"]))
                    continue
                pending_pairs.append((locked, diff))

            expected_update_count = len(pending_pairs)
            if expected_update_count == 0:
                archive_payload: dict[str, Any] = {
                    "batch_id": eff_batch_id,
                    "action": MIGRATION_ACTION,
                    "status": "applied",
                    "applied_at": now_iso,
                    "expected_count": 0,
                    "updated_count": 0,
                    "skipped_already_migrated": skipped_already_migrated,
                    "rows": [],
                }
                _write_secure_json(archive_path, archive_payload)
                return {
                    "batch_id": eff_batch_id,
                    "archive_path": str(archive_path),
                    "expected_count": 0,
                    "updated_count": 0,
                    "skipped_count": len(skipped_already_migrated),
                }

            pref_rows = await _fetch_pref_rows_for_locked_users(
                db_conn,
                [str(locked.get("user_id") or "") for locked, _ in pending_pairs],
            )

            staged_updates: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
            for locked, diff in pending_pairs:
                aid = str(locked["automation_id"])
                owner_id = str(locked.get("user_id") or "")
                owner_pref = (
                    {} if is_company_system_user(owner_id) else pref_rows.get(owner_id, {})
                )
                snapshot_pref = (
                    {}
                    if str(locked.get("notify_storage_mode") or "legacy").strip() == "task_row"
                    else owner_pref
                )

                update_fields: dict[str, Any] = {}
                if diff["instruction_changed"]:
                    update_fields["instruction"] = diff["after_instruction"]
                if diff["additional_context_changed"]:
                    update_fields["additional_context"] = diff["after_additional_context"]

                hist_cols, skipped = await prepare_update_history_columns(
                    locked,
                    update_fields,
                    actor_user_id=OPS_ACTOR_USER_ID,
                    action=MIGRATION_ACTION,
                    pref_row=snapshot_pref,
                    changed_at_iso=now_iso,
                    skip_if_unchanged=False,
                    conn=db_conn,
                )
                if skipped or not hist_cols:
                    raise OpsRefusalError(
                        f"History preparation unexpectedly skipped automation {aid}"
                    )

                history_list = list(hist_cols["audit_history"])
                history_list[-1] = {
                    **dict(history_list[-1]),
                    "batch_id": eff_batch_id,
                }
                hist_cols["audit_history"] = history_list

                before_cv = int(locked.get("config_version") or 1)
                archive_rows.append(
                    {
                        "automation_id": aid,
                        "name": str(locked.get("name") or ""),
                        "user_id": owner_id,
                        "before_instruction": diff["before_instruction"],
                        "after_instruction": diff["after_instruction"],
                        "before_additional_context": diff["before_additional_context"],
                        "after_additional_context": diff["after_additional_context"],
                        "before_config_version": before_cv,
                        "after_config_version": int(hist_cols["config_version"]),
                        "before_active_version": locked.get("active_version"),
                        "after_active_version": hist_cols["active_version"],
                    }
                )
                staged_updates.append((locked, diff, hist_cols))

            # Archive original values BEFORE issuing any UPDATE.
            pre_archive: dict[str, Any] = {
                "batch_id": eff_batch_id,
                "action": MIGRATION_ACTION,
                "status": "pending",
                "created_at": now_iso,
                "expected_count": expected_update_count,
                "skipped_already_migrated": skipped_already_migrated,
                "rows": archive_rows,
            }
            _write_secure_json(archive_path, pre_archive)

            for locked, diff, hist_cols in staged_updates:
                aid = str(locked["automation_id"])
                before_cv = int(locked.get("config_version") or 1)
                after_ctx_param = (
                    Json(diff["after_additional_context"])
                    if diff["after_additional_context"] is not None
                    else None
                )
                async with db_conn.cursor() as cur:
                    await cur.execute(
                        """
                        UPDATE automations
                        SET instruction = %s,
                            additional_context = %s,
                            config_version = %s,
                            active_version = %s,
                            updated_by = %s,
                            audit_history = %s,
                            updated_at = NOW()
                        WHERE automation_id = %s::uuid
                          AND config_version = %s
                          AND deleted_at IS NULL
                          AND status = 'active'
                        """,
                        (
                            diff["after_instruction"],
                            after_ctx_param,
                            hist_cols["config_version"],
                            hist_cols["active_version"],
                            hist_cols["updated_by"],
                            Json(hist_cols["audit_history"]),
                            aid,
                            before_cv,
                        ),
                    )
                    if cur.rowcount != 1:
                        raise OpsRefusalError(
                            f"Rowcount assertion failed on {aid}: expected 1, got {cur.rowcount}"
                        )
                    updated_count += cur.rowcount

            if updated_count != expected_update_count:
                raise OpsRefusalError(
                    f"Total affected rowcount mismatch: expected {expected_update_count}, got {updated_count}"
                )

    post_archive = {
        **pre_archive,
        "status": "applied",
        "applied_at": datetime.now(UTC).isoformat(),
        "updated_count": updated_count,
    }
    _write_secure_json(archive_path, post_archive)

    return {
        "batch_id": eff_batch_id,
        "archive_path": str(archive_path),
        "expected_count": expected_update_count,
        "updated_count": updated_count,
        "skipped_count": len(skipped_already_migrated),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Migrate enabled automation instruction/additional_context calls for the "
            "6 Batch 3b research routes from legacy researchdata to split connectors."
        )
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write migrated rows inside a single transaction (default is read-only dry-run).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Optional 0600 JSON output path for dry-run plan.",
    )
    parser.add_argument(
        "--plan",
        type=Path,
        default=None,
        help="Optional dry-run plan JSON to scope --apply.",
    )
    parser.add_argument(
        "--batch-id",
        type=str,
        default=None,
        help="Optional batch ID for archive filename and audit_history entries.",
    )
    parser.add_argument(
        "--archive-dir",
        type=Path,
        default=DEFAULT_ARCHIVE_DIR,
        help=f"Directory for pre-change archive JSON (default: {DEFAULT_ARCHIVE_DIR}).",
    )
    parser.add_argument(
        "--archive-file",
        type=Path,
        default=None,
        help="Explicit file path for pre-change archive JSON (overrides --archive-dir).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print JSON output instead of human-readable diff.",
    )
    return parser


async def _async_main(args: argparse.Namespace) -> int:
    await get_or_create_pool()
    if args.apply:
        result = await run_apply(
            plan_path=args.plan,
            batch_id=args.batch_id,
            archive_dir=args.archive_dir,
            archive_file=args.archive_file,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0

    plan = await run_dry_run(out_path=args.out)
    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2, default=str))
    else:
        print(format_diff_report(plan))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_async_main(args))
    except OpsRefusalError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
