"""Report skills as declared in each skill's own ``SKILL.md`` frontmatter.

A report skill declares, in its frontmatter:

- ``report_profiles: [<profile>, ...]`` — the report profiles it delivers; or
- ``report_profiles_provider: "<module>:<function>"`` — a zero-argument
  function returning the profiles when the set is data-driven;
- ``report_profile_inference: ticker | am_pm`` (optional) — how to pick one
  profile from the task text when the skill has several;
- ``reads_owner_watchlist: true`` (optional) — company tasks running this skill
  read the task owner's personal watchlist;
- ``shared_helper_scripts: [<path in the skill>, ...]`` (optional) — helper
  scripts other tasks call directly; naming such a path in a task does not
  mean the task runs this skill;
- ``helper_report_profiles: [<profile>, ...]`` (optional) — report profiles of
  tasks that only use this skill's shared helper scripts;
- ``unsupported_ticker_explainer: "<module>:<function>"`` (optional, ``ticker``
  skills) — returns the reason a ticker outside the skill's profiles is not
  supported. Whether a ticker is supported is decided by the profiles alone.

Core code only reads these fields; it never lists report skills by name. Only
skills the registry currently exposes count: a skill stripped from the core
release package, or whose capability is off, is absent here.
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType


@dataclass(frozen=True)
class ReportSkill:
    name: str
    static_profiles: tuple[str, ...]
    profiles_provider: str | None
    inference: str | None
    reads_owner_watchlist: bool
    shared_helper_scripts: tuple[str, ...]
    helper_report_profiles: tuple[str, ...]
    unsupported_ticker_explainer: str | None = None

    @property
    def declares_profiles(self) -> bool:
        return bool(self.static_profiles or self.profiles_provider)

    def profiles(self) -> tuple[str, ...]:
        if self.profiles_provider:
            module_name, _, attr = self.profiles_provider.partition(":")
            return tuple(getattr(importlib.import_module(module_name), attr)())
        return self.static_profiles


def _str_tuple(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list | tuple):
        return ()
    return tuple(str(item).strip() for item in raw if str(item).strip())


def _build(skills_dir: Path) -> Mapping[str, ReportSkill]:
    from harness.agent.middleware.skills.dalton_registry import (
        loaded_dalton_skill_frontmatter,
    )

    skills: dict[str, ReportSkill] = {}
    for name, meta in loaded_dalton_skill_frontmatter(skills_dir).items():
        skill = ReportSkill(
            name=name,
            static_profiles=_str_tuple(meta.get("report_profiles")),
            profiles_provider=str(meta.get("report_profiles_provider") or "").strip() or None,
            inference=str(meta.get("report_profile_inference") or "").strip() or None,
            reads_owner_watchlist=meta.get("reads_owner_watchlist") is True,
            shared_helper_scripts=_str_tuple(meta.get("shared_helper_scripts")),
            helper_report_profiles=_str_tuple(meta.get("helper_report_profiles")),
            unsupported_ticker_explainer=str(meta.get("unsupported_ticker_explainer") or "").strip()
            or None,
        )
        if skill.declares_profiles or skill.helper_report_profiles or skill.shared_helper_scripts:
            skills[name] = skill
    return MappingProxyType(skills)


@lru_cache(maxsize=None)
def _cached(skills_dir: Path) -> Mapping[str, ReportSkill]:
    return _build(skills_dir)


def _enabled_declarations() -> list[ReportSkill]:
    from harness.agent.middleware.skills import dalton_registry

    declared = _cached(dalton_registry.DALTON_SKILLS_DIR)
    if not declared:
        return []
    disabled = dalton_registry.disabled_dalton_skills()
    return [skill for name, skill in declared.items() if name not in disabled]


def report_skills() -> Mapping[str, ReportSkill]:
    """Return ``{skill name: ReportSkill}`` for exposed skills that declare report profiles."""
    return {s.name: s for s in _enabled_declarations() if s.declares_profiles}


def declared_report_profiles() -> frozenset[str]:
    """Every report profile the exposed skills declare, helper-only profiles included."""
    profiles: set[str] = set()
    for skill in _enabled_declarations():
        if skill.declares_profiles:
            profiles.update(skill.profiles())
        profiles.update(skill.helper_report_profiles)
    return frozenset(profiles)


def shared_helper_script_paths() -> tuple[str, ...]:
    """``<skill>/<path>`` of every shared helper script the exposed skills declare."""
    return tuple(
        sorted(
            f"{skill.name}/{path}"
            for skill in _enabled_declarations()
            for path in skill.shared_helper_scripts
        )
    )


def clear_report_skills_cache() -> None:
    """Drop cached declarations (tests that swap the skills directory or profile)."""
    _cached.cache_clear()
