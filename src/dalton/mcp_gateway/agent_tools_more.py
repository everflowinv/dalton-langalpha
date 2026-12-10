"""Remaining Step-2 agent-layer MCP gateway tools (4 tools).

Registers 4 tools on the stateless Dalton ``MCPServer`` via
``register_more_agent_tools(server)``:
- ``create_workspace`` (scope ``workspace:write``, same-name conflict returns existing ``workspace_id`` with ``created=False``)
- ``write_workspace_file`` (scope ``workspace:write``, relative path only, <= 512 KB,
  audit logs bytes + SHA-256 only)
- ``run_company_model`` (scope ``agent:run``, ``kind="task"``, UUID5 ``request_key``)
- ``get_earnings_calendar`` (scope ``agent:read``, caller-scoped watchlist/portfolio/tickers)

All tools:
- Execute through ``guards.run_tool``.
- Carry ``ToolAnnotations(readOnlyHint=True, destructiveHint=False, ...)`` per lead decision.
- Enforce strict external-account isolation (own workspaces/lists only).
- Stay core-universal (zero deployment-proprietary or single-vendor identifiers).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import quote
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import httpx
from fastapi import HTTPException
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from harness.core.paths import AGENT_SYSTEM_DIRS, HIDDEN_DIR_NAMES

from src.dalton.company_identity import reject_company_system_auth
from src.dalton.coverage import service as coverage_service
from src.dalton.coverage.workspace_create import create_workspace_for_web
from src.dalton.mcp_gateway.guards import (
    McpToolError,
    _release_redis_lock,
    refused_dispatch,
    run_tool,
)
from src.dalton.mcp_gateway.oauth import _db_get_grant, get_mcp_public_base_url
from src.dalton.mcp_gateway.server import current_mcp_grant_id, current_mcp_principal
from src.dalton.settings import get_dalton_public_app_url
from src.dalton.sharing import require_workspace_access
from src.server.app import calendar as calendar_app
from src.server.app.workspace_files import crud as workspace_files_crud
from src.server.database import conversation as conv_db
from src.packs.finance.database import portfolio as portfolio_db
from src.packs.finance.database import watchlist as watchlist_db
from src.server.database import workspace as ws_db
from src.server.database.computer import get_primary_computer
from src.server.database.home_workspace import (
    is_home_id,
    is_home_row,
    is_reserved_row,
)
from src.server.database.runs import lifecycle as tl_db
from src.server.database.workspace_names import (
    WorkspaceNameInvalid,
    WorkspaceNameTaken,
    checked_workspace_name,
    workspace_name_key,
)
from src.server.dependencies.principal import Principal
from src.server.dependencies.usage_limits import (
    enforce_computer_count,
    enforce_computer_limit,
)
from src.server.models.workspace import WorkspaceCreate
from src.server.services import platform_client
from src.server.contracts.computer_errors import (
    ComputerArchivingError,
    ComputerNotFoundError,
    ComputerPreparingError,
    NeedsComputer,
)
from src.server.services.computer_usage.causes import computer_cause
from src.server.services.workspace_manager import WorkspaceManager
from src.utils.cache.redis_cache import get_cache_client

logger = logging.getLogger(__name__)

# Deterministic UUID5 namespace for MCP request_key generation (ChatRequest.request_key requires UUID).
MCP_REQUEST_KEY_NAMESPACE: UUID = uuid5(NAMESPACE_URL, "dalton:mcp:request-key")

MAX_MCP_WRITE_BYTES: int = 512 * 1024  # 512 KB
_IDEM_TTL_SECONDS: int = 600
_IDEM_WAIT_SECONDS: float = 2.0
_IDEM_POLL_INTERVAL_SECONDS: float = 0.1
_IDEM_BINDING_KEY: str = "_idem_binding"
_THREAD_IDEM_BINDING_META_KEY: str = "idempotency_binding"
_MAX_CALENDAR_DAYS_AHEAD: int = 180
_MAX_CALENDAR_TICKERS: int = 50
_MAX_CALENDAR_EVENTS: int = 200
_VALID_MODEL_MODES: frozenset[str] = frozenset({"auto", "build", "update", "audit"})
_VALID_CALENDAR_SCOPES: frozenset[str] = frozenset({"watchlist", "portfolio", "tickers"})
_BLOCKED_TOP_DIRS: frozenset[str] = frozenset(
    {".agents", *(d.lower() for d in AGENT_SYSTEM_DIRS), *(d.lower() for d in HIDDEN_DIR_NAMES)}
)

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")

_READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


# ---------------------------------------------------------------------------
# Formatting, URL, Origin & UUID5 Idempotency Helpers
# ---------------------------------------------------------------------------


def _public_base_url() -> str:
    base = get_mcp_public_base_url()
    if base:
        return base.rstrip("/")
    return get_dalton_public_app_url().strip().rstrip("/")


def _dalton_url(path: str) -> str:
    base = _public_base_url()
    clean_path = path if path.startswith("/") else f"/{path}"
    return f"{base}{clean_path}" if base else clean_path


def _workspace_url(workspace_id: str) -> str:
    return _dalton_url(f"/chat?workspace={quote(str(workspace_id), safe='')}")


def _workspace_file_url(workspace_id: str, path: str) -> str:
    return _dalton_url(
        f"/chat?workspace={quote(str(workspace_id), safe='')}&file={quote(path, safe='/')}"
    )


def _thread_url(thread_id: str) -> str:
    return _dalton_url(f"/chat/{quote(str(thread_id), safe='')}")


def _iso(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    return str(val)


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, Decimal):
        return float(val)
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _normalize_text(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", (value or "").strip()).lower()


def _stamp_origin(
    principal: Principal,
    *,
    grant_id: str | None = None,
    client_name: str | None = None,
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "origin_auth": principal.auth,
        "client_id": principal.client_id,
        "origin_client_id": principal.client_id,
    }
    if grant_id:
        meta["grant_id"] = grant_id
    if client_name:
        meta["client_name"] = client_name
    return meta


async def _resolve_client_prefix(grant_id: str | None) -> str:
    if not grant_id:
        return "MCP"
    try:
        grant = await _db_get_grant(grant_id)
    except Exception as exc:
        logger.debug("Failed to look up grant client_name for grant_id=%s: %s", grant_id, exc)
        return "MCP"
    if not isinstance(grant, dict):
        return "MCP"
    raw = str(grant.get("client_name") or "").strip()
    cleaned = _CONTROL_CHAR_RE.sub("", raw).strip()[:60]
    return cleaned or "MCP"


def compute_request_key_uuid5(
    *,
    user_id: str,
    tool_name: str,
    idempotency_key: str | None,
    implicit_parts: tuple[str, ...],
) -> str:
    """Compute a deterministic UUID5 ``request_key`` accepted by ``ChatRequest``."""
    if idempotency_key and idempotency_key.strip():
        material = f"{user_id}:{tool_name}:explicit:{idempotency_key.strip()}"
    else:
        bucket_10m = int(time.time() // _IDEM_TTL_SECONDS)
        joined = ":".join(implicit_parts)
        material = f"{user_id}:{tool_name}:implicit:{bucket_10m}:{joined}"
    return str(uuid5(MCP_REQUEST_KEY_NAMESPACE, material))


def _get_idem_redis() -> Any | None:
    cache = get_cache_client()
    if (
        cache is None
        or not getattr(cache, "enabled", False)
        or getattr(cache, "client", None) is None
    ):
        return None
    return cache.client


async def _idem_acquire(request_key: str) -> tuple[str, dict[str, Any] | None, str | None]:
    redis_client = _get_idem_redis()
    if redis_client is None:
        return "unavailable", None, None

    idem_key = f"dalton:mcp:idem:{request_key}"
    lock_token = f"pending:{uuid4().hex}"
    try:
        acquired = await redis_client.set(idem_key, lock_token, nx=True, ex=_IDEM_TTL_SECONDS)
        if acquired:
            return "acquired", None, lock_token

        deadline = time.monotonic() + _IDEM_WAIT_SECONDS
        while True:
            raw = await redis_client.get(idem_key)
            if raw is None:
                reacquired = await redis_client.set(
                    idem_key, lock_token, nx=True, ex=_IDEM_TTL_SECONDS
                )
                if reacquired:
                    return "acquired", None, lock_token
                return "unavailable", None, None
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8", errors="replace")
            if isinstance(raw, str) and not raw.startswith("pending:"):
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return "hit", parsed, None
            if time.monotonic() >= deadline:
                return "unavailable", None, None
            await asyncio.sleep(_IDEM_POLL_INTERVAL_SECONDS)
    except Exception as exc:
        logger.debug("MCP idempotency Redis check failed for key=%s: %s", request_key, exc)
        return "unavailable", None, None


async def _idem_complete(
    request_key: str,
    payload: dict[str, Any],
    *,
    binding: dict[str, str] | None = None,
) -> None:
    redis_client = _get_idem_redis()
    if redis_client is None:
        return
    stored = dict(payload)
    if binding is not None:
        stored[_IDEM_BINDING_KEY] = binding
    try:
        await redis_client.setex(
            f"dalton:mcp:idem:{request_key}",
            _IDEM_TTL_SECONDS,
            json.dumps(stored, ensure_ascii=False, separators=(",", ":")),
        )
    except Exception as exc:
        logger.debug("MCP idempotency Redis write failed for key=%s: %s", request_key, exc)


def _extract_public_idem_payload(cached: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in cached.items() if k != _IDEM_BINDING_KEY}


def _build_model_idem_binding(
    *,
    workspace_id: str,
    ticker: str,
    mode: str,
    thesis_notes: str,
) -> dict[str, str]:
    """Build the parameter binding for an explicit ``run_company_model`` idempotency key.

    Hashes the exact ``thesis_notes`` text written into the modeling prompt without
    case or whitespace normalization.
    """
    return {
        "workspace_id": workspace_id,
        "ticker": ticker,
        "mode": mode,
        "thesis_notes_sha256": hashlib.sha256(thesis_notes.encode("utf-8")).hexdigest(),
    }


def _assert_idem_binding_matches(
    stored_binding: Any,
    expected_binding: dict[str, str],
) -> None:
    """Validate that a cached or DB-persisted explicit idempotency binding matches current args."""
    if not isinstance(stored_binding, dict):
        raise McpToolError(
            "conflict",
            "该 idempotency_key 已绑定其他建模请求，请更换新的 idempotency_key。",
            retryable=False,
        )
    for field, expected_val in expected_binding.items():
        if stored_binding.get(field) != expected_val:
            raise McpToolError(
                "conflict",
                "该 idempotency_key 已绑定不同的工作区、标的、模式或备注，请更换新的 idempotency_key。",
                retryable=False,
            )


async def _resolve_existing_run_hit(
    *,
    existing_run: dict[str, Any],
    request_key: str,
    target_ws_id: str,
    ticker_arg: str,
    mode_arg: str,
    expected_artifacts: list[str],
    expected_binding: dict[str, str] | None,
) -> dict[str, Any]:
    """Validate parameter binding on a DB idempotency hit and warm Redis."""
    existing_tid = str(existing_run["conversation_thread_id"])
    existing_rid = str(existing_run["conversation_response_id"])
    try:
        thread = await conv_db.get_thread_by_id(existing_tid)
    except Exception as exc:
        logger.warning(
            "Failed to load existing thread for deduplicated MCP modeling receipt thread_id=%s: %s",
            existing_tid,
            type(exc).__name__,
        )
        raise McpToolError(
            "service_unavailable",
            "无法读取已有建模任务的线程信息，请稍后使用同一 idempotency_key 重试。",
            retryable=True,
            retry_after_s=5,
        ) from exc
    if not isinstance(thread, dict):
        raise McpToolError(
            "service_unavailable",
            "无法读取已有建模任务的线程信息，请稍后使用同一 idempotency_key 重试。",
            retryable=True,
            retry_after_s=5,
        )
    if expected_binding is not None:
        thread_meta = thread.get("metadata")
        stored_binding = (
            thread_meta.get(_THREAD_IDEM_BINDING_META_KEY)
            if isinstance(thread_meta, dict)
            else None
        )
        _assert_idem_binding_matches(stored_binding, expected_binding)
    resolved_ws_id = str(thread.get("workspace_id") or "").strip()
    if not resolved_ws_id:
        raise McpToolError(
            "service_unavailable",
            "无法读取已有建模任务的工作区信息，请稍后使用同一 idempotency_key 重试。",
            retryable=True,
            retry_after_s=5,
        )
    payload = {
        "task_id": existing_tid,
        "run_id": existing_rid,
        "workspace_id": resolved_ws_id,
        "role": "analyst",
        "ticker": ticker_arg,
        "mode": mode_arg,
        "status": "running",
        "deduplicated": True,
        "poll_after_s": 30,
        "expected_artifacts": expected_artifacts,
        "dalton_url": _thread_url(existing_tid),
    }
    await _idem_complete(request_key, payload, binding=expected_binding)
    return payload


async def _idem_release(request_key: str, lock_token: str | None) -> None:
    if not lock_token:
        return
    cache = get_cache_client()
    redis_client = _get_idem_redis()
    if redis_client is None:
        return
    use_cache = cache if getattr(cache, "client", None) is redis_client else None
    await _release_redis_lock(
        redis_client,
        f"dalton:mcp:idem:{request_key}",
        lock_token,
        cache=use_cache,
    )


def _get_asgi_app() -> Any:
    from src.server.app.setup import app

    return app


async def _dispatch_thread_message_asgi(
    *,
    thread_id: str,
    workspace_id: str,
    user_id: str,
    prompt: str,
    request_key: str,
) -> tuple[int, dict[str, Any]]:
    """Dispatch a background turn via in-process ASGI POST ``/api/v1/threads/{id}/messages``."""
    service_token = os.environ.get("INTERNAL_SERVICE_TOKEN", "")
    headers: dict[str, str] = {
        "X-Dispatch": "background",
        "X-User-Id": user_id,
    }
    if service_token:
        headers["X-Service-Token"] = service_token

    body: dict[str, Any] = {
        "messages": [{"role": "user", "content": prompt}],
        "workspace_id": workspace_id,
        "request_key": request_key,
    }

    transport = httpx.ASGITransport(app=_get_asgi_app())
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://dalton.internal",
        timeout=httpx.Timeout(15.0),
    ) as client:
        resp = await client.post(
            f"/api/v1/threads/{thread_id}/messages",
            json=body,
            headers=headers,
        )
    try:
        data = resp.json()
    except Exception:
        data = {}
    return resp.status_code, data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# Workspace Creation, Path Validation & Modeling Prompt Helpers
# ---------------------------------------------------------------------------


async def _find_existing_owned_workspace(user_id: str, canonical_name: str) -> dict[str, Any] | None:
    key = workspace_name_key(canonical_name)
    holder = await ws_db.find_workspace_by_name_key(user_id, key)
    if holder is None:
        return None
    ws_id = str(holder.get("workspace_id") or "").strip()
    if not ws_id:
        return None
    full = await ws_db.get_workspace(ws_id)
    if full is None:
        return None
    if str(full.get("user_id") or "") != user_id:
        return None
    if full.get("status") == "deleted" or is_home_row(full) or is_reserved_row(full):
        return None
    return full


def validate_relative_write_path(raw_path: str) -> str:
    """Validate and normalize a workspace-relative write path.

    Rejects empty paths, control characters, backslashes, absolute paths,
    home-tilde prefixes, drive letters, trailing slashes, any ``..`` traversal
    segment, and writes under ``.agents/`` or other system/hidden directories.
    """
    if not isinstance(raw_path, str):
        raise McpToolError("invalid_argument", "path 必须为非空相对路径。")
    if _CONTROL_CHAR_RE.search(raw_path):
        raise McpToolError("invalid_argument", "path 包含非法控制字符。")
    cleaned = raw_path.strip()
    if not cleaned:
        raise McpToolError("invalid_argument", "path 不能为空。")
    if "\\" in cleaned:
        raise McpToolError("invalid_argument", "path 必须使用正斜杠相对路径，不允许反斜杠。")
    if cleaned.startswith("/") or cleaned.startswith("~") or _WINDOWS_DRIVE_RE.match(cleaned):
        raise McpToolError("invalid_argument", "只接受工作区内的相对路径，禁止绝对路径。")
    if cleaned.endswith("/"):
        raise McpToolError("invalid_argument", "path 必须指向文件，不能以 / 结尾。")

    raw_segments = cleaned.split("/")
    parts: list[str] = []
    for seg in raw_segments:
        if seg == "..":
            raise McpToolError("invalid_argument", "禁止路径穿越（..）。")
        if not seg or seg == ".":
            continue
        parts.append(seg)

    if not parts:
        raise McpToolError("invalid_argument", "path 必须指向工作区内的有效文件。")

    if parts[0].lower() in _BLOCKED_TOP_DIRS or any(p.lower() == ".agents" for p in parts):
        raise McpToolError(
            "forbidden",
            "禁止写入 .agents/ 或系统目录。",
            retryable=False,
            audit_status="forbidden",
        )

    return "/".join(parts)


def _validate_resolved_write_path(client_path: str) -> str:
    """Validate a sandbox-resolved workspace-relative path segment-by-segment without stripping."""
    if not isinstance(client_path, str) or not client_path:
        raise McpToolError("invalid_argument", "path 必须指向工作区内的有效文件。")
    if _CONTROL_CHAR_RE.search(client_path):
        raise McpToolError("invalid_argument", "path 包含非法控制字符。")
    if "\\" in client_path:
        raise McpToolError(
            "invalid_argument", "path 必须使用正斜杠相对路径，不允许反斜杠。"
        )
    if client_path.startswith("/") or _WINDOWS_DRIVE_RE.match(client_path):
        raise McpToolError("invalid_argument", "只接受工作区内的相对路径，禁止绝对路径。")
    if client_path.endswith("/"):
        raise McpToolError("invalid_argument", "path 必须指向文件，不能以 / 结尾。")

    parts: list[str] = []
    for seg in client_path.split("/"):
        if seg == "..":
            raise McpToolError("invalid_argument", "禁止路径穿越（..）。")
        if not seg or seg == ".":
            continue
        parts.append(seg)

    if not parts:
        raise McpToolError("invalid_argument", "path 必须指向工作区内的有效文件。")

    if parts[0].lower() in _BLOCKED_TOP_DIRS or any(
        p.lower() == ".agents" for p in parts
    ):
        raise McpToolError(
            "forbidden",
            "禁止写入 .agents/ 或系统目录。",
            retryable=False,
            audit_status="forbidden",
        )

    return client_path


async def _resolve_canonical_write_path(
    *,
    workspace_id: str,
    user_id: str,
    workspace: dict[str, Any],
    rel_path: str,
) -> str:
    """Resolve symlinks inside the workspace sandbox and re-check system dirs for all callers."""
    if workspace_files_crud.is_unbound(workspace):
        raise HTTPException(status_code=400, detail="Home is not on a computer yet")
    if workspace_files_crud.served_from_mirror(workspace.get("status")):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot write files — workspace is {workspace.get('status')}. "
                "Wait for it to be running."
            ),
        )

    is_shared_ws = workspace_files_crud.is_holder(workspace.get("user_id"))
    sandbox_owner_id = (
        user_id if is_shared_ws else str(workspace.get("user_id") or user_id)
    )
    paths = workspace_files_crud.RoutePaths.of(workspace, user_id)
    async with workspace_files_crud.acquire_sandbox_to_change(
        workspace_id, sandbox_owner_id
    ) as (sandbox, held_ws):
        paths = paths.at(held_ws)
        normalized = await workspace_files_crud.contained_target(
            sandbox, rel_path, paths.work_dir, paths.previous_dirs
        )
        if normalized.rstrip("/") == paths.work_dir.rstrip("/"):
            raise McpToolError("invalid_argument", "path 必须指向工作区内的有效文件。")
        client_path = await paths.resolved(sandbox, normalized)
    return _validate_resolved_write_path(client_path)


def build_company_model_prompt(
    *,
    ticker: str,
    mode: str,
    thesis_notes: str = "",
    as_of: str | None = None,
) -> str:
    """Build the analyst dispatch prompt using the existing modeling skill entry point."""
    effective_as_of = as_of or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if mode == "audit":
        lines = [
            f"/dalton-check-model {ticker}",
            "",
            (
                f"请按 `.agents/skills/dalton-check-model/SKILL.md` 对工作区中 {ticker} 的现有财务模型进行只读审计"
                "（不修改原模型），输出分级问题清单与核对报告。"
            ),
            f"- 标的：`{ticker}`",
            "- 模式：`audit`",
            f"- 基准日期：`{effective_as_of}`",
        ]
    else:
        progress_path = f"research/{effective_as_of}-model-{ticker}/.progress.json"
        lines = [
            f"/dalton-model {ticker}",
            "",
            (
                f"请按 `.agents/skills/dalton-model/SKILL.md` 及 `company-model` 工作流契约"
                f"为 {ticker} 执行财务建模任务。"
            ),
            f"- 标的：`{ticker}`",
            f"- 模式：`{mode}`（`auto` 表示有起点模型则更新、无则新建）",
            '- 工作区路径：`workspace_dir="."`',
            f'- 基准日期：`as_of="{effective_as_of}"`',
            f'- 进度账本：`progress_path="{progress_path}"`',
        ]
    if thesis_notes:
        lines.append(f"- 投资观点与假设备注：{thesis_notes}")
    return "\n".join(lines)


async def _resolve_user_watchlist_symbols(user_id: str) -> set[str]:
    """Collect symbols strictly from ``user_id``'s personal coverage & watchlists."""
    symbols: set[str] = set()
    summary = await coverage_service.list_user_coverage_summary(user_id)
    if isinstance(summary, dict):
        for tier_name in ("core", "watch", "radar"):
            for comp in summary.get(tier_name) or []:
                if isinstance(comp, dict):
                    sym = str(comp.get("ticker") or comp.get("symbol") or "").strip().upper()
                    if sym:
                        symbols.add(sym)

    db_lists = await watchlist_db.get_user_watchlists(user_id)
    for wl in db_lists or []:
        wl_id = str(wl.get("watchlist_id") or "").strip()
        if not wl_id:
            continue
        items = await watchlist_db.get_watchlist_items(wl_id, user_id)
        for it in items or []:
            if isinstance(it, dict):
                sym = str(it.get("symbol") or "").strip().upper()
                if sym:
                    symbols.add(sym)
    return symbols


async def _resolve_user_portfolio_symbols(user_id: str) -> set[str]:
    """Collect symbols strictly from ``user_id``'s personal portfolio holdings."""
    rows = await portfolio_db.get_user_portfolio(user_id)
    symbols: set[str] = set()
    for row in rows or []:
        if isinstance(row, dict):
            sym = str(row.get("symbol") or "").strip().upper()
            if sym:
                symbols.add(sym)
    return symbols


# ---------------------------------------------------------------------------
# Tool Registration (4 tools)
# ---------------------------------------------------------------------------


def register_more_agent_tools(server: MCPServer) -> None:
    """Register the remaining 4 Step-2 agent-layer tools on ``server``."""

    # 1. create_workspace
    @server.tool(
        name="create_workspace",
        description=(
            "为当前用户创建新工作区（复用网页端创建与配额检查）；"
            "若已存在同名工作区则不会自动复用，而是返回 conflict 冲突错误并附带已有的 workspace_id 与 created=false，由调用方决定是否直接使用。"
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def create_workspace(
        name: str,
        description: str = "",
    ) -> dict[str, Any]:
        raw_name = str(name or "").strip()
        raw_desc = str(description or "").strip()

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            uid = principal.user_id
            reject_company_system_auth(uid)

            if not raw_name:
                raise McpToolError("invalid_argument", "name 不能为空。")
            if len(raw_desc) > 1000:
                raise McpToolError("invalid_argument", "description 不能超过 1000 个字符。")

            try:
                canonical_name = checked_workspace_name(raw_name)
            except WorkspaceNameInvalid as exc:
                raise McpToolError(
                    "invalid_argument",
                    f"工作区名称无效：{exc}",
                    retryable=False,
                ) from exc

            # Never auto-reuse an existing same-name workspace: return conflict with
            # the existing workspace_id and created=False so the caller decides.
            existing = await _find_existing_owned_workspace(uid, canonical_name)
            if existing is not None:
                existing_id = str(existing["workspace_id"])
                existing_name = str(existing.get("name") or canonical_name)
                raise McpToolError(
                    "conflict",
                    f"已存在同名工作区「{existing_name}」，不会自动复用，请更换名称或直接使用该工作区。",
                    retryable=False,
                    extra={
                        "workspace_id": existing_id,
                        "name": existing_name,
                        "dalton_url": _workspace_url(existing_id),
                        "created": False,
                    },
                )

            # Enforce platform computer quota when allocating a user's first computer.
            if platform_client.platform_gating_active():
                if await get_primary_computer(uid) is None:
                    await enforce_computer_count(uid)
                    await enforce_computer_limit(uid)

            ws_req = WorkspaceCreate(
                name=canonical_name,
                description=raw_desc or None,
                skip_coverage_suggestion=True,
            )
            try:
                workspace = await create_workspace_for_web(
                    request=ws_req,
                    principal=principal,
                    computer_id=None,
                    get_manager=WorkspaceManager.get_instance,
                    cause_factory=computer_cause,
                )
            except WorkspaceNameTaken as exc:
                raced = await _find_existing_owned_workspace(uid, canonical_name)
                existing_id = (
                    str(raced["workspace_id"])
                    if raced is not None
                    else (str(exc.workspace_id) if exc.workspace_id else None)
                )
                existing_name = (
                    str(raced.get("name") or canonical_name)
                    if raced is not None
                    else canonical_name
                )
                extra: dict[str, Any] = {"created": False}
                if existing_id:
                    extra["workspace_id"] = existing_id
                    extra["name"] = existing_name
                    extra["dalton_url"] = _workspace_url(existing_id)
                raise McpToolError(
                    "conflict",
                    f"已存在同名工作区「{existing_name}」，不会自动复用，请更换名称或直接使用该工作区。",
                    retryable=False,
                    extra=extra,
                ) from exc
            except WorkspaceNameInvalid as exc:
                raise McpToolError("invalid_argument", f"工作区名称无效：{exc}") from exc
            except NeedsComputer as exc:
                raise McpToolError(
                    "needs_computer",
                    "当前账号尚未配置可用电脑，请先在网页端连接或初始化电脑。",
                    retryable=False,
                ) from exc
            except ComputerNotFoundError as exc:
                raise McpToolError("not_found", "未找到可用电脑。") from exc
            except (ComputerPreparingError, ComputerArchivingError) as exc:
                raise McpToolError(
                    "conflict",
                    "目标电脑正在准备或归档中，请稍后重试。",
                    retryable=True,
                    retry_after_s=10,
                ) from exc
            except ValueError as exc:
                raise McpToolError("invalid_argument", str(exc)) from exc

            ws_id = str(workspace["workspace_id"])
            return {
                "workspace_id": ws_id,
                "name": str(workspace.get("name") or canonical_name),
                "status": str(workspace.get("status") or ""),
                "dalton_url": _workspace_url(ws_id),
                "created": True,
            }

        return await run_tool(
            "create_workspace",
            scope="workspace:write",
            kind="read",
            args_summary={
                "name": raw_name[:80],
                "has_description": bool(raw_desc),
            },
            fn=_impl,
        )

    # 2. write_workspace_file
    @server.tool(
        name="write_workspace_file",
        description=(
            "向指定工作区写入文本文件（仅接受相对路径，禁止路径穿越与写入 .agents/ 系统目录，单文件最大 512KB）。"
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def write_workspace_file(
        workspace_id: str,
        path: str,
        content: str,
    ) -> dict[str, Any]:
        ws_id = str(workspace_id or "").strip()
        raw_path = str(path or "").strip()
        content_str = content if isinstance(content, str) else str(content)
        content_bytes = content_str.encode("utf-8")
        content_sha256 = hashlib.sha256(content_bytes).hexdigest()

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            if not ws_id or not raw_path:
                raise McpToolError("invalid_argument", "workspace_id 与 path 均不能为空。")

            clean_rel_path = validate_relative_write_path(raw_path)

            if len(content_bytes) > MAX_MCP_WRITE_BYTES:
                raise McpToolError(
                    "payload_too_large",
                    f"文件内容超过单文件上限（{MAX_MCP_WRITE_BYTES // 1024} KB）。",
                    retryable=False,
                )

            ws = await require_workspace_access(
                ws_id, principal.user_id, channel="web", need="write"
            )
            canonical_rel_path = await _resolve_canonical_write_path(
                workspace_id=ws_id,
                user_id=principal.user_id,
                workspace=ws,
                rel_path=clean_rel_path,
            )

            res = await workspace_files_crud.write_workspace_file(
                workspace_id=ws_id,
                x_user_id=principal.user_id,
                path=canonical_rel_path,
                body=workspace_files_crud.WriteFileRequest(content=content_str),
            )
            resolved_path = str((res or {}).get("path") or canonical_rel_path)
            bytes_written = int(
                res["size"]
                if isinstance(res, dict) and res.get("size") is not None
                else len(content_bytes)
            )
            updated_at = (
                _iso(res.get("updated_at"))
                if isinstance(res, dict) and res.get("updated_at") is not None
                else datetime.now(timezone.utc).isoformat()
            )
            return {
                "workspace_id": ws_id,
                "path": resolved_path,
                "bytes_written": bytes_written,
                "updated_at": updated_at,
                "dalton_url": _workspace_file_url(ws_id, resolved_path),
            }

        # Audit records only byte size and SHA-256 digest — never raw file content.
        return await run_tool(
            "write_workspace_file",
            scope="workspace:write",
            kind="read",
            args_summary={
                "workspace_id": ws_id,
                "path": raw_path,
                "content_bytes": len(content_bytes),
                "content_sha256": content_sha256,
            },
            fn=_impl,
        )

    # 3. run_company_model
    @server.tool(
        name="run_company_model",
        description=(
            "异步派发公司财务建模或模型审计任务到指定工作区的分析师并立即返回 task_id（后台耗时 2–20 分钟）。"
            "支持 auto / build / update / audit 模式；重试请传同一 idempotency_key 防止重复执行。"
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def run_company_model(
        workspace_id: str,
        ticker: str,
        mode: Literal["auto", "build", "update", "audit"] = "auto",
        thesis_notes: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        ws_arg = str(workspace_id or "").strip()
        ticker_arg = str(ticker or "").strip().upper()
        mode_arg = str(mode or "auto").strip().lower()
        notes_arg = str(thesis_notes or "").strip()
        idem_arg = str(idempotency_key).strip() if idempotency_key else None

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            uid = principal.user_id

            if not ws_arg:
                raise McpToolError("invalid_argument", "workspace_id 不能为空。")
            if not ticker_arg:
                raise McpToolError("invalid_argument", "ticker 不能为空。")
            if mode_arg not in _VALID_MODEL_MODES:
                raise McpToolError(
                    "invalid_argument",
                    "mode 必须为 auto、build、update 或 audit。",
                )

            ws = await require_workspace_access(
                ws_arg, uid, channel="web", need="write"
            )
            if (
                is_home_row(ws)
                or is_reserved_row(ws)
                or bool(ws.get("is_home"))
                or is_home_id(uid, ws_arg)
            ):
                raise McpToolError(
                    "invalid_argument",
                    "建模任务必须在具体工作区中运行，不能在 Home 中执行，请传入目标工作区的 workspace_id。",
                )

            target_ws_id = str(ws.get("workspace_id") or ws_arg)
            expected_artifacts = (
                ["reports/..."]
                if mode_arg == "audit"
                else [f"model/{ticker_arg}-model-v*.xlsx", "reports/..."]
            )

            request_key = compute_request_key_uuid5(
                user_id=uid,
                tool_name="run_company_model",
                idempotency_key=idem_arg,
                implicit_parts=(
                    target_ws_id,
                    ticker_arg,
                    mode_arg,
                    _normalize_text(notes_arg),
                ),
            )
            expected_binding = (
                _build_model_idem_binding(
                    workspace_id=target_ws_id,
                    ticker=ticker_arg,
                    mode=mode_arg,
                    thesis_notes=notes_arg,
                )
                if idem_arg
                else None
            )

            # Layer 1: Redis 10-minute idempotency window + in-flight dedup lock.
            idem_state, cached, lock_token = await _idem_acquire(request_key)
            if idem_state == "hit" and cached is not None:
                if expected_binding is not None:
                    _assert_idem_binding_matches(
                        cached.get(_IDEM_BINDING_KEY), expected_binding
                    )
                return {**_extract_public_idem_payload(cached), "deduplicated": True}

            try:
                # Layer 2: Database-level dedup via conversation_responses.request_key.
                existing_run = await tl_db.find_run_by_request_key(request_key)
                if (
                    existing_run is not None
                    and str(existing_run.get("user_id") or "") == uid
                ):
                    return await _resolve_existing_run_hit(
                        existing_run=existing_run,
                        request_key=request_key,
                        target_ws_id=target_ws_id,
                        ticker_arg=ticker_arg,
                        mode_arg=mode_arg,
                        expected_artifacts=expected_artifacts,
                        expected_binding=expected_binding,
                    )

                grant_id = current_mcp_grant_id()
                client_prefix = await _resolve_client_prefix(grant_id)
                action_label = "模型审计" if mode_arg == "audit" else "财务建模"
                title = f"[{client_prefix}] {ticker_arg} {action_label} ({mode_arg})"
                origin_meta = _stamp_origin(
                    principal, grant_id=grant_id, client_name=client_prefix
                )
                if expected_binding is not None:
                    origin_meta[_THREAD_IDEM_BINDING_META_KEY] = expected_binding

                thread_id = str(uuid4())
                await conv_db.create_thread(
                    conversation_thread_id=thread_id,
                    workspace_id=target_ws_id,
                    current_status="pending",
                    title=title,
                    platform="mcp",
                    metadata=origin_meta,
                    user_id=uid,
                    created_by=uid,
                )

                dispatch_prompt = build_company_model_prompt(
                    ticker=ticker_arg,
                    mode=mode_arg,
                    thesis_notes=notes_arg,
                )
                status_code, resp_data = await _dispatch_thread_message_asgi(
                    thread_id=thread_id,
                    workspace_id=target_ws_id,
                    user_id=uid,
                    prompt=dispatch_prompt,
                    request_key=request_key,
                )

                if status_code == 409:
                    dup_run = await tl_db.find_run_by_request_key(request_key)
                    if (
                        dup_run is not None
                        and str(dup_run.get("user_id") or "") == uid
                    ):
                        return await _resolve_existing_run_hit(
                            existing_run=dup_run,
                            request_key=request_key,
                            target_ws_id=target_ws_id,
                            ticker_arg=ticker_arg,
                            mode_arg=mode_arg,
                            expected_artifacts=expected_artifacts,
                            expected_binding=expected_binding,
                        )
                    raise McpToolError(
                        "conflict",
                        "目标工作区或线程当前繁忙，请稍后重试。",
                        retryable=True,
                        retry_after_s=10,
                    )

                if status_code >= 400:
                    raise await refused_dispatch(
                        thread_id,
                        request_key=request_key,
                        status_code=status_code,
                        message="后台建模任务派发失败，请稍后重试。",
                    )

                resolved_tid = str(resp_data.get("thread_id") or thread_id)
                resolved_rid = (
                    str(resp_data["run_id"])
                    if resp_data.get("run_id") is not None
                    else None
                )

                # Dispatch returns HTTP 200 on DuplicateRequestError while echoing the
                # caller's newly created thread_id alongside the existing run_id.
                # Verify which thread actually owns the returned run_id before treating
                # this as a fresh run or updating Redis.
                dispatched_run = (
                    await tl_db.get_run(resolved_rid)
                    if resolved_rid
                    else await tl_db.find_run_by_request_key(request_key)
                )
                if dispatched_run is None and resolved_rid:
                    dispatched_run = await tl_db.find_run_by_request_key(request_key)

                if dispatched_run is not None:
                    actual_tid = str(dispatched_run.get("conversation_thread_id") or "")
                    if actual_tid != thread_id:
                        if str(dispatched_run.get("user_id") or "") == uid:
                            return await _resolve_existing_run_hit(
                                existing_run=dispatched_run,
                                request_key=request_key,
                                target_ws_id=target_ws_id,
                                ticker_arg=ticker_arg,
                                mode_arg=mode_arg,
                                expected_artifacts=expected_artifacts,
                                expected_binding=expected_binding,
                            )
                        raise McpToolError(
                            "conflict",
                            "该 idempotency_key 已绑定其他建模请求，请更换新的 idempotency_key。",
                            retryable=False,
                        )
                elif resolved_tid != thread_id:
                    return await _resolve_existing_run_hit(
                        existing_run={
                            "conversation_thread_id": resolved_tid,
                            "conversation_response_id": resolved_rid or "",
                        },
                        request_key=request_key,
                        target_ws_id=target_ws_id,
                        ticker_arg=ticker_arg,
                        mode_arg=mode_arg,
                        expected_artifacts=expected_artifacts,
                        expected_binding=expected_binding,
                    )
                result_payload = {
                    "task_id": resolved_tid,
                    "run_id": resolved_rid,
                    "workspace_id": target_ws_id,
                    "role": "analyst",
                    "ticker": ticker_arg,
                    "mode": mode_arg,
                    "status": "running",
                    "deduplicated": False,
                    "poll_after_s": 30,
                    "expected_artifacts": expected_artifacts,
                    "dalton_url": _thread_url(resolved_tid),
                }
                await _idem_complete(
                    request_key, result_payload, binding=expected_binding
                )
                return result_payload
            except BaseException:
                await _idem_release(request_key, lock_token)
                raise

        return await run_tool(
            "run_company_model",
            scope="agent:run",
            kind="task",
            args_summary={
                "workspace_id": ws_arg,
                "ticker": ticker_arg,
                "mode": mode_arg,
                "has_thesis_notes": bool(notes_arg),
                "has_idempotency_key": bool(idem_arg),
            },
            fn=_impl,
        )

    # 4. get_earnings_calendar
    @server.tool(
        name="get_earnings_calendar",
        description=(
            "查询未来指定天数内的财报发布日历；仅限当前用户本人的自选股（watchlist）、"
            "持仓（portfolio）或显式指定的股票代码（tickers）。"
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def get_earnings_calendar(
        scope: Literal["watchlist", "portfolio", "tickers"] = "watchlist",
        tickers: list[str] | None = None,
        days_ahead: int = 30,
    ) -> dict[str, Any]:
        scope_arg = str(scope or "watchlist").strip().lower()
        explicit_tickers = [
            str(t).strip().upper()
            for t in (tickers or [])
            if str(t or "").strip()
        ][:_MAX_CALENDAR_TICKERS]
        safe_days = max(1, min(int(days_ahead), _MAX_CALENDAR_DAYS_AHEAD))

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            uid = principal.user_id
            reject_company_system_auth(uid)

            if scope_arg not in _VALID_CALENDAR_SCOPES:
                raise McpToolError(
                    "invalid_argument",
                    "scope 必须为 watchlist、portfolio 或 tickers。",
                )

            today = date.today()
            from_date = today.isoformat()
            to_date = (today + timedelta(days=safe_days)).isoformat()

            if scope_arg == "tickers":
                target_symbols = set(explicit_tickers)
                if not target_symbols:
                    raise McpToolError(
                        "invalid_argument",
                        "scope 为 tickers 时必须提供至少一个股票代码。",
                    )
            elif scope_arg == "portfolio":
                target_symbols = await _resolve_user_portfolio_symbols(uid)
                if explicit_tickers:
                    target_symbols &= set(explicit_tickers)
            else:
                target_symbols = await _resolve_user_watchlist_symbols(uid)
                if explicit_tickers:
                    target_symbols &= set(explicit_tickers)

            if not target_symbols:
                return {
                    "from_date": from_date,
                    "to_date": to_date,
                    "events": [],
                }

            merged: dict[tuple[str, str], dict[str, Any]] = {}

            # 1) User's own mirrored earnings calendar (/api/v1/dalton/earnings/calendar).
            mirror_res = await coverage_service.query_user_earnings_calendar(
                uid,
                from_date=from_date,
                to_date=to_date,
            )
            for row in (mirror_res or {}).get("data") or []:
                if not isinstance(row, dict):
                    continue
                sym = str(row.get("symbol") or row.get("ticker") or "").strip().upper()
                rep_date = str(row.get("date") or "").strip()[:10]
                if not sym or not rep_date or sym not in target_symbols:
                    continue
                raw_timing = str(row.get("timing") or "").strip().upper()
                time_of_day = raw_timing if raw_timing in ("BMO", "AMC") else None
                fiscal_period = str(row.get("quarter") or "").strip() or None
                merged[(sym, rep_date)] = {
                    "symbol": sym,
                    "report_date": rep_date,
                    "time_of_day": time_of_day,
                    "fiscal_period": fiscal_period,
                    "eps_estimate": _to_float(row.get("eps_estimate")),
                    "revenue_estimate": _to_float(row.get("revenue_estimate")),
                }

            # 2) Existing cached FMP / yfinance market earnings calendar for EPS/revenue estimates
            #    and symbols absent from the user's mirror, strictly filtered to target_symbols.
            try:
                market_cal = await calendar_app.get_earnings_calendar(
                    user_id=uid,
                    from_date=from_date,
                    to_date=to_date,
                )
                market_items = getattr(market_cal, "data", None) or []
            except Exception as exc:
                logger.warning(
                    "MCP get_earnings_calendar market source failed for user_id=%s: %s",
                    uid,
                    type(exc).__name__,
                )
                market_items = []

            for item in market_items:
                if isinstance(item, dict):
                    sym = str(item.get("symbol") or "").strip().upper()
                    rep_date = str(item.get("date") or "").strip()[:10]
                    eps_est = _to_float(item.get("epsEstimated"))
                    rev_est = _to_float(item.get("revenueEstimated"))
                else:
                    sym = str(getattr(item, "symbol", "") or "").strip().upper()
                    rep_date = str(getattr(item, "date", "") or "").strip()[:10]
                    eps_est = _to_float(getattr(item, "epsEstimated", None))
                    rev_est = _to_float(getattr(item, "revenueEstimated", None))
                if not sym or not rep_date or sym not in target_symbols:
                    continue
                if rep_date < from_date or rep_date > to_date:
                    continue
                key = (sym, rep_date)
                existing_ev = merged.get(key)
                if existing_ev is not None:
                    if existing_ev["eps_estimate"] is None and eps_est is not None:
                        existing_ev["eps_estimate"] = eps_est
                    if existing_ev["revenue_estimate"] is None and rev_est is not None:
                        existing_ev["revenue_estimate"] = rev_est
                else:
                    merged[key] = {
                        "symbol": sym,
                        "report_date": rep_date,
                        "time_of_day": None,
                        "fiscal_period": None,
                        "eps_estimate": eps_est,
                        "revenue_estimate": rev_est,
                    }

            events = sorted(
                merged.values(),
                key=lambda ev: (str(ev["report_date"]), str(ev["symbol"])),
            )[:_MAX_CALENDAR_EVENTS]
            return {
                "from_date": from_date,
                "to_date": to_date,
                "events": events,
            }

        return await run_tool(
            "get_earnings_calendar",
            scope="agent:read",
            kind="read",
            args_summary={
                "scope": scope_arg,
                "tickers_count": len(explicit_tickers),
                "days_ahead": safe_days,
            },
            fn=_impl,
        )


__all__ = [
    "MAX_MCP_WRITE_BYTES",
    "MCP_REQUEST_KEY_NAMESPACE",
    "build_company_model_prompt",
    "compute_request_key_uuid5",
    "register_more_agent_tools",
    "validate_relative_write_path",
]
