"""research-conventions is a shared layer: the research skills mandate reading
it, so a user disable of it alone must not strand their first mandated read."""

import pytest

from harness.agent.middleware.skills.registry import (
    builtin_skills,
    build_effective_skill_registry,
    resolve_disabled_skills,
)
from harness.core.sandbox.assets import _collect_local_skill_names

LAYER = "research-conventions"
#: The layer, the skills that read it and dashboard-page are finance's.
pytestmark = pytest.mark.pack("finance")


def _dependents() -> list[str]:
    return sorted(name for name, s in builtin_skills().items() if LAYER in s.requires)


def _shipped_dependents() -> list[str]:
    """Shipped skills whose own files point into the layer, from disk.

    The registry entry is what a disable acts on, so a skill that reads the
    layer has to declare it there; scanning the bundles is what catches the
    next research skill that lands without the declaration.
    """
    from harness.config.plugins import bundled_skill_dirs

    found = set()
    for root in bundled_skill_dirs():
        for skill_dir in root.iterdir():
            if not skill_dir.is_dir() or skill_dir.name in (LAYER, ""):
                continue
            if skill_dir.name not in builtin_skills():
                continue
            for path in skill_dir.rglob("*.md"):
                if f".agents/skills/{LAYER}/" in path.read_text(encoding="utf-8"):
                    found.add(skill_dir.name)
                    break
    return sorted(found)


@pytest.mark.parametrize("name", _shipped_dependents())
def test_skill_that_reads_the_layer_declares_it(name):
    # DALTON-HOOK(skills-registry): surviving upstream skills remap research-conventions -> dalton-conventions.
    from harness.agent.middleware.skills.dalton_registry import SUPERSEDED_UPSTREAM_SKILLS

    expected = LAYER if name in SUPERSEDED_UPSTREAM_SKILLS else DALTON_LAYER
    assert expected in builtin_skills()[name].requires


def test_layer_survives_its_own_disable(monkeypatch):
    """The switch that takes the layer away is the dependent's, not its own."""
    # DALTON-HOOK(skills-registry): research-conventions and comps-analysis are superseded;
    # surviving upstream dcf-model depends on dalton-conventions instead.
    monkeypatch.setenv("DALTON_CAP_UPSTREAM_RESEARCH_SKILLS", "true")
    assert resolve_disabled_skills({DALTON_LAYER}) == frozenset()

    registry = build_effective_skill_registry(disabled_skills={DALTON_LAYER})
    assert LAYER not in registry
    assert "comps-analysis" not in registry
    assert DALTON_LAYER in registry
    assert "dcf-model" in registry


def test_layer_goes_when_every_dependent_is_off(monkeypatch):
    # DALTON-HOOK(skills-registry): enable upstream research layer for this contract test
    monkeypatch.setenv("DALTON_CAP_UPSTREAM_RESEARCH_SKILLS", "true")
    disabled = {LAYER, *_dependents()}
    # The three report skills require dalton-bullbear-tracker and not this layer,
    # so the tracker stays enabled while the layer itself still goes.
    assert resolve_disabled_skills(disabled) == frozenset(disabled - {"dalton-bullbear-tracker"})
    registry = build_effective_skill_registry(disabled_skills=disabled)
    assert LAYER not in registry
    assert "dalton-bullbear-tracker" in registry


def test_disabling_a_dependent_keeps_the_layer(monkeypatch):
    # DALTON-HOOK(skills-registry): dcf-model depends on dalton-conventions; research-conventions stays hidden.
    monkeypatch.setenv("DALTON_CAP_UPSTREAM_RESEARCH_SKILLS", "true")
    registry = build_effective_skill_registry(disabled_skills={"dcf-model"})
    assert "dcf-model" not in registry
    assert LAYER not in registry
    assert DALTON_LAYER in registry


@pytest.mark.asyncio
async def test_sandbox_sync_keeps_the_layer(tmp_path, monkeypatch):
    """The sync reads the same rule, so the mandated read finds a file."""
    # DALTON-HOOK(skills-registry): surviving upstream dcf-model keeps dalton-conventions in sandbox sync.
    monkeypatch.setenv("DALTON_CAP_UPSTREAM_RESEARCH_SKILLS", "true")
    for name in (DALTON_LAYER, "dcf-model"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "SKILL.md").write_text("body", encoding="utf-8")

    names = await _collect_local_skill_names(
        [str(tmp_path)], disabled=frozenset({DALTON_LAYER})
    )
    assert names == {DALTON_LAYER, "dcf-model"}

    names = await _collect_local_skill_names(
        [str(tmp_path)], disabled=frozenset({DALTON_LAYER, *_dalton_dependents()})
    )
    assert names == set()


# ---------------------------------------------------------------------------
# dalton-conventions shared methodology layer
# ---------------------------------------------------------------------------

DALTON_LAYER = "dalton-conventions"
DALTON_MANDATE_LINE = (
    "Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable."
)


def _dalton_dependents() -> list[str]:
    return sorted(name for name, s in builtin_skills().items() if DALTON_LAYER in s.requires)


def _shipped_dalton_dependents() -> list[str]:
    from harness.config.plugins import bundled_skill_dirs

    skills = builtin_skills()
    found = set()
    for root in bundled_skill_dirs():
        for skill_dir in root.iterdir():
            if not skill_dir.is_dir() or skill_dir.name in (DALTON_LAYER, ""):
                continue
            if skill_dir.name not in skills:
                continue
            for path in skill_dir.rglob("*.md"):
                if f".agents/skills/{DALTON_LAYER}/" in path.read_text(encoding="utf-8"):
                    found.add(skill_dir.name)
                    break
    return sorted(found)


@pytest.mark.parametrize("name", _shipped_dalton_dependents())
def test_skill_that_reads_dalton_layer_declares_it(name, shipped_skill_md):
    skills = builtin_skills()
    assert DALTON_LAYER in skills[name].requires
    # DALTON-HOOK(skills-registry): Dalton skills depend only on dalton-conventions (self-contained)
    assert LAYER not in skills[name].requires
    # Verify the mandate line appears within the first 12 lines of the SKILL.md body
    raw = shipped_skill_md(name).read_text(encoding="utf-8")
    parts = raw.split("---", 2)
    body = parts[2].lstrip("\n") if len(parts) >= 3 else raw
    first_12_lines = "\n".join(body.splitlines()[:12])
    assert DALTON_MANDATE_LINE in first_12_lines


def test_dalton_layer_survives_its_own_disable():
    assert resolve_disabled_skills({DALTON_LAYER}) == frozenset()

    registry = build_effective_skill_registry(disabled_skills={DALTON_LAYER})
    assert DALTON_LAYER in registry
    assert "dalton-init-company" in registry


def test_dalton_layer_goes_when_every_dependent_is_off():
    disabled = {DALTON_LAYER, *_dalton_dependents()}
    # The three report skills require dalton-bullbear-tracker and not this layer,
    # so the tracker stays enabled while the layer itself still goes.
    assert resolve_disabled_skills(disabled) == frozenset(disabled - {"dalton-bullbear-tracker"})
    registry = build_effective_skill_registry(disabled_skills=disabled)
    assert DALTON_LAYER not in registry
    assert "dalton-bullbear-tracker" in registry


def test_dashboard_apps_keep_the_kit_they_read():
    """interactive-dashboard's apps read the LangAlpha kit from dashboard-page's
    references, so dashboard-page's disable alone does not take it away."""
    assert "dashboard-page" in builtin_skills()["interactive-dashboard"].requires
    assert "dashboard-page" in build_effective_skill_registry(
        disabled_skills={"dashboard-page"}
    )
    assert "dashboard-page" not in build_effective_skill_registry(
        disabled_skills={"dashboard-page", "interactive-dashboard"}
    )
