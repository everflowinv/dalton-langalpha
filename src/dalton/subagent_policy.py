"""Subagent policies that a bundled package declares in an agent file's frontmatter.

- ``toolless: true``: the subagent always runs with zero tools, no memory and
  no connectors, whatever a user override or a same-named custom subagent says.
- ``cross_family_of: <subagent>``: the subagent runs on a model from a different
  model family than the named subagent's effective model.

Only the bundled packages the image ships are read; user-installed plugins and
user rows cannot claim a policy. The server lends ``apply_bundled_policies``
to the harness as a host service, so the harness itself never reads packages.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any


@dataclass(frozen=True)
class SubagentPolicy:
    toolless: bool = False
    cross_family_of: str | None = None


def bundled_policies() -> dict[str, SubagentPolicy]:
    """Each bundled subagent's declared policy, by name; the first bundle keeps a name."""
    from src.server.services.plugins.bundled import bundled_agent_plans

    out: dict[str, SubagentPolicy] = {}
    for _bundle, plan in bundled_agent_plans():
        if plan.name in out:
            continue
        fields = plan.row.get("fields") or {}
        target = fields.get("cross_family_of")
        out[plan.name] = SubagentPolicy(
            toolless=fields.get("toolless") is True,
            cross_family_of=target if isinstance(target, str) and target else None,
        )
    return out


def zero_tools(defn: Any) -> Any:
    """``defn`` with no tools (shared or extra), memory, connectors or code sections."""
    from harness.agent.subagents.definition import CODE_SECTIONS

    return replace(
        defn,
        tools=[],
        extra_tools=[],
        tools_narrowed=True,
        memory=False,
        connectors=False,
        preferred_connectors=[],
        sections={**defn.sections, **{section: False for section in CODE_SECTIONS}},
    )


def apply_bundled_policies(definitions: Mapping[str, Any]) -> dict[str, Any]:
    """``definitions`` with the bundled packages' policies applied, reading them once."""
    policies = bundled_policies()
    return {
        name: zero_tools(defn) if name in policies and policies[name].toolless else defn
        for name, defn in definitions.items()
    }


def cross_family_reviewer(roster: Any) -> tuple[str, str] | None:
    """``(reviewer, compared)`` for the first enabled subagent in ``roster``
    declaring ``cross_family_of``, or ``None`` when none does."""
    policies = bundled_policies()
    for name in roster.enabled:
        policy = policies.get(name)
        if policy is not None and policy.cross_family_of:
            return name, policy.cross_family_of
    return None
