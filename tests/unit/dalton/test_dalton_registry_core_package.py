"""Dalton skills are the deployed ``plugins/dalton/skills/`` directories; each
skill's command, dependencies and required capabilities come from its own
``SKILL.md`` frontmatter.

The pinned tables below are the registry's hand-written tables as they stood
before the skills declared these fields; the declarations must reproduce them.
A release package that strips a skill directory simply has no such skill.
"""

import shutil
from pathlib import Path

import pytest

from harness.agent.middleware.skills.dalton_registry import (
    _DALTON_SKILL_SPECS,
    DALTON_SKILL_CAPABILITY_MAP,
    DALTON_SKILLS_DIR,
    SUPERSEDED_UPSTREAM_SKILLS,
    UPSTREAM_RESEARCH_CAPABILITY_GATED_SKILLS,
    build_dalton_skill_definitions,
    is_dalton_skill_enabled,
    is_dalton_skill_hidden,
)
from src.dalton.capabilities import CapabilityId

EVERFLOW_ONLY = "dalton-ai-app-weekly-monitor"

# (skill, command, depends_on_skills) before skills declared them (lane 389).
_PINNED_SPECS: frozenset[tuple[str, str | None, tuple[str, ...]]] = frozenset({
    ('dalton-13f-tracker', None, ('dalton-conventions',)),
    ('dalton-agenda', None, ('dalton-conventions',)),
    ('dalton-ai-app-weekly-monitor', None, ()),
    ('dalton-ai-chain-daily', None, ()),
    ('dalton-ai-finance-daily', None, ()),
    ('dalton-bdc-analyst', None, ()),
    ('dalton-bullbear', 'bullbear', ('dalton-conventions', 'run-workflow')),
    ('dalton-bullbear-tracker', None, ('dalton-thesis-delta', 'dalton-conventions', 'dalton-model')),
    ('dalton-call', 'dalton-call', ('dalton-conventions',)),
    ('dalton-check-deck', 'dalton-check-deck', ('dalton-conventions',)),
    ('dalton-check-model', 'dalton-check-model', ('dalton-conventions',)),
    ('dalton-china-consumer-weekly', None, ('dalton-bullbear-tracker',)),
    ('dalton-company-background', 'dalton-company-background', ('dalton-conventions',)),
    ('dalton-company-profile', 'dalton-company-profile', ('dalton-conventions',)),
    ('dalton-competitive-analysis', 'dalton-competitive-analysis', ('dalton-conventions',)),
    ('dalton-comps-analysis', 'dalton-comps-analysis', ('dalton-conventions',)),
    ('dalton-conventions', None, ()),
    ('dalton-ct-semi-sentiment', None, ()),
    ('dalton-daily-filing-alert', None, ('dalton-bullbear-tracker',)),
    ('dalton-earnings-calendar', 'dalton-earnings-calendar', ('dalton-conventions',)),
    ('dalton-earnings-deep', 'dalton-earnings-deep', ('dalton-conventions', 'dalton-model', 'run-workflow')),
    ('dalton-earnings-flash', 'dalton-earnings-flash', ('dalton-conventions', 'dalton-model')),
    ('dalton-earnings-preview', 'dalton-earnings-preview', ('dalton-conventions', 'dalton-model')),
    ('dalton-filing-review', 'dalton-filing-review', ('dalton-conventions',)),
    ('dalton-financial-lenses', 'dalton-financial-lenses', ('dalton-conventions',)),
    ('dalton-full-coverage', 'full-coverage', ('dalton-conventions', 'dalton-model', 'dalton-comps-analysis', 'run-workflow')),
    ('dalton-global-consumer-weekly', None, ('dalton-bullbear-tracker',)),
    ('dalton-humanoid-robot-weekly', None, ('dalton-bullbear-tracker',)),
    ('dalton-idea-generation', 'dalton-idea-generation', ('dalton-conventions', 'dalton-knowledge')),
    ('dalton-impact-analysis', 'dalton-impact-analysis', ('dalton-conventions',)),
    ('dalton-init-company', 'dalton-init-company', ('dalton-conventions',)),
    ('dalton-init-sector', None, ('dalton-conventions', 'dalton-knowledge')),
    ('dalton-initial-coverage', 'initial-coverage', ('dalton-conventions', 'dalton-comps-analysis', 'run-workflow')),
    ('dalton-knowledge', None, ('dalton-conventions', 'dalton-idea-generation')),
    ('dalton-language', None, ()),
    ('dalton-mark-weekly-newenergy', None, ()),
    ('dalton-market-digest', None, ()),
    ('dalton-market-watch', 'dalton-market-watch', ('dalton-conventions',)),
    ('dalton-model', 'dalton-model', ('dalton-conventions',)),
    ('dalton-onboarding', None, ()),
    ('dalton-option-put-skew', None, ()),
    ('dalton-pm-qa', 'pm-qa', ('dalton-conventions',)),
    ('dalton-podcast-weekly', None, ()),
    ('dalton-portfolio-diagnosis', 'dalton-portfolio-diagnosis', ('dalton-conventions',)),
    ('dalton-publish', 'dalton-publish', ('dalton-conventions',)),
    ('dalton-research-director', 'dalton-director', ('dalton-conventions',)),
    ('dalton-richard-coverage-weekly', None, ()),
    ('dalton-richard-earnings', None, ()),
    ('dalton-sector-delta', None, ('dalton-conventions', 'dalton-knowledge', 'dalton-agenda')),
    ('dalton-short-screen', None, ()),
    ('dalton-stock-move', 'dalton-stock-move', ('dalton-conventions', 'dalton-model')),
    ('dalton-thesis-delta', 'dalton-thesis-delta', ('dalton-conventions', 'dalton-model')),
    ('dalton-tmeet-weekly-minutes', None, ()),
    ('dalton-tob-industry-weekly', None, ('dalton-bullbear-tracker',)),
    ('dalton-topic-research', 'topic-research', ('dalton-conventions', 'run-workflow')),
    ('dalton-transcript-polish', 'transcribe', ('dalton-conventions',)),
    ('dalton-us-weekly-movers', None, ('dalton-bullbear-tracker',)),
    ('dalton-vip-news-alert', None, ('dalton-bullbear-tracker',)),
    ('dalton-weekly-review', 'weekly-review', ('dalton-conventions', 'run-workflow', 'dalton-model')),
    ('dalton-weekly-trend-impact-scan', None, ()),
    ('dalton-wiki-auto-ingest', None, ('dalton-conventions',)),
    ('dalton-x-accounts-daily', None, ('dalton-bullbear-tracker',)),
})

# skill -> required capability values (empty = every deployment).
_PINNED_CAPABILITIES: dict[str, tuple[str, ...]] = {
    'dalton-13f-tracker': ('fund_automations',),
    'dalton-agenda': (),
    'dalton-ai-app-weekly-monitor': ('fund_automations',),
    'dalton-ai-chain-daily': ('fund_automations',),
    'dalton-ai-finance-daily': ('fund_automations',),
    'dalton-bdc-analyst': (),
    'dalton-bullbear': (),
    'dalton-bullbear-tracker': ('fund_automations',),
    'dalton-call': (),
    'dalton-check-deck': (),
    'dalton-check-model': (),
    'dalton-china-consumer-weekly': ('fund_automations',),
    'dalton-company-background': (),
    'dalton-company-profile': (),
    'dalton-competitive-analysis': (),
    'dalton-comps-analysis': (),
    'dalton-conventions': (),
    'dalton-ct-semi-sentiment': ('fund_automations',),
    'dalton-daily-filing-alert': ('fund_automations',),
    'dalton-earnings-calendar': (),
    'dalton-earnings-deep': (),
    'dalton-earnings-flash': (),
    'dalton-earnings-preview': (),
    'dalton-filing-review': (),
    'dalton-financial-lenses': (),
    'dalton-full-coverage': (),
    'dalton-global-consumer-weekly': ('fund_automations',),
    'dalton-humanoid-robot-weekly': ('fund_automations',),
    'dalton-idea-generation': (),
    'dalton-impact-analysis': (),
    'dalton-init-company': (),
    'dalton-init-sector': (),
    'dalton-initial-coverage': (),
    'dalton-knowledge': (),
    'dalton-language': (),
    'dalton-mark-weekly-newenergy': ('fund_automations',),
    'dalton-market-digest': ('fund_automations',),
    'dalton-market-watch': (),
    'dalton-model': (),
    'dalton-onboarding': (),
    'dalton-option-put-skew': (),
    'dalton-pm-qa': (),
    'dalton-podcast-weekly': ('fund_automations',),
    'dalton-portfolio-diagnosis': (),
    'dalton-publish': (),
    'dalton-research-director': (),
    'dalton-richard-coverage-weekly': ('fund_automations',),
    'dalton-richard-earnings': ('fund_automations',),
    'dalton-sector-delta': (),
    'dalton-short-screen': (),
    'dalton-stock-move': (),
    'dalton-thesis-delta': (),
    'dalton-tmeet-weekly-minutes': ('fund_automations', 'feishu_docs'),
    'dalton-tob-industry-weekly': ('fund_automations',),
    'dalton-topic-research': (),
    'dalton-transcript-polish': ('transcription',),
    'dalton-us-weekly-movers': ('fund_automations',),
    'dalton-vip-news-alert': ('fund_automations',),
    'dalton-weekly-review': (),
    'dalton-weekly-trend-impact-scan': ('fund_automations',),
    'dalton-wiki-auto-ingest': ('company_wiki', 'channel_discord'),
    'dalton-x-accounts-daily': ('fund_automations',),
}


# Upstream skills hidden as superseded (19 via Dalton `supersedes_upstream` +
# `order-execution` under `DALTON-HOOK(hide-trading)`).
_PINNED_SUPERSEDED: frozenset[str] = frozenset({
    "3-statements", "catalyst-calendar", "check-deck", "check-model",
    "company-profile", "competitive-analysis", "comps-analysis",
    "earnings-analysis", "earnings-preview", "idea-generation", "impact-analysis",
    "initiating-coverage", "model-update", "morning-note", "order-execution",
    "portfolio-diagnosis", "research-conventions", "sector-overview",
    "thesis-tracker", "trade-pitch",
})

_PINNED_CAPABILITY_GATED_UPSTREAM: frozenset[str] = frozenset({
    "dcf-model", "market-watch", "onboarding",
})


def _copy_skills(tmp_path: Path, drop: str) -> Path:
    dst = tmp_path / "skills"
    shutil.copytree(DALTON_SKILLS_DIR, dst)
    shutil.rmtree(dst / drop)
    return dst


def _set_profile(monkeypatch: pytest.MonkeyPatch, profile: str) -> None:
    if profile == "core":
        monkeypatch.setenv("APP_ENV", "core")
        monkeypatch.setenv("DALTON_PROFILE", "core")
    else:
        monkeypatch.setenv("APP_ENV", "dalton")
        monkeypatch.delenv("DALTON_PROFILE", raising=False)


def test_declared_specs_match_the_pinned_table():
    assert frozenset(_DALTON_SKILL_SPECS) == _PINNED_SPECS


def test_declared_superseded_upstream_skills_match_the_pinned_set():
    assert SUPERSEDED_UPSTREAM_SKILLS == _PINNED_SUPERSEDED
    assert UPSTREAM_RESEARCH_CAPABILITY_GATED_SKILLS == _PINNED_CAPABILITY_GATED_UPSTREAM


def test_gated_upstream_skills_derived_once_from_frontmatter(tmp_path: Path):
    from harness.agent.middleware.skills import dalton_registry

    assert dalton_registry._GATED_UPSTREAM_SKILLS == frozenset({"onboarding"})
    assert dalton_registry.UPSTREAM_RESEARCH_GATED_SKILLS == (
        dalton_registry.UPSTREAM_RESEARCH_BUNDLE_SKILLS | dalton_registry._GATED_UPSTREAM_SKILLS
    )
    assert dalton_registry.UPSTREAM_RESEARCH_CAPABILITY_GATED_SKILLS == (
        dalton_registry.UPSTREAM_RESEARCH_BUNDLE_SKILLS - SUPERSEDED_UPSTREAM_SKILLS
    ) | dalton_registry._GATED_UPSTREAM_SKILLS

    stripped_dir = _copy_skills(tmp_path, "dalton-onboarding")
    declared_without = dalton_registry.loaded_dalton_skill_frontmatter(stripped_dir)
    assert dalton_registry._declared_gated_upstream_skills(declared_without) == frozenset()

    (stripped_dir / "dalton-conventions" / "SKILL.md").write_text(
        "---\nname: dalton-conventions\ndescription: x\ngated_upstream_skills: [custom-upstream]\n---\n",
        encoding="utf-8",
    )
    declared_moved = dalton_registry.loaded_dalton_skill_frontmatter(stripped_dir)
    assert dalton_registry._declared_gated_upstream_skills(declared_moved) == frozenset(
        {"custom-upstream"}
    )


def test_superseded_upstream_skills_stay_excluded_from_gated_upstream_skills(
    tmp_path: Path,
):
    from harness.agent.middleware.skills import dalton_registry

    assert dalton_registry.UPSTREAM_RESEARCH_CAPABILITY_GATED_SKILLS.isdisjoint(
        SUPERSEDED_UPSTREAM_SKILLS
    )

    overlap_dir = _copy_skills(tmp_path, "dalton-onboarding")
    (overlap_dir / "dalton-conventions" / "SKILL.md").write_text(
        "---\n"
        "name: dalton-conventions\n"
        "description: x\n"
        "supersedes_upstream: [research-conventions]\n"
        "gated_upstream_skills: [custom-upstream, trade-pitch, order-execution]\n"
        "---\n",
        encoding="utf-8",
    )
    declared_overlap = dalton_registry.loaded_dalton_skill_frontmatter(overlap_dir)
    gated = dalton_registry._capability_gated_upstream_skills(declared_overlap)
    assert "custom-upstream" in gated
    assert gated.isdisjoint(SUPERSEDED_UPSTREAM_SKILLS)


def test_declared_capabilities_match_the_pinned_table():
    actual = {
        name: tuple(cap.value for cap in (req if isinstance(req, tuple) else (req,)))
        if req is not None
        else ()
        for name, req in DALTON_SKILL_CAPABILITY_MAP.items()
    }
    assert actual == _PINNED_CAPABILITIES


@pytest.mark.parametrize(
    ("profile", "active", "enabled"),
    [
        ("core", {CapabilityId.TRANSCRIPTION}, True),
        ("core", {CapabilityId.ALPHAENGINE}, False),
        ("everflow", {CapabilityId.ALPHAENGINE}, True),
        ("everflow", {CapabilityId.TRANSCRIPTION}, False),
    ],
)
def test_profile_override_replaces_required_capabilities(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
    active: set,
    enabled: bool,
):
    from harness.agent.middleware.skills import dalton_registry

    override_file = tmp_path / "skill_overrides.yaml"
    override_file.write_text(
        "profile: everflow\n"
        "skills:\n"
        "  dalton-transcript-polish:\n"
        "    requires_capabilities: [alphaengine]\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dalton_registry, "_SKILL_OVERRIDE_FILES", (override_file,))
    loaded = dalton_registry._load_skill_overrides()
    monkeypatch.setattr(dalton_registry, "_PROFILE_OVERRIDES", loaded)
    monkeypatch.setattr(
        dalton_registry,
        "_OVERRIDDEN_SKILLS",
        frozenset(name for skills in loaded.values() for name in skills),
    )

    _set_profile(monkeypatch, profile)
    assert (
        is_dalton_skill_enabled("dalton-transcript-polish", capabilities=frozenset(active))
        is enabled
    )


@pytest.mark.parametrize("profile", ["core", "everflow"])
def test_transcript_polish_follows_skill_md_capabilities_without_overrides(
    monkeypatch: pytest.MonkeyPatch, profile: str
):
    _set_profile(monkeypatch, profile)
    assert (
        is_dalton_skill_enabled(
            "dalton-transcript-polish", capabilities=frozenset({CapabilityId.TRANSCRIPTION})
        )
        is True
    )
    assert (
        is_dalton_skill_enabled("dalton-transcript-polish", capabilities=frozenset()) is False
    )


@pytest.mark.parametrize("profile", ["core", "everflow"])
@pytest.mark.parametrize(
    ("storage_configured", "hidden"),
    [
        (True, False),
        (False, True),
    ],
)
def test_transcript_polish_visibility_uses_transcription_capability_in_all_profiles(
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
    storage_configured: bool,
    hidden: bool,
):
    """Both profiles follow SKILL.md's ``visible_with_capabilities: [transcription]``;
    ``DALTON_CAP_TRANSCRIPTION`` shows the skill when storage is ready."""
    from src.dalton import settings as dalton_settings

    for key in (
        "DALTON_CAP_TRANSCRIPTION",
        "DALTON_ASR_STORAGE_ENDPOINT_URL",
        "DALTON_ASR_STORAGE_BUCKET_NAME",
        "DALTON_ASR_STORAGE_ACCESS_KEY_ID",
        "DALTON_ASR_STORAGE_SECRET_ACCESS_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DALTON_CAP_TRANSCRIPTION", "1")
    if storage_configured:
        monkeypatch.setenv("DALTON_ASR_STORAGE_ENDPOINT_URL", "http://127.0.0.1:9000")
        monkeypatch.setenv("DALTON_ASR_STORAGE_BUCKET_NAME", "asr-bucket")
        monkeypatch.setenv("DALTON_ASR_STORAGE_ACCESS_KEY_ID", "ak")
        monkeypatch.setenv("DALTON_ASR_STORAGE_SECRET_ACCESS_KEY", "sk")
    _set_profile(monkeypatch, profile)
    dalton_settings.get_dalton_config.cache_clear()
    try:
        assert is_dalton_skill_hidden("dalton-transcript-polish") is hidden
    finally:
        dalton_settings.get_dalton_config.cache_clear()
    skill_md = (DALTON_SKILLS_DIR / "dalton-transcript-polish" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "everflow" not in skill_md and "researchdata_bridge" not in skill_md


def test_every_registered_skill_is_defined_from_the_repo():
    defs = build_dalton_skill_definitions()
    assert set(defs) == {name for name, _, _ in _DALTON_SKILL_SPECS}


@pytest.mark.parametrize("profile", ["core", "everflow"])
def test_a_stripped_skill_directory_is_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str
):
    _set_profile(monkeypatch, profile)
    defs = build_dalton_skill_definitions(_copy_skills(tmp_path, EVERFLOW_ONLY))
    assert EVERFLOW_ONLY not in defs
    assert "dalton-conventions" in defs


def test_a_skill_directory_without_skill_md_fails_loud(tmp_path: Path):
    skills_dir = _copy_skills(tmp_path, "dalton-conventions")
    (skills_dir / "dalton-conventions").mkdir()
    with pytest.raises(FileNotFoundError, match="dalton-conventions"):
        build_dalton_skill_definitions(skills_dir)
