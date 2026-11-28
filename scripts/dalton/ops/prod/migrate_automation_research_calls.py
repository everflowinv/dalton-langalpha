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
import builtins
import difflib
import json
import os
import re
import stat
import sys
import tempfile
import textwrap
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

# Match call heads in prose / string-literal inspection (never used to blindly rewrite):
#   - `tools.researchdata.research(`
#   - `researchdata.research(`
#   - standalone `research(` (not preceded by `.`, alphanumeric, or `_`)
_CALL_HEAD_RE = re.compile(
    r"(?<![A-Za-z0-9_.])((?:tools\.)?researchdata\.)?research\s*\("
)
_KW_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$", re.DOTALL)

# Fenced code blocks in Markdown instructions (```python ... ```, ```py ... ```, or untagged ``` ... ```)
_FENCED_CODE_BLOCK_RE = re.compile(
    r"(?P<open>^[ \t]*(?P<fence>`{3,}|~{3,})[ \t]*(?P<lang>[^\n]*)\n)"
    r"(?P<body>.*?)"
    r"(?P<close>^[ \t]*(?P=fence)[ \t]*(?:\n|$))",
    re.MULTILINE | re.DOTALL,
)

# Explicit image-search / image-read instruction patterns that must be flagged for manual review.
_IMAGE_PROSE_HINT_RE = re.compile(
    r"(?:"
    r"""\bmedia\s*[:=]\s*["']?(?:images?|all)\b"""
    r"""|\b(?:document|doc_id)\s*[:=]\s*["']?image:"""
    r"""|\bimage:[A-Za-z0-9_<>.-]+"""
    r"""|搜图片|搜索图片|只搜图|图片检索|检索图片|搜图文|搜图(?!标)|读取图片\s*(?:ID|id)?"""
    r"""|\bsearch\s+images?\b|\bimage\s+search\b"""
    r")",
    re.IGNORECASE,
)

_BUILTIN_NAMES: frozenset[str] = frozenset(dir(builtins))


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


def _is_image_media_value(val: Any) -> bool:
    """Return True if a `media` parameter value requests image retrieval (anything other than plain text / None)."""
    if val is None:
        return False
    if isinstance(val, str):
        return val.strip().lower() != "text"
    return True


def _is_image_media_expr(raw_expr: str) -> bool:
    """Return True if a Python expression for `media` requests images or is non-literal."""
    ok, val = _try_literal_eval(raw_expr)
    if not ok:
        return True
    return _is_image_media_value(val)


def _is_image_doc_value(val: Any) -> bool:
    """Return True if a document id targets an image (`image:...`)."""
    return isinstance(val, str) and val.strip().lower().startswith("image:")


def _is_image_doc_expr(raw_expr: str) -> bool:
    """Return True if a Python expression for `document`/`doc_id` targets an `image:...` id."""
    ok, val = _try_literal_eval(raw_expr)
    if ok:
        return _is_image_doc_value(val)
    if "image:" in raw_expr.lower():
        return True
    try:
        node = ast.parse(raw_expr.strip(), mode="eval").body
    except SyntaxError:
        return False
    if isinstance(node, ast.JoinedStr) and node.values:
        first = node.values[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value.strip().lower().startswith("image:")
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        if isinstance(node.left, ast.Constant) and isinstance(node.left.value, str):
            return node.left.value.strip().lower().startswith("image:")
    return False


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
        if k == "media" and _is_image_media_value(v):
            return None, None, f"图片检索参数 media={v!r} 不支持自动迁移到新连接器，需人工处理"
        if k in ("document", "doc_id") and _is_image_doc_value(v):
            return None, None, f"图片文档读取 {k}={v!r} 不支持自动迁移到新连接器，需人工处理"
        if k == "params":
            if v is None:
                continue
            if not isinstance(v, Mapping):
                return None, None, f"non-object params={v!r}"
            if "media" in v and _is_image_media_value(v.get("media")):
                return (
                    None,
                    None,
                    f"图片检索参数 params.media={v.get('media')!r} 不支持自动迁移到新连接器，需人工处理",
                )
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
        if key == "media" and _is_image_media_expr(val_src):
            return None, None, f"图片检索参数 media={val_src} 不支持自动迁移到新连接器，需人工处理"
        if key in ("document", "doc_id") and _is_image_doc_expr(val_src):
            return None, None, f"图片文档读取 {key}={val_src} 不支持自动迁移到新连接器，需人工处理"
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

    if existing_params_raw is not None:
        ok_p_none, p_lit_check = _try_literal_eval(existing_params_raw)
        if not (ok_p_none and p_lit_check is None):
            ok_p_dict, p_items_check = _extract_dict_expr_items(existing_params_raw)
            if ok_p_dict:
                for pk, pv_src in p_items_check:
                    if pk == "media" and _is_image_media_expr(pv_src):
                        return (
                            None,
                            None,
                            f"图片检索参数 params.media={pv_src} 不支持自动迁移到新连接器，需人工处理",
                        )
            elif "media" in existing_params_raw.lower():
                return (
                    None,
                    None,
                    f"动态 params={existing_params_raw} 疑似包含图片检索参数 media，需人工处理",
                )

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


def _is_jsonrpc_request(obj: Mapping[str, Any]) -> bool:
    """Return True if *obj* looks like a JSON-RPC request envelope (`jsonrpc`/`method`/`id`/`params`)."""
    if "jsonrpc" in obj:
        return True
    if "method" in obj and ("params" in obj or "id" in obj):
        return True
    return False


def _extract_jsonrpc_research_target(obj: Mapping[str, Any]) -> tuple[bool, Any]:
    """Check whether a JSON-RPC request body targets `researchdata` / `research`."""
    method = obj.get("method")
    params = obj.get("params")
    server_field = (
        obj.get("server")
        if isinstance(obj.get("server"), str)
        else (obj.get("mcp_server") if isinstance(obj.get("mcp_server"), str) else None)
    )
    if method == "tools/call" and isinstance(params, Mapping):
        p_name = str(params.get("name") or "").strip()
        args = params.get("arguments")
        if isinstance(args, Mapping) and (
            p_name in _JSON_RESEARCHDATA_TOOL_NAMES
            or p_name == "research"
            or server_field == "researchdata"
        ):
            return True, args
    # Also detect non-standard JSON-RPC shapes carrying a researchdata route
    if isinstance(params, Mapping) and "route" in params and (
        server_field == "researchdata"
        or str(params.get("tool") or params.get("name") or "").strip()
        in (_JSON_RESEARCHDATA_TOOL_NAMES | {"research"})
    ):
        return True, params
    return False, None


def _is_researchdata_json_call(obj: Mapping[str, Any]) -> tuple[bool, Mapping[str, Any] | None]:
    """Identify whether a parsed JSON object is an explicit non-JSON-RPC `researchdata` tool-call block.

    Plain JSON objects that merely contain a `"route"` key (e.g.
    `{"route": "all", "label": "general notices"}`) return ``(False, None)`` and
    are never modified.

    JSON-RPC envelopes (`jsonrpc`/`method`/`id`/`params`) are handled separately
    and are NEVER auto-rewritten (they are flagged for manual review when they
    target a migrated route).

    Supported explicit call-block shapes:
      1. `{"tool"|"name": "researchdata"|"researchdata.research"|..., "route": "...", ...}`
      2. `{"tool"|"name": "researchdata"|"researchdata.research"|..., "arguments": {"route": "...", ...}}`
      3. `{"server"|"mcp_server": "researchdata", "tool"|"name": "research", ...}` (flat or with `arguments`)
    """
    if _is_jsonrpc_request(obj):
        return False, None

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

    return False, None


def _rewrite_json_call_dict(
    obj: Mapping[str, Any],
    *,
    field_label: str,
    manual_review: list[dict[str, Any]],
) -> tuple[bool, dict[str, Any]]:
    """Rewrite a single parsed JSON call dict if it targets one of the 6 migrated routes.

    Returns ``(changed, new_dict)``. JSON-RPC envelopes and unconvertible calls
    are left untouched and appended to ``manual_review``.
    """
    if _is_jsonrpc_request(obj):
        is_rpc_rd, rpc_args = _extract_jsonrpc_research_target(obj)
        if is_rpc_rd and isinstance(rpc_args, Mapping):
            route = rpc_args.get("route")
            if not isinstance(route, str) or route in MIGRATED_ROUTE_SPECS:
                manual_review.append(
                    {
                        "field": field_label,
                        "route": route if isinstance(route, str) else repr(route),
                        "reason": "识别到 JSON-RPC 请求体（含 jsonrpc/method/id/params），不自动改写，需人工确认端点与载荷",
                        "snippet": json.dumps(obj, ensure_ascii=False)[:200],
                    }
                )
        return False, dict(obj)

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
    """Scan balanced `{...}` JSON blocks in free text and rewrite explicit non-JSON-RPC researchdata calls.

    JSON-RPC envelopes (`jsonrpc`/`method`/`id`/`params`) are never rewritten and are recorded
    for manual review when targeting any of the 6 migrated routes.
    """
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
            '"tool"' in snippet
            or '"name"' in snippet
            or '"method"' in snippet
            or '"jsonrpc"' in snippet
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
                if _is_jsonrpc_request(parsed):
                    # JSON-RPC envelope inspected (flagged if migrated); advance past entire block.
                    out.append(text[pos : close_idx + 1])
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


def _line_char_starts(code: str) -> tuple[list[int], list[str]]:
    """Precompute character start offsets and raw line strings (1-indexed via `lineno - 1`)."""
    lines = code.splitlines(keepends=True)
    starts: list[int] = []
    offset = 0
    for ln in lines:
        starts.append(offset)
        offset += len(ln)
    return starts, lines


def _pos_to_char_index(
    starts: list[int],
    lines: list[str],
    lineno: int,
    col_byte_offset: int,
) -> int:
    """Convert a Python AST `(lineno, col_offset)` (UTF-8 byte offset) to character index."""
    idx = lineno - 1
    if idx < 0:
        return 0
    if idx >= len(lines):
        return starts[-1] + len(lines[-1]) if lines else 0
    line_bytes = lines[idx].encode("utf-8")
    char_col = len(line_bytes[:col_byte_offset].decode("utf-8", errors="ignore"))
    return starts[idx] + char_col


def _extract_target_names(target: ast.AST) -> list[str]:
    names: list[str] = []
    if isinstance(target, ast.Name):
        names.append(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            names.extend(_extract_target_names(elt))
    elif isinstance(target, ast.Starred):
        names.extend(_extract_target_names(target.value))
    return names


def _collect_imported_names_in_tree(tree: ast.AST) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".", 1)[0]
                imported.add(local)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                imported.add(local)
    return imported


def _find_unbound_names(tree: ast.Module) -> set[str]:
    """Return any loaded `ast.Name` in *tree* that is not bound by imports, defs, assignments,
    parameters, comprehension/loop targets, or Python builtins."""
    unbound: set[str] = set()

    def _collect_local_defs(stmts: Sequence[ast.stmt]) -> set[str]:
        defined: set[str] = set()

        def _walk_stmt_defs(s: ast.AST) -> None:
            if isinstance(s, ast.Import):
                for alias in s.names:
                    defined.add(alias.asname or alias.name.split(".", 1)[0])
            elif isinstance(s, ast.ImportFrom):
                for alias in s.names:
                    if alias.name != "*":
                        defined.add(alias.asname or alias.name)
            elif isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                defined.add(s.name)
            elif isinstance(s, ast.Assign):
                for t in s.targets:
                    defined.update(_extract_target_names(t))
            elif isinstance(s, ast.AnnAssign):
                defined.update(_extract_target_names(s.target))
            elif isinstance(s, ast.AugAssign):
                defined.update(_extract_target_names(s.target))
            elif isinstance(s, (ast.For, ast.AsyncFor)):
                defined.update(_extract_target_names(s.target))
                for child in s.body + s.orelse:
                    _walk_stmt_defs(child)
            elif isinstance(s, (ast.With, ast.AsyncWith)):
                for item in s.items:
                    if item.optional_vars is not None:
                        defined.update(_extract_target_names(item.optional_vars))
                for child in s.body:
                    _walk_stmt_defs(child)
            elif isinstance(s, ast.If):
                for child in s.body + s.orelse:
                    _walk_stmt_defs(child)
            elif isinstance(s, ast.While):
                for child in s.body + s.orelse:
                    _walk_stmt_defs(child)
            elif isinstance(s, ast.Try):
                for child in s.body + s.orelse + s.finalbody:
                    _walk_stmt_defs(child)
                for h in s.handlers:
                    if h.name:
                        defined.add(h.name)
                    for child in h.body:
                        _walk_stmt_defs(child)
            elif hasattr(ast, "TryStar") and isinstance(s, ast.TryStar):
                for child in s.body + s.orelse + s.finalbody:
                    _walk_stmt_defs(child)
                for h in s.handlers:
                    if h.name:
                        defined.add(h.name)
                    for child in h.body:
                        _walk_stmt_defs(child)

        for st in stmts:
            _walk_stmt_defs(st)
        return defined

    def _arg_names(args: ast.arguments) -> set[str]:
        out: set[str] = set()
        for a in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs):
            out.add(a.arg)
        if args.vararg:
            out.add(args.vararg.arg)
        if args.kwarg:
            out.add(args.kwarg.arg)
        return out

    def _visit(node: ast.AST, scopes: list[set[str]]) -> None:
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                if node.id not in _BUILTIN_NAMES and not any(node.id in sc for sc in scopes):
                    unbound.add(node.id)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                _visit(dec, scopes)
            for d in node.args.defaults + [x for x in node.args.kw_defaults if x is not None]:
                _visit(d, scopes)
            fn_scope = _arg_names(node.args) | _collect_local_defs(node.body)
            for st in node.body:
                _visit(st, [*scopes, fn_scope])
            return
        if isinstance(node, ast.Lambda):
            for d in node.args.defaults + [x for x in node.args.kw_defaults if x is not None]:
                _visit(d, scopes)
            _visit(node.body, [*scopes, _arg_names(node.args)])
            return
        if isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                _visit(dec, scopes)
            for b in node.bases:
                _visit(b, scopes)
            for kw in node.keywords:
                _visit(kw.value, scopes)
            cls_scope = _collect_local_defs(node.body)
            for st in node.body:
                _visit(st, [*scopes, cls_scope])
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            comp_scopes = list(scopes)
            for gen in node.generators:
                _visit(gen.iter, comp_scopes)
                comp_scopes = [*comp_scopes, set(_extract_target_names(gen.target))]
                for cond in gen.ifs:
                    _visit(cond, comp_scopes)
            if isinstance(node, ast.DictComp):
                _visit(node.key, comp_scopes)
                _visit(node.value, comp_scopes)
            else:
                _visit(node.elt, comp_scopes)
            return
        if isinstance(node, ast.NamedExpr):
            _visit(node.value, scopes)
            if isinstance(node.target, ast.Name):
                scopes[-1].add(node.target.id)
            return
        for child in ast.iter_child_nodes(node):
            _visit(child, scopes)

    top_scope = _collect_local_defs(tree.body)
    for stmt in tree.body:
        _visit(stmt, [top_scope])
    return unbound


def _scan_prose_for_manual_review(
    text: str,
    *,
    field_label: str,
    manual_review: list[dict[str, Any]],
) -> None:
    """Conservatively scan non-Python prose for call-like `research(...)` text and image-search instructions.

    Never modifies *text*; appends explanatory items to *manual_review*.
    """
    pos = 0
    n = len(text)
    while pos < n:
        match = _CALL_HEAD_RE.search(text, pos)
        if match is None:
            break
        call_start = match.start()
        is_explicit_rd_prefix = bool(match.group(1))
        open_paren = match.end() - 1
        close_paren = _find_matching_paren(text, open_paren)
        if close_paren < 0:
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
            if is_explicit_rd_prefix and any(s.strip() for s in segments):
                manual_review.append(
                    {
                        "field": field_label,
                        "route": "<unknown>",
                        "reason": "自然语言或非代码块中出现类调用文本，无法确认导入绑定，保守保留原文需人工核对",
                        "snippet": call_snippet[:200],
                    }
                )
            pos = open_paren + 1
            continue

        route_val = _parse_string_literal(route_raw)
        if route_val is None:
            manual_review.append(
                {
                    "field": field_label,
                    "route": route_raw,
                    "reason": "自然语言或非代码块中出现动态 route 类调用文本，保守保留原文需人工核对",
                    "snippet": call_snippet[:200],
                }
            )
            pos = close_paren + 1
            continue

        if route_val in MIGRATED_ROUTE_SPECS:
            manual_review.append(
                {
                    "field": field_label,
                    "route": route_val,
                    "reason": "自然语言或非代码块中出现类调用文本，无法确认 tools.researchdata 绑定，保守保留原文需人工核对",
                    "snippet": call_snippet[:200],
                }
            )
            pos = close_paren + 1
            continue

        pos = close_paren + 1

    img_m = _IMAGE_PROSE_HINT_RE.search(text)
    if img_m is not None:
        snippet_start = max(0, img_m.start() - 40)
        snippet_end = min(len(text), img_m.end() + 80)
        manual_review.append(
            {
                "field": field_label,
                "route": "<image>",
                "reason": "指令包含图片检索或图片读取说明，不自动改写，需人工核对",
                "snippet": text[snippet_start:snippet_end].strip()[:200],
            }
        )


def _rewrite_python_code_block(
    code: str,
    *,
    field_label: str,
    manual_review: list[dict[str, Any]],
) -> str:
    """Parse *code* with `ast` and conservatively rewrite ONLY confirmed `tools.researchdata` calls.

    Guarantees:
      1. Only calls where `research` is confirmed bound to `tools.researchdata`
         (`from tools.researchdata import research`, `from tools import researchdata`,
         `import tools.researchdata`, or `tools.researchdata.research`) are rewritten.
      2. Unconfirmed bindings (e.g. `from notices import research`), string literals
         containing call-like text, unparseable code, and image calls are preserved
         untouched and flagged in `manual_review`.
      3. Imports are synchronized: unused `tools.researchdata` imports are removed and
         `from tools import <connector>` imports are added for rewritten calls.
      4. Post-rewrite validation verifies `ast.parse` succeeds and all referenced names
         are imported/defined; on any failure, reverts to the exact original *code* and
         flags `manual_review`.
    """
    if not code.strip():
        return code

    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        # Unparseable Python block: never blindly regex-rewrite; flag if it looks relevant.
        had_before = len(manual_review)
        _scan_prose_for_manual_review(code, field_label=field_label, manual_review=manual_review)
        if len(manual_review) == had_before and (
            "research" in code or "researchdata" in code or _IMAGE_PROSE_HINT_RE.search(code)
        ):
            manual_review.append(
                {
                    "field": field_label,
                    "route": "<syntax-error>",
                    "reason": f"Python 代码块 AST 解析失败（{exc.msg}），无法确认绑定，保留原文需人工核对",
                    "snippet": code.strip()[:200],
                }
            )
        return code

    starts, lines = _line_char_starts(code)

    # Binding entries:
    #   ("rd_func", import_node_id, local_name)
    #   ("rd_mod", import_node_id, local_name)
    #   ("rd_tools_pkg", import_node_id, "tools")
    #   ("other_import", qualified_name)
    #   ("local",)
    import_nodes_by_id: dict[int, ast.Import | ast.ImportFrom] = {}
    # Track per (import_node_id, local_name) whether any unrewritten reference remains
    binding_still_used: dict[tuple[int, str], bool] = {}
    rewritten_call_node_ids: set[int] = set()
    # Map rewritten call id -> (start_char, end_char, replacement_str)
    call_replacements: list[tuple[int, int, str]] = []
    needed_connectors: set[str] = set()
    already_imported_connectors: set[str] = set()
    local_manual: list[dict[str, Any]] = []

    def _record_import(node: ast.Import | ast.ImportFrom, scope: dict[str, tuple[Any, ...]]) -> None:
        nid = id(node)
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level == 0 and mod == "tools.researchdata":
                import_nodes_by_id[nid] = node
                for alias in node.names:
                    local = alias.asname or alias.name
                    if alias.name == "research":
                        scope[local] = ("rd_func", nid, local)
                        binding_still_used.setdefault((nid, local), False)
                    else:
                        scope[local] = ("other_import", f"tools.researchdata.{alias.name}")
                return
            if node.level == 0 and mod == "tools":
                for alias in node.names:
                    local = alias.asname or alias.name
                    if alias.name == "researchdata":
                        import_nodes_by_id[nid] = node
                        scope[local] = ("rd_mod", nid, local)
                        binding_still_used.setdefault((nid, local), False)
                    else:
                        if alias.name in {s["server"] for s in MIGRATED_ROUTE_SPECS.values()} and local == alias.name:
                            already_imported_connectors.add(local)
                        scope[local] = ("other_import", f"tools.{alias.name}")
                return
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                qual = f"{'.' * node.level}{mod}.{alias.name}" if mod else f"{'.' * node.level}{alias.name}"
                scope[local] = ("other_import", qual)
            return

        for alias in node.names:
            if alias.name == "tools.researchdata":
                import_nodes_by_id[nid] = node
                if alias.asname:
                    scope[alias.asname] = ("rd_mod", nid, alias.asname)
                    binding_still_used.setdefault((nid, alias.asname), False)
                else:
                    scope["tools"] = ("rd_tools_pkg", nid, "tools")
                    binding_still_used.setdefault((nid, "tools"), False)
            else:
                local = alias.asname or alias.name.split(".", 1)[0]
                if alias.name.startswith("tools.") and alias.asname in {
                    s["server"] for s in MIGRATED_ROUTE_SPECS.values()
                }:
                    already_imported_connectors.add(alias.asname)
                scope[local] = ("other_import", alias.name)

    def _lookup(name: str, scopes: list[dict[str, tuple[Any, ...]]]) -> tuple[Any, ...] | None:
        for sc in reversed(scopes):
            if name in sc:
                return sc[name]
        return None

    def _inspect_call(node: ast.Call, scopes: list[dict[str, tuple[Any, ...]]]) -> None:
        func = node.func
        confirmed_binding: tuple[int, str] | None = None
        is_confirmed = False
        unconfirmed_reason: str | None = None

        if isinstance(func, ast.Name):
            b = _lookup(func.id, scopes)
            if b is not None and b[0] == "rd_func":
                is_confirmed = True
                confirmed_binding = (b[1], b[2])
            elif func.id == "research":
                # Check if call has `route=` kwarg before flagging unrelated `research()` calls
                has_route_kw = any(kw.arg == "route" for kw in node.keywords)
                if has_route_kw:
                    if b is not None and b[0] == "other_import":
                        unconfirmed_reason = (
                            f"research 绑定到 {b[1]}（非 tools.researchdata），不改写，需人工核对"
                        )
                    elif b is not None and b[0] == "local":
                        unconfirmed_reason = (
                            "research 被本地定义或赋值覆盖（非 tools.researchdata），不改写，需人工核对"
                        )
                    else:
                        unconfirmed_reason = (
                            "research 未确认绑定到 tools.researchdata，不改写，需人工核对"
                        )
        elif isinstance(func, ast.Attribute) and func.attr == "research":
            val = func.value
            if isinstance(val, ast.Name):
                b = _lookup(val.id, scopes)
                if b is not None and b[0] == "rd_mod":
                    is_confirmed = True
                    confirmed_binding = (b[1], b[2])
                elif val.id == "researchdata":
                    if b is not None and b[0] == "other_import":
                        unconfirmed_reason = (
                            f"researchdata 绑定到 {b[1]}（非 tools.researchdata），不改写，需人工核对"
                        )
                    else:
                        unconfirmed_reason = (
                            "researchdata 未确认绑定到 tools.researchdata（缺少导入），不改写，需人工核对"
                        )
            elif (
                isinstance(val, ast.Attribute)
                and val.attr == "researchdata"
                and isinstance(val.value, ast.Name)
                and val.value.id == "tools"
            ):
                b = _lookup("tools", scopes)
                if b is None:
                    is_confirmed = True
                    confirmed_binding = None
                elif b[0] == "rd_tools_pkg":
                    is_confirmed = True
                    confirmed_binding = (b[1], b[2])
                else:
                    unconfirmed_reason = (
                        "tools 绑定到其他对象（非 tools.researchdata），不改写，需人工核对"
                    )

        call_start = _pos_to_char_index(starts, lines, node.lineno, node.col_offset)
        call_end = _pos_to_char_index(
            starts,
            lines,
            node.end_lineno or node.lineno,
            node.end_col_offset if node.end_col_offset is not None else node.col_offset,
        )
        call_src = code[call_start:call_end]

        if unconfirmed_reason is not None:
            route_kw = next((kw for kw in node.keywords if kw.arg == "route"), None)
            route_label = "<unknown>"
            if route_kw is not None:
                if isinstance(route_kw.value, ast.Constant) and isinstance(route_kw.value.value, str):
                    route_label = route_kw.value.value
                else:
                    route_label = ast.unparse(route_kw.value)
            # Only flag unmigrated-route calls if route is migrated or dynamic/unknown
            if route_label in MIGRATED_ROUTE_SPECS or route_label not in {
                "alphaengine",
                "transcript",
                "tmeet",
                "gcal",
                "discord-history",
                "sec",
                "estimates",
                "cn-hk",
                "fred",
                "treasury",
                "market-regime",
                "xueqiu",
                "employee",
                "last30days",
                "x-timeline",
            }:
                local_manual.append(
                    {
                        "field": field_label,
                        "route": route_label,
                        "reason": unconfirmed_reason,
                        "snippet": call_src[:200],
                    }
                )
            return

        if not is_confirmed:
            return

        def _mark_binding_used() -> None:
            if confirmed_binding is not None:
                binding_still_used[confirmed_binding] = True

        # Check positional args / **kwargs
        if node.args:
            _mark_binding_used()
            local_manual.append(
                {
                    "field": field_label,
                    "route": "<unknown>",
                    "reason": "tools.researchdata.research 包含位置参数或 *args，不自动改写，需人工核对",
                    "snippet": call_src[:200],
                }
            )
            return
        if any(kw.arg is None for kw in node.keywords):
            _mark_binding_used()
            local_manual.append(
                {
                    "field": field_label,
                    "route": "<unknown>",
                    "reason": "tools.researchdata.research 包含 **kwargs 解包，不自动改写，需人工核对",
                    "snippet": call_src[:200],
                }
            )
            return

        route_kw = next((kw for kw in node.keywords if kw.arg == "route"), None)
        if route_kw is None:
            _mark_binding_used()
            local_manual.append(
                {
                    "field": field_label,
                    "route": "<unknown>",
                    "reason": "tools.researchdata.research 调用缺少字面量 route= 参数，需人工核对",
                    "snippet": call_src[:200],
                }
            )
            return

        if not (isinstance(route_kw.value, ast.Constant) and isinstance(route_kw.value.value, str)):
            _mark_binding_used()
            local_manual.append(
                {
                    "field": field_label,
                    "route": ast.unparse(route_kw.value),
                    "reason": f"动态 route 表达式 route={ast.unparse(route_kw.value)}，不自动改写，需人工核对",
                    "snippet": call_src[:200],
                }
            )
            return

        route_val = route_kw.value.value
        spec = MIGRATED_ROUTE_SPECS.get(route_val)
        if spec is None:
            # Unmigrated route (alphaengine, transcript, tmeet, gcal, etc.): leave untouched & keep import!
            _mark_binding_used()
            return

        # Extract argument blob from the exact call source span
        open_idx = call_src.find("(")
        close_idx = _find_matching_paren(call_src, open_idx) if open_idx >= 0 else -1
        if open_idx < 0 or close_idx < 0:
            _mark_binding_used()
            local_manual.append(
                {
                    "field": field_label,
                    "route": route_val,
                    "reason": "无法定位调用括号区间，保守保留原文需人工核对",
                    "snippet": call_src[:200],
                }
            )
            return

        arg_blob = call_src[open_idx + 1 : close_idx]
        segments = _split_top_level_args(arg_blob)
        tool_name, norm_segments, err = _normalize_py_call_args_for_route(route_val, segments)
        if err or tool_name is None or norm_segments is None:
            _mark_binding_used()
            local_manual.append(
                {
                    "field": field_label,
                    "route": route_val,
                    "reason": err or "无法映射参数到目标连接器签名，需人工核对",
                    "snippet": call_src[:200],
                }
            )
            return

        rebuilt_args = _rebuild_args(arg_blob, norm_segments, segments)
        replacement = f"{spec['server']}.{tool_name}({rebuilt_args})"
        rewritten_call_node_ids.add(id(node))
        call_replacements.append((call_start, call_end, replacement))
        needed_connectors.add(spec["server"])

    def _visit_ast(
        node: ast.AST,
        scopes: list[dict[str, tuple[Any, ...]]],
        *,
        in_rewritten_call_func: bool = False,
    ) -> None:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            _record_import(node, scopes[-1])
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                _visit_ast(dec, scopes)
            for d in node.args.defaults + [x for x in node.args.kw_defaults if x is not None]:
                _visit_ast(d, scopes)
            scopes[-1][node.name] = ("local",)
            fn_scope: dict[str, tuple[Any, ...]] = {}
            for a in list(node.args.posonlyargs) + list(node.args.args) + list(node.args.kwonlyargs):
                fn_scope[a.arg] = ("local",)
            if node.args.vararg:
                fn_scope[node.args.vararg.arg] = ("local",)
            if node.args.kwarg:
                fn_scope[node.args.kwarg.arg] = ("local",)
            for st in node.body:
                _visit_ast(st, [*scopes, fn_scope])
            return
        if isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                _visit_ast(dec, scopes)
            for b in node.bases:
                _visit_ast(b, scopes)
            for kw in node.keywords:
                _visit_ast(kw.value, scopes)
            scopes[-1][node.name] = ("local",)
            cls_scope: dict[str, tuple[Any, ...]] = {}
            for st in node.body:
                _visit_ast(st, [*scopes, cls_scope])
            return
        if isinstance(node, ast.Assign):
            _visit_ast(node.value, scopes)
            for t in node.targets:
                for nm in _extract_target_names(t):
                    scopes[-1][nm] = ("local",)
            return
        if isinstance(node, ast.AnnAssign):
            if node.value is not None:
                _visit_ast(node.value, scopes)
            for nm in _extract_target_names(node.target):
                scopes[-1][nm] = ("local",)
            return
        if isinstance(node, (ast.For, ast.AsyncFor)):
            _visit_ast(node.iter, scopes)
            for nm in _extract_target_names(node.target):
                scopes[-1][nm] = ("local",)
            for st in node.body + node.orelse:
                _visit_ast(st, scopes)
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                _visit_ast(item.context_expr, scopes)
                if item.optional_vars is not None:
                    for nm in _extract_target_names(item.optional_vars):
                        scopes[-1][nm] = ("local",)
            for st in node.body:
                _visit_ast(st, scopes)
            return
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            val_str = node.value
            if _CALL_HEAD_RE.search(val_str):
                # Check if string literal looks like a migrated research() call
                str_manual: list[dict[str, Any]] = []
                _scan_prose_for_manual_review(
                    val_str, field_label=field_label, manual_review=str_manual
                )
                for item in str_manual:
                    if item["route"] != "<image>":
                        item["reason"] = "字符串字面量中出现类调用文本，不自动改写，需人工核对"
                    local_manual.append(item)
            elif _IMAGE_PROSE_HINT_RE.search(val_str):
                # Avoid double-flagging image strings that are arguments of an already-checked call
                # (image args inside confirmed calls are already flagged in _normalize_py_call_args_for_route)
                pass
            return
        if isinstance(node, ast.Call):
            _inspect_call(node, scopes)
            is_rewritten = id(node) in rewritten_call_node_ids
            if not is_rewritten:
                _visit_ast(node.func, scopes)
            for a in node.args:
                _visit_ast(a, scopes)
            for kw in node.keywords:
                _visit_ast(kw.value, scopes)
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and not in_rewritten_call_func:
            b = _lookup(node.id, scopes)
            if b is not None and b[0] in ("rd_func", "rd_mod", "rd_tools_pkg"):
                binding_still_used[(b[1], b[2])] = True
            return
        for child in ast.iter_child_nodes(node):
            _visit_ast(child, scopes)

    top_scope: dict[str, tuple[Any, ...]] = {}
    for stmt in tree.body:
        _visit_ast(stmt, [top_scope])

    if not any("图片" in item.get("reason", "") for item in local_manual):
        img_m = _IMAGE_PROSE_HINT_RE.search(code)
        if img_m is not None:
            s0 = max(0, img_m.start() - 40)
            s1 = min(len(code), img_m.end() + 80)
            local_manual.append(
                {
                    "field": field_label,
                    "route": "<image>",
                    "reason": "代码块包含图片检索或图片读取说明，不自动改写，需人工核对",
                    "snippet": code[s0:s1].strip()[:200],
                }
            )

    if not call_replacements:
        manual_review.extend(local_manual)
        return code

    # Plan import edits alongside call edits (non-overlapping character spans)
    missing_connectors = sorted(c for c in needed_connectors if c not in already_imported_connectors)
    edits: list[tuple[int, int, str]] = list(call_replacements)
    inserted_connector_imports = False

    def _connector_import_lines(indent: str) -> str:
        return "\n".join(f"{indent}from tools import {srv}" for srv in missing_connectors)

    for nid, imp_node in sorted(
        import_nodes_by_id.items(),
        key=lambda kv: (kv[1].lineno, kv[1].col_offset),
    ):
        imp_start = _pos_to_char_index(starts, lines, imp_node.lineno, imp_node.col_offset)
        imp_end = _pos_to_char_index(
            starts,
            lines,
            imp_node.end_lineno or imp_node.lineno,
            imp_node.end_col_offset if imp_node.end_col_offset is not None else imp_node.col_offset,
        )
        # Include line indentation prefix for clean line replacement/deletion
        line_start = starts[imp_node.lineno - 1]
        indent = code[line_start:imp_start]
        if indent.strip():
            # Statement isn't at start of line (e.g. `a = 1; from tools...`) — keep simple inline
            indent = ""
            span_start = imp_start
        else:
            span_start = line_start

        span_end = imp_end
        trailing_nl = ""
        if span_end < len(code) and code[span_end] == "\n":
            trailing_nl = "\n"

        kept_aliases: list[ast.alias] = []
        removed_any = False
        if isinstance(imp_node, ast.ImportFrom) and imp_node.module == "tools.researchdata":
            for alias in imp_node.names:
                local = alias.asname or alias.name
                if alias.name == "research" and not binding_still_used.get((nid, local), False):
                    removed_any = True
                else:
                    kept_aliases.append(alias)
        elif isinstance(imp_node, ast.ImportFrom) and imp_node.module == "tools":
            for alias in imp_node.names:
                local = alias.asname or alias.name
                if alias.name == "researchdata" and not binding_still_used.get((nid, local), False):
                    removed_any = True
                else:
                    kept_aliases.append(alias)
        elif isinstance(imp_node, ast.Import):
            for alias in imp_node.names:
                local = alias.asname or "tools"
                if alias.name == "tools.researchdata" and not binding_still_used.get((nid, local), False):
                    removed_any = True
                else:
                    kept_aliases.append(alias)

        if not removed_any:
            if missing_connectors and not inserted_connector_imports:
                # Keep original import untouched and insert new connector imports right after it
                ins_pos = span_end + (1 if trailing_nl else 0)
                prefix_nl = "" if trailing_nl else "\n"
                suffix_nl = "\n" if trailing_nl else ""
                edits.append((ins_pos, ins_pos, f"{prefix_nl}{_connector_import_lines(indent)}{suffix_nl}"))
                inserted_connector_imports = True
            continue

        def _fmt_alias(a: ast.alias) -> str:
            return f"{a.name} as {a.asname}" if a.asname else a.name

        if kept_aliases:
            if isinstance(imp_node, ast.ImportFrom):
                rebuilt_imp = (
                    f"{indent}from {imp_node.module} import "
                    + ", ".join(_fmt_alias(a) for a in kept_aliases)
                )
            else:
                rebuilt_imp = f"{indent}import " + ", ".join(_fmt_alias(a) for a in kept_aliases)
            if missing_connectors and not inserted_connector_imports:
                rebuilt_imp = f"{rebuilt_imp}\n{_connector_import_lines(indent)}"
                inserted_connector_imports = True
            edits.append((span_start, span_end, rebuilt_imp))
        else:
            if missing_connectors and not inserted_connector_imports:
                edits.append((span_start, span_end, _connector_import_lines(indent)))
                inserted_connector_imports = True
            else:
                # Delete the entire unused import line including its trailing newline
                edits.append((span_start, span_end + len(trailing_nl), ""))

    # Apply edits in reverse character order (preserving offsets)
    candidate = code
    for s_idx, e_idx, repl in sorted(edits, key=lambda x: (x[0], x[1]), reverse=True):
        candidate = candidate[:s_idx] + repl + candidate[e_idx:]

    # If no existing tools.researchdata import anchored our new connector imports,
    # insert them cleanly at the top (after any docstring / __future__ imports).
    if missing_connectors and not inserted_connector_imports:
        insert_line_idx = 0
        body = tree.body
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            insert_line_idx = body[0].end_lineno or body[0].lineno
        for st in body:
            if isinstance(st, ast.ImportFrom) and st.module == "__future__":
                insert_line_idx = max(insert_line_idx, st.end_lineno or st.lineno)
        cand_lines = candidate.splitlines(keepends=True)
        imp_block = _connector_import_lines("") + "\n"
        cand_lines.insert(insert_line_idx, imp_block)
        candidate = "".join(cand_lines)

    # Post-rewrite verification: MUST parse cleanly with ast.parse AND have all names imported/bound
    try:
        new_tree = ast.parse(candidate)
    except SyntaxError as exc:
        manual_review.extend(local_manual)
        manual_review.append(
            {
                "field": field_label,
                "route": "<post-check>",
                "reason": f"改写后 Python 代码块无法通过 ast.parse（{exc.msg}），已回退原文需人工处理",
                "snippet": code.strip()[:200],
            }
        )
        return code

    imported_after = _collect_imported_names_in_tree(new_tree)
    missing_after = sorted(c for c in needed_connectors if c not in imported_after)
    unbound_after = sorted(_find_unbound_names(new_tree))
    if missing_after or unbound_after:
        problems: list[str] = []
        if missing_after:
            problems.append(f"缺少目标连接器导入 {missing_after}")
        if unbound_after:
            problems.append(f"存在未导入或未定义名称 {unbound_after}")
        manual_review.extend(local_manual)
        manual_review.append(
            {
                "field": field_label,
                "route": "<post-check>",
                "reason": "改写后校验未通过（" + "；".join(problems) + "），已回退原文需人工处理",
                "snippet": code.strip()[:200],
            }
        )
        return code

    manual_review.extend(local_manual)
    return candidate


def _process_prose_segment(
    segment: str,
    *,
    field_label: str,
    manual_review: list[dict[str, Any]],
) -> str:
    """Process a non-code-block prose segment: rewrite non-JSON-RPC explicit JSON calls,
    reject JSON-RPC / image calls / prose call-like text into `manual_review`."""
    after_json = _rewrite_json_blocks_in_text(
        segment,
        field_label=field_label,
        manual_review=manual_review,
    )
    _scan_prose_for_manual_review(
        after_json,
        field_label=field_label,
        manual_review=manual_review,
    )
    return after_json


def _is_standalone_python_snippet(text: str) -> bool:
    """Return True if *text* parses cleanly as Python code (and is not a bare JSON object/array
    or prose `Label: {...}` that happens to parse as a type annotation)."""
    stripped = text.strip()
    if not stripped:
        return False
    if stripped.startswith(("{", "[")):
        try:
            json.loads(stripped)
            return False
        except (json.JSONDecodeError, ValueError):
            pass
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return False
    if not tree.body:
        return False
    if (
        len(tree.body) == 1
        and isinstance(tree.body[0], ast.Expr)
        and isinstance(tree.body[0].value, (ast.Dict, ast.List, ast.Constant))
    ):
        return False
    if all(isinstance(st, ast.AnnAssign) and st.value is None for st in tree.body):
        return False
    return True


def rewrite_research_calls_with_report(
    text: str,
    *,
    field_label: str = "instruction",
) -> tuple[str, list[dict[str, Any]]]:
    """Conservatively rewrite legacy `tools.researchdata` calls for the 6 migrated Batch 3b routes.

    Conservative policy:
      - Python code blocks (fenced ```` ```python ```` / ```` ```py ```` / untagged ```` ``` ````
        blocks, or standalone parseable Python text) are parsed with `ast`. Only calls confirmed
        bound to `tools.researchdata` (`from tools.researchdata import research`,
        `from tools import researchdata`, `import tools.researchdata`, or
        `tools.researchdata.research`) are rewritten, with imports synchronized and verified
        by `ast.parse` + unbound-name checks.
      - Unparseable Python, unconfirmed bindings (e.g. `from notices import research`),
        call-like text in string literals or natural language, JSON-RPC envelopes
        (`jsonrpc`/`method`/`id`/`params`), and all image-related calls/instructions
        (`media="images"`, `document="image:..."`, image search prose) are NEVER auto-rewritten
        and are recorded in ``manual_review_items`` with an explicit reason.

    Returns ``(rewritten_text, manual_review_items)``.
    Strictly idempotent and leaves all unmigrated routes and plain JSON untouched.
    """
    manual_review: list[dict[str, Any]] = []
    if not text:
        return text, manual_review

    fences = list(_FENCED_CODE_BLOCK_RE.finditer(text))
    if fences:
        out_parts: list[str] = []
        pos = 0
        for m in fences:
            if m.start() > pos:
                out_parts.append(
                    _process_prose_segment(
                        text[pos : m.start()],
                        field_label=field_label,
                        manual_review=manual_review,
                    )
                )
            lang = (m.group("lang") or "").strip().lower()
            body = m.group("body")
            if lang in ("", "python", "py", "python3"):
                dedented = textwrap.dedent(body)
                # Determine common leading indentation to restore after rewrite
                leading_indent = ""
                for orig_ln, ded_ln in zip(body.splitlines(), dedented.splitlines()):
                    if orig_ln.strip() and ded_ln.strip():
                        leading_indent = orig_ln[: len(orig_ln) - len(ded_ln)]
                        break
                if lang == "" and dedented.strip().startswith(("{", "[")):
                    new_dedented = _process_prose_segment(
                        dedented,
                        field_label=field_label,
                        manual_review=manual_review,
                    )
                else:
                    new_dedented = _rewrite_python_code_block(
                        dedented,
                        field_label=field_label,
                        manual_review=manual_review,
                    )
                if new_dedented != dedented and leading_indent:
                    new_body = textwrap.indent(new_dedented, leading_indent)
                elif new_dedented != dedented:
                    new_body = new_dedented
                else:
                    new_body = body
                out_parts.append(m.group("open") + new_body + m.group("close"))
            elif lang in ("json", "jsonc"):
                new_body = _process_prose_segment(
                    body,
                    field_label=field_label,
                    manual_review=manual_review,
                )
                out_parts.append(m.group("open") + new_body + m.group("close"))
            else:
                # Non-Python fenced block (bash, text, etc.): never rewrite code, only scan conservatively
                _scan_prose_for_manual_review(
                    body,
                    field_label=field_label,
                    manual_review=manual_review,
                )
                out_parts.append(m.group(0))
            pos = m.end()
        if pos < len(text):
            out_parts.append(
                _process_prose_segment(
                    text[pos:],
                    field_label=field_label,
                    manual_review=manual_review,
                )
            )
        return "".join(out_parts), manual_review

    # No fenced code blocks: check if the entire string is standalone parseable Python
    if _is_standalone_python_snippet(text):
        rewritten_py = _rewrite_python_code_block(
            text,
            field_label=field_label,
            manual_review=manual_review,
        )
        return rewritten_py, manual_review

    # Natural language / JSON text
    rewritten_prose = _process_prose_segment(
        text,
        field_label=field_label,
        manual_review=manual_review,
    )
    return rewritten_prose, manual_review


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
        if _is_jsonrpc_request(value):
            _rewrite_json_call_dict(
                value,
                field_label=path,
                manual_review=manual_review,
            )
            return dict(value), manual_review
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
