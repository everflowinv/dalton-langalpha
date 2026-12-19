"""Structured ``error_frame`` builder for proven subagent model-call failures.

Injected into ``harness.agent.host.Host.failure_frames`` by the server runtime
at process startup so ``src/harness`` stays free of server/dalton imports while
subagent SSE events and ledger rows share the same structured failure payload
that main-turn ``error`` frames use.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

_CACHE_ATTR = "__dalton_error_frame__"
_UNSET = object()


@dataclass(frozen=True)
class _PayerConfig:
    credential_payer: Any
    credential_source: str | None = None


def _summarize_html_fields(frame: dict[str, Any]) -> dict[str, Any]:
    """Summarize full-page upstream HTML error bodies once at frame creation."""
    from src.dalton.log_redaction import summarize_html_error_text

    raw_error = frame.get("error")
    if isinstance(raw_error, str):
        frame["error"] = summarize_html_error_text(raw_error)
    attempted = frame.get("attempted_models")
    if isinstance(attempted, list):
        for entry in attempted:
            if isinstance(entry, dict) and isinstance(entry.get("error"), str):
                entry["error"] = summarize_html_error_text(entry["error"])
    return frame


def _compute_subagent_error_frame(
    exc: BaseException, trace: dict[str, Any] | None
) -> dict[str, Any] | None:
    from harness.agent.middleware.background_subagent.outcomes import (
        SubagentTimeLimitError,
    )
    from harness.agent.middleware.background_subagent.registry import (
        TransportLostError,
    )
    from harness.agent.middleware.credit_gate import CreditStopError
    from harness.config.agent import CredentialPayer
    from src.llms.claude_code import ClaudeTurnFailed
    from src.llms.error_classification import iter_exception_chain
    from src.server.services.claude_oauth import CLAUDE_PROVIDER
    from src.server.services.llm.payers import source_payer
    from src.server.services.oauth_providers import SUBSCRIPTIONS
    from src.server.services.runs import stream_errors

    if isinstance(exc, (TransportLostError, CreditStopError, SubagentTimeLimitError)):
        return None
    if stream_errors.unreachable_kind(exc):
        return None

    has_claude_cli = any(
        isinstance(cur, ClaudeTurnFailed) for cur in iter_exception_chain(exc)
    )
    if trace is None and not has_claude_cli:
        return None

    primary_model = (
        trace.get("model")
        if isinstance(trace, dict)
        and isinstance(trace.get("model"), str)
        and trace.get("model")
        else None
    )
    billing_type = trace.get("billing_type") if isinstance(trace, dict) else None
    pricing_provider = (
        trace.get("pricing_provider") if isinstance(trace, dict) else None
    )
    if billing_type == "oauth":
        sub = (
            SUBSCRIPTIONS.get(pricing_provider)
            if isinstance(pricing_provider, str)
            else None
        )
        payer_cfg = _PayerConfig(
            credential_payer=CredentialPayer(
                "subscription", sub.account_name if sub else None
            ),
            credential_source="oauth",
        )
    elif has_claude_cli:
        sub = SUBSCRIPTIONS.get(CLAUDE_PROVIDER)
        payer_cfg = _PayerConfig(
            credential_payer=CredentialPayer(
                "subscription", sub.account_name if sub else None
            ),
            credential_source="oauth",
        )
    else:
        payer_cfg = _PayerConfig(
            credential_payer=source_payer(billing_type),
            credential_source=billing_type if isinstance(billing_type, str) else None,
        )

    frame = stream_errors.error_event_data(
        "",
        str(exc) or repr(exc),
        exc=exc,
        model=primary_model,
        config=payer_cfg,
    )
    frame.pop("thread_id", None)
    return _summarize_html_fields(frame)


def build_subagent_error_frame(exc: BaseException) -> dict[str, Any] | None:
    """Build and cache a structured ``error_frame`` (without ``thread_id``) on ``exc``.

    Returns ``None`` unless ``exc`` carries positive proof of a model call
    (``ModelResilienceMiddleware`` attempt trace) or a managed CLI refusal
    (``ClaudeTurnFailed``). Cached on ``exc`` keyed by the resilience trace
    identity so live SSE and ledger settlement compute the frame once;
    unexpected errors are logged and converted to ``None`` so frame generation
    never disrupts settlement.
    """
    from src.server.services.runs import stream_errors

    try:
        trace = stream_errors.find_resilience_trace(exc)
        cached = getattr(exc, _CACHE_ATTR, _UNSET)
        if cached is not _UNSET and cached[0] is trace:
            return cached[1]
        frame = _compute_subagent_error_frame(exc, trace)
    except Exception:
        logger.warning(
            "Failed to build structured subagent error_frame", exc_info=True
        )
        trace = None
        frame = None
    try:
        setattr(exc, _CACHE_ATTR, (trace, frame))
    except Exception:
        pass
    return frame
