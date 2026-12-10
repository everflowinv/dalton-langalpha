"""Budget page: who may write team fields, and personal daily caps that follow the team default."""

from __future__ import annotations

from contextlib import ExitStack, asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, create_autospec, patch

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from starlette.requests import Request

import src.dalton.app.router as dalton_router
import src.dalton.budget.service as budget_service
import src.dalton.deployment_credentials.auth as deployment_auth
from src.dalton.app.router import BudgetSettingsUpdateRequest, update_budget_endpoint

AUTH = "src.dalton.deployment_credentials.auth"


def _request(headers: dict[str, str] | None = None) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "method": "PUT", "path": "/", "headers": raw, "state": {}})


def _bearer(token: str = "web-session-jwt") -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def _patches(stack: ExitStack, *, catalog_admin: bool, auth_enabled: bool = True) -> Any:
    """Supabase login mode (or no login); the cached role says admin, the live check says ``catalog_admin``."""
    stack.enter_context(
        patch.object(dalton_router, "_require_dalton_enabled", create_autospec(dalton_router._require_dalton_enabled))
    )
    stack.enter_context(patch("src.dalton.settings.is_dalton_auth_enabled", return_value=auth_enabled))
    stack.enter_context(
        patch("src.dalton.settings.is_dalton_single_user_oss_mode", return_value=not auth_enabled)
    )
    from src.dalton import access_tiers

    stack.enter_context(
        patch(
            "src.dalton.access_tiers.is_admin_user",
            new=create_autospec(access_tiers.is_admin_user, side_effect=AsyncMock(return_value=True)),
        )
    )
    stack.enter_context(patch(f"{AUTH}.get_dalton_auth_mode", return_value="supabase"))
    stack.enter_context(
        patch(
            f"{AUTH}.verify_dalton_bearer",
            new=create_autospec(
                deployment_auth.verify_dalton_bearer,
                side_effect=AsyncMock(return_value=SimpleNamespace(user_id="u-1")),
            ),
        )
    )
    stack.enter_context(
        patch(
            f"{AUTH}.is_catalog_admin_async",
            new=create_autospec(
                deployment_auth.is_catalog_admin_async,
                side_effect=AsyncMock(return_value=catalog_admin),
            ),
        )
    )
    stack.enter_context(
        patch(
            f"{AUTH}.admit_caller",
            new=create_autospec(deployment_auth.admit_caller, side_effect=AsyncMock(return_value=None)),
        )
    )
    save = create_autospec(
        budget_service.save_budget_settings,
        side_effect=AsyncMock(return_value={"ok": True}),
    )
    stack.enter_context(patch.object(dalton_router, "save_budget_settings", save))
    return save


TEAM_BODIES = [
    {"new_member_daily_cap_usd": 30.0},
    {"company_unattended_cash_daily_cap_usd": 5.0},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", TEAM_BODIES)
@pytest.mark.parametrize(
    ("headers", "token"),
    [
        ({"X-Service-Token": "svc"}, None),  # internal service identity
        ({}, "lac1_computer_cli_token"),  # computer CLI token
    ],
)
async def test_team_fields_refuse_non_web_session_callers(payload, headers, token) -> None:
    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=True)
        with pytest.raises(HTTPException) as exc:
            await update_budget_endpoint(
                BudgetSettingsUpdateRequest(**payload),
                "u-1",
                _request(headers),
                _bearer(token) if token else None,
            )
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "session_auth_required"
    save.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", TEAM_BODIES)
async def test_team_fields_refuse_non_admin_session_despite_cached_admin_role(payload) -> None:
    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=False)
        with pytest.raises(HTTPException) as exc:
            await update_budget_endpoint(
                BudgetSettingsUpdateRequest(**payload), "u-1", _request(), _bearer()
            )
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "admin_required"
    save.assert_not_called()


@pytest.mark.asyncio
async def test_team_fields_saved_from_admin_session() -> None:
    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=True)
        out = await update_budget_endpoint(
            BudgetSettingsUpdateRequest(new_member_daily_cap_usd=30.0),
            "u-1",
            _request(),
            _bearer(),
        )
    assert out == {"ok": True}
    assert save.call_args.kwargs["new_member_daily_cap_usd"] == 30.0


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", TEAM_BODIES)
@pytest.mark.parametrize(
    ("headers", "token", "caller_auth"),
    [
        ({"X-Service-Token": "svc"}, None, None),  # internal service identity
        ({}, "lac1_computer_cli_token", None),  # computer CLI token
        ({}, None, "service"),  # resolver marked the caller as a service
    ],
)
async def test_team_fields_without_login_refuse_non_owner_callers(
    payload, headers, token, caller_auth
) -> None:
    from src.server.utils.api import note_caller

    request = _request(headers)
    if caller_auth:
        note_caller(request, "u-1", caller_auth)
    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=False, auth_enabled=False)
        with pytest.raises(HTTPException) as exc:
            await update_budget_endpoint(
                BudgetSettingsUpdateRequest(**payload),
                "u-1",
                request,
                _bearer(token) if token else None,
            )
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "session_auth_required"
    save.assert_not_called()


@pytest.mark.asyncio
async def test_team_fields_without_login_saved_from_local_owner() -> None:
    from src.server.utils.api import note_caller

    request = _request()
    note_caller(request, "local-dev-user", "session")
    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=False, auth_enabled=False)
        await update_budget_endpoint(
            BudgetSettingsUpdateRequest(new_member_daily_cap_usd=30.0),
            "local-dev-user",
            request,
            None,
        )
    assert save.call_args.kwargs["new_member_daily_cap_usd"] == 30.0


@pytest.mark.asyncio
async def test_personal_fields_need_no_admin_session() -> None:
    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=False)
        await update_budget_endpoint(
            BudgetSettingsUpdateRequest(default_task_cap_usd=2.0),
            "u-1",
            _request({"X-Service-Token": "svc"}),
            None,
        )
    assert save.call_args.kwargs["default_task_cap_usd"] == 2.0


# --- personal daily cap follows the team default ------------------------------


def _fake_db(monkeypatch: pytest.MonkeyPatch, rows: dict[str, dict[str, Any]], team_cap: list[Decimal]) -> None:
    """In-memory ``dalton_budget_config`` rows and the saved team default."""

    @asynccontextmanager
    async def _conn(*args: Any, **kwargs: Any):
        yield object()

    async def _fetch(conn: Any, user_id: str) -> dict[str, Any] | None:
        return rows.get(user_id)

    async def _upsert(user_id, daily_cap_usd, default_task_cap_usd, timezone_str, unattended_cash_daily_cap_usd=budget_service._UNSET):
        # Same contract as the SQL: unsent fields keep the saved value (NULL on a new row).
        row = rows.setdefault(
            user_id,
            {"user_id": user_id, "daily_cap_usd": None, "default_task_cap_usd": None, "unattended_cash_daily_cap_usd": None},
        )
        for name, value in (
            ("daily_cap_usd", daily_cap_usd),
            ("default_task_cap_usd", default_task_cap_usd),
            ("unattended_cash_daily_cap_usd", unattended_cash_daily_cap_usd),
        ):
            if value is not budget_service._UNSET:
                row[name] = value
        return dict(row)

    async def _team(conn: Any) -> Decimal | None:
        return team_cap[0]

    monkeypatch.setattr(budget_service, "get_db_connection", _conn)
    monkeypatch.setattr(
        budget_service, "fetch_budget_config", create_autospec(budget_service.fetch_budget_config, side_effect=_fetch)
    )
    monkeypatch.setattr(
        budget_service, "upsert_budget_config", create_autospec(budget_service.upsert_budget_config, side_effect=_upsert)
    )
    monkeypatch.setattr(
        budget_service,
        "read_team_new_member_daily_cap",
        create_autospec(budget_service.read_team_new_member_daily_cap, side_effect=_team),
    )
    monkeypatch.setattr(
        budget_service,
        "list_task_caps",
        create_autospec(budget_service.list_task_caps, side_effect=AsyncMock(return_value=[])),
    )


@pytest.mark.asyncio
async def test_member_saving_only_task_cap_keeps_following_team_default(monkeypatch) -> None:
    rows: dict[str, dict[str, Any]] = {}
    team_cap = [Decimal("40")]
    _fake_db(monkeypatch, rows, team_cap)

    await budget_service.save_budget_settings("m-1", default_task_cap_usd=3.0)
    assert rows["m-1"]["daily_cap_usd"] is None
    assert rows["m-1"]["default_task_cap_usd"] == Decimal("3.0")
    await budget_service.save_budget_settings("m-1", unattended_cash_daily_cap_usd=1.0)
    assert rows["m-1"]["daily_cap_usd"] is None

    await budget_service.save_budget_settings("m-2", daily_cap_usd=25.0)
    # A later save of another field leaves the personal daily cap as set.
    await budget_service.save_budget_settings("m-2", default_task_cap_usd=2.0)
    assert rows["m-2"]["daily_cap_usd"] == Decimal("25.0")

    cfg = await budget_service.resolve_user_budget_config(object(), "m-1")
    assert cfg["daily_cap_usd"] == Decimal("40") and cfg["configured"] is True
    assert cfg["default_task_cap_usd"] == Decimal("3.0")

    # The admin changes the team default: m-1 follows, m-2 keeps the cap they set.
    team_cap[0] = Decimal("55")
    assert (await budget_service.resolve_user_budget_config(object(), "m-1"))["daily_cap_usd"] == Decimal("55")
    assert (await budget_service.resolve_user_budget_config(object(), "m-2"))["daily_cap_usd"] == Decimal("25.0")

    # No team value and no dalton.yaml default: the empty cap fails closed at $0.
    team_cap[0] = None
    monkeypatch.setattr(
        budget_service.get_dalton_settings().budget, "default_daily_cap_usd", None, raising=False
    )
    cfg = await budget_service.resolve_user_budget_config(object(), "m-1")
    assert cfg["daily_cap_usd"] == Decimal("0") and cfg["configured"] is False
