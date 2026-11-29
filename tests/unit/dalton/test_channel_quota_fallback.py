"""Unit tests for single-turn $0 subscription quota fallback on channel human chats.

Covers:
1. Independent switch ``DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED`` (Everflow default ON,
   Core default OFF, gated by ``CapabilityId.CHANNEL_GATEWAY`` and per-channel caps).
2. Trusted server-side channel human chat turn classification (``is_channel_chat_turn``,
   ``resolve_quota_fallback_scope``) and anti-spoofing via ``from_service`` / ``X-Service-Token``.
3. Plain-text Chinese first-line notice formatting (no Markdown, omits recovery time when
   unavailable, idempotent prepending on line 1).
4. Pre-dispatch switching across Feishu / WeChat / Discord, negative cases (web turn,
   spoofed client, switch OFF, all candidates cooled down -> original error / no cash).
5. Mid-turn switching in ``ModelResilienceMiddleware.awrap_model_call`` on cooldown or
   terminal quota refusal, multi-step stickiness, transient 5xx/network/plain-429 staying
   on primary retry without switching, and total exhaustion raising original error.
6. Thread saved model (``conversation_threads.llm_model``) preserved unchanged.
7. Notice surfacing through ``update_inbound_progress`` and ``resolve_channel_fallback_text``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from starlette.requests import Request

from src.dalton import settings as dalton_settings_mod
from src.dalton.auth.dispatch import resolve_messaging_service_flags
from src.dalton.channels.deliverable_text import resolve_channel_fallback_text
from src.dalton.database import channel_gateway as cg_db
from src.dalton.llm import unattended_fallback as uf
from src.dalton.services import automation_subscription_fallback as auto_fb_mod
from src.dalton.services import automation_thread_model as auto_tm_mod
from src.dalton.services.team_model_catalog.snapshot import RouteFingerprint
from src.dalton.settings import is_channel_quota_fallback_enabled
from src.llms.provider_errors import ProviderRefusal
from src.ptc_agent.agent.middleware.model_resilience import (
    ModelResilienceMiddleware,
    _RemoteQuotaExhaustedError,
)
from src.server.app.threads import messaging as threads_messaging
from src.server.services.llm import thread_model as thread_model_mod
from src.server.services.llm import user_models
from src.server.services.oauth_health import OAuthRefreshUnavailable
from src.server.services.runs import finalization as runs_finalization


def _make_dalton_config_with_pool(pool: list[str], *, tz: str = "Asia/Shanghai") -> Any:
    return dalton_settings_mod.DaltonConfig(
        timezone=tz,
        internal_llm=dalton_settings_mod.DaltonInternalLLMConfig(allowed_models=list(pool)),
    )


class _FakeOAuthClient:
    """Minimal chat-model client stub with OAuth billing metadata."""

    def __init__(self, name: str, *, billing_type: str = "oauth", provider: str = "claude-oauth") -> None:
        self.model = name
        self.metadata = {
            "manifest_model": name,
            "catalog_model": name,
            "billing_type": billing_type,
            "pricing_provider": provider,
        }
        self._call_metadata = dict(self.metadata)


class _FakeModelRequest:
    """Minimal ModelRequest double compatible with ModelResilienceMiddleware."""

    def __init__(self, model: Any, messages: list[Any] | None = None) -> None:
        self.model = model
        self.messages = list(messages or [])
        self.model_settings: dict[str, Any] = {}
        self.system_message = None

    def override(self, **kwargs: Any) -> _FakeModelRequest:
        clone = _FakeModelRequest(kwargs.get("model", self.model), kwargs.get("messages", self.messages))
        clone.model_settings = dict(self.model_settings)
        clone.system_message = kwargs.get("system_message", self.system_message)
        return clone


class _QuotaRefusalError(RuntimeError):
    def __init__(self, msg: str, *, status_code: int = 429, refusal: ProviderRefusal | None = None, expires_at: float | None = None) -> None:
        super().__init__(msg)
        self.status_code = status_code
        if refusal is not None:
            self.provider_refusal = refusal
        if expires_at is not None:
            self.expires_at = expires_at


class _TransientHttpError(RuntimeError):
    def __init__(self, msg: str, *, status_code: int = 502) -> None:
        super().__init__(msg)
        self.status_code = status_code


def _make_starlette_request(headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/threads/messages",
        "headers": raw_headers,
        "client": ("203.0.113.10", 54321),
    }
    return Request(scope)


# ---------------------------------------------------------------------------
# 1. Switch defaults & dual-mode profile / capability gating
# ---------------------------------------------------------------------------


def test_channel_quota_fallback_switch_everflow_default_on_core_default_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", raising=False)
    monkeypatch.delenv("DALTON_CAP_CHANNEL_GATEWAY", raising=False)
    monkeypatch.delenv("DALTON_CAP_CHANNEL_FEISHU", raising=False)
    monkeypatch.delenv("DALTON_PROFILE", raising=False)

    # Everflow profile (APP_ENV=dalton and APP_ENV="") -> default ON
    monkeypatch.setenv("APP_ENV", "dalton")
    assert is_channel_quota_fallback_enabled() is True
    assert is_channel_quota_fallback_enabled(platform="feishu") is True
    assert is_channel_quota_fallback_enabled(platform="weixin") is True
    assert is_channel_quota_fallback_enabled(platform="discord") is True

    monkeypatch.setenv("APP_ENV", "")
    assert is_channel_quota_fallback_enabled() is True

    # Explicit OFF on Everflow
    monkeypatch.setenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", "0")
    assert is_channel_quota_fallback_enabled() is False

    # Capability gate disables channel fallback even if env var is 1
    monkeypatch.setenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", "1")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "0")
    assert is_channel_quota_fallback_enabled() is False

    # Per-channel capability gate disables only that platform
    monkeypatch.delenv("DALTON_CAP_CHANNEL_GATEWAY", raising=False)
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "0")
    assert is_channel_quota_fallback_enabled(platform="feishu") is False
    assert is_channel_quota_fallback_enabled(platform="weixin") is True
    assert is_channel_quota_fallback_enabled(platform="discord") is True

    # Core profile -> default OFF
    monkeypatch.delenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", raising=False)
    monkeypatch.delenv("DALTON_CAP_CHANNEL_FEISHU", raising=False)
    monkeypatch.setenv("APP_ENV", "core")
    assert is_channel_quota_fallback_enabled() is False

    # Core profile with CHANNEL_GATEWAY enabled still defaults OFF until explicit toggle
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "1")
    assert is_channel_quota_fallback_enabled() is False

    monkeypatch.setenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", "1")
    assert is_channel_quota_fallback_enabled() is True


# ---------------------------------------------------------------------------
# 2. Trusted marker & anti-spoofing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("platform", ["feishu", "weixin", "discord"])
def test_trusted_channel_chat_turn_requires_from_service_and_rejects_client_spoof(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.delenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", raising=False)
    monkeypatch.delenv("DALTON_UNATTENDED_QUOTA_FALLBACK_ENABLED", raising=False)

    req = SimpleNamespace(platform=platform, query_type="normal", origin=None)

    # Trusted gateway call (from_service=True) -> admitted as channel_chat
    assert uf.is_channel_chat_turn(req, from_service=True) is True
    assert uf.resolve_quota_fallback_scope(req, from_service=True) == "channel_chat"

    # Client spoofing platform="feishu"/"weixin"/"discord" without service token -> rejected
    assert uf.is_channel_chat_turn(req, from_service=False) is False
    assert uf.resolve_quota_fallback_scope(req, from_service=False) is None

    # Omitted from_service (None) fails closed -> rejected
    assert uf.is_channel_chat_turn(req, from_service=None) is False
    assert uf.resolve_quota_fallback_scope(req, from_service=None) is None


def test_web_and_unattended_turns_not_classified_as_channel_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.delenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", raising=False)

    for web_plat in ("web", "market_view", "market_view:AAPL", None, ""):
        req = SimpleNamespace(platform=web_plat, query_type="normal", origin=None)
        assert uf.is_channel_chat_turn(req, from_service=True) is False
        assert uf.is_channel_chat_turn(req, from_service=False) is False

    # Automation / unwatched / report-back turns are unattended, never channel_chat
    auto_req = SimpleNamespace(
        platform="feishu",
        query_type="normal",
        origin=SimpleNamespace(type="automation"),
    )
    assert uf.is_channel_chat_turn(auto_req, from_service=True) is False
    assert uf.is_unattended_turn(auto_req, from_service=True) is True


def test_messaging_service_flags_prevent_browser_spoofing_in_supabase_and_local_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    valid_token = "svc-token-0123456789abcdef0123456789abcdef"
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", valid_token)
    monkeypatch.setattr(threads_messaging, "_get_service_token", lambda: valid_token)

    # Simulate browser forging platform="feishu" without valid X-Service-Token
    browser_req = _make_starlette_request({"Authorization": "Bearer user-jwt"})
    wrong_token_req = _make_starlette_request({"X-Service-Token": "forged-token-0123456789abcdef0123"})
    gateway_req = _make_starlette_request({"X-Service-Token": valid_token, "X-User-Id": "u1"})

    # Test under local auth mode
    monkeypatch.setenv("HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    for bad_req in (browser_req, wrong_token_req):
        is_int = threads_messaging._is_service_request(bad_req)
        from_svc, _ = resolve_messaging_service_flags(
            is_internal=is_int,
            is_dispatch=False,
            sent_token=bad_req.headers.get("X-Service-Token", ""),
            configured_token=valid_token,
        )
        assert from_svc is False
        spoof_body = SimpleNamespace(platform="feishu", query_type="normal", origin=None)
        assert uf.is_channel_chat_turn(spoof_body, from_service=from_svc) is False

    gw_int = threads_messaging._is_service_request(gateway_req)
    gw_from_svc, _ = resolve_messaging_service_flags(
        is_internal=gw_int,
        is_dispatch=False,
        sent_token=gateway_req.headers.get("X-Service-Token", ""),
        configured_token=valid_token,
    )
    assert gw_from_svc is True
    gw_body = SimpleNamespace(platform="feishu", query_type="normal", origin=None)
    assert uf.is_channel_chat_turn(gw_body, from_service=gw_from_svc) is True


# ---------------------------------------------------------------------------
# 3. Plain-text Chinese first-line notice formatting
# ---------------------------------------------------------------------------


def test_format_channel_quota_fallback_notice_plain_text_with_and_without_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        lambda: _make_dalton_config_with_pool([], tz="Asia/Shanghai"),
    )
    now = datetime(2026, 11, 29, 4, 0, tzinfo=timezone.utc)  # 12:00 HKT
    reset_same_day = datetime(2026, 11, 29, 6, 30, tzinfo=timezone.utc)  # 14:30 HKT

    notice = uf.format_channel_quota_fallback_notice(
        original_model="claude-opus-5-5-oauth",
        fallback_model="gemini-4-hydrogen-high-oauth",
        reset_at=reset_same_day,
        now=now,
    )
    assert notice.startswith("（注：")
    assert notice.endswith("）")
    assert "订阅额度冷却中" in notice
    assert "预计 14:30 恢复" in notice
    assert "代答" in notice
    # Strictly plain text — no Markdown markup
    for md_ch in ("*", "_", "`", "#", ">"):
        assert md_ch not in notice

    # Without reset_at -> recovery clause omitted
    notice_no_reset = uf.format_channel_quota_fallback_notice(
        original_model="claude-opus-5-5-oauth",
        fallback_model="gemini-4-hydrogen-high-oauth",
        reset_at=None,
        now=now,
    )
    assert "订阅额度冷却中" in notice_no_reset
    assert "预计" not in notice_no_reset
    assert "代答" in notice_no_reset

    # Idempotent first-line prepending
    delivered = resolve_channel_fallback_text(
        extracted_text="苹果三季度营收符合预期。",
        saw_business_tool_call=False,
        sent_to_current_count=0,
        channel_fallback_notice=notice,
    )
    lines = delivered.splitlines()
    assert lines[0] == notice
    assert lines[1] == "苹果三季度营收符合预期。"
    assert uf.prepend_channel_fallback_notice(notice, delivered) == delivered


# ---------------------------------------------------------------------------
# 4. Pre-dispatch switching for Feishu / WeChat / Discord vs Web / OFF / All-cooled
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["feishu", "weixin", "discord"])
async def test_pre_dispatch_channel_chat_switches_in_oauth_pool_with_first_line_notice(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", "1")
    monkeypatch.delenv("DALTON_CAP_CHANNEL_GATEWAY", raising=False)
    monkeypatch.delenv("DALTON_CAP_CHANNEL_FEISHU", raising=False)
    monkeypatch.delenv("DALTON_CAP_CHANNEL_WEIXIN", raising=False)
    monkeypatch.delenv("DALTON_CAP_CHANNEL_DISCORD", raising=False)

    pool = [
        "gemini-4-hydrogen-high-oauth",
        "gpt-6.2-sol-oauth",
    ]
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        lambda: _make_dalton_config_with_pool(pool),
    )
    monkeypatch.setattr(
        uf,
        "is_verified_system_subscription_model",
        lambda m: m.endswith("-oauth"),
    )

    reset_at = datetime(2026, 11, 29, 8, 15, tzinfo=timezone.utc)

    async def _fake_get_pref(uid: str) -> dict[str, Any]:
        return {"preferred_model": "claude-opus-5-5-oauth"}

    monkeypatch.setattr(user_models, "get_model_preference", _fake_get_pref)

    async def _fake_inspect(uid: str, model: str, **kwargs: Any) -> uf.SubscriptionAvailability:
        if model == "claude-opus-5-5-oauth":
            return uf.SubscriptionAvailability(
                available=False,
                kind="quota_cooldown",
                refusal_code="plan_limit",
                provider="claude-oauth",
                reset_at=reset_at,
                cooldown_key="dalton:quota_exhausted:u1:claude-oauth:model:claude-opus-5-5-oauth",
                model_name=model,
            )
        return uf.SubscriptionAvailability(available=True, model_name=model)

    monkeypatch.setattr(uf, "inspect_subscription_availability", _fake_inspect)

    async def _fake_acquire(**kwargs: Any) -> uf.FallbackAdmissionResult:
        cand = kwargs["candidate_model"]
        return uf.FallbackAdmissionResult(
            admitted=True,
            model_name=cand,
            billing="oauth",
            route=RouteFingerprint(
                model_key=cand,
                provider="antigravity-oauth",
                model_id=cand,
                bound_base_url="https://antigravity.example",
                key_fingerprint="fp-1",
                billing="oauth",
            ),
        )

    monkeypatch.setattr(uf, "acquire_fallback_candidate_live", _fake_acquire)

    resolved_models: list[str | None] = []

    async def _fake_resolve(model_name: str | None, **kwargs: Any) -> Any:
        resolved_models.append(model_name)
        return SimpleNamespace(
            llm=SimpleNamespace(name=model_name or "claude-opus-5-5-oauth"),
            llm_client=_FakeOAuthClient(model_name or "claude-opus-5-5-oauth"),
        )

    req = SimpleNamespace(
        platform=platform,
        query_type="normal",
        origin=None,
        hitl_response=None,
        llm_model=None,
        llm_model_system_only=False,
        reasoning_effort=None,
        fast_mode=None,
    )
    records: list[dict[str, Any]] = []
    cfg = await auto_tm_mod.resolve_turn_config_with_automation_inheritance(
        user_id="user-1",
        thread_id="thread-1",
        request=req,
        requested_model=None,
        held_model="claude-opus-5-5-oauth",
        from_service=True,
        is_server_retry=False,
        retry_of_run_id=None,
        payer_user_id="user-1",
        resolve=_fake_resolve,
        on_fallback=records.append,
    )

    assert cfg.llm.name == "gemini-4-hydrogen-high-oauth"
    assert resolved_models == ["gemini-4-hydrogen-high-oauth"]
    assert len(records) == 1
    rec = records[0]
    assert rec["scope"] == "channel_chat"
    assert rec["platform"] == platform
    assert rec["original_model"] == "claude-opus-5-5-oauth"
    assert rec["fallback_model"] == "gemini-4-hydrogen-high-oauth"
    assert rec["notice"].startswith("（注：")
    assert "订阅额度冷却中" in rec["notice"]
    assert "代答" in rec["notice"]
    for md_ch in ("*", "_", "`", "#", ">"):
        assert md_ch not in rec["notice"]

    # Controller attached for mid-turn continuity and finalization notice persistence
    ctrl = getattr(cfg, "_dalton_channel_quota_fallback", None)
    assert isinstance(ctrl, uf.ChannelTurnQuotaFallbackController)
    assert ctrl.current_notice() == rec["notice"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name,platform,from_service,switch_val",
    [
        ("web_turn", "web", False, "1"),
        ("web_turn_even_if_service", "web", True, "1"),
        ("spoofed_feishu_from_browser", "feishu", False, "1"),
        ("spoofed_weixin_from_browser", "weixin", False, "1"),
        ("spoofed_discord_from_browser", "discord", False, "1"),
        ("switch_off_feishu", "feishu", True, "0"),
        ("switch_off_weixin", "weixin", True, "0"),
        ("switch_off_discord", "discord", True, "0"),
    ],
)
async def test_pre_dispatch_no_switch_on_web_spoof_or_switch_off(
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    platform: str,
    from_service: bool,
    switch_val: str,
) -> None:
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", switch_val)
    monkeypatch.setenv("DALTON_UNATTENDED_QUOTA_FALLBACK_ENABLED", "0")

    inspect_spy = create_autospec(uf.inspect_subscription_availability)
    monkeypatch.setattr(uf, "inspect_subscription_availability", inspect_spy)
    monkeypatch.setattr(
        thread_model_mod,
        "model_resolves",
        lambda prefs, m: True,
    )

    async def _fake_get_pref(uid: str) -> dict[str, Any]:
        return {"preferred_model": "claude-opus-5-5-oauth"}

    monkeypatch.setattr(user_models, "get_model_preference", _fake_get_pref)

    async def _fake_resolve(model_name: str | None, **kwargs: Any) -> Any:
        return SimpleNamespace(
            llm=SimpleNamespace(name=model_name or "claude-opus-5-5-oauth"),
            llm_client=_FakeOAuthClient(model_name or "claude-opus-5-5-oauth"),
        )

    req = SimpleNamespace(
        platform=platform,
        query_type="normal",
        origin=None,
        hitl_response=None,
        llm_model=None,
        llm_model_system_only=False,
        reasoning_effort=None,
        fast_mode=None,
    )
    records: list[dict[str, Any]] = []
    cfg = await auto_tm_mod.resolve_turn_config_with_automation_inheritance(
        user_id="user-1",
        thread_id="thread-1",
        request=req,
        requested_model=None,
        held_model="claude-opus-5-5-oauth",
        from_service=from_service,
        is_server_retry=False,
        retry_of_run_id=None,
        payer_user_id="user-1",
        resolve=_fake_resolve,
        on_fallback=records.append,
    )

    assert cfg.llm.name == "claude-opus-5-5-oauth", case_name
    assert records == [], case_name
    assert getattr(cfg, "_dalton_channel_quota_fallback", None) is None, case_name
    assert inspect_spy.await_count == 0, case_name


@pytest.mark.asyncio
async def test_pre_dispatch_all_oauth_candidates_cooled_never_falls_to_cash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", "1")
    # Even if a cash model sits in pool, it must be strictly excluded!
    pool = ["gemini-4-hydrogen-high-oauth", "gpt-6.2-sol-oauth", "deepseek-flash"]
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        lambda: _make_dalton_config_with_pool(pool),
    )
    monkeypatch.setattr(
        uf,
        "is_verified_system_subscription_model",
        lambda m: m.endswith("-oauth"),
    )
    monkeypatch.setattr(thread_model_mod, "model_resolves", lambda prefs, m: True)

    async def _fake_get_pref(uid: str) -> dict[str, Any]:
        return {
            "preferred_model": "claude-opus-5-5-oauth",
            "fallback_models": ["deepseek-flash"],
        }

    monkeypatch.setattr(user_models, "get_model_preference", _fake_get_pref)

    async def _all_cooled(uid: str, model: str, **kwargs: Any) -> uf.SubscriptionAvailability:
        return uf.SubscriptionAvailability(
            available=False,
            kind="quota_cooldown",
            refusal_code="plan_limit",
            provider="oauth",
            model_name=model,
        )

    monkeypatch.setattr(uf, "inspect_subscription_availability", _all_cooled)

    attempted_admissions: list[str] = []

    async def _deny_all(**kwargs: Any) -> uf.FallbackAdmissionResult:
        attempted_admissions.append(kwargs["candidate_model"])
        return uf.FallbackAdmissionResult(
            admitted=False,
            model_name=kwargs["candidate_model"],
            reason="plan_limit",
        )

    monkeypatch.setattr(uf, "acquire_fallback_candidate_live", _deny_all)

    resolved_models: list[str | None] = []

    async def _fake_resolve(model_name: str | None, **kwargs: Any) -> Any:
        resolved_models.append(model_name)
        return SimpleNamespace(
            llm=SimpleNamespace(name=model_name or "claude-opus-5-5-oauth"),
            llm_client=_FakeOAuthClient(model_name or "claude-opus-5-5-oauth"),
        )

    req = SimpleNamespace(
        platform="feishu",
        query_type="normal",
        origin=None,
        hitl_response=None,
        llm_model=None,
        llm_model_system_only=False,
        reasoning_effort=None,
        fast_mode=None,
    )
    records: list[dict[str, Any]] = []
    cfg = await auto_tm_mod.resolve_turn_config_with_automation_inheritance(
        user_id="user-1",
        thread_id="thread-1",
        request=req,
        requested_model=None,
        held_model="claude-opus-5-5-oauth",
        from_service=True,
        is_server_retry=False,
        retry_of_run_id=None,
        payer_user_id="user-1",
        resolve=_fake_resolve,
        on_fallback=records.append,
    )

    # Cash model was never even considered for admission or resolution
    assert "deepseek-flash" not in attempted_admissions
    assert "deepseek-flash" not in resolved_models
    assert records == []
    assert cfg.llm.name == "claude-opus-5-5-oauth"


# ---------------------------------------------------------------------------
# 5. Mid-turn ModelResilienceMiddleware switching vs transient retry vs exhausted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["feishu", "weixin", "discord"])
async def test_mid_turn_terminal_quota_refusal_switches_in_oauth_pool_and_stays_sticky(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    pool = ["gemini-4-hydrogen-high-oauth", "gpt-6.2-sol-oauth"]
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        lambda: _make_dalton_config_with_pool(pool),
    )
    monkeypatch.setattr(
        uf,
        "is_verified_system_subscription_model",
        lambda m: m.endswith("-oauth"),
    )

    primary_client = _FakeOAuthClient("claude-opus-5-5-oauth", provider="claude-oauth")
    cand_client = _FakeOAuthClient("gemini-4-hydrogen-high-oauth", provider="antigravity-oauth")

    async def _fake_acquire(**kwargs: Any) -> uf.FallbackAdmissionResult:
        return uf.FallbackAdmissionResult(
            admitted=True,
            model_name=kwargs["candidate_model"],
            billing="oauth",
            route=RouteFingerprint(
                model_key=kwargs["candidate_model"],
                provider="antigravity-oauth",
                model_id=kwargs["candidate_model"],
                bound_base_url="https://antigravity.example",
                key_fingerprint="fp-2",
                billing="oauth",
            ),
        )

    async def _fake_build(model_name: str) -> Any:
        return cand_client if model_name == "gemini-4-hydrogen-high-oauth" else None

    controller = uf.ChannelTurnQuotaFallbackController(
        user_id="user-1",
        payer_user_id="user-1",
        platform=platform,
        original_model="claude-opus-5-5-oauth",
        acquire_candidate_fn=_fake_acquire,
        resolve_client_fn=_fake_build,
    )
    mw = ModelResilienceMiddleware(
        primary_name="claude-opus-5-5-oauth",
        primary_client=primary_client,
        fallbacks=[],
        max_retries=2,
        initial_delay=0.0,
        max_delay=0.0,
        jitter=False,
        channel_quota_fallback=controller,
    )

    reset_dt = datetime(2026, 11, 29, 9, 0, tzinfo=timezone.utc)
    calls: list[str] = []

    async def _handler(req: Any) -> Any:
        m = req.model.model
        calls.append(m)
        if m == "claude-opus-5-5-oauth":
            raise _QuotaRefusalError(
                "Subscription quota exhausted",
                status_code=429,
                refusal=ProviderRefusal("plan_limit", until=reset_dt),
                expires_at=reset_dt.timestamp(),
            )
        return SimpleNamespace(result=[AIMessage(content="这是代答回复正文。")])

    req1 = _FakeModelRequest(primary_client)
    res1 = await mw.awrap_model_call(req1, _handler)
    assert res1.result[0].content == "这是代答回复正文。"
    assert calls == ["claude-opus-5-5-oauth", "gemini-4-hydrogen-high-oauth"]
    assert controller.active_record is not None
    assert controller.active_record["scope"] == "channel_chat"
    assert controller.active_record["platform"] == platform
    assert controller.active_record["original_model"] == "claude-opus-5-5-oauth"
    assert controller.active_record["fallback_model"] == "gemini-4-hydrogen-high-oauth"
    notice = controller.current_notice()
    assert notice is not None and notice.startswith("（注：")
    assert "订阅额度冷却中" in notice and "代答" in notice

    # Second step in the same turn stays on active fallback candidate without re-hitting primary
    req2 = _FakeModelRequest(primary_client)
    res2 = await mw.awrap_model_call(req2, _handler)
    assert res2.result[0].content == "这是代答回复正文。"
    assert calls == [
        "claude-opus-5-5-oauth",
        "gemini-4-hydrogen-high-oauth",
        "gemini-4-hydrogen-high-oauth",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: _TransientHttpError("Bad Gateway", status_code=502),
        lambda: _TransientHttpError("Service Unavailable", status_code=503),
        lambda: ConnectionError("connection reset by peer"),
        lambda: TimeoutError("upstream read timed out"),
        lambda: _QuotaRefusalError("Too many requests", status_code=429, refusal=ProviderRefusal("rate_limited")),
        lambda: OAuthRefreshUnavailable("claude-oauth", "temporary network blip"),
    ],
)
async def test_mid_turn_transient_errors_retry_primary_and_never_switch(
    monkeypatch: pytest.MonkeyPatch,
    exc_factory: Any,
) -> None:
    pool = ["gemini-4-hydrogen-high-oauth"]
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        lambda: _make_dalton_config_with_pool(pool),
    )
    monkeypatch.setattr(uf, "is_verified_system_subscription_model", lambda m: m.endswith("-oauth"))

    primary_client = _FakeOAuthClient("claude-opus-5-5-oauth", provider="claude-oauth")
    acquire_spy = create_autospec(uf.acquire_fallback_candidate_live)

    controller = uf.ChannelTurnQuotaFallbackController(
        user_id="user-1",
        payer_user_id="user-1",
        platform="feishu",
        original_model="claude-opus-5-5-oauth",
        acquire_candidate_fn=acquire_spy,
    )
    mw = ModelResilienceMiddleware(
        primary_name="claude-opus-5-5-oauth",
        primary_client=primary_client,
        fallbacks=[],
        max_retries=2,
        initial_delay=0.0,
        max_delay=0.0,
        jitter=False,
        channel_quota_fallback=controller,
    )

    calls: list[str] = []

    async def _failing_handler(req: Any) -> Any:
        calls.append(req.model.model)
        raise exc_factory()

    with pytest.raises(Exception):
        await mw.awrap_model_call(_FakeModelRequest(primary_client), _failing_handler)

    # Only primary was called; fallback admission was never invoked
    assert all(c == "claude-opus-5-5-oauth" for c in calls)
    assert acquire_spy.await_count == 0
    assert controller.active_record is None


@pytest.mark.asyncio
async def test_mid_turn_all_candidates_cooled_raises_original_quota_error_not_cash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = ["gemini-4-hydrogen-high-oauth", "deepseek-flash"]
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        lambda: _make_dalton_config_with_pool(pool),
    )
    monkeypatch.setattr(uf, "is_verified_system_subscription_model", lambda m: m.endswith("-oauth"))

    primary_client = _FakeOAuthClient("claude-opus-5-5-oauth", provider="claude-oauth")

    async def _all_denied(**kwargs: Any) -> uf.FallbackAdmissionResult:
        return uf.FallbackAdmissionResult(
            admitted=False,
            model_name=kwargs["candidate_model"],
            reason="plan_limit",
        )

    controller = uf.ChannelTurnQuotaFallbackController(
        user_id="user-1",
        payer_user_id="user-1",
        platform="discord",
        original_model="claude-opus-5-5-oauth",
        acquire_candidate_fn=_all_denied,
    )
    mw = ModelResilienceMiddleware(
        primary_name="claude-opus-5-5-oauth",
        primary_client=primary_client,
        fallbacks=[],
        max_retries=1,
        initial_delay=0.0,
        max_delay=0.0,
        jitter=False,
        channel_quota_fallback=controller,
    )

    reset_dt = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
    orig_err = _RemoteQuotaExhaustedError(
        "claude-opus-5-5-oauth 的订阅额度已用完",
        429,
        expires_at=reset_dt.timestamp(),
        provider_refusal=ProviderRefusal("plan_limit", until=reset_dt),
    )

    async def _handler(req: Any) -> Any:
        raise orig_err

    with pytest.raises(_RemoteQuotaExhaustedError, match="claude-opus-5-5-oauth"):
        await mw.awrap_model_call(_FakeModelRequest(primary_client), _handler)

    assert controller.active_record is None


@pytest.mark.asyncio
async def test_mid_turn_web_turn_without_controller_never_switches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary_client = _FakeOAuthClient("claude-opus-5-5-oauth", provider="claude-oauth")
    mw = ModelResilienceMiddleware(
        primary_name="claude-opus-5-5-oauth",
        primary_client=primary_client,
        fallbacks=[("gemini-4-hydrogen-high-oauth", _FakeOAuthClient("gemini-4-hydrogen-high-oauth"))],
        max_retries=1,
        initial_delay=0.0,
        max_delay=0.0,
        jitter=False,
        channel_quota_fallback=None,
    )

    calls: list[str] = []

    async def _handler(req: Any) -> Any:
        calls.append(req.model.model)
        raise _QuotaRefusalError(
            "Subscription quota exhausted",
            status_code=429,
            refusal=ProviderRefusal("plan_limit"),
        )

    with pytest.raises(_QuotaRefusalError):
        await mw.awrap_model_call(_FakeModelRequest(primary_client), _handler)

    assert calls == ["claude-opus-5-5-oauth"]


# ---------------------------------------------------------------------------
# 6. Thread saved model preserved & notice surfaced via finalization / progress
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_channel_fallback_does_not_overwrite_thread_saved_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.server.handlers.chat import request_prep

    write_spy = create_autospec(request_prep.remember_thread_llm_model)
    monkeypatch.setattr(request_prep, "remember_thread_llm_model", write_spy)

    # Channel fallback clears named_model -> keep_named_model performs zero writes
    await request_prep.keep_named_model("thread-1", None)
    assert write_spy.await_count == 0

    # Automation thread-model persistence helper also skips any run with subscription_fallback
    assert (
        auto_tm_mod.resolve_automation_thread_model_to_remember(
            request=SimpleNamespace(query_type="normal", retry_of_run_id=None),
            effective_model="gemini-4-hydrogen-high-oauth",
            run_metadata={
                "automation_execution_id": "exec-1",
                "thread_strategy": "new",
                "subscription_fallback": {
                    "scope": "channel_chat",
                    "original_model": "claude-opus-5-5-oauth",
                    "fallback_model": "gemini-4-hydrogen-high-oauth",
                },
            },
            from_server=True,
            is_shared=False,
            turn_index=0,
        )
        is None
    )


@pytest.mark.asyncio
async def test_finalization_persists_mid_turn_channel_fallback_record_and_run_end_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = uf.ChannelTurnQuotaFallbackController(
        user_id="user-1",
        platform="weixin",
        original_model="claude-opus-5-5-oauth",
    )
    controller.record_switch_succeeded(
        cand_name="gemini-4-hydrogen-high-oauth",
        cand_client=_FakeOAuthClient("gemini-4-hydrogen-high-oauth"),
        record={
            "scope": "channel_chat",
            "platform": "weixin",
            "original_model": "claude-opus-5-5-oauth",
            "fallback_model": "gemini-4-hydrogen-high-oauth",
            "reason": "plan_limit",
            "notice": "（注：Claude Opus 5.5 订阅额度冷却中，预计 14:30 恢复，本条由 Gemini 4 Hydrogen High 代答）",
        },
    )
    monkeypatch.setattr(
        runs_finalization,
        "_turn_images",
        create_autospec(runs_finalization._turn_images, return_value={}),
    )
    monkeypatch.setattr(
        runs_finalization,
        "_producer_record",
        create_autospec(runs_finalization._producer_record, return_value=None),
    )

    meta: dict[str, Any] = {
        "user_id": "user-1",
        "start_time": 0.0,
        "channel_quota_fallback": controller,
    }
    outcome = await runs_finalization.assemble_finalize_artifacts(
        ("thread-1", str(uuid4())),
        metadata=meta,
        status="completed",
        phase="complete",
        interrupt_reason=None,
        pause_message=None,
        error=None,
        handler=None,
        cancelled_by_user=False,
        workspace_id="ws-1",
        recorded_as="user-1",
        stop_events=None,
        exc=None,
    )

    assert outcome.metadata["subscription_fallback"]["scope"] == "channel_chat"
    assert outcome.metadata["subscription_fallback"]["platform"] == "weixin"
    assert (
        meta["persisted_channel_fallback_notice"]
        == "（注：Claude Opus 5.5 订阅额度冷却中，预计 14:30 恢复，本条由 Gemini 4 Hydrogen High 代答）"
    )


@pytest.mark.asyncio
async def test_update_inbound_progress_returns_channel_fallback_notice_only_when_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_uuid = str(uuid4())
    notice_text = "（注：Claude Opus 5.5 订阅额度冷却中，预计 15:00 恢复，本条由 Gemini 4 Hydrogen High 代答）"

    class _FakeCursor:
        def __init__(self, fb_meta: dict[str, Any] | None) -> None:
            self._fb_meta = fb_meta
            self._one: dict[str, Any] | None = None

        async def __aenter__(self) -> _FakeCursor:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def execute(self, sql: str, params: Any = ()) -> None:
            norm = " ".join(sql.split()).upper()
            self._one = None
            if "SELECT EXISTS (" in norm and "STATUS = 'IN_FLIGHT'" in norm:
                self._one = {"in_flight": False}
            elif "SELECT EXISTS (" in norm and "STATUS = 'UNKNOWN'" in norm:
                self._one = {"has_unknown_text": False}
            elif "AS CNT" in norm:
                self._one = {"cnt": 0}
            elif "HAS_DELIVERED_CURRENT_AGENT_SEND" in norm:
                self._one = {
                    "has_delivered_current_agent_send": False,
                    "has_delivered_current_files_only": False,
                    "has_failed_current_agent_send": False,
                    "has_unresolved_current_agent_send_images": False,
                    "unresolved_current_agent_sends": [],
                }
            elif "METADATA -> 'SUBSCRIPTION_FALLBACK'" in norm:
                self._one = {"subscription_fallback": self._fb_meta}

        async def fetchone(self) -> dict[str, Any] | None:
            return self._one

    class _FakeTx:
        async def __aenter__(self) -> _FakeTx:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

    class _FakeConn:
        def __init__(self, fb_meta: dict[str, Any] | None) -> None:
            self._fb_meta = fb_meta

        def transaction(self) -> _FakeTx:
            return _FakeTx()

        def cursor(self, **kwargs: Any) -> _FakeCursor:
            return _FakeCursor(self._fb_meta)

    res_with = await cg_db._update_inbound_progress_once(
        run_id=run_uuid,
        conn=_FakeConn({"scope": "channel_chat", "notice": notice_text}),
    )
    assert res_with["channel_fallback_notice"] == notice_text

    # Unattended fallback notice must NOT leak into channel_fallback_notice
    res_unattended = await cg_db._update_inbound_progress_once(
        run_id=run_uuid,
        conn=_FakeConn({"original_model": "x", "notice": "unattended notice"}),
    )
    assert "channel_fallback_notice" not in res_unattended

    # Normal turn without fallback omits the key completely
    res_plain = await cg_db._update_inbound_progress_once(
        run_id=run_uuid,
        conn=_FakeConn(None),
    )
    assert "channel_fallback_notice" not in res_plain


@pytest.mark.asyncio
async def test_resolve_ptc_turn_llm_config_honors_from_server_for_channel_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", "1")
    monkeypatch.setenv("DALTON_UNATTENDED_QUOTA_FALLBACK_ENABLED", "0")

    called_channel_platforms: list[str | None] = []

    async def _fake_resolve_auto(*args: Any, **kwargs: Any) -> tuple[Any, dict[str, Any] | None]:
        called_channel_platforms.append(kwargs.get("channel_platform"))
        return SimpleNamespace(llm=SimpleNamespace(name="gemini-4-hydrogen-high-oauth")), {
            "scope": "channel_chat",
            "platform": kwargs.get("channel_platform"),
            "original_model": "claude-opus-5-5-oauth",
            "fallback_model": "gemini-4-hydrogen-high-oauth",
            "notice": "（注：Claude Opus 5.5 订阅额度冷却中，本条由 Gemini 4 Hydrogen High 代答）",
        }

    async def _fake_resolve_direct(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(llm=SimpleNamespace(name="claude-opus-5-5-oauth"))

    monkeypatch.setattr(auto_fb_mod, "resolve_automation_turn_llm_config", _fake_resolve_auto)
    monkeypatch.setattr(auto_fb_mod, "resolve_llm_config", _fake_resolve_direct)

    req = SimpleNamespace(
        platform="discord",
        query_type="normal",
        origin=None,
        retry_of_run_id=None,
        hitl_response=None,
        llm_model=None,
        llm_model_system_only=False,
        reasoning_effort=None,
        fast_mode=None,
        subagents_enabled=None,
    )

    # Non-service caller (from_server=False) cannot spoof channel fallback
    cfg_untrusted, meta_untrusted = await auto_fb_mod.resolve_ptc_turn_llm_config(
        SimpleNamespace(),
        "user-1",
        req,
        from_server=False,
    )
    assert cfg_untrusted.llm.name == "claude-opus-5-5-oauth"
    assert meta_untrusted is None
    assert called_channel_platforms == []

    # Trusted service caller (from_server=True) enters channel_chat fallback
    cfg_trusted, meta_trusted = await auto_fb_mod.resolve_ptc_turn_llm_config(
        SimpleNamespace(),
        "user-1",
        req,
        from_server=True,
    )
    assert cfg_trusted.llm.name == "gemini-4-hydrogen-high-oauth"
    assert meta_trusted is not None
    assert meta_trusted["subscription_fallback"]["scope"] == "channel_chat"
    assert meta_trusted["subscription_fallback"]["platform"] == "discord"
    assert called_channel_platforms == ["discord"]

