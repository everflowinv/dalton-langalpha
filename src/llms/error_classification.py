"""Status-code extraction and retryability classification for LLM call errors.

Used by the agent's model-resilience middleware to decide whether a failed
model call is worth retrying on the same model or should move straight to the
next fallback. Mirrors the exception-chain walking in
``src/server/services/runs/stream_errors.py::classify_stream_exception`` — kept
separate because ptc_agent code must not import from src/server.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator  # DALTON-HOOK(antigravity-capacity-retry)
from contextlib import contextmanager  # DALTON-HOOK(antigravity-capacity-retry)
from contextvars import ContextVar  # DALTON-HOOK(antigravity-capacity-retry)
from datetime import datetime, timezone
import json
import math
import re
import time
from typing import Any

# Client-side errors that fail identically on every retry of the same model:
# bad request shape, auth, unknown model, oversized payload, unsupported
# params. 408 and 429 are absent on purpose — those are transient.
# DALTON-HOOK(quota-exhaustion): 402 (payment required) sits here too — the
# account behind the key is out of balance, which no backoff waits out.
NON_RETRYABLE_STATUSES: frozenset[int] = frozenset({400, 401, 402, 403, 404, 405, 413, 422})

# Raised by our own or an SDK's code on input it cannot handle: a field the
# provider never sent, a value of the wrong type, a method a proxy's payload
# lacks. The same response parses the same way, so a retry raises it again.
# The transports never raise these for a transient failure: httpx and httpcore
# map connection and timeout failures to their own classes, and the Anthropic
# and OpenAI SDKs re-raise those as their connection and timeout errors.
_PROGRAMMING_ERRORS = (AttributeError, TypeError, KeyError)

_STATUS_CODE_RE = re.compile(r"\b([45]\d{2})\b")

# What providers send for a request over the model's input limit, each one
# seen from the provider named. They answer 400, which alone says nothing.
# Codes are matched exactly; phrases lowercased, against each message in the
# chain.
_OVERFLOW_CODES = frozenset({
    "context_length_exceeded",
    "request_too_large",
    "1261",  # Z.ai's own API, under either wording below
})
_OVERFLOW_PHRASES = (
    "prompt is too long",  # Anthropic, and the endpoints compatible with it
    "exceed context limit",  # Anthropic: the input leaves no room for max_tokens
    "context_length_exceeded",
    "maximum context length",  # OpenAI-compatible servers, DeepSeek
    "exceeds the context window",  # OpenAI Responses, as a stream failure
    "input tokens exceed the configured limit",
    "exceeds the maximum number of tokens allowed",  # Gemini
    "exceeded model token limit",  # Moonshot
    "range of input length should be",  # DashScope
    "exceed max message tokens",  # Volcengine Ark
    "context window exceeds limit",  # MiniMax
    "prompt exceeds max length",  # Z.ai's own API
    "prompt 超长",
)


class UnfinishedReplyError(RuntimeError):
    """A reply whose stream ended before the response did, refused as an answer.

    Kept, it would name items the server never stored on every later request
    to that provider, so it is retried instead. Carries no status, so it is
    retryable, and ``mid_stream`` because the provider accepted the request:
    stripping its reasoning repairs nothing.
    """

    mid_stream = True


def iter_exception_chain(exc: BaseException):
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def sdk_status_code(exc: BaseException) -> int | None:
    """The status an SDK set on an exception in the chain, or on its response;
    never one read out of a message."""
    for current in iter_exception_chain(exc):
        status = getattr(current, "status_code", None)
        if isinstance(status, int):
            return status
        response = getattr(current, "response", None)
        status = getattr(response, "status_code", None) if response is not None else None
        if isinstance(status, int):
            return status
    return None


def extract_status_code(exc: BaseException) -> int | None:
    """Best-effort HTTP status extraction from an exception chain.

    The status an SDK set (``sdk_status_code``), else a 4xx/5xx code parsed
    out of the exception messages.
    """
    if (status := sdk_status_code(exc)) is not None:
        return status
    for current in iter_exception_chain(exc):
        # A timeout never carries a provider status, and its message can carry
        # numbers that look like one: ``chunks_received=413`` read as a 413
        # would make a stalled stream look like a payload the provider refused.
        if isinstance(current, TimeoutError):
            continue
        match = _STATUS_CODE_RE.search(str(current))
        if match:
            return int(match.group(1))

    return None


def is_stalled_stream(exc: BaseException) -> bool:
    """Whether a stream went silent past its chunk bound, before or after its
    first chunk.

    Duck-typed on the ``chunks_received`` a chunk-timeout error carries, for the
    same reason as ``is_mid_stream_error``. A stall that has repeated on a fresh
    connection at the same point is the model's output, not the network, and
    another identical request stalls there again. One that never sent a chunk
    counts too: the bound is long enough for a reasoning model's first chunk,
    so each attempt costs the whole of it.
    """
    return any(
        isinstance(current, TimeoutError)
        and isinstance(getattr(current, "chunks_received", None), int)
        for current in iter_exception_chain(exc)
    )


def is_mid_stream_error(exc: BaseException) -> bool:
    """Whether the failure was reported inside an already-established stream.

    A provider that answers HTTP 200 and then reports failure as a stream event
    sets ``mid_stream`` on its exception. Duck-typed rather than keyed to a
    provider's exception class, so this module stays provider-agnostic and the
    alternative, matching error prose, never has to be written.
    """
    return any(
        getattr(current, "mid_stream", False) is True
        for current in iter_exception_chain(exc)
    )


def has_streamed_output(exc: BaseException) -> bool:  # DALTON-HOOK(antigravity-capacity-retry)
    """Whether ``exc`` indicates output had already been emitted to the caller."""
    for current in iter_exception_chain(exc):
        if getattr(current, "mid_stream", False) is True:
            return True
        if getattr(current, "stream_started", False) is True:
            return True
        raw_chunks = getattr(current, "chunks_received", None)
        if isinstance(raw_chunks, int) and not isinstance(raw_chunks, bool) and raw_chunks > 0:
            return True
    return False


_model_call_emitted_output: ContextVar[list[bool] | None] = ContextVar(  # DALTON-HOOK(antigravity-capacity-retry)
    "model_call_emitted_output", default=None
)


@contextmanager
def track_model_call_output(  # DALTON-HOOK(antigravity-capacity-retry)
    *, reuse_existing: bool = False
) -> Iterator[list[bool]]:
    """Scope emitted-output tracking to a single model-node execution."""
    existing = _model_call_emitted_output.get()
    if reuse_existing and existing is not None:
        yield existing
        return
    state = [False]
    token = _model_call_emitted_output.set(state)
    try:
        yield state
    finally:
        _model_call_emitted_output.reset(token)


def mark_model_call_output_emitted() -> None:  # DALTON-HOOK(antigravity-capacity-retry)
    """Record that the active model-node execution has emitted output."""
    state = _model_call_emitted_output.get()
    if state is not None:
        state[0] = True


def model_call_has_emitted_output() -> bool:  # DALTON-HOOK(antigravity-capacity-retry)
    """Whether the active model-node execution has already emitted output."""
    state = _model_call_emitted_output.get()
    return bool(state and state[0])


def refuses_input(exc: BaseException) -> bool:
    """Whether the provider named the request's ``input`` as what it refused.

    OpenAI's Responses API answers 404 for an item the input names that it
    does not hold, a reasoning item it never stored among them. Read from the
    error's ``param``, which the SDK takes from the body, never from prose.
    """
    return any(getattr(current, "param", None) == "input" for current in iter_exception_chain(exc))


def is_programming_error(exc: BaseException) -> bool:
    """Whether a crash in the call path, not the provider or the network, caused it.

    Looked for along the whole chain because the SDKs wrap whatever their
    transport raises in a connection error, which hides the crash one level down.
    """
    return any(
        isinstance(current, _PROGRAMMING_ERRORS)
        for current in iter_exception_chain(exc)
    )


def is_context_overflow(exc: BaseException) -> bool:
    """Whether the provider refused the request as larger than the model takes.

    No retry answers this, and no fallback whose window is no larger: each is
    sent the same history, so only a smaller history does, which is
    compaction's job.

    LangChain's integrations raise ``ContextOverflowError`` for the wordings
    they know, which this trusts first. The rest is matched on the code or the
    wording each provider was seen to send, since there is no common status: a
    model that is not ours to fix still has to be told apart from a bad request.
    An unmatched overflow keeps the old handling, never a worse one.
    """
    from langchain_core.exceptions import ContextOverflowError

    for current in iter_exception_chain(exc):
        if isinstance(current, ContextOverflowError):
            return True
        # The status as the SDK set it, on the error or its response, never
        # parsed from prose: a message can quote "413" for any reason.
        response = getattr(current, "response", None)
        if 413 in (getattr(current, "status_code", None), getattr(response, "status_code", None)):
            return True
        if _OVERFLOW_CODES.intersection(_error_codes(current)):
            return True
        text = str(current).lower()
        if any(phrase in text for phrase in _OVERFLOW_PHRASES):
            return True
    return False


def _error_codes(exc: BaseException) -> set[str]:
    """The codes an SDK error carries: on the exception, or in its JSON body."""
    codes = {getattr(exc, "code", None), getattr(exc, "type", None)}
    body = getattr(exc, "body", None)
    error = body.get("error", body) if isinstance(body, dict) else None
    if isinstance(error, dict):
        codes.update({error.get("code"), error.get("type")})
    return {code for code in codes if isinstance(code, str)}


def is_retryable_error(exc: BaseException, status_code: int | None = None) -> bool:
    """Whether retrying the same model could plausibly succeed.

    Errors with no extractable status (connection resets, timeouts) stay
    retryable, unless a programming error sits in the chain: it fails the same
    way on every attempt. A status the provider reported decides first, so the
    check never overrides a provider's own verdict.
    """
    if status_code is None:
        status_code = extract_status_code(exc)
    # DALTON-HOOK(antigravity-capacity-retry): Antigravity 503 capacity/UNAVAILABLE errors
    # are transient and retryable only before any output has been emitted to the user.
    try:
        from src.dalton.llm.providers.antigravity.client import (
            is_antigravity_capacity_error,
        )

        if is_antigravity_capacity_error(exc):
            return not has_streamed_output(exc)
    except Exception:
        pass
    # DALTON-HOOK(xai-oauth): route Grok billing exhaustion straight to fallback; retry rate_limit only for xAI without overriding non-retryable statuses
    try:
        from src.dalton.llm.providers.xai_grok.client import classify_xai_error

        xai_kind = classify_xai_error(exc, require_xai_origin=True)
        if xai_kind == "billing":
            return False
        if xai_kind == "rate_limit" and status_code not in NON_RETRYABLE_STATUSES:
            return True
    except Exception:
        pass
    if status_code is None:
        return not is_programming_error(exc)
    return status_code not in NON_RETRYABLE_STATUSES


# DALTON-HOOK(quota-exhaustion): fallback TTL (10 minutes) when a subscription
# quota refusal names no parseable reset horizon.
DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS = 600

_RESETS_AT_TEXT_RE = re.compile(
    r"""['"]resets_at['"]\s*:\s*(?:(?P<num>\d+(?:\.\d+)?)|['"](?P<iso>[^'"]+)['"])"""
)
_SUBSCRIPTION_QUOTA_CODES = frozenset({"insufficient_quota"})
_SUBSCRIPTION_QUOTA_PHRASES = (
    "subscription quota",
    "quota exhausted",
    "exceeded your current quota",
    "usage window resets",
    "your usage window",
)


def _extract_resets_at_raw(exc: BaseException) -> Any:
    """Return the first ``resets_at`` value from SDK error body, response, or message."""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        if "resets_at" in body and body["resets_at"] is not None:
            return body["resets_at"]
        err = body.get("error")
        if isinstance(err, dict) and err.get("resets_at") is not None:
            return err.get("resets_at")
    response = getattr(exc, "response", None)
    if response is not None:
        parsed_resp: Any = None
        try:
            json_fn = getattr(response, "json", None)
            if callable(json_fn):
                parsed_resp = json_fn()
        except Exception:
            parsed_resp = None
        if not isinstance(parsed_resp, dict):
            raw_text = getattr(response, "text", None)
            if isinstance(raw_text, str) and "resets_at" in raw_text:
                try:
                    parsed_resp = json.loads(raw_text)
                except Exception:
                    parsed_resp = None
        if isinstance(parsed_resp, dict):
            if parsed_resp.get("resets_at") is not None:
                return parsed_resp.get("resets_at")
            err = parsed_resp.get("error")
            if isinstance(err, dict) and err.get("resets_at") is not None:
                return err.get("resets_at")
    text = str(exc)
    if "resets_at" in text:
        idx = text.find("{")
        if idx != -1:
            candidate = text[idx:]
            for loader in (json.loads, ast.literal_eval):
                try:
                    obj = loader(candidate)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    if obj.get("resets_at") is not None:
                        return obj.get("resets_at")
                    err = obj.get("error")
                    if isinstance(err, dict) and err.get("resets_at") is not None:
                        return err.get("resets_at")
        m = _RESETS_AT_TEXT_RE.search(text)
        if m:
            if m.group("num") is not None:
                return float(m.group("num"))
            if m.group("iso") is not None:
                return m.group("iso")
    return None


def _parse_resets_at_seconds(raw: Any, now_epoch: float) -> float | None:
    """Convert a Unix timestamp or ISO-8601 ``resets_at`` value to remaining seconds."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        epoch = float(raw)
        if not math.isfinite(epoch) or epoch <= 0:
            return None
        if epoch > 1e12:
            epoch /= 1000.0
        return max(0.0, epoch - now_epoch)
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None
        try:
            epoch = float(cleaned)
        except ValueError:
            iso = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
            try:
                dt = datetime.fromisoformat(iso)
            except ValueError:
                return None
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(0.0, dt.timestamp() - now_epoch)
        if not math.isfinite(epoch) or epoch <= 0:
            return None
        if epoch > 1e12:
            epoch /= 1000.0
        return max(0.0, epoch - now_epoch)
    return None


def _is_subscription_quota_429(exc: BaseException) -> bool:
    """True when a 429 error chain identifies a subscription/quota exhaustion."""
    for current in iter_exception_chain(exc):
        if _SUBSCRIPTION_QUOTA_CODES.intersection(_error_codes(current)):
            return True
        parts = [str(current)]
        body = getattr(current, "body", None)
        if isinstance(body, dict):
            parts.append(str(body))
        response = getattr(current, "response", None)
        resp_text = getattr(response, "text", None) if response is not None else None
        if isinstance(resp_text, str):
            parts.append(resp_text)
        lowered = " ".join(parts).lower()
        if any(phrase in lowered for phrase in _SUBSCRIPTION_QUOTA_PHRASES):
            return True
    return False


# DALTON-HOOK(quota-exhaustion): the quota/billing half of error
# classification, shared by the model-resilience middleware with
# ``is_retryable_error``. Kept here so every caller classifies one way.
def quota_exhaustion_seconds(
    exc: BaseException, status_code: int | None = None
) -> float | None:
    """Seconds until the account's quota or balance might refill, for an
    error that is an allowance running out rather than a transient limit;
    ``None`` when the error says nothing of the kind.

    ``math.inf`` means no refill is coming inside any run: a 402 (payment
    required) or a provider's own billing prose. A horizon the error names is
    returned as seconds, for the caller to weigh against what it can wait
    out. Transient 429s and every other error answer ``None`` and keep their
    existing retry handling.
    """
    if status_code is None:
        status_code = extract_status_code(exc)
    if status_code == 402:
        return math.inf
    try:
        from src.dalton.llm.providers.xai_grok.client import classify_xai_error

        if classify_xai_error(exc, require_xai_origin=True) == "billing":
            return math.inf
    except Exception:
        pass
    try:
        # Antigravity's quota 429 names its reset ("Individual quota reached …
        # Resets in 6h49m18s"), so the horizon is read from the refusal itself.
        from src.dalton.llm.providers.antigravity.client import (
            antigravity_quota_reset_seconds,
        )

        horizon = antigravity_quota_reset_seconds(exc)
        if horizon is not None:
            return horizon
    except Exception:
        pass
    if status_code == 429:
        retry_after_s: float | None = None
        resets_at_s: float | None = None
        now_epoch = time.time()
        for current in iter_exception_chain(exc):
            if retry_after_s is None:
                response = getattr(current, "response", None)
                headers = getattr(response, "headers", None)
                raw = headers.get("Retry-After") if hasattr(headers, "get") else None
                if raw is not None:
                    try:
                        parsed_ra = float(raw)
                        if math.isfinite(parsed_ra) and parsed_ra >= 0:
                            retry_after_s = parsed_ra
                    except (TypeError, ValueError):
                        pass
            if resets_at_s is None:
                raw_reset = _extract_resets_at_raw(current)
                parsed_reset = _parse_resets_at_seconds(raw_reset, now_epoch)
                if parsed_reset is not None:
                    resets_at_s = parsed_reset
        if retry_after_s is not None and resets_at_s is not None:
            return max(retry_after_s, resets_at_s)
        if resets_at_s is not None:
            return resets_at_s
        if retry_after_s is not None:
            return retry_after_s
        if _is_subscription_quota_429(exc):
            return float(DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS)
    return None
