"""Unit tests and byte-for-byte legacy parity tests for ``src.dalton.confirm_tokens``."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from unittest.mock import create_autospec
from uuid import UUID

import pytest
from fastapi import HTTPException

from src.dalton.channels.card_sender import ChannelCardSender
from src.dalton.confirm_tokens import (
    compute_confirm_token,
    extract_decision_confirm_token,
    verify_confirm_token,
)
from src.dalton.mandate import MandateSnapshot
from src.dalton.services import card_push as card_push_svc
from src.dalton.services import company_task_approval as company_task_svc
from src.dalton.services import personal_integration_approval as personal_int_svc
from src.dalton.services import report_delivery as rd_svc
from src.dalton.services.card_push import CheckedCardPush
from src.dalton.services.report_delivery import CheckedTarget
from src.dalton.tools import (
    card_push_tools,
    mandate_tools,
    notify_tools,
    report_delivery_tools,
    thread_model_tools,
    workspace_switch_tools,
)
from src.llms.llm import ModelConfig
from src.server.database import automation as auto_db
from src.server.database import user as user_db
from src.server.dependencies.principal import Principal
from src.tools.secretary._commands import hitl_confirm as real_hitl_confirm


# Golden SHA-256 hex digests computed by the pre-consolidation tool helpers on fixed inputs.
GOLDEN_MANDATE_DIRECT = "20bb45e742c74e1fd55ae53f29b5a76506afa1db1d0b7f3c7021deace8dea3d1"
GOLDEN_MANDATE_TOOL = "f5c11322217a6fe7c77be59240b4cc71ac542708af6b99324732c26c034b3291"
GOLDEN_THREAD_MODEL_DIRECT = "9968c3e0642f732330dcc442d8f2b2551990281aec0589a8cd9029fae607f7e3"
GOLDEN_THREAD_MODEL_TOOL = "b02218b41ab141823e0efe3ab0bb399dea11a6cdf2a2fb91069a1e2a5581c947"
GOLDEN_NOTIFY_SET_ROUTE_NORMALIZED = (
    "c58eaa16634ecbc8003f5d3b543c54cdd7f7ecc011aa9868aeb39d05145d47d0"
)
GOLDEN_NOTIFY_SET_ROUTE_TOOL = (
    "7eb0dca008510e93223fbf50917c022b07f4ed75856e49bdecf494ea610c5f38"
)
GOLDEN_NOTIFY_RENAME_TOOL = (
    "07748967e35776aa7e9150a5062ce2750ee9242af08ab12f72e6dcc127ad01d5"
)
GOLDEN_WS_SWITCH_NON_ASCII = (
    "39a9223b8f2284a857e65518e452726f132cc3913e3e8324f2fdd03e4570edf9"
)
GOLDEN_WS_SWITCH_TOOL = (
    "070d0ec8cf7e6d8314b38e319d91834a0e6755fc7cd307a045dc5a1d4d87e91a"
)
GOLDEN_CARD_PUSH_TOOL = (
    "5d350c43d42811ce6396880522576c4f305674fdc76d6f403cb767f602e1a6bf"
)
GOLDEN_REPORT_DELIVERY = (
    "fe4ea5426556f6f95bb1da0edfc432e1d62ef1f8f44f9d938f46001d6be60fee"
)
GOLDEN_COMPANY_TASK = (
    "626147c33127eac0356addcd73f6abef1103c21e79ec0c63c94e7ce626dd734f"
)
GOLDEN_PERSONAL_CANONICAL = (
    "e408980971f8d6255c828b481a7370f1c57ea4ec63268cbb126d1cdb91431cb7"
)
GOLDEN_PERSONAL_CALENDAR = (
    "677061faf608cd0be3b25b7da663c7343b59674c1434e04871daa9038dd1d981"
)
GOLDEN_PERSONAL_ELICITATION = (
    "d79ef81b2a9e682a9f036873e83e76e42ad181dddb287f76247bff7c8916ae13"
)


# ---------------------------------------------------------------------------
# 1. Core helpers: compute / verify / extract
# ---------------------------------------------------------------------------


def test_compute_verify_and_extract_edge_cases() -> None:
    tok_utf8 = compute_confirm_token("team:mandate", {"label": "默认", "b": 2, "a": 1})
    tok_reordered = compute_confirm_token("team:mandate", {"a": 1, "b": 2, "label": "默认"})
    assert tok_utf8 == tok_reordered
    assert len(tok_utf8) == 64

    tok_ascii = compute_confirm_token(
        "team:mandate", {"label": "默认", "b": 2, "a": 1}, ensure_ascii=True
    )
    assert tok_ascii != tok_utf8

    assert verify_confirm_token(tok_utf8, tok_utf8) is True
    assert verify_confirm_token(tok_utf8, tok_ascii) is False
    assert verify_confirm_token(None, tok_utf8) is False
    assert verify_confirm_token(tok_utf8, None) is False
    assert verify_confirm_token("", "") is False
    # Non-ASCII and lone surrogate strings must return False cleanly without raising.
    assert verify_confirm_token("tökén", tok_utf8) is False
    assert verify_confirm_token(f"{tok_utf8}\u00a0", tok_utf8) is False
    assert verify_confirm_token("\ud800", tok_utf8) is False
    assert verify_confirm_token(f"{tok_utf8}\udcff", tok_utf8) is False
    surrogate_extracted = extract_decision_confirm_token(
        {"decisions": [{"type": "approve", "confirm_token": "\ud800bad"}]}
    )
    assert surrogate_extracted == "\ud800bad"
    assert verify_confirm_token(surrogate_extracted, tok_utf8) is False

    # Extract from dict and Pydantic-style object answers.
    assert extract_decision_confirm_token(
        {"decisions": [{"type": "approve", "confirm_token": f"  {tok_utf8}\n"}]}
    ) == tok_utf8

    @dataclass
    class _Decision:
        confirm_token: str | None

    @dataclass
    class _Answer:
        decisions: Any

    assert extract_decision_confirm_token(_Answer([_Decision(tok_utf8)])) == tok_utf8
    # Non-ASCII whitespace stays visible so verify_confirm_token rejects it as a mismatch.
    nbsp_extracted = extract_decision_confirm_token(
        {"decisions": [{"confirm_token": f"{tok_utf8}\u00a0"}]}
    )
    assert nbsp_extracted == f"{tok_utf8}\u00a0"
    assert verify_confirm_token(nbsp_extracted, tok_utf8) is False

    # Reject empty/malformed shapes.
    assert extract_decision_confirm_token(None) is None
    assert extract_decision_confirm_token({}) is None
    assert extract_decision_confirm_token({"decisions": []}) is None
    assert extract_decision_confirm_token({"decisions": "abc"}) is None
    assert extract_decision_confirm_token({"decisions": b"abc"}) is None
    assert extract_decision_confirm_token({"decisions": [{"confirm_token": "   "}]}) is None


def test_local_confirm_token_duplicates_are_removed() -> None:
    assert not hasattr(mandate_tools, "_confirm_token")
    assert not hasattr(thread_model_tools, "_account_confirm_token")
    assert not hasattr(notify_tools, "_compute_confirm_token")
    assert not hasattr(notify_tools, "_extract_confirm_token")
    assert not hasattr(workspace_switch_tools, "_confirm_token")
    assert not hasattr(card_push_tools, "_confirm_token")
    assert not hasattr(report_delivery_tools, "_extract_confirm_token")
    assert not hasattr(rd_svc, "_extract_interrupt_answer_confirm_token")
    assert not hasattr(company_task_svc, "_tokens_equal")


# ---------------------------------------------------------------------------
# 2. Byte-for-byte parity with pre-change tokens across all migrated tools
# ---------------------------------------------------------------------------


def test_direct_legacy_golden_vectors_match_byte_for_byte() -> None:
    assert (
        compute_confirm_token(
            "team:mandate",
            {
                "revision": 3,
                "stored": {
                    "before": {"long_hurdle_annual": 0.15},
                    "after": {"long_hurdle_annual": 0.18},
                },
                "shown": {
                    "before": {"long_hurdle_annual": 0.15, "label": "默认"},
                    "after": {"long_hurdle_annual": 0.18, "label": "修改后"},
                },
            },
        )
        == GOLDEN_MANDATE_DIRECT
    )

    assert (
        compute_confirm_token(
            "set_account_default",
            {
                "user_id": "u-alice",
                "tool_call_id": "tc-001",
                "before": {
                    "shown": {"默认模型": "Gemini 4 Carbon", "搜索引擎": "未设置（使用系统默认）"},
                    "model_preference": {"preferred_model": "gemini-4-carbon-medium-oauth"},
                    "other_preference": {"search_engine": None},
                },
                "model_preference": {"preferred_model": "gemini-4-neon-high-oauth"},
                "other_preference": {"search_engine": "serper"},
                "apply_default_to": "default_only",
            },
            scope_key="action",
            ensure_ascii=True,
        )
        == GOLDEN_THREAD_MODEL_DIRECT
    )

    assert (
        notify_tools._notify_confirm_token(
            " set_route ",
            user_id=" u-alice ",
            automation_id=" auto-1 ",
            route_key=" automation:auto-1 ",
            targets=[" feishu:user:ou_b ", "feishu:user:ou_a", ""],
        )
        == GOLDEN_NOTIFY_SET_ROUTE_NORMALIZED
    )

    assert (
        compute_confirm_token(
            "set_team_memory",
            {"user_id": "u-alice", "scope": "ws-中文-1", "enabled": True},
            scope_key="action",
            ensure_ascii=True,
        )
        == GOLDEN_WS_SWITCH_NON_ASCII
    )


@pytest.mark.asyncio
async def test_mandate_tool_emits_identical_pre_change_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []

    def _capture(_action_type: str, payload: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        captured.append(dict(payload))
        return False, {"decisions": [{"type": "reject"}]}

    monkeypatch.setattr(
        mandate_tools,
        "classify_owner_tier",
        create_autospec(mandate_tools.classify_owner_tier, return_value="admin"),
    )
    monkeypatch.setattr(
        mandate_tools,
        "read_mandate_overrides",
        create_autospec(
            mandate_tools.read_mandate_overrides,
            return_value=MandateSnapshot(overrides={}, revision=3),
        ),
    )
    monkeypatch.setattr(
        mandate_tools,
        "hitl_confirm",
        create_autospec(real_hitl_confirm, side_effect=_capture),
    )

    (tool,) = mandate_tools.build_mandate_tools(role="chief_of_staff")
    await tool.ainvoke(
        {
            "name": tool.name,
            "args": {"action": "set", "values": {"long_hurdle_annual": 0.18}},
            "id": "tc-mandate-1",
            "type": "tool_call",
        },
        config={"configurable": {"user_id": "u-admin"}},
    )
    assert len(captured) == 1
    assert captured[0]["confirm_token"] == GOLDEN_MANDATE_TOOL


@pytest.mark.asyncio
async def test_thread_model_account_defaults_emits_identical_pre_change_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.dalton.llm.account_defaults as acct_mod

    catalog = {
        "model-a": {"display_name": "Model A", "visible": True, "provider": "p"},
        "model-b": {"display_name": "Model B", "visible": True, "provider": "p"},
    }
    mc = create_autospec(ModelConfig, instance=True)
    mc.llm_config = catalog
    mc.get_model_config.side_effect = catalog.get
    mc.get_provider_info.return_value = {}
    mc.listed_models.return_value = list(catalog.items())

    captured: list[dict[str, Any]] = []

    def _capture(_action_type: str, payload: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        captured.append(dict(payload))
        return False, {"decisions": [{"type": "reject"}]}

    monkeypatch.setattr(
        user_db,
        "get_user_preferences",
        create_autospec(
            user_db.get_user_preferences,
            return_value={
                "model_preference": {"preferred_model": "model-a"},
                "other_preference": {},
            },
        ),
    )
    monkeypatch.setattr(
        thread_model_tools.LLMFactory,
        "get_model_config",
        create_autospec(thread_model_tools.LLMFactory.get_model_config, return_value=mc),
    )
    monkeypatch.setattr(
        thread_model_tools,
        "rows_available",
        create_autospec(thread_model_tools.rows_available, return_value=catalog),
    )
    monkeypatch.setattr(
        acct_mod,
        "validate_account_defaults",
        create_autospec(acct_mod.validate_account_defaults, return_value=None),
    )
    monkeypatch.setattr(
        thread_model_tools,
        "hitl_confirm",
        create_autospec(real_hitl_confirm, side_effect=_capture),
    )

    await thread_model_tools._set_account_defaults(
        "u-alice",
        model="model-b",
        background_model=None,
        reasoning_effort=None,
        search_engine=None,
        tool_call_id="tc-account-1",
    )
    assert len(captured) == 1
    assert captured[0]["confirm_token"] == GOLDEN_THREAD_MODEL_TOOL


@pytest.mark.asyncio
async def test_notify_tools_emit_identical_pre_change_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.dalton.access_tiers as access_tiers_mod
    import src.dalton.notify.groups as groups_mod

    captured: list[dict[str, Any]] = []

    def _capture(_action_type: str, payload: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        captured.append(dict(payload))
        return False, {"decisions": [{"type": "reject"}]}

    monkeypatch.setattr(
        access_tiers_mod,
        "get_user_tier",
        create_autospec(access_tiers_mod.get_user_tier, return_value="internal"),
    )
    discover_mock = create_autospec(
        groups_mod.discover_feishu_notify_groups,
        return_value=[],
    )
    monkeypatch.setattr(groups_mod, "discover_feishu_notify_groups", discover_mock)
    monkeypatch.setattr(notify_tools, "discover_feishu_notify_groups", discover_mock)

    monkeypatch.setattr(
        auto_db,
        "list_all_automations",
        create_autospec(
            auto_db.list_all_automations,
            return_value=[{"automation_id": "a-1", "name": "Daily Watch"}],
        ),
    )
    monkeypatch.setattr(
        notify_tools,
        "resolve_dalton_notify_enabled",
        create_autospec(notify_tools.resolve_dalton_notify_enabled, return_value=True),
    )
    monkeypatch.setattr(
        notify_tools,
        "resolve_dalton_notify_targets",
        create_autospec(
            notify_tools.resolve_dalton_notify_targets,
            return_value=["feishu:user:ou_beta2", "feishu:user:ou_alpha1"],
        ),
    )
    monkeypatch.setattr(
        notify_tools,
        "resolve_dalton_notify_target_labels",
        create_autospec(
            notify_tools.resolve_dalton_notify_target_labels,
            return_value={"feishu:user:ou_alpha1": "原名"},
        ),
    )
    monkeypatch.setattr(
        notify_tools,
        "hitl_confirm",
        create_autospec(real_hitl_confirm, side_effect=_capture),
    )

    (tool,) = notify_tools.create_notify_tools()
    await tool.ainvoke(
        {
            "name": tool.name,
            "args": {
                "action": "set_route",
                "automation": "Daily Watch",
                "targets": ["feishu:user:ou_beta2", "feishu:user:ou_alpha1"],
            },
            "id": "tc-notify-1",
            "type": "tool_call",
        },
        config={"configurable": {"user_id": "u-alice"}},
    )
    await tool.ainvoke(
        {
            "name": tool.name,
            "args": {
                "action": "rename_target",
                "target": "feishu:user:ou_alpha1",
                "label": "张三",
            },
            "id": "tc-notify-2",
            "type": "tool_call",
        },
        config={"configurable": {"user_id": "u-alice"}},
    )
    assert len(captured) == 2
    assert captured[0]["confirm_token"] == GOLDEN_NOTIFY_SET_ROUTE_TOOL
    assert captured[1]["confirm_token"] == GOLDEN_NOTIFY_RENAME_TOOL


@pytest.mark.asyncio
async def test_workspace_switch_tool_emits_identical_pre_change_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []

    def _capture(_action_type: str, payload: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        captured.append(dict(payload))
        return False, {"decisions": [{"type": "reject"}]}

    monkeypatch.setattr(
        workspace_switch_tools,
        "_read_team_memory",
        create_autospec(
            workspace_switch_tools._read_team_memory,
            return_value={"scope": "home", "enabled": True, "can_edit": True},
        ),
    )
    monkeypatch.setattr(
        workspace_switch_tools,
        "hitl_confirm",
        create_autospec(real_hitl_confirm, side_effect=_capture),
    )

    (tool,) = workspace_switch_tools.create_workspace_switch_tools()
    await tool.ainvoke(
        {
            "name": tool.name,
            "args": {"action": "set_team_memory", "enabled": False},
            "id": "tc-ws-1",
            "type": "tool_call",
        },
        config={"configurable": {"user_id": "u-alice"}},
    )
    assert len(captured) == 1
    assert captured[0]["confirm_token"] == GOLDEN_WS_SWITCH_TOOL


@pytest.mark.asyncio
async def test_card_push_tool_emits_identical_pre_change_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []

    def _capture(_action_type: str, payload: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        captured.append(dict(payload))
        return False, {"decisions": [{"type": "reject"}]}

    fake_sender = create_autospec(ChannelCardSender, instance=True)
    fake_sender.preview_lines.return_value = ["Preview line"]
    fake_checked = CheckedCardPush(
        sender=fake_sender,
        cards=[{"header": {"title": {"content": "Title"}}}],
        content_sha256="deadbeef" * 8,
        targets=[
            CheckedTarget(canonical="feishu:chat:oc_b", kind="group", label="群 B"),
            CheckedTarget(canonical="feishu:user:ou_a", kind="dm", label="本人私信"),
        ],
        tier="internal",
    )

    monkeypatch.setattr(
        card_push_tools,
        "outbound_refusal",
        create_autospec(card_push_tools.outbound_refusal, return_value=None),
    )
    monkeypatch.setattr(
        card_push_tools,
        "is_unattended_automation_turn",
        create_autospec(card_push_tools.is_unattended_automation_turn, return_value=False),
    )
    monkeypatch.setattr(
        card_push_tools,
        "card_push_id",
        create_autospec(
            card_push_svc.card_push_id,
            return_value="11111111-2222-4333-8444-555555555555",
        ),
    )
    monkeypatch.setattr(
        card_push_tools,
        "check_card_push",
        create_autospec(card_push_svc.check_card_push, return_value=fake_checked),
    )
    monkeypatch.setattr(
        card_push_tools,
        "get_user",
        create_autospec(user_db.get_user, return_value={"name": "Alice"}),
    )
    monkeypatch.setattr(
        card_push_tools,
        "hitl_confirm",
        create_autospec(real_hitl_confirm, side_effect=_capture),
    )

    (tool,) = card_push_tools.create_card_push_tools()
    await tool.ainvoke(
        {
            "name": tool.name,
            "args": {
                "action": "push",
                "targets": ["feishu:chat:oc_b", "feishu:user:ou_a"],
                "cards": [{"header": {"title": {"content": "Title"}}}],
            },
            "id": "tc-card-1",
            "type": "tool_call",
        },
        config={"configurable": {"user_id": "u-alice", "thread_id": "th-1"}},
    )
    assert len(captured) == 1
    assert captured[0]["confirm_token"] == GOLDEN_CARD_PUSH_TOOL


def test_report_delivery_confirm_token_parity_and_resume_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = rd_svc.compute_report_delivery_confirm_token(
        action=" set ",
        caller_user_id=" u-alice ",
        automation_id=" auto-9 ",
        config_version=4,
        profile=" general-card-report ",
        report_targets=["feishu:chat:oc_2", " feishu:chat:oc_1 "],
        text_targets=None,
        failure_targets=["feishu:user:ou_owner", ""],
    )
    assert token == GOLDEN_REPORT_DELIVERY

    monkeypatch.setattr(
        rd_svc,
        "check_verifiable_web_login_session",
        create_autospec(rd_svc.check_verifiable_web_login_session, return_value=(True, None)),
    )
    action_req = {
        "action": "set",
        "automation_id": "auto-9",
        "config_version": 4,
        "profile": "general-card-report",
        "report_targets": ["feishu:chat:oc_1", "feishu:chat:oc_2"],
        "text_targets": None,
        "failure_targets": ["feishu:user:ou_owner"],
        "confirm_token": token,
    }
    principal = Principal(user_id="u-alice", auth="session")

    # Exact token succeeds.
    rd_svc.verify_report_delivery_interrupt_resume(
        action_req,
        {"decisions": [{"type": "approve", "confirm_token": token}]},
        principal=principal,
        raw_request=object(),
    )

    # Non-ASCII / tampered token fails with HTTP 403 confirm_token_mismatch.
    with pytest.raises(HTTPException) as exc_info:
        rd_svc.verify_report_delivery_interrupt_resume(
            action_req,
            {"decisions": [{"type": "approve", "confirm_token": f"{token}\u00a0"}]},
            principal=principal,
            raw_request=object(),
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["code"] == "confirm_token_mismatch"


def test_company_task_and_personal_integration_pre_change_tokens() -> None:
    assert (
        company_task_svc.compute_company_task_confirm_token(
            {
                "tool_call_id": "tc-co-1",
                "caller_user_id": "u-admin",
                "action": "create",
                "automation_id": UUID("11111111-2222-4333-8444-555555555555"),
                "name": "晨报摘要",
                "next_run_at": datetime(2026, 12, 11, 8, 30, tzinfo=UTC),
            }
        )
        == GOLDEN_COMPANY_TASK
    )

    assert (
        personal_int_svc.canonical_payload_sha256(
            {
                "action": "create_event",
                "summary": "投研周会",
                "start": datetime(2026, 12, 12, 10, 0, tzinfo=UTC),
            }
        )
        == GOLDEN_PERSONAL_CANONICAL
    )

    assert (
        personal_int_svc.compute_calendar_confirm_token(
            approval_id="appr-cal-1",
            caller_user_id="u-alice",
            provider="feishu",
            provider_account_id="acct-1",
            auth_epoch=2,
            calendar_id="cal-primary",
            action="create_event",
            event_id=None,
            pre_read_updated_marker=None,
            normalized_payload={
                "summary": "投研周会",
                "start": datetime(2026, 12, 12, 10, 0, tzinfo=UTC),
            },
        )
        == GOLDEN_PERSONAL_CALENDAR
    )

    assert (
        personal_int_svc.compute_elicitation_confirm_token(
            approval_id="appr-el-1",
            caller_user_id="u-alice",
            provider="google",
            service="calendar",
            provider_account_id="acct-g1",
            auth_epoch=1,
            payload_sha256="abcdef01" * 8,
        )
        == GOLDEN_PERSONAL_ELICITATION
    )
