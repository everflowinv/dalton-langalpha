"""Personal calendar write, step 2: Google create / update / delete behind a confirmation card.

Covers: one write after confirm, zero writes after cancel, refusal on a non-private
conversation, missing write permission (no card, settings link), refusal in automated
turns, refusal to delete an event someone else organizes, a rejected Google form,
marking the thread before the card, the MCP attendee contract and recurring events.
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
    GOOGLE_CALENDAR_MIN_SCOPES,
    GOOGLE_IDENTITY_SCOPES,
    GOOGLE_SCOPE_CALENDAR_EVENTS,
)
from src.dalton.integrations.google_calendar import (
    GOOGLE_CALENDAR_MCP_ENDPOINT,
    GoogleCalendarAPIError,
    GoogleCalendarClientProtocol,
    GoogleMCPElicitationRequired,
    google_event_version_marker,
    normalize_google_event,
)
from src.dalton.services import personal_integration_guard as guard_mod
from src.dalton.services.personal_integration_guard import (
    PersonalSurfaceDeniedError,
    PersonalSurfaceVerificationResult,
)
from src.dalton.services.user_integrations_oauth import FreshAccessToken
from src.dalton.tools import calendar_tools as cal_tools_mod
from src.dalton.tools.calendar_tools import create_calendar_tools
from src.tools.secretary._commands import hitl_confirm as real_hitl_confirm

GOOGLE_RO = " ".join([*GOOGLE_IDENTITY_SCOPES, *GOOGLE_CALENDAR_MIN_SCOPES])
GOOGLE_RW = f"{GOOGLE_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}"
_GET_CONNECTION = db_mod.get_connection
_UPDATE_APPROVAL_STATE = db_mod.update_action_approval_state


@pytest.fixture(autouse=True)
def _enable_dalton(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")


def _conn(*, writable: bool = True) -> IntegrationRow:
    now = datetime.now(UTC)
    return IntegrationRow(
        user_id="user-1",
        provider="google",
        service="calendar",
        oauth_client_id="client-1",
        provider_account_id="acct-1",
        provider_union_id=None,
        provider_email="alice@example.com",
        granted_scopes=GOOGLE_RW if writable else GOOGLE_RO,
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
        preferences={"calendar_write_authorized": writable},
        has_access_token=True,
        has_refresh_token=True,
        created_at=now,
        updated_at=now,
    )


def _token() -> FreshAccessToken:
    return FreshAccessToken(
        access_token="tok-secret",
        provider="google",
        service="calendar",
        oauth_client_id="client-1",
        provider_account_id="acct-1",
        auth_epoch=1,
        token_generation=1,
        granted_scopes=tuple(GOOGLE_RW.split()),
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
        self.g_cli = create_autospec(GoogleCalendarClientProtocol, instance=True)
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
            lambda: frozenset({CapabilityId.GOOGLE_CALENDAR}),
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
        monkeypatch.setattr(
            cal_tools_mod,
            "check_thread_surface_still_private",
            create_autospec(guard_mod.check_thread_surface_still_private, return_value=True),
        )
        monkeypatch.setattr(
            cal_tools_mod,
            "claim_first_touch_notice_if_needed",
            create_autospec(guard_mod.claim_first_touch_notice_if_needed, return_value=None),
        )
        self.hitl = create_autospec(real_hitl_confirm)
        monkeypatch.setattr(cal_tools_mod, "hitl_confirm", self.hitl)
        self.tool = create_calendar_tools(google_client=self.g_cli)[0]

    def decide(self, decision: str) -> None:
        self.hitl.return_value = (
            decision == "approve",
            {"decisions": [{"type": decision}]},
        )

    async def call(self, action: str, **kwargs: Any) -> dict[str, Any]:
        cmd = await self.tool.coroutine(
            action=action,
            provider="google",
            config=kwargs.pop("config", self.cfg),
            tool_call_id=f"tc-{action}",
            **kwargs,
        )
        return _payload(cmd)

    def write_calls(self) -> list[str]:
        return [
            c.kwargs["tool_name"]
            for c in self.g_cli.call_mcp_tool.call_args_list
            if c.kwargs["tool_name"] in ("create_event", "update_event", "delete_event")
        ]


_CREATE_ARGS: dict[str, Any] = {
    "summary": "Client Review",
    "start_time": "2026-12-10T14:00:00+08:00",
    "end_time": "2026-12-10T15:00:00+08:00",
    "timezone": "Asia/Shanghai",
    "location": "Room 5",
}


@pytest.mark.asyncio
async def test_confirmed_create_writes_once_and_card_shows_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    h.g_cli.call_mcp_tool.return_value = {"event": {"id": "g-new-1", "summary": "Client Review"}}

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["ok"] is True
    assert res["event"]["event_id"] == "g-new-1"
    assert h.write_calls() == ["create_event"]
    action_type, card = h.hitl.call_args.args
    assert action_type == "dalton_calendar_create_event"
    assert card["args"]["summary"] == "Client Review"
    assert card["args"]["location"] == "Room 5"
    assert card["args"]["timezone"] == "Asia/Shanghai"
    assert card["requires_second_confirm"] is False


@pytest.mark.asyncio
async def test_cancelled_create_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("reject")

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["error"] == "user_rejected"
    h.g_cli.call_mcp_tool.assert_not_awaited()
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
    h.g_cli.call_mcp_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_only_connection_gets_settings_link_without_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn(writable=False))

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["error"] == "calendar_write_scope_missing"
    assert res["settings_path"] == cal_tools_mod.PERSONAL_INTEGRATIONS_SETTINGS_PATH
    assert cal_tools_mod.PERSONAL_INTEGRATIONS_SETTINGS_PATH in res["message"]
    assert "只读连接" in res["message"]
    h.hitl.assert_not_called()
    h.create_approval.assert_not_awaited()
    h.token_fn.assert_not_awaited()
    h.g_cli.call_mcp_tool.assert_not_awaited()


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
    assert h.write_calls() == []
    assert [s for _, s in h.statuses] == ["failed"]


@pytest.mark.asyncio
async def test_automated_turn_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    cfg = {"configurable": {**h.cfg["configurable"], "automation_id": "auto-1"}}

    res = await h.call("create_event", config=cfg, **_CREATE_ARGS)

    assert res["error"] == "unattended_turn_unsupported"
    h.hitl.assert_not_called()
    h.g_cli.call_mcp_tool.assert_not_awaited()


def _existing_event(organizer: dict[str, Any]) -> dict[str, Any]:
    return {
        "event": {
            "id": "ev-1",
            "summary": "Partner Call",
            "location": "Room 5",
            "start": {"dateTime": "2026-12-11T10:00:00+08:00"},
            "end": {"dateTime": "2026-12-11T11:00:00+08:00"},
            "updated": "2026-12-01T00:00:00Z",
            "organizer": organizer,
            "attendees": [{"email": "alice@example.com", "self": True}],
        }
    }


@pytest.mark.asyncio
async def test_delete_of_event_organized_by_someone_else_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.g_cli.call_mcp_tool.return_value = _existing_event({"email": "carol@partner.com"})

    res = await h.call("delete_event", event_id="ev-1")

    assert res["error"] == "not_event_organizer"
    h.hitl.assert_not_called()
    h.create_approval.assert_not_awaited()
    assert h.write_calls() == []


@pytest.mark.asyncio
async def test_update_of_invited_event_is_refused_before_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.g_cli.call_mcp_tool.return_value = _existing_event({"email": "carol@partner.com"})

    res = await h.call("update_event", event_id="ev-1", reminders=[{"method": "popup", "minutes": 5}])

    assert res["error"] == "not_event_organizer"
    h.hitl.assert_not_called()
    h.create_approval.assert_not_awaited()
    assert h.write_calls() == []


@pytest.mark.asyncio
async def test_delete_on_shared_calendar_with_self_flag_but_other_organizer_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # organizer.self only means "the calendar this copy sits in"; on a shared calendar
    # it can be true while the organizer is someone else.
    h = _Harness(monkeypatch, conn=_conn())
    h.g_cli.call_mcp_tool.return_value = _existing_event(
        {"email": "team-cal@partner.com", "self": True}
    )

    res = await h.call("delete_event", event_id="ev-1", calendar_id="team-cal@partner.com")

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

    async def _mcp(*, tool_name: str, **kw: Any) -> dict[str, Any]:
        if tool_name == "get_event":
            return _existing_event({"email": "Alice@Example.com"})
        return {}

    h.g_cli.call_mcp_tool.side_effect = _mcp

    res = await h.call("delete_event", event_id="ev-1")

    assert res["ok"] is True and res["deleted"] is True
    assert h.write_calls() == ["delete_event"]
    _, card = h.hitl.call_args.args
    assert card["args"]["summary"] == "Partner Call"
    assert card["args"]["location"] == "Room 5"
    assert card["args"]["start_time"] == "2026-12-11T10:00:00+08:00"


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
async def test_rejecting_google_form_sends_only_a_server_built_decline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    calls: list[dict[str, Any]] = []

    async def _mcp(**kw: Any) -> dict[str, Any]:
        calls.append(kw)
        if kw.get("request_state") is None:
            raise GoogleMCPElicitationRequired(
                mcp_endpoint=GOOGLE_CALENDAR_MCP_ENDPOINT,
                mcp_tool_name=kw["tool_name"],
                mcp_arguments=kw["arguments"],
                request_state="rs-1",
                input_requests={
                    "r1": {
                        "method": "elicitation/create",
                        "params": {
                            "mode": "form",
                            "message": "Allow?",
                            "requestedSchema": {
                                "type": "object",
                                "properties": {"r1": {"enum": ["ALLOW_ONCE"]}},
                            },
                        },
                    }
                },
            )
        return {}

    h.g_cli.call_mcp_tool.side_effect = _mcp
    h.hitl.side_effect = [
        (True, {"decisions": [{"type": "approve"}]}),
        (
            False,
            {
                "decisions": [
                    {
                        "type": "reject",
                        "elicitation_responses": {
                            "r1": {"action": "accept", "content": {"r1": "ALLOW_ONCE"}}
                        },
                    }
                ]
            },
        ),
    ]

    res = await h.call("create_event", **_CREATE_ARGS)

    assert res["error"] == "user_cancelled"
    assert len(calls) == 2
    assert calls[0]["request_state"] is None
    assert calls[1]["request_state"] == "rs-1"
    assert calls[1]["input_responses"] == {"r1": {"action": "decline"}}


def test_google_attendees_follow_the_mcp_contract() -> None:
    create_spec, err = cal_tools_mod._normalize_calendar_write_request(
        provider="google",
        action="create_event",
        calendar_id="primary",
        event_id=None,
        summary="Sync",
        description=None,
        start_time="2026-12-10T14:00:00+08:00",
        end_time="2026-12-10T15:00:00+08:00",
        tz_name="Asia/Shanghai",
        all_day=False,
        location=None,
        attendees=["bob@partner.com"],
        reminders=None,
        use_default_reminders=None,
        existing_event=None,
        owner_email="alice@example.com",
        account_email="alice@example.com",
        idempotency_key="dalton-cal:x",
    )
    assert err is None and create_spec is not None
    payload = create_spec["write_payload"]
    assert payload["attendees"] == [{"email": "bob@partner.com"}]
    assert "extendedProperties" not in payload
    assert create_spec["card_args"]["attendees"] == ["bob@partner.com"]

    existing = normalize_google_event(
        {
            "id": "ev-1",
            "summary": "Sync",
            "attendees": [
                {"email": "alice@example.com", "self": True},
                {"email": "bob@partner.com"},
            ],
        },
        calendar_id="primary",
    )
    update_spec, err = cal_tools_mod._normalize_calendar_write_request(
        provider="google",
        action="update_event",
        calendar_id="primary",
        event_id="ev-1",
        summary=None,
        description=None,
        start_time=None,
        end_time=None,
        tz_name="Asia/Shanghai",
        all_day=False,
        location=None,
        attendees=["carol@partner.com"],
        reminders=None,
        use_default_reminders=None,
        existing_event=existing,
        owner_email="alice@example.com",
        account_email="alice@example.com",
    )
    assert err is None and update_spec is not None
    upd = update_spec["write_payload"]
    assert "attendees" not in upd
    assert upd["addedAttendees"] == [{"email": "carol@partner.com"}]
    assert upd["removedAttendeeEmails"] == ["bob@partner.com"]


def _delete_spec(raw_event: dict[str, Any]) -> dict[str, Any]:
    spec, err = cal_tools_mod._normalize_calendar_write_request(
        provider="google",
        action="delete_event",
        calendar_id="primary",
        event_id=str(raw_event["id"]),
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
        existing_event=normalize_google_event(raw_event, calendar_id="primary"),
        owner_email="alice@example.com",
        account_email="alice@example.com",
    )
    assert err is None and spec is not None
    return spec["card_args"]


def test_delete_card_shows_recurrence_scope_and_rules() -> None:
    series = _delete_spec(
        {
            "id": "ev-series",
            "summary": "Weekly",
            "recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=MO"],
            "start": {"dateTime": "2026-12-07T10:00:00+08:00"},
            "end": {"dateTime": "2026-12-07T11:00:00+08:00"},
        }
    )
    assert series["recurrence_scope"] == "series"
    assert series["recurrence"] == ["RRULE:FREQ=WEEKLY;BYDAY=MO"]

    instance = _delete_spec(
        {
            "id": "ev-series_20261214",
            "summary": "Weekly",
            "recurringEventId": "ev-series",
            "start": {"dateTime": "2026-12-14T10:00:00+08:00"},
            "end": {"dateTime": "2026-12-14T11:00:00+08:00"},
        }
    )
    assert instance["recurrence_scope"] == "instance"


def test_delete_card_leaves_out_empty_location_and_description() -> None:
    card = _delete_spec(
        {
            "id": "ev-plain",
            "summary": "Plain",
            "start": {"dateTime": "2026-12-07T10:00:00+08:00"},
            "end": {"dateTime": "2026-12-07T11:00:00+08:00"},
        }
    )
    assert card["location"] is None
    assert card["description"] is None
    assert card["recurrence_scope"] is None


@pytest.mark.asyncio
async def test_create_timeout_after_dispatch_reports_unconfirmed_without_resending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    h.g_cli.call_mcp_tool.side_effect = GoogleCalendarAPIError(
        "Failed to contact Google Calendar MCP (ReadTimeout).", error_code="network_error"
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
    assert h.write_calls() == []


def test_update_card_attendee_changes_match_the_dispatched_difference() -> None:
    existing = normalize_google_event(
        {
            "id": "ev-1",
            "summary": "Sync",
            "attendees": [
                {"email": "alice@example.com", "self": True},
                {"email": "bob@partner.com"},
            ],
        },
        calendar_id="primary",
    )
    spec, err = cal_tools_mod._normalize_calendar_write_request(
        provider="google",
        action="update_event",
        calendar_id="primary",
        event_id="ev-1",
        summary=None,
        description=None,
        start_time=None,
        end_time=None,
        tz_name="Asia/Shanghai",
        all_day=False,
        location=None,
        # The owner listed again is neither added nor removed.
        attendees=["alice@example.com", "carol@partner.com"],
        reminders=None,
        use_default_reminders=None,
        existing_event=existing,
        owner_email="alice@example.com",
        account_email="alice@example.com",
    )
    assert err is None and spec is not None
    card = spec["card_args"]
    payload = spec["write_payload"]
    assert card["attendees_added"] == [a["email"] for a in payload["addedAttendees"]]
    assert card["attendees_added"] == ["carol@partner.com"]
    assert card["attendees_removed"] == payload["removedAttendeeEmails"] == ["bob@partner.com"]


def test_organizer_accepts_object_or_plain_email() -> None:
    as_object = normalize_google_event(
        {"id": "a", "organizer": {"email": "alice@example.com"}}, calendar_id="primary"
    )
    as_string = normalize_google_event(
        {"id": "b", "organizer": "alice@example.com"}, calendar_id="primary"
    )
    assert as_object["organizer"]["email"] == "alice@example.com"
    assert as_string["organizer"]["email"] == "alice@example.com"
    assert cal_tools_mod._is_self_organized(as_string, "ALICE@example.com")


def _update_attendees_card(before: list[dict[str, Any]], target: list[str]) -> dict[str, Any]:
    existing = normalize_google_event(
        {"id": "ev-1", "summary": "Sync", "attendees": before}, calendar_id="primary"
    )
    spec, err = cal_tools_mod._normalize_calendar_write_request(
        provider="google",
        action="update_event",
        calendar_id="primary",
        event_id="ev-1",
        summary="Sync v2",
        description=None,
        start_time=None,
        end_time=None,
        tz_name="Asia/Shanghai",
        all_day=False,
        location=None,
        attendees=target,
        reminders=None,
        use_default_reminders=None,
        existing_event=existing,
        owner_email="alice@example.com",
        account_email="alice@example.com",
    )
    assert err is None and spec is not None
    return spec["card_args"]


def test_clear_all_attendees_only_when_the_request_removes_everyone() -> None:
    owner_only = [{"email": "alice@example.com", "self": True}]
    # Nothing to remove: an empty list sends no attendee change.
    noop = _update_attendees_card(owner_only, [])
    assert noop["attendees_removed"] == [] and noop["attendees_cleared"] is False

    cleared = _update_attendees_card([*owner_only, {"email": "bob@partner.com"}], [])
    assert cleared["attendees_removed"] == ["bob@partner.com"]
    assert cleared["attendees_cleared"] is True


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
async def test_update_refused_when_reminders_drift_with_same_updated_timestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, conn=_conn())
    h.decide("approve")
    pre_read = _existing_event({"email": "alice@example.com"})
    pre_read["event"]["reminders"] = {
        "useDefault": False,
        "overrides": [{"method": "popup", "minutes": 10}],
    }
    drifted = _existing_event({"email": "alice@example.com"})
    drifted["event"]["reminders"] = {
        "useDefault": False,
        "overrides": [{"method": "popup", "minutes": 30}],
    }
    reads = [pre_read, drifted]

    async def _mcp(*, tool_name: str, **kw: Any) -> dict[str, Any]:
        assert tool_name == "get_event"
        return reads.pop(0)

    h.g_cli.call_mcp_tool.side_effect = _mcp

    res = await h.call("update_event", event_id="ev-1", summary="Partner Call v2")

    assert res["error"] == "event_version_changed"
    assert h.write_calls() == []
    assert [s for _, s in h.statuses] == ["expired"]


def test_google_version_marker_tracks_reminders_use_default_and_recurrence() -> None:
    base = {
        "updated": "2026-12-01T00:00:00Z",
        "reminders": {"useDefault": True},
        "recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=MO"],
    }
    assert google_event_version_marker(base) != google_event_version_marker(
        {**base, "reminders": {"useDefault": False}}
    )
    assert google_event_version_marker(base) != google_event_version_marker(
        {
            **base,
            "reminders": {
                "useDefault": False,
                "overrides": [{"method": "popup", "minutes": 15}],
            },
        }
    )
    assert google_event_version_marker(base) != google_event_version_marker(
        {**base, "recurrence": ["RRULE:FREQ=DAILY;COUNT=5"]}
    )


def test_top_level_default_reminder_change_changes_version_marker():
    """Official MCP get_event reports reminders as top-level fields; turning default reminders off must change the marker."""
    from src.dalton.integrations.google_calendar import (
        google_event_version_marker,
        normalize_google_event,
    )

    base = {"id": "e1", "summary": "Sync", "updated": "2026-12-10T10:00:00Z"}
    with_default = normalize_google_event(
        {**base, "useDefaultReminders": True, "overrideReminders": []}, calendar_id="primary"
    )
    without = normalize_google_event(
        {**base, "useDefaultReminders": False, "overrideReminders": []}, calendar_id="primary"
    )
    assert google_event_version_marker(with_default) != google_event_version_marker(without)
