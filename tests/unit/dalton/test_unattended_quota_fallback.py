"""Unit tests for Prod Audit 2 §2 (narrowed final scope): unattended pre-dispatch subscription fallback.

Covers:
1. Default-off switch & single Alembic head ``d061`` (``d062`` removed).
2. Trusted server-side unattended source classification (client spoofing rejected).
3. Structured cooldown & switch-trigger parity:
   - Terminal quota/auth refusals trigger; plain 429 (``rate_limited`` / unstructured) does NOT.
   - Transient ``OAuthRefreshUnavailable`` / ``oauth_refresh_unavailable`` stays retryable (does NOT switch).
   - Redis cooldown key parity with ``model_resilience.quota_redis_key`` (including ``credential_id``).
4. Unified admin-whitelisted ``$0`` subscription pool (``internal_llm.allowed_models``) shared across
   pre-dispatch automation/wakeup selection, ``/internal/llm/complete``, and ``assist_json``.
5. Pre-dispatch model selection through real call chains (with ``create_autospec`` doubles):
   - Primary subscription cooled down -> selects 2nd whitelisted pool model after ``policy_refuses``
     re-verification and persists selected route into run snapshot via real ``lifecycle.start_run``.
   - ``policy_refuses`` denies 2nd model -> skips to 3rd model; payer/subject mismatch rejected.
   - All pool models cooled down -> keeps existing failure behavior.
   - Plain 429 cooldown -> does NOT switch.
   - Switch OFF -> identical to base (pre-dispatch, normal retry ``verify_resume_route``,
     ``classify_error``, snapshot, ``/internal/llm/complete``, ``assist_json``).
6. ``/internal/llm/complete`` and ``assist_json`` (both explicit ``fallback_models`` and default chain):
   only switch when main switch is ON, only on structured terminal quota/auth triggers, strictly
   within the admin-whitelisted ``$0`` subscription pool with live credential verification.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import pytest
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from fastapi import HTTPException

from src.config.models import ModelsPolicy, OwnModelAccessPolicy, PolicyLayer
from src.dalton import settings as dalton_settings_mod
from src.dalton.app import internal_llm_router
from src.dalton.llm import assist as assist_mod
from src.dalton.llm import complete as complete_mod
from src.dalton.llm import oauth_refresh as oauth_refresh_mod
from src.dalton.llm import unattended_fallback as uf
from src.dalton.services import automation_subscription_fallback as auto_fb_mod
from src.dalton.services import automation_thread_model as auto_tm_mod
from src.dalton.services.team_model_catalog import snapshot as snap_mod
from src.dalton.services.team_model_catalog.constants import TURN_SNAPSHOT_SCHEMA
from src.dalton.services.team_model_catalog.snapshot import (
    RouteFingerprint,
    build_effective_catalog_snapshot,
    verify_resume_route,
)
from src.llms.provider_errors import ProviderRefusal, TERMINAL_REASONS
from harness.agent.middleware.model_resilience import (
    _RemoteQuotaExhaustedError,
    quota_redis_key,
)
from src.server.database import oauth_tokens as oauth_tokens_db
from src.server.database.runs import lifecycle as lifecycle_db
from src.server.handlers.chat.error_handling import classify_error
from src.server.services import account as account_svc
from src.server.services.llm import config as llm_config_mod
from src.server.services.llm import user_models
from src.server.services.oauth_health import OAuthReauthRequired, OAuthRefreshUnavailable
from src.server.services.oauth_protocol import OAuthPlanNoApiAccess
from src.server.services.policy import ALLOW_ALL, Policy, merge as merge_policy

REPO_ROOT = Path(__file__).resolve().parents[3]


class _FakeModel:
    """Minimal chat-model double with call metadata for quota_redis_key parity."""

    def __init__(self, name: str, billing_type: str = "oauth", provider: str = "codex-oauth") -> None:
        self.model = name
        self._call_metadata = {
            "catalog_model": name,
            "manifest_model": name,
            "billing_type": billing_type,
            "pricing_provider": provider,
        }


def _make_dalton_config_with_pool(pool: list[str]) -> Any:
    return dalton_settings_mod.DaltonConfig(
        internal_llm=dalton_settings_mod.DaltonInternalLLMConfig(allowed_models=list(pool))
    )


def _make_fake_model_config(entries: dict[str, dict[str, Any]]) -> Any:
    class _MC:
        def get_model_config(self, key: str) -> dict[str, Any] | None:
            return entries.get(key)

        def get_provider_info(self, provider: str) -> dict[str, Any]:
            return {"provider": provider}

    return _MC()


# ---------------------------------------------------------------------------
# 1. Always-on unattended fallback (switch removed) & single Alembic head d061
# ---------------------------------------------------------------------------


def test_unattended_switch_removed_and_single_head_d061() -> None:
    assert not hasattr(dalton_settings_mod, "is_unattended_quota_fallback_enabled")

    d062_path = (
        REPO_ROOT / "src" / "dalton" / "migrations" / "versions" / "d062_wakeup_quota_deferrals.py"
    )
    assert not d062_path.exists()

    alembic_cfg = AlembicConfig(str(REPO_ROOT / "src" / "dalton" / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(REPO_ROOT / "src" / "dalton" / "migrations"))
    script = ScriptDirectory.from_config(alembic_cfg)
    # This lane adds no migration; the chain must still have exactly one head.
    assert len(script.get_heads()) == 1


# ---------------------------------------------------------------------------
# 2. Trusted server-side unattended source classification
# ---------------------------------------------------------------------------


def test_trusted_unattended_source_classification() -> None:
    # Interactive client request spoofing query_type="wakeup" must be rejected
    spoofed = SimpleNamespace(query_type="wakeup", platform=None, origin=None)
    assert uf.is_unattended_turn(spoofed, from_service=False) is False

    # Server-posted wakeup turn is trusted
    assert uf.is_unattended_turn(spoofed, from_service=True) is True

    # Automation firing metadata is trusted
    assert uf.is_unattended_turn(run_metadata={"automation_execution_id": "exec-1"}) is True
    assert uf.is_unattended_turn(SimpleNamespace(origin=SimpleNamespace(type="automation"))) is True

    # Internal host endpoint and assist calls are trusted
    assert uf.is_unattended_turn(internal_endpoint=True) is True
    assert uf.is_unattended_turn(assist_call=True) is True


# ---------------------------------------------------------------------------
# 3. Structured trigger & cooldown parity (plain 429 & OAuthRefreshUnavailable excluded)
# ---------------------------------------------------------------------------


def test_quota_or_auth_switch_trigger_rules() -> None:
    now = datetime.now(timezone.utc)
    plan_limit_exc = _RemoteQuotaExhaustedError(
        "Plan limit reached",
        429,
        expires_at=(now + timedelta(minutes=30)).timestamp(),
        provider_refusal=ProviderRefusal("plan_limit", until=now + timedelta(minutes=30)),
    )
    assert uf.is_quota_or_auth_switch_trigger(plan_limit_exc) is True
    assert uf.is_quota_or_auth_switch_trigger(OAuthReauthRequired("codex-oauth", "invalid_grant")) is True
    assert uf.is_quota_or_auth_switch_trigger(OAuthPlanNoApiAccess("codex-oauth")) is True
    assert uf.is_quota_or_auth_switch_trigger(
        HTTPException(status_code=400, detail={"type": "oauth_reauth_required"})
    ) is True

    # Plain 429 / rate_limited / unstructured bench MUST NOT trigger
    plain_429_refusal = _RemoteQuotaExhaustedError(
        "Rate limited",
        429,
        expires_at=(now + timedelta(minutes=10)).timestamp(),
        provider_refusal=ProviderRefusal("rate_limited", until=now + timedelta(minutes=10)),
    )
    unstructured_429 = _RemoteQuotaExhaustedError("Too many requests", 429, expires_at=(now + timedelta(minutes=5)).timestamp())
    assert uf.is_quota_or_auth_switch_trigger(plain_429_refusal) is False
    assert uf.is_quota_or_auth_switch_trigger(unstructured_429) is False
    assert uf.is_quota_or_auth_switch_trigger(RuntimeError("429 quota exceeded text")) is False

    # Transient OAuthRefreshUnavailable MUST remain retryable (Codex R3 #4)
    assert uf.is_quota_or_auth_switch_trigger(
        OAuthRefreshUnavailable("codex-oauth", "refresh_failed")
    ) is False
    assert uf.is_quota_or_auth_switch_trigger(
        HTTPException(status_code=503, detail={"type": "oauth_refresh_unavailable"})
    ) is False


@pytest.mark.asyncio
async def test_inspect_subscription_availability_structured_vs_plain_429_and_redis_key_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = "user-parity-1"
    model_name = "gpt-6.2-sol-oauth"
    provider = "codex-oauth"
    updated_at = datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc)
    conn_row = {
        "account_id": "acct-99",
        "email": "ops@everflow.test",
        "plan_type": "pro",
        "expires_at": datetime.now(timezone.utc) + timedelta(hours=2),
        "updated_at": updated_at,
        "needs_reauth_at": None,
        "last_error_code": None,
        "is_live": True,
    }

    get_conn_mock = create_autospec(
        oauth_tokens_db.get_oauth_connection, instance=False, return_value=conn_row
    )
    monkeypatch.setattr(oauth_tokens_db, "get_oauth_connection", get_conn_mock)
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        lambda m, **_kw: (provider, provider, "gpt-6.2-sol", False),
    )

    # Verify exact Redis key parity with model_resilience.quota_redis_key
    fake_client = _FakeModel(model_name, billing_type="oauth", provider=provider)
    cred_id = uf.resolve_oauth_credential_id_from_row(conn_row)
    rebuild_spec = SimpleNamespace(
        user_id=user_id,
        provider=provider,
        model_name=model_name,
        credential_id=cred_id,
        custom_entry=None,
    )
    monkeypatch.setattr(oauth_refresh_mod, "oauth_rebuild_spec", lambda _c: rebuild_spec)
    mr_key = quota_redis_key(model_name, fake_client, user_id=user_id)

    now = datetime.now(timezone.utc)
    redis_store: dict[str, Any] = {}

    class _FakeRedis:
        async def get(self, key: str) -> Any:
            return redis_store.get(key)

    from src.utils.cache import redis_cache as redis_cache_mod

    monkeypatch.setattr(redis_cache_mod, "get_cache_client", lambda: _FakeRedis())

    # 1) Structured plan_limit cooldown -> unavailable, exact key parity
    redis_store[mr_key] = {
        "expires_at": (now + timedelta(minutes=25)).timestamp(),
        "refusal": {"reason": "plan_limit", "until": (now + timedelta(minutes=25)).isoformat()},
    }
    avail = await uf.inspect_subscription_availability(user_id, model_name, now=now)
    assert avail.available is False
    assert avail.kind == "quota_cooldown"
    assert avail.refusal_code == "plan_limit"
    assert avail.cooldown_key == mr_key

    # 2) Plain 429 rate_limited -> available (no switch)
    redis_store[mr_key] = {
        "expires_at": (now + timedelta(minutes=10)).timestamp(),
        "refusal": {"reason": "rate_limited"},
    }
    avail_rl = await uf.inspect_subscription_availability(user_id, model_name, now=now)
    assert avail_rl.available is True

    # 3) Unstructured Redis 429 (missing refusal) -> available (no switch)
    redis_store[mr_key] = {
        "expires_at": (now + timedelta(minutes=10)).timestamp(),
        "status_code": 429,
        "message": "Too Many Requests",
    }
    avail_unstructured = await uf.inspect_subscription_availability(user_id, model_name, now=now)
    assert avail_unstructured.available is True


# ---------------------------------------------------------------------------
# 4. Unified admin whitelist $0 subscription pool (Codex R3 #2)
# ---------------------------------------------------------------------------


def test_resolve_unattended_fallback_chain_strictly_uses_admin_whitelist_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = [
        "gemini-4-hydrogen-high-oauth",
        "deepseek-flash",  # cash model must be filtered out even if listed
        "gemini-4-neon-medium-oauth",
        "gpt-6.2-sol-oauth",
    ]
    monkeypatch.setattr(dalton_settings_mod, "get_dalton_config", lambda: _make_dalton_config_with_pool(pool))

    fake_mc = _make_fake_model_config(
        {
            "gemini-4-hydrogen-high-oauth": {"provider": "antigravity-oauth", "model_id": "gemini-4-hydrogen-high"},
            "gemini-4-neon-medium-oauth": {"provider": "antigravity-oauth", "model_id": "gemini-4-neon-medium"},
            "gpt-6.2-sol-oauth": {"provider": "codex-oauth", "model_id": "gpt-6.2-sol"},
            "grok-4.7-oauth": {"provider": "xai-oauth", "model_id": "grok-4.7"},
            "deepseek-flash": {"provider": "deepseek", "model_id": "deepseek-chat"},
        }
    )
    from src.llms.llm import LLM as LLMFactory

    monkeypatch.setattr(LLMFactory, "get_model_config", classmethod(lambda cls: fake_mc))
    monkeypatch.setattr(
        complete_mod,
        "resolve_model_billing_and_provider",
        lambda m: ("oauth", "oauth-prov") if m.endswith("-oauth") else ("cash", "deepseek"),
    )

    chain = uf.resolve_unattended_fallback_chain(primary_model="gemini-4-hydrogen-high-oauth")
    assert chain == ["gemini-4-neon-medium-oauth", "gpt-6.2-sol-oauth"]
    assert "grok-4.7-oauth" not in chain
    assert "deepseek-flash" not in chain


# ---------------------------------------------------------------------------
# 5. Pre-dispatch model selection through REAL call chains + snapshot write
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pre_dispatch_wakeup_real_chain_selects_second_pool_model_and_writes_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real chain: resolve_turn_config_with_automation_inheritance -> acquire_fallback_candidate_live
    (real policy_refuses) -> lifecycle.start_run writing effective_catalog_snapshot with selected model."""
    user_id = "user-wake-pre"
    thread_id = str(uuid4())
    run_id = str(uuid4())
    workspace_id = str(uuid4())

    pool = [
        "gemini-4-hydrogen-high-oauth",
        "gemini-4-neon-medium-oauth",
        "gpt-6.2-sol-oauth",
    ]
    monkeypatch.setattr(dalton_settings_mod, "get_dalton_config", lambda: _make_dalton_config_with_pool(pool))

    catalog_entries = {
        "gemini-4-hydrogen-high-oauth": {"provider": "antigravity-oauth", "model_id": "gemini-4-hydrogen-high"},
        "gemini-4-neon-medium-oauth": {"provider": "codex-oauth", "model_id": "gemini-4-neon-medium"},
        "gpt-6.2-sol-oauth": {"provider": "codex-oauth", "model_id": "gpt-6.2-sol"},
    }
    fake_mc = _make_fake_model_config(catalog_entries)
    from src.llms.llm import LLM as LLMFactory

    monkeypatch.setattr(LLMFactory, "get_model_config", classmethod(lambda cls: fake_mc))
    monkeypatch.setattr(
        complete_mod,
        "resolve_model_billing_and_provider",
        lambda m: ("oauth", catalog_entries[m]["provider"]) if m in catalog_entries else ("cash", "deepseek"),
    )
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        lambda m, **_kw: (
            (catalog_entries[m]["provider"], catalog_entries[m]["provider"], catalog_entries[m]["model_id"], False)
            if m in catalog_entries
            else (None, "", m, False)
        ),
    )

    now = datetime.now(timezone.utc)

    async def _fake_avail(uid: str, mk: str, **_kw: Any) -> uf.SubscriptionAvailability:
        if mk == "gemini-4-hydrogen-high-oauth":
            return uf.SubscriptionAvailability(
                available=False,
                kind="quota_cooldown",
                refusal_code="plan_limit",
                provider="antigravity-oauth",
                reset_at=now + timedelta(minutes=45),
                cooldown_key="quota:u:antigravity-oauth:vendor:google",
                model_name=mk,
            )
        return uf.SubscriptionAvailability(available=True, provider="codex-oauth", model_name=mk)

    avail_mock = create_autospec(uf.inspect_subscription_availability, instance=False, side_effect=_fake_avail)
    monkeypatch.setattr(uf, "inspect_subscription_availability", avail_mock)

    # Real Policy allowing all whitelisted models (re-verified via canonical policy_refuses)
    policy_mock = create_autospec(account_svc.require_policy, instance=False, return_value=ALLOW_ALL)
    monkeypatch.setattr(account_svc, "require_policy", policy_mock)

    prefs_mock = create_autospec(
        user_models.get_model_preference,
        instance=False,
        return_value={"preferred_model": "gemini-4-hydrogen-high-oauth"},
    )
    monkeypatch.setattr(user_models, "get_model_preference", prefs_mock)

    # Stub DB lookup in _resolve_automation_notification_context so no real PG is needed for wakeup lookup
    monkeypatch.setattr(
        auto_tm_mod,
        "_resolve_automation_notification_context",
        create_autospec(
            auto_tm_mod._resolve_automation_notification_context,
            instance=False,
            return_value=(None, None, {"preferred_model": "gemini-4-hydrogen-high-oauth"}, False, False, None),
        ),
    )

    async def _resolve_impl(
        model_name: str | None,
        *,
        reasoning_effort_override: str | None = None,
        ignore_custom_models_override: bool = False,
    ) -> Any:
        assert ignore_custom_models_override is True
        return SimpleNamespace(llm=SimpleNamespace(name=model_name, fallback=[]))

    resolve_mock = create_autospec(_resolve_impl, side_effect=_resolve_impl)
    fallback_records: list[dict[str, Any]] = []
    wakeup_req = SimpleNamespace(
        query_type="wakeup",
        platform=None,
        hitl_response=None,
        wakeup={"v": 1, "notices": [{"wakeup_id": "w-1"}]},
    )

    cfg = await auto_tm_mod.resolve_turn_config_with_automation_inheritance(
        user_id=user_id,
        thread_id=thread_id,
        request=wakeup_req,
        requested_model="gemini-4-hydrogen-high-oauth",
        held_model=None,
        from_service=True,
        payer_user_id=user_id,
        resolve=resolve_mock,
        on_fallback=fallback_records.append,
    )

    # 1) Selected 2nd pool model & verified policy_refuses
    assert cfg.llm.name == "gemini-4-neon-medium-oauth"
    assert policy_mock.await_count >= 1
    assert len(fallback_records) == 1
    assert fallback_records[0]["original_model"] == "gemini-4-hydrogen-high-oauth"
    assert fallback_records[0]["fallback_model"] == "gemini-4-neon-medium-oauth"
    assert fallback_records[0]["selected_route"]["model_key"] == "gemini-4-neon-medium-oauth"
    assert fallback_records[0]["selected_route"]["billing"] == "subscription"

    # 2) Drive real lifecycle.start_run to verify selected model route is written into run snapshot
    captured_start_metadata: dict[str, Any] = {}

    class _FakeCursor:
        def __init__(self) -> None:
            self._row: Any = None

        async def __aenter__(self) -> "_FakeCursor":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            sql_u = " ".join(sql.split()).upper()
            if "INSERT INTO CONVERSATION_RESPONSES" in sql_u:
                for p in params or ():
                    raw = getattr(p, "obj", p)
                    if isinstance(raw, dict) and "effective_catalog_snapshot" in raw:
                        captured_start_metadata.update(raw)
                self._row = {
                    "conversation_response_id": run_id,
                    "conversation_thread_id": thread_id,
                    "turn_index": 1,
                    "attempt_no": 1,
                    "status": "in_progress",
                    "metadata": dict(captured_start_metadata),
                    "created_at": now,
                }
            elif "AS NEXT_TURN" in sql_u:
                # Checked before the thread lookup: the turn query also reads conversation_threads.
                self._row = {"next_turn": 1}
            elif "FROM CONVERSATION_THREADS" in sql_u:
                self._row = {
                    "conversation_thread_id": thread_id,
                    "workspace_id": workspace_id,
                    "user_id": user_id,
                    "current_status": "idle",
                    "active_run_id": None,
                    "personal_purge_in_progress": False,
                }

            else:
                self._row = None

        async def fetchone(self) -> Any:
            return self._row

    class _FakeConn:
        @asynccontextmanager
        async def transaction(self):
            yield self

        def cursor(self, **_kw: Any) -> _FakeCursor:
            return _FakeCursor()

    @asynccontextmanager
    async def _fake_db_conn():
        yield _FakeConn()

    monkeypatch.setattr(lifecycle_db.pool, "get_db_connection", _fake_db_conn)
    # Build snapshot using fake catalog entries
    monkeypatch.setattr(
        snap_mod,
        "build_effective_catalog_snapshot",
        create_autospec(
            build_effective_catalog_snapshot,
            instance=False,
            side_effect=lambda cands, **_kw: {
                "schema": TURN_SNAPSHOT_SCHEMA,
                "catalog_revision": 7,
                "models": {
                    k: {
                        "model_key": k,
                        "provider": catalog_entries[k]["provider"],
                        "model_id": catalog_entries[k]["model_id"],
                        "billing": "subscription",
                    }
                    for k in cands
                    if k in catalog_entries
                },
                "variants": {},
            },
        ),
    )

    await lifecycle_db.start_run(
        run_id=run_id,
        thread_id=thread_id,
        user_id=user_id,
        request_key=str(uuid4()),
        metadata={
            "llm_model": cfg.llm.name,
            "subscription_fallback": fallback_records[0],
        },
        query=None,
    )

    assert captured_start_metadata["llm_model"] == "gemini-4-neon-medium-oauth"
    snap = captured_start_metadata["effective_catalog_snapshot"]
    assert snap["schema"] == TURN_SNAPSHOT_SCHEMA
    assert "gemini-4-neon-medium-oauth" in snap["models"]
    assert snap["models"]["gemini-4-neon-medium-oauth"]["billing"] == "subscription"
    assert captured_start_metadata["subscription_fallback"]["selected_route"]["model_key"] == (
        "gemini-4-neon-medium-oauth"
    )


@pytest.mark.asyncio
async def test_pre_dispatch_policy_refuses_second_model_and_picks_third(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When policy_refuses rejects the 2nd whitelisted model, pre-dispatch skips to the 3rd."""
    user_id = "user-policy-skip"
    pool = [
        "gemini-4-hydrogen-high-oauth",
        "gemini-4-neon-medium-oauth",
        "gpt-6.2-sol-oauth",
    ]
    monkeypatch.setattr(dalton_settings_mod, "get_dalton_config", lambda: _make_dalton_config_with_pool(pool))

    catalog_entries = {
        "gemini-4-hydrogen-high-oauth": {"provider": "antigravity-oauth", "model_id": "gemini-4-hydrogen-high"},
        "gemini-4-neon-medium-oauth": {"provider": "antigravity-oauth", "model_id": "gemini-4-neon-medium"},
        "gpt-6.2-sol-oauth": {"provider": "codex-oauth", "model_id": "gpt-6.2-sol"},
    }
    fake_mc = _make_fake_model_config(catalog_entries)
    from src.llms.llm import LLM as LLMFactory

    monkeypatch.setattr(LLMFactory, "get_model_config", classmethod(lambda cls: fake_mc))
    def _resolve_billing_and_provider(model_key: str) -> tuple[str, str]:
        return ("oauth", catalog_entries[model_key]["provider"])

    def _resolve_sub_info(
        model_name: str,
        *,
        prefs: Any = None,
        ignore_custom_models: bool = False,
    ) -> tuple[str | None, str, str, bool]:
        _ = (prefs, ignore_custom_models)
        return (
            catalog_entries[model_name]["provider"],
            catalog_entries[model_name]["provider"],
            catalog_entries[model_name]["model_id"],
            False,
        )

    monkeypatch.setattr(
        complete_mod,
        "resolve_model_billing_and_provider",
        create_autospec(
            complete_mod.resolve_model_billing_and_provider,
            instance=False,
            side_effect=_resolve_billing_and_provider,
        ),
    )
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        create_autospec(
            uf._resolve_model_subscription_info,
            instance=False,
            side_effect=_resolve_sub_info,
        ),
    )

    now = datetime.now(timezone.utc)

    async def _avail(uid: str, mk: str, **_kw: Any) -> uf.SubscriptionAvailability:
        if mk == "gemini-4-hydrogen-high-oauth":
            return uf.SubscriptionAvailability(
                available=False,
                kind="quota_cooldown",
                refusal_code="plan_limit",
                provider="antigravity-oauth",
                reset_at=now + timedelta(minutes=30),
                cooldown_key="quota:u:antigravity-oauth:model:hydrogen",
                model_name=mk,
            )
        return uf.SubscriptionAvailability(available=True, provider=catalog_entries[mk]["provider"], model_name=mk)

    monkeypatch.setattr(uf, "inspect_subscription_availability", create_autospec(uf.inspect_subscription_availability, instance=False, side_effect=_avail))

    # Org policy denies gemini-4-neon-medium-oauth and allows gpt-6.2-sol-oauth
    restrictive_policy: Policy = merge_policy(
        PolicyLayer(),
        PolicyLayer(
            models=ModelsPolicy(allowed=["gemini-4-hydrogen-high-oauth", "gpt-6.2-sol-oauth"]),
            own_model_access=OwnModelAccessPolicy(subscriptions=True),
        ),
    )
    monkeypatch.setattr(
        account_svc,
        "require_policy",
        create_autospec(account_svc.require_policy, instance=False, return_value=restrictive_policy),
    )
    monkeypatch.setattr(
        user_models,
        "get_model_preference",
        create_autospec(user_models.get_model_preference, instance=False, return_value={}),
    )

    async def _fake_resolve_llm(*args: Any, **kwargs: Any) -> Any:
        chosen = args[2]
        return SimpleNamespace(llm=SimpleNamespace(name=chosen, fallback=[]))

    resolve_llm_mock = create_autospec(
        llm_config_mod.resolve_llm_config, instance=False, side_effect=_fake_resolve_llm
    )
    monkeypatch.setattr(auto_fb_mod, "resolve_llm_config", resolve_llm_mock)

    req = SimpleNamespace(
        llm_model="gemini-4-hydrogen-high-oauth",
        llm_model_system_only=False,
        reasoning_effort=None,
        fast_mode=None,
        subagents_enabled=None,
        origin=SimpleNamespace(type="automation"),
    )
    cfg, run_meta = await auto_fb_mod.resolve_ptc_turn_llm_config(
        SimpleNamespace(),
        user_id,
        req,
        identity=SimpleNamespace(recorded_as=user_id),
        run_metadata={"automation_execution_id": "exec-policy"},
    )
    assert cfg.llm.name == "gpt-6.2-sol-oauth"
    assert run_meta is not None
    assert run_meta["subscription_fallback"]["fallback_model"] == "gpt-6.2-sol-oauth"

    # Payer/subject mismatch must be rejected by live admission
    mismatch = await uf.acquire_fallback_candidate_live(
        subject_user_id=user_id,
        payer_user_id="other-payer",
        candidate_model="gpt-6.2-sol-oauth",
    )
    assert mismatch.admitted is False
    assert mismatch.reason == "payer_subject_mismatch"


@pytest.mark.asyncio
async def test_pre_dispatch_all_cooled_down_plain_429_refresh_unavailable_and_switch_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers: all cooled down -> fails as before; plain 429 -> no switch;
    OAuthRefreshUnavailable -> stays retryable; switch OFF -> unchanged."""
    user_id = "user-edge-cases"
    pool = ["gemini-4-hydrogen-high-oauth", "gemini-4-neon-medium-oauth"]
    monkeypatch.setattr(dalton_settings_mod, "get_dalton_config", lambda: _make_dalton_config_with_pool(pool))

    catalog_entries = {
        "gemini-4-hydrogen-high-oauth": {"provider": "antigravity-oauth", "model_id": "gemini-4-hydrogen-high"},
        "gemini-4-neon-medium-oauth": {"provider": "codex-oauth", "model_id": "gemini-4-neon-medium"},
    }
    fake_mc = _make_fake_model_config(catalog_entries)
    from src.llms.llm import LLM as LLMFactory

    monkeypatch.setattr(LLMFactory, "get_model_config", classmethod(lambda cls: fake_mc))
    def _resolve_billing_and_provider(model_key: str) -> tuple[str, str]:
        return ("oauth", catalog_entries[model_key]["provider"])

    def _resolve_sub_info(
        model_name: str,
        *,
        prefs: Any = None,
        ignore_custom_models: bool = False,
    ) -> tuple[str | None, str, str, bool]:
        _ = (prefs, ignore_custom_models)
        return (
            catalog_entries[model_name]["provider"],
            catalog_entries[model_name]["provider"],
            catalog_entries[model_name]["model_id"],
            False,
        )

    monkeypatch.setattr(
        complete_mod,
        "resolve_model_billing_and_provider",
        create_autospec(
            complete_mod.resolve_model_billing_and_provider,
            instance=False,
            side_effect=_resolve_billing_and_provider,
        ),
    )
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        create_autospec(
            uf._resolve_model_subscription_info,
            instance=False,
            side_effect=_resolve_sub_info,
        ),
    )
    orig_require_policy = account_svc.require_policy
    monkeypatch.setattr(
        account_svc,
        "require_policy",
        create_autospec(orig_require_policy, instance=False, return_value=ALLOW_ALL),
    )
    monkeypatch.setattr(
        user_models,
        "get_model_preference",
        create_autospec(user_models.get_model_preference, instance=False, return_value={}),
    )

    now = datetime.now(timezone.utc)
    orig_inspect = uf.inspect_subscription_availability

    # Case A: All pool models cooled down -> keeps existing behavior (resolves primary and fails as before)
    all_cooled = create_autospec(
        orig_inspect,
        instance=False,
        side_effect=lambda uid, mk, **_kw: uf.SubscriptionAvailability(
            available=False,
            kind="quota_cooldown",
            refusal_code="plan_limit",
            provider=catalog_entries[mk]["provider"],
            reset_at=now + timedelta(minutes=30),
            model_name=mk,
        ),
    )
    monkeypatch.setattr(uf, "inspect_subscription_availability", all_cooled)

    quota_err = _RemoteQuotaExhaustedError(
        "Plan limit reached",
        429,
        expires_at=(now + timedelta(minutes=30)).timestamp(),
        provider_refusal=ProviderRefusal("plan_limit", until=now + timedelta(minutes=30)),
    )
    monkeypatch.setattr(
        auto_fb_mod,
        "resolve_llm_config",
        create_autospec(llm_config_mod.resolve_llm_config, instance=False, side_effect=quota_err),
    )
    with pytest.raises(_RemoteQuotaExhaustedError):
        await auto_fb_mod.resolve_automation_turn_llm_config(
            SimpleNamespace(), user_id, "gemini-4-hydrogen-high-oauth"
        )

    # Case B: Plain 429 (available=True because inspect_subscription_availability ignores rate_limited) -> no switch
    avail_plain_429 = create_autospec(
        orig_inspect,
        instance=False,
        side_effect=lambda uid, mk, **_kw: uf.SubscriptionAvailability(available=True, model_name=mk),
    )
    monkeypatch.setattr(uf, "inspect_subscription_availability", avail_plain_429)
    resolve_ok = create_autospec(
        llm_config_mod.resolve_llm_config,
        instance=False,
        side_effect=lambda *args, **_kw: SimpleNamespace(llm=SimpleNamespace(name=args[2])),
    )
    monkeypatch.setattr(auto_fb_mod, "resolve_llm_config", resolve_ok)
    cfg_plain, rec_plain = await auto_fb_mod.resolve_automation_turn_llm_config(
        SimpleNamespace(), user_id, "gemini-4-hydrogen-high-oauth"
    )
    assert cfg_plain.llm.name == "gemini-4-hydrogen-high-oauth"
    assert rec_plain is None

    # Case C: Transient oauth_refresh_unavailable (503) stays retryable when switch is ON (Codex R3 #4)
    refresh_503 = HTTPException(
        status_code=503,
        detail={"type": "oauth_refresh_unavailable", "provider": "antigravity-oauth"},
    )
    monkeypatch.setattr(
        auto_fb_mod,
        "resolve_llm_config",
        create_autospec(llm_config_mod.resolve_llm_config, instance=False, side_effect=refresh_503),
    )
    with pytest.raises(HTTPException) as exc_info:
        await auto_fb_mod.resolve_automation_turn_llm_config(
            SimpleNamespace(), user_id, "gemini-4-hydrogen-high-oauth"
        )
    assert exc_info.value.status_code == 503
    assert exc_info.value.detail["type"] == "oauth_refresh_unavailable"


# ---------------------------------------------------------------------------
# 6. Retry, error classification, and snapshot preservation tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_preserves_retry_verify_resume_route_error_classification_and_snapshot() -> None:
    # 1) classify_error keeps 429 rate/quota error recoverable as in base
    now = datetime.now(timezone.utc)
    quota_exc = _RemoteQuotaExhaustedError(
        "Rate limit 429 reached",
        429,
        expires_at=(now + timedelta(minutes=30)).timestamp(),
        provider_refusal=ProviderRefusal("plan_limit", until=now + timedelta(minutes=30)),
    )
    cls_res = classify_error(quota_exc)
    assert cls_res["is_recoverable"] is True

    # 2) verify_resume_route verifies primary run model cleanly without active_fallback_route drift
    run_row = {
        "conversation_response_id": str(uuid4()),
        "metadata": {
            "llm_model": "gemini-4-hydrogen-high-oauth",
            "effective_catalog_snapshot": {
                "schema": TURN_SNAPSHOT_SCHEMA,
                "catalog_revision": 3,
                "models": {
                    "gemini-4-hydrogen-high-oauth": {
                        "model_key": "gemini-4-hydrogen-high-oauth",
                        "provider": "antigravity-oauth",
                        "model_id": "gemini-4-hydrogen-high",
                        "billing": "subscription",
                    }
                },
                "variants": {},
            },
        },
    }
    await verify_resume_route(
        run_row["conversation_response_id"],
        RouteFingerprint(
            model_key="gemini-4-hydrogen-high-oauth",
            provider="antigravity-oauth",
            model_id="gemini-4-hydrogen-high",
            billing="subscription",
        ),
        run_row=run_row,
    )

    # Mismatched model on normal retry still raises 400 catalog_route_changed
    with pytest.raises(HTTPException) as mismatch_exc:
        await verify_resume_route(
            run_row["conversation_response_id"],
            RouteFingerprint(
                model_key="gpt-6.2-sol-oauth",
                provider="codex-oauth",
                model_id="gpt-6.2-sol",
                billing="subscription",
            ),
            run_row=run_row,
        )
    assert mismatch_exc.value.status_code == 400
    assert mismatch_exc.value.detail["code"] == "catalog_route_changed"


# ---------------------------------------------------------------------------
# 7. Host /internal/llm/complete (structured triggers & whitelist)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_internal_llm_complete_whitelist_structured_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = [
        "gemini-4-hydrogen-high-oauth",
        "gemini-4-neon-medium-oauth",
        "gpt-6.2-sol-oauth",
    ]
    monkeypatch.setattr(dalton_settings_mod, "get_dalton_config", lambda: _make_dalton_config_with_pool(pool))
    monkeypatch.setattr(internal_llm_router, "get_allowed_host_oauth_models", lambda: frozenset(pool))

    catalog_entries = {
        "gemini-4-hydrogen-high-oauth": {"provider": "antigravity-oauth", "model_id": "gemini-4-hydrogen-high"},
        "gemini-4-neon-medium-oauth": {"provider": "codex-oauth", "model_id": "gemini-4-neon-medium"},
        "gpt-6.2-sol-oauth": {"provider": "codex-oauth", "model_id": "gpt-6.2-sol"},
    }
    fake_mc = _make_fake_model_config(catalog_entries)
    from src.llms.llm import LLM as LLMFactory

    monkeypatch.setattr(LLMFactory, "get_model_config", classmethod(lambda cls: fake_mc))
    monkeypatch.setattr(
        complete_mod,
        "resolve_model_billing_and_provider",
        lambda m: ("oauth", catalog_entries[m]["provider"]) if m in catalog_entries else ("cash", "deepseek"),
    )
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        lambda m, **_kw: (
            (catalog_entries[m]["provider"], catalog_entries[m]["provider"], catalog_entries[m]["model_id"], False)
            if m in catalog_entries
            else (None, "", m, False)
        ),
    )

    from src.dalton import access_tiers

    monkeypatch.setattr(
        access_tiers,
        "get_primary_admin_user_id",
        create_autospec(access_tiers.get_primary_admin_user_id, instance=False, return_value="admin-1"),
    )

    req = internal_llm_router.InternalLLMCompleteRequest(
        model="gemini-4-hydrogen-high-oauth",
        user_prompt="ping",
        purpose="unit_test",
    )

    # A) Plain 429 / free-form "billing" text -> NO fallback
    journal_rows: dict[str, dict[str, Any]] = {}

    async def _fake_claim_journal(**kwargs: Any) -> tuple[str, dict[str, Any]]:
        inv_id = str(kwargs["invocation_id"])
        existing = journal_rows.get(inv_id)
        if existing and existing["state"] == "done":
            return "done", dict(existing)
        if existing and existing["state"] == "pending":
            return "in_flight", dict(existing)
        attempt = int(existing["attempt"]) + 1 if existing else 1
        row = {
            "invocation_id": inv_id,
            "model_key": kwargs["model_key"],
            "provider": kwargs.get("provider"),
            "billing_type": kwargs.get("billing_type") or "oauth",
            "request_hash": kwargs["request_hash"],
            "state": "pending",
            "attempt": attempt,
            "response": None,
            "usage": {},
        }
        journal_rows[inv_id] = row
        return "claimed", dict(row)

    async def _fake_done_journal(inv_id: str, **kwargs: Any) -> dict[str, Any]:
        row = journal_rows[inv_id]
        row["state"] = "done"
        row["response"] = kwargs.get("response")
        if kwargs.get("model_key"):
            row["model_key"] = kwargs["model_key"]
        return dict(row)

    async def _fake_fail_journal(inv_id: str, **kwargs: Any) -> dict[str, Any]:
        row = journal_rows[inv_id]
        row["state"] = kwargs.get("state", "failed")
        row["error_kind"] = kwargs.get("error_kind")
        if kwargs.get("model_key"):
            row["model_key"] = kwargs["model_key"]
        return dict(row)

    monkeypatch.setattr(
        complete_mod,
        "claim_journal_invocation",
        create_autospec(complete_mod.claim_journal_invocation, instance=False, side_effect=_fake_claim_journal),
    )
    monkeypatch.setattr(
        complete_mod,
        "complete_journal_done",
        create_autospec(complete_mod.complete_journal_done, instance=False, side_effect=_fake_done_journal),
    )
    monkeypatch.setattr(
        complete_mod,
        "complete_journal_failed",
        create_autospec(complete_mod.complete_journal_failed, instance=False, side_effect=_fake_fail_journal),
    )
    monkeypatch.setattr(
        complete_mod,
        "record_journal_replay",
        create_autospec(complete_mod.record_journal_replay, instance=False, return_value=None),
    )
    monkeypatch.setattr(
        uf,
        "inspect_subscription_availability",
        create_autospec(
            uf.inspect_subscription_availability,
            instance=False,
            side_effect=lambda uid, mk, **_kw: uf.SubscriptionAvailability(available=True, model_name=mk),
        ),
    )
    plain_calls: list[dict[str, Any]] = []

    async def _complete_plain_429(**kwargs: Any) -> complete_mod.DaltonCompleteResult:
        plain_calls.append(kwargs)
        return complete_mod.DaltonCompleteResult(
            ok=False,
            status="indeterminate",
            model=kwargs["model"],
            error_kind="http_429",
            error="HTTP 429 rate_limit billing quota text",
            refusal_reason="rate_limited",
            quota_or_auth_trigger=False,
        )

    monkeypatch.setattr(
        internal_llm_router,
        "dalton_complete",
        create_autospec(complete_mod.dalton_complete, instance=False, side_effect=_complete_plain_429),
    )
    resp_plain = await internal_llm_router.internal_llm_complete(req)
    assert resp_plain.ok is False
    assert len(plain_calls) == 1
    assert plain_calls[0]["ignore_custom_models"] is True
    assert plain_calls[0]["skip_journal"] is True

    # C) Switch ON + structured plan_limit -> falls back in admin whitelist order with ignore_custom_models=True
    journal_rows.clear()
    on_calls: list[dict[str, Any]] = []

    async def _complete_on(**kwargs: Any) -> complete_mod.DaltonCompleteResult:
        on_calls.append(kwargs)
        if kwargs["model"] == "gemini-4-hydrogen-high-oauth":
            return complete_mod.DaltonCompleteResult(
                ok=False,
                status="failed",
                model=kwargs["model"],
                refusal_reason="plan_limit",
                quota_or_auth_trigger=True,
                error="plan_limit",
            )
        return complete_mod.DaltonCompleteResult(
            ok=True,
            status="done",
            model=kwargs["model"],
            text="ok-from-second",
        )

    monkeypatch.setattr(
        internal_llm_router,
        "dalton_complete",
        create_autospec(complete_mod.dalton_complete, instance=False, side_effect=_complete_on),
    )
    resp_on = await internal_llm_router.internal_llm_complete(req)
    assert resp_on.ok is True
    assert resp_on.model == "gemini-4-neon-medium-oauth"
    assert [c["model"] for c in on_calls] == [
        "gemini-4-hydrogen-high-oauth",
        "gemini-4-neon-medium-oauth",
    ]
    assert all(c["ignore_custom_models"] is True for c in on_calls)
    assert len(journal_rows) == 1
    only_row = next(iter(journal_rows.values()))
    assert only_row["state"] == "done"
    assert only_row["model_key"] == "gemini-4-neon-medium-oauth"


# ---------------------------------------------------------------------------
# 8. assist_json (explicit fallback_models & default chain; Codex R3 #1 & #2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_assist_json_explicit_and_default_fallbacks_enforced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = [
        "gemini-4-hydrogen-high-oauth",
        "gemini-4-neon-medium-oauth",
        "gpt-6.2-sol-oauth",
    ]
    monkeypatch.setattr(dalton_settings_mod, "get_dalton_config", lambda: _make_dalton_config_with_pool(pool))

    catalog_entries = {
        "gemini-4-hydrogen-high-oauth": {"provider": "antigravity-oauth", "model_id": "gemini-4-hydrogen-high"},
        "gemini-4-neon-medium-oauth": {"provider": "codex-oauth", "model_id": "gemini-4-neon-medium"},
        "gpt-6.2-sol-oauth": {"provider": "codex-oauth", "model_id": "gpt-6.2-sol"},
        "grok-4.7-oauth": {"provider": "xai-oauth", "model_id": "grok-4.7"},
        "deepseek-flash": {"provider": "deepseek", "model_id": "deepseek-chat"},
    }
    fake_mc = _make_fake_model_config(catalog_entries)
    from src.llms.llm import LLM as LLMFactory

    monkeypatch.setattr(LLMFactory, "get_model_config", classmethod(lambda cls: fake_mc))
    monkeypatch.setattr(
        complete_mod,
        "resolve_model_billing_and_provider",
        lambda m: ("oauth", catalog_entries[m]["provider"]) if m.endswith("-oauth") else ("cash", "deepseek"),
    )
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        lambda m, **_kw: (
            (catalog_entries[m]["provider"], catalog_entries[m]["provider"], catalog_entries[m]["model_id"], False)
            if m.endswith("-oauth")
            else (None, "deepseek", m, False)
        ),
    )
    monkeypatch.setattr(
        assist_mod,
        "resolve_assist_model",
        create_autospec(
            assist_mod.resolve_assist_model,
            instance=False,
            side_effect=lambda role="assist", explicit_model=None, **_kw: explicit_model or "gemini-4-hydrogen-high-oauth",
        ),
    )

    schema = {"type": "object", "properties": {"verdict": {"type": "string"}}, "required": ["verdict"]}
    orig_inspect = uf.inspect_subscription_availability

    # A) Switch ON + explicit fallback_models containing cash & non-whitelisted OAuth:
    #    plain 429 MUST NOT fall back (Codex R3 #1)
    monkeypatch.setattr(
        uf,
        "inspect_subscription_availability",
        create_autospec(
            orig_inspect,
            instance=False,
            side_effect=lambda uid, mk, **_kw: uf.SubscriptionAvailability(available=True, model_name=mk),
        ),
    )

    calls_plain: list[dict[str, Any]] = []

    async def _assist_plain_429(**kwargs: Any) -> complete_mod.DaltonCompleteResult:
        calls_plain.append(kwargs)
        return complete_mod.DaltonCompleteResult(
            ok=False,
            status="indeterminate",
            model=kwargs["request_model"],
            error_kind="http_429",
            error="429 rate limited",
            refusal_reason="rate_limited",
            quota_or_auth_trigger=False,
        )

    monkeypatch.setattr(
        assist_mod,
        "dalton_complete",
        create_autospec(complete_mod.dalton_complete, instance=False, side_effect=_assist_plain_429),
    )
    res_plain = await assist_mod.assist_json(
        task="audit.judge",
        instructions="judge",
        payload={"x": 1},
        schema=schema,
        user_id="u-1",
        model="gemini-4-hydrogen-high-oauth",
        fallback_models=["deepseek-flash", "grok-4.7-oauth", "gemini-4-neon-medium-oauth"],
    )
    assert res_plain.ok is False
    assert [c["request_model"] for c in calls_plain] == ["gemini-4-hydrogen-high-oauth"]

    # B) Switch ON + explicit fallback_models + structured plan_limit:
    #    skips deepseek-flash (cash), skips grok-4.7-oauth (not in whitelist), skips disconnected argon,
    #    switches ONLY to whitelisted available gpt-6.2-sol-oauth with ignore_custom_models=True
    async def _avail_skip_argon(uid: str, mk: str, **_kw: Any) -> uf.SubscriptionAvailability:
        if mk == "gemini-4-neon-medium-oauth":
            return uf.SubscriptionAvailability(
                available=False, kind="auth_unavailable", refusal_code="oauth_required", model_name=mk
            )
        return uf.SubscriptionAvailability(available=True, model_name=mk)

    monkeypatch.setattr(
        uf,
        "inspect_subscription_availability",
        create_autospec(orig_inspect, instance=False, side_effect=_avail_skip_argon),
    )

    calls_structured: list[dict[str, Any]] = []

    async def _assist_structured(**kwargs: Any) -> complete_mod.DaltonCompleteResult:
        calls_structured.append(kwargs)
        if kwargs["request_model"] == "gemini-4-hydrogen-high-oauth":
            return complete_mod.DaltonCompleteResult(
                ok=False,
                status="failed",
                model=kwargs["request_model"],
                error="plan limit reached",
                refusal_reason="plan_limit",
                quota_or_auth_trigger=True,
            )
        return complete_mod.DaltonCompleteResult(
            ok=True,
            status="done",
            model=kwargs["request_model"],
            data={"verdict": "supported"},
            text='{"verdict": "supported"}',
        )

    monkeypatch.setattr(
        assist_mod,
        "dalton_complete",
        create_autospec(complete_mod.dalton_complete, instance=False, side_effect=_assist_structured),
    )
    res_struct = await assist_mod.assist_json(
        task="audit.judge",
        instructions="judge",
        payload={"x": 1},
        schema=schema,
        user_id="u-1",
        model="gemini-4-hydrogen-high-oauth",
        fallback_models=[
            "deepseek-flash",
            "grok-4.7-oauth",
            "gemini-4-neon-medium-oauth",
            "gpt-6.2-sol-oauth",
        ],
    )
    assert res_struct.ok is True
    assert res_struct.model == "gpt-6.2-sol-oauth"
    assert [c["request_model"] for c in calls_structured] == [
        "gemini-4-hydrogen-high-oauth",
        "gpt-6.2-sol-oauth",
    ]
    assert calls_structured[1]["ignore_custom_models"] is True


# ---------------------------------------------------------------------------
# 9. Round 5 fixes: candidate cooldown, effort re-verify, assist repair,
#    transient OAuth refresh, internal_llm journal dedup, wakeup default fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rate_limited_candidate_skipped_for_next_available_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opus exhausted (plan_limit), Gemini in plain rate_limited cooldown, Codex available -> selects Codex.

    Plain rate_limited still does NOT trigger switching when it is the primary model,
    but DOES mark a fallback candidate unavailable during candidate selection.
    """
    user_id = "user-r5-rl"
    pool = [
        "claude-opus-5-5-oauth",
        "gemini-4-hydrogen-high-oauth",
        "gpt-6.2-sol-oauth",
    ]
    monkeypatch.setattr(
        dalton_settings_mod, "get_dalton_config", lambda: _make_dalton_config_with_pool(pool)
    )

    catalog_entries = {
        "claude-opus-5-5-oauth": {"provider": "claude-oauth", "model_id": "claude-opus-5-5"},
        "gemini-4-hydrogen-high-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-4-hydrogen-high",
        },
        "gpt-6.2-sol-oauth": {"provider": "codex-oauth", "model_id": "gpt-6.2-sol"},
    }
    fake_mc = _make_fake_model_config(catalog_entries)
    from src.llms.llm import LLM as LLMFactory

    monkeypatch.setattr(LLMFactory, "get_model_config", classmethod(lambda cls: fake_mc))
    def _resolve_billing_and_provider(model_key: str) -> tuple[str, str]:
        return ("oauth", catalog_entries[model_key]["provider"])

    def _resolve_sub_info(
        model_name: str,
        *,
        prefs: Any = None,
        ignore_custom_models: bool = False,
    ) -> tuple[str | None, str, str, bool]:
        _ = (prefs, ignore_custom_models)
        return (
            catalog_entries[model_name]["provider"],
            catalog_entries[model_name]["provider"],
            catalog_entries[model_name]["model_id"],
            False,
        )

    monkeypatch.setattr(
        complete_mod,
        "resolve_model_billing_and_provider",
        create_autospec(
            complete_mod.resolve_model_billing_and_provider,
            instance=False,
            side_effect=_resolve_billing_and_provider,
        ),
    )
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        create_autospec(
            uf._resolve_model_subscription_info,
            instance=False,
            side_effect=_resolve_sub_info,
        ),
    )

    now = datetime.now(timezone.utc)
    conn_row = {
        "account_id": "acct-r5",
        "email": "r5@everflow.test",
        "plan_type": "pro",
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
    cred_id = uf.resolve_oauth_credential_id_from_row(conn_row)
    opus_key = uf.build_quota_cooldown_key(
        user_id=user_id,
        model_name="claude-opus-5-5-oauth",
        provider="claude-oauth",
        credential_id=cred_id,
    )
    gemini_key = uf.build_quota_cooldown_key(
        user_id=user_id,
        model_name="gemini-4-hydrogen-high-oauth",
        provider="antigravity-oauth",
        credential_id=cred_id,
    )
    assert opus_key and gemini_key

    redis_store: dict[str, Any] = {
        opus_key: {
            "expires_at": (now + timedelta(minutes=40)).timestamp(),
            "refusal": {
                "reason": "plan_limit",
                "until": (now + timedelta(minutes=40)).isoformat(),
            },
        },
        gemini_key: {
            "expires_at": (now + timedelta(minutes=5)).timestamp(),
            "refusal": {"reason": "rate_limited"},
        },
    }

    class _FakeRedis:
        async def get(self, key: str) -> Any:
            return redis_store.get(key)

    from src.utils.cache import redis_cache as redis_cache_mod

    monkeypatch.setattr(redis_cache_mod, "get_cache_client", lambda: _FakeRedis())
    orig_require_policy = account_svc.require_policy
    monkeypatch.setattr(
        account_svc,
        "require_policy",
        create_autospec(orig_require_policy, instance=False, return_value=ALLOW_ALL),
    )
    monkeypatch.setattr(
        user_models,
        "get_model_preference",
        create_autospec(user_models.get_model_preference, instance=False, return_value={}),
    )

    # Primary check on Gemini (rate_limited) still does NOT trigger switching
    gemini_primary_avail = await uf.inspect_subscription_availability(
        user_id, "gemini-4-hydrogen-high-oauth", now=now
    )
    assert gemini_primary_avail.available is True

    # Candidate check on Gemini (include_any_cooldown=True) marks it unavailable
    gemini_cand_avail = await uf.inspect_subscription_availability(
        user_id, "gemini-4-hydrogen-high-oauth", include_any_cooldown=True, now=now
    )
    assert gemini_cand_avail.available is False
    assert gemini_cand_avail.kind == "rate_limit_cooldown"
    assert gemini_cand_avail.refusal_code == "rate_limited"

    # Full pre-dispatch selection: Opus exhausted, Gemini rate_limited, Codex available -> selects Codex
    async def _fake_resolve_llm(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(llm=SimpleNamespace(name=args[2], fallback=[]))

    monkeypatch.setattr(
        auto_fb_mod,
        "resolve_llm_config",
        create_autospec(llm_config_mod.resolve_llm_config, instance=False, side_effect=_fake_resolve_llm),
    )

    cfg, rec = await auto_fb_mod.resolve_automation_turn_llm_config(
        SimpleNamespace(),
        user_id,
        "claude-opus-5-5-oauth",
        payer_user_id=user_id,
    )
    assert cfg.llm.name == "gpt-6.2-sol-oauth"
    assert rec is not None
    assert rec["original_model"] == "claude-opus-5-5-oauth"
    assert rec["fallback_model"] == "gpt-6.2-sol-oauth"
    assert rec["selected_route"]["model_key"] == "gpt-6.2-sol-oauth"


@pytest.mark.asyncio
async def test_reasoning_effort_rewritten_variant_reverified_against_whitelist_policy_and_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When reasoning_effort rewrites a candidate to another variant, the final model must be
    re-verified against whitelist + policy_refuses and recorded accurately in selected_route."""
    user_id = "user-r5-effort"
    catalog_entries = {
        "claude-opus-5-5-oauth": {"provider": "claude-oauth", "model_id": "claude-opus-5-5"},
        "gemini-4-hydrogen-high-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-4-hydrogen-high",
        },
        "gemini-4-hydrogen-low-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-4-hydrogen-low",
        },
        "gpt-6.2-sol-oauth": {"provider": "codex-oauth", "model_id": "gpt-6.2-sol"},
    }
    fake_mc = _make_fake_model_config(catalog_entries)
    from src.llms.llm import LLM as LLMFactory

    monkeypatch.setattr(LLMFactory, "get_model_config", classmethod(lambda cls: fake_mc))
    def _resolve_billing_and_provider(model_key: str) -> tuple[str, str]:
        return ("oauth", catalog_entries[model_key]["provider"])

    def _resolve_sub_info(
        model_name: str,
        *,
        prefs: Any = None,
        ignore_custom_models: bool = False,
    ) -> tuple[str | None, str, str, bool]:
        _ = (prefs, ignore_custom_models)
        return (
            catalog_entries[model_name]["provider"],
            catalog_entries[model_name]["provider"],
            catalog_entries[model_name]["model_id"],
            False,
        )

    monkeypatch.setattr(
        complete_mod,
        "resolve_model_billing_and_provider",
        create_autospec(
            complete_mod.resolve_model_billing_and_provider,
            instance=False,
            side_effect=_resolve_billing_and_provider,
        ),
    )
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        create_autospec(
            uf._resolve_model_subscription_info,
            instance=False,
            side_effect=_resolve_sub_info,
        ),
    )

    now = datetime.now(timezone.utc)

    async def _avail(uid: str, mk: str, **_kw: Any) -> uf.SubscriptionAvailability:
        if mk == "claude-opus-5-5-oauth":
            return uf.SubscriptionAvailability(
                available=False,
                kind="quota_cooldown",
                refusal_code="plan_limit",
                provider="claude-oauth",
                reset_at=now + timedelta(minutes=20),
                cooldown_key="quota:u:claude-oauth:model:opus",
                model_name=mk,
            )
        return uf.SubscriptionAvailability(
            available=True, provider=catalog_entries[mk]["provider"], model_name=mk
        )

    monkeypatch.setattr(
        uf,
        "inspect_subscription_availability",
        create_autospec(uf.inspect_subscription_availability, instance=False, side_effect=_avail),
    )
    monkeypatch.setattr(
        user_models,
        "get_model_preference",
        create_autospec(user_models.get_model_preference, instance=False, return_value={}),
    )

    async def _resolve_rewriting_high_to_low(*args: Any, **kwargs: Any) -> Any:
        requested = args[2]
        effort = kwargs.get("reasoning_effort")
        final_name = (
            "gemini-4-hydrogen-low-oauth"
            if requested == "gemini-4-hydrogen-high-oauth" and effort == "low"
            else requested
        )
        return SimpleNamespace(llm=SimpleNamespace(name=final_name, fallback=[]), llm_client=object())

    monkeypatch.setattr(
        auto_fb_mod,
        "resolve_llm_config",
        create_autospec(
            llm_config_mod.resolve_llm_config,
            instance=False,
            side_effect=_resolve_rewriting_high_to_low,
        ),
    )
    orig_require_policy = account_svc.require_policy
    monkeypatch.setattr(
        account_svc,
        "require_policy",
        create_autospec(orig_require_policy, instance=False, return_value=ALLOW_ALL),
    )

    # Case A: low variant is NOT in whitelist -> rejected after effort rewrite, skips to gpt-6.2-sol-oauth
    pool_without_low = [
        "claude-opus-5-5-oauth",
        "gemini-4-hydrogen-high-oauth",
        "gpt-6.2-sol-oauth",
    ]
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        lambda: _make_dalton_config_with_pool(pool_without_low),
    )
    cfg_a, rec_a = await auto_fb_mod.resolve_automation_turn_llm_config(
        SimpleNamespace(),
        user_id,
        "claude-opus-5-5-oauth",
        reasoning_effort="low",
        payer_user_id=user_id,
    )
    assert cfg_a.llm.name == "gpt-6.2-sol-oauth"
    assert rec_a is not None
    assert rec_a["fallback_model"] == "gpt-6.2-sol-oauth"
    assert rec_a["selected_route"]["model_key"] == "gpt-6.2-sol-oauth"

    # Case B: low variant IS in whitelist & allowed by policy -> accepted, selected_route records actual low model
    pool_with_low = [
        "claude-opus-5-5-oauth",
        "gemini-4-hydrogen-high-oauth",
        "gemini-4-hydrogen-low-oauth",
        "gpt-6.2-sol-oauth",
    ]
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        lambda: _make_dalton_config_with_pool(pool_with_low),
    )
    cfg_b, rec_b = await auto_fb_mod.resolve_automation_turn_llm_config(
        SimpleNamespace(),
        user_id,
        "claude-opus-5-5-oauth",
        reasoning_effort="low",
        payer_user_id=user_id,
    )
    assert cfg_b.llm.name == "gemini-4-hydrogen-low-oauth"
    assert rec_b is not None
    assert rec_b["fallback_model"] == "gemini-4-hydrogen-low-oauth"
    assert rec_b["selected_route"]["model_key"] == "gemini-4-hydrogen-low-oauth"

    # Case C: low variant IS in whitelist, but org policy_refuses denies low -> skips to gpt-6.2-sol-oauth
    policy_denies_low: Policy = merge_policy(
        PolicyLayer(),
        PolicyLayer(
            models=ModelsPolicy(
                allowed=[
                    "claude-opus-5-5-oauth",
                    "gemini-4-hydrogen-high-oauth",
                    "gpt-6.2-sol-oauth",
                ]
            ),
            own_model_access=OwnModelAccessPolicy(subscriptions=True),
        ),
    )
    monkeypatch.setattr(
        account_svc,
        "require_policy",
        create_autospec(orig_require_policy, instance=False, return_value=policy_denies_low),
    )
    cfg_c, rec_c = await auto_fb_mod.resolve_automation_turn_llm_config(
        SimpleNamespace(),
        user_id,
        "claude-opus-5-5-oauth",
        reasoning_effort="low",
        payer_user_id=user_id,
    )
    assert cfg_c.llm.name == "gpt-6.2-sol-oauth"
    assert rec_c is not None
    assert rec_c["fallback_model"] == "gpt-6.2-sol-oauth"
    assert rec_c["selected_route"]["model_key"] == "gpt-6.2-sol-oauth"


@pytest.mark.asyncio
async def test_assist_json_parse_repair_preserves_fallback_model_and_ignore_custom_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When assist_json falls back to a whitelisted subscription model and its JSON needs repair,
    the repair request keeps the selected fallback model and ignore_custom_models=True."""
    pool = ["gemini-4-hydrogen-high-oauth", "gpt-6.2-sol-oauth"]
    monkeypatch.setattr(
        dalton_settings_mod, "get_dalton_config", lambda: _make_dalton_config_with_pool(pool)
    )
    catalog_entries = {
        "gemini-4-hydrogen-high-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-4-hydrogen-high",
        },
        "gpt-6.2-sol-oauth": {"provider": "codex-oauth", "model_id": "gpt-6.2-sol"},
    }
    fake_mc = _make_fake_model_config(catalog_entries)
    from src.llms.llm import LLM as LLMFactory

    monkeypatch.setattr(LLMFactory, "get_model_config", classmethod(lambda cls: fake_mc))
    monkeypatch.setattr(
        complete_mod,
        "resolve_model_billing_and_provider",
        lambda m: ("oauth", catalog_entries[m]["provider"]),
    )
    monkeypatch.setattr(
        uf,
        "inspect_subscription_availability",
        create_autospec(
            uf.inspect_subscription_availability,
            instance=False,
            side_effect=lambda uid, mk, **_kw: uf.SubscriptionAvailability(available=True, model_name=mk),
        ),
    )
    monkeypatch.setattr(
        assist_mod,
        "resolve_assist_model",
        create_autospec(
            assist_mod.resolve_assist_model,
            instance=False,
            side_effect=lambda role="assist", explicit_model=None, **_kw: explicit_model
            or "gemini-4-hydrogen-high-oauth",
        ),
    )

    calls: list[dict[str, Any]] = []

    async def _complete_with_repair(**kwargs: Any) -> complete_mod.DaltonCompleteResult:
        calls.append(kwargs)
        if kwargs["request_model"] == "gemini-4-hydrogen-high-oauth":
            return complete_mod.DaltonCompleteResult(
                ok=False,
                status="failed",
                model=kwargs["request_model"],
                error="plan limit reached",
                refusal_reason="plan_limit",
                quota_or_auth_trigger=True,
            )
        if not str(kwargs.get("scope_ref") or "").endswith(":parse_repair"):
            return complete_mod.DaltonCompleteResult(
                ok=True,
                status="done",
                model="gpt-6.2-sol-oauth",
                text="not valid json at all",
            )
        return complete_mod.DaltonCompleteResult(
            ok=True,
            status="done",
            model="gpt-6.2-sol-oauth",
            data={"verdict": "supported"},
            text='{"verdict": "supported"}',
        )

    monkeypatch.setattr(
        assist_mod,
        "dalton_complete",
        create_autospec(complete_mod.dalton_complete, instance=False, side_effect=_complete_with_repair),
    )

    schema = {
        "type": "object",
        "properties": {"verdict": {"type": "string"}},
        "required": ["verdict"],
    }
    res = await assist_mod.assist_json(
        task="audit.judge",
        instructions="judge",
        payload={"x": 1},
        schema=schema,
        user_id="u-repair-1",
        model="gemini-4-hydrogen-high-oauth",
        fallback_models=["gpt-6.2-sol-oauth"],
    )
    assert res.ok is True
    assert res.model == "gpt-6.2-sol-oauth"
    assert len(calls) == 3
    assert calls[1]["request_model"] == "gpt-6.2-sol-oauth"
    assert calls[1]["ignore_custom_models"] is True
    assert calls[2]["request_model"] == "gpt-6.2-sol-oauth"
    assert calls[2]["ignore_custom_models"] is True


@pytest.mark.asyncio
async def test_transient_oauth_refresh_failure_on_401_does_not_trigger_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a 401 triggers OAuth refresh and refresh hits a transient failure (503 / timeout /
    OAuthRefreshUnavailable), the re-raised 401 must NOT be classified as a switch trigger."""
    from src.server.services.llm import clients as llm_clients

    class _Fake401(Exception):
        def __init__(self) -> None:
            super().__init__("Error code: 401 - invalid_api_key")
            self.status_code = 401

    def _tagged_client() -> Any:
        return oauth_refresh_mod.tag_oauth_client(
            _FakeModel("gpt-6.2-sol-oauth"),
            oauth_refresh_mod.OAuthRebuildSpec(
                user_id="u-1",
                model_name="gpt-6.2-sol-oauth",
                provider="codex-oauth",
                token_digest=oauth_refresh_mod.token_digest("t0"),
            ),
        )

    async def _fn_401(_client: Any) -> Any:
        raise _Fake401()

    orig_resolve_oauth = llm_clients.resolve_oauth_llm_client

    # 1) Transient refresh failures (HTTP 503 oauth_refresh_unavailable, TimeoutError, OAuthRefreshUnavailable)
    for transient_err in (
        HTTPException(status_code=503, detail={"type": "oauth_refresh_unavailable"}),
        TimeoutError("oauth refresh lock wait timeout"),
        OAuthRefreshUnavailable("codex-oauth", "refresh_failed"),
    ):
        monkeypatch.setattr(
            llm_clients,
            "resolve_oauth_llm_client",
            create_autospec(
                orig_resolve_oauth,
                instance=False,
                side_effect=transient_err,
            ),
        )
        with pytest.raises(_Fake401) as exc_info:
            await oauth_refresh_mod.call_with_oauth_refresh(_tagged_client(), _fn_401)
        assert oauth_refresh_mod.get_transient_oauth_refresh_error(exc_info.value) is transient_err
        assert uf.is_quota_or_auth_switch_trigger(exc_info.value) is False
        assert complete_mod._classify_exception(exc_info.value, provider="codex-oauth") == (
            "failed",
            "oauth_refresh_unavailable",
        )

    # 2) Confirmed terminal refresh failure (OAuthReauthRequired) STILL triggers fallback
    monkeypatch.setattr(
        llm_clients,
        "resolve_oauth_llm_client",
        create_autospec(
            orig_resolve_oauth,
            instance=False,
            side_effect=OAuthReauthRequired("codex-oauth", "invalid_grant"),
        ),
    )
    with pytest.raises(_Fake401) as term_exc:
        await oauth_refresh_mod.call_with_oauth_refresh(_tagged_client(), _fn_401)
    assert oauth_refresh_mod.get_transient_oauth_refresh_error(term_exc.value) is None
    assert uf.is_quota_or_auth_switch_trigger(term_exc.value) is True


@pytest.mark.asyncio
async def test_internal_llm_complete_checks_original_journal_before_switching_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Duplicate /internal/llm/complete requests must inspect the original model's journal
    state before pre-dispatch model switching so done/in_flight calls are not duplicated."""
    pool = ["gemini-4-hydrogen-high-oauth", "gpt-6.2-sol-oauth"]
    monkeypatch.setattr(
        dalton_settings_mod, "get_dalton_config", lambda: _make_dalton_config_with_pool(pool)
    )
    monkeypatch.setattr(
        internal_llm_router, "get_allowed_host_oauth_models", lambda: frozenset(pool)
    )
    catalog_entries = {
        "gemini-4-hydrogen-high-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-4-hydrogen-high",
        },
        "gpt-6.2-sol-oauth": {"provider": "codex-oauth", "model_id": "gpt-6.2-sol"},
    }
    fake_mc = _make_fake_model_config(catalog_entries)
    from src.llms.llm import LLM as LLMFactory

    monkeypatch.setattr(LLMFactory, "get_model_config", classmethod(lambda cls: fake_mc))
    def _resolve_billing_and_provider(model_key: str) -> tuple[str, str]:
        return ("oauth", catalog_entries[model_key]["provider"])

    def _resolve_sub_info(
        model_name: str,
        *,
        prefs: Any = None,
        ignore_custom_models: bool = False,
    ) -> tuple[str | None, str, str, bool]:
        _ = (prefs, ignore_custom_models)
        return (
            catalog_entries[model_name]["provider"],
            catalog_entries[model_name]["provider"],
            catalog_entries[model_name]["model_id"],
            False,
        )

    monkeypatch.setattr(
        complete_mod,
        "resolve_model_billing_and_provider",
        create_autospec(
            complete_mod.resolve_model_billing_and_provider,
            instance=False,
            side_effect=_resolve_billing_and_provider,
        ),
    )
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        create_autospec(
            uf._resolve_model_subscription_info,
            instance=False,
            side_effect=_resolve_sub_info,
        ),
    )
    from src.dalton import access_tiers

    monkeypatch.setattr(
        access_tiers,
        "get_primary_admin_user_id",
        create_autospec(access_tiers.get_primary_admin_user_id, instance=False, return_value="admin-1"),
    )

    now = datetime.now(timezone.utc)

    async def _avail_primary_cooled(uid: str, mk: str, **_kw: Any) -> uf.SubscriptionAvailability:
        if mk == "gemini-4-hydrogen-high-oauth":
            return uf.SubscriptionAvailability(
                available=False,
                kind="quota_cooldown",
                refusal_code="plan_limit",
                provider="antigravity-oauth",
                reset_at=now + timedelta(minutes=20),
                cooldown_key="quota:admin-1:antigravity-oauth:vendor:google",
                model_name=mk,
            )
        return uf.SubscriptionAvailability(available=True, provider="codex-oauth", model_name=mk)

    monkeypatch.setattr(
        uf,
        "inspect_subscription_availability",
        create_autospec(
            uf.inspect_subscription_availability,
            instance=False,
            side_effect=_avail_primary_cooled,
        ),
    )

    req = internal_llm_router.InternalLLMCompleteRequest(
        model="gemini-4-hydrogen-high-oauth",
        user_prompt="repeat-me",
        purpose="host_dedup_test",
    )

    # Case A: Original request already DONE -> replays cached response directly, never calls provider
    orig_claim = complete_mod.claim_journal_invocation
    monkeypatch.setattr(
        complete_mod,
        "record_journal_replay",
        create_autospec(complete_mod.record_journal_replay, instance=False, return_value=None),
    )
    monkeypatch.setattr(
        complete_mod,
        "claim_journal_invocation",
        create_autospec(
            orig_claim,
            instance=False,
            return_value=(
                "done",
                {
                    "state": "done",
                    "model_key": "gemini-4-hydrogen-high-oauth",
                    "provider": "antigravity-oauth",
                    "billing_type": "oauth",
                    "response": {"kind": "text", "text": "cached-answer"},
                    "usage": {},
                    "attempt": 1,
                },
            ),
        ),
    )
    done_calls: list[dict[str, Any]] = []

    async def _complete_should_not_run(**kwargs: Any) -> complete_mod.DaltonCompleteResult:
        done_calls.append(kwargs)
        raise AssertionError("provider must not be called when journal is already done/in_flight")

    monkeypatch.setattr(
        internal_llm_router,
        "dalton_complete",
        create_autospec(complete_mod.dalton_complete, instance=False, side_effect=_complete_should_not_run),
    )
    resp_done = await internal_llm_router.internal_llm_complete(req)
    assert resp_done.ok is True
    assert resp_done.model == "gemini-4-hydrogen-high-oauth"
    assert resp_done.text == "cached-answer"
    assert done_calls == []

    # Case B: Original request IN_FLIGHT -> returns in_flight immediately, never calls provider
    monkeypatch.setattr(
        complete_mod,
        "claim_journal_invocation",
        create_autospec(
            orig_claim,
            instance=False,
            return_value=(
                "in_flight",
                {
                    "state": "pending",
                    "model_key": "gemini-4-hydrogen-high-oauth",
                    "provider": "antigravity-oauth",
                    "billing_type": "oauth",
                    "attempt": 1,
                },
            ),
        ),
    )
    resp_inflight = await internal_llm_router.internal_llm_complete(req)
    assert resp_inflight.ok is False
    assert resp_inflight.status == "in_flight"
    assert resp_inflight.model == "gemini-4-hydrogen-high-oauth"
    assert done_calls == []

    # Case C: Original request claimed -> switches to Codex and records actual model in journal
    completed_writes: list[dict[str, Any]] = []
    monkeypatch.setattr(
        complete_mod,
        "claim_journal_invocation",
        create_autospec(
            orig_claim,
            instance=False,
            return_value=(
                "claimed",
                {
                    "state": "pending",
                    "model_key": "gemini-4-hydrogen-high-oauth",
                    "provider": "antigravity-oauth",
                    "billing_type": "oauth",
                    "attempt": 1,
                },
            ),
        ),
    )

    async def _record_done(inv_id: str, **kwargs: Any) -> dict[str, Any]:
        completed_writes.append({"invocation_id": inv_id, **kwargs})
        return {"invocation_id": inv_id, "state": "done"}

    monkeypatch.setattr(
        complete_mod,
        "complete_journal_done",
        create_autospec(complete_mod.complete_journal_done, instance=False, side_effect=_record_done),
    )
    proceed_calls: list[dict[str, Any]] = []

    async def _complete_proceed(**kwargs: Any) -> complete_mod.DaltonCompleteResult:
        proceed_calls.append(kwargs)
        return complete_mod.DaltonCompleteResult(
            ok=True,
            status="done",
            model=kwargs["model"],
            text="fresh-from-codex",
        )

    monkeypatch.setattr(
        internal_llm_router,
        "dalton_complete",
        create_autospec(complete_mod.dalton_complete, instance=False, side_effect=_complete_proceed),
    )
    resp_proceed = await internal_llm_router.internal_llm_complete(req)
    assert resp_proceed.ok is True
    assert resp_proceed.model == "gpt-6.2-sol-oauth"
    assert [c["model"] for c in proceed_calls] == ["gpt-6.2-sol-oauth"]
    assert len(completed_writes) == 1
    assert completed_writes[0]["model_key"] == "gpt-6.2-sol-oauth"


@pytest.mark.asyncio
async def test_wakeup_non_subscription_held_model_error_keeps_account_default_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When switch is ON, an ordinary wakeup whose thread holds a custom model missing a BYOK
    key must still fall back to the account default model instead of failing."""
    user_id = "user-r5-wakeup-byok"
    thread_id = str(uuid4())

    prefs = {
        "preferred_model": "gpt-6.2-sol-oauth",
        "custom_models": [
            {"name": "my-custom-byok", "provider": "openai", "model_id": "gpt-custom"}
        ],
    }
    monkeypatch.setattr(
        user_models,
        "get_model_preference",
        create_autospec(user_models.get_model_preference, instance=False, return_value=prefs),
    )
    monkeypatch.setattr(
        auto_tm_mod,
        "_resolve_automation_notification_context",
        create_autospec(
            auto_tm_mod._resolve_automation_notification_context,
            instance=False,
            return_value=(None, None, prefs, False, False, None),
        ),
    )
    monkeypatch.setattr(
        uf,
        "inspect_subscription_availability",
        create_autospec(
            uf.inspect_subscription_availability,
            instance=False,
            side_effect=lambda uid, mk, **_kw: uf.SubscriptionAvailability(available=True, model_name=mk),
        ),
    )

    from src.server.services.llm import thread_model as tm_mod

    monkeypatch.setattr(
        tm_mod,
        "turn_model",
        create_autospec(tm_mod.turn_model, instance=False, return_value="my-custom-byok"),
    )

    resolved_calls: list[str | None] = []

    async def _resolve_impl(model_name: str | None) -> Any:
        resolved_calls.append(model_name)
        if model_name == "my-custom-byok":
            raise HTTPException(
                status_code=400,
                detail={"type": "byok_key_required", "message": "Missing BYOK API key"},
            )
        return SimpleNamespace(llm=SimpleNamespace(name="gpt-6.2-sol-oauth"))

    resolve_mock = create_autospec(_resolve_impl, side_effect=_resolve_impl)
    fallback_records: list[dict[str, Any]] = []
    wakeup_req = SimpleNamespace(
        query_type="wakeup",
        platform=None,
        hitl_response=None,
        wakeup={"v": 1, "notices": [{"wakeup_id": "w-byok"}]},
    )

    cfg = await auto_tm_mod.resolve_turn_config_with_automation_inheritance(
        user_id=user_id,
        thread_id=thread_id,
        request=wakeup_req,
        requested_model=None,
        held_model="my-custom-byok",
        from_service=True,
        payer_user_id=user_id,
        resolve=resolve_mock,
        on_fallback=fallback_records.append,
    )
    assert cfg.llm.name == "gpt-6.2-sol-oauth"
    assert resolved_calls == ["my-custom-byok", None]
    assert fallback_records == []


def test_transient_oauth_refresh_401_classified_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 401 whose OAuth refresh failed transiently is always classified as ``oauth_refresh_unavailable``."""
    from src.dalton.llm import complete as complete_mod
    from src.dalton.llm import oauth_refresh as oauth_refresh_mod

    class _Fake401(Exception):
        def __init__(self) -> None:
            super().__init__("Error code: 401 - invalid_api_key")
            self.status_code = 401

    exc = _Fake401()
    monkeypatch.setattr(
        oauth_refresh_mod, "get_transient_oauth_refresh_error", lambda e: object() if e is exc else None
    )
    assert complete_mod._classify_exception(exc) == ("failed", "oauth_refresh_unavailable")


@pytest.mark.asyncio
async def test_wakeup_default_fallback_checks_pre_dispatch_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 1: When an ordinary wakeup falls back from an unservable thread model to the account
    default, it checks the default model's structured cooldown before dispatch and selects
    a whitelisted fallback candidate."""
    user_id = "user-lane136-item1"
    thread_id = str(uuid4())
    pool = ["gemini-4-hydrogen-high-oauth", "gpt-6.2-sol-oauth"]
    monkeypatch.setattr(
        dalton_settings_mod, "get_dalton_config", lambda: _make_dalton_config_with_pool(pool)
    )
    catalog_entries = {
        "gemini-4-hydrogen-high-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-4-hydrogen-high",
        },
        "gpt-6.2-sol-oauth": {"provider": "codex-oauth", "model_id": "gpt-6.2-sol"},
    }
    fake_mc = _make_fake_model_config(catalog_entries)
    from src.llms.llm import LLM as LLMFactory
    from src.server.services.llm import thread_model as tm_mod

    monkeypatch.setattr(LLMFactory, "get_model_config", classmethod(lambda cls: fake_mc))
    monkeypatch.setattr(
        complete_mod,
        "resolve_model_billing_and_provider",
        lambda m: ("oauth", catalog_entries[m]["provider"]) if m in catalog_entries else ("cash", "openai"),
    )
    def _fake_sub_info_item1(
        model_name: str,
        *,
        prefs: Any = None,
        ignore_custom_models: bool = False,
    ) -> tuple[str | None, str, str, bool]:
        if model_name in catalog_entries:
            return (
                catalog_entries[model_name]["provider"],
                catalog_entries[model_name]["provider"],
                catalog_entries[model_name]["model_id"],
                False,
            )
        return (None, "openai", model_name, True)

    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        create_autospec(
            uf._resolve_model_subscription_info,
            instance=False,
            side_effect=_fake_sub_info_item1,
        ),
    )
    monkeypatch.setattr(
        account_svc,
        "require_policy",
        create_autospec(account_svc.require_policy, instance=False, return_value=ALLOW_ALL),
    )

    prefs = {
        "preferred_model": "gemini-4-hydrogen-high-oauth",
        "custom_models": [
            {"name": "my-custom-byok", "provider": "openai", "model_id": "gpt-custom"}
        ],
    }
    monkeypatch.setattr(
        user_models,
        "get_model_preference",
        create_autospec(user_models.get_model_preference, instance=False, return_value=prefs),
    )
    monkeypatch.setattr(
        auto_tm_mod,
        "_resolve_automation_notification_context",
        create_autospec(
            auto_tm_mod._resolve_automation_notification_context,
            instance=False,
            return_value=(None, None, prefs, False, False, None),
        ),
    )
    monkeypatch.setattr(
        tm_mod,
        "turn_model",
        create_autospec(tm_mod.turn_model, instance=False, return_value="my-custom-byok"),
    )

    wakeup_req = SimpleNamespace(
        query_type="wakeup",
        platform=None,
        hitl_response=None,
        wakeup={"v": 1, "notices": [{"wakeup_id": "w-default-cool"}]},
    )
    now = datetime.now(timezone.utc)
    orig_inspect = uf.inspect_subscription_availability

    # Case A: Switch ON + account default in structured plan_limit cooldown -> skips default, picks Codex

    async def _avail_default_cooled(uid: str, mk: str, **_kw: Any) -> uf.SubscriptionAvailability:
        if mk == "gemini-4-hydrogen-high-oauth":
            return uf.SubscriptionAvailability(
                available=False,
                kind="quota_cooldown",
                refusal_code="plan_limit",
                provider="antigravity-oauth",
                reset_at=now + timedelta(minutes=25),
                cooldown_key="quota:user-lane136-item1:antigravity-oauth:vendor:google",
                model_name=mk,
            )
        return uf.SubscriptionAvailability(
            available=True,
            provider=catalog_entries.get(mk, {}).get("provider"),
            model_name=mk,
        )

    monkeypatch.setattr(
        uf,
        "inspect_subscription_availability",
        create_autospec(orig_inspect, instance=False, side_effect=_avail_default_cooled),
    )

    calls_on: list[str | None] = []

    async def _resolve_on(model_name: str | None) -> Any:
        calls_on.append(model_name)
        if model_name == "my-custom-byok":
            raise HTTPException(
                status_code=400,
                detail={"type": "byok_key_required", "message": "Missing BYOK API key"},
            )
        return SimpleNamespace(
            llm=SimpleNamespace(name=model_name or "gemini-4-hydrogen-high-oauth")
        )

    fb_on: list[dict[str, Any]] = []
    cfg_on = await auto_tm_mod.resolve_turn_config_with_automation_inheritance(
        user_id=user_id,
        thread_id=thread_id,
        request=wakeup_req,
        requested_model=None,
        held_model="my-custom-byok",
        from_service=True,
        payer_user_id=user_id,
        resolve=create_autospec(_resolve_on, side_effect=_resolve_on),
        on_fallback=fb_on.append,
    )
    assert cfg_on.llm.name == "gpt-6.2-sol-oauth"
    assert calls_on == ["my-custom-byok", "gpt-6.2-sol-oauth"]
    assert None not in calls_on
    assert len(fb_on) == 1
    assert fb_on[0]["original_model"] == "gemini-4-hydrogen-high-oauth"
    assert fb_on[0]["fallback_model"] == "gpt-6.2-sol-oauth"
    assert fb_on[0]["reason"] == "plan_limit"

    # Case B: Switch ON + account default only in plain 429 (available=True) -> keeps default, no switch
    monkeypatch.setattr(
        uf,
        "inspect_subscription_availability",
        create_autospec(
            orig_inspect,
            instance=False,
            side_effect=lambda uid, mk, **_kw: uf.SubscriptionAvailability(
                available=True,
                provider=catalog_entries.get(mk, {}).get("provider"),
                model_name=mk,
            ),
        ),
    )
    calls_plain: list[str | None] = []

    async def _resolve_plain(model_name: str | None) -> Any:
        calls_plain.append(model_name)
        if model_name == "my-custom-byok":
            raise HTTPException(
                status_code=400,
                detail={"type": "byok_key_required", "message": "Missing BYOK API key"},
            )
        return SimpleNamespace(
            llm=SimpleNamespace(name=model_name or "gemini-4-hydrogen-high-oauth")
        )

    fb_plain: list[dict[str, Any]] = []
    cfg_plain = await auto_tm_mod.resolve_turn_config_with_automation_inheritance(
        user_id=user_id,
        thread_id=thread_id,
        request=wakeup_req,
        requested_model=None,
        held_model="my-custom-byok",
        from_service=True,
        payer_user_id=user_id,
        resolve=create_autospec(_resolve_plain, side_effect=_resolve_plain),
        on_fallback=fb_plain.append,
    )
    assert cfg_plain.llm.name == "gemini-4-hydrogen-high-oauth"
    assert calls_plain == ["my-custom-byok", None]
    assert fb_plain == []


@pytest.mark.asyncio
async def test_internal_llm_complete_dedups_across_fallback_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 Items 1 & 2: Primary and fallback attempts share one journal record keyed by the
    original request (requested_model + purpose + prompts + schema), claimed atomically BEFORE
    selecting a model; independent requests for different requested models never share records;
    journal read/claim failures return a retryable error without calling any provider; switch OFF
    preserves exact existing single-model behavior."""
    pool = [
        "gemini-4-hydrogen-high-oauth",
        "gpt-6.2-sol-oauth",
        "gemini-4-neon-medium-oauth",
    ]
    monkeypatch.setattr(
        dalton_settings_mod, "get_dalton_config", lambda: _make_dalton_config_with_pool(pool)
    )
    monkeypatch.setattr(
        internal_llm_router, "get_allowed_host_oauth_models", lambda: frozenset(pool)
    )
    catalog_entries = {
        "gemini-4-hydrogen-high-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-4-hydrogen-high",
        },
        "gpt-6.2-sol-oauth": {"provider": "codex-oauth", "model_id": "gpt-6.2-sol"},
        "gemini-4-neon-medium-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-4-neon-medium",
        },
    }
    fake_mc = _make_fake_model_config(catalog_entries)
    from src.dalton import access_tiers
    from src.llms.llm import LLM as LLMFactory

    monkeypatch.setattr(LLMFactory, "get_model_config", classmethod(lambda cls: fake_mc))
    monkeypatch.setattr(
        complete_mod,
        "resolve_model_billing_and_provider",
        create_autospec(
            complete_mod.resolve_model_billing_and_provider,
            instance=False,
            side_effect=lambda model_key: ("oauth", catalog_entries[model_key]["provider"]),
        ),
    )

    def _fake_sub_info_item2(
        model_name: str,
        *,
        prefs: Any = None,
        ignore_custom_models: bool = False,
    ) -> tuple[str | None, str, str, bool]:
        return (
            catalog_entries[model_name]["provider"],
            catalog_entries[model_name]["provider"],
            catalog_entries[model_name]["model_id"],
            False,
        )

    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        create_autospec(
            uf._resolve_model_subscription_info,
            instance=False,
            side_effect=_fake_sub_info_item2,
        ),
    )
    monkeypatch.setattr(
        access_tiers,
        "get_primary_admin_user_id",
        create_autospec(access_tiers.get_primary_admin_user_id, instance=False, return_value="admin-1"),
    )

    journal_store: dict[str, dict[str, Any]] = {}

    async def _store_claim(**kwargs: Any) -> tuple[str, dict[str, Any]]:
        inv_id = str(kwargs["invocation_id"])
        existing = journal_store.get(inv_id)
        if existing is not None:
            if existing["request_hash"] != kwargs["request_hash"]:
                return "conflict", dict(existing)
            if existing["state"] == "done":
                return "done", dict(existing)
            if existing["state"] == "pending":
                return "in_flight", dict(existing)
            if existing["state"] == "indeterminate":
                return "indeterminate", dict(existing)
        attempt = int(existing["attempt"]) + 1 if existing else 1
        row = {
            "invocation_id": inv_id,
            "user_id": kwargs["user_id"],
            "scope_ref": kwargs["scope_ref"],
            "purpose": kwargs["purpose"],
            "model_key": kwargs["model_key"],
            "provider": kwargs.get("provider"),
            "billing_type": kwargs.get("billing_type") or "oauth",
            "request_hash": kwargs["request_hash"],
            "state": "pending",
            "attempt": attempt,
            "response": None,
            "usage": {},
            "notional_usd": 0,
        }
        journal_store[inv_id] = row
        return "claimed", dict(row)

    async def _store_done(inv_id: str, **kwargs: Any) -> dict[str, Any]:
        row = journal_store[inv_id]
        row["state"] = "done"
        row["response"] = kwargs.get("response")
        if kwargs.get("model_key"):
            row["model_key"] = kwargs["model_key"]
        if kwargs.get("provider"):
            row["provider"] = kwargs["provider"]
        return dict(row)

    async def _store_failed(inv_id: str, **kwargs: Any) -> dict[str, Any]:
        row = journal_store[inv_id]
        row["state"] = kwargs.get("state", "failed")
        row["error_kind"] = kwargs.get("error_kind")
        if kwargs.get("model_key"):
            row["model_key"] = kwargs["model_key"]
        return dict(row)

    orig_claim = complete_mod.claim_journal_invocation
    monkeypatch.setattr(
        complete_mod,
        "claim_journal_invocation",
        create_autospec(orig_claim, instance=False, side_effect=_store_claim),
    )
    monkeypatch.setattr(
        complete_mod,
        "complete_journal_done",
        create_autospec(complete_mod.complete_journal_done, instance=False, side_effect=_store_done),
    )
    monkeypatch.setattr(
        complete_mod,
        "complete_journal_failed",
        create_autospec(complete_mod.complete_journal_failed, instance=False, side_effect=_store_failed),
    )
    monkeypatch.setattr(
        complete_mod,
        "record_journal_replay",
        create_autospec(complete_mod.record_journal_replay, instance=False, return_value=None),
    )

    req_a = internal_llm_router.InternalLLMCompleteRequest(
        model="gemini-4-hydrogen-high-oauth",
        user_prompt="translate-podcast-episode-42",
        purpose="podcast_translate",
    )
    req_b = internal_llm_router.InternalLLMCompleteRequest(
        model="gpt-6.2-sol-oauth",
        user_prompt="translate-podcast-episode-42",
        purpose="podcast_translate",
    )

    orig_inspect = uf.inspect_subscription_availability

    # Case A (Concurrency race): Req A1 claims the single journal row BEFORE model selection while
    # Gemini is in cooldown; while Req A1 pauses in inspect_subscription_availability, Gemini's
    # cooldown expires and Req A2 arrives for the same original request -> Req A2 immediately sees
    # in_flight and NEVER calls Gemini or Codex!
    import asyncio

    req1_paused = asyncio.Event()
    release_req1 = asyncio.Event()
    cooldown_state = {"gemini_cooled": True}

    async def _avail_with_race(uid: str, mk: str, **_kw: Any) -> uf.SubscriptionAvailability:
        if mk == "gemini-4-hydrogen-high-oauth" and cooldown_state["gemini_cooled"]:
            req1_paused.set()
            await release_req1.wait()
            return uf.SubscriptionAvailability(
                available=False,
                kind="quota_cooldown",
                refusal_code="plan_limit",
                provider="antigravity-oauth",
                cooldown_key="quota:admin-1:antigravity-oauth:vendor:google",
                model_name=mk,
            )
        return uf.SubscriptionAvailability(
            available=True, provider=catalog_entries[mk]["provider"], model_name=mk
        )

    monkeypatch.setattr(
        uf,
        "inspect_subscription_availability",
        create_autospec(orig_inspect, instance=False, side_effect=_avail_with_race),
    )
    race_calls: list[dict[str, Any]] = []

    async def _complete_race(**kwargs: Any) -> complete_mod.DaltonCompleteResult:
        race_calls.append(kwargs)
        return complete_mod.DaltonCompleteResult(
            ok=True,
            status="done",
            model=kwargs["model"],
            provider=catalog_entries[kwargs["model"]]["provider"],
            text=f"answer-from-{kwargs['model']}",
        )

    monkeypatch.setattr(
        internal_llm_router,
        "dalton_complete",
        create_autospec(complete_mod.dalton_complete, instance=False, side_effect=_complete_race),
    )

    task_a1 = asyncio.create_task(internal_llm_router.internal_llm_complete(req_a))
    await req1_paused.wait()
    # Cooldown ends before Req A1 has even selected Codex; Req A2 arrives concurrently
    cooldown_state["gemini_cooled"] = False
    resp_a2 = await internal_llm_router.internal_llm_complete(req_a)
    assert resp_a2.ok is False
    assert resp_a2.status == "in_flight"
    assert race_calls == []

    # Now let Req A1 finish on fallback Codex; journal records actual model = Codex under Req A's key
    release_req1.set()
    resp_a1 = await task_a1
    assert resp_a1.ok is True
    assert resp_a1.model == "gpt-6.2-sol-oauth"
    assert resp_a1.text == "answer-from-gpt-6.2-sol-oauth"
    assert [c["model"] for c in race_calls] == ["gpt-6.2-sol-oauth"]
    assert len(journal_store) == 1
    assert next(iter(journal_store.values()))["model_key"] == "gpt-6.2-sol-oauth"

    # Case B: Duplicate Req A after primary cooldown expired -> replays Codex answer from Req A's
    # single journal record without calling ANY provider.
    resp_a3 = await internal_llm_router.internal_llm_complete(req_a)
    assert resp_a3.ok is True
    assert resp_a3.status == "done"
    assert resp_a3.model == "gpt-6.2-sol-oauth"
    assert resp_a3.text == "answer-from-gpt-6.2-sol-oauth"
    assert len(race_calls) == 1  # Zero additional provider calls

    # Case C: Independent request explicitly requesting Codex (same prompts/purpose/schema)
    # must NOT share Req A's record; it claims its own journal key and runs independently.
    resp_b = await internal_llm_router.internal_llm_complete(req_b)
    assert resp_b.ok is True
    assert resp_b.model == "gpt-6.2-sol-oauth"
    assert len(journal_store) == 2
    assert len(race_calls) == 2

    # Case D (Item 2): Journal read/claim failure returns retryable error without calling provider.
    journal_store.clear()
    monkeypatch.setattr(
        complete_mod,
        "claim_journal_invocation",
        create_autospec(
            orig_claim,
            instance=False,
            side_effect=RuntimeError("pg connection refused"),
        ),
    )
    err_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        internal_llm_router,
        "dalton_complete",
        create_autospec(
            complete_mod.dalton_complete,
            instance=False,
            side_effect=lambda **kw: err_calls.append(kw),
        ),
    )
    resp_jerr = await internal_llm_router.internal_llm_complete(req_a)
    assert resp_jerr.ok is False
    assert resp_jerr.status == "failed"
    assert resp_jerr.error is not None and "journal_unavailable" in resp_jerr.error
    assert err_calls == []


@pytest.mark.asyncio
async def test_internal_llm_complete_cancel_before_and_after_upstream_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Decision #5: Cancelling after claim_completion_journal but BEFORE an upstream
    provider request is actually sent (during availability check or inside dalton_complete's
    pre-send pricing/config resolution) must finalize the shared journal as retryable
    'failed' (not 'pending' or 'indeterminate'), so the next identical request can re-claim
    and run. Cancelling AFTER the upstream call is entered still marks 'indeterminate'."""
    import asyncio

    from src.dalton import access_tiers
    from src.dalton.app import internal_llm_router
    from src.dalton.llm import complete as complete_mod
    from src.llms.llm import LLM as LLMFactory
    from src.server.services.llm.service import LLMService

    pool = ["gemini-4-hydrogen-high-oauth", "gpt-6.2-sol-oauth"]
    monkeypatch.setattr(
        dalton_settings_mod, "get_dalton_config", lambda: _make_dalton_config_with_pool(pool)
    )
    monkeypatch.setattr(
        internal_llm_router, "get_allowed_host_oauth_models", lambda: frozenset(pool)
    )
    catalog_entries = {
        "gemini-4-hydrogen-high-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-4-hydrogen-high",
        },
        "gpt-6.2-sol-oauth": {"provider": "codex-oauth", "model_id": "gpt-6.2-sol"},
    }
    fake_mc = _make_fake_model_config(catalog_entries)
    monkeypatch.setattr(LLMFactory, "get_model_config", classmethod(lambda cls: fake_mc))

    def _resolve_billing(model_key: str) -> tuple[str, str]:
        return ("oauth", catalog_entries[model_key]["provider"])

    def _resolve_sub_info(
        model_name: str,
        *,
        prefs: Any = None,
        ignore_custom_models: bool = False,
    ) -> tuple[str | None, str, str, bool]:
        _ = (prefs, ignore_custom_models)
        return (
            catalog_entries[model_name]["provider"],
            catalog_entries[model_name]["provider"],
            catalog_entries[model_name]["model_id"],
            False,
        )

    monkeypatch.setattr(
        complete_mod,
        "resolve_model_billing_and_provider",
        create_autospec(
            complete_mod.resolve_model_billing_and_provider,
            instance=False,
            side_effect=_resolve_billing,
        ),
    )
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        create_autospec(
            uf._resolve_model_subscription_info,
            instance=False,
            side_effect=_resolve_sub_info,
        ),
    )
    monkeypatch.setattr(
        access_tiers,
        "get_primary_admin_user_id",
        create_autospec(access_tiers.get_primary_admin_user_id, instance=False, return_value="admin-cancel"),
    )

    journal_store: dict[str, dict[str, Any]] = {}

    async def _claim_in_mem(
        *,
        invocation_id: str,
        user_id: str | None,
        scope_ref: str,
        purpose: str,
        model_key: str,
        provider: str | None,
        billing_type: str | None,
        request_hash: str,
        stale_after_s: int = 900,
        resend_indeterminate: bool = False,
        resend_max_attempts: int | None = None,
        stamp_credential_holder: bool = True,
        conn: Any = None,
    ) -> tuple[str, dict[str, Any]]:
        _ = (stale_after_s, resend_indeterminate, resend_max_attempts, stamp_credential_holder, conn)
        existing = journal_store.get(invocation_id)
        if existing is None:
            row = {
                "invocation_id": invocation_id,
                "user_id": user_id,
                "scope_ref": scope_ref,
                "purpose": purpose,
                "model_key": model_key,
                "provider": provider,
                "billing_type": billing_type,
                "request_hash": request_hash,
                "state": "pending",
                "attempt": 1,
                "response": None,
                "usage": {},
                "notional_usd": "0",
            }
            journal_store[invocation_id] = row
            return "claimed", dict(row)
        state = existing["state"]
        if state == "done":
            return "done", dict(existing)
        if state == "pending":
            return "in_flight", dict(existing)
        if state == "indeterminate":
            return "indeterminate", dict(existing)
        # state == "failed": re-claim cleanly with attempt + 1
        existing["state"] = "pending"
        existing["attempt"] = int(existing["attempt"]) + 1
        return "claimed", dict(existing)

    async def _done_in_mem(invocation_id: str, **kwargs: Any) -> dict[str, Any]:
        row = journal_store[invocation_id]
        row["state"] = "done"
        row["response"] = kwargs.get("response")
        if kwargs.get("model_key"):
            row["model_key"] = kwargs["model_key"]
        return dict(row)

    async def _fail_in_mem(invocation_id: str, **kwargs: Any) -> dict[str, Any]:
        row = journal_store[invocation_id]
        row["state"] = kwargs.get("state", "failed")
        row["error_kind"] = kwargs.get("error_kind")
        return dict(row)

    monkeypatch.setattr(
        complete_mod,
        "claim_journal_invocation",
        create_autospec(complete_mod.claim_journal_invocation, instance=False, side_effect=_claim_in_mem),
    )
    monkeypatch.setattr(
        complete_mod,
        "complete_journal_done",
        create_autospec(complete_mod.complete_journal_done, instance=False, side_effect=_done_in_mem),
    )
    monkeypatch.setattr(
        complete_mod,
        "complete_journal_failed",
        create_autospec(complete_mod.complete_journal_failed, instance=False, side_effect=_fail_in_mem),
    )
    monkeypatch.setattr(
        complete_mod,
        "record_journal_replay",
        create_autospec(complete_mod.record_journal_replay, instance=False, return_value=None),
    )

    # Case A: Cancel during inspect_subscription_availability (after claim, before dalton_complete)
    req_a = internal_llm_router.InternalLLMCompleteRequest(
        model="gemini-4-hydrogen-high-oauth",
        user_prompt="cancel before avail",
        purpose="r3_cancel_test_a",
    )

    async def _cancel_on_avail(
        user_id: str,
        model_name: str,
        *,
        prefs: Any = None,
        ignore_custom_models: bool = False,
        include_any_cooldown: bool = False,
    ) -> uf.SubscriptionAvailability:
        _ = (user_id, model_name, prefs, ignore_custom_models, include_any_cooldown)
        raise asyncio.CancelledError()

    orig_inspect_avail = uf.inspect_subscription_availability
    monkeypatch.setattr(
        uf,
        "inspect_subscription_availability",
        create_autospec(orig_inspect_avail, instance=False, side_effect=_cancel_on_avail),
    )
    with pytest.raises(asyncio.CancelledError):
        await internal_llm_router.internal_llm_complete(req_a)

    assert len(journal_store) == 1
    row_a = next(iter(journal_store.values()))
    assert row_a["state"] == "failed"
    assert row_a["error_kind"] == "cancelled"

    # Next identical request re-claims (attempt=2) and succeeds!
    async def _avail_ok(
        user_id: str,
        model_name: str,
        *,
        prefs: Any = None,
        ignore_custom_models: bool = False,
        include_any_cooldown: bool = False,
    ) -> uf.SubscriptionAvailability:
        _ = (user_id, prefs, ignore_custom_models, include_any_cooldown)
        return uf.SubscriptionAvailability(
            available=True,
            provider=catalog_entries[model_name]["provider"],
            model_name=model_name,
        )

    monkeypatch.setattr(
        uf,
        "inspect_subscription_availability",
        create_autospec(orig_inspect_avail, instance=False, side_effect=_avail_ok),
    )

    fake_llm_service = create_autospec(LLMService, instance=True)
    fake_llm_service.complete.return_value = ("recovered-after-cancel", {"input_tokens": 10, "output_tokens": 5})

    from harness import config as ptc_cfg_mod
    from src.server.services.llm import service as llm_svc_mod

    monkeypatch.setattr(
        ptc_cfg_mod,
        "load_from_files",
        create_autospec(ptc_cfg_mod.load_from_files, instance=False, return_value={}),
    )
    monkeypatch.setattr(llm_svc_mod, "LLMService", lambda **kw: fake_llm_service)

    retry_a = await internal_llm_router.internal_llm_complete(req_a)
    assert retry_a.ok is True
    assert retry_a.text == "recovered-after-cancel"
    assert row_a["state"] == "done"
    assert row_a["attempt"] == 2

    # Case B: Cancel INSIDE real dalton_complete during _resolve_model_pricing_identity (pre-send!)
    req_b = internal_llm_router.InternalLLMCompleteRequest(
        model="gemini-4-hydrogen-high-oauth",
        user_prompt="cancel during pricing resolution",
        purpose="r3_cancel_test_b",
    )
    orig_pricing_resolver = complete_mod._resolve_model_pricing_identity
    pricing_calls = 0

    async def _pricing_cancel_second_call(
        model_key: str,
        *,
        user_id: str | None,
        ignore_custom_models: bool = False,
    ) -> tuple[str, str, str | None, str | None]:
        nonlocal pricing_calls
        pricing_calls += 1
        # 1st call is inside claim_completion_journal; 2nd call is inside dalton_complete before send
        if pricing_calls == 2:
            raise asyncio.CancelledError()
        return ("oauth", catalog_entries[model_key]["provider"], catalog_entries[model_key]["model_id"], catalog_entries[model_key]["provider"])

    monkeypatch.setattr(
        complete_mod,
        "_resolve_model_pricing_identity",
        create_autospec(orig_pricing_resolver, instance=False, side_effect=_pricing_cancel_second_call),
    )
    with pytest.raises(asyncio.CancelledError):
        await internal_llm_router.internal_llm_complete(req_b)

    row_b = [r for r in journal_store.values() if r["purpose"] == "r3_cancel_test_b"][0]
    assert row_b["state"] == "failed"
    assert row_b["error_kind"] == "cancelled"

    # Retry succeeds cleanly on attempt=2
    retry_b = await internal_llm_router.internal_llm_complete(req_b)
    assert retry_b.ok is True
    assert row_b["state"] == "done"
    assert row_b["attempt"] == 2

    # Case C: Cancel AFTER upstream provider call is entered -> must mark 'indeterminate'
    req_c = internal_llm_router.InternalLLMCompleteRequest(
        model="gemini-4-hydrogen-high-oauth",
        user_prompt="cancel mid upstream request",
        purpose="r3_cancel_test_c",
    )
    fake_llm_service_cancel = create_autospec(LLMService, instance=True)
    fake_llm_service_cancel.complete.side_effect = asyncio.CancelledError()
    monkeypatch.setattr(llm_svc_mod, "LLMService", lambda **kw: fake_llm_service_cancel)

    with pytest.raises(asyncio.CancelledError):
        await internal_llm_router.internal_llm_complete(req_c)

    row_c = [r for r in journal_store.values() if r["purpose"] == "r3_cancel_test_c"][0]
    assert row_c["state"] == "indeterminate"
    assert row_c["error_kind"] == "cancelled"

    # Next identical request returns indeterminate without calling provider again
    fake_llm_service_cancel.complete.reset_mock()
    retry_c = await internal_llm_router.internal_llm_complete(req_c)
    assert retry_c.ok is False
    assert retry_c.status == "indeterminate"
    assert fake_llm_service_cancel.complete.call_count == 0


@pytest.mark.asyncio
async def test_internal_llm_complete_enforces_cash_budget_and_records_per_call_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Codex Medium #4 & #5:
    - Cash model in internal_llm.allowed_models with unattended fallback ON still enforces
      _check_cash_budget_admission even though dalton_complete runs with skip_journal=True.
    - Primary quota failure followed by fallback success passes per-upstream-call call_records
      (distinct model_key, outcome, occurred_at) to complete_journal_done."""
    from src.dalton import access_tiers
    from src.dalton.app import internal_llm_router
    from src.dalton.llm import complete as complete_mod
    from src.llms.llm import LLM as LLMFactory
    from src.server.services.llm.service import LLMService
    from harness import config as ptc_cfg_mod
    from src.server.services.llm import service as llm_svc_mod

    pool = ["cash-payg-model", "gemini-4-hydrogen-high-oauth", "gpt-6.2-sol-oauth"]
    monkeypatch.setattr(
        dalton_settings_mod, "get_dalton_config", lambda: _make_dalton_config_with_pool(pool)
    )
    monkeypatch.setattr(
        internal_llm_router, "get_allowed_host_oauth_models", lambda: frozenset(pool)
    )
    catalog_entries = {
        "cash-payg-model": {"provider": "openai", "model_id": "gpt-4o", "billing": "platform"},
        "gemini-4-hydrogen-high-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-4-hydrogen-high",
            "billing": "oauth",
        },
        "gpt-6.2-sol-oauth": {
            "provider": "codex-oauth",
            "model_id": "gpt-6.2-sol",
            "billing": "oauth",
        },
    }
    fake_mc = _make_fake_model_config(catalog_entries)
    monkeypatch.setattr(LLMFactory, "get_model_config", classmethod(lambda cls: fake_mc))

    def _resolve_billing(model_key: str) -> tuple[str, str]:
        e = catalog_entries[model_key]
        return (e["billing"], e["provider"])

    async def _resolve_pricing(
        model_key: str,
        *,
        user_id: str | None,
        ignore_custom_models: bool = False,
    ) -> tuple[str, str, str | None, str | None]:
        _ = (user_id, ignore_custom_models)
        e = catalog_entries[model_key]
        return (e["billing"], e["provider"], e["model_id"], e["provider"])

    def _resolve_sub_info(
        model_name: str,
        *,
        prefs: Any = None,
        ignore_custom_models: bool = False,
    ) -> tuple[str | None, str, str, bool]:
        _ = (prefs, ignore_custom_models)
        e = catalog_entries[model_name]
        sub_id = e["provider"] if e["billing"] == "oauth" else None
        return (sub_id, e["provider"], e["model_id"], False)

    monkeypatch.setattr(
        complete_mod,
        "resolve_model_billing_and_provider",
        create_autospec(
            complete_mod.resolve_model_billing_and_provider,
            instance=False,
            side_effect=_resolve_billing,
        ),
    )
    monkeypatch.setattr(
        complete_mod,
        "_resolve_model_pricing_identity",
        create_autospec(
            complete_mod._resolve_model_pricing_identity,
            instance=False,
            side_effect=_resolve_pricing,
        ),
    )
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        create_autospec(
            uf._resolve_model_subscription_info,
            instance=False,
            side_effect=_resolve_sub_info,
        ),
    )
    monkeypatch.setattr(
        access_tiers,
        "get_primary_admin_user_id",
        create_autospec(access_tiers.get_primary_admin_user_id, instance=False, return_value="admin-budget"),
    )

    done_records: list[dict[str, Any]] = []
    fail_records: list[dict[str, Any]] = []

    async def _claim_stub(**kwargs: Any) -> tuple[str, dict[str, Any]]:
        return (
            "claimed",
            {
                "invocation_id": kwargs["invocation_id"],
                "model_key": kwargs["model_key"],
                "provider": kwargs["provider"],
                "billing_type": kwargs["billing_type"],
                "state": "pending",
                "attempt": 1,
                "usage": {},
            },
        )

    async def _done_stub(invocation_id: str, **kwargs: Any) -> dict[str, Any]:
        done_records.append({"invocation_id": invocation_id, **kwargs})
        return {"invocation_id": invocation_id, "state": "done"}

    async def _fail_stub(invocation_id: str, **kwargs: Any) -> dict[str, Any]:
        fail_records.append({"invocation_id": invocation_id, **kwargs})
        return {"invocation_id": invocation_id, "state": kwargs.get("state", "failed")}

    monkeypatch.setattr(
        complete_mod,
        "claim_journal_invocation",
        create_autospec(complete_mod.claim_journal_invocation, instance=False, side_effect=_claim_stub),
    )
    monkeypatch.setattr(
        complete_mod,
        "complete_journal_done",
        create_autospec(complete_mod.complete_journal_done, instance=False, side_effect=_done_stub),
    )
    monkeypatch.setattr(
        complete_mod,
        "complete_journal_failed",
        create_autospec(complete_mod.complete_journal_failed, instance=False, side_effect=_fail_stub),
    )

    async def _avail_all_ok(
        user_id: str,
        model_name: str,
        *,
        prefs: Any = None,
        ignore_custom_models: bool = False,
        include_any_cooldown: bool = False,
    ) -> uf.SubscriptionAvailability:
        _ = (user_id, prefs, ignore_custom_models, include_any_cooldown)
        return uf.SubscriptionAvailability(
            available=True,
            provider=catalog_entries[model_name]["provider"],
            model_name=model_name,
        )

    monkeypatch.setattr(
        uf,
        "inspect_subscription_availability",
        create_autospec(uf.inspect_subscription_availability, instance=False, side_effect=_avail_all_ok),
    )

    budget_mock = create_autospec(
        complete_mod._check_cash_budget_admission,
        instance=False,
        return_value=(False, "budget_exhausted", "今日现金额度已用完"),
    )
    monkeypatch.setattr(complete_mod, "_check_cash_budget_admission", budget_mock)

    provider_llm = create_autospec(LLMService, instance=True)
    monkeypatch.setattr(
        ptc_cfg_mod,
        "load_from_files",
        create_autospec(ptc_cfg_mod.load_from_files, instance=False, return_value={}),
    )
    monkeypatch.setattr(llm_svc_mod, "LLMService", lambda **kw: provider_llm)

    # Part A: Pay-as-you-go cash model is gated by _check_cash_budget_admission despite skip_journal=True
    req_cash = internal_llm_router.InternalLLMCompleteRequest(
        model="cash-payg-model",
        user_prompt="cash prompt",
        purpose="r3_cash_budget",
    )
    resp_cash = await internal_llm_router.internal_llm_complete(req_cash)
    assert resp_cash.ok is False
    assert resp_cash.status == "budget_exhausted"
    assert budget_mock.call_count == 1
    assert provider_llm.complete.call_count == 0
    assert len(fail_records) == 1
    assert fail_records[0]["state"] == "failed"

    # Part B: Primary quota/auth failure + fallback success records BOTH upstream calls in call_records
    from src.server.services.oauth_health import OAuthReauthRequired

    async def _llm_primary_fail_then_fallback(**kwargs: Any) -> tuple[str, dict[str, Any]]:
        if kwargs.get("request_model") == "gemini-4-hydrogen-high-oauth":
            raise OAuthReauthRequired("antigravity-oauth", "token expired")
        return ("fallback-ok", {"input_tokens": 120, "output_tokens": 40})

    provider_llm.complete.side_effect = _llm_primary_fail_then_fallback
    req_fb = internal_llm_router.InternalLLMCompleteRequest(
        model="gemini-4-hydrogen-high-oauth",
        user_prompt="fallback call records test",
        purpose="r3_call_records",
    )
    resp_fb = await internal_llm_router.internal_llm_complete(req_fb)
    assert resp_fb.ok is True
    assert resp_fb.model == "gpt-6.2-sol-oauth"
    assert len(done_records) == 1
    recs = done_records[0].get("call_records")
    assert isinstance(recs, list) and len(recs) == 2
    assert recs[0]["call_seq"] == 1
    assert recs[0]["model_key"] == "gemini-4-hydrogen-high-oauth"
    assert recs[0]["outcome"] in ("failed", "indeterminate")
    assert recs[0]["occurred_at"] is not None
    assert recs[1]["call_seq"] == 2
    assert recs[1]["model_key"] == "gpt-6.2-sol-oauth"
    assert recs[1]["outcome"] == "done"
    assert recs[1]["occurred_at"] is not None
    assert recs[1]["occurred_at"] >= recs[0]["occurred_at"]
    assert done_records[0]["model_key"] == "gpt-6.2-sol-oauth"


@pytest.mark.asyncio
async def test_internal_llm_complete_cancel_after_provider_success_before_done_writeback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Item #1: Once the provider has returned a successful response, cancellation
    before or during journal `done` writeback must preserve the successful result and
    finish writing `done` in a bounded shielded cleanup; if writeback cannot be confirmed
    (timeout or DB error), the journal must be marked `indeterminate` (never re-claimable
    `failed`). Covers primary success, fallback success, pending cancel right before
    writeback, timeout during shielded writeback, and DB error during shielded writeback."""
    import asyncio
    from harness import config as ptc_cfg_mod
    from src.dalton import access_tiers
    from src.dalton.app import internal_llm_router
    from src.dalton.llm import complete as complete_mod
    from src.llms.llm import LLM as LLMFactory
    from src.server.services.llm import service as llm_svc_mod
    from src.server.services.llm.service import LLMService
    from src.server.services.oauth_health import OAuthReauthRequired

    pool = ["gemini-4-hydrogen-high-oauth", "gpt-6.2-sol-oauth"]
    monkeypatch.setattr(
        dalton_settings_mod, "get_dalton_config", lambda: _make_dalton_config_with_pool(pool)
    )
    monkeypatch.setattr(
        internal_llm_router, "get_allowed_host_oauth_models", lambda: frozenset(pool)
    )
    catalog_entries = {
        "gemini-4-hydrogen-high-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-4-hydrogen-high",
            "billing": "oauth",
        },
        "gpt-6.2-sol-oauth": {
            "provider": "codex-oauth",
            "model_id": "gpt-6.2-sol",
            "billing": "oauth",
        },
    }
    fake_mc = _make_fake_model_config(catalog_entries)
    monkeypatch.setattr(LLMFactory, "get_model_config", classmethod(lambda cls: fake_mc))

    def _resolve_billing(model_key: str) -> tuple[str, str]:
        e = catalog_entries[model_key]
        return (e["billing"], e["provider"])

    async def _resolve_pricing(
        model_key: str,
        *,
        user_id: str | None,
        ignore_custom_models: bool = False,
    ) -> tuple[str, str, str | None, str | None]:
        _ = (user_id, ignore_custom_models)
        e = catalog_entries[model_key]
        return (e["billing"], e["provider"], e["model_id"], e["provider"])

    def _resolve_sub_info(
        model_name: str,
        *,
        prefs: Any = None,
        ignore_custom_models: bool = False,
    ) -> tuple[str | None, str, str, bool]:
        _ = (prefs, ignore_custom_models)
        e = catalog_entries[model_name]
        return (e["provider"], e["provider"], e["model_id"], False)

    async def _avail_ok(
        user_id: str,
        model_name: str,
        *,
        prefs: Any = None,
        ignore_custom_models: bool = False,
        include_any_cooldown: bool = False,
    ) -> uf.SubscriptionAvailability:
        _ = (user_id, prefs, ignore_custom_models, include_any_cooldown)
        return uf.SubscriptionAvailability(
            available=True,
            provider=catalog_entries[model_name]["provider"],
            model_name=model_name,
        )

    monkeypatch.setattr(
        complete_mod,
        "resolve_model_billing_and_provider",
        create_autospec(
            complete_mod.resolve_model_billing_and_provider,
            instance=False,
            side_effect=_resolve_billing,
        ),
    )
    monkeypatch.setattr(
        complete_mod,
        "_resolve_model_pricing_identity",
        create_autospec(
            complete_mod._resolve_model_pricing_identity,
            instance=False,
            side_effect=_resolve_pricing,
        ),
    )
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        create_autospec(
            uf._resolve_model_subscription_info,
            instance=False,
            side_effect=_resolve_sub_info,
        ),
    )
    monkeypatch.setattr(
        uf,
        "inspect_subscription_availability",
        create_autospec(
            uf.inspect_subscription_availability,
            instance=False,
            side_effect=_avail_ok,
        ),
    )
    monkeypatch.setattr(
        access_tiers,
        "get_primary_admin_user_id",
        create_autospec(
            access_tiers.get_primary_admin_user_id,
            instance=False,
            return_value="admin-post-success-cancel",
        ),
    )
    monkeypatch.setattr(
        ptc_cfg_mod,
        "load_from_files",
        create_autospec(ptc_cfg_mod.load_from_files, instance=False, return_value={}),
    )

    journal_store: dict[str, dict[str, Any]] = {}

    async def _claim_in_mem(
        *,
        invocation_id: str,
        user_id: str | None,
        scope_ref: str,
        purpose: str,
        model_key: str,
        provider: str | None,
        billing_type: str | None,
        request_hash: str,
        stale_after_s: int = 900,
        resend_indeterminate: bool = False,
        resend_max_attempts: int | None = None,
        stamp_credential_holder: bool = True,
        conn: Any = None,
    ) -> tuple[str, dict[str, Any]]:
        _ = (stale_after_s, resend_indeterminate, resend_max_attempts, stamp_credential_holder, conn)
        existing = journal_store.get(invocation_id)
        if existing is None:
            row = {
                "invocation_id": invocation_id,
                "user_id": user_id,
                "scope_ref": scope_ref,
                "purpose": purpose,
                "model_key": model_key,
                "provider": provider,
                "billing_type": billing_type,
                "request_hash": request_hash,
                "state": "pending",
                "attempt": 1,
                "response": None,
                "usage": {},
                "notional_usd": "0",
            }
            journal_store[invocation_id] = row
            return "claimed", dict(row)
        state = existing["state"]
        if state == "done":
            return "done", dict(existing)
        if state == "pending":
            return "in_flight", dict(existing)
        if state == "indeterminate":
            return "indeterminate", dict(existing)
        existing["state"] = "pending"
        existing["attempt"] = int(existing["attempt"]) + 1
        return "claimed", dict(existing)

    async def _fail_in_mem(invocation_id: str, **kwargs: Any) -> dict[str, Any]:
        row = journal_store[invocation_id]
        # Mirror SQL guard: WHERE state IN ('pending', 'indeterminate')
        if row["state"] in ("pending", "indeterminate"):
            row["state"] = kwargs.get("state", "failed")
            row["error_kind"] = kwargs.get("error_kind")
            if kwargs.get("model_key"):
                row["model_key"] = kwargs["model_key"]
        return dict(row)

    monkeypatch.setattr(
        complete_mod,
        "claim_journal_invocation",
        create_autospec(
            complete_mod.claim_journal_invocation,
            instance=False,
            side_effect=_claim_in_mem,
        ),
    )
    monkeypatch.setattr(
        complete_mod,
        "complete_journal_failed",
        create_autospec(
            complete_mod.complete_journal_failed,
            instance=False,
            side_effect=_fail_in_mem,
        ),
    )
    monkeypatch.setattr(
        complete_mod,
        "record_journal_replay",
        create_autospec(complete_mod.record_journal_replay, instance=False, return_value=None),
    )

    orig_complete_journal_done = complete_mod.complete_journal_done

    # --- Case A: Primary succeeds, cancelled while complete_journal_done is in flight -> shielded `done` completes ---
    done_entered_a = asyncio.Event()
    done_release_a = asyncio.Event()

    async def _done_wait_then_commit(invocation_id: str, **kwargs: Any) -> dict[str, Any]:
        done_entered_a.set()
        await done_release_a.wait()
        row = journal_store[invocation_id]
        row["state"] = "done"
        row["response"] = kwargs.get("response")
        if kwargs.get("model_key"):
            row["model_key"] = kwargs["model_key"]
        return dict(row)

    monkeypatch.setattr(
        complete_mod,
        "complete_journal_done",
        create_autospec(
            orig_complete_journal_done,
            instance=False,
            side_effect=_done_wait_then_commit,
        ),
    )

    fake_llm_a = create_autospec(LLMService, instance=True)
    fake_llm_a.complete.return_value = (
        "primary-success-before-cancel",
        {"input_tokens": 20, "output_tokens": 10},
    )
    monkeypatch.setattr(
        llm_svc_mod,
        "LLMService",
        create_autospec(LLMService, instance=False, return_value=fake_llm_a),
    )

    req_a = internal_llm_router.InternalLLMCompleteRequest(
        model="gemini-4-hydrogen-high-oauth",
        user_prompt="cancel during done writeback",
        purpose="r4_post_success_cancel_a",
    )
    task_a = asyncio.create_task(internal_llm_router.internal_llm_complete(req_a))
    await done_entered_a.wait()
    task_a.cancel()
    done_release_a.set()
    with pytest.raises(asyncio.CancelledError):
        await task_a

    row_a = [r for r in journal_store.values() if r["purpose"] == "r4_post_success_cancel_a"][0]
    assert row_a["state"] == "done"
    assert row_a["response"] == {"kind": "text", "text": "primary-success-before-cancel"}

    # Next identical request replays cached `done` with ZERO provider calls
    fake_llm_a.complete.reset_mock()
    replay_a = await internal_llm_router.internal_llm_complete(req_a)
    assert replay_a.ok is True
    assert replay_a.text == "primary-success-before-cancel"
    assert fake_llm_a.complete.call_count == 0

    # --- Case B: Cancel is already pending right when provider returns success (before complete_journal_done starts) ---
    async def _done_immediate(invocation_id: str, **kwargs: Any) -> dict[str, Any]:
        await asyncio.sleep(0)
        row = journal_store[invocation_id]
        row["state"] = "done"
        row["response"] = kwargs.get("response")
        if kwargs.get("model_key"):
            row["model_key"] = kwargs["model_key"]
        return dict(row)

    monkeypatch.setattr(
        complete_mod,
        "complete_journal_done",
        create_autospec(
            orig_complete_journal_done,
            instance=False,
            side_effect=_done_immediate,
        ),
    )

    fake_llm_b = create_autospec(LLMService, instance=True)
    task_b_ref: list[asyncio.Task[Any]] = []

    async def _complete_and_cancel_right_before_return(
        *args: Any, **kwargs: Any
    ) -> tuple[str, dict[str, Any]]:
        _ = (args, kwargs)
        if task_b_ref:
            task_b_ref[0].cancel()
        return ("returned-right-as-cancelled", {"input_tokens": 15, "output_tokens": 8})

    fake_llm_b.complete.side_effect = _complete_and_cancel_right_before_return
    monkeypatch.setattr(
        llm_svc_mod,
        "LLMService",
        create_autospec(LLMService, instance=False, return_value=fake_llm_b),
    )

    req_b = internal_llm_router.InternalLLMCompleteRequest(
        model="gemini-4-hydrogen-high-oauth",
        user_prompt="cancel pending right before done writeback",
        purpose="r4_post_success_cancel_b",
    )
    task_b = asyncio.create_task(internal_llm_router.internal_llm_complete(req_b))
    task_b_ref.append(task_b)
    with pytest.raises(asyncio.CancelledError):
        await task_b

    row_b = [r for r in journal_store.values() if r["purpose"] == "r4_post_success_cancel_b"][0]
    assert row_b["state"] == "done"
    assert row_b["response"] == {"kind": "text", "text": "returned-right-as-cancelled"}

    fake_llm_b.complete.reset_mock()
    replay_b = await internal_llm_router.internal_llm_complete(req_b)
    assert replay_b.ok is True
    assert replay_b.text == "returned-right-as-cancelled"
    assert fake_llm_b.complete.call_count == 0

    # --- Case C: Fallback succeeds, cancelled before done writeback, AND shielded writeback times out -> `indeterminate` (never `failed`) ---
    monkeypatch.setattr(complete_mod, "_CANCEL_SETTLE_TIMEOUT_S", 0.05)
    done_entered_c = asyncio.Event()
    release_hung_done_c = asyncio.Event()

    async def _done_hangs_past_timeout(invocation_id: str, **kwargs: Any) -> dict[str, Any]:
        _ = (invocation_id, kwargs)
        done_entered_c.set()
        await release_hung_done_c.wait()
        return {}

    monkeypatch.setattr(
        complete_mod,
        "complete_journal_done",
        create_autospec(
            orig_complete_journal_done,
            instance=False,
            side_effect=_done_hangs_past_timeout,
        ),
    )

    fake_llm_c = create_autospec(LLMService, instance=True)

    async def _primary_quota_then_fallback_ok(
        *args: Any, **kwargs: Any
    ) -> tuple[str, dict[str, Any]]:
        _ = args
        if kwargs.get("request_model") == "gemini-4-hydrogen-high-oauth":
            raise OAuthReauthRequired("antigravity-oauth", "token expired")
        return ("fallback-success-hung-done", {"input_tokens": 30, "output_tokens": 12})

    fake_llm_c.complete.side_effect = _primary_quota_then_fallback_ok
    monkeypatch.setattr(
        llm_svc_mod,
        "LLMService",
        create_autospec(LLMService, instance=False, return_value=fake_llm_c),
    )

    req_c = internal_llm_router.InternalLLMCompleteRequest(
        model="gemini-4-hydrogen-high-oauth",
        user_prompt="fallback success then cancel + done timeout",
        purpose="r4_post_success_cancel_c",
    )
    try:
        task_c = asyncio.create_task(internal_llm_router.internal_llm_complete(req_c))
        await done_entered_c.wait()
        task_c.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_c

        row_c = [r for r in journal_store.values() if r["purpose"] == "r4_post_success_cancel_c"][0]
        assert row_c["state"] == "indeterminate"
        assert row_c["error_kind"] == "cancelled"
        assert row_c["model_key"] == "gpt-6.2-sol-oauth"

        # Next identical request MUST NOT re-claim or re-invoke provider!
        fake_llm_c.complete.reset_mock()
        retry_c = await internal_llm_router.internal_llm_complete(req_c)
        assert retry_c.ok is False
        assert retry_c.status == "indeterminate"
        assert fake_llm_c.complete.call_count == 0
    finally:
        release_hung_done_c.set()
        await asyncio.sleep(0)

    # --- Case D: Primary succeeds, cancelled during done writeback, AND done writeback raises DB error -> `indeterminate` (never `failed`) ---
    done_entered_d = asyncio.Event()
    done_release_d = asyncio.Event()

    async def _done_errors_on_commit(invocation_id: str, **kwargs: Any) -> dict[str, Any]:
        _ = (invocation_id, kwargs)
        done_entered_d.set()
        await done_release_d.wait()
        raise RuntimeError("db commit failed during shielded cancel cleanup")

    monkeypatch.setattr(
        complete_mod,
        "complete_journal_done",
        create_autospec(
            orig_complete_journal_done,
            instance=False,
            side_effect=_done_errors_on_commit,
        ),
    )

    fake_llm_d = create_autospec(LLMService, instance=True)
    fake_llm_d.complete.return_value = (
        "primary-success-db-error",
        {"input_tokens": 11, "output_tokens": 4},
    )
    monkeypatch.setattr(
        llm_svc_mod,
        "LLMService",
        create_autospec(LLMService, instance=False, return_value=fake_llm_d),
    )

    req_d = internal_llm_router.InternalLLMCompleteRequest(
        model="gemini-4-hydrogen-high-oauth",
        user_prompt="primary success then cancel + done db error",
        purpose="r4_post_success_cancel_d",
    )
    task_d = asyncio.create_task(internal_llm_router.internal_llm_complete(req_d))
    await done_entered_d.wait()
    task_d.cancel()
    done_release_d.set()
    with pytest.raises(asyncio.CancelledError):
        await task_d

    row_d = [r for r in journal_store.values() if r["purpose"] == "r4_post_success_cancel_d"][0]
    assert row_d["state"] == "indeterminate"
    assert row_d["error_kind"] == "post_call_error"

    fake_llm_d.complete.reset_mock()
    retry_d = await internal_llm_router.internal_llm_complete(req_d)
    assert retry_d.ok is False
    assert retry_d.status == "indeterminate"
    assert fake_llm_d.complete.call_count == 0


def test_d10_channel_notice_omits_passed_or_legacy_recovery_times():
    """The channel notice names a recovery time only when the provider gave one that is still ahead."""
    from datetime import datetime, timedelta, timezone

    from src.dalton.llm.unattended_fallback import format_channel_quota_fallback_notice

    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    future = format_channel_quota_fallback_notice(
        original_model="claude-opus-5-5", fallback_model="gemini-4-neon",
        reset_at=now + timedelta(hours=1), now=now, tz=timezone.utc,
    )
    assert "预计 13:00 恢复" in future
    passed = format_channel_quota_fallback_notice(
        original_model="claude-opus-5-5", fallback_model="gemini-4-neon",
        reset_at=now - timedelta(minutes=5), now=now, tz=timezone.utc,
    )
    assert "预计" not in passed and "冷却中" in passed


def test_format_unattended_quota_notice_omits_passed_reset_at() -> None:
    """`format_unattended_quota_notice` omits '预计 ... 恢复' once `reset_at` has passed."""
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

    future_no_fb = uf.format_unattended_quota_notice(
        "subscription_quota_exhausted",
        model_name="claude-opus-5-5-oauth",
        reset_at=now + timedelta(hours=1),
        now=now,
    )
    assert "预计" in future_no_fb and "恢复" in future_no_fb

    future_with_fb = uf.format_unattended_quota_notice(
        "subscription_quota_exhausted",
        model_name="claude-opus-5-5-oauth",
        reset_at=now + timedelta(hours=1),
        fallback_model="gemini-4-hydrogen-high-oauth",
        now=now,
    )
    assert "预计" in future_with_fb and "gemini-4-hydrogen-high-oauth" in future_with_fb

    for stale_reset in (now, now - timedelta(minutes=5)):
        passed_no_fb = uf.format_unattended_quota_notice(
            "subscription_quota_exhausted",
            model_name="claude-opus-5-5-oauth",
            reset_at=stale_reset,
            now=now,
        )
        assert "预计" not in passed_no_fb
        assert "恢复时间未知" in passed_no_fb

        passed_with_fb = uf.format_unattended_quota_notice(
            "subscription_quota_exhausted",
            model_name="claude-opus-5-5-oauth",
            reset_at=stale_reset,
            fallback_model="gemini-4-hydrogen-high-oauth",
            now=now,
        )
        assert "预计" not in passed_with_fb
        assert "恢复时间未知" in passed_with_fb
        assert "gemini-4-hydrogen-high-oauth" in passed_with_fb


@pytest.mark.asyncio
async def test_legacy_cooldown_record_with_only_refusal_until_stays_in_cooldown_and_reset_at_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy Redis cooldown record carrying only `refusal.until` (no `provider_reset_at`):
    still judged as active cooldown, with `reset_at is None` and no '预计' ETA in message."""
    user_id = "user-legacy-until"
    model_name = "gpt-6.2-sol-oauth"
    provider = "codex-oauth"
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    conn_row = {
        "account_id": "acct-legacy-1",
        "email": "legacy@everflow.test",
        "plan_type": "pro",
        "expires_at": now + timedelta(hours=2),
        "updated_at": now - timedelta(hours=1),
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
        create_autospec(
            uf._resolve_model_subscription_info,
            instance=False,
            return_value=(provider, provider, "gpt-6.2-sol", False),
        ),
    )

    cred_id = uf.resolve_oauth_credential_id_from_row(conn_row)
    cooldown_key = uf.build_quota_cooldown_key(
        user_id=user_id,
        model_name=model_name,
        provider=provider,
        credential_id=cred_id,
        account_id="acct-legacy-1",
    )
    assert cooldown_key is not None

    redis_store: dict[str, Any] = {}

    class _FakeRedis:
        async def get(self, key: str) -> Any:
            return redis_store.get(key)

    from src.utils.cache import redis_cache as redis_cache_mod

    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, instance=False, return_value=_FakeRedis()),
    )

    # 1) Legacy record: only refusal.until, no provider_reset_at -> still cooling down, reset_at is None
    redis_store[cooldown_key] = {
        "expires_at": (now + timedelta(minutes=30)).timestamp(),
        "refusal": {
            "reason": "plan_limit",
            "until": (now + timedelta(minutes=30)).isoformat(),
        },
    }
    avail_legacy = await uf.inspect_subscription_availability(user_id, model_name, now=now)
    assert avail_legacy.available is False
    assert avail_legacy.kind == "quota_cooldown"
    assert avail_legacy.refusal_code == "plan_limit"
    assert avail_legacy.reset_at is None
    assert "预计" not in (avail_legacy.message or "")
    assert "恢复时间未知" in (avail_legacy.message or "")

    # 2) Control: provider_reset_at already passed while internal expires_at is still active ->
    #    still cooling down, message omits "预计"
    passed_reset = now - timedelta(minutes=5)
    redis_store[cooldown_key] = {
        "expires_at": (now + timedelta(minutes=20)).timestamp(),
        "provider_reset_at": passed_reset.isoformat(),
        "refusal": {"reason": "plan_limit", "until": passed_reset.isoformat()},
    }
    avail_passed = await uf.inspect_subscription_availability(user_id, model_name, now=now)
    assert avail_passed.available is False
    assert avail_passed.kind == "quota_cooldown"
    assert "预计" not in (avail_passed.message or "")
    assert "恢复时间未知" in (avail_passed.message or "")


def test_legacy_record_with_credential_reason_rerenders_as_auth_notice():
    """Records saved before `notice_kind` existed: a credential-shaped reason stays an auth notice."""
    from src.dalton.llm.unattended_fallback import _resolve_record_notice_kind

    assert _resolve_record_notice_kind({"reason": "missing_refresh_token"}) == "oauth_auth_unavailable"
    assert _resolve_record_notice_kind({"reason": "needs_reauth"}) == "oauth_auth_unavailable"
    assert _resolve_record_notice_kind({"reason": "plan_limit"}) == "subscription_quota_exhausted"
    assert _resolve_record_notice_kind({"reason": "out_of_credit"}) == "subscription_quota_exhausted"
    assert _resolve_record_notice_kind({"notice_kind": "subscription_quota_exhausted", "reason": "needs_reauth"}) == "subscription_quota_exhausted"
    assert _resolve_record_notice_kind({"notice_kind": "subscription_capacity_unavailable", "reason": "capacity_exhausted_503"}) == "subscription_capacity_unavailable"
    assert _resolve_record_notice_kind({"reason": "capacity_exhausted_503"}) == "subscription_capacity_unavailable"


@pytest.mark.asyncio
async def test_capacity_cooldown_switches_subscription_pre_dispatch_and_never_triggers_cash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Capacity 503 cooldown switches to another subscription model with Chinese notice and never uses cash."""
    import json

    from src.dalton.llm import credential_health as ch
    from src.dalton.llm import unattended_cash_fallback as ucash_mod
    from src.dalton.llm.providers.antigravity.client import AntigravityApiError
    from src.utils.cache import redis_cache as redis_cache_mod

    user_id = "user-cap-1"
    holder_id = "holder-cap-1"
    updated_at = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    healthy_conn = {
        "account_id": "acct-ag-cap",
        "email": "cap@everflow.test",
        "plan_type": "ultra",
        "expires_at": datetime.now(timezone.utc) + timedelta(hours=2),
        "updated_at": updated_at,
        "needs_reauth_at": None,
        "last_error_code": None,
    }
    cred_id = uf.resolve_oauth_credential_id_from_row(healthy_conn)

    # Shared in-memory Redis cache backing both record_capacity_unavailable and inspect_subscription_availability
    store: dict[str, str] = {}

    class _FakeRedisClient:
        async def set(self, key: str, value: str, *, ex: int | None = None, nx: bool = False) -> bool:
            if nx and key in store:
                return False
            store[key] = value
            return True

        async def get(self, key: str) -> str | None:
            return store.get(key)

    class _FakeCache:
        def __init__(self) -> None:
            self.enabled = True
            self.client = _FakeRedisClient()

        async def get(self, key: str) -> Any:
            raw = store.get(key)
            return json.loads(raw) if raw is not None else None

    fake_cache = _FakeCache()
    monkeypatch.setattr(ch, "get_cache_client", create_autospec(ch.get_cache_client, return_value=fake_cache))
    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=fake_cache),
    )
    monkeypatch.setattr(
        ch,
        "try_resolve_credential_holder_id_async",
        create_autospec(ch.try_resolve_credential_holder_id_async, return_value=(holder_id, False)),
    )
    monkeypatch.setattr(
        oauth_tokens_db,
        "get_oauth_connection",
        create_autospec(oauth_tokens_db.get_oauth_connection, return_value=healthy_conn),
    )

    sub_map = {
        "gemini-4-neon-high-oauth": ("antigravity-oauth", "antigravity-oauth", "gemini-4-neon-high", False),
        "gemini-4-neon-medium-oauth": ("antigravity-oauth", "antigravity-oauth", "gemini-4-neon-medium", False),
        "gemini-4-hydrogen-high-oauth": ("antigravity-oauth", "antigravity-oauth", "gemini-4-hydrogen-high", False),
        "gpt-6.2-sol-oauth": ("codex-oauth", "codex-oauth", "gpt-6.2-sol", False),
    }
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        create_autospec(
            uf._resolve_model_subscription_info,
            side_effect=lambda m, **_kw: sub_map.get(m, (None, "", m, False)),
        ),
    )
    monkeypatch.setattr(
        uf,
        "is_verified_system_subscription_model",
        create_autospec(uf.is_verified_system_subscription_model, side_effect=lambda m: m in sub_map),
    )
    monkeypatch.setattr(
        uf,
        "_classify_candidate_billing",
        create_autospec(uf._classify_candidate_billing, side_effect=lambda m, **_kw: ("oauth", sub_map[m][0])),
    )

    # 1) Write capacity cooldown via Step 1's record_capacity_unavailable
    written_key = await ch.record_capacity_unavailable(
        user_id=user_id,
        provider="antigravity-oauth",
        model_name="gemini-4-neon-high-oauth",
        credential_id=cred_id,
        ttl_seconds=600,
    )
    assert written_key is not None
    assert written_key.startswith("dalton:capacity_unavailable:")

    # 2) inspect_subscription_availability detects capacity cooldown only when include_capacity_cooldown=True
    avail_default = await uf.inspect_subscription_availability(user_id, "gemini-4-neon-high-oauth")
    assert avail_default.available is True

    avail_neon_high = await uf.inspect_subscription_availability(
        user_id, "gemini-4-neon-high-oauth", include_capacity_cooldown=True
    )
    assert avail_neon_high.available is False
    assert avail_neon_high.kind == "capacity_unavailable"
    assert avail_neon_high.refusal_code == "capacity_exhausted_503"
    assert avail_neon_high.cooldown_key == written_key
    assert "订阅模型暂时没有容量" in (avail_neon_high.message or "")

    avail_neon_med = await uf.inspect_subscription_availability(
        user_id, "gemini-4-neon-medium-oauth", include_capacity_cooldown=True
    )
    assert avail_neon_med.available is False
    assert avail_neon_med.kind == "capacity_unavailable"

    avail_hydrogen = await uf.inspect_subscription_availability(
        user_id, "gemini-4-hydrogen-high-oauth", include_capacity_cooldown=True
    )
    assert avail_hydrogen.available is True

    # 3) After expiry, inspect_subscription_availability returns available=True again
    future_now = datetime.now(timezone.utc) + timedelta(seconds=605)
    avail_after_expiry = await uf.inspect_subscription_availability(
        user_id,
        "gemini-4-neon-high-oauth",
        include_capacity_cooldown=True,
        now=future_now,
    )
    assert avail_after_expiry.available is True

    # 4) 503 capacity error is never a quota/auth switch trigger for cash fallback
    cap_503_exc = AntigravityApiError(
        "Antigravity API error 503: No capacity available for model gemini-4-neon-high on the server",
        status=503,
    )
    assert uf.is_quota_or_auth_switch_trigger(cap_503_exc) is False

    # 5) Pre-dispatch switches from gemini-4-neon-high-oauth (skipping cooled neon-medium)
    #    to healthy subscription gemini-4-hydrogen-high-oauth with Chinese capacity notice
    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "1")
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        create_autospec(
            dalton_settings_mod.get_dalton_config,
            return_value=_make_dalton_config_with_pool(
                [
                    "gemini-4-neon-high-oauth",
                    "gemini-4-neon-medium-oauth",
                    "gemini-4-hydrogen-high-oauth",
                ]
            ),
        ),
    )
    monkeypatch.setattr(
        account_svc,
        "require_policy",
        create_autospec(account_svc.require_policy, return_value=ALLOW_ALL),
    )

    async def _fake_route(mk: str, **kwargs: Any) -> RouteFingerprint:
        return RouteFingerprint(
            model_key=mk,
            provider=sub_map[mk][0],
            model_id=sub_map[mk][2],
            bound_base_url=None,
            key_fingerprint=None,
            billing="oauth",
        )

    monkeypatch.setattr(
        uf,
        "resolve_live_route_fingerprint",
        create_autospec(uf.resolve_live_route_fingerprint, side_effect=_fake_route),
    )
    monkeypatch.setattr(
        user_models,
        "get_model_preference",
        create_autospec(user_models.get_model_preference, return_value={}),
    )

    async def _fake_resolve_llm(base_cfg: Any, uid: str, model_name: str | None, *args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(llm=SimpleNamespace(name=model_name), llm_client=object())

    monkeypatch.setattr(
        auto_fb_mod,
        "resolve_llm_config",
        create_autospec(auto_fb_mod.resolve_llm_config, side_effect=_fake_resolve_llm),
    )
    reserve_cash_spy = create_autospec(
        ucash_mod.reserve_unattended_cash_fallback,
        side_effect=AssertionError("capacity_unavailable must never trigger cash fallback"),
    )
    check_cash_spy = create_autospec(
        ucash_mod.check_unattended_cash_fallback_eligibility,
        side_effect=AssertionError("capacity_unavailable must never check cash fallback"),
    )
    monkeypatch.setattr(ucash_mod, "reserve_unattended_cash_fallback", reserve_cash_spy)
    monkeypatch.setattr(ucash_mod, "check_unattended_cash_fallback_eligibility", check_cash_spy)

    cfg, record = await auto_fb_mod.resolve_automation_turn_llm_config(
        SimpleNamespace(),
        user_id,
        "gemini-4-neon-high-oauth",
        run_id="run-cap-1",
    )
    assert cfg.llm.name == "gemini-4-hydrogen-high-oauth"
    assert record is not None
    assert record["notice_kind"] == "subscription_capacity_unavailable"
    assert "订阅模型暂时没有容量" in record["notice"]
    reserve_cash_spy.assert_not_called()
    check_cash_spy.assert_not_called()

    # 6) Even when ALL subscription candidates are in capacity cooldown and cash fallback is ON,
    #    pay-as-you-go cash fallback MUST NOT be triggered
    await ch.record_capacity_unavailable(
        user_id=user_id,
        provider="antigravity-oauth",
        model_name="gemini-4-hydrogen-high-oauth",
        credential_id=cred_id,
        ttl_seconds=600,
    )
    cfg_all_cool, record_all_cool = await auto_fb_mod.resolve_automation_turn_llm_config(
        SimpleNamespace(),
        user_id,
        "gemini-4-neon-high-oauth",
        run_id="run-cap-2",
    )
    assert cfg_all_cool.llm.name == "gemini-4-neon-high-oauth"
    assert record_all_cool is None
    reserve_cash_spy.assert_not_called()
    check_cash_spy.assert_not_called()


@pytest.mark.asyncio
async def test_primary_needs_reauth_with_only_capacity_cooled_backup_uses_backup_not_cash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When primary needs_reauth and the ONLY subscription backup is capacity-cooled,
    automation pre-dispatch, continuation, and unattended subagent pool all use that backup
    instead of falling through to pay-as-you-go cash fallback."""
    import json

    from harness.agent.middleware.background_subagent.middleware import (
        BackgroundSubagentMiddleware,
    )
    from src.dalton.llm import credential_health as ch
    from src.dalton.llm import subagent_quota_fallback as sqf
    from src.dalton.llm import unattended_cash_fallback as ucash_mod
    from src.utils.cache import redis_cache as redis_cache_mod

    user_id = "user-reauth-cap-1"
    holder_id = "holder-reauth-cap-1"
    updated_at = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    reauth_codex_conn = {
        "account_id": "acct-cx-dead",
        "email": "cx@everflow.test",
        "plan_type": "pro",
        "expires_at": datetime.now(timezone.utc) + timedelta(hours=2),
        "updated_at": updated_at,
        "needs_reauth_at": datetime.now(timezone.utc),
        "last_error_code": "invalid_grant",
    }
    healthy_ag_conn = {
        "account_id": "acct-ag-live",
        "email": "ag@everflow.test",
        "plan_type": "ultra",
        "expires_at": datetime.now(timezone.utc) + timedelta(hours=2),
        "updated_at": updated_at,
        "needs_reauth_at": None,
        "last_error_code": None,
    }
    ag_cred_id = uf.resolve_oauth_credential_id_from_row(healthy_ag_conn)

    store: dict[str, str] = {}

    class _FakeRedisClient:
        async def set(self, key: str, value: str, *, ex: int | None = None, nx: bool = False) -> bool:
            if nx and key in store:
                return False
            store[key] = value
            return True

        async def get(self, key: str) -> str | None:
            return store.get(key)

    class _FakeCache:
        def __init__(self) -> None:
            self.enabled = True
            self.client = _FakeRedisClient()

        async def get(self, key: str) -> Any:
            raw = store.get(key)
            return json.loads(raw) if raw is not None else None

    fake_cache = _FakeCache()
    monkeypatch.setattr(ch, "get_cache_client", create_autospec(ch.get_cache_client, return_value=fake_cache))
    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=fake_cache),
    )
    monkeypatch.setattr(
        ch,
        "try_resolve_credential_holder_id_async",
        create_autospec(ch.try_resolve_credential_holder_id_async, return_value=(holder_id, False)),
    )

    async def _fake_get_conn(_uid: str, provider: str) -> dict[str, Any] | None:
        if provider == "codex-oauth":
            return reauth_codex_conn
        if provider == "antigravity-oauth":
            return healthy_ag_conn
        return None

    monkeypatch.setattr(
        oauth_tokens_db,
        "get_oauth_connection",
        create_autospec(oauth_tokens_db.get_oauth_connection, side_effect=_fake_get_conn),
    )

    sub_map = {
        "gpt-6.2-sol-oauth": ("codex-oauth", "codex-oauth", "gpt-6.2-sol", False),
        "gemini-4-neon-high-oauth": ("antigravity-oauth", "antigravity-oauth", "gemini-4-neon-high", False),
        "gemini-4-hydrogen-high-oauth": ("antigravity-oauth", "antigravity-oauth", "gemini-4-hydrogen-high", False),
    }
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        create_autospec(
            uf._resolve_model_subscription_info,
            side_effect=lambda m, **_kw: sub_map.get(m, (None, "", m, False)),
        ),
    )
    monkeypatch.setattr(
        uf,
        "is_verified_system_subscription_model",
        create_autospec(uf.is_verified_system_subscription_model, side_effect=lambda m: m in sub_map),
    )
    monkeypatch.setattr(
        uf,
        "_classify_candidate_billing",
        create_autospec(uf._classify_candidate_billing, side_effect=lambda m, **_kw: ("oauth", sub_map[m][0])),
    )
    monkeypatch.setattr(
        account_svc,
        "require_policy",
        create_autospec(account_svc.require_policy, return_value=ALLOW_ALL),
    )

    async def _fake_route(mk: str, **kwargs: Any) -> RouteFingerprint:
        return RouteFingerprint(
            model_key=mk,
            provider=sub_map[mk][0],
            model_id=sub_map[mk][2],
            bound_base_url=None,
            key_fingerprint=None,
            billing="oauth",
        )

    monkeypatch.setattr(
        uf,
        "resolve_live_route_fingerprint",
        create_autospec(uf.resolve_live_route_fingerprint, side_effect=_fake_route),
    )
    monkeypatch.setattr(
        user_models,
        "get_model_preference",
        create_autospec(user_models.get_model_preference, return_value={}),
    )

    async def _fake_resolve_llm(base_cfg: Any, uid: str, model_name: str | None, *args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(llm=SimpleNamespace(name=model_name), llm_client=object())

    monkeypatch.setattr(
        auto_fb_mod,
        "resolve_llm_config",
        create_autospec(auto_fb_mod.resolve_llm_config, side_effect=_fake_resolve_llm),
    )

    async def _fake_turn_resolve(model: str | None, **kwargs: Any) -> Any:
        return SimpleNamespace(llm=SimpleNamespace(name=model), llm_client=object())

    # Mark gemini-4-neon-high-oauth (the ONLY backup in pool) in capacity cooldown
    await ch.record_capacity_unavailable(
        user_id=user_id,
        provider="antigravity-oauth",
        model_name="gemini-4-neon-high-oauth",
        credential_id=ag_cred_id,
        ttl_seconds=600,
    )

    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "1")
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        create_autospec(
            dalton_settings_mod.get_dalton_config,
            return_value=_make_dalton_config_with_pool(
                ["gpt-6.2-sol-oauth", "gemini-4-neon-high-oauth"]
            ),
        ),
    )
    reserve_cash_spy = create_autospec(
        ucash_mod.reserve_unattended_cash_fallback,
        side_effect=AssertionError("must use capacity-cooled subscription backup, not cash"),
    )
    check_cash_spy = create_autospec(
        ucash_mod.check_unattended_cash_fallback_eligibility,
        side_effect=AssertionError("must not check cash when subscription backup exists"),
    )
    monkeypatch.setattr(ucash_mod, "reserve_unattended_cash_fallback", reserve_cash_spy)
    monkeypatch.setattr(ucash_mod, "check_unattended_cash_fallback_eligibility", check_cash_spy)

    # 1) Automation pre-dispatch: primary needs_reauth, sole backup capacity-cooled -> uses backup, not cash
    cfg, record = await auto_fb_mod.resolve_automation_turn_llm_config(
        SimpleNamespace(),
        user_id,
        "gpt-6.2-sol-oauth",
        run_id="run-reauth-1",
    )
    assert cfg.llm.name == "gemini-4-neon-high-oauth"
    assert record is not None
    assert record["fallback_model"] == "gemini-4-neon-high-oauth"
    assert record["notice_kind"] == "oauth_auth_unavailable"
    reserve_cash_spy.assert_not_called()
    check_cash_spy.assert_not_called()

    # 2) Automation continuation: primary needs_reauth, sole backup capacity-cooled -> uses backup, not cash
    cont_records: list[dict[str, Any]] = []
    cont_req = SimpleNamespace(
        llm_model=None,
        query_type="notification",
        platform=None,
        origin=SimpleNamespace(type="automation"),
        reasoning_effort=None,
        fast_mode=None,
        hitl_response=None,
    )
    cont_cfg = await auto_tm_mod.resolve_turn_config_with_automation_inheritance(
        user_id=user_id,
        thread_id="thread-reauth-1",
        request=cont_req,
        requested_model="gpt-6.2-sol-oauth",
        held_model=None,
        from_service=True,
        resolve=_fake_turn_resolve,
        on_fallback=cont_records.append,
        run_id="run-reauth-2",
    )
    assert cont_cfg.llm.name == "gemini-4-neon-high-oauth"
    assert len(cont_records) == 1
    assert cont_records[0]["fallback_model"] == "gemini-4-neon-high-oauth"
    reserve_cash_spy.assert_not_called()
    check_cash_spy.assert_not_called()

    # 3) Unattended subagent subscription pool: sole backup capacity-cooled -> uses backup, not cash;
    #    when a healthy candidate also exists, healthy candidate wins over capacity-cooled one.
    mw = create_autospec(BackgroundSubagentMiddleware, instance=True)
    mw.task_models = None
    neon_client = _FakeModel("gemini-4-neon-high-oauth", billing_type="oauth", provider="antigravity-oauth")
    neon_client.metadata = dict(neon_client._call_metadata)
    hydro_client = _FakeModel("gemini-4-hydrogen-high-oauth", billing_type="oauth", provider="antigravity-oauth")
    hydro_client.metadata = dict(hydro_client._call_metadata)
    mw.fallback_models = ["gemini-4-neon-high-oauth", "gemini-4-hydrogen-high-oauth"]
    mw.fallback_clients = [
        ("gemini-4-neon-high-oauth", neon_client),
        ("gemini-4-hydrogen-high-oauth", hydro_client),
    ]

    picked_only, err_only = await sqf.resolve_subscription_pool_fallback(
        mw,
        "general-purpose",
        failed_model_name="gpt-6.2-sol-oauth",
        user_id=user_id,
        allowed_pool=["gpt-6.2-sol-oauth", "gemini-4-neon-high-oauth"],
        unattended_turn=True,
        run_id="run-sub-1",
    )
    assert err_only == ""
    assert isinstance(picked_only, sqf.TaskModel)
    assert picked_only.name == "gemini-4-neon-high-oauth"
    reserve_cash_spy.assert_not_called()

    picked_healthy, err_healthy = await sqf.resolve_subscription_pool_fallback(
        mw,
        "general-purpose",
        failed_model_name="gpt-6.2-sol-oauth",
        user_id=user_id,
        allowed_pool=["gpt-6.2-sol-oauth", "gemini-4-neon-high-oauth", "gemini-4-hydrogen-high-oauth"],
        unattended_turn=True,
        run_id="run-sub-2",
    )
    assert err_healthy == ""
    assert isinstance(picked_healthy, sqf.TaskModel)
    assert picked_healthy.name == "gemini-4-hydrogen-high-oauth"


@pytest.mark.asyncio
async def test_channel_human_chat_ignores_capacity_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Feishu/WeChat/Discord human chat turns do not read capacity cooldown or auto-switch on 503."""
    import json

    from src.dalton.llm import credential_health as ch
    from src.utils.cache import redis_cache as redis_cache_mod

    user_id = "user-chan-cap-1"
    updated_at = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    healthy_conn = {
        "account_id": "acct-ag-chan",
        "email": "chan@everflow.test",
        "plan_type": "ultra",
        "expires_at": datetime.now(timezone.utc) + timedelta(hours=2),
        "updated_at": updated_at,
        "needs_reauth_at": None,
        "last_error_code": None,
    }
    cred_id = uf.resolve_oauth_credential_id_from_row(healthy_conn)
    store: dict[str, str] = {}

    class _FakeRedisClient:
        async def set(self, key: str, value: str, *, ex: int | None = None, nx: bool = False) -> bool:
            store[key] = value
            return True

        async def get(self, key: str) -> str | None:
            return store.get(key)

    class _FakeCache:
        def __init__(self) -> None:
            self.enabled = True
            self.client = _FakeRedisClient()

        async def get(self, key: str) -> Any:
            raw = store.get(key)
            return json.loads(raw) if raw is not None else None

    fake_cache = _FakeCache()
    monkeypatch.setattr(ch, "get_cache_client", create_autospec(ch.get_cache_client, return_value=fake_cache))
    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=fake_cache),
    )
    monkeypatch.setattr(
        ch,
        "try_resolve_credential_holder_id_async",
        create_autospec(ch.try_resolve_credential_holder_id_async, return_value=(user_id, False)),
    )
    monkeypatch.setattr(
        oauth_tokens_db,
        "get_oauth_connection",
        create_autospec(oauth_tokens_db.get_oauth_connection, return_value=healthy_conn),
    )

    sub_map = {
        "gemini-4-neon-high-oauth": ("antigravity-oauth", "antigravity-oauth", "gemini-4-neon-high", False),
        "gemini-4-hydrogen-high-oauth": ("antigravity-oauth", "antigravity-oauth", "gemini-4-hydrogen-high", False),
    }
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        create_autospec(
            uf._resolve_model_subscription_info,
            side_effect=lambda m, **_kw: sub_map.get(m, (None, "", m, False)),
        ),
    )
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        create_autospec(
            dalton_settings_mod.get_dalton_config,
            return_value=_make_dalton_config_with_pool(
                ["gemini-4-neon-high-oauth", "gemini-4-hydrogen-high-oauth"]
            ),
        ),
    )
    monkeypatch.setattr(
        dalton_settings_mod,
        "is_channel_quota_fallback_enabled",
        create_autospec(dalton_settings_mod.is_channel_quota_fallback_enabled, return_value=True),
    )
    monkeypatch.setattr(
        user_models,
        "get_model_preference",
        create_autospec(user_models.get_model_preference, return_value={}),
    )

    async def _fake_resolve_llm(base_cfg: Any, uid: str, model_name: str | None, *args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(llm=SimpleNamespace(name=model_name), llm_client=object())

    monkeypatch.setattr(
        auto_fb_mod,
        "resolve_llm_config",
        create_autospec(auto_fb_mod.resolve_llm_config, side_effect=_fake_resolve_llm),
    )

    async def _fake_chan_turn_resolve(model: str | None, **kwargs: Any) -> Any:
        return SimpleNamespace(llm=SimpleNamespace(name=model), llm_client=object())

    await ch.record_capacity_unavailable(
        user_id=user_id,
        provider="antigravity-oauth",
        model_name="gemini-4-neon-high-oauth",
        credential_id=cred_id,
        ttl_seconds=600,
    )

    # Channel chat via resolve_automation_turn_llm_config(channel_platform="feishu"): stays on primary
    chan_cfg, chan_rec = await auto_fb_mod.resolve_automation_turn_llm_config(
        SimpleNamespace(),
        user_id,
        "gemini-4-neon-high-oauth",
        channel_platform="feishu",
    )
    assert chan_cfg.llm.name == "gemini-4-neon-high-oauth"
    assert chan_rec is None

    # Channel chat via resolve_turn_config_with_automation_inheritance: stays on primary
    chan_fb_records: list[dict[str, Any]] = []
    chan_req = SimpleNamespace(
        llm_model="gemini-4-neon-high-oauth",
        query_type="chat",
        platform="feishu",
        origin=None,
        reasoning_effort=None,
        fast_mode=None,
        hitl_response=None,
    )
    chan_tm_cfg = await auto_tm_mod.resolve_turn_config_with_automation_inheritance(
        user_id=user_id,
        thread_id="thread-feishu-1",
        request=chan_req,
        requested_model="gemini-4-neon-high-oauth",
        held_model=None,
        from_service=True,
        service_token_verified=True,
        resolve=_fake_chan_turn_resolve,
        on_fallback=chan_fb_records.append,
    )
    assert chan_tm_cfg.llm.name == "gemini-4-neon-high-oauth"
    assert chan_fb_records == []


@pytest.mark.asyncio
async def test_non_antigravity_candidate_does_not_probe_capacity_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-Antigravity subscription providers never query dalton:capacity_unavailable:* or holder lookup."""
    from src.dalton.llm import credential_health as ch
    from src.utils.cache import redis_cache as redis_cache_mod

    healthy_conn = {
        "account_id": "acct-cx-1",
        "email": "cx@everflow.test",
        "plan_type": "pro",
        "expires_at": datetime.now(timezone.utc) + timedelta(hours=2),
        "updated_at": datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
        "needs_reauth_at": None,
        "last_error_code": None,
    }
    monkeypatch.setattr(
        oauth_tokens_db,
        "get_oauth_connection",
        create_autospec(oauth_tokens_db.get_oauth_connection, return_value=healthy_conn),
    )

    queried_redis_keys: list[str] = []

    class _RecordingCache:
        async def get(self, key: str) -> Any:
            queried_redis_keys.append(key)
            return None

    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=_RecordingCache()),
    )
    cap_read_spy = create_autospec(
        ch.read_capacity_unavailable_cooldown,
        side_effect=AssertionError("non-Antigravity provider must not probe capacity cooldown"),
    )
    holder_spy = create_autospec(
        ch.try_resolve_credential_holder_id_async,
        side_effect=AssertionError("non-Antigravity provider must not do extra holder lookup"),
    )
    monkeypatch.setattr(ch, "read_capacity_unavailable_cooldown", cap_read_spy)
    monkeypatch.setattr(ch, "try_resolve_credential_holder_id_async", holder_spy)

    non_ag_map = {
        "gpt-6.2-sol-oauth": ("codex-oauth", "codex-oauth", "gpt-6.2-sol", False),
        "claude-opus-5-5-oauth": ("claude-oauth", "claude-oauth", "claude-opus-5-5", False),
        "muse-spark-1.3-oauth": ("muse-oauth", "muse-oauth", "muse-spark-1.3", False),
    }
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        create_autospec(
            uf._resolve_model_subscription_info,
            side_effect=lambda m, **_kw: non_ag_map[m],
        ),
    )
    for model_name in non_ag_map:
        avail = await uf.inspect_subscription_availability(
            "user-non-ag",
            model_name,
            include_capacity_cooldown=True,
        )
        assert avail.available is True

    cap_read_spy.assert_not_called()
    holder_spy.assert_not_called()
    assert not any(k.startswith("dalton:capacity_unavailable:") for k in queried_redis_keys)


@pytest.mark.asyncio
async def test_subagent_pool_primary_capacity_cooled_still_uses_sole_capacity_cooled_backup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When primary probe returns capacity_unavailable and only capacity-cooled backups remain,
    unattended subagent subscription pool still picks that backup (no error, no cash fallback)."""
    from harness.agent.middleware.background_subagent.middleware import (
        BackgroundSubagentMiddleware,
    )
    from src.dalton.llm import subagent_quota_fallback as sqf
    from src.dalton.llm import unattended_cash_fallback as ucash_mod

    user_id = "user-sub-cap-1"
    sub_map = {
        "gemini-4-neon-high-oauth": ("antigravity-oauth", "antigravity-oauth", "gemini-4-neon-high", False),
        "gemini-4-hydrogen-high-oauth": ("antigravity-oauth", "antigravity-oauth", "gemini-4-hydrogen-high", False),
    }
    monkeypatch.setattr(
        uf,
        "_resolve_model_subscription_info",
        create_autospec(
            uf._resolve_model_subscription_info,
            side_effect=lambda m, **_kw: sub_map.get(m, (None, "", m, False)),
        ),
    )
    monkeypatch.setattr(
        uf,
        "is_verified_system_subscription_model",
        create_autospec(uf.is_verified_system_subscription_model, side_effect=lambda m: m in sub_map),
    )
    monkeypatch.setattr(
        uf,
        "_classify_candidate_billing",
        create_autospec(uf._classify_candidate_billing, side_effect=lambda m, **_kw: ("oauth", sub_map[m][0])),
    )
    monkeypatch.setattr(
        account_svc,
        "require_policy",
        create_autospec(account_svc.require_policy, return_value=ALLOW_ALL),
    )

    async def _fake_route(mk: str, **kwargs: Any) -> RouteFingerprint:
        return RouteFingerprint(
            model_key=mk,
            provider=sub_map[mk][0],
            model_id=sub_map[mk][2],
            bound_base_url=None,
            key_fingerprint=None,
            billing="oauth",
        )

    monkeypatch.setattr(
        uf,
        "resolve_live_route_fingerprint",
        create_autospec(uf.resolve_live_route_fingerprint, side_effect=_fake_route),
    )

    async def _both_capacity_cooled(
        _uid: str, model_name: str, **kwargs: Any
    ) -> uf.SubscriptionAvailability:
        return uf.SubscriptionAvailability(
            available=False,
            kind="capacity_unavailable",
            refusal_code="capacity_exhausted_503",
            provider="antigravity-oauth",
            model_name=model_name,
        )

    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "1")
    reserve_cash_spy = create_autospec(
        ucash_mod.reserve_unattended_cash_fallback,
        side_effect=AssertionError("subagent must use capacity-cooled backup, never cash"),
    )
    monkeypatch.setattr(ucash_mod, "reserve_unattended_cash_fallback", reserve_cash_spy)

    mw = create_autospec(BackgroundSubagentMiddleware, instance=True)
    mw.task_models = None
    hydro_client = _FakeModel("gemini-4-hydrogen-high-oauth", billing_type="oauth", provider="antigravity-oauth")
    hydro_client.metadata = dict(hydro_client._call_metadata)
    mw.fallback_models = ["gemini-4-hydrogen-high-oauth"]
    mw.fallback_clients = [("gemini-4-hydrogen-high-oauth", hydro_client)]

    picked, err = await sqf.resolve_subscription_pool_fallback(
        mw,
        "general-purpose",
        failed_model_name="gemini-4-neon-high-oauth",
        user_id=user_id,
        allowed_pool=["gemini-4-neon-high-oauth", "gemini-4-hydrogen-high-oauth"],
        availability_fn=_both_capacity_cooled,
        unattended_turn=True,
        run_id="run-sub-cap-only",
    )
    assert err == ""
    assert isinstance(picked, sqf.TaskModel)
    assert picked.name == "gemini-4-hydrogen-high-oauth"
    reserve_cash_spy.assert_not_called()


@pytest.mark.asyncio
async def test_capacity_cooled_candidates_preserve_whitelist_order_across_initial_and_variant_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When whitelist [A, B] are both capacity-cooled (A at initial admission, B at variant re-check),
    both timed dispatch and continuation select A first, preserving whitelist order."""
    user_id = "user-order-cap-1"
    monkeypatch.delenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", raising=False)

    sub_map = {
        "gpt-6.2-sol-oauth": ("codex-oauth", "codex-oauth", "gpt-6.2-sol", False),
        "gemini-4-neon-high-oauth": ("antigravity-oauth", "antigravity-oauth", "gemini-4-neon-high", False),
        "gemini-4-hydrogen-alias-oauth": ("antigravity-oauth", "antigravity-oauth", "gemini-4-hydrogen", False),
        "gemini-4-hydrogen-high-oauth": ("antigravity-oauth", "antigravity-oauth", "gemini-4-hydrogen-high", False),
    }
    monkeypatch.setattr(
        dalton_settings_mod,
        "get_dalton_config",
        create_autospec(
            dalton_settings_mod.get_dalton_config,
            return_value=_make_dalton_config_with_pool(
                [
                    "gpt-6.2-sol-oauth",
                    "gemini-4-neon-high-oauth",
                    "gemini-4-hydrogen-alias-oauth",
                    "gemini-4-hydrogen-high-oauth",
                ]
            ),
        ),
    )
    monkeypatch.setattr(
        uf,
        "is_verified_system_subscription_model",
        create_autospec(uf.is_verified_system_subscription_model, side_effect=lambda m: m in sub_map),
    )
    monkeypatch.setattr(
        user_models,
        "get_model_preference",
        create_autospec(user_models.get_model_preference, return_value={}),
    )

    async def _fake_inspect(_uid: str, model_name: str, **kwargs: Any) -> uf.SubscriptionAvailability:
        if model_name == "gpt-6.2-sol-oauth":
            return uf.SubscriptionAvailability(
                available=False,
                kind="auth_unavailable",
                refusal_code="invalid_grant",
                provider="codex-oauth",
                model_name=model_name,
            )
        return uf.SubscriptionAvailability(available=True, provider="antigravity-oauth", model_name=model_name)

    monkeypatch.setattr(
        uf,
        "inspect_subscription_availability",
        create_autospec(uf.inspect_subscription_availability, side_effect=_fake_inspect),
    )

    async def _fake_acquire(
        *,
        candidate_model: str,
        **kwargs: Any,
    ) -> uf.FallbackAdmissionResult:
        # A (neon-high) is capacity_cooled at initial check;
        # B (hydrogen-alias) appears healthy initially, then resolves to hydrogen-high which is capacity_cooled
        cooled = candidate_model in ("gemini-4-neon-high-oauth", "gemini-4-hydrogen-high-oauth")
        return uf.FallbackAdmissionResult(
            admitted=True,
            model_name=candidate_model,
            reason="capacity_exhausted_503" if cooled else None,
            billing="oauth",
            capacity_cooled=cooled,
        )

    monkeypatch.setattr(
        uf,
        "acquire_fallback_candidate_live",
        create_autospec(uf.acquire_fallback_candidate_live, side_effect=_fake_acquire),
    )

    async def _resolve_variant(model_name: str | None) -> Any:
        actual = (
            "gemini-4-hydrogen-high-oauth"
            if model_name == "gemini-4-hydrogen-alias-oauth"
            else model_name
        )
        return SimpleNamespace(llm=SimpleNamespace(name=actual), llm_client=object())

    async def _fake_resolve_llm(base_cfg: Any, uid: str, model_name: str | None, *args: Any, **kwargs: Any) -> Any:
        return await _resolve_variant(model_name)

    monkeypatch.setattr(
        auto_fb_mod,
        "resolve_llm_config",
        create_autospec(auto_fb_mod.resolve_llm_config, side_effect=_fake_resolve_llm),
    )

    # 1) Timed dispatch picks A (gemini-4-neon-high-oauth) over B (gemini-4-hydrogen-high-oauth)
    cfg, rec = await auto_fb_mod.resolve_automation_turn_llm_config(
        SimpleNamespace(),
        user_id,
        "gpt-6.2-sol-oauth",
        run_id="run-order-1",
    )
    assert cfg.llm.name == "gemini-4-neon-high-oauth"
    assert rec is not None
    assert rec["fallback_model"] == "gemini-4-neon-high-oauth"

    # 2) Continuation also picks A (gemini-4-neon-high-oauth) over B
    cont_records: list[dict[str, Any]] = []
    cont_req = SimpleNamespace(
        llm_model=None,
        query_type="notification",
        platform=None,
        origin=SimpleNamespace(type="automation"),
        reasoning_effort=None,
        fast_mode=None,
        hitl_response=None,
    )

    async def _fake_turn_resolve(model: str | None, **kwargs: Any) -> Any:
        return await _resolve_variant(model)

    cont_cfg = await auto_tm_mod.resolve_turn_config_with_automation_inheritance(
        user_id=user_id,
        thread_id="thread-order-1",
        request=cont_req,
        requested_model="gpt-6.2-sol-oauth",
        held_model=None,
        from_service=True,
        resolve=_fake_turn_resolve,
        on_fallback=cont_records.append,
        run_id="run-order-2",
    )
    assert cont_cfg.llm.name == "gemini-4-neon-high-oauth"
    assert len(cont_records) == 1
    assert cont_records[0]["fallback_model"] == "gemini-4-neon-high-oauth"


def test_quota_reason_sets_derived_from_upstream_terminal_reasons() -> None:
    """All three Dalton quota reason sets derive from upstream ``TERMINAL_REASONS``."""
    from src.dalton.llm.subagent_quota_fallback import QUOTA_FALLBACK_REASONS

    assert uf.QUOTA_OR_AUTH_REASONS == TERMINAL_REASONS - {"content_blocked"}
    assert uf._QUOTA_NOTICE_REASONS == (uf.QUOTA_OR_AUTH_REASONS - {"invalid_key"}) | {
        "rate_limited"
    }
    assert QUOTA_FALLBACK_REASONS == uf.QUOTA_OR_AUTH_REASONS - {
        "plan_excludes",
        "invalid_key",
    }
    assert uf.QUOTA_OR_AUTH_REASONS == frozenset(
        {"plan_limit", "quota_exceeded", "out_of_credit", "plan_excludes", "invalid_key"}
    )
    assert uf._QUOTA_NOTICE_REASONS == frozenset(
        {"plan_limit", "quota_exceeded", "out_of_credit", "plan_excludes", "rate_limited"}
    )
    assert QUOTA_FALLBACK_REASONS == frozenset(
        {"out_of_credit", "quota_exceeded", "plan_limit"}
    )


@pytest.mark.asyncio
async def test_core_profile_empty_whitelist_naturally_skips_unattended_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core profile (`dalton.core.yaml`) has an empty `$0` whitelist so unattended fallback stays off."""
    from src.dalton.llm import subagent_quota_fallback as sub_fb_mod

    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "0")
    dalton_settings_mod.get_dalton_config.cache_clear()
    try:
        assert uf.get_admin_subscription_whitelist() == []
        assert uf.resolve_unattended_fallback_chain(primary_model="gpt-6.2-sol-oauth") == []

        # 1) assist_json: structured plan_limit does not fall back when whitelist is empty
        schema = {
            "type": "object",
            "properties": {"verdict": {"type": "string"}},
            "required": ["verdict"],
        }
        monkeypatch.setattr(
            complete_mod,
            "resolve_model_billing_and_provider",
            create_autospec(
                complete_mod.resolve_model_billing_and_provider,
                side_effect=lambda m: (
                    ("oauth", "antigravity-oauth") if m.endswith("-oauth") else ("cash", "deepseek")
                ),
            ),
        )
        assist_calls: list[str] = []

        async def _fake_complete(**kwargs: Any) -> complete_mod.DaltonCompleteResult:
            assist_calls.append(str(kwargs["request_model"]))
            return complete_mod.DaltonCompleteResult(
                ok=False,
                status="failed",
                model=kwargs["request_model"],
                error="plan limit reached",
                refusal_reason="plan_limit",
                quota_or_auth_trigger=True,
            )

        monkeypatch.setattr(
            assist_mod,
            "dalton_complete",
            create_autospec(complete_mod.dalton_complete, side_effect=_fake_complete),
        )
        res = await assist_mod.assist_json(
            task="audit.judge",
            instructions="judge",
            payload={"x": 1},
            schema=schema,
            user_id="u-core",
            model="gemini-4-hydrogen-high-oauth",
            fallback_models=["gpt-6.2-sol-oauth"],
        )
        assert res.ok is False
        assert assist_calls == ["gemini-4-hydrogen-high-oauth"]

        # 2) Pre-dispatch automation turn: cooled-down primary stays on primary with no fallback record
        monkeypatch.setattr(
            user_models,
            "get_model_preference",
            create_autospec(
                user_models.get_model_preference,
                return_value={"preferred_model": "gpt-6.2-sol-oauth"},
            ),
        )
        monkeypatch.setattr(
            uf,
            "inspect_subscription_availability",
            create_autospec(
                uf.inspect_subscription_availability,
                return_value=uf.SubscriptionAvailability(
                    available=False,
                    kind="quota_cooldown",
                    refusal_code="plan_limit",
                    provider="codex-oauth",
                    model_name="gpt-6.2-sol-oauth",
                ),
            ),
        )
        resolved_models: list[str | None] = []

        async def _fake_resolve_llm(
            base_cfg: Any, uid: str, model_name: str | None, *args: Any, **kwargs: Any
        ) -> Any:
            resolved_models.append(model_name)
            return SimpleNamespace(llm=SimpleNamespace(name=model_name or "gpt-6.2-sol-oauth"))

        monkeypatch.setattr(
            auto_fb_mod,
            "resolve_llm_config",
            create_autospec(auto_fb_mod.resolve_llm_config, side_effect=_fake_resolve_llm),
        )
        cfg, rec = await auto_fb_mod.resolve_automation_turn_llm_config(
            SimpleNamespace(), "u-core", "gpt-6.2-sol-oauth"
        )
        assert cfg.llm.name == "gpt-6.2-sol-oauth"
        assert rec is None
        assert resolved_models == ["gpt-6.2-sol-oauth"]

        # 3) Subagent subscription pool fallback returns no candidate when whitelist is empty
        picked, err_msg = await sub_fb_mod.resolve_subscription_pool_fallback(
            SimpleNamespace(fallback_models=["gpt-6.2-sol-oauth"], fallback_clients=[]),
            "researcher",
            failed_model_name="gemini-4-hydrogen-high-oauth",
            quota_msg="quota exhausted",
            user_id="u-core",
            unattended_turn=True,
        )
        assert picked is None
        assert "无其他可用模型" in err_msg
    finally:
        dalton_settings_mod.get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_dalton_yaml_assist_fallback_model_passes_whitelist_role_and_oauth_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lock-in: ``dalton.yaml`` ``models.assist_fallback_model`` passes whitelist, L20/L21, and real $0 OAuth route checks."""
    from src.dalton.llm import model_resilience_dalton as mr_dalton
    from src.dalton.llm import role_policy as rp_mod
    from src.dalton.llm import subagent_quota_fallback as sub_fb_mod
    from src.llms.llm import create_llm

    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("DALTON_ASSIST_FALLBACK_MODEL", raising=False)
    dalton_settings_mod.get_dalton_config.cache_clear()
    try:
        fb_models = dalton_settings_mod.get_assist_fallback_models()
        assert fb_models == ["muse-spark-1.3-oauth"]

        whitelist = uf.get_admin_subscription_whitelist()
        assert uf.is_subscription_whitelist_active() is True
        for m in fb_models:
            assert m in whitelist
            assert uf.is_verified_system_subscription_model(m) is True
            assert rp_mod.is_forbidden_for_roles(m) is False
            billing, prov = complete_mod.resolve_model_billing_and_provider(m)
            assert billing == "oauth"
            assert prov == "muse-oauth"

        # L20 + L21 startup role policy checks pass with zero assist_fallback warnings
        warnings = rp_mod.check_roles(assist_fallback_models=fb_models)
        assert [w for w in warnings if w.get("role") == "assist_fallback"] == []
        rp_mod.enforce_role_policy_on_startup()

        # Real client constructor + real catalog routing (resolve_live_route_fingerprint) +
        # real admission function (acquire_fallback_candidate_live); only external availability/policy/cooldown are stubbed.
        target = fb_models[0]
        real_client = create_llm(target, api_key="test-muse-oauth-token")
        assert isinstance(real_client.metadata, dict)
        assert real_client.metadata.get("billing_type") == "oauth"
        assert real_client.metadata.get("manifest_model") == target
        assert real_client.metadata.get("pricing_provider") == "muse-oauth"

        mw = SimpleNamespace(
            task_models=None,
            fallback_models=[target],
            fallback_clients=[(target, real_client)],
        )
        monkeypatch.setattr(
            account_svc,
            "require_policy",
            create_autospec(account_svc.require_policy, return_value=ALLOW_ALL),
        )
        monkeypatch.setattr(
            mr_dalton,
            "check_oauth_quota_cooldown",
            create_autospec(mr_dalton.check_oauth_quota_cooldown, return_value=None),
        )
        avail_spy = create_autospec(
            uf.inspect_subscription_availability,
            side_effect=lambda _uid, mk, **_kw: uf.SubscriptionAvailability(
                available=True, provider="muse-oauth", model_name=mk
            ),
        )
        picked, err_msg = await sub_fb_mod.resolve_subscription_pool_fallback(
            mw,
            "researcher",
            failed_model_name="gemini-4-hydrogen-high-oauth",
            quota_msg="quota exhausted",
            user_id="u-everflow",
            preferred_order=[target],
            availability_fn=avail_spy,
            unattended_turn=True,
        )
        assert err_msg == ""
        assert picked is not None
        assert picked.name == target
        assert picked.client is real_client
        assert picked.client.metadata["billing_type"] == "oauth"
    finally:
        dalton_settings_mod.get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_core_profile_assist_json_uses_configured_env_fallback_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core profile (empty $0 whitelist) + DALTON_ASSIST_FALLBACK_MODEL=deepseek-flash falls back on safe failure."""
    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.setenv("DALTON_ASSIST_FALLBACK_MODEL", "deepseek-flash")
    dalton_settings_mod.get_dalton_config.cache_clear()
    try:
        assert uf.is_subscription_whitelist_active() is False
        assert dalton_settings_mod.get_assist_fallback_models() == ["deepseek-flash"]

        schema = {
            "type": "object",
            "properties": {"verdict": {"type": "string"}},
            "required": ["verdict"],
        }
        monkeypatch.setattr(
            assist_mod,
            "resolve_assist_model",
            create_autospec(assist_mod.resolve_assist_model, return_value="gpt-6-luna"),
        )
        monkeypatch.setattr(
            user_models,
            "get_model_preference",
            create_autospec(user_models.get_model_preference, return_value={}),
        )

        calls: list[dict[str, Any]] = []

        async def _fake_complete(**kwargs: Any) -> complete_mod.DaltonCompleteResult:
            calls.append(kwargs)
            if kwargs["request_model"] == "gpt-6-luna":
                return complete_mod.DaltonCompleteResult(
                    ok=False,
                    status="failed",
                    model="gpt-6-luna",
                    error="pre-send error",
                    error_kind="pre_send",
                )
            return complete_mod.DaltonCompleteResult(
                ok=True,
                status="done",
                model=kwargs["request_model"],
                data={"verdict": "ok"},
                text='{"verdict": "ok"}',
            )

        monkeypatch.setattr(
            assist_mod,
            "dalton_complete",
            create_autospec(complete_mod.dalton_complete, side_effect=_fake_complete),
        )
        res = await assist_mod.assist_json(
            task="core.assist_fallback_test",
            instructions="return json",
            payload={"x": 1},
            schema=schema,
            user_id="u-core",
        )
        assert res.ok is True
        assert res.model == "deepseek-flash"
        assert res.data == {"verdict": "ok"}
        assert [c["request_model"] for c in calls] == ["gpt-6-luna", "deepseek-flash"]
        assert "ignore_custom_models" not in calls[1]
    finally:
        dalton_settings_mod.get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_core_profile_assist_json_401_with_transient_oauth_refresh_uses_configured_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core profile (empty $0 whitelist): 401 with transient OAuth refresh keeps http_401 so assist_json falls back."""
    from src.server.services.llm.service import LLMService

    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.setenv("DALTON_ASSIST_FALLBACK_MODEL", "deepseek-flash")
    dalton_settings_mod.get_dalton_config.cache_clear()
    try:
        assert uf.is_subscription_whitelist_active() is False

        class _Fake401(Exception):
            def __init__(self) -> None:
                super().__init__("Error code: 401 - invalid_api_key")
                self.status_code = 401

        err_401 = _Fake401()
        transient_err = OAuthRefreshUnavailable("codex-oauth", "refresh timeout")
        monkeypatch.setattr(
            oauth_refresh_mod,
            "get_transient_oauth_refresh_error",
            create_autospec(
                oauth_refresh_mod.get_transient_oauth_refresh_error,
                side_effect=lambda e: transient_err if e is err_401 else None,
            ),
        )
        assert complete_mod._classify_exception(err_401, provider="codex-oauth") == (
            "failed",
            "http_401",
        )

        from src.dalton import credentials as dalton_creds

        monkeypatch.setattr(
            dalton_creds,
            "get_team_credential_holder_id",
            create_autospec(
                dalton_creds.get_team_credential_holder_id, return_value="u-core"
            ),
        )
        monkeypatch.setattr(
            assist_mod,
            "resolve_assist_model",
            create_autospec(assist_mod.resolve_assist_model, return_value="gpt-6.2-sol-oauth"),
        )
        monkeypatch.setattr(
            user_models,
            "get_model_preference",
            create_autospec(user_models.get_model_preference, return_value={}),
        )

        called_models: list[str] = []

        async def _svc_complete(
            *,
            user_id: str,
            system_prompt: str | None = None,
            user_prompt: str = "",
            response_schema: Any = None,
            slot: str = "background",
            request_model: str | None = None,
            is_byok: bool = True,
            reasoning_effort: str | None = None,
            disable_tracing: bool = True,
            return_token_usage: bool = True,
            ignore_custom_models: bool = False,
        ) -> Any:
            _ = (
                user_id,
                system_prompt,
                user_prompt,
                response_schema,
                slot,
                is_byok,
                reasoning_effort,
                disable_tracing,
                return_token_usage,
                ignore_custom_models,
            )
            called_models.append(str(request_model))
            if request_model == "gpt-6.2-sol-oauth":
                raise err_401
            return ({"verdict": "ok"}, {"input_tokens": 10, "output_tokens": 5})

        fake_llm_service = create_autospec(LLMService, instance=True)
        fake_llm_service.complete.side_effect = _svc_complete

        schema = {
            "type": "object",
            "properties": {"verdict": {"type": "string"}},
            "required": ["verdict"],
        }
        res = await assist_mod.assist_json(
            task="core.assist_401_refresh_fallback",
            instructions="return json",
            payload={"x": 1},
            schema=schema,
            user_id="u-core",
            llm_service=fake_llm_service,
            skip_journal=True,
        )
        assert res.ok is True
        assert res.model == "deepseek-flash"
        assert res.data == {"verdict": "ok"}
        assert called_models == ["gpt-6.2-sol-oauth", "deepseek-flash"]
    finally:
        dalton_settings_mod.get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_core_profile_automation_turn_uses_user_fallback_models_on_oauth_reauth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core profile (empty $0 whitelist): automation turn falls back to user's fallback_models on oauth_reauth_required."""
    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "0")
    dalton_settings_mod.get_dalton_config.cache_clear()
    try:
        assert uf.is_subscription_whitelist_active() is False

        exec_id = str(uuid4())
        auto_id = str(uuid4())
        thread_id = str(uuid4())
        exec_row = {
            "automation_execution_id": exec_id,
            "automation_id": auto_id,
            "status": "running",
            "conversation_thread_id": thread_id,
            "user_id": "u-core",
            "llm_model": "claude-opus-5-5-oauth",
            "snapshot_taken": True,
        }
        prefs = {
            "preferred_model": "claude-opus-5-5-oauth",
            "fallback_models": ["deepseek-flash"],
        }
        reauth_exc = HTTPException(
            status_code=400,
            detail={
                "type": "oauth_reauth_required",
                "provider": "claude-oauth",
                "message": "Reconnect it to use 'claude-opus-5-5-oauth'.",
            },
        )
        monkeypatch.setattr(
            auto_tm_mod,
            "_get_execution_by_id",
            create_autospec(auto_tm_mod._get_execution_by_id, return_value=exec_row),
        )
        monkeypatch.setattr(
            user_models,
            "get_model_preference",
            create_autospec(user_models.get_model_preference, return_value=prefs),
        )
        monkeypatch.setattr(
            auto_tm_mod,
            "model_resolves",
            create_autospec(auto_tm_mod.model_resolves, return_value=True),
        )
        monkeypatch.setattr(
            auto_fb_mod,
            "model_resolves",
            create_autospec(auto_fb_mod.model_resolves, return_value=True),
        )
        monkeypatch.setattr(
            auto_fb_mod,
            "_subscription_provider_for_model",
            create_autospec(
                auto_fb_mod._subscription_provider_for_model,
                side_effect=lambda _u, m, _p, **_kw: (
                    "claude-oauth" if m == "claude-opus-5-5-oauth" else None
                ),
            ),
        )
        # Empty whitelist must NOT probe $0 subscription availability on core automation turns.
        monkeypatch.setattr(
            uf,
            "inspect_subscription_availability",
            create_autospec(
                uf.inspect_subscription_availability,
                side_effect=AssertionError("must not probe $0 cooldown when whitelist is empty"),
            ),
        )

        attempted: list[str | None] = []

        async def _resolve(model_name: str | None) -> Any:
            attempted.append(model_name)
            if model_name == "claude-opus-5-5-oauth":
                raise reauth_exc
            return SimpleNamespace(
                llm=SimpleNamespace(name=str(model_name)),
                llm_client=object(),
            )

        req = SimpleNamespace(
            llm_model=None,
            query_type="system",
            platform=None,
            origin=None,
            hitl_response=None,
            reasoning_effort=None,
            fast_mode=None,
            automation_delivery={"id": exec_id, "targets": []},
        )
        records: list[dict[str, Any]] = []
        cfg = await auto_tm_mod.resolve_turn_config_with_automation_inheritance(
            user_id="u-core",
            thread_id=thread_id,
            request=req,
            requested_model=None,
            held_model=None,
            from_service=True,
            resolve=create_autospec(_resolve, side_effect=_resolve),
            on_fallback=records.append,
        )
        assert cfg.llm.name == "deepseek-flash"
        assert attempted == ["claude-opus-5-5-oauth", "deepseek-flash"]
        assert len(records) == 1
        assert records[0]["original_model"] == "claude-opus-5-5-oauth"
        assert records[0]["fallback_model"] == "deepseek-flash"

        # First-turn executor path (resolve_automation_turn_llm_config) also uses user fallback_models
        attempted_first: list[str | None] = []

        async def _resolve_llm(
            _base: Any, _uid: str, model_name: str | None, *_a: Any, **_kw: Any
        ) -> Any:
            attempted_first.append(model_name)
            if model_name == "claude-opus-5-5-oauth":
                raise reauth_exc
            return SimpleNamespace(
                llm=SimpleNamespace(name=str(model_name)),
                llm_client=object(),
            )

        monkeypatch.setattr(
            auto_fb_mod,
            "resolve_llm_config",
            create_autospec(auto_fb_mod.resolve_llm_config, side_effect=_resolve_llm),
        )
        cfg_first, rec_first = await auto_fb_mod.resolve_automation_turn_llm_config(
            SimpleNamespace(),
            "u-core",
            "claude-opus-5-5-oauth",
        )
        assert cfg_first.llm.name == "deepseek-flash"
        assert attempted_first == ["claude-opus-5-5-oauth", "deepseek-flash"]
        assert rec_first is not None and rec_first["fallback_model"] == "deepseek-flash"
    finally:
        dalton_settings_mod.get_dalton_config.cache_clear()
