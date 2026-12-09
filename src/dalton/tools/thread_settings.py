"""Thread settings the Chief of Staff changes for the user: title, pin, archive,
and the current thread's reasoning effort and fast mode.

Every change goes through the web's ``PATCH /threads/{id}`` handler, so the
tools share its validation, its shared-thread rules and the events that keep
the user's open tabs current.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from fastapi import HTTPException
from langchain_core.messages import BaseMessage
from langgraph.types import Command
from pydantic import ValidationError

from src.tools.secretary._commands import (
    error_command,
    success_command,
    verify_thread_owner,
)

logger = logging.getLogger(__name__)

# manage_threads action -> the PATCH body it sends.
THREAD_UPDATE_ACTIONS: dict[str, dict[str, Any]] = {
    "pin": {"is_pinned": True},
    "unpin": {"is_pinned": False},
    "archive": {"archived": True},
    "unarchive": {"archived": False},
}


def http_error_text(exc: HTTPException) -> str:
    """The refusal a user can read; a 500's detail stays in the log."""
    if exc.status_code >= 500:
        return "failed to update thread"
    detail = exc.detail
    if isinstance(detail, dict):
        return str(detail.get("message") or detail.get("detail") or detail)
    return str(detail)


async def _is_running(thread_id: str, config: Any) -> bool:
    """Whether the thread has a run in progress; this turn's own thread does."""
    from src.server.database.runs import lifecycle as tl_db
    from src.server.utils.pg_sanitize import normalize_uuid

    own = ((config or {}).get("configurable") or {}).get("thread_id")
    if own and normalize_uuid(thread_id) == normalize_uuid(own):
        return True
    return await tl_db.get_active_run(thread_id) is not None


async def patch_thread(user_id: str, thread_id: str, fields: dict[str, Any]) -> Any:
    """Apply ``fields`` as the web's PATCH does; raises ``HTTPException`` or
    ``ValidationError`` on a refusal."""
    from src.server.app.threads.crud import update_thread_endpoint
    from src.server.models.conversation import ThreadUpdateRequest

    return await update_thread_endpoint(
        thread_id, ThreadUpdateRequest(**fields), user_id
    )


async def threads_update(
    user_id: str,
    thread_id: str | None,
    action: str,
    title: str | None,
    tool_call_id: str,
    *,
    config: Any,
    messages: Sequence[BaseMessage],
) -> Command:
    """Rename, pin, unpin, archive or unarchive a thread the user owns, on a
    turn the user started; a running thread is archived from the web, which
    asks first."""
    from src.dalton.tools.thread_model_tools import _is_direct_user_turn

    if not _is_direct_user_turn(config, messages):
        return error_command(
            "拒绝修改：仅在用户本轮明确要求时可改名、置顶或归档对话"
            "（自动任务、定时唤醒、任务汇报、助手派发和子智能体轮次除外）。",
            tool_call_id,
        )
    if not thread_id:
        return error_command(f"thread_id is required for {action}", tool_call_id)
    if action == "rename":
        if not (title or "").strip():
            return error_command("title is required for rename", tool_call_id)
        fields: dict[str, Any] = {"title": title.strip()}
    else:
        fields = THREAD_UPDATE_ACTIONS[action]

    if err := await verify_thread_owner(
        thread_id, user_id, tool_call_id, need="write", owner_only=True
    ):
        return err
    if action == "archive" and await _is_running(thread_id, config):
        return error_command(
            "该对话正在运行，请用户在网页的侧栏对话列表中归档（归档前页面会先确认）。",
            tool_call_id,
        )

    try:
        item = await patch_thread(user_id, thread_id, fields)
    except ValidationError as exc:
        return error_command(exc.errors()[0].get("msg") or str(exc), tool_call_id)
    except HTTPException as exc:
        return error_command(http_error_text(exc), tool_call_id)
    except Exception as exc:
        logger.error(
            "thread_update_failed action=%s thread_id=%s exc_type=%s",
            action,
            thread_id,
            type(exc).__name__,
        )
        return error_command("failed to update thread", tool_call_id)

    return success_command(
        {
            "success": True,
            "thread_id": item.thread_id,
            "title": item.title,
            "is_pinned": item.is_pinned,
            "archived": item.archived_at is not None,
        },
        tool_call_id,
    )
