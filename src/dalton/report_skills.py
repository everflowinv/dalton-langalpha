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
- ``report_profile_labels: {<profile>: {zh-CN: ..., en-US: ...}}`` (optional) —
  display names of the listed profiles (``report_profiles`` and
  ``helper_report_profiles``) for the app's report-type picker;
- ``report_radar: industry_weekly`` (optional) — the app offers one-click Radar
  adds from this skill's reports. Skills with ``reads_owner_watchlist`` count
  as ``owner_watchlist``.
- ``journal_cross_workspace: true`` (optional) — automations running this skill
  may append verdicts into the task owner's other workspaces through the
  director proxy path.

Core code only reads these fields; it never lists report skills by name. Only
skills the registry currently exposes count: a skill stripped from the core
release package, or whose capability is off, is absent here.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType

logger = logging.getLogger(__name__)


class ReportProfilesUnavailable(RuntimeError):
    """A skill's profiles provider failed: its profiles are unknown for now, not empty."""

    def __init__(self, skill: str) -> None:
        super().__init__(f"report profiles of skill {skill!r} are unavailable")
        self.skill = skill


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
    profile_labels: Mapping[str, Mapping[str, str]] = MappingProxyType({})
    radar: str | None = None
    journal_cross_workspace: bool = False

    @property
    def declares_profiles(self) -> bool:
        return bool(self.static_profiles or self.profiles_provider)

    def profiles(self) -> tuple[str, ...]:
        """The declared profiles. Raises ``ReportProfilesUnavailable`` when the provider fails."""
        if self.profiles_provider:
            module_name, _, attr = self.profiles_provider.partition(":")
            try:
                return tuple(getattr(importlib.import_module(module_name), attr)())
            except Exception as exc:
                logger.warning("report profiles provider failed for %s", self.name, exc_info=True)
                raise ReportProfilesUnavailable(self.name) from exc
        return self.static_profiles


def _str_tuple(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list | tuple):
        return ()
    return tuple(str(item).strip() for item in raw if str(item).strip())


def _labels(raw: object) -> Mapping[str, Mapping[str, str]]:
    if not isinstance(raw, Mapping):
        return MappingProxyType({})
    return MappingProxyType(
        {
            str(profile): MappingProxyType({str(k): str(v) for k, v in names.items()})
            for profile, names in raw.items()
            if isinstance(names, Mapping)
        }
    )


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
            profile_labels=_labels(meta.get("report_profile_labels")),
            radar=str(meta.get("report_radar") or "").strip()
            or ("owner_watchlist" if meta.get("reads_owner_watchlist") is True else None),
            journal_cross_workspace=meta.get("journal_cross_workspace") is True,
        )
        if (
            skill.declares_profiles
            or skill.helper_report_profiles
            or skill.shared_helper_scripts
            or skill.radar
            or skill.journal_cross_workspace
        ):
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


def declared_report_radars() -> frozenset[str]:
    """Every ``report_radar`` kind declared by currently exposed report skills."""
    return frozenset(skill.radar for skill in _enabled_declarations() if skill.radar)


def is_industry_weekly_radar_enabled() -> bool:
    """Whether any exposed report skill declares ``report_radar: industry_weekly``."""
    return "industry_weekly" in declared_report_radars()


def declared_report_profiles() -> frozenset[str]:
    """Every report profile the exposed skills declare, helper-only profiles included.

    A skill whose provider fails is left out; ``is_declared_report_profile``
    tells a profile it may hold apart from an unknown one.
    """
    profiles: set[str] = set()
    for skill in _enabled_declarations():
        if skill.declares_profiles:
            try:
                profiles.update(skill.profiles())
            except ReportProfilesUnavailable:
                pass
        profiles.update(skill.helper_report_profiles)
    return frozenset(profiles)


def is_declared_report_profile(profile: object) -> bool:
    """Whether an exposed skill declares *profile*.

    Raises ``ReportProfilesUnavailable`` when no available skill declares it
    and a provider failed, so a profile that provider may hold is not judged
    invalid.
    """
    unavailable: ReportProfilesUnavailable | None = None
    for skill in _enabled_declarations():
        if profile in skill.helper_report_profiles:
            return True
        if skill.declares_profiles:
            try:
                if profile in skill.profiles():
                    return True
            except ReportProfilesUnavailable as exc:
                unavailable = exc
    if unavailable is not None:
        raise unavailable
    return False


def shared_helper_script_paths() -> tuple[str, ...]:
    """``<skill>/<path>`` of every shared helper script the exposed skills declare."""
    return tuple(
        sorted(
            f"{skill.name}/{path}"
            for skill in _enabled_declarations()
            for path in skill.shared_helper_scripts
        )
    )


def report_profile_catalog() -> dict[str, list[dict[str, object]]]:
    """The report profiles and Radar skills of the exposed skills, for the app.

    ``profiles`` lists each skill's ``report_profiles`` and ``helper_report_profiles``
    with its display names and Radar kind, and the profiles a provider returns
    now (one per configured ticker), which carry no Radar kind and are named by
    the app unless the skill labels them. A provider that fails is skipped.
    """
    profiles: list[dict[str, object]] = []
    radar_skills: list[dict[str, object]] = []
    for skill in _enabled_declarations():
        for profile in skill.static_profiles:
            profiles.append(_catalog_entry(skill, profile, skill.radar))
        if skill.profiles_provider:
            try:
                provided = skill.profiles()
            except ReportProfilesUnavailable:
                provided = ()
            for profile in provided:
                profiles.append(_catalog_entry(skill, profile, None))
        for profile in skill.helper_report_profiles:
            profiles.append(_catalog_entry(skill, profile, None))
        if skill.radar:
            radar_skills.append({"skill": skill.name, "radar": skill.radar})
    return {"profiles": profiles, "radar_skills": radar_skills}


def _catalog_entry(skill: ReportSkill, profile: str, radar: str | None) -> dict[str, object]:
    label = skill.profile_labels.get(profile)
    return {
        "profile": profile,
        "skill": skill.name,
        "label": dict(label) if label else None,
        "radar": radar,
    }


def automation_allows_cross_workspace_journal(
    automation: Mapping[str, object] | None,
) -> bool:
    """Whether *automation* may append verdicts to the task owner's other workspaces.

    True when either ``automation["metadata"]["journal_cross_workspace"]`` is
    ``True`` or the task's validated ``metadata["report_profile"]`` resolves to
    an exposed report skill that declares ``journal_cross_workspace: true`` in
    its ``SKILL.md`` frontmatter.
    """
    if not isinstance(automation, Mapping):
        return False
    metadata = automation.get("metadata")
    if not isinstance(metadata, Mapping):
        return False
    if metadata.get("journal_cross_workspace") is True:
        return True

    from src.dalton.database.automation_reports import parse_report_profile
    from src.dalton.services.report_delivery import (
        ReportDeliveryError,
        resolve_report_profile_and_skill,
    )

    try:
        parsed, err = parse_report_profile(metadata)
    except ReportProfilesUnavailable:
        return False
    if err is not None or parsed is None:
        return False

    raw_instruction = automation.get("instruction")
    instruction = str(raw_instruction) if raw_instruction is not None else None
    raw_name = automation.get("name")
    name = str(raw_name) if raw_name is not None else None
    try:
        _, skill = resolve_report_profile_and_skill(
            instruction,
            requested_profile=parsed["profile"],
            metadata=metadata,
            name=name,
        )
    except (ReportDeliveryError, ReportProfilesUnavailable):
        return False
    return bool(skill is not None and skill.journal_cross_workspace)


def clear_report_skills_cache() -> None:
    """Drop cached declarations (tests that swap the skills directory or profile)."""
    _cached.cache_clear()
