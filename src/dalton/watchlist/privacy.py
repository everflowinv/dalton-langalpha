"""Privacy boundary helpers, inline context injection, and signal routing for Personal Watchlist."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from psycopg.rows import dict_row

from src.dalton.company_identity import is_company_system_user
from src.server.database import pool as _db_pool
from src.server.database.shared_workspaces import is_holder
from src.server.utils.pg_sanitize import normalize_uuid

PERSONAL_WATCHLIST_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "watchlist_query_metrics",
        "watchlist_create_custom_column",
        "watchlist_apply_table_state",
        "dalton_coverage",
    }
)


def get_db_connection(conn: Any = None):
    """Delegate dynamically to ``pool.get_db_connection`` for transactional privacy checks."""
    return _db_pool.get_db_connection(conn)


class WatchlistPrivateSessionDeniedError(RuntimeError):
    """Raised when a personal watchlist tool is invoked without verified private-session evidence."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

_PERSONAL_WATCHLIST_TEXT_MARKERS: tuple[str, ...] = (
    "<watchlist_context>",
    "personal watchlist snapshot",
    "[personal watchlist",
    "[个人关注列表",
    "personal_watchlist",
    "当前个人关注列表",
    "个人关注列表上下文",
    "personal watchlist context",
)

_PERSONAL_WATCHLIST_WIDGET_TYPES: frozenset[str] = frozenset(
    {
        "personal_watchlist",
        "dalton_watchlist",
        "coverage_watchlist",
    }
)


def _attr_or_key(obj: Any, key: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)


def is_personal_watchlist_turn_allowed(
    *,
    own_data: bool = True,
    is_shared: bool = False,
    thread_is_shared: bool = False,
    user_id: str | None = None,
    owner_id: str | None = None,
    workspace_owner_id: str | None = None,
) -> bool:
    """Return True iff the current turn is in the caller's own private workspace/Home and unshared thread."""
    if is_shared or thread_is_shared or not own_data:
        return False
    caller = str(user_id or "").strip()
    ws_owner = str(workspace_owner_id or owner_id or "").strip()
    if caller and ws_owner and caller != ws_owner:
        return False
    return True


def is_personal_watchlist_context_item(ctx: Any) -> bool:
    """Return True if an ``additional_context`` item carries personal watchlist data."""
    if ctx is None:
        return False
    ctx_type = str(_attr_or_key(ctx, "type") or "").strip().lower()
    if ctx_type in ("watchlist_context", "watchlist", "personal_watchlist", "coverage"):
        return True
    if ctx_type == "widget":
        widget_type = str(_attr_or_key(ctx, "widget_type") or "").strip().lower()
        if widget_type in _PERSONAL_WATCHLIST_WIDGET_TYPES:
            return True
        data = _attr_or_key(ctx, "data")
        if isinstance(data, Mapping):
            tab = str(data.get("tab") or "").strip().lower()
            if tab == "coverage":
                return True
            if str(data.get("source") or "").strip().lower() in _PERSONAL_WATCHLIST_WIDGET_TYPES:
                return True
        return False
    if ctx_type == "text":
        content = str(_attr_or_key(ctx, "content") or "").strip().lower()
        if any(marker in content for marker in _PERSONAL_WATCHLIST_TEXT_MARKERS):
            return True
    return False


def strip_watchlist_context_if_shared(
    additional_context: Sequence[Any] | None,
    *,
    own_data: bool = True,
    is_shared: bool = False,
    thread_is_shared: bool = False,
    user_id: str | None = None,
    owner_id: str | None = None,
    workspace_owner_id: str | None = None,
) -> list[Any] | None:
    """Strip client-submitted personal watchlist context on shared workspaces/threads or foreign turns."""
    if additional_context is None:
        return None
    if is_personal_watchlist_turn_allowed(
        own_data=own_data,
        is_shared=is_shared,
        thread_is_shared=thread_is_shared,
        user_id=user_id,
        owner_id=owner_id,
        workspace_owner_id=workspace_owner_id,
    ):
        return list(additional_context)
    return [item for item in additional_context if not is_personal_watchlist_context_item(item)]


async def is_thread_shared(thread_id: str | None) -> bool:
    """Return True if the thread is publicly shared OR if share state cannot be verified (fail-closed)."""
    tid = str(thread_id or "").strip()
    if not tid or tid == "__default__":
        return False
    try:
        from src.server.database.conversation.threads_read import get_thread_auth_meta

        info = await get_thread_auth_meta(tid)
        if info is None:
            # Brand-new thread not yet persisted in conversation_threads cannot be publicly shared
            return False
        if isinstance(info, Mapping):
            return bool(info.get("is_shared"))
        return True
    except Exception:
        # Fail-closed: if thread share status cannot be verified, treat as shared
        return True


async def _is_thread_publicly_shared(thread_id: str | None) -> bool:
    return await is_thread_shared(thread_id)


async def sanitize_turn_watchlist_context(
    request: Any,
    *,
    thread_id: str | None = None,
    is_shared: bool = False,
    user_id: str | None = None,
    workspace_owner_id: str | None = None,
) -> None:
    """Strip personal watchlist context from ``request.additional_context`` if workspace or thread is shared."""
    raw = getattr(request, "additional_context", None)
    if not raw:
        return
    has_wl = any(is_personal_watchlist_context_item(item) for item in raw)
    if not has_wl:
        return
    thread_shared = await _is_thread_publicly_shared(thread_id) if not is_shared else True
    request.additional_context = strip_watchlist_context_if_shared(
        raw,
        is_shared=is_shared,
        thread_is_shared=thread_shared,
        user_id=user_id,
        workspace_owner_id=workspace_owner_id,
    )


def build_watchlist_context_reminder(
    additional_context: Sequence[Any] | None,
) -> str | None:
    """Build an inline ``<system-reminder>`` block from allowed ``WatchlistContext`` items."""
    if not additional_context:
        return None
    parts: list[str] = []
    for ctx in additional_context:
        ctx_type = str(_attr_or_key(ctx, "type") or "").strip().lower()
        if ctx_type != "watchlist_context":
            continue
        content = str(_attr_or_key(ctx, "content") or "").strip()
        if content:
            parts.append(content)
    if not parts:
        return None
    return "\n\n<system-reminder>\n" + "\n\n".join(parts) + "\n</system-reminder>"


async def precheck_private_watchlist_config(
    config: Mapping[str, Any] | None,
) -> tuple[str, str]:
    """Fail-closed config pre-check BEFORE acquiring any DB connection; returns ``(user_id, thread_id)``."""
    from src.dalton.colleague_outbound_guard import is_run_outbound_blocked
    from src.dalton.services.personal_integration_guard import (
        _is_non_dm_channel_external_id,
        extract_surface_context,
    )
    from src.dalton.settings import is_dalton_sharing_auth_enabled

    configurable = (config or {}).get("configurable") if isinstance(config, Mapping) else None
    if not isinstance(configurable, Mapping):
        configurable = {}
    ctx = extract_surface_context(config)
    user_id = str(ctx.get("caller_user_id") or "").strip()
    if not user_id:
        raise WatchlistPrivateSessionDeniedError(
            "missing_user_id",
            "缺少用户身份，无法访问个人关注列表。",
        )
    if is_company_system_user(user_id):
        raise WatchlistPrivateSessionDeniedError(
            "company_system_forbidden",
            "个人关注列表与自定义列仅限用户本人读写。",
        )

    if configurable.get("own_data") is False:
        raise WatchlistPrivateSessionDeniedError(
            "private_session_required",
            "该工具仅在本人私有会话中可用，共享线程或他人工作区无法读取或修改个人关注列表。",
        )
    if bool(configurable.get("is_shared", False)) or bool(
        configurable.get("thread_is_shared", False)
    ):
        raise WatchlistPrivateSessionDeniedError(
            "private_session_required",
            "该工具仅在本人私有会话中可用，共享线程或他人工作区无法读取或修改个人关注列表。",
        )
    ws_owner_hint = str(
        configurable.get("workspace_owner_id") or configurable.get("owner_id") or ""
    ).strip()
    if ws_owner_hint and ws_owner_hint != user_id:
        raise WatchlistPrivateSessionDeniedError(
            "private_session_required",
            "该工具仅在本人私有会话中可用，共享线程或他人工作区无法读取或修改个人关注列表。",
        )

    chat_type = ctx.get("chat_type")
    if chat_type is not None and chat_type != "dm":
        raise WatchlistPrivateSessionDeniedError(
            "private_session_required",
            "该工具仅在本人私有会话中可用，群聊或频道会话无法访问个人关注列表。",
        )
    if ctx.get("agent_role") == "analyst" and is_dalton_sharing_auth_enabled():
        if await is_run_outbound_blocked(config):
            raise WatchlistPrivateSessionDeniedError(
                "private_session_required",
                "该工具仅在本人私有会话中可用，当前会话存在外部共享约束。",
            )

    raw_tid = str(ctx.get("thread_id") or "").strip()
    tid = normalize_uuid(raw_tid) if raw_tid else None
    if tid is None:
        raise WatchlistPrivateSessionDeniedError(
            "private_session_required",
            "缺少服务端会话记录，无法验证当前对话为本人私有会话，已拒绝访问个人关注列表。",
        )

    if _is_non_dm_channel_external_id(ctx.get("external_thread_id")):
        raise WatchlistPrivateSessionDeniedError(
            "private_session_required",
            "该工具仅在本人私有会话中可用，群聊或频道会话无法访问个人关注列表。",
        )
    return user_id, tid


async def verify_personal_watchlist_thread_tx(
    conn: Any,
    *,
    config: Mapping[str, Any] | None,
) -> tuple[str, str]:
    """Authoritatively verify inside an active DB transaction that the turn is the caller's own private thread.

    Fail-closed everywhere:
    - Missing ``user_id``, system identity, missing/invalid ``thread_id``, missing DB thread row,
      owner mismatch, shared workspace/holder, ``is_shared=TRUE``, ``workspace_shared_at IS NOT NULL``,
      or non-DM channel thread all raise :class:`WatchlistPrivateSessionDeniedError`.
    - Locks ``conversation_threads`` ``FOR UPDATE`` and ``workspaces`` ``FOR SHARE`` inside the
      active transaction so tool verification/execution and concurrent ``POST /threads/{id}/share``
      serialize on the same row lock boundary.
    Returns ``(user_id, normalized_thread_id)``.
    """
    from src.dalton.services.personal_integration_guard import (
        _is_non_dm_channel_external_id,
    )

    user_id, tid = await precheck_private_watchlist_config(config)

    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT t.conversation_thread_id,
                   t.workspace_id,
                   COALESCE(t.user_id, w.user_id) AS thread_owner,
                   t.external_id AS thread_external_id,
                   COALESCE(t.is_shared, FALSE) AS is_shared,
                   t.workspace_shared_at,
                   w.user_id AS ws_owner,
                   EXISTS (
                       SELECT 1 FROM shared_workspaces sw
                       WHERE sw.workspace_id = t.workspace_id
                   ) AS is_shared_workspace
            FROM conversation_threads t
            JOIN workspaces w ON w.workspace_id = t.workspace_id
            WHERE t.conversation_thread_id = %s::uuid
            FOR UPDATE OF t
            FOR SHARE OF w
            """,
            (tid,),
        )
        row = await cur.fetchone()

    if not isinstance(row, Mapping):
        raise WatchlistPrivateSessionDeniedError(
            "private_session_required",
            "未找到对应的服务端会话记录，无法确认本人私有会话身份，已拒绝访问个人关注列表。",
        )

    thread_owner = str(row.get("thread_owner") or "").strip()
    ws_owner = str(row.get("ws_owner") or "").strip()
    if not thread_owner or thread_owner != user_id or not ws_owner or ws_owner != user_id:
        raise WatchlistPrivateSessionDeniedError(
            "private_session_required",
            "当前会话或工作区不属于你本人，已拒绝访问个人关注列表。",
        )
    if is_holder(ws_owner) or bool(row.get("is_shared_workspace")):
        raise WatchlistPrivateSessionDeniedError(
            "private_session_required",
            "共享工作区会话无法访问个人关注列表，请切换到本人私有会话。",
        )
    if bool(row.get("is_shared")) or row.get("workspace_shared_at") is not None:
        raise WatchlistPrivateSessionDeniedError(
            "private_session_required",
            "当前会话已开启分享，无法访问或修改个人关注列表。",
        )
    if _is_non_dm_channel_external_id(row.get("thread_external_id")):
        raise WatchlistPrivateSessionDeniedError(
            "private_session_required",
            "该工具仅在本人私有会话中可用，群聊或频道会话无法访问个人关注列表。",
        )

    return user_id, tid


async def verify_personal_watchlist_session(
    config: Mapping[str, Any] | None,
    *,
    conn: Any = None,
) -> tuple[str, str]:
    """Verify private-session ownership & unshared state in a short explicit DB transaction."""
    if conn is not None:
        return await verify_personal_watchlist_thread_tx(conn, config=config)
    async with get_db_connection() as db_conn, db_conn.transaction():
        return await verify_personal_watchlist_thread_tx(db_conn, config=config)


def dispatch_price_monitor_signal(service: Any, raw_data: Any) -> None:
    """Route Redis target-change pub/sub messages to automation reload vs target reload."""
    decoded = (
        raw_data.decode("utf-8", errors="ignore")
        if isinstance(raw_data, bytes)
        else str(raw_data or "")
    )
    if decoded.strip() == "__automations__":
        service.request_automations_reload()
    else:
        service.request_targets_reload(raw_data)


__all__ = [
    "PERSONAL_WATCHLIST_TOOL_NAMES",
    "WatchlistPrivateSessionDeniedError",
    "build_watchlist_context_reminder",
    "dispatch_price_monitor_signal",
    "get_db_connection",
    "is_personal_watchlist_context_item",
    "is_personal_watchlist_turn_allowed",
    "is_thread_shared",
    "precheck_private_watchlist_config",
    "sanitize_turn_watchlist_context",
    "strip_watchlist_context_if_shared",
    "verify_personal_watchlist_session",
    "verify_personal_watchlist_thread_tx",
]
