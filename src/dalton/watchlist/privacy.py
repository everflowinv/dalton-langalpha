"""Privacy boundary helpers, inline context injection, and signal routing for Personal Watchlist."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src.dalton.company_identity import is_company_system_user
from src.server.database import pool as _db_pool
from src.server.utils.pg_sanitize import normalize_uuid

PERSONAL_WATCHLIST_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "watchlist_query_metrics",
        "watchlist_create_custom_column",
        "watchlist_apply_table_state",
        "dalton_coverage",
    }
)

PERSONAL_WATCHLIST_TURN_HIDDEN_NOTICE = "这段回复引用了个人观察名单，分享时已隐藏"
PERSONAL_WATCHLIST_START_TURN_METADATA_KEY = "personal_watchlist_start_turn"
PERSONAL_WATCHLIST_TURNS_METADATA_KEY = "personal_watchlist_turns"
PERSONAL_WATCHLIST_TOUCHED_METADATA_KEY = "personal_watchlist_touched"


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
    """Return True if an ``additional_context`` or ``widget_contexts`` item carries personal watchlist data."""
    if ctx is None:
        return False
    ctx_type = str(_attr_or_key(ctx, "type") or "").strip().lower()
    if ctx_type in ("watchlist_context", "watchlist", "personal_watchlist", "coverage"):
        return True
    widget_type = str(_attr_or_key(ctx, "widget_type") or "").strip().lower()
    if widget_type in _PERSONAL_WATCHLIST_WIDGET_TYPES:
        return True
    top_tab = str(_attr_or_key(ctx, "tab") or "").strip().lower()
    if top_tab == "coverage":
        return True
    top_source = str(_attr_or_key(ctx, "source") or "").strip().lower()
    if top_source in _PERSONAL_WATCHLIST_WIDGET_TYPES:
        return True
    data = _attr_or_key(ctx, "data")
    if isinstance(data, Mapping):
        tab = str(data.get("tab") or "").strip().lower()
        if tab == "coverage":
            return True
        if str(data.get("source") or "").strip().lower() in _PERSONAL_WATCHLIST_WIDGET_TYPES:
            return True
    if ctx_type == "widget":
        return False
    if ctx_type == "text":
        content = str(_attr_or_key(ctx, "content") or "").strip().lower()
        if any(marker in content for marker in _PERSONAL_WATCHLIST_TEXT_MARKERS):
            return True
    return False


def strip_personal_watchlist_from_user_metadata(
    meta: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], bool]:
    """Strip personal watchlist items from user message ``additional_context`` and ``widget_contexts``."""
    if not isinstance(meta, Mapping):
        return {}, False
    out = dict(meta)
    changed = False
    for key in ("additional_context", "widget_contexts"):
        raw_list = out.get(key)
        if isinstance(raw_list, list):
            filtered = [item for item in raw_list if not is_personal_watchlist_context_item(item)]
            if len(filtered) != len(raw_list):
                out[key] = filtered
                changed = True
    return out, changed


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


async def _is_watchlist_context_effectively_private_tx(
    conn: Any,
    *,
    thread_id: str | None,
    workspace_id: str,
    user_id: str,
    allow_missing_thread: bool = True,
) -> bool:
    """Evaluate the same server-side effective privacy boundary used by watchlist tools."""
    from src.dalton.services.personal_integration_guard import (
        _is_non_dm_channel_external_id,
        _is_workspace_effectively_private_tx,
    )

    norm_ws_id = normalize_uuid(str(workspace_id or "").strip())
    if norm_ws_id is None:
        return False

    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT workspace_id, user_id AS ws_owner, config AS ws_config
            FROM workspaces
            WHERE workspace_id = %s::uuid
            FOR SHARE
            """,
            (norm_ws_id,),
        )
        ws_row = await cur.fetchone()
    if not isinstance(ws_row, Mapping):
        return False

    ws_owner = str(ws_row.get("ws_owner") or "").strip()
    if not ws_owner or ws_owner != user_id:
        return False

    ws_private = await _is_workspace_effectively_private_tx(
        conn,
        workspace_id=norm_ws_id,
        ws_owner=ws_owner,
        ws_config=ws_row.get("ws_config"),
        caller_user_id=user_id,
    )
    if not ws_private:
        return False

    norm_tid = normalize_uuid(str(thread_id or "").strip())
    if norm_tid is None:
        return allow_missing_thread

    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT t.conversation_thread_id,
                   t.workspace_id,
                   COALESCE(t.user_id, w.user_id) AS thread_owner,
                   t.external_id AS thread_external_id,
                   COALESCE(t.is_shared, FALSE) AS is_shared,
                   t.workspace_shared_at
            FROM conversation_threads t
            JOIN workspaces w ON w.workspace_id = t.workspace_id
            WHERE t.conversation_thread_id = %s::uuid
            FOR SHARE OF t
            """,
            (norm_tid,),
        )
        t_row = await cur.fetchone()

    if not isinstance(t_row, Mapping):
        return allow_missing_thread

    thread_owner = str(t_row.get("thread_owner") or "").strip()
    if not thread_owner or thread_owner != user_id:
        return False
    if bool(t_row.get("is_shared")) or t_row.get("workspace_shared_at") is not None:
        return False
    if _is_non_dm_channel_external_id(t_row.get("thread_external_id")):
        return False
    return True


async def sanitize_turn_watchlist_context(
    request: Any,
    *,
    thread_id: str | None = None,
    workspace_id: str | None = None,
    is_shared: bool = False,
    user_id: str | None = None,
    workspace_owner_id: str | None = None,
    agent_role: str | None = None,
    extra_configurable: Mapping[str, Any] | None = None,
) -> None:
    """Strip personal watchlist context from ``request.additional_context`` unless effectively private.

    Uses the same server-side effective privacy boundary as watchlist tools (including
    ``is_shared=false`` workspaces that are colleague-readable under Dalton workspace sharing).
    """
    from src.dalton.services.personal_integration_guard import (
        _is_non_dm_channel_external_id,
        extract_surface_context,
    )

    raw = getattr(request, "additional_context", None)
    if not raw:
        return
    has_wl = any(is_personal_watchlist_context_item(item) for item in raw)
    if not has_wl:
        return

    uid = str(user_id or "").strip()
    basic_ok = (
        bool(uid)
        and not is_company_system_user(uid)
        and is_personal_watchlist_turn_allowed(
            is_shared=is_shared,
            thread_is_shared=False,
            user_id=uid,
            workspace_owner_id=workspace_owner_id,
        )
    )
    if basic_ok and isinstance(extra_configurable, Mapping):
        surf_ctx = extract_surface_context(
            {"configurable": {**dict(extra_configurable), "user_id": uid, "agent_role": agent_role or ""}}
        )
        chat_type = surf_ctx.get("chat_type")
        if chat_type is not None and chat_type != "dm":
            basic_ok = False
        if _is_non_dm_channel_external_id(surf_ctx.get("external_thread_id")):
            basic_ok = False

    if not basic_ok:
        request.additional_context = [
            item for item in raw if not is_personal_watchlist_context_item(item)
        ]
        return

    ws_id_str = str(workspace_id or "").strip()
    if ws_id_str:
        try:
            async with get_db_connection() as db_conn, db_conn.transaction():
                effectively_private = await _is_watchlist_context_effectively_private_tx(
                    db_conn,
                    thread_id=thread_id,
                    workspace_id=ws_id_str,
                    user_id=uid,
                    allow_missing_thread=True,
                )
        except Exception:
            # Fail-closed: if effective privacy cannot be verified, strip personal watchlist context
            effectively_private = False
        if not effectively_private:
            request.additional_context = [
                item for item in raw if not is_personal_watchlist_context_item(item)
            ]
        return

    thread_shared = await _is_thread_publicly_shared(thread_id)
    request.additional_context = strip_watchlist_context_if_shared(
        raw,
        is_shared=is_shared,
        thread_is_shared=thread_shared,
        user_id=user_id,
        workspace_owner_id=workspace_owner_id,
    )


async def admit_and_mark_watchlist_context_injection(
    request: Any,
    *,
    inline_target_present: bool,
    thread_id: str | None,
    workspace_id: str | None,
    user_id: str | None,
    workspace_owner_id: str | None = None,
    is_shared: bool = False,
    run_id: str | None = None,
    turn_index: int | None = None,
    agent_role: str | None = None,
    extra_configurable: Mapping[str, Any] | None = None,
) -> tuple[str | None, bool]:
    """Verify effective privacy and persist thread start turn before injecting ``watchlist_context``.

    Runs the exact same transactional ``verify_personal_watchlist_session`` check (``FOR UPDATE OF t``,
    ``FOR SHARE OF w``, ``_is_workspace_effectively_private_tx``, and atomic ``personal_watchlist_start_turn``
    persistence) right before inline reminder injection. Returns ``(reminder_text, allowed)``.
    """
    raw = getattr(request, "additional_context", None)
    if not inline_target_present or not raw:
        return None, True
    if not any(is_personal_watchlist_context_item(item) for item in raw):
        return None, True

    configurable: dict[str, Any] = dict(extra_configurable or {})
    configurable.update(
        {
            "user_id": str(user_id or "").strip(),
            "thread_id": str(thread_id or "").strip(),
            "workspace_id": str(workspace_id or "").strip(),
            "turn_admitted_workspace_id": str(workspace_id or "").strip(),
            "workspace_owner_id": str(workspace_owner_id or user_id or "").strip(),
            "is_shared": bool(is_shared),
            "run_id": str(run_id or "").strip(),
            "agent_role": str(agent_role or "").strip(),
        }
    )
    if turn_index is not None:
        configurable["turn_index"] = int(turn_index)

    try:
        await verify_personal_watchlist_session(
            {"configurable": configurable},
            mark_turn=True,
        )
    except Exception:
        request.additional_context = [
            item for item in raw if not is_personal_watchlist_context_item(item)
        ]
        return None, False

    return build_watchlist_context_reminder(request.additional_context), True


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
    *,
    check_outbound: bool = True,
    conn: Any = None,
) -> tuple[str, str]:
    """Fail-closed config pre-check; returns ``(user_id, thread_id)``.

    When ``conn`` is supplied, the analyst outbound-guard check runs on the caller's
    held transaction connection instead of acquiring a second pool connection.
    """
    from src.dalton.colleague_outbound_guard import (
        OUTBOUND_BLOCKED_METADATA_KEY,
        is_run_outbound_blocked,
    )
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
        if check_outbound:
            if await is_run_outbound_blocked(config, conn=conn):
                raise WatchlistPrivateSessionDeniedError(
                    "private_session_required",
                    "该工具仅在本人私有会话中可用，当前会话存在外部共享约束。",
                )
        elif bool(configurable.get(OUTBOUND_BLOCKED_METADATA_KEY)):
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


async def mark_personal_watchlist_turn_tx(
    conn: Any,
    *,
    thread_id: str,
    thread_metadata: Any = None,
    response_id: str | None = None,
    turn_index_hint: int | None = None,
) -> int:
    """Persist server-side thread-level private start turn (and internal per-turn marker) in the active transaction."""
    from src.dalton.services.personal_integration_guard import _resolve_turn_index_tx

    turn_index = await _resolve_turn_index_tx(
        conn,
        thread_id=thread_id,
        response_id=str(response_id or ""),
        hint=turn_index_hint,
    )

    existing_turns: set[int] = set()
    existing_start: int | None = None
    if isinstance(thread_metadata, Mapping):
        raw_start = _coerce_turn_int(
            thread_metadata.get(PERSONAL_WATCHLIST_START_TURN_METADATA_KEY)
        )
        if raw_start is not None:
            existing_start = raw_start
        raw_turns = thread_metadata.get(PERSONAL_WATCHLIST_TURNS_METADATA_KEY)
        if isinstance(raw_turns, list):
            for item in raw_turns:
                ti = _coerce_turn_int(item)
                if ti is not None:
                    existing_turns.add(ti)
    updated_turns = sorted(existing_turns | {int(turn_index)})
    start_candidates = [int(turn_index)]
    if existing_start is not None:
        start_candidates.append(existing_start)
    if updated_turns:
        start_candidates.append(updated_turns[0])
    start_turn = min(start_candidates)

    meta_patch = {
        PERSONAL_WATCHLIST_START_TURN_METADATA_KEY: start_turn,
        PERSONAL_WATCHLIST_TURNS_METADATA_KEY: updated_turns,
    }

    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE conversation_threads
            SET metadata = COALESCE(metadata, '{}'::jsonb) || %s::jsonb
            WHERE conversation_thread_id = %s::uuid
            """,
            (Jsonb(meta_patch), thread_id),
        )
        norm_rid = normalize_uuid(str(response_id or "").strip())
        if norm_rid is not None:
            await cur.execute(
                """
                UPDATE conversation_responses
                SET metadata = COALESCE(metadata, '{}'::jsonb) || %s::jsonb
                WHERE conversation_response_id = %s::uuid
                """,
                (Jsonb({PERSONAL_WATCHLIST_TOUCHED_METADATA_KEY: True}), norm_rid),
            )
    return int(start_turn)


async def verify_personal_watchlist_thread_tx(
    conn: Any,
    *,
    config: Mapping[str, Any] | None,
    mark_turn: bool = True,
) -> tuple[str, str]:
    """Authoritatively verify inside an active DB transaction that the turn is the caller's own private thread.

    Fail-closed everywhere:
    - Missing ``user_id``, system identity, missing/invalid ``thread_id``, missing DB thread row,
      owner mismatch, organization shared workspace / holder, Dalton colleague-visible workspace
      (reusing ``_is_workspace_effectively_private_tx``), ``is_shared=TRUE``,
      ``workspace_shared_at IS NOT NULL``, analyst outbound block, or non-DM channel thread all
      raise :class:`WatchlistPrivateSessionDeniedError`.
    - Locks ``conversation_threads`` ``FOR UPDATE`` and ``workspaces`` ``FOR SHARE`` inside the
      active transaction so tool verification/execution and concurrent ``POST /threads/{id}/share``
      serialize on the same row lock boundary.
    - When ``mark_turn=True`` and verification succeeds, persists the server-side turn marker in
      the same transaction before any watchlist data is returned.
    Returns ``(user_id, normalized_thread_id)``.
    """
    from src.dalton.services.personal_integration_guard import (
        _is_non_dm_channel_external_id,
        _is_workspace_effectively_private_tx,
        extract_surface_context,
    )

    user_id, tid = await precheck_private_watchlist_config(
        config, check_outbound=True, conn=conn
    )
    ctx = extract_surface_context(config)

    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT t.conversation_thread_id,
                   t.workspace_id,
                   COALESCE(t.user_id, w.user_id) AS thread_owner,
                   t.external_id AS thread_external_id,
                   COALESCE(t.is_shared, FALSE) AS is_shared,
                   t.workspace_shared_at,
                   t.metadata AS thread_metadata,
                   w.user_id AS ws_owner,
                   w.config AS ws_config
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
    ws_id = str(row.get("workspace_id") or "").strip()
    if not thread_owner or thread_owner != user_id or not ws_owner or ws_owner != user_id:
        raise WatchlistPrivateSessionDeniedError(
            "private_session_required",
            "当前会话或工作区不属于你本人，已拒绝访问个人关注列表。",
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

    ws_private = await _is_workspace_effectively_private_tx(
        conn,
        workspace_id=ws_id,
        ws_owner=ws_owner,
        ws_config=row.get("ws_config"),
        caller_user_id=user_id,
    )
    if not ws_private:
        raise WatchlistPrivateSessionDeniedError(
            "private_session_required",
            "共享或对同事可见的工作区无法访问个人关注列表，请切换到本人私有会话。",
        )

    if mark_turn:
        await mark_personal_watchlist_turn_tx(
            conn,
            thread_id=tid,
            thread_metadata=row.get("thread_metadata"),
            response_id=ctx.get("response_id"),
            turn_index_hint=ctx.get("turn_index"),
        )

    return user_id, tid


async def verify_personal_watchlist_session(
    config: Mapping[str, Any] | None,
    *,
    conn: Any = None,
    mark_turn: bool = True,
) -> tuple[str, str]:
    """Verify private-session ownership & unshared state in a short explicit DB transaction."""
    if conn is not None:
        return await verify_personal_watchlist_thread_tx(
            conn, config=config, mark_turn=mark_turn
        )
    async with get_db_connection() as db_conn, db_conn.transaction():
        return await verify_personal_watchlist_thread_tx(
            db_conn, config=config, mark_turn=mark_turn
        )


def _coerce_turn_int(val: Any) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, str):
        s = val.strip()
        if s.isdigit():
            return int(s)
    return None


def extract_personal_watchlist_turns(
    thread_row: Mapping[str, Any] | None = None,
    responses_by_turn: Mapping[Any, Any] | None = None,
) -> frozenset[int]:
    """Extract server-persisted turn indexes that invoked private personal watchlist data."""
    turns: set[int] = set()
    if isinstance(thread_row, Mapping):
        sources: list[Any] = [thread_row.get(PERSONAL_WATCHLIST_TURNS_METADATA_KEY)]
        meta = thread_row.get("metadata")
        if isinstance(meta, Mapping):
            sources.append(meta.get(PERSONAL_WATCHLIST_TURNS_METADATA_KEY))
        for raw_list in sources:
            if isinstance(raw_list, (list, tuple, set, frozenset)):
                for item in raw_list:
                    ti = _coerce_turn_int(item)
                    if ti is not None:
                        turns.add(ti)

    if isinstance(responses_by_turn, Mapping):
        for turn_key, resp_val in responses_by_turn.items():
            resp_items: list[Mapping[str, Any]] = []
            if isinstance(resp_val, Mapping):
                resp_items.append(resp_val)
            elif isinstance(resp_val, (list, tuple)):
                resp_items.extend(r for r in resp_val if isinstance(r, Mapping))
            for resp in resp_items:
                meta = resp.get("metadata")
                if isinstance(meta, Mapping) and bool(
                    meta.get(PERSONAL_WATCHLIST_TOUCHED_METADATA_KEY)
                ):
                    ti = _coerce_turn_int(resp.get("turn_index"))
                    if ti is None:
                        ti = _coerce_turn_int(turn_key)
                    if ti is not None:
                        turns.add(ti)

    return frozenset(turns)


def extract_personal_watchlist_start_turn(
    thread_row: Mapping[str, Any] | None = None,
    responses_by_turn: Mapping[Any, Any] | None = None,
) -> int | None:
    """Extract the earliest server-persisted turn index that touched private personal watchlist data."""
    candidates: list[int] = []
    if isinstance(thread_row, Mapping):
        for raw_val in (
            thread_row.get(PERSONAL_WATCHLIST_START_TURN_METADATA_KEY),
            (
                thread_row["metadata"].get(PERSONAL_WATCHLIST_START_TURN_METADATA_KEY)
                if isinstance(thread_row.get("metadata"), Mapping)
                else None
            ),
        ):
            ti = _coerce_turn_int(raw_val)
            if ti is not None:
                candidates.append(ti)

    legacy_turns = extract_personal_watchlist_turns(thread_row, responses_by_turn)
    if legacy_turns:
        candidates.append(min(legacy_turns))

    return min(candidates) if candidates else None


async def resolve_fork_watchlist_metadata_tx(
    conn: Any,
    *,
    source_thread_id: str,
    cut: Any,
    kept_turn_indexes: Sequence[int] = (),
    lineage: Any = None,
) -> dict[str, Any]:
    """Resolve personal watchlist privacy metadata inherited by a fork, clipped to the cut.

    Reads the source thread's persisted ``metadata`` (with ``FOR SHARE``) and any legacy
    ``conversation_responses`` touch markers up to the fork's inclusive cut bound on ``conn``.
    If the cut is strictly before the source's private start turn (or keeps no turns),
    returns ``{}`` so the fork does not inherit a private start turn.
    """
    from src.dalton.services.purge_fence import fork_max_inclusive_turn

    if not callable(getattr(conn, "cursor", None)):
        return {}
    src_id = normalize_uuid(source_thread_id)
    if src_id is None:
        return {}

    max_turn = fork_max_inclusive_turn(cut, kept_turn_indexes, lineage=lineage)
    if max_turn is None or max_turn < 0:
        return {}

    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT metadata
            FROM conversation_threads
            WHERE conversation_thread_id = %s::uuid
            FOR SHARE
            """,
            (src_id,),
        )
        src_row = await cur.fetchone()
        if not isinstance(src_row, Mapping):
            return {}

        src_meta = src_row.get("metadata")
        candidates: list[int] = []
        clipped_turns: list[int] = []

        if isinstance(src_meta, Mapping):
            raw_start = _coerce_turn_int(
                src_meta.get(PERSONAL_WATCHLIST_START_TURN_METADATA_KEY)
            )
            if raw_start is not None and raw_start <= max_turn:
                candidates.append(raw_start)
            raw_turns = src_meta.get(PERSONAL_WATCHLIST_TURNS_METADATA_KEY)
            if isinstance(raw_turns, (list, tuple, set, frozenset)):
                clipped_turns = sorted(
                    {
                        ti
                        for item in raw_turns
                        if (ti := _coerce_turn_int(item)) is not None and ti <= max_turn
                    }
                )
                if clipped_turns:
                    candidates.append(clipped_turns[0])

        await cur.execute(
            """
            SELECT MIN(turn_index) AS min_touched_turn
            FROM conversation_responses
            WHERE conversation_thread_id = %s::uuid
              AND turn_index <= %s
              AND metadata->>'personal_watchlist_touched' = 'true'
            """,
            (src_id, max_turn),
        )
        resp_row = await cur.fetchone()
        if isinstance(resp_row, Mapping):
            min_touched = _coerce_turn_int(resp_row.get("min_touched_turn"))
            if min_touched is not None and min_touched <= max_turn:
                candidates.append(min_touched)

    if not candidates:
        return {}

    inherited_start = min(candidates)
    out: dict[str, Any] = {
        PERSONAL_WATCHLIST_START_TURN_METADATA_KEY: inherited_start,
    }
    if clipped_turns:
        out[PERSONAL_WATCHLIST_TURNS_METADATA_KEY] = clipped_turns
    return out


def build_hidden_watchlist_turn_chunk(
    turn_index: int,
    *,
    thread_id: Any = None,
    chunk_id: Any = None,
) -> dict[str, Any]:
    """Build the single fixed assistant notice chunk emitted for hidden turns ``>= start_turn``."""
    payload: dict[str, Any] = {
        "turn_index": int(turn_index),
        "agent": "main",
        "id": str(chunk_id) if chunk_id else f"redacted-watchlist-{turn_index}",
        "role": "assistant",
        "content": PERSONAL_WATCHLIST_TURN_HIDDEN_NOTICE,
        "content_type": "text",
        "finish_reason": "stop",
        "phase": "final_answer",
    }
    if thread_id is not None:
        payload["thread_id"] = thread_id
    return payload


def _user_meta_has_personal_watchlist(meta: Any) -> bool:
    if not isinstance(meta, Mapping):
        return False
    for key in ("additional_context", "widget_contexts"):
        raw_list = meta.get(key)
        if isinstance(raw_list, list) and any(
            is_personal_watchlist_context_item(item) for item in raw_list
        ):
            return True
    return False


def redact_non_owner_watchlist_replay_lines(
    replay_lines: Sequence[Any],
    *,
    rows: Any = None,
    page: Any = None,
) -> list[Any]:
    """Hide turns from the thread's persisted private watchlist start turn onward on non-owner replay.

    The private start turn is determined strictly from server-persisted metadata on the replayed
    thread (never inferred from tool names or borrowed ancestor rows outside the cut).
    Turns strictly before ``start_turn`` are left untouched. From ``start_turn`` onward, only
    sanitized ``user_message`` frames (and ``fork_divider`` framing) are kept; all assistant text,
    reasoning, tool calls/results, artifacts, steering, and subagent events are suppressed and
    replaced by one fixed notice per turn.
    """
    from src.server.services.history.replay.lines import Line

    _ = page
    start_turn: int | None = None
    if rows is not None:
        start_turn = extract_personal_watchlist_start_turn(
            getattr(rows, "thread", None),
            getattr(rows, "responses_by_turn", None),
        )

    if start_turn is None:
        return list(replay_lines)

    parsed_items: list[tuple[Any, str, dict[str, Any] | None]] = []
    for line in replay_lines:
        ev = getattr(line, "event", "")
        raw_json = getattr(line, "data_json", "")
        try:
            data = json.loads(raw_json) if isinstance(raw_json, str) else None
        except Exception:
            data = None
        if not isinstance(data, dict):
            parsed_items.append((line, ev, None))
            continue
        parsed_items.append((line, ev, data))

    thread_id_fallback = getattr(rows, "thread_id", None) if rows is not None else None
    notice_emitted: set[int] = set()
    cur_turn: int | None = None
    active_hidden_turn: int | None = None
    active_hidden_tid: Any = thread_id_fallback
    out_lines: list[Any] = []

    def _flush_pending_notice() -> None:
        nonlocal active_hidden_turn
        if active_hidden_turn is not None and active_hidden_turn not in notice_emitted:
            notice_emitted.add(active_hidden_turn)
            chunk = build_hidden_watchlist_turn_chunk(
                active_hidden_turn,
                thread_id=active_hidden_tid,
            )
            out_lines.append(
                Line("message_chunk", "", json.dumps(chunk, ensure_ascii=False, default=str))
            )
        active_hidden_turn = None

    for line, ev, data in parsed_items:
        if data is None:
            if cur_turn is not None and cur_turn < start_turn:
                out_lines.append(line)
            continue

        ti = _coerce_turn_int(data.get("turn_index"))
        if ti is not None:
            if active_hidden_turn is not None and ti != active_hidden_turn:
                _flush_pending_notice()
            cur_turn = ti
        else:
            ti = cur_turn

        is_hidden = ti is not None and ti >= start_turn
        if not is_hidden:
            out_lines.append(line)
            continue

        if ev == "fork_divider":
            _flush_pending_notice()
            out_lines.append(line)
            continue

        if ti is not None:
            active_hidden_turn = ti
            if data.get("thread_id") is not None:
                active_hidden_tid = data["thread_id"]

        if ev == "user_message":
            meta = data.get("metadata")
            cleaned_meta, changed = strip_personal_watchlist_from_user_metadata(meta)
            if changed:
                out_data = {**data, "metadata": cleaned_meta}
                out_lines.append(
                    Line(
                        ev,
                        getattr(line, "flags", ""),
                        json.dumps(out_data, ensure_ascii=False, default=str),
                    )
                )
            else:
                out_lines.append(line)
            continue

        if ev == "message_chunk" and ti is not None:
            agent = data.get("agent")
            role = data.get("role")
            if role in (None, "assistant") and agent in (None, "", "main", "ptc"):
                if ti not in notice_emitted:
                    notice_emitted.add(ti)
                    chunk = build_hidden_watchlist_turn_chunk(
                        ti,
                        thread_id=data.get("thread_id", active_hidden_tid),
                        chunk_id=data.get("id"),
                    )
                    out_lines.append(
                        Line(
                            "message_chunk",
                            getattr(line, "flags", ""),
                            json.dumps(chunk, ensure_ascii=False, default=str),
                        )
                    )
            continue

        # All other events in hidden turns (tool_calls, tool_call_result, artifact,
        # steering_delivered, subagent events, thinking, status, etc.) are dropped.

    _flush_pending_notice()
    return out_lines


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
    "PERSONAL_WATCHLIST_START_TURN_METADATA_KEY",
    "PERSONAL_WATCHLIST_TOOL_NAMES",
    "PERSONAL_WATCHLIST_TOUCHED_METADATA_KEY",
    "PERSONAL_WATCHLIST_TURNS_METADATA_KEY",
    "PERSONAL_WATCHLIST_TURN_HIDDEN_NOTICE",
    "WatchlistPrivateSessionDeniedError",
    "admit_and_mark_watchlist_context_injection",
    "build_hidden_watchlist_turn_chunk",
    "build_watchlist_context_reminder",
    "dispatch_price_monitor_signal",
    "extract_personal_watchlist_start_turn",
    "extract_personal_watchlist_turns",
    "get_db_connection",
    "resolve_fork_watchlist_metadata_tx",
    "is_personal_watchlist_context_item",
    "is_personal_watchlist_turn_allowed",
    "is_thread_shared",
    "mark_personal_watchlist_turn_tx",
    "precheck_private_watchlist_config",
    "redact_non_owner_watchlist_replay_lines",
    "sanitize_turn_watchlist_context",
    "strip_personal_watchlist_from_user_metadata",
    "strip_watchlist_context_if_shared",
    "verify_personal_watchlist_session",
    "verify_personal_watchlist_thread_tx",
]
