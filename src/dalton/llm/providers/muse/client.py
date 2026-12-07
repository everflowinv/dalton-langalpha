"""Dalton-owned Meta Muse client builder and session header derivation (P0N.2, G5.2 R6-10)."""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import logging
import secrets
import time
import uuid
from collections.abc import Mapping
from typing import Any

from src.dalton.llm.providers.muse.oauth import (
    MUSE_DEFAULT_BASE_URL,
    MUSE_PROVIDER,
    _muse_key_fp,
    get_active_muse_context,
    mark_muse_token_invalid,
)
from src.llms.extension import ChatCodexOpenAI

logger = logging.getLogger(__name__)

MUSE_CLI_USER_AGENT = (
    "muse-build/1.4.12 (non-interactive; macos-aarch64; "
    "build 80d5266d8a4cb84d6d4ec595a4ef39cc596fa128)"
)
MUSE_CLIENT_ID_HEADER = "tbh:exec"
MUSE_AGENT_ROLE_HEADER = "main"

# Muse-wire alias for the local `Task` tool: outgoing `Task` declarations,
# `tool_choice`, and history calls map to `DaltonTask` (or a collision-free
# suffix) on the Muse wire, and incoming tool calls are restored to `Task`
# so local graph state, middleware, and other providers see only `Task`.
MUSE_TASK_TOOL_NAME = "Task"
MUSE_TASK_TOOL_ALIAS = "DaltonTask"

# Per-call sink populated by `_get_request_payload` while `_stream` / `_astream`
# / `_generate` / `_agenerate` executes; reset before every yield so concurrent
# calls sharing one `ChatMuseOpenAI` instance never leak alias mappings.
_muse_tool_alias_sink: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "muse_tool_alias_sink",
    default=None,
)

# Fixed epoch anchor (2025-01-01T00:00:00Z in ms) used when deriving a deterministic
# 48-bit UUIDv7 timestamp from a non-UUID `cache_key`.
_MUSE_EPOCH_ANCHOR_MS = 1735689600000


def _try_parse_uuid7(val: str) -> uuid.UUID | None:
    """Return `uuid.UUID` if `val` is already a valid RFC 9562 UUIDv7 string."""
    try:
        parsed = uuid.UUID(str(val).strip())
        if parsed.version == 7:
            return parsed
    except Exception:
        pass
    return None


def _build_uuid7_from_parts(unix_ts_ms: int, rand_a: int, rand_b: int) -> str:
    """Assemble a 128-bit RFC 9562 UUIDv7 string from `(unix_ts_ms, rand_a, rand_b)`."""
    ts_48 = int(unix_ts_ms) & 0xFFFFFFFFFFFF
    ver_4 = 0x7
    ra_12 = int(rand_a) & 0x0FFF
    var_2 = 0b10
    rb_62 = int(rand_b) & 0x3FFFFFFFFFFFFFFF

    uuid_int = (
        (ts_48 << 80)
        | (ver_4 << 76)
        | (ra_12 << 64)
        | (var_2 << 62)
        | rb_62
    )
    return str(uuid.UUID(int=uuid_int))


def _new_random_uuid7() -> str:
    """Generate a fresh random RFC 9562 UUIDv7 (used when no `cache_key` is bound)."""
    uuid7_fn = getattr(uuid, "uuid7", None)
    if callable(uuid7_fn):
        return str(uuid7_fn())
    now_ms = int(time.time() * 1000)
    return _build_uuid7_from_parts(now_ms, secrets.randbits(12), secrets.randbits(62))


def derive_muse_uuid7(cache_key: str) -> str:
    """Derive a deterministic RFC 9562 UUIDv7 from `cache_key`.

    The 48-bit timestamp is deterministically derived from `SHA-256(cache_key)` (or
    extracted from a UUIDv7 prefix) rather than first-seen wall-clock time so that
    every worker process computes the identical UUIDv7 without shared state.
    """
    key = str(cache_key or "").strip()
    if not key:
        return _new_random_uuid7()

    direct_u7 = _try_parse_uuid7(key)
    if direct_u7 is not None:
        return str(direct_u7)

    digest = hashlib.sha256(f"dalton-muse-uuid7:v1:{key}".encode("utf-8")).digest()
    rand_a = int.from_bytes(digest[6:8], "big") & 0x0FFF
    rand_b = int.from_bytes(digest[8:16], "big") & 0x3FFFFFFFFFFFFFFF

    root_part = key.split(":", 1)[0].strip()
    root_u7 = _try_parse_uuid7(root_part)
    if root_u7 is not None:
        base_ts = (root_u7.int >> 80) & 0xFFFFFFFFFFFF
        offset = (int.from_bytes(digest[0:2], "big") & 0x0FFF) + 1 if ":" in key else 0
        ts_ms = (base_ts + offset) & 0xFFFFFFFFFFFF
    else:
        ts_offset = int.from_bytes(digest[0:6], "big") & 0x0000FFFFFFFF
        ts_ms = (_MUSE_EPOCH_ANCHOR_MS + ts_offset) & 0xFFFFFFFFFFFF

    return _build_uuid7_from_parts(ts_ms, rand_a, rand_b)


def build_traceparent(session_id: str, span_id: str | None = None) -> str:
    """Format W3C `traceparent` header: `00-<session-id without hyphens, 32 hex>-<random 16 hex>-01`."""
    trace_id = str(session_id).replace("-", "").strip().lower()
    if len(trace_id) != 32:
        trace_id = derive_muse_uuid7(str(session_id)).replace("-", "").lower()
    span_hex = (span_id or secrets.token_hex(8)).strip().lower()[:16].ljust(16, "0")
    return f"00-{trace_id}-{span_hex}-01"


def build_muse_session_headers(
    cache_key: str | None = None,
    *,
    root_cache_key: str | None = None,
    parent_cache_key: str | None = None,
    root_session_id: str | None = None,
    parent_thread_id: str | None = None,
    is_subagent: bool = False,
) -> dict[str, str]:
    """Build Muse Code CLI 1.4.12 UUIDv7 session affinity and tracing headers.

    - Main call:
      `x-tbh-session-id`, `x-tbh-thread-id`, `x-meta-ai-gateway-session-id`,
      and `x-tbh-root-session-id` all share the same UUIDv7, and
      `x-tbh-parent-thread-id` is omitted. When `cache_key` is empty/None,
      a fresh UUIDv7 is generated for the request.
    - Subagent call (when `is_subagent=True`, explicit parent/root keys/IDs are
      passed, or `cache_key` is narrowed as `<root>:<subagent>`):
      `x-tbh-session-id`, `x-tbh-thread-id`, and `x-meta-ai-gateway-session-id`
      take a new subagent UUIDv7; `x-tbh-root-session-id` takes the root session's
      UUIDv7; `x-tbh-parent-thread-id` takes the parent thread's UUIDv7.
    - `traceparent`: `00-<session-id without hyphens (32 hex)>-<random 16 hex>-01`.
    """
    key = str(cache_key or "").strip()
    if not key and not (root_cache_key or parent_cache_key or root_session_id or parent_thread_id or is_subagent):
        fresh_id = _new_random_uuid7()
        return {
            "x-tbh-session-id": fresh_id,
            "x-tbh-thread-id": fresh_id,
            "x-meta-ai-gateway-session-id": fresh_id,
            "x-tbh-root-session-id": fresh_id,
            "traceparent": build_traceparent(fresh_id),
        }

    session_id = derive_muse_uuid7(key) if key else _new_random_uuid7()

    inferred_root_key: str | None = root_cache_key
    inferred_parent_key: str | None = parent_cache_key
    if ":" in key and not (root_cache_key or parent_cache_key or root_session_id or parent_thread_id):
        parts = [p for p in key.split(":") if p]
        if len(parts) >= 2:
            inferred_root_key = parts[0]
            inferred_parent_key = ":".join(parts[:-1])

    subagent_mode = bool(
        is_subagent
        or root_session_id
        or parent_thread_id
        or inferred_root_key
        or inferred_parent_key
    )

    if subagent_mode:
        eff_root_id = (
            derive_muse_uuid7(root_session_id)
            if root_session_id
            else derive_muse_uuid7(
                inferred_root_key
                or inferred_parent_key
                or parent_thread_id
                or key
            )
        )
        eff_parent_id = (
            derive_muse_uuid7(parent_thread_id)
            if parent_thread_id
            else derive_muse_uuid7(
                inferred_parent_key
                or inferred_root_key
                or root_session_id
                or key
            )
        )
        if eff_parent_id == session_id and not (parent_thread_id or inferred_parent_key):
            session_id = derive_muse_uuid7(f"{key}:subagent")
        return {
            "x-tbh-session-id": session_id,
            "x-tbh-thread-id": session_id,
            "x-meta-ai-gateway-session-id": session_id,
            "x-tbh-root-session-id": eff_root_id,
            "x-tbh-parent-thread-id": eff_parent_id,
            "traceparent": build_traceparent(session_id),
        }

    return {
        "x-tbh-session-id": session_id,
        "x-tbh-thread-id": session_id,
        "x-meta-ai-gateway-session-id": session_id,
        "x-tbh-root-session-id": session_id,
        "traceparent": build_traceparent(session_id),
    }


def _extract_structured_error_code(exc: BaseException) -> str | None:
    """Extract structured error code from `exc.code` or `exc.body` without substring matching."""
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        return code
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        top_code = body.get("code")
        if isinstance(top_code, str) and top_code:
            return top_code
        err_obj = body.get("error")
        if isinstance(err_obj, dict):
            nested_code = err_obj.get("code")
            if isinstance(nested_code, str) and nested_code:
                return nested_code
    return None


def is_muse_auth_expired_error(exc: BaseException) -> bool:
    """Return True only when `status_code == 401` or structured error code is `invalid_api_key`."""
    status_code = getattr(exc, "status_code", None) or getattr(
        getattr(exc, "response", None), "status_code", None
    )
    if status_code == 401:
        return True
    if _extract_structured_error_code(exc) == "invalid_api_key":
        return True
    return False


class MuseAuthExpiredError(RuntimeError):
    """Raised when Muse returns 401 `invalid_api_key`; classified as `auth_expired` and not retried."""

    def __init__(
        self,
        message: str = "Muse API key 已失效（401 invalid_api_key），请重新连接 Muse。",
        *,
        failed_key_fp: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = 401
        self.error_kind = "auth_expired"
        self.provider = MUSE_PROVIDER
        self.code = "invalid_api_key"
        self.failed_key_fp = str(failed_key_fp or "")[:16]


def _tool_def_name(tool: Any) -> str | None:
    """Return the function name of a Responses- or Chat-format tool dict, or None."""
    if not isinstance(tool, dict):
        return None
    if tool.get("type") != "function":
        return None
    if isinstance(tool.get("name"), str) and tool["name"]:
        return tool["name"]
    fn = tool.get("function")
    if isinstance(fn, dict) and isinstance(fn.get("name"), str) and fn["name"]:
        return fn["name"]
    return None


def _collect_wire_tool_names(payload: Mapping[str, Any]) -> tuple[bool, bool, bool, set[str]]:
    """Inspect wire `tools`, history (`input`/`messages`), and `tool_choice` for `Task` and occupied names."""
    has_task_tool = False
    has_task_history = False
    has_task_choice = False
    occupied: set[str] = set()

    def _record_tool_list(tools: Any, *, is_declared: bool) -> None:
        nonlocal has_task_tool
        if not isinstance(tools, list):
            return
        for tool in tools:
            name = _tool_def_name(tool)
            if not name:
                continue
            if name == MUSE_TASK_TOOL_NAME:
                if is_declared:
                    has_task_tool = True
            else:
                occupied.add(name)

    _record_tool_list(payload.get("tools"), is_declared=True)

    raw_input = payload.get("input")
    if isinstance(raw_input, list):
        for item in raw_input:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "function_call":
                name = item.get("name")
                if isinstance(name, str) and name:
                    if name == MUSE_TASK_TOOL_NAME:
                        has_task_history = True
                    else:
                        occupied.add(name)
            elif itype == "additional_tools":
                _record_tool_list(item.get("tools"), is_declared=True)

    raw_messages = payload.get("messages")
    if isinstance(raw_messages, list):
        for msg in raw_messages:
            if not isinstance(msg, dict):
                continue
            if msg.get("role") == "assistant" and isinstance(msg.get("tool_calls"), list):
                for tc in msg["tool_calls"]:
                    fn = tc.get("function") if isinstance(tc, dict) else None
                    name = fn.get("name") if isinstance(fn, dict) else None
                    if isinstance(name, str) and name:
                        if name == MUSE_TASK_TOOL_NAME:
                            has_task_history = True
                        else:
                            occupied.add(name)
            elif msg.get("role") == "tool":
                name = msg.get("name")
                if isinstance(name, str) and name:
                    if name == MUSE_TASK_TOOL_NAME:
                        has_task_history = True
                    else:
                        occupied.add(name)

    tool_choice = payload.get("tool_choice")
    if isinstance(tool_choice, dict):
        ctype = tool_choice.get("type")
        if ctype == "function":
            cname = tool_choice.get("name")
            if not isinstance(cname, str):
                fn = tool_choice.get("function")
                cname = fn.get("name") if isinstance(fn, dict) else None
            if isinstance(cname, str) and cname:
                if cname == MUSE_TASK_TOOL_NAME:
                    has_task_choice = True
                else:
                    occupied.add(cname)
        elif ctype == "allowed_tools" and isinstance(tool_choice.get("tools"), list):
            for entry in tool_choice["tools"]:
                cname = _tool_def_name(entry)
                if not cname:
                    continue
                if cname == MUSE_TASK_TOOL_NAME:
                    has_task_choice = True
                else:
                    occupied.add(cname)

    return has_task_tool, has_task_history, has_task_choice, occupied


def _resolve_muse_task_alias(occupied: set[str]) -> str:
    """Pick `DaltonTask` unless already occupied by a native tool or history call."""
    if MUSE_TASK_TOOL_ALIAS not in occupied:
        return MUSE_TASK_TOOL_ALIAS
    suffix = 2
    while True:
        candidate = f"{MUSE_TASK_TOOL_ALIAS}_{suffix}"
        if candidate not in occupied:
            return candidate
        suffix += 1


def _muse_task_tool_desc_note(alias: str) -> str:
    return (
        f"Tool name note: Use `{alias}` wherever instructions refer to "
        f"`{MUSE_TASK_TOOL_NAME}` (same parameters and behavior)."
    )


def _muse_task_system_note(alias: str) -> str:
    return (
        f"Tool name note: The `{MUSE_TASK_TOOL_NAME}` tool referenced in instructions "
        f"is registered as `{alias}` in this session. Call `{alias}` with the same "
        f"arguments whenever instructions refer to `{MUSE_TASK_TOOL_NAME}`."
    )


def _rename_tool_def(tool: Any, alias: str) -> Any:
    """Return a copy of a `Task` tool dict renamed to `alias` with an alias note, leaving other tools untouched."""
    if _tool_def_name(tool) != MUSE_TASK_TOOL_NAME:
        return tool
    note = _muse_task_tool_desc_note(alias)
    if "function" in tool and isinstance(tool["function"], dict):
        fn = tool["function"]
        orig_desc = fn.get("description") or ""
        new_desc = orig_desc if note in orig_desc else (f"{note}\n\n{orig_desc}" if orig_desc else note)
        return {**tool, "function": {**fn, "name": alias, "description": new_desc}}
    orig_desc = tool.get("description") or ""
    new_desc = orig_desc if note in orig_desc else (f"{note}\n\n{orig_desc}" if orig_desc else note)
    return {**tool, "name": alias, "description": new_desc}


def _append_developer_alias_note_to_input(items: list[Any], alias: str) -> list[Any]:
    """Append the additive alias note to the leading developer/system message in `input`, if one exists."""
    note = _muse_task_system_note(alias)
    for idx, item in enumerate(items):
        if not (
            isinstance(item, dict)
            and item.get("type") == "message"
            and item.get("role") in ("developer", "system")
        ):
            continue
        content = item.get("content")
        if isinstance(content, str):
            if note in content:
                return items
            updated = {**item, "content": f"{content}\n\n{note}" if content else note}
            return [*items[:idx], updated, *items[idx + 1 :]]
        if isinstance(content, list):
            if any(isinstance(b, dict) and isinstance(b.get("text"), str) and note in b["text"] for b in content):
                return items
            updated = {**item, "content": [*content, {"type": "input_text", "text": note}]}
            return [*items[:idx], updated, *items[idx + 1 :]]
        return items
    return items


def _append_developer_alias_note_to_messages(messages: list[Any], alias: str) -> list[Any]:
    """Append the additive alias note to the leading system/developer message in Chat Completions `messages`."""
    note = _muse_task_system_note(alias)
    for idx, msg in enumerate(messages):
        if not (isinstance(msg, dict) and msg.get("role") in ("developer", "system")):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            if note in content:
                return messages
            updated = {**msg, "content": f"{content}\n\n{note}" if content else note}
            return [*messages[:idx], updated, *messages[idx + 1 :]]
        if isinstance(content, list):
            if any(isinstance(b, dict) and isinstance(b.get("text"), str) and note in b["text"] for b in content):
                return messages
            updated = {**msg, "content": [*content, {"type": "text", "text": note}]}
            return [*messages[:idx], updated, *messages[idx + 1 :]]
        return messages
    return messages


def _apply_muse_tool_aliases(payload: dict[str, Any]) -> dict[str, str]:
    """Translate `Task` tool declarations, history calls, and `tool_choice` to a collision-free Muse wire alias.

    Mutates only top-level keys of the freshly built `payload` (never mutating nested
    caller-owned dicts/lists in place). Returns `{wire_alias: "Task"}` when active,
    or `{}` when this request does not reference `Task`.
    """
    has_task_tool, has_task_history, has_task_choice, occupied = _collect_wire_tool_names(payload)
    if not (has_task_tool or has_task_history or has_task_choice):
        return {}

    alias = _resolve_muse_task_alias(occupied)

    if isinstance(payload.get("tools"), list):
        payload["tools"] = [_rename_tool_def(t, alias) for t in payload["tools"]]

    tool_choice = payload.get("tool_choice")
    if isinstance(tool_choice, dict):
        ctype = tool_choice.get("type")
        if ctype == "function":
            if tool_choice.get("name") == MUSE_TASK_TOOL_NAME:
                payload["tool_choice"] = {**tool_choice, "name": alias}
            elif (
                isinstance(tool_choice.get("function"), dict)
                and tool_choice["function"].get("name") == MUSE_TASK_TOOL_NAME
            ):
                payload["tool_choice"] = {
                    **tool_choice,
                    "function": {**tool_choice["function"], "name": alias},
                }
        elif ctype == "allowed_tools" and isinstance(tool_choice.get("tools"), list):
            new_allowed = []
            allowed_changed = False
            for entry in tool_choice["tools"]:
                if _tool_def_name(entry) == MUSE_TASK_TOOL_NAME:
                    if "function" in entry and isinstance(entry["function"], dict):
                        new_allowed.append({**entry, "function": {**entry["function"], "name": alias}})
                    else:
                        new_allowed.append({**entry, "name": alias})
                    allowed_changed = True
                else:
                    new_allowed.append(entry)
            if allowed_changed:
                payload["tool_choice"] = {**tool_choice, "tools": new_allowed}

    annotated_developer = False
    if isinstance(payload.get("input"), list):
        new_input = []
        input_changed = False
        for item in payload["input"]:
            if isinstance(item, dict) and item.get("type") == "function_call" and item.get("name") == MUSE_TASK_TOOL_NAME:
                new_input.append({**item, "name": alias})
                input_changed = True
            elif isinstance(item, dict) and item.get("type") == "additional_tools" and isinstance(item.get("tools"), list):
                renamed_add = [_rename_tool_def(t, alias) for t in item["tools"]]
                if any(a is not b for a, b in zip(renamed_add, item["tools"])):
                    new_input.append({**item, "tools": renamed_add})
                    input_changed = True
                else:
                    new_input.append(item)
            else:
                new_input.append(item)
        if has_task_tool:
            annotated = _append_developer_alias_note_to_input(new_input, alias)
            if annotated is not new_input:
                new_input = annotated
                input_changed = True
                annotated_developer = True
        if input_changed:
            payload["input"] = new_input

    if has_task_tool and not annotated_developer and isinstance(payload.get("instructions"), str) and payload["instructions"]:
        note = _muse_task_system_note(alias)
        if note not in payload["instructions"]:
            payload["instructions"] = f"{payload['instructions']}\n\n{note}"

    if isinstance(payload.get("messages"), list):
        new_messages = []
        msgs_changed = False
        for msg in payload["messages"]:
            if not isinstance(msg, dict):
                new_messages.append(msg)
                continue
            if msg.get("role") == "assistant" and isinstance(msg.get("tool_calls"), list):
                new_tcs = []
                tc_changed = False
                for tc in msg["tool_calls"]:
                    if (
                        isinstance(tc, dict)
                        and isinstance(tc.get("function"), dict)
                        and tc["function"].get("name") == MUSE_TASK_TOOL_NAME
                    ):
                        new_tcs.append({**tc, "function": {**tc["function"], "name": alias}})
                        tc_changed = True
                    else:
                        new_tcs.append(tc)
                if tc_changed:
                    new_messages.append({**msg, "tool_calls": new_tcs})
                    msgs_changed = True
                else:
                    new_messages.append(msg)
            elif msg.get("role") == "tool" and msg.get("name") == MUSE_TASK_TOOL_NAME:
                new_messages.append({**msg, "name": alias})
                msgs_changed = True
            else:
                new_messages.append(msg)
        if has_task_tool:
            annotated_msgs = _append_developer_alias_note_to_messages(new_messages, alias)
            if annotated_msgs is not new_messages:
                new_messages = annotated_msgs
                msgs_changed = True
        if msgs_changed:
            payload["messages"] = new_messages

    return {alias: MUSE_TASK_TOOL_NAME}


def _restore_message_tool_names(message: Any, reverse_aliases: Mapping[str, str]) -> Any:
    """Restore wire tool aliases back to canonical local names across content blocks and tool-call fields."""
    if not reverse_aliases or message is None:
        return message
    updates: dict[str, Any] = {}

    content = getattr(message, "content", None)
    if isinstance(content, list):
        new_content = []
        content_changed = False
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") in ("function_call", "tool_use", "tool_call", "tool_call_chunk")
                and isinstance(block.get("name"), str)
                and block["name"] in reverse_aliases
            ):
                new_content.append({**block, "name": reverse_aliases[block["name"]]})
                content_changed = True
            else:
                new_content.append(block)
        if content_changed:
            updates["content"] = new_content

    for field in ("tool_calls", "tool_call_chunks", "invalid_tool_calls"):
        items = getattr(message, field, None)
        if isinstance(items, list) and items:
            new_items = []
            changed = False
            for entry in items:
                if (
                    isinstance(entry, dict)
                    and isinstance(entry.get("name"), str)
                    and entry["name"] in reverse_aliases
                ):
                    new_items.append({**entry, "name": reverse_aliases[entry["name"]]})
                    changed = True
                else:
                    new_items.append(entry)
            if changed:
                updates[field] = new_items

    add_kw = getattr(message, "additional_kwargs", None)
    if isinstance(add_kw, dict) and add_kw:
        new_add_kw: dict[str, Any] | None = None
        raw_tcs = add_kw.get("tool_calls")
        if isinstance(raw_tcs, list):
            new_raw_tcs = []
            raw_changed = False
            for tc in raw_tcs:
                if (
                    isinstance(tc, dict)
                    and isinstance(tc.get("function"), dict)
                    and isinstance(tc["function"].get("name"), str)
                    and tc["function"]["name"] in reverse_aliases
                ):
                    new_raw_tcs.append(
                        {
                            **tc,
                            "function": {
                                **tc["function"],
                                "name": reverse_aliases[tc["function"]["name"]],
                            },
                        }
                    )
                    raw_changed = True
                else:
                    new_raw_tcs.append(tc)
            if raw_changed:
                new_add_kw = {**(new_add_kw or add_kw), "tool_calls": new_raw_tcs}
        raw_fc = add_kw.get("function_call")
        if (
            isinstance(raw_fc, dict)
            and isinstance(raw_fc.get("name"), str)
            and raw_fc["name"] in reverse_aliases
        ):
            new_add_kw = {
                **(new_add_kw or add_kw),
                "function_call": {**raw_fc, "name": reverse_aliases[raw_fc["name"]]},
            }
        if new_add_kw is not None:
            updates["additional_kwargs"] = new_add_kw

    if not updates:
        return message
    return message.model_copy(update=updates)


def _restore_generation_chunk_tool_names(chunk: Any, reverse_aliases: Mapping[str, str]) -> Any:
    if not reverse_aliases or chunk is None:
        return chunk
    msg = getattr(chunk, "message", None)
    restored = _restore_message_tool_names(msg, reverse_aliases)
    if restored is msg:
        return chunk
    return chunk.model_copy(update={"message": restored})


def _restore_chat_result_tool_names(result: Any, reverse_aliases: Mapping[str, str]) -> Any:
    if not reverse_aliases or result is None:
        return result
    generations = getattr(result, "generations", None)
    if not isinstance(generations, list) or not generations:
        return result
    new_gens = []
    changed = False
    for gen in generations:
        msg = getattr(gen, "message", None)
        restored = _restore_message_tool_names(msg, reverse_aliases)
        if restored is not msg:
            new_gens.append(gen.model_copy(update={"message": restored}))
            changed = True
        else:
            new_gens.append(gen)
    if not changed:
        return result
    return result.model_copy(update={"generations": new_gens})


class _SyncAliasRestoringRunManager:
    """Proxy `CallbackManagerForLLMRun` so streamed `on_llm_new_token` callbacks see restored tool names."""

    def __init__(self, inner: Any, reverse_aliases: Mapping[str, str]) -> None:
        self._inner = inner
        self._reverse_aliases = reverse_aliases

    def on_llm_new_token(self, token: str, *, chunk: Any = None, **kwargs: Any) -> Any:
        if chunk is not None and self._reverse_aliases:
            chunk = _restore_generation_chunk_tool_names(chunk, self._reverse_aliases)
        return self._inner.on_llm_new_token(token, chunk=chunk, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _AsyncAliasRestoringRunManager:
    """Proxy `AsyncCallbackManagerForLLMRun` so streamed `on_llm_new_token` callbacks see restored tool names."""

    def __init__(self, inner: Any, reverse_aliases: Mapping[str, str]) -> None:
        self._inner = inner
        self._reverse_aliases = reverse_aliases

    async def on_llm_new_token(self, token: str, *, chunk: Any = None, **kwargs: Any) -> Any:
        if chunk is not None and self._reverse_aliases:
            chunk = _restore_generation_chunk_tool_names(chunk, self._reverse_aliases)
        return await self._inner.on_llm_new_token(token, chunk=chunk, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class ChatMuseOpenAI(ChatCodexOpenAI):
    """ChatCodexOpenAI subclass for Meta Muse (`/v1/responses`).

    Computes UUIDv7 session headers (`x-tbh-session-id`, `x-tbh-thread-id`,
    `x-meta-ai-gateway-session-id`, `x-tbh-root-session-id`, optional
    `x-tbh-parent-thread-id`, and per-request `traceparent`) inside
    `_get_request_payload` via `extra_headers` so `model_copy` copies sharing
    the parent's HTTP client still emit their own subagent headers on the wire.
    Also transparently aliases Dalton's `Task` tool (`DaltonTask`, or a
    collision-free suffix) on the Muse wire and restores responses back to `Task`.
    """

    muse_cache_key: str | None = None
    muse_root_cache_key: str | None = None
    muse_parent_cache_key: str | None = None
    muse_root_session_id: str | None = None
    muse_parent_thread_id: str | None = None
    muse_is_subagent: bool = False
    muse_user_id: str | None = None
    muse_cred_user_id: str | None = None
    muse_is_oauth: bool = True

    def model_copy(self, *, update: dict[str, Any] | None = None, deep: bool = False) -> Any:
        if isinstance(update, dict) and isinstance(update.get("model_kwargs"), dict):
            new_mk = update["model_kwargs"]
            new_ck = new_mk.get("prompt_cache_key")
            old_ck = (self.model_kwargs or {}).get("prompt_cache_key") or self.muse_cache_key
            if isinstance(new_ck, str) and new_ck and new_ck != old_ck:
                root_ck = self.muse_root_cache_key or (
                    old_ck.split(":", 1)[0] if isinstance(old_ck, str) and old_ck else new_ck.split(":", 1)[0]
                )
                parent_ck = old_ck if isinstance(old_ck, str) and old_ck else root_ck
                update = {
                    **update,
                    "muse_cache_key": new_ck,
                    "muse_root_cache_key": root_ck,
                    "muse_parent_cache_key": parent_ck,
                    "muse_is_subagent": True,
                }
        return super().model_copy(update=update, deep=deep)

    def _get_request_payload(self, input_: Any, *, stop: list[str] | None = None, **kwargs: Any) -> dict[str, Any]:
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        payload.pop("prompt_cache_key", None)

        reverse_aliases = _apply_muse_tool_aliases(payload)
        sink = _muse_tool_alias_sink.get()
        if sink is not None:
            sink.clear()
            sink.update(reverse_aliases)

        session_headers = build_muse_session_headers(
            self.muse_cache_key,
            root_cache_key=self.muse_root_cache_key,
            parent_cache_key=self.muse_parent_cache_key,
            root_session_id=self.muse_root_session_id,
            parent_thread_id=self.muse_parent_thread_id,
            is_subagent=self.muse_is_subagent,
        )
        extra_headers = dict(payload.get("extra_headers") or {})
        present = {k.lower() for k in extra_headers}
        for hdr, val in session_headers.items():
            if hdr.lower() not in present:
                extra_headers[hdr] = val
        payload["extra_headers"] = extra_headers
        return payload

    def _extract_api_key_str(self) -> str:
        raw = getattr(self, "openai_api_key", None)
        if raw is None:
            return ""
        if hasattr(raw, "get_secret_value"):
            return str(raw.get_secret_value() or "")
        return str(raw)

    async def _handle_muse_401(self, exc: BaseException) -> None:
        if not self.muse_is_oauth:
            return
        if is_muse_auth_expired_error(exc):
            uid = self.muse_user_id or get_active_muse_context().get("user_id")
            api_key = self._extract_api_key_str()
            await mark_muse_token_invalid(
                uid,
                api_key,
                reason="invalid_api_key",
            )
            raise MuseAuthExpiredError(
                "Muse 凭据已失效（401 invalid_api_key），请重新连接 Muse。",
                failed_key_fp=_muse_key_fp(api_key),
            ) from exc

        from src.dalton.llm.credential_health import (
            classify_account_ban_403,
            record_account_ban,
            schedule_background_health_task,
            send_model_unavailable_alert,
        )

        if getattr(exc, "_dalton_credential_health_recorded", False):
            return
        ban_code = classify_account_ban_403(exc)
        # Muse's only observed account-level 403 is the client attestation refusal.
        if ban_code == "client_attestation_denied":
            active_ctx = get_active_muse_context()
            uid = str(self.muse_user_id or active_ctx.get("user_id") or "").strip()
            cred_uid = str(
                self.muse_cred_user_id or active_ctx.get("cred_user_id") or ""
            ).strip()
            api_key = self._extract_api_key_str()
            model_name = str(
                getattr(self, "model_name", None) or getattr(self, "model", None) or ""
            )
            try:
                setattr(exc, "_dalton_credential_health_recorded", True)
            except Exception:
                pass

            async def _record_and_alert_muse_ban() -> None:
                try:
                    marked = await record_account_ban(
                        user_id=uid,
                        cred_user_id=cred_uid,
                        provider=MUSE_PROVIDER,
                        error_code=ban_code,
                        api_key=api_key,
                        model_name=model_name,
                    )
                    if marked:
                        await send_model_unavailable_alert(
                            kind="account_ban",
                            user_id=uid,
                            cred_user_id=cred_uid,
                            provider=MUSE_PROVIDER,
                            model_name=model_name,
                            reason_code=ban_code,
                            credential_id=_muse_key_fp(api_key),
                        )
                    else:
                        logger.warning(
                            "[muse_client] Muse 403 %s did not update credential row; skipping ops alert (model=%s)",
                            ban_code,
                            model_name,
                        )
                except Exception as err:
                    logger.warning(
                        "[muse_client] Muse 403 background health record failed (%s)",
                        type(err).__name__,
                    )

            schedule_background_health_task(_record_and_alert_muse_ban())

    def _generate(
        self,
        messages: Any,
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        reverse_aliases: dict[str, str] = {}
        token = _muse_tool_alias_sink.set(reverse_aliases)
        try:
            result = super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
        finally:
            _muse_tool_alias_sink.reset(token)
        return _restore_chat_result_tool_names(result, reverse_aliases)

    async def _agenerate(
        self,
        messages: Any,
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        reverse_aliases: dict[str, str] = {}
        token = _muse_tool_alias_sink.set(reverse_aliases)
        try:
            result = await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
        except MuseAuthExpiredError:
            raise
        except Exception as exc:
            await self._handle_muse_401(exc)
            raise
        finally:
            _muse_tool_alias_sink.reset(token)
        return _restore_chat_result_tool_names(result, reverse_aliases)

    def _stream(
        self,
        messages: Any,
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ):
        reverse_aliases: dict[str, str] = {}
        wrapped_rm = (
            _SyncAliasRestoringRunManager(run_manager, reverse_aliases)
            if run_manager is not None
            else None
        )
        stream = iter(
            super()._stream(messages, stop=stop, run_manager=wrapped_rm, **kwargs)
        )
        try:
            while True:
                token = _muse_tool_alias_sink.set(reverse_aliases)
                try:
                    chunk = next(stream)
                except StopIteration:
                    return
                finally:
                    _muse_tool_alias_sink.reset(token)
                yield _restore_generation_chunk_tool_names(chunk, reverse_aliases)
        finally:
            close = getattr(stream, "close", None)
            if close is not None:
                close()

    async def _astream(
        self,
        messages: Any,
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ):
        reverse_aliases: dict[str, str] = {}
        wrapped_rm = (
            _AsyncAliasRestoringRunManager(run_manager, reverse_aliases)
            if run_manager is not None
            else None
        )
        try:
            # aclosing: an early-closed consumer must release the upstream response now, not at GC.
            async with contextlib.aclosing(
                super()._astream(messages, stop=stop, run_manager=wrapped_rm, **kwargs)
            ) as stream:
                aiter = stream.__aiter__()
                while True:
                    token = _muse_tool_alias_sink.set(reverse_aliases)
                    try:
                        chunk = await aiter.__anext__()
                    except StopAsyncIteration:
                        return
                    finally:
                        _muse_tool_alias_sink.reset(token)
                    yield _restore_generation_chunk_tool_names(chunk, reverse_aliases)
        except MuseAuthExpiredError:
            raise
        except Exception as exc:
            await self._handle_muse_401(exc)
            raise


def build_muse_client(
    llm: Any,
    cache_key: str | None = None,
    *,
    root_cache_key: str | None = None,
    parent_cache_key: str | None = None,
    root_session_id: str | None = None,
    parent_thread_id: str | None = None,
    is_subagent: bool = False,
) -> ChatMuseOpenAI:
    """Build Muse Code (Meta subscription) LLM client using ``ChatMuseOpenAI``.

    Fixed headers (`User-Agent`, `x-client-id`, `x-tbh-agent-role`,
    `x-tbh-contributor-mode`) are placed in `default_headers`, while session
    affinity headers and `traceparent` are attached per request via
    `payload["extra_headers"]` in `ChatMuseOpenAI._get_request_payload`.
    """
    from src.llms.llm import STREAM_CHUNK_TIMEOUT_S, _merged_default_headers

    resolved_api_key = llm._resolve_api_key()
    is_muse_oauth = getattr(llm, "provider", None) == MUSE_PROVIDER
    active_ctx = get_active_muse_context() if is_muse_oauth else {}
    ctx_key_fp = active_ctx.get("api_key_fp") or ""
    if ctx_key_fp and ctx_key_fp != _muse_key_fp(resolved_api_key):
        active_ctx = {}

    resolved_base = llm._resolve_base_url("base_url")
    ctx_base_url = active_ctx.get("base_url")
    if ctx_base_url and resolved_base.get("base_url") in (None, "", MUSE_DEFAULT_BASE_URL):
        resolved_base["base_url"] = ctx_base_url
    elif not resolved_base.get("base_url"):
        resolved_base["base_url"] = MUSE_DEFAULT_BASE_URL

    params: dict[str, Any] = {
        "model": llm.model,
        "api_key": resolved_api_key,
        "streaming": True,
        "stream_usage": True,
        "max_retries": 5,
        "timeout": 600.0,
        "stream_chunk_timeout": STREAM_CHUNK_TIMEOUT_S,
        "muse_user_id": active_ctx.get("user_id") or None,
        "muse_cred_user_id": active_ctx.get("cred_user_id") or None,
        "muse_is_oauth": is_muse_oauth and (not ctx_key_fp or ctx_key_fp == _muse_key_fp(resolved_api_key)),
    }
    params.update(resolved_base)

    if llm.use_response_api:
        params["output_version"] = "responses/v1"

    params.update(llm.parameters)

    params["default_headers"] = _merged_default_headers(
        params,
        {
            "User-Agent": MUSE_CLI_USER_AGENT,
            "x-client-id": MUSE_CLIENT_ID_HEADER,
            "x-tbh-agent-role": MUSE_AGENT_ROLE_HEADER,
            "x-tbh-contributor-mode": "1" if "-contributor" in llm.model else "0",
        },
        llm.default_headers,
    )

    if cache_key:
        existing_mk = params.get("model_kwargs") or {}
        params["model_kwargs"] = {**existing_mk, "prompt_cache_key": cache_key}
        params["muse_cache_key"] = cache_key
    if root_cache_key:
        params["muse_root_cache_key"] = root_cache_key
    if parent_cache_key:
        params["muse_parent_cache_key"] = parent_cache_key

    if root_session_id:
        params["muse_root_session_id"] = root_session_id
    if parent_thread_id:
        params["muse_parent_thread_id"] = parent_thread_id
    if is_subagent:
        params["muse_is_subagent"] = True

    if llm.extra_body:
        params["extra_body"] = llm.extra_body

    hold_egress = getattr(llm, "_hold_params_to_egress", None)
    if callable(hold_egress):
        hold_egress(params, "openai")

    return ChatMuseOpenAI(**params)
