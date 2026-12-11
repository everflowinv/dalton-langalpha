"""Report delivery follow-ups: a retried or resumed automation turn reports for
its execution, and a company task's report is judged as the company."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton.access_tiers import is_internal_or_admin
from src.dalton.automations.report_continuation import (
    REPORT_CONTINUATION_KEY,
    carried_report_continuation,
)
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database import automation_reports as reports_db
from src.dalton.database import channel_gateway as channel_gateway_db
from src.dalton.database.automation_reports import (
    read_automation_report_status,
    submit_automation_report,
)
from src.dalton.notify.dispatch import dispatch_automation_report
from src.dalton.services import report_delivery as rd_svc
from src.dalton.tools import automation_report_tools as report_tools
from src.dalton.tools import is_automation_tool_mount_turn

_EXEC = "11111111-1111-4111-8111-111111111111"
_AUTO = "22222222-2222-4222-8222-222222222222"
_ROOT_RUN = "33333333-3333-4333-8333-333333333333"
_RETRY_RUN = "44444444-4444-4444-8444-444444444444"
_THREAD = "55555555-5555-4555-8555-555555555555"
_WS = "66666666-6666-4666-8666-666666666666"
_USER = "user-1"


def _automation_attempt(status: str) -> dict[str, Any]:
    return {
        "conversation_response_id": _ROOT_RUN,
        "status": status,
        "metadata": {"automation_execution_id": _EXEC, "automation_id": _AUTO},
    }


_EXPECTED = {"execution_id": _EXEC, "automation_id": _AUTO, "run_id": _ROOT_RUN}


# --- carried_report_continuation -------------------------------------------


def test_retry_of_a_failed_automation_turn_carries_its_execution() -> None:
    request = SimpleNamespace(retry_of_run_id=_ROOT_RUN, hitl_response=None)
    prior = SimpleNamespace(retried=_automation_attempt("error"), latest=None)
    assert carried_report_continuation(request, prior) == _EXPECTED


def test_approval_resume_of_an_interrupted_automation_turn_carries_its_execution() -> None:
    request = SimpleNamespace(retry_of_run_id=None, hitl_response={"decisions": []})
    prior = SimpleNamespace(retried=None, latest=_automation_attempt("interrupted"))
    assert carried_report_continuation(request, prior) == _EXPECTED


def test_retry_of_a_retry_carries_the_stamped_execution() -> None:
    request = SimpleNamespace(retry_of_run_id=_RETRY_RUN, hitl_response=None)
    retried = {
        "conversation_response_id": _RETRY_RUN,
        "status": "error",
        "metadata": {REPORT_CONTINUATION_KEY: dict(_EXPECTED)},
    }
    prior = SimpleNamespace(retried=retried, latest=retried)
    assert carried_report_continuation(request, prior) == _EXPECTED


def test_retry_from_an_explicit_checkpoint_carries_nothing() -> None:
    request = SimpleNamespace(
        retry_of_run_id=_ROOT_RUN, retry_checkpoint_explicit=True, hitl_response=None
    )
    prior = SimpleNamespace(retried=_automation_attempt("error"), latest=None)
    assert carried_report_continuation(request, prior) is None


def test_a_continued_report_run_keeps_the_automation_tools_mounted() -> None:
    # The approval resume failed; its run names no automation, only the marker.
    resumed = {
        "conversation_response_id": _RETRY_RUN,
        "status": "interrupted",
        "metadata": {REPORT_CONTINUATION_KEY: dict(_EXPECTED)},
    }
    assert is_automation_tool_mount_turn(hitl_resume=True, latest_attempt=resumed)
    assert is_automation_tool_mount_turn(latest_attempt=resumed, between_turns=True)
    assert not is_automation_tool_mount_turn(
        latest_attempt={**resumed, "metadata": {}}, between_turns=True
    )


@pytest.mark.parametrize(
    ("request_ns", "prior_ns"),
    [
        # A plain message after the turn is a turn of its own.
        (
            SimpleNamespace(retry_of_run_id=None, hitl_response=None),
            SimpleNamespace(retried=None, latest=_automation_attempt("interrupted")),
        ),
        # Regenerating a completed turn reports nothing new.
        (
            SimpleNamespace(retry_of_run_id=_ROOT_RUN, hitl_response=None),
            SimpleNamespace(retried=_automation_attempt("completed"), latest=None),
        ),
        # A person's own turn names no execution.
        (
            SimpleNamespace(retry_of_run_id=_ROOT_RUN, hitl_response=None),
            SimpleNamespace(
                retried={"conversation_response_id": _ROOT_RUN, "status": "error", "metadata": {}},
                latest=None,
            ),
        ),
    ],
)
def test_other_turns_carry_nothing(request_ns: Any, prior_ns: Any) -> None:
    assert carried_report_continuation(request_ns, prior_ns) is None


# --- check_execution_identity --------------------------------------------------


def _settled_row(status: str = "failed") -> dict[str, Any]:
    return {
        "user_id": _USER,
        "workspace_id": _WS,
        "automation_id": _AUTO,
        "conversation_thread_id": _THREAD,
        "conversation_response_id": _ROOT_RUN,
        "status": status,
    }


def _identity(continues: str | None) -> dict[str, str]:
    return reports_db._clean_identity(
        user_id=_USER,
        workspace_id=_WS,
        thread_id=_THREAD,
        run_id=_RETRY_RUN,
        automation_id=_AUTO,
        execution_id=_EXEC,
        continues_run_id=continues,
    )


def test_continuation_reports_for_the_settled_execution_it_continues() -> None:
    assert reports_db.check_execution_identity(_settled_row(), _identity(_ROOT_RUN)) is None


def test_continuation_of_another_run_is_refused() -> None:
    assert reports_db.check_execution_identity(_settled_row(), _identity(_RETRY_RUN)) == "run_mismatch"


def test_without_continuation_a_settled_execution_is_still_refused() -> None:
    row = _settled_row()
    row["conversation_response_id"] = _RETRY_RUN
    assert reports_db.check_execution_identity(row, _identity(None)) == "execution_not_running"


# --- automation_report tool ------------------------------------------------------


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    submit = create_autospec(
        submit_automation_report,
        return_value={"ok": True, "quiet": True, "delivery_confirmed": False},
    )
    status = create_autospec(read_automation_report_status, return_value={"ok": True})
    sender = create_autospec(dispatch_automation_report, return_value={})
    allowed = create_autospec(is_internal_or_admin, return_value=True)
    monkeypatch.setattr(report_tools, "submit_automation_report", submit)
    monkeypatch.setattr(report_tools, "read_automation_report_status", status)
    monkeypatch.setattr(report_tools, "dispatch_automation_report", sender)
    monkeypatch.setattr(report_tools, "is_internal_or_admin", allowed)
    return SimpleNamespace(submit=submit, status=status, sender=sender, allowed=allowed)


async def _invoke(configurable: dict[str, Any], **args: Any) -> dict[str, Any]:
    tool = report_tools.create_automation_report_tools()[0]
    payload = {"action": "submit", "report_run_id": "r-1", "material": "no", **args}
    return json.loads(await tool.ainvoke(payload, config={"configurable": configurable}))


@pytest.mark.asyncio
async def test_tool_submits_a_continuation_for_the_carried_execution(
    storage: SimpleNamespace,
) -> None:
    await _invoke(
        {
            "user_id": _USER,
            "workspace_id": _WS,
            "thread_id": _THREAD,
            "run_id": _RETRY_RUN,
            REPORT_CONTINUATION_KEY: dict(_EXPECTED),
        }
    )
    kwargs = storage.submit.await_args.kwargs
    assert kwargs["execution_id"] == _EXEC
    assert kwargs["automation_id"] == _AUTO
    assert kwargs["run_id"] == _RETRY_RUN
    assert kwargs["continues_run_id"] == _ROOT_RUN


@pytest.mark.asyncio
async def test_tool_lets_a_company_task_report_as_the_company(
    storage: SimpleNamespace,
) -> None:
    storage.allowed.return_value = False
    payload = await _invoke(
        {
            "user_id": COMPANY_SYSTEM_USER_ID,
            "workspace_id": _WS,
            "thread_id": _THREAD,
            "run_id": _ROOT_RUN,
            "turn_origin_automation_id": _AUTO,
            "automation_execution_id": _EXEC,
        }
    )
    assert payload.get("code") != "not_allowed"
    storage.allowed.assert_not_awaited()
    kwargs = storage.submit.await_args.kwargs
    assert kwargs["user_id"] == COMPANY_SYSTEM_USER_ID
    assert "continues_run_id" not in kwargs


# --- company task targets ------------------------------------------------------


@pytest.mark.asyncio
async def test_company_report_targets_are_granted_by_the_task_row_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    group = "feishu:chat:oc_company_report_grp"
    dm = "feishu:user:ou_admin_dm"
    monkeypatch.setattr(
        channel_gateway_db,
        "get_user_tier",
        create_autospec(channel_gateway_db.get_user_tier, return_value="company"),
    )
    verify = create_autospec(
        channel_gateway_db._verify_group_target_deliverable,
        return_value=(False, "Group chat is not bound in channel settings.", None),
    )
    monkeypatch.setattr(channel_gateway_db, "_verify_group_target_deliverable", verify)
    bound = create_autospec(reports_db._fetch_bound_dm_platform_user_id_in_tx, return_value=None)
    monkeypatch.setattr(reports_db, "_fetch_bound_dm_platform_user_id_in_tx", bound)
    profile = {"profile": "ai-finance-daily", "report_targets": [group, dm], "failure_targets": []}
    automation = {
        "automation_id": _AUTO,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "name": "公司日报",
        "scope": "company",
        "notify_storage_mode": "task_row",
        "notify_enabled": True,
        "notify_routes": [group, dm],
        "metadata": {"report_profile": profile},
    }
    targets, err = await reports_db._authorize_all_targets(
        object(),
        object(),
        owner_user_id=COMPANY_SYSTEM_USER_ID,
        automation=automation,
        profile=profile,
        content_kind="cards",
        resolve_enabled_fn=None,
        resolve_overrides_fn=None,
        resolve_targets_fn=None,
        resolve_routes_fn=None,
        is_admin_fn=None,
    )
    assert err is None
    assert targets == [group, dm]
    verify.assert_not_awaited()
    bound.assert_not_awaited()

    # A target the admin has not routed is still refused.
    automation["notify_routes"] = [group]
    targets, err = await reports_db._authorize_all_targets(
        object(),
        object(),
        owner_user_id=COMPANY_SYSTEM_USER_ID,
        automation=automation,
        profile=profile,
        content_kind="cards",
        resolve_enabled_fn=None,
        resolve_overrides_fn=None,
        resolve_targets_fn=None,
        resolve_routes_fn=None,
        is_admin_fn=None,
    )
    assert targets is None
    assert err == "no_authorized_target"


@pytest.mark.asyncio
async def test_admin_may_set_a_group_target_on_a_company_task() -> None:
    group = "feishu:chat:oc_company_report_grp"

    async def _tier(uid: str) -> str:
        return "company" if uid == COMPANY_SYSTEM_USER_ID else "admin"

    get_tier = create_autospec(rd_svc.get_user_tier, side_effect=_tier)
    ctx = rd_svc.TargetCheckContext(
        caller_tier="admin",
        caller_dm_set=set(),
        owner_dm_set=set(),
        bindings_by_target={group: {"target": group, "chat_name": "公司报告群"}},
    )
    checked = await rd_svc.check_target_for_sender(
        "admin-1",
        group,
        COMPANY_SYSTEM_USER_ID,
        context=ctx,
        get_tier_fn=get_tier,
    )
    assert checked.kind == "group"
    assert ctx.owner_tier == "company"
