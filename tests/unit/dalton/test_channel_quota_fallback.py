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

import json
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import httpx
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
from src.dalton.channels.deliverable_text import resolve_channel_fallback_text
from src.dalton.database import channel_gateway as cg_db
from src.dalton.llm import near_empty_reply as near_empty_mod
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
from src.tools.messaging import build_messaging_tools
from src.tools.messaging import tools as messaging_tools_mod


async def _resolve_turn_model_spec(
    model: str | None,
    *,
    reasoning_effort_override: Any = None,
    ignore_custom_models_override: bool | None = None,
) -> Any:
    """Signature specification matching ``src.server.services.thread_agent.thread_resolver``."""
    raise NotImplementedError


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

    # Idempotent standalone first-block prepending (separated by a blank line)
    delivered = resolve_channel_fallback_text(
        extracted_text="苹果三季度营收符合预期。",
        saw_business_tool_call=False,
        sent_to_current_count=0,
        channel_fallback_notice=notice,
    )
    lines = delivered.splitlines()
    assert lines[0] == notice
    assert lines[1] == ""
    assert lines[2] == "苹果三季度营收符合预期。"
    assert uf.prepend_channel_fallback_notice(notice, delivered) == delivered
    assert uf.prepend_channel_fallback_notice(notice, "---\n正文") == f"{notice}\n\n---\n正文"
    assert (
        uf.prepend_channel_fallback_notice(notice, "| A | B |\n|---|---|\n| 1 | 2 |")
        == f"{notice}\n\n| A | B |\n|---|---|\n| 1 | 2 |"
    )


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

    resolve_mock = create_autospec(_resolve_turn_model_spec, side_effect=_fake_resolve)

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

    resolve_mock = create_autospec(_resolve_turn_model_spec, side_effect=_fake_resolve)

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

    resolve_mock = create_autospec(_resolve_turn_model_spec, side_effect=_fake_resolve)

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
    build_mock = create_autospec(_fake_build, side_effect=_fake_build)

    controller = uf.ChannelTurnQuotaFallbackController(
        user_id="user-1",
        payer_user_id="user-1",
        platform=platform,
        original_model="claude-opus-5-5-oauth",
        acquire_candidate_fn=acquire_mock,
        resolve_client_fn=build_mock,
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

        def cursor(self, row_factory: Any = None) -> _FakeCursor:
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
        resolve_client_fn=_build_client,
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

    reset_a = datetime(2026, 11, 29, 10, 30, tzinfo=timezone.utc)
    reset_b = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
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
    assert "18:30" in notice_c  # preserves original model A's recovery time (10:30 UTC = 18:30 HKT)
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


@pytest.mark.asyncio
async def test_send_message_dedup_digest_ignores_notice_and_retries_failed_and_covers_files_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config_env, "CHANNEL_GATEWAY_URL", "http://gateway.test")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "svc-token-0123456789abcdef0123456789abcdef")
    monkeypatch.setenv("DALTON_NEAR_EMPTY_RETRY_ENABLED", "1")
    monkeypatch.setenv("DALTON_STRICT_DELIVERABLE_TEXT", "1")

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
        "thread_id": "thread-1",
        "run_id": "run-dedup-1",
        "workspace_id": "ws-1",
        "platform": "feishu",
    }

    # Register a retry-send dedup key for the original payload (without notice)
    original_text = "苹果三季度营收同比增长 12%。"
    expected_digest = near_empty_mod.compute_send_payload_digest(
        original_text,
        [],
        default_workspace_id="ws-1",
    )
    with near_empty_mod._RETRY_SEND_DEDUP_LOCK:
        near_empty_mod._RETRY_SEND_DEDUP_REGISTRY[("run-dedup-1", "tc-dedup")] = (
            near_empty_mod.RetrySendDedupInfo(
                delivery_key="retry-key-stable-1",
                payload_digest=expected_digest,
                retry_dedup_by_target=False,
            )
        )

    try:
        # 1. Item 4: dedup digest & idempotency_key are identical without notice vs with notice A vs with notice B
        notice_b = "（注：Claude Opus 5.5 订阅额度冷却中，预计 14:30 恢复，本条由 Gemini 4 Hydrogen High 代答）"
        notice_c = "（注：Claude Opus 5.5 订阅额度冷却中，预计 14:30 恢复，本条由 GPT-6.2 Sol 代答）"

        responses_queue.extend(
            [
                httpx.Response(200, json={"status": "sent", "address": "feishu:dm:ou_1", "current": True}),
                httpx.Response(200, json={"status": "sent", "address": "feishu:dm:ou_1", "current": True}),
                httpx.Response(200, json={"status": "sent", "address": "feishu:dm:ou_1", "current": True}),
            ]
        )

        # (a) No notice
        await send_tool.ainvoke(
            {"name": "send_message", "args": {"text": original_text}, "id": "tc-dedup", "type": "tool_call"},
            config={"configurable": dict(base_cfg)},
        )
        # (b) With notice B
        ctrl_b = uf.ChannelTurnQuotaFallbackController(
            user_id="user-1",
            platform="feishu",
            original_model="claude-opus-5-5-oauth",
            initial_record={"scope": "channel_chat", "notice": notice_b},
        )
        await send_tool.ainvoke(
            {"name": "send_message", "args": {"text": original_text}, "id": "tc-dedup", "type": "tool_call"},
            config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl_b}},
        )
        # (c) With notice C
        ctrl_c = uf.ChannelTurnQuotaFallbackController(
            user_id="user-1",
            platform="feishu",
            original_model="claude-opus-5-5-oauth",
            initial_record={"scope": "channel_chat", "notice": notice_c},
        )
        await send_tool.ainvoke(
            {"name": "send_message", "args": {"text": original_text}, "id": "tc-dedup", "type": "tool_call"},
            config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl_c}},
        )

        assert captured_payloads[0]["payload_digest"] == expected_digest
        assert captured_payloads[1]["payload_digest"] == expected_digest
        assert captured_payloads[2]["payload_digest"] == expected_digest
        assert captured_payloads[0]["idempotency_key"] == "retry-key-stable-1"
        assert captured_payloads[1]["idempotency_key"] == "retry-key-stable-1"
        assert captured_payloads[2]["idempotency_key"] == "retry-key-stable-1"
        assert captured_payloads[0]["text"] == original_text
        assert captured_payloads[1]["text"] == f"{notice_b}\n\n{original_text}"
        assert captured_payloads[2]["text"] == f"{notice_c}\n\n{original_text}"

        # 2. Item 5a: HTTP 200 with status="failed" MUST NOT mark notice emitted; next successful send carries it
        captured_payloads.clear()
        ctrl_retry = uf.ChannelTurnQuotaFallbackController(
            user_id="user-1",
            platform="feishu",
            original_model="claude-opus-5-5-oauth",
            initial_record={"scope": "channel_chat", "notice": notice_b},
        )
        responses_queue.extend(
            [
                httpx.Response(200, json={"status": "failed", "code": "unavailable", "message": "Temporary error"}),
                httpx.Response(200, json={"status": "sent", "address": "feishu:dm:ou_1", "current": True}),
                httpx.Response(200, json={"status": "sent", "address": "feishu:dm:ou_1", "current": True}),
            ]
        )

        # First call returns HTTP 200 + status="failed"
        await send_tool.ainvoke(
            {"name": "send_message", "args": {"text": "第一条"}, "id": "tc-fail-1", "type": "tool_call"},
            config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl_retry}},
        )
        assert captured_payloads[0]["text"] == f"{notice_b}\n\n第一条"
        assert ctrl_retry.send_message_notice_emitted is False

        # Second call succeeds -> STILL carries notice and marks emitted=True
        await send_tool.ainvoke(
            {"name": "send_message", "args": {"text": "第二条"}, "id": "tc-ok-2", "type": "tool_call"},
            config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl_retry}},
        )
        assert captured_payloads[1]["text"] == f"{notice_b}\n\n第二条"
        assert ctrl_retry.send_message_notice_emitted is True

        # Third call in same turn -> notice NOT repeated
        await send_tool.ainvoke(
            {"name": "send_message", "args": {"text": "第三条"}, "id": "tc-ok-3", "type": "tool_call"},
            config={"configurable": {**base_cfg, "dalton_channel_quota_fallback": ctrl_retry}},
        )
        assert captured_payloads[2]["text"] == "第三条"

        # 3. Item 5b: files-only send (text="", files=["results/report.pdf"]) carries notice line
        #    while keeping payload_digest computed from empty original text + files
        captured_payloads.clear()
        ctrl_files = uf.ChannelTurnQuotaFallbackController(
            user_id="user-1",
            platform="feishu",
            original_model="claude-opus-5-5-oauth",
            initial_record={"scope": "channel_chat", "notice": notice_b},
        )
        responses_queue.append(
            httpx.Response(
                200,
                json={
                    "status": "sent",
                    "address": "feishu:dm:ou_1",
                    "current": True,
                    "files": [{"path": "results/report.pdf", "status": "sent"}],
                },
            )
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
        expected_files_digest = near_empty_mod.compute_send_payload_digest(
            "",
            [{"path": "results/report.pdf"}],
            default_workspace_id="ws-1",
        )
        assert captured_payloads[0]["payload_digest"] == expected_files_digest
        assert captured_payloads[0]["text"] == notice_b
        assert captured_payloads[0]["files"] == [{"path": "results/report.pdf", "workspace_id": None}]
        assert ctrl_files.send_message_notice_emitted is True
    finally:
        with near_empty_mod._RETRY_SEND_DEDUP_LOCK:
            near_empty_mod._RETRY_SEND_DEDUP_REGISTRY.pop(("run-dedup-1", "tc-dedup"), None)

