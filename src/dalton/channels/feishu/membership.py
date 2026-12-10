"""Feishu group membership check, through the channel gateway (``POST /internal/feishu/chat-member``).

The gateway holds the Feishu app credentials; the backend sends only the group
and member ids (``src/dalton/feishu.py``). Only the Feishu card sender calls this.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Sequence

from src.dalton.database.channel_gateway import get_feishu_open_id_for_user
from src.dalton.feishu import FeishuBridgeError, describe_feishu_error, post_bridge_feishu

logger = logging.getLogger(__name__)

_FEISHU_CHAT_ID_RE = re.compile(r"^oc_[A-Za-z0-9_-]+$")
_FEISHU_USER_ID_RE = re.compile(r"^ou_[A-Za-z0-9_-]+$")


async def _verify_feishu_chat_member_detailed(
    chat_id: str,
    open_id: str,
) -> tuple[bool, str, str | None]:
    """Check Feishu chat membership and return ``(is_member, status_code, message)``.

    ``status_code`` distinguishes confirmed ``"not_member"`` from a transient
    ``"check_unavailable"`` failure.
    """
    cleaned_chat = str(chat_id or "").strip()
    cleaned_open_id = str(open_id or "").strip()
    if not _FEISHU_CHAT_ID_RE.fullmatch(cleaned_chat):
        return False, "invalid_chat_id", "飞书群 ID 非法"
    if not _FEISHU_USER_ID_RE.fullmatch(cleaned_open_id):
        return False, "missing_bound_feishu_open_id", "未绑定飞书账号（open_id 缺失），无法核对群成员资格"

    try:
        data = await post_bridge_feishu(
            "chat-member", {"chat_id": cleaned_chat, "open_id": cleaned_open_id}
        )
    except FeishuBridgeError as exc:
        logger.warning("[REPORT_DELIVERY] Feishu chat member check failed: %s", exc.error_code)
        return False, "check_unavailable", f"核对飞书群成员资格失败：{describe_feishu_error(exc.error_code)}"
    if data.get("ok") is not True or not isinstance(data.get("is_member"), bool):
        return False, "check_unavailable", "核对飞书群成员资格失败：渠道网关返回了无法解析的响应"
    if data["is_member"]:
        return True, "member", None
    return False, "not_member", "你不是该飞书群成员，无法将其设为报告发送对象"


async def verify_feishu_chat_member(chat_id: str, open_id: str) -> tuple[bool, str | None]:
    """Whether ``open_id`` belongs to ``chat_id``; fails closed when the check cannot run."""
    ok, _status_code, msg = await _verify_feishu_chat_member_detailed(chat_id, open_id)
    return ok, msg


_DEFAULT_VERIFY_FEISHU_CHAT_MEMBER = verify_feishu_chat_member


async def check_feishu_groups_bounded(
    feishu_items: Sequence[tuple[str, str]],
    caller_open_id: str,
    *,
    concurrency: int,
    total_timeout_s: float,
) -> dict[str, tuple[bool, str, str | None]]:
    """Verify ``(key, chat_id)`` groups concurrently with bounded concurrency and total timeout."""
    if not feishu_items:
        return {}

    sem = asyncio.Semaphore(max(1, int(concurrency)))
    results: dict[str, tuple[bool, str, str | None]] = {}

    async def _check_one(idx: str, ident: str) -> None:
        # A patched ``verify_feishu_chat_member`` (tests) replaces the detailed check.
        eff_fn = (
            verify_feishu_chat_member
            if verify_feishu_chat_member is not _DEFAULT_VERIFY_FEISHU_CHAT_MEMBER
            else None
        )
        async with sem:
            if eff_fn is not None:
                try:
                    ok, reason = await eff_fn(ident, caller_open_id)
                except Exception:
                    results[idx] = (False, "check_unavailable", "核对飞书群成员资格失败")
                    return
                if ok:
                    results[idx] = (True, "member", None)
                elif reason and any(
                    marker in reason
                    for marker in ("HTTP", "错误", "失败", "令牌", "凭据", "连接")
                ):
                    results[idx] = (False, "check_unavailable", reason)
                else:
                    results[idx] = (False, "not_member", reason or "你不是该飞书群成员，无法将其设为报告发送对象")
                return

            ok, status_code, msg = await _verify_feishu_chat_member_detailed(ident, caller_open_id)
            results[idx] = (ok, status_code, msg)

    tasks = [asyncio.create_task(_check_one(idx, b)) for idx, b in feishu_items]
    try:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=total_timeout_s)
    except asyncio.TimeoutError:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for idx, _ in feishu_items:
            results.setdefault(idx, (False, "check_timeout", "飞书群成员核对超时，请稍后重试或直接指定目标群再试"))
    return results


__all__ = [
    "check_feishu_groups_bounded",
    "get_feishu_open_id_for_user",
    "verify_feishu_chat_member",
]
