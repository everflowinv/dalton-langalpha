"""Data-guard unit tests for compile-time display_name and visible normalization."""

from __future__ import annotations

from collections import defaultdict
from unittest.mock import patch

import pytest

from src.dalton.llm.antigravity_series import derive_catalog_model_display_name
from src.dalton.llm.unattended_fallback import _resolve_model_display_name
from src.dalton.services.team_model_catalog.compiled import compile_catalog_from_payload
from src.llms.llm import LLM
from src.server.services.llm.subagents import card_model


@pytest.mark.parametrize("oauth_sync_enabled", [True, False])
def test_factory_compiled_catalog_display_name_and_visible_guard(oauth_sync_enabled: bool):
    compiled = compile_catalog_from_payload(
        None,
        oauth_sync_enabled=oauth_sync_enabled,
        from_db=False,
    )
    mc = compiled.model_config
    assert mc.llm_config, "compiled catalog must not be empty"

    by_provider: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for key, entry in mc.llm_config.items():
        assert isinstance(entry, dict)
        # visible must be normalized to an actual bool (never None / int / missing)
        assert type(entry.get("visible")) is bool, f"{key}: visible is {entry.get('visible')!r}"
        # display_name must be a non-empty stripped string
        dn = entry.get("display_name")
        assert isinstance(dn, str) and dn.strip() and dn == dn.strip(), (
            f"{key}: invalid display_name {dn!r}"
        )
        provider = str(entry.get("provider") or "")
        by_provider[provider].append((key, dn))

    # Display names must be unique within each provider
    for provider, pairs in by_provider.items():
        seen: dict[str, str] = {}
        for key, dn in pairs:
            assert dn not in seen, (
                f"duplicate display_name {dn!r} under provider {provider!r}: {seen[dn]!r} and {key!r}"
            )
            seen[dn] = key

    # Every listed model in get_model_metadata() (backing GET /api/v1/models) carries display_name
    metadata = mc.get_model_metadata()
    assert metadata
    for key, meta in metadata.items():
        assert isinstance(meta.get("display_name"), str) and meta["display_name"].strip(), (
            f"get_model_metadata() missing display_name for {key!r}"
        )


def test_factory_compiled_expected_display_names():
    compiled = compile_catalog_from_payload(None, oauth_sync_enabled=True, from_db=False)
    cfg = compiled.model_config.llm_config

    # Antigravity reasoning-tier variants use "<Series> · <Effort>"
    assert cfg["gemini-4-carbon-low-oauth"]["display_name"] == "Gemini 4 Carbon · Low"
    assert cfg["gemini-4-carbon-medium-oauth"]["display_name"] == "Gemini 4 Carbon · Medium"
    assert cfg["gemini-4-carbon-high-oauth"]["display_name"] == "Gemini 4 Carbon · High"
    assert cfg["gemini-4-hydrogen-xhigh-oauth"]["display_name"] == "Gemini 4 Hydrogen · Extra High"
    assert cfg["gemini-4-neon-xhigh-oauth"]["display_name"] == "Gemini 4 Neon · Extra High"
    assert cfg["claude-opus-5-5-medium-oauth"]["display_name"] == "Claude Opus 5.5 · Medium"
    assert cfg["claude-sonnet-5-5-high-oauth"]["display_name"] == "Claude Sonnet 5.5 · High"
    assert cfg["gemini-2.5-pro-oauth"]["display_name"] == "Gemini 2.5 Pro"
    assert cfg["gemini-2.5-pro-oauth"]["visible"] is False

    # Muse visible & hidden
    assert cfg["muse-wonder-full-1.0-oauth"]["display_name"] == "Muse Wonder Full 1.0"
    assert cfg["muse-wonder-1.0-oauth"]["display_name"] == "Muse Wonder 1.0"
    assert cfg["muse-spark-1.3-oauth"]["display_name"] == "Muse Spark 1.3"
    assert cfg["muse-ember-1.0-oauth"]["display_name"] == "Muse Ember 1.0"
    assert (
        cfg["muse-spark-1.3-contributor-oauth"]["display_name"]
        == "Muse Spark 1.3 Contributor"
    )

    # GLM coding plan variants inherit base model display_name across providers
    assert cfg["glm-5.3-plan"]["display_name"] == "GLM-5.3"
    assert cfg["glm-5.3-flash-plan"]["display_name"] == "GLM-5.3 Flash"
    assert cfg["glm-5.4-plan"]["display_name"] == "GLM-5.4"

    # xAI grok-build-0.1 stays distinct from grok-build under the same provider
    assert cfg["grok-build"]["display_name"] == "Grok Build"
    assert cfg["grok-build-0.1"]["display_name"] == "Grok Build 0.1"


def test_compile_preserves_missing_visible_and_derives_blank_or_key_display_name():
    upstream_models = {
        "base-a": {
            "provider": "openai",
            "model_id": "base-a",
            "display_name": "Base A",
            "visible": True,
        },
        "no-vis-model": {
            "provider": "openai",
            "model_id": "no-vis-model",
        },
        "gemini-4-carbon-low-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-4-carbon-low",
            "visible": True,
        },
    }
    upstream_providers = {
        "provider_config": {
            "openai": {"display_name": "OpenAI", "sdk": "openai", "access_type": "api_key"},
            "antigravity-oauth": {
                "display_name": "Google Antigravity",
                "sdk": "antigravity",
                "access_type": "oauth",
            },
            "muse-oauth": {
                "display_name": "Muse",
                "sdk": "muse",
                "access_type": "oauth",
            },
        },
        "models": {},
    }
    compiled = compile_catalog_from_payload(
        {
            "models": {
                "muse-ember-1.1-oauth": {
                    "provider": "muse-oauth",
                    "model_id": "muse-ember-1.1",
                    "display_name": "muse-ember-1.1-oauth",
                    "visible": True,
                },
                "acme-fast-2.0": {
                    "provider": "openai",
                    "model_id": "acme-fast-2.0",
                    "display_name": "",
                    "visible": True,
                },
            },
            "series_overrides": {"gemini-4-carbon": {"display_name": "Carbon Custom"}},
        },
        oauth_sync_enabled=True,
        native_overlay_override={},
        upstream_models_override=upstream_models,
        upstream_providers_override=upstream_providers,
        from_db=False,
    )
    cfg = compiled.model_config.llm_config
    # Missing visible is NOT force-written to False (keeps each reader's original default)
    assert "visible" not in cfg["no-vis-model"]
    assert cfg["no-vis-model"]["display_name"] == "No Vis Model"
    assert cfg["gemini-4-carbon-low-oauth"]["visible"] is True
    assert cfg["gemini-4-carbon-low-oauth"]["display_name"] == "Carbon Custom · Low"
    # Team-added entries whose display_name is blank or equals the raw key derive human-readable names
    assert cfg["muse-ember-1.1-oauth"]["display_name"] == "Muse Ember 1.1"
    assert cfg["acme-fast-2.0"]["display_name"] == "Acme Fast 2.0"


def test_derive_catalog_model_display_name_pure_same_provider_guard():
    llm_cfg = {
        "grok-build": {
            "provider": "xai",
            "model_id": "grok-build-0.1",
            "display_name": "Grok Build",
        },
        "grok-build-0.1": {
            "provider": "xai",
            "model_id": "grok-build-0.1",
        },
        "grok-build-alt": {
            "provider": "xai",
            "model_id": "grok-build",
        },
    }
    # Same-provider entry must not collide with sibling display_name
    assert (
        derive_catalog_model_display_name("grok-build-0.1", llm_cfg["grok-build-0.1"], llm_cfg)
        == "Grok Build 0.1"
    )
    assert (
        derive_catalog_model_display_name("grok-build-alt", llm_cfg["grok-build-alt"], llm_cfg)
        == "Grok Build Alt"
    )


def test_card_model_and_channel_notice_preserve_pre_refactor_payload_and_compiled_names():
    compiled = compile_catalog_from_payload(None, oauth_sync_enabled=True, from_db=False)
    mc = compiled.model_config
    with patch.object(LLM, "get_model_config", autospec=True, return_value=mc):
        # Derived display names keep pre-refactor card_model payloads (series name / inherited base name).
        assert card_model({}, None, "gemini-4-carbon-low-oauth") == {
            "id": "gemini-4-carbon-low-oauth",
            "provider": "antigravity-oauth",
            "effort": "low",
            "display_name": "Gemini 4 Carbon",
        }
        assert card_model({}, None, "glm-5.3-plan") == {
            "id": "glm-5.3-plan",
            "provider": "z-ai-cn-coding",
            "effort": "low",
            "display_name": "GLM-5.3",
        }
        # Visible entries with an authored display_name omit display_name on card_model.
        assert card_model({}, None, "muse-spark-1.3-oauth") == {
            "id": "muse-spark-1.3-oauth",
            "provider": "muse-oauth",
            "effort": "high",
        }
        # Hidden compiled entries are absent from /api/v1/models, so card_model attaches display_name.
        assert card_model({}, None, "gemini-2.5-pro-oauth") == {
            "id": "gemini-2.5-pro-oauth",
            "provider": "antigravity-oauth",
            "effort": "medium",
            "display_name": "Gemini 2.5 Pro",
        }
        assert _resolve_model_display_name("gemini-4-hydrogen-high-oauth") == (
            "Gemini 4 Hydrogen · High"
        )
        assert _resolve_model_display_name("grok-build-0.1") == "Grok Build 0.1"


def test_cross_provider_inheritance_skips_key_placeholder_name() -> None:
    """A base entry whose stored name equals its own key does not leak that key to dependents."""
    from src.dalton.llm.antigravity_series import derive_catalog_model_display_name

    llm_config = {
        "acme-fast": {"provider": "acme", "model_id": "acme-fast", "display_name": "acme-fast"},
        "acme-fast-plan": {"provider": "acme-plan", "model_id": "acme-fast"},
    }
    name = derive_catalog_model_display_name("acme-fast-plan", llm_config["acme-fast-plan"], llm_config)
    assert name != "acme-fast"
    assert name == derive_catalog_model_display_name("acme-fast", {"provider": "acme", "model_id": "acme-fast"}, llm_config)


@pytest.mark.parametrize("oauth_sync_enabled", [True, False])
def test_factory_compiled_catalog_notional_pricing_and_ref_guard(oauth_sync_enabled: bool) -> None:
    """Data guard: every factory subscription model resolves notional pricing, every
    ``notional_ref`` targets an existing model with cash pricing, and ``model_view``
    matches ``notional_price_index`` (same producer)."""
    from src.dalton.llm.notional_pricing import resolve_notional_card

    compiled = compile_catalog_from_payload(
        None,
        oauth_sync_enabled=oauth_sync_enabled,
        from_db=False,
    )
    mc = compiled.model_config
    assert compiled.model_view
    assert set(compiled.model_view.keys()) == set(mc.llm_config.keys())

    sub_count = 0
    ref_count = 0
    for key, entry in mc.llm_config.items():
        assert isinstance(entry, dict)
        view = compiled.model_view[key]
        prov = str(entry.get("provider") or "").strip() or None
        mid = str(entry.get("model_id") or key).strip()

        if view["billing"] == "subscription":
            sub_count += 1
            # 1) Every factory subscription model resolves a non-empty notional pricing card
            assert isinstance(view["notional_pricing"], dict) and view["notional_pricing"], (
                f"subscription model {key!r} failed to resolve notional_pricing"
            )
            # 2) model_view notional_pricing equals billing notional_price_index lookup
            billing_card = resolve_notional_card(
                key,
                pricing_model_id=mid,
                pricing_provider=prov,
                index=compiled.notional_price_index,
                model_config=mc,
            )
            assert view["notional_pricing"] == billing_card, (
                f"model_view notional_pricing diverged from notional_price_index for {key!r}"
            )
        else:
            assert view["notional_pricing"] is None
            assert view["notional_from"] is None

        # 3) Every notional_ref in factory metadata points to an existing model with cash pricing
        meta = compiled.dalton_meta.get(key) or {}
        ref = meta.get("notional_ref")
        if ref:
            ref_count += 1
            ref_key = str(ref).strip()
            assert ref_key in mc.llm_config, (
                f"{key!r} notional_ref {ref_key!r} does not exist in compiled llm_config"
            )
            ref_view = compiled.model_view.get(ref_key)
            assert isinstance(ref_view, dict) and isinstance(ref_view.get("pricing"), dict) and ref_view["pricing"], (
                f"{key!r} notional_ref {ref_key!r} has no cash pricing card in compiled model_view"
            )

    assert sub_count > 0
    assert ref_count > 0
