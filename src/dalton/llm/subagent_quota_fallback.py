"""Pre-dispatch quota-cooldown fallback for background subagents.

When a subagent's default model is in an active Redis quota cooldown (e.g. 402
balance exhausted, 429 subscription plan limit, or rate-limit cooldown), walk
the configured fallback chain (respecting ``TaskModelGate`` / team model
catalog / policy / credentials) and pick the first usable candidate that is not
itself in cooldown. Never silently retry the cooled-down model; when no usable
fallback exists, return a clear error describing both the cooldown and the
exhausted fallback chain.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import structlog

from ptc_agent.config.agent import TaskAsk, TaskModel, TaskModelRefused
from src.llms.model_identity import api_model_id, catalog_model

logger = structlog.get_logger(__name__)


def _client_model_name(client: Any, fallback_name: str = "") -> str:
    if fallback_name:
        return fallback_name
    if client is None:
        return ""
    meta = getattr(client, "metadata", None)
    if isinstance(meta, dict):
        mm = meta.get("manifest_model")
        if isinstance(mm, str) and mm.strip():
            return mm.strip()
    return catalog_model(client) or api_model_id(client) or ""


def _candidate_names_and_clients(
    mw: Any,
    failed_model_name: str,
) -> tuple[list[str], dict[str, Any]]:
    """Collect ordered deduplicated fallback names and any pre-resolved clients."""
    raw_names: Sequence[str] = getattr(mw, "fallback_models", None) or ()
    raw_pairs: Sequence[tuple[str, Any]] = getattr(mw, "fallback_clients", None) or ()

    clients_by_name: dict[str, Any] = {}
    ordered_names: list[str] = []
    seen: set[str] = {failed_model_name} if failed_model_name else set()

    for name, client in raw_pairs:
        if isinstance(name, str) and name.strip() and client is not None:
            clean = name.strip()
            clients_by_name.setdefault(clean, client)

    for name in raw_names:
        if not isinstance(name, str):
            continue
        clean = name.strip()
        if clean and clean not in seen:
            seen.add(clean)
            ordered_names.append(clean)

    for name, client in raw_pairs:
        if not isinstance(name, str) or client is None:
            continue
        clean = name.strip()
        if clean and clean not in seen:
            seen.add(clean)
            ordered_names.append(clean)

    return ordered_names, clients_by_name


async def resolve_subagent_quota_fallback(
    mw: Any,
    subagent_type: str,
    *,
    failed_client: Any,
    failed_model_name: str,
    quota_msg: str,
    user_id: str | None = None,
) -> tuple[TaskModel | None, str]:
    """Find the first non-cooled-down fallback ``TaskModel`` for a subagent dispatch.

    Returns ``(fallback_task_model, "")`` on success, or ``(None, error_message)``
    when no usable fallback is configured or available.
    """
    from ptc_agent.agent.middleware.model_resilience import check_oauth_quota_cooldown

    failed_name = _client_model_name(failed_client, failed_model_name)
    candidates, clients_by_name = _candidate_names_and_clients(mw, failed_name)
    if not candidates:
        return None, quota_msg

    task_models = getattr(mw, "task_models", None)
    tried_details: list[str] = []

    for cand_name in candidates:
        picked: TaskModel | None = None
        if task_models is not None and callable(getattr(task_models, "resolve", None)):
            try:
                resolved = await task_models.resolve(
                    TaskAsk(model=cand_name), subagent_type
                )
            except Exception as exc:
                logger.warning(
                    "[SubagentQuotaFallback] Candidate resolution raised; skipping",
                    subagent_type=subagent_type,
                    candidate=cand_name,
                    error=str(exc),
                )
                tried_details.append(f"{cand_name}(解析异常)")
                continue
            if resolved is None:
                # Candidate resolved to the subagent's own (already cooled-down) model.
                tried_details.append(f"{cand_name}(与原模型相同)")
                continue
            if isinstance(resolved, TaskModelRefused):
                reason = getattr(resolved, "reason", None) or "不可用"
                tried_details.append(f"{cand_name}({reason})")
                continue
            picked = resolved
        else:
            cand_client = clients_by_name.get(cand_name)
            if cand_client is None:
                tried_details.append(f"{cand_name}(无可用客户端)")
                continue
            picked = TaskModel(
                name=cand_name,
                display_name=cand_name,
                client=cand_client,
                guidance=None,
                model=None,
            )

        cand_cooldown = await check_oauth_quota_cooldown(
            picked.client,
            model_name=picked.name,
            user_id=user_id,
        )
        if cand_cooldown:
            tried_details.append(f"{picked.name}(额度冷却中)")
            continue

        logger.warning(
            "[SubagentQuotaFallback] Switching subagent dispatch away from cooled-down model",
            subagent_type=subagent_type,
            from_model=failed_name or "default",
            to_model=picked.name,
            cooldown_reason=quota_msg[:200],
        )
        return picked, ""

    detail_str = "、".join(tried_details[:6])
    suffix = (
        f"（已按回退链尝试 {detail_str}，均不可用或处于额度冷却）"
        if detail_str
        else "（当前未配置可用回退模型）"
    )
    return None, f"{quota_msg}{suffix}"
