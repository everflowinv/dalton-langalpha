"""Unit tests for dynamic API model fallback (deployment credentials batch 4, step 4a).

Covers:
1. ``resolve_first_available_api_model()`` reuses ``resolve_cash_fallback_candidates()``
   ordering and deployment-level credentials, selecting the first configured pay-as-you-go
   API model in catalog order and returning ``None`` when no vendor key is configured.
2. ``agent_config.core.yaml`` clears ``llm.name`` and ``llm.background`` to empty strings
   and loads cleanly in Core profile.
3. Async default admission in ``src/server/services/llm/config.py``:
   - When deployment default is empty, ``resolve_llm_config`` picks the first runnable
     pay-as-you-go API model via ``has_cash_model_credentials()`` (honoring team-shared
     and personal BYOK as well as deployment keys) on the request copy only, BEFORE
     ``default_to_first_allowed`` allowlist fallback.
   - When the dynamic first choice is excluded by ``models.allowed``, or when the dynamic
     scan finds no pay-as-you-go API model (``config.llm is None``),
     ``default_to_first_allowed`` falls back to the first allowed runnable model.
   - Explicit non-empty deployment defaults (both ``api_key`` and OAuth) are never replaced.
   - ``system_default_models()`` returns empty defaults when deployment default is unset
     (no dynamic selection), ``deployment_serves_default()`` reports whether any catalog
     pay-as-you-go API model has deployment-level credentials when the deployment default
     is unset, and ``select_model()`` raises ``ValueError`` when still unset.
4. Catalog scan loads ``model_config`` once up front (constant head reads, zero when supplied).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest
import yaml
from fastapi import HTTPException

from harness.config.agent import AgentConfig, LLMConfig
from harness.config.core import (
    DaytonaConfig,
    FilesystemConfig,
    LoggingConfig,
    MCPConfig,
    SandboxConfig,
    SecurityConfig,
)
from harness.config.file_utils import clear_config_cache, load_yaml_config
from harness.config.loaders import load_from_dict
from src.config.models import PolicyLayer
from src.dalton import credentials as cred_mod
from src.dalton.llm import unattended_cash_fallback as ucf_mod
from src.dalton.llm.role_policy import clear_tool_capability_cache
from src.dalton.llm.unattended_cash_fallback import (
    resolve_cash_fallback_candidates,
    resolve_first_available_api_model,
)
from src.dalton.settings import get_dalton_config
from src.llms.llm import LLM as LLMFactory
from src.server.database import api_keys as db_api_keys
from src.server.services.llm import config as llm_config
from src.server.services.llm import user_models
from src.server.services.plugins import bundled as bundled_mod
from src.server.services.policy import ALLOW_ALL, Policy, merge

REPO_ROOT = Path(__file__).resolve().parents[3]


def _clear_all_provider_env_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    mc = LLMFactory.get_model_config()
    for info in (mc.flat_providers or {}).values():
        env_key = info.get("env_key") if isinstance(info, dict) else None
        if isinstance(env_key, str) and env_key:
            monkeypatch.delenv(env_key, raising=False)


def _set_profile(
    monkeypatch: pytest.MonkeyPatch,
    *,
    app_env: str | None,
    dalton_profile: str | None = None,
) -> None:
    if app_env is None:
        monkeypatch.delenv("APP_ENV", raising=False)
    else:
        monkeypatch.setenv("APP_ENV", app_env)
    if dalton_profile is None:
        monkeypatch.delenv("DALTON_PROFILE", raising=False)
    else:
        monkeypatch.setenv("DALTON_PROFILE", dalton_profile)
    clear_config_cache()
    get_dalton_config.cache_clear()
    clear_tool_capability_cache()


def _make_agent_config(llm: LLMConfig | None) -> AgentConfig:
    return AgentConfig(
        llm=llm,
        security=SecurityConfig(),
        logging=LoggingConfig(),
        sandbox=SandboxConfig(daytona=DaytonaConfig(api_key="test-key")),
        mcp=MCPConfig(),
        filesystem=FilesystemConfig(),
    )


def _mock_resolve_llm_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    policy: Policy = ALLOW_ALL,
    model_pref: dict | None = None,
    byok_keys_by_user: dict[str, dict[str, str]] | None = None,
    holder_id: str | None = None,
) -> None:
    """Stub DB/IO boundaries around ``resolve_llm_config`` with ``create_autospec``."""
    stored_by_user = byok_keys_by_user or {}

    async def _fake_is_byok_active(user_id: str) -> bool:
        eff_uid = cred_mod.credential_user_id(user_id)
        return bool(stored_by_user.get(eff_uid))

    async def _fake_get_byok_configs(
        user_id: str, providers: list[str]
    ) -> dict[str, dict[str, str | None]]:
        eff_uid = cred_mod.credential_user_id(user_id)
        user_keys = stored_by_user.get(eff_uid, {})
        return {
            p: {"api_key": user_keys[p], "base_url": None}
            for p in providers
            if user_keys.get(p)
        }

    monkeypatch.setattr(
        cred_mod,
        "get_team_credential_holder_id",
        create_autospec(cred_mod.get_team_credential_holder_id, return_value=holder_id),
    )
    monkeypatch.setattr(
        db_api_keys,
        "is_byok_active",
        create_autospec(db_api_keys.is_byok_active, side_effect=_fake_is_byok_active),
    )
    monkeypatch.setattr(
        db_api_keys,
        "get_byok_configs_for_providers",
        create_autospec(
            db_api_keys.get_byok_configs_for_providers,
            side_effect=_fake_get_byok_configs,
        ),
    )
    monkeypatch.setattr(
        llm_config,
        "require_policy",
        create_autospec(llm_config.require_policy, return_value=policy),
    )
    monkeypatch.setattr(
        user_models,
        "get_model_preference",
        create_autospec(user_models.get_model_preference, return_value=model_pref or {}),
    )
    monkeypatch.setattr(
        llm_config,
        "load_user_context",
        create_autospec(llm_config.load_user_context, return_value=None),
    )
    monkeypatch.setattr(
        llm_config,
        "read_user_subagents",
        create_autospec(llm_config.read_user_subagents, return_value=([], {}, ())),
    )
    monkeypatch.setattr(
        llm_config,
        "resolve_user_subagents",
        create_autospec(llm_config.resolve_user_subagents, return_value=None),
    )
    monkeypatch.setattr(
        llm_config,
        "gate_capabilities",
        create_autospec(llm_config.gate_capabilities, return_value=None),
    )
    monkeypatch.setattr(
        llm_config,
        "resolve_clients",
        create_autospec(llm_config.resolve_clients, return_value=None),
    )
    monkeypatch.setattr(
        bundled_mod,
        "bundled_agent_plans",
        create_autospec(bundled_mod.bundled_agent_plans, return_value=()),
    )


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch):
    _clear_all_provider_env_keys(monkeypatch)
    monkeypatch.setattr("src.config.settings.HOST_MODE", "oss")
    monkeypatch.delenv("DALTON_DISABLED_PROVIDERS", raising=False)
    get_dalton_config.cache_clear()
    clear_config_cache()
    clear_tool_capability_cache()
    yield
    get_dalton_config.cache_clear()
    clear_config_cache()
    clear_tool_capability_cache()


# ---------------------------------------------------------------------------
# 1. resolve_first_available_api_model
# ---------------------------------------------------------------------------


def test_resolve_first_available_api_model_picks_only_configured_vendor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When only one vendor's API key is configured, returns its first catalog cash API model."""
    mc = LLMFactory.get_model_config()
    expected_deepseek = next(
        m
        for m in resolve_cash_fallback_candidates(
            model_pref={"fallback_models": ()},
            model_config=mc,
            configured_models=(),
        )
        if (mc.get_model_config(m) or {}).get("provider") == "deepseek"
    )
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-test")

    assert resolve_first_available_api_model() == expected_deepseek


def test_resolve_first_available_api_model_follows_catalog_order_and_skips_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multiple configured vendors pick the earliest in catalog order; disabled vendors are skipped."""
    mc = LLMFactory.get_model_config()
    catalog_cands = resolve_cash_fallback_candidates(
        model_pref={"fallback_models": ()},
        model_config=mc,
        configured_models=(),
    )
    first_openai = next(
        m for m in catalog_cands if (mc.get_model_config(m) or {}).get("provider") == "openai"
    )
    first_deepseek = next(
        m for m in catalog_cands if (mc.get_model_config(m) or {}).get("provider") == "deepseek"
    )

    monkeypatch.setenv("OPENAI_API_KEY", "sk-oai-test")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-test")
    assert resolve_first_available_api_model() == first_openai

    monkeypatch.setenv("DALTON_DISABLED_PROVIDERS", "openai")
    get_dalton_config.cache_clear()
    assert resolve_first_available_api_model() == first_deepseek


def test_resolve_first_available_api_model_returns_none_when_unconfigured() -> None:
    """Returns None when no deployment-level API keys are configured."""
    assert resolve_first_available_api_model() is None


def test_resolve_first_available_api_model_reuses_cash_candidates_and_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Delegates candidate enumeration to resolve_cash_fallback_candidates and deployment creds helper."""
    cand_spy = create_autospec(
        resolve_cash_fallback_candidates,
        return_value=["gpt-6.1-terra", "deepseek-flash"],
    )
    cred_spy = create_autospec(
        ucf_mod._has_deployment_cash_model_credentials,
        side_effect=lambda model_name, *, model_config=None: model_name == "deepseek-flash",
    )
    monkeypatch.setattr(ucf_mod, "resolve_cash_fallback_candidates", cand_spy)
    monkeypatch.setattr(ucf_mod, "_has_deployment_cash_model_credentials", cred_spy)

    assert resolve_first_available_api_model() == "deepseek-flash"
    cand_spy.assert_called_once()
    assert cred_spy.call_count == 2


# ---------------------------------------------------------------------------
# 2. agent_config.core.yaml
# ---------------------------------------------------------------------------


def test_agent_config_core_yaml_clears_default_models_and_loads_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """agent_config.core.yaml sets llm.name and llm.background to empty strings and loads as llm=None."""
    raw = yaml.safe_load((REPO_ROOT / "agent_config.core.yaml").read_text(encoding="utf-8"))
    assert raw["llm"]["name"] == ""
    assert raw["llm"]["background"] == ""

    _set_profile(monkeypatch, app_env="core")
    merged = load_yaml_config(str(REPO_ROOT / "agent_config.yaml"), use_cache=False)
    cfg = load_from_dict(merged)
    assert cfg.llm is None


# ---------------------------------------------------------------------------
# 3. Default routing in src/server/services/llm/config.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dynamic_default_uses_team_shared_byok_credentials_when_deployment_default_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Team credential holder BYOK (Anthropic) with zero env keys selects that Anthropic model."""
    mc = LLMFactory.get_model_config()
    expected_anthropic = next(
        m
        for m in resolve_cash_fallback_candidates(
            model_pref={"fallback_models": ()},
            model_config=mc,
            configured_models=(),
        )
        if (mc.get_model_config(m) or {}).get("provider") == "anthropic"
    )

    _mock_resolve_llm_env(
        monkeypatch,
        byok_keys_by_user={"holder-1": {"anthropic": "sk-ant-team-shared"}},
        holder_id="holder-1",
    )

    base_cfg = _make_agent_config(None)
    resolved = await llm_config.resolve_llm_config(base_cfg, "member-1", None)

    assert resolved.llm is not None
    assert resolved.llm.name == expected_anthropic
    # Request-scoped copy only; global/base config stays untouched.
    assert base_cfg.llm is None


@pytest.mark.asyncio
async def test_dynamic_default_falls_back_through_policy_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the dynamic first choice is not in models.allowed, default_to_first_allowed picks an allowed runnable model."""
    mc = LLMFactory.get_model_config()
    catalog_cands = resolve_cash_fallback_candidates(
        model_pref={"fallback_models": ()},
        model_config=mc,
        configured_models=(),
    )
    first_anthropic = next(
        m for m in catalog_cands if (mc.get_model_config(m) or {}).get("provider") == "anthropic"
    )
    first_deepseek = next(
        m for m in catalog_cands if (mc.get_model_config(m) or {}).get("provider") == "deepseek"
    )
    assert catalog_cands.index(first_anthropic) < catalog_cands.index(first_deepseek)

    policy = merge(None, PolicyLayer.model_validate({"models": {"allowed": [first_deepseek]}}))
    _mock_resolve_llm_env(
        monkeypatch,
        policy=policy,
        byok_keys_by_user={
            "holder-1": {
                "anthropic": "sk-ant-team-shared",
                "deepseek": "sk-ds-team-shared",
            }
        },
        holder_id="holder-1",
    )

    base_cfg = _make_agent_config(None)
    resolved = await llm_config.resolve_llm_config(base_cfg, "member-1", None)

    assert resolved.llm is not None
    assert resolved.llm.name == first_deepseek
    assert base_cfg.llm is None


@pytest.mark.asyncio
async def test_allowlist_fallback_selects_holder_byok_model_when_no_cash_api_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no pay-as-you-go API credentials, default_to_first_allowed still runs when config.llm is None and picks a holder-BYOK allowed model."""
    mc = LLMFactory.get_model_config()
    coding_model = "kimi-k3.1-pro-coding"
    coding_provider = (mc.get_model_config(coding_model) or {}).get("provider")
    assert coding_provider == "moonshot-coding"
    assert ucf_mod.is_cash_catalog_model(coding_model, model_config=mc) is False

    policy = merge(None, PolicyLayer.model_validate({"models": {"allowed": [coding_model]}}))
    _mock_resolve_llm_env(
        monkeypatch,
        policy=policy,
        byok_keys_by_user={"holder-1": {coding_provider: "sk-kimi-coding-holder"}},
        holder_id="holder-1",
    )

    base_cfg = _make_agent_config(None)
    resolved = await llm_config.resolve_llm_config(base_cfg, "member-1", None)

    assert resolved.llm is not None
    assert resolved.llm.name == coding_model
    assert base_cfg.llm is None


def test_deployment_serves_default_when_deployment_default_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When deployment default is empty, deployment_serves_default checks deployment keys while system_default_models stays empty."""
    monkeypatch.setattr(
        llm_config,
        "deployment_llm",
        create_autospec(llm_config.deployment_llm, return_value=None),
    )

    # 1. No deployment keys -> False, GET /models defaults stay empty.
    assert llm_config.system_default_models() == {"default_model": "", "background_model": ""}
    assert llm_config.deployment_serves_default() is False

    # 2. Deployment API key present in oss mode -> True, GET /models defaults still empty.
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-deploy")
    assert llm_config.deployment_serves_default() is True
    assert llm_config.system_default_models() == {"default_model": "", "background_model": ""}

    # 3. Platform mode -> False even with env key (platform keys require a plan).
    monkeypatch.setattr("src.config.settings.HOST_MODE", "platform")
    assert llm_config.deployment_serves_default() is False


@pytest.mark.asyncio
async def test_explicit_api_key_deployment_default_is_kept_as_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-empty api_key deployment defaults are never swapped even when env only has another vendor."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-env-only")
    explicit_llm = LLMConfig(name="claude-opus-5-5", background="claude-sonnet-5-5")
    monkeypatch.setattr(
        llm_config,
        "deployment_llm",
        create_autospec(llm_config.deployment_llm, return_value=explicit_llm),
    )

    assert llm_config.system_default_models() == {
        "default_model": "claude-opus-5-5",
        "background_model": "claude-sonnet-5-5",
    }

    sel = llm_config.select_model(_make_agent_config(explicit_llm.model_copy()), {}, "primary", None)
    assert sel.effective_model == "claude-opus-5-5"

    # With holder Anthropic BYOK and another vendor's env key, explicit default still runs Anthropic.
    _mock_resolve_llm_env(
        monkeypatch,
        byok_keys_by_user={"holder-1": {"anthropic": "sk-ant-team-shared"}},
        holder_id="holder-1",
    )
    resolved = await llm_config.resolve_llm_config(
        _make_agent_config(explicit_llm.model_copy()), "member-1", None
    )
    assert resolved.llm is not None
    assert resolved.llm.name == "claude-opus-5-5"


@pytest.mark.asyncio
async def test_default_routing_unconfigured_raises_existing_model_required_and_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no API keys configured, callers get existing unconfigured-model errors."""
    monkeypatch.setattr(
        llm_config,
        "deployment_llm",
        create_autospec(llm_config.deployment_llm, return_value=None),
    )
    assert llm_config.system_default_models() == {"default_model": "", "background_model": ""}
    assert llm_config.deployment_serves_default() is False

    # select_model raises existing ValueError prompt (no dynamic selection in select_model)
    with pytest.raises(ValueError, match="No model configured"):
        llm_config.select_model(_make_agent_config(None), {}, "primary", None)

    # require_runnable_default raises existing 400 model_required HTTPException
    with pytest.raises(HTTPException) as exc_info:
        await llm_config.require_runnable_default(
            _make_agent_config(None),
            "user-1",
            {},
            "primary",
            None,
            saved_pref={},
            policy=SimpleNamespace(),
            permits=SimpleNamespace(),
            is_byok=True,
        )
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail["type"] == "model_required"
    assert exc_info.value.detail["link"]["url"] == "/settings?tab=model"

    # Full resolve_llm_config with no keys also raises 400 model_required
    _mock_resolve_llm_env(monkeypatch, byok_keys_by_user={})
    with pytest.raises(HTTPException) as full_exc:
        await llm_config.resolve_llm_config(_make_agent_config(None), "user-1", None)
    assert full_exc.value.status_code == 400
    assert full_exc.value.detail["type"] == "model_required"
    assert full_exc.value.detail["link"]["url"] == "/settings?tab=model"


def test_user_preference_and_request_model_take_priority_over_dynamic_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """User-selected preferred_model / preferred_background_model / request_model always win."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-only")

    # User saved preference overrides empty deployment default
    cfg_saved = _make_agent_config(None)
    sel_saved = llm_config.select_model(
        cfg_saved, {"preferred_model": "gpt-6.2-astra"}, "primary", None
    )
    assert sel_saved.effective_model == "gpt-6.2-astra"

    # Per-request model overrides both saved preference and deployment default
    cfg_req = _make_agent_config(LLMConfig(name="claude-opus-5-5"))
    sel_req = llm_config.select_model(
        cfg_req, {"preferred_model": "gpt-6.2-astra"}, "primary", "gemini-4-neon"
    )
    assert sel_req.effective_model == "gemini-4-neon"

    # Saved background preference wins for background slot
    cfg_bg = _make_agent_config(None)
    sel_bg = llm_config.select_model(
        cfg_bg,
        {"preferred_model": "gpt-6.2-astra", "preferred_background_model": "gpt-6-luna"},
        "background",
        None,
    )
    assert sel_bg.effective_model == "gpt-6-luna"


def test_everflow_oauth_deployment_defaults_are_unaffected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Everflow's OAuth deployment defaults are never overridden by API keys in env."""
    _set_profile(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-present")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oai-present")

    merged = load_yaml_config(str(REPO_ROOT / "agent_config.yaml"), use_cache=False)
    ef_cfg = load_from_dict(merged)
    assert ef_cfg.llm is not None
    assert ef_cfg.llm.name == "claude-opus-5-5-oauth"
    assert ef_cfg.llm.background == "gemini-4-neon-low-oauth"

    monkeypatch.setattr(
        llm_config,
        "deployment_llm",
        create_autospec(llm_config.deployment_llm, return_value=ef_cfg.llm),
    )
    assert llm_config.system_default_models() == {
        "default_model": "claude-opus-5-5-oauth",
        "background_model": "gemini-4-neon-low-oauth",
    }

    sel = llm_config.select_model(ef_cfg.model_copy(deep=True), {}, "primary", None)
    assert sel.effective_model == "claude-opus-5-5-oauth"


# ---------------------------------------------------------------------------
# 4. Catalog load count & system_default_models purity
# ---------------------------------------------------------------------------


def test_resolve_first_available_api_model_loads_catalog_once_not_per_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full candidate scan checks catalog revision in O(1) calls (zero when caller supplies catalog)."""
    from src.dalton.services.team_model_catalog import compiled as compiled_mod
    from src.dalton.services.team_model_catalog.compiled import compile_catalog_from_payload
    from src.dalton.services.team_model_catalog.constants import empty_catalog_payload

    head_spy = create_autospec(
        compiled_mod.current_catalog,
        spec_set=True,
        side_effect=compiled_mod.current_catalog,
    )
    monkeypatch.setattr(compiled_mod, "current_catalog", head_spy)

    # No API keys configured -> scans every visible catalog model, still O(1) catalog head reads.
    assert resolve_first_available_api_model() is None
    assert head_spy.call_count <= 2

    # When caller supplies already-loaded model_config + dalton_meta -> 0 catalog head reads.
    compiled = compile_catalog_from_payload(empty_catalog_payload(), revision=1)
    head_spy.reset_mock()
    assert (
        resolve_first_available_api_model(
            model_config=compiled.model_config,
            dalton_meta=compiled.dalton_meta,
        )
        is None
    )
    assert head_spy.call_count == 0


def test_system_default_models_never_invokes_dynamic_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """system_default_models returns empty defaults when unset and never runs dynamic selection."""
    real_resolve = ucf_mod.resolve_first_available_api_model
    resolve_spy = create_autospec(
        real_resolve,
        spec_set=True,
        side_effect=real_resolve,
    )
    monkeypatch.setattr(ucf_mod, "resolve_first_available_api_model", resolve_spy)

    orig_deployment_llm = llm_config.deployment_llm
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-only")

    # 1. Empty deployment default -> returns empty strings, never runs dynamic selection.
    monkeypatch.setattr(
        llm_config,
        "deployment_llm",
        create_autospec(orig_deployment_llm, return_value=None),
    )
    assert llm_config.system_default_models() == {
        "default_model": "",
        "background_model": "",
    }
    assert resolve_spy.call_count == 0

    # 2. Explicit api_key deployment default without its env key -> kept untouched.
    monkeypatch.setattr(
        llm_config,
        "deployment_llm",
        create_autospec(
            orig_deployment_llm,
            return_value=LLMConfig(name="claude-opus-5-5", background="claude-sonnet-5-5"),
        ),
    )
    assert llm_config.system_default_models() == {
        "default_model": "claude-opus-5-5",
        "background_model": "claude-sonnet-5-5",
    }
    assert resolve_spy.call_count == 0
