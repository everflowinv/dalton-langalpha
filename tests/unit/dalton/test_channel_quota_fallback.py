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
7. Standalone notice surfacing through ``update_inbound_progress``, ``send_message``, and finalization.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import httpx
import openai
import pytest
from fastapi import HTTPException
from langchain_core.messages import AIMessage
from starlette.requests import Request

from src.config import env as config_env
from src.config import settings as config_settings_mod
from src.dalton import settings as dalton_settings_mod
from src.dalton.auth.dispatch import (
    is_verified_service_token_request,
    resolve_messaging_service_flags,
)
from src.dalton.database import channel_gateway as cg_db
from src.dalton.llm import near_empty_reply as near_empty_mod
from src.dalton.llm import unattended_fallback as uf
from src.dalton.llm.providers.xai_grok.client import classify_xai_error, is_xai_exception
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
from src.server.services.thread_agent import thread_resolver
from src.tools.messaging import build_messaging_tools
from src.tools.messaging import tools as messaging_tools_mod


def _real_thread_resolve_fn() -> Any:
    """Return the real ``resolve`` closure produced by ``thread_resolver`` for ``create_autospec``."""
    return thread_resolver(
        "user-1",
        "thread-1",
        SimpleNamespace(),
        identity=SimpleNamespace(),
        thread=None,
        is_byok=False,
    )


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

    def override(
        self,
        *,
        model: Any = None,
        messages: list[Any] | None = None,
        system_message: Any = None,
        model_settings: dict[str, Any] | None = None,
    ) -> _FakeModelRequest:
        clone = _FakeModelRequest(
            self.model if model is None else model,
            self.messages if messages is None else messages,
        )
        clone.model_settings = (
            dict(self.model_settings) if model_settings is None else dict(model_settings)
        )
        clone.system_message = (
            self.system_message if system_message is None else system_message
        )
        return clone


class _QuotaRefusalError(RuntimeError):
    def __init__(
        self,
        msg: str,
        *,
        status_code: int = 429,
        refusal: ProviderRefusal | None = None,
        expires_at: float | None = None,
        headers: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(msg)
        self.status_code = status_code
        if refusal is not None:
            self.provider_refusal = refusal
        if expires_at is not None:
            self.expires_at = expires_at
        if headers is not None:
            self.response = SimpleNamespace(status_code=status_code, headers=headers)
        if body is not None:
            self.body = body


class _TransientHttpError(RuntimeError):
    def __init__(
        self,
        msg: str,
        *,
        status_code: int = 502,
        headers: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(msg)
        self.status_code = status_code
        if headers is not None:
            self.response = SimpleNamespace(status_code=status_code, headers=headers)
        if body is not None:
            self.body = body


def _make_starlette_request(
    headers: dict[str, str] | None = None,
    *,
    client: tuple[str, int] = ("203.0.113.10", 54321),
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/threads/messages",
        "headers": raw_headers,
        "client": client,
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
def test_trusted_channel_chat_turn_requires_service_token_verified_and_rejects_client_spoof(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.delenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", raising=False)
    monkeypatch.delenv("DALTON_UNATTENDED_QUOTA_FALLBACK_ENABLED", raising=False)

    req = SimpleNamespace(platform=platform, query_type="normal", origin=None)

    # Verified service-token gateway call -> admitted as channel_chat
    assert uf.is_channel_chat_turn(req, service_token_verified=True) is True
    assert (
        uf.resolve_quota_fallback_scope(req, from_service=True, service_token_verified=True)
        == "channel_chat"
    )
    assert (
        uf.resolve_eligible_channel_quota_fallback_platform(
            req, service_token_verified=True
        )
        == platform
    )

    # from_service=True WITHOUT verified service token (e.g. unkeyed OSS background dispatch) -> rejected
    assert uf.is_channel_chat_turn(req, service_token_verified=False) is False
    assert (
        uf.resolve_quota_fallback_scope(req, from_service=True, service_token_verified=False)
        is None
    )
    assert (
        uf.resolve_eligible_channel_quota_fallback_platform(
            req, service_token_verified=False
        )
        is None
    )

    # Omitted service_token_verified (None) fails closed -> rejected
    assert uf.is_channel_chat_turn(req, service_token_verified=None) is False
    assert uf.resolve_quota_fallback_scope(req, from_service=True, service_token_verified=None) is None


def test_web_and_unattended_turns_not_classified_as_channel_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.delenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", raising=False)

    for web_plat in ("web", "market_view", "market_view:AAPL", None, ""):
        req = SimpleNamespace(platform=web_plat, query_type="normal", origin=None)
        assert uf.is_channel_chat_turn(req, service_token_verified=True) is False
        assert uf.is_channel_chat_turn(req, service_token_verified=False) is False

    # Automation / unwatched / report-back turns are unattended, never channel_chat
    auto_req = SimpleNamespace(
        platform="feishu",
        query_type="normal",
        origin=SimpleNamespace(type="automation"),
    )
    assert uf.is_channel_chat_turn(auto_req, service_token_verified=True) is False
    assert uf.is_unattended_turn(auto_req, from_service=True) is True


def test_messaging_service_flags_and_unkeyed_oss_local_dispatch_channel_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    valid_token = "svc-token-0123456789abcdef0123456789abcdef"
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", valid_token)
    monkeypatch.setattr(threads_messaging, "_get_service_token", lambda: valid_token)

    browser_req = _make_starlette_request({"Authorization": "Bearer user-jwt"})
    wrong_token_req = _make_starlette_request({"X-Service-Token": "forged-token-0123456789abcdef0123"})
    gateway_req = _make_starlette_request({"X-Service-Token": valid_token, "X-User-Id": "u1"})

    # 1. Local auth mode: strict >=32-char token match required
    monkeypatch.setattr(config_settings_mod, "HOST_MODE", "oss")
    monkeypatch.setenv("HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    for bad_req in (browser_req, wrong_token_req):
        verified = is_verified_service_token_request(
            bad_req.headers.get("X-Service-Token", ""), valid_token
        )
        assert verified is False
        spoof_body = SimpleNamespace(platform="feishu", query_type="normal", origin=None)
        assert uf.is_channel_chat_turn(spoof_body, service_token_verified=verified) is False

    gw_verified = is_verified_service_token_request(
        gateway_req.headers.get("X-Service-Token", ""), valid_token
    )
    assert gw_verified is True
    gw_body = SimpleNamespace(platform="feishu", query_type="normal", origin=None)
    assert uf.is_channel_chat_turn(gw_body, service_token_verified=gw_verified) is True

    # 2. Unkeyed OSS mode (no INTERNAL_SERVICE_TOKEN): local loopback request with
    #    X-Dispatch: background + platform="feishu" gets from_service=True for unattended
    #    dispatch, but service_token_verified MUST be False so channel fallback never triggers.
    monkeypatch.setattr(config_settings_mod, "HOST_MODE", "oss")
    monkeypatch.setenv("HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "")
    monkeypatch.setattr(threads_messaging, "_get_service_token", lambda: "")

    local_bg_req = _make_starlette_request(
        {"X-Dispatch": "background", "Host": "127.0.0.1:8000"},
        client=("127.0.0.1", 54321),
    )
    is_int = threads_messaging._is_service_request(local_bg_req)
    from_svc, _ = resolve_messaging_service_flags(
        is_internal=is_int,
        is_dispatch=True,
        sent_token=local_bg_req.headers.get("X-Service-Token", ""),
        configured_token="",
    )
    verified_unkeyed = is_verified_service_token_request(
        local_bg_req.headers.get("X-Service-Token", ""), ""
    )
    assert is_int is True
    assert from_svc is True
    assert verified_unkeyed is False

    spoof_chan_body = SimpleNamespace(platform="feishu", query_type="normal", origin=None)
    assert uf.is_channel_chat_turn(spoof_chan_body, service_token_verified=verified_unkeyed) is False
    assert (
        uf.resolve_eligible_channel_quota_fallback_platform(
            spoof_chan_body, service_token_verified=verified_unkeyed
        )
        is None
    )
    # Existing unattended dispatch rule stays intact under from_service=True
    unattended_body = SimpleNamespace(
        platform=None,
        query_type="normal",
        origin=SimpleNamespace(type="automation"),
    )
    assert uf.is_unattended_turn(unattended_body, from_service=from_svc) is True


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

    # Deterministic standalone notice delivery key combines thread, turn, and fallback model
    key_b = uf.build_channel_fallback_notice_delivery_key(
        thread_id="thread-1",
        turn_id="run-1",
        fallback_model="gemini-4-hydrogen-high-oauth",
    )
    key_c = uf.build_channel_fallback_notice_delivery_key(
        thread_id="thread-1",
        turn_id="run-1",
        fallback_model="gpt-6.2-sol-oauth",
    )
    assert key_b == "notice:model_fallback:thread-1:run-1:gemini-4-hydrogen-high-oauth"
    assert key_c == "notice:model_fallback:thread-1:run-1:gpt-6.2-sol-oauth"
    assert key_b != key_c
    assert not hasattr(uf, "prepend_channel_fallback_notice")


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

    reset_at = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(hours=2)

    async def _fake_get_pref(user_id: str) -> dict[str, Any]:
        return {"preferred_model": "claude-opus-5-5-oauth"}

    monkeypatch.setattr(
        user_models,
        "get_model_preference",
        create_autospec(user_models.get_model_preference, side_effect=_fake_get_pref),
    )

    async def _fake_inspect(
        user_id: str,
        model_name: str,
        *,
        prefs: Mapping[str, Any] | None = None,
        ignore_custom_models: bool = False,
        client: Any = None,
        include_any_cooldown: bool = False,
        now_ts: float | None = None,
    ) -> uf.SubscriptionAvailability:
        if model_name == "claude-opus-5-5-oauth":
            return uf.SubscriptionAvailability(
                available=False,
                kind="quota_cooldown",
                refusal_code="plan_limit",
                provider="claude-oauth",
                reset_at=reset_at,
                cooldown_key="dalton:quota_exhausted:u1:claude-oauth:model:claude-opus-5-5-oauth",
                model_name=model_name,
            )
        return uf.SubscriptionAvailability(available=True, model_name=model_name)

    monkeypatch.setattr(
        uf,
        "inspect_subscription_availability",
        create_autospec(uf.inspect_subscription_availability, side_effect=_fake_inspect),
    )

    async def _fake_acquire(
        *,
        subject_user_id: str,
        candidate_model: str,
        payer_user_id: str | None = None,
        allowed_pool: Sequence[str] | None = None,
        ignore_custom_models: bool = True,
        policy: Any = None,
        model_pref: Mapping[str, Any] | None = None,
        conn: Any = None,
        require_policy_fn: Any = None,
        availability_fn: Any = None,
        resolve_route_fn: Any = None,
    ) -> uf.FallbackAdmissionResult:
        return uf.FallbackAdmissionResult(
            admitted=True,
            model_name=candidate_model,
            billing="oauth",
            route=RouteFingerprint(
                model_key=candidate_model,
                provider="antigravity-oauth",
                model_id=candidate_model,
                bound_base_url="https://antigravity.example",
                key_fingerprint="fp-1",
                billing="oauth",
            ),
        )

    monkeypatch.setattr(
        uf,
        "acquire_fallback_candidate_live",
        create_autospec(uf.acquire_fallback_candidate_live, side_effect=_fake_acquire),
    )

    resolved_models: list[str | None] = []

    async def _fake_resolve(
        model: str | None,
        *,
        reasoning_effort_override: Any = None,
        ignore_custom_models_override: bool | None = None,
    ) -> Any:
        resolved_models.append(model)
        return SimpleNamespace(
            llm=SimpleNamespace(name=model or "claude-opus-5-5-oauth"),
            llm_client=_FakeOAuthClient(model or "claude-opus-5-5-oauth"),
        )

    resolve_mock = create_autospec(_real_thread_resolve_fn(), side_effect=_fake_resolve)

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
        service_token_verified=True,
        is_server_retry=False,
        retry_of_run_id=None,
        payer_user_id="user-1",
        resolve=resolve_mock,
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
    "case_name,platform,from_service,service_token_verified,switch_val",
    [
        ("web_turn", "web", False, False, "1"),
        ("web_turn_even_if_verified", "web", True, True, "1"),
        ("spoofed_feishu_from_browser", "feishu", False, False, "1"),
        ("spoofed_weixin_from_browser", "weixin", False, False, "1"),
        ("spoofed_discord_from_browser", "discord", False, False, "1"),
        ("unkeyed_oss_background_dispatch_feishu", "feishu", True, False, "1"),
        ("unkeyed_oss_background_dispatch_weixin", "weixin", True, False, "1"),
        ("unkeyed_oss_background_dispatch_discord", "discord", True, False, "1"),
        ("switch_off_feishu", "feishu", True, True, "0"),
        ("switch_off_weixin", "weixin", True, True, "0"),
        ("switch_off_discord", "discord", True, True, "0"),
    ],
)
async def test_pre_dispatch_no_switch_on_web_spoof_unkeyed_oss_or_switch_off(
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    platform: str,
    from_service: bool,
    service_token_verified: bool,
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

    async def _fake_get_pref(user_id: str) -> dict[str, Any]:
        return {"preferred_model": "claude-opus-5-5-oauth"}

    monkeypatch.setattr(
        user_models,
        "get_model_preference",
        create_autospec(user_models.get_model_preference, side_effect=_fake_get_pref),
    )

    async def _fake_resolve(
        model: str | None,
        *,
        reasoning_effort_override: Any = None,
        ignore_custom_models_override: bool | None = None,
    ) -> Any:
        return SimpleNamespace(
            llm=SimpleNamespace(name=model or "claude-opus-5-5-oauth"),
            llm_client=_FakeOAuthClient(model or "claude-opus-5-5-oauth"),
        )

    resolve_mock = create_autospec(_real_thread_resolve_fn(), side_effect=_fake_resolve)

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
        service_token_verified=service_token_verified,
        is_server_retry=False,
        retry_of_run_id=None,
        payer_user_id="user-1",
        resolve=resolve_mock,
        on_fallback=records.append,
    )

    assert cfg.llm.name == "claude-opus-5-5-oauth", case_name
    assert records == [], case_name
    assert getattr(cfg, "_dalton_channel_quota_fallback", None) is None, case_name
    assert inspect_spy.await_count == 0, case_name


@pytest.mark.asyncio
async def test_pre_dispatch_all_oauth_candidates_cooled_never_falls_to_cash_and_reraises_original_refusal(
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

    async def _fake_get_pref(user_id: str) -> dict[str, Any]:
        return {
            "preferred_model": "claude-opus-5-5-oauth",
            "fallback_models": ["deepseek-flash"],
        }

    monkeypatch.setattr(
        user_models,
        "get_model_preference",
        create_autospec(user_models.get_model_preference, side_effect=_fake_get_pref),
    )

    async def _all_cooled(
        user_id: str,
        model_name: str,
        *,
        prefs: Mapping[str, Any] | None = None,
        ignore_custom_models: bool = False,
        client: Any = None,
        include_any_cooldown: bool = False,
        now_ts: float | None = None,
    ) -> uf.SubscriptionAvailability:
        return uf.SubscriptionAvailability(
            available=False,
            kind="quota_cooldown",
            refusal_code="plan_limit",
            provider="oauth",
            model_name=model_name,
        )

    monkeypatch.setattr(
        uf,
        "inspect_subscription_availability",
        create_autospec(uf.inspect_subscription_availability, side_effect=_all_cooled),
    )

    attempted_admissions: list[str] = []

    async def _deny_all(
        *,
        subject_user_id: str,
        candidate_model: str,
        payer_user_id: str | None = None,
        allowed_pool: Sequence[str] | None = None,
        ignore_custom_models: bool = True,
        policy: Any = None,
        model_pref: Mapping[str, Any] | None = None,
        conn: Any = None,
        require_policy_fn: Any = None,
        availability_fn: Any = None,
        resolve_route_fn: Any = None,
    ) -> uf.FallbackAdmissionResult:
        attempted_admissions.append(candidate_model)
        return uf.FallbackAdmissionResult(
            admitted=False,
            model_name=candidate_model,
            reason="plan_limit",
        )

    monkeypatch.setattr(
        uf,
        "acquire_fallback_candidate_live",
        create_autospec(uf.acquire_fallback_candidate_live, side_effect=_deny_all),
    )

    resolved_models: list[str | None] = []
    original_refusal = HTTPException(
        status_code=401,
        detail={
            "type": "oauth_reauth_required",
            "provider": "claude-oauth",
            "model": "claude-opus-5-5-oauth",
            "message": "Claude subscription requires reauth",
        },
    )

    async def _fake_resolve(
        model: str | None,
        *,
        reasoning_effort_override: Any = None,
        ignore_custom_models_override: bool | None = None,
    ) -> Any:
        resolved_models.append(model)
        raise original_refusal

    resolve_mock = create_autospec(_real_thread_resolve_fn(), side_effect=_fake_resolve)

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
    with pytest.raises(HTTPException) as exc_info:
        await auto_tm_mod.resolve_turn_config_with_automation_inheritance(
            user_id="user-1",
            thread_id="thread-1",
            request=req,
            requested_model=None,
            held_model="claude-opus-5-5-oauth",
            from_service=True,
            service_token_verified=True,
            is_server_retry=False,
            retry_of_run_id=None,
            payer_user_id="user-1",
            resolve=resolve_mock,
            on_fallback=records.append,
        )

    assert exc_info.value is original_refusal
    # Cash model and account default (None) were never tried for quota/auth fallback
    assert "deepseek-flash" not in attempted_admissions
    assert "deepseek-flash" not in resolved_models
    assert None not in resolved_models
    assert records == []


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

    async def _fake_acquire(
        *,
        subject_user_id: str,
        candidate_model: str,
        payer_user_id: str | None = None,
        allowed_pool: Sequence[str] | None = None,
        ignore_custom_models: bool = True,
        policy: Any = None,
        model_pref: Mapping[str, Any] | None = None,
        conn: Any = None,
        require_policy_fn: Any = None,
        availability_fn: Any = None,
        resolve_route_fn: Any = None,
    ) -> uf.FallbackAdmissionResult:
        return uf.FallbackAdmissionResult(
            admitted=True,
            model_name=candidate_model,
            billing="oauth",
            route=RouteFingerprint(
                model_key=candidate_model,
                provider="antigravity-oauth",
                model_id=candidate_model,
                bound_base_url="https://antigravity.example",
                key_fingerprint="fp-2",
                billing="oauth",
            ),
        )

    async def _fake_build(candidate_model: str) -> Any:
        return cand_client if candidate_model == "gemini-4-hydrogen-high-oauth" else None

    acquire_mock = create_autospec(uf.acquire_fallback_candidate_live, side_effect=_fake_acquire)

    controller = uf.ChannelTurnQuotaFallbackController(
        user_id="user-1",
        payer_user_id="user-1",
        platform=platform,
        original_model="claude-opus-5-5-oauth",
        acquire_candidate_fn=acquire_mock,
    )
    controller._build_candidate_client = create_autospec(
        controller._build_candidate_client,
        side_effect=_fake_build,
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

    reset_dt = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(hours=2)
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

    async def _all_denied(
        *,
        subject_user_id: str,
        candidate_model: str,
        payer_user_id: str | None = None,
        allowed_pool: Sequence[str] | None = None,
        ignore_custom_models: bool = True,
        policy: Any = None,
        model_pref: Mapping[str, Any] | None = None,
        conn: Any = None,
        require_policy_fn: Any = None,
        availability_fn: Any = None,
        resolve_route_fn: Any = None,
    ) -> uf.FallbackAdmissionResult:
        return uf.FallbackAdmissionResult(
            admitted=False,
            model_name=candidate_model,
            reason="plan_limit",
        )

    deny_mock = create_autospec(uf.acquire_fallback_candidate_live, side_effect=_all_denied)

    controller = uf.ChannelTurnQuotaFallbackController(
        user_id="user-1",
        payer_user_id="user-1",
        platform="discord",
        original_model="claude-opus-5-5-oauth",
        acquire_candidate_fn=deny_mock,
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

    reset_dt = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(hours=2)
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
    assert meta["persisted_channel_fallback_model"] == "gemini-4-hydrogen-high-oauth"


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

        def cursor(self, row_factory: Any = None) -> _FakeCursor:
            return _FakeCursor(self._fb_meta)

    res_with = await cg_db._update_inbound_progress_once(
        run_id=run_uuid,
        conn=_FakeConn(
            {
                "scope": "channel_chat",
                "fallback_model": "gemini-4-hydrogen-high-oauth",
                "notice": notice_text,
            }
        ),
    )
    assert res_with["channel_fallback_notice"] == notice_text
    assert res_with["channel_fallback_model"] == "gemini-4-hydrogen-high-oauth"

    # Unattended fallback notice must NOT leak into channel_fallback_notice
    res_unattended = await cg_db._update_inbound_progress_once(
        run_id=run_uuid,
        conn=_FakeConn({"original_model": "x", "notice": "unattended notice"}),
    )
    assert "channel_fallback_notice" not in res_unattended
    assert "channel_fallback_model" not in res_unattended

    # Normal turn without fallback omits the key completely
    res_plain = await cg_db._update_inbound_progress_once(
        run_id=run_uuid,
        conn=_FakeConn(None),
    )
    assert "channel_fallback_notice" not in res_plain
    assert "channel_fallback_model" not in res_plain


@pytest.mark.asyncio
async def test_resolve_ptc_turn_llm_config_honors_service_token_verified_for_channel_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", "1")
    monkeypatch.setenv("DALTON_UNATTENDED_QUOTA_FALLBACK_ENABLED", "0")

    called_channel_platforms: list[str | None] = []

    async def _fake_resolve_auto(
        base_config: Any,
        user_id: str,
        request_model: str | None,
        is_byok: bool | None = None,
        *,
        reasoning_effort: str | None = None,
        fast_mode: bool | None = None,
        thread_id: str | None = None,
        enabled_subagents: list[str] | None = None,
        workspace_id: str | None = None,
        identity: Any = None,
        role: Any = "analyst",
        ignore_custom_models: bool = False,
        payer_user_id: str | None = None,
        channel_platform: str | None = None,
    ) -> tuple[Any, dict[str, Any] | None]:
        called_channel_platforms.append(channel_platform)
        return SimpleNamespace(llm=SimpleNamespace(name="gemini-4-hydrogen-high-oauth")), {
            "scope": "channel_chat",
            "platform": channel_platform,
            "original_model": "claude-opus-5-5-oauth",
            "fallback_model": "gemini-4-hydrogen-high-oauth",
            "notice": "（注：Claude Opus 5.5 订阅额度冷却中，本条由 Gemini 4 Hydrogen High 代答）",
        }

    async def _fake_resolve_direct(
        base_config: Any,
        user_id: str,
        request_model: str | None,
        is_byok: bool | None = None,
        *,
        reasoning_effort: str | None = None,
        fast_mode: bool | None = None,
        thread_id: str | None = None,
        enabled_subagents: list[str] | None = None,
        workspace_id: str | None = None,
        identity: Any = None,
        role: Any = "analyst",
        ignore_custom_models: bool = False,
        preserve_antigravity_variant: bool = False,
    ) -> Any:
        return SimpleNamespace(llm=SimpleNamespace(name="claude-opus-5-5-oauth"))

    monkeypatch.setattr(
        auto_fb_mod,
        "resolve_automation_turn_llm_config",
        create_autospec(
            auto_fb_mod.resolve_automation_turn_llm_config,
            side_effect=_fake_resolve_auto,
        ),
    )
    monkeypatch.setattr(
        auto_fb_mod,
        "resolve_llm_config",
        create_autospec(
            auto_fb_mod.resolve_llm_config,
            side_effect=_fake_resolve_direct,
        ),
    )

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

    # Non-service or unkeyed OSS caller (service_token_verified=False) cannot spoof channel fallback
    cfg_untrusted, meta_untrusted = await auto_fb_mod.resolve_ptc_turn_llm_config(
        SimpleNamespace(),
        "user-1",
        req,
        service_token_verified=False,
    )
    assert cfg_untrusted.llm.name == "claude-opus-5-5-oauth"
    assert meta_untrusted is None
    assert called_channel_platforms == []

    # Verified service-token gateway caller enters channel_chat fallback
    cfg_trusted, meta_trusted = await auto_fb_mod.resolve_ptc_turn_llm_config(
        SimpleNamespace(),
        "user-1",
        req,
        service_token_verified=True,
    )
    assert cfg_trusted.llm.name == "gemini-4-hydrogen-high-oauth"
    assert meta_trusted is not None
    assert meta_trusted["subscription_fallback"]["scope"] == "channel_chat"
    assert meta_trusted["subscription_fallback"]["platform"] == "discord"
    assert called_channel_platforms == ["discord"]


# ---------------------------------------------------------------------------
# 7. R2 regression tests (Items 2, 3, 4, 5)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mid_turn_503_with_quota_headers_retries_primary_and_never_switches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = ["gemini-4-hydrogen-high-oauth", "gpt-6.2-sol-oauth"]
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        lambda: _make_dalton_config_with_pool(pool),
    )
    monkeypatch.setattr(uf, "is_verified_system_subscription_model", lambda m: m.endswith("-oauth"))

    future_reset_epoch = str(int(datetime.now(timezone.utc).timestamp()) + 3600)
    quota_headers = {
        "anthropic-ratelimit-unified-5h-status": "rejected",
        "anthropic-ratelimit-unified-5h-reset": future_reset_epoch,
        "Retry-After": "3600",
    }
    err_503_quota = _TransientHttpError(
        "Service Unavailable: subscription quota exceeded",
        status_code=503,
        headers=quota_headers,
        body={"error": {"type": "usage_limit_reached", "message": "subscription quota exhausted"}},
    )
    assert uf.is_quota_or_auth_switch_trigger(err_503_quota) is False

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

    # 1. Attempt 1 raises 503 + quota headers -> MUST retry primary (NOT bench!), attempt 2 succeeds
    calls_retry_ok: list[str] = []

    async def _recover_on_second(req: Any) -> Any:
        calls_retry_ok.append(req.model.model)
        if len(calls_retry_ok) == 1:
            raise err_503_quota
        return SimpleNamespace(result=[AIMessage(content="原模型瞬时 503 重试成功。")])

    res = await mw.awrap_model_call(_FakeModelRequest(primary_client), _recover_on_second)
    assert res.result[0].content == "原模型瞬时 503 重试成功。"
    assert calls_retry_ok == ["claude-opus-5-5-oauth", "claude-opus-5-5-oauth"]
    assert acquire_spy.await_count == 0
    assert controller.active_record is None

    # 2. Even when all retries exhaust with 503 + quota headers -> NEVER switch model
    calls_all_fail: list[str] = []

    async def _always_503_quota(req: Any) -> Any:
        calls_all_fail.append(req.model.model)
        raise _TransientHttpError(
            "Service Unavailable: quota exhausted",
            status_code=503,
            headers=quota_headers,
            body={"error": {"type": "usage_limit_reached", "message": "quota exhausted"}},
        )

    with pytest.raises(_TransientHttpError):
        await mw.awrap_model_call(_FakeModelRequest(primary_client), _always_503_quota)

    assert calls_all_fail == [
        "claude-opus-5-5-oauth",
        "claude-opus-5-5-oauth",
        "claude-opus-5-5-oauth",
    ]
    assert acquire_spy.await_count == 0
    assert controller.active_record is None


@pytest.mark.asyncio
async def test_mid_turn_chained_fallback_continues_from_active_candidate_cooldown_and_updates_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = ["gemini-4-hydrogen-high-oauth", "gpt-6.2-sol-oauth", "grok-4.7-oauth"]
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        lambda: _make_dalton_config_with_pool(pool),
    )
    monkeypatch.setattr(uf, "is_verified_system_subscription_model", lambda m: m.endswith("-oauth"))

    client_a = _FakeOAuthClient("claude-opus-5-5-oauth", provider="claude-oauth")
    client_b = _FakeOAuthClient("gemini-4-hydrogen-high-oauth", provider="antigravity-oauth")
    client_c = _FakeOAuthClient("gpt-6.2-sol-oauth", provider="openai-oauth")
    client_d = _FakeOAuthClient("grok-4.7-oauth", provider="xai-oauth")
    client_map = {
        "gemini-4-hydrogen-high-oauth": client_b,
        "gpt-6.2-sol-oauth": client_c,
        "grok-4.7-oauth": client_d,
    }

    async def _admit_all(
        *,
        subject_user_id: str,
        candidate_model: str,
        payer_user_id: str | None = None,
        allowed_pool: Sequence[str] | None = None,
        ignore_custom_models: bool = True,
        policy: Any = None,
        model_pref: Mapping[str, Any] | None = None,
        conn: Any = None,
        require_policy_fn: Any = None,
        availability_fn: Any = None,
        resolve_route_fn: Any = None,
    ) -> uf.FallbackAdmissionResult:
        return uf.FallbackAdmissionResult(
            admitted=True,
            model_name=candidate_model,
            billing="oauth",
            route=RouteFingerprint(
                model_key=candidate_model,
                provider=client_map[candidate_model].metadata["pricing_provider"],
                model_id=candidate_model,
                bound_base_url="https://oauth.example",
                key_fingerprint=f"fp-{candidate_model}",
                billing="oauth",
            ),
        )

    acquire_mock = create_autospec(uf.acquire_fallback_candidate_live, side_effect=_admit_all)

    async def _build_client(candidate_model: str) -> Any:
        return client_map.get(candidate_model)

    controller = uf.ChannelTurnQuotaFallbackController(
        user_id="user-1",
        payer_user_id="user-1",
        platform="feishu",
        original_model="claude-opus-5-5-oauth",
        acquire_candidate_fn=acquire_mock,
    )
    controller._build_candidate_client = create_autospec(
        controller._build_candidate_client,
        side_effect=_build_client,
    )
    mw = ModelResilienceMiddleware(
        primary_name="claude-opus-5-5-oauth",
        primary_client=client_a,
        fallbacks=[],
        max_retries=1,
        initial_delay=0.0,
        max_delay=0.0,
        jitter=False,
        channel_quota_fallback=controller,
    )

    base_now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    reset_a = base_now + timedelta(hours=2)
    reset_b = base_now + timedelta(hours=4)
    shanghai_tz = uf._resolve_notice_timezone()
    expected_a_hhmm = reset_a.astimezone(shanghai_tz).strftime("%H:%M")
    expected_b_hhmm = reset_b.astimezone(shanghai_tz).strftime("%H:%M")
    calls: list[str] = []
    b_should_fail = False

    async def _handler(req: Any) -> Any:
        m = req.model.model
        calls.append(m)
        if m == "claude-opus-5-5-oauth":
            raise _QuotaRefusalError(
                "A quota exhausted",
                status_code=429,
                refusal=ProviderRefusal("plan_limit", until=reset_a),
                expires_at=reset_a.timestamp(),
            )
        if m == "gemini-4-hydrogen-high-oauth" and b_should_fail:
            raise _QuotaRefusalError(
                "B quota exhausted",
                status_code=429,
                refusal=ProviderRefusal("plan_limit", until=reset_b),
                expires_at=reset_b.timestamp(),
            )
        return SimpleNamespace(result=[AIMessage(content=f"answered by {m}")])

    # Step 1: A cools down -> switches to B
    res1 = await mw.awrap_model_call(_FakeModelRequest(client_a), _handler)
    assert res1.result[0].content == "answered by gemini-4-hydrogen-high-oauth"
    assert controller.active_record is not None
    assert controller.active_record["fallback_model"] == "gemini-4-hydrogen-high-oauth"

    # Step 2: active fallback B cools down mid-call -> continues from B to C, NEVER returns to A
    b_should_fail = True
    calls.clear()
    res2 = await mw.awrap_model_call(_FakeModelRequest(client_a), _handler)
    assert res2.result[0].content == "answered by gpt-6.2-sol-oauth"
    assert "claude-opus-5-5-oauth" not in calls
    assert calls == ["gemini-4-hydrogen-high-oauth", "gpt-6.2-sol-oauth"]
    assert controller.active_record is not None
    assert controller.active_record["original_model"] == "claude-opus-5-5-oauth"
    assert controller.active_record["fallback_model"] == "gpt-6.2-sol-oauth"
    notice_c = controller.current_notice() or ""
    assert expected_a_hhmm in notice_c  # preserves original model A's recovery time
    assert expected_b_hhmm not in notice_c
    assert uf._resolve_model_display_name("gpt-6.2-sol-oauth") in notice_c

    # Step 3: active fallback C is ALREADY benched locally before the call -> skips straight to D, NEVER returns to A
    c_scope = mw._quota_scope_key("gpt-6.2-sol-oauth", client_c)
    mw._remember_quota_exhausted_local(
        c_scope,
        3600.0,
        _RemoteQuotaExhaustedError(
            "C quota exhausted",
            429,
            provider_refusal=ProviderRefusal("plan_limit", until=reset_b),
        ),
        frozen_refusal=ProviderRefusal("plan_limit", until=reset_b),
        frozen_expires_at=reset_b.timestamp(),
    )
    calls.clear()
    res3 = await mw.awrap_model_call(_FakeModelRequest(client_a), _handler)
    assert res3.result[0].content == "answered by grok-4.7-oauth"
    assert calls == ["grok-4.7-oauth"]
    assert controller.active_record is not None
    assert controller.active_record["original_model"] == "claude-opus-5-5-oauth"
    assert controller.active_record["fallback_model"] == "grok-4.7-oauth"
    notice_d = controller.current_notice() or ""
    assert uf._resolve_model_display_name("grok-4.7-oauth") in notice_d


@pytest.mark.asyncio
async def test_original_model_recovery_removes_channel_fallback_notice_and_clears_finalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary_client = _FakeOAuthClient("claude-opus-5-5-oauth", provider="claude-oauth")
    controller = uf.ChannelTurnQuotaFallbackController(
        user_id="user-1",
        payer_user_id="user-1",
        platform="feishu",
        original_model="claude-opus-5-5-oauth",
        initial_record={
            "scope": "channel_chat",
            "platform": "feishu",
            "original_model": "claude-opus-5-5-oauth",
            "fallback_model": "gemini-4-hydrogen-high-oauth",
            "reason": "plan_limit",
            "notice": "（注：Claude Opus 5.5 订阅额度冷却中，本条由 Gemini 4 Hydrogen High 代答）",
        },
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

    async def _primary_ok(req: Any) -> Any:
        return SimpleNamespace(result=[AIMessage(content="原模型已恢复并完成回答。")])

    res = await mw.awrap_model_call(_FakeModelRequest(primary_client), _primary_ok)
    assert res.result[0].content == "原模型已恢复并完成回答。"
    assert controller.active_record is None
    assert controller.current_notice() is None
    assert controller.cleared_by_original_model is True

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
        "persisted_channel_fallback_notice": "stale-notice",
        "persisted_channel_fallback_model": "gemini-4-hydrogen-high-oauth",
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
    assert outcome.metadata["subscription_fallback"] is None
    assert "persisted_channel_fallback_notice" not in meta
    assert "persisted_channel_fallback_model" not in meta


@pytest.mark.asyncio
async def test_mid_turn_grok_503_usage_balance_exhausted_retries_primary_and_never_switches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real HTTP 503 from xAI/Grok carrying billing/quota prose MUST retry primary Grok and never switch."""
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", "1")
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        lambda: _make_dalton_config_with_pool(
            ["grok-4.7-oauth", "gemini-4-hydrogen-high-oauth"]
        ),
    )

    primary_client = _FakeOAuthClient("grok-4.7-oauth", provider="xai-oauth")
    acquire_spy = create_autospec(uf.acquire_fallback_candidate_live)
    controller = uf.ChannelTurnQuotaFallbackController(
        user_id="user-1",
        payer_user_id="user-1",
        platform="feishu",
        original_model="grok-4.7-oauth",
        acquire_candidate_fn=acquire_spy,
    )
    mw = ModelResilienceMiddleware(
        primary_name="grok-4.7-oauth",
        primary_client=primary_client,
        fallbacks=[],
        max_retries=2,
        initial_delay=0.0,
        max_delay=0.0,
        jitter=False,
        channel_quota_fallback=controller,
    )

    def _make_grok_503() -> openai.InternalServerError:
        req = httpx.Request(
            "POST",
            "https://cli-chat-proxy.grok.com/v1/chat/completions",
            headers={"X-XAI-Token-Auth": "xai-grok-cli"},
        )
        body = {"error": {"message": "Your team has usage balance exhausted; please add credits"}}
        resp = httpx.Response(503, request=req, json=body)
        return openai.InternalServerError(
            "Error code: 503 - usage balance exhausted",
            response=resp,
            body=body,
        )

    sample_exc = _make_grok_503()
    assert is_xai_exception(sample_exc) is True
    assert classify_xai_error(sample_exc, require_xai_origin=True) == "billing"
    assert mw._classify(sample_exc) == (503, True)

    attempts = 0

    async def _flaky_grok_503(req: Any) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _make_grok_503()
        return SimpleNamespace(result=[AIMessage(content="Grok 503 瞬时重试成功。")])

    res = await mw.awrap_model_call(_FakeModelRequest(primary_client), _flaky_grok_503)
    assert res.result[0].content == "Grok 503 瞬时重试成功。"
    assert attempts == 2
    assert acquire_spy.call_count == 0
    assert controller.active_record is None

    # Exhausting all retries on Grok 503 still raises primary error and never switches
    exhausted_attempts = 0

    async def _always_grok_503(req: Any) -> Any:
        nonlocal exhausted_attempts
        exhausted_attempts += 1
        raise _make_grok_503()

    with pytest.raises(openai.InternalServerError):
        await mw.awrap_model_call(_FakeModelRequest(primary_client), _always_grok_503)
    assert exhausted_attempts == 3  # 1 initial + 2 transient retries on primary
    assert acquire_spy.call_count == 0
    assert controller.active_record is None


@pytest.mark.asyncio
async def test_chained_fallback_preserves_original_model_reset_time_when_b_cools_later_and_on_first_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chained fallback notices MUST always use original model A's reset time (omitting when A is unknown),
    including when B succeeds then cools later, when B cools on its very first call, and after pre-dispatch fallback."""
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", "1")
    pool = [
        "claude-opus-5-5-oauth",
        "gemini-4-hydrogen-high-oauth",
        "gpt-6.2-sol-oauth",
    ]
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        lambda: _make_dalton_config_with_pool(pool),
    )

    client_a = _FakeOAuthClient("claude-opus-5-5-oauth", provider="claude-oauth")
    client_b = _FakeOAuthClient("gemini-4-hydrogen-high-oauth", provider="antigravity-oauth")
    client_c = _FakeOAuthClient("gpt-6.2-sol-oauth", provider="openai-oauth")
    client_map = {
        "claude-opus-5-5-oauth": client_a,
        "gemini-4-hydrogen-high-oauth": client_b,
        "gpt-6.2-sol-oauth": client_c,
    }

    async def _admit_all(
        *,
        subject_user_id: str,
        payer_user_id: str | None = None,
        candidate_model: str,
        ignore_custom_models: bool = True,
        model_pref: Mapping[str, Any] | None = None,
        conn: Any = None,
        require_policy_fn: Any = None,
        availability_fn: Any = None,
        resolve_route_fn: Any = None,
    ) -> uf.FallbackAdmissionResult:
        return uf.FallbackAdmissionResult(
            admitted=True,
            model_name=candidate_model,
            billing="oauth",
            route=RouteFingerprint(
                model_key=candidate_model,
                provider=client_map[candidate_model].metadata["pricing_provider"],
                model_id=candidate_model,
                bound_base_url="https://oauth.example",
                key_fingerprint=f"fp-{candidate_model}",
                billing="oauth",
            ),
        )

    async def _build_client(candidate_model: str) -> Any:
        return client_map.get(candidate_model)

    base_now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    reset_a = base_now + timedelta(hours=2)
    reset_b = base_now + timedelta(hours=4)
    shanghai_tz = uf._resolve_notice_timezone()
    when_a = reset_a.astimezone(shanghai_tz).strftime("%H:%M")
    when_b = reset_b.astimezone(shanghai_tz).strftime("%H:%M")

    def _make_mw(
        *,
        initial_record: dict[str, Any] | None = None,
        active_candidate: tuple[str, Any] | None = None,
    ) -> tuple[uf.ChannelTurnQuotaFallbackController, ModelResilienceMiddleware]:
        ctrl = uf.ChannelTurnQuotaFallbackController(
            user_id="user-1",
            payer_user_id="user-1",
            platform="feishu",
            original_model="claude-opus-5-5-oauth",
            initial_record=initial_record,
            acquire_candidate_fn=create_autospec(
                uf.acquire_fallback_candidate_live, side_effect=_admit_all
            ),
        )
        ctrl._build_candidate_client = create_autospec(
            ctrl._build_candidate_client, side_effect=_build_client
        )
        if active_candidate is not None:
            ctrl.active_candidate = active_candidate
        mw = ModelResilienceMiddleware(
            primary_name="claude-opus-5-5-oauth",
            primary_client=client_a,
            fallbacks=[],
            max_retries=1,
            initial_delay=0.0,
            max_delay=0.0,
            jitter=False,
            channel_quota_fallback=ctrl,
        )
        return ctrl, mw

    # Case 1: A unknown reset -> B succeeds -> B cools later with 16:00 -> C MUST omit recovery time
    ctrl1, mw1 = _make_mw()
    b_fails_case1 = False

    async def _handler_case1(req: Any) -> Any:
        m = req.model.model
        if m == "claude-opus-5-5-oauth":
            raise _QuotaRefusalError(
                "A quota exhausted without reset",
                status_code=429,
                refusal=ProviderRefusal("plan_limit"),
            )
        if m == "gemini-4-hydrogen-high-oauth" and b_fails_case1:
            raise _QuotaRefusalError(
                "B quota exhausted with reset",
                status_code=429,
                refusal=ProviderRefusal("plan_limit", until=reset_b),
                expires_at=reset_b.timestamp(),
            )
        return SimpleNamespace(result=[AIMessage(content=f"ok:{m}")])

    await mw1.awrap_model_call(_FakeModelRequest(client_a), _handler_case1)
    assert ctrl1.active_record is not None
    assert ctrl1.active_record["reset_at"] is None
    b_fails_case1 = True
    await mw1.awrap_model_call(_FakeModelRequest(client_a), _handler_case1)
    assert ctrl1.active_record is not None
    assert ctrl1.active_record["fallback_model"] == "gpt-6.2-sol-oauth"
    assert ctrl1.active_record["reset_at"] is None
    notice1 = ctrl1.current_notice() or ""
    assert "预计" not in notice1
    assert when_b not in notice1
    assert uf._resolve_model_display_name("gpt-6.2-sol-oauth") in notice1

    # Case 2: B cools on its VERY FIRST CALL (A unknown reset, B has reset_b) -> C MUST omit recovery time
    ctrl2, mw2 = _make_mw()

    async def _handler_case2(req: Any) -> Any:
        m = req.model.model
        if m == "claude-opus-5-5-oauth":
            raise _QuotaRefusalError(
                "A quota exhausted without reset",
                status_code=429,
                refusal=ProviderRefusal("plan_limit"),
            )
        if m == "gemini-4-hydrogen-high-oauth":
            raise _QuotaRefusalError(
                "B cooled on first call",
                status_code=429,
                refusal=ProviderRefusal("plan_limit", until=reset_b),
                expires_at=reset_b.timestamp(),
            )
        return SimpleNamespace(result=[AIMessage(content=f"ok:{m}")])

    res2 = await mw2.awrap_model_call(_FakeModelRequest(client_a), _handler_case2)
    assert res2.result[0].content == "ok:gpt-6.2-sol-oauth"
    assert ctrl2.active_record is not None
    assert ctrl2.active_record["original_model"] == "claude-opus-5-5-oauth"
    assert ctrl2.active_record["fallback_model"] == "gpt-6.2-sol-oauth"
    assert ctrl2.active_record["reset_at"] is None
    notice2 = ctrl2.current_notice() or ""
    assert "预计" not in notice2
    assert when_b not in notice2

    # Case 3: B cools on its VERY FIRST CALL (A has reset_a, B has reset_b) -> C MUST keep A's reset_a
    ctrl3, mw3 = _make_mw()

    async def _handler_case3(req: Any) -> Any:
        m = req.model.model
        if m == "claude-opus-5-5-oauth":
            raise _QuotaRefusalError(
                "A quota exhausted with reset_a",
                status_code=429,
                refusal=ProviderRefusal("plan_limit", until=reset_a),
                expires_at=reset_a.timestamp(),
            )
        if m == "gemini-4-hydrogen-high-oauth":
            raise _QuotaRefusalError(
                "B cooled on first call with reset_b",
                status_code=429,
                refusal=ProviderRefusal("plan_limit", until=reset_b),
                expires_at=reset_b.timestamp(),
            )
        return SimpleNamespace(result=[AIMessage(content=f"ok:{m}")])

    res3 = await mw3.awrap_model_call(_FakeModelRequest(client_a), _handler_case3)
    assert res3.result[0].content == "ok:gpt-6.2-sol-oauth"
    assert ctrl3.active_record is not None
    assert ctrl3.active_record["reset_at"] == reset_a.isoformat()
    notice3 = ctrl3.current_notice() or ""
    assert when_a in notice3
    assert when_b not in notice3

    # Case 4: Pre-dispatch A->B (A unknown reset), then B cools on first mid-turn call with reset_b -> C omits time
    ctrl4, mw4 = _make_mw(
        initial_record={
            "scope": "channel_chat",
            "platform": "feishu",
            "original_model": "claude-opus-5-5-oauth",
            "fallback_model": "gemini-4-hydrogen-high-oauth",
            "reason": "plan_limit",
            "reset_at": None,
            "notice": "（注：Claude Opus 5.5 订阅额度冷却中，本条由 Gemini 4 Hydrogen High 代答）",
        },
        active_candidate=("gemini-4-hydrogen-high-oauth", client_b),
    )
    res4 = await mw4.awrap_model_call(_FakeModelRequest(client_a), _handler_case2)
    assert res4.result[0].content == "ok:gpt-6.2-sol-oauth"
    assert ctrl4.active_record is not None
    assert ctrl4.active_record["reset_at"] is None
    notice4 = ctrl4.current_notice() or ""
    assert "预计" not in notice4
    assert when_b not in notice4


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["feishu", "weixin", "discord"])
async def test_send_message_standalone_notice_two_switches_flags_off_dedup_and_files_only(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    """Standalone fallback notice contract across Feishu / Weixin / Discord:
    1. Two model switches in one turn emit two independent notice messages with distinct keys, leaving body untouched.
    2. With DALTON_NEAR_EMPTY_RETRY_ENABLED=0 and DALTON_STRICT_DELIVERABLE_TEXT=0, body payload & digest match no-notice.
    3. Body dedup hit (`duplicate: true`) never blocks notice delivery or falsifies notice completion.
    4. Pure-attachment send emits standalone notice first while keeping attachment `text == ""` untouched.
    """
    monkeypatch.setattr(config_env, "CHANNEL_GATEWAY_URL", "http://gateway.test")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "svc-token-0123456789abcdef0123456789abcdef")

    captured_payloads: list[dict[str, Any]] = []
    responses_queue: list[httpx.Response] = []

    def _handle_request(request: httpx.Request) -> httpx.Response:
        captured_payloads.append(json.loads(request.content.decode("utf-8")))
        return responses_queue.pop(0)

    transport = httpx.MockTransport(_handle_request)
    monkeypatch.setattr(
        messaging_tools_mod,
        "_client",
        lambda: httpx.AsyncClient(transport=transport),
    )

    send_tool = {t.name: t for t in build_messaging_tools("analyst")}["send_message"]
    base_cfg = {
        "user_id": "user-1",
        "thread_id": f"thread-{platform}",
        "run_id": f"run-{platform}-1",
        "workspace_id": "ws-1",
        "platform": platform,
    }
    notice_b = "（注：Claude Opus 5.5 订阅额度冷却中，预计 14:30 恢复，本条由 Gemini 4 Hydrogen High 代答）"
    notice_c = "（注：Claude Opus 5.5 订阅额度冷却中，预计 14:30 恢复，本条由 GPT-6.2 Sol 代答）"
    key_b = uf.build_channel_fallback_notice_delivery_key(
        thread_id=base_cfg["thread_id"],
        turn_id=base_cfg["run_id"],
        fallback_model="gemini-4-hydrogen-high-oauth",
    )
    key_c = uf.build_channel_fallback_notice_delivery_key(
        thread_id=base_cfg["thread_id"],
        turn_id=base_cfg["run_id"],
        fallback_model="gpt-6.2-sol-oauth",
    )

    # 1. Two switches in one turn (B -> C): emits two standalone notices; repeated send on B does not re-emit B
    monkeypatch.setenv("DALTON_NEAR_EMPTY_RETRY_ENABLED", "1")
    monkeypatch.setenv("DALTON_STRICT_DELIVERABLE_TEXT", "1")
    ctrl = uf.ChannelTurnQuotaFallbackController(
        user_id="user-1",
        platform=platform,
        original_model="claude-opus-5-5-oauth",
        initial_record={
            "scope": "channel_chat",
            "platform": platform,
            "original_model": "claude-opus-5-5-oauth",
            "fallback_model": "gemini-4-hydrogen-high-oauth",
            "notice": notice_b,
        },
    )
    responses_queue.extend(
        [
            httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
            httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
            httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
            httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
            httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
        ]
    )
    await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": "B 第一条正文"}, "id": "tc-b1", "type": "tool_call"},
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl}},
    )
    await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": "B 第二条正文"}, "id": "tc-b2", "type": "tool_call"},
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl}},
    )
    # Mid-turn switch to C
    ctrl.record_switch_succeeded(
        cand_name="gpt-6.2-sol-oauth",
        cand_client=_FakeOAuthClient("gpt-6.2-sol-oauth", provider="openai-oauth"),
        record={
            "scope": "channel_chat",
            "platform": platform,
            "original_model": "claude-opus-5-5-oauth",
            "fallback_model": "gpt-6.2-sol-oauth",
            "notice": notice_c,
        },
    )
    await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": "C 最终答复正文"}, "id": "tc-c1", "type": "tool_call"},
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl}},
    )

    assert len(captured_payloads) == 5
    # Call 0: standalone notice B
    assert captured_payloads[0]["idempotency_key"] == key_b
    assert captured_payloads[0]["text"] == notice_b
    assert captured_payloads[0]["files"] == []
    # Call 1: untouched body B1
    assert captured_payloads[1]["text"] == "B 第一条正文"
    assert captured_payloads[1]["tool_call_id"] == "tc-b1"
    # Call 2: untouched body B2 (no duplicate notice B)
    assert captured_payloads[2]["text"] == "B 第二条正文"
    assert captured_payloads[2]["tool_call_id"] == "tc-b2"
    # Call 3: standalone notice C (new key for model C)
    assert captured_payloads[3]["idempotency_key"] == key_c
    assert captured_payloads[3]["text"] == ctrl.current_notice()
    assert captured_payloads[3]["files"] == []
    # Call 4: untouched body C1
    assert captured_payloads[4]["text"] == "C 最终答复正文"
    assert captured_payloads[4]["tool_call_id"] == "tc-c1"

    # 2. Both DALTON_NEAR_EMPTY_RETRY_ENABLED=0 and DALTON_STRICT_DELIVERABLE_TEXT=0:
    #    body payload and computed digest match no-notice byte-for-byte
    captured_payloads.clear()
    monkeypatch.setenv("DALTON_NEAR_EMPTY_RETRY_ENABLED", "0")
    monkeypatch.setenv("DALTON_STRICT_DELIVERABLE_TEXT", "0")
    original_text = "| 指标 | 数值 |\n| --- | --- |\n| 营收 | 100 亿 |"
    responses_queue.extend(
        [
            httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
            httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
            httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
        ]
    )
    await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": original_text}, "id": "tc-flags-off-plain", "type": "tool_call"},
        config={"configurable": dict(base_cfg)},
    )
    ctrl_flags_off = uf.ChannelTurnQuotaFallbackController(
        user_id="user-1",
        platform=platform,
        original_model="claude-opus-5-5-oauth",
        initial_record={
            "scope": "channel_chat",
            "platform": platform,
            "original_model": "claude-opus-5-5-oauth",
            "fallback_model": "gemini-4-hydrogen-high-oauth",
            "notice": notice_b,
        },
    )
    await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": original_text}, "id": "tc-flags-off-fb", "type": "tool_call"},
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl_flags_off}},
    )
    plain_body = captured_payloads[0]
    fb_notice_body = captured_payloads[1]
    fb_actual_body = captured_payloads[2]
    assert fb_notice_body["idempotency_key"] == key_b
    assert fb_notice_body["text"] == notice_b
    assert plain_body["text"] == original_text
    assert fb_actual_body["text"] == original_text
    assert "payload_digest" not in plain_body
    assert "payload_digest" not in fb_actual_body
    assert near_empty_mod.compute_send_payload_digest(
        fb_actual_body["text"], fb_actual_body["files"], default_workspace_id="ws-1"
    ) == near_empty_mod.compute_send_payload_digest(
        plain_body["text"], plain_body["files"], default_workspace_id="ws-1"
    )

    # 3. Body dedup hit (`duplicate: true`) does NOT suppress notice retry when notice failed or hit duplicate
    captured_payloads.clear()
    ctrl_dedup = uf.ChannelTurnQuotaFallbackController(
        user_id="user-1",
        platform=platform,
        original_model="claude-opus-5-5-oauth",
        initial_record={
            "scope": "channel_chat",
            "platform": platform,
            "original_model": "claude-opus-5-5-oauth",
            "fallback_model": "gemini-4-hydrogen-high-oauth",
            "notice": notice_b,
        },
    )
    responses_queue.extend(
        [
            # Attempt 1: notice fails twice (initial + 1 retry), body returns duplicate=True (old delivery already sent)
            httpx.Response(200, json={"status": "failed", "code": "unavailable", "duplicate": False}),
            httpx.Response(200, json={"status": "failed", "code": "unavailable", "duplicate": False}),
            httpx.Response(200, json={"status": "sent", "duplicate": True, "address": f"{platform}:@me", "current": True}),
            # Attempt 2: notice returns duplicate=True (must NOT cache as freshly emitted), body succeeds
            httpx.Response(200, json={"status": "sent", "duplicate": True, "address": f"{platform}:@me", "current": True}),
            httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
            # Attempt 3: notice confirms fresh non-duplicate sent -> cached; body succeeds
            httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
            httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
            # Attempt 4: notice already emitted -> only body is sent
            httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
        ]
    )
    await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": "重投正文"}, "id": "tc-dup-1", "type": "tool_call"},
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl_dedup}},
    )
    assert ctrl_dedup.is_notice_emitted(key_b) is False
    await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": "后续正文 1"}, "id": "tc-dup-2", "type": "tool_call"},
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl_dedup}},
    )
    assert ctrl_dedup.is_notice_emitted(key_b) is False
    await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": "后续正文 2"}, "id": "tc-dup-3", "type": "tool_call"},
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl_dedup}},
    )
    assert ctrl_dedup.is_notice_emitted(key_b) is True
    await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": "后续正文 3"}, "id": "tc-dup-4", "type": "tool_call"},
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl_dedup}},
    )
    assert [p["text"] for p in captured_payloads] == [
        notice_b,
        notice_b,
        "重投正文",
        notice_b,
        "后续正文 1",
        notice_b,
        "后续正文 2",
        "后续正文 3",
    ]

    # 4. Pure-attachment send emits standalone notice first and keeps attachment `text == ""` untouched
    captured_payloads.clear()
    monkeypatch.setenv("DALTON_NEAR_EMPTY_RETRY_ENABLED", "1")
    monkeypatch.setenv("DALTON_STRICT_DELIVERABLE_TEXT", "1")
    ctrl_files = uf.ChannelTurnQuotaFallbackController(
        user_id="user-1",
        platform=platform,
        original_model="claude-opus-5-5-oauth",
        initial_record={
            "scope": "channel_chat",
            "platform": platform,
            "original_model": "claude-opus-5-5-oauth",
            "fallback_model": "gemini-4-hydrogen-high-oauth",
            "notice": notice_b,
        },
    )
    responses_queue.extend(
        [
            httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
            httpx.Response(
                200,
                json={
                    "status": "sent",
                    "duplicate": False,
                    "address": f"{platform}:@me",
                    "current": True,
                    "files": [{"path": "results/report.pdf", "status": "sent"}],
                },
            ),
        ]
    )
    await send_tool.ainvoke(
        {
            "name": "send_message",
            "args": {"text": "", "files": ["results/report.pdf"]},
            "id": "tc-files-only",
            "type": "tool_call",
        },
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl_files}},
    )
    assert len(captured_payloads) == 2
    assert captured_payloads[0]["idempotency_key"] == key_b
    assert captured_payloads[0]["text"] == notice_b
    assert captured_payloads[0]["files"] == []
    assert captured_payloads[1]["text"] == ""
    assert captured_payloads[1]["files"] == [{"path": "results/report.pdf", "workspace_id": None}]
    assert captured_payloads[1]["payload_digest"] == near_empty_mod.compute_send_payload_digest(
        "",
        [{"path": "results/report.pdf"}],
        default_workspace_id="ws-1",
    )
    assert ctrl_files.is_notice_emitted(key_b) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["feishu", "weixin", "discord"])
async def test_send_message_notice_timeout_retries_once_and_unknown_already_delivered_never_resends(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    """R4 #1: Best-effort standalone notice retry-once & ledger check on unknown outcome.

    1. Notice HTTP timeout with empty/failed ledger -> retries notice ONCE with the same
       notice delivery key; body still succeeds both when retry succeeds and when retry fails.
    2. Notice HTTP timeout (or gateway ``status='unknown'``) when same-key ledger already
       shows ``sent`` -> does NOT resend notice, marks emitted, and body succeeds.
    """
    monkeypatch.setattr(config_env, "CHANNEL_GATEWAY_URL", "http://gateway.test")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "svc-token-0123456789abcdef0123456789abcdef")

    send_tool = {t.name: t for t in build_messaging_tools("analyst")}["send_message"]
    base_cfg = {
        "user_id": "user-1",
        "thread_id": f"thread-r4-{platform}",
        "run_id": f"run-r4-{platform}",
        "workspace_id": "ws-1",
        "platform": platform,
    }
    notice_b = "（注：Claude Opus 5.5 订阅额度冷却中，本条由 Gemini 4 Hydrogen High 代答）"
    key_b = uf.build_channel_fallback_notice_delivery_key(
        thread_id=base_cfg["thread_id"],
        turn_id=base_cfg["run_id"],
        fallback_model="gemini-4-hydrogen-high-oauth",
    )
    assert key_b is not None

    def _make_ctrl() -> uf.ChannelTurnQuotaFallbackController:
        return uf.ChannelTurnQuotaFallbackController(
            user_id="user-1",
            platform=platform,
            original_model="claude-opus-5-5-oauth",
            initial_record={
                "scope": "channel_chat",
                "platform": platform,
                "original_model": "claude-opus-5-5-oauth",
                "fallback_model": "gemini-4-hydrogen-high-oauth",
                "notice": notice_b,
            },
        )

    # Case 1a: Notice times out -> ledger shows None -> retries ONCE (succeeds) -> body succeeds
    captured: list[dict[str, Any]] = []
    actions: list[Any] = [
        httpx.ReadTimeout("gateway read timed out"),
        httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
        httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
    ]

    def _transport_handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        nxt = actions.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    monkeypatch.setattr(
        messaging_tools_mod,
        "_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(_transport_handler)),
    )
    real_lookup = messaging_tools_mod._lookup_notice_delivery_status
    ledger_mock = create_autospec(
        real_lookup,
        return_value=None,
    )
    monkeypatch.setattr(messaging_tools_mod, "_lookup_notice_delivery_status", ledger_mock)

    ctrl_retry_ok = _make_ctrl()
    res_ok = await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": "正文内容 A"}, "id": "tc-to-ok", "type": "tool_call"},
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl_retry_ok}},
    )
    assert "status: sent" in res_ok.content
    assert len(captured) == 3
    assert captured[0]["idempotency_key"] == key_b
    assert captured[1]["idempotency_key"] == key_b
    assert captured[2]["text"] == "正文内容 A"
    ledger_mock.assert_awaited_once_with(key_b)
    assert ctrl_retry_ok.is_notice_emitted(key_b) is True

    # Case 1b: Notice times out -> ledger shows "failed" -> retries ONCE (also fails) -> body STILL succeeds
    captured.clear()
    actions.extend(
        [
            httpx.ReadTimeout("gateway read timed out"),
            httpx.Response(200, json={"status": "failed", "code": "unavailable", "duplicate": False}),
            httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
        ]
    )
    ledger_failed_mock = create_autospec(
        real_lookup,
        return_value="failed",
    )
    monkeypatch.setattr(messaging_tools_mod, "_lookup_notice_delivery_status", ledger_failed_mock)

    ctrl_retry_fail = _make_ctrl()
    res_still_ok = await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": "正文内容 B"}, "id": "tc-to-fail", "type": "tool_call"},
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl_retry_fail}},
    )
    assert "status: sent" in res_still_ok.content
    assert len(captured) == 3
    assert captured[0]["idempotency_key"] == key_b
    assert captured[1]["idempotency_key"] == key_b
    assert captured[2]["text"] == "正文内容 B"
    ledger_failed_mock.assert_awaited_once_with(key_b)
    assert ctrl_retry_fail.is_notice_emitted(key_b) is False

    # Case 2: Notice outcome unknown (timeout) & same-key ledger already shows "sent" -> NEVER resends
    captured.clear()
    actions.extend(
        [
            httpx.ReadTimeout("response dropped after delivery"),
            httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
            # Second send in the same turn must not send notice again either
            httpx.Response(200, json={"status": "sent", "duplicate": False, "address": f"{platform}:@me", "current": True}),
        ]
    )
    ledger_sent_mock = create_autospec(
        real_lookup,
        return_value="sent",
    )
    monkeypatch.setattr(messaging_tools_mod, "_lookup_notice_delivery_status", ledger_sent_mock)

    ctrl_already_sent = _make_ctrl()
    res_body1 = await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": "正文内容 C1"}, "id": "tc-unk-sent-1", "type": "tool_call"},
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl_already_sent}},
    )
    assert "status: sent" in res_body1.content
    assert ctrl_already_sent.is_notice_emitted(key_b) is True
    res_body2 = await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": "正文内容 C2"}, "id": "tc-unk-sent-2", "type": "tool_call"},
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl_already_sent}},
    )
    assert "status: sent" in res_body2.content
    assert [p["text"] for p in captured] == [notice_b, "正文内容 C1", "正文内容 C2"]
    ledger_sent_mock.assert_awaited_once_with(key_b)


@pytest.mark.asyncio
async def test_send_message_explicit_current_target_defers_notice_to_gateway_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 #2: Explicit target (e.g. target='weixin:@me') defers notice to gateway post-I-6 `is_current`."""
    monkeypatch.setattr(config_env, "CHANNEL_GATEWAY_URL", "http://gateway.test")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "svc-token-0123456789abcdef0123456789abcdef")

    captured: list[dict[str, Any]] = []
    responses: list[httpx.Response] = [
        # 1. Explicit non-current target -> gateway authorizes with current=False, no notice delivered
        httpx.Response(
            200,
            json={
                "status": "sent",
                "duplicate": False,
                "address": "feishu:oc_other_group",
                "current": False,
            },
        ),
        # 2. Explicit current target ("weixin:@me") -> gateway confirms is_current=True and delivers notice first
        httpx.Response(
            200,
            json={
                "status": "sent",
                "duplicate": False,
                "address": "weixin:@me",
                "current": True,
                "channel_fallback_notice_delivered": True,
            },
        ),
        # 3. Subsequent send in the same turn -> notice already emitted, no notice metadata attached
        httpx.Response(
            200,
            json={
                "status": "sent",
                "duplicate": False,
                "address": "weixin:@me",
                "current": True,
            },
        ),
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return responses.pop(0)

    monkeypatch.setattr(
        messaging_tools_mod,
        "_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
    )

    send_tool = {t.name: t for t in build_messaging_tools("analyst")}["send_message"]
    base_cfg = {
        "user_id": "user-1",
        "thread_id": "thread-wx-explicit",
        "run_id": "run-wx-explicit",
        "workspace_id": "ws-1",
        "platform": "weixin",
    }
    notice_b = "（注：Claude Opus 5.5 订阅额度冷却中，本条由 Gemini 4 Hydrogen High 代答）"
    key_b = uf.build_channel_fallback_notice_delivery_key(
        thread_id=base_cfg["thread_id"],
        turn_id=base_cfg["run_id"],
        fallback_model="gemini-4-hydrogen-high-oauth",
    )
    ctrl = uf.ChannelTurnQuotaFallbackController(
        user_id="user-1",
        platform="weixin",
        original_model="claude-opus-5-5-oauth",
        initial_record={
            "scope": "channel_chat",
            "platform": "weixin",
            "original_model": "claude-opus-5-5-oauth",
            "fallback_model": "gemini-4-hydrogen-high-oauth",
            "notice": notice_b,
        },
    )

    # 1. Explicit non-current target: body target & digest untouched; notice NOT emitted
    await send_tool.ainvoke(
        {
            "name": "send_message",
            "args": {"text": "发给其他群的通知", "target": "feishu:oc_other_group"},
            "id": "tc-other-chat",
            "type": "tool_call",
        },
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl}},
    )
    assert ctrl.is_notice_emitted(key_b) is False

    # 2. Explicit current target ("weixin:@me"): body target & digest untouched; notice metadata passed & marked emitted
    await send_tool.ainvoke(
        {
            "name": "send_message",
            "args": {"text": "显式私聊正文", "target": "weixin:@me"},
            "id": "tc-explicit-cur",
            "type": "tool_call",
        },
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl}},
    )
    assert ctrl.is_notice_emitted(key_b) is True

    # 3. Subsequent send in same turn: notice already emitted, no extra notice call or metadata
    await send_tool.ainvoke(
        {
            "name": "send_message",
            "args": {"text": "后续正文", "target": "weixin:@me"},
            "id": "tc-explicit-next",
            "type": "tool_call",
        },
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl}},
    )

    assert len(captured) == 3
    assert captured[0]["target"] == "feishu:oc_other_group"
    assert captured[0]["text"] == "发给其他群的通知"
    assert captured[0]["channel_fallback_notice"] == notice_b
    assert captured[0]["channel_fallback_notice_key"] == key_b

    assert captured[1]["target"] == "weixin:@me"
    assert captured[1]["text"] == "显式私聊正文"
    assert captured[1]["channel_fallback_notice"] == notice_b
    assert captured[1]["channel_fallback_notice_key"] == key_b
    assert captured[1]["payload_digest"] == near_empty_mod.compute_send_payload_digest(
        "显式私聊正文", [], default_workspace_id="ws-1"
    )

    assert captured[2]["target"] == "weixin:@me"
    assert captured[2]["text"] == "后续正文"
    assert "channel_fallback_notice" not in captured[2]
    assert "channel_fallback_notice_key" not in captured[2]


@pytest.mark.asyncio
async def test_quota_429_without_reset_time_redis_roundtrip_pre_dispatch_omits_eta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 #3: Subscription 429 without provider reset time writes internal cooldown deadline
    separately from `provider_reset_at=None`; next-turn pre-dispatch switches models and
    omits recovery time from the notice (while explicit provider reset time IS shown).
    """
    from src.dalton.llm import oauth_refresh as oauth_refresh_mod
    from src.ptc_agent.agent.middleware.model_resilience import (
        DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS,
        quota_redis_key,
    )
    from src.server.database import oauth_tokens as oauth_tokens_db
    from src.utils.cache import redis_cache as redis_cache_mod

    monkeypatch.setenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", "1")
    monkeypatch.setattr(
        uf,
        "get_admin_subscription_whitelist",
        lambda: ["claude-opus-5-5-oauth", "gemini-4-hydrogen-high-oauth"],
    )
    monkeypatch.setattr(
        uf,
        "is_verified_system_subscription_model",
        lambda m: m.endswith("-oauth"),
    )

    user_id = "user-r4-reset"
    model_a = "claude-opus-5-5-oauth"
    model_b = "gemini-4-hydrogen-high-oauth"
    provider_a = "claude-oauth"
    now = datetime.now(timezone.utc)
    conn_row = {
        "account_id": "acct-r4-a",
        "email": "r4@everflow.test",
        "plan_type": "max",
        "expires_at": now + timedelta(hours=2),
        "updated_at": now,
        "needs_reauth_at": None,
        "last_error_code": None,
        "is_live": True,
    }

    monkeypatch.setattr(
        oauth_tokens_db,
        "get_oauth_connection",
        create_autospec(oauth_tokens_db.get_oauth_connection, instance=False, return_value=conn_row),
    )

    def _resolve_sub_info(m: str, **_kw: Any) -> tuple[str, str, str, bool]:
        if m == model_a:
            return (provider_a, provider_a, "claude-opus-5-5", False)
        return ("antigravity-oauth", "antigravity-oauth", "gemini-4-hydrogen-high", False)

    monkeypatch.setattr(uf, "_resolve_model_subscription_info", _resolve_sub_info)

    fake_client_a = _FakeOAuthClient(model_a, provider=provider_a)
    cred_id = uf.resolve_oauth_credential_id_from_row(conn_row)
    rebuild_spec = SimpleNamespace(
        user_id=user_id,
        provider=provider_a,
        model_name=model_a,
        credential_id=cred_id,
        custom_entry=None,
    )
    monkeypatch.setattr(oauth_refresh_mod, "oauth_rebuild_spec", lambda _c: rebuild_spec)
    redis_key_a = quota_redis_key(model_a, fake_client_a, user_id=user_id)
    assert redis_key_a is not None

    redis_store: dict[str, Any] = {}

    class _FakeRedis:
        async def get(self, key: str) -> Any:
            return redis_store.get(key)

    monkeypatch.setattr(redis_cache_mod, "get_cache_client", lambda: _FakeRedis())

    # 1. Bare subscription quota 429 WITHOUT any provider reset timestamp/header
    bare_429 = _QuotaRefusalError(
        "Subscription quota exhausted for this window",
        status_code=429,
        refusal=ProviderRefusal("plan_limit"),
    )
    mw = ModelResilienceMiddleware(primary_name=model_a, max_retries=0)
    now_ts = now.timestamp()
    horizon, frozen_refusal, frozen_exp = mw._evaluate_cooldown(bare_429, now_epoch=now_ts)
    assert horizon is not None
    ttl_s, payload = mw._build_quota_redis_payload(
        model_a,
        horizon,
        bare_429,
        frozen_refusal=frozen_refusal,
        frozen_expires_at=frozen_exp,
        now_epoch=now_ts,
    )
    assert ttl_s == DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS
    assert payload["expires_at"] == pytest.approx(now_ts + DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS)
    assert payload["provider_reset_at"] is None
    assert payload["refusal"]["reason"] == "plan_limit"
    assert "until" not in payload["refusal"]

    # Persist into Redis and verify remote hydration also keeps recovery time unknown
    redis_store[redis_key_a] = payload
    assert mw._apply_remote_quota_state("scope-a", model_a, payload) is True
    hydrated_exc = mw._quota_exhausted["scope-a"][1]
    assert uf.extract_reset_at_from_exception(hydrated_exc) is None

    # 2. Next turn pre-dispatch reads Redis cooldown -> switches to B, notice OMITS recovery time
    avail = await uf.inspect_subscription_availability(user_id, model_a, now=now + timedelta(seconds=30))
    assert avail.available is False
    assert avail.kind == "quota_cooldown"
    assert avail.refusal_code == "plan_limit"
    assert avail.reset_at is None
    assert "预计" not in (avail.message or "")

    async def _fake_get_pref(uid: str) -> dict[str, Any]:
        return {"preferred_model": model_a}

    monkeypatch.setattr(
        user_models,
        "get_model_preference",
        create_autospec(user_models.get_model_preference, side_effect=_fake_get_pref),
    )

    async def _fake_acquire(
        *,
        subject_user_id: str,
        candidate_model: str,
        payer_user_id: str | None = None,
        allowed_pool: Sequence[str] | None = None,
        ignore_custom_models: bool = True,
        policy: Any = None,
        model_pref: Mapping[str, Any] | None = None,
        conn: Any = None,
        require_policy_fn: Any = None,
        availability_fn: Any = None,
        resolve_route_fn: Any = None,
    ) -> uf.FallbackAdmissionResult:
        return uf.FallbackAdmissionResult(
            admitted=True,
            model_name=candidate_model,
            billing="oauth",
            route=RouteFingerprint(
                model_key=candidate_model,
                provider="antigravity-oauth",
                model_id=candidate_model,
                bound_base_url="https://antigravity.example",
                key_fingerprint="fp-b",
                billing="oauth",
            ),
        )

    monkeypatch.setattr(
        uf,
        "acquire_fallback_candidate_live",
        create_autospec(uf.acquire_fallback_candidate_live, side_effect=_fake_acquire),
    )

    async def _fake_resolve(
        model: str | None,
        *,
        reasoning_effort_override: Any = None,
        ignore_custom_models_override: bool | None = None,
    ) -> Any:
        return SimpleNamespace(
            llm=SimpleNamespace(name=model or model_a),
            llm_client=_FakeOAuthClient(model or model_a),
        )

    resolve_mock = create_autospec(_real_thread_resolve_fn(), side_effect=_fake_resolve)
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
        user_id=user_id,
        thread_id="thread-r4-next-turn",
        request=req,
        requested_model=None,
        held_model=model_a,
        from_service=True,
        service_token_verified=True,
        is_server_retry=False,
        retry_of_run_id=None,
        payer_user_id=user_id,
        resolve=resolve_mock,
        on_fallback=records.append,
    )
    assert cfg.llm.name == model_b
    assert len(records) == 1
    assert records[0]["reset_at"] is None
    assert "订阅额度冷却中" in records[0]["notice"]
    assert "预计" not in records[0]["notice"]
    assert "恢复" not in records[0]["notice"]

    # 3. Control case: provider explicitly reports reset time -> persisted in `provider_reset_at` and shown in notice
    explicit_reset = (now + timedelta(minutes=45)).replace(microsecond=0)
    explicit_429 = _QuotaRefusalError(
        "Subscription quota exhausted",
        status_code=429,
        refusal=ProviderRefusal("plan_limit", until=explicit_reset),
    )
    h2, fr2, fe2 = mw._evaluate_cooldown(explicit_429, now_epoch=now_ts)
    assert h2 is not None
    _, payload_explicit = mw._build_quota_redis_payload(
        model_a,
        h2,
        explicit_429,
        frozen_refusal=fr2,
        frozen_expires_at=fe2,
        now_epoch=now_ts,
    )
    assert payload_explicit["provider_reset_at"] == explicit_reset.isoformat()
    redis_store[redis_key_a] = payload_explicit
    avail_explicit = await uf.inspect_subscription_availability(
        user_id, model_a, now=now + timedelta(seconds=30)
    )
    assert avail_explicit.available is False
    assert avail_explicit.reset_at == explicit_reset
    assert "预计" in (avail_explicit.message or "")


@pytest.mark.asyncio
async def test_send_message_hanging_notice_caps_total_budget_and_delivers_body_and_attachments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5 #1 (Python): Initial notice attempt, same-key ledger lookup, and single retry share one
    10s total time budget (never the 240s body read timeout). When the notice request or ledger
    lookup hangs, the reply body and attachments still go out once the budget expires.
    """
    assert messaging_tools_mod._STANDALONE_NOTICE_TOTAL_TIMEOUT_S == 10.0
    assert (
        messaging_tools_mod._STANDALONE_NOTICE_TOTAL_TIMEOUT_S
        < messaging_tools_mod._SEND_TIMEOUT.read
    )

    monkeypatch.setattr(config_env, "CHANNEL_GATEWAY_URL", "http://gateway.test")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "svc-token-0123456789abcdef0123456789abcdef")

    send_tool = {t.name: t for t in build_messaging_tools("analyst")}["send_message"]
    base_cfg = {
        "user_id": "user-1",
        "thread_id": "thread-r5-budget",
        "run_id": "run-r5-budget",
        "workspace_id": "ws-1",
        "platform": "feishu",
    }
    notice_b = "（注：Claude Opus 5.5 订阅额度冷却中，本条由 Gemini 4 Hydrogen High 代答）"
    key_b = uf.build_channel_fallback_notice_delivery_key(
        thread_id=base_cfg["thread_id"],
        turn_id=base_cfg["run_id"],
        fallback_model="gemini-4-hydrogen-high-oauth",
    )
    assert key_b is not None

    def _make_ctrl() -> uf.ChannelTurnQuotaFallbackController:
        return uf.ChannelTurnQuotaFallbackController(
            user_id="user-1",
            platform="feishu",
            original_model="claude-opus-5-5-oauth",
            initial_record={
                "scope": "channel_chat",
                "platform": "feishu",
                "original_model": "claude-opus-5-5-oauth",
                "fallback_model": "gemini-4-hydrogen-high-oauth",
                "notice": notice_b,
            },
        )

    # 1. Default 10s budget: verify `_call` receives <=10s read timeout (never 240s `_SEND_TIMEOUT`)
    seen_timeouts: list[tuple[str | None, httpx.Timeout]] = []
    orig_call = messaging_tools_mod._call
    orig_lookup = messaging_tools_mod._lookup_notice_delivery_status

    async def _recording_call(
        method: str,
        path: str,
        *,
        user_id: str,
        timeout: httpx.Timeout,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        seen_timeouts.append(((body or {}).get("idempotency_key"), timeout))
        return {
            "status": "sent",
            "duplicate": False,
            "address": "feishu:@me",
            "current": True,
        }

    monkeypatch.setattr(
        messaging_tools_mod,
        "_call",
        create_autospec(orig_call, side_effect=_recording_call),
    )
    res_default = await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": "默认预算校验正文"}, "id": "tc-default-budget", "type": "tool_call"},
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": _make_ctrl()}},
    )
    assert "status: sent" in res_default.content
    assert len(seen_timeouts) == 2
    assert seen_timeouts[0][0] == key_b
    assert seen_timeouts[0][1].read is not None and seen_timeouts[0][1].read <= 10.0
    assert seen_timeouts[0][1].connect is not None and seen_timeouts[0][1].connect <= 5.0
    assert seen_timeouts[1][1] == messaging_tools_mod._SEND_TIMEOUT

    # 2. Hanging notice request: stops right at the shared budget and delivers body + attachment
    monkeypatch.setattr(messaging_tools_mod, "_STANDALONE_NOTICE_TOTAL_TIMEOUT_S", 0.2)
    notice_attempts = 0
    body_payloads: list[dict[str, Any]] = []

    async def _hanging_notice_call(
        method: str,
        path: str,
        *,
        user_id: str,
        timeout: httpx.Timeout,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        nonlocal notice_attempts
        if (body or {}).get("idempotency_key") == key_b:
            notice_attempts += 1
            await asyncio.sleep(60.0)
        body_payloads.append(dict(body or {}))
        return {
            "status": "sent",
            "duplicate": False,
            "address": "feishu:@me",
            "current": True,
            "files": [{"path": "results/report.pdf", "status": "sent"}],
        }

    ledger_spy = create_autospec(
        orig_lookup,
        return_value=None,
    )
    monkeypatch.setattr(messaging_tools_mod, "_lookup_notice_delivery_status", ledger_spy)
    monkeypatch.setattr(
        messaging_tools_mod,
        "_call",
        create_autospec(orig_call, side_effect=_hanging_notice_call),
    )

    ctrl_hang = _make_ctrl()
    t0 = time.monotonic()
    res_hang = await send_tool.ainvoke(
        {
            "name": "send_message",
            "args": {"text": "注明挂起后仍照常发出的正文", "files": ["results/report.pdf"]},
            "id": "tc-notice-hang",
            "type": "tool_call",
        },
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl_hang}},
    )
    elapsed = time.monotonic() - t0
    assert "status: sent" in res_hang.content
    assert elapsed < 1.5  # bounded by shared budget (~0.2s), never 60s or 240s
    assert notice_attempts == 1  # budget exhausted -> no second notice attempt
    assert ledger_spy.await_count == 0  # budget already exhausted -> skipped ledger hang
    assert len(body_payloads) == 1
    assert body_payloads[0]["text"] == "注明挂起后仍照常发出的正文"
    assert body_payloads[0]["files"] == [{"path": "results/report.pdf", "workspace_id": None}]
    assert ctrl_hang.is_notice_emitted(key_b) is False

    # 3. Shared budget also caps hanging ledger lookup after a fast unknown notice failure
    notice_attempts_ledger = 0
    body_payloads_ledger: list[dict[str, Any]] = []

    async def _unknown_then_body_call(
        method: str,
        path: str,
        *,
        user_id: str,
        timeout: httpx.Timeout,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        nonlocal notice_attempts_ledger
        if (body or {}).get("idempotency_key") == key_b:
            notice_attempts_ledger += 1
            raise messaging_tools_mod.GatewayError("gateway timed out", delivered_unknown=True)
        body_payloads_ledger.append(dict(body or {}))
        return {
            "status": "sent",
            "duplicate": False,
            "address": "feishu:@me",
            "current": True,
        }

    async def _hanging_ledger(delivery_key: str) -> str | None:
        await asyncio.sleep(60.0)
        return None

    monkeypatch.setattr(
        messaging_tools_mod,
        "_lookup_notice_delivery_status",
        create_autospec(orig_lookup, side_effect=_hanging_ledger),
    )
    monkeypatch.setattr(
        messaging_tools_mod,
        "_call",
        create_autospec(orig_call, side_effect=_unknown_then_body_call),
    )

    t1 = time.monotonic()
    res_ledger_hang = await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": "账本挂起后照常发出的正文"}, "id": "tc-ledger-hang", "type": "tool_call"},
        config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": _make_ctrl()}},
    )
    elapsed_ledger = time.monotonic() - t1
    assert "status: sent" in res_ledger_hang.content
    assert elapsed_ledger < 1.5
    assert notice_attempts_ledger == 1
    assert len(body_payloads_ledger) == 1
    assert body_payloads_ledger[0]["text"] == "账本挂起后照常发出的正文"


@pytest.mark.asyncio
async def test_quota_429_empty_or_unparseable_retry_after_persists_null_provider_reset_at_and_keeps_internal_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5 #2: Only successfully parsed provider reset timestamps are persisted to
    `provider_reset_at`; empty/unparseable `Retry-After` or reset fields persist `null`
    while retaining the internal 10-minute default cooldown (`expires_at` / `ttl_s`).
    """
    from src.dalton.llm import oauth_refresh as oauth_refresh_mod
    from src.ptc_agent.agent.middleware.model_resilience import (
        DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS,
        quota_redis_key,
    )
    from src.server.database import oauth_tokens as oauth_tokens_db
    from src.utils.cache import redis_cache as redis_cache_mod

    user_id = "user-r5-unparseable-ra"
    model_a = "claude-opus-5-5-oauth"
    provider_a = "claude-oauth"
    now = datetime.now(timezone.utc).replace(microsecond=0)
    now_ts = now.timestamp()
    conn_row = {
        "account_id": "acct-r5-a",
        "email": "r5@everflow.test",
        "plan_type": "max",
        "expires_at": now + timedelta(hours=2),
        "updated_at": now,
        "needs_reauth_at": None,
        "last_error_code": None,
        "is_live": True,
    }
    monkeypatch.setattr(
        oauth_tokens_db,
        "get_oauth_connection",
        create_autospec(oauth_tokens_db.get_oauth_connection, instance=False, return_value=conn_row),
    )
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        lambda m, **_kw: (provider_a, provider_a, "claude-opus-5-5", False),
    )
    fake_client_a = _FakeOAuthClient(model_a, provider=provider_a)
    cred_id = uf.resolve_oauth_credential_id_from_row(conn_row)
    rebuild_spec = SimpleNamespace(
        user_id=user_id,
        provider=provider_a,
        model_name=model_a,
        credential_id=cred_id,
        custom_entry=None,
    )
    monkeypatch.setattr(oauth_refresh_mod, "oauth_rebuild_spec", lambda _c: rebuild_spec)
    redis_key_a = quota_redis_key(model_a, fake_client_a, user_id=user_id)
    assert redis_key_a is not None

    redis_store: dict[str, Any] = {}

    class _FakeRedis:
        async def get(self, key: str) -> Any:
            return redis_store.get(key)

    monkeypatch.setattr(redis_cache_mod, "get_cache_client", lambda: _FakeRedis())
    mw = ModelResilienceMiddleware(primary_name=model_a, max_retries=0)

    unparseable_cases: list[tuple[str, _QuotaRefusalError]] = [
        (
            "empty_retry_after",
            _QuotaRefusalError(
                "Subscription quota exhausted",
                status_code=429,
                refusal=ProviderRefusal("plan_limit"),
                headers={"Retry-After": ""},
            ),
        ),
        (
            "whitespace_retry_after",
            _QuotaRefusalError(
                "Subscription quota exhausted",
                status_code=429,
                refusal=ProviderRefusal("plan_limit"),
                headers={"Retry-After": "   "},
            ),
        ),
        (
            "garbage_retry_after",
            _QuotaRefusalError(
                "Subscription quota exhausted",
                status_code=429,
                refusal=ProviderRefusal("plan_limit"),
                headers={"Retry-After": "not-a-number"},
            ),
        ),
        (
            "negative_retry_after",
            _QuotaRefusalError(
                "Subscription quota exhausted",
                status_code=429,
                refusal=ProviderRefusal("plan_limit"),
                headers={"retry-after": "-60"},
            ),
        ),
        (
            "invalid_unified_reset_header",
            _QuotaRefusalError(
                "Subscription quota exhausted",
                status_code=429,
                refusal=ProviderRefusal("plan_limit"),
                headers={"anthropic-ratelimit-unified-reset": "invalid-ts"},
            ),
        ),
        (
            "invalid_body_resets_at",
            _QuotaRefusalError(
                "Subscription quota exhausted",
                status_code=429,
                refusal=ProviderRefusal("plan_limit"),
                body={"error": {"message": "subscription quota exhausted", "resets_at": "bad-ts"}},
            ),
        ),
    ]

    for case_name, exc in unparseable_cases:
        horizon, frozen_refusal, frozen_exp = mw._evaluate_cooldown(exc, now_epoch=now_ts)
        assert horizon == float(DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS), case_name
        ttl_s, payload = mw._build_quota_redis_payload(
            model_a,
            horizon,
            exc,
            frozen_refusal=frozen_refusal,
            frozen_expires_at=frozen_exp,
            now_epoch=now_ts,
        )
        assert ttl_s == DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS, case_name
        assert payload["expires_at"] == pytest.approx(
            now_ts + DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS
        ), case_name
        assert payload["provider_reset_at"] is None, case_name
        assert "until" not in payload["refusal"], case_name
        assert uf.extract_reset_at_from_exception(exc) is None, case_name

        # Next-turn pre-dispatch sees active internal cooldown, omits fabricated ETA
        redis_store[redis_key_a] = payload
        avail = await uf.inspect_subscription_availability(
            user_id, model_a, now=now + timedelta(seconds=30)
        )
        assert avail.available is False, case_name
        assert avail.kind == "quota_cooldown", case_name
        assert avail.reset_at is None, case_name
        assert "预计" not in (avail.message or ""), case_name

    # Control 1: Valid numeric Retry-After IS parsed and persisted as `provider_reset_at`
    valid_ra_exc = _QuotaRefusalError(
        "Subscription quota exhausted",
        status_code=429,
        refusal=ProviderRefusal("plan_limit"),
        headers={"Retry-After": "1800"},
    )
    h_ra, fr_ra, fe_ra = mw._evaluate_cooldown(valid_ra_exc, now_epoch=now_ts)
    assert h_ra == 1800.0
    ttl_ra, payload_ra = mw._build_quota_redis_payload(
        model_a,
        h_ra,
        valid_ra_exc,
        frozen_refusal=fr_ra,
        frozen_expires_at=fe_ra,
        now_epoch=now_ts,
    )
    expected_ra_dt = datetime.fromtimestamp(now_ts + 1800.0, tz=timezone.utc)
    assert ttl_ra == 1800
    assert payload_ra["provider_reset_at"] == expected_ra_dt.isoformat()
    assert payload_ra["refusal"]["until"] == expected_ra_dt.isoformat()
    redis_store[redis_key_a] = payload_ra
    avail_ra = await uf.inspect_subscription_availability(
        user_id, model_a, now=now + timedelta(seconds=30)
    )
    assert avail_ra.available is False
    assert avail_ra.reset_at == expected_ra_dt
    assert "预计" in (avail_ra.message or "")

    # Control 2: Invalid Retry-After alongside valid body `resets_at` persists the parsed `resets_at`
    valid_body_dt = now + timedelta(minutes=45)
    mixed_exc = _QuotaRefusalError(
        "Subscription quota exhausted",
        status_code=429,
        refusal=ProviderRefusal("plan_limit"),
        headers={"Retry-After": "not-a-number"},
        body={"error": {"message": "subscription quota exhausted", "resets_at": int(valid_body_dt.timestamp())}},
    )
    h_mix, fr_mix, fe_mix = mw._evaluate_cooldown(mixed_exc, now_epoch=now_ts)
    assert h_mix is not None
    _, payload_mix = mw._build_quota_redis_payload(
        model_a,
        h_mix,
        mixed_exc,
        frozen_refusal=fr_mix,
        frozen_expires_at=fe_mix,
        now_epoch=now_ts,
    )
    assert payload_mix["provider_reset_at"] == valid_body_dt.isoformat()



def test_out_of_range_reset_value_is_unparseable_not_fatal() -> None:
    """Round 5 review: a finite but out-of-range reset value (1e30) must not raise
    OverflowError and break the 429 cooldown path; it is treated as unparseable."""
    import time

    from src.ptc_agent.agent.middleware.model_resilience import ModelResilienceMiddleware

    now = time.time()
    assert ModelResilienceMiddleware._parse_provider_reset_value(1e30, now) is None
    assert ModelResilienceMiddleware._parse_provider_reset_value("1e30", now) is None
    future = ModelResilienceMiddleware._parse_provider_reset_value(now + 600, now)
    assert future is not None


@pytest.mark.asyncio
async def test_legacy_expires_at_only_record_omits_eta_in_mid_turn_channel_fallback_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy Redis cooldown records containing only `expires_at` preserve plan_limit
    classification, skip behavior, and Web UI compatibility, while mid-turn channel
    fallback notices omit recovery time instead of surfacing `expires_at` as an ETA."""
    from src.dalton.llm import oauth_refresh as oauth_refresh_mod
    from src.llms import provider_errors as pe_mod
    from src.ptc_agent.agent.middleware.model_resilience import quota_redis_key
    from src.utils.cache import redis_cache as redis_cache_mod

    monkeypatch.setenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", "1")
    monkeypatch.setattr(
        uf,
        "get_admin_subscription_whitelist",
        lambda: ["claude-opus-5-5-oauth", "gemini-4-hydrogen-high-oauth"],
    )
    monkeypatch.setattr(
        uf,
        "is_verified_system_subscription_model",
        lambda m: m.endswith("-oauth"),
    )

    user_id = "user-legacy-eta"
    model_a = "claude-opus-5-5-oauth"
    model_b = "gemini-4-hydrogen-high-oauth"
    now = datetime.now(timezone.utc).replace(microsecond=0)
    exp_dt = now + timedelta(hours=2)
    exp_ts = exp_dt.timestamp()

    client_a = _FakeOAuthClient(model_a, provider="claude-oauth")
    client_b = _FakeOAuthClient(model_b, provider="antigravity-oauth")

    def _fake_rebuild_spec(client: Any) -> Any:
        if client is client_a:
            return SimpleNamespace(
                user_id=user_id,
                provider="claude-oauth",
                model_name=model_a,
                credential_id="cred-a",
                custom_entry=None,
            )
        return SimpleNamespace(
            user_id=user_id,
            provider="antigravity-oauth",
            model_name=model_b,
            credential_id="cred-b",
            custom_entry=None,
        )

    monkeypatch.setattr(oauth_refresh_mod, "oauth_rebuild_spec", _fake_rebuild_spec)
    redis_key_a = quota_redis_key(model_a, client_a, user_id=user_id)
    assert redis_key_a is not None

    redis_store: dict[str, Any] = {
        redis_key_a: {
            "expires_at": exp_ts,
            "model": model_a,
        }
    }

    class _FakeRedis:
        async def get(self, key: str) -> Any:
            val = redis_store.get(key)
            return dict(val) if isinstance(val, dict) else val

        async def set(self, key: str, value: Any, ttl: int | None = None) -> bool:
            redis_store[key] = dict(value) if isinstance(value, dict) else value
            return True

    monkeypatch.setattr(redis_cache_mod, "get_cache_client", lambda: _FakeRedis())

    async def _admit_all(
        *,
        subject_user_id: str,
        candidate_model: str,
        payer_user_id: str | None = None,
        allowed_pool: Sequence[str] | None = None,
        ignore_custom_models: bool = True,
        policy: Any = None,
        model_pref: Mapping[str, Any] | None = None,
        conn: Any = None,
        require_policy_fn: Any = None,
        availability_fn: Any = None,
        resolve_route_fn: Any = None,
    ) -> uf.FallbackAdmissionResult:
        return uf.FallbackAdmissionResult(
            admitted=True,
            model_name=candidate_model,
            billing="oauth",
            route=RouteFingerprint(
                model_key=candidate_model,
                provider="antigravity-oauth",
                model_id=candidate_model,
                bound_base_url="https://antigravity.example",
                key_fingerprint="fp-b",
                billing="oauth",
            ),
        )

    async def _build_client(model_name: str) -> Any:
        return client_b if model_name == model_b else client_a

    ctrl = uf.ChannelTurnQuotaFallbackController(
        user_id=user_id,
        payer_user_id=user_id,
        platform="feishu",
        original_model=model_a,
        acquire_candidate_fn=create_autospec(
            uf.acquire_fallback_candidate_live, side_effect=_admit_all
        ),
    )
    ctrl._build_candidate_client = create_autospec(
        ctrl._build_candidate_client, side_effect=_build_client
    )
    mw = ModelResilienceMiddleware(
        primary_name=model_a,
        primary_client=client_a,
        fallbacks=[],
        max_retries=0,
        user_id=user_id,
        channel_quota_fallback=ctrl,
    )

    dialed: list[str] = []

    async def _handler(req: Any) -> Any:
        dialed.append(req.model.model)
        return SimpleNamespace(result=[AIMessage(content=f"ok:{req.model.model}")])

    res = await mw.awrap_model_call(_FakeModelRequest(client_a), _handler)
    assert res.result[0].content == f"ok:{model_b}"
    assert dialed == [model_b]
    assert ctrl.active_record is not None
    assert ctrl.active_record["fallback_model"] == model_b
    assert ctrl.active_record["reset_at"] is None
    assert "预计" not in ctrl.active_record["notice"]

    # Web/non-channel path still preserves legacy plan_limit classification & UI until compat
    mw_ui = ModelResilienceMiddleware(
        primary_name=model_a,
        primary_client=client_a,
        fallbacks=[],
        max_retries=0,
        user_id=user_id,
    )
    with pytest.raises(Exception) as caught:
        await mw_ui.awrap_model_call(_FakeModelRequest(client_a), _handler)
    ui_refusal = pe_mod.read_refusal(caught.value)
    assert ui_refusal is not None
    assert ui_refusal.reason == "plan_limit"
    assert ui_refusal.until == exp_dt
    assert uf.extract_reset_at_from_exception(caught.value) is None


@pytest.mark.asyncio
async def test_plan_limit_with_null_provider_reset_extended_by_longer_rate_limited_omits_eta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `plan_limit` with `provider_reset_at: null` extended by a longer `rate_limited`
    keeps its extended internal cooldown and `plan_limit` classification across Redis merge,
    local cache merge, and benched-refusal wrapping, without fabricating `refusal.until` or
    showing a recovery time in pre-dispatch or mid-turn channel fallback notices."""
    import httpx
    import openai

    from src.dalton.llm import oauth_refresh as oauth_refresh_mod
    from src.llms import provider_errors as pe_mod
    from src.ptc_agent.agent.middleware.model_resilience import (
        DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS,
        _UPSERT_QUOTA_COOLDOWN_LUA,
        quota_redis_key,
    )
    from src.server.database import oauth_tokens as oauth_tokens_db
    from src.utils.cache import redis_cache as redis_cache_mod

    assert "has_provider_reset" in _UPSERT_QUOTA_COOLDOWN_LUA
    assert "cjson.null" in _UPSERT_QUOTA_COOLDOWN_LUA

    monkeypatch.setenv("DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED", "1")
    monkeypatch.setattr(
        uf,
        "get_admin_subscription_whitelist",
        lambda: ["claude-opus-5-5-oauth", "gemini-4-hydrogen-high-oauth"],
    )
    monkeypatch.setattr(
        uf,
        "is_verified_system_subscription_model",
        lambda m: m.endswith("-oauth"),
    )

    user_id = "user-merge-null-reset"
    model_a = "claude-opus-5-5-oauth"
    model_b = "gemini-4-hydrogen-high-oauth"
    provider_a = "claude-oauth"
    now = datetime.now(timezone.utc).replace(microsecond=0)
    now_ts = now.timestamp()
    conn_row = {
        "account_id": "acct-merge-a",
        "email": "merge@everflow.test",
        "plan_type": "max",
        "expires_at": now + timedelta(hours=4),
        "updated_at": now,
        "needs_reauth_at": None,
        "last_error_code": None,
        "is_live": True,
    }
    monkeypatch.setattr(
        oauth_tokens_db,
        "get_oauth_connection",
        create_autospec(oauth_tokens_db.get_oauth_connection, instance=False, return_value=conn_row),
    )
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        lambda m, **_kw: (
            (provider_a, provider_a, "claude-opus-5-5", False)
            if m == model_a
            else ("antigravity-oauth", "antigravity-oauth", "gemini-4-hydrogen-high", False)
        ),
    )

    client_a = _FakeOAuthClient(model_a, provider=provider_a)
    client_b = _FakeOAuthClient(model_b, provider="antigravity-oauth")
    cred_id = uf.resolve_oauth_credential_id_from_row(conn_row)

    def _fake_rebuild_spec(client: Any) -> Any:
        if client is client_a:
            return SimpleNamespace(
                user_id=user_id,
                provider=provider_a,
                model_name=model_a,
                credential_id=cred_id,
                custom_entry=None,
            )
        return SimpleNamespace(
            user_id=user_id,
            provider="antigravity-oauth",
            model_name=model_b,
            credential_id="cred-b",
            custom_entry=None,
        )

    monkeypatch.setattr(oauth_refresh_mod, "oauth_rebuild_spec", _fake_rebuild_spec)
    redis_key_a = quota_redis_key(model_a, client_a, user_id=user_id)
    assert redis_key_a is not None

    redis_store: dict[str, Any] = {}

    class _FakeRedis:
        async def get(self, key: str) -> Any:
            val = redis_store.get(key)
            return dict(val) if isinstance(val, dict) else val

        async def set(self, key: str, value: Any, ttl: int | None = None) -> bool:
            redis_store[key] = dict(value) if isinstance(value, dict) else value
            return True

    monkeypatch.setattr(redis_cache_mod, "get_cache_client", lambda: _FakeRedis())

    async def _admit_all(
        *,
        subject_user_id: str,
        candidate_model: str,
        payer_user_id: str | None = None,
        allowed_pool: Sequence[str] | None = None,
        ignore_custom_models: bool = True,
        policy: Any = None,
        model_pref: Mapping[str, Any] | None = None,
        conn: Any = None,
        require_policy_fn: Any = None,
        availability_fn: Any = None,
        resolve_route_fn: Any = None,
    ) -> uf.FallbackAdmissionResult:
        return uf.FallbackAdmissionResult(
            admitted=True,
            model_name=candidate_model,
            billing="oauth",
            route=RouteFingerprint(
                model_key=candidate_model,
                provider="antigravity-oauth",
                model_id=candidate_model,
                bound_base_url="https://antigravity.example",
                key_fingerprint="fp-b",
                billing="oauth",
            ),
        )

    async def _build_client(model_name: str) -> Any:
        return client_b if model_name == model_b else client_a

    def _make_ctrl() -> uf.ChannelTurnQuotaFallbackController:
        ctrl = uf.ChannelTurnQuotaFallbackController(
            user_id=user_id,
            payer_user_id=user_id,
            platform="feishu",
            original_model=model_a,
            acquire_candidate_fn=create_autospec(
                uf.acquire_fallback_candidate_live, side_effect=_admit_all
            ),
        )
        ctrl._build_candidate_client = create_autospec(
            ctrl._build_candidate_client, side_effect=_build_client
        )
        return ctrl

    async def _handler(req: Any) -> Any:
        return SimpleNamespace(result=[AIMessage(content=f"ok:{req.model.model}")])

    req_http = httpx.Request("POST", "https://example.invalid/v1/messages")
    bare_plan_limit = _QuotaRefusalError(
        "Subscription quota exhausted for this window",
        status_code=429,
        refusal=ProviderRefusal("plan_limit"),
    )
    longer_rate_limited = openai.RateLimitError(
        "Error code: 429 - rate limit exceeded",
        response=httpx.Response(429, request=req_http, headers={"Retry-After": "7200"}),
        body={"error": {"code": "rate_limit_exceeded", "message": "rate limit exceeded"}},
    )

    # 1. plan_limit (provider_reset_at=None, 10m TTL) extended by longer rate_limited (2h)
    ctrl_local = _make_ctrl()
    mw_local = ModelResilienceMiddleware(
        primary_name=model_a,
        primary_client=client_a,
        fallbacks=[],
        max_retries=0,
        user_id=user_id,
        channel_quota_fallback=ctrl_local,
    )
    h_pl, fr_pl, fe_pl = mw_local._evaluate_cooldown(bare_plan_limit, now_epoch=now_ts)
    assert h_pl == float(DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS)
    await mw_local._aremember_quota_exhausted(
        model_a,
        h_pl,
        bare_plan_limit,
        client_a,
        frozen_refusal=fr_pl,
        frozen_expires_at=fe_pl,
        now_epoch=now_ts,
    )
    assert redis_store[redis_key_a]["provider_reset_at"] is None
    assert "until" not in redis_store[redis_key_a]["refusal"]

    await mw_local._aremember_quota_exhausted(
        model_a,
        7200.0,
        longer_rate_limited,
        client_a,
        now_epoch=now_ts,
    )
    merged = redis_store[redis_key_a]
    assert merged["expires_at"] == pytest.approx(now_ts + 7200.0)
    assert merged["provider_reset_at"] is None
    assert merged["refusal"]["reason"] == "plan_limit"
    assert "until" not in merged["refusal"]

    # Local cache & benched refusal wrapper preserve synthetic marker without fabricating until
    scope_a = mw_local._quota_scope_key(model_a, client_a)
    benched_local, _ = mw_local._build_benched_refusal(model_a, mw_local._quota_exhausted[scope_a])
    local_refusal = pe_mod.read_refusal(benched_local)
    assert local_refusal is not None and local_refusal.reason == "plan_limit"
    assert local_refusal.until is None
    assert uf.extract_reset_at_from_exception(benched_local) is None

    # Mid-turn channel fallback using local cache omits ETA
    res_local = await mw_local.awrap_model_call(_FakeModelRequest(client_a), _handler)
    assert res_local.result[0].content == f"ok:{model_b}"
    assert ctrl_local.active_record is not None
    assert ctrl_local.active_record["reset_at"] is None
    assert "预计" not in ctrl_local.active_record["notice"]

    # Fresh worker hydrating merged Redis record also omits ETA in mid-turn fallback
    ctrl_remote = _make_ctrl()
    mw_remote = ModelResilienceMiddleware(
        primary_name=model_a,
        primary_client=client_a,
        fallbacks=[],
        max_retries=0,
        user_id=user_id,
        channel_quota_fallback=ctrl_remote,
    )
    res_remote = await mw_remote.awrap_model_call(_FakeModelRequest(client_a), _handler)
    assert res_remote.result[0].content == f"ok:{model_b}"
    assert ctrl_remote.active_record is not None
    assert ctrl_remote.active_record["reset_at"] is None
    assert "预计" not in ctrl_remote.active_record["notice"]

    # Pre-dispatch availability inspection omits ETA as well
    avail = await uf.inspect_subscription_availability(
        user_id, model_a, now=now + timedelta(seconds=30)
    )
    assert avail.available is False
    assert avail.kind == "quota_cooldown"
    assert avail.refusal_code == "plan_limit"
    assert avail.reset_at is None
    assert "预计" not in (avail.message or "")

    # 2. Reverse order: longer rate_limited (2h) first, then plan_limit with provider_reset_at=None
    redis_store.clear()
    ctrl_rev = _make_ctrl()
    mw_rev = ModelResilienceMiddleware(
        primary_name=model_a,
        primary_client=client_a,
        fallbacks=[],
        max_retries=0,
        user_id=user_id,
        channel_quota_fallback=ctrl_rev,
    )
    await mw_rev._aremember_quota_exhausted(
        model_a,
        7200.0,
        longer_rate_limited,
        client_a,
        now_epoch=now_ts,
    )
    bare_plan_limit_2 = _QuotaRefusalError(
        "Subscription quota exhausted for this window",
        status_code=429,
        refusal=ProviderRefusal("plan_limit"),
    )
    h_pl2, fr_pl2, fe_pl2 = mw_rev._evaluate_cooldown(bare_plan_limit_2, now_epoch=now_ts)
    assert h_pl2 is not None
    await mw_rev._aremember_quota_exhausted(
        model_a,
        h_pl2,
        bare_plan_limit_2,
        client_a,
        frozen_refusal=fr_pl2,
        frozen_expires_at=fe_pl2,
        now_epoch=now_ts,
    )
    merged_rev = redis_store[redis_key_a]
    assert merged_rev["expires_at"] == pytest.approx(now_ts + 7200.0)
    assert merged_rev["provider_reset_at"] is None
    assert merged_rev["refusal"]["reason"] == "plan_limit"
    assert "until" not in merged_rev["refusal"]

    res_rev = await mw_rev.awrap_model_call(_FakeModelRequest(client_a), _handler)
    assert res_rev.result[0].content == f"ok:{model_b}"
    assert ctrl_rev.active_record is not None
    assert ctrl_rev.active_record["reset_at"] is None
    assert "预计" not in ctrl_rev.active_record["notice"]


def _make_progress_poll_conn(fb_meta: dict[str, Any]) -> Any:
    """Build ``create_autospec`` psycopg async DB doubles for ``_update_inbound_progress_once``."""
    from psycopg import AsyncConnection, AsyncCursor, AsyncTransaction

    state: dict[str, Any] = {"one": None}
    cur = create_autospec(AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False

    async def _execute(sql: str, params: Any = ()) -> Any:
        _ = params
        norm = " ".join(str(sql).split()).upper()
        state["one"] = None
        if "SELECT EXISTS (" in norm and "STATUS = 'IN_FLIGHT'" in norm:
            state["one"] = {"in_flight": False}
        elif "SELECT EXISTS (" in norm and "STATUS = 'UNKNOWN'" in norm:
            state["one"] = {"has_unknown_text": False}
        elif "AS CNT" in norm:
            state["one"] = {"cnt": 0}
        elif "HAS_DELIVERED_CURRENT_AGENT_SEND" in norm:
            state["one"] = {
                "has_delivered_current_agent_send": False,
                "has_delivered_current_files_only": False,
                "has_failed_current_agent_send": False,
                "has_unresolved_current_agent_send_images": False,
                "unresolved_current_agent_sends": [],
            }
        elif "METADATA -> 'SUBSCRIPTION_FALLBACK'" in norm:
            state["one"] = {"subscription_fallback": fb_meta}
        return cur

    async def _fetchone() -> dict[str, Any] | None:
        return state["one"]

    cur.execute.side_effect = _execute
    cur.fetchone.side_effect = _fetchone

    tx = create_autospec(AsyncTransaction, instance=True)
    tx.__aenter__.return_value = tx
    tx.__aexit__.return_value = False

    conn = create_autospec(AsyncConnection, instance=True)
    conn.transaction.return_value = tx
    conn.cursor.return_value = cur
    return conn


@pytest.mark.asyncio
async def test_channel_notice_reformats_at_send_time_when_crossing_recovery_timestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the clock crosses `reset_at` between notice generation (switch time) and
    delivery (`current_notice`, `send_message`, `finalization`, `update_inbound_progress`),
    the sent notice is re-formatted from structured fields and drops the passed ETA."""
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        lambda: _make_dalton_config_with_pool([], tz="Asia/Shanghai"),
    )
    monkeypatch.setattr(config_env, "CHANNEL_GATEWAY_URL", "http://gateway.test")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "svc-token-0123456789abcdef0123456789abcdef")

    t_gen = datetime(2026, 11, 30, 6, 0, tzinfo=timezone.utc)      # 14:00 HKT
    reset_at = datetime(2026, 11, 30, 6, 10, tzinfo=timezone.utc)  # 14:10 HKT
    t_before = datetime(2026, 11, 30, 6, 5, tzinfo=timezone.utc)   # 14:05 HKT (before reset)
    t_after = datetime(2026, 11, 30, 6, 15, tzinfo=timezone.utc)   # 14:15 HKT (after reset)
    clock_box = {"now": t_gen}

    monkeypatch.setattr(
        uf,
        "_utc_now",
        create_autospec(uf._utc_now, side_effect=lambda: clock_box["now"]),
    )

    generated_notice = uf.format_channel_quota_fallback_notice(
        original_model="claude-opus-5-5-oauth",
        fallback_model="gemini-4-hydrogen-high-oauth",
        kind="subscription_quota_exhausted",
        reset_at=reset_at,
        now=t_gen,
    )
    assert "预计 14:10 恢复" in generated_notice

    ctrl = uf.ChannelTurnQuotaFallbackController(
        user_id="user-1",
        platform="feishu",
        original_model="claude-opus-5-5-oauth",
        initial_record={
            "scope": "channel_chat",
            "platform": "feishu",
            "original_model": "claude-opus-5-5-oauth",
            "fallback_model": "gemini-4-hydrogen-high-oauth",
            "reason": "plan_limit",
            "reset_at": reset_at.isoformat(),
            "notice": generated_notice,
        },
    )

    # 1. Before recovery time: still shows estimated recovery time
    clock_box["now"] = t_before
    notice_before = ctrl.current_notice() or ""
    assert "预计 14:10 恢复" in notice_before
    delivery_before = ctrl.current_notice_delivery(thread_id="th-1", run_id="run-1")
    assert delivery_before is not None and "预计 14:10 恢复" in delivery_before[1]

    # 2. Cross recovery time before sending: cached active_record["notice"] still holds the old text,
    #    but current_notice(), current_notice_delivery(), and real send_message drop the passed ETA!
    clock_box["now"] = t_after
    assert ctrl.active_record is not None
    assert "预计 14:10 恢复" in ctrl.active_record["notice"]

    notice_after = ctrl.current_notice() or ""
    assert "预计" not in notice_after
    assert "14:10" not in notice_after
    assert "订阅额度冷却中" in notice_after
    assert uf._resolve_model_display_name("claude-opus-5-5-oauth") in notice_after
    assert uf._resolve_model_display_name("gemini-4-hydrogen-high-oauth") in notice_after

    delivery_after = ctrl.current_notice_delivery(thread_id="th-1", run_id="run-1")
    assert delivery_after is not None
    assert delivery_after[1] == notice_after

    captured_payloads: list[dict[str, Any]] = []
    responses_queue = [
        httpx.Response(200, json={"status": "sent", "duplicate": False, "address": "feishu:@me", "current": True}),
        httpx.Response(200, json={"status": "sent", "duplicate": False, "address": "feishu:@me", "current": True}),
    ]

    def _handle_request(request: httpx.Request) -> httpx.Response:
        captured_payloads.append(json.loads(request.content.decode("utf-8")))
        return responses_queue.pop(0)

    transport = httpx.MockTransport(_handle_request)
    monkeypatch.setattr(
        messaging_tools_mod,
        "_client",
        create_autospec(messaging_tools_mod._client, side_effect=lambda: httpx.AsyncClient(transport=transport)),
    )
    send_tool = {t.name: t for t in build_messaging_tools("analyst")}["send_message"]
    await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": "分析结论"}, "id": "tc-cross-1", "type": "tool_call"},
        config={
            "configurable": {
                "user_id": "user-1",
                "thread_id": "th-cross",
                "run_id": "run-cross",
                "workspace_id": "ws-1",
                "platform": "feishu",
                "dalton_channel_quota_fallback": ctrl,
            }
        },
    )
    assert len(captured_payloads) == 2
    sent_notice_text = captured_payloads[0]["text"]
    assert sent_notice_text == notice_after
    assert "预计" not in sent_notice_text
    assert "14:10" not in sent_notice_text
    assert captured_payloads[1]["text"] == "分析结论"

    # 3. Finalization also re-formats notice at finalize time instead of persisting stale cached text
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
        "channel_quota_fallback": ctrl,
    }
    outcome = await runs_finalization.assemble_finalize_artifacts(
        ("th-cross", str(uuid4())),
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
    assert meta["persisted_channel_fallback_notice"] == notice_after
    assert outcome.metadata["subscription_fallback"]["notice"] == notice_after
    assert "预计" not in meta["persisted_channel_fallback_notice"]

    # 4. Inbound progress DB poll re-formats even when stored DB notice still carries stale ETA
    run_uuid = str(uuid4())
    stale_db_fb_meta = {
        "scope": "channel_chat",
        "platform": "feishu",
        "original_model": "claude-opus-5-5-oauth",
        "fallback_model": "gemini-4-hydrogen-high-oauth",
        "reason": "plan_limit",
        "reset_at": reset_at.isoformat(),
        "notice": generated_notice,
    }

    res_progress = await cg_db._update_inbound_progress_once(
        run_id=run_uuid,
        conn=_make_progress_poll_conn(stale_db_fb_meta),
    )
    assert res_progress["channel_fallback_notice"] == notice_after
    assert "预计" not in res_progress["channel_fallback_notice"]
    assert "14:10" not in res_progress["channel_fallback_notice"]


@pytest.mark.asyncio
async def test_missing_refresh_token_needs_reauth_preserves_auth_notice_kind_on_rerender(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``needs_reauth`` with ``last_error_code='missing_refresh_token'`` keeps auth-unavailable notice at send time."""
    from src.server.database import oauth_tokens as oauth_tokens_mod

    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        create_autospec(
            dalton_settings_mod.get_dalton_config,
            return_value=_make_dalton_config_with_pool(
                ["claude-opus-5-5-oauth", "gemini-4-hydrogen-high-oauth"]
            ),
        ),
    )
    monkeypatch.setattr(config_env, "CHANNEL_GATEWAY_URL", "http://gateway.test")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "svc-token-0123456789abcdef0123456789abcdef")

    # 1. Probe sees a real needs_reauth connection row with last_error_code='missing_refresh_token'
    async def _fake_get_oauth_conn(user_id: str, provider: str) -> dict[str, Any] | None:
        _ = user_id
        if "claude" in provider:
            return {
                "provider": provider,
                "account_id": "acct-claude-1",
                "needs_reauth_at": datetime(2026, 11, 30, 6, 0, tzinfo=timezone.utc),
                "last_error_code": "missing_refresh_token",
            }
        return {
            "provider": provider,
            "account_id": "acct-gemini-1",
            "needs_reauth_at": None,
            "last_error_code": None,
        }

    monkeypatch.setattr(
        oauth_tokens_mod,
        "get_oauth_connection",
        create_autospec(oauth_tokens_mod.get_oauth_connection, side_effect=_fake_get_oauth_conn),
    )
    monkeypatch.setattr(
        user_models,
        "get_model_preference",
        create_autospec(
            user_models.get_model_preference,
            return_value={"default_model": "claude-opus-5-5-oauth"},
        ),
    )
    monkeypatch.setattr(
        uf,
        "acquire_fallback_candidate_live",
        create_autospec(
            uf.acquire_fallback_candidate_live,
            return_value=uf.FallbackAdmissionResult(
                admitted=True,
                model_name="gemini-4-hydrogen-high-oauth",
                billing="oauth",
                route=RouteFingerprint(
                    model_key="gemini-4-hydrogen-high-oauth",
                    provider="google-oauth",
                    model_id="gemini-4-hydrogen-high",
                    bound_base_url="https://oauth.example",
                    key_fingerprint="fp-1",
                    billing="oauth",
                ),
            ),
        ),
    )

    async def _fake_resolve_llm_config(*args: Any, **kwargs: Any) -> Any:
        _ = kwargs
        chosen = args[2]
        return SimpleNamespace(
            llm=SimpleNamespace(name=chosen),
            llm_client=_FakeOAuthClient(chosen, provider="google-oauth"),
        )

    monkeypatch.setattr(
        auto_fb_mod,
        "resolve_llm_config",
        create_autospec(auto_fb_mod.resolve_llm_config, side_effect=_fake_resolve_llm_config),
    )

    cfg, record = await auto_fb_mod.resolve_automation_turn_llm_config(
        SimpleNamespace(),
        "user-1",
        "claude-opus-5-5-oauth",
        is_byok=False,
        channel_platform="feishu",
    )
    assert record is not None
    assert record["reason"] == "missing_refresh_token"
    assert record["notice_kind"] == "oauth_auth_unavailable"
    assert "订阅授权暂不可用" in record["notice"]
    assert "订阅额度冷却中" not in record["notice"]

    # 2. Controller re-render, direct helper re-render, and real send_message all preserve auth category
    ctrl = getattr(cfg, "_dalton_channel_quota_fallback")
    rerendered = uf.format_channel_fallback_notice_from_record(record) or ""
    assert "订阅授权暂不可用" in rerendered
    assert "订阅额度冷却中" not in rerendered
    assert ctrl.current_notice() == rerendered

    captured_payloads: list[dict[str, Any]] = []
    responses_queue = [
        httpx.Response(200, json={"status": "sent", "duplicate": False, "address": "feishu:@me", "current": True}),
        httpx.Response(200, json={"status": "sent", "duplicate": False, "address": "feishu:@me", "current": True}),
    ]

    def _handle_request(request: httpx.Request) -> httpx.Response:
        captured_payloads.append(json.loads(request.content.decode("utf-8")))
        return responses_queue.pop(0)

    transport = httpx.MockTransport(_handle_request)
    monkeypatch.setattr(
        messaging_tools_mod,
        "_client",
        create_autospec(messaging_tools_mod._client, side_effect=lambda: httpx.AsyncClient(transport=transport)),
    )
    send_tool = {t.name: t for t in build_messaging_tools("analyst")}["send_message"]
    await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": "回复正文"}, "id": "tc-reauth-1", "type": "tool_call"},
        config={
            "configurable": {
                "user_id": "user-1",
                "thread_id": "th-reauth",
                "run_id": "run-reauth",
                "workspace_id": "ws-1",
                "platform": "feishu",
                "dalton_channel_quota_fallback": ctrl,
            }
        },
    )
    assert len(captured_payloads) == 2
    assert "订阅授权暂不可用" in captured_payloads[0]["text"]
    assert "订阅额度冷却中" not in captured_payloads[0]["text"]

    # 3. Finalization & inbound progress DB poll also preserve auth category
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
        "channel_quota_fallback": ctrl,
    }
    outcome = await runs_finalization.assemble_finalize_artifacts(
        ("th-reauth", str(uuid4())),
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
    persisted_fb = outcome.metadata["subscription_fallback"]
    assert persisted_fb["notice_kind"] == "oauth_auth_unavailable"
    assert "订阅授权暂不可用" in persisted_fb["notice"]
    assert "订阅额度冷却中" not in persisted_fb["notice"]

    res_progress = await cg_db._update_inbound_progress_once(
        run_id=str(uuid4()),
        conn=_make_progress_poll_conn(persisted_fb),
    )
    assert "订阅授权暂不可用" in res_progress["channel_fallback_notice"]
    assert "订阅额度冷却中" not in res_progress["channel_fallback_notice"]

    # 4. Subsequent mid-turn fallback (B -> C) still preserves original A's auth category
    ctrl.record_switch_succeeded(
        cand_name="gpt-6.2-sol-oauth",
        cand_client=_FakeOAuthClient("gpt-6.2-sol-oauth", provider="openai-oauth"),
        record={
            "scope": "channel_chat",
            "platform": "feishu",
            "original_model": "gemini-4-hydrogen-high-oauth",
            "fallback_model": "gpt-6.2-sol-oauth",
            "reason": "plan_limit",
            "notice_kind": "subscription_quota_exhausted",
            "reset_at": datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc).isoformat(),
        },
    )
    assert ctrl.active_record is not None
    assert ctrl.active_record["notice_kind"] == "oauth_auth_unavailable"
    assert "订阅授权暂不可用" in (ctrl.current_notice() or "")
    assert "订阅额度冷却中" not in (ctrl.current_notice() or "")


def test_legacy_fallback_record_without_notice_kind_falls_back_to_reason_inference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy persisted records lacking ``notice_kind`` continue to infer category from ``reason``."""
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        create_autospec(
            dalton_settings_mod.get_dalton_config,
            return_value=_make_dalton_config_with_pool(
                ["claude-opus-5-5-oauth", "gemini-4-hydrogen-high-oauth"]
            ),
        ),
    )
    t_before = datetime(2026, 11, 30, 6, 5, tzinfo=timezone.utc)
    reset_at = datetime(2026, 11, 30, 6, 10, tzinfo=timezone.utc)
    t_after = datetime(2026, 11, 30, 6, 15, tzinfo=timezone.utc)

    legacy_auth = {
        "scope": "channel_chat",
        "platform": "feishu",
        "original_model": "claude-opus-5-5-oauth",
        "fallback_model": "gemini-4-hydrogen-high-oauth",
        "reason": "oauth_reauth_required",
        "reset_at": None,
        "notice": "stale",
    }
    rendered_auth = uf.format_channel_fallback_notice_from_record(legacy_auth, now=t_before) or ""
    assert "订阅授权暂不可用" in rendered_auth
    assert "订阅额度冷却中" not in rendered_auth

    legacy_quota = {
        "scope": "channel_chat",
        "platform": "feishu",
        "original_model": "claude-opus-5-5-oauth",
        "fallback_model": "gemini-4-hydrogen-high-oauth",
        "reason": "plan_limit",
        "reset_at": reset_at.isoformat(),
        "notice": "stale",
    }
    rendered_quota_before = uf.format_channel_fallback_notice_from_record(legacy_quota, now=t_before) or ""
    assert "订阅额度冷却中" in rendered_quota_before
    assert "预计 14:10 恢复" in rendered_quota_before

    rendered_quota_after = uf.format_channel_fallback_notice_from_record(legacy_quota, now=t_after) or ""
    assert "订阅额度冷却中" in rendered_quota_after
    assert "预计" not in rendered_quota_after
    assert "14:10" not in rendered_quota_after


@pytest.mark.asyncio
async def test_send_message_standalone_notice_retry_reformats_after_crossing_reset_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When standalone notice first attempt fails and retry crosses ``reset_at``, retry re-renders with the same key."""
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        create_autospec(
            dalton_settings_mod.get_dalton_config,
            return_value=_make_dalton_config_with_pool(
                ["claude-opus-5-5-oauth", "gemini-4-hydrogen-high-oauth"]
            ),
        ),
    )
    monkeypatch.setattr(config_env, "CHANNEL_GATEWAY_URL", "http://gateway.test")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "svc-token-0123456789abcdef0123456789abcdef")

    reset_at = datetime(2026, 11, 30, 6, 10, tzinfo=timezone.utc)  # 14:10 HKT
    t_before = datetime(2026, 11, 30, 6, 9, tzinfo=timezone.utc)   # 14:09 HKT
    t_after = datetime(2026, 11, 30, 6, 11, tzinfo=timezone.utc)   # 14:11 HKT
    clock_box = {"now": t_before}

    monkeypatch.setattr(
        uf,
        "_utc_now",
        create_autospec(uf._utc_now, side_effect=lambda: clock_box["now"]),
    )

    ctrl = uf.ChannelTurnQuotaFallbackController(
        user_id="user-1",
        platform="feishu",
        original_model="claude-opus-5-5-oauth",
        initial_record={
            "scope": "channel_chat",
            "platform": "feishu",
            "original_model": "claude-opus-5-5-oauth",
            "fallback_model": "gemini-4-hydrogen-high-oauth",
            "reason": "plan_limit",
            "notice_kind": "subscription_quota_exhausted",
            "reset_at": reset_at.isoformat(),
            "notice": uf.format_channel_quota_fallback_notice(
                original_model="claude-opus-5-5-oauth",
                fallback_model="gemini-4-hydrogen-high-oauth",
                kind="subscription_quota_exhausted",
                reset_at=reset_at,
                now=t_before,
            ),
        },
    )

    captured_payloads: list[dict[str, Any]] = []

    def _handle_request(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(payload)
        if len(captured_payloads) == 1:
            # First standalone notice attempt fails; advance clock past reset_at before retry.
            clock_box["now"] = t_after
            return httpx.Response(
                200,
                json={"status": "failed", "code": "unavailable", "address": "feishu:@me", "current": True},
            )
        return httpx.Response(
            200,
            json={"status": "sent", "duplicate": False, "address": "feishu:@me", "current": True},
        )

    transport = httpx.MockTransport(_handle_request)
    monkeypatch.setattr(
        messaging_tools_mod,
        "_client",
        create_autospec(messaging_tools_mod._client, side_effect=lambda: httpx.AsyncClient(transport=transport)),
    )

    send_tool = {t.name: t for t in build_messaging_tools("analyst")}["send_message"]
    await send_tool.ainvoke(
        {"name": "send_message", "args": {"text": "正文"}, "id": "tc-retry-cross-1", "type": "tool_call"},
        config={
            "configurable": {
                "user_id": "user-1",
                "thread_id": "th-retry",
                "run_id": "run-retry",
                "workspace_id": "ws-1",
                "platform": "feishu",
                "dalton_channel_quota_fallback": ctrl,
            }
        },
    )

    assert len(captured_payloads) == 3
    first_notice, retry_notice, body_send = captured_payloads
    assert first_notice["idempotency_key"] == retry_notice["idempotency_key"]
    assert first_notice["idempotency_key"].startswith(uf.CHANNEL_FALLBACK_NOTICE_KEY_PREFIX)
    assert "预计 14:10 恢复" in first_notice["text"]
    assert "预计" not in retry_notice["text"]
    assert "14:10" not in retry_notice["text"]
    assert "订阅额度冷却中" in retry_notice["text"]
    assert body_send["text"] == "正文"
