"""Personal calendar write, step 3: Feishu create / update / delete behind a confirmation card.

Mirrors the Google write suite with ``create_autospec(FeishuCalendarClientProtocol, instance=True)``:
one write after confirm, zero writes after cancel, refusal on a non-private conversation,
missing write permission (no card, settings link naming 飞书日历), refusal in automated turns,
refusal to delete an event someone else organizes, marking the thread before the card,
Feishu organizer / recurrence normalization, unsupported field rejections, and dispatch guards.
"""

from __future__ import annotations

from dataclasses import replace as dc_replace
from datetime import UTC, datetime, timedelta
import json
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

from langchain_core.messages import ToolMessage
from langgraph.types import Command
import pytest

from src.dalton.capabilities import CapabilityId
from src.dalton.database import user_integrations as db_mod
from src.dalton.database.user_integrations import (
    ActionApprovalRow,
    IntegrationRow,
    IntegrationStatus,
)
from src.dalton.integrations.constants import (
    FEISHU_CALENDAR_SCOPES,
    FEISHU_CALENDAR_WRITE_SCOPES,
)
from src.dalton.integrations.feishu_calendar import (
    FeishuCalendarAPIError,
    FeishuCalendarClient,
    FeishuCalendarClientProtocol,
    is_feishu_event_self_organized,
    normalize_feishu_event,
)
from src.dalton.services import personal_integration_guard as guard_mod
from src.dalton.services.personal_integration_guard import (
    PersonalSurfaceDeniedError,
    PersonalSurfaceVerificationResult,
)
from src.dalton.services.user_integrations_oauth import (
    FreshAccessToken,
    MissingRequiredScopesError,
)
from src.dalton.tools import calendar_tools as cal_tools_mod
from src.dalton.tools.calendar_tools import create_calendar_tools
from src.tools.secretary._commands import hitl_confirm as real_hitl_confirm

FEISHU_RO = " ".join(FEISHU_CALENDAR_SCOPES)
FEISHU_RW = " ".join([*FEISHU_CALENDAR_SCOPES, *FEISHU_CALENDAR_WRITE_SCOPES])
_GET_CONNECTION = db_mod.get_connection
_UPDATE_APPROVAL_STATE = db_mod.update_action_approval_state


@pytest.fixture(autouse=True)
def _enable_dalton(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")


def _conn(
    *,
    writable: bool = True,
    granted_scopes: str | None = None,
    primary_calendar_id: str | None = None,
) -> IntegrationRow:
    now = datetime.now(UTC)
    prefs: dict[str, Any] = {"calendar_write_authorized": writable}
    if primary_calendar_id is not None:
        prefs["primary_calendar_id"] = primary_calendar_id
    return IntegrationRow(
        user_id="user-1",
        provider="feishu",
        service="calendar",
        oauth_client_id="cli_feishu_1",
        provider_account_id="ou_alice_1",
        provider_union_id="on_alice_1",
        provider_email="alice@example.com",
        granted_scopes=granted_scopes if granted_scopes is not None else (FEISHU_RW if writable else FEISHU_RO),
        auth_epoch=1,
        authorized_at=now,
        token_generation=1,
        status=IntegrationStatus.CONNECTED,
        refresh_inflight_gen=None,
        refresh_started_at=None,
        expires_at=now + timedelta(hours=1),
        last_refresh_at=now,
        needs_reauth_at=None,
        last_error_code=None,
        reauth_notified_at=None,
        preferences=prefs,
        has_access_token=True,
        has_refresh_token=True,
        created_at=now,
        updated_at=now,
    )


def _token() -> FreshAccessToken:
    return FreshAccessToken(
        access_token="feishu-tok-secret",
        provider="feishu",
        service="calendar",
        oauth_client_id="cli_feishu_1",
        provider_account_id="ou_alice_1",
        auth_epoch=1,
        token_generation=1,
        granted_scopes=tuple(FEISHU_RW.split()),
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
    )


def _payload(cmd: Command) -> dict[str, Any]:
    msgs = cmd.update["messages"]
    assert len(msgs) == 1 and isinstance(msgs[0], ToolMessage)
    return json.loads(str(msgs[0].content))


class _Harness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, conn: IntegrationRow) -> None:
        self.tid = str(uuid4())
        self.rows: dict[str, ActionApprovalRow] = {}
        self.statuses: list[tuple[str, str]] = []
        self.f_cli = create_autospec(FeishuCalendarClientProtocol, instance=True)
        self.cfg = {
            "configurable": {"user_id": "user-1", "thread_id": self.tid, "run_id": str(uuid4())}
        }

        async def _create(**kw: Any) -> ActionApprovalRow:
            row = ActionApprovalRow(
                approval_id=str(kw["approval_id"]),
                caller_user_id=kw["caller_user_id"],
                thread_id=str(kw["thread_id"]),
                run_id=kw.get("run_id"),
                interrupt_id=None,
                action_type=kw["action_type"],
                provider=kw["provider"],
                service=kw["service"],
                provider_account_id=kw["provider_account_id"],
                auth_epoch=kw["auth_epoch"],
                token_generation=kw["token_generation"],
                payload_sha256=kw["payload_sha256"],
                input_requests_map=kw.get("input_requests_map"),
                idempotent_message_id=kw.get("idempotent_message_id"),
                status="pending",
                expires_at=kw["expires_at"],
                consumed_at=None,
                created_at=datetime.now(UTC),
                elicitation_state=kw.get("elicitation_state"),
            )
            self.rows[row.approval_id] = row
            return row

        async def _consume(aid: str, uid: str, **kw: Any) -> ActionApprovalRow | None:
            row = self.rows.get(aid)
            if row is None or row.status != "pending":
                return None
            self.rows[aid] = dc_replace(row, status="executing", consumed_at=datetime.now(UTC))
            return self.rows[aid]

        async def _mark(aid: str, status: str, **kw: Any) -> bool:
            self.statuses.append((aid, status))
            return True

        self.create_approval = create_autospec(db_mod.create_action_approval, side_effect=_create)
        surface = PersonalSurfaceVerificationResult(
            caller_user_id="user-1",
            workspace_id="ws-1",
            thread_id=self.tid,
            response_id="run-1",
            turn_index=0,
            is_first_touch=False,
            first_touch_notice=None,
        )
        self.verify_surface = create_autospec(
            guard_mod.verify_personal_integration_surface, return_value=surface
        )
        self.token_fn = create_autospec(
            cal_tools_mod.ensure_fresh_access_token, return_value=_token()
        )
        monkeypatch.setattr(
            cal_tools_mod,
            "effective_capabilities",
            create_autospec(
                cal_tools_mod.effective_capabilities,
                return_value=frozenset({CapabilityId.FEISHU_CALENDAR}),
            ),
        )
        for name, value in (
            ("list_user_connections", [conn]),
            ("get_connection", conn),
            ("get_action_approval_by_stage_key", None),
            ("list_action_approvals_by_stage_prefix", []),
            ("update_action_approval_state", True),
        ):
            monkeypatch.setattr(
                cal_tools_mod.db,
                name,
                create_autospec(getattr(db_mod, name), return_value=value),
            )
        monkeypatch.setattr(cal_tools_mod.db, "create_action_approval", self.create_approval)
        monkeypatch.setattr(
            cal_tools_mod.db,
            "consume_action_approval",
            create_autospec(db_mod.consume_action_approval, side_effect=_consume),
        )
        monkeypatch.setattr(
            cal_tools_mod.db,
            "mark_action_approval_status",
            create_autospec(db_mod.mark_action_approval_status, side_effect=_mark),
        )
        monkeypatch.setattr(cal_tools_mod, "verify_personal_integration_surface", self.verify_surface)
        monkeypatch.setattr(cal_tools_mod, "ensure_fresh_access_token", self.token_fn)
        self.check_private = create_autospec(
            guard_mod.check_thread_surface_still_private, return_value=True
        )
        monkeypatch.setattr(
            cal_tools_mod,
            "check_thread_surface_still_private",
            self.check_private,
        )
        monkeypatch.setattr(
            cal_tools_mod,
            "claim_first_touch_notice_if_needed",
            create_autospec(guard_mod.claim_first_touch_notice_if_needed, return_value=None),
        )
        self.hitl = create_autospec(real_hitl_confirm)
        monkeypatch.setattr(cal_tools_mod, "hitl_confirm", self.hitl)
        self.tool = create_calendar_tools(feishu_client=self.f_cli)[0]

    def decide(self, decision: str) -> None:
        self.hitl.return_value = (
            decision == "approve",
            {"decisions": [{"type": decision}]},
        )

    async def call(self, action: str, **kwargs: Any) -> dict[str, Any]:
        cmd = await self.tool.coroutine(
            action=action,
            provider="feishu",
            config=kwargs.pop("config", self.cfg),
            tool_call_id=f"tc-{action}",
            **kwargs,
        )
        return _payload(cmd)

    def write_calls(self) -> list[str]:
        calls: list[str] = []
        calls.extend(["create_event"] * self.f_cli.create_event.await_count)
        calls.extend(["update_event"] * self.f_cli.update_event.await_count)
        calls.extend(["delete_event"] * self.f_cli.delete_event.await_count)
        return calls


_CREATE_ARGS: dict[str, Any] = {
    "summary": "Client Review",
    "start_time": "2026-12-10T14:00:00+08:00",
    "end_time": "2026-12-10T15:00:00+08:00",
    "timezone": "Asia/Shanghai",
    "location": "Room 5",
}


def _existing_event(
    *,
    organizer: dict[str, Any] | None = None,
    organizer_calendar_id: str | None = None,
    attendees: list[dict[str, Any]] | None = None,
    recurrence: str | None = None,
    recurring_event_id: str | None = None,
) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "event_id": "f-ev-1",
        "summary": "Partner Call",
        "description": "Quarterly review",
        "location": {"name": "Room 5"},
        "start_time": {"timestamp": "1796954400", "timezone": "Asia/Shanghai"},
        "end_time": {"timestamp": "1796958000", "timezone": "Asia/Shanghai"},
        "update_time": "1796000000",
        "attendees": attendees if attendees is not None else [{"user_id": "ou_alice_1", "self": True}],
    }
    if organizer is not None:
        raw["event_organizer"] = organizer
    if organizer_calendar_id is not None:
        raw["organizer_calendar_id"] = organizer_calendar_id
    if recurrence is not None:
        raw["recurrence"] = recurrence
    if recurring_event_id is not None:
        raw["recurring_event_id"] = recurring_event_id
    return normalize_feishu_event(raw, calendar_id="primary", tz_name="Asia/Shanghai")


@pytest.mark.asyncio
async def test_confirmed_create_writes_once_and_card_shows_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    h.f_cli.create_event.return_value = normalize_feishu_event(
        {"event_id": "f-new-1", "summary": "Client Review"},
        calendar_id="primary",
        tz_name="Asia/Shanghai",
    )

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["ok"] is True
    assert res["provider"] == "feishu"
    assert res["event"]["event_id"] == "f-new-1"
    assert h.write_calls() == ["create_event"]
    action_type, card = h.hitl.call_args.args
    assert action_type == "dalton_calendar_create_event"
    assert card["provider"] == "feishu"
    assert card["args"]["provider_label"] == "飞书日历"
    assert card["args"]["summary"] == "Client Review"
    assert card["args"]["location"] == "Room 5"
    assert card["args"]["timezone"] == "Asia/Shanghai"
    assert card["requires_second_confirm"] is False
    assert h.f_cli.create_event.call_args.kwargs["idempotency_key"].startswith("dalton-cal:")


@pytest.mark.asyncio
async def test_confirmed_update_writes_once_and_fills_single_bound_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    existing = _existing_event(organizer={"user_id": "ou_alice_1"})
    h.f_cli.get_event.return_value = existing
    h.f_cli.update_event.return_value = {**existing, "summary": "Partner Call v2"}

    res = await h.call(
        "update_event",
        event_id="f-ev-1",
        summary="Partner Call v2",
        start_time="2026-12-11T10:30:00+08:00",
        timezone="Asia/Shanghai",
    )

    assert res["ok"] is True
    assert res["provider"] == "feishu"
    assert h.write_calls() == ["update_event"]
    _, card = h.hitl.call_args.args
    assert card["args"]["summary"] == "Partner Call v2"
    assert card["args"]["start_time"] == "2026-12-11T10:30:00+08:00"
    assert card["args"]["end_time"] == existing["end"]["dateTime"]
    sent_body = h.f_cli.update_event.call_args.kwargs["body"]
    assert "start_time" in sent_body and "end_time" in sent_body


@pytest.mark.asyncio
async def test_cancelled_create_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("reject")

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["error"] == "user_rejected"
    assert h.write_calls() == []
    assert [s for _, s in h.statuses] == ["rejected"]


@pytest.mark.asyncio
async def test_non_private_conversation_is_refused_before_any_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.verify_surface.side_effect = PersonalSurfaceDeniedError(
        "personal_surface_not_private", "个人日历只能在本人私密对话中使用。"
    )

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["error"] == "personal_surface_not_private"
    h.hitl.assert_not_called()
    h.create_approval.assert_not_awaited()
    h.token_fn.assert_not_awaited()
    assert h.write_calls() == []


@pytest.mark.asyncio
async def test_read_only_connection_gets_settings_link_without_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn(writable=False))

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["error"] == "calendar_write_scope_missing"
    assert res["provider"] == "feishu"
    assert res["settings_path"] == cal_tools_mod.PERSONAL_INTEGRATIONS_SETTINGS_PATH
    assert cal_tools_mod.PERSONAL_INTEGRATIONS_SETTINGS_PATH in res["message"]
    assert "飞书日历" in res["message"]
    assert "只读连接" in res["message"]
    h.hitl.assert_not_called()
    h.create_approval.assert_not_awaited()
    h.token_fn.assert_not_awaited()
    assert h.write_calls() == []


@pytest.mark.asyncio
async def test_partial_feishu_write_scopes_gets_scope_missing_without_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    partial_scopes = f"{FEISHU_RO} calendar:calendar.event:create"
    h = _Harness(monkeypatch, conn=_conn(writable=True, granted_scopes=partial_scopes))

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["error"] == "calendar_write_scope_missing"
    assert "飞书日历" in res["message"]
    h.hitl.assert_not_called()
    h.create_approval.assert_not_awaited()
    assert h.write_calls() == []


@pytest.mark.asyncio
async def test_write_permission_withdrawn_before_execution_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    monkeypatch.setattr(
        cal_tools_mod.db,
        "get_connection",
        create_autospec(_GET_CONNECTION, return_value=_conn(writable=False)),
    )

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["error"] == "calendar_write_scope_missing"
    assert "飞书日历" in res["message"]
    assert h.write_calls() == []
    assert [s for _, s in h.statuses] == ["failed"]


@pytest.mark.asyncio
async def test_automated_turn_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    cfg = {"configurable": {**h.cfg["configurable"], "automation_id": "auto-1"}}

    res = await h.call("create_event", config=cfg, **_CREATE_ARGS)

    assert res["error"] == "unattended_turn_unsupported"
    h.hitl.assert_not_called()
    assert h.write_calls() == []


@pytest.mark.asyncio
async def test_delete_of_event_organized_by_someone_else_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.f_cli.get_event.return_value = _existing_event(organizer={"user_id": "ou_carol_9"})

    res = await h.call("delete_event", event_id="f-ev-1")

    assert res["error"] == "not_event_organizer"
    h.hitl.assert_not_called()
    h.create_approval.assert_not_awaited()
    assert h.write_calls() == []


@pytest.mark.asyncio
async def test_delete_on_shared_calendar_with_self_flag_but_other_organizer_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn(primary_calendar_id="feishu.cn_alice@group.calendar.feishu.cn"))
    h.f_cli.get_event.return_value = _existing_event(
        organizer={"user_id": "ou_carol_9", "self": True},
        organizer_calendar_id="feishu.cn_team@group.calendar.feishu.cn",
    )

    res = await h.call(
        "delete_event",
        event_id="f-ev-1",
        calendar_id="feishu.cn_team@group.calendar.feishu.cn",
    )

    assert res["error"] == "not_event_organizer"
    h.hitl.assert_not_called()
    h.create_approval.assert_not_awaited()
    assert h.write_calls() == []


@pytest.mark.asyncio
async def test_confirmed_delete_of_own_event_shows_full_event_and_deletes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    h.f_cli.get_event.return_value = _existing_event(organizer={"user_id": "ou_alice_1"})
    h.f_cli.delete_event.return_value = {
        "provider": "feishu",
        "calendar_id": "primary",
        "event_id": "f-ev-1",
        "deleted": True,
    }

    res = await h.call("delete_event", event_id="f-ev-1")

    assert res["ok"] is True and res["deleted"] is True
    assert h.write_calls() == ["delete_event"]
    _, card = h.hitl.call_args.args
    assert card["args"]["provider"] == "feishu"
    assert card["args"]["summary"] == "Partner Call"
    assert card["args"]["location"] == "Room 5"
    assert card["args"]["description"] == "Quarterly review"
    assert card["args"]["start_time"] is not None
    assert card["args"]["end_time"] is not None


@pytest.mark.asyncio
async def test_create_marks_thread_private_before_publishing_the_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    surface_ok = h.verify_surface.return_value

    async def _verify(config: Any, **kw: Any) -> PersonalSurfaceVerificationResult:
        if kw.get("record_touch_now"):
            raise PersonalSurfaceDeniedError("scope_changed", "对话已不再私密。")
        return surface_ok

    h.verify_surface.side_effect = _verify

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["error"] == "scope_changed"
    h.hitl.assert_not_called()
    h.create_approval.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_timeout_after_dispatch_reports_unconfirmed_without_resending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    h.f_cli.create_event.side_effect = FeishuCalendarAPIError(
        "Failed to contact Feishu Calendar API (ReadTimeout).",
        error_code="network_error",
    )

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["error"] == "write_result_unconfirmed"
    assert res["check_calendar"] is True
    assert h.write_calls() == ["create_event"]


@pytest.mark.asyncio
async def test_disconnect_pending_at_dispatch_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    monkeypatch.setattr(
        cal_tools_mod.db,
        "get_connection",
        create_autospec(
            _GET_CONNECTION,
            return_value=dc_replace(_conn(), status=IntegrationStatus.DISCONNECT_PENDING),
        ),
    )

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["error"] == "not_connected"
    assert "飞书日历" in res["message"]
    assert h.write_calls() == []


@pytest.mark.asyncio
async def test_failed_dispatch_record_sends_no_write(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    monkeypatch.setattr(
        cal_tools_mod.db,
        "update_action_approval_state",
        create_autospec(_UPDATE_APPROVAL_STATE, return_value=False),
    )

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["error"] == "not_connected"
    assert h.write_calls() == []


@pytest.mark.asyncio
async def test_feishu_unsupported_fields_rejected_before_token_or_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())

    res_att = await h.call(
        "update_event",
        event_id="f-ev-1",
        summary="Updated",
        attendees=["bob@partner.com"],
    )
    assert res_att["error"] == "unsupported_field_for_provider"
    h.token_fn.assert_not_awaited()
    h.hitl.assert_not_called()

    res_rem = await h.call(
        "create_event",
        use_default_reminders=True,
        **_CREATE_ARGS,
    )
    assert res_rem["error"] == "unsupported_field_for_provider"
    h.token_fn.assert_not_awaited()
    h.hitl.assert_not_called()


def _delete_spec(raw_event: dict[str, Any]) -> dict[str, Any]:
    spec, err = cal_tools_mod._normalize_calendar_write_request(
        provider="feishu",
        action="delete_event",
        calendar_id="primary",
        event_id=str(raw_event["event_id"]),
        summary=None,
        description=None,
        start_time=None,
        end_time=None,
        tz_name="Asia/Shanghai",
        all_day=False,
        location=None,
        attendees=None,
        reminders=None,
        use_default_reminders=None,
        existing_event=normalize_feishu_event(raw_event, calendar_id="primary", tz_name="Asia/Shanghai"),
        owner_email="alice@example.com",
        account_email="alice@example.com",
        owner_account_id="ou_alice_1",
    )
    assert err is None and spec is not None
    return spec["card_args"]


def test_feishu_delete_card_shows_recurrence_scope_and_skips_empty_fields() -> None:
    series = _delete_spec(
        {
            "event_id": "f-series",
            "summary": "Weekly",
            "recurrence": "FREQ=WEEKLY;BYDAY=MO",
            "start_time": {"timestamp": "1796608800", "timezone": "Asia/Shanghai"},
            "end_time": {"timestamp": "1796612400", "timezone": "Asia/Shanghai"},
        }
    )
    assert series["recurrence_scope"] == "series"
    assert series["recurrence"] == ["FREQ=WEEKLY;BYDAY=MO"]
    assert series["location"] is None
    assert series["description"] is None

    instance = _delete_spec(
        {
            "event_id": "f-series_20261214",
            "summary": "Weekly",
            "recurring_event_id": "f-series",
            "start_time": {"timestamp": "1797213600", "timezone": "Asia/Shanghai"},
            "end_time": {"timestamp": "1797217200", "timezone": "Asia/Shanghai"},
        }
    )
    assert instance["recurrence_scope"] == "instance"


def test_feishu_organizer_matching_rules() -> None:
    by_open_id = normalize_feishu_event(
        {"event_id": "a", "event_organizer": {"user_id": "ou_alice_1", "display_name": "Alice"}},
        calendar_id="primary",
    )
    assert is_feishu_event_self_organized(
        by_open_id, owner_account_id="ou_alice_1", owner_email=None
    )
    assert not is_feishu_event_self_organized(
        by_open_id, owner_account_id="ou_bob_2", owner_email="alice@example.com"
    )

    by_email = normalize_feishu_event(
        {"event_id": "b", "organizer": "alice@example.com"},
        calendar_id="primary",
    )
    assert is_feishu_event_self_organized(
        by_email, owner_account_id="ou_alice_1", owner_email="ALICE@example.com"
    )

    # Missing organizer is always refused (never inferred from organizer_calendar_id / primary_calendar_id).
    by_cal = normalize_feishu_event(
        {"event_id": "c", "organizer_calendar_id": "feishu.cn_alice@group.calendar.feishu.cn"},
        calendar_id="primary",
    )
    assert not is_feishu_event_self_organized(
        by_cal,
        owner_account_id="ou_alice_1",
        owner_email="alice@example.com",
    )
    assert not is_feishu_event_self_organized(
        normalize_feishu_event({"event_id": "d"}, calendar_id="primary"),
        owner_account_id="ou_alice_1",
        owner_email="alice@example.com",
    )


@pytest.mark.asyncio
async def test_private_surface_lost_at_dispatch_boundary_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    h.f_cli.get_event.return_value = _existing_event(organizer={"user_id": "ou_alice_1"})
    # Resume check passes, then workspace becomes non-private before the actual PATCH dispatch.
    h.check_private.side_effect = [True, False]

    res = await h.call("update_event", event_id="f-ev-1", summary="Partner Call v2")

    assert res["error"] == "scope_changed"
    assert h.write_calls() == []


@pytest.mark.asyncio
async def test_auth_epoch_incremented_at_dispatch_boundary_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    h.f_cli.get_event.return_value = _existing_event(organizer={"user_id": "ou_alice_1"})
    monkeypatch.setattr(
        cal_tools_mod.db,
        "get_connection",
        create_autospec(_GET_CONNECTION, return_value=dc_replace(_conn(), auth_epoch=2)),
    )

    res = await h.call("update_event", event_id="f-ev-1", summary="Partner Call v2")

    assert res["error"] == "scope_changed"
    assert h.write_calls() == []


@pytest.mark.asyncio
async def test_feishu_version_fingerprint_detects_edit_when_only_create_time_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    ev_v1 = normalize_feishu_event(
        {
            "event_id": "f-ev-1",
            "summary": "Original Title",
            "create_time": "1796000000",
            "start_time": {"timestamp": "1796954400", "timezone": "Asia/Shanghai"},
            "end_time": {"timestamp": "1796958000", "timezone": "Asia/Shanghai"},
            "event_organizer": {"user_id": "ou_alice_1"},
        },
        calendar_id="primary",
        tz_name="Asia/Shanghai",
    )
    ev_v2 = normalize_feishu_event(
        {
            "event_id": "f-ev-1",
            "summary": "Edited During Confirmation",
            "create_time": "1796000000",
            "start_time": {"timestamp": "1796954400", "timezone": "Asia/Shanghai"},
            "end_time": {"timestamp": "1796958000", "timezone": "Asia/Shanghai"},
            "event_organizer": {"user_id": "ou_alice_1"},
        },
        calendar_id="primary",
        tz_name="Asia/Shanghai",
    )
    assert ev_v1["updated"] is None
    assert ev_v2["updated"] is None
    h.f_cli.get_event.side_effect = [ev_v1, ev_v2]

    res = await h.call("delete_event", event_id="f-ev-1")

    assert res["error"] == "event_version_changed"
    assert h.write_calls() == []


@pytest.mark.asyncio
async def test_delete_refused_when_organizer_missing_even_if_primary_calendar_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(
        monkeypatch,
        conn=_conn(primary_calendar_id="feishu.cn_alice@group.calendar.feishu.cn"),
    )
    h.f_cli.get_event.return_value = _existing_event(
        organizer=None,
        organizer_calendar_id="feishu.cn_alice@group.calendar.feishu.cn",
    )

    res = await h.call("delete_event", event_id="f-ev-1")

    assert res["error"] == "not_event_organizer"
    h.hitl.assert_not_called()
    assert h.write_calls() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["delete_event", "update_event"])
async def test_organizer_changed_before_execution_aborts_write(
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    ev_before = _existing_event(organizer={"user_id": "ou_alice_1"})
    ev_recheck = _existing_event(organizer={"user_id": "ou_carol_9"})
    h.f_cli.get_event.side_effect = [ev_before, ev_recheck]

    kwargs: dict[str, Any] = {"event_id": "f-ev-1"}
    if action == "update_event":
        kwargs["summary"] = "Partner Call v2"
    res = await h.call(action, **kwargs)

    assert res["error"] == "not_event_organizer"
    assert h.write_calls() == []


@pytest.mark.asyncio
async def test_feishu_client_get_event_requests_attendees_and_paginates_when_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FeishuCalendarClient()
    req_spy = create_autospec(
        client._request,
        side_effect=[
            {
                "event": {
                    "event_id": "f-ev-att",
                    "summary": "All Hands",
                    "has_more_attendee": True,
                    "event_organizer": {"user_id": "ou_alice_1"},
                    "attendees": [{"type": "user", "user_id": "ou_alice_1", "display_name": "Alice"}],
                }
            },
            {
                "items": [
                    {"type": "user", "user_id": "ou_alice_1", "display_name": "Alice"},
                    {"type": "third_party", "third_party_email": "bob@partner.com"},
                ],
                "has_more": True,
                "page_token": "pg-2",
            },
            {
                "items": [
                    {"type": "user", "user_id": "ou_carol_9", "display_name": "Carol"},
                ],
                "has_more": False,
            },
        ],
    )
    monkeypatch.setattr(client, "_request", req_spy)

    ev = await client.get_event(
        access_token="tok",
        calendar_id="primary",
        event_id="f-ev-att",
        tz_name="Asia/Shanghai",
    )

    first_params = req_spy.call_args_list[0].kwargs["params"]
    assert first_params["need_attendee"] == "true"
    assert first_params["user_id_type"] == "open_id"
    assert req_spy.await_count == 3
    emails = [a["email"] for a in ev["attendees"]]
    assert "bob@partner.com" in emails
    assert "Carol" in emails


@pytest.mark.asyncio
async def test_delete_event_with_external_attendees_lists_them_on_card_and_notifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    ev = _existing_event(
        organizer={"user_id": "ou_alice_1"},
        attendees=[
            {"type": "user", "user_id": "ou_alice_1", "display_name": "Alice"},
            {"type": "third_party", "third_party_email": "bob@partner.com"},
            {"type": "user", "user_id": "ou_carol_9", "display_name": "Carol"},
        ],
    )
    h.f_cli.get_event.return_value = ev
    h.f_cli.delete_event.return_value = {
        "provider": "feishu",
        "calendar_id": "primary",
        "event_id": "f-ev-1",
        "deleted": True,
    }

    def _approve_l2(action_type: str, payload: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        return (
            True,
            {
                "decisions": [
                    {
                        "type": "approve",
                        "second_confirm_acknowledged": True,
                        "confirmed_payload_sha256": payload["payload_sha256"],
                    }
                ]
            },
        )

    h.hitl.side_effect = _approve_l2

    res = await h.call("delete_event", event_id="f-ev-1")

    assert res["ok"] is True and res["deleted"] is True
    _, card = h.hitl.call_args.args
    assert card["requires_second_confirm"] is True
    assert card["args"]["before_attendees"] == ["bob@partner.com", "Carol"]
    assert card["args"]["external_attendees"] == ["bob@partner.com", "Carol"]
    assert h.f_cli.delete_event.call_args.kwargs["need_notification"] is True


@pytest.mark.asyncio
async def test_feishu_create_event_attendees_4xx_returns_partial_success_with_event_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Step 1 (create event) succeeds; Step 2 (add attendees) returns 400.
    client = FeishuCalendarClient()
    req_spy = create_autospec(
        client._request,
        side_effect=[
            {"event": {"event_id": "f-created-42", "summary": "Client Review"}},
            FeishuCalendarAPIError("invalid attendee", status_code=400, code=191002),
        ],
    )
    monkeypatch.setattr(client, "_request", req_spy)

    partial_ev = await client.create_event(
        access_token="tok",
        calendar_id="primary",
        body={"summary": "Client Review"},
        attendees=["bad@partner.com"],
        tz_name="Asia/Shanghai",
    )
    assert partial_ev["event_id"] == "f-created-42"
    assert partial_ev["attendees_status"] == "failed"

    h = _Harness(monkeypatch, conn=_conn())
    h.f_cli.create_event.return_value = partial_ev
    h.hitl.side_effect = lambda _t, p: (
        True,
        {
            "decisions": [
                {
                    "type": "approve",
                    "second_confirm_acknowledged": True,
                    "confirmed_payload_sha256": p["payload_sha256"],
                }
            ]
        },
    )

    res = await h.call("create_event", attendees=["bad@partner.com"], **_CREATE_ARGS)

    assert res["partial_success"] is True
    assert res["status"] == "event_created_attendees_failed"
    assert res["event_id"] == "f-created-42"
    assert res["attendees_added"] is False
    assert "f-created-42" in res["message"]
    assert all(st != "failed" for _, st in h.statuses)


@pytest.mark.asyncio
async def test_feishu_create_event_attendees_network_error_reports_unconfirmed_not_full_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FeishuCalendarClient()
    req_spy = create_autospec(
        client._request,
        side_effect=[
            {"event": {"event_id": "f-created-99", "summary": "Client Review"}},
            FeishuCalendarAPIError("ReadTimeout", error_code="network_error"),
        ],
    )
    monkeypatch.setattr(client, "_request", req_spy)

    ambiguous_ev = await client.create_event(
        access_token="tok",
        calendar_id="primary",
        body={"summary": "Client Review"},
        attendees=["bob@partner.com"],
        tz_name="Asia/Shanghai",
    )
    assert ambiguous_ev["event_id"] == "f-created-99"
    assert ambiguous_ev["attendees_status"] == "unconfirmed"

    h = _Harness(monkeypatch, conn=_conn())
    h.f_cli.create_event.return_value = ambiguous_ev
    h.hitl.side_effect = lambda _t, p: (
        True,
        {
            "decisions": [
                {
                    "type": "approve",
                    "second_confirm_acknowledged": True,
                    "confirmed_payload_sha256": p["payload_sha256"],
                }
            ]
        },
    )

    res = await h.call("create_event", attendees=["bob@partner.com"], **_CREATE_ARGS)

    assert res["ok"] is False
    assert res["partial_success"] is True
    assert res["error"] == "write_result_unconfirmed"
    assert res["status"] == "event_created_attendees_unconfirmed"
    assert res["event_id"] == "f-created-99"
    assert res["check_calendar"] is True


@pytest.mark.asyncio
async def test_reconcile_create_with_attendees_stays_unconfirmed_when_attendees_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f_cli = create_autospec(FeishuCalendarClientProtocol, instance=True)
    g_cli = create_autospec(cal_tools_mod.GoogleCalendarClientProtocol, instance=True)
    ev_without_att = normalize_feishu_event(
        {
            "event_id": "f-rec-1",
            "summary": "Client Review",
            "idempotency_key": "dalton-cal:appr-rec-1",
            "attendees": [],
        },
        calendar_id="primary",
        tz_name="Asia/Shanghai",
    )
    f_cli.list_events_page.return_value = {"items": [ev_without_att], "has_more": False}
    f_cli.get_event.return_value = ev_without_att

    async def _noop(tid: str, payload: dict[str, Any]) -> dict[str, Any]:
        return payload

    cmd = await cal_tools_mod._reconcile_unconfirmed_calendar_write(
        provider="feishu",
        action="create_event",
        calendar_id="primary",
        event_id=None,
        tz_name="Asia/Shanghai",
        write_payload={"summary": "Client Review"},
        card_args={"summary": "Client Review", "start_time": "2026-12-10T14:00:00+08:00"},
        pre_read_marker=None,
        idempotency_key="dalton-cal:appr-rec-1",
        approval_id="appr-rec-1",
        caller_user_id="user-1",
        thread_id=str(uuid4()),
        tool_call_id="tc-rec-att",
        fresh_tok=_token(),
        frozen_state={"attendees": ["bob@partner.com"]},
        google_cli=g_cli,
        feishu_cli=f_cli,
        attach_notice=_noop,
    )
    res = _payload(cmd)
    assert res["ok"] is False
    assert res["error"] == "write_result_unconfirmed"
    assert res["partial_success"] is True
    assert res["event_id"] == "f-rec-1"


@pytest.mark.asyncio
async def test_refreshed_token_missing_write_scope_returns_scope_missing_before_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn(writable=True))
    # Refresh kept :create but dropped :update / :delete -> must NOT show confirmation card.
    h.token_fn.return_value = dc_replace(
        _token(),
        granted_scopes=(*FEISHU_CALENDAR_SCOPES, "calendar:calendar.event:create"),
    )

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["error"] == "calendar_write_scope_missing"
    assert res["settings_path"] == cal_tools_mod.PERSONAL_INTEGRATIONS_SETTINGS_PATH
    assert "飞书日历" in res["message"]
    h.hitl.assert_not_called()
    h.create_approval.assert_not_awaited()
    assert h.write_calls() == []


@pytest.mark.asyncio
async def test_refreshed_token_raising_missing_scopes_returns_scope_missing_before_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn(writable=True))
    h.token_fn.side_effect = MissingRequiredScopesError("missing calendar:calendar.event:create")

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["error"] == "calendar_write_scope_missing"
    assert res["settings_path"] == cal_tools_mod.PERSONAL_INTEGRATIONS_SETTINGS_PATH
    assert "飞书日历" in res["message"]
    h.hitl.assert_not_called()
    assert h.write_calls() == []


@pytest.mark.asyncio
async def test_second_post_for_attendees_is_blocked_when_boundary_fails_and_keeps_event_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Step 1 creates the event; before Step 2 (POST /attendees), auth_epoch changes.
    # The second POST MUST NOT be sent, and the receipt reports partial_success with event_id.
    client = FeishuCalendarClient()
    req_spy = create_autospec(
        client._request,
        return_value={"event": {"event_id": "f-created-77", "summary": "Client Review"}},
    )
    monkeypatch.setattr(client, "_request", req_spy)

    h = _Harness(monkeypatch, conn=_conn())
    h.tool = create_calendar_tools(feishu_client=client)[0]
    h.hitl.side_effect = lambda _t, p: (
        True,
        {
            "decisions": [
                {
                    "type": "approve",
                    "second_confirm_acknowledged": True,
                    "confirmed_payload_sha256": p["payload_sha256"],
                }
            ]
        },
    )
    # 1st get_connection (before Step 1 POST): auth_epoch=1; 2nd (before Step 2 POST): auth_epoch=2.
    monkeypatch.setattr(
        cal_tools_mod.db,
        "get_connection",
        create_autospec(
            _GET_CONNECTION,
            side_effect=[_conn(), dc_replace(_conn(), auth_epoch=2)],
        ),
    )

    res = await h.call("create_event", attendees=["bob@partner.com"], **_CREATE_ARGS)

    assert req_spy.await_count == 1
    assert res["partial_success"] is True
    assert res["status"] == "event_created_attendees_failed"
    assert res["event_id"] == "f-created-77"
    assert res["attendees_added"] is False
    assert res["attendees_abort_code"] == "scope_changed"


@pytest.mark.asyncio
async def test_update_refused_before_card_when_organizer_missing_or_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    for org in (None, {"user_id": "ou_carol_9"}):
        h.f_cli.get_event.return_value = _existing_event(organizer=org)
        res = await h.call("update_event", event_id="f-ev-1", summary="Updated")
        assert res["error"] == "not_event_organizer"
        h.hitl.assert_not_called()
        assert h.write_calls() == []


def test_feishu_version_fingerprint_includes_reminders_and_recurrence() -> None:
    base_raw = {
        "event_id": "f-ev-1",
        "summary": "Weekly Sync",
        "start_time": {"timestamp": "1796954400", "timezone": "Asia/Shanghai"},
        "end_time": {"timestamp": "1796958000", "timezone": "Asia/Shanghai"},
        "reminders": [{"minutes": 15}],
        "recurrence": "FREQ=WEEKLY;BYDAY=MO",
    }
    ev_base = normalize_feishu_event(base_raw, calendar_id="primary", tz_name="Asia/Shanghai")
    ev_rem_changed = normalize_feishu_event(
        {**base_raw, "reminders": [{"minutes": 30}]},
        calendar_id="primary",
        tz_name="Asia/Shanghai",
    )
    ev_rec_changed = normalize_feishu_event(
        {**base_raw, "recurrence": "FREQ=WEEKLY;BYDAY=TU"},
        calendar_id="primary",
        tz_name="Asia/Shanghai",
    )
    ev_inst_changed = normalize_feishu_event(
        {**base_raw, "recurring_event_id": "f-series-root"},
        calendar_id="primary",
        tz_name="Asia/Shanghai",
    )
    assert ev_base["version_marker"] != ev_rem_changed["version_marker"]
    assert ev_base["version_marker"] != ev_rec_changed["version_marker"]
    assert ev_base["version_marker"] != ev_inst_changed["version_marker"]


@pytest.mark.asyncio
async def test_attendees_pagination_exceeding_limit_refuses_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FeishuCalendarClient()
    pages: list[dict[str, Any]] = [
        {
            "event": {
                "event_id": "f-huge",
                "summary": "Company All Hands",
                "has_more_attendee": True,
                "event_organizer": {"user_id": "ou_alice_1"},
            }
        }
    ]
    for i in range(20):
        pages.append(
            {
                "items": [{"type": "user", "user_id": f"ou_u{i}", "display_name": f"User {i}"}],
                "has_more": True,
                "page_token": f"tok-{i + 1}",
            }
        )
    req_spy = create_autospec(client._request, side_effect=pages)
    monkeypatch.setattr(client, "_request", req_spy)

    ev = await client.get_event(
        access_token="tok",
        calendar_id="primary",
        event_id="f-huge",
        tz_name="Asia/Shanghai",
    )
    assert ev.get("attendees_truncated") is True

    h = _Harness(monkeypatch, conn=_conn())
    h.f_cli.get_event.return_value = ev

    res = await h.call("delete_event", event_id="f-huge")

    assert res["error"] == "too_many_attendees"
    h.hitl.assert_not_called()
    assert h.write_calls() == []


@pytest.mark.asyncio
async def test_reconcile_create_prefers_stored_created_event_id_over_list_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f_cli = create_autospec(FeishuCalendarClientProtocol, instance=True)
    g_cli = create_autospec(cal_tools_mod.GoogleCalendarClientProtocol, instance=True)
    monkeypatch.setattr(
        cal_tools_mod.db,
        "update_action_approval_state",
        create_autospec(_UPDATE_APPROVAL_STATE, return_value=True),
    )
    ev_with_att = normalize_feishu_event(
        {
            "event_id": "f-known-88",
            "summary": "Client Review",
            "attendees": [{"type": "third_party", "third_party_email": "bob@partner.com"}],
        },
        calendar_id="primary",
        tz_name="Asia/Shanghai",
    )
    f_cli.get_event.return_value = ev_with_att

    async def _noop(tid: str, payload: dict[str, Any]) -> dict[str, Any]:
        return payload

    cmd = await cal_tools_mod._reconcile_unconfirmed_calendar_write(
        provider="feishu",
        action="create_event",
        calendar_id="primary",
        event_id=None,
        tz_name="Asia/Shanghai",
        write_payload={"summary": "Client Review"},
        card_args={"summary": "Client Review"},
        pre_read_marker=None,
        idempotency_key="dalton-cal:appr-known-88",
        approval_id="appr-known-88",
        caller_user_id="user-1",
        thread_id=str(uuid4()),
        tool_call_id="tc-rec-known",
        fresh_tok=_token(),
        frozen_state={
            "created_event_id": "f-known-88",
            "attendees": ["bob@partner.com"],
        },
        google_cli=g_cli,
        feishu_cli=f_cli,
        attach_notice=_noop,
    )
    res = _payload(cmd)
    assert res["ok"] is True
    assert res["reconciled"] is True
    assert res["event"]["event_id"] == "f-known-88"
    f_cli.get_event.assert_awaited_once()
    f_cli.list_events_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_feishu_app_write_permission_missing_create_returns_bilingual_prompt_without_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    h.f_cli.create_event.side_effect = FeishuCalendarAPIError(
        "Access denied. One of the following scopes is required: [calendar:calendar.event:create]",
        status_code=403,
        code=99991672,
    )

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["ok"] is False
    assert res["error"] == "calendar_write_app_permission_missing"
    assert res["retryable"] is False
    assert res["provider"] == "feishu"
    assert res["feishu_code"] == 99991672
    assert res["required_scopes"] == list(FEISHU_CALENDAR_WRITE_SCOPES)
    assert "飞书应用尚未开通或发布日历写入权限" in res["message"]
    assert "管理员" in res["message"]
    assert "请勿重试" in res["message"]
    assert "Feishu app does not have calendar write permissions" in res["message_en"]
    assert "Do not retry" in res["message_en"]
    # Called strictly once: no automatic retry, and approval marked failed (not left ambiguous).
    assert h.f_cli.create_event.await_count == 1
    assert any(status == "failed" for _, status in h.statuses)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "status_code"),
    [
        ("update_event", 400),
        ("delete_event", 200),
    ],
)
async def test_feishu_app_write_permission_missing_update_and_delete_mark_failed_without_retry(
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    status_code: int,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    err = FeishuCalendarAPIError(
        "Access denied. One of the following scopes is required",
        status_code=status_code,
        code=99991672,
    )
    h.f_cli.get_event.return_value = _existing_event(organizer={"open_id": "ou_alice_1"})
    if action == "update_event":
        h.f_cli.update_event.side_effect = err
        res = await h.call("update_event", event_id="f-ev-1", summary="Updated Title")
        assert h.f_cli.update_event.await_count == 1
    else:
        h.f_cli.delete_event.side_effect = err
        res = await h.call("delete_event", event_id="f-ev-1")
        assert h.f_cli.delete_event.await_count == 1

    assert res["ok"] is False
    assert res["error"] == "calendar_write_app_permission_missing"
    assert res["retryable"] is False
    assert res["message"] and res["message_en"]
    assert any(status == "failed" for _, status in h.statuses)


@pytest.mark.asyncio
async def test_feishu_user_scope_missing_99991679_guides_user_to_reauthorize_not_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    h.f_cli.get_event.return_value = _existing_event(organizer={"open_id": "ou_alice_1"})
    h.f_cli.update_event.side_effect = FeishuCalendarAPIError(
        "Unauthorized. User has not authorized required scope",
        status_code=403,
        code=99991679,
    )

    res = await h.call("update_event", event_id="f-ev-1", summary="Updated Title")

    assert res["ok"] is False
    assert res["error"] == "calendar_write_scope_missing"
    assert res["retryable"] is False
    assert res["feishu_code"] == 99991679
    assert res["settings_path"] == "/settings?tab=integrations#dalton-personal-integrations"
    assert "设置" in res["message"]
    assert "管理员" not in res["message"]
    assert "Settings" in res["message_en"]
    assert "administrator" not in res["message_en"].lower()
    assert h.f_cli.update_event.await_count == 1
    assert any(status == "failed" for _, status in h.statuses)


@pytest.mark.asyncio
async def test_feishu_bare_http_403_without_business_code_gives_generic_rejection_not_missing_permission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    h.f_cli.create_event.side_effect = FeishuCalendarAPIError(
        "Feishu Calendar API returned non-JSON HTTP 403.",
        status_code=403,
        code=None,
    )

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["ok"] is False
    assert res["error"] == "calendar_write_rejected"
    assert res["retryable"] is False
    assert "飞书拒绝了这次日程操作" in res["message"]
    assert "权限" not in res["message"]
    assert "Feishu rejected this calendar operation" in res["message_en"]
    assert "permission" not in res["message_en"].lower()
    assert h.f_cli.create_event.await_count == 1
    assert any(status == "failed" for _, status in h.statuses)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "feishu_code"),
    [
        (401, 99991671),
        (403, 99991677),
        (403, 191004),
        (401, 99991663),
        (403, 99991668),
        (400, 191002),
    ],
)
async def test_feishu_token_and_resource_errors_are_not_classified_as_missing_permission(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    feishu_code: int,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    h.f_cli.create_event.side_effect = FeishuCalendarAPIError(
        "upstream client error",
        status_code=status_code,
        code=feishu_code,
    )

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["ok"] is False
    assert res["error"] == "calendar_write_failed"
    assert h.f_cli.create_event.await_count == 1
