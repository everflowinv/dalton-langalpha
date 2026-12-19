"""Model resilience middleware: retry with backoff, model fallback, SSE signals.

Replaces the stock langchain ``ModelRetryMiddleware`` + ``ModelFallbackMiddleware``
pair so that:

- non-retryable errors (bad request / auth / unknown model, or a crash in
  parsing the response) skip straight to the next fallback model instead of
  burning retries on a call that cannot succeed,
- a context overflow moves on only to a fallback with a larger window, and
  otherwise goes up to compaction, the one thing that makes the request
  smaller, when the stack has compaction,
- every retry and fallback switch is emitted as a custom stream event
  (``model_retry`` / ``model_fallback``) for the client to render, and
- on total exhaustion the PRIMARY model's exception is re-raised with the full
  attempt trace attached, so the user sees the error for the model they
  configured rather than the last fallback's.
"""

from __future__ import annotations

import asyncio
import math
import random
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NoReturn

import structlog
from langchain.agents.middleware.types import (
    AgentMiddleware,
    ExtendedModelResponse,
    ModelCallResult,
    ModelRequest,
    ModelResponse,
)
from langchain_core.messages import AIMessage, AnyMessage
from langgraph.types import Command

from harness.agent.middleware.utils import run_ids
from harness.agent.middleware.thinking_binding import (
    UNSENT_THINKING_KEY,
    UnsentThinkingState,
    unsent_thinking,
    without_thinking,
)

from src.llms.error_classification import (
    UnfinishedReplyError,
    extract_status_code,
    is_context_overflow,
    is_mid_stream_error,
    is_retryable_error,
    is_stalled_stream,
    refuses_input,
    track_model_call_output,  # DALTON-HOOK(antigravity-capacity-retry)
)
from src.llms.provider_errors import is_terminal_refusal
from src.llms.input_transformations import (
    BY_DESIGN_DROPS,
    INPUT_TRANSFORMATIONS,
    REPEATED,
    thinking_drops,
)
from src.llms.model_identity import (
    CATALOG_EFFORT_KEY,
    CATALOG_MODEL_KEY,
    FALLBACK_KEY,
    api_model_id,
    catalog_model,
    client_effort,
)
from src.llms.provider_compaction import is_compaction_request
from src.llms.reasoning_payload import (
    is_unfinished_reply,
    strip_all_reasoning,
    strip_reasoning_references,
)
from src.observability.langsmith_run import stamp_run

# DALTON-HOOK(quota-exhaustion): Dalton quota/cooldown, Antigravity capacity retry,
# channel fallback, and middleware helpers extracted to src.dalton.llm.model_resilience_dalton.
from src.dalton.llm.model_resilience_dalton import (
    DaltonResilienceMixin,
    DaltonUpstream,
    DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS as DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS,
    _ANTIGRAVITY_CAPACITY_MAX_STEP_DELAY,
    _ANTIGRAVITY_CAPACITY_MAX_TOTAL_WAIT_S as _ANTIGRAVITY_CAPACITY_MAX_TOTAL_WAIT_S,
    _ANTIGRAVITY_CAPACITY_MIN_BACKOFF_FACTOR,
    _ANTIGRAVITY_CAPACITY_MIN_INITIAL_DELAY,
    _COOLDOWN_REASON_RANK as _COOLDOWN_REASON_RANK,
    _HKT as _HKT,
    _QUOTA_EXHAUSTED_REDIS_PREFIX as _QUOTA_EXHAUSTED_REDIS_PREFIX,
    _UPSERT_QUOTA_COOLDOWN_LUA as _UPSERT_QUOTA_COOLDOWN_LUA,
    _RemoteQuotaExhaustedError as _RemoteQuotaExhaustedError,
    _cooldown_reason_rank as _cooldown_reason_rank,
    _extract_cooldown_record_reason as _extract_cooldown_record_reason,
    _extract_exc_provider_reset_state as _extract_exc_provider_reset_state,
    _extract_exc_refusal_reason as _extract_exc_refusal_reason,
    _extract_payload_provider_reset_at as _extract_payload_provider_reset_at,
    _is_antigravity_capacity_error,
    _is_cancellation_or_turn_timeout,
    _merge_quota_redis_payload as _merge_quota_redis_payload,
    _parse_stored_provider_reset_at as _parse_stored_provider_reset_at,
    _stable_lane as _stable_lane,
    check_oauth_quota_cooldown as check_oauth_quota_cooldown,
    check_oauth_quota_cooldown_info as check_oauth_quota_cooldown_info,
    classify_dalton_override as _dalton_classify_override,
    format_quota_cooldown_message as format_quota_cooldown_message,
    is_channel_fallback_eligible as _dalton_is_channel_fallback_eligible,
    maybe_switch_channel_quota_fallback as _dalton_maybe_switch_channel_quota_fallback,
    quota_redis_key as quota_redis_key,  # DALTON-HOOK(quota-exhaustion)
    record_model_failure_health as _dalton_record_model_failure_health,
    run_active_channel_fallback as _dalton_run_active_channel_fallback,
    scrub_error_text,  # DALTON-HOOK(fallback-reason-log)
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = structlog.get_logger(__name__)

# Attribute attached to the primary exception on total exhaustion. Read by the
# server's ``_build_error_event`` to enrich the SSE error payload with the
# primary model name and the per-model attempt trace.
RESILIENCE_TRACE_ATTR = "__model_resilience__"

_ERROR_SUMMARY_MAX_CHARS = 300

_as_sent: ContextVar[bool] = ContextVar("model_resilience_as_sent", default=False)
_fallback: ContextVar[bool] = ContextVar("model_resilience_fallback", default=False)


def answering_as_fallback() -> bool:
    """Whether the model call in progress is a fallback answering for the
    primary, whose state the thread goes back to: what the primary's
    reasoning is bound to stays as it was (``SystemPinMiddleware``)."""
    return _fallback.get()


@contextmanager
def _answering(index: int) -> Iterator[None]:
    token = _fallback.set(index > 0)
    try:
        yield
    finally:
        _fallback.reset(token)

_STRIP_ERROR_MAX_CHARS = 1000


@contextmanager
def as_sent() -> Iterator[None]:
    """Model calls made inside go to the primary as sent, retried but never
    moved to a fallback or stripped of reasoning: for an answer only that
    model reading that request can give, such as a summary of what only its
    provider can read."""
    token = _as_sent.set(True)
    try:
        yield
    finally:
        _as_sent.reset(token)


def _last_message_id(request: ModelRequest) -> str | None:
    """The newest message of the state the call was made from."""
    state = getattr(request, "state", None)
    messages = state.get("messages") if isinstance(state, dict) else None
    return getattr(messages[-1], "id", None) if messages else None


def _stripped_ids(sent: list[AnyMessage], stripped: list[AnyMessage]) -> list[str]:
    """The ids of the messages in ``sent`` the strip changed or removed."""
    kept = {id(message) for message in stripped}
    return [m.id for m in sent if id(m) not in kept and getattr(m, "id", None)]


def _keep_unsent(request: ModelRequest) -> ModelRequest:
    """``request`` with the messages sent without their reasoning sent so
    again, where no compaction view already did it."""
    messages = without_thinking(request.messages, unsent_thinking(getattr(request, "state", None)))
    return request if messages is request.messages else request.override(messages=messages)


def _report_drops(response: ModelResponse, model: str, sent: list[AnyMessage]) -> None:
    """Log and stamp the earlier thinking the API dropped before answering.

    One line per answer with any, so a thread's count is a sum over its own
    log lines and runs, whichever worker served each call. A block dropped
    again because the request still sends it counts as ``repeated``, judged
    against the newest answer in ``sent`` that carries the list, so the sum
    counts each loss once.
    """
    earlier = next(
        (
            m
            for m in reversed(sent)
            if isinstance(m, AIMessage)
            and INPUT_TRANSFORMATIONS in (getattr(m, "response_metadata", None) or {})
        ),
        None,
    )
    for message in getattr(response, "result", None) or ():
        counts = thinking_drops(message, earlier)
        if not counts:
            continue
        log = logger.info if set(counts) <= BY_DESIGN_DROPS | {REPEATED} else logger.warning
        thread_id, agent = run_ids()
        log(
            "[ModelResilience] earlier thinking dropped by the provider",
            model=model,
            thread_id=thread_id,
            agent=agent,
            **counts,
        )
        stamp_run(thinking_dropped=counts)


def _refuse_unfinished(response: Any) -> None:
    """Raise for an answer whose stream ended before its response did, so the
    loop retries it rather than the thread keeping it (``is_unfinished_reply``)."""
    result = getattr(getattr(response, "model_response", response), "result", None)
    if any(is_unfinished_reply(message) for message in result or ()):
        raise UnfinishedReplyError("the stream ended before the response completed")


def _summarize_error(exc: BaseException) -> str:
    text = str(exc) or type(exc).__name__
    text = scrub_error_text(text)  # DALTON-HOOK(fallback-reason-log)
    return text[:_ERROR_SUMMARY_MAX_CHARS]


@dataclass(slots=True)
class _Recovery:
    """One more attempt on the same candidate: back off, or send a fixed request.

    ``request`` set means the payload was repaired rather than merely retried,
    which the caller records so it only escalates once per candidate.
    """

    delay: float = 0.0
    request: ModelRequest | None = None


def _stamped(model: Any, key: str) -> str | None:
    """A fact ``LLM.get_llm()`` stamped in a client's metadata: the namespace
    fallback names are in, or who pays (``billing_type``). None for an
    unstamped client."""
    metadata = getattr(model, "metadata", None)
    value = metadata.get(key) if isinstance(metadata, dict) else None
    return value if isinstance(value, str) and value else None


def _window(model: Any) -> int | None:
    """The context window a client's profile declares, None when it declares none."""
    profile = getattr(model, "profile", None)
    window = profile.get("max_input_tokens") if isinstance(profile, dict) else None
    return window if isinstance(window, int) and window > 0 else None


def _mark(response: ModelResponse, marks: dict[str, str]) -> None:
    for msg in getattr(response, "result", None) or ():
        if isinstance(msg, AIMessage):
            msg.response_metadata = {**(msg.response_metadata or {}), **marks}


def _distinct(fallbacks: list[tuple[str, Any]], primary: str | None) -> list[tuple[str, Any]]:
    """``fallbacks`` without ``primary`` and without a name listed twice.

    Moving to the model that just failed re-sends the same request to it, so
    the "fallback" is one more identical attempt that fails the same way.
    """
    seen = {primary} if primary else set()
    distinct = []
    for name, client in fallbacks:
        if name not in seen:
            seen.add(name)
            distinct.append((name, client))
    return distinct


def build_fallback_pairs(config: Any) -> list[tuple[str, Any]]:
    """Resolve ``(display_name, client)`` pairs for the configured fallbacks.

    Prefers the pre-resolved OAuth/BYOK-aware clients (with the parallel names
    list kept aligned by ``_resolve_fallback_clients``); falls back to
    resolving names via the platform manifest. A name with no usable key is
    skipped, as the chat path does: a fallback that cannot run must not stop
    the graph from building for the primary.
    """
    clients = getattr(config, "fallback_llm_clients", None)
    if clients is not None:
        names = getattr(config, "fallback_llm_names", None)
        if names and len(names) == len(clients):
            return list(zip(names, clients))
        return [(api_model_id(client) or type(client).__name__, client) for client in clients]

    fallback_names = getattr(config.llm, "fallback", None) or []
    if not fallback_names:
        return []
    from src.llms import get_llm_by_type

    pairs = []
    for name in fallback_names:
        try:
            pairs.append((name, get_llm_by_type(name)))
        except Exception as e:
            logger.warning(
                "[ModelResilience] Skipping unusable fallback model",
                model=name,
                error=str(e),
            )
    return pairs


@dataclass
class _AttemptRecord:
    model: str
    exc: Exception
    status_code: int | None
    attempts: int


class ModelResilienceMiddleware(DaltonResilienceMixin, AgentMiddleware):  # DALTON-HOOK(quota-exhaustion)
    """Retry + fallback across models with client-visible progress events.

    One instance is shared across the main and subagent stacks, so all loop
    state is call-local.
    """

    state_schema = UnsentThinkingState

    def __init__(
        self,
        *,
        primary_name: str,
        primary_client: Any | None = None,
        fallbacks: list[tuple[str, Any]] | None = None,
        max_retries: int = 3,
        backoff_factor: float = 2.0,
        initial_delay: float = 1.0,
        max_delay: float = 60.0,
        jitter: bool = True,
        compacts_overflow: bool = False,
        stands_alone: Callable[[Any], bool] | None = None,
        user_id: str | None = None,  # DALTON-HOOK(quota-exhaustion)
        channel_quota_fallback: Any = None,  # DALTON-HOOK(quota-exhaustion)
    ) -> None:
        super().__init__()
        self.primary_name = primary_name
        self.primary_client = primary_client
        # Repeats only; the model a request targets is dropped per request,
        # as the instance is shared into subagents on other models.
        self.fallbacks = _distinct(list(fallbacks or []), None)
        self.max_retries = max_retries
        self.backoff_factor = backoff_factor
        self.initial_delay = initial_delay
        self.max_delay = max_delay
        self.jitter = jitter
        # Whether a compaction middleware outside this one takes an overflow.
        # Without one, nothing would make the request smaller, so an overflow
        # moves down the chain like any other refusal, where a fallback with a
        # longer window may take it.
        self.compacts_overflow = compacts_overflow
        # Whether a call on this model may take no fallback at all, judged per
        # call since the instance serves subagents on other models too.
        self.stands_alone = stands_alone
        self._dalton_init_state(  # DALTON-HOOK(quota-exhaustion)
            user_id=user_id, channel_quota_fallback=channel_quota_fallback
        )

    @property
    def _dalton_upstream(self) -> DaltonUpstream:  # DALTON-HOOK(quota-exhaustion)
        return DaltonUpstream(_AttemptRecord, _answering, _refuse_unfinished, _stripped_ids)

    def _quota_redis_key(self, name: str, client: Any = None) -> str | None:  # DALTON-HOOK(quota-exhaustion)
        target = self._current_client(self.primary_client if client is None else client)
        return quota_redis_key(name, target, user_id=self.user_id)

    # ------------------------------------------------------------------
    # Helpers

    def _catalog_name(self, request: ModelRequest) -> str | None:
        """The catalog name of the model ``request`` targets, None for an
        unstamped client. The instance is shared into subagent stacks, so the
        configured name is claimed only for a request on the primary client;
        a subagent's own client names itself."""
        if self.primary_client is None or request.model is self.primary_client:
            return self.primary_name
        return catalog_model(request.model)

    def _primary_display_name(self, request: ModelRequest) -> str:
        return (
            self._catalog_name(request)
            or api_model_id(request.model)
            or type(request.model).__name__
        )

    def _calculate_delay(
        self, retry_number: int, *, capacity_backoff: bool = False  # DALTON-HOOK(antigravity-capacity-retry)
    ) -> float:
        # Local copy of langchain.agents.middleware._retry.calculate_delay
        # (private module — not imported to survive library refactors).
        initial = self.initial_delay
        factor = self.backoff_factor
        cap = self.max_delay
        if capacity_backoff:  # DALTON-HOOK(antigravity-capacity-retry)
            initial = max(initial, _ANTIGRAVITY_CAPACITY_MIN_INITIAL_DELAY) if initial > 0 else 0.0
            factor = max(factor, _ANTIGRAVITY_CAPACITY_MIN_BACKOFF_FACTOR) if factor > 0 else 0.0
            cap = min(cap, _ANTIGRAVITY_CAPACITY_MAX_STEP_DELAY)
        if factor == 0.0:
            delay = initial
        else:
            delay = initial * (factor**retry_number)
        delay = min(delay, cap)
        if self.jitter and delay > 0:
            jitter_amount = delay * 0.25
            delay += random.uniform(-jitter_amount, jitter_amount)
            delay = max(0, delay)
            if capacity_backoff:  # DALTON-HOOK(antigravity-capacity-retry)
                delay = min(delay, cap)
        return delay

    @staticmethod
    def _emit(payload: dict[str, Any]) -> None:
        try:
            from langgraph.config import get_stream_writer

            writer = get_stream_writer()
            if writer is not None:
                writer(payload)
        except Exception:
            # Stream writer is unavailable outside a streaming graph run
            # (tests, sync invocations); resilience must not depend on it.
            logger.debug("[ModelResilience] stream_writer unavailable, skipping event")

    def _emit_retry(
        self,
        model: str,
        attempt: int,
        exc: Exception,
        status_code: int | None,
        delay: float,
    ) -> None:
        # ``attempt`` counts calls that have failed so far; the retry about to
        # happen is attempt + 1 of max_retries + 1 total.
        error_summary = _summarize_error(exc)
        # DALTON-HOOK(antigravity-capacity-retry): log retry attempts so backoff waits are visible in server logs.
        logger.warning(
            "[ModelResilience] Retrying model call",
            model=model,
            attempt=attempt,
            max_retries=self.max_retries,
            status_code=status_code,
            delay_seconds=round(delay, 2),
            error=error_summary,
        )
        self._emit(
            {
                "type": "model_retry",
                "model": model,
                "attempt": attempt,
                "max_retries": self.max_retries,
                "error": error_summary,
                "status_code": status_code,
                "delay_seconds": round(delay, 2),
            }
        )

    def _emit_fallback(
        self,
        record: _AttemptRecord,
        to_model: str,
        to_client: Any,
        request: ModelRequest,
        *,
        from_is_primary: bool,
    ) -> None:
        # Unlike retries, fallbacks must survive replay: push_ui_message
        # dual-writes the record to the custom stream (live SSE) and the
        # checkpointed ``ui`` channel, which replay projects per turn. The
        # turn's records keep no step, so the record names the message the
        # call followed, which replay places the notice after.
        error_type = type(record.exc).__name__
        error_summary = _summarize_error(record.exc)
        props = {
            "from_model": record.model,
            "to_model": to_model,
            "from_is_primary": from_is_primary,
            "error": error_summary,
            "error_type": error_type,
            "status_code": record.status_code,
            "attempts_on_from": record.attempts,
        }
        # A switch can change who pays, so the notice says who pays for the
        # model it moved to.
        if (paid_by := _stamped(to_client, "billing_type")) is not None:
            props["to_paid_by"] = paid_by
            # The provider the call went through. A model the user added on a
            # sign-in may share its name with another provider's model, so the
            # name alone does not say which plan pays.
            if (provider := _stamped(to_client, "pricing_provider")) is not None:
                props["to_provider"] = provider
        # DALTON-HOOK(fallback-reason-log): emit a server WARNING log with
        # from_model, to_model, status_code, error_type, and sanitized error
        # snippet so mid-turn model switches are traceable in logs and durable
        # model_fallback run/ui records.
        logger.warning(
            "[ModelResilience] Switching model on fallback",
            from_model=record.model,
            to_model=to_model,
            from_is_primary=from_is_primary,
            status_code=record.status_code,
            error_type=error_type,
            attempts_on_from=record.attempts,
            error=error_summary,
        )
        try:
            from langgraph.graph.ui import push_ui_message

            after = _last_message_id(request)
            push_ui_message(
                name="model_fallback",
                props=props,
                metadata={"after_message_id": after} if after else None,
            )
        except Exception:
            # Runtime context is unavailable outside a graph run (tests, sync
            # invocations); resilience must not depend on it.
            logger.debug("[ModelResilience] ui emit unavailable, skipping fallback event")

    def _raise_exhausted(
        self, records: list[_AttemptRecord], raised: Exception | None = None
    ) -> NoReturn:
        """Raise ``raised``, else the primary's error, with the attempt trace."""
        primary = records[0]
        exc = raised or primary.exc
        trace = {
            "model": primary.model,
            "attempted_models": [
                {
                    "model": r.model,
                    "error": _summarize_error(r.exc),
                    "status_code": r.status_code,
                    "attempts": r.attempts,
                }
                for r in records
            ],
        }
        try:
            setattr(exc, RESILIENCE_TRACE_ATTR, trace)
        except Exception:
            # Exceptions with __slots__ reject arbitrary attributes; the
            # primary error still surfaces, just without the trace.
            pass
        logger.warning(  # DALTON-HOOK(fallback-reason-log)
            "[ModelResilience] Context overflow, left to compaction"
            if raised is not None and self._hands_up(raised)
            else "[ModelResilience] All models exhausted",
            primary_model=primary.model,
            attempted=[r.model for r in records],
        )
        raise exc

    def _hands_up(self, exc: Exception) -> bool:
        return self.compacts_overflow and is_context_overflow(exc)

    def _raise_overflow(self, records: list[_AttemptRecord], exc: Exception) -> NoReturn:
        """Hand an overflow up to compaction, which sits outside this middleware.

        Reached once no fallback with a larger window is left: one no larger
        is sent the same history and refuses it the same way, so the compacted
        request is the one worth sending, and it comes back through here with
        the whole chain. The overflow is what is raised even when another
        candidate failed otherwise, since it is the failure the compaction can
        act on.
        """
        self._raise_exhausted(records, exc)

    @staticmethod
    def _worth_trying(
        request: ModelRequest, candidate: tuple[str, Any | None], refused_at: float | None
    ) -> bool:
        """Whether ``candidate`` may take a request a window of ``refused_at``
        refused as too long; every candidate may before any overflow. A window
        that is not declared is not known to be larger."""
        if refused_at is None:
            return True
        window = _window(request.model if candidate[1] is None else candidate[1])
        return window is not None and window > refused_at

    def _next_tried(
        self,
        request: ModelRequest,
        candidates: list[tuple[str, Any | None]],
        index: int,
        refused_at: float | None,
    ) -> int | None:
        # DALTON-HOOK(quota-exhaustion): a candidate benched as out of quota
        # is named by no switch — announcing a move to a model this call
        # would never dial misleads the user's trace.
        for j in range(index + 1, len(candidates)):
            cand_name, cand_client = candidates[j]
            effective = request.model if cand_client is None else cand_client
            if not self._quota_skipped(cand_name, effective) and self._worth_trying(
                request, candidates[j], refused_at
            ):
                return j
        return None

    def _candidates(self, request: ModelRequest) -> list[tuple[str, Any | None]]:
        primary = (self._primary_display_name(request), None)
        # A compaction request asks the primary's provider for its own
        # summary; another model would answer it as a turn, and the caller
        # has a summarizer of its own to fall back to.
        # DALTON-HOOK(budget-gate): daily/task budget admission precedes fallback
        # selection on both main agent and subagent stacks.
        if (
            is_compaction_request(request.model_settings)
            or _as_sent.get()
            or self._credit_gate_exhausted()
        ):
            return [primary]
        if self.stands_alone is not None and self.stands_alone(request.model):
            return [primary]
        # A subagent on its own model may be one of the fallbacks.
        target = self._catalog_name(request)
        return [primary, *self._on_its_payer(request.model, _distinct(self.fallbacks, target))]

    def _on_its_payer(
        self, model: Any, fallbacks: list[tuple[str, Any]]
    ) -> list[tuple[str, Any]]:
        """A call falls back only onto a model the same party pays for, and a
        call a subscription pays for falls back nowhere.

        The user's own key moves to another of their keys, our credits to
        another model on credits, never across, whoever saved the list: who
        pays for a turn stays what the user chose. The turn's list was built
        for the main model, so a subagent on another payer's model filters it
        too. A subscription (a ChatGPT, Claude or Grok sign-in, or Claude Code)
        answers for itself: its limit or outage ends the call with its own
        card, and the user picks the next model, as Claude Code's plan limit
        always has.
        """
        billing = _stamped(model, "billing_type")
        if billing == "oauth":
            return []
        if billing is None:
            return fallbacks
        return [(name, client) for name, client in fallbacks
                if _stamped(client, "billing_type") == billing]

    def _classify(self, exc: Exception) -> tuple[int | None, bool]:
        status = extract_status_code(exc)
        if (override := _dalton_classify_override(exc)) is not None:  # DALTON-HOOK(antigravity-capacity-retry)
            return override
        # A used-up plan or balance arrives as a 429 like any burst limit, but
        # no retry in the next seconds gets past it: move on to the fallback.
        return status, not is_terminal_refusal(exc) and is_retryable_error(exc, status)

    @staticmethod
    def _escalate_reasoning(
        request: ModelRequest, *, references_only: bool = False
    ) -> ModelRequest | None:
        """Rebuild the request without any reasoning payload.

        ``references_only`` answers a server that could not find an item the
        input names: only reasoning sent by id alone can be missing, so that is
        all it strips, and the rest of the history keeps its reasoning. With no
        such item it strips everything, as for a 400.

        ``None`` when there is nothing to strip, so the caller never spends a
        call re-sending an identical request. Retrying in place is safe: a
        request-validation 400 is raised while creating the stream, before any
        chunk is emitted or any token billed.

        Deliberately does *not* also disable thinking. Measured against
        api.anthropic.com and the claude-oauth route across enabled, adaptive and
        interleaved modes: replaying an assistant turn whose thinking block was
        stripped is accepted while thinking is on. Disabling it would buy nothing
        and would mask genuine config 400s — ``max_tokens`` below
        ``thinking.budget_tokens`` succeeds once thinking is off, turning a
        surfaced error into a silently thinking-free answer.
        """
        messages = request.messages
        if references_only:
            messages = strip_reasoning_references(messages)
        if messages is request.messages:
            messages = strip_all_reasoning(messages)
        if messages is request.messages:
            return None
        return request.override(messages=messages)

    def _decide(
        self, exc: Exception, attempts: int, req: ModelRequest, *, escalated: bool
    ) -> tuple[int | None, _Recovery | None]:
        """What to do about a failed attempt, shared by the sync and async loops.

        ``None`` means give up on this candidate. A reasoning-payload 400 is the
        one non-retryable status worth another call: the provider rejected the
        history's reasoning blocks, and the same request without them can
        succeed. So is a 404 naming the request's ``input``, an item there the
        server does not hold, which strips only the reasoning sent by id.
        Detected structurally, the status plus "we did send reasoning", rather
        than by matching provider error prose, which drifts between API versions
        and fails silently when it does. The cost is
        one wasted call when an unrelated refusal coincides with reasoning in
        history, on a turn that is already failing anyway. An answer the strip
        bought is remembered for the thread, so the next call skips the wasted one.

        A mid-stream failure is excluded because that repair cannot apply to it.
        Stripping reasoning answers a request rejected during validation, before
        it ran; a provider that accepted the request, opened the stream and only
        then reported failure has already judged the payload fine, and re-sending
        bills the tokens it emitted a second time. Content rejected by an input
        filter is the case that made this concrete: every attempt is refused
        identically, so the call is pure latency before the fallback that works.

        A stream that went silent past its chunk bound gets one retry, not the
        full count, whether or not its first chunk had arrived: each attempt
        waits out the whole bound before failing, so the full count held one
        candidate for most of an hour before its fallback, and stalls seen in
        prod repeated at the same point on every attempt. A stream the server
        closed before its response finished gets one too: a cut that repeats on
        a fresh connection is the server's limit, and each attempt is billed.

        A context overflow gets nothing, with compaction or without: the same
        request is over the window on every attempt, with or without its
        reasoning, and a provider's summary read as its text instead is no
        smaller for certain. Whether the chain then moves on or hands it to
        compaction is the loop's call.
        """
        status, retryable = self._classify(exc)
        if is_context_overflow(exc):
            return status, None
        if retryable and attempts > 1 and (
            is_stalled_stream(exc) or isinstance(exc, UnfinishedReplyError)
        ):
            retryable = False
        if retryable and attempts <= self.max_retries:
            # DALTON-HOOK(antigravity-capacity-retry): apply capacity backoff schedule for Antigravity 503 UNAVAILABLE.
            return status, _Recovery(
                delay=self._calculate_delay(
                    attempts - 1,
                    capacity_backoff=_is_antigravity_capacity_error(exc),
                )
            )
        missing_item = status == 404 and refuses_input(exc)
        if (
            not escalated
            and (status == 400 or missing_item)
            and not is_mid_stream_error(exc)
            # A 400 that names the account (Anthropic's low credit balance,
            # DashScope's overdue account) refuses the stripped request too.
            and not is_terminal_refusal(exc)
            and not _as_sent.get()
        ):
            stripped = self._escalate_reasoning(req, references_only=missing_item)
            if stripped is not None:
                logger.warning(
                    "[ModelResilience] retrying without reasoning after a refused request",
                    status=status,
                    model=api_model_id(req.model) or type(req.model).__name__,
                    thread_id=run_ids()[0],
                    error=(str(exc) or type(exc).__name__)[:_STRIP_ERROR_MAX_CHARS],
                )
                return status, _Recovery(request=stripped)
        return status, None

    def _answered(
        self,
        response: ModelResponse,
        name: str,
        fallback: Any | None,
        request: ModelRequest,
        stripped: list[str],
    ) -> ModelCallResult:
        """The answer, stamped with the model that wrote it, and with the
        strip it took kept for the thread's later requests
        (``UnsentThinkingState``). Only the request's own model keeps one: a
        fallback refusing another model's reasoning says nothing about what
        the primary reads."""
        _report_drops(response, name, request.messages)
        if fallback is None:
            catalog, client = self._catalog_name(request), request.model
            marks = {}
        else:
            catalog, client = name, fallback
            marks = {FALLBACK_KEY: name}
        if catalog:
            marks[CATALOG_MODEL_KEY] = catalog
            if effort := client_effort(client):
                marks[CATALOG_EFFORT_KEY] = effort
        _mark(response, marks)
        if fallback is not None or not stripped:
            return response
        return ExtendedModelResponse(
            model_response=response, command=Command(update={UNSENT_THINKING_KEY: set(stripped)})
        )

    # ------------------------------------------------------------------
    # Hooks

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelCallResult:
        with track_model_call_output():  # DALTON-HOOK(antigravity-capacity-retry)
            return self._wrap_model_call_inner(request, handler)

    def _wrap_model_call_inner(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelCallResult:
        # Sync twin of awrap_model_call. Unused in production (the graph is
        # only driven async) — time.sleep here would stall an event loop.
        request = _keep_unsent(request)
        candidates = self._candidates(request)
        records: list[_AttemptRecord] = []
        # The largest window that refused the request as too long (infinite
        # when it declared none), and the refusal compaction is handed.
        refused_at: float | None = None
        overflow: Exception | None = None
        capacity_wait_s = 0.0  # DALTON-HOOK(antigravity-capacity-retry)

        tried_any = False
        primary_skipped = False
        for index, (name, client) in enumerate(candidates):
            # DALTON-HOOK(quota-exhaustion): a candidate this run already
            # judged out of quota is not re-asked — the refusal that benched
            # it answers identically until the account is topped up. A call
            # that therefore starts on a fallback announces the switch once,
            # exactly as a failure-driven switch does.
            # DALTON-HOOK(antigravity-series): record whether primary was skipped on this call.
            cand_client = request.model if client is None else client
            if self._quota_skipped(name, cand_client):
                if index == 0:
                    primary_skipped = True
                continue
            if not tried_any:
                tried_any = True
                self._notify_bench_switch(request, candidates, index)
            if not self._worth_trying(request, candidates[index], refused_at):
                continue
            req = request if client is None else request.override(model=client)
            if index > 0:  # DALTON-HOOK(model-fallback-identity)
                req = self._with_fallback_identity(req, request, name, req.model)
            attempts = 0
            in_capacity_backoff = False  # DALTON-HOOK(antigravity-capacity-retry)
            escalated = False
            stripped: list[str] = []
            while True:
                attempts += 1
                try:
                    with _answering(index):
                        response = handler(req)
                    _refuse_unfinished(response)
                    return self._answered(response, name, client, request, stripped)
                except Exception as exc:
                    if in_capacity_backoff and _is_cancellation_or_turn_timeout(exc):  # DALTON-HOOK(antigravity-capacity-retry)
                        raise
                    status, recovery = self._decide(
                        exc, attempts, req, escalated=escalated
                    )
                    is_capacity_503 = _is_antigravity_capacity_error(exc)  # DALTON-HOOK(antigravity-capacity-retry)
                    # DALTON-HOOK(quota-exhaustion): a quota refusal whose
                    # reset horizon outlasts every backoff this run could wait
                    # gives up on the candidate now, however retryable a 429
                    # reads on its own, and the run benches it.
                    # DALTON-HOOK(antigravity-series): evaluate & freeze refusal once so
                    # initial error card, local bench, and Redis share one absolute reset.
                    now_epoch = time.time()
                    horizon, frozen_refusal, frozen_expires_at = self._evaluate_cooldown(
                        exc, now_epoch=now_epoch
                    )
                    benched = horizon is not None and horizon > self._retry_budget_s()
                    if benched:
                        recovery = None
                    if recovery is not None and is_capacity_503:  # DALTON-HOOK(antigravity-capacity-retry)
                        if not self._fits_capacity_retry_budget(
                            recovery.delay, capacity_wait_s
                        ):
                            recovery = None
                    if recovery is None:
                        if benched and frozen_refusal is not None:
                            try:
                                setattr(exc, "provider_refusal", frozen_refusal)
                            except Exception:
                                pass
                        records.append(_AttemptRecord(name, exc, status, attempts))
                        if benched:
                            self._remember_quota_exhausted(
                                name,
                                horizon,
                                exc,
                                req.model,
                                frozen_refusal=frozen_refusal,
                                frozen_expires_at=frozen_expires_at,
                                now_epoch=now_epoch,
                            )
                        _dalton_record_model_failure_health(  # DALTON-HOOK(credential-health)
                            exc,
                            client=req.model,
                            model_name=name,
                            capacity_retries_exhausted=is_capacity_503 and in_capacity_backoff,
                        )
                        if self._hands_up(exc):
                            overflow = exc
                            refused_at = max(refused_at or 0, _window(req.model) or math.inf)
                        break
                    self._emit_retry(name, attempts, exc, status, recovery.delay)
                    if is_capacity_503:  # DALTON-HOOK(antigravity-capacity-retry)
                        in_capacity_backoff = True
                    if recovery.request is not None:
                        stripped = _stripped_ids(req.messages, recovery.request.messages)
                        req, escalated = recovery.request, True
                    elif recovery.delay > 0:
                        if is_capacity_503:  # DALTON-HOOK(antigravity-capacity-retry)
                            capacity_wait_s += recovery.delay
                        time.sleep(recovery.delay)
                    continue
            # DALTON-HOOK(budget-gate): do not initiate fallback when the budget lease is exhausted
            if self._credit_gate_exhausted():
                break
            # DALTON-HOOK(antigravity-capacity-retry): Antigravity 503 capacity errors never switch models.
            if records and _is_antigravity_capacity_error(records[-1].exc):
                break
            following = self._next_tried(request, candidates, index, refused_at)
            if following is not None:
                to_model, to_client = candidates[following]
                self._emit_fallback_once(
                    records[-1],
                    to_model,
                    to_client,
                    request,
                    from_is_primary=index == 0,
                )

        if overflow is not None:
            self._raise_overflow(records, overflow)
        # DALTON-HOOK(quota-exhaustion): the quota-aware total-exhaustion
        # raise — see ``_raise_run_exhausted``.
        # DALTON-HOOK(antigravity-series): forward request and primary_skipped flag.
        return self._raise_run_exhausted(
            records, candidates, request, primary_skipped=primary_skipped
        )

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelCallResult:
        with track_model_call_output():  # DALTON-HOOK(antigravity-capacity-retry)
            return await self._awrap_model_call_inner(request, handler)

    async def _awrap_model_call_inner(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelCallResult:
        request = _keep_unsent(request)
        candidates = self._candidates(request)
        records: list[_AttemptRecord] = []
        # The largest window that refused the request as too long (infinite
        # when it declared none), and the refusal compaction is handed.
        refused_at: float | None = None
        overflow: Exception | None = None
        capacity_wait_s = 0.0  # DALTON-HOOK(antigravity-capacity-retry)

        # DALTON-HOOK(quota-exhaustion): on subsequent steps of a channel chat turn that
        # already switched mid-turn, stay on the active $0 subscription fallback candidate.
        _channel_fb_eligible = _dalton_is_channel_fallback_eligible(
            self, request, as_sent_active=_as_sent.get()
        )
        if _channel_fb_eligible and self._channel_quota_fallback.active_candidate is not None:
            active_result = await _dalton_run_active_channel_fallback(
                self, request, handler, candidates, records, attempt_record_cls=_AttemptRecord
            )
            if active_result is not None:
                return active_result

        tried_any = False
        primary_skipped = False
        for index, (name, client) in enumerate(candidates):
            # DALTON-HOOK(quota-exhaustion): a candidate this run (or another worker
            # sharing the credential in Redis) already judged out of quota is not
            # re-asked — the refusal that benched it answers identically until the
            # account is topped up. A call that therefore starts on a fallback
            # announces the switch once, exactly as a failure-driven switch does.
            # DALTON-HOOK(antigravity-series): record whether primary was skipped on this call.
            cand_client = request.model if client is None else client
            if await self._aquota_skipped(name, cand_client):
                if index == 0:
                    primary_skipped = True
                continue
            if not tried_any:
                tried_any = True
                self._notify_bench_switch(request, candidates, index)
            if not self._worth_trying(request, candidates[index], refused_at):
                continue
            req = request if client is None else request.override(model=client)
            # DALTON-HOOK(oauth-dispatch): use a client already refreshed earlier in the turn;
            # on a 401 rebuild it once with a fresh token and retry the same model before
            # falling back, since the stored credential is usually fine.
            base = req.model
            current = self._current_client(base)
            if current is not base:
                req = req.override(model=current)
            if index > 0:  # DALTON-HOOK(model-fallback-identity)
                req = self._with_fallback_identity(req, request, name, req.model)
            oauth_refreshed = False
            attempts = 0
            in_capacity_backoff = False  # DALTON-HOOK(antigravity-capacity-retry)
            escalated = False
            stripped: list[str] = []
            while True:
                attempts += 1
                await self._enforce_credit_gate_for_client(req.model)  # DALTON-HOOK(personal-credentials)
                try:
                    with _answering(index):
                        response = await handler(req)
                    _refuse_unfinished(response)
                    if _channel_fb_eligible:  # DALTON-HOOK(quota-exhaustion)
                        self._channel_quota_fallback.record_model_answered(name)
                    return self._answered(response, name, client, request, stripped)
                except Exception as exc:
                    if in_capacity_backoff and _is_cancellation_or_turn_timeout(exc):  # DALTON-HOOK(antigravity-capacity-retry)
                        raise
                    if not oauth_refreshed and extract_status_code(exc) == 401:
                        oauth_refreshed = True
                        fresh = await self._refresh_oauth_client(base, req.model)
                        if fresh is not None:
                            self._emit_retry(name, attempts, exc, 401, 0.0)
                            req = req.override(model=fresh)
                            # The refreshed client starts its own count, so the
                            # one-retry rule for a stalled stream still applies.
                            attempts = 0
                            continue
                    status, recovery = self._decide(
                        exc, attempts, req, escalated=escalated
                    )
                    is_capacity_503 = _is_antigravity_capacity_error(exc)  # DALTON-HOOK(antigravity-capacity-retry)
                    # DALTON-HOOK(quota-exhaustion): a quota refusal whose
                    # reset horizon outlasts every backoff this run could wait
                    # gives up on the candidate now, however retryable a 429
                    # reads on its own, and the run benches it.
                    # DALTON-HOOK(antigravity-series): evaluate & freeze refusal once so
                    # initial error card, local bench, and Redis share one absolute reset.
                    now_epoch = time.time()
                    horizon, frozen_refusal, frozen_expires_at = self._evaluate_cooldown(
                        exc, now_epoch=now_epoch
                    )
                    benched = horizon is not None and horizon > self._retry_budget_s()
                    if benched:
                        recovery = None
                    if recovery is not None and is_capacity_503:  # DALTON-HOOK(antigravity-capacity-retry)
                        if not self._fits_capacity_retry_budget(
                            recovery.delay, capacity_wait_s
                        ):
                            recovery = None
                    if recovery is None:
                        if benched and frozen_refusal is not None:
                            try:
                                setattr(exc, "provider_refusal", frozen_refusal)
                            except Exception:
                                pass
                        records.append(_AttemptRecord(name, exc, status, attempts))
                        if benched:
                            await self._aremember_quota_exhausted(
                                name,
                                horizon,
                                exc,
                                req.model,
                                frozen_refusal=frozen_refusal,
                                frozen_expires_at=frozen_expires_at,
                                now_epoch=now_epoch,
                            )
                        _dalton_record_model_failure_health(  # DALTON-HOOK(credential-health)
                            exc,
                            client=req.model,
                            model_name=name,
                            capacity_retries_exhausted=is_capacity_503 and in_capacity_backoff,
                        )
                        if self._hands_up(exc):
                            overflow = exc
                            refused_at = max(refused_at or 0, _window(req.model) or math.inf)
                        break
                    self._emit_retry(name, attempts, exc, status, recovery.delay)
                    if is_capacity_503:  # DALTON-HOOK(antigravity-capacity-retry)
                        in_capacity_backoff = True
                    if recovery.request is not None:
                        stripped = _stripped_ids(req.messages, recovery.request.messages)
                        req, escalated = recovery.request, True
                    elif recovery.delay > 0:
                        if is_capacity_503:  # DALTON-HOOK(antigravity-capacity-retry)
                            capacity_wait_s += recovery.delay
                        await asyncio.sleep(recovery.delay)
                    continue
            # DALTON-HOOK(budget-gate): do not initiate fallback when the budget lease is exhausted
            if self._credit_gate_exhausted():
                break
            # DALTON-HOOK(antigravity-capacity-retry): Antigravity 503 capacity errors never switch models.
            if records and _is_antigravity_capacity_error(records[-1].exc):
                break
            following = await self._anext_tried(request, candidates, index, refused_at)
            if following is not None:
                to_model, to_client = candidates[following]
                self._emit_fallback_once(
                    records[-1],
                    to_model,
                    to_client,
                    request,
                    from_is_primary=index == 0,
                )

        if overflow is not None:
            self._raise_overflow(records, overflow)

        # DALTON-HOOK(quota-exhaustion): on eligible channel human chat turns, switch to the
        # next admitted $0 subscription pool candidate when primary hit cooldown or terminal
        # quota/auth refusal (never on transient network/5xx errors or web turns).
        if _channel_fb_eligible:
            switched = await _dalton_maybe_switch_channel_quota_fallback(
                self, request, handler, candidates, records
            )
            if switched is not None:
                return switched

        # DALTON-HOOK(quota-exhaustion): the quota-aware total-exhaustion
        # raise — see ``_raise_run_exhausted``.
        # DALTON-HOOK(antigravity-series): forward request and primary_skipped flag.
        return self._raise_run_exhausted(
            records, candidates, request, primary_skipped=primary_skipped
        )
