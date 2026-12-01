"""Unit tests for unattended-turn cash model fallback (lane 148).

Covers:
- Default switch off (Everflow & Core) and default daily caps ($2 personal / $10 company).
- Pre-dispatch & auth-failure trigger when all $0 subscriptions are unavailable.
- Over-cap refusal (429 dalton_daily_budget) without switching to deepseek-flash.
- Missing DeepSeek credentials skipped before calling LocalBudgetPort.acquire.
- Channel human chats excluded from cash fallback.
- CreditGateMiddleware raises CreditStopError (not HITL interrupt) on unattended fallback renewal cap.
- Subagent cash fallback and aligned QUOTA_FALLBACK_REASONS.
- Daily primary-admin DM notice dedup via dalton_channel_deliveries.delivery_key & capability gate.
- Execution result summary first line with model display name and get_run_charge_usd cost.
- Chief of Staff tool (dalton_system_jobs) read/write of cash fallback caps without confirmation card.
- Channel gateway finishing sweep SQL 2-minute window filter.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec, patch

import httpx
import pytest
from fastapi import HTTPException

from src.dalton.budget.port import LocalBudgetPort
from src.dalton.budget.service import default_unattended_cash_daily_cap_usd
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.llm.subagent_quota_fallback import (
    QUOTA_FALLBACK_REASONS,
    resolve_subscription_pool_fallback,
)
from src.dalton.llm.unattended_cash_fallback import (
    UNATTENDED_CASH_FALLBACK_MODEL,
    build_daily_admin_notice_delivery_key,
    build_unattended_cash_fallback_record,
    format_cash_fallback_summary_line,
    format_daily_admin_cash_fallback_notice,
    maybe_send_daily_admin_cash_fallback_notice,
    reserve_unattended_cash_fallback,
)
from src.dalton.llm.unattended_fallback import (
    QUOTA_OR_AUTH_REASONS,
    SubscriptionAvailability,
)
from src.dalton.services.automation_subscription_fallback import (
    apply_execution_fallback_notice,
    resolve_automation_turn_llm_config,
)
from src.dalton.settings import (
    get_dalton_config,
    is_unattended_cash_fallback_enabled,
)
from src.ptc_agent.agent.middleware.credit_gate import (
    CreditGateMiddleware,
    CreditGateState,
    CreditLease,
    CreditStopError,
    LeaseVerdict,
    current_credit_gate,
)
from src.ptc_agent.config.agent import TaskModel


def _make_fake_config(model_name: str):
    return SimpleNamespace(
        llm=SimpleNamespace(name=model_name, fallback=[]),
        llm_client=SimpleNamespace(metadata={"manifest_model": model_name}),
    )


def _make_db_conn_ctx(fetch_results: list[object]):
    """Build an async DB connection context manager with autospecced cursor."""
    idx = {"i": 0}

    class _FakeCursor:
        executed: list[tuple[str, object]] = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def execute(self, sql, params=None):
            self.executed.append((str(sql), params))

        async def fetchone(self):
            i = idx["i"]
            idx["i"] += 1
            return fetch_results[i] if i < len(fetch_results) else None

        async def fetchall(self):
            i = idx["i"]
            idx["i"] += 1
            return fetch_results[i] if i < len(fetch_results) else []

    cursor = _FakeCursor()
    cursor.executed = []

    class _FakeConn:
        def cursor(self, row_factory=None):
            return cursor

        @asynccontextmanager
        async def transaction(self):
            yield self

    @asynccontextmanager
    async def _ctx():
        yield _FakeConn()

    return _ctx, cursor


def test_switch_defaults_and_config_caps(monkeypatch: pytest.MonkeyPatch):
    """Switch defaults to False and daily caps default to $2 personal / $10 company in Everflow & Core."""
    for profile in ("everflow", "core"):
        with monkeypatch.context() as mp:
            mp.setenv("DALTON_PROFILE", profile)
            mp.delenv("APP_ENV", raising=False)
            mp.delenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", raising=False)
            get_dalton_config.cache_clear()

            assert is_unattended_cash_fallback_enabled() is False
            assert default_unattended_cash_daily_cap_usd("user-1") == Decimal("2.0")
            assert default_unattended_cash_daily_cap_usd(COMPANY_SYSTEM_USER_ID) == Decimal("10.0")
    get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_cash_fallback_triggers_when_all_subscriptions_unavailable(
    monkeypatch: pytest.MonkeyPatch,
):
    """When switch is ON and all $0 subscriptions are cooled down, unattended turn reserves and switches to deepseek-flash."""
    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "1")
    monkeypatch.setenv("DALTON_UNATTENDED_QUOTA_FALLBACK_ENABLED", "1")
    get_dalton_config.cache_clear()

    port = create_autospec(LocalBudgetPort, instance=True)
    granted_verdict = LeaseVerdict(
        granted=True, ceiling_credits=1000.0, ttl_seconds=300.0, generation=2
    )
    port.acquire = AsyncMock(return_value=granted_verdict)
    port.release = AsyncMock(return_value=None)

    resolved_models: list[str | None] = []

    async def _fake_resolve_llm_config(base_config, user_id, model_name, *args, **kwargs):
        resolved_models.append(model_name)
        return _make_fake_config(model_name or "claude-opus-5-5-oauth")

    cooled = SubscriptionAvailability(
        available=False,
        kind="quota_cooldown",
        refusal_code="quota_exceeded",
        provider="claude-oauth",
        model_name="claude-opus-5-5-oauth",
    )

    with (
        patch("src.dalton.budget.port.LOCAL_PORT", port),
        patch("src.dalton.llm.unattended_cash_fallback.LOCAL_PORT", port),
        patch(
            "src.dalton.llm.unattended_cash_fallback.has_deepseek_cash_credentials",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "src.server.services.account.require_policy",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.server.services.llm.user_models.get_model_preference",
            new=AsyncMock(return_value={"preferred_model": "claude-opus-5-5-oauth"}),
        ),
        patch(
            "src.dalton.llm.unattended_fallback.inspect_subscription_availability",
            new=AsyncMock(return_value=cooled),
        ),
        patch(
            "src.dalton.llm.unattended_fallback.resolve_unattended_fallback_chain",
            return_value=[],
        ),
        patch(
            "src.dalton.services.automation_subscription_fallback.resolve_llm_config",
            side_effect=_fake_resolve_llm_config,
        ),
    ):
        cfg, rec = await resolve_automation_turn_llm_config(
            base_config=SimpleNamespace(),
            user_id="user-1",
            request_model="claude-opus-5-5-oauth",
            run_id="11111111-1111-1111-1111-111111111111",
            payer_user_id="user-1",
        )

    assert cfg.llm.name == UNATTENDED_CASH_FALLBACK_MODEL
    assert resolved_models == [UNATTENDED_CASH_FALLBACK_MODEL]
    assert rec is not None
    assert rec["cash_fallback"] is True
    assert rec["fallback_model"] == UNATTENDED_CASH_FALLBACK_MODEL
    port.acquire.assert_awaited_once_with(
        "user-1",
        "11111111-1111-1111-1111-111111111111",
        0.0,
        1.0,
        False,
        is_unattended_fallback=True,
    )
    get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_cash_fallback_refuses_when_over_daily_cap(
    monkeypatch: pytest.MonkeyPatch,
):
    """When LocalBudgetPort denies reservation (over daily cap), raise 429 dalton_daily_budget and never switch."""
    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "1")
    get_dalton_config.cache_clear()

    port = create_autospec(LocalBudgetPort, instance=True)
    denied = LeaseVerdict(
        granted=False,
        ceiling_credits=0.0,
        ttl_seconds=300.0,
        generation=1,
        quota={
            "type": "dalton_daily_budget",
            "message": "无人值守现金保底每日上限 $2.00 已用完（今日保底已用 $2.00）。",
            "spent_usd": 2.0,
            "cap_usd": 2.0,
            "open_reservations_usd": 2.0,
        },
    )
    port.acquire = AsyncMock(return_value=denied)

    resolved_models: list[str | None] = []

    async def _fake_resolve_llm_config(base_config, user_id, model_name, *args, **kwargs):
        resolved_models.append(model_name)
        return _make_fake_config(model_name or "claude-opus-5-5-oauth")

    cooled = SubscriptionAvailability(
        available=False,
        kind="quota_cooldown",
        refusal_code="quota_exceeded",
        provider="claude-oauth",
        model_name="claude-opus-5-5-oauth",
    )

    with (
        patch("src.dalton.budget.port.LOCAL_PORT", port),
        patch("src.dalton.llm.unattended_cash_fallback.LOCAL_PORT", port),
        patch(
            "src.dalton.llm.unattended_cash_fallback.has_deepseek_cash_credentials",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "src.server.services.account.require_policy",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.server.services.llm.user_models.get_model_preference",
            new=AsyncMock(return_value={"preferred_model": "claude-opus-5-5-oauth"}),
        ),
        patch(
            "src.dalton.llm.unattended_fallback.inspect_subscription_availability",
            new=AsyncMock(return_value=cooled),
        ),
        patch(
            "src.dalton.llm.unattended_fallback.resolve_unattended_fallback_chain",
            return_value=[],
        ),
        patch(
            "src.dalton.services.automation_subscription_fallback.resolve_llm_config",
            side_effect=_fake_resolve_llm_config,
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await resolve_automation_turn_llm_config(
                base_config=SimpleNamespace(),
                user_id="user-1",
                request_model="claude-opus-5-5-oauth",
                run_id="22222222-2222-2222-2222-222222222222",
                payer_user_id="user-1",
            )

    assert exc_info.value.status_code == 429
    assert exc_info.value.detail["type"] == "dalton_daily_budget"
    assert resolved_models == []
    get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_cash_fallback_skips_before_acquire_when_deepseek_credentials_missing(
    monkeypatch: pytest.MonkeyPatch,
):
    """Core/BYOK deployments without DeepSeek credentials skip cash fallback BEFORE calling acquire."""
    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "1")
    get_dalton_config.cache_clear()

    port = create_autospec(LocalBudgetPort, instance=True)
    port.acquire = AsyncMock()

    admission = await reserve_unattended_cash_fallback(
        subject_id="user-1",
        user_id="user-1",
        run_id="33333333-3333-3333-3333-333333333333",
        port=port,
        credential_check_fn=AsyncMock(return_value=False),
    )

    assert admission.status == "no_credentials"
    assert admission.admitted is False
    port.acquire.assert_not_awaited()
    get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_channel_chat_never_triggers_cash_fallback(
    monkeypatch: pytest.MonkeyPatch,
):
    """Human channel chat turns stay on $0 subscription pool only and never invoke cash fallback."""
    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "1")
    get_dalton_config.cache_clear()

    port = create_autospec(LocalBudgetPort, instance=True)
    port.acquire = AsyncMock()
    cooled = SubscriptionAvailability(
        available=False,
        kind="quota_cooldown",
        refusal_code="quota_exceeded",
        provider="claude-oauth",
        model_name="claude-opus-5-5-oauth",
    )

    async def _fake_resolve_llm_config(base_config, user_id, model_name, *args, **kwargs):
        return _make_fake_config(model_name or "claude-opus-5-5-oauth")

    with (
        patch("src.dalton.llm.unattended_cash_fallback.LOCAL_PORT", port),
        patch(
            "src.server.services.llm.user_models.get_model_preference",
            new=AsyncMock(return_value={"preferred_model": "claude-opus-5-5-oauth"}),
        ),
        patch(
            "src.dalton.llm.unattended_fallback.inspect_subscription_availability",
            new=AsyncMock(return_value=cooled),
        ),
        patch(
            "src.dalton.llm.unattended_fallback.resolve_unattended_fallback_chain",
            return_value=[],
        ),
        patch(
            "src.dalton.services.automation_subscription_fallback.resolve_llm_config",
            side_effect=_fake_resolve_llm_config,
        ),
    ):
        cfg, rec = await resolve_automation_turn_llm_config(
            base_config=SimpleNamespace(),
            user_id="user-1",
            request_model="claude-opus-5-5-oauth",
            channel_platform="feishu",
            run_id="44444444-4444-4444-4444-444444444444",
        )

    assert cfg.llm.name == "claude-opus-5-5-oauth"
    assert rec is None
    port.acquire.assert_not_awaited()
    get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_credit_gate_middleware_raises_credit_stop_error_for_unattended_fallback():
    """Mid-run renewal denial on is_unattended_fallback raises CreditStopError instead of interrupt()."""
    port = create_autospec(LocalBudgetPort, instance=True)
    lease = CreditLease(
        recorded_as="user-1",
        sender="user-1",
        run_ref="55555555-5555-5555-5555-555555555555",
        port=port,
        is_unattended_fallback=True,
        ceiling_credits=1000.0,
        denial={"type": "dalton_daily_budget", "message": "保底上限已满"},
    )
    tracker = SimpleNamespace(platform_usd_total=lambda: 1.5)
    gate = CreditGateState(
        run_ref=lease.run_ref,
        kind="run",
        port=port,
        lease=lease,
        tracker=tracker,
    )
    lease._members.add(gate)
    mw = CreditGateMiddleware()
    token = current_credit_gate.set(gate)
    try:
        with pytest.raises(CreditStopError, match="保底上限已满"):
            await mw.abefore_model({}, SimpleNamespace())
    finally:
        current_credit_gate.reset(token)


@pytest.mark.asyncio
async def test_subagent_cash_fallback_aligned_reasons_and_cap_enforcement(
    monkeypatch: pytest.MonkeyPatch,
):
    """QUOTA_FALLBACK_REASONS preserves main-branch defaults; extended auth reasons and cash fallback activate only when switch is ON on unattended turns."""
    from src.dalton.llm.subagent_quota_fallback import is_quota_fallback_eligible

    # Main-branch parity when switch is OFF (default)
    monkeypatch.delenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", raising=False)
    get_dalton_config.cache_clear()
    assert QUOTA_FALLBACK_REASONS == frozenset({"out_of_credit", "quota_exceeded", "plan_limit"})
    assert is_quota_fallback_eligible("plan_excludes", "该模型不在当前订阅内") is False
    assert is_quota_fallback_eligible("invalid_key", "invalid key") is False
    assert is_quota_fallback_eligible("plan_excludes", "该模型不在当前订阅内", unattended_turn=True) is False

    # Switch ON: human turn still rejects plan_excludes / invalid_key; unattended turn allows QUOTA_OR_AUTH_REASONS
    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "1")
    get_dalton_config.cache_clear()
    assert is_quota_fallback_eligible("plan_excludes", "该模型不在当前订阅内", unattended_turn=False) is False
    assert is_quota_fallback_eligible("invalid_key", "invalid key", unattended_turn=False) is False
    assert is_quota_fallback_eligible("plan_excludes", "该模型不在当前订阅内", unattended_turn=True) is True
    assert is_quota_fallback_eligible("invalid_key", "invalid key", unattended_turn=True) is True
    assert is_quota_fallback_eligible("rate_limited", "请求频率限制", unattended_turn=True) is False
    assert "plan_excludes" in QUOTA_OR_AUTH_REASONS and "invalid_key" in QUOTA_OR_AUTH_REASONS

    ds_client = SimpleNamespace(metadata={"manifest_model": UNATTENDED_CASH_FALLBACK_MODEL})
    ds_tm = TaskModel(
        name=UNATTENDED_CASH_FALLBACK_MODEL,
        display_name="DeepSeek-V4.1-Flash",
        client=ds_client,
        guidance=None,
        model=None,
    )
    mw_stub = SimpleNamespace(
        fallback_models=(),
        fallback_clients=((UNATTENDED_CASH_FALLBACK_MODEL, ds_client),),
        task_models=SimpleNamespace(resolve=AsyncMock(return_value=ds_tm)),
    )

    port_ok = create_autospec(LocalBudgetPort, instance=True)
    port_ok.acquire = AsyncMock(
        return_value=LeaseVerdict(granted=True, ceiling_credits=1000.0, ttl_seconds=300.0, generation=2)
    )
    with (
        patch(
            "src.dalton.llm.unattended_cash_fallback.maybe_send_daily_admin_cash_fallback_notice",
            new=AsyncMock(return_value={"sent": False}),
        ),
        patch(
            "src.server.services.account.require_policy",
            new=AsyncMock(return_value=None),
        ),
    ):
        picked, err = await resolve_subscription_pool_fallback(
            mw_stub,
            "research",
            failed_model_name="claude-opus-5-5-oauth",
            quota_msg="额度冷却",
            user_id="user-1",
            allowed_pool=[],
            unattended_turn=True,
            run_id="66666666-6666-6666-6666-666666666666",
            subject_id="user-1",
            budget_port=port_ok,
            cash_credential_check_fn=AsyncMock(return_value=True),
        )
    assert picked is ds_tm and err == ""

    # Denied cap -> does not switch
    port_denied = create_autospec(LocalBudgetPort, instance=True)
    port_denied.acquire = AsyncMock(
        return_value=LeaseVerdict(
            granted=False,
            quota={"type": "dalton_daily_budget", "message": "无人值守现金保底每日上限已用完"},
        )
    )
    with patch(
        "src.server.services.account.require_policy",
        new=AsyncMock(return_value=None),
    ):
        picked2, err2 = await resolve_subscription_pool_fallback(
            mw_stub,
            "research",
            failed_model_name="claude-opus-5-5-oauth",
            quota_msg="额度冷却",
            user_id="user-1",
            allowed_pool=[],
            unattended_turn=True,
            run_id="66666666-6666-6666-6666-666666666667",
            subject_id="user-1",
            budget_port=port_denied,
            cash_credential_check_fn=AsyncMock(return_value=True),
        )
    assert picked2 is None
    assert "每日上限已用完" in err2
    get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_switch_off_human_and_task_subagent_parity_with_main(
    monkeypatch: pytest.MonkeyPatch,
):
    """Items 1 & 2: switch OFF matches main branch; switch ON unattended Task subagents cannot bypass cash cap via legacy fallback_models."""
    from src.dalton.llm.subagent_quota_fallback import resolve_subagent_quota_fallback

    paid_client = SimpleNamespace(
        metadata={"manifest_model": UNATTENDED_CASH_FALLBACK_MODEL, "billing_type": "platform"}
    )
    paid_tm = TaskModel(
        name=UNATTENDED_CASH_FALLBACK_MODEL,
        display_name="DeepSeek-V4.1-Flash",
        client=paid_client,
        guidance=None,
        model=None,
    )
    mw_with_paid_tail = SimpleNamespace(
        fallback_models=(UNATTENDED_CASH_FALLBACK_MODEL,),
        fallback_clients=((UNATTENDED_CASH_FALLBACK_MODEL, paid_client),),
        task_models=SimpleNamespace(resolve=AsyncMock(return_value=paid_tm)),
    )

    # 1) Switch OFF: human turn with plan_excludes is refused (matches main branch);
    #    quota_exceeded on normal Task subagent walks legacy fallback_models directly.
    monkeypatch.delenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", raising=False)
    get_dalton_config.cache_clear()
    port_unused = create_autospec(LocalBudgetPort, instance=True)
    port_unused.acquire = AsyncMock()
    with patch(
        "ptc_agent.agent.middleware.model_resilience.check_oauth_quota_cooldown",
        new=AsyncMock(return_value=None),
    ):
        refused_tm, refused_err = await resolve_subagent_quota_fallback(
            mw_with_paid_tail,
            "general-purpose",
            failed_client=SimpleNamespace(metadata={"manifest_model": "claude-opus-5-5-oauth"}),
            failed_model_name="claude-opus-5-5-oauth",
            quota_msg="模型不在当前订阅内",
            cooldown_reason="plan_excludes",
            user_id="human-1",
            unattended_turn=False,
            budget_port=port_unused,
        )
        assert refused_tm is None and refused_err == "模型不在当前订阅内"

        legacy_tm, legacy_err = await resolve_subagent_quota_fallback(
            mw_with_paid_tail,
            "general-purpose",
            failed_client=SimpleNamespace(metadata={"manifest_model": "claude-opus-5-5-oauth"}),
            failed_model_name="claude-opus-5-5-oauth",
            quota_msg="额度已用完",
            cooldown_reason="quota_exceeded",
            user_id="human-1",
            unattended_turn=False,
            budget_port=port_unused,
        )
        assert legacy_tm is paid_tm and legacy_err == ""
        port_unused.acquire.assert_not_awaited()

    # 2) Switch ON + unattended normal Task subagent: MUST go through $0 pool -> cash budget admission,
    #    NEVER jumping directly to deepseek-flash from legacy fallback_models when cash cap is $0!
    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "1")
    get_dalton_config.cache_clear()
    port_zero_cap = create_autospec(LocalBudgetPort, instance=True)
    port_zero_cap.acquire = AsyncMock(
        return_value=LeaseVerdict(
            granted=False,
            quota={
                "type": "dalton_daily_budget",
                "message": "无人值守现金保底每日上限已设为 $0.00（已停用保底）。",
            },
        )
    )
    with (
        patch(
            "ptc_agent.agent.middleware.model_resilience.check_oauth_quota_cooldown",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.server.services.account.require_policy",
            new=AsyncMock(return_value=None),
        ),
    ):
        denied_tm, denied_err = await resolve_subagent_quota_fallback(
            mw_with_paid_tail,
            "general-purpose",
            failed_client=SimpleNamespace(metadata={"manifest_model": "claude-opus-5-5-oauth"}),
            failed_model_name="claude-opus-5-5-oauth",
            quota_msg="额度已用完",
            cooldown_reason="quota_exceeded",
            user_id="user-1",
            allowed_pool=[],
            unattended_turn=True,
            run_id="66666666-6666-6666-6666-666666666670",
            subject_id="user-1",
            budget_port=port_zero_cap,
            cash_credential_check_fn=AsyncMock(return_value=True),
        )
    assert denied_tm is None
    assert "每日上限" in denied_err
    port_zero_cap.acquire.assert_awaited_once()
    get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_subagent_cash_fallback_releases_on_model_resolution_failure_or_refusal(
    monkeypatch: pytest.MonkeyPatch,
):
    """Item 4 (Grok High 2): subagent calls release(..., clear_unattended_fallback=True) if model resolve fails/refuses, keeping lease & DB consistent."""
    from ptc_agent.config.agent import TaskModelRefused

    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "1")
    get_dalton_config.cache_clear()

    for resolve_side_effect in (
        AsyncMock(return_value=TaskModelRefused(reason="model_denied", message="denied")),
        AsyncMock(side_effect=RuntimeError("provider build boom")),
    ):
        port = create_autospec(LocalBudgetPort, instance=True)
        port.acquire = AsyncMock(
            return_value=LeaseVerdict(
                granted=True, ceiling_credits=1000.0, ttl_seconds=300.0, generation=7
            )
        )
        port.release = AsyncMock(return_value=None)

        lease = CreditLease(
            recorded_as="user-1",
            sender="user-1",
            run_ref="66666666-6666-6666-6666-666666666680",
            port=port,
            is_unattended_fallback=False,
        )
        gate = CreditGateState(
            run_ref="66666666-6666-6666-6666-666666666680",
            kind="run",
            port=port,
            lease=lease,
        )
        mw_stub = SimpleNamespace(
            fallback_models=(),
            fallback_clients=(),
            task_models=SimpleNamespace(resolve=resolve_side_effect),
        )
        tok = current_credit_gate.set(gate)
        try:
            with patch(
                "src.server.services.account.require_policy",
                new=AsyncMock(return_value=None),
            ):
                picked, _err = await resolve_subscription_pool_fallback(
                    mw_stub,
                    "research",
                    failed_model_name="claude-opus-5-5-oauth",
                    quota_msg="额度冷却",
                    user_id="user-1",
                    allowed_pool=[],
                    unattended_turn=True,
                    run_id="66666666-6666-6666-6666-666666666680",
                    subject_id="user-1",
                    budget_port=port,
                    cash_credential_check_fn=AsyncMock(return_value=True),
                )
        finally:
            current_credit_gate.reset(tok)

        assert picked is None
        assert lease.is_unattended_fallback is False
        port.release.assert_awaited_once_with(
            "user-1",
            "66666666-6666-6666-6666-666666666680",
            7,
            clear_unattended_fallback=True,
        )

    # Also verify CreditGateMiddleware raises CreditStopError (not interrupt) when DB denial carries is_unattended_fallback=True
    port_m = create_autospec(LocalBudgetPort, instance=True)
    lease_m = CreditLease(
        recorded_as="user-1",
        sender="user-1",
        run_ref="66666666-6666-6666-6666-666666666681",
        port=port_m,
        is_unattended_fallback=False,
        ceiling_credits=0.0,
        denial={
            "type": "dalton_daily_budget",
            "message": "无人值守现金保底每日上限 $2.00 已用完",
            "is_unattended_fallback": True,
        },
    )
    gate_m = CreditGateState(
        run_ref="66666666-6666-6666-6666-666666666681",
        kind="run",
        port=port_m,
        lease=lease_m,
    )
    tok = current_credit_gate.set(gate_m)
    try:
        with pytest.raises(CreditStopError, match="每日上限"):
            await CreditGateMiddleware().abefore_model({}, None)
    finally:
        current_credit_gate.reset(tok)
    get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_runtime_cash_fallback_binds_lease_with_budget_gate_off_and_tracks_byok(
    monkeypatch: pytest.MonkeyPatch,
):
    """Item 7 (Codex High 3): cash fallback binds LOCAL_PORT lease even with DALTON_BUDGET_GATE=0, tracks BYOK spend, and stops synchronously before next paid call."""
    from src.config.env import USD_TO_CREDITS_RATE
    from src.server.services.credit_gate_port import build_run_credit_gate
    from src.utils.tracking.per_call_token_tracker import PerCallTokenTracker

    monkeypatch.setenv("DALTON_BUDGET_GATE", "0")
    get_dalton_config.cache_clear()

    tracker = PerCallTokenTracker()
    initial_verdict = LeaseVerdict(
        granted=True,
        ceiling_credits=0.10 * USD_TO_CREDITS_RATE,
        ttl_seconds=300.0,
        generation=1,
    )
    gate = build_run_credit_gate(
        "user-byok",
        "66666666-6666-6666-6666-666666666690",
        tracker,
        None,
        "deepseek-flash",
        is_byok=True,
        sender="user-byok",
        is_unattended_fallback=True,
        initial_verdict=initial_verdict,
    )
    assert gate is not None
    assert gate.lease.is_unattended_fallback is True
    assert gate.lease.ceiling_credits == pytest.approx(0.10 * USD_TO_CREDITS_RATE)

    # Record a BYOK call costing $0.12 (exceeding the $0.10 ceiling) + an OAuth call ($0 cash)
    tracker.per_call_records.extend(
        [
            {
                "model_name": "deepseek-flash",
                "billing_type": "byok",
                "usage": {"input_tokens": 1000, "output_tokens": 500},
            },
            {
                "model_name": "claude-opus-5-5-oauth",
                "billing_type": "oauth",
                "usage": {"input_tokens": 1000, "output_tokens": 500},
            },
        ]
    )
    fake_priced = {
        "platform_cost": 0.0,
        "per_call_costs": [
            {"model_name": "deepseek-flash", "billing_type": "byok", "cost": 0.12},
            {"model_name": "claude-opus-5-5-oauth", "billing_type": "oauth", "cost": 0.50},
        ],
    }
    mock_port = create_autospec(LocalBudgetPort, instance=True)
    mock_port.acquire = AsyncMock(
        return_value=LeaseVerdict(
            granted=False,
            ceiling_credits=0.10 * USD_TO_CREDITS_RATE,
            ttl_seconds=300.0,
            generation=2,
            quota={
                "type": "dalton_daily_budget",
                "message": "无人值守现金保底每日上限已用完",
                "is_unattended_fallback": True,
            },
        )
    )
    gate.lease.port = mock_port
    gate.port = mock_port
    gate.lease._members.add(gate)

    with patch(
        "src.utils.tracking.per_call_token_tracker.calculate_cost_from_per_call_records",
        return_value=fake_priced,
    ):
        assert tracker.platform_usd_total() == pytest.approx(0.0)
        assert tracker.cash_usd_total() == pytest.approx(0.12)
        assert gate.spend() == pytest.approx(0.12 * USD_TO_CREDITS_RATE)

        # Next model boundary synchronously checks renewal via ensure_covered and raises CreditStopError!
        tok = current_credit_gate.set(gate)
        try:
            with pytest.raises(CreditStopError, match="每日上限已用完"):
                await CreditGateMiddleware().abefore_model({}, None)
        finally:
            current_credit_gate.reset(tok)

    mock_port.acquire.assert_awaited_once()
    get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_daily_admin_notice_dedup_and_capability_gate():
    """Daily admin DM notice skips without CHANNEL_GATEWAY, sends once, and deduplicates by delivery_key."""
    assert (
        build_daily_admin_notice_delivery_key("2026-12-01", COMPANY_SYSTEM_USER_ID)
        == f"notice:ucash_daily:2026-12-01:{COMPANY_SYSTEM_USER_ID}"
    )
    msg = format_daily_admin_cash_fallback_notice(
        subject_id=COMPANY_SYSTEM_USER_ID,
        cap_usd=Decimal("10.00"),
        task_label="美股盘前异动扫描",
    )
    assert "【现金保底提醒】" in msg
    assert "公司定时任务（美股盘前异动扫描）" in msg
    assert "DeepSeek-V4.1-Flash" in msg
    assert "$10.00" in msg
    assert "仅提醒此 1 次" in msg

    # 1) Disabled CHANNEL_GATEWAY skips cleanly
    with patch(
        "src.dalton.llm.unattended_cash_fallback.has_capability",
        return_value=False,
    ):
        res_off = await maybe_send_daily_admin_cash_fallback_notice(
            subject_id=COMPANY_SYSTEM_USER_ID,
            task_label="美股盘前异动扫描",
        )
    assert res_off == {"sent": False, "reason": "capability_disabled"}

    # 2) First trigger sends via gateway with deterministic delivery_key
    mock_http = create_autospec(httpx.AsyncClient, instance=True)
    mock_resp = create_autospec(httpx.Response, instance=True)
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"status": "sent", "duplicate": False}
    mock_http.post = AsyncMock(return_value=mock_resp)

    db_ctx_first, _ = _make_db_conn_ctx([None])
    with (
        patch("src.dalton.llm.unattended_cash_fallback.has_capability", return_value=True),
        patch("src.dalton.llm.unattended_cash_fallback.get_db_connection", db_ctx_first),
        patch(
            "src.dalton.llm.unattended_cash_fallback.resolve_user_budget_config",
            new=AsyncMock(
                return_value={
                    "timezone": "Asia/Shanghai",
                    "unattended_cash_daily_cap_usd": Decimal("10.00"),
                }
            ),
        ),
        patch(
            "src.dalton.llm.unattended_cash_fallback._local_day_bounds",
            return_value=(date(2026, 12, 1), datetime.now(timezone.utc), datetime.now(timezone.utc), 3600),
        ),
        patch(
            "src.dalton.access_tiers.get_primary_admin_user_id",
            new=AsyncMock(return_value="admin-1"),
        ),
        patch(
            "src.dalton.llm.unattended_cash_fallback._resolve_primary_admin_dm_target",
            new=AsyncMock(return_value="feishu:@me"),
        ),
        patch(
            "src.dalton.llm.unattended_cash_fallback.get_dalton_channel_gateway_url",
            return_value="http://127.0.0.1:8962",
        ),
        patch(
            "src.dalton.llm.unattended_cash_fallback.get_internal_service_token",
            return_value="svc-secret-token",
        ),
    ):
        res_first = await maybe_send_daily_admin_cash_fallback_notice(
            subject_id=COMPANY_SYSTEM_USER_ID,
            task_label="美股盘前异动扫描",
            http_client=mock_http,
        )

    assert res_first["sent"] is True
    assert res_first["delivery_key"] == f"notice:ucash_daily:2026-12-01:{COMPANY_SYSTEM_USER_ID}"
    mock_http.post.assert_awaited_once()
    sent_payload = mock_http.post.call_args.kwargs["json"]
    assert sent_payload["idempotency_key"] == res_first["delivery_key"]
    assert sent_payload["target"] == "feishu:@me"
    assert sent_payload["thread_id"] is None
    assert sent_payload["run_id"] is None

    # 3) Second trigger sees existing 'sent' row in dalton_channel_deliveries -> deduped, 0 HTTP calls
    mock_http.post.reset_mock()
    db_ctx_dup, _ = _make_db_conn_ctx([{"status": "sent"}])
    with (
        patch("src.dalton.llm.unattended_cash_fallback.has_capability", return_value=True),
        patch("src.dalton.llm.unattended_cash_fallback.get_db_connection", db_ctx_dup),
        patch(
            "src.dalton.llm.unattended_cash_fallback.resolve_user_budget_config",
            new=AsyncMock(
                return_value={
                    "timezone": "Asia/Shanghai",
                    "unattended_cash_daily_cap_usd": Decimal("10.00"),
                }
            ),
        ),
        patch(
            "src.dalton.llm.unattended_cash_fallback._local_day_bounds",
            return_value=(date(2026, 12, 1), datetime.now(timezone.utc), datetime.now(timezone.utc), 3600),
        ),
    ):
        res_second = await maybe_send_daily_admin_cash_fallback_notice(
            subject_id=COMPANY_SYSTEM_USER_ID,
            task_label="美股盘前异动扫描",
            http_client=mock_http,
        )

    assert res_second["sent"] is False
    assert res_second["duplicate"] is True
    mock_http.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_execution_summary_first_line_includes_model_and_charge_usd(
    monkeypatch: pytest.MonkeyPatch,
):
    """Result excerpt and delivery text first line use actual settled cash USD (including subagent-only cash fallback)."""
    run_id = "77777777-7777-7777-7777-777777777777"
    fb_rec = build_unattended_cash_fallback_record(
        original_model="claude-opus-5-5-oauth",
        subject_id=COMPANY_SYSTEM_USER_ID,
    )
    run_row = {
        "conversation_response_id": run_id,
        "metadata": {"subscription_fallback": fb_rec},
    }
    db_ctx, _ = _make_db_conn_ctx([[]])

    with (
        patch(
            "src.dalton.services.automation_subscription_fallback.get_db_connection",
            db_ctx,
        ),
        patch(
            "src.dalton.budget.service.get_run_actual_cash_usd",
            new=AsyncMock(return_value=Decimal("0.06")),
        ) as mock_charge,
    ):
        new_excerpt, new_text = await apply_execution_fallback_notice(
            "88888888-8888-8888-8888-888888888888",
            run=run_row,
            excerpt="盘前异动摘要正文",
            text="完整群推送正文",
            include_text=True,
        )

    mock_charge.assert_awaited_once_with(run_id)
    expected_first = format_cash_fallback_summary_line(charge_usd=Decimal("0.06"))
    assert expected_first == "（注：订阅模型均在冷却，本次由按量模型 DeepSeek-V4.1-Flash 完成，花费 $0.06）"
    assert new_excerpt is not None and new_excerpt.startswith(f"{expected_first}\n")
    assert new_text is not None and new_text.startswith(f"{expected_first}\n\n")

    # Subagent-only cash fallback (no subscription_fallback metadata on main run, detected via persisted reservation)
    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "1")
    get_dalton_config.cache_clear()
    sub_run_id = "77777777-7777-7777-7777-777777777778"
    sub_db_ctx, _ = _make_db_conn_ctx(
        [[{"run_id": sub_run_id, "metadata": {}, "has_cash_reservation": True}]]
    )
    with (
        patch(
            "src.dalton.services.automation_subscription_fallback.get_db_connection",
            sub_db_ctx,
        ),
        patch(
            "src.dalton.budget.service.get_run_actual_cash_usd",
            new=AsyncMock(return_value=Decimal("0.04")),
        ) as mock_sub_charge,
    ):
        sub_excerpt, _ = await apply_execution_fallback_notice(
            "88888888-8888-8888-8888-888888888889",
            run={"conversation_response_id": sub_run_id, "metadata": {}},
            excerpt="子代理分析正文",
            include_text=False,
        )
    mock_sub_charge.assert_awaited_once_with(sub_run_id)
    assert sub_excerpt is not None and "DeepSeek-V4.1-Flash" in sub_excerpt and "$0.04" in sub_excerpt
    get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_cos_tool_dalton_system_jobs_reads_and_updates_cash_fallback_cap():
    """Chief of Staff can read/update personal and company cash fallback daily cap immediately via dalton_system_jobs."""
    from src.dalton.tools.director_tools import build_director_tools

    tools_by_name = {t.name: t for t in build_director_tools(role="chief_of_staff")}
    sys_jobs = tools_by_name["dalton_system_jobs"]

    with (
        patch("src.dalton.settings.is_dalton_auth_enabled", return_value=True),
        patch("src.dalton.access_tiers.is_admin_user", new=AsyncMock(return_value=True)),
        patch(
            "src.dalton.budget.service.get_budget_settings",
            new=AsyncMock(
                return_value={
                    "unattended_cash_daily_cap_usd": 2.0,
                    "company_unattended_cash_daily_cap_usd": 10.0,
                }
            ),
        ),
        patch(
            "src.dalton.budget.service.update_unattended_cash_daily_cap",
            new=AsyncMock(return_value={"unattended_cash_daily_cap_usd": 15.0}),
        ) as mock_update,
    ):
        got = json.loads(
            await sys_jobs.ainvoke(
                {"action": "get_cash_fallback_cap"},
                config={"configurable": {"user_id": "admin-1"}},
            )
        )
        assert got["ok"] is True
        assert got["unattended_cash_daily_cap_usd"] == 2.0
        assert got["company_unattended_cash_daily_cap_usd"] == 10.0

        updated = json.loads(
            await sys_jobs.ainvoke(
                {"action": "set_cash_fallback_cap", "scope": "company", "cap_usd": 15.0},
                config={"configurable": {"user_id": "admin-1"}},
            )
        )
        assert updated["ok"] is True
        assert updated["scope"] == "company"
        assert updated["unattended_cash_daily_cap_usd"] == 15.0
        mock_update.assert_awaited_once_with(COMPANY_SYSTEM_USER_ID, 15.0)

    # Non-admin refused on company scope
    with (
        patch("src.dalton.settings.is_dalton_auth_enabled", return_value=True),
        patch("src.dalton.access_tiers.is_admin_user", new=AsyncMock(return_value=False)),
    ):
        denied = json.loads(
            await sys_jobs.ainvoke(
                {"action": "set_cash_fallback_cap", "scope": "company", "cap_usd": 20.0},
                config={"configurable": {"user_id": "member-1"}},
            )
        )
        assert denied["ok"] is False
        assert denied["error"] == "forbidden"


@pytest.mark.asyncio
async def test_channel_gateway_finishing_sql_has_two_minute_window():
    """Mandatory pre-enable fix: finishing recovery query filters out runs updated within 2 minutes."""
    from src.dalton.database.channel_gateway import _load_finishing_automation_runs_in_tx

    db_ctx, cursor = _make_db_conn_ctx([[]])
    async with db_ctx() as conn:
        rows = await _load_finishing_automation_runs_in_tx(cursor, conn)

    assert rows == []
    assert len(cursor.executed) == 1
    sql = cursor.executed[0][0]
    assert "status = 'finishing'" in sql
    assert "updated_at < NOW() - INTERVAL '2 minutes'" in sql


@pytest.mark.asyncio
async def test_shared_run_ref_conversion_checks_whole_reservation_unit():
    """Item 3 unit verification: converting a $1.00 normal reservation with $0.20 cash remaining is denied without writing is_unattended_fallback."""
    port = LocalBudgetPort()
    existing_row = {
        "run_ref": "run-shared-1",
        "budget_day": date(2026, 12, 1),
        "reserved_usd": Decimal("1.00"),
        "observed_usd": Decimal("0.00"),
        "usage_usd": Decimal("0.00"),
        "charge_usd": Decimal("1.00"),
        "task_cap_usd": None,
        "generation": 2,
        "is_unattended_fallback": False,
    }
    summary = {
        "configured": True,
        "retry_after_seconds": 3600,
        "_raw_rows": [existing_row],
        "_decimals": {
            "cap_usd": Decimal("100.00"),
            "spent_usd": Decimal("2.80"),
            "settled_usd": Decimal("1.80"),
            "unreserved_usage_usd": Decimal("0.00"),
            "open_reserved_usd": Decimal("1.00"),
            "expired_conservative_usd": Decimal("0.00"),
            "unattended_cash_cap_usd": Decimal("2.00"),
            "unattended_fallback_spent_usd": Decimal("1.80"),
        },
    }
    db_ctx, cursor = _make_db_conn_ctx([{"budget_day": date(2026, 12, 1)}])
    with (
        patch("src.dalton.budget.port.get_db_connection", db_ctx),
        patch(
            "src.dalton.budget.port.reconcile_and_summarize_day",
            new=AsyncMock(return_value=summary),
        ) as mock_reconcile,
        patch(
            "src.dalton.budget.port.resolve_user_budget_config",
            new=AsyncMock(
                return_value={
                    "user_id": "user-1",
                    "daily_cap_usd": Decimal("100.00"),
                    "default_task_cap_usd": None,
                    "unattended_cash_daily_cap_usd": Decimal("2.00"),
                    "timezone": "Asia/Shanghai",
                    "configured": True,
                }
            ),
        ),
    ):
        verdict = await port.acquire(
            "user-1",
            "run-shared-1",
            0.0,
            1.0,
            False,
            is_unattended_fallback=True,
        )

    assert verdict is not None and verdict.granted is False
    assert (verdict.quota or {}).get("is_unattended_fallback") is True
    # Summary row was never mutated in-place and no UPDATE wrote is_unattended_fallback
    assert existing_row["is_unattended_fallback"] is False
    assert all("is_unattended_fallback" not in sql for sql, _ in cursor.executed)
    # Item 5: existing row's budget_day was forwarded to reconcile_and_summarize_day
    assert mock_reconcile.await_args.kwargs.get("budget_day") == date(2026, 12, 1)


@pytest.mark.asyncio
async def test_defer_cash_reservation_skips_pre_start_acquire(
    monkeypatch: pytest.MonkeyPatch,
):
    """Item 6 unit verification: defer_cash_reservation=True resolves deepseek-flash without pre-START DB acquire."""
    from src.dalton.services.automation_subscription_fallback import (
        resolve_automation_turn_llm_config,
    )

    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "1")
    get_dalton_config.cache_clear()

    ds_cfg = SimpleNamespace(
        llm=SimpleNamespace(name=UNATTENDED_CASH_FALLBACK_MODEL),
        llm_client=SimpleNamespace(metadata={"manifest_model": UNATTENDED_CASH_FALLBACK_MODEL}),
    )
    mock_acquire = AsyncMock()
    with (
        patch(
            "src.server.services.llm.user_models.get_model_preference",
            new=AsyncMock(return_value={}),
        ),
        patch(
            "src.dalton.llm.unattended_fallback.inspect_subscription_availability",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    available=False,
                    kind="quota_cooldown",
                    model="claude-opus-5-5-oauth",
                    provider="claude-oauth",
                    refusal_code="quota_exceeded",
                    reason="quota_exceeded",
                    cooldown_key="cd:claude",
                    cooldown_ttl=600,
                    reset_at=None,
                    is_subscription=True,
                    billing="oauth",
                    route=None,
                )
            ),
        ),
        patch(
            "src.dalton.llm.unattended_fallback.resolve_unattended_fallback_chain",
            return_value=[],
        ),
        patch(
            "src.dalton.llm.unattended_cash_fallback.has_deepseek_cash_credentials",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "src.server.services.account.require_policy",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.dalton.budget.port.LOCAL_PORT.acquire",
            new=mock_acquire,
        ),
        patch(
            "src.dalton.services.automation_subscription_fallback.resolve_llm_config",
            new=AsyncMock(return_value=ds_cfg),
        ),
    ):
        cfg, rec = await resolve_automation_turn_llm_config(
            SimpleNamespace(),
            "user-1",
            "claude-opus-5-5-oauth",
            False,
            payer_user_id="user-1",
            run_id="99999999-9999-9999-9999-999999999999",
            defer_cash_reservation=True,
        )

    assert cfg is ds_cfg
    assert rec is not None and rec["cash_fallback"] is True
    ucash_attr = getattr(cfg, "_dalton_unattended_cash_fallback", None)
    assert isinstance(ucash_attr, dict) and ucash_attr["pending"] is True and ucash_attr["verdict"] is None
    mock_acquire.assert_not_awaited()
    get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_switch_off_ordinary_manual_turn_cross_midnight_renews_on_today(
    monkeypatch: pytest.MonkeyPatch,
):
    """R5 Fix 1 (Codex High 3): with switch OFF, an ordinary manual turn crossing midnight renews on today's summary (main behavior), while cash fallback rows stay locked to their original budget_day."""
    monkeypatch.delenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", raising=False)
    get_dalton_config.cache_clear()

    port = LocalBudgetPort()
    today_summary = {
        "configured": True,
        "retry_after_seconds": 3600,
        "_raw_rows": [],
        "_decimals": {
            "cap_usd": Decimal("1.00"),
            "spent_usd": Decimal("0.00"),
            "settled_usd": Decimal("0.00"),
            "unreserved_usage_usd": Decimal("0.00"),
            "open_reserved_usd": Decimal("0.00"),
            "expired_conservative_usd": Decimal("0.00"),
        },
    }
    # 1) _probe_unattended_budget_day (is_unattended_fallback=TRUE filter) -> None
    # 2) off-day existing row probe -> ordinary yesterday row (is_unattended_fallback=False)
    # 3) conversation_usages query -> usage_usd=0.50
    # 4) INSERT ... ON CONFLICT DO UPDATE RETURNING generation -> generation=3
    db_ctx, cursor = _make_db_conn_ctx(
        [
            None,
            {
                "budget_day": date(2026, 11, 30),
                "is_unattended_fallback": False,
                "reserved_usd": Decimal("0.50"),
                "observed_usd": Decimal("0.50"),
                "task_cap_usd": None,
                "generation": 2,
            },
            {"usage_usd": Decimal("0.50")},
            {"generation": 3},
        ]
    )
    with (
        patch("src.dalton.budget.port.get_db_connection", db_ctx),
        patch(
            "src.dalton.budget.port.reconcile_and_summarize_day",
            new=AsyncMock(return_value=today_summary),
        ) as mock_reconcile,
        patch(
            "src.dalton.budget.port.resolve_user_budget_config",
            new=AsyncMock(
                return_value={
                    "user_id": "human-1",
                    "daily_cap_usd": Decimal("1.00"),
                    "default_task_cap_usd": None,
                    "timezone": "Asia/Shanghai",
                    "configured": True,
                }
            ),
        ),
    ):
        verdict = await port.acquire("human-1", "run-manual-midnight", 500.0, 1.0, False)

    assert verdict is not None and verdict.granted is True
    assert verdict.generation == 3
    # Crucially, ordinary renewal summarized TODAY (no budget_day override), not yesterday!
    assert "budget_day" not in mock_reconcile.await_args.kwargs
    assert "is_unattended_fallback = TRUE" in cursor.executed[0][0]

    # Contrast: renewing an existing cash fallback row from yesterday still locks yesterday's budget_day
    yesterday_summary = {
        "configured": True,
        "retry_after_seconds": 3600,
        "_raw_rows": [
            {
                "run_ref": "run-ucash-midnight",
                "budget_day": date(2026, 11, 30),
                "reserved_usd": Decimal("1.00"),
                "observed_usd": Decimal("1.00"),
                "usage_usd": Decimal("1.00"),
                "charge_usd": Decimal("1.00"),
                "task_cap_usd": None,
                "generation": 2,
                "is_unattended_fallback": True,
            }
        ],
        "_decimals": {
            "cap_usd": Decimal("100.00"),
            "spent_usd": Decimal("1.00"),
            "settled_usd": Decimal("0.00"),
            "unreserved_usage_usd": Decimal("0.00"),
            "open_reserved_usd": Decimal("1.00"),
            "expired_conservative_usd": Decimal("0.00"),
            "unattended_cash_cap_usd": Decimal("1.00"),
            "unattended_fallback_spent_usd": Decimal("1.00"),
        },
    }
    db_ctx_ucash, _ = _make_db_conn_ctx([{"budget_day": date(2026, 11, 30)}])
    with (
        patch("src.dalton.budget.port.get_db_connection", db_ctx_ucash),
        patch(
            "src.dalton.budget.port.reconcile_and_summarize_day",
            new=AsyncMock(return_value=yesterday_summary),
        ) as mock_reconcile_ucash,
        patch(
            "src.dalton.budget.port.resolve_user_budget_config",
            new=AsyncMock(
                return_value={
                    "user_id": "user-1",
                    "daily_cap_usd": Decimal("100.00"),
                    "default_task_cap_usd": None,
                    "unattended_cash_daily_cap_usd": Decimal("1.00"),
                    "timezone": "Asia/Shanghai",
                    "configured": True,
                }
            ),
        ),
    ):
        verdict_ucash = await port.acquire(
            "user-1", "run-ucash-midnight", 1000.0, 1.0, False
        )

    assert verdict_ucash is not None and verdict_ucash.granted is False
    assert mock_reconcile_ucash.await_args.kwargs.get("budget_day") == date(2026, 11, 30)
    get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_budget_gate_enabled_preserves_active_daily_lease_for_unattended_turns(
    monkeypatch: pytest.MonkeyPatch,
):
    """R5 Fix 3 (Codex High 2 / Grok High): DALTON_BUDGET_GATE=1 keeps normal active lease for unattended turns; only ungated turns create a dormant lease."""
    from src.server.services.credit_gate_port import build_run_credit_gate

    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "1")
    monkeypatch.setenv("DALTON_BUDGET_GATE", "1")
    get_dalton_config.cache_clear()

    # 1) DALTON_BUDGET_GATE=1: even if dormant_until_cash_fallback=True is passed,
    #    the gate MUST stay active (not dormant) so normal daily budget enforcement runs.
    with patch("src.dalton.budget.gate.HOST_MODE", "oss"):
        gate_on = build_run_credit_gate(
            "user-1",
            "77777777-7777-7777-7777-777777777701",
            None,
            None,
            "deepseek-chat",
            is_byok=False,
            sender="user-1",
            is_unattended_fallback=False,
            dormant_until_cash_fallback=True,
        )
    assert gate_on is not None
    assert gate_on.lease.dormant_until_cash_fallback is False
    assert gate_on.lease.is_unattended_fallback is False

    # 2) DALTON_BUDGET_GATE=0 + platform gating OFF: creates dormant lease that activates on subagent fallback
    monkeypatch.setenv("DALTON_BUDGET_GATE", "0")
    get_dalton_config.cache_clear()
    with (
        patch("src.dalton.budget.gate.HOST_MODE", "oss"),
        patch(
            "src.server.services.credit_gate_port.platform_client.platform_gating_active",
            return_value=False,
        ),
    ):
        gate_dormant = build_run_credit_gate(
            "user-1",
            "77777777-7777-7777-7777-777777777702",
            None,
            None,
            "claude-opus-5-5-oauth",
            is_byok=True,
            sender="user-1",
            is_unattended_fallback=False,
            dormant_until_cash_fallback=True,
        )
    assert gate_dormant is not None
    assert gate_dormant.lease.dormant_until_cash_fallback is True
    assert gate_dormant.lease.is_unattended_fallback is False

    await gate_dormant.lease.activate_unattended_fallback(
        LeaseVerdict(granted=True, ceiling_credits=1000.0, ttl_seconds=300.0, generation=1)
    )
    assert gate_dormant.lease.dormant_until_cash_fallback is False
    assert gate_dormant.lease.is_unattended_fallback is True

    # 3) DALTON_BUDGET_GATE=0 + platform gating ON: preserves platform gate instead of creating dormant local lease
    with (
        patch("src.dalton.budget.gate.HOST_MODE", "saas"),
        patch(
            "src.server.services.credit_gate_port.platform_client.platform_gating_active",
            return_value=True,
        ),
    ):
        gate_platform = build_run_credit_gate(
            "user-1",
            "77777777-7777-7777-7777-777777777703",
            None,
            None,
            "claude-opus-5-5-oauth",
            is_byok=False,
            sender="user-1",
            is_unattended_fallback=False,
            dormant_until_cash_fallback=True,
        )
    assert gate_platform is not None
    assert gate_platform.lease.dormant_until_cash_fallback is False
    assert not isinstance(gate_platform.port, LocalBudgetPort)
    get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_primary_admin_dm_target_reuses_proactive_allowlist():
    """R5 Fix 4 (Codex Medium 2): skips bound platforms where proactive DM is disabled/not allowlisted and picks the deliverable platform."""
    from src.dalton.llm.unattended_cash_fallback import _resolve_primary_admin_dm_target

    # Admin bound to discord + feishu; discord proactive DM disabled, feishu allowed
    db_ctx_skip_discord, _ = _make_db_conn_ctx(
        [
            {
                "apps": {
                    "discord": {"agent_messages": {"enabled": False, "allowed": []}},
                    "feishu": {"agent_messages": {"enabled": True, "allowed": ["feishu:@me"]}},
                }
            },
            {"model_preference": {"dalton_notify_targets": ["discord:@me"]}, "other_preference": {}},
        ]
    )
    with (
        patch(
            "src.dalton.llm.model_prefs.load_bound_dm_targets",
            new=AsyncMock(return_value={"discord:111", "feishu:ou_222"}),
        ),
        patch(
            "src.dalton.llm.unattended_cash_fallback.is_channel_target_enabled",
            return_value=True,
        ),
    ):
        async with db_ctx_skip_discord() as conn:
            target = await _resolve_primary_admin_dm_target("admin-1", conn)
    assert target == "feishu:@me"

    # Discord enabled=True but allowed=[] (missing discord:@me) -> still skipped, picks feishu:@me
    db_ctx_empty_allowed, _ = _make_db_conn_ctx(
        [
            {
                "apps": {
                    "discord": {"agent_messages": {"enabled": True, "allowed": []}},
                    "feishu": {"agent_messages": {"enabled": True, "allowed": ["feishu:@me"]}},
                }
            },
            None,
        ]
    )
    with (
        patch(
            "src.dalton.llm.model_prefs.load_bound_dm_targets",
            new=AsyncMock(return_value={"discord:111", "feishu:ou_222"}),
        ),
        patch(
            "src.dalton.llm.unattended_cash_fallback.is_channel_target_enabled",
            return_value=True,
        ),
    ):
        async with db_ctx_empty_allowed() as conn:
            target2 = await _resolve_primary_admin_dm_target("admin-1", conn)
    assert target2 == "feishu:@me"

    # Neither bound platform allows proactive DM -> returns None
    db_ctx_none_allowed, _ = _make_db_conn_ctx(
        [
            {
                "apps": {
                    "discord": {"agent_messages": {"enabled": False, "allowed": []}},
                    "feishu": {"agent_messages": {"enabled": False, "allowed": []}},
                }
            },
            None,
        ]
    )
    with (
        patch(
            "src.dalton.llm.model_prefs.load_bound_dm_targets",
            new=AsyncMock(return_value={"discord:111", "feishu:ou_222"}),
        ),
        patch(
            "src.dalton.llm.unattended_cash_fallback.is_channel_target_enabled",
            return_value=True,
        ),
    ):
        async with db_ctx_none_allowed() as conn:
            target3 = await _resolve_primary_admin_dm_target("admin-1", conn)
    assert target3 is None

    # No dalton_channel_user_settings row -> default_app_settings allows <platform>:@me
    db_ctx_default, _ = _make_db_conn_ctx([None, None])
    with (
        patch(
            "src.dalton.llm.model_prefs.load_bound_dm_targets",
            new=AsyncMock(return_value={"discord:111", "feishu:ou_222"}),
        ),
        patch(
            "src.dalton.llm.unattended_cash_fallback.is_channel_target_enabled",
            return_value=True,
        ),
    ):
        async with db_ctx_default() as conn:
            target4 = await _resolve_primary_admin_dm_target("admin-1", conn)
    assert target4 == "discord:@me"


@pytest.mark.asyncio
async def test_subagent_cash_fallback_checks_same_payer_before_reserving(
    monkeypatch: pytest.MonkeyPatch,
):
    """R5 Fix 5 (Codex Medium 1): OAuth parent turn with only deployment DEEPSEEK_API_KEY skips cash fallback BEFORE reserving budget."""
    from src.server.services.llm.clients import CredentialSource
    from src.server.services.llm.task_model import TaskModelGate

    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "1")
    get_dalton_config.cache_clear()

    fake_mc = SimpleNamespace(get_model_config=lambda name: {"provider": "deepseek"} if name == UNATTENDED_CASH_FALLBACK_MODEL else None)

    # 1) OAuth parent turn, is_byok=False, only deployment DEEPSEEK_API_KEY -> MUST NOT call port.acquire
    port_no_byok = create_autospec(LocalBudgetPort, instance=True)
    port_no_byok.acquire = AsyncMock()
    tm_gate_oauth_no_byok = create_autospec(TaskModelGate, instance=True)
    tm_gate_oauth_no_byok._config = SimpleNamespace(credential_source=CredentialSource.OAUTH)
    tm_gate_oauth_no_byok._is_byok = False
    tm_gate_oauth_no_byok._policy = None
    tm_gate_oauth_no_byok.resolve = AsyncMock()
    mw_no_byok = SimpleNamespace(
        fallback_models=(),
        fallback_clients=(),
        task_models=tm_gate_oauth_no_byok,
    )
    picked1, _ = await resolve_subscription_pool_fallback(
        mw_no_byok,
        "research",
        failed_model_name="claude-opus-5-5-oauth",
        quota_msg="额度冷却",
        user_id="user-1",
        allowed_pool=[],
        unattended_turn=True,
        run_id="88888888-8888-8888-8888-888888888801",
        subject_id="user-1",
        budget_port=port_no_byok,
    )
    assert picked1 is None
    port_no_byok.acquire.assert_not_awaited()
    tm_gate_oauth_no_byok.resolve.assert_not_awaited()

    # 2) OAuth parent turn, is_byok=True, NO user DeepSeek BYOK key, only deployment DEEPSEEK_API_KEY -> MUST NOT call port.acquire
    port_deploy_only = create_autospec(LocalBudgetPort, instance=True)
    port_deploy_only.acquire = AsyncMock()
    tm_gate_oauth_byok = create_autospec(TaskModelGate, instance=True)
    tm_gate_oauth_byok._config = SimpleNamespace(credential_source=CredentialSource.OAUTH)
    tm_gate_oauth_byok._is_byok = True
    tm_gate_oauth_byok._policy = None
    tm_gate_oauth_byok.resolve = AsyncMock()
    mw_deploy_only = SimpleNamespace(
        fallback_models=(),
        fallback_clients=(),
        task_models=tm_gate_oauth_byok,
    )
    with (
        patch("src.llms.llm.LLM.get_model_config", return_value=fake_mc),
        patch(
            "src.server.services.llm.byok.walk_byok_candidates",
            new=AsyncMock(return_value=(None, None)),
        ),
        patch(
            "src.server.services.llm.config.deployment_key",
            return_value="sk-deploy-deepseek",
        ),
    ):
        picked2, _ = await resolve_subscription_pool_fallback(
            mw_deploy_only,
            "research",
            failed_model_name="claude-opus-5-5-oauth",
            quota_msg="额度冷却",
            user_id="user-1",
            allowed_pool=[],
            unattended_turn=True,
            run_id="88888888-8888-8888-8888-888888888802",
            subject_id="user-1",
            budget_port=port_deploy_only,
        )
    assert picked2 is None
    port_deploy_only.acquire.assert_not_awaited()
    tm_gate_oauth_byok.resolve.assert_not_awaited()

    # 3) OAuth parent turn, is_byok=True, user HAS own DeepSeek BYOK key -> reserves and resolves!
    ds_tm = TaskModel(
        name=UNATTENDED_CASH_FALLBACK_MODEL,
        display_name="DeepSeek-V4.1-Flash",
        client=SimpleNamespace(metadata={"manifest_model": UNATTENDED_CASH_FALLBACK_MODEL, "billing_type": "byok"}),
        guidance=None,
        model=None,
    )
    port_with_byok = create_autospec(LocalBudgetPort, instance=True)
    port_with_byok.acquire = AsyncMock(
        return_value=LeaseVerdict(granted=True, ceiling_credits=1000.0, ttl_seconds=300.0, generation=1)
    )
    tm_gate_oauth_has_byok = create_autospec(TaskModelGate, instance=True)
    tm_gate_oauth_has_byok._config = SimpleNamespace(credential_source=CredentialSource.OAUTH)
    tm_gate_oauth_has_byok._is_byok = True
    tm_gate_oauth_has_byok._policy = None
    tm_gate_oauth_has_byok.resolve = AsyncMock(return_value=ds_tm)
    mw_has_byok = SimpleNamespace(
        fallback_models=(),
        fallback_clients=(),
        task_models=tm_gate_oauth_has_byok,
    )
    with (
        patch("src.llms.llm.LLM.get_model_config", return_value=fake_mc),
        patch(
            "src.server.services.llm.byok.walk_byok_candidates",
            new=AsyncMock(return_value=({"api_key": "sk-user-byok"}, "deepseek")),
        ),
        patch(
            "src.server.services.llm.config.deployment_key",
            return_value=None,
        ),
        patch("src.server.services.account.require_policy", new=AsyncMock(return_value=None)),
        patch(
            "src.dalton.llm.unattended_cash_fallback.maybe_send_daily_admin_cash_fallback_notice",
            new=AsyncMock(return_value={"sent": False}),
        ),
    ):
        picked3, _ = await resolve_subscription_pool_fallback(
            mw_has_byok,
            "research",
            failed_model_name="claude-opus-5-5-oauth",
            quota_msg="额度冷却",
            user_id="user-1",
            allowed_pool=[],
            unattended_turn=True,
            run_id="88888888-8888-8888-8888-888888888803",
            subject_id="user-1",
            budget_port=port_with_byok,
        )
    assert picked3 is ds_tm
    port_with_byok.acquire.assert_awaited_once()

    # 4) Platform parent turn with deployment DEEPSEEK_API_KEY -> allowed to reserve and resolve!
    port_platform = create_autospec(LocalBudgetPort, instance=True)
    port_platform.acquire = AsyncMock(
        return_value=LeaseVerdict(granted=True, ceiling_credits=1000.0, ttl_seconds=300.0, generation=1)
    )
    tm_gate_platform = create_autospec(TaskModelGate, instance=True)
    tm_gate_platform._config = SimpleNamespace(credential_source=CredentialSource.PLATFORM)
    tm_gate_platform._is_byok = False
    tm_gate_platform._policy = None
    tm_gate_platform.resolve = AsyncMock(return_value=ds_tm)
    mw_platform = SimpleNamespace(
        fallback_models=(),
        fallback_clients=(),
        task_models=tm_gate_platform,
    )
    with (
        patch("src.llms.llm.LLM.get_model_config", return_value=fake_mc),
        patch(
            "src.server.services.llm.byok.walk_byok_candidates",
            new=AsyncMock(return_value=(None, None)),
        ),
        patch(
            "src.server.services.llm.config.deployment_key",
            return_value="sk-deploy-deepseek",
        ),
        patch("src.server.services.account.require_policy", new=AsyncMock(return_value=None)),
        patch(
            "src.dalton.llm.unattended_cash_fallback.maybe_send_daily_admin_cash_fallback_notice",
            new=AsyncMock(return_value={"sent": False}),
        ),
    ):
        picked4, _ = await resolve_subscription_pool_fallback(
            mw_platform,
            "research",
            failed_model_name="claude-opus-5-5-oauth",
            quota_msg="额度冷却",
            user_id="user-1",
            allowed_pool=[],
            unattended_turn=True,
            run_id="88888888-8888-8888-8888-888888888804",
            subject_id="user-1",
            budget_port=port_platform,
        )
    assert picked4 is ds_tm
    port_platform.acquire.assert_awaited_once()
    get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_get_budget_settings_exposes_unattended_cash_fallback_enabled_flag(
    monkeypatch: pytest.MonkeyPatch,
):
    """R5 Fix 2 (Codex Medium 3): get_budget_settings exposes unattended_cash_fallback_enabled so Settings UI hides cash caps when switch is OFF."""
    from src.dalton.budget.service import get_budget_settings

    cfg = {
        "user_id": "user-1",
        "daily_cap_usd": Decimal("100.00"),
        "default_task_cap_usd": None,
        "unattended_cash_daily_cap_usd": Decimal("2.00"),
        "timezone": "Asia/Shanghai",
        "configured": True,
    }
    db_ctx, _ = _make_db_conn_ctx([])

    monkeypatch.delenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", raising=False)
    get_dalton_config.cache_clear()
    with (
        patch("src.dalton.budget.service.get_db_connection", db_ctx),
        patch(
            "src.dalton.budget.service.resolve_user_budget_config",
            new=AsyncMock(return_value=cfg),
        ),
        patch(
            "src.dalton.budget.service.list_task_caps",
            new=AsyncMock(return_value=[]),
        ),
    ):
        out_off = await get_budget_settings("user-1")
    assert out_off["unattended_cash_fallback_enabled"] is False

    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "1")
    get_dalton_config.cache_clear()
    with (
        patch("src.dalton.budget.service.get_db_connection", db_ctx),
        patch(
            "src.dalton.budget.service.resolve_user_budget_config",
            new=AsyncMock(return_value=cfg),
        ),
        patch(
            "src.dalton.budget.service.list_task_caps",
            new=AsyncMock(return_value=[]),
        ),
    ):
        out_on = await get_budget_settings("user-1")
    assert out_on["unattended_cash_fallback_enabled"] is True
    get_dalton_config.cache_clear()
