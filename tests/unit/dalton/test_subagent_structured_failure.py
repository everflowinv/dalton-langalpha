"""Backend unit tests for structured subagent ``error_frame`` (717b).

Covers:
1. Response-only HTTP 429 (no ``.status_code`` attr and no ``429``/keyword in
   message) and SDK ``status_code=429`` via real ``ModelResilienceMiddleware``,
   ``_SubagentTokenForwarder.forward_error``, and ``_run_background_task``:
   - shared ``stream_errors.classify_stream_exception`` reads ``429`` via ``sdk_status_code``
   - live SSE ``error`` event keeps outer ``agent`` / ``message`` / ``error_type``
     and carries ``error_frame`` under its sub-key
   - payer-specific ``hints`` (own_key / subscription / server_key vs credits)
   - single evaluation per exception (cached on ``exc``, including ``None`` via
     sentinel) and ``try/except`` resilience inside ``build_subagent_error_frame``
   - ``Outcome.as_result()`` omits ``error_frame``
2. ``rate_limit_error`` body + HTML error page summarized once at frame build
   time (including ``attempted_models[].error``), identical across live SSE,
   ledger, replay (``stamp_task_artifact_data``; omitted under ``status_only=True``),
   and ``GET /tasks/{id}/status``; plus per-run replay ``error_frame`` isolation
   across resumed rounds (fail->fail, fail->succeed, no-frame->frame).
3. Subscription ``plan_limit.until`` rules:
   - relative ``resets_in_seconds`` frozen at T0 and unchanged after clock advances on replay
   - synthetic cooldown with no provider reset yields ``plan_limit.until is None``
   - legacy ledger row without ``error_frame`` exposes no ``error_frame``
   - extending internal cooldown ``expires_at`` on the same credential keeps
     display ``plan_limit.until`` fixed at the initial provider reset for both
     subagent ``error_frame`` and main-turn ``error_event_data``, while
     pre-dispatch & benched refusal messages report the extended ``expires_at``.
4. Non-model ``quota exhausted`` errors excluded:
   - real ``spawn_task_writer`` + ``WorkflowDriver.run`` failing on data API ``quota exhausted``
   - ``CompiledSubAgent`` runnable directly raising ``httpx.HTTPStatusError`` 429
   - managed CLI ``ClaudeTurnFailed`` (all kinds, including ``no_result``) and
     ``PlanStopped`` admitted properly.
5. ``transport_lost`` (``Outcome.torn_stream`` & ``TransportLostError``),
   ``credit_stop``, ``SubagentTimeLimitError``, and bare ``Host()``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import create_autospec

import httpx
import openai
import pytest
from langchain.agents.middleware.types import ModelRequest
from langchain_core.runnables import RunnableLambda
from langgraph.prebuilt.tool_node import ToolCallRequest

from harness.agent.host import FailureFrames, Host, host, install_host
from harness.agent.middleware.background_subagent import run_executor
from harness.agent.middleware.background_subagent.dispatch import SubagentDispatcher
from harness.agent.middleware.background_subagent.middleware import (
    BackgroundSubagentMiddleware,
)
from harness.agent.middleware.background_subagent.outcomes import (
    Outcome,
    SubagentTimeLimitError,
    _TRANSPORT_LOST,
)
from harness.agent.middleware.background_subagent.registry import (
    BackgroundTaskRegistry,
    TransportLostError,
)
from harness.agent.middleware.background_subagent.spawn import spawn_task_writer
from harness.agent.middleware.background_subagent.subagent import (
    CompiledSubAgent,
    arun_subagent_streaming,
)
from harness.agent.middleware.background_subagent.token_forwarder import (
    _SubagentTokenForwarder,
)
from harness.agent.middleware.background_subagent.workflow.driver import (
    WorkflowDriver,
    WorkflowRunSpec,
)
from harness.agent.middleware.background_subagent.workflow.engine import WorkflowMeta
from harness.agent.middleware.credit_gate import CreditStopError
from harness.agent.middleware.model_resilience import (
    ModelResilienceMiddleware,
    check_oauth_quota_cooldown,
    format_quota_cooldown_message,
)
from harness.config.agent import AgentConfig, CredentialPayer
from src.dalton.llm import subagent_failure as subagent_failure_mod
from src.dalton.llm.oauth_refresh import OAuthRebuildSpec, tag_oauth_client
from src.dalton.llm.subagent_failure import build_subagent_error_frame
from src.dalton.log_redaction import sanitize_subagent_failure
from src.llms import provider_errors as pe_mod
from src.llms.claude_code import ClaudeTurnFailed, PlanStopped
from src.server.agent_runtime.host import HOST
from src.server.app.threads import tasks as tasks_mod
from src.server.app.threads.tasks import get_subagent_task_status
from src.server.database.runs import subagent_runs as sr_db
from src.server.services.history.task_status import (
    resolve_task_details,
    stamp_replay_task_status,
    stamp_task_artifact_data,
)
from src.server.services.runs import stream_errors
from src.server.services.runs.stream_errors import (
    classify_stream_exception,
    error_event_data,
)
from src.utils.cache.redis_cache import RedisCacheClient
from src.utils.tracking.per_call_token_tracker import PerCallTokenTracker


class _FakeModel:
    def __init__(
        self,
        model: str,
        *,
        billing_type: str | None = None,
        pricing_provider: str | None = None,
    ) -> None:
        self.model = model
        meta: dict[str, Any] = {}
        if billing_type is not None:
            meta["billing_type"] = billing_type
        if pricing_provider is not None:
            meta["pricing_provider"] = pricing_provider
        self.metadata = meta


def _make_model_request(model: Any) -> ModelRequest:
    return ModelRequest(
        model=model,
        messages=[],
        state={"messages": []},
        model_settings={},
    )


class _FakeOAuthQuotaError(RuntimeError):
    """Minimal exception carrying an explicit HTTP status code for vendor quota tests."""

    def __init__(self, message: str, status_code: int = 429) -> None:
        super().__init__(message)
        self.status_code = status_code


def _make_oauth_client(
    model_name: str,
    *,
    provider: str = "antigravity-oauth",
    user_id: str = "u-sub",
    credential_id: str = "cred-sub",
) -> _FakeModel:
    client = _FakeModel(
        model_name, billing_type="oauth", pricing_provider=provider
    )
    tag_oauth_client(
        client,
        OAuthRebuildSpec(
            user_id=user_id,
            model_name=model_name,
            provider=provider,
            token_digest="tok",
            credential_id=credential_id,
        ),
    )
    return client


def _make_resilience_mw(
    primary: _FakeModel,
    fallbacks: list[tuple[str, _FakeModel]] | None = None,
) -> ModelResilienceMiddleware:
    return ModelResilienceMiddleware(
        primary_name=primary.model,
        primary_client=primary,
        fallbacks=list(fallbacks or []),
        max_retries=0,
        initial_delay=0.0,
        max_delay=0.0,
        jitter=False,
    )


def _make_agent_config(
    *, credential_source: str | None, credential_payer: CredentialPayer
) -> Any:
    cfg = create_autospec(AgentConfig, instance=True)
    cfg.credential_source = credential_source
    cfg.credential_payer = credential_payer
    return cfg


def _patch_registry_capture(
    registry: BackgroundTaskRegistry,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []

    async def recording_append(
        tool_call_id: str, event: dict[str, Any], *, terminal: bool = False
    ) -> None:
        async with registry._lock:
            t = registry._tasks.get(tool_call_id)
            if t is None:
                return
            t.captured_event_seq += 1
            t.captured_event_count = t.captured_event_seq
            records.append(
                {
                    "seq": t.captured_event_seq,
                    "event": event.get("event"),
                    "data": dict(event.get("data") or {}),
                    "ts": event.get("ts"),
                    "terminal": terminal,
                }
            )

    async def recording_append_for_task(
        t: Any, event: dict[str, Any], *, terminal: bool = False
    ) -> None:
        async with registry._lock:
            t.captured_event_seq += 1
            t.captured_event_count = t.captured_event_seq
            records.append(
                {
                    "seq": t.captured_event_seq,
                    "event": event.get("event"),
                    "data": dict(event.get("data") or {}),
                    "ts": event.get("ts"),
                    "terminal": terminal,
                }
            )

    registry.append_captured_event = create_autospec(  # type: ignore[method-assign]
        registry.append_captured_event, side_effect=recording_append
    )
    registry.append_event_for_task = create_autospec(  # type: ignore[method-assign]
        registry.append_event_for_task, side_effect=recording_append_for_task
    )
    return records


@pytest.fixture
def _restore_host():
    before = host()
    install_host(HOST)
    try:
        yield
    finally:
        install_host(before)


@pytest.fixture
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(
        "harness.agent.middleware.model_resilience.asyncio.sleep", fast_sleep
    )


# ---------------------------------------------------------------------------
# 1. Response-only 429, payer hints, exc-level caching (incl. None) + resilience,
#    and Outcome.as_result() omits error_frame
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_response_only_429_single_eval_caching_and_exception_safety(
    _restore_host, _no_sleep, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(build_subagent_error_frame, FailureFrames)
    assert host().failure_frames is build_subagent_error_frame

    # 1a. Response-only httpx.HTTPStatusError (no .status_code attr, no "429" or keyword in text)
    req = httpx.Request("POST", "https://api.example.invalid/v1/messages")
    resp = httpx.Response(429, request=req, text="busy")
    response_only_exc = httpx.HTTPStatusError(
        "Temporary upstream rejection", request=req, response=resp
    )
    assert not hasattr(response_only_exc, "status_code")

    # Shared stream_errors.classify_stream_exception extracts 429 via sdk_status_code.
    assert classify_stream_exception(response_only_exc) == {
        "kind": "upstream",
        "status_code": 429,
        "provider_module": "httpx",
    }

    # Throw through real ModelResilienceMiddleware with a BYOK client.
    byok_client = _FakeModel(
        "model-byok", billing_type="byok", pricing_provider="openai"
    )
    mw = _make_resilience_mw(byok_client)

    async def fail_response_only(_req: Any) -> Any:
        raise response_only_exc

    with pytest.raises(httpx.HTTPStatusError) as caught_byok:
        await mw.awrap_model_call(_make_model_request(byok_client), fail_response_only)
    model_exc = caught_byok.value

    # Spy on _compute_subagent_error_frame to verify single computation across SSE + ledger.
    compute_spy = create_autospec(
        subagent_failure_mod._compute_subagent_error_frame,
        wraps=subagent_failure_mod._compute_subagent_error_frame,
    )
    monkeypatch.setattr(
        subagent_failure_mod, "_compute_subagent_error_frame", compute_spy
    )

    settled: list[dict[str, Any]] = []

    async def fake_settle(
        task: Any,
        *,
        ledger_status: str,
        ledger_failure: dict[str, Any] | None,
        registry: Any,
        namespace_owner: Any = None,
    ) -> None:
        settled.append({"status": ledger_status, "failure": ledger_failure})

    monkeypatch.setattr(
        run_executor,
        "_settle_terminal_run",
        create_autospec(run_executor._settle_terminal_run, side_effect=fake_settle),
    )

    registry = BackgroundTaskRegistry()
    task = await registry.register(
        tool_call_id="tc-429",
        description="check rate limit",
        prompt="run",
        subagent_type="research",
    )
    captured = _patch_registry_capture(registry)
    forwarder = _SubagentTokenForwarder(registry, task.tool_call_id, task.agent_id)

    async def subagent_handler(_req: Any) -> Any:
        try:
            raise model_exc
        except Exception as exc:
            await forwarder.forward_error(exc)
            raise

    tool_req = create_autospec(ToolCallRequest, instance=True)
    result = await run_executor._run_background_task(
        task,
        subagent_handler,
        tool_req,
        PerCallTokenTracker(),
        "Subagent",
        registry=registry,
    )

    # Computed ONCE across live SSE + ledger settle (cached on exc).
    assert compute_spy.call_count == 1
    assert compute_spy.call_args.args[0] is model_exc

    # None results are also cached on exc (using sentinel).
    non_model = RuntimeError("plain local failure")
    assert build_subagent_error_frame(non_model) is None
    assert build_subagent_error_frame(non_model) is None
    assert compute_spy.call_count == 2

    # Replacing exc.__model_resilience__ with a new trace object invalidates the cache.
    orig_trace = getattr(model_exc, "__model_resilience__")
    replaced_trace = {**orig_trace, "model": "model-replaced"}
    setattr(model_exc, "__model_resilience__", replaced_trace)
    recomputed = build_subagent_error_frame(model_exc)
    assert recomputed is not None and recomputed["model"] == "model-replaced"
    assert compute_spy.call_count == 3
    # Same replaced trace object hits cache again.
    assert build_subagent_error_frame(model_exc) is recomputed
    assert compute_spy.call_count == 3

    # Outcome.as_result() / writer return payload MUST NOT carry error_frame.
    assert result["success"] is False
    assert result["status"] == "error"
    assert "error_frame" not in result

    # Live SSE error event keeps outer fields intact and puts structured frame under error_frame.
    err_events = [r for r in captured if r["event"] == "error"]
    assert len(err_events) == 1
    sse_data = err_events[0]["data"]
    assert sse_data["agent"] == task.agent_id
    assert sse_data["message"] == str(model_exc)
    assert sse_data["error_type"] == "HTTPStatusError"
    sse_frame = sse_data["error_frame"]

    # Ledger failure carries the exact same error_frame.
    assert len(settled) == 1
    assert settled[0]["status"] == "error"
    ledger_frame = settled[0]["failure"]["error_frame"]
    assert sse_frame == ledger_frame
    assert sse_frame["error_kind"] == "upstream"
    assert sse_frame["status_code"] == 429
    assert sse_frame["reason"] == "rate_limited"
    assert sse_frame["payer"] == "own_key"
    assert "rate_limited" in sse_frame["hints"]

    # 1b. SDK exc.status_code = 429 across payers:
    #     subscription / server_key include "rate_limited"; credits uses platform generic hints.
    oauth_client = _make_oauth_client(
        "gpt-sub", provider="codex-oauth", user_id="u-1", credential_id="c-1"
    )
    mw_oauth = _make_resilience_mw(oauth_client)

    async def fail_sdk_429(_req: Any) -> Any:
        raise openai.RateLimitError(
            "Temporary rejection",
            response=httpx.Response(429, request=req),
            body=None,
        )

    with pytest.raises(openai.RateLimitError) as caught_oauth:
        await mw_oauth.awrap_model_call(_make_model_request(oauth_client), fail_sdk_429)
    assert caught_oauth.value.status_code == 429
    oauth_frame = Outcome.from_exception(caught_oauth.value).error_frame
    assert oauth_frame is not None
    assert oauth_frame["payer"] == "subscription"
    assert oauth_frame["account"] == "ChatGPT"
    assert oauth_frame["status_code"] == 429
    assert oauth_frame["reason"] == "rate_limited"
    assert "rate_limited" in oauth_frame["hints"]

    # server_key (HOST_MODE="oss") vs credits (HOST_MODE="platform") — distinct exceptions.
    platform_client = _FakeModel(
        "model-plat", billing_type="platform", pricing_provider="openai"
    )
    mw_plat = _make_resilience_mw(platform_client)

    monkeypatch.setattr("src.config.settings.HOST_MODE", "oss")
    with pytest.raises(openai.RateLimitError) as caught_oss:
        await mw_plat.awrap_model_call(_make_model_request(platform_client), fail_sdk_429)
    oss_frame = Outcome.from_exception(caught_oss.value).error_frame
    assert oss_frame is not None
    assert oss_frame["payer"] == "server_key"
    assert "rate_limited" in oss_frame["hints"]

    monkeypatch.setattr("src.config.settings.HOST_MODE", "platform")
    with pytest.raises(openai.RateLimitError) as caught_credits:
        await mw_plat.awrap_model_call(_make_model_request(platform_client), fail_sdk_429)
    credits_frame = Outcome.from_exception(caught_credits.value).error_frame
    assert credits_frame is not None
    assert credits_frame["payer"] == "credits"
    assert "rate_limited" not in credits_frame["hints"]
    assert credits_frame["hints"] == ["try_another_model", "retry_later", "new_thread"]

    # 1c. Frame builder failure is caught & returns None so ledger settlement never breaks.
    monkeypatch.setattr(
        stream_errors,
        "error_event_data",
        create_autospec(
            stream_errors.error_event_data,
            side_effect=RuntimeError("unexpected builder failure"),
        ),
    )
    with pytest.raises(openai.RateLimitError) as caught_broken:
        await mw_plat.awrap_model_call(_make_model_request(platform_client), fail_sdk_429)
    safe_outcome = Outcome.from_exception(caught_broken.value)
    assert safe_outcome.status == "error"
    assert safe_outcome.error_frame is None


# ---------------------------------------------------------------------------
# 2. rate_limit_error + single HTML summarization + per-run replay & /status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_html_error_summarized_once_and_per_run_replay_and_status(
    _restore_host, _no_sleep, monkeypatch: pytest.MonkeyPatch
) -> None:
    req = httpx.Request("POST", "https://api.example.invalid/v1/chat/completions")

    # 2a. Structured vendor rate_limit_error body
    rl_body = {
        "error": {"type": "rate_limit_error", "message": "Requests per minute exceeded"}
    }
    rl_exc = openai.RateLimitError(
        "Error code: 429 - rate_limit_error",
        response=httpx.Response(429, request=req, json=rl_body),
        body=rl_body,
    )
    primary = _FakeModel(
        "model-primary", billing_type="byok", pricing_provider="anthropic"
    )
    mw_rl = _make_resilience_mw(primary)

    async def fail_rl(_req: Any) -> Any:
        raise rl_exc

    with pytest.raises(openai.RateLimitError) as caught_rl:
        await mw_rl.awrap_model_call(_make_model_request(primary), fail_rl)
    rl_outcome = Outcome.from_exception(caught_rl.value)
    assert rl_outcome.error_frame is not None
    assert rl_outcome.error_frame["reason"] == "rate_limited"
    assert rl_outcome.error_frame["status_code"] == 429
    assert "error_frame" not in rl_outcome.as_result()

    # 2b. Full HTML error page on primary + fallback candidate
    primary_html = (
        "Error code: 502 - <!DOCTYPE html><html><body>502 Bad Gateway</body></html>"
    )
    fallback_html = (
        "Error code: 503 - <!DOCTYPE html><html><body>503 Service Unavailable</body></html>"
    )
    primary_exc = openai.InternalServerError(
        primary_html,
        response=httpx.Response(502, request=req, text=primary_html),
        body=None,
    )
    fallback_exc = openai.InternalServerError(
        fallback_html,
        response=httpx.Response(503, request=req, text=fallback_html),
        body=None,
    )
    fallback_client = _FakeModel(
        "model-fallback", billing_type="byok", pricing_provider="openai"
    )
    mw_html = _make_resilience_mw(primary, [("model-fallback", fallback_client)])

    async def fail_html(call_req: Any) -> Any:
        if call_req.model is primary:
            raise primary_exc
        raise fallback_exc

    with pytest.raises(openai.InternalServerError) as caught_html:
        await mw_html.awrap_model_call(_make_model_request(primary), fail_html)
    html_exc = caught_html.value

    registry = BackgroundTaskRegistry()
    task = await registry.register(
        tool_call_id="tc-html",
        description="html failure",
        prompt="run",
        subagent_type="research",
    )
    captured = _patch_registry_capture(registry)
    forwarder = _SubagentTokenForwarder(registry, task.tool_call_id, task.agent_id)
    await forwarder.forward_error(html_exc)

    sse_frame = captured[0]["data"]["error_frame"]
    outcome = Outcome.from_exception(html_exc)
    persisted_failure = sanitize_subagent_failure(outcome.as_failure())
    assert persisted_failure is not None
    ledger_frame = persisted_failure["error_frame"]

    assert "<!DOCTYPE html>" not in sse_frame["error"]
    assert "</html>" not in sse_frame["error"]
    assert "Upstream returned an HTML error page (HTTP 502)" in sse_frame["error"]
    assert len(sse_frame["attempted_models"]) == 2
    assert (
        "Upstream returned an HTML error page (HTTP 502)"
        in sse_frame["attempted_models"][0]["error"]
    )
    assert (
        "Upstream returned an HTML error page (HTTP 503)"
        in sse_frame["attempted_models"][1]["error"]
    )
    assert sse_frame == ledger_frame

    # 2c. Per-run replay isolation + /status reads latest run:
    #     Case 1: Round 1 (run-1) failed with rl_frame, Round 2 (run-2, latest) failed with html_frame.
    t_start = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
    t_end = datetime(2026, 12, 19, 10, 1, tzinfo=timezone.utc)
    latest_fail_rows = {
        task.task_id: {
            "status": "error",
            "error": persisted_failure["error"],
            "error_type": persisted_failure["error_type"],
            "error_frame": ledger_frame,
            "latest_run_id": "run-html-2",
            "started_at": t_start,
            "finalized_at": t_end,
            "last_activity_at": t_end,
            "model": None,
        }
    }
    displaced_rows = {
        "run-rl-1": {
            "task_id": task.task_id,
            "started_at": t_start,
            "finalized_at": t_end,
            "model": None,
            "error_frame": rl_outcome.error_frame,
        },
        "run-plain-0": {
            "task_id": task.task_id,
            "started_at": t_start,
            "finalized_at": t_end,
            "model": None,
            "error_frame": None,
        },
    }
    latest_stub = create_autospec(
        sr_db.get_latest_run_details, return_value=latest_fail_rows
    )
    monkeypatch.setattr(sr_db, "get_latest_run_details", latest_stub)
    monkeypatch.setattr(
        sr_db,
        "get_task_run_telemetry",
        create_autospec(sr_db.get_task_run_telemetry, return_value=displaced_rows),
    )

    details = await resolve_task_details(
        "thread-html",
        [task.task_id],
        run_ids=["run-plain-0", "run-rl-1", "run-html-2"],
    )
    art_r0 = {
        "artifact_type": "task",
        "artifact_id": task.agent_id,
        "payload": {"task_id": task.task_id, "task_run_id": "run-plain-0", "action": "init"},
    }
    art_r1 = {
        "artifact_type": "task",
        "artifact_id": task.agent_id,
        "payload": {"task_id": task.task_id, "task_run_id": "run-rl-1", "action": "resume"},
    }
    art_r2 = {
        "artifact_type": "task",
        "artifact_id": task.agent_id,
        "payload": {"task_id": task.task_id, "task_run_id": "run-html-2", "action": "resume"},
    }
    stamped_r0 = stamp_task_artifact_data(art_r0, details, status_only=False)
    stamped_r1 = stamp_task_artifact_data(art_r1, details, status_only=False)
    stamped_r2 = stamp_task_artifact_data(art_r2, details, status_only=False)
    assert "error_frame" not in stamped_r0["payload"]
    assert stamped_r1["payload"]["error_frame"] == rl_outcome.error_frame
    assert stamped_r2["payload"]["error_frame"] == sse_frame

    # Public share (status_only=True) MUST omit error_frame for every round.
    public_r1 = stamp_task_artifact_data(art_r1, details, status_only=True)
    public_r2 = stamp_task_artifact_data(art_r2, details, status_only=True)
    assert "error_frame" not in public_r1["payload"]
    assert "error_frame" not in public_r2["payload"]
    assert "error" not in public_r2["payload"]
    assert "error_type" not in public_r2["payload"]

    # /tasks/{id}/status returns the latest run's error_frame (run-html-2).
    monkeypatch.setattr(
        "src.dalton.settings.is_dalton_supabase_auth_enabled", lambda: False
    )
    monkeypatch.setattr(
        tasks_mod,
        "thread_access",
        create_autospec(tasks_mod.thread_access, return_value=None),
    )
    status_resp = await get_subagent_task_status(
        thread_id="thread-html", task_id=task.task_id, x_user_id="user-1"
    )
    assert status_resp["error_frame"] == sse_frame

    # Case 2: Round 1 (run-rl-1) failed with rl_frame, then Round 2 (run-ok-2, latest) SUCCEEDED.
    latest_ok_rows = {
        task.task_id: {
            "status": "completed",
            "error": None,
            "error_type": None,
            "error_frame": None,
            "latest_run_id": "run-ok-2",
            "started_at": t_start,
            "finalized_at": t_end,
            "last_activity_at": t_end,
            "model": None,
        }
    }
    latest_stub.return_value = latest_ok_rows
    details_ok = await resolve_task_details(
        "thread-html", [task.task_id], run_ids=["run-rl-1", "run-ok-2"]
    )
    art_ok = {
        "artifact_type": "task",
        "artifact_id": task.agent_id,
        "payload": {"task_id": task.task_id, "task_run_id": "run-ok-2", "action": "resume"},
    }
    # Round 1 replay STILL shows Round 1's own error_frame; Round 2 & /status have none.
    assert stamp_task_artifact_data(art_r1, details_ok)["payload"]["error_frame"] == rl_outcome.error_frame
    assert "error_frame" not in stamp_task_artifact_data(art_ok, details_ok)["payload"]
    status_ok = await get_subagent_task_status(
        thread_id="thread-html", task_id=task.task_id, x_user_id="user-1"
    )
    assert "error_frame" not in status_ok


# ---------------------------------------------------------------------------
# 3. Subscription plan_limit.until: frozen T0, synthetic None, extension invariant,
#    and pre-dispatch/benched refusal copy uses real expires_at
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subscription_reset_time_frozen_synthetic_none_and_extension_invariant(
    _restore_host, _no_sleep, monkeypatch: pytest.MonkeyPatch
) -> None:
    t0_dt = datetime(2026, 11, 21, 5, 0, 0, tzinfo=timezone.utc)
    clock = {"dt": t0_dt, "mono": 10_000.0}

    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["dt"] if tz is not None else clock["dt"].replace(tzinfo=None)

    monkeypatch.setattr(pe_mod, "datetime", _FrozenDateTime)
    monkeypatch.setattr(
        "harness.agent.middleware.model_resilience.time.time",
        lambda: clock["dt"].timestamp(),
    )
    monkeypatch.setattr(
        "harness.agent.middleware.model_resilience.time.monotonic",
        lambda: clock["mono"],
    )
    monkeypatch.setattr(
        "src.dalton.credentials.get_team_credential_owner_id", lambda: None
    )

    store: dict[str, dict[str, Any]] = {}
    cache = create_autospec(RedisCacheClient, instance=True)

    async def fake_get(key: str) -> Any:
        val = store.get(key)
        return dict(val) if isinstance(val, dict) else val

    async def fake_set(
        key: str, value: dict[str, Any], ttl: int | None = None
    ) -> bool:
        store[key] = dict(value)
        return True

    cache.get.side_effect = fake_get
    cache.set.side_effect = fake_set
    monkeypatch.setattr("src.utils.cache.redis_cache.get_cache_client", lambda: cache)

    # 3a. Codex relative resets_in_seconds frozen at T0, unchanged after clock advances on replay.
    codex_client = _make_oauth_client(
        "codex-sub-model",
        provider="codex-oauth",
        user_id="u-t0",
        credential_id="cred-t0",
    )
    codex_body = {
        "error": {
            "type": "usage_limit_reached",
            "message": "The usage limit has been reached",
            "plan_type": "plus",
            "limit_window_minutes": 300,
            "resets_in_seconds": 2625,
        }
    }
    req_codex = httpx.Request("POST", "https://chatgpt.com/backend-api/codex/responses")
    codex_exc = openai.RateLimitError(
        "Error code: 429",
        response=httpx.Response(429, request=req_codex, json=codex_body),
        body=codex_body,
    )
    mw_codex = _make_resilience_mw(codex_client)

    async def fail_codex(_req: Any) -> Any:
        raise codex_exc

    with pytest.raises(openai.RateLimitError) as caught_codex:
        await mw_codex.awrap_model_call(_make_model_request(codex_client), fail_codex)

    expected_t0_until = (t0_dt + timedelta(seconds=2625)).isoformat()
    codex_outcome = Outcome.from_exception(caught_codex.value)
    assert codex_outcome.error_frame is not None
    assert codex_outcome.error_frame["plan_limit"] == {
        "plan": "ChatGPT Plus",
        "window": "five_hour",
        "until": expected_t0_until,
    }

    # Advance clock by +10 minutes and replay via stamp_replay_task_status -> until stays fixed at T0 + 2625s.
    clock["dt"] = t0_dt + timedelta(minutes=10)
    clock["mono"] += 600.0

    ledger_rows = {
        "t-codex": {
            "status": "error",
            "error": codex_outcome.error,
            "error_type": codex_outcome.error_type,
            "error_frame": codex_outcome.error_frame,
            "latest_run_id": "run-codex-1",
            "started_at": t0_dt,
            "finalized_at": t0_dt,
            "last_activity_at": t0_dt,
            "model": None,
        },
        "t-legacy": {
            "status": "error",
            "error": "legacy plain text error",
            "error_type": "RuntimeError",
            "error_frame": None,
            "latest_run_id": "run-legacy-1",
            "started_at": t0_dt,
            "finalized_at": t0_dt,
            "last_activity_at": t0_dt,
            "model": None,
        },
    }
    monkeypatch.setattr(
        sr_db,
        "get_latest_run_details",
        create_autospec(sr_db.get_latest_run_details, return_value=ledger_rows),
    )
    items = [
        {
            "event": "artifact",
            "data": {
                "artifact_type": "task",
                "artifact_id": "task:t-codex",
                "payload": {"task_id": "t-codex", "action": "init"},
            },
        },
        {
            "event": "artifact",
            "data": {
                "artifact_type": "task",
                "artifact_id": "task:t-legacy",
                "payload": {"task_id": "t-legacy", "action": "init"},
            },
        },
    ]
    await stamp_replay_task_status("thread-replay", items)
    assert (
        items[0]["data"]["payload"]["error_frame"]["plan_limit"]["until"]
        == expected_t0_until
    )
    assert "error_frame" not in items[1]["data"]["payload"]

    # 3b. Synthetic default cooldown (no provider reset time) -> plan_limit.until is None
    #     while internal cooldown still skips subsequent calls.
    store.clear()
    clock["dt"] = t0_dt
    clock["mono"] = 20_000.0
    ag_syn = _make_oauth_client(
        "gemini-4-neon-high-oauth",
        provider="antigravity-oauth",
        user_id="u-syn",
        credential_id="cred-syn",
    )
    mw_syn = _make_resilience_mw(ag_syn)

    async def fail_synthetic(_req: Any) -> Any:
        raise _FakeOAuthQuotaError("Individual quota reached.", 429)

    with pytest.raises(_FakeOAuthQuotaError) as caught_syn_1:
        await mw_syn.awrap_model_call(_make_model_request(ag_syn), fail_synthetic)
    syn_frame_1 = Outcome.from_exception(caught_syn_1.value).error_frame
    assert syn_frame_1 is not None
    assert syn_frame_1["reason"] == "plan_limit"
    assert syn_frame_1["plan_limit"]["until"] is None

    async def must_not_dial(_req: Any) -> Any:
        raise AssertionError("Should skip upstream while internal cooldown is active")

    with pytest.raises(Exception) as caught_syn_2:
        await mw_syn.awrap_model_call(_make_model_request(ag_syn), must_not_dial)
    syn_frame_2 = Outcome.from_exception(caught_syn_2.value).error_frame
    assert syn_frame_2 is not None
    assert syn_frame_2["reason"] == "plan_limit"
    assert syn_frame_2["plan_limit"]["until"] is None

    # 3c. Same credential cooldown extension: 10m plan_limit then 2h rate_limited.
    #     - Internal cooldown lasts 2h; pre-dispatch & benched refusal text shows +2h (expires_at).
    #     - Display plan_limit.until stays fixed at +10m for both subagent and main-turn frames.
    store.clear()
    clock["dt"] = t0_dt
    clock["mono"] = 30_000.0
    ag_high = _make_oauth_client(
        "gemini-4-neon-high-oauth",
        provider="antigravity-oauth",
        user_id="u-ext",
        credential_id="cred-ext",
    )
    ag_med = _make_oauth_client(
        "gemini-4-neon-medium-oauth",
        provider="antigravity-oauth",
        user_id="u-ext",
        credential_id="cred-ext",
    )
    mw_ext = _make_resilience_mw(ag_high)
    plan_10m_exc = _FakeOAuthQuotaError(
        "Individual quota reached. Resets in 10m0s.", 429
    )
    req_ext = httpx.Request("POST", "https://example.invalid/v1/models")
    rl_2h_exc = openai.RateLimitError(
        "Error code: 429 - rate limit exceeded",
        response=httpx.Response(429, request=req_ext, headers={"Retry-After": "7200"}),
        body={"error": {"code": "rate_limit_exceeded", "message": "rate limit exceeded"}},
    )

    await mw_ext._aremember_quota_exhausted(
        "gemini-4-neon-high-oauth",
        600.0,
        plan_10m_exc,
        ag_high,
        now_epoch=t0_dt.timestamp(),
    )
    await mw_ext._aremember_quota_exhausted(
        "gemini-4-neon-medium-oauth",
        7200.0,
        rl_2h_exc,
        ag_med,
        now_epoch=t0_dt.timestamp(),
    )

    exp_10m = t0_dt + timedelta(minutes=10)
    exp_2h = t0_dt + timedelta(hours=2)
    exp_2h_hkt = (
        exp_2h.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M") + " HKT"
    )
    ext_key = "dalton:quota_exhausted:u-ext:antigravity-oauth:vendor:google:cred-ext"
    assert store[ext_key]["expires_at"] == pytest.approx(exp_2h.timestamp())
    assert store[ext_key]["refusal"]["until"] == exp_10m.isoformat()

    # Pre-dispatch refusal copy shows the real extended cooldown expiry (+2h).
    pre_msg = await check_oauth_quota_cooldown(ag_high)
    assert pre_msg is not None
    assert exp_2h_hkt in pre_msg

    # Move clock past 10m (to +20m, well inside 2h internal cooldown).
    clock["dt"] = t0_dt + timedelta(minutes=20)
    clock["mono"] += 1200.0

    # Local benched call: skipped internally; refusal text shows +2h, card plan_limit.until stays +10m.
    with pytest.raises(Exception) as benched_local:
        await mw_ext.awrap_model_call(_make_model_request(ag_high), must_not_dial)
    assert str(benched_local.value) == format_quota_cooldown_message(
        "gemini-4-neon-high-oauth", exp_2h.timestamp()
    )
    sub_local_frame = Outcome.from_exception(benched_local.value).error_frame
    assert sub_local_frame is not None
    assert sub_local_frame["plan_limit"]["until"] == exp_10m.isoformat()

    main_cfg = _make_agent_config(
        credential_source="oauth",
        credential_payer=CredentialPayer("subscription", "Google Antigravity"),
    )
    main_local_frame = error_event_data(
        "thread-ext", str(benched_local.value), exc=benched_local.value, config=main_cfg
    )
    assert main_local_frame["plan_limit"]["until"] == exp_10m.isoformat()

    # Fresh worker reading Redis cooldown: also skipped internally; refusal text shows +2h,
    # while plan_limit.until stays +10m.
    mw_ext_remote = _make_resilience_mw(ag_high)
    with pytest.raises(Exception) as benched_remote:
        await mw_ext_remote.awrap_model_call(_make_model_request(ag_high), must_not_dial)
    assert str(benched_remote.value) == format_quota_cooldown_message(
        "gemini-4-neon-high-oauth", exp_2h.timestamp()
    )
    sub_remote_frame = Outcome.from_exception(benched_remote.value).error_frame
    assert sub_remote_frame is not None
    assert sub_remote_frame["plan_limit"]["until"] == exp_10m.isoformat()
    main_remote_frame = error_event_data(
        "thread-ext",
        str(benched_remote.value),
        exc=benched_remote.value,
        config=main_cfg,
    )
    assert main_remote_frame["plan_limit"]["until"] == exp_10m.isoformat()


# ---------------------------------------------------------------------------
# 4. Data API "quota exhausted" NOT misclassified:
#    - real spawn_task_writer + WorkflowDriver.run
#    - CompiledSubAgent runnable directly raising httpx.HTTPStatusError 429
#    - ClaudeTurnFailed (all kinds incl. no_result) & PlanStopped admitted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_workflow_data_api_quota_exhausted_produces_no_error_frame(
    _restore_host, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = BackgroundTaskRegistry()
    run_task = await registry.register(
        tool_call_id="tc-wf-quota",
        description="data pipeline workflow",
        prompt="fetch data",
        subagent_type="workflow",
    )
    captured = _patch_registry_capture(registry)

    settled: list[dict[str, Any]] = []

    async def fake_settle(
        task: Any,
        *,
        ledger_status: str,
        ledger_failure: dict[str, Any] | None,
        registry: Any,
        namespace_owner: Any = None,
    ) -> None:
        settled.append({"status": ledger_status, "failure": ledger_failure})

    monkeypatch.setattr(
        run_executor,
        "_settle_terminal_run",
        create_autospec(run_executor._settle_terminal_run, side_effect=fake_settle),
    )

    class _MinimalBackend:
        def __init__(self) -> None:
            self.writes: dict[str, str] = {}

        async def awrite_text(self, path: str, content: str) -> bool:
            self.writes[path] = content
            return True

    dispatcher = create_autospec(SubagentDispatcher, instance=True)
    dispatcher.registry = registry

    mw = create_autospec(BackgroundSubagentMiddleware, instance=True)
    mw.registry = registry
    mw.namespace_owner = None
    mw.checkpointer = None
    mw._append_run_opener.return_value = None
    mw._finalize_cancelled_before_spawn.return_value = None

    script = (
        "export const meta = { name: 'data-quota-test', description: 'test' };\n"
        "throw new Error('Market data API 429: quota exhausted for vendor feed');\n"
    )
    spec = WorkflowRunSpec(
        run_task=run_task,
        registry=registry,
        dispatcher=dispatcher,
        backend=_MinimalBackend(),
        checkpointer=None,
        thread_id="thread-wf-1",
        short_thread_id="short-wf1",
        script=script,
        meta=WorkflowMeta(name="data-quota-test", description="test"),
    )
    driver = WorkflowDriver(spec)

    await spawn_task_writer(
        mw,
        run_task,
        driver.run,
        prompt="run workflow",
        label="Workflow run",
        name="workflow_run_quota_test",
        action="init",
    )
    assert run_task.asyncio_task is not None
    writer_result = await asyncio.wait_for(run_task.asyncio_task, timeout=15.0)

    completed_events = [
        r["data"] for r in captured if r["data"].get("phase") == "run_completed"
    ]
    assert len(completed_events) == 1
    completed_payload = completed_events[0]
    assert completed_payload["status"] == "failed"
    assert "quota exhausted" in (completed_payload.get("error") or "")

    assert len(settled) == 1
    assert settled[0]["status"] == "error"
    ledger_failure = settled[0]["failure"]
    assert "quota exhausted" in ledger_failure["error"]
    assert "error_frame" not in ledger_failure
    assert writer_result["success"] is False
    assert "error_frame" not in writer_result


@pytest.mark.asyncio
async def test_compiled_subagent_direct_httpx_429_is_excluded_while_claude_cli_is_admitted(
    _restore_host, monkeypatch: pytest.MonkeyPatch
) -> None:
    req = httpx.Request("GET", "https://data.vendor.invalid/v1/series")
    data_api_429 = httpx.HTTPStatusError(
        "429 Too Many Requests: quota exhausted",
        request=req,
        response=httpx.Response(429, request=req, text="quota exhausted"),
    )

    async def failing_compiled_fn(_state: dict[str, Any]) -> dict[str, Any]:
        raise data_api_429

    compiled_spec: CompiledSubAgent = {
        "name": "data-fetcher",
        "description": "Compiled data fetcher",
        "runnable": RunnableLambda(failing_compiled_fn),
    }

    registry = BackgroundTaskRegistry()
    task = await registry.register(
        tool_call_id="tc-compiled-429",
        description="compiled subagent",
        prompt="fetch",
        subagent_type="data-fetcher",
    )
    captured = _patch_registry_capture(registry)

    settled: list[dict[str, Any]] = []

    async def fake_settle(
        t: Any,
        *,
        ledger_status: str,
        ledger_failure: dict[str, Any] | None,
        registry: Any,
        namespace_owner: Any = None,
    ) -> None:
        settled.append({"status": ledger_status, "failure": ledger_failure})

    monkeypatch.setattr(
        run_executor,
        "_settle_terminal_run",
        create_autospec(run_executor._settle_terminal_run, side_effect=fake_settle),
    )

    async def compiled_handler(_req: Any) -> Any:
        return await arun_subagent_streaming(
            compiled_spec["runnable"],
            {"messages": []},
            {"configurable": {"thread_id": "thread-compiled"}},
            registry=registry,
            tool_call_id=task.tool_call_id,
        )

    tool_req = create_autospec(ToolCallRequest, instance=True)
    result = await run_executor._run_background_task(
        task,
        compiled_handler,
        tool_req,
        PerCallTokenTracker(),
        "Subagent",
        registry=registry,
    )

    assert result["success"] is False
    err_events = [r for r in captured if r["event"] == "error"]
    assert len(err_events) == 1
    assert "error_frame" not in err_events[0]["data"]
    assert len(settled) == 1
    assert "error_frame" not in settled[0]["failure"]

    # Managed CLI refusals (all ClaudeTurnFailed kinds + PlanStopped) ARE admitted.
    cli_exhausted = ClaudeTurnFailed("plan_exhausted", "Your Claude plan is exhausted.")
    cli_outcome = Outcome.from_exception(cli_exhausted)
    assert cli_outcome.error_frame is not None
    assert cli_outcome.error_frame["error_kind"] == "upstream"
    assert cli_outcome.error_frame["status_code"] == 429
    assert cli_outcome.error_frame["payer"] == "subscription"
    assert cli_outcome.error_frame["account"] == "Claude"
    assert cli_outcome.error_frame["reason"] == "plan_limit"

    cli_no_result = ClaudeTurnFailed("no_result", "Claude exited with no result.")
    no_result_outcome = Outcome.from_exception(cli_no_result)
    assert no_result_outcome.error_frame is not None
    assert "thread_id" not in no_result_outcome.error_frame

    reset_at = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)
    plan_stopped = PlanStopped(window="five_hour", until=reset_at)
    stopped_outcome = Outcome.from_exception(plan_stopped)
    assert stopped_outcome.error_frame is not None
    assert stopped_outcome.error_frame["type"] == "claude_code_off"
    assert stopped_outcome.error_frame["reason"] == "plan_stopped"
    assert stopped_outcome.error_frame["until"] == reset_at.isoformat()


# ---------------------------------------------------------------------------
# 5. transport_lost, credit_stop, SubagentTimeLimitError, and bare Host()
# ---------------------------------------------------------------------------


def test_transport_lost_credit_stop_time_limit_and_bare_host(_restore_host) -> None:
    recovery = (
        "Last output: vendor returned quota exhausted 429; "
        "transcript: /tmp/transcript.md"
    )
    torn = Outcome.torn_stream(recovery)
    assert torn.error_type == _TRANSPORT_LOST
    assert torn.error_frame is None
    assert "quota exhausted 429" in torn.error
    assert "/tmp/transcript.md" in torn.error
    assert "error_frame" not in torn.as_failure()
    assert "error_frame" not in torn.as_result()

    lost_exc = TransportLostError("stream tore after quota exhausted 429")
    lost_outcome = Outcome.from_exception(lost_exc)
    assert lost_outcome.error_type == _TRANSPORT_LOST
    assert lost_outcome.error_frame is None
    assert "quota exhausted 429" in lost_outcome.error

    credit_outcome = Outcome.from_exception(CreditStopError("quota exhausted 429"))
    assert credit_outcome.status == "cancelled"
    assert credit_outcome.error_frame is None

    timeout_outcome = Outcome.from_exception(SubagentTimeLimitError("429 timeout"))
    assert timeout_outcome.local_status == "timeout"
    assert timeout_outcome.error_frame is None

    # Bare Host() with failure_frames=None never constructs error_frame.
    install_host(Host())
    cli_exc = ClaudeTurnFailed("plan_exhausted", "plan exhausted")
    bare_outcome = Outcome.from_exception(cli_exc)
    assert bare_outcome.error_frame is None
