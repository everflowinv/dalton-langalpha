"""``market_watch_skill`` in the capabilities payload comes from the skills' declared feature."""

from __future__ import annotations

import pytest

from harness.agent.middleware.skills import registry
from harness.agent.middleware.skills.dalton_registry import DALTON_SKILL_DEFINITIONS
from harness.agent.middleware.skills.registry import SkillDefinition
from src.dalton.capabilities import (
    active_feature_skill,
    get_capabilities_payload,
    substitute_feature_skill,
)

DALTON_NAME = next(iter(DALTON_SKILL_DEFINITIONS))


def _skill(name: str, feature: str | None, gate_on: bool | None = None) -> SkillDefinition:
    return SkillDefinition(
        name=name,
        description="d",
        skill_md_path=f"skills/{name}/SKILL.md",
        feature=feature,
        system_gate=None if gate_on is None else (lambda: gate_on),
    )


def _use(monkeypatch: pytest.MonkeyPatch, *skills: SkillDefinition) -> None:
    mapping = {s.name: s for s in skills}
    monkeypatch.setattr(registry, "builtin_skills", lambda parts=None: mapping)


def test_upstream_skill_that_is_on_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, _skill(DALTON_NAME, "watch_x"), _skill("up-watch", "watch_x", gate_on=True))
    assert active_feature_skill("watch_x") == "up-watch"


def test_dalton_skill_when_upstream_is_gated_off(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, _skill("up-watch", "watch_x", gate_on=False), _skill(DALTON_NAME, "watch_x"))
    assert active_feature_skill("watch_x") == DALTON_NAME


def test_none_when_no_skill_declares_the_feature(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, _skill("other", None))
    assert active_feature_skill("watch_x") is None


def test_payload_carries_market_watch_skill() -> None:
    payload = get_capabilities_payload()
    assert "market_watch_skill" in payload
    assert payload["market_watch_skill"] == active_feature_skill("market_watch")


def test_switched_off_skill_is_replaced_by_the_one_on_for_its_feature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use(monkeypatch, _skill("up-watch", "watch_x", gate_on=False), _skill(DALTON_NAME, "watch_x"))
    assert substitute_feature_skill("up-watch") == DALTON_NAME
    assert substitute_feature_skill(DALTON_NAME) == DALTON_NAME
    assert substitute_feature_skill("not-a-skill") == "not-a-skill"


def test_skill_that_is_on_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, _skill("up-watch", "watch_x", gate_on=True), _skill(DALTON_NAME, "watch_x"))
    assert substitute_feature_skill("up-watch") == "up-watch"


def _prepare(name: str, allowed: set[str]) -> list[dict]:
    from src.server.handlers.chat.request_prep import prepare_skill_contexts
    from src.server.models.chat import ChatRequest

    request = ChatRequest.model_validate(
        {"messages": [], "additional_context": [{"type": "skills", "name": name}]}
    )
    return prepare_skill_contexts([], request, allowed_skills=allowed)


def test_user_disabled_upstream_skill_uses_the_dalton_one(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, _skill("up-watch", "watch_x", gate_on=True), _skill(DALTON_NAME, "watch_x"))
    # The user switched the upstream skill off, so the turn's skills leave it out.
    result = _prepare("up-watch", {DALTON_NAME})
    assert [c["name"] for c in result] == [DALTON_NAME]


def test_non_preferred_name_becomes_the_preferred_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, _skill("up-watch", "watch_x", gate_on=True), _skill(DALTON_NAME, "watch_x"))
    result = _prepare(DALTON_NAME, {"up-watch", DALTON_NAME})
    assert [c["name"] for c in result] == ["up-watch"]


def test_both_disabled_keeps_the_name_for_the_registry_to_drop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use(monkeypatch, _skill("up-watch", "watch_x", gate_on=True), _skill(DALTON_NAME, "watch_x"))
    result = _prepare("up-watch", set())
    assert [c["name"] for c in result] == ["up-watch"]
