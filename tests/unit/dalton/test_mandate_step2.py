"""Odds hurdles step 2 (三-58): member write endpoint owner check and the ``dalton_mandate`` tool."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from langgraph.types import Command

from src.dalton import access_tiers
from src.dalton import mandate as mod
from src.dalton.app.router import router as dalton_router
from src.dalton.tools import mandate_tools as tool_mod
from src.server.dependencies.principal import Principal
from src.server.handlers import checkpoint_handler
from src.server.handlers.checkpoint_handler import settle_resume_request
from src.server.utils.api import get_current_user_id, note_caller
from src.tools.secretary._commands import puts_card
from tests.unit.dalton.test_underwriting_mandate import _Store
from tests.unit.server.test_cos_confirm_authenticity import (
    INTERRUPT_ID,
    OWNER_ID,
    THREAD_ID,
    TOOL_CALL_ID,
    _make_raw_request,
    _resume_body,
    _set_auth_mode,
    _setup_checkpointer,
)

_ADMIN = "00000000-0000-0000-0000-000000000001"
_INTERNAL = "00000000-0000-0000-0000-0000000000a1"
_EXTERNAL = "00000000-0000-0000-0000-0000000000e1"
_OTHER_EXTERNAL = "00000000-0000-0000-0000-0000000000e2"
_TIERS = {_ADMIN: "admin", _INTERNAL: "internal", _EXTERNAL: "external", _OTHER_EXTERNAL: "external"}
_REAL_CLASSIFY = access_tiers.classify_owner_tier
_REAL_HITL = tool_mod.hitl_confirm


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-encryption-key-32-bytes-long")
    mod.invalidate_mandate_cache()
    st = _Store()

    @asynccontextmanager
    async def _fake_db():
        yield st.conn()

    monkeypatch.setattr(mod, "get_db_connection", _fake_db)

    async def _tier(user_id: Any, *, conn: Any = None) -> Any:
        return _TIERS.get(str(user_id), "external")

    classify = create_autospec(_REAL_CLASSIFY, side_effect=_tier)
    monkeypatch.setattr(access_tiers, "classify_owner_tier", classify)
    monkeypatch.setattr(tool_mod, "classify_owner_tier", classify)
    yield st
    mod.invalidate_mandate_cache()


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


def _client(caller: str) -> TestClient:
    app = FastAPI()
    app.include_router(dalton_router)
    app.dependency_overrides[get_current_user_id] = lambda: caller
    return TestClient(app)


@pytest.mark.parametrize(
    ("caller", "target", "status"),
    [
        (_EXTERNAL, _EXTERNAL, 200),  # own set
        (_ADMIN, _EXTERNAL, 200),  # admin for an external member
        (_OTHER_EXTERNAL, _EXTERNAL, 403),  # another external member
        (_INTERNAL, _EXTERNAL, 403),  # non-admin internal member
        (_INTERNAL, _INTERNAL, 403),  # internal members have no own set
        (_ADMIN, _INTERNAL, 403),  # admin cannot make a set for an internal member
    ],
)
def test_member_mandate_write_owner_check(
    store: _Store, caller: str, target: str, status: int
) -> None:
    resp = _client(caller).put(
        f"/api/v1/dalton/mandate/users/{target}",
        json={"expected_revision": 0, "long_hurdle_annual": 0.2},
    )
    assert resp.status_code == status, resp.text
    key = mod.user_mandate_setting_key(target)
    if status == 200:
        assert json.loads(store.rows[key]) == {"long_hurdle_annual": 0.2}
        assert store.audit[-1][1] == caller
    else:
        assert key not in store.rows
        assert store.revision == 0


def test_member_write_stale_revision_conflicts(store: _Store) -> None:
    store.revision = 3
    resp = _client(_EXTERNAL).put(
        f"/api/v1/dalton/mandate/users/{_EXTERNAL}",
        json={"expected_revision": 2, "long_hurdle_annual": 0.2},
    )
    assert resp.status_code == 409
    assert resp.json()["code"] == "revision_conflict"


def test_get_mandate_readable_by_every_member_with_own_set_for_external(store: _Store) -> None:
    store.rows[mod.UNDERWRITING_MANDATE_SETTING_KEY] = json.dumps({"long_hurdle_annual": 0.18})
    store.rows[mod.user_mandate_setting_key(_EXTERNAL)] = json.dumps({"short_hurdle_annual": 0.3})

    internal = _client(_INTERNAL).get("/api/v1/dalton/mandate").json()
    assert internal["viewer_tier"] == "internal"
    assert internal["effective"]["long_hurdle_annual"] == pytest.approx(0.18)
    assert internal["own"] is None

    external = _client(_EXTERNAL).get("/api/v1/dalton/mandate").json()
    assert external["viewer_tier"] == "external"
    assert external["own"]["overrides"] == {"short_hurdle_annual": 0.3}
    assert external["own"]["effective"]["long_hurdle_annual"] == pytest.approx(0.18)
    assert external["own"]["effective"]["short_hurdle_annual"] == pytest.approx(0.3)


# ---------------------------------------------------------------------------
# dalton_mandate tool
# ---------------------------------------------------------------------------


def _tool() -> Any:
    (tool,) = tool_mod.build_mandate_tools(role="chief_of_staff")
    return tool


async def _call(user_id: str, **args: Any) -> dict[str, Any]:
    cmd = await _tool().coroutine(
        **args, config={"configurable": {"user_id": user_id}}, tool_call_id="tc-1"
    )
    assert isinstance(cmd, Command)
    content = cmd.update["messages"][0].content
    try:
        return json.loads(content)
    except ValueError:
        return {"text": content}


def _approve_with_card_token(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []

    def _fake(action_type: str, payload: dict[str, Any]) -> tuple[bool, dict]:
        cards.append({"type": action_type, **payload})
        return True, {"decisions": [{"type": "approve", "confirm_token": payload["confirm_token"]}]}

    monkeypatch.setattr(tool_mod, "hitl_confirm", create_autospec(_REAL_HITL, side_effect=_fake))
    return cards


def test_tool_registered_for_cos_and_card_routing() -> None:
    assert tool_mod.build_mandate_tools(role="analyst") == []
    assert puts_card("dalton_mandate", {"action": "set"}) is True
    assert puts_card("dalton_mandate", {"action": "get"}) is False


@pytest.mark.asyncio
async def test_get_shows_effective_by_workspace_owner(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.rows[mod.UNDERWRITING_MANDATE_SETTING_KEY] = json.dumps({"long_hurdle_annual": 0.18})
    store.rows[mod.user_mandate_setting_key(_EXTERNAL)] = json.dumps({"long_hurdle_annual": 0.25})
    from src.server.database import workspace as ws_db

    monkeypatch.setattr(
        ws_db,
        "get_workspace",
        create_autospec(ws_db.get_workspace, return_value={"user_id": _EXTERNAL}),
    )
    cmd = await _tool().coroutine(
        action="get",
        config={"configurable": {"user_id": _EXTERNAL, "workspace_id": "ws-ext"}},
        tool_call_id="tc-1",
    )
    out = json.loads(cmd.update["messages"][0].content)
    assert out["effective"]["long_hurdle_annual"] == pytest.approx(0.25)
    assert out["team_overrides"] == {"long_hurdle_annual": 0.18}
    assert out["own_overrides"] == {"long_hurdle_annual": 0.25}
    assert out["edit_scope"] == "own"

    internal = await _call(_INTERNAL, action="get")
    assert internal["effective"]["long_hurdle_annual"] == pytest.approx(0.18)
    assert internal["edit_scope"] is None


@pytest.mark.asyncio
async def test_admin_set_writes_team_after_card_with_before_after(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    cards = _approve_with_card_token(monkeypatch)
    out = await _call(_ADMIN, action="set", values={"long_hurdle_annual": 0.18})
    assert out["success"] is True and out["changed"] is True
    assert cards[0]["type"] == tool_mod.MANDATE_ACTION_TYPE
    assert cards[0]["args"]["范围"] == "团队一套"
    assert cards[0]["args"]["多头年化要求回报"] == (
        "15% → 18%；将固定为明确设置，之后不再跟随默认值"
    )
    assert json.loads(store.rows[mod.UNDERWRITING_MANDATE_SETTING_KEY]) == {
        "long_hurdle_annual": 0.18
    }
    assert store.revision == 1


@pytest.mark.asyncio
async def test_external_set_and_reset_touch_only_own_set(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.rows[mod.UNDERWRITING_MANDATE_SETTING_KEY] = json.dumps({"long_hurdle_annual": 0.18})
    cards = _approve_with_card_token(monkeypatch)
    own_key = mod.user_mandate_setting_key(_EXTERNAL)

    out = await _call(_EXTERNAL, action="set", values={"anchor_stale_days": 30})
    assert out["success"] is True
    assert cards[-1]["args"]["范围"] == "我自己的一套"
    assert cards[-1]["args"]["锚价过期天数"].startswith("14 天 → 30 天")
    assert json.loads(store.rows[own_key]) == {"anchor_stale_days": 30}
    assert json.loads(store.rows[mod.UNDERWRITING_MANDATE_SETTING_KEY]) == {
        "long_hurdle_annual": 0.18
    }

    out = await _call(_EXTERNAL, action="reset")
    assert out["success"] is True
    assert own_key not in store.rows


@pytest.mark.asyncio
async def test_declined_card_writes_nothing(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(_REAL_HITL, return_value=(False, {"decisions": [{"type": "reject"}]})),
    )
    out = await _call(_ADMIN, action="set", values={"long_hurdle_annual": 0.18})
    assert "没有写入" in out["text"]
    assert store.rows == {} and store.revision == 0 and store.audit == []


@pytest.mark.asyncio
async def test_token_mismatch_writes_nothing(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(
            _REAL_HITL,
            return_value=(True, {"decisions": [{"type": "approve", "confirm_token": "stale"}]}),
        ),
    )
    out = await _call(_ADMIN, action="set", values={"long_hurdle_annual": 0.18})
    assert out["code"] == "scope_changed"
    assert store.rows == {} and store.revision == 0


@pytest.mark.asyncio
async def test_non_admin_internal_cannot_change_team(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    hitl = create_autospec(_REAL_HITL, return_value=(True, {}))
    monkeypatch.setattr(tool_mod, "hitl_confirm", hitl)
    out = await _call(_INTERNAL, action="set", values={"long_hurdle_annual": 0.18})
    assert out["code"] == "forbidden"
    hitl.assert_not_called()
    assert store.rows == {} and store.revision == 0


@pytest.mark.asyncio
async def test_invalid_values_rejected_before_card(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    hitl = create_autospec(_REAL_HITL, return_value=(True, {}))
    monkeypatch.setattr(tool_mod, "hitl_confirm", hitl)
    out = await _call(_ADMIN, action="set", values={"long_hurdle_annual": 5})
    assert out["code"] == "invalid_values"
    out = await _call(_ADMIN, action="set", values={"bogus": 0.1})
    assert out["code"] == "invalid_values"
    hitl.assert_not_called()


def _fail_role_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real lookup reads "unknown" when the role query fails."""
    unknown = create_autospec(_REAL_CLASSIFY, return_value="unknown")
    monkeypatch.setattr(access_tiers, "classify_owner_tier", unknown)
    monkeypatch.setattr(tool_mod, "classify_owner_tier", unknown)


def test_member_write_refused_when_role_lookup_fails(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fail_role_lookup(monkeypatch)
    resp = _client(_INTERNAL).put(
        f"/api/v1/dalton/mandate/users/{_INTERNAL}",
        json={"expected_revision": 0, "long_hurdle_annual": 0.2},
    )
    assert resp.status_code == 403
    assert store.rows == {} and store.revision == 0


@pytest.mark.asyncio
async def test_tool_refuses_change_when_role_lookup_fails(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fail_role_lookup(monkeypatch)
    hitl = create_autospec(_REAL_HITL, return_value=(True, {}))
    monkeypatch.setattr(tool_mod, "hitl_confirm", hitl)
    out = await _call(_INTERNAL, action="set", values={"long_hurdle_annual": 0.18})
    assert out["code"] == "forbidden"
    hitl.assert_not_called()
    assert store.rows == {} and store.revision == 0


def test_mandate_card_is_web_confirm_only() -> None:
    assert tool_mod.MANDATE_ACTION_TYPE in checkpoint_handler.WEB_CONFIRM_ACTION_TYPES


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", ["pat", "session"])
async def test_mandate_card_approval_needs_initiator_web_session(
    monkeypatch: pytest.MonkeyPatch, auth: str
) -> None:
    """A personal access token cannot answer the card, so the tool never resumes to write."""
    _set_auth_mode(monkeypatch, "supabase")
    intr = SimpleNamespace(
        id=INTERRUPT_ID,
        value={
            "action_requests": [
                {
                    "type": tool_mod.MANDATE_ACTION_TYPE,
                    "tool_call_id": TOOL_CALL_ID,
                    "confirm_token": "tok",
                }
            ]
        },
    )
    _setup_checkpointer(
        monkeypatch,
        SimpleNamespace(
            config={"configurable": {"checkpoint_id": "cp-newest"}},
            checkpoint={"channel_values": {}},
            pending_writes=[("task-1", "__interrupt__", [intr])],
        ),
    )
    call = settle_resume_request(
        THREAD_ID,
        _resume_body(),
        principal=Principal(user_id=OWNER_ID, auth=auth),  # type: ignore[arg-type]
        raw_request=_make_raw_request(),
        thread_meta={"user_id": OWNER_ID, "workspace_owner_id": OWNER_ID},
    )
    if auth == "pat":
        with pytest.raises(HTTPException) as exc_info:
            await call
        assert exc_info.value.status_code == 403
        assert exc_info.value.detail["code"] == "web_session_required"
    else:
        out = await call
        # The owner's web approval goes through untouched (not rewritten to scope_changed).
        answer = out.hitl_response[INTERRUPT_ID]
        assert not getattr(answer, "scope_changed", False)


@pytest.mark.asyncio
async def test_card_states_pinning_and_releasing_when_value_unchanged(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.rows[mod.UNDERWRITING_MANDATE_SETTING_KEY] = json.dumps({"long_hurdle_annual": 0.18})
    cards = _approve_with_card_token(monkeypatch)
    own_key = mod.user_mandate_setting_key(_EXTERNAL)

    await _call(_EXTERNAL, action="set", values={"long_hurdle_annual": 0.18})
    assert cards[-1]["args"]["多头年化要求回报"] == (
        "18%（数值不变）；将固定为明确设置，之后不再跟随团队值"
    )
    assert json.loads(store.rows[own_key]) == {"long_hurdle_annual": 0.18}
    pin_token = cards[-1]["confirm_token"]

    store.revision = 0  # same revision as the pin card, so only the stored change differs
    await _call(_EXTERNAL, action="reset")
    assert cards[-1]["args"]["多头年化要求回报"] == "18%（数值不变）；将恢复沿用团队值"
    assert own_key not in store.rows
    assert cards[-1]["confirm_token"] != pin_token


@pytest.mark.asyncio
async def test_role_rechecked_after_confirmation(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _approve_with_card_token(monkeypatch)
    changing = create_autospec(_REAL_CLASSIFY, side_effect=["admin", "internal"])
    monkeypatch.setattr(tool_mod, "classify_owner_tier", changing)
    out = await _call(_ADMIN, action="set", values={"long_hurdle_annual": 0.18})
    assert out["code"] == "forbidden"
    assert store.rows == {} and store.revision == 0


@pytest.mark.asyncio
async def test_refused_before_reading_store(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = create_autospec(mod.read_mandate_overrides)
    monkeypatch.setattr(tool_mod, "read_mandate_overrides", read)
    out = await _call(_INTERNAL, action="set", values={"long_hurdle_annual": 0.18})
    assert out["code"] == "forbidden"
    read.assert_not_called()


@pytest.mark.parametrize("how", ["pat", "service_token"])
def test_member_write_refuses_non_session_callers(store: _Store, how: str) -> None:
    app = FastAPI()
    app.include_router(dalton_router)

    def _caller(request: Request) -> str:
        note_caller(request, _EXTERNAL, "pat" if how == "pat" else "session")
        return _EXTERNAL

    app.dependency_overrides[get_current_user_id] = _caller
    headers = {"X-Service-Token": "svc"} if how == "service_token" else {}
    resp = TestClient(app).put(
        f"/api/v1/dalton/mandate/users/{_EXTERNAL}",
        json={"expected_revision": 0, "long_hurdle_annual": 0.2},
        headers=headers,
    )
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "session_auth_required"
    assert store.rows == {} and store.revision == 0


def test_member_write_refuses_oauth_resource_token(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.server.auth import oauth_resource

    real = oauth_resource.from_resource_issuer
    monkeypatch.setattr(
        oauth_resource,
        "from_resource_issuer",
        create_autospec(real, side_effect=lambda token: token == "oauth-resource-token"),
    )
    resp = _client(_EXTERNAL).put(
        f"/api/v1/dalton/mandate/users/{_EXTERNAL}",
        json={"expected_revision": 0, "long_hurdle_annual": 0.2},
        headers={"Authorization": "Bearer oauth-resource-token"},
    )
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "session_auth_required"
    assert store.rows == {} and store.revision == 0


@pytest.mark.asyncio
async def test_non_ascii_confirm_token_is_a_mismatch(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(
            _REAL_HITL,
            return_value=(True, {"decisions": [{"type": "approve", "confirm_token": "tökén"}]}),
        ),
    )
    out = await _call(_ADMIN, action="set", values={"long_hurdle_annual": 0.18})
    assert out["code"] == "scope_changed"
    assert store.rows == {} and store.revision == 0
