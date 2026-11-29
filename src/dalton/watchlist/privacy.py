"""Privacy boundary helpers, inline context injection, and signal routing for Personal Watchlist."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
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
    """Persist server-side private-watchlist turn marker inside the active transaction."""
    from src.dalton.services.personal_integration_guard import _resolve_turn_index_tx

    turn_index = await _resolve_turn_index_tx(
        conn,
        thread_id=thread_id,
        response_id=str(response_id or ""),
        hint=turn_index_hint,
    )

    existing: set[int] = set()
    if isinstance(thread_metadata, Mapping):
        raw_turns = thread_metadata.get(PERSONAL_WATCHLIST_TURNS_METADATA_KEY)
        if isinstance(raw_turns, list):
            for item in raw_turns:
                if isinstance(item, int) and not isinstance(item, bool):
                    existing.add(item)
    updated_turns = sorted(existing | {int(turn_index)})

    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE conversation_threads
            SET metadata = jsonb_set(
                    COALESCE(metadata, '{}'::jsonb),
                    '{personal_watchlist_turns}',
                    %s::jsonb,
                    true
                )
            WHERE conversation_thread_id = %s::uuid
            """,
            (Jsonb(updated_turns), thread_id),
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
    return int(turn_index)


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


def redact_non_owner_watchlist_replay_lines(
    replay_lines: Sequence[Any],
    *,
    rows: Any = None,
    page: Any = None,
) -> list[Any]:
    """Redact personal watchlist tool events & marked turn bodies on non-owner normal thread replay."""
    from src.server.services.history.replay.lines import Line

    marked_turns: set[int] = set()
    if rows is not None:
        marked_turns.update(
            extract_personal_watchlist_turns(
                getattr(rows, "thread", None),
                getattr(rows, "responses_by_turn", None),
            )
        )
    parts = getattr(page, "parts", None)
    if isinstance(parts, Iterable):
        for part in parts:
            part_rows = getattr(part, "rows", None)
            if part_rows is not None:
                marked_turns.update(
                    extract_personal_watchlist_turns(
                        getattr(part_rows, "thread", None),
                        getattr(part_rows, "responses_by_turn", None),
                    )
                )

    parsed_items: list[tuple[Any, str, dict[str, Any] | None]] = []
    has_watchlist_tool_or_ctx = False
    last_turn: int | None = None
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
        ti = _coerce_turn_int(data.get("turn_index"))
        if ti is not None:
            last_turn = ti
        else:
            ti = last_turn
        if ev == "tool_calls" and isinstance(data.get("tool_calls"), list):
            for call in data["tool_calls"]:
                if isinstance(call, Mapping) and call.get("name") in PERSONAL_WATCHLIST_TOOL_NAMES:
                    has_watchlist_tool_or_ctx = True
                    if ti is not None:
                        marked_turns.add(ti)
        elif ev == "user_message":
            meta = data.get("metadata")
            if isinstance(meta, Mapping) and isinstance(meta.get("additional_context"), list):
                if any(
                    is_personal_watchlist_context_item(item)
                    for item in meta["additional_context"]
                ):
                    has_watchlist_tool_or_ctx = True
        parsed_items.append((line, ev, data))

    if not marked_turns and not has_watchlist_tool_or_ctx:
        return list(replay_lines)

    call_names: dict[str, str | None] = {}
    notice_emitted: set[int] = set()
    cur_turn: int | None = None
    out_lines: list[Any] = []

    for line, ev, data in parsed_items:
        if data is None:
            out_lines.append(line)
            continue
        ti = _coerce_turn_int(data.get("turn_index"))
        if ti is not None:
            cur_turn = ti
        else:
            ti = cur_turn

        modified = False
        if ev == "user_message":
            meta = data.get("metadata")
            if isinstance(meta, Mapping) and isinstance(meta.get("additional_context"), list):
                filtered = [
                    item
                    for item in meta["additional_context"]
                    if not is_personal_watchlist_context_item(item)
                ]
                if len(filtered) != len(meta["additional_context"]):
                    data = {
                        **data,
                        "metadata": {**meta, "additional_context": filtered},
                    }
                    modified = True

        elif ev == "tool_calls" and isinstance(data.get("tool_calls"), list):
            new_calls = []
            for call in data["tool_calls"]:
                if isinstance(call, Mapping):
                    name = call.get("name")
                    cid = call.get("id")
                    if cid:
                        call_names[str(cid)] = str(name) if isinstance(name, str) else ""
                    if name in PERSONAL_WATCHLIST_TOOL_NAMES:
                        new_calls.append({**call, "args": {}})
                        modified = True
                        continue
                new_calls.append(call)
            if modified:
                data = {**data, "tool_calls": new_calls}

        elif ev == "tool_call_result":
            cid = data.get("tool_call_id")
            cname = call_names.get(str(cid)) if cid else None
            if cid:
                call_names[str(cid)] = None
            is_wl_result = (
                cname in PERSONAL_WATCHLIST_TOOL_NAMES
                or (cname is None and ti is not None and ti in marked_turns)
            )
            if is_wl_result:
                data = {k: v for k, v in data.items() if k != "artifact"}
                data["content"] = ""
                modified = True

        elif ev == "message_chunk" and ti is not None and ti in marked_turns:
            if data.get("role") in (None, "assistant"):
                if ti in notice_emitted:
                    continue
                notice_emitted.add(ti)
                replacement: dict[str, Any] = {
                    "turn_index": ti,
                    "agent": "main",
                    "id": data.get("id") or f"redacted-watchlist-{ti}",
                    "role": "assistant",
                    "content": PERSONAL_WATCHLIST_TURN_HIDDEN_NOTICE,
                    "content_type": "text",
                    "finish_reason": "stop",
                    "phase": "final_answer",
                }
                if data.get("thread_id") is not None:
                    replacement["thread_id"] = data["thread_id"]
                data = replacement
                modified = True

        elif ev == "artifact" and ti is not None and ti in marked_turns:
            continue

        if modified:
            out_lines.append(
                Line(
                    ev,
                    getattr(line, "flags", ""),
                    json.dumps(data, ensure_ascii=False, default=str),
                )
            )
        else:
            out_lines.append(line)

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
    "PERSONAL_WATCHLIST_TOOL_NAMES",
    "PERSONAL_WATCHLIST_TOUCHED_METADATA_KEY",
    "PERSONAL_WATCHLIST_TURNS_METADATA_KEY",
    "PERSONAL_WATCHLIST_TURN_HIDDEN_NOTICE",
    "WatchlistPrivateSessionDeniedError",
    "build_watchlist_context_reminder",
    "dispatch_price_monitor_signal",
    "extract_personal_watchlist_turns",
    "get_db_connection",
    "is_personal_watchlist_context_item",
    "is_personal_watchlist_turn_allowed",
    "is_thread_shared",
    "mark_personal_watchlist_turn_tx",
    "precheck_private_watchlist_config",
    "redact_non_owner_watchlist_replay_lines",
    "sanitize_turn_watchlist_context",
    "strip_watchlist_context_if_shared",
    "verify_personal_watchlist_session",
    "verify_personal_watchlist_thread_tx",
]
