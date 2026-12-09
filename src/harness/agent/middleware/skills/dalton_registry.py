"""Dalton built-in skill registry definitions.

Merged into ``SKILL_REGISTRY`` at the end of ``registry.py`` via
``DALTON-HOOK(skills-registry)``. The skill list is the set of directories in
the deployed ``plugins/dalton/skills/`` (never a user workspace), and every
attribute comes from that skill's ``SKILL.md`` YAML frontmatter, read once at
import time. Fields this module reads besides ``description``:

- ``command``: slash command.
- ``depends_on_skills``: skills kept on (and synced) whenever this one loads.
- ``requires_capabilities``: deployment capabilities that must all be on.
- ``feature``: feature flag key (as upstream ``market-watch``).
- ``hidden``: activated programmatically only, out of listings.
- ``visible_with_capabilities`` / ``visible_with_env``: the skill is hidden
  unless one of these capabilities is on or this env switch is set to an on
  value.
- ``profile_overrides: {<profile>: {...}}``: replaces the fields above under
  that deployment profile (``src.dalton.profile``).
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import partial
import os
import re
from pathlib import Path
from types import MappingProxyType

import yaml

from src.dalton.capabilities import (
    CORE_CAPABILITY,
    CapabilityId,
    effective_capabilities,
    has_capability,
)
from src.dalton.profile import resolve_profile

from .registry import SkillDefinition

# src/harness/agent/middleware/skills/dalton_registry.py -> repo root
DALTON_SKILLS_DIR: Path = (
    Path(__file__).resolve().parents[5] / "plugins" / "dalton" / "skills"
)

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*(?:\n|$)", re.DOTALL)

# All 21 skills in the upstream `langalpha-research` bundle. Gated on
# `CapabilityId.UPSTREAM_RESEARCH_SKILLS` (Standalone Core default on,
# Everflow default off) so Everflow production routes every research task
# through Dalton's own skills while Standalone Core preserves upstream defaults.
UPSTREAM_RESEARCH_BUNDLE_SKILLS: frozenset[str] = frozenset({
    "research-conventions",
    "comps-analysis",
    "dcf-model",
    "earnings-preview",
    "company-profile",
    "idea-generation",
    "check-model",
    "morning-note",
    "catalyst-calendar",
    "check-deck",
    "thesis-tracker",
    "portfolio-diagnosis",
    "model-update",
    "impact-analysis",
    "trade-pitch",
    "3-statements",
    "earnings-analysis",
    "sector-overview",
    "competitive-analysis",
    "initiating-coverage",
    "market-watch",
})

# Backward-compatible subset of upstream task skills superseded by Dalton workflows.
# Always hidden in every Dalton profile (both Core and Everflow) via `_superseded_gate`.
SUPERSEDED_UPSTREAM_SKILLS: frozenset[str] = frozenset({
    "thesis-tracker",        # dalton-thesis-delta + dalton-knowledge + dalton-agenda
    "earnings-analysis",     # dalton-earnings-flash + dalton-earnings-deep
    "earnings-preview",      # dalton-earnings-preview
    "morning-note",          # dalton-thesis-delta + dalton-stock-move + weekly push
    "catalyst-calendar",     # dalton-earnings-calendar + agenda watch events
    "initiating-coverage",   # dalton-initial-coverage + dalton-full-coverage
    "company-profile",       # dalton-company-background + dalton-company-profile
    "trade-pitch",           # dalton-call + dalton-bullbear
    "sector-overview",       # dalton-init-sector + dalton-topic-research
    "check-deck",            # dalton-check-deck
    "idea-generation",       # dalton-idea-generation
    "impact-analysis",       # dalton-impact-analysis
    "competitive-analysis",  # dalton-competitive-analysis
})

# Upstream `onboarding` (in `langalpha-service`) fires at the exact same
# first-run moment as `dalton-onboarding` and routes to brokerage connect.
# Full set hidden in Everflow (all 21 `langalpha-research` skills + `onboarding`).
UPSTREAM_RESEARCH_GATED_SKILLS: frozenset[str] = UPSTREAM_RESEARCH_BUNDLE_SKILLS | frozenset({
    "onboarding",
})

# Subset controlled by `CapabilityId.UPSTREAM_RESEARCH_SKILLS` (Core default on,
# Everflow default off): the 8 non-superseded research skills plus `onboarding`.
# The 13 `SUPERSEDED_UPSTREAM_SKILLS` remain unconditionally hidden in Core too.
UPSTREAM_RESEARCH_CAPABILITY_GATED_SKILLS: frozenset[str] = (
    UPSTREAM_RESEARCH_BUNDLE_SKILLS - SUPERSEDED_UPSTREAM_SKILLS
) | frozenset({"onboarding"})

def read_skill_frontmatter(name: str, *, skills_dir: Path = DALTON_SKILLS_DIR) -> dict:
    """Read and parse the YAML frontmatter of ``<skills_dir>/<name>/SKILL.md``."""
    skill_md = skills_dir / name / "SKILL.md"
    if not skill_md.is_file():
        raise FileNotFoundError(f"Missing Dalton SKILL.md for '{name}': {skill_md}")
    raw = skill_md.read_text(encoding="utf-8")
    match = _FRONTMATTER_RE.match(raw)
    if match is None:
        raise ValueError(f"Missing YAML frontmatter in {skill_md}")
    meta = yaml.safe_load(match.group(1))
    if not isinstance(meta, dict):
        raise ValueError(f"Invalid YAML frontmatter in {skill_md}")
    return meta


def read_skill_description(name: str, *, skills_dir: Path = DALTON_SKILLS_DIR) -> str:
    """Read and validate ``description`` from ``<skills_dir>/<name>/SKILL.md`` frontmatter."""
    skill_md = skills_dir / name / "SKILL.md"
    meta = read_skill_frontmatter(name, skills_dir=skills_dir)
    desc = meta.get("description")
    if not isinstance(desc, str) or not desc.strip():
        raise ValueError(f"Missing or empty 'description' in {skill_md}")
    return desc.strip()



_SWITCH_ON_VALUES = ("1", "true", "yes", "on")


def _str_tuple(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list | tuple):
        return ()
    return tuple(str(item).strip() for item in raw if str(item).strip())


def _capabilities(raw: object) -> tuple[CapabilityId, ...]:
    return tuple(CapabilityId(value) for value in _str_tuple(raw))


def _for_profile(meta: Mapping) -> Mapping:
    """*meta* with its ``profile_overrides`` entry for the active profile applied."""
    overrides = meta.get("profile_overrides")
    if not overrides:
        return meta
    return {**meta, **(overrides.get(resolve_profile().value) or {})}


def loaded_dalton_skill_frontmatter(
    skills_dir: Path = DALTON_SKILLS_DIR,
) -> dict[str, dict]:
    """Return ``{skill name: SKILL.md frontmatter}`` for every skill directory in *skills_dir*.

    Only the deployed skills directory is scanned (DALTON-HOOK(skills-registry));
    a release package that strips a skill simply has no directory for it.
    """
    return {
        path.name: read_skill_frontmatter(path.name, skills_dir=skills_dir)
        for path in sorted(skills_dir.iterdir())
        if path.is_dir() and not path.name.startswith(".")
    }


_DECLARED: Mapping[str, dict] = MappingProxyType(loaded_dalton_skill_frontmatter())

# (skill_name, command, requires), from ``command`` / ``depends_on_skills``.
_DALTON_SKILL_SPECS: tuple[tuple[str, str | None, tuple[str, ...]], ...] = tuple(
    (name, meta.get("command") or None, _str_tuple(meta.get("depends_on_skills")))
    for name, meta in _DECLARED.items()
)

_HIDDEN_DALTON_SKILLS: frozenset[str] = frozenset(
    name for name, meta in _DECLARED.items() if meta.get("hidden") is True
)

_DALTON_SKILL_FEATURES: Mapping[str, str] = MappingProxyType(
    {name: str(meta["feature"]) for name, meta in _DECLARED.items() if meta.get("feature")}
)


def _capability_requirement(
    caps: tuple[CapabilityId, ...],
) -> CapabilityId | tuple[CapabilityId, ...] | None:
    if not caps:
        return CORE_CAPABILITY
    return caps[0] if len(caps) == 1 else caps


# Deployment capability binding for every built-in Dalton skill, from
# ``requires_capabilities``. CORE_CAPABILITY (None) = available in every
# deployment; a CapabilityId or tuple[CapabilityId, ...] = requires all named.
DALTON_SKILL_CAPABILITY_MAP: Mapping[
    str, CapabilityId | tuple[CapabilityId, ...] | None
] = MappingProxyType(
    {
        name: _capability_requirement(_capabilities(meta.get("requires_capabilities")))
        for name, meta in _DECLARED.items()
    }
)


def is_dalton_skill_enabled(
    name: str,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
) -> bool:
    """Return True iff Dalton skill *name* is permitted by the active capabilities.

    Evaluated dynamically on every lookup (no import-time freeze) so runtime
    profile/capability changes take effect immediately across registry accessors.
    """
    if DALTON_SKILL_CAPABILITY_MAP.get(name) is None:
        return True
    active = effective_capabilities() if capabilities is None else capabilities
    required = _capabilities(_for_profile(_DECLARED[name]).get("requires_capabilities"))
    return all(cap in active for cap in required)


def _resolve_hidden(meta: Mapping, default_hidden: bool) -> bool:
    declared = _for_profile(meta)
    env_name = declared.get("visible_with_env")
    caps = _capabilities(declared.get("visible_with_capabilities"))
    if not env_name and not caps:
        return default_hidden
    if env_name and os.getenv(str(env_name), "").strip().lower() in _SWITCH_ON_VALUES:
        return False
    return not any(has_capability(cap) for cap in caps)


def is_dalton_skill_hidden(name: str, default_hidden: bool = False) -> bool:
    """Resolve the dynamic ``hidden`` flag from ``visible_with_*`` declarations."""
    return _resolve_hidden(_DECLARED.get(name) or {}, default_hidden)


def disabled_dalton_skills(
    *,
    capabilities: frozenset[CapabilityId] | None = None,
) -> frozenset[str]:
    """Return built-in Dalton skill names currently disabled by capabilities."""
    active = effective_capabilities() if capabilities is None else capabilities
    return frozenset(
        name
        for name in DALTON_SKILL_CAPABILITY_MAP
        if not is_dalton_skill_enabled(name, capabilities=active)
    )


def _definitions(declared: Mapping[str, dict]) -> dict[str, SkillDefinition]:
    definitions: dict[str, SkillDefinition] = {}
    for name, meta in declared.items():
        desc = meta.get("description")
        if not isinstance(desc, str) or not desc.strip():
            raise ValueError(f"Missing or empty 'description' in Dalton SKILL.md for '{name}'")
        definitions[name] = SkillDefinition(
            name=name,
            description=desc.strip(),
            skill_md_path=f"skills/{name}/SKILL.md",
            command=meta.get("command") or None,
            feature=str(meta["feature"]) if meta.get("feature") else None,
            requires=_str_tuple(meta.get("depends_on_skills")),
            hidden=_resolve_hidden(meta, meta.get("hidden") is True),
            system_gate=(
                partial(is_dalton_skill_enabled, name)
                if meta.get("requires_capabilities")
                else None
            ),
        )
    return definitions


def build_dalton_skill_definitions(
    skills_dir: Path = DALTON_SKILLS_DIR,
) -> dict[str, SkillDefinition]:
    """Build ``SkillDefinition`` entries for every Dalton skill in *skills_dir* from its frontmatter."""
    return _definitions(loaded_dalton_skill_frontmatter(skills_dir))


DALTON_SKILL_DEFINITIONS: dict[str, SkillDefinition] = _definitions(_DECLARED)
