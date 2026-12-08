"""Availability answers come from the team catalog, so catalog additions and hides reach Settings."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest

from src.dalton.llm import role_policy
from src.dalton.services.team_model_catalog import compiled as compiled_mod


def _compiled(llm_config: dict, providers: dict) -> SimpleNamespace:
    return SimpleNamespace(model_config=SimpleNamespace(llm_config=llm_config, flat_providers=providers))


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
