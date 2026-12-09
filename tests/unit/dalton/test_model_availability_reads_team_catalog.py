"""Availability and picker tests for team catalog integration (Step 4)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest

from src.dalton.database import team_model_catalog as tmc_db
from src.dalton.llm import role_policy
from src.dalton.services.team_model_catalog import compiled as compiled_mod
from src.llms.llm import LLM, ModelConfig
from src.server.services.llm import egress
from src.server.services.llm import provider_models as pm
from src.server.services.llm.provider_models import service as pm_service


def _compiled(llm_config: dict, providers: dict) -> SimpleNamespace:
    return SimpleNamespace(model_config=SimpleNamespace(llm_config=llm_config, flat_providers=providers))


class _FakeRedis:
    """Minimal in-memory Redis hash double for provider_models cache tests."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}

    async def hget(self, key: str, field: str) -> str | None:
        return self.hashes.get(key, {}).get(field)

    async def hset(self, key: str, field: str, value: str) -> int:
        self.hashes.setdefault(key, {})[field] = value
        return 1

    async def expire(self, key: str, ttl: int) -> bool:
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.hashes.pop(key, None) is not None else 0


def test_catalog_added_model_is_reported_and_catalog_hidden_model_is_not_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    providers = {"acme": {"access_type": "api_key", "env_key": "ACME_API_KEY"}}
    llm_config = {
        "acme-new": {"provider": "acme", "model_id": "acme-new"},
        "acme-old": {"provider": "acme", "model_id": "acme-old", "visible": False},
    }
    monkeypatch.setenv("ACME_API_KEY", "k")
    monkeypatch.setattr(
        compiled_mod,
        "get_compiled_catalog_async",
        create_autospec(
            compiled_mod.get_compiled_catalog_async,
            return_value=_compiled(llm_config, providers),
        ),
    )
    monkeypatch.setattr(
        role_policy, "get_disabled_providers", create_autospec(role_policy.get_disabled_providers, return_value=set())
    )
    monkeypatch.setattr(
        role_policy, "load_dalton_meta", create_autospec(role_policy.load_dalton_meta, return_value={})
    )

    report = asyncio.run(role_policy.explain_model_availability(user_id="u-1"))

    assert report["acme-new"]["available"] is True
    assert report["acme-old"]["available"] is False
    assert "hidden" in report["acme-old"]["reasons"]


def test_catalog_defined_provider_requires_team_credential_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    providers = {
        "openai": {"access_type": "api_key", "env_key": "OPENAI_API_KEY"},
        "team-relay": {
            "access_type": "api_key",
            "parent_provider": "openai",
            "catalog_defined": True,
            "own_api_key": True,
        },
    }
    llm_config = {
        "team-relay-pro": {
            "provider": "team-relay",
            "model_id": "relay-pro",
            "visible": True,
        },
    }
    # Parent env key must NOT satisfy a catalog-defined provider variant.
    monkeypatch.setenv("OPENAI_API_KEY", "parent-env-key")
    monkeypatch.setattr(
        compiled_mod,
        "get_compiled_catalog_async",
        create_autospec(
            compiled_mod.get_compiled_catalog_async,
            return_value=_compiled(llm_config, providers),
        ),
    )
    monkeypatch.setattr(
        role_policy, "get_disabled_providers", create_autospec(role_policy.get_disabled_providers, return_value=set())
    )
    monkeypatch.setattr(
        role_policy, "load_dalton_meta", create_autospec(role_policy.load_dalton_meta, return_value={})
    )

    # Without team credential -> api_key_missing
    creds_mock = create_autospec(tmc_db.list_catalog_provider_credentials, return_value={})
    monkeypatch.setattr(tmc_db, "list_catalog_provider_credentials", creds_mock)
    missing_report = asyncio.run(role_policy.explain_model_availability(user_id="u-1"))
    assert missing_report["team-relay-pro"]["available"] is False
    assert "api_key_missing" in missing_report["team-relay-pro"]["reasons"]

    # With team credential -> available
    creds_mock.return_value = {
        "team-relay": {"provider_slug": "team-relay", "key_fingerprint": "fp-1"}
    }
    ready_report = asyncio.run(role_policy.explain_model_availability(user_id="u-1"))
    assert ready_report["team-relay-pro"]["available"] is True
    assert ready_report["team-relay-pro"]["reasons"] == []


def test_team_hidden_models_excluded_from_picker_ready_and_others() -> None:
    mc = ModelConfig.from_compiled(
        manifest={
            "provider_config": {
                "muse-oauth": {"access_type": "oauth", "sdk": "openai"},
                "openai": {"access_type": "api_key", "sdk": "openai", "env_key": "OPENAI_API_KEY"},
            }
        },
        llm_config={
            "muse-ember-1.0-oauth": {
                "provider": "muse-oauth",
                "model_id": "muse-ember-1.0",
                "visible": False,
            },
            "muse-ember-1.1-oauth": {
                "provider": "muse-oauth",
                "model_id": "muse-ember-1.1",
                "visible": True,
            },
            "gpt-hidden": {
                "provider": "openai",
                "model_id": "gpt-hidden-id",
                "visible": False,
            },
            "gpt-visible": {
                "provider": "openai",
                "model_id": "gpt-visible-id",
                "visible": True,
            },
        },
        catalog_revision=3,
    )

    # Subscription provider: hidden muse-ember-1.0 appears in neither ready nor others.
    sub_res = pm.build_result(
        "muse-oauth",
        pm.OPENAI,
        [
            {"id": "muse-ember-1.0", "display_name": "Ember 1.0"},
            {"id": "muse-ember-1.1", "display_name": "Ember 1.1"},
            {"id": "muse-unlisted", "display_name": "Unlisted"},
        ],
        mc,
        fetched_at="t",
    )
    assert sub_res["status"] == "ok"
    assert sub_res["ready"] == ["muse-ember-1.1-oauth"]
    assert "muse-ember-1.0-oauth" not in sub_res["ready"]
    assert [m["id"] for m in sub_res["others"]] == ["muse-unlisted"]
    assert sub_res["total"] == 2

    # API-key provider: hidden gpt-hidden-id appears in neither ready nor others.
    api_res = pm.build_result(
        "openai",
        pm.OPENAI,
        [
            {"id": "gpt-hidden-id", "display_name": "Hidden"},
            {"id": "gpt-visible-id", "display_name": "Visible"},
            {"id": "gpt-extra", "display_name": "Extra"},
        ],
        mc,
        fetched_at="t",
    )
    assert api_res["status"] == "ok"
    assert api_res["ready"] == ["gpt-visible"]
    assert "gpt-hidden" not in api_res["ready"]
    assert [m["id"] for m in api_res["others"]] == ["gpt-extra"]
    assert api_res["total"] == 2


def test_openrouter_excludes_hidden_catalog_model_by_gateway_slug() -> None:
    mc = ModelConfig.from_compiled(
        manifest={
            "provider_config": {
                "anthropic": {"access_type": "api_key", "sdk": "anthropic", "env_key": "ANTHROPIC_API_KEY"},
                "openrouter": {"access_type": "api_key", "sdk": "openrouter", "env_key": "OPENROUTER_API_KEY"},
            }
        },
        llm_config={
            "claude-sonnet-5-5": {
                "provider": "anthropic",
                "model_id": "claude-sonnet-5-5",
                "visible": False,
            },
            "claude-haiku-5-5": {
                "provider": "anthropic",
                "model_id": "claude-haiku-5-5",
                "visible": True,
            },
        },
        catalog_revision=4,
    )

    models = [
        {"id": "anthropic/claude-sonnet-5.5", "display_name": "Claude Sonnet 5.5"},
        {"id": "anthropic/claude-haiku-5.5", "display_name": "Claude Haiku 5.5"},
        {"id": "anthropic/claude-sonnet-4.6", "display_name": "Claude Sonnet 4.6"},
    ]
    res = pm.build_result("openrouter", pm.OPENROUTER, models, mc, fetched_at="t")

    assert res["status"] == "ok"
    assert [m["id"] for m in res["others"]] == [
        "anthropic/claude-haiku-5.5",
        "anthropic/claude-sonnet-4.6",
    ]
    assert res["total"] == 2
    assert "anthropic/claude-sonnet-5.5" in (res.get("_listed_ids") or [])


def test_openrouter_hides_model_when_vendor_entry_hidden_but_plan_variant_visible() -> None:
    """A hidden vendor entry wins the slug over a visible plan variant (upstream order)."""
    mc = ModelConfig.from_compiled(
        manifest={
            "provider_config": {
                "z-ai": {"access_type": "api_key", "sdk": "openai", "env_key": "ZAI_API_KEY"},
                "z-ai-plan": {
                    "access_type": "coding_plan",
                    "sdk": "openai",
                    "env_key": "ZAI_PLAN_API_KEY",
                    "parent_provider": "z-ai",
                },
                "openrouter": {"access_type": "api_key", "sdk": "openrouter", "env_key": "OPENROUTER_API_KEY"},
            }
        },
        llm_config={
            "glm-5.4": {"provider": "z-ai", "model_id": "glm-5.4", "visible": False},
            "glm-5.4-plan": {"provider": "z-ai-plan", "model_id": "glm-5.4", "visible": True},
        },
        catalog_revision=5,
    )

    models = [{"id": "z-ai/glm-5.4", "display_name": "GLM 5.4"}, {"id": "z-ai/glm-4.9"}]
    res = pm.build_result("openrouter", pm.OPENROUTER, models, mc, fetched_at="t")

    assert [m["id"] for m in res["others"]] == ["z-ai/glm-4.9"]
    assert "z-ai/glm-5.4" in (res.get("_listed_ids") or [])


@pytest.mark.asyncio
async def test_catalog_write_invalidates_other_users_available_models_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_redis = _FakeRedis()
    mc_rev1 = ModelConfig.from_compiled(
        manifest={
            "provider_config": {
                "openai": {
                    "access_type": "api_key",
                    "sdk": "openai",
                    "env_key": "OPENAI_API_KEY",
                    "base_url": "https://api.openai.com/v1",
                },
            }
        },
        llm_config={
            "gpt-old": {"provider": "openai", "model_id": "gpt-old-id", "visible": True},
        },
        catalog_revision=1,
    )
    mc_rev2 = ModelConfig.from_compiled(
        manifest={
            "provider_config": {
                "openai": {
                    "access_type": "api_key",
                    "sdk": "openai",
                    "env_key": "OPENAI_API_KEY",
                    "base_url": "https://api.openai.com/v1",
                },
            }
        },
        llm_config={
            "gpt-old": {"provider": "openai", "model_id": "gpt-old-id", "visible": False},
            "gpt-new": {"provider": "openai", "model_id": "gpt-new-id", "visible": True},
        },
        catalog_revision=2,
    )
    active_mc = {"mc": mc_rev1}

    monkeypatch.setattr(
        LLM,
        "get_model_config",
        create_autospec(LLM.get_model_config, side_effect=lambda: active_mc["mc"]),
    )
    monkeypatch.setattr(
        pm_service,
        "_redis",
        create_autospec(pm_service._redis, return_value=fake_redis),
    )
    cred = pm_service.Credential(api_key="sk-other-user", holder="openai")
    monkeypatch.setattr(
        pm_service,
        "_resolve_credential",
        create_autospec(pm_service._resolve_credential, return_value=cred),
    )
    monkeypatch.setattr(
        egress,
        "user_endpoint_transport",
        create_autospec(egress.user_endpoint_transport, return_value=None),
    )

    fetch_spy = create_autospec(
        pm_service.fetch_list,
        side_effect=[
            {"data": [{"id": "gpt-old-id"}]},
            {"data": [{"id": "gpt-old-id"}, {"id": "gpt-new-id"}]},
        ],
    )
    monkeypatch.setattr(pm_service, "fetch_list", fetch_spy)

    # First read by another member populates cache under catalog revision 1.
    r1 = await pm.available_models("member-other", "openai")
    assert r1["cached"] is False
    assert r1["ready"] == ["gpt-old"]
    assert fetch_spy.await_count == 1

    # Second read at same revision hits cache.
    r1_cached = await pm.available_models("member-other", "openai")
    assert r1_cached["cached"] is True
    assert fetch_spy.await_count == 1

    # Catalog write bumps revision 1 -> 2 without deleting member-other's Redis key;
    # member-other's cached entry must miss and re-fetch immediately.
    active_mc["mc"] = mc_rev2
    r2 = await pm.available_models("member-other", "openai")
    assert r2["cached"] is False
    assert fetch_spy.await_count == 2
    assert r2["ready"] == ["gpt-new"]
    assert "gpt-old" not in r2["ready"]
    assert "gpt-old-id" not in [m["id"] for m in r2["others"]]
