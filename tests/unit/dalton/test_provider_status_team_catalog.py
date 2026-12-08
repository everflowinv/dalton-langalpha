"""Acceptance & unit tests for Step 1: unified catalog entry across provider_status and helpers."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton.database import team_model_catalog as tmc_db
from src.dalton.llm import complete as complete_mod
from src.dalton.llm import model_prefs as model_prefs_mod
from src.dalton.llm import providers as providers_mod
from src.dalton.llm.providers.xai_grok import client as xai_client_mod
from src.dalton.services import provider_status as ps_mod
from src.dalton.services.team_model_catalog import compiled as compiled_mod
from src.dalton.services.team_model_catalog import transport as transport_mod
from src.llms.llm import LLM


def _build_team_compiled_catalog() -> compiled_mod.CompiledCatalog:
    """Compile a real catalog with a team-added provider variant + model and hidden factory models."""
    payload = compiled_mod.empty_catalog_payload()
    payload["providers"] = {
        "provider_variants": {
            "openai": {
                "openai-team-relay": {
                    "display_name": "Team Relay",
                    "access_type": "api_key",
                    "sdk": "openai",
                    "base_url": "https://relay.example.invalid/v1",
                }
            }
        }
    }
    payload["models"] = {
        "team-relay-pro": {
            "provider": "openai-team-relay",
            "model_id": "team-relay-pro",
            "display_name": "Team Relay Pro",
            "visible": True,
        },
        # Hide the preferred factory probe model for xai (grok-4.7) while other xai models stay visible.
        "grok-4.7": {"visible": False},
        # Hide the only factory model for deepseek (deepseek-flash).
        "deepseek-flash": {"visible": False},
    }
    return compiled_mod.compile_catalog_from_payload(
        payload,
        revision=42,
        oauth_sync_enabled=True,
        from_db=True,
    )


def _stub_provider_status_io(
    monkeypatch: pytest.MonkeyPatch,
    compiled: compiled_mod.CompiledCatalog,
    *,
    byok_keys: dict[str, str] | None = None,
    has_variant_binding: bool = False,
) -> tuple[Any, Any]:
    from src.server.database import api_keys as api_keys_db
    from src.server.database import oauth_tokens as oauth_tokens_db

    monkeypatch.setattr(
        compiled_mod,
        "get_compiled_catalog_async",
        create_autospec(compiled_mod.get_compiled_catalog_async, return_value=compiled),
    )
    monkeypatch.setattr(
        ps_mod,
        "get_disabled_providers",
        create_autospec(ps_mod.get_disabled_providers, return_value=set()),
    )
    monkeypatch.setattr(
        ps_mod,
        "_fetch_usage_stats_24h",
        create_autospec(ps_mod._fetch_usage_stats_24h, return_value={}),
    )
    monkeypatch.setattr(
        ps_mod,
        "list_recent_provider_events",
        create_autospec(ps_mod.list_recent_provider_events, return_value=[]),
    )
    monkeypatch.setattr(
        ps_mod,
        "count_provider_errors_24h",
        create_autospec(ps_mod.count_provider_errors_24h, return_value=0),
    )
    monkeypatch.setattr(
        ps_mod,
        "record_provider_event",
        create_autospec(ps_mod.record_provider_event, return_value=None),
    )
    monkeypatch.setattr(
        ps_mod,
        "explain_model_availability",
        create_autospec(ps_mod.explain_model_availability, return_value={}),
    )
    monkeypatch.setattr(
        model_prefs_mod,
        "resolve_dalton_assist_model",
        create_autospec(model_prefs_mod.resolve_dalton_assist_model, return_value=None),
    )
    monkeypatch.setattr(
        model_prefs_mod,
        "resolve_dalton_assist_fallback_models",
        create_autospec(model_prefs_mod.resolve_dalton_assist_fallback_models, return_value=[]),
    )
    monkeypatch.setattr(
        model_prefs_mod,
        "resolve_dalton_reviewer_models",
        create_autospec(model_prefs_mod.resolve_dalton_reviewer_models, return_value=[]),
    )
    byok_spy = create_autospec(
        api_keys_db.get_user_api_keys,
        return_value={
            "byok_enabled": bool(byok_keys),
            "keys": dict(byok_keys or {}),
            "base_urls": {},
        },
    )
    monkeypatch.setattr(api_keys_db, "get_user_api_keys", byok_spy)
    monkeypatch.setattr(
        oauth_tokens_db,
        "get_oauth_connection",
        create_autospec(oauth_tokens_db.get_oauth_connection, return_value=None),
    )
    binding_spy = create_autospec(
        transport_mod.has_valid_catalog_variant_binding_async,
        return_value=has_variant_binding,
    )
    monkeypatch.setattr(
        transport_mod,
        "has_valid_catalog_variant_binding_async",
        binding_spy,
    )
    return byok_spy, binding_spy


@pytest.mark.asyncio
async def test_provider_status_lists_team_variant_model_and_probe_skips_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Team adds a provider variant + model and hides factory models -> status lists new model & probe skips hidden."""
    compiled = _build_team_compiled_catalog()
    _stub_provider_status_io(monkeypatch, compiled)

    # 1. Provider status lists the team-added provider variant and its new model,
    #    and never selects hidden factory models as default_probe_model.
    status = await ps_mod.get_providers_status(user_id="u-1")
    by_provider = {row["provider"]: row for row in status["providers"]}

    assert "openai-team-relay" in by_provider
    assert by_provider["openai-team-relay"]["default_probe_model"] == "team-relay-pro"

    assert by_provider["xai"]["default_probe_model"] != "grok-4.7"
    assert by_provider["xai"]["default_probe_model"] is not None

    assert by_provider["deepseek"]["default_probe_model"] is None

    # 2. probe_provider probes the team-added provider variant's new model,
    #    skips hidden grok-4.7 on xai, and returns model_not_found when all models are hidden.
    import src.server.services.llm.clients as llm_clients_mod
    from harness.config.agent import CredentialSource
    from src.server.services.llm.user_models import ModelSource

    probed_models: list[str] = []

    async def _fake_resolve_client(
        user_id: str,
        model: str,
        *,
        is_byok: bool = True,
        allow_platform_fallback: bool = True,
        **kwargs: Any,
    ) -> Any:
        probed_models.append(model)
        return llm_clients_mod.ResolvedClient(
            object(),
            ModelSource.SYSTEM,
            CredentialSource.PLATFORM,
        )

    async def _fake_complete(**kwargs: Any) -> complete_mod.DaltonCompleteResult:
        return complete_mod.DaltonCompleteResult(
            ok=True,
            status="done",
            text="PONG",
            usage={},
            cash_usd=Decimal("0"),
            notional_usd=Decimal("0"),
        )

    monkeypatch.setattr(
        llm_clients_mod,
        "resolve_model_client",
        create_autospec(llm_clients_mod.resolve_model_client, side_effect=_fake_resolve_client),
    )
    monkeypatch.setattr(
        complete_mod,
        "dalton_complete",
        create_autospec(complete_mod.dalton_complete, side_effect=_fake_complete),
    )

    res_new = await ps_mod.probe_provider("openai-team-relay", user_id="u-1")
    assert res_new["ok"] is True
    assert res_new["model"] == "team-relay-pro"

    res_xai = await ps_mod.probe_provider("xai", user_id="u-1")
    assert res_xai["ok"] is True
    assert res_xai["model"] != "grok-4.7"
    assert res_xai["model"] in compiled.model_config.llm_config

    res_deepseek = await ps_mod.probe_provider("deepseek", user_id="u-1")
    assert res_deepseek["ok"] is False
    assert res_deepseek["error_kind"] == "model_not_found"
    assert res_deepseek["model"] is None

    assert probed_models == ["team-relay-pro", res_xai["model"]]


@pytest.mark.asyncio
async def test_provider_status_catalog_variant_configured_uses_team_binding_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catalog-defined variant configured=True with team binding only; False with only parent BYOK/env."""
    compiled = _build_team_compiled_catalog()

    # 1. Only valid team binding (no user BYOK, no env var) -> configured=True
    monkeypatch.delenv("OPENAI_TEAM_RELAY_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    byok_spy, binding_spy = _stub_provider_status_io(
        monkeypatch, compiled, byok_keys={}, has_variant_binding=True
    )

    status_bound = await ps_mod.get_providers_status(user_id="u-1")
    row_bound = next(p for p in status_bound["providers"] if p["provider"] == "openai-team-relay")
    assert row_bound["configured"] is True

    # 2. Only parent provider personal BYOK key (+ env var), no team binding -> configured=False
    monkeypatch.setenv("OPENAI_TEAM_RELAY_API_KEY", "should-be-ignored")
    byok_spy.return_value = {
        "byok_enabled": True,
        "keys": {"openai": "sk-parent-personal-key"},
        "base_urls": {},
    }
    binding_spy.return_value = False

    status_unbound = await ps_mod.get_providers_status(user_id="u-1")
    row_unbound = next(
        p for p in status_unbound["providers"] if p["provider"] == "openai-team-relay"
    )
    assert row_unbound["configured"] is False


def test_catalog_entry_hot_path_readers_never_call_get_catalog_head_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hot-path sync readers read in-memory compiled catalog and never call get_catalog_head_sync."""
    compiled = _build_team_compiled_catalog()
    head_sync_spy = create_autospec(
        tmc_db.get_catalog_head_sync,
        side_effect=AssertionError("hot-path reader must not query DB synchronously"),
    )
    monkeypatch.setattr(tmc_db, "get_catalog_head_sync", head_sync_spy)
    monkeypatch.setattr(
        tmc_db,
        "is_conversation_db_pool_open",
        create_autospec(tmc_db.is_conversation_db_pool_open, return_value=True),
    )

    # 1. Warm in-memory cache
    cached_no_io_spy = create_autospec(
        compiled_mod.get_cached_compiled_catalog_no_io, return_value=compiled
    )
    disabled_spy = create_autospec(
        providers_mod.get_disabled_providers, return_value={"openai"}
    )
    monkeypatch.setattr(compiled_mod, "get_cached_compiled_catalog_no_io", cached_no_io_spy)
    monkeypatch.setattr(providers_mod, "get_disabled_providers", disabled_spy)

    assert xai_client_mod.resolve_xai_supports_reasoning_effort("grok-4.7-oauth") is True
    assert xai_client_mod.resolve_xai_supports_reasoning_effort("grok-unknown-no-entry") is True
    with pytest.raises(providers_mod.ProviderDisabledError):
        providers_mod.ensure_provider_enabled("openai-team-relay")

    # 2. Cold in-memory cache -> falls back to get_compiled_catalog_sync(allow_db=False), still no DB
    cached_no_io_spy.return_value = None
    disabled_spy.return_value = {"deepseek"}

    assert xai_client_mod.resolve_xai_supports_reasoning_effort("grok-4.7-build-fast-oauth") is False
    providers_mod.ensure_provider_enabled("xai")

    head_sync_spy.assert_not_called()


def test_catalog_entry_sync_readers_honor_compiled_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify A4 (model_prefs), A5 (providers), A6 (xai_grok), A7 (complete), A9 (switch_model_refs) read compiled catalog."""
    from scripts.dalton.ops import switch_model_refs

    payload = compiled_mod.empty_catalog_payload()
    payload["providers"] = {
        "provider_variants": {
            "openai": {
                "openai-team-relay": {
                    "display_name": "Team Relay",
                    "access_type": "api_key",
                    "sdk": "openai",
                    "base_url": "https://relay.example.invalid/v1",
                }
            }
        }
    }
    payload["models"] = {
        "team-relay-pro": {
            "provider": "openai-team-relay",
            "model_id": "team-relay-pro",
            "visible": True,
        },
        "grok-4.7-oauth": {
            "supports_reasoning_effort": False,
        },
        "team-sub-model-oauth": {
            "provider": "xai-oauth",
            "model_id": "team-sub-model-raw",
            "visible": True,
        },
    }
    payload["dalton_meta"] = {
        "team-sub-model-oauth": {
            "family": "xai-grok",
            "billing": "subscription",
            "notional_pricing": {"input": 3.0, "output": 15.0, "cached_input": 0.3},
        }
    }
    compiled = compiled_mod.compile_catalog_from_payload(
        payload,
        revision=77,
        oauth_sync_enabled=True,
        from_db=True,
    )

    monkeypatch.setattr(
        LLM,
        "get_model_config",
        classmethod(lambda cls: compiled.model_config),
    )
    monkeypatch.setattr(LLM, "_model_config", None)
    monkeypatch.setattr(
        compiled_mod,
        "get_cached_compiled_catalog_no_io",
        create_autospec(compiled_mod.get_cached_compiled_catalog_no_io, return_value=compiled),
    )
    monkeypatch.setattr(
        compiled_mod,
        "get_compiled_catalog_sync",
        create_autospec(compiled_mod.get_compiled_catalog_sync, return_value=compiled),
    )

    # A4: _build_catalog_model_set(None) sees team-added model via in-memory compiled catalog
    assert "team-relay-pro" in model_prefs_mod._build_catalog_model_set(None)

    # A5: ensure_provider_enabled resolves parent_provider via in-memory compiled catalog even when LLM._model_config is None
    monkeypatch.setattr(
        providers_mod,
        "get_disabled_providers",
        create_autospec(providers_mod.get_disabled_providers, return_value={"openai"}),
    )
    with pytest.raises(providers_mod.ProviderDisabledError):
        providers_mod.ensure_provider_enabled("openai-team-relay")

    # A6: resolve_xai_supports_reasoning_effort honors team catalog override
    assert xai_client_mod.resolve_xai_supports_reasoning_effort("grok-4.7-oauth") is False

    # A7: compute_call_costs_detailed resolves team-added subscription model notional price by (provider, model_id)
    cash_usd, notional_usd, pricing_failed, _ = complete_mod.compute_call_costs_detailed(
        "team-sub-model-oauth",
        "oauth",
        {
            "input_tokens": 1_000_000,
            "output_tokens": 1_000_000,
            "pricing_provider": "xai-oauth",
            "pricing_model_id": "team-sub-model-raw",
        },
    )
    assert pricing_failed is False
    assert cash_usd == Decimal("0")
    assert notional_usd == Decimal("18.000000")

    # A9: switch_model_refs resolves team-added models through LLM.get_model_config()
    switch_model_refs.validate_target_models({"legacy-model": "team-relay-pro"})
