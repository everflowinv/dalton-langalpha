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
    """Subagent fallback aligns QUOTA_FALLBACK_REASONS and switches to deepseek-flash only for unattended turns within cap."""
    assert QUOTA_FALLBACK_REASONS == QUOTA_OR_AUTH_REASONS

    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "1")
    get_dalton_config.cache_clear()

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
async def test_execution_summary_first_line_includes_model_and_charge_usd():
    """Result excerpt and delivery text first line state DeepSeek-V4.1-Flash and exact USD charge."""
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
            "src.dalton.budget.service.get_run_charge_usd",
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
