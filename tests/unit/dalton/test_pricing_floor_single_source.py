"""The conservative pricing floor has one implementation shared by its three call sites."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

import src.dalton.budget.service as budget_svc
import src.dalton.database.budget as budget_db
import src.dalton.llm.complete as complete_mod
from src.dalton.publish.review import family_of as review_family_of


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        (0.5, Decimal("0.500000")),
        (None, Decimal("0.250000")),
        (0, Decimal("0.250000")),
        ("bad", Decimal("0.250000")),
    ],
)
def test_floor_same_at_all_call_sites(monkeypatch: pytest.MonkeyPatch, configured, expected) -> None:
    settings = SimpleNamespace(budget=SimpleNamespace(admission_floor_usd=configured))
    monkeypatch.setattr(budget_db, "get_dalton_settings", lambda: settings)

    results = [
        budget_db._conservative_pricing_floor_usd(),
        budget_svc._conservative_pricing_floor_usd(),
        complete_mod._conservative_pricing_floor_usd(),
    ]
    assert results == [expected] * 3
    assert budget_svc._conservative_pricing_floor_usd is budget_db._conservative_pricing_floor_usd
    assert complete_mod._conservative_pricing_floor_usd is budget_db._conservative_pricing_floor_usd


def test_review_fallback_uses_canonical_glm_family() -> None:
    assert review_family_of("acme-zhipu-proxy") == "zai-glm"
