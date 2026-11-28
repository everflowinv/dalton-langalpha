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
      (`deleted_at IS NULL AND status IN ('active', 'executing')`), computes
      old -> new diffs for both `instruction` and `additional_context`, marks any
      unconvertible call for manual review without modifying it, and prints every
      planned diff without writing to the database. Optionally writes a 0600 JSON
      plan via `--out <plan.json>`.

  --apply [--archive-dir <dir>] [--archive-file <path>] [--batch-id <id>] [--plan <plan.json>]
      Reserves the archive file exclusively (`O_CREAT | O_EXCL`, 0600), acquires
      row locks in the same order as normal edits (`user_preferences` first, then
      `automations` in `automation_id` order), applies only verified diffs (when
      `--plan` is provided, rows whose current values drifted from the preview's
      `before_*` / `config_version` are skipped and reported rather than
      re-generated), archives all pre-change original values BEFORE issuing any
      `UPDATE`, advances `config_version` / `active_version` / `audit_history` via
      `prepare_update_history_columns`, and asserts that the affected row count
      equals the actual executed update count (rolling back the entire transaction
      on any mismatch).
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import difflib
import json
import os
import re
import stat
import sys
import tempfile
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
ACTIVE_AUTOMATION_STATUSES: tuple[str, ...] = ("active", "executing")

# Per-route parameter mapping tables aligned with the real MCP tool signatures of
# the 6 Batch 3b split connectors:
#   - dalton_guidepoint:   (query, ticker?, start?, end?, limit?, timeout?, params?)
#   - dalton_company_wiki: (query?, document?, start?, end?, limit?, params?)
#   - dalton_sales_notes:  (query?, document?, start?, end?, limit?, params?)
#   - dalton_tmtb:         (query?, document?, start?, end?, limit?, params?)
#   - dalton_funda_ai:     (query?, document?, start?, end?, limit?, params?)
#   - dalton_research_all: (query?, ticker?, document?, start?, end?, limit?, params?)
MIGRATED_ROUTE_SPECS: dict[str, dict[str, Any]] = {
    "guidepoint": {
        "server": "dalton_guidepoint",
        "default_tool": "search_library",
        "tools": frozenset({"search_library"}),
        "operation_aliases": {
            "search": "search_library",
            "query": "search_library",
        },
        "top_level_params": frozenset(
            {"query", "ticker", "start", "end", "limit", "timeout", "params"}
        ),
        "nested_params": frozenset(
            {"start_date", "end_date", "size", "keywords", "recency_bias"}
        ),
        "top_level_renames": {
            "start_date": "start",
            "end_date": "end",
            "size": "limit",
        },
        "ticker_mode": "keep_or_promote_to_query",
        "required_by_tool": {
            "search_library": ("query",),
        },
    },
    "company-wiki": {
        "server": "dalton_company_wiki",
        "default_tool": "search",
        "tools": frozenset({"search", "read", "list", "topic"}),
        "operation_aliases": {
            "query": "search",
            "get": "read",
            "get_document": "read",
            "read_document": "read",
        },
        "top_level_params": frozenset({"query", "document", "start", "end", "limit", "params"}),
        "nested_params": frozenset(
            {
                "company",
                "sector",
                "tag",
                "search_mode",
                "no_decay",
                "offset",
                "max_chars",
                "media",
                "indexed_since",
            }
        ),
        "top_level_renames": {
            "doc_id": "document",
        },
        "ticker_mode": "merge_into_query_or_list_company",
        "required_by_tool": {
            "search": ("query",),
            "read": ("document",),
            "list": (),
            "topic": (),
        },
    },
    "sales-notes": {
        "server": "dalton_sales_notes",
        "default_tool": "search",
        "tools": frozenset({"search", "read", "list"}),
        "operation_aliases": {
            "query": "search",
            "get": "read",
            "get_document": "read",
            "read_document": "read",
        },
        "top_level_params": frozenset({"query", "document", "start", "end", "limit", "params"}),
        "nested_params": frozenset(
            {"sender", "layer", "search_mode", "offset", "max_chars", "media"}
        ),
        "top_level_renames": {
            "doc_id": "document",
        },
        "ticker_mode": "merge_into_query",
        "required_by_tool": {
            "search": ("query",),
            "read": ("document",),
            "list": (),
        },
    },
    "tmtb": {
        "server": "dalton_tmtb",
        "default_tool": "search",
        "tools": frozenset({"search", "read", "list"}),
        "operation_aliases": {
            "query": "search",
            "get": "read",
            "get_document": "read",
            "read_document": "read",
        },
        "top_level_params": frozenset({"query", "document", "start", "end", "limit", "params"}),
        "nested_params": frozenset(
            {"sender", "layer", "search_mode", "offset", "max_chars", "media"}
        ),
        "top_level_renames": {
            "doc_id": "document",
        },
        "ticker_mode": "merge_into_query",
        "required_by_tool": {
            "search": ("query",),
            "read": ("document",),
            "list": (),
        },
    },
    "funda-ai": {
        "server": "dalton_funda_ai",
        "default_tool": "search",
        "tools": frozenset({"search", "read", "list"}),
        "operation_aliases": {
            "query": "search",
            "get": "read",
            "get_document": "read",
            "read_document": "read",
        },
        "top_level_params": frozenset({"query", "document", "start", "end", "limit", "params"}),
        "nested_params": frozenset(
            {"sender", "layer", "search_mode", "offset", "max_chars", "media"}
        ),
        "top_level_renames": {
            "doc_id": "document",
        },
        "ticker_mode": "merge_into_query",
        "required_by_tool": {
            "search": ("query",),
            "read": ("document",),
            "list": (),
        },
    },
    "all": {
        "server": "dalton_research_all",
        "default_tool": "search",
        "tools": frozenset({"search", "read", "get_document", "list"}),
        "operation_aliases": {
            "query": "search",
            "get": "read",
            "read_document": "read",
        },
        "top_level_params": frozenset(
            {"query", "ticker", "document", "start", "end", "limit", "params"}
        ),
        "nested_params": frozenset(
            {
                "sources",
                "media",
                "offset",
                "max_chars",
                "layer",
                "sender",
                "company",
                "sector",
                "tag",
                "indexed_since",
                "search_mode",
                "no_decay",
            }
        ),
        "top_level_renames": {
            "doc_id": "document",
        },
        "ticker_mode": "keep",
        "required_by_tool": {
            "search": (),  # query or ticker required (checked explicitly)
            "read": ("document",),
            "get_document": ("document",),
            "list": (),
        },
    },
}

_JSON_RESEARCHDATA_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "researchdata",
        "researchdata.research",
        "tools.researchdata.research",
        "researchdata__research",
        "mcp__researchdata__research",
    }
)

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
    r"(?<![A-Za-z0-9_.])((?:tools\.)?researchdata\.)?research\s*\("
)
_KW_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$", re.DOTALL)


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
    """Write JSON atomically with a process-unique 0600 temporary file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, default=str) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        try:
            os.write(fd, raw.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp_path, path)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _reserve_exclusive_archive(path: Path, *, batch_id: str) -> None:
    """Exclusively create the archive path (`O_CREAT | O_EXCL`, 0600) so two concurrent
    processes can never share or overwrite the same archive file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    reservation = {
        "batch_id": batch_id,
        "action": MIGRATION_ACTION,
        "status": "reserved",
        "pid": os.getpid(),
        "reserved_at": datetime.now(UTC).isoformat(),
    }
    raw = (
        json.dumps(reservation, indent=2, sort_keys=True, ensure_ascii=False, default=str) + "\n"
    ).encode("utf-8")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, stat.S_IRUSR | stat.S_IWUSR)
    except FileExistsError as exc:
        raise OpsRefusalError(
            f"Archive for batch_id={batch_id!r} already exists at {path}"
        ) from exc
    try:
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)


def _find_matching_delimiter(text: str, open_idx: int, open_ch: str, close_ch: str) -> int:
    """Return the index of the closing delimiter matching `text[open_idx] == open_ch`, or -1."""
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
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _find_matching_paren(text: str, open_idx: int) -> int:
    return _find_matching_delimiter(text, open_idx, "(", ")")


def _find_matching_brace(text: str, open_idx: int) -> int:
    return _find_matching_delimiter(text, open_idx, "{", "}")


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


def _try_literal_eval(raw: str) -> tuple[bool, Any]:
    try:
        return True, ast.literal_eval(raw.strip())
    except (SyntaxError, ValueError):
        return False, None


def _parse_string_literal(raw: str) -> str | None:
    ok, val = _try_literal_eval(raw)
    if ok and isinstance(val, str):
        return val
    return None


def _format_py_literal(val: Any) -> str:
    if isinstance(val, str):
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, dict):
        items = ", ".join(f"{json.dumps(str(k), ensure_ascii=False)}: {_format_py_literal(v)}" for k, v in val.items())
        return "{" + items + "}"
    if isinstance(val, list):
        return "[" + ", ".join(_format_py_literal(v) for v in val) + "]"
    return repr(val)


def _merge_ticker_strings(query: str, ticker: str) -> str:
    q = query.strip()
    t = ticker.strip()
    if not t:
        return q
    if not q:
        return t
    if re.search(rf"(?<![A-Za-z0-9_]){re.escape(t)}(?![A-Za-z0-9_])", q, re.IGNORECASE):
        return q
    return f"{t} {q}"


def _resolve_tool_name(spec: Mapping[str, Any], raw_operation: Any) -> tuple[str | None, str | None]:
    if raw_operation is None:
        return str(spec["default_tool"]), None
    if not isinstance(raw_operation, str):
        return None, f"non-string operation {raw_operation!r}"
    op = raw_operation.strip()
    if not op:
        return str(spec["default_tool"]), None
    aliases: Mapping[str, str] = spec.get("operation_aliases") or {}
    mapped = aliases.get(op, op)
    if mapped in spec["tools"]:
        return mapped, None
    return None, f"unsupported operation {raw_operation!r} for {spec['server']}"


def _normalize_dict_args_for_route(
    route: str,
    raw_args: Mapping[str, Any],
) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """Normalize a JSON/dict legacy bridge argument mapping to the target split connector signature.

    Returns ``(tool_name, normalized_args, error_reason)``.
    """
    spec = MIGRATED_ROUTE_SPECS[route]
    raw_op = raw_args.get("operation")
    if raw_op is None and "action" in raw_args:
        raw_op = raw_args.get("action")
    tool_name, op_err = _resolve_tool_name(spec, raw_op)
    if op_err or tool_name is None:
        return None, None, op_err or "invalid operation"

    top_allowed: frozenset[str] = spec["top_level_params"]
    nested_allowed: frozenset[str] = spec["nested_params"]
    renames: Mapping[str, str] = spec.get("top_level_renames") or {}
    ticker_mode = str(spec.get("ticker_mode") or "keep")

    out: dict[str, Any] = {}
    nested_additions: dict[str, Any] = {}
    existing_params: dict[str, Any] | None = None
    has_existing_params = False
    ticker_val: Any = None
    has_ticker = False

    for k, v in raw_args.items():
        if k in ("route", "operation", "action"):
            continue
        if k == "params":
            if v is None:
                continue
            if not isinstance(v, Mapping):
                return None, None, f"non-object params={v!r}"
            existing_params = dict(v)
            has_existing_params = True
            continue
        if k == "ticker":
            has_ticker = True
            ticker_val = v
            continue
        if k in renames:
            target_k = renames[k]
            if target_k in raw_args and raw_args.get(target_k) != v:
                return None, None, f"conflicting parameters {k!r} and {target_k!r}"
            if target_k in top_allowed:
                out[target_k] = v
                continue
        if k in top_allowed:
            out[k] = v
            continue
        if k in nested_allowed:
            nested_additions[k] = v
            continue
        return None, None, f"unsupported parameter {k!r} for {spec['server']}.{tool_name}"

    merged_params = dict(existing_params) if existing_params is not None else {}
    for nk, nv in nested_additions.items():
        if nk in merged_params and merged_params[nk] != nv:
            return None, None, f"conflicting nested parameter params.{nk!r}"
        merged_params[nk] = nv

    if has_ticker and ticker_val is not None and str(ticker_val).strip() != "":
        if not isinstance(ticker_val, str):
            return None, None, f"non-string ticker={ticker_val!r}"
        if ticker_mode == "keep":
            out["ticker"] = ticker_val
        elif ticker_mode == "keep_or_promote_to_query":
            if "query" in out and isinstance(out["query"], str) and out["query"].strip():
                out["ticker"] = ticker_val
            else:
                out["query"] = ticker_val
        elif ticker_mode == "merge_into_query_or_list_company":
            if tool_name == "list":
                if "company" in merged_params and merged_params["company"] != ticker_val:
                    return None, None, "conflicting ticker and params.company on company-wiki.list"
                merged_params["company"] = ticker_val
            elif tool_name in ("search", "topic"):
                if "query" in out:
                    if not isinstance(out["query"], str):
                        return None, None, "cannot merge ticker into non-string query"
                    out["query"] = _merge_ticker_strings(out["query"], ticker_val)
                else:
                    out["query"] = ticker_val
            else:
                return None, None, f"ticker is not valid for {spec['server']}.{tool_name}"
        elif ticker_mode == "merge_into_query":
            if tool_name == "search":
                if "query" in out:
                    if not isinstance(out["query"], str):
                        return None, None, "cannot merge ticker into non-string query"
                    out["query"] = _merge_ticker_strings(out["query"], ticker_val)
                else:
                    out["query"] = ticker_val
            else:
                return None, None, f"ticker is not valid for {spec['server']}.{tool_name}"

    if merged_params or has_existing_params:
        out["params"] = merged_params

    # Validate required parameters for target tool
    for req_key in spec["required_by_tool"].get(tool_name, ()):
        if req_key not in out or out[req_key] is None or str(out[req_key]).strip() == "":
            return None, None, f"missing required parameter {req_key!r} for {spec['server']}.{tool_name}"
    if route == "all" and tool_name == "search":
        has_q = bool(str(out.get("query") or "").strip())
        has_t = bool(str(out.get("ticker") or "").strip())
        if not has_q and not has_t:
            return None, None, "missing required query or ticker for dalton_research_all.search"
    if route == "company-wiki" and tool_name == "topic":
        has_q = bool(str(out.get("query") or "").strip())
        has_tag = bool(str((out.get("params") or {}).get("tag") or "").strip())
        if not has_q and not has_tag:
            return None, None, "missing required query or params.tag for dalton_company_wiki.topic"

    return tool_name, out, None


def _extract_dict_expr_items(raw_expr: str) -> tuple[bool, list[tuple[str, str]]]:
    """Parse a Python dict literal expression with string keys into `(key, value_src)` pairs.

    Returns `(False, [])` if `raw_expr` is not a plain dict literal with string keys
    (e.g. a variable name, function call, or `**unpack`).
    """
    try:
        node = ast.parse(raw_expr.strip(), mode="eval").body
    except SyntaxError:
        return False, []
    if not isinstance(node, ast.Dict):
        return False, []
    items: list[tuple[str, str]] = []
    for k_node, v_node in zip(node.keys, node.values):
        if k_node is None or not isinstance(k_node, ast.Constant) or not isinstance(k_node.value, str):
            return False, []
        v_src = ast.get_source_segment(raw_expr.strip(), v_node)
        if v_src is None:
            v_src = ast.unparse(v_node)
        items.append((k_node.value, v_src.strip()))
    return True, items


def _normalize_py_call_args_for_route(
    route: str,
    segments: list[str],
) -> tuple[str | None, list[str] | None, str | None]:
    """Normalize keyword arguments of a Python-style `research(...)` call to the target
    split connector's real signature.

    Returns ``(tool_name, rebuilt_segments, error_reason)``.
    """
    spec = MIGRATED_ROUTE_SPECS[route]
    top_allowed: frozenset[str] = spec["top_level_params"]
    nested_allowed: frozenset[str] = spec["nested_params"]
    renames: Mapping[str, str] = spec.get("top_level_renames") or {}
    ticker_mode = str(spec.get("ticker_mode") or "keep")

    kw_order: list[str] = []
    kw_raw: dict[str, str] = {}

    for seg in segments:
        stripped = seg.strip()
        if not stripped:
            continue
        if stripped.startswith("*"):
            return None, None, f"cannot safely rewrite unpacked argument {stripped!r}"
        kw_m = _KW_RE.match(seg)
        if not kw_m:
            return None, None, f"cannot safely rewrite positional argument {stripped!r}"
        key = kw_m.group(1)
        val_raw = kw_m.group(2).strip()
        if key in kw_raw:
            return None, None, f"duplicate keyword argument {key!r}"
        kw_order.append(key)
        kw_raw[key] = val_raw

    raw_op_val: Any = None
    if "operation" in kw_raw:
        op_lit = _parse_string_literal(kw_raw["operation"])
        if op_lit is None:
            return None, None, f"dynamic operation expression {kw_raw['operation']!r}"
        raw_op_val = op_lit
    elif "action" in kw_raw:
        act_lit = _parse_string_literal(kw_raw["action"])
        if act_lit is None:
            return None, None, f"dynamic action expression {kw_raw['action']!r}"
        raw_op_val = act_lit

    tool_name, op_err = _resolve_tool_name(spec, raw_op_val)
    if op_err or tool_name is None:
        return None, None, op_err or "invalid operation"

    out_order: list[str] = []
    out_raw: dict[str, str] = {}
    nested_additions: list[tuple[str, str]] = []
    existing_params_raw: str | None = kw_raw.get("params")
    ticker_raw: str | None = kw_raw.get("ticker")

    def _set_out(key: str, val_src: str) -> None:
        if key not in out_raw:
            out_order.append(key)
        out_raw[key] = val_src

    for key in kw_order:
        if key in ("route", "operation", "action", "params", "ticker"):
            continue
        val_src = kw_raw[key]
        if key in renames:
            target_k = renames[key]
            if target_k in kw_raw and kw_raw[target_k] != val_src:
                return None, None, f"conflicting parameters {key!r} and {target_k!r}"
            if target_k in top_allowed:
                _set_out(target_k, val_src)
                continue
        if key in top_allowed:
            _set_out(key, val_src)
            continue
        if key in nested_allowed:
            nested_additions.append((key, val_src))
            continue
        return None, None, f"unsupported parameter {key!r} for {spec['server']}.{tool_name}"

    if ticker_raw is not None:
        ok_t, t_lit = _try_literal_eval(ticker_raw)
        if ok_t and t_lit is None:
            pass
        elif ticker_mode == "keep":
            _set_out("ticker", ticker_raw)
        elif ticker_mode == "keep_or_promote_to_query":
            if "query" in out_raw:
                _set_out("ticker", ticker_raw)
            else:
                _set_out("query", ticker_raw)
        elif ticker_mode == "merge_into_query_or_list_company":
            if tool_name == "list":
                nested_additions.append(("company", ticker_raw))
            elif tool_name in ("search", "topic"):
                if "query" not in out_raw:
                    _set_out("query", ticker_raw)
                else:
                    q_lit = _parse_string_literal(out_raw["query"])
                    t_str = t_lit if (ok_t and isinstance(t_lit, str)) else None
                    if q_lit is None or t_str is None:
                        return (
                            None,
                            None,
                            "cannot statically merge ticker into non-literal query expression",
                        )
                    _set_out("query", _format_py_literal(_merge_ticker_strings(q_lit, t_str)))
            else:
                return None, None, f"ticker is not valid for {spec['server']}.{tool_name}"
        elif ticker_mode == "merge_into_query":
            if tool_name == "search":
                if "query" not in out_raw:
                    _set_out("query", ticker_raw)
                else:
                    q_lit = _parse_string_literal(out_raw["query"])
                    t_str = t_lit if (ok_t and isinstance(t_lit, str)) else None
                    if q_lit is None or t_str is None:
                        return (
                            None,
                            None,
                            "cannot statically merge ticker into non-literal query expression",
                        )
                    _set_out("query", _format_py_literal(_merge_ticker_strings(q_lit, t_str)))
            else:
                return None, None, f"ticker is not valid for {spec['server']}.{tool_name}"

    # Merge any promoted nested params into `params={...}`
    if nested_additions:
        if existing_params_raw is not None:
            ok_none, p_lit = _try_literal_eval(existing_params_raw)
            if ok_none and p_lit is None:
                base_items: list[tuple[str, str]] = []
            else:
                ok_dict, base_items = _extract_dict_expr_items(existing_params_raw)
                if not ok_dict:
                    return (
                        None,
                        None,
                        f"cannot merge top-level filters into non-literal params={existing_params_raw!r}",
                    )
        else:
            base_items = []
        base_map = {k: v for k, v in base_items}
        merged_items = list(base_items)
        for nk, nv_src in nested_additions:
            if nk in base_map:
                if base_map[nk] != nv_src:
                    return None, None, f"conflicting nested parameter params.{nk!r}"
                continue
            merged_items.append((nk, nv_src))
            base_map[nk] = nv_src
        params_expr = (
            "{"
            + ", ".join(f"{json.dumps(k, ensure_ascii=False)}: {v}" for k, v in merged_items)
            + "}"
        )
        _set_out("params", params_expr)
    elif existing_params_raw is not None:
        _set_out("params", existing_params_raw)

    # Validate required parameters for target tool
    for req_key in spec["required_by_tool"].get(tool_name, ()):
        if req_key not in out_raw:
            return None, None, f"missing required parameter {req_key!r} for {spec['server']}.{tool_name}"
        ok_req, req_val = _try_literal_eval(out_raw[req_key])
        if ok_req and (req_val is None or (isinstance(req_val, str) and not req_val.strip())):
            return None, None, f"empty required parameter {req_key!r} for {spec['server']}.{tool_name}"
    if route == "all" and tool_name == "search":
        if "query" not in out_raw and "ticker" not in out_raw:
            return None, None, "missing required query or ticker for dalton_research_all.search"
    if route == "company-wiki" and tool_name == "topic":
        has_q = "query" in out_raw
        has_tag = False
        if "params" in out_raw:
            ok_d, p_items = _extract_dict_expr_items(out_raw["params"])
            if ok_d:
                has_tag = any(k == "tag" for k, _ in p_items)
            else:
                has_tag = True  # dynamic params dict could supply tag
        if not has_q and not has_tag:
            return None, None, "missing required query or params.tag for dalton_company_wiki.topic"

    rebuilt_segments = [f"{k}={out_raw[k]}" for k in out_order]
    return tool_name, rebuilt_segments, None


def _rebuild_args(arg_blob: str, kept_segments: list[str], original_segments: list[str]) -> str:
    """Rejoin remaining call arguments, preserving single-line vs multi-line style."""
    cleaned = [seg.strip() for seg in kept_segments if seg.strip()]
    if not cleaned:
        return ""
    if "\n" not in arg_blob:
        return ", ".join(cleaned)
    first_indent = "    "
    for seg in original_segments:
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


def _is_researchdata_json_call(obj: Mapping[str, Any]) -> tuple[bool, Mapping[str, Any] | None]:
    """Identify whether a parsed JSON object is an explicit `researchdata` tool-call block.

    Plain JSON objects that merely contain a `"route"` key (e.g.
    `{"route": "all", "label": "general notices"}`) return ``(False, None)`` and
    are never modified.

    Supported explicit call-block shapes:
      1. `{"tool"|"name": "researchdata"|"researchdata.research"|..., "route": "...", ...}`
      2. `{"tool"|"name": "researchdata"|"researchdata.research"|..., "arguments": {"route": "...", ...}}`
      3. `{"server"|"mcp_server": "researchdata", "tool"|"name": "research", ...}` (flat or with `arguments`)
      4. JSON-RPC `{"method": "tools/call", "params": {"name": "researchdata.research"|"research", "arguments": {"route": ...}}}`
         when `name` identifies researchdata (or `server == "researchdata"`).
    """
    tool_field = obj.get("tool") if isinstance(obj.get("tool"), str) else None
    name_field = obj.get("name") if isinstance(obj.get("name"), str) else None
    server_field = (
        obj.get("server")
        if isinstance(obj.get("server"), str)
        else (obj.get("mcp_server") if isinstance(obj.get("mcp_server"), str) else None)
    )

    ident = (tool_field or name_field or "").strip()
    is_rd_ident = ident in _JSON_RESEARCHDATA_TOOL_NAMES or (
        server_field == "researchdata" and ident in ("research", "researchdata", "researchdata.research")
    )

    if is_rd_ident:
        if isinstance(obj.get("arguments"), Mapping):
            return True, obj["arguments"]
        if "route" in obj:
            arg_view = {
                k: v
                for k, v in obj.items()
                if k not in ("tool", "name", "server", "mcp_server")
            }
            return True, arg_view
        return False, None

    if obj.get("method") == "tools/call" and isinstance(obj.get("params"), Mapping):
        p = obj["params"]
        p_name = str(p.get("name") or "").strip()
        if (
            p_name in _JSON_RESEARCHDATA_TOOL_NAMES
            or (server_field == "researchdata" and p_name == "research")
        ) and isinstance(p.get("arguments"), Mapping):
            return True, p["arguments"]

    return False, None


def _rewrite_json_call_dict(
    obj: Mapping[str, Any],
    *,
    field_label: str,
    manual_review: list[dict[str, Any]],
) -> tuple[bool, dict[str, Any]]:
    """Rewrite a single parsed JSON call dict if it targets one of the 6 migrated routes.

    Returns ``(changed, new_dict)``. Unconvertible calls are left untouched and
    appended to ``manual_review``.
    """
    is_rd, call_args = _is_researchdata_json_call(obj)
    if not is_rd or call_args is None:
        return False, dict(obj)

    route = call_args.get("route")
    if not isinstance(route, str):
        manual_review.append(
            {
                "field": field_label,
                "route": repr(route),
                "reason": "dynamic or non-string route in researchdata JSON call block",
                "snippet": json.dumps(obj, ensure_ascii=False)[:200],
            }
        )
        return False, dict(obj)

    if route not in MIGRATED_ROUTE_SPECS:
        return False, dict(obj)

    spec = MIGRATED_ROUTE_SPECS[route]
    tool_name, norm_args, err = _normalize_dict_args_for_route(route, call_args)
    if err or tool_name is None or norm_args is None:
        manual_review.append(
            {
                "field": field_label,
                "route": route,
                "reason": err or "unable to map parameters to split connector signature",
                "snippet": json.dumps(obj, ensure_ascii=False)[:200],
            }
        )
        return False, dict(obj)

    rewritten: dict[str, Any] = {
        "server": spec["server"],
        "tool": tool_name,
        "arguments": norm_args,
    }
    return True, rewritten


def _rewrite_json_blocks_in_text(
    text: str,
    *,
    field_label: str,
    manual_review: list[dict[str, Any]],
) -> str:
    """Scan balanced `{...}` JSON blocks in free text and rewrite explicit researchdata calls."""
    if "{" not in text or "route" not in text:
        return text

    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        open_idx = text.find("{", pos)
        if open_idx < 0:
            out.append(text[pos:])
            break
        close_idx = _find_matching_brace(text, open_idx)
        if close_idx < 0:
            out.append(text[pos : open_idx + 1])
            pos = open_idx + 1
            continue

        snippet = text[open_idx : close_idx + 1]
        if '"route"' in snippet and (
            '"tool"' in snippet or '"name"' in snippet or '"method"' in snippet
        ):
            try:
                parsed = json.loads(snippet)
            except (json.JSONDecodeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                changed, rewritten = _rewrite_json_call_dict(
                    parsed,
                    field_label=field_label,
                    manual_review=manual_review,
                )
                if changed:
                    out.append(text[pos:open_idx])
                    out.append(json.dumps(rewritten, ensure_ascii=False))
                    pos = close_idx + 1
                    continue
                is_rd, _ = _is_researchdata_json_call(parsed)
                if is_rd:
                    # Already checked (either unmigrated or recorded for manual review); advance past block.
                    out.append(text[pos : close_idx + 1])
                    pos = close_idx + 1
                    continue

        # Not a top-level researchdata JSON call; emit up to `{` and continue scanning inside
        # so nested JSON call blocks inside larger containers are still found.
        out.append(text[pos : open_idx + 1])
        pos = open_idx + 1

    return "".join(out)


def rewrite_research_calls_with_report(
    text: str,
    *,
    field_label: str = "instruction",
) -> tuple[str, list[dict[str, Any]]]:
    """Rewrite legacy `researchdata.research(...)` / `research(route=...)` calls and explicit
    researchdata JSON call blocks for the 6 migrated Batch 3b routes.

    Returns ``(rewritten_text, manual_review_items)``.
    Unconvertible calls are left untouched and returned in ``manual_review_items``.
    Strictly idempotent and leaves all unmigrated routes and plain JSON untouched.
    """
    manual_review: list[dict[str, Any]] = []
    if not text:
        return text, manual_review

    out: list[str] = []
    pos = 0
    n = len(text)

    while pos < n:
        match = _CALL_HEAD_RE.search(text, pos)
        if match is None:
            out.append(text[pos:])
            break
        call_start = match.start()
        is_explicit_rd_prefix = bool(match.group(1))
        open_paren = match.end() - 1
        close_paren = _find_matching_paren(text, open_paren)
        if close_paren < 0:
            out.append(text[pos : match.end()])
            pos = match.end()
            continue

        call_snippet = text[call_start : close_paren + 1]
        arg_blob = text[open_paren + 1 : close_paren]
        segments = _split_top_level_args(arg_blob)

        route_raw: str | None = None
        for seg in segments:
            kw_m = _KW_RE.match(seg)
            if kw_m and kw_m.group(1) == "route":
                route_raw = kw_m.group(2).strip()
                break

        if route_raw is None:
            # No `route=` kwarg: if explicitly prefixed `researchdata.research(...)` with
            # positional/unpacked args, flag for manual review; otherwise leave untouched.
            if is_explicit_rd_prefix and any(s.strip() for s in segments):
                manual_review.append(
                    {
                        "field": field_label,
                        "route": "<unknown>",
                        "reason": "researchdata.research call without literal route= keyword",
                        "snippet": call_snippet[:200],
                    }
                )
            out.append(text[pos : open_paren + 1])
            pos = open_paren + 1
            continue

        route_val = _parse_string_literal(route_raw)
        if route_val is None:
            if is_explicit_rd_prefix:
                manual_review.append(
                    {
                        "field": field_label,
                        "route": route_raw,
                        "reason": f"dynamic route expression route={route_raw}",
                        "snippet": call_snippet[:200],
                    }
                )
            out.append(text[pos : open_paren + 1])
            pos = open_paren + 1
            continue

        spec = MIGRATED_ROUTE_SPECS.get(route_val)
        if spec is None:
            # Unmigrated route (alphaengine, transcript, tmeet, gcal, etc.): leave untouched.
            out.append(text[pos : open_paren + 1])
            pos = open_paren + 1
            continue

        tool_name, norm_segments, err = _normalize_py_call_args_for_route(route_val, segments)
        if err or tool_name is None or norm_segments is None:
            manual_review.append(
                {
                    "field": field_label,
                    "route": route_val,
                    "reason": err or "unable to map parameters to split connector signature",
                    "snippet": call_snippet[:200],
                }
            )
            out.append(text[pos : open_paren + 1])
            pos = open_paren + 1
            continue

        rebuilt_args = _rebuild_args(arg_blob, norm_segments, segments)
        replacement = f"{spec['server']}.{tool_name}({rebuilt_args})"
        out.append(text[pos:call_start])
        out.append(replacement)
        pos = close_paren + 1

    stage1 = "".join(out)
    stage2 = _rewrite_json_blocks_in_text(
        stage1,
        field_label=field_label,
        manual_review=manual_review,
    )
    return stage2, manual_review


def rewrite_research_calls(text: str) -> str:
    """Rewrite legacy calls for the 6 migrated Batch 3b routes (string convenience wrapper)."""
    rewritten, _manual = rewrite_research_calls_with_report(text, field_label="instruction")
    return rewritten


def rewrite_additional_context_with_report(
    value: Any,
    *,
    path: str = "additional_context",
) -> tuple[Any, list[dict[str, Any]]]:
    """Recursively rewrite string leaves and explicit researchdata JSON call objects inside
    an automation's `additional_context` JSONB value."""
    manual_review: list[dict[str, Any]] = []
    if value is None:
        return None, manual_review
    if isinstance(value, str):
        return rewrite_research_calls_with_report(value, field_label=path)
    if isinstance(value, list):
        new_list: list[Any] = []
        for idx, item in enumerate(value):
            rewritten_item, item_manual = rewrite_additional_context_with_report(
                item, path=f"{path}[{idx}]"
            )
            new_list.append(rewritten_item)
            manual_review.extend(item_manual)
        return new_list, manual_review
    if isinstance(value, dict):
        is_rd, _ = _is_researchdata_json_call(value)
        if is_rd:
            changed, rewritten_dict = _rewrite_json_call_dict(
                value,
                field_label=path,
                manual_review=manual_review,
            )
            if changed:
                return rewritten_dict, manual_review
            return dict(value), manual_review
        new_dict: dict[str, Any] = {}
        for k, v in value.items():
            rewritten_v, child_manual = rewrite_additional_context_with_report(
                v, path=f"{path}.{k}"
            )
            new_dict[k] = rewritten_v
            manual_review.extend(child_manual)
        return new_dict, manual_review
    return value, manual_review


def rewrite_additional_context(value: Any) -> Any:
    """Recursively rewrite `additional_context` JSONB values (convenience wrapper)."""
    rewritten, _manual = rewrite_additional_context_with_report(value)
    return rewritten


def compute_row_migration_with_manual(
    row: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Return ``(diff_or_none, manual_review_items)`` for an enabled automation row."""
    manual_items: list[dict[str, Any]] = []
    before_instruction = row.get("instruction")
    if isinstance(before_instruction, str):
        after_instruction, instr_manual = rewrite_research_calls_with_report(
            before_instruction, field_label="instruction"
        )
        manual_items.extend(instr_manual)
    else:
        after_instruction = before_instruction

    before_ctx = row.get("additional_context")
    after_ctx, ctx_manual = rewrite_additional_context_with_report(
        before_ctx, path="additional_context"
    )
    manual_items.extend(ctx_manual)

    instruction_changed = after_instruction != before_instruction
    ctx_changed = after_ctx != before_ctx
    if not instruction_changed and not ctx_changed:
        return None, manual_items

    diff = {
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
        "manual_review": manual_items,
    }
    return diff, manual_items


def compute_row_migration(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return a diff record for an enabled automation row, or None if unchanged."""
    diff, _manual = compute_row_migration_with_manual(row)
    return diff


def format_diff_report(plan: Mapping[str, Any]) -> str:
    """Render human-readable old -> new comparison and manual-review callouts for dry-run review."""
    items = list(plan.get("diffs") or ())
    manual_rows = list(plan.get("manual_review") or ())
    lines: list[str] = [
        f"Scanned enabled automations: {plan.get('scanned_count', 0)}",
        f"To migrate: {plan.get('expected_count', len(items))}",
        f"Already migrated / unchanged (skipped): {plan.get('skipped_count', 0)}",
        f"需人工 (manual review): {plan.get('manual_review_count', len(manual_rows))}",
    ]
    if not items and not manual_rows:
        lines.append("No enabled automations require migration.")
        return "\n".join(lines)

    for idx, item in enumerate(items, start=1):
        lines.append("")
        lines.append(
            f"[{idx}] automation_id={item['automation_id']} "
            f"name={item['name']!r} user_id={item['user_id']} "
            f"status={item.get('status', '')} config_version={item['config_version']}"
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

    if manual_rows:
        lines.append("")
        lines.append("=== 需人工检查 (Manual Review Required — left untouched) ===")
        for idx, mrow in enumerate(manual_rows, start=1):
            lines.append(
                f"[需人工 {idx}] automation_id={mrow['automation_id']} "
                f"name={mrow.get('name', '')!r} user_id={mrow.get('user_id', '')}"
            )
            for entry in mrow.get("items") or ():
                lines.append(
                    f"  - field={entry.get('field')} route={entry.get('route')} "
                    f"reason={entry.get('reason')}: {entry.get('snippet')}"
                )
    return "\n".join(lines)


async def _lock_and_fetch_pref_rows(
    conn: Any, user_ids: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """Lock `user_preferences` in deterministic sorted `user_id` order BEFORE locking `automations`."""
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
    manual_rows: list[dict[str, Any]] = []

    async with get_db_connection(conn) as db_conn:
        async with db_conn.transaction():
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SET TRANSACTION READ ONLY")
                await cur.execute(
                    f"""
                    SELECT {_ROW_SELECT_COLUMNS}
                    FROM automations
                    WHERE deleted_at IS NULL
                      AND status IN ('active', 'executing')
                    ORDER BY automation_id
                    """
                )
                rows = [dict(r) for r in (await cur.fetchall() or ())]

    for row in rows:
        diff, manual_items = compute_row_migration_with_manual(row)
        if manual_items:
            manual_rows.append(
                {
                    "automation_id": str(row["automation_id"]),
                    "name": str(row.get("name") or ""),
                    "user_id": str(row.get("user_id") or ""),
                    "status": str(row.get("status") or ""),
                    "items": manual_items,
                }
            )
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
        "manual_review_count": len(manual_rows),
        "diffs": diffs,
        "manual_review": manual_rows,
        "skipped_automation_ids": skipped_ids,
    }
    if out_path is not None:
        _write_secure_json(out_path, plan)
    return plan


def _row_matches_values(
    locked: Mapping[str, Any],
    instruction_val: Any,
    additional_context_val: Any,
) -> bool:
    return (
        locked.get("instruction") == instruction_val
        and locked.get("additional_context") == additional_context_val
    )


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

    - Reserves the 0600 archive file exclusively via `O_CREAT | O_EXCL` so two
      concurrent executions can never share or overwrite an archive.
    - Acquires locks in the same order as normal edits: `user_preferences` first,
      then `automations` in `automation_id` order.
    - When `--plan` is provided, executes ONLY the reviewed diff from the plan:
      rows whose current values differ from the preview's `before_*` /
      `config_version` (or that were paused/deleted) are skipped and reported
      without re-generating a new diff.
    - Archives all pre-change original values BEFORE any `UPDATE`.
    - Advances `config_version`, `active_version`, `updated_by`, and `audit_history`
      via `prepare_update_history_columns`.
    - Asserts `cur.rowcount == 1` per row and total affected rows == actual
      executed update count, rolling back the entire transaction on mismatch.
    """
    explicit_plan: dict[str, Any] | None = None
    if plan_data is not None:
        explicit_plan = dict(plan_data)
    elif plan_path is not None:
        if not plan_path.exists():
            raise OpsRefusalError(f"Plan file not found: {plan_path}")
        explicit_plan = json.loads(plan_path.read_text(encoding="utf-8"))

    planned_diffs: list[dict[str, Any]] = []
    target_ids: list[str] = []
    if explicit_plan is not None:
        planned_diffs = [dict(d) for d in (explicit_plan.get("diffs") or ())]
        expected_plan_count = int(explicit_plan.get("expected_count", len(planned_diffs)))
        if expected_plan_count != len(planned_diffs):
            raise OpsRefusalError(
                f"Plan expected_count={expected_plan_count} != len(diffs)={len(planned_diffs)}"
            )
        target_ids = sorted({str(d["automation_id"]) for d in planned_diffs})
        if len(target_ids) != len(planned_diffs):
            raise OpsRefusalError("Plan contains duplicate automation_id entries")

    eff_batch_id = batch_id or generate_batch_id()
    archive_path = archive_file or archive_path_for_batch(eff_batch_id, archive_dir)
    _reserve_exclusive_archive(archive_path, batch_id=eff_batch_id)

    now_iso = datetime.now(UTC).isoformat()
    archive_rows: list[dict[str, Any]] = []
    skipped_already_migrated: list[str] = []
    skipped_drifted: list[dict[str, Any]] = []
    manual_rows: list[dict[str, Any]] = []
    updated_count = 0
    pre_archive_written = False

    try:
        async with get_db_connection(conn) as db_conn:
            async with db_conn.transaction():
                # 1. Discover candidate owner user_ids WITHOUT locking `automations` first,
                #    then lock `user_preferences` in sorted `user_id` order — matching normal
                #    edit lock order (`user_preferences` -> `automations`) to prevent deadlocks.
                candidate_user_ids: set[str] = set()
                if explicit_plan is not None:
                    for d in planned_diffs:
                        uid = str(d.get("user_id") or "").strip()
                        if uid:
                            candidate_user_ids.add(uid)
                    if target_ids:
                        async with db_conn.cursor(row_factory=dict_row) as cur:
                            await cur.execute(
                                """
                                SELECT DISTINCT user_id
                                FROM automations
                                WHERE automation_id = ANY(%s::uuid[])
                                  AND deleted_at IS NULL
                                  AND status IN ('active', 'executing')
                                ORDER BY user_id
                                """,
                                (target_ids,),
                            )
                            for r in await cur.fetchall() or ():
                                uid = str(r.get("user_id") or "").strip()
                                if uid:
                                    candidate_user_ids.add(uid)
                else:
                    async with db_conn.cursor(row_factory=dict_row) as cur:
                        await cur.execute(
                            """
                            SELECT DISTINCT user_id
                            FROM automations
                            WHERE deleted_at IS NULL
                              AND status IN ('active', 'executing')
                            ORDER BY user_id
                            """
                        )
                        for r in await cur.fetchall() or ():
                            uid = str(r.get("user_id") or "").strip()
                            if uid:
                                candidate_user_ids.add(uid)

                pref_rows = await _lock_and_fetch_pref_rows(db_conn, sorted(candidate_user_ids))

                # 2. Now lock the target `automations` rows in deterministic `automation_id` order.
                async with db_conn.cursor(row_factory=dict_row) as cur:
                    if explicit_plan is not None:
                        if target_ids:
                            await cur.execute(
                                f"""
                                SELECT {_ROW_SELECT_COLUMNS}
                                FROM automations
                                WHERE automation_id = ANY(%s::uuid[])
                                  AND deleted_at IS NULL
                                  AND status IN ('active', 'executing')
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
                              AND status IN ('active', 'executing')
                            ORDER BY automation_id
                            FOR UPDATE
                            """
                        )
                        locked_rows = [dict(r) for r in (await cur.fetchall() or ())]

                # Guard against a concurrent insert/owner-change introducing an owner whose
                # `user_preferences` was not locked before `automations`.
                locked_non_system_uids = {
                    str(r.get("user_id") or "").strip()
                    for r in locked_rows
                    if str(r.get("user_id") or "").strip()
                    and not is_company_system_user(str(r.get("user_id") or "").strip())
                }
                unlocked_uids = sorted(locked_non_system_uids - set(pref_rows.keys()))
                if unlocked_uids:
                    raise OpsRefusalError(
                        "Concurrent automation owner appeared after user_preferences lock "
                        f"({', '.join(unlocked_uids)}); retry --apply to preserve lock ordering"
                    )

                pending_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
                if explicit_plan is not None:
                    locked_by_id = {str(r["automation_id"]): r for r in locked_rows}
                    for planned in sorted(planned_diffs, key=lambda d: str(d["automation_id"])):
                        aid = str(planned["automation_id"])
                        locked = locked_by_id.get(aid)
                        if locked is None:
                            skipped_drifted.append(
                                {
                                    "automation_id": aid,
                                    "name": str(planned.get("name") or ""),
                                    "reason": "missing_or_inactive",
                                }
                            )
                            continue
                        after_instr = planned.get("after_instruction")
                        after_ctx = planned.get("after_additional_context")
                        before_instr = planned.get("before_instruction")
                        before_ctx = planned.get("before_additional_context")
                        planned_cv = (
                            int(planned["config_version"])
                            if planned.get("config_version") is not None
                            else None
                        )
                        current_cv = int(locked.get("config_version") or 1)

                        if _row_matches_values(locked, after_instr, after_ctx):
                            skipped_already_migrated.append(aid)
                            continue

                        values_match_before = _row_matches_values(locked, before_instr, before_ctx)
                        cv_matches_before = planned_cv is None or current_cv == planned_cv
                        if not values_match_before or not cv_matches_before:
                            skipped_drifted.append(
                                {
                                    "automation_id": aid,
                                    "name": str(locked.get("name") or planned.get("name") or ""),
                                    "reason": (
                                        "content_changed_since_preview"
                                        if not values_match_before
                                        else "config_version_changed_since_preview"
                                    ),
                                    "planned_config_version": planned_cv,
                                    "current_config_version": current_cv,
                                }
                            )
                            continue

                        reviewed_diff = {
                            "automation_id": aid,
                            "name": str(locked.get("name") or ""),
                            "user_id": str(locked.get("user_id") or ""),
                            "status": str(locked.get("status") or ""),
                            "config_version": current_cv,
                            "instruction_changed": after_instr != before_instr,
                            "additional_context_changed": after_ctx != before_ctx,
                            "before_instruction": before_instr,
                            "after_instruction": after_instr,
                            "before_additional_context": before_ctx,
                            "after_additional_context": after_ctx,
                        }
                        if not reviewed_diff["instruction_changed"] and not reviewed_diff["additional_context_changed"]:
                            skipped_already_migrated.append(aid)
                            continue
                        pending_pairs.append((locked, reviewed_diff))
                else:
                    for locked in locked_rows:
                        diff, manual_items = compute_row_migration_with_manual(locked)
                        if manual_items:
                            manual_rows.append(
                                {
                                    "automation_id": str(locked["automation_id"]),
                                    "name": str(locked.get("name") or ""),
                                    "user_id": str(locked.get("user_id") or ""),
                                    "items": manual_items,
                                }
                            )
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
                        "skipped_drifted": skipped_drifted,
                        "manual_review": manual_rows,
                        "rows": [],
                    }
                    _write_secure_json(archive_path, archive_payload)
                    pre_archive_written = True
                    return {
                        "batch_id": eff_batch_id,
                        "archive_path": str(archive_path),
                        "expected_count": 0,
                        "updated_count": 0,
                        "skipped_count": len(skipped_already_migrated),
                        "skipped_already_migrated": skipped_already_migrated,
                        "skipped_drifted_count": len(skipped_drifted),
                        "skipped_drifted": skipped_drifted,
                        "manual_review_count": len(manual_rows),
                        "manual_review": manual_rows,
                    }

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
                    "skipped_drifted": skipped_drifted,
                    "manual_review": manual_rows,
                    "rows": archive_rows,
                }
                _write_secure_json(archive_path, pre_archive)
                pre_archive_written = True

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
                              AND status IN ('active', 'executing')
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
    except BaseException:
        # Remove only our own empty reservation placeholder; once pre-change values
        # have been archived, preserve the archive file unconditionally.
        if not pre_archive_written:
            try:
                archive_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise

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
        "skipped_already_migrated": skipped_already_migrated,
        "skipped_drifted_count": len(skipped_drifted),
        "skipped_drifted": skipped_drifted,
        "manual_review_count": len(manual_rows),
        "manual_review": manual_rows,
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
        help="Optional dry-run plan JSON to scope --apply (only reviewed diffs are executed).",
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
    pool = get_or_create_pool()
    await pool.open()
    try:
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
    finally:
        await pool.close()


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
