"""Tests for director-proxy cross-workspace verdict writes (Step 1 + Rounds 2-3).

Covers:
1. Declaration reading (``automation_allows_cross_workspace_journal``):
   - task ``metadata.journal_cross_workspace: true``;
   - validated ``metadata.report_profile`` via ``parse_report_profile`` +
     ``resolve_report_profile_and_skill`` matching an exposed skill with
     ``journal_cross_workspace: true`` (rejects bare strings, case variants,
     invalid targets, and mismatched skills).
2. Analyst write gate in ``knowledge_append_verdict``:
   - allows writing to another workspace of the same owner when declared and
     verified by ``verify_automation_execution_identity`` (active run or
     matching continuation);
   - refuses without declaration, non-automation turn, unverified/forged
     execution, colleague-owned target, or Home target (literal / UUID /
     uppercase UUID / ``urn:uuid:`` / stand-in) with the guidance message;
   - refuses ``agenda_ops`` via the single check in ``append_verdict``;
   - normalizes uppercase / ``urn:uuid:`` current workspace UUID as same-workspace
     (no proxy marker);
   - keeps ``knowledge_update`` restricted to the current workspace.
3. ``append_verdict`` provenance fields (``trigger.kind="director"``,
   ``origin_type="director_proxy"``, source thread/run/execution IDs,
   server-overwritten ``trigger.automation_execution_id``, ``proxy_from``),
   target ``agenda`` untouched, and target ``verdicts.md`` refresh via
   ``workspace_file_write_cos`` only (honest non-rendered message + no
   ``bulk_upsert_files`` when target is not running).
4. Shared ``extract_automation_turn_identity`` helper & ``verdicts.md`` proxy rendering.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

from harness.agent.backends.sandbox import SandboxBackend
from harness.agent.middleware.skills import dalton_registry
from src.dalton import report_skills as rs_mod
from src.dalton import settings as dalton_settings_mod
from src.dalton.automations.report_continuation import (
    REPORT_CONTINUATION_KEY,
    extract_automation_turn_identity,
)
from src.dalton.database import knowledge as db_knowledge_mod
from src.dalton.database import verdicts as db_verdicts_mod
from src.dalton.knowledge import service as knowledge_service
from src.dalton.knowledge.render import render_verdicts_md
from src.dalton.knowledge.validate import validate_verdict
from src.dalton.tools import knowledge_tools as kt_mod
from src.server.database import automation as auto_db_mod
from src.server.database import home_workspace as home_ws_mod
from src.server.database import workspace as ws_db_mod
from src.server.database import workspace_file as ws_file_db_mod
from src.tools.secretary import _commands as sec_commands_mod
from src.tools.secretary import tools as sec_tools_mod

_OWNER_ID = "user-owner-1"
_COLLEAGUE_ID = "user-colleague-2"
_SRC_WS_UUID = "abcdef01-2345-6789-abcd-ef0123456789"
_DST_WS_UUID = "bcdef012-3456-789a-bcde-f0123456789a"
_COLLEAGUE_WS_UUID = "cdef0123-4567-89ab-cdef-0123456789ab"
_AUTO_DECLARED_UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeee1"
_AUTO_UNDECLARED_UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeee2"
_EXEC_RUNNING_UUID = "99999999-aaaa-7777-bbbb-555555555551"
_EXEC_FORGED_UUID = "99999999-aaaa-7777-bbbb-555555555559"


@pytest.fixture(autouse=True)
def _clear_report_skill_cache():
    rs_mod.clear_report_skills_cache()
    yield
    rs_mod.clear_report_skills_cache()


def _sample_verdict(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "verdict": "THESIS_STRENGTHENED",
        "event": "行业装机量同比增速回升至 32%",
        "rationale": "上游排产与终端出货连续两周超预期",
        "progress": "some",
        "trigger": {"kind": "internal_material", "ref": "weekly-digest-01"},
        "next_validation": {"what": "下月跟踪排产环比变化", "due": "2026-12-31"},
    }
    base.update(overrides)
    return base


def _valid_report_profile(profile: str) -> dict[str, Any]:
    return {
        "profile": profile,
        "report_targets": ["feishu:user:ou_owner_1"],
    }


def _verified_exec_row(
    *,
    execution_id: str = _EXEC_RUNNING_UUID,
    automation_id: str = _AUTO_DECLARED_UUID,
    status: str = "running",
    run_id: str = "run-src-1",
) -> dict[str, Any]:
    return {
        "automation_execution_id": execution_id,
        "automation_id": automation_id,
        "user_id": _OWNER_ID,
        "workspace_id": _SRC_WS_UUID,
        "status": status,
        "conversation_response_id": run_id,
    }


async def _invoke_tool(
    tool: Any,
    args: dict[str, Any],
    *,
    config: dict[str, Any],
    call_id: str = "tc-proxy-1",
) -> str:
    res = await tool.ainvoke(
        {"name": tool.name, "args": args, "id": call_id, "type": "tool_call"},
        config=config,
    )
    return str(getattr(res, "content", res))


# ---------------------------------------------------------------------------
# 1. Declaration reader (reuses parse_report_profile + report_delivery)
# ---------------------------------------------------------------------------


def test_declaration_allows_task_metadata_flag_without_report_profile() -> None:
    assert (
        rs_mod.automation_allows_cross_workspace_journal(
            {"metadata": {"journal_cross_workspace": True}}
        )
        is True
    )
    assert (
        rs_mod.automation_allows_cross_workspace_journal(
            {"metadata": {"journal_cross_workspace": False}}
        )
        is False
    )
    assert (
        rs_mod.automation_allows_cross_workspace_journal(
            {"metadata": {"journal_cross_workspace": "true"}}
        )
        is False
    )
    assert rs_mod.automation_allows_cross_workspace_journal({"metadata": {}}) is False
    assert rs_mod.automation_allows_cross_workspace_journal(None) is False


def test_declaration_uses_canonical_report_profile_parser_and_skill_ownership(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skills_dir = tmp_path / "skills"
    skill_dir = skills_dir / "acme-sector-weekly"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: acme-sector-weekly\n"
        "description: Synthetic sector weekly skill\n"
        "report_profiles:\n"
        "  - sector-weekly-alpha\n"
        "journal_cross_workspace: true\n"
        "---\n\n# Body\n",
        encoding="utf-8",
    )
    other_dir = skills_dir / "acme-plain-weekly"
    other_dir.mkdir(parents=True)
    (other_dir / "SKILL.md").write_text(
        "---\n"
        "name: acme-plain-weekly\n"
        "description: Plain skill without cross-workspace journal\n"
        "report_profiles:\n"
        "  - plain-weekly\n"
        "---\n\n# Body\n",
        encoding="utf-8",
    )
    orig_disabled = dalton_registry.disabled_dalton_skills
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", skills_dir)
    monkeypatch.setattr(
        dalton_registry,
        "disabled_dalton_skills",
        create_autospec(orig_disabled, return_value=frozenset()),
    )

    # Valid report_profile dict matching the declaring skill -> allowed
    assert (
        rs_mod.automation_allows_cross_workspace_journal(
            {
                "instruction": "按 acme-sector-weekly/SKILL.md 执行",
                "metadata": {"report_profile": _valid_report_profile("sector-weekly-alpha")},
            }
        )
        is True
    )
    # Bare string or uppercase profile or missing report_targets -> refused by parse_report_profile
    assert (
        rs_mod.automation_allows_cross_workspace_journal(
            {"metadata": {"report_profile": "sector-weekly-alpha"}}
        )
        is False
    )
    assert (
        rs_mod.automation_allows_cross_workspace_journal(
            {"metadata": {"report_profile": _valid_report_profile("SECTOR-WEEKLY-ALPHA")}}
        )
        is False
    )
    assert (
        rs_mod.automation_allows_cross_workspace_journal(
            {"metadata": {"report_profile": {"profile": "sector-weekly-alpha"}}}
        )
        is False
    )
    # Instruction names a different skill than report_profile -> skill mismatch refused
    assert (
        rs_mod.automation_allows_cross_workspace_journal(
            {
                "instruction": "按 acme-plain-weekly/SKILL.md 执行",
                "metadata": {"report_profile": _valid_report_profile("sector-weekly-alpha")},
            }
        )
        is False
    )
    # Skill without declaration -> refused
    assert (
        rs_mod.automation_allows_cross_workspace_journal(
            {"metadata": {"report_profile": _valid_report_profile("plain-weekly")}}
        )
        is False
    )
    # Disabled skill -> refused
    monkeypatch.setattr(
        dalton_registry,
        "disabled_dalton_skills",
        create_autospec(
            orig_disabled,
            return_value=frozenset({"acme-sector-weekly"}),
        ),
    )
    assert (
        rs_mod.automation_allows_cross_workspace_journal(
            {"metadata": {"report_profile": _valid_report_profile("sector-weekly-alpha")}}
        )
        is False
    )


def test_extract_automation_turn_identity_supports_continuation() -> None:
    cfg = {
        "configurable": {
            "user_id": _OWNER_ID,
            "workspace_id": _SRC_WS_UUID,
            "thread_id": "thread-1",
            "response_id": "run-1",
            REPORT_CONTINUATION_KEY: {
                "automation_id": _AUTO_DECLARED_UUID,
                "execution_id": _EXEC_RUNNING_UUID,
                "run_id": "run-0",
            },
        }
    }
    assert extract_automation_turn_identity(cfg) == {
        "user_id": _OWNER_ID,
        "workspace_id": _SRC_WS_UUID,
        "thread_id": "thread-1",
        "run_id": "run-1",
        "turn_origin_automation_id": _AUTO_DECLARED_UUID,
        "automation_execution_id": _EXEC_RUNNING_UUID,
        "continues_run_id": "run-0",
    }


# ---------------------------------------------------------------------------
# 2. Analyst cross-workspace verdict gate
# ---------------------------------------------------------------------------


def _enable_sharing_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        dalton_settings_mod,
        "is_dalton_sharing_auth_enabled",
        create_autospec(
            dalton_settings_mod.is_dalton_sharing_auth_enabled,
            return_value=True,
        ),
    )


@pytest.mark.asyncio
async def test_analyst_cross_workspace_verdict_allowed_when_declared_and_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_sharing_auth(monkeypatch)
    workspaces = {
        _SRC_WS_UUID: {
            "workspace_id": _SRC_WS_UUID,
            "user_id": _OWNER_ID,
            "name": "行业周报汇总",
            "status": "running",
            "config": {},
        },
        _DST_WS_UUID: {
            "workspace_id": _DST_WS_UUID,
            "user_id": _OWNER_ID,
            "name": "新能源行业",
            "status": "running",
            "config": {},
        },
    }
    exec_verify_spy = create_autospec(
        kt_mod.verify_automation_execution_identity,
        return_value=_verified_exec_row(),
    )
    monkeypatch.setattr(kt_mod, "verify_automation_execution_identity", exec_verify_spy)
    monkeypatch.setattr(
        ws_db_mod,
        "get_workspace",
        create_autospec(ws_db_mod.get_workspace, side_effect=lambda wid: workspaces.get(wid)),
    )
    monkeypatch.setattr(
        auto_db_mod,
        "get_automation",
        create_autospec(
            auto_db_mod.get_automation,
            return_value={
                "automation_id": _AUTO_DECLARED_UUID,
                "user_id": _OWNER_ID,
                "name": "新能源周度动态",
                "metadata": {"journal_cross_workspace": True},
            },
        ),
    )
    verify_spy = create_autospec(
        kt_mod.verify_workspace_access,
        return_value=workspaces[_DST_WS_UUID],
    )
    monkeypatch.setattr(kt_mod, "verify_workspace_access", verify_spy)
    monkeypatch.setattr(
        kt_mod,
        "_resolve_thread_origin",
        create_autospec(kt_mod._resolve_thread_origin, return_value=("automation", "exec-db-stale")),
    )
    monkeypatch.setattr(
        kt_mod,
        "resolve_verdict_signals",
        create_autospec(kt_mod.resolve_verdict_signals, return_value=0),
    )
    from src.dalton.database import watch as watch_db_mod

    monkeypatch.setattr(
        watch_db_mod,
        "verify_signal_refs_in_workspace",
        create_autospec(watch_db_mod.verify_signal_refs_in_workspace, return_value=None),
    )
    append_spy = create_autospec(
        kt_mod.append_verdict,
        return_value={
            "ok": True,
            "verdict_id": "VD-20261210-01",
            "word": "THESIS_STRENGTHENED",
            "message": "Recorded verdict VD-20261210-01",
        },
    )
    monkeypatch.setattr(kt_mod, "append_verdict", append_spy)

    tools = kt_mod.create_knowledge_tools(None, role="analyst")
    k_update, k_verdict, _ = tools
    cfg = {
        "configurable": {
            "user_id": _OWNER_ID,
            "workspace_id": _SRC_WS_UUID,
            "turn_admitted_workspace_id": _SRC_WS_UUID,
            "workspace_owner_id": _OWNER_ID,
            "thread_id": "thread-src-1",
            "run_id": "run-src-1",
            "turn_origin_automation_id": _AUTO_DECLARED_UUID,
            "automation_execution_id": _EXEC_RUNNING_UUID,
        }
    }

    out = await _invoke_tool(
        k_verdict,
        {"verdict": _sample_verdict(), "workspace_id": _DST_WS_UUID},
        config=cfg,
    )
    assert "VD-20261210-01" in out
    exec_verify_spy.assert_awaited_once_with(
        user_id=_OWNER_ID,
        workspace_id=_SRC_WS_UUID,
        thread_id="thread-src-1",
        run_id="run-src-1",
        automation_id=_AUTO_DECLARED_UUID,
        execution_id=_EXEC_RUNNING_UUID,
        continues_run_id=None,
    )
    verify_spy.assert_awaited_once_with(
        _DST_WS_UUID, _OWNER_ID, need="write", channel="cos"
    )
    append_kwargs = append_spy.await_args.kwargs
    assert append_kwargs["workspace_id"] == _DST_WS_UUID
    assert append_kwargs["backend"] is None
    assert append_kwargs["thread_id"] == "thread-src-1"
    assert append_kwargs["run_id"] == "run-src-1"
    assert append_kwargs["automation_execution_id"] == _EXEC_RUNNING_UUID
    assert append_kwargs["proxy_from"] == {
        "workspace_id": _SRC_WS_UUID,
        "automation_id": _AUTO_DECLARED_UUID,
        "workspace_name": "行业周报汇总",
        "automation_name": "新能源周度动态",
    }

    # knowledge_update remains refused even on the same declared automation
    update_out = await _invoke_tool(
        k_update,
        {"doc": "thesis", "ops": [], "reason": "cross ws", "workspace_id": _DST_WS_UUID},
        config=cfg,
    )
    assert "ERROR" in update_out and "只能更新当前工作区" in update_out


@pytest.mark.asyncio
async def test_analyst_cross_workspace_verdict_refuses_agenda_ops_via_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_sharing_auth(monkeypatch)
    workspaces = {
        _SRC_WS_UUID: {"workspace_id": _SRC_WS_UUID, "user_id": _OWNER_ID, "name": "周报汇总", "status": "running", "config": {}},
        _DST_WS_UUID: {"workspace_id": _DST_WS_UUID, "user_id": _OWNER_ID, "name": "目标行业", "status": "running", "config": {}},
    }
    monkeypatch.setattr(
        kt_mod,
        "verify_automation_execution_identity",
        create_autospec(
            kt_mod.verify_automation_execution_identity,
            return_value=_verified_exec_row(),
        ),
    )
    monkeypatch.setattr(
        ws_db_mod,
        "get_workspace",
        create_autospec(ws_db_mod.get_workspace, side_effect=lambda wid: workspaces.get(wid)),
    )
    monkeypatch.setattr(
        auto_db_mod,
        "get_automation",
        create_autospec(
            auto_db_mod.get_automation,
            return_value={
                "automation_id": _AUTO_DECLARED_UUID,
                "user_id": _OWNER_ID,
                "name": "行业周报",
                "metadata": {"journal_cross_workspace": True},
            },
        ),
    )
    monkeypatch.setattr(
        kt_mod,
        "verify_workspace_access",
        create_autospec(kt_mod.verify_workspace_access, return_value=workspaces[_DST_WS_UUID]),
    )
    monkeypatch.setattr(
        kt_mod,
        "_resolve_thread_origin",
        create_autospec(kt_mod._resolve_thread_origin, return_value=("automation", None)),
    )
    from src.dalton.database import watch as watch_db_mod

    monkeypatch.setattr(
        watch_db_mod,
        "verify_signal_refs_in_workspace",
        create_autospec(watch_db_mod.verify_signal_refs_in_workspace, return_value=None),
    )
    insert_spy = create_autospec(db_verdicts_mod.insert_verdict)
    monkeypatch.setattr(db_verdicts_mod, "insert_verdict", insert_spy)

    # Exercises the single agenda_ops check inside service.append_verdict end-to-end
    _, k_verdict, _ = kt_mod.create_knowledge_tools(None, role="analyst")
    out = await _invoke_tool(
        k_verdict,
        {
            "verdict": _sample_verdict(),
            "agenda_ops": [{"op": "set", "path": "/next_validations/V-1/status", "value": "done"}],
            "workspace_id": _DST_WS_UUID,
        },
        config={
            "configurable": {
                "user_id": _OWNER_ID,
                "workspace_id": _SRC_WS_UUID,
                "turn_admitted_workspace_id": _SRC_WS_UUID,
                "workspace_owner_id": _OWNER_ID,
                "thread_id": "thread-1",
                "run_id": "run-1",
                "turn_origin_automation_id": _AUTO_DECLARED_UUID,
                "automation_execution_id": _EXEC_RUNNING_UUID,
            }
        },
    )
    assert "ERROR" in out and "agenda_ops" in out
    insert_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_analyst_cross_workspace_verdict_refuses_forged_or_unverified_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_sharing_auth(monkeypatch)
    exec_verify_spy = create_autospec(
        kt_mod.verify_automation_execution_identity,
        return_value=None,
    )
    monkeypatch.setattr(kt_mod, "verify_automation_execution_identity", exec_verify_spy)
    verify_spy = create_autospec(kt_mod.verify_workspace_access)
    monkeypatch.setattr(kt_mod, "verify_workspace_access", verify_spy)
    append_spy = create_autospec(kt_mod.append_verdict)
    monkeypatch.setattr(kt_mod, "append_verdict", append_spy)

    _, k_verdict, _ = kt_mod.create_knowledge_tools(None, role="analyst")
    expected_hint = "需要由研究总监写入，或在任务声明里打开跨工作区写日志"
    base_cfg = {
        "user_id": _OWNER_ID,
        "workspace_id": _SRC_WS_UUID,
        "turn_admitted_workspace_id": _SRC_WS_UUID,
        "workspace_owner_id": _OWNER_ID,
        "thread_id": "thread-1",
        "run_id": "run-1",
        "turn_origin_automation_id": _AUTO_DECLARED_UUID,
    }

    # Missing automation_execution_id -> refused before DB check
    res_missing = await _invoke_tool(
        k_verdict,
        {"verdict": _sample_verdict(), "workspace_id": _DST_WS_UUID},
        config={"configurable": dict(base_cfg)},
    )
    assert "ERROR" in res_missing and expected_hint in res_missing
    exec_verify_spy.assert_not_awaited()

    # Forged or inactive execution (verify_automation_execution_identity returns None) -> refused
    res_forged = await _invoke_tool(
        k_verdict,
        {"verdict": _sample_verdict(), "workspace_id": _DST_WS_UUID},
        config={"configurable": {**base_cfg, "automation_execution_id": _EXEC_FORGED_UUID}},
    )
    assert "ERROR" in res_forged and expected_hint in res_forged
    exec_verify_spy.assert_awaited_once_with(
        user_id=_OWNER_ID,
        workspace_id=_SRC_WS_UUID,
        thread_id="thread-1",
        run_id="run-1",
        automation_id=_AUTO_DECLARED_UUID,
        execution_id=_EXEC_FORGED_UUID,
        continues_run_id=None,
    )
    verify_spy.assert_not_awaited()
    append_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_analyst_cross_workspace_verdict_refused_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_sharing_auth(monkeypatch)
    home_uuid = home_ws_mod.get_home_workspace_id(_OWNER_ID)
    stand_in_uuid = home_ws_mod.get_home_stand_in_id(_OWNER_ID)

    workspaces = {
        _SRC_WS_UUID: {"workspace_id": _SRC_WS_UUID, "user_id": _OWNER_ID, "status": "running", "config": {}},
        _DST_WS_UUID: {"workspace_id": _DST_WS_UUID, "user_id": _OWNER_ID, "status": "running", "config": {}},
        _COLLEAGUE_WS_UUID: {"workspace_id": _COLLEAGUE_WS_UUID, "user_id": _COLLEAGUE_ID, "status": "running", "config": {}},
        home_uuid: {"workspace_id": home_uuid, "user_id": _OWNER_ID, "status": "running", "is_home": True, "config": {}},
        stand_in_uuid: {
            "workspace_id": stand_in_uuid,
            "user_id": _OWNER_ID,
            "status": "running",
            "config": {home_ws_mod.HOME_STAND_IN_KEY: True},
        },
    }
    automations = {
        _AUTO_UNDECLARED_UUID: {
            "automation_id": _AUTO_UNDECLARED_UUID,
            "user_id": _OWNER_ID,
            "name": "普通任务",
            "metadata": {},
        },
        _AUTO_DECLARED_UUID: {
            "automation_id": _AUTO_DECLARED_UUID,
            "user_id": _OWNER_ID,
            "name": "跨区日志任务",
            "metadata": {"journal_cross_workspace": True},
        },
    }
    monkeypatch.setattr(
        kt_mod,
        "verify_automation_execution_identity",
        create_autospec(
            kt_mod.verify_automation_execution_identity,
            return_value=_verified_exec_row(),
        ),
    )
    monkeypatch.setattr(
        ws_db_mod,
        "get_workspace",
        create_autospec(ws_db_mod.get_workspace, side_effect=lambda wid: workspaces.get(wid)),
    )
    monkeypatch.setattr(
        auto_db_mod,
        "get_automation",
        create_autospec(
            auto_db_mod.get_automation,
            side_effect=lambda aid, uid: automations.get(aid),
        ),
    )
    verify_spy = create_autospec(kt_mod.verify_workspace_access)
    monkeypatch.setattr(kt_mod, "verify_workspace_access", verify_spy)
    append_spy = create_autospec(kt_mod.append_verdict)
    monkeypatch.setattr(kt_mod, "append_verdict", append_spy)

    _, k_verdict, _ = kt_mod.create_knowledge_tools(None, role="analyst")
    expected_hint = "需要由研究总监写入，或在任务声明里打开跨工作区写日志"
    base_cfg = {
        "user_id": _OWNER_ID,
        "workspace_id": _SRC_WS_UUID,
        "turn_admitted_workspace_id": _SRC_WS_UUID,
        "workspace_owner_id": _OWNER_ID,
        "thread_id": "thread-1",
        "run_id": "run-1",
    }

    # Not an automation turn
    res_manual = await _invoke_tool(
        k_verdict,
        {"verdict": _sample_verdict(), "workspace_id": _DST_WS_UUID},
        config={"configurable": dict(base_cfg)},
    )
    assert "ERROR" in res_manual and expected_hint in res_manual

    # Automation without declaration
    res_undeclared = await _invoke_tool(
        k_verdict,
        {"verdict": _sample_verdict(), "workspace_id": _DST_WS_UUID},
        config={
            "configurable": {
                **base_cfg,
                "turn_origin_automation_id": _AUTO_UNDECLARED_UUID,
                "automation_execution_id": _EXEC_RUNNING_UUID,
            }
        },
    )
    assert "ERROR" in res_undeclared and expected_hint in res_undeclared

    # Target belongs to another user (even with declaration)
    res_colleague = await _invoke_tool(
        k_verdict,
        {"verdict": _sample_verdict(), "workspace_id": _COLLEAGUE_WS_UUID},
        config={
            "configurable": {
                **base_cfg,
                "turn_origin_automation_id": _AUTO_DECLARED_UUID,
                "automation_execution_id": _EXEC_RUNNING_UUID,
            }
        },
    )
    assert "ERROR" in res_colleague and expected_hint in res_colleague

    # Target is Home (literal, UUID, uppercase UUID, urn:uuid, and Home stand-in)
    for home_target in (
        "home",
        home_uuid,
        home_uuid.upper(),
        f"urn:uuid:{home_uuid}",
        stand_in_uuid,
    ):
        res_home = await _invoke_tool(
            k_verdict,
            {"verdict": _sample_verdict(), "workspace_id": home_target},
            config={
                "configurable": {
                    **base_cfg,
                    "turn_origin_automation_id": _AUTO_DECLARED_UUID,
                    "automation_execution_id": _EXEC_RUNNING_UUID,
                }
            },
        )
        assert "ERROR" in res_home and expected_hint in res_home, home_target

    verify_spy.assert_not_awaited()
    append_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_uppercase_uuid_of_current_workspace_stays_same_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _SRC_WS_UUID.upper() != _SRC_WS_UUID
    _enable_sharing_auth(monkeypatch)
    fake_backend = create_autospec(SandboxBackend, instance=True)
    monkeypatch.setattr(
        kt_mod,
        "_resolve_thread_origin",
        create_autospec(kt_mod._resolve_thread_origin, return_value=("user", None)),
    )
    monkeypatch.setattr(
        kt_mod,
        "resolve_verdict_signals",
        create_autospec(kt_mod.resolve_verdict_signals, return_value=0),
    )
    from src.dalton.database import watch as watch_db_mod

    monkeypatch.setattr(
        watch_db_mod,
        "verify_signal_refs_in_workspace",
        create_autospec(watch_db_mod.verify_signal_refs_in_workspace, return_value=None),
    )
    append_spy = create_autospec(
        kt_mod.append_verdict,
        return_value={"ok": True, "verdict_id": "VD-20261210-08", "word": "NO_CHANGE", "message": "ok"},
    )
    monkeypatch.setattr(kt_mod, "append_verdict", append_spy)

    _, k_verdict, _ = kt_mod.create_knowledge_tools(fake_backend, role="analyst")
    out = await _invoke_tool(
        k_verdict,
        {"verdict": _sample_verdict(), "workspace_id": _SRC_WS_UUID.upper()},
        config={
            "configurable": {
                "user_id": _OWNER_ID,
                "workspace_id": _SRC_WS_UUID,
                "turn_admitted_workspace_id": _SRC_WS_UUID,
                "workspace_owner_id": _OWNER_ID,
                "thread_id": "thread-1",
                "run_id": "run-1",
            }
        },
    )
    assert out == "ok"
    kwargs = append_spy.await_args.kwargs
    assert kwargs["workspace_id"] == _SRC_WS_UUID
    assert kwargs["proxy_from"] is None
    assert kwargs["backend"] is fake_backend


@pytest.mark.asyncio
async def test_analyst_cross_workspace_verdict_allowed_via_skill_and_continuation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_sharing_auth(monkeypatch)
    skills_dir = tmp_path / "skills"
    skill_dir = skills_dir / "acme-sector-weekly"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: acme-sector-weekly\n"
        "description: Synthetic sector weekly skill\n"
        "report_profiles:\n"
        "  - sector-weekly-alpha\n"
        "journal_cross_workspace: true\n"
        "---\n\n# Body\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", skills_dir)
    monkeypatch.setattr(
        dalton_registry,
        "disabled_dalton_skills",
        create_autospec(dalton_registry.disabled_dalton_skills, return_value=frozenset()),
    )

    workspaces = {
        _SRC_WS_UUID: {"workspace_id": _SRC_WS_UUID, "user_id": _OWNER_ID, "name": "周报源", "status": "running", "config": {}},
        _DST_WS_UUID: {"workspace_id": _DST_WS_UUID, "user_id": _OWNER_ID, "name": "目标行业", "status": "running", "config": {}},
    }
    exec_verify_spy = create_autospec(
        kt_mod.verify_automation_execution_identity,
        return_value=_verified_exec_row(status="failed", run_id="run-cont-1"),
    )
    monkeypatch.setattr(kt_mod, "verify_automation_execution_identity", exec_verify_spy)
    monkeypatch.setattr(
        ws_db_mod,
        "get_workspace",
        create_autospec(ws_db_mod.get_workspace, side_effect=lambda wid: workspaces.get(wid)),
    )
    monkeypatch.setattr(
        auto_db_mod,
        "get_automation",
        create_autospec(
            auto_db_mod.get_automation,
            return_value={
                "automation_id": _AUTO_DECLARED_UUID,
                "user_id": _OWNER_ID,
                "name": "行业周报",
                "instruction": "按 acme-sector-weekly/SKILL.md 执行",
                "metadata": {"report_profile": _valid_report_profile("sector-weekly-alpha")},
            },
        ),
    )
    monkeypatch.setattr(
        kt_mod,
        "verify_workspace_access",
        create_autospec(kt_mod.verify_workspace_access, return_value=workspaces[_DST_WS_UUID]),
    )
    monkeypatch.setattr(
        kt_mod,
        "_resolve_thread_origin",
        create_autospec(kt_mod._resolve_thread_origin, return_value=("automation", None)),
    )
    monkeypatch.setattr(
        kt_mod,
        "resolve_verdict_signals",
        create_autospec(kt_mod.resolve_verdict_signals, return_value=0),
    )
    from src.dalton.database import watch as watch_db_mod

    monkeypatch.setattr(
        watch_db_mod,
        "verify_signal_refs_in_workspace",
        create_autospec(watch_db_mod.verify_signal_refs_in_workspace, return_value=None),
    )
    append_spy = create_autospec(
        kt_mod.append_verdict,
        return_value={"ok": True, "verdict_id": "VD-20261210-09", "word": "NO_CHANGE", "message": "ok"},
    )
    monkeypatch.setattr(kt_mod, "append_verdict", append_spy)

    _, k_verdict, _ = kt_mod.create_knowledge_tools(None, role="analyst")
    out = await _invoke_tool(
        k_verdict,
        {"verdict": _sample_verdict(), "workspace_id": _DST_WS_UUID},
        config={
            "configurable": {
                "user_id": _OWNER_ID,
                "workspace_id": _SRC_WS_UUID,
                "turn_admitted_workspace_id": _SRC_WS_UUID,
                "workspace_owner_id": _OWNER_ID,
                "thread_id": "thread-cont-1",
                "run_id": "run-cont-2",
                REPORT_CONTINUATION_KEY: {
                    "automation_id": _AUTO_DECLARED_UUID,
                    "execution_id": _EXEC_RUNNING_UUID,
                    "run_id": "run-cont-1",
                },
            }
        },
    )
    assert out == "ok"
    exec_verify_spy.assert_awaited_once_with(
        user_id=_OWNER_ID,
        workspace_id=_SRC_WS_UUID,
        thread_id="thread-cont-1",
        run_id="run-cont-2",
        automation_id=_AUTO_DECLARED_UUID,
        execution_id=_EXEC_RUNNING_UUID,
        continues_run_id="run-cont-1",
    )
    assert append_spy.await_args.kwargs["automation_execution_id"] == _EXEC_RUNNING_UUID
    assert append_spy.await_args.kwargs["proxy_from"]["automation_id"] == _AUTO_DECLARED_UUID


# ---------------------------------------------------------------------------
# 3. Service provenance, server execution overwrite, and verdicts.md refresh
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_append_verdict_proxy_overwrites_execution_id_skips_agenda_and_refreshes_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inserted_rows: list[dict[str, Any]] = []

    async def _fake_insert(**kwargs: Any) -> dict[str, Any]:
        payload = {
            **kwargs["verdict"],
            "id": "VD-20261210-01",
            "at": "2026-12-10T10:00:00Z",
        }
        row = {
            "verdict_id": "VD-20261210-01",
            "word": payload["verdict"],
            "verdict_at": "2026-12-10T10:00:00Z",
            "origin_type": kwargs["origin_type"],
            "conversation_thread_id": kwargs["thread_id"],
            "run_id": kwargs["run_id"],
            "automation_execution_id": kwargs["automation_execution_id"],
            "payload": payload,
        }
        inserted_rows.append(row)
        return row

    monkeypatch.setattr(
        db_verdicts_mod,
        "insert_verdict",
        create_autospec(db_verdicts_mod.insert_verdict, side_effect=_fake_insert),
    )
    monkeypatch.setattr(
        db_verdicts_mod,
        "list_verdicts",
        create_autospec(db_verdicts_mod.list_verdicts, side_effect=lambda *a, **kw: list(inserted_rows)),
    )
    monkeypatch.setattr(
        db_knowledge_mod,
        "latest_valid_version",
        create_autospec(db_knowledge_mod.latest_valid_version, return_value=None),
    )
    apply_update_spy = create_autospec(knowledge_service.apply_update)
    monkeypatch.setattr(knowledge_service, "apply_update", apply_update_spy)
    monkeypatch.setattr(
        knowledge_service,
        "resolve_workspace_profile",
        create_autospec(knowledge_service.resolve_workspace_profile, return_value="sector"),
    )
    cos_write_spy = create_autospec(
        sec_tools_mod.workspace_file_write_cos,
        return_value=sec_commands_mod.success_command(
            {"success": True, "workspace_id": _DST_WS_UUID, "path": "verdicts.md", "size": 100},
            "tc-1",
        ),
    )
    monkeypatch.setattr(sec_tools_mod, "workspace_file_write_cos", cos_write_spy)

    # Model supplies a spoofed trigger.automation_execution_id; server must overwrite it
    model_verdict = _sample_verdict(
        trigger={
            "kind": "internal_material",
            "ref": "weekly-digest-01",
            "automation_execution_id": "spoofed-exec-from-model",
        }
    )
    res = await knowledge_service.append_verdict(
        user_id=_OWNER_ID,
        workspace_id=_DST_WS_UUID,
        verdict=model_verdict,
        backend=None,
        thread_id="thread-src-1",
        run_id="run-src-1",
        tool_call_id="tc-1",
        origin_type="automation",
        automation_execution_id=_EXEC_RUNNING_UUID,
        skip_access_check=True,
        proxy_from={
            "workspace_id": _SRC_WS_UUID,
            "automation_id": _AUTO_DECLARED_UUID,
            "workspace_name": "周报汇总",
            "automation_name": "行业周报",
        },
    )

    assert res["ok"] is True
    assert "Rendered verdicts.md." in res["message"]
    assert len(inserted_rows) == 1
    row = inserted_rows[0]
    assert row["origin_type"] == "director_proxy"
    assert row["conversation_thread_id"] == "thread-src-1"
    assert row["run_id"] == "run-src-1"
    assert row["automation_execution_id"] == _EXEC_RUNNING_UUID
    assert row["payload"]["trigger"]["kind"] == "director"
    assert row["payload"]["trigger"]["automation_execution_id"] == _EXEC_RUNNING_UUID
    assert row["payload"]["proxy_from"] == {
        "workspace_id": _SRC_WS_UUID,
        "automation_id": _AUTO_DECLARED_UUID,
        "workspace_name": "周报汇总",
        "automation_name": "行业周报",
    }
    assert validate_verdict(row["payload"]).ok
    apply_update_spy.assert_not_awaited()

    cos_write_spy.assert_awaited_once()
    call_kwargs = cos_write_spy.await_args.kwargs
    assert call_kwargs["workspace_id"] == _DST_WS_UUID
    assert call_kwargs["path"] == "verdicts.md"
    assert "研究总监代写 · 来自周报汇总的行业周报" in call_kwargs["content"]


@pytest.mark.asyncio
async def test_append_verdict_proxy_reports_unrendered_and_does_not_write_storage_when_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inserted_rows: list[dict[str, Any]] = []

    async def _fake_insert(**kwargs: Any) -> dict[str, Any]:
        payload = {
            **kwargs["verdict"],
            "id": "VD-20261210-02",
            "at": "2026-12-10T11:00:00Z",
        }
        row = {
            "verdict_id": "VD-20261210-02",
            "word": payload["verdict"],
            "verdict_at": "2026-12-10T11:00:00Z",
            "origin_type": kwargs["origin_type"],
            "payload": payload,
        }
        inserted_rows.append(row)
        return row

    monkeypatch.setattr(
        db_verdicts_mod,
        "insert_verdict",
        create_autospec(db_verdicts_mod.insert_verdict, side_effect=_fake_insert),
    )
    monkeypatch.setattr(
        db_verdicts_mod,
        "list_verdicts",
        create_autospec(db_verdicts_mod.list_verdicts, side_effect=lambda *a, **kw: list(inserted_rows)),
    )
    monkeypatch.setattr(
        db_knowledge_mod,
        "latest_valid_version",
        create_autospec(db_knowledge_mod.latest_valid_version, return_value=None),
    )
    monkeypatch.setattr(
        knowledge_service,
        "resolve_workspace_profile",
        create_autospec(knowledge_service.resolve_workspace_profile, return_value="company"),
    )
    cos_write_spy = create_autospec(
        sec_tools_mod.workspace_file_write_cos,
        return_value=sec_commands_mod.error_command(
            "Cannot write files — workspace is stopped. Wait for it to be running.",
            "tc-2",
        ),
    )
    monkeypatch.setattr(sec_tools_mod, "workspace_file_write_cos", cos_write_spy)
    upsert_spy = create_autospec(ws_file_db_mod.bulk_upsert_files, return_value=1)
    monkeypatch.setattr(ws_file_db_mod, "bulk_upsert_files", upsert_spy)

    res = await knowledge_service.append_verdict(
        user_id=_OWNER_ID,
        workspace_id=_DST_WS_UUID,
        verdict=_sample_verdict(),
        backend=None,
        tool_call_id="tc-2",
        automation_execution_id=_EXEC_RUNNING_UUID,
        skip_access_check=True,
        proxy_from={
            "workspace_id": _SRC_WS_UUID,
            "automation_id": _AUTO_DECLARED_UUID,
            "workspace_name": "周报汇总",
            "automation_name": "行业周报",
        },
    )

    assert res["ok"] is True
    assert "Rendered verdicts.md" not in res["message"]
    assert "verdicts.md 未刷新" in res["message"]
    assert "判断已入库" in res["message"]
    cos_write_spy.assert_awaited_once()
    upsert_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_append_verdict_non_proxy_strips_caller_proxy_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []

    async def _fake_insert(**kwargs: Any) -> dict[str, Any]:
        captured.append(kwargs)
        return {
            "verdict_id": "VD-20261210-03",
            "word": kwargs["verdict"]["verdict"],
            "verdict_at": "2026-12-10T12:00:00Z",
            "payload": {**kwargs["verdict"], "id": "VD-20261210-03", "at": "2026-12-10T12:00:00Z"},
        }

    monkeypatch.setattr(
        db_verdicts_mod,
        "insert_verdict",
        create_autospec(db_verdicts_mod.insert_verdict, side_effect=_fake_insert),
    )
    monkeypatch.setattr(
        db_knowledge_mod,
        "latest_valid_version",
        create_autospec(db_knowledge_mod.latest_valid_version, return_value=None),
    )
    monkeypatch.setattr(
        db_knowledge_mod,
        "latest_version",
        create_autospec(db_knowledge_mod.latest_version, return_value=None),
    )

    spoofed = _sample_verdict(
        proxy_from={"workspace_id": _SRC_WS_UUID, "automation_id": _AUTO_DECLARED_UUID}
    )
    res = await knowledge_service.append_verdict(
        user_id=_OWNER_ID,
        workspace_id=_SRC_WS_UUID,
        verdict=spoofed,
        backend=None,
        origin_type="user",
        skip_access_check=True,
    )
    assert res["ok"] is True
    assert "proxy_from" not in captured[0]["verdict"]
    assert captured[0]["origin_type"] == "user"


# ---------------------------------------------------------------------------
# 4. verdicts.md rendering
# ---------------------------------------------------------------------------


def test_render_verdicts_md_labels_director_proxy_and_preserves_regular_rows() -> None:
    proxied_named = {
        "verdict_id": "VD-20261210-01",
        "word": "THESIS_STRENGTHENED",
        "verdict_at": "2026-12-10T09:00:00+00:00",
        "origin_type": "director_proxy",
        "payload": {
            **_sample_verdict(),
            "trigger": {"kind": "director", "ref": "weekly-01"},
            "proxy_from": {
                "workspace_id": _SRC_WS_UUID,
                "automation_id": _AUTO_DECLARED_UUID,
                "workspace_name": "周报工作区",
                "automation_name": "行业周报任务",
            },
        },
    }
    proxied_ids_only = {
        "verdict_id": "VD-20261210-02",
        "word": "NO_CHANGE",
        "verdict_at": "2026-12-10T08:00:00+00:00",
        "origin_type": "director_proxy",
        "payload": {
            **_sample_verdict(verdict="NO_CHANGE", event="常规跟踪无变化"),
            "trigger": {"kind": "director"},
            "proxy_from": {
                "workspace_id": _SRC_WS_UUID,
                "automation_id": _AUTO_DECLARED_UUID,
            },
        },
    }
    regular = {
        "verdict_id": "VD-20261210-03",
        "word": "NO_CHANGE",
        "verdict_at": "2026-12-10T07:00:00+00:00",
        "origin_type": "user",
        "payload": _sample_verdict(verdict="NO_CHANGE", event="本工作区自主判断"),
    }

    out = render_verdicts_md([proxied_named, proxied_ids_only, regular], ticker="储能行业")
    assert out.count("| 结论 ID |") == 1
    assert "【研究总监代写 · 来自周报工作区的行业周报任务】行业装机量同比增速回升至 32%" in out
    assert f"【研究总监代写 · 来自{_SRC_WS_UUID}的{_AUTO_DECLARED_UUID}】常规跟踪无变化" in out
    assert "| 本工作区自主判断 |" in out
    assert "【研究总监代写" not in out.splitlines()[-1]


# ---------------------------------------------------------------------------
# 5. Step 2: knowledge_read & list_verdicts origin_type filtering
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_knowledge_read_verdicts_filters_by_origin_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proxy_row = {
        "verdict_id": "VD-20261211-01",
        "word": "THESIS_STRENGTHENED",
        "origin_type": "director_proxy",
        "conversation_thread_id": "thread-src-1",
        "run_id": "run-src-1",
        "automation_execution_id": _EXEC_RUNNING_UUID,
    }
    regular_row = {
        "verdict_id": "VD-20261211-02",
        "word": "NO_CHANGE",
        "origin_type": "user",
        "conversation_thread_id": "thread-dst-1",
        "run_id": "run-dst-1",
        "automation_execution_id": None,
    }
    all_rows = [proxy_row, regular_row]

    async def _fake_list_verdicts(
        workspace_id: str,
        limit: int = 60,
        since: Any = None,
        origin_type: str | None = None,
    ) -> list[dict[str, Any]]:
        if origin_type is not None:
            return [r for r in all_rows if r.get("origin_type") == origin_type][:limit]
        return list(all_rows)[:limit]

    list_spy = create_autospec(
        db_verdicts_mod.list_verdicts,
        side_effect=_fake_list_verdicts,
    )
    monkeypatch.setattr(db_verdicts_mod, "list_verdicts", list_spy)
    monkeypatch.setattr(
        db_knowledge_mod,
        "list_all_latest_for_workspace",
        create_autospec(db_knowledge_mod.list_all_latest_for_workspace, return_value={}),
    )
    monkeypatch.setattr(
        kt_mod,
        "verify_workspace_access",
        create_autospec(
            kt_mod.verify_workspace_access,
            return_value={"workspace_id": _DST_WS_UUID, "user_id": _OWNER_ID},
        ),
    )

    _, _, k_read = kt_mod.create_knowledge_tools(None, role="chief_of_staff")
    cfg = {
        "configurable": {
            "user_id": _OWNER_ID,
            "workspace_id": "home",
        }
    }

    # With origin_type="director_proxy" -> returns only proxy rows and forwards arg
    out_filtered = await _invoke_tool(
        k_read,
        {
            "workspace_id": _DST_WS_UUID,
            "doc": "verdicts",
            "limit": 10,
            "origin_type": "director_proxy",
        },
        config=cfg,
    )
    data_filtered = json.loads(out_filtered)
    assert data_filtered["ok"] is True
    assert [v["verdict_id"] for v in data_filtered["verdicts"]] == ["VD-20261211-01"]
    assert data_filtered["verdicts"][0]["conversation_thread_id"] == "thread-src-1"
    list_spy.assert_awaited_once_with(
        _DST_WS_UUID,
        limit=10,
        origin_type="director_proxy",
    )

    # Without origin_type -> behavior unchanged (returns all rows)
    list_spy.reset_mock()
    out_all_verdicts = await _invoke_tool(
        k_read,
        {
            "workspace_id": _DST_WS_UUID,
            "doc": "verdicts",
            "limit": 10,
        },
        config=cfg,
    )
    data_all_verdicts = json.loads(out_all_verdicts)
    assert data_all_verdicts["ok"] is True
    assert [v["verdict_id"] for v in data_all_verdicts["verdicts"]] == [
        "VD-20261211-01",
        "VD-20261211-02",
    ]
    list_spy.assert_awaited_once_with(
        _DST_WS_UUID,
        limit=10,
        origin_type=None,
    )

    # With doc="all" -> origin_type only applies to doc="verdicts"
    list_spy.reset_mock()
    out_doc_all = await _invoke_tool(
        k_read,
        {
            "workspace_id": _DST_WS_UUID,
            "doc": "all",
            "limit": 10,
            "origin_type": "director_proxy",
        },
        config=cfg,
    )
    data_doc_all = json.loads(out_doc_all)
    assert data_doc_all["ok"] is True
    assert len(data_doc_all["verdicts"]) == 2
    list_spy.assert_awaited_once_with(_DST_WS_UUID, limit=10)


@pytest.mark.asyncio
async def test_list_verdicts_sql_origin_type_with_and_without_since(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed: list[tuple[str, tuple[Any, ...]]] = []

    class _CurSpec:
        async def __aenter__(self) -> _CurSpec: ...
        async def __aexit__(self, *args: Any) -> None: ...
        async def execute(self, sql: str, params: Any = None) -> None: ...
        async def fetchall(self) -> list[dict[str, Any]]: ...

    class _ConnSpec:
        async def __aenter__(self) -> _ConnSpec: ...
        async def __aexit__(self, *args: Any) -> None: ...
        def cursor(self, **kwargs: Any) -> _CurSpec: ...

    cur = create_autospec(_CurSpec, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = None

    async def _exec(sql: str, params: Any = None) -> None:
        executed.append((" ".join(sql.split()), tuple(params or ())))

    cur.execute.side_effect = _exec
    cur.fetchall.return_value = []

    conn = create_autospec(_ConnSpec, instance=True)
    conn.__aenter__.return_value = conn
    conn.__aexit__.return_value = None
    conn.cursor.return_value = cur

    monkeypatch.setattr(
        db_verdicts_mod,
        "get_db_connection",
        create_autospec(db_verdicts_mod.get_db_connection, return_value=conn),
    )

    await db_verdicts_mod.list_verdicts(_DST_WS_UUID, limit=15)
    await db_verdicts_mod.list_verdicts(
        _DST_WS_UUID, limit=15, origin_type="director_proxy"
    )
    await db_verdicts_mod.list_verdicts(
        _DST_WS_UUID, limit=15, since="2026-12-01T00:00:00Z"
    )
    await db_verdicts_mod.list_verdicts(
        _DST_WS_UUID,
        limit=15,
        since="2026-12-01T00:00:00Z",
        origin_type="director_proxy",
    )

    assert len(executed) == 4
    # 1. No since, no origin_type
    assert "WHERE workspace_id = %s ORDER BY" in executed[0][0]
    assert "origin_type" not in executed[0][0].split("WHERE", 1)[1]
    assert executed[0][1] == (_DST_WS_UUID, 15)
    # 2. No since, with origin_type
    assert "WHERE workspace_id = %s AND origin_type = %s ORDER BY" in executed[1][0]
    assert executed[1][1] == (_DST_WS_UUID, "director_proxy", 15)
    # 3. With since, no origin_type
    assert "WHERE workspace_id = %s AND verdict_at >= %s ORDER BY" in executed[2][0]
    assert "origin_type" not in executed[2][0].split("WHERE", 1)[1]
    assert executed[2][1] == (_DST_WS_UUID, "2026-12-01T00:00:00Z", 15)
    # 4. With since, with origin_type
    assert (
        "WHERE workspace_id = %s AND verdict_at >= %s AND origin_type = %s ORDER BY"
        in executed[3][0]
    )
    assert executed[3][1] == (
        _DST_WS_UUID,
        "2026-12-01T00:00:00Z",
        "director_proxy",
        15,
    )
