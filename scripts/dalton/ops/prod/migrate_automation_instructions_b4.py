#!/usr/bin/env python3
"""Controlled production ops script for Batch 4 dual-field automation migration & rollback.

Propose-and-confirm workflow for migrating persisted PostgreSQL ``automations`` rows
(both ``instruction`` text and ``additional_context`` JSON) from legacy
``researchdata`` / ``:8960/mcp`` Batch 4 calls to the dedicated Batch 4 MCP connectors:

1. ``--plan --out <plan.json>``
   Read-only scan (``SET TRANSACTION READ ONLY``) over surviving rows
   (``deleted_at IS NULL``). Lists every suspected legacy bridge reference across
   ``instruction`` and ``additional_context`` (with exact ``field``, 1-based
   ``line``, ``kind``, ``detail``, and ``snippet`` from the original values),
   generates best-effort suggested rewrites alongside unified diffs and original
   dual-field SHA-256 digests, and writes a ``0600`` JSON plan with every row
   initialized to ``"decision": "pending"``.

2. Human review & manual edit of ``<plan.json>``
   The operator reviews each flagged row, optionally edits ``target_instruction``
   and/or ``target_additional_context``, and sets ``"decision"`` to ``"apply"``
   (confirm write) or ``"skip"`` (leave untouched).

3. ``--apply <plan.json> [--archive-dir <dir>]`` (also accepts ``--apply --plan <plan.json>``)
   Writes ONLY rows with ``"decision": "apply"`` (skipping ``"pending"`` and
   ``"skip"``). Locks ``user_preferences`` then ``automations`` in the exact lock
   order of ``src/server/database/automation.py:890-1030``. Before writing each
   confirmed row, checks that the current DB dual-field SHA-256 digests match the
   plan's original digests; rows that drifted in the database are skipped and
   reported in ``skipped_drifted_rows``. Atomically persists a ``0600`` pre-change
   archive (with ``archive_sha256``) BEFORE issuing any ``UPDATE`` (reusing &
   verifying an existing archive for the same ``plan_id`` on retry), skips rows
   already matching the target dual-field digests + ``plan_id`` audit entry,
   verifies post-commit read-back digests, and writes a ``0600`` receipt.

4. ``--rollback --archive <archive.json> [--report-dir <dir>]``
   In a single PostgreSQL transaction with the same lock order, inspects each
   surviving archived row **strictly by current ``instruction`` and canonical
   ``additional_context`` SHA-256 digests (ignoring ``config_version``)**.
   Rows whose dual-field digests still equal the migrated target digests have
   ONLY ``instruction`` and ``additional_context`` restored to archive originals
   (preserving user edits to name/schedule/model/status/etc.); rows already
   restored with a matching rollback audit entry are skipped idempotently; rows
   where the user edited ``instruction`` or ``additional_context`` keep the
   user's version and are listed in ``rollback-report-<plan_id>.json``.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import contextlib
import copy
import difflib
import errno
import fcntl
import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
import uuid
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Json

from src.dalton.database.company_automations import (
    lock_and_fetch_user_preferences_for_snapshot,
    prepare_update_history_columns,
)
from src.server.database.pool import get_db_connection, get_or_create_pool

DEFAULT_ARCHIVE_DIR = Path("var/dalton/cutover-snapshots/research-host")
APPLY_ACTION = "migrate_b4_apply"
ROLLBACK_ACTION = "migrate_b4_rollback"
OPS_ACTOR_USER_ID = "system:ops-migrate-b4-instructions"
VALID_DECISIONS: frozenset[str] = frozenset({"pending", "apply", "skip"})

# Batch 4 routes migrated in Step 2 (used for scanning & best-effort suggestions).
BATCH4_ROUTE_TOOL_SPECS: dict[str, dict[str, Any]] = {
    "alphaengine": {
        "server": "dalton_alphaengine",
        "kind": "op_as_tool",
        "default_tool": "search_library",
        "tools": frozenset(
            {
                "search_library",
                "get_document",
                "get_document_info",
                "list_attachments",
                "list_recording_tasks",
                "get_recording_status",
                "get_recording_task",
                "list_filters",
                "auth_status",
            }
        ),
        "operation_aliases": {"search": "search_library", "get": "get_document"},
    },
    "transcript": {
        "server": "dalton_alphaengine",
        "kind": "fixed_tool",
        "tool": "transcript",
        "drop_operation": True,
    },
    "tmeet": {
        "server": "dalton_office",
        "kind": "fixed_tool",
        "tool": "tmeet",
        "drop_operation": False,
    },
    "gcal": {
        "server": "dalton_office",
        "kind": "fixed_tool",
        "tool": "gcal",
        "drop_operation": False,
    },
    "estimates": {
        "server": "dalton_estimates",
        "kind": "fixed_tool",
        "tool": "consensus",
        "drop_operation": True,
    },
    "cn-hk": {
        "server": "dalton_cnhk",
        "kind": "op_as_tool",
        "default_tool": "ask",
        "tools": frozenset({"filings", "ask", "quote"}),
        "operation_aliases": {},
    },
    "market-regime": {
        "server": "dalton_market_regime",
        "kind": "op_as_tool",
        "default_tool": "snapshot",
        "tools": frozenset({"snapshot", "us_topbottom", "crowding", "cn_leverage"}),
        "operation_aliases": {},
    },
    "xueqiu": {
        "server": "dalton_community",
        "kind": "fixed_tool",
        "tool": "xueqiu",
        "drop_operation": False,
    },
    "employee": {
        "server": "dalton_community",
        "kind": "fixed_tool",
        "tool": "employee",
        "drop_operation": False,
    },
    "last30days": {
        "server": "dalton_community",
        "kind": "fixed_tool",
        "tool": "last30days",
        "drop_operation": False,
    },
    "x-timeline": {
        "server": "dalton_community",
        "kind": "fixed_tool",
        "tool": "x_timeline",
        "drop_operation": False,
    },
    "discord-history": {
        "server": "dalton_discord_history",
        "kind": "discord_history",
        "tool": "research",
    },
}

BATCH4_PARAM_RENAMES: dict[tuple[str, str], dict[str, str]] = {
    ("dalton_community", "x_timeline"): {
        "limit": "count",
        "start": "since",
        "end": "until",
    },
    ("dalton_market_regime", "crowding"): {
        "limit": "top",
    },
}

_LEGACY_WRAPPER_FNS: frozenset[str] = frozenset(
    {"research", "finance", "macro", "community", "catalog"}
)

_FENCED_CODE_BLOCK_RE = re.compile(
    r"(?P<fence>```|~~~)(?P<lang>[A-Za-z0-9_+-]*)[ \t]*\n(?P<body>[\s\S]*?)\n?(?P=fence)",
)

_LEGACY_IMPORT_LINE_RE = re.compile(
    r"^\s*(?:from\s+tools\.researchdata\s+import\b|import\s+tools\.researchdata\b|from\s+tools\s+import\s+[^\n]*\bresearchdata\b)",
    re.MULTILINE,
)

_LEGACY_CALL_START_RE = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"(?:(?:tools\.)?researchdata\.(?P<rd_fn>research|finance|macro|community|catalog)"
    r"|(?P<bare_fn>research|finance|macro|community))\s*\("
)

_LEGACY_BRIDGE_REF_RE = re.compile(
    r"\b(?:tools\.)?researchdata\b"
    r"|\bresearchdata_bridge\b"
    r"|:8960/mcp\b"
    r"|\bDALTON_RESEARCHDATA_URL\b",
    re.IGNORECASE,
)

_ANY_LEGACY_FN_CALL_RE = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"(?P<prefix>(?:[A-Za-z_]\w*\.)*)"
    r"(?P<fn>research|finance|macro|community|catalog)\s*\("
)

_GENERIC_CALL_START_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(?P<callee>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*\("
)

_ROUTE_KW_RE = re.compile(r"(?<![A-Za-z0-9_])route\s*=")
_STRUCTURED_TEXT_FALLBACK_RE = re.compile(
    r"""['"](?:server|tool|route)['"]\s*:\s*['"](?:researchdata(?:\.\w+)?|research|finance|macro|community|catalog|alphaengine|transcript|tmeet|gcal|estimates|cn-hk|market-regime|xueqiu|employee|last30days|x-timeline|discord-history)['"]""",
    re.IGNORECASE,
)
_STRUCTURED_TOOLS_CALL_FALLBACK_RE = re.compile(
    r"""['"]method['"]\s*:\s*['"]tools/call['"][\s\S]{0,200}?['"]name['"]\s*:\s*['"](?:researchdata(?:\.\w+)?|research|finance|macro|community|catalog)['"]""",
    re.IGNORECASE,
)

_IMPORT_RD_AS_RE = re.compile(
    r"\bimport\s+[^\n]*?\btools\.researchdata\s+as\s+([A-Za-z_]\w*)"
)
_FROM_TOOLS_IMPORT_RD_AS_RE = re.compile(
    r"\bfrom\s+tools\s+import\s+(?:\(([^)]*)\)|([^\n]+))",
    re.DOTALL,
)
_FROM_TOOLS_RD_IMPORT_RE = re.compile(
    r"\bfrom\s+tools\.researchdata\s+import\s+(?:\(([^)]*)\)|([^\n]+))",
    re.DOTALL,
)
_ASSIGN_RD_MODULE_RE = re.compile(
    r"(?m)^\s*([A-Za-z_]\w*)\s*=\s*(?:tools\.)?researchdata\b(?!\s*\.)"
)
_ASSIGN_RD_FN_RE = re.compile(
    r"(?m)^\s*([A-Za-z_]\w*)\s*=\s*(?:tools\.)?researchdata\.(?:research|finance|macro|community|catalog)\b"
)


# ---------------------------------------------------------------------------
# Basic helpers, digests & atomic 0600 file persistence
# ---------------------------------------------------------------------------


def _normalize_optional_id(value: Any) -> str | None:
    """Normalize UUID / string IDs to plain JSON-serializable str or None."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def instruction_sha256(instruction: str | None) -> str:
    """Return SHA-256 hex digest of an automation ``instruction`` string."""
    return hashlib.sha256((instruction or "").encode("utf-8")).hexdigest()


def canonical_additional_context_json(additional_context: Any) -> str:
    """Return deterministic canonical JSON text for ``additional_context``."""
    return json.dumps(
        additional_context,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def additional_context_sha256(additional_context: Any) -> str:
    """Return SHA-256 hex digest of canonical ``additional_context`` JSON."""
    return hashlib.sha256(
        canonical_additional_context_json(additional_context).encode("utf-8")
    ).hexdigest()


def compute_plan_sha256(plan_payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 digest of a plan object (excluding ``plan_sha256``)."""
    body = {k: v for k, v in plan_payload.items() if k != "plan_sha256"}
    canonical = json.dumps(
        body,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def compute_archive_sha256(archive_payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 digest of an archive object (excluding ``archive_sha256``)."""
    body = {k: v for k, v in archive_payload.items() if k != "archive_sha256"}
    canonical = json.dumps(
        body,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def compute_record_set_sha256(
    plan_id: str,
    records: Sequence[Mapping[str, Any]],
) -> str:
    """Compute canonical SHA-256 digest over the sorted complete record set of a plan/archive."""
    canonical_rows = sorted(
        (
            {
                "automation_id": str(rec["automation_id"]).strip(),
                "user_id": str(rec["user_id"]).strip(),
                "original_instruction_sha256": str(rec["original_instruction_sha256"]).strip(),
                "original_additional_context_sha256": str(
                    rec["original_additional_context_sha256"]
                ).strip(),
                "target_instruction_sha256": str(rec["target_instruction_sha256"]).strip(),
                "target_additional_context_sha256": str(
                    rec["target_additional_context_sha256"]
                ).strip(),
            }
            for rec in records
        ),
        key=lambda r: r["automation_id"],
    )
    payload = {
        "plan_id": str(plan_id).strip(),
        "records": canonical_rows,
    }
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _atomic_write_json_0600(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write JSON to ``path`` with ``0600`` permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def _exclusive_migration_lock(lock_dir: Path) -> Iterator[Path]:
    """Acquire a non-blocking exclusive ``fcntl.flock`` beside the archive directory.

    Ensures only one ``--apply`` / ``--rollback`` instance runs against ``lock_dir`` at
    a time; a concurrent second instance fails immediately with ``RuntimeError``.
    """
    resolved_dir = lock_dir.resolve()
    resolved_dir.mkdir(parents=True, exist_ok=True)
    lock_path = resolved_dir / ".automation-instructions-b4.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            if isinstance(exc, BlockingIOError) or exc.errno in (errno.EACCES, errno.EAGAIN):
                raise RuntimeError(
                    f"Another migration instance is already running (lock held: {lock_path})"
                ) from exc
            raise
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"pid={os.getpid()}\n".encode("utf-8"))
        except OSError:
            pass
        yield lock_path
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


# ---------------------------------------------------------------------------
# Lightweight source-span & argument helpers
# ---------------------------------------------------------------------------


def _find_matching_delimiter(text: str, open_idx: int, open_ch: str, close_ch: str) -> int | None:
    """Find matching closing delimiter for ``text[open_idx] == open_ch``."""
    depth = 0
    in_quote: str | None = None
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if in_quote is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
            i += 1
            continue
        if ch in ("(", "[", "{"):
            depth += 1
        elif ch in (")", "]", "}"):
            depth -= 1
            if depth == 0:
                return i if ch == close_ch else None
        i += 1
    return None


def _find_matching_paren(text: str, open_idx: int) -> int | None:
    return _find_matching_delimiter(text, open_idx, "(", ")")


def _split_call_args_source(args_src: str) -> list[tuple[str | None, str, str]]:
    """Split comma-separated call arguments into ``(kw_name_or_None, raw_value_src, raw_full_arg)``."""
    parts: list[tuple[str | None, str, str]] = []
    depth = 0
    in_quote: str | None = None
    start = 0
    i = 0
    n = len(args_src)

    def _emit(chunk: str) -> None:
        stripped = chunk.strip()
        if not stripped:
            return
        eq_idx = None
        d = 0
        q: str | None = None
        j = 0
        while j < len(stripped):
            c = stripped[j]
            if q is not None:
                if c == "\\" and j + 1 < len(stripped):
                    j += 2
                    continue
                if c == q:
                    q = None
                j += 1
                continue
            if c in ("'", '"'):
                q = c
            elif c in ("(", "[", "{"):
                d += 1
            elif c in (")", "]", "}"):
                d -= 1
            elif c == "=" and d == 0:
                prev_c = stripped[j - 1] if j > 0 else ""
                next_c = stripped[j + 1] if j + 1 < len(stripped) else ""
                if prev_c not in ("=", "!", "<", ">") and next_c != "=":
                    eq_idx = j
                    break
            j += 1
        if eq_idx is not None:
            kw_name = stripped[:eq_idx].strip()
            val_src = stripped[eq_idx + 1 :].strip()
            if kw_name.isidentifier():
                parts.append((kw_name, val_src, stripped))
                return
        parts.append((None, stripped, stripped))

    while i < n:
        ch = args_src[i]
        if in_quote is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch in ("(", "[", "{"):
            depth += 1
        elif ch in (")", "]", "}"):
            depth -= 1
        elif ch == "," and depth == 0:
            _emit(args_src[start:i])
            start = i + 1
        i += 1
    _emit(args_src[start:])
    return parts


def _unquote_literal(val_src: str) -> str | None:
    try:
        parsed = ast.literal_eval(val_src)
    except Exception:
        return None
    return parsed if isinstance(parsed, str) else None


def _line_offsets(text: str) -> list[int]:
    offsets = [0]
    for line in text.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))
    return offsets


def _ast_span_chars(text: str, offsets: list[int], node: ast.AST) -> tuple[int, int] | None:
    lineno = getattr(node, "lineno", None)
    col = getattr(node, "col_offset", None)
    end_lineno = getattr(node, "end_lineno", None)
    end_col = getattr(node, "end_col_offset", None)
    if None in (lineno, col, end_lineno, end_col):
        return None
    assert lineno is not None and col is not None and end_lineno is not None and end_col is not None
    lines = text.splitlines(keepends=True)
    if lineno < 1 or end_lineno > len(lines):
        return None
    start_char = offsets[lineno - 1] + len(lines[lineno - 1].encode("utf-8")[:col].decode("utf-8"))
    end_char = offsets[end_lineno - 1] + len(
        lines[end_lineno - 1].encode("utf-8")[:end_col].decode("utf-8")
    )
    return start_char, end_char


# ---------------------------------------------------------------------------
# Broad suspected legacy reference scanner (always runs on ORIGINAL text/JSON)
# ---------------------------------------------------------------------------


def _collect_aliases_from_ast(
    tree: ast.AST,
    module_aliases: set[str],
    fn_aliases: set[str],
) -> None:
    """Extract legacy ``tools.researchdata`` module & wrapper-function bindings from an AST."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "tools.researchdata" and alias.asname:
                    module_aliases.add(alias.asname)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "tools":
                for alias in node.names:
                    if alias.name == "researchdata":
                        module_aliases.add(alias.asname or "researchdata")
            elif mod == "tools.researchdata":
                for alias in node.names:
                    if alias.name != "*":
                        fn_aliases.add(alias.asname or alias.name)

    known_mods = module_aliases | {"researchdata"}
    for node in ast.walk(tree):
        rhs: ast.expr | None = None
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            rhs = node.value
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            rhs = node.value
            targets = [node.target]
        if rhs is None:
            continue
        is_rd_mod = (
            (isinstance(rhs, ast.Name) and rhs.id in known_mods)
            or (
                isinstance(rhs, ast.Attribute)
                and rhs.attr == "researchdata"
                and isinstance(rhs.value, ast.Name)
                and rhs.value.id == "tools"
            )
        )
        is_rd_fn = (
            (isinstance(rhs, ast.Name) and rhs.id in fn_aliases)
            or (
                isinstance(rhs, ast.Attribute)
                and rhs.attr in _LEGACY_WRAPPER_FNS
                and (
                    (isinstance(rhs.value, ast.Name) and rhs.value.id in known_mods)
                    or (
                        isinstance(rhs.value, ast.Attribute)
                        and rhs.value.attr == "researchdata"
                        and isinstance(rhs.value.value, ast.Name)
                        and rhs.value.value.id == "tools"
                    )
                )
            )
        )
        for tgt in targets:
            if isinstance(tgt, ast.Name):
                if is_rd_mod:
                    module_aliases.add(tgt.id)
                    known_mods.add(tgt.id)
                elif is_rd_fn:
                    fn_aliases.add(tgt.id)


def _collect_legacy_aliases_from_text(text: str) -> tuple[set[str], set[str]]:
    """Collect legacy ``researchdata`` module & function bindings anywhere in ``text``."""
    module_aliases: set[str] = set()
    fn_aliases: set[str] = set()
    if not text or "researchdata" not in text:
        return module_aliases, fn_aliases

    for block_match in _FENCED_CODE_BLOCK_RE.finditer(text):
        lang = (block_match.group("lang") or "").strip().lower()
        if lang in ("", "py", "python", "python3"):
            body = block_match.group("body")
            if "researchdata" in body:
                try:
                    _collect_aliases_from_ast(ast.parse(body), module_aliases, fn_aliases)
                except SyntaxError:
                    pass
    try:
        _collect_aliases_from_ast(ast.parse(text), module_aliases, fn_aliases)
    except SyntaxError:
        pass

    for m in _IMPORT_RD_AS_RE.finditer(text):
        module_aliases.add(m.group(1))
    for m in _FROM_TOOLS_IMPORT_RD_AS_RE.finditer(text):
        clause = m.group(1) if m.group(1) is not None else (m.group(2) or "")
        for part in clause.split(","):
            item = part.strip()
            if not item:
                continue
            as_m = re.match(r"^researchdata(?:\s+as\s+([A-Za-z_]\w*))?$", item)
            if as_m:
                module_aliases.add(as_m.group(1) or "researchdata")
    for m in _FROM_TOOLS_RD_IMPORT_RE.finditer(text):
        clause = m.group(1) if m.group(1) is not None else (m.group(2) or "")
        for part in clause.split(","):
            item = part.strip()
            if not item or item == "*":
                continue
            as_m = re.match(r"^([A-Za-z_]\w*)(?:\s+as\s+([A-Za-z_]\w*))?$", item)
            if as_m:
                fn_aliases.add(as_m.group(2) or as_m.group(1))
    for m in _ASSIGN_RD_MODULE_RE.finditer(text):
        module_aliases.add(m.group(1))
    for m in _ASSIGN_RD_FN_RE.finditer(text):
        fn_aliases.add(m.group(1))

    return module_aliases, fn_aliases


def _collect_legacy_aliases_from_json(
    value: Any,
    module_aliases: set[str],
    fn_aliases: set[str],
) -> None:
    if isinstance(value, str):
        mods, fns = _collect_legacy_aliases_from_text(value)
        module_aliases.update(mods)
        fn_aliases.update(fns)
    elif isinstance(value, list):
        for item in value:
            _collect_legacy_aliases_from_json(item, module_aliases, fn_aliases)
    elif isinstance(value, Mapping):
        for v in value.values():
            _collect_legacy_aliases_from_json(v, module_aliases, fn_aliases)


def _is_legitimate_discord_history_call(prefix: str, fn: str, args_src: str) -> bool:
    """Return True ONLY for migrated ``dalton_discord_history.research(route="discord-history", ...)``."""
    clean_prefix = prefix.rstrip(".")
    if clean_prefix not in ("dalton_discord_history", "tools.dalton_discord_history"):
        return False
    if fn != "research":
        return False
    parsed = _split_call_args_source(args_src)
    for kw_name, val_src, _ in parsed:
        if kw_name == "route":
            lit = _unquote_literal(val_src)
            return lit is not None and lit.strip().lower() == "discord-history"
    return False


def _extract_call_args_window(text: str, open_paren_idx: int) -> tuple[str, int, bool]:
    close_idx = _find_matching_paren(text, open_paren_idx)
    if close_idx is not None:
        return text[open_paren_idx + 1 : close_idx], close_idx + 1, True
    end_idx = min(len(text), open_paren_idx + 200)
    return text[open_paren_idx + 1 : end_idx], end_idx, False


def _is_structured_legacy_route_dict(
    obj: Mapping[str, Any],
    *,
    inherited_server: str = "",
) -> str | None:
    """Return a short reason if ``obj`` looks like a structured legacy bridge request dict."""
    server = str(obj.get("server") or "").strip().lower() or inherited_server
    tool = str(obj.get("tool") or "").strip().lower()
    method = str(obj.get("method") or "").strip().lower()
    raw_route = obj.get("route")
    route = str(raw_route).strip().lower() if isinstance(raw_route, str) else ""

    nested_args = obj.get("arguments") if isinstance(obj.get("arguments"), Mapping) else None
    nested_route = (
        str(nested_args.get("route")).strip().lower()
        if nested_args is not None and isinstance(nested_args.get("route"), str)
        else ""
    )

    # JSON-RPC `tools/call` envelope: `{"method": "tools/call", "params": {"name": "catalog", "arguments": {...}}}`
    params = obj.get("params") if isinstance(obj.get("params"), Mapping) else None
    if method == "tools/call" and params is not None:
        param_name = str(params.get("name") or "").strip().lower()
        param_server = str(params.get("server") or "").strip().lower() or server
        param_args = (
            params.get("arguments") if isinstance(params.get("arguments"), Mapping) else None
        )
        param_route = (
            str(param_args.get("route")).strip().lower()
            if param_args is not None and isinstance(param_args.get("route"), str)
            else ""
        )
        if param_server == "researchdata":
            return (
                f"structured JSON-RPC tools/call legacy request "
                f"(server={param_server!r}, params.name={param_name!r}, route={param_route!r})"
            )
        if param_name == "researchdata" or param_name.startswith("researchdata."):
            return (
                f"structured JSON-RPC tools/call legacy request "
                f"(params.name={param_name!r}, route={param_route!r})"
            )
        if param_name in _LEGACY_WRAPPER_FNS:
            if param_server == "dalton_discord_history" and param_route == "discord-history":
                return None
            return (
                f"structured JSON-RPC tools/call legacy request "
                f"(params.name={param_name!r}, route={param_route!r})"
            )

    # Standalone `tools/call` params object: `{"name": "catalog", "arguments": {...}}`
    if "arguments" in obj and isinstance(obj.get("name"), str):
        call_name = obj["name"].strip().lower()
        if call_name == "researchdata" or call_name.startswith("researchdata."):
            return (
                f"structured legacy call params dict "
                f"(name={call_name!r}, route={route or nested_route!r})"
            )
        if call_name in _LEGACY_WRAPPER_FNS:
            if server == "dalton_discord_history" and (
                route == "discord-history" or nested_route == "discord-history"
            ):
                return None
            return (
                f"structured legacy call params dict "
                f"(name={call_name!r}, route={route or nested_route!r})"
            )

    if server == "researchdata":
        return f"structured legacy bridge dict (server={server!r}, tool={tool!r}, route={route or nested_route!r})"
    if tool == "researchdata" or tool.startswith("researchdata."):
        return f"structured legacy bridge dict (tool={tool!r}, route={route or nested_route!r})"
    if tool in _LEGACY_WRAPPER_FNS:
        if server == "dalton_discord_history" and (route == "discord-history" or nested_route == "discord-history"):
            return None
        return f"structured legacy bridge dict (tool={tool!r}, route={route or nested_route!r})"
    if route and route in BATCH4_ROUTE_TOOL_SPECS:
        if route == "discord-history" and server == "dalton_discord_history":
            return None
        return f"structured legacy route dict (route={route!r})"
    if route == "catalog":
        return "structured legacy catalog route dict (route='catalog')"
    if "route" in obj and ("operation" in obj or "arguments" in obj) and server != "dalton_discord_history":
        return f"structured legacy route dict (route={raw_route!r}, operation={obj.get('operation')!r})"
    return None


def _scan_embedded_structured_dicts_in_text(
    text: str,
) -> list[tuple[int, str, str]]:
    """Find embedded JSON objects / Python dict literals in ``text`` that look like legacy bridge requests.

    Returns ``(char_offset, reason, snippet)`` tuples.
    """
    results: list[tuple[int, str, str]] = []
    if "{" not in text:
        return results

    decoder = json.JSONDecoder()
    idx = 0
    n = len(text)
    covered_lines: set[int] = set()

    def _walk_parsed(
        obj: Any,
        base_pos: int,
        end_pos: int,
        snippet_src: str,
        *,
        inherited_server: str = "",
        is_root: bool = True,
    ) -> None:
        if isinstance(obj, Mapping):
            reason = _is_structured_legacy_route_dict(obj, inherited_server=inherited_server)
            if reason is not None:
                start_line = text.count("\n", 0, base_pos) + 1
                end_line = text.count("\n", 0, end_pos) + 1
                covered_lines.update(range(start_line, end_line + 1))
                if is_root:
                    snip = snippet_src
                else:
                    try:
                        snip = json.dumps(
                            obj, ensure_ascii=False, sort_keys=True, default=str
                        )[:160]
                    except TypeError:
                        snip = repr(obj)[:160]
                results.append((base_pos, reason, snip))
            cur_server = str(obj.get("server") or "").strip().lower() or inherited_server
            for k, v in obj.items():
                child_server = (
                    cur_server if str(k).lower() in ("arguments", "params") else ""
                )
                _walk_parsed(
                    v,
                    base_pos,
                    end_pos,
                    snippet_src,
                    inherited_server=child_server,
                    is_root=False,
                )
        elif isinstance(obj, list):
            for item in obj:
                _walk_parsed(item, base_pos, end_pos, snippet_src, is_root=False)

    while idx < n:
        brace_pos = text.find("{", idx)
        if brace_pos < 0:
            break
        parsed: Any = None
        end_pos: int | None = None
        try:
            parsed, end_pos = decoder.raw_decode(text, brace_pos)
        except Exception:
            close_brace = _find_matching_delimiter(text, brace_pos, "{", "}")
            if close_brace is not None:
                candidate = text[brace_pos : close_brace + 1]
                if len(candidate) <= 4000:
                    try:
                        parsed = ast.literal_eval(candidate)
                        end_pos = close_brace + 1
                    except Exception:
                        parsed = None
        if isinstance(parsed, Mapping) and end_pos is not None:
            _walk_parsed(parsed, brace_pos, end_pos, text[brace_pos:end_pos])
            idx = end_pos
        else:
            idx = brace_pos + 1

    # Fallback for non-JSON / truncated structured dicts (e.g. ellipsis or unquoted variables inside `{...}`)
    for regex, fallback_reason in (
        (_STRUCTURED_TEXT_FALLBACK_RE, "suspected structured legacy bridge key/value in text"),
        (
            _STRUCTURED_TOOLS_CALL_FALLBACK_RE,
            "suspected JSON-RPC tools/call legacy params.name in text",
        ),
    ):
        for m in regex.finditer(text):
            line_no = text.count("\n", 0, m.start()) + 1
            if line_no in covered_lines:
                continue
            snippet = text[max(0, m.start() - 30) : min(len(text), m.end() + 50)]
            results.append((m.start(), fallback_reason, snippet))

    return results


def _scan_text_legacy_bridge_references(
    text: str,
    *,
    field: str,
    module_aliases: set[str],
    fn_aliases: set[str],
) -> list[dict[str, Any]]:
    """Broad scanner for any suspected legacy bridge reference in ``text``.

    Always operates on the ORIGINAL text so line numbers and snippets match the source
    verbatim. Errs on the side of inclusion so the operator can inspect and decide.
    """
    if not text:
        return []

    findings: list[dict[str, Any]] = []
    seen_keys: set[tuple[int | None, str, str]] = set()
    flagged_call_starts: set[int] = set()

    def _add(pos: int, kind: str, detail: str, snippet_src: str) -> None:
        line_no = text.count("\n", 0, pos) + 1
        clean_snip = " ".join(snippet_src.strip().splitlines())[:160]
        dedup_key = (line_no, kind, clean_snip)
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)
        findings.append(
            {
                "field": field,
                "line": line_no,
                "kind": kind,
                "detail": detail,
                "snippet": clean_snip,
            }
        )

    # 1. Direct `researchdata` / `:8960/mcp` / `DALTON_RESEARCHDATA_URL` references
    for m in _LEGACY_BRIDGE_REF_RE.finditer(text):
        snippet = text[max(0, m.start() - 20) : min(len(text), m.end() + 40)]
        _add(m.start(), "researchdata_ref", "suspected legacy `researchdata` reference", snippet)

    # 2. Legacy wrapper calls (`research(`, `finance(`, `macro(`, `community(`, `catalog(`)
    non_rd_mod_aliases = {a for a in module_aliases if a != "researchdata"}
    for m in _ANY_LEGACY_FN_CALL_RE.finditer(text):
        prefix = (m.group("prefix") or "").rstrip(".")
        fn = m.group("fn")
        open_idx = m.end() - 1
        args_src, end_idx, is_closed = _extract_call_args_window(text, open_idx)
        full_call = text[m.start() : end_idx]

        if is_closed and _is_legitimate_discord_history_call(prefix, fn, args_src):
            continue

        parsed_args = _split_call_args_source(args_src) if is_closed else []
        has_route_kw = (
            any(kw == "route" for kw, _, _ in parsed_args)
            if is_closed
            else bool(_ROUTE_KW_RE.search(args_src))
        )
        has_star_unpack = any(
            kw is None and raw.lstrip().startswith("**") for kw, _, raw in parsed_args
        ) or ("**" in args_src and not is_closed)
        root_prefix = prefix.split(".", 1)[0] if prefix else ""
        is_rd_prefix = "researchdata" in prefix.lower() or root_prefix in non_rd_mod_aliases
        is_imported_bare = prefix == "" and fn in fn_aliases
        is_bare_catalog = (
            fn == "catalog"
            and (prefix == "" or is_rd_prefix)
            and (
                not args_src.strip()
                or any(kw is not None for kw, _, _ in parsed_args)
                or has_star_unpack
            )
        )

        if has_route_kw or has_star_unpack or is_rd_prefix or is_imported_bare or is_bare_catalog:
            flagged_call_starts.add(m.start())
            if is_rd_prefix and root_prefix in non_rd_mod_aliases:
                detail = f"legacy bridge alias call `{root_prefix}.{fn}(...)`"
            elif has_star_unpack:
                detail = f"legacy bridge call `{fn}(**...)` with unpacked kwargs"
            elif has_route_kw:
                route_lit: str | None = None
                for kw, vsrc, _ in parsed_args:
                    if kw == "route":
                        route_lit = _unquote_literal(vsrc)
                if route_lit is None:
                    detail = f"legacy bridge call `{fn}(route=...)` with dynamic route"
                else:
                    detail = f"legacy bridge call `{fn}(route={route_lit!r}, ...)`"
            elif fn == "catalog":
                detail = "legacy bridge `catalog(...)` call"
            else:
                detail = f"legacy bridge call `{fn}(...)`"
            _add(m.start(), "legacy_call", detail, full_call)

    # 3. Embedded structured legacy request dicts inside text (JSON blocks, inline JSON, Python dicts)
    for pos, reason, snippet in _scan_embedded_structured_dicts_in_text(text):
        _add(pos, "structured_request", reason, snippet)

    # 4. Legacy module alias attribute / getattr usage (`rd.anything`, `getattr(rd, ...)`)
    for alias in sorted(non_rd_mod_aliases):
        attr_re = re.compile(
            rf"(?<![A-Za-z0-9_.]){re.escape(alias)}\s*\.\s*(?P<attr>[A-Za-z_]\w*)"
        )
        for m in attr_re.finditer(text):
            if m.start() in flagged_call_starts:
                continue
            snippet = text[m.start() : min(len(text), m.end() + 40)]
            _add(
                m.start(),
                "alias_attr",
                f"legacy module alias `{alias}.{m.group('attr')}`",
                snippet,
            )
        getattr_re = re.compile(rf"\bgetattr\s*\(\s*{re.escape(alias)}\b")
        for m in getattr_re.finditer(text):
            snippet = text[m.start() : min(len(text), m.end() + 40)]
            _add(
                m.start(),
                "alias_getattr",
                f"dynamic `getattr({alias}, ...)` on legacy alias",
                snippet,
            )

    # 5. Aliased legacy function calls (`from tools.researchdata import research as rd_search`)
    extra_fn_aliases = {a for a in fn_aliases if a not in _LEGACY_WRAPPER_FNS}
    for fn_alias in sorted(extra_fn_aliases):
        fn_re = re.compile(rf"(?<![A-Za-z0-9_.]){re.escape(fn_alias)}\s*\(")
        for m in fn_re.finditer(text):
            open_idx = m.end() - 1
            _args_src, end_idx, _ = _extract_call_args_window(text, open_idx)
            flagged_call_starts.add(m.start())
            _add(
                m.start(),
                "fn_alias_call",
                f"legacy function alias call `{fn_alias}(...)`",
                text[m.start() : end_idx],
            )

    # 6. AST scan across Python blocks (and parseable whole text) for ALL collected module &
    #    function bindings — INCLUDING original-name imports (`from tools.researchdata import research`
    #    used later as a value like `lookup = research` or passed to another function), plus a
    #    lightweight regex fallback for unfenced / non-parseable snippets.
    tracked_ast_names = non_rd_mod_aliases | fn_aliases
    if tracked_ast_names:
        ast_targets: list[tuple[str, int]] = []
        for block_match in _FENCED_CODE_BLOCK_RE.finditer(text):
            lang = (block_match.group("lang") or "").strip().lower()
            if lang in ("", "py", "python", "python3"):
                ast_targets.append((block_match.group("body"), block_match.start("body")))
        if not ast_targets:
            ast_targets.append((text, 0))
        ast_flagged_lines: set[tuple[int, str]] = set()
        for snippet_code, base_offset in ast_targets:
            try:
                tree = ast.parse(snippet_code)
            except SyntaxError:
                continue
            code_offsets = _line_offsets(snippet_code)
            code_lines = snippet_code.splitlines()
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and node.id in tracked_ast_names:
                    span = _ast_span_chars(snippet_code, code_offsets, node)
                    abs_pos = base_offset + (span[0] if span is not None else 0)
                    if abs_pos in flagged_call_starts:
                        continue
                    line_idx = max(0, getattr(node, "lineno", 1) - 1)
                    line_text = code_lines[line_idx] if line_idx < len(code_lines) else node.id
                    abs_line = text.count("\n", 0, abs_pos) + 1
                    ast_flagged_lines.add((abs_line, node.id))
                    _add(
                        abs_pos,
                        "alias_ref",
                        f"legacy binding `{node.id}` referenced as value or symbol",
                        line_text,
                    )
        for name in sorted(tracked_ast_names):
            val_re = re.compile(
                rf"(?:=\s*|[,(\[{{]\s*)(?P<sym>{re.escape(name)})(?![A-Za-z0-9_.\(])"
            )
            for m in val_re.finditer(text):
                sym_pos = m.start("sym")
                abs_line = text.count("\n", 0, sym_pos) + 1
                if sym_pos in flagged_call_starts or (abs_line, name) in ast_flagged_lines:
                    continue
                line_start = text.rfind("\n", 0, sym_pos) + 1
                line_end = text.find("\n", sym_pos)
                line_text = text[line_start : (len(text) if line_end < 0 else line_end)]
                if _LEGACY_IMPORT_LINE_RE.match(line_text):
                    continue
                _add(
                    sym_pos,
                    "alias_ref",
                    f"legacy binding `{name}` referenced as value or symbol",
                    line_text,
                )

    # 7. Any other call passing a `route=` keyword argument (outside migrated dalton_discord_history)
    for m in _GENERIC_CALL_START_RE.finditer(text):
        if m.start() in flagged_call_starts:
            continue
        callee = m.group("callee")
        open_idx = m.end() - 1
        args_src, end_idx, is_closed = _extract_call_args_window(text, open_idx)
        if "." in callee:
            prefix, fn_part = callee.rsplit(".", 1)
        else:
            prefix, fn_part = "", callee
        if is_closed and _is_legitimate_discord_history_call(prefix, fn_part, args_src):
            continue
        parsed_args = _split_call_args_source(args_src) if is_closed else []
        has_route_kw = (
            any(kw == "route" for kw, _, _ in parsed_args)
            if is_closed
            else bool(_ROUTE_KW_RE.search(args_src))
        )
        if has_route_kw:
            _add(
                m.start(),
                "route_call",
                f"suspected `route=` keyword call `{callee}(...)`",
                text[m.start() : end_idx],
            )

    findings.sort(key=lambda item: (item["line"] or 0, item["kind"], item["snippet"]))
    return findings


def _scan_json_legacy_bridge_references(
    value: Any,
    *,
    path: str = "$",
    module_aliases: set[str],
    fn_aliases: set[str],
    inherited_server: str = "",
) -> list[dict[str, Any]]:
    """Recursively scan ``additional_context`` JSON for suspected legacy bridge references."""
    if isinstance(value, str):
        return _scan_text_legacy_bridge_references(
            value,
            field=f"additional_context[{path}]",
            module_aliases=module_aliases,
            fn_aliases=fn_aliases,
        )
    if isinstance(value, list):
        findings: list[dict[str, Any]] = []
        for idx, item in enumerate(value):
            findings.extend(
                _scan_json_legacy_bridge_references(
                    item,
                    path=f"{path}[{idx}]",
                    module_aliases=module_aliases,
                    fn_aliases=fn_aliases,
                )
            )
        return findings
    if isinstance(value, Mapping):
        findings = []
        field = f"additional_context[{path}]"
        legacy_reason = _is_structured_legacy_route_dict(
            value,
            inherited_server=inherited_server,
        )
        if legacy_reason is not None:
            snippet = json.dumps(value, ensure_ascii=False, sort_keys=True)[:160]
            findings.append(
                {
                    "field": field,
                    "line": None,
                    "kind": "structured_request",
                    "detail": legacy_reason,
                    "snippet": snippet,
                }
            )
        cur_server = str(value.get("server") or "").strip().lower() or inherited_server
        for k, v in value.items():
            key_str = str(k)
            if _LEGACY_BRIDGE_REF_RE.search(key_str):
                findings.append(
                    {
                        "field": f"additional_context[{path}.{key_str}]",
                        "line": None,
                        "kind": "researchdata_ref",
                        "detail": f"suspected legacy key `{key_str}`",
                        "snippet": key_str,
                    }
                )
            child_server = (
                cur_server if key_str.lower() in ("arguments", "params") else ""
            )
            findings.extend(
                _scan_json_legacy_bridge_references(
                    v,
                    path=f"{path}.{key_str}",
                    module_aliases=module_aliases,
                    fn_aliases=fn_aliases,
                    inherited_server=child_server,
                )
            )
        return findings
    return []


def scan_task_legacy_bridge_references(
    instruction: str,
    additional_context: Any,
) -> list[dict[str, Any]]:
    """Scan original ``instruction`` and ``additional_context`` for all suspected legacy references."""
    module_aliases, fn_aliases = _collect_legacy_aliases_from_text(instruction or "")
    _collect_legacy_aliases_from_json(additional_context, module_aliases, fn_aliases)

    findings: list[dict[str, Any]] = []
    findings.extend(
        _scan_text_legacy_bridge_references(
            instruction or "",
            field="instruction",
            module_aliases=module_aliases,
            fn_aliases=fn_aliases,
        )
    )
    findings.extend(
        _scan_json_legacy_bridge_references(
            additional_context,
            path="$",
            module_aliases=module_aliases,
            fn_aliases=fn_aliases,
        )
    )
    return findings


# ---------------------------------------------------------------------------
# Best-effort suggestion generator (human reviews & confirms before apply)
# ---------------------------------------------------------------------------


def _suggest_call_args(
    server: str,
    tool_name: str,
    parsed_args: list[tuple[str | None, str, str]],
    *,
    drop_keys: frozenset[str],
) -> list[str] | None:
    """Translate keyword arguments for a suggested call (applying known renames).

    Returns ``None`` if arguments contain positional/unpacked expressions or rename collisions.
    """
    renames = BATCH4_PARAM_RENAMES.get((server, tool_name), {})
    seen_targets: set[str] = set()
    out: list[str] = []
    for kw_name, val_src, raw in parsed_args:
        if kw_name in drop_keys:
            continue
        if kw_name is None:
            return None
        target_kw = renames.get(kw_name, kw_name)
        if target_kw in seen_targets:
            return None
        seen_targets.add(target_kw)
        out.append(f"{target_kw}={val_src}" if target_kw != kw_name else raw)
    return out


def _suggest_single_call(
    full_call: str,
    fn_name: str,
    args_src: str,
) -> tuple[str, bool, str | None]:
    """Best-effort suggestion for one legacy call expression.

    Returns ``(suggested_call, changed, target_server_or_None)``.
    """
    if fn_name == "catalog":
        return full_call, False, None

    parsed_args = _split_call_args_source(args_src)
    route_val: str | None = None
    op_val: str | None = None
    has_op_kw = False
    for kw_name, val_src, _ in parsed_args:
        if kw_name == "route":
            route_val = _unquote_literal(val_src)
        elif kw_name == "operation":
            has_op_kw = True
            op_val = _unquote_literal(val_src)

    if route_val is None:
        return full_call, False, None

    spec = BATCH4_ROUTE_TOOL_SPECS.get(route_val.strip().lower())
    if spec is None:
        return full_call, False, None

    server = str(spec["server"])
    kind = str(spec["kind"])

    if kind == "discord_history":
        tool_name = str(spec["tool"])
        target_prefix = f"{server}.{tool_name}"
        if full_call.startswith(f"{target_prefix}("):
            return full_call, False, server
        suggested_args = _suggest_call_args(server, tool_name, parsed_args, drop_keys=frozenset())
        if suggested_args is None:
            return full_call, False, None
        return f"{target_prefix}({', '.join(suggested_args)})", True, server

    if kind == "fixed_tool":
        tool_name = str(spec["tool"])
        drop_op = bool(spec.get("drop_operation"))
        if drop_op and has_op_kw and (op_val is None or op_val.strip() != tool_name):
            return full_call, False, None
        drop_keys = frozenset({"route", "operation"} if drop_op else {"route"})
        suggested_args = _suggest_call_args(server, tool_name, parsed_args, drop_keys=drop_keys)
        if suggested_args is None:
            return full_call, False, None
        return f"{server}.{tool_name}({', '.join(suggested_args)})", True, server

    # kind == "op_as_tool"
    aliases: Mapping[str, str] = spec.get("operation_aliases") or {}
    allowed_tools: frozenset[str] = spec["tools"]
    if op_val is None:
        if has_op_kw:
            return full_call, False, None
        resolved_tool = str(spec["default_tool"])
    else:
        raw_op = op_val.strip()
        resolved_tool = aliases.get(raw_op, raw_op)
        if resolved_tool not in allowed_tools:
            return full_call, False, None

    suggested_args = _suggest_call_args(
        server,
        resolved_tool,
        parsed_args,
        drop_keys=frozenset({"route", "operation"}),
    )
    if suggested_args is None:
        return full_call, False, None
    return f"{server}.{resolved_tool}({', '.join(suggested_args)})", True, server


def _suggest_python_code_block(code: str) -> str:
    """Best-effort suggestion for a Python code block (imports + clear calls)."""
    if not code or ("researchdata" not in code and not _LEGACY_CALL_START_RE.search(code)):
        return code

    try:
        tree = ast.parse(code)
    except SyntaxError:
        return _suggest_prose_calls_b4(code)

    top_level_stmt_ids = {id(stmt) for stmt in tree.body}
    legacy_import_nodes: list[ast.stmt] = []
    rd_module_names: set[str] = set()
    rd_fn_names: dict[str, str] = {}
    existing_tool_servers: set[str] = set()
    partial_from_tools_keeps: dict[int, list[str]] = {}

    for node in tree.body:
        if isinstance(node, ast.Import):
            if len(node.names) == 1 and node.names[0].name == "tools.researchdata":
                if node.names[0].asname:
                    rd_module_names.add(node.names[0].asname)
                legacy_import_nodes.append(node)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "tools.researchdata":
                for alias in node.names:
                    if alias.name in _LEGACY_WRAPPER_FNS:
                        rd_fn_names[alias.asname or alias.name] = alias.name
                if all(a.name in _LEGACY_WRAPPER_FNS for a in node.names):
                    legacy_import_nodes.append(node)
            elif mod == "tools":
                has_rd = False
                kept: list[str] = []
                for alias in node.names:
                    if alias.name == "researchdata":
                        has_rd = True
                        rd_module_names.add(alias.asname or "researchdata")
                    else:
                        if alias.name.startswith("dalton_") and not alias.asname:
                            existing_tool_servers.add(alias.name)
                        kept.append(
                            f"{alias.name} as {alias.asname}" if alias.asname else alias.name
                        )
                if has_rd and id(node) in top_level_stmt_ids:
                    legacy_import_nodes.append(node)
                    if kept:
                        partial_from_tools_keeps[id(node)] = kept

    offsets = _line_offsets(code)
    call_replacements: list[tuple[int, int, str]] = []
    needed_servers: set[str] = set()

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        target_fn_name: str | None = None
        if isinstance(fn, ast.Name):
            if fn.id in rd_fn_names:
                target_fn_name = rd_fn_names[fn.id]
            elif fn.id in {"research", "finance", "macro", "community"}:
                target_fn_name = fn.id
        elif isinstance(fn, ast.Attribute) and fn.attr in _LEGACY_WRAPPER_FNS:
            if isinstance(fn.value, ast.Name) and fn.value.id in (rd_module_names | {"researchdata"}):
                target_fn_name = fn.attr
            elif (
                isinstance(fn.value, ast.Attribute)
                and fn.value.attr == "researchdata"
                and isinstance(fn.value.value, ast.Name)
                and fn.value.value.id == "tools"
            ):
                target_fn_name = fn.attr
        if target_fn_name is None:
            continue

        span = _ast_span_chars(code, offsets, node)
        if span is None:
            continue
        c_start, c_end = span
        full_call = code[c_start:c_end]
        open_rel = full_call.find("(")
        if open_rel < 0 or not full_call.endswith(")"):
            continue
        args_src = full_call[open_rel + 1 : -1]
        rewritten, changed, target_server = _suggest_single_call(
            full_call, target_fn_name, args_src
        )
        if changed and target_server:
            needed_servers.add(target_server)
            call_replacements.append((c_start, c_end, rewritten))

    if not call_replacements:
        return code

    import_replacements: list[tuple[int, int, str]] = []
    if legacy_import_nodes and needed_servers:
        sorted_imports = sorted(
            legacy_import_nodes,
            key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0)),
        )
        servers_to_add = sorted(needed_servers - existing_tool_servers)
        lines = code.splitlines(keepends=True)
        emitted_new_import = False
        for imp_node in sorted_imports:
            span = _ast_span_chars(code, offsets, imp_node)
            if span is None:
                continue
            i_start, i_end = span
            lineno = getattr(imp_node, "lineno", 1)
            end_lineno = getattr(imp_node, "end_lineno", lineno)
            line_start = offsets[lineno - 1]
            line_end = offsets[end_lineno]
            prefix = code[line_start:i_start]
            suffix = code[i_end:line_end]
            if prefix.strip() != "" or suffix.strip() != "":
                continue
            kept = partial_from_tools_keeps.get(id(imp_node), [])
            eol = "\n" if lines[end_lineno - 1].endswith("\n") else ""
            if not emitted_new_import:
                emitted_new_import = True
                combined = sorted(set(kept) | set(servers_to_add))
                replacement = f"{prefix}from tools import {', '.join(combined)}{eol}" if combined else ""
            else:
                replacement = f"{prefix}from tools import {', '.join(kept)}{eol}" if kept else ""
            import_replacements.append((line_start, line_end, replacement))

    all_replacements = sorted(
        [*call_replacements, *import_replacements],
        key=lambda item: (item[0], item[1]),
    )
    non_overlapping: list[tuple[int, int, str]] = []
    for item in all_replacements:
        if non_overlapping and item[0] < non_overlapping[-1][1]:
            continue
        non_overlapping.append(item)

    suggested = code
    for r_start, r_end, repl in reversed(non_overlapping):
        suggested = suggested[:r_start] + repl + suggested[r_end:]
    return suggested


def _suggest_prose_calls_b4(text: str) -> str:
    """Best-effort suggestion for non-fenced text."""
    if not text:
        return text

    if _LEGACY_IMPORT_LINE_RE.search(text):
        try:
            ast.parse(text)
            return _suggest_python_code_block(text)
        except SyntaxError:
            first_imp = _LEGACY_IMPORT_LINE_RE.search(text)
            if first_imp is not None:
                prefix = text[: first_imp.start()]
                code_tail = text[first_imp.start() :]
                try:
                    ast.parse(code_tail)
                    return _suggest_prose_calls_b4(prefix) + _suggest_python_code_block(code_tail)
                except SyntaxError:
                    pass

    out_parts: list[str] = []
    cursor = 0
    while cursor < len(text):
        match = _LEGACY_CALL_START_RE.search(text, cursor)
        if match is None:
            out_parts.append(text[cursor:])
            break
        start = match.start()
        open_paren_idx = match.end() - 1
        close_paren_idx = _find_matching_paren(text, open_paren_idx)
        if close_paren_idx is None:
            out_parts.append(text[cursor : match.end()])
            cursor = match.end()
            continue

        fn_name = (match.group("rd_fn") or match.group("bare_fn") or "").strip()
        full_call = text[start : close_paren_idx + 1]
        args_src = text[open_paren_idx + 1 : close_paren_idx]
        rewritten, changed, _server = _suggest_single_call(full_call, fn_name, args_src)
        out_parts.append(text[cursor:start])
        out_parts.append(rewritten if changed else full_call)
        cursor = close_paren_idx + 1
    return "".join(out_parts)


def suggest_text_b4(text: str) -> str:
    """Generate a best-effort Batch 4 suggested rewrite for a text string."""
    if not text:
        return text

    out_parts: list[str] = []
    cursor = 0
    for block_match in _FENCED_CODE_BLOCK_RE.finditer(text):
        b_start, b_end = block_match.span()
        if b_start > cursor:
            out_parts.append(_suggest_prose_calls_b4(text[cursor:b_start]))

        fence = block_match.group("fence")
        lang = (block_match.group("lang") or "").strip().lower()
        body = block_match.group("body")
        full_block = block_match.group(0)
        if lang in ("", "py", "python", "python3"):
            new_body = _suggest_python_code_block(body)
            if new_body == body:
                out_parts.append(full_block)
            else:
                header = f"{fence}{block_match.group('lang')}\n"
                trailer = f"\n{fence}" if not new_body.endswith("\n") else fence
                out_parts.append(header + new_body + trailer)
        else:
            out_parts.append(full_block)
        cursor = b_end

    if cursor < len(text):
        out_parts.append(_suggest_prose_calls_b4(text[cursor:]))
    return "".join(out_parts)


def suggest_additional_context_b4(value: Any) -> Any:
    """Generate a best-effort Batch 4 suggested rewrite for ``additional_context`` JSON."""
    if isinstance(value, str):
        return suggest_text_b4(value)
    if isinstance(value, list):
        return [suggest_additional_context_b4(item) for item in value]
    if isinstance(value, dict):
        if _is_structured_legacy_route_dict(value) is not None:
            return copy.deepcopy(value)
        return {k: suggest_additional_context_b4(v) for k, v in value.items()}
    return copy.deepcopy(value)


def _unified_diff(old_text: str, new_text: str, *, label: str) -> str:
    if old_text == new_text:
        return ""
    return "".join(
        difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"{label}:before",
            tofile=f"{label}:after",
        )
    )


# ---------------------------------------------------------------------------
# Plan generation (`--plan`)
# ---------------------------------------------------------------------------


def plan_migration_from_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    plan_id: str | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Build a reviewable Batch 4 migration suggestion plan from database rows.

    Every task containing any suspected legacy reference or suggested rewrite is
    listed in ``rows`` with ``"decision": "pending"`` so an operator can review,
    optionally edit ``target_instruction`` / ``target_additional_context``, and
    explicitly set ``"decision": "apply"`` or ``"skip"`` before ``--apply``.
    """
    effective_plan_id = plan_id or (
        f"b4-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    )
    ts = generated_at or _utc_now_iso()
    flagged_rows: list[dict[str, Any]] = []

    sorted_rows = sorted(rows, key=lambda r: str(r.get("automation_id") or ""))
    for row in sorted_rows:
        if row.get("deleted_at") is not None:
            continue
        auto_id = str(row.get("automation_id") or "")
        user_id = str(row.get("user_id") or "")
        workspace_id = _normalize_optional_id(row.get("workspace_id"))
        name = str(row.get("name") or "")
        status = str(row.get("status") or "")
        expected_cv = int(row.get("config_version") or 1)
        expected_av = int(row.get("active_version") or 1)

        orig_inst = row.get("instruction")
        orig_inst_str = "" if orig_inst is None else str(orig_inst)
        orig_ctx = copy.deepcopy(row.get("additional_context"))

        suspected = scan_task_legacy_bridge_references(orig_inst_str, orig_ctx)
        suggested_inst = suggest_text_b4(orig_inst_str)
        suggested_ctx = suggest_additional_context_b4(orig_ctx)

        orig_inst_sha = instruction_sha256(orig_inst_str)
        sugg_inst_sha = instruction_sha256(suggested_inst)
        orig_ctx_sha = additional_context_sha256(orig_ctx)
        sugg_ctx_sha = additional_context_sha256(suggested_ctx)

        has_suggestion_diff = (orig_inst_sha != sugg_inst_sha) or (orig_ctx_sha != sugg_ctx_sha)
        if not suspected and not has_suggestion_diff:
            continue

        flagged_rows.append(
            {
                "automation_id": auto_id,
                "user_id": user_id,
                "workspace_id": workspace_id,
                "name": name,
                "status": status,
                "expected_config_version": expected_cv,
                "expected_active_version": expected_av,
                "decision": "pending",
                "suspected_references": suspected,
                "original_instruction": orig_inst_str,
                "original_instruction_sha256": orig_inst_sha,
                "suggested_instruction": suggested_inst,
                "target_instruction": suggested_inst,
                "original_additional_context": orig_ctx,
                "original_additional_context_sha256": orig_ctx_sha,
                "suggested_additional_context": suggested_ctx,
                "target_additional_context": copy.deepcopy(suggested_ctx),
                "instruction_diff": _unified_diff(
                    orig_inst_str, suggested_inst, label=f"{auto_id}:instruction"
                ),
                "additional_context_diff": _unified_diff(
                    json.dumps(orig_ctx, indent=2, sort_keys=True, ensure_ascii=False),
                    json.dumps(suggested_ctx, indent=2, sort_keys=True, ensure_ascii=False),
                    label=f"{auto_id}:additional_context",
                ),
            }
        )

    plan_payload: dict[str, Any] = {
        "schema_version": 2,
        "plan_id": effective_plan_id,
        "generated_at": ts,
        "decision_values": ["pending", "apply", "skip"],
        "total_scanned": len(sorted_rows),
        "total_flagged": len(flagged_rows),
        "rows": flagged_rows,
    }
    plan_payload["plan_sha256"] = compute_plan_sha256(plan_payload)
    return plan_payload


# ---------------------------------------------------------------------------
# Plan & archive validation
# ---------------------------------------------------------------------------


def _has_audit_plan_entry(
    audit_history: Any,
    *,
    action: str,
    plan_id: str,
) -> bool:
    if not isinstance(audit_history, list):
        return False
    for entry in audit_history:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("action") == action and entry.get("migration_plan_id") == plan_id:
            return True
    return False


def _validate_plan_payload(
    plan: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[str], list[str], list[str]]:
    """Validate structure of an operator-reviewed plan and partition rows by ``decision``.

    Returns ``(confirmed_actionable_rows, unconfirmed_ids, declined_ids, no_change_ids)``.
    Target digests are freshly computed from ``target_instruction`` and
    ``target_additional_context`` so the operator can hand-edit targets directly.
    """
    if not isinstance(plan, Mapping):
        raise ValueError("Plan payload must be a JSON object")
    plan_id = str(plan.get("plan_id") or "").strip()
    if not plan_id:
        raise ValueError("Plan payload missing plan_id")
    rows = plan.get("rows")
    if not isinstance(rows, list):
        raise ValueError("Plan payload missing rows list")

    confirmed_actionable: list[dict[str, Any]] = []
    unconfirmed_ids: list[str] = []
    declined_ids: list[str] = []
    no_change_ids: list[str] = []
    seen_ids: set[str] = set()

    for idx, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise ValueError(f"Plan row[{idx}] must be a JSON object")
        auto_id = str(row.get("automation_id") or "").strip()
        user_id = str(row.get("user_id") or "").strip()
        if not auto_id:
            raise ValueError(f"Plan row[{idx}] missing automation_id")
        if not user_id:
            raise ValueError(f"Plan row[{idx}] ({auto_id}) missing user_id")
        if auto_id in seen_ids:
            raise ValueError(f"Duplicate automation_id {auto_id!r} in plan rows")
        seen_ids.add(auto_id)

        decision = row.get("decision")
        if not isinstance(decision, str) or decision not in VALID_DECISIONS:
            raise ValueError(
                f"Plan row {auto_id!r} has invalid decision {decision!r}; "
                f"expected one of {sorted(VALID_DECISIONS)}"
            )

        orig_inst_sha = str(row.get("original_instruction_sha256") or "").strip()
        orig_ctx_sha = str(row.get("original_additional_context_sha256") or "").strip()
        if not orig_inst_sha or not orig_ctx_sha:
            raise ValueError(
                f"Plan row {auto_id!r} missing original_instruction_sha256 or original_additional_context_sha256"
            )

        if decision == "pending":
            unconfirmed_ids.append(auto_id)
            continue
        if decision == "skip":
            declined_ids.append(auto_id)
            continue

        # decision == "apply"
        if "original_instruction" in row:
            if not isinstance(row["original_instruction"], str):
                raise ValueError(f"Plan row {auto_id!r} original_instruction must be a string")
            if instruction_sha256(row["original_instruction"]) != orig_inst_sha:
                raise ValueError(
                    f"Plan row {auto_id!r} original_instruction does not match original_instruction_sha256; "
                    "edit target_instruction rather than original_instruction"
                )
        if "original_additional_context" in row:
            if additional_context_sha256(row["original_additional_context"]) != orig_ctx_sha:
                raise ValueError(
                    f"Plan row {auto_id!r} original_additional_context does not match original_additional_context_sha256; "
                    "edit target_additional_context rather than original_additional_context"
                )

        if "target_instruction" not in row or not isinstance(row["target_instruction"], str):
            raise ValueError(f"Confirmed plan row {auto_id!r} missing string target_instruction")
        if "target_additional_context" not in row:
            raise ValueError(f"Confirmed plan row {auto_id!r} missing target_additional_context")

        target_inst = row["target_instruction"]
        target_ctx = copy.deepcopy(row["target_additional_context"])
        target_inst_sha = instruction_sha256(target_inst)
        target_ctx_sha = additional_context_sha256(target_ctx)

        if target_inst_sha == orig_inst_sha and target_ctx_sha == orig_ctx_sha:
            no_change_ids.append(auto_id)
            continue

        confirmed_actionable.append(
            {
                "automation_id": auto_id,
                "user_id": user_id,
                "workspace_id": _normalize_optional_id(row.get("workspace_id")),
                "name": str(row.get("name") or ""),
                "original_instruction_sha256": orig_inst_sha,
                "original_additional_context_sha256": orig_ctx_sha,
                "target_instruction": target_inst,
                "target_instruction_sha256": target_inst_sha,
                "target_additional_context": target_ctx,
                "target_additional_context_sha256": target_ctx_sha,
            }
        )

    confirmed_actionable.sort(key=lambda r: r["automation_id"])
    unconfirmed_ids.sort()
    declined_ids.sort()
    no_change_ids.sort()
    return confirmed_actionable, unconfirmed_ids, declined_ids, no_change_ids


def _validate_archive_payload(
    archive: Any,
    *,
    expected_plan: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    allow_subset_merge: bool = False,
) -> list[Mapping[str, Any]]:
    """Strictly validate archive structure, whole-archive SHA-256 digest, record set, and per-row SHA-256 digests.

    Called BEFORE any database write during both ``--apply`` (archive reuse/merge) and ``--rollback``:
    - Archives carrying ``archive_sha256`` MUST match ``compute_archive_sha256(archive)``.
    - Archives carrying ``record_set_sha256`` MUST match ``compute_record_set_sha256(plan_id, rows)``.
    - Legacy archives lacking ``archive_sha256`` are ONLY accepted when accompanied by an
      ``expected_plan`` (whose confirmed record set and per-row digests must match).
    - Merged multi-plan archives (carrying ``merged_plan_sha256s`` and a valid ``archive_sha256``)
      may be verified during ``--rollback --plan-file`` against any contributing plan, multiple
      contributing plans, or a combined plan matching the merged complete record set.
    """
    if not isinstance(archive, Mapping):
        raise ValueError("Archive payload must be a JSON object")
    if archive.get("schema_version") not in (None, 1):
        raise ValueError(f"Unsupported archive schema_version: {archive.get('schema_version')!r}")
    plan_id = str(archive.get("plan_id") or "").strip()
    if not plan_id:
        raise ValueError("Archive payload missing plan_id")
    plan_sha256 = str(archive.get("plan_sha256") or "").strip()
    if not plan_sha256:
        raise ValueError("Archive payload missing plan_sha256")
    has_archive_sha = "archive_sha256" in archive
    if has_archive_sha:
        expected_arch_sha = str(archive.get("archive_sha256") or "").strip()
        if not expected_arch_sha:
            raise ValueError("Archive payload has empty archive_sha256")
        actual_arch_sha = compute_archive_sha256(archive)
        if expected_arch_sha != actual_arch_sha:
            raise ValueError(
                f"Archive integrity digest mismatch: expected {expected_arch_sha}, computed {actual_arch_sha}"
            )
    elif expected_plan is None:
        raise ValueError(
            "Archive payload missing archive_sha256; provide --plan to verify legacy archives"
        )

    raw_merged_shas = archive.get("merged_plan_sha256s")
    merged_shas_set: set[str] = set()
    if raw_merged_shas is not None:
        if not isinstance(raw_merged_shas, list) or not all(
            isinstance(x, str) and x.strip() for x in raw_merged_shas
        ):
            raise ValueError("Archive payload has invalid merged_plan_sha256s")
        merged_shas_set = {x.strip() for x in raw_merged_shas}
        if plan_sha256 not in merged_shas_set:
            raise ValueError("Archive payload plan_sha256 is not present in merged_plan_sha256s")
    known_plan_shas = {plan_sha256} | merged_shas_set
    is_multi_plan_archive = len(known_plan_shas) > 1

    expected_plans: list[Mapping[str, Any]] = []
    if expected_plan is not None:
        if isinstance(expected_plan, Mapping):
            expected_plans = [expected_plan]
        elif isinstance(expected_plan, Sequence) and not isinstance(expected_plan, (str, bytes)):
            if not expected_plan:
                raise ValueError("expected_plan sequence must not be empty")
            expected_plans = list(expected_plan)
        else:
            raise ValueError(
                "expected_plan must be a plan JSON object or sequence of plan JSON objects"
            )

    rows = archive.get("rows")
    if not isinstance(rows, list):
        raise ValueError("Archive payload missing rows list")

    raw_skipped_drifted = archive.get("skipped_drifted_ids") or []
    if not isinstance(raw_skipped_drifted, list) or not all(
        isinstance(x, str) and x.strip() for x in raw_skipped_drifted
    ):
        raise ValueError("Archive payload has invalid skipped_drifted_ids")
    skipped_drifted_set = {x.strip() for x in raw_skipped_drifted}

    required_str_fields = (
        "automation_id",
        "user_id",
        "original_instruction_sha256",
        "original_additional_context_sha256",
        "target_instruction_sha256",
        "target_additional_context_sha256",
    )
    by_auto_id: dict[str, Mapping[str, Any]] = {}
    for idx, rec in enumerate(rows):
        if not isinstance(rec, Mapping):
            raise ValueError(f"Archive row[{idx}] must be a JSON object")
        for field in required_str_fields:
            val = rec.get(field)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"Archive row[{idx}] missing required field {field!r}")
        if "original_instruction" not in rec or not isinstance(rec["original_instruction"], str):
            raise ValueError(f"Archive row[{idx}] missing string 'original_instruction'")
        if "target_instruction" not in rec or not isinstance(rec["target_instruction"], str):
            raise ValueError(f"Archive row[{idx}] missing string 'target_instruction'")
        if "original_additional_context" not in rec:
            raise ValueError(f"Archive row[{idx}] missing 'original_additional_context'")
        if "target_additional_context" not in rec:
            raise ValueError(f"Archive row[{idx}] missing 'target_additional_context'")
        rec_plan_id = rec.get("plan_id")
        if rec_plan_id is not None and str(rec_plan_id) != plan_id:
            raise ValueError(
                f"Archive row[{idx}] plan_id {rec_plan_id!r} does not match archive plan_id {plan_id!r}"
            )

        auto_id = str(rec["automation_id"]).strip()
        if auto_id in by_auto_id:
            raise ValueError(f"Duplicate automation_id {auto_id!r} in archive rows")
        if auto_id in skipped_drifted_set:
            raise ValueError(f"Automation {auto_id!r} appears in both archive rows and skipped_drifted_ids")
        by_auto_id[auto_id] = rec

        if instruction_sha256(rec["original_instruction"]) != rec["original_instruction_sha256"]:
            raise ValueError(
                f"Archive row {auto_id} original_instruction digest mismatch (corrupted archive)"
            )
        if (
            additional_context_sha256(rec["original_additional_context"])
            != rec["original_additional_context_sha256"]
        ):
            raise ValueError(
                f"Archive row {auto_id} original_additional_context digest mismatch (corrupted archive)"
            )
        if instruction_sha256(rec["target_instruction"]) != rec["target_instruction_sha256"]:
            raise ValueError(
                f"Archive row {auto_id} target_instruction digest mismatch (corrupted archive)"
            )
        if (
            additional_context_sha256(rec["target_additional_context"])
            != rec["target_additional_context_sha256"]
        ):
            raise ValueError(
                f"Archive row {auto_id} target_additional_context digest mismatch (corrupted archive)"
            )

    computed_record_set_sha = compute_record_set_sha256(plan_id, list(by_auto_id.values()))
    if "record_set_sha256" in archive:
        expected_rec_set_sha = str(archive.get("record_set_sha256") or "").strip()
        if not expected_rec_set_sha:
            raise ValueError("Archive payload has empty record_set_sha256")
        if expected_rec_set_sha != computed_record_set_sha:
            raise ValueError(
                f"Archive record_set_sha256 mismatch: expected {expected_rec_set_sha}, "
                f"computed {computed_record_set_sha}"
            )

    if expected_plans:
        exp_plan_shas: set[str] = set()
        plan_by_id: dict[str, dict[str, Any]] = {}
        all_plan_by_id: dict[str, Mapping[str, Any]] = {}
        for exp_p in expected_plans:
            confirmed_p, _, _, _ = _validate_plan_payload(exp_p)
            exp_plan_id = str(exp_p.get("plan_id") or "").strip()
            if plan_id != exp_plan_id:
                raise RuntimeError(
                    f"Existing archive plan_id mismatch: archive={plan_id!r} vs plan={exp_plan_id!r}"
                )
            exp_plan_shas.add(compute_plan_sha256(exp_p))
            for row in confirmed_p:
                aid = row["automation_id"]
                if aid in plan_by_id:
                    prev = plan_by_id[aid]
                    if str(prev["user_id"]).strip() != str(row["user_id"]).strip() or any(
                        prev[k] != row[k]
                        for k in (
                            "original_instruction_sha256",
                            "original_additional_context_sha256",
                            "target_instruction_sha256",
                            "target_additional_context_sha256",
                        )
                    ):
                        raise RuntimeError(
                            f"Conflicting confirmed plan definitions for automation {aid}"
                        )
                else:
                    plan_by_id[aid] = row
            for raw_row in exp_p.get("rows", []):
                if not isinstance(raw_row, Mapping):
                    continue
                aid = str(raw_row.get("automation_id") or "").strip()
                if not aid:
                    continue
                if aid in all_plan_by_id:
                    prev_raw = all_plan_by_id[aid]
                    if str(prev_raw.get("user_id") or "").strip() != str(
                        raw_row.get("user_id") or ""
                    ).strip():
                        raise RuntimeError(f"Conflicting plan row user_id for automation {aid}")
                    for k in (
                        "original_instruction_sha256",
                        "original_additional_context_sha256",
                    ):
                        prev_v = str(prev_raw.get(k) or "").strip()
                        cur_v = str(raw_row.get(k) or "").strip()
                        if prev_v and cur_v and prev_v != cur_v:
                            raise RuntimeError(f"Conflicting plan row {k} for automation {aid}")
                else:
                    all_plan_by_id[aid] = raw_row

        accounted_ids = set(by_auto_id.keys()) | skipped_drifted_set
        confirmed_ids = set(plan_by_id.keys())
        missing = sorted(confirmed_ids - accounted_ids)
        extra = sorted(accounted_ids - confirmed_ids)
        all_provided_shas_known = exp_plan_shas.issubset(known_plan_shas)
        non_drifted_confirmed_rows = [
            row for aid, row in plan_by_id.items() if aid not in skipped_drifted_set
        ]
        expected_record_set_sha = compute_record_set_sha256(plan_id, non_drifted_confirmed_rows)
        matches_full_record_set = (
            not missing
            and not extra
            and expected_record_set_sha == computed_record_set_sha
        )

        if not has_archive_sha:
            if len(expected_plans) != 1 or exp_plan_shas != {plan_sha256}:
                raise RuntimeError(
                    f"Existing archive plan_id/plan_sha256 mismatch: "
                    f"archive=({plan_id}, {plan_sha256}) vs plan=({plan_id}, {sorted(exp_plan_shas)})"
                )
            if missing or extra:
                raise RuntimeError(
                    f"Existing archive record set does not match plan rows "
                    f"(missing={missing}, extra={extra})"
                )
        elif not allow_subset_merge:
            if not is_multi_plan_archive:
                if not all_provided_shas_known:
                    raise RuntimeError(
                        f"Existing archive plan_id/plan_sha256 mismatch: "
                        f"archive=({plan_id}, {plan_sha256}) vs plan=({plan_id}, {sorted(exp_plan_shas)})"
                    )
                if missing or extra:
                    raise RuntimeError(
                        f"Existing archive record set does not match plan rows "
                        f"(missing={missing}, extra={extra})"
                    )
                if expected_record_set_sha != computed_record_set_sha:
                    raise RuntimeError(
                        "Existing archive record_set_sha256 mismatch against plan"
                    )
            else:
                if all_provided_shas_known:
                    if missing or (extra and exp_plan_shas == known_plan_shas):
                        raise RuntimeError(
                            f"Existing archive record set does not match plan rows "
                            f"(missing={missing}, extra={extra})"
                        )
                    if not extra and expected_record_set_sha != computed_record_set_sha:
                        raise RuntimeError(
                            "Existing archive record_set_sha256 mismatch against plan"
                        )
                elif not matches_full_record_set:
                    raise RuntimeError(
                        f"Existing archive plan_id/plan_sha256 mismatch: "
                        f"archive=({plan_id}, {sorted(known_plan_shas)}) vs "
                        f"plan=({plan_id}, {sorted(exp_plan_shas)}); "
                        f"record set (missing={missing}, extra={extra})"
                    )
        elif all_provided_shas_known:
            if missing or (extra and not is_multi_plan_archive):
                raise RuntimeError(
                    f"Existing archive record set does not match plan rows "
                    f"(missing={missing}, extra={extra})"
                )
            if not extra and expected_record_set_sha != computed_record_set_sha:
                raise RuntimeError(
                    "Existing archive record_set_sha256 mismatch against plan"
                )

        for auto_id, arch_row in by_auto_id.items():
            if auto_id in plan_by_id:
                plan_row = plan_by_id[auto_id]
                if str(arch_row["user_id"]).strip() != str(plan_row["user_id"]).strip():
                    raise RuntimeError(
                        f"Existing archive row {auto_id} user_id mismatch against plan"
                    )
                for digest_key in (
                    "original_instruction_sha256",
                    "original_additional_context_sha256",
                    "target_instruction_sha256",
                    "target_additional_context_sha256",
                ):
                    if arch_row[digest_key] != plan_row[digest_key]:
                        raise RuntimeError(
                            f"Existing archive row {auto_id} {digest_key} mismatch against plan"
                        )
            elif auto_id in all_plan_by_id:
                raw_row = all_plan_by_id[auto_id]
                if str(arch_row["user_id"]).strip() != str(raw_row.get("user_id") or "").strip():
                    raise RuntimeError(
                        f"Existing archive row {auto_id} user_id mismatch against plan"
                    )
                for digest_key in (
                    "original_instruction_sha256",
                    "original_additional_context_sha256",
                ):
                    exp_val = str(raw_row.get(digest_key) or "").strip()
                    if exp_val and arch_row[digest_key] != exp_val:
                        raise RuntimeError(
                            f"Existing archive row {auto_id} {digest_key} mismatch against plan"
                        )

    return sorted(rows, key=lambda r: str(r["automation_id"]))


# ---------------------------------------------------------------------------
# Database operations: --plan, --apply, --rollback
# ---------------------------------------------------------------------------


async def run_plan_command(
    out_path: Path,
    *,
    conn: Any = None,
) -> dict[str, Any]:
    """Read-only scan of ``automations`` to generate a reviewable migration plan."""
    async with get_db_connection(conn) as db_conn:
        async with db_conn.transaction():
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SET TRANSACTION READ ONLY")
                await cur.execute(
                    """
                    SELECT automation_id, user_id, workspace_id, name, status,
                           config_version, active_version, instruction,
                           additional_context, deleted_at
                    FROM automations
                    WHERE deleted_at IS NULL
                    ORDER BY automation_id
                    """
                )
                rows = await cur.fetchall()
    plan = plan_migration_from_rows(rows)
    _atomic_write_json_0600(out_path, plan)
    return plan


def _persist_merged_archive(
    archive_path: Path,
    *,
    plan: Mapping[str, Any],
    plan_id: str,
    plan_sha256: str,
    new_archive_records: Sequence[Mapping[str, Any]],
    skipped_drifted_rows: Sequence[Mapping[str, Any]],
    ts: str,
) -> dict[str, Any]:
    """Read existing archive (if any), merge new records without overwriting existing ones,
    recompute ``archive_sha256``, validate, and atomically replace ``archive_path`` (``0600``)."""
    disk_archive: Mapping[str, Any] | None = None
    merged_by_id: dict[str, dict[str, Any]] = {}
    existing_skipped_drifted: set[str] = set()
    merged_plan_shas: set[str] = {plan_sha256}

    if archive_path.exists():
        disk_archive = json.loads(archive_path.read_text(encoding="utf-8"))
        disk_rows = _validate_archive_payload(
            disk_archive,
            expected_plan=plan,
            allow_subset_merge=True,
        )
        for rec in disk_rows:
            merged_by_id[str(rec["automation_id"]).strip()] = copy.deepcopy(dict(rec))
        existing_skipped_drifted = {
            str(x).strip()
            for x in (disk_archive.get("skipped_drifted_ids") or [])
            if isinstance(x, str) and x.strip()
        }
        prev_plan_sha = str(disk_archive.get("plan_sha256") or "").strip()
        if prev_plan_sha:
            merged_plan_shas.add(prev_plan_sha)
        for prev_sha in disk_archive.get("merged_plan_sha256s") or []:
            if isinstance(prev_sha, str) and prev_sha.strip():
                merged_plan_shas.add(prev_sha.strip())

    for rec in new_archive_records:
        aid = str(rec["automation_id"]).strip()
        if aid not in merged_by_id:
            merged_by_id[aid] = copy.deepcopy(dict(rec))

    current_drifted_ids = {str(r["automation_id"]).strip() for r in skipped_drifted_rows}
    merged_skipped_drifted = sorted(
        (existing_skipped_drifted | current_drifted_ids) - set(merged_by_id.keys())
    )
    merged_rows = sorted(
        merged_by_id.values(),
        key=lambda r: str(r["automation_id"]),
    )
    archive_payload: dict[str, Any] = {
        "schema_version": 1,
        "plan_id": plan_id,
        "plan_sha256": plan_sha256,
        "archived_at": (
            str(disk_archive["archived_at"])
            if disk_archive is not None and isinstance(disk_archive.get("archived_at"), str)
            else ts
        ),
        "skipped_drifted_ids": merged_skipped_drifted,
        "rows": merged_rows,
    }
    if disk_archive is not None:
        archive_payload["updated_at"] = ts
    if len(merged_plan_shas) > 1:
        archive_payload["merged_plan_sha256s"] = sorted(merged_plan_shas)
    archive_payload["record_set_sha256"] = compute_record_set_sha256(plan_id, merged_rows)
    archive_payload["archive_sha256"] = compute_archive_sha256(archive_payload)
    _validate_archive_payload(
        archive_payload,
        expected_plan=plan,
        allow_subset_merge=True,
    )
    _atomic_write_json_0600(archive_path, archive_payload)
    return archive_payload


async def apply_migration_plan(
    plan: Mapping[str, Any],
    *,
    archive_dir: Path = DEFAULT_ARCHIVE_DIR,
    conn: Any = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Apply ONLY confirmed (``decision == 'apply'``) rows from a reviewed plan.

    Serializes execution via a non-blocking exclusive ``fcntl.flock`` in ``archive_dir``.
    Rows whose live DB dual-field SHA-256 digests differ from the plan's original digests
    are skipped and reported in ``skipped_drifted_rows``; if a previously skipped row
    later returns to the plan's original values, a retry merges its pre-change record into
    the existing archive without overwriting other tasks' records and applies it normally.
    """
    actionable_rows, unconfirmed_ids, declined_ids, no_change_ids = _validate_plan_payload(plan)
    with _exclusive_migration_lock(archive_dir):
        return await _apply_migration_plan_locked(
            plan,
            actionable_rows=actionable_rows,
            unconfirmed_ids=unconfirmed_ids,
            declined_ids=declined_ids,
            no_change_ids=no_change_ids,
            archive_dir=archive_dir,
            conn=conn,
            now_iso=now_iso,
        )


async def _apply_migration_plan_locked(
    plan: Mapping[str, Any],
    *,
    actionable_rows: list[dict[str, Any]],
    unconfirmed_ids: list[str],
    declined_ids: list[str],
    no_change_ids: list[str],
    archive_dir: Path,
    conn: Any,
    now_iso: str | None,
) -> dict[str, Any]:
    plan_id = str(plan["plan_id"]).strip()
    plan_sha256 = compute_plan_sha256(plan)
    archive_path = archive_dir / f"automation-instructions-b4-archive-{plan_id}.json"
    receipt_path = archive_dir / f"automation-instructions-b4-receipt-{plan_id}.json"
    ts = now_iso or _utc_now_iso()

    existing_archive_by_id: dict[str, Mapping[str, Any]] = {}
    archive_reused = False
    if archive_path.exists():
        raw_existing_archive = json.loads(archive_path.read_text(encoding="utf-8"))
        try:
            validated_rows = _validate_archive_payload(
                raw_existing_archive,
                expected_plan=plan,
                allow_subset_merge=True,
            )
        except (ValueError, RuntimeError) as exc:
            raise RuntimeError(
                f"Existing archive {archive_path} failed integrity validation: {exc}"
            ) from exc
        existing_archive_by_id = {str(r["automation_id"]).strip(): r for r in validated_rows}
        archive_reused = True

    updated_ids: list[str] = []
    skipped_already_migrated_ids: list[str] = []
    skipped_drifted_rows: list[dict[str, Any]] = []
    verified_rows: list[dict[str, Any]] = []
    written_archive_path: str | None = str(archive_path) if archive_reused else None

    if actionable_rows:
        async with get_db_connection(conn) as db_conn:
            async with db_conn.transaction():
                # 1. Lock user_preferences in deterministic sorted user_id order first
                pref_by_user: dict[str, dict[str, Any]] = {}
                for uid in sorted({r["user_id"] for r in actionable_rows}):
                    pref_by_user[uid] = await lock_and_fetch_user_preferences_for_snapshot(
                        uid,
                        conn=db_conn,
                        notify_storage_mode="legacy",
                    )

                # 2. Lock confirmed automation rows in deterministic automation_id order
                to_apply: list[tuple[dict[str, Any], dict[str, Any]]] = []
                archive_records: list[dict[str, Any]] = []

                async with db_conn.cursor(row_factory=dict_row) as cur:
                    for item in actionable_rows:
                        auto_id = item["automation_id"]
                        uid = item["user_id"]
                        await cur.execute(
                            """
                            SELECT *
                            FROM automations
                            WHERE automation_id = %s AND user_id = %s AND deleted_at IS NULL
                            FOR UPDATE
                            """,
                            (auto_id, uid),
                        )
                        locked = await cur.fetchone()
                        if not locked:
                            skipped_drifted_rows.append(
                                {
                                    "automation_id": auto_id,
                                    "workspace_id": item["workspace_id"],
                                    "name": item["name"],
                                    "reason": "row_missing_or_deleted",
                                }
                            )
                            continue

                        locked_dict = dict(locked)
                        cur_cv = int(locked_dict.get("config_version") or 1)
                        cur_av = int(locked_dict.get("active_version") or 1)
                        cur_inst_sha = instruction_sha256(locked_dict.get("instruction"))
                        cur_ctx_sha = additional_context_sha256(
                            locked_dict.get("additional_context")
                        )

                        # Idempotent retry: already equals target dual-field digests + apply audit entry
                        if (
                            cur_inst_sha == item["target_instruction_sha256"]
                            and cur_ctx_sha == item["target_additional_context_sha256"]
                            and _has_audit_plan_entry(
                                locked_dict.get("audit_history"),
                                action=APPLY_ACTION,
                                plan_id=plan_id,
                            )
                        ):
                            skipped_already_migrated_ids.append(auto_id)
                            continue

                        # Digest verification: apply ONLY when current DB dual-field digests match plan originals
                        if (
                            cur_inst_sha == item["original_instruction_sha256"]
                            and cur_ctx_sha == item["original_additional_context_sha256"]
                        ):
                            to_apply.append((item, locked_dict))
                            archive_records.append(
                                {
                                    "plan_id": plan_id,
                                    "automation_id": auto_id,
                                    "user_id": uid,
                                    "workspace_id": _normalize_optional_id(
                                        locked_dict.get("workspace_id")
                                    ),
                                    "name": str(locked_dict.get("name") or item.get("name") or ""),
                                    "pre_config_version": cur_cv,
                                    "pre_active_version": cur_av,
                                    "pre_audit_history": copy.deepcopy(
                                        locked_dict.get("audit_history") or []
                                    ),
                                    "original_instruction": str(
                                        locked_dict.get("instruction") or ""
                                    ),
                                    "original_instruction_sha256": cur_inst_sha,
                                    "original_additional_context": copy.deepcopy(
                                        locked_dict.get("additional_context")
                                    ),
                                    "original_additional_context_sha256": cur_ctx_sha,
                                    "target_instruction": item["target_instruction"],
                                    "target_instruction_sha256": item["target_instruction_sha256"],
                                    "target_additional_context": copy.deepcopy(
                                        item["target_additional_context"]
                                    ),
                                    "target_additional_context_sha256": item[
                                        "target_additional_context_sha256"
                                    ],
                                }
                            )
                        else:
                            skipped_drifted_rows.append(
                                {
                                    "automation_id": auto_id,
                                    "workspace_id": _normalize_optional_id(
                                        locked_dict.get("workspace_id")
                                    ),
                                    "name": str(locked_dict.get("name") or item.get("name") or ""),
                                    "reason": "digest_mismatch",
                                    "instruction_matches_original": (
                                        cur_inst_sha == item["original_instruction_sha256"]
                                    ),
                                    "additional_context_matches_original": (
                                        cur_ctx_sha == item["original_additional_context_sha256"]
                                    ),
                                }
                            )

                    # 3. Persist (read-merge-atomic-replace) or verify pre-change archive BEFORE any UPDATE
                    unarchived_already_migrated = [
                        aid
                        for aid in skipped_already_migrated_ids
                        if aid not in existing_archive_by_id
                    ]
                    if unarchived_already_migrated:
                        raise RuntimeError(
                            f"Refusing apply retry without existing pre-change archive {archive_path} "
                            f"covering already-migrated row(s): {sorted(unarchived_already_migrated)}"
                        )

                    new_archive_records = [
                        rec
                        for rec in archive_records
                        if str(rec["automation_id"]).strip() not in existing_archive_by_id
                    ]
                    if new_archive_records:
                        _persist_merged_archive(
                            archive_path,
                            plan=plan,
                            plan_id=plan_id,
                            plan_sha256=plan_sha256,
                            new_archive_records=new_archive_records,
                            skipped_drifted_rows=skipped_drifted_rows,
                            ts=ts,
                        )
                        written_archive_path = str(archive_path)

                    # 4. Apply updates with history & version tracking
                    for item, locked_dict in to_apply:
                        auto_id = item["automation_id"]
                        uid = item["user_id"]
                        update_fields = {
                            "instruction": item["target_instruction"],
                            "additional_context": copy.deepcopy(item["target_additional_context"]),
                        }
                        extra_hist_cols, is_noop = await prepare_update_history_columns(
                            locked_dict,
                            update_fields,
                            actor_user_id=OPS_ACTOR_USER_ID,
                            action=APPLY_ACTION,
                            expected_config_version=int(locked_dict.get("config_version") or 1),
                            skip_if_unchanged=False,
                            pref_row=pref_by_user.get(uid, {}),
                            changed_at_iso=ts,
                            conn=db_conn,
                        )
                        if is_noop or not extra_hist_cols:
                            raise RuntimeError(
                                f"Unexpected noop history computation for automation {auto_id}"
                            )
                        audit_history = extra_hist_cols["audit_history"]
                        if isinstance(audit_history, list) and audit_history:
                            audit_history[-1]["migration_plan_id"] = plan_id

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
                            WHERE automation_id = %s AND user_id = %s AND deleted_at IS NULL
                            """,
                            (
                                update_fields["instruction"],
                                Json(update_fields["additional_context"])
                                if update_fields["additional_context"] is not None
                                else None,
                                extra_hist_cols["config_version"],
                                extra_hist_cols["active_version"],
                                extra_hist_cols["updated_by"],
                                Json(audit_history),
                                auto_id,
                                uid,
                            ),
                        )
                        if cur.rowcount != 1:
                            raise RuntimeError(
                                f"Expected rowcount=1 updating {auto_id}, got {cur.rowcount}"
                            )
                        updated_ids.append(auto_id)

                    accounted = (
                        len(updated_ids)
                        + len(skipped_already_migrated_ids)
                        + len(skipped_drifted_rows)
                    )
                    if accounted != len(actionable_rows):
                        raise RuntimeError(
                            f"Row count invariant violated: accounted={accounted} != "
                            f"confirmed_actionable={len(actionable_rows)}"
                        )

            # 5. Post-commit read-back verification for migrated rows
            migrated_id_set = set(updated_ids) | set(skipped_already_migrated_ids)
            if migrated_id_set:
                async with db_conn.cursor(row_factory=dict_row) as cur:
                    for item in actionable_rows:
                        auto_id = item["automation_id"]
                        if auto_id not in migrated_id_set:
                            continue
                        uid = item["user_id"]
                        await cur.execute(
                            """
                            SELECT automation_id, config_version, active_version,
                                   instruction, additional_context
                            FROM automations
                            WHERE automation_id = %s AND user_id = %s AND deleted_at IS NULL
                            """,
                            (auto_id, uid),
                        )
                        persisted = await cur.fetchone()
                        if not persisted:
                            raise RuntimeError(
                                f"Post-commit verification failed: {auto_id} missing"
                            )
                        got_inst_sha = instruction_sha256(persisted.get("instruction"))
                        got_ctx_sha = additional_context_sha256(
                            persisted.get("additional_context")
                        )
                        if (
                            got_inst_sha != item["target_instruction_sha256"]
                            or got_ctx_sha != item["target_additional_context_sha256"]
                        ):
                            raise RuntimeError(
                                f"Post-commit digest mismatch for {auto_id}: "
                                f"inst={got_inst_sha}, ctx={got_ctx_sha}"
                            )
                        verified_rows.append(
                            {
                                "automation_id": auto_id,
                                "config_version": int(persisted.get("config_version") or 1),
                                "instruction_sha256": got_inst_sha,
                                "additional_context_sha256": got_ctx_sha,
                            }
                        )

    receipt: dict[str, Any] = {
        "schema_version": 1,
        "plan_id": plan_id,
        "plan_sha256": plan_sha256,
        "applied_at": ts,
        "archive_path": written_archive_path,
        "archive_reused": archive_reused,
        "total_in_plan": len(plan["rows"]),
        "total_confirmed": len(actionable_rows) + len(no_change_ids),
        "updated_count": len(updated_ids),
        "skipped_already_migrated_count": len(skipped_already_migrated_ids),
        "skipped_drifted_count": len(skipped_drifted_rows),
        "skipped_unconfirmed_count": len(unconfirmed_ids),
        "skipped_declined_count": len(declined_ids),
        "skipped_no_change_count": len(no_change_ids),
        "updated_automation_ids": updated_ids,
        "skipped_automation_ids": skipped_already_migrated_ids,
        "skipped_drifted_rows": skipped_drifted_rows,
        "skipped_unconfirmed_ids": unconfirmed_ids,
        "skipped_declined_ids": declined_ids,
        "skipped_no_change_ids": no_change_ids,
        "verified_rows": verified_rows,
    }
    _atomic_write_json_0600(receipt_path, receipt)
    return receipt


def _load_expected_plan_arg(
    expected_plan: Mapping[str, Any]
    | Path
    | str
    | Sequence[Mapping[str, Any] | Path | str]
    | None,
) -> Mapping[str, Any] | list[Mapping[str, Any]] | None:
    if expected_plan is None:
        return None
    if isinstance(expected_plan, (str, os.PathLike)):
        return json.loads(Path(expected_plan).read_text(encoding="utf-8"))
    if isinstance(expected_plan, Mapping):
        return expected_plan
    if isinstance(expected_plan, Sequence):
        loaded: list[Mapping[str, Any]] = []
        for item in expected_plan:
            if isinstance(item, (str, os.PathLike)):
                loaded.append(json.loads(Path(item).read_text(encoding="utf-8")))
            elif isinstance(item, Mapping):
                loaded.append(item)
            else:
                raise ValueError(
                    "expected_plan sequence entries must be plan JSON objects or file paths"
                )
        return loaded
    raise ValueError("expected_plan must be a plan JSON object, file path, or sequence thereof")


async def rollback_migration_archive(
    archive: Mapping[str, Any] | Path | str,
    *,
    expected_plan: Mapping[str, Any]
    | Path
    | str
    | Sequence[Mapping[str, Any] | Path | str]
    | None = None,
    report_dir: Path = DEFAULT_ARCHIVE_DIR,
    lock_dir: Path | None = None,
    conn: Any = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Rollback ONLY ``instruction`` & ``additional_context`` based strictly on field digests.

    Serializes execution via a non-blocking exclusive ``fcntl.flock`` in ``lock_dir``
    (defaulting to ``Path(archive).resolve().parent`` when ``archive`` is a file path,
    otherwise ``report_dir``; CLI passes the archive file's directory so ``--apply`` and
    ``--rollback`` share one lock). When ``archive`` (or ``expected_plan``) is passed as a
    path, it is read ONLY AFTER acquiring the exclusive lock so rollback always observes
    the latest committed archive snapshot. Ignores ``config_version`` drift (e.g. if a user
    renamed the task or changed its cron/model/status during the observation window) so
    user edits to other fields are preserved while untouched migrated dual fields are
    restored to archive originals. Rows where the user modified either ``instruction`` or
    ``additional_context`` keep the user's current version and are listed in
    ``rollback-report-<plan_id>.json``.
    """
    is_archive_path = isinstance(archive, (str, os.PathLike))
    effective_lock_dir = (
        lock_dir
        if lock_dir is not None
        else (Path(archive).resolve().parent if is_archive_path else report_dir)
    )
    with _exclusive_migration_lock(effective_lock_dir):
        archive_payload = (
            json.loads(Path(archive).read_text(encoding="utf-8"))
            if is_archive_path
            else archive
        )
        resolved_expected_plan = _load_expected_plan_arg(expected_plan)
        return await _rollback_migration_archive_locked(
            archive_payload,
            expected_plan=resolved_expected_plan,
            report_dir=report_dir,
            conn=conn,
            now_iso=now_iso,
        )


async def _rollback_migration_archive_locked(
    archive: Mapping[str, Any],
    *,
    expected_plan: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    report_dir: Path,
    conn: Any,
    now_iso: str | None,
) -> dict[str, Any]:
    archived_rows = _validate_archive_payload(archive, expected_plan=expected_plan)
    plan_id = str(archive["plan_id"]).strip()
    ts = now_iso or _utc_now_iso()
    report_path = report_dir / f"rollback-report-{plan_id}.json"

    restored_rows: list[dict[str, Any]] = []
    skipped_already_restored: list[dict[str, Any]] = []
    skipped_user_modified: list[dict[str, Any]] = []
    skipped_deleted: list[dict[str, Any]] = []
    report: dict[str, Any] | None = None

    async with get_db_connection(conn) as db_conn:
        async with db_conn.transaction():
            # 1. Lock user_preferences first in deterministic sorted user_id order
            pref_by_user: dict[str, dict[str, Any]] = {}
            for uid in sorted({str(r["user_id"]) for r in archived_rows}):
                pref_by_user[uid] = await lock_and_fetch_user_preferences_for_snapshot(
                    uid,
                    conn=db_conn,
                    notify_storage_mode="legacy",
                )

            # 2. Lock each surviving automation row and judge strictly by dual-field digests
            async with db_conn.cursor(row_factory=dict_row) as cur:
                for rec in archived_rows:
                    auto_id = str(rec["automation_id"])
                    uid = str(rec["user_id"])
                    await cur.execute(
                        """
                        SELECT *
                        FROM automations
                        WHERE automation_id = %s AND user_id = %s AND deleted_at IS NULL
                        FOR UPDATE
                        """,
                        (auto_id, uid),
                    )
                    locked = await cur.fetchone()
                    if not locked:
                        skipped_deleted.append(
                            {
                                "automation_id": auto_id,
                                "workspace_id": _normalize_optional_id(rec.get("workspace_id")),
                                "name": str(rec.get("name") or ""),
                                "reason": "deleted_or_missing",
                            }
                        )
                        continue

                    locked_dict = dict(locked)
                    cur_inst_sha = instruction_sha256(locked_dict.get("instruction"))
                    cur_ctx_sha = additional_context_sha256(
                        locked_dict.get("additional_context")
                    )
                    cur_name = str(locked_dict.get("name") or rec.get("name") or "")
                    cur_ws = _normalize_optional_id(locked_dict.get("workspace_id"))

                    # Idempotent retry: already equals original dual-field digests + rollback audit
                    if (
                        cur_inst_sha == rec["original_instruction_sha256"]
                        and cur_ctx_sha == rec["original_additional_context_sha256"]
                        and _has_audit_plan_entry(
                            locked_dict.get("audit_history"),
                            action=ROLLBACK_ACTION,
                            plan_id=plan_id,
                        )
                    ):
                        skipped_already_restored.append(
                            {
                                "automation_id": auto_id,
                                "workspace_id": cur_ws,
                                "name": cur_name,
                            }
                        )
                        continue

                    # Digest-only check: BOTH fields still equal migrated target digests
                    # (ignoring any config_version bump from other field edits)
                    if (
                        cur_inst_sha == rec["target_instruction_sha256"]
                        and cur_ctx_sha == rec["target_additional_context_sha256"]
                    ):
                        restore_fields = {
                            "instruction": rec["original_instruction"],
                            "additional_context": copy.deepcopy(
                                rec["original_additional_context"]
                            ),
                        }
                        extra_hist_cols, is_noop = await prepare_update_history_columns(
                            locked_dict,
                            restore_fields,
                            actor_user_id=OPS_ACTOR_USER_ID,
                            action=ROLLBACK_ACTION,
                            expected_config_version=None,
                            skip_if_unchanged=False,
                            pref_row=pref_by_user.get(uid, {}),
                            changed_at_iso=ts,
                            conn=db_conn,
                        )
                        if is_noop or not extra_hist_cols:
                            raise RuntimeError(
                                f"Unexpected noop rollback history computation for {auto_id}"
                            )
                        audit_history = extra_hist_cols["audit_history"]
                        if isinstance(audit_history, list) and audit_history:
                            audit_history[-1]["migration_plan_id"] = plan_id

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
                            WHERE automation_id = %s AND user_id = %s AND deleted_at IS NULL
                            """,
                            (
                                restore_fields["instruction"],
                                Json(restore_fields["additional_context"])
                                if restore_fields["additional_context"] is not None
                                else None,
                                extra_hist_cols["config_version"],
                                extra_hist_cols["active_version"],
                                extra_hist_cols["updated_by"],
                                Json(audit_history),
                                auto_id,
                                uid,
                            ),
                        )
                        if cur.rowcount != 1:
                            raise RuntimeError(
                                f"Expected rowcount=1 rolling back {auto_id}, got {cur.rowcount}"
                            )
                        restored_rows.append(
                            {
                                "automation_id": auto_id,
                                "workspace_id": cur_ws,
                                "name": cur_name,
                                "new_config_version": extra_hist_cols["config_version"],
                            }
                        )
                        continue

                    modified_fields: list[str] = []
                    if cur_inst_sha != rec["target_instruction_sha256"]:
                        modified_fields.append("instruction")
                    if cur_ctx_sha != rec["target_additional_context_sha256"]:
                        modified_fields.append("additional_context")
                    skipped_user_modified.append(
                        {
                            "automation_id": auto_id,
                            "workspace_id": cur_ws,
                            "name": cur_name,
                            "modified_fields": modified_fields,
                        }
                    )

            accounted = (
                len(restored_rows)
                + len(skipped_already_restored)
                + len(skipped_user_modified)
                + len(skipped_deleted)
            )
            if accounted != len(archived_rows):
                raise RuntimeError(
                    f"Rollback row count invariant violated: accounted={accounted} != archived={len(archived_rows)}"
                )
            report = {
                "schema_version": 1,
                "plan_id": plan_id,
                "rolled_back_at": ts,
                "report_path": str(report_path),
                "total_archived": len(archived_rows),
                "restored_count": len(restored_rows),
                "skipped_already_restored_count": len(skipped_already_restored),
                "skipped_user_modified_count": len(skipped_user_modified),
                "skipped_deleted_count": len(skipped_deleted),
                "restored_rows": restored_rows,
                "skipped_already_restored": skipped_already_restored,
                "skipped_user_modified": skipped_user_modified,
                "skipped_deleted": skipped_deleted,
            }
            json.dumps(report, indent=2, ensure_ascii=False)

    assert report is not None
    _atomic_write_json_0600(report_path, report)
    return report


async def verify_plan_unapplied(
    plans: Sequence[Mapping[str, Any]],
    *,
    conn: Any = None,
) -> dict[str, Any]:
    """Read-only verification that none of the actionable rows in ``plans`` were applied to PostgreSQL.

    Used during rollback when ``handoff-journal.json`` recorded ``automation_migration_state=pending``
    but ``--apply`` was interrupted before persisting an archive or receipt file.
    """
    if not plans:
        raise ValueError("verify_plan_unapplied requires at least one plan payload")
    validated_plans: list[tuple[str, list[dict[str, Any]]]] = []
    for plan in plans:
        actionable_rows, _unconfirmed, _declined, _no_change = _validate_plan_payload(plan)
        plan_id = str(plan["plan_id"]).strip()
        validated_plans.append((plan_id, actionable_rows))

    checked_rows = 0
    applied_or_modified: list[dict[str, Any]] = []
    async with get_db_connection(conn) as db_conn:
        async with db_conn.transaction():
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SET TRANSACTION READ ONLY")
                for plan_id, actionable_rows in validated_plans:
                    for item in actionable_rows:
                        checked_rows += 1
                        auto_id = item["automation_id"]
                        uid = item["user_id"]
                        await cur.execute(
                            """
                            SELECT automation_id, user_id, instruction, additional_context, audit_history
                            FROM automations
                            WHERE automation_id = %s AND user_id = %s AND deleted_at IS NULL
                            """,
                            (auto_id, uid),
                        )
                        row = await cur.fetchone()
                        if not row:
                            continue
                        row_dict = dict(row)
                        cur_inst_sha = instruction_sha256(row_dict.get("instruction"))
                        cur_ctx_sha = additional_context_sha256(row_dict.get("additional_context"))
                        has_apply_audit = _has_audit_plan_entry(
                            row_dict.get("audit_history"),
                            action=APPLY_ACTION,
                            plan_id=plan_id,
                        )
                        target_differs = (
                            item["target_instruction_sha256"] != item["original_instruction_sha256"]
                            or item["target_additional_context_sha256"]
                            != item["original_additional_context_sha256"]
                        )
                        matches_target = (
                            target_differs
                            and cur_inst_sha == item["target_instruction_sha256"]
                            and cur_ctx_sha == item["target_additional_context_sha256"]
                        )
                        if has_apply_audit or matches_target:
                            applied_or_modified.append(
                                {
                                    "plan_id": plan_id,
                                    "automation_id": auto_id,
                                    "reason": (
                                        "apply_audit_entry_present"
                                        if has_apply_audit
                                        else "matches_target_digests"
                                    ),
                                }
                            )

    unapplied = len(applied_or_modified) == 0
    return {
        "ok": unapplied,
        "mode": "verify_unapplied",
        "unapplied": unapplied,
        "plan_ids": [pid for pid, _ in validated_plans],
        "checked_rows": checked_rows,
        "applied_or_modified_rows": applied_or_modified,
    }


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Batch 4 dual-field automation instruction & additional_context migration tool (propose + human confirm)."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--plan",
        action="store_true",
        help="Read-only scan of automations to generate a reviewable suggestion plan JSON.",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Apply confirmed rows (decision='apply') from a human-reviewed plan JSON.",
    )
    mode.add_argument(
        "--rollback",
        action="store_true",
        help="Rollback migrated dual fields from an archive JSON (judged strictly by field SHA-256).",
    )
    mode.add_argument(
        "--verify-unapplied",
        action="store_true",
        help="Read-only verification that no confirmed rows from --plan-file have been applied to PostgreSQL.",
    )
    mode.add_argument(
        "--seal-plan",
        action="store_true",
        help="Offline validation of a human-reviewed --plan-file (zero pending rows) and atomic refresh of plan_sha256.",
    )
    mode.add_argument(
        "--verify-plan",
        action="store_true",
        help=(
            "Offline read-only validation of a sealed --plan-file: checks schema_version (1 or 2), "
            "zero pending rows, canonical plan_sha256, and optional expected plan_id/plan_sha256."
        ),
    )
    parser.add_argument(
        "--format-shell",
        action="store_true",
        help="For --verify-plan: emit shell-quoted PLAN_ID=... and PLAN_SHA256=... assignments on stdout.",
    )
    parser.add_argument(
        "--expected-plan-id",
        type=str,
        default=None,
        help="For --verify-plan: require the verified plan_id to match this exact ID.",
    )
    parser.add_argument(
        "--expected-plan-sha256",
        type=str,
        default=None,
        help="For --verify-plan: require the verified plan_sha256 to match this exact SHA-256 digest.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="Output path for --plan JSON.",
    )
    parser.add_argument(
        "--plan-file",
        dest="plan_files",
        action="append",
        type=Path,
        default=None,
        help=(
            "Reviewed plan JSON path for --apply (or optional verification during --rollback; "
            "repeatable during --rollback for merged archives)."
        ),
    )
    parser.add_argument(
        "--archive",
        type=Path,
        help="Archive JSON path for --rollback.",
    )
    parser.add_argument(
        "--archive-dir",
        type=Path,
        default=DEFAULT_ARCHIVE_DIR,
        help=f"Directory for pre-write archives & receipts (default: {DEFAULT_ARCHIVE_DIR}).",
    )
    parser.add_argument(
        "--report-dir",
        type=Path,
        default=DEFAULT_ARCHIVE_DIR,
        help=f"Directory for rollback reports (default: {DEFAULT_ARCHIVE_DIR}).",
    )
    return parser


def _parse_cli_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    # Support `--apply <plan.json>`, `--apply --plan <plan.json>`, `--apply --plan-file <plan.json>`,
    # and `--rollback --archive <arch.json> [--plan <plan.json> ...]`.
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    normalized: list[str] = []
    i = 0
    while i < len(raw_argv):
        tok = raw_argv[i]
        if (
            tok == "--apply"
            and i + 1 < len(raw_argv)
            and not raw_argv[i + 1].startswith("-")
        ):
            normalized.extend(["--apply", "--plan-file", raw_argv[i + 1]])
            i += 2
            continue
        if (
            tok == "--plan"
            and ("--apply" in raw_argv or "--rollback" in raw_argv)
            and i + 1 < len(raw_argv)
            and not raw_argv[i + 1].startswith("-")
        ):
            normalized.extend(["--plan-file", raw_argv[i + 1]])
            i += 2
            continue
        normalized.append(tok)
        i += 1
    parser = _build_arg_parser()
    args = parser.parse_args(normalized)
    args.plan_files = list(args.plan_files or [])
    args.plan_file = args.plan_files[0] if args.plan_files else None
    if args.plan and args.out is None:
        parser.error("--plan requires --out <plan.json>")
    if args.apply:
        if args.plan_file is None:
            parser.error("--apply requires <plan.json> (or --plan <plan.json>)")
        if len(args.plan_files) > 1:
            parser.error("--apply accepts only one plan file")
    if args.rollback and args.archive is None:
        parser.error("--rollback requires --archive <archive.json>")
    if args.verify_unapplied and not args.plan_files:
        parser.error("--verify-unapplied requires at least one --plan-file <plan.json>")
    if args.seal_plan:
        if args.plan_file is None:
            parser.error("--seal-plan requires --plan-file <plan.json>")
        if len(args.plan_files) > 1:
            parser.error("--seal-plan accepts only one --plan-file")
    if args.verify_plan:
        if args.plan_file is None:
            parser.error("--verify-plan requires --plan-file <plan.json>")
        if len(args.plan_files) > 1:
            parser.error("--verify-plan accepts only one --plan-file")
    elif args.format_shell or args.expected_plan_id is not None or args.expected_plan_sha256 is not None:
        parser.error("--format-shell, --expected-plan-id, and --expected-plan-sha256 require --verify-plan")
    return args


def verify_plan_file(
    plan_path: Path,
    *,
    expected_plan_id: str | None = None,
    expected_plan_sha256: str | None = None,
) -> dict[str, Any]:
    """Offline read-only verification of a reviewed & sealed migration plan.

    Verifies:
    - File exists and parses as a JSON object;
    - ``schema_version`` is supported (1 or 2);
    - ``_validate_plan_payload(plan_data)`` passes AND zero rows remain ``"pending"``;
    - ``plan_sha256`` is present and matches ``compute_plan_sha256(plan_data)``;
    - When supplied, ``plan_id`` and ``plan_sha256`` exactly match ``expected_plan_id``
      and ``expected_plan_sha256``.
    """
    p = plan_path.expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f"计划文件不存在: {p}")
    plan_data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(plan_data, dict):
        raise ValueError(f"计划文件根节点必须为 JSON 对象: {p}")
    if plan_data.get("schema_version") not in (1, 2):
        raise ValueError(
            f"计划文件 schema_version 不受支持: {plan_data.get('schema_version')!r}（仅支持 1 或 2）"
        )
    actionable, unconfirmed_ids, declined_ids, no_change_ids = _validate_plan_payload(plan_data)
    if unconfirmed_ids:
        raise ValueError(
            f"计划文件仍有未审阅的 pending 条目（{len(unconfirmed_ids)} 条: "
            f"{', '.join(unconfirmed_ids[:10])}），请完成审阅并执行 --seal-plan 后再继续"
        )
    recorded = str(plan_data.get("plan_sha256") or "").strip().lower()
    expected = compute_plan_sha256(plan_data)
    if not recorded or recorded != expected:
        raise ValueError(
            f"计划文件 {p} 缺少或未刷新 plan_sha256（recorded={recorded or None}, expected={expected}），"
            "请先执行 migrate_automation_instructions_b4.py --seal-plan --plan-file 后再重试"
        )
    plan_id = str(plan_data["plan_id"]).strip()
    if expected_plan_id is not None:
        exp_id = expected_plan_id.strip()
        if not exp_id or plan_id != exp_id:
            raise ValueError(
                f"计划文件 plan_id 与已校验记录不一致（expected={exp_id or None}, actual={plan_id}）"
            )
    if expected_plan_sha256 is not None:
        exp_sha = expected_plan_sha256.strip().lower()
        if not exp_sha or recorded != exp_sha:
            raise ValueError(
                f"计划文件 plan_sha256 与已校验记录不一致（expected={exp_sha or None}, actual={recorded}）"
            )
    return {
        "mode": "verify_plan",
        "ok": True,
        "plan_id": plan_id,
        "schema_version": plan_data.get("schema_version"),
        "plan_sha256": recorded,
        "apply_count": len(actionable),
        "skip_count": len(declined_ids),
        "no_change_count": len(no_change_ids),
        "plan_file": str(p),
    }


def seal_plan_file(plan_path: Path) -> dict[str, Any]:
    """Validate an operator-reviewed plan offline (zero pending rows) and atomically refresh `plan_sha256`."""
    p = plan_path.expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Plan file not found: {p}")
    plan_data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(plan_data, dict):
        raise ValueError(f"Plan JSON root must be an object: {p}")
    if plan_data.get("schema_version") not in (1, 2):
        raise ValueError(f"Unsupported plan schema_version: {plan_data.get('schema_version')!r}")
    actionable, unconfirmed_ids, declined_ids, no_change_ids = _validate_plan_payload(plan_data)
    if unconfirmed_ids:
        raise ValueError(
            f"Plan still contains unreviewed 'pending' row(s): {', '.join(unconfirmed_ids[:10])}"
        )
    digest = compute_plan_sha256(plan_data)
    plan_data["plan_sha256"] = digest
    _atomic_write_json_0600(p, plan_data)
    return {
        "mode": "seal_plan",
        "plan_id": str(plan_data["plan_id"]),
        "schema_version": plan_data.get("schema_version"),
        "plan_sha256": digest,
        "apply_count": len(actionable),
        "skip_count": len(declined_ids),
        "no_change_count": len(no_change_ids),
        "plan_file": str(p),
    }


async def _async_main(argv: Sequence[str] | None = None) -> int:
    args = _parse_cli_args(argv)
    if args.verify_plan:
        try:
            summary = verify_plan_file(
                args.plan_file,
                expected_plan_id=args.expected_plan_id,
                expected_plan_sha256=args.expected_plan_sha256,
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"计划校验失败：{exc}", file=sys.stderr)
            return 1
        if args.format_shell:
            print(f"PLAN_ID={shlex.quote(summary['plan_id'])}")
            print(f"PLAN_SHA256={shlex.quote(summary['plan_sha256'])}")
        else:
            print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0
    if args.seal_plan:
        summary = seal_plan_file(args.plan_file)
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0
    pool = get_or_create_pool()
    await pool.open()
    try:
        if args.plan:
            plan = await run_plan_command(args.out)
            print(
                json.dumps(
                    {
                        "mode": "plan",
                        "plan_id": plan["plan_id"],
                        "schema_version": plan.get("schema_version"),
                        "plan_sha256": plan["plan_sha256"],
                        "total_scanned": plan["total_scanned"],
                        "total_flagged": plan["total_flagged"],
                        "out": str(args.out),
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0
        if args.verify_unapplied:
            plan_objs = [
                json.loads(pf.read_text(encoding="utf-8"))
                for pf in args.plan_files
            ]
            result = await verify_plan_unapplied(plan_objs)
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0 if result["ok"] else 1
        if args.apply:
            plan_data = json.loads(args.plan_file.read_text(encoding="utf-8"))
            receipt = await apply_migration_plan(plan_data, archive_dir=args.archive_dir)
            print(json.dumps(receipt, indent=2, ensure_ascii=False))
            return 0
        expected_plan_arg: Path | list[Path] | None = None
        if len(args.plan_files) == 1:
            expected_plan_arg = args.plan_files[0]
        elif len(args.plan_files) > 1:
            expected_plan_arg = list(args.plan_files)
        report = await rollback_migration_archive(
            args.archive,
            expected_plan=expected_plan_arg,
            report_dir=args.report_dir,
            lock_dir=args.archive.resolve().parent,
        )
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    finally:
        await pool.close()


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(_async_main(argv))


if __name__ == "__main__":
    raise SystemExit(main())
