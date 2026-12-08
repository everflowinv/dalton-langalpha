"""The analyst's and the Chief of Staff's prompts keep to their own wording.

Nothing here pins the analyst's prompt: it is edited often, and a snapshot
would only be upgrade noise. What these check is the seam between the roles,
because a shared section written for one role argues with the other's, and the
model then follows both.
"""

from harness.agent.prompts import get_loader
from tests.unit.packs.deployment import runs

_BASE = dict(current_time="2026-10-03 11:00 ET")


def test_only_the_chief_of_staff_reads_the_role_section():
    """A fork's Chief of Staff side points at `<role>`; leaked into the
    analyst's prompt, it points at a section that is not there."""
    loader = get_loader()
    for guidance in ("lean", "detailed"):
        assert "<role>" not in loader.get_system_prompt(**_BASE, guidance=guidance)
    prompt = loader.get_system_prompt(**_BASE, role="chief_of_staff")
    assert "<role>" in prompt
    assert "delegate_to_analyst" in prompt


def test_lean_keeps_the_role_and_drops_its_examples():
    loader = get_loader()
    lean = loader.get_system_prompt(**_BASE, role="chief_of_staff", guidance="lean")
    assert "delegate_to_analyst" in lean
    # DALTON-HOOK(prompt-compaction): Examples table removed; Workspace tier no longer lists Thesis
    # The scenario table is gone from both modes. The role and the hand-off rules stay.
    assert "## Examples" not in lean
    assert "## Examples" not in loader.get_system_prompt(**_BASE, role="chief_of_staff")


def test_no_shared_section_tells_the_chief_of_staff_to_keep_a_workspace_index():
    """Home's agent.md is a notebook of what the user is working on. A shared
    section that still describes the analyst's index argues with `<role>`, and
    the model kept both layouts side by side when one did."""
    loader = get_loader()
    analyst = loader.get_system_prompt(**_BASE)
    chief = loader.get_system_prompt(**_BASE, role="chief_of_staff")
    for analyst_only in (
        "Workspace map: purpose, reusable tools",
        "one line for what the task produced and where",
        "`agent.md` is about the workspace",
        "What this workspace is doing",
<<<<<<< HEAD:tests/unit/ptc_agent/agent/prompts/test_role_prompt.py
        "project_working_agreements.md",
=======
        # The analyst's example memory files are finance's.
        *(["project_q2_rebalance_thesis.md"] if runs("finance") else []),
>>>>>>> upstream/main:tests/unit/harness/agent/prompts/test_role_prompt.py
    ):
        assert analyst_only in analyst
        assert analyst_only not in chief


def test_an_empty_home_notebook_is_not_seeded_as_a_workspace_index():
    """The empty agent.md line is the first layout the model sees, so it has
    to send each role to its own."""
    loader = get_loader()

    def empty(**role):
        return loader.render(
            "envelope/baseline_agentmd.md.j2", path="/agent.md", content="", **role
        )

    assert "Purpose, Reusable, Open, Deliverables" in empty()
    chief = empty(role="chief_of_staff")
    assert "Purpose, Reusable, Open, Deliverables" not in chief
    assert "<role>" in chief


# DALTON-HOOK(team-memory-toggle): external/company main agents and subagents never get team memory wording or archive entries
def test_team_memory_omitted_for_subagents_and_external_company_tiers():
    loader = get_loader()
    for tier in ("external", "company"):
        for role in ("analyst", "chief_of_staff"):
            prompt = loader.get_system_prompt(**_BASE, role=role, user_tier=tier)
            assert "<data_map>" in prompt
            assert "conversation_search" not in prompt
            assert "归档统计：" not in prompt

    subagent_prompt = loader.get_subagent_base_prompt(
        identity_line="You are a subagent.",
        role_prompt="Do research.",
        sections={"tool_guide": True},
    )
    assert "conversation_search" not in subagent_prompt
    assert "归档统计：" not in subagent_prompt

    tool_guide = loader.render("components/tool_guide.md.j2", tool_summary="")
    assert "<data_map>" in tool_guide
    assert "conversation_search" not in tool_guide
    assert "归档统计：" not in tool_guide

    for role in ("analyst", "chief_of_staff"):
        internal_prompt = loader.get_system_prompt(**_BASE, role=role, user_tier="internal")
        assert "conversation_search" in internal_prompt
        assert "归档统计：" in internal_prompt
