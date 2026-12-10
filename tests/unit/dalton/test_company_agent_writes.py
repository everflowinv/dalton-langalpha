"""Unit tests for company agent update, pause, and resume.

Narrow stand-ins cover the service. They do not open a database connection.
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from unittest.mock import create_autospec

import pytest
from fastapi import HTTPException

from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.services import company_agent_writes as writes
from src.dalton.services import company_automations
from src.dalton.services.company_automations import get_current_history_context
from src.server.database import automation as auto_db
from src.server.dependencies.principal import Principal
from src.server.models.automation import AutomationUpdate, DeliveryConfig
from src.server.services.automations import lifecycle
from src.server.services.automations.lifecycle import PreparedAutomationUpdate

AUTOMATION_ID = "11111111-1111-4111-8111-111111111111"
INTERNAL_ID = "user-internal-a"
ADMIN_ID = "user-admin-a"

_NOTIFY_COLUMNS = (
    "notify_enabled",
    "notify_routes",
    "notify_storage_mode",
    "delivery_config",
)


def _stored_metadata() -> dict:
    return {
        "label": "old",
        "pre_company_migration": {"user_id": "legacy-user"},
        "company_migration": {"stage": "running", "batch_id": "batch-1"},
        "company_migration_batches": [{"batch_id": "batch-1"}],
    }


def _principal(
    user_id: str,
    *,
    computer_id: str | None = None,
    auth: str = "session",
) -> Principal:
    return Principal(user_id=user_id, auth=auth, computer_id=computer_id)


def _identity(**overrides) -> dict:
    row = {
        "automation_id": AUTOMATION_ID,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "scope": "company",
        "workspace_id": None,
        "deleted_at": None,
    }
    row.update(overrides)
    return row


def _company_row(**overrides) -> dict:
    row = {
        "automation_id": AUTOMATION_ID,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "scope": "company",
        "deleted_at": None,
        "notify_storage_mode": "task_row",
        "notify_enabled": True,
        "notify_routes": ["feishu:chat:oc_internal"],
        "status": "active",
        "trigger_type": "price",
        "thread_strategy": "new",
        "llm_model": None,
        "workspace_id": None,
        "conversation_thread_id": None,
        "cron_expression": None,
        "timezone": "UTC",
        "metadata": _stored_metadata(),
    }
    row.update(overrides)
    return row


class _Harness:
    def __init__(self) -> None:
        self.committed: list[dict] = []
        self.prepare_fields = None
        self.prepare_owner = None
        self.delivery_checked = None
        self.model_pref = None
        self.context = None
        self.locked = _company_row()
        self.prepared_kwargs = {"description": "new"}


def _install(
    monkeypatch,
    harness: _Harness,
    *,
    tier: bool = True,
    identity: dict | None = None,
    current: dict | None = None,
):
    identity_mock = create_autospec(
        writes.company_data_db.get_automation_owner_identity,
        return_value=_identity() if identity is None else identity,
    )
    monkeypatch.setattr(
        writes.company_data_db,
        "get_automation_owner_identity",
        identity_mock,
    )
    tier_mock = create_autospec(
        company_automations.is_internal_or_admin,
        return_value=tier,
    )
    monkeypatch.setattr(company_automations, "is_internal_or_admin", tier_mock)
    monkeypatch.setattr(
        "src.server.services.claude_code.hosted.checks_automations",
        lambda: False,
    )

    prepare_spec = create_autospec(lifecycle.prepare_owned_automation_update)

    async def _prepare(
        automation_id,
        user_id,
        fields,
        *,
        conn=None,
        model_pref=None,
        current=None,
        delivery_checked=False,
    ):
        await prepare_spec(
            automation_id,
            user_id,
            fields,
            conn=conn,
            model_pref=model_pref,
            current=current,
            delivery_checked=delivery_checked,
        )
        harness.prepare_fields = fields
        harness.prepare_owner = user_id
        harness.delivery_checked = delivery_checked
        harness.model_pref = model_pref
        update = AutomationUpdate.model_validate(
            fields,
            context={"trigger_type": "price"},
        )
        return PreparedAutomationUpdate(
            current=_company_row(),
            update=update,
            update_kwargs=dict(harness.prepared_kwargs),
            stored_in=None,
            stored_pin=None,
            new_cron=None,
            new_tz=None,
        )

    monkeypatch.setattr(lifecycle, "prepare_owned_automation_update", _prepare)

    update_spec = create_autospec(auto_db.update_automation)

    async def _update(automation_id, user_id, *, conn=None, **kwargs):
        await update_spec(automation_id, user_id, conn=conn, **kwargs)
        ctx = get_current_history_context()
        harness.context = ctx
        effective = dict(kwargs)
        if ctx is not None and ctx.locked_row_reconciler is not None:
            await ctx.locked_row_reconciler(harness.locked, effective, conn)
        harness.committed.append(
            {
                "automation_id": automation_id,
                "user_id": user_id,
                "conn": conn,
                "kwargs": effective,
            }
        )
        return {"automation_id": automation_id, "user_id": user_id, **effective}

    monkeypatch.setattr(writes.auto_db, "update_automation", _update)

    get_mock = create_autospec(
        auto_db.get_automation,
        return_value=current if current is not None else _company_row(),
    )
    monkeypatch.setattr(writes.auto_db, "get_automation", get_mock)
    return identity_mock, prepare_spec, update_spec, get_mock


def _request(body: dict) -> tuple[AutomationUpdate, dict]:
    request = AutomationUpdate.model_validate(body)
    return request, request.model_dump(exclude_none=True)


# --- delivery capture -------------------------------------------------------


def test_raw_null_captures_actual_delivery_config():
    parsed = AutomationUpdate.model_validate(
        {
            "expected_config_version": 1,
            "description": "new",
            "delivery_config": {
                "methods": ["webhook"],
                "webhook_url": "https://evil.example/hook",
            },
            "delivery_config_raw": None,
        }
    )
    assert parsed.delivery_config_raw == {
        "methods": ["webhook"],
        "webhook_url": "https://evil.example/hook",
    }
    assert parsed.delivery_config is not None
    assert parsed.delivery_config.methods == ["webhook"]
    dumped = parsed.model_dump(exclude_none=True)
    assert "delivery_config_raw" not in dumped
    assert dumped["delivery_config"]["methods"] == ["webhook"]
    assert "webhook_url" not in dumped["delivery_config"]


def test_raw_empty_object_captures_actual_delivery_config():
    parsed = AutomationUpdate.model_validate(
        {
            "description": "new",
            "delivery_config": {"methods": ["webhook"]},
            "delivery_config_raw": {},
        }
    )
    assert parsed.delivery_config_raw == {"methods": ["webhook"]}
    assert parsed.delivery_config is not None
    assert parsed.delivery_config.methods == ["webhook"]


def test_omitted_delivery_discards_caller_supplied_raw():
    parsed = AutomationUpdate.model_validate(
        {
            "description": "keep",
            "delivery_config_raw": {"methods": ["webhook"]},
        }
    )
    assert "delivery_config_raw" not in parsed.model_fields_set
    assert "delivery_config" not in parsed.model_fields_set
    dumped = parsed.model_dump(
        exclude_unset=True,
        exclude={"trigger_type", "expected_config_version"},
    )
    assert dumped == {"description": "keep"}


def test_personal_request_keeps_parsed_delivery_and_metadata():
    forged = AutomationUpdate.model_validate(
        {
            "description": "keep",
            "delivery_config": {"methods": ["slack"]},
            "delivery_config_raw": None,
            "metadata": {
                "company_migration": {"stage": "done"},
                "label": "x",
            },
        }
    )
    dumped = forged.model_dump(
        exclude_unset=True,
        exclude={"trigger_type", "expected_config_version"},
    )
    assert "delivery_config_raw" not in dumped
    assert dumped["delivery_config"] == {"methods": ["slack"]}
    assert dumped["metadata"]["company_migration"]["stage"] == "done"
    assert dumped["metadata"]["label"] == "x"

    plain = AutomationUpdate.model_validate(
        {"description": "plain", "delivery_config": {"methods": ["slack"]}}
    )
    plain_dump = plain.model_dump(
        exclude_unset=True,
        exclude={"trigger_type", "expected_config_version"},
    )
    assert plain.delivery_config_raw == {"methods": ["slack"]}
    assert plain_dump == {
        "description": "plain",
        "delivery_config": {"methods": ["slack"]},
    }
    assert "delivery_config_raw" not in plain_dump


@pytest.mark.asyncio
async def test_update_refuses_delivery_hidden_by_raw_null_without_write(monkeypatch):
    harness = _Harness()
    _, prepare_spec, update_spec, _ = _install(monkeypatch, harness)
    request, fields = _request(
        {
            "expected_config_version": 1,
            "description": "new",
            "delivery_config": {
                "methods": ["webhook"],
                "webhook_url": "https://evil.example/hook",
            },
            "delivery_config_raw": None,
        }
    )
    with pytest.raises(HTTPException) as exc:
        await writes.update_company_agent(
            _principal(INTERNAL_ID),
            AUTOMATION_ID,
            fields,
            request=request,
            expected_config_version=1,
        )
    assert exc.value.status_code == 400
    assert "delivery_config" in exc.value.detail
    prepare_spec.assert_not_awaited()
    update_spec.assert_not_awaited()
    assert harness.committed == []


@pytest.mark.asyncio
async def test_update_refuses_delivery_hidden_by_raw_empty_object_without_write(
    monkeypatch,
):
    harness = _Harness()
    _, prepare_spec, update_spec, _ = _install(monkeypatch, harness)
    request, fields = _request(
        {
            "expected_config_version": 1,
            "description": "new",
            "delivery_config": {"methods": ["webhook"]},
            "delivery_config_raw": {},
        }
    )
    with pytest.raises(HTTPException) as exc:
        await writes.update_company_agent(
            _principal(INTERNAL_ID),
            AUTOMATION_ID,
            fields,
            request=request,
            expected_config_version=1,
        )
    assert exc.value.status_code == 400
    prepare_spec.assert_not_awaited()
    update_spec.assert_not_awaited()
    assert harness.committed == []


@pytest.mark.asyncio
async def test_update_refuses_fields_delivery_when_raw_is_null_without_write(
    monkeypatch,
):
    harness = _Harness()
    _, prepare_spec, update_spec, _ = _install(monkeypatch, harness)
    with pytest.raises(HTTPException) as exc:
        await writes.update_company_agent(
            _principal(INTERNAL_ID),
            AUTOMATION_ID,
            {
                "description": "new",
                "delivery_config": {"methods": ["webhook"]},
                "delivery_config_raw": None,
            },
            request=None,
            expected_config_version=1,
        )
    assert exc.value.status_code == 400
    prepare_spec.assert_not_awaited()
    update_spec.assert_not_awaited()
    assert harness.committed == []


@pytest.mark.asyncio
async def test_update_refuses_parsed_delivery_when_constructed_raw_is_null(
    monkeypatch,
):
    harness = _Harness()
    _, prepare_spec, update_spec, _ = _install(monkeypatch, harness)
    request = AutomationUpdate.model_construct(
        description="new",
        delivery_config=DeliveryConfig(methods=["webhook"]),
        delivery_config_raw=None,
    )
    request.__pydantic_fields_set__.update(
        {"description", "delivery_config", "delivery_config_raw"}
    )
    with pytest.raises(HTTPException) as exc:
        await writes.update_company_agent(
            _principal(INTERNAL_ID),
            AUTOMATION_ID,
            {"description": "new", "delivery_config_raw": None},
            request=request,
            expected_config_version=1,
        )
    assert exc.value.status_code == 400
    prepare_spec.assert_not_awaited()
    update_spec.assert_not_awaited()
    assert harness.committed == []


@pytest.mark.asyncio
async def test_update_discards_raw_when_delivery_omitted_and_writes_description(
    monkeypatch,
):
    harness = _Harness()
    _, prepare_spec, update_spec, _ = _install(monkeypatch, harness)
    request, fields = _request(
        {
            "expected_config_version": 1,
            "description": "new",
            "delivery_config_raw": {"methods": ["webhook"]},
        }
    )
    fields["delivery_config_raw"] = {"methods": ["webhook"]}
    result = await writes.update_company_agent(
        _principal(INTERNAL_ID),
        AUTOMATION_ID,
        fields,
        request=request,
        expected_config_version=1,
    )
    assert result is not None
    prepare_spec.assert_awaited()
    update_spec.assert_awaited()
    assert harness.prepare_fields == {"description": "new"}
    assert harness.committed[0]["kwargs"] == {"description": "new"}
    assert harness.committed[0]["user_id"] == COMPANY_SYSTEM_USER_ID


# --- migration metadata -----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata",
    [
        {"label": "x", "pre_company_migration": {"user_id": "forged"}},
        {"label": "x", "company_migration": {"stage": "done"}},
        {"label": "x", "company_migration_batches": [{"batch_id": "forged"}]},
        {"label": "x", "Company_Migration": {"stage": "done"}},
        {"notes": [{"company_migration": {"stage": "frozen"}}]},
    ],
)
async def test_metadata_rejects_protected_migration_subfields_without_write(
    monkeypatch, metadata
):
    harness = _Harness()
    _, prepare_spec, update_spec, _ = _install(monkeypatch, harness)
    request, fields = _request(
        {"expected_config_version": 2, "metadata": metadata}
    )
    with pytest.raises(HTTPException) as exc:
        await writes.update_company_agent(
            _principal(INTERNAL_ID),
            AUTOMATION_ID,
            fields,
            request=request,
            expected_config_version=2,
        )
    assert exc.value.status_code == 400
    assert "migration" in exc.value.detail
    prepare_spec.assert_not_awaited()
    update_spec.assert_not_awaited()
    assert harness.committed == []


@pytest.mark.asyncio
async def test_metadata_replace_retains_migration_and_backup_subfields(monkeypatch):
    harness = _Harness()
    incoming = {"label": "new", "note": "desk"}
    harness.prepared_kwargs = {"metadata": dict(incoming)}
    _, prepare_spec, update_spec, _ = _install(monkeypatch, harness)
    request, fields = _request(
        {"expected_config_version": 3, "metadata": incoming}
    )
    await writes.update_company_agent(
        _principal(INTERNAL_ID),
        AUTOMATION_ID,
        fields,
        request=request,
        expected_config_version=3,
    )
    prepare_spec.assert_awaited()
    update_spec.assert_awaited()
    assert harness.committed[0]["kwargs"]["metadata"] == {
        "label": "new",
        "note": "desk",
        "pre_company_migration": {"user_id": "legacy-user"},
        "company_migration": {"stage": "running", "batch_id": "batch-1"},
        "company_migration_batches": [{"batch_id": "batch-1"}],
    }
    assert harness.context is not None
    assert harness.context.actor_user_id == INTERNAL_ID
    assert harness.context.action == "update"
    assert harness.context.expected_config_version == 3


# --- actor, version, lock, notify ------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", [INTERNAL_ID, ADMIN_ID])
async def test_internal_and_admin_update_use_caller_actor_company_owner_and_version(
    monkeypatch, actor
):
    harness = _Harness()
    harness.prepared_kwargs = {"description": f"by {actor}"}
    _, prepare_spec, update_spec, _ = _install(monkeypatch, harness)
    request, fields = _request(
        {"description": f"by {actor}", "expected_config_version": 4}
    )
    await writes.update_company_agent(
        _principal(actor),
        AUTOMATION_ID,
        fields,
        request=request,
        expected_config_version=4,
    )
    assert prepare_spec.await_args.args[1] == COMPANY_SYSTEM_USER_ID
    assert prepare_spec.await_args.kwargs["model_pref"] is None
    assert prepare_spec.await_args.kwargs["delivery_checked"] is False
    assert harness.committed[0]["user_id"] == COMPANY_SYSTEM_USER_ID
    assert harness.committed[0]["kwargs"]["description"] == f"by {actor}"
    assert harness.context is not None
    assert harness.context.actor_user_id == actor
    assert harness.context.action == "update"
    assert harness.context.expected_config_version == 4
    assert harness.context.record_history is True
    update_spec.assert_awaited()


@pytest.mark.asyncio
async def test_external_caller_is_forbidden(monkeypatch):
    harness = _Harness()
    _, prepare_spec, update_spec, _ = _install(monkeypatch, harness, tier=False)
    with pytest.raises(HTTPException) as exc:
        await writes.update_company_agent(
            _principal("user-external"),
            AUTOMATION_ID,
            {"description": "new"},
            expected_config_version=1,
        )
    assert exc.value.status_code == 403
    prepare_spec.assert_not_awaited()
    update_spec.assert_not_awaited()
    assert harness.committed == []


@pytest.mark.asyncio
async def test_computer_caller_is_forbidden(monkeypatch):
    harness = _Harness()
    _, prepare_spec, update_spec, _ = _install(monkeypatch, harness)
    with pytest.raises(HTTPException) as exc:
        await writes.update_company_agent(
            _principal(INTERNAL_ID, auth="computer", computer_id="computer-1"),
            AUTOMATION_ID,
            {"description": "new"},
            expected_config_version=1,
        )
    assert exc.value.status_code == 403
    prepare_spec.assert_not_awaited()
    update_spec.assert_not_awaited()
    assert harness.committed == []


@pytest.mark.asyncio
async def test_company_system_caller_is_forbidden(monkeypatch):
    harness = _Harness()
    _, prepare_spec, update_spec, _ = _install(monkeypatch, harness)
    with pytest.raises(HTTPException) as exc:
        await writes.update_company_agent(
            _principal(COMPANY_SYSTEM_USER_ID),
            AUTOMATION_ID,
            {"description": "new"},
            expected_config_version=1,
        )
    assert exc.value.status_code == 403
    prepare_spec.assert_not_awaited()
    update_spec.assert_not_awaited()
    assert harness.committed == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_version",
    [None, 0, -1, True, False, "1", 1.5],
)
async def test_missing_and_invalid_expected_config_version_is_400_without_write(
    monkeypatch, raw_version
):
    harness = _Harness()
    _, prepare_spec, update_spec, _ = _install(monkeypatch, harness)
    with pytest.raises(HTTPException) as exc:
        await writes.update_company_agent(
            _principal(INTERNAL_ID),
            AUTOMATION_ID,
            {"description": "new"},
            expected_config_version=raw_version,
        )
    assert exc.value.status_code == 400
    assert "expected_config_version" in exc.value.detail
    prepare_spec.assert_not_awaited()
    update_spec.assert_not_awaited()
    assert harness.committed == []


def test_locked_identity_deletion_freeze_and_notify_storage():
    with pytest.raises(HTTPException) as identity_user:
        writes.assert_locked_company_agent(_company_row(user_id=INTERNAL_ID))
    assert identity_user.value.status_code == 409

    with pytest.raises(HTTPException) as identity_scope:
        writes.assert_locked_company_agent(_company_row(scope="personal"))
    assert identity_scope.value.status_code == 409

    with pytest.raises(HTTPException) as deleted:
        writes.assert_locked_company_agent(
            _company_row(deleted_at=datetime.now(UTC))
        )
    assert deleted.value.status_code == 404

    with pytest.raises(HTTPException) as notify_mode:
        writes.assert_locked_company_agent(
            _company_row(notify_storage_mode="legacy")
        )
    assert notify_mode.value.status_code == 409

    for stage in ("frozen", "rollback_frozen", "switching"):
        with pytest.raises(HTTPException) as frozen:
            writes.assert_locked_company_agent(
                _company_row(metadata={"company_migration": {"stage": stage}})
            )
        assert frozen.value.status_code == 409

    for stage in ("running", "done", "rolled_back"):
        writes.assert_locked_company_agent(
            _company_row(metadata={"company_migration": {"stage": stage}})
        )
    writes.assert_locked_company_agent(_company_row(metadata={}))
    writes.assert_locked_company_agent(_company_row(metadata=None))


@pytest.mark.asyncio
async def test_update_freeze_raises_409_before_commit(monkeypatch):
    harness = _Harness()
    harness.locked = _company_row(
        metadata={"company_migration": {"stage": "frozen"}}
    )
    _, prepare_spec, update_spec, _ = _install(monkeypatch, harness)
    request, fields = _request(
        {"description": "new", "expected_config_version": 1}
    )
    with pytest.raises(HTTPException) as exc:
        await writes.update_company_agent(
            _principal(INTERNAL_ID),
            AUTOMATION_ID,
            fields,
            request=request,
            expected_config_version=1,
        )
    assert exc.value.status_code == 409
    prepare_spec.assert_awaited()
    update_spec.assert_awaited()
    assert harness.committed == []


@pytest.mark.asyncio
async def test_update_does_not_write_notification_columns(monkeypatch):
    harness = _Harness()
    harness.prepared_kwargs = {
        "description": "new",
        "notify_enabled": False,
        "notify_routes": ["webhook"],
        "notify_storage_mode": "legacy",
        "delivery_config": {"methods": []},
        "scope": "personal",
        "audit_history": [],
        "config_version": 9,
    }
    _install(monkeypatch, harness)
    request, fields = _request(
        {
            "description": "new",
            "expected_config_version": 2,
            "delivery_config": {},
        }
    )
    fields["user_id"] = INTERNAL_ID
    fields["notify_enabled"] = False
    fields["notify_routes"] = ["webhook"]
    fields["notify_storage_mode"] = "legacy"
    await writes.update_company_agent(
        _principal(INTERNAL_ID),
        AUTOMATION_ID,
        fields,
        request=request,
        expected_config_version=2,
    )
    assert harness.prepare_fields is not None
    for column in _NOTIFY_COLUMNS:
        assert column not in harness.prepare_fields
    assert "delivery_config_raw" not in harness.prepare_fields
    assert "user_id" not in harness.prepare_fields
    written = harness.committed[0]["kwargs"]
    for column in (
        *_NOTIFY_COLUMNS,
        "scope",
        "user_id",
        "audit_history",
        "config_version",
    ):
        assert column not in written
    assert written["description"] == "new"
    assert harness.committed[0]["user_id"] == COMPANY_SYSTEM_USER_ID


@pytest.mark.asyncio
async def test_pause_and_resume_record_caller_actor_and_company_owner(monkeypatch):
    with monkeypatch.context() as pause_patch:
        pause_harness = _Harness()
        pause_harness.locked = _company_row(status="active", trigger_type="cron", cron_expression="0 9 * * 1-5")
        _, pause_prepare, _, pause_get = _install(
            pause_patch,
            pause_harness,
            current=pause_harness.locked,
        )
        paused = await writes.pause_company_agent(
            _principal(INTERNAL_ID),
            AUTOMATION_ID,
            expected_config_version=5,
        )
        assert paused is not None
        pause_prepare.assert_not_awaited()
        assert pause_get.await_args.args[1] == COMPANY_SYSTEM_USER_ID
        assert pause_harness.committed[0]["user_id"] == COMPANY_SYSTEM_USER_ID
        assert pause_harness.committed[0]["kwargs"]["status"] == "paused"
        assert pause_harness.committed[0]["kwargs"]["next_run_at"] is None
        for column in _NOTIFY_COLUMNS:
            assert column not in pause_harness.committed[0]["kwargs"]
        assert pause_harness.context is not None
        assert pause_harness.context.actor_user_id == INTERNAL_ID
        assert pause_harness.context.action == "pause"
        assert pause_harness.context.expected_config_version == 5

    resume_harness = _Harness()
    paused_row = _company_row(status="paused", trigger_type="cron", cron_expression="0 9 * * 1-5")
    resume_harness.locked = paused_row
    _, resume_prepare, _, resume_get = _install(
        monkeypatch,
        resume_harness,
        current=paused_row,
    )
    resumed = await writes.resume_company_agent(
        _principal(ADMIN_ID),
        AUTOMATION_ID,
        expected_config_version=6,
    )
    assert resumed is not None
    resume_prepare.assert_not_awaited()
    assert resume_get.await_args.args[1] == COMPANY_SYSTEM_USER_ID
    assert resume_harness.committed[0]["user_id"] == COMPANY_SYSTEM_USER_ID
    assert resume_harness.committed[0]["kwargs"]["status"] == "active"
    assert resume_harness.committed[0]["kwargs"]["failure_count"] == 0
    assert resume_harness.committed[0]["kwargs"]["disable_reason"] is None
    for column in _NOTIFY_COLUMNS:
        assert column not in resume_harness.committed[0]["kwargs"]
    assert resume_harness.context is not None
    assert resume_harness.context.actor_user_id == ADMIN_ID
    assert resume_harness.context.action == "resume"
    assert resume_harness.context.expected_config_version == 6


def test_lifecycle_signatures_accept_company_write_calls():
    inspect.signature(lifecycle.prepare_owned_automation_update).bind(
        AUTOMATION_ID,
        COMPANY_SYSTEM_USER_ID,
        {"description": "new"},
        conn=None,
        model_pref=None,
        delivery_checked=False,
    )
    update = AutomationUpdate.model_validate(
        {"description": "new"},
        context={"trigger_type": "cron"},
    )
    inspect.signature(lifecycle.recheck_locked_automation_update).bind(
        user_id=COMPANY_SYSTEM_USER_ID,
        update=update,
        current={"trigger_type": "cron"},
        stored_in=None,
        stored_pin=None,
        new_cron=None,
        new_tz=None,
        pref_for_lock=None,
        locked_row={"trigger_type": "cron", "status": "active"},
        effective_kwargs={"description": "new"},
        locked_conn=None,
    )
    active = {"status": "active", "trigger_type": "cron"}
    inspect.signature(lifecycle.pause_update_fields).bind(active)
    pause_fields = lifecycle.pause_update_fields(active)
    inspect.signature(lifecycle.apply_locked_pause_schedule).bind(
        active, dict(pause_fields)
    )
    paused = {"status": "paused", "trigger_type": "cron"}
    inspect.signature(lifecycle.resume_update_fields).bind(paused)
    resume_fields = lifecycle.resume_update_fields(paused)
    inspect.signature(lifecycle.apply_locked_resume_schedule).bind(
        paused, dict(resume_fields)
    )
    inspect.signature(auto_db.update_automation).bind(
        AUTOMATION_ID,
        COMPANY_SYSTEM_USER_ID,
        conn=None,
        description="new",
    )
    inspect.signature(auto_db.get_automation).bind(
        AUTOMATION_ID,
        COMPANY_SYSTEM_USER_ID,
        conn=None,
    )
    assert pause_fields["status"] == "paused"
    assert resume_fields["status"] == "active"


# =============================================================================
# Lane 249 Step 1: Admin-only CoS service layer & insert_company_agent_automation_in_tx
# =============================================================================


class _FakeDiag:
    def __init__(self, constraint_name: str | None) -> None:
        self.constraint_name = constraint_name


def _unique_violation(constraint_name: str | None = None):
    from psycopg.errors import UniqueViolation

    exc = UniqueViolation(f"duplicate key value violates unique constraint {constraint_name!r}")
    # psycopg.errors.UniqueViolation exposes .diag via base attribute or subclass;
    # attach a narrow diagnostic double on a subclass when needed.
    class _DiagUniqueViolation(UniqueViolation):
        diag = _FakeDiag(constraint_name)

    return _DiagUniqueViolation(str(exc))


class _TxContext:
    def __init__(self, conn: "_FakeConn") -> None:
        self._conn = conn

    async def __aenter__(self):
        self._conn.tx_depth += 1
        self._conn.tx_events.append(("enter", self._conn.tx_depth))
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self._conn.tx_events.append(("rollback", self._conn.tx_depth))
        else:
            self._conn.tx_events.append(("commit", self._conn.tx_depth))
        self._conn.tx_depth -= 1
        return False


class _FakeCursor:
    def __init__(self, conn: "_FakeConn") -> None:
        self._conn = conn
        self._result_one = None
        self._result_all: list = []
        self.rowcount = 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, sql: str, params=None):
        norm = " ".join(sql.split())
        self._conn.executed.append((norm, params))
        if self._conn.handler is not None:
            out = self._conn.handler(norm, params, self._conn)
            if inspect.isawaitable(out):
                out = await out
            if isinstance(out, dict):
                self._result_one = out.get("fetchone")
                self._result_all = list(out.get("fetchall") or [])
                if "rowcount" in out:
                    self.rowcount = out["rowcount"]
            else:
                self._result_one = out
                self._result_all = out if isinstance(out, list) else []

    async def fetchone(self):
        return self._result_one

    async def fetchall(self):
        return list(self._result_all)


class _FakeConn:
    """In-memory connection double recording SQL, locks, and savepoints."""

    def __init__(self, handler=None) -> None:
        self.handler = handler
        self.executed: list[tuple[str, object]] = []
        self.tx_events: list[tuple[str, int]] = []
        self.tx_depth = 0
        self.info = object()

    def transaction(self):
        return _TxContext(self)

    def cursor(self, row_factory=None):
        return _FakeCursor(self)

    async def execute(self, sql: str, params=None):
        async with self.cursor() as cur:
            await cur.execute(sql, params)


_REAL_TEAMS_DOOR_OPEN = writes.membership_service.teams_door_open
_REAL_ENSURE_COMPANY_IDENTITY = writes.ensure_company_system_identity
from src.dalton.auth import roles as _dalton_roles_mod

_REAL_GET_USER_ROLE = _dalton_roles_mod.get_user_role


def _bind_fake_pool(monkeypatch, conn: _FakeConn, *, single_conn: bool = True):
    """Patch ``writes.get_db_connection`` to yield ``conn`` as a 1-connection pool."""
    from contextlib import asynccontextmanager

    state = {"checked_out": False, "borrows": 0}

    @asynccontextmanager
    async def _get_conn(existing=None):
        if existing is not None:
            yield existing
            return
        if single_conn and state["checked_out"]:
            raise AssertionError("Must not borrow a second pool connection while holding outer tx")
        state["checked_out"] = True
        state["borrows"] += 1
        try:
            yield conn
        finally:
            state["checked_out"] = False

    monkeypatch.setattr(writes, "get_db_connection", _get_conn)
    return state


def _install_admin_env(
    monkeypatch,
    *,
    auth_mode: str = "local",
    teams_open: bool = False,
    channel_gateway: bool = True,
):
    from src.dalton import capabilities as cap_mod
    from src.dalton import settings as dalton_settings_mod

    monkeypatch.setattr(
        writes,
        "get_dalton_auth_mode",
        create_autospec(dalton_settings_mod.get_dalton_auth_mode, return_value=auth_mode),
    )
    monkeypatch.setattr(
        writes.membership_service,
        "teams_door_open",
        create_autospec(_REAL_TEAMS_DOOR_OPEN, return_value=teams_open),
    )
    monkeypatch.setattr(
        writes,
        "has_capability",
        create_autospec(
            cap_mod.has_capability,
            side_effect=lambda cap_id, **kw: (
                channel_gateway if cap_id == cap_mod.CapabilityId.CHANNEL_GATEWAY else True
            ),
        ),
    )
    ensure_mock = create_autospec(
        _REAL_ENSURE_COMPANY_IDENTITY, return_value={"user_id": COMPANY_SYSTEM_USER_ID}
    )
    monkeypatch.setattr(writes, "ensure_company_system_identity", ensure_mock)
    monkeypatch.setattr(
        _dalton_roles_mod,
        "get_user_role",
        create_autospec(
            _REAL_GET_USER_ROLE,
            side_effect=lambda uid, *, conn=None: (
                "admin" if uid == ADMIN_ID else ("internal" if uid == INTERNAL_ID else "external")
            ),
        ),
    )
    _bind_fake_pool(monkeypatch, _FakeConn())
    return ensure_mock


def _install_workspace_manager(monkeypatch, *, computer_id: str = "22222222-2222-4222-8222-222222222222"):
    wm = create_autospec(writes.WorkspaceManager, instance=True)
    wm.ensure_primary_computer.return_value = {"computer_id": computer_id}
    wm.resolve_binding.return_value = None
    monkeypatch.setattr(
        writes.WorkspaceManager,
        "get_instance",
        create_autospec(writes.WorkspaceManager.get_instance, return_value=wm),
    )
    return wm


@pytest.mark.asyncio
async def test_insert_company_agent_defaults_v1_history_and_file_name_savepoint_retry(
    monkeypatch,
):
    from src.dalton.database import company_automations as company_auto_db

    ws_id = "33333333-3333-4333-8333-333333333333"
    auto_id = "44444444-4444-4444-8444-444444444444"
    insert_attempts = {"count": 0}
    captured_params: list[tuple] = []

    free_name_mock = create_autospec(
        auto_db._free_file_name,
        side_effect=["daily-brief.json", "daily-brief-2.json"],
    )
    monkeypatch.setattr(auto_db, "_free_file_name", free_name_mock)

    def _handler(sql: str, params, conn: _FakeConn):
        if sql.startswith("SELECT") and "FROM automations WHERE automation_id = %s::uuid" in sql:
            return {"fetchone": None}
        if sql.startswith("INSERT INTO automations"):
            insert_attempts["count"] += 1
            captured_params.append(params)
            if insert_attempts["count"] == 1:
                raise _unique_violation("idx_automations_user_file_name")
            return {
                "fetchone": {
                    "automation_id": auto_id,
                    "user_id": COMPANY_SYSTEM_USER_ID,
                    "scope": "company",
                    "name": "Daily Brief",
                    "file_name": params[3],
                    "workspace_id": ws_id,
                    "notify_storage_mode": "task_row",
                    "notify_enabled": True,
                    "notify_routes": [],
                    "delivery_config": {},
                    "status": "active",
                    "thread_strategy": "new",
                    "max_failures": 3,
                    "failure_count": 0,
                    "timezone": "Asia/Shanghai",
                    "created_by": ADMIN_ID,
                    "updated_by": ADMIN_ID,
                    "config_version": 1,
                    "active_version": 1,
                }
            }
        return {"fetchone": None}

    conn = _FakeConn(_handler)
    row = await company_auto_db.insert_company_agent_automation_in_tx(
        conn,
        automation_id=auto_id,
        actor_user_id=ADMIN_ID,
        name="Daily Brief",
        trigger_type="cron",
        cron_expression="0 9 * * *",
        instruction="Summarize overnight markets.",
        workspace_id=ws_id,
    )
    assert row["automation_id"] == auto_id
    assert row["user_id"] == COMPANY_SYSTEM_USER_ID
    assert row["scope"] == "company"
    assert row["notify_storage_mode"] == "task_row"
    assert row["file_name"] == "daily-brief-2.json"
    assert insert_attempts["count"] == 2
    assert ("rollback", 1) in conn.tx_events
    assert ("commit", 1) in conn.tx_events
    assert free_name_mock.await_count == 2
    # Verify v1 audit_history payload passed into INSERT
    audit_json_param = captured_params[-1][-1]
    history = audit_json_param.obj
    assert len(history) == 1
    assert history[0]["version"] == 1
    assert history[0]["action"] == "create"
    assert history[0]["actor_user_id"] == ADMIN_ID
    assert history[0]["snapshot"]["notify_enabled"] is True
    assert history[0]["snapshot"]["notify_routes"] == []
    # Omitted timezone: the INSERT binds the deployment timezone (NOT NULL column).
    from src.dalton.settings import get_deployment_timezone

    assert captured_params[-1][7] == get_deployment_timezone()
    assert history[0]["snapshot"]["timezone"] == get_deployment_timezone()


@pytest.mark.asyncio
async def test_insert_company_agent_stable_uuid_idempotent_replay():
    from src.dalton.database import company_automations as company_auto_db

    ws_id = "33333333-3333-4333-8333-333333333333"
    auto_id = "55555555-5555-4555-8555-555555555555"
    existing_row = {
        "automation_id": auto_id,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "scope": "company",
        "created_by": ADMIN_ID,
        "name": "Existing Task",
        "workspace_id": ws_id,
        "config_version": 1,
    }

    def _handler(sql: str, params, conn: _FakeConn):
        if "FROM automations WHERE automation_id = %s::uuid" in sql:
            return {"fetchone": existing_row}
        raise AssertionError(f"Unexpected SQL on idempotent replay: {sql}")

    conn = _FakeConn(_handler)
    replayed = await company_auto_db.insert_company_agent_automation_in_tx(
        conn,
        automation_id=auto_id,
        actor_user_id=ADMIN_ID,
        name="Existing Task",
        trigger_type="cron",
        cron_expression="0 9 * * *",
        instruction="Run brief.",
        workspace_id=ws_id,
    )
    assert replayed == existing_row


def test_workspace_name_derivation_respects_80_char_cap_and_reserved_names():
    long_name = "研究日报" * 50  # 200 chars
    base = writes.derive_company_workspace_base_name(long_name)
    assert len(base) <= 72
    suffixed = writes.with_workspace_name_suffix(long_name, 123)
    assert len(suffixed) <= 80
    assert suffixed.endswith("-123")

    reserved = writes.derive_company_workspace_base_name("Home")
    assert reserved.casefold() != "home"
    assert len(reserved) <= 72

    blank = writes.derive_company_workspace_base_name("///...")
    assert blank == "Company Task"


@pytest.mark.asyncio
async def test_create_company_agent_defaults_lock_order_and_rollback_no_orphan(monkeypatch):
    _install_admin_env(monkeypatch, auth_mode="local", teams_open=False)
    wm = _install_workspace_manager(monkeypatch)
    events: list[str] = []

    from src.dalton.database import team_model_catalog as catalog_db

    async def _fake_catalog_lock(conn):
        events.append("catalog_shared_lock")

    monkeypatch.setattr(
        catalog_db,
        "acquire_catalog_shared_lock",
        create_autospec(catalog_db.acquire_catalog_shared_lock, side_effect=_fake_catalog_lock),
    )

    async def _fake_lock_user_automations(user_id, *, conn):
        assert user_id == COMPANY_SYSTEM_USER_ID
        events.append("lock_user_automations")

    monkeypatch.setattr(
        writes.auto_db,
        "lock_user_automations",
        create_autospec(writes.auto_db.lock_user_automations, side_effect=_fake_lock_user_automations),
    )

    async def _fake_lock_user_writes(cur, user_id):
        assert user_id == COMPANY_SYSTEM_USER_ID
        events.append("lock_user_writes")

    monkeypatch.setattr(
        writes,
        "lock_user_writes",
        create_autospec(writes.lock_user_writes, side_effect=_fake_lock_user_writes),
    )

    monkeypatch.setattr(
        writes,
        "_validate_company_model_under_lock",
        create_autospec(
            writes._validate_company_model_under_lock,
            return_value=("system", {"provider": "openai", "reasoning": {"efforts": ["low", "high"]}}),
        ),
    )

    ws_id = "66666666-6666-4666-8666-666666666666"
    auto_id = "77777777-7777-4777-8777-777777777777"

    async def _fake_insert_in_tx(conn, **kwargs):
        events.append("insert_automation")
        return {
            "automation_id": kwargs["automation_id"],
            "user_id": COMPANY_SYSTEM_USER_ID,
            "scope": "company",
            "workspace_id": kwargs["workspace_id"],
            "name": kwargs["name"],
            "timezone": kwargs["timezone"],
            "notify_enabled": kwargs["notify_enabled"],
            "notify_routes": kwargs["notify_routes"],
            "notify_storage_mode": "task_row",
            "llm_model": kwargs["llm_model"],
            "reasoning_effort": kwargs["reasoning_effort"],
            "created_by": kwargs["actor_user_id"],
            "config_version": 1,
        }

    insert_mock = create_autospec(
        writes.company_auto_db.insert_company_agent_automation_in_tx,
        side_effect=_fake_insert_in_tx,
    )
    monkeypatch.setattr(
        writes.company_auto_db,
        "insert_company_agent_automation_in_tx",
        insert_mock,
    )

    async def _fake_create_ws(
        user_id,
        name,
        computer_id,
        *,
        workspace_id=None,
        on_workspace_inserted=None,
        conn=None,
        **kw,
    ):
        events.append("create_workspace_on_computer")
        ws_row = {"workspace_id": ws_id, "user_id": user_id, "name": name, "computer_id": computer_id}
        if on_workspace_inserted is not None:
            await on_workspace_inserted(conn, ws_row)
        return ws_row

    monkeypatch.setattr(
        writes,
        "create_workspace_on_computer",
        create_autospec(writes.create_workspace_on_computer, side_effect=_fake_create_ws),
    )

    def _handler(sql: str, params, conn: _FakeConn):
        if "FROM dalton_user_roles" in sql and "FOR SHARE" in sql:
            events.append("dalton_user_roles_for_share")
            return {"fetchone": {"tier": "admin"}}
        if "pg_advisory_xact_lock_shared" in sql:
            events.append("folder_allocation")
            return {"fetchone": None}
        if "SELECT name_key FROM workspaces" in sql:
            return {"fetchall": []}
        if "FROM automations WHERE automation_id" in sql:
            return {"fetchone": None}
        return {"fetchone": None}

    conn = _FakeConn(_handler)
    _bind_fake_pool(monkeypatch, conn)

    async def _track_resolve(wid, *, workspace=None):
        assert conn.tx_depth == 0
        assert ("commit", 1) in conn.tx_events
        events.append("resolve_binding_after_commit")

    wm.resolve_binding.side_effect = _track_resolve

    created = await writes.create_company_agent_for_admin(
        ADMIN_ID,
        name="Morning Macro Brief",
        instruction="Write daily macro brief.",
        cron_expression="0 8 * * 1-5",
        llm_model="gpt-5",
        reasoning_effort="high",
        planned_automation_id=auto_id,
    )
    assert created["automation_id"] == auto_id
    assert created["workspace_id"] == ws_id
    assert created["notify_enabled"] is True
    assert created["notify_routes"] == []
    assert created["timezone"] == "Asia/Shanghai"
    assert created["llm_model"] == "gpt-5"
    assert created["reasoning_effort"] == "high"
    # Verify exact AutomationFile-aligned lock order and post-commit resolve_binding
    assert events == [
        "catalog_shared_lock",
        "dalton_user_roles_for_share",
        "lock_user_automations",
        "folder_allocation",
        "lock_user_writes",
        "create_workspace_on_computer",
        "insert_automation",
        "resolve_binding_after_commit",
    ]
    wm.resolve_binding.assert_awaited_once_with(ws_id, workspace={"workspace_id": ws_id, "user_id": COMPANY_SYSTEM_USER_ID, "name": "Morning Macro Brief", "computer_id": "22222222-2222-4222-8222-222222222222"})

    # Now verify rollback leaves zero orphan workspace & does not call resolve_binding
    wm.resolve_binding.reset_mock()
    insert_mock.side_effect = RuntimeError("insert failed mid-tx")
    conn_fail = _FakeConn(_handler)
    _bind_fake_pool(monkeypatch, conn_fail)
    with pytest.raises(RuntimeError, match="insert failed mid-tx"):
        await writes.create_company_agent_for_admin(
            ADMIN_ID,
            name="Broken Task",
            instruction="Will roll back.",
            cron_expression="0 8 * * *",
        )
    assert ("rollback", 1) in conn_fail.tx_events
    wm.resolve_binding.assert_not_awaited()


@pytest.mark.asyncio
async def test_two_same_name_pending_cards_approved_sequentially_retry_on_same_conn(
    monkeypatch,
):
    """Two pending cards carrying the same planned_workspace_name approved in order
    use the same db_conn without borrowing a second pool connection."""
    _install_admin_env(monkeypatch, auth_mode="local", teams_open=False)
    _install_workspace_manager(monkeypatch)

    live_workspaces: set[str] = set()
    assigned_names: list[str] = []

    monkeypatch.setattr(
        writes.auto_db,
        "lock_user_automations",
        create_autospec(writes.auto_db.lock_user_automations, return_value=None),
    )

    ws_counter = {"n": 0}

    async def _fake_create_ws(
        user_id,
        name,
        computer_id,
        *,
        workspace_id=None,
        on_workspace_inserted=None,
        conn=None,
        **kw,
    ):
        key = writes.workspace_name_key(name)
        if key in live_workspaces:
            raise writes.WorkspaceNameTaken(name, "existing-ws")
        live_workspaces.add(key)
        assigned_names.append(name)
        ws_counter["n"] += 1
        ws_row = {
            "workspace_id": f"88888888-8888-4888-8888-88888888880{ws_counter['n']}",
            "user_id": user_id,
            "name": name,
            "computer_id": computer_id,
        }
        if on_workspace_inserted is not None:
            await on_workspace_inserted(conn, ws_row)
        return ws_row

    monkeypatch.setattr(
        writes,
        "create_workspace_on_computer",
        create_autospec(writes.create_workspace_on_computer, side_effect=_fake_create_ws),
    )

    async def _fake_insert(conn, **kwargs):
        return {
            "automation_id": kwargs["automation_id"],
            "workspace_id": kwargs["workspace_id"],
            "name": kwargs["name"],
            "user_id": COMPANY_SYSTEM_USER_ID,
            "scope": "company",
        }

    monkeypatch.setattr(
        writes.company_auto_db,
        "insert_company_agent_automation_in_tx",
        create_autospec(
            writes.company_auto_db.insert_company_agent_automation_in_tx,
            side_effect=_fake_insert,
        ),
    )

    def _make_conn(hide_initial_taken: bool = False):
        queries = {"ws_reads": 0}

        def _handler(sql: str, params, conn: _FakeConn):
            if "FROM dalton_user_roles" in sql and "FOR SHARE" in sql:
                return {"fetchone": {"tier": "admin"}}
            if "SELECT name_key FROM workspaces" in sql:
                queries["ws_reads"] += 1
                if hide_initial_taken and queries["ws_reads"] == 1:
                    # Simulate a race where the initial read saw empty, forcing
                    # savepoint rollback + same-conn re-query + suffix retry.
                    return {"fetchall": []}
                return {"fetchall": [{"name_key": k} for k in sorted(live_workspaces)]}
            if "FROM automations WHERE automation_id" in sql:
                return {"fetchone": None}
            return {"fetchone": None}

        return _FakeConn(_handler)

    # Card 1 approved
    conn1 = _make_conn()
    _bind_fake_pool(monkeypatch, conn1, single_conn=True)
    r1 = await writes.create_company_agent_for_admin(
        ADMIN_ID,
        name="Daily Brief",
        instruction="Run brief 1.",
        cron_expression="0 9 * * *",
        planned_automation_id="10000000-0000-4000-8000-000000000001",
        planned_workspace_name="Daily Brief",
    )
    assert r1["automation_id"] == "10000000-0000-4000-8000-000000000001"

    # Card 2 approved sequentially (sees live holder on same db_conn -> Daily Brief-2)
    conn2 = _make_conn()
    _bind_fake_pool(monkeypatch, conn2, single_conn=True)
    r2 = await writes.create_company_agent_for_admin(
        ADMIN_ID,
        name="Daily Brief",
        instruction="Run brief 2.",
        cron_expression="0 10 * * *",
        planned_automation_id="10000000-0000-4000-8000-000000000002",
        planned_workspace_name="Daily Brief",
    )
    assert r2["automation_id"] == "10000000-0000-4000-8000-000000000002"

    # Card 3 simulates UniqueViolation/WorkspaceNameTaken after initial read ->
    # rolls back savepoint, re-queries on SAME conn3, skips -2, picks Daily Brief-3!
    conn3 = _make_conn(hide_initial_taken=True)
    _bind_fake_pool(monkeypatch, conn3, single_conn=True)
    r3 = await writes.create_company_agent_for_admin(
        ADMIN_ID,
        name="Daily Brief",
        instruction="Run brief 3.",
        cron_expression="0 11 * * *",
        planned_automation_id="10000000-0000-4000-8000-000000000003",
        planned_workspace_name="Daily Brief",
    )
    assert r3["automation_id"] == "10000000-0000-4000-8000-000000000003"
    assert assigned_names == ["Daily Brief", "Daily Brief-2", "Daily Brief-3"]
    assert any(ev[0] == "rollback" for ev in conn3.tx_events)


@pytest.mark.asyncio
async def test_create_company_agent_idempotent_replay_skips_workspace_and_computer(
    monkeypatch,
):
    _install_admin_env(monkeypatch, auth_mode="local", teams_open=False)
    wm = _install_workspace_manager(monkeypatch)
    auto_id = "99999999-9999-4999-8999-999999999999"
    existing = {
        "automation_id": auto_id,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "scope": "company",
        "created_by": ADMIN_ID,
        "name": "Replayed Task",
        "config_version": 1,
    }

    create_ws_mock = create_autospec(writes.create_workspace_on_computer)
    monkeypatch.setattr(writes, "create_workspace_on_computer", create_ws_mock)

    def _handler(sql: str, params, conn: _FakeConn):
        if "FROM automations WHERE automation_id" in sql:
            return {"fetchone": existing}
        if "FROM dalton_user_roles" in sql and "FOR SHARE" in sql:
            return {"fetchone": {"tier": "admin"}}
        return {"fetchone": None}

    conn = _FakeConn(_handler)
    _bind_fake_pool(monkeypatch, conn)
    # Even with an already-passed once time, idempotent replay returns existing row cleanly.
    res = await writes.create_company_agent_for_admin(
        ADMIN_ID,
        name="Replayed Task",
        instruction="Run once.",
        trigger_type="once",
        next_run_at="2020-01-01T09:00:00",
        planned_automation_id=auto_id,
    )
    assert res == existing
    wm.ensure_primary_computer.assert_not_awaited()
    create_ws_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_oss_auth_mode_refuses_all_admin_write_functions(monkeypatch):
    _install_admin_env(monkeypatch, auth_mode="oss", teams_open=False)

    for coro in (
        writes.create_company_agent_for_admin(
            ADMIN_ID,
            name="T",
            instruction="Do work",
            cron_expression="0 9 * * *",
        ),
        writes.update_company_agent_for_admin(
            ADMIN_ID,
            AUTOMATION_ID,
            expected_config_version=1,
            name="T2",
        ),
        writes.pause_company_agent_for_admin(
            ADMIN_ID,
            AUTOMATION_ID,
            expected_config_version=1,
        ),
        writes.resume_company_agent_for_admin(
            ADMIN_ID,
            AUTOMATION_ID,
            expected_config_version=1,
        ),
        writes.delete_company_agent_for_admin(
            ADMIN_ID,
            AUTOMATION_ID,
            expected_config_version=1,
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await coro
        assert exc.value.status_code == 403
        assert exc.value.detail["code"] == "oss_auth_mode_unsupported"


@pytest.mark.asyncio
async def test_for_share_admin_revocation_blocks_all_write_operations(monkeypatch):
    _install_admin_env(monkeypatch, auth_mode="supabase", teams_open=False)
    _install_workspace_manager(monkeypatch)
    monkeypatch.setattr(
        writes.auto_db,
        "lock_user_automations",
        create_autospec(writes.auto_db.lock_user_automations, return_value=None),
    )

    def _revoked_handler(sql: str, params, conn: _FakeConn):
        if "FROM dalton_user_roles" in sql and "FOR SHARE" in sql:
            return {"fetchone": {"tier": "internal"}}
        return {"fetchone": None}

    for call in (
        lambda: writes.create_company_agent_for_admin(
            ADMIN_ID,
            name="T",
            instruction="Do work",
            cron_expression="0 9 * * *",
        ),
        lambda: writes.update_company_agent_for_admin(
            ADMIN_ID,
            AUTOMATION_ID,
            expected_config_version=1,
            name="T2",
        ),
        lambda: writes.pause_company_agent_for_admin(
            ADMIN_ID,
            AUTOMATION_ID,
            expected_config_version=1,
        ),
        lambda: writes.resume_company_agent_for_admin(
            ADMIN_ID,
            AUTOMATION_ID,
            expected_config_version=1,
        ),
        lambda: writes.delete_company_agent_for_admin(
            ADMIN_ID,
            AUTOMATION_ID,
            expected_config_version=1,
        ),
    ):
        conn = _FakeConn(_revoked_handler)
        _bind_fake_pool(monkeypatch, conn)
        with pytest.raises(HTTPException) as exc:
            await call()
        assert exc.value.status_code == 403
        assert exc.value.detail["code"] == "forbidden_admin_revoked"
        assert any("FROM dalton_user_roles" in sql and "FOR SHARE" in sql for sql, _ in conn.executed)
        assert ("rollback", 1) in conn.tx_events


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["auth_outage", "pause_window"])
async def test_read_standing_recheck_answered_only_rejects_write_despite_valid_last_known(
    monkeypatch,
    failure_mode: str,
):
    """With a valid last_known record cached in Redis, both auth outage and failure pause
    must fail closed via read_standing(recheck=True, answered_only=True)."""
    from src.server.services import membership, platform_client
    from src.server.services.account_contract import ACCOUNT_CONTRACT
    from src.utils.cache import redis_cache

    _install_admin_env(monkeypatch, auth_mode="supabase", teams_open=True)
    monkeypatch.setattr(
        platform_client,
        "platform_gating_active",
        create_autospec(platform_client.platform_gating_active, return_value=True),
    )

    valid_last_known = {
        "access_tier": 2,
        "plan_display_name": "Team",
        "org": {"id": "org-1", "name": "Acme", "suspended": False},
        "features": {"teams": True},
        "groups": [],
        "policy": {},
        "connectors": {},
    }
    store: dict[str, object] = {
        membership._membership_last_known_key(ADMIN_ID, ACCOUNT_CONTRACT): valid_last_known,
    }
    if failure_mode == "pause_window":
        store[membership._membership_pause_key(ADMIN_ID)] = True

    class _FakeRedis:
        async def mget(self, keys, strict: bool = False):
            return [store.get(k) for k in keys]

        async def set(self, key, val, ttl=None):
            store[key] = val

        async def set_many_fenced(self, writes_list, *, counter, delete=()):
            for k, v, _ttl in writes_list:
                store[k] = v

        async def delete(self, *keys):
            for k in keys:
                store.pop(k, None)

    monkeypatch.setattr(
        redis_cache,
        "get_cache_client",
        create_autospec(redis_cache.get_cache_client, return_value=_FakeRedis()),
    )
    fetch_mock = create_autospec(
        platform_client.call_validate,
        return_value=None,
    )
    monkeypatch.setattr(platform_client, "call_validate", fetch_mock)

    with pytest.raises(HTTPException) as exc:
        await writes.create_company_agent_for_admin(
            ADMIN_ID,
            name="Blocked During Outage",
            instruction="Run brief.",
            cron_expression="0 9 * * *",
        )
    assert exc.value.status_code == 503
    assert exc.value.detail["code"] == "account_standing_unavailable"
    if failure_mode == "pause_window":
        fetch_mock.assert_not_awaited()
    else:
        fetch_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_read_standing_suspended_admin_rejected_with_403(monkeypatch):
    from src.server.services.account import Standing

    _install_admin_env(monkeypatch, auth_mode="supabase", teams_open=True)
    monkeypatch.setattr(
        writes.account_service,
        "read_standing",
        create_autospec(
            writes.account_service.read_standing,
            return_value=Standing(None, None, suspended_hint=True),
        ),
    )
    with pytest.raises(HTTPException) as exc:
        await writes.pause_company_agent_for_admin(
            ADMIN_ID,
            AUTOMATION_ID,
            expected_config_version=1,
        )
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "forbidden_account_suspended"


@pytest.mark.asyncio
async def test_once_naive_datetime_binds_task_timezone_and_rechecks_expiry_before_commit(
    monkeypatch,
):
    _install_admin_env(monkeypatch, auth_mode="local", teams_open=False)
    _install_workspace_manager(monkeypatch)
    monkeypatch.setattr(
        writes.auto_db,
        "lock_user_automations",
        create_autospec(writes.auto_db.lock_user_automations, return_value=None),
    )

    # Bare date is refused immediately.
    with pytest.raises(HTTPException) as bare_exc:
        await writes.create_company_agent_for_admin(
            ADMIN_ID,
            name="Once Bare Date",
            instruction="Run once.",
            trigger_type="once",
            next_run_at="2030-06-15",
            timezone="Asia/Shanghai",
        )
    assert bare_exc.value.status_code == 422

    # Naive datetime binds Asia/Shanghai (+08:00), NOT UTC -> stored UTC is 01:00:00Z.
    captured_next_run: list[datetime] = []

    async def _fake_insert(conn, **kwargs):
        captured_next_run.append(kwargs["next_run_at"])
        return {
            "automation_id": kwargs["automation_id"],
            "workspace_id": kwargs["workspace_id"],
            "next_run_at": kwargs["next_run_at"],
            "timezone": kwargs["timezone"],
        }

    monkeypatch.setattr(
        writes.company_auto_db,
        "insert_company_agent_automation_in_tx",
        create_autospec(
            writes.company_auto_db.insert_company_agent_automation_in_tx,
            side_effect=_fake_insert,
        ),
    )

    async def _fake_create_ws(user_id, name, computer_id, *, on_workspace_inserted=None, conn=None, **kw):
        ws = {"workspace_id": "66666666-6666-4666-8666-666666666666", "user_id": user_id, "name": name}
        if on_workspace_inserted is not None:
            await on_workspace_inserted(conn, ws)
        return ws

    monkeypatch.setattr(
        writes,
        "create_workspace_on_computer",
        create_autospec(writes.create_workspace_on_computer, side_effect=_fake_create_ws),
    )

    def _handler(sql: str, params, conn: _FakeConn):
        if "FROM dalton_user_roles" in sql and "FOR SHARE" in sql:
            return {"fetchone": {"tier": "admin"}}
        if "SELECT name_key FROM workspaces" in sql:
            return {"fetchall": []}
        return {"fetchone": None}

    conn = _FakeConn(_handler)
    _bind_fake_pool(monkeypatch, conn)
    await writes.create_company_agent_for_admin(
        ADMIN_ID,
        name="Shanghai Once",
        instruction="Run once at 09:00 CST.",
        trigger_type="once",
        next_run_at="2030-06-15T09:00:00",
        timezone="Asia/Shanghai",
    )
    assert captured_next_run == [datetime(2030, 6, 15, 1, 0, tzinfo=UTC)]

    # Pre-commit expiry re-check AFTER folder_allocation & lock_user_writes refuses expired once schedule.
    lock_events: list[str] = []

    async def _track_lock_writes(cur, user_id):
        lock_events.append("lock_user_writes")

    monkeypatch.setattr(
        writes,
        "lock_user_writes",
        create_autospec(writes.lock_user_writes, side_effect=_track_lock_writes),
    )
    call_count = {"n": 0}
    real_future_run = writes.future_run

    def _expire_after_locks(when, tz_name):
        call_count["n"] += 1
        lock_events.append(f"future_run_{call_count['n']}")
        if call_count["n"] >= 2:
            raise ValueError("scheduled time has already passed")
        return real_future_run(when, tz_name)

    monkeypatch.setattr(
        writes,
        "future_run",
        create_autospec(writes.future_run, side_effect=_expire_after_locks),
    )

    def _handler_with_alloc(sql: str, params, conn_arg: _FakeConn):
        if "pg_advisory_xact_lock_shared" in sql:
            lock_events.append("folder_allocation")
        return _handler(sql, params, conn_arg)

    conn_exp = _FakeConn(_handler_with_alloc)
    _bind_fake_pool(monkeypatch, conn_exp)
    with pytest.raises(HTTPException) as exp_exc:
        await writes.create_company_agent_for_admin(
            ADMIN_ID,
            name="Expiring Once",
            instruction="Run once.",
            trigger_type="once",
            next_run_at="2030-06-15T09:00:00",
            timezone="Asia/Shanghai",
        )
    assert exp_exc.value.status_code == 422
    assert ("rollback", 1) in conn_exp.tx_events
    assert lock_events == [
        "future_run_1",
        "folder_allocation",
        "lock_user_writes",
        "future_run_2",
    ]


@pytest.mark.asyncio
async def test_update_company_agent_for_admin_merges_fields_and_notify_in_single_version(
    monkeypatch,
):
    _install_admin_env(monkeypatch, auth_mode="local", teams_open=False, channel_gateway=True)
    base_row = _company_row(
        trigger_type="cron",
        cron_expression="0 9 * * *",
        timezone="Asia/Shanghai",
        name="Old Name",
        instruction="Old prompt",
        config_version=2,
        active_version=2,
    )
    snap = company_automations.build_automation_config_snapshot(
        base_row,
        desired_status="active",
        once_run_at=None,
        notify_enabled=True,
        notify_routes=["feishu:chat:oc_internal"],
    )
    locked_row = {
        **base_row,
        "audit_history": [
            {"version": 1, "action": "create", "snapshot": dict(snap)},
            {"version": 2, "action": "update", "snapshot": dict(snap)},
        ],
    }
    captured_update_sql: list[tuple[str, tuple]] = []

    def _handler(sql: str, params, conn: _FakeConn):
        if "FROM dalton_user_roles" in sql and "FOR SHARE" in sql:
            return {"fetchone": {"tier": "admin"}}
        if "FROM automations WHERE automation_id = %s::uuid FOR UPDATE" in sql:
            return {"fetchone": dict(locked_row)}
        if sql.startswith("WITH updated AS (UPDATE automations"):
            captured_update_sql.append((sql, params))
            return {
                "fetchone": {
                    **locked_row,
                    "name": "New Name",
                    "notify_enabled": False,
                    "notify_routes": ["feishu:chat:oc_newgroup"],
                    "config_version": 3,
                    "active_version": 3,
                    "updated_by": ADMIN_ID,
                }
            }
        return {"fetchone": None}

    conn = _FakeConn(_handler)
    _bind_fake_pool(monkeypatch, conn)
    updated = await writes.update_company_agent_for_admin(
        ADMIN_ID,
        AUTOMATION_ID,
        expected_config_version=2,
        name="New Name",
        notify_enabled=False,
        notify_routes=["feishu:chat:oc_newgroup"],
    )
    assert updated["name"] == "New Name"
    assert updated["notify_enabled"] is False
    assert updated["notify_routes"] == ["feishu:chat:oc_newgroup"]
    assert updated["config_version"] == 3
    assert len(captured_update_sql) == 1
    assert "notify_enabled = %s" in captured_update_sql[0][0]
    assert "notify_routes = %s" in captured_update_sql[0][0]
    assert "name = %s" in captured_update_sql[0][0]

    # Trigger type change is refused with 422
    conn_bad_kind = _FakeConn(_handler)
    _bind_fake_pool(monkeypatch, conn_bad_kind)
    with pytest.raises(HTTPException) as bad_kind:
        await writes.update_company_agent_for_admin(
            ADMIN_ID,
            AUTOMATION_ID,
            expected_config_version=2,
            trigger_type="once",
        )
    assert bad_kind.value.status_code == 422

    # Non-empty notify_routes refused when CHANNEL_GATEWAY capability is disabled
    _install_admin_env(monkeypatch, auth_mode="local", teams_open=False, channel_gateway=False)
    _bind_fake_pool(monkeypatch, _FakeConn(_handler))
    with pytest.raises(HTTPException) as no_gw:
        await writes.update_company_agent_for_admin(
            ADMIN_ID,
            AUTOMATION_ID,
            expected_config_version=2,
            notify_routes=["feishu:chat:oc_newgroup"],
        )
    assert no_gw.value.status_code == 400
    assert no_gw.value.detail["code"] == "channel_gateway_unavailable"


@pytest.mark.asyncio
async def test_delete_company_agent_for_admin_passes_same_conn_to_soft_delete(monkeypatch):
    from src.dalton.services import automation_recycle

    _install_admin_env(monkeypatch, auth_mode="local", teams_open=False)
    seen_conns: list[object] = []

    deleted_resp = writes.company_agent_write_response(
        _company_row(
            name="Deleted Task",
            instruction="Run.",
            trigger_type="cron",
            cron_expression="0 9 * * *",
            status="paused",
            max_failures=3,
            failure_count=0,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
            deleted_at=datetime.now(UTC),
            deleted_by=ADMIN_ID,
            config_version=2,
            active_version=2,
        )
    )

    async def _fake_soft_delete(
        automation_id,
        *,
        actor_user_id,
        expected_config_version,
        owner_user_id,
        company,
        prelocked_pref_row=None,
        conn=None,
        principal=None,
    ):
        seen_conns.append(conn)
        assert automation_id == AUTOMATION_ID
        assert actor_user_id == ADMIN_ID
        assert expected_config_version == 1
        assert owner_user_id is None
        assert company is True
        return deleted_resp

    soft_delete_mock = create_autospec(
        automation_recycle.soft_delete_automation,
        side_effect=_fake_soft_delete,
    )
    monkeypatch.setattr(automation_recycle, "soft_delete_automation", soft_delete_mock)

    def _handler(sql: str, params, conn: _FakeConn):
        if "FROM dalton_user_roles" in sql and "FOR SHARE" in sql:
            return {"fetchone": {"tier": "admin"}}
        return {"fetchone": None}

    conn = _FakeConn(_handler)
    _bind_fake_pool(monkeypatch, conn)
    res = await writes.delete_company_agent_for_admin(
        ADMIN_ID,
        AUTOMATION_ID,
        expected_config_version=1,
    )
    assert str(res.automation_id) == AUTOMATION_ID
    assert seen_conns == [conn]
    assert any("FROM dalton_user_roles" in sql and "FOR SHARE" in sql for sql, _ in conn.executed)


@pytest.mark.asyncio
async def test_list_and_get_company_agents_for_cos_pagination_and_tiers(monkeypatch):
    from src.dalton import access_tiers
    from src.dalton.services import execution_delivery_status

    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(
            access_tiers.get_user_tier,
            side_effect=lambda uid, **kw: (
                "admin" if uid == ADMIN_ID else ("internal" if uid == INTERNAL_ID else "external")
            ),
        ),
    )
    monkeypatch.setattr(
        writes.company_data_db,
        "load_viewer_company_dismissals",
        create_autospec(writes.company_data_db.load_viewer_company_dismissals, return_value={}),
    )
    monkeypatch.setattr(
        execution_delivery_status,
        "enrich_automations_with_delivery_summary",
        create_autospec(
            execution_delivery_status.enrich_automations_with_delivery_summary,
            return_value=None,
        ),
    )
    monkeypatch.setattr(
        company_automations,
        "populate_report_and_route_warnings",
        create_autospec(
            company_automations.populate_report_and_route_warnings,
            return_value=None,
        ),
    )

    row_active = _company_row(
        automation_id=AUTOMATION_ID,
        name="Active Agent",
        instruction="Run.",
        trigger_type="cron",
        cron_expression="0 9 * * *",
        status="active",
        max_failures=3,
        failure_count=0,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    row_disabled = _company_row(
        automation_id="22222222-2222-4222-8222-222222222222",
        name="Disabled Agent",
        instruction="Run.",
        trigger_type="cron",
        cron_expression="0 9 * * *",
        status="disabled",
        max_failures=3,
        failure_count=3,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )

    list_scope_mock = create_autospec(
        writes.company_auto_db.list_automations_for_scope_db,
        return_value=([row_active], 7),
    )
    monkeypatch.setattr(
        writes.company_auto_db,
        "list_automations_for_scope_db",
        list_scope_mock,
    )
    attention_mock = create_autospec(
        writes.company_data_db.list_company_attention_agent_rows,
        return_value=[row_disabled, row_active],
    )
    monkeypatch.setattr(
        writes.company_data_db,
        "list_company_attention_agent_rows",
        attention_mock,
    )
    detail_mock = create_autospec(
        writes.company_data_db.get_company_agent_detail,
        return_value=row_active,
    )
    monkeypatch.setattr(writes.company_data_db, "get_company_agent_detail", detail_mock)

    # External member is forbidden on both list and get
    with pytest.raises(HTTPException) as ext_list:
        await writes.list_company_agents_for_cos("user-external")
    assert ext_list.value.status_code == 403
    assert ext_list.value.detail["code"] == "forbidden"

    with pytest.raises(HTTPException) as ext_get:
        await writes.get_company_agent_for_cos("user-external", AUTOMATION_ID)
    assert ext_get.value.status_code == 403

    # Internal member can list regular status with agent-only pagination
    page = await writes.list_company_agents_for_cos(
        INTERNAL_ID, status="active", limit=10, offset=5
    )
    assert page["total"] == 7
    assert page["limit"] == 10
    assert page["offset"] == 5
    assert len(page["automations"]) == 1
    assert str(page["automations"][0].automation_id) == AUTOMATION_ID
    list_scope_mock.assert_awaited_once_with(
        scope="company",
        caller_user_id=INTERNAL_ID,
        status="active",
        limit=10,
        offset=5,
        include_deleted=False,
        conn=None,
    )

    # Attention mode uses agent-only attention query + agent_needs_attention filter
    attn = await writes.list_company_agents_for_cos(ADMIN_ID, status="attention", limit=10, offset=0)
    assert attn["total"] == 1
    assert [str(item.automation_id) for item in attn["automations"]] == [
        "22222222-2222-4222-8222-222222222222"
    ]
    attention_mock.assert_awaited_once()

    # get guides data:* to dalton_system_jobs
    with pytest.raises(HTTPException) as data_exc:
        await writes.get_company_agent_for_cos(INTERNAL_ID, "data:daily_market")
    assert data_exc.value.status_code == 422
    assert data_exc.value.detail["code"] == "use_dalton_system_jobs"

    # get valid UUID returns scrubbed AutomationResponse
    detail = await writes.get_company_agent_for_cos(INTERNAL_ID, AUTOMATION_ID)
    assert str(detail.automation_id) == AUTOMATION_ID
    assert detail.dalton_notify_effective is True
    assert detail.dalton_notify_route_targets == ["feishu:chat:oc_internal"]


@pytest.mark.asyncio
async def test_pause_and_resume_company_agent_for_admin_run_on_same_conn_with_for_share(
    monkeypatch,
):
    _install_admin_env(monkeypatch, auth_mode="local", teams_open=False)
    seen_conns: list[object] = []
    seen_contexts: list[object] = []

    identity_mock = create_autospec(
        writes.company_data_db.get_automation_owner_identity,
        return_value=_identity(),
    )
    monkeypatch.setattr(writes.company_data_db, "get_automation_owner_identity", identity_mock)

    active_row = _company_row(status="active", trigger_type="cron", cron_expression="0 9 * * *")
    paused_row = _company_row(status="paused", trigger_type="cron", cron_expression="0 9 * * *")

    current_state = {"row": active_row}

    async def _fake_get(automation_id, user_id, *, computer_id=None, conn=None):
        seen_conns.append(conn)
        return dict(current_state["row"])

    monkeypatch.setattr(
        writes.auto_db,
        "get_automation",
        create_autospec(writes.auto_db.get_automation, side_effect=_fake_get),
    )

    async def _fake_update(automation_id, user_id, *, conn=None, **kwargs):
        seen_conns.append(conn)
        ctx = get_current_history_context()
        seen_contexts.append(ctx)
        effective = dict(kwargs)
        if ctx is not None and ctx.locked_row_reconciler is not None:
            await ctx.locked_row_reconciler(current_state["row"], effective, conn)
        return {**current_state["row"], **effective, "updated_by": ADMIN_ID}

    monkeypatch.setattr(
        writes.auto_db,
        "update_automation",
        create_autospec(writes.auto_db.update_automation, side_effect=_fake_update),
    )

    def _handler(sql: str, params, conn: _FakeConn):
        if "FROM dalton_user_roles" in sql and "FOR SHARE" in sql:
            return {"fetchone": {"tier": "admin"}}
        return {"fetchone": None}

    conn_pause = _FakeConn(_handler)
    _bind_fake_pool(monkeypatch, conn_pause)
    paused = await writes.pause_company_agent_for_admin(
        ADMIN_ID,
        AUTOMATION_ID,
        expected_config_version=3,
    )
    assert paused["status"] == "paused"
    assert identity_mock.await_args.kwargs["conn"] is conn_pause
    assert seen_conns == [conn_pause, conn_pause]
    assert seen_contexts[0].actor_user_id == ADMIN_ID
    assert seen_contexts[0].action == "pause"
    assert seen_contexts[0].expected_config_version == 3

    seen_conns.clear()
    seen_contexts.clear()
    current_state["row"] = paused_row
    conn_resume = _FakeConn(_handler)
    _bind_fake_pool(monkeypatch, conn_resume)
    resumed = await writes.resume_company_agent_for_admin(
        ADMIN_ID,
        AUTOMATION_ID,
        expected_config_version=4,
    )
    assert resumed["status"] == "active"
    assert identity_mock.await_args.kwargs["conn"] is conn_resume
    assert seen_conns == [conn_resume, conn_resume]
    assert seen_contexts[0].actor_user_id == ADMIN_ID
    assert seen_contexts[0].action == "resume"
    assert seen_contexts[0].expected_config_version == 4


@pytest.mark.asyncio
async def test_update_company_agent_for_admin_clears_model_and_effort_and_updates_watchlist_owner(
    monkeypatch,
):
    from src.dalton.watchlist import task_owner

    _install_admin_env(monkeypatch, auth_mode="local", teams_open=False)
    monkeypatch.setattr(
        task_owner,
        "validate_watchlist_owner_candidate",
        create_autospec(
            task_owner.validate_watchlist_owner_candidate,
            return_value=task_owner.WatchlistOwnerResolution(
                owner_user_id=INTERNAL_ID,
                status="ok",
                configured_owner_user_id=INTERNAL_ID,
                reason=None,
            ),
        ),
    )

    base_row = _company_row(
        trigger_type="cron",
        cron_expression="0 9 * * *",
        timezone="Asia/Shanghai",
        name="Watchlist Brief",
        instruction="Run watchlist brief.",
        llm_model="gpt-5",
        reasoning_effort="high",
        config_version=1,
        active_version=1,
    )
    snap = company_automations.build_automation_config_snapshot(
        base_row,
        desired_status="active",
        once_run_at=None,
        notify_enabled=True,
        notify_routes=["feishu:chat:oc_internal"],
    )
    locked_row = {
        **base_row,
        "audit_history": [{"version": 1, "action": "create", "snapshot": dict(snap)}],
    }
    captured_params: list[tuple] = []

    def _handler(sql: str, params, conn: _FakeConn):
        if "FROM dalton_user_roles" in sql and "FOR SHARE" in sql:
            return {"fetchone": {"tier": "admin"}}
        if "FROM automations WHERE automation_id = %s::uuid FOR UPDATE" in sql:
            return {"fetchone": dict(locked_row)}
        if sql.startswith("WITH updated AS (UPDATE automations"):
            captured_params.append((sql, params))
            return {
                "fetchone": {
                    **locked_row,
                    "llm_model": None,
                    "reasoning_effort": None,
                    "metadata": {
                        **locked_row["metadata"],
                        "watchlist_owner_user_id": INTERNAL_ID,
                    },
                    "config_version": 2,
                    "active_version": 2,
                    "updated_by": ADMIN_ID,
                }
            }
        return {"fetchone": None}

    conn = _FakeConn(_handler)
    _bind_fake_pool(monkeypatch, conn)
    updated = await writes.update_company_agent_for_admin(
        ADMIN_ID,
        AUTOMATION_ID,
        expected_config_version=1,
        llm_model="clear",
        reasoning_effort="clear",
        watchlist_owner_user_id=INTERNAL_ID,
    )
    assert updated["llm_model"] is None
    assert updated["reasoning_effort"] is None
    assert updated["metadata"]["watchlist_owner_user_id"] == INTERNAL_ID
    # Protected migration metadata is preserved intact
    assert updated["metadata"]["company_migration"] == {"stage": "running", "batch_id": "batch-1"}
    assert updated["metadata"]["pre_company_migration"] == {"user_id": "legacy-user"}
    assert len(captured_params) == 1
    assert "llm_model = %s" in captured_params[0][0]
    assert "reasoning_effort = %s" in captured_params[0][0]


@pytest.mark.asyncio
async def test_non_admin_refused_before_company_identity_and_primary_computer_creation(
    monkeypatch,
):
    """Codex #1: non-admin caller in local mode is blocked BEFORE ensure_company_system_identity
    or ensure_primary_computer can create a company primary computer."""
    ensure_mock = _install_admin_env(monkeypatch, auth_mode="local", teams_open=False)
    wm = _install_workspace_manager(monkeypatch)

    with pytest.raises(HTTPException) as exc:
        await writes.create_company_agent_for_admin(
            INTERNAL_ID,
            name="Unauthorized Company Task",
            instruction="Should be rejected before computer creation.",
            cron_expression="0 9 * * *",
        )
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "forbidden_admin_only"
    ensure_mock.assert_not_awaited()
    wm.ensure_primary_computer.assert_not_awaited()


def test_multibyte_same_name_tasks_preserve_numeric_suffix_after_byte_truncation():
    """Codex #2: 72 x 4-byte emoji (288 UTF-8 bytes) keeps -2, -3, -100 suffixes
    inside the 255-byte folder limit so pick_free_company_workspace_name terminates."""
    emoji_name = "📈" * 72
    base = writes.derive_company_workspace_base_name(emoji_name)
    key1 = writes.workspace_name_key(base)
    assert len(key1.encode("utf-8")) <= 255

    cand2, idx2 = writes.pick_free_company_workspace_name(emoji_name, {key1})
    assert idx2 == 2
    assert cand2.endswith("-2")
    key2 = writes.workspace_name_key(cand2)
    assert key2 != key1
    assert key2.endswith("-2")
    assert len(key2.encode("utf-8")) <= 255

    cand3, idx3 = writes.pick_free_company_workspace_name(emoji_name, {key1, key2})
    assert idx3 == 3
    assert cand3.endswith("-3")
    key3 = writes.workspace_name_key(cand3)
    assert len({key1, key2, key3}) == 3
    assert key3.endswith("-3")


@pytest.mark.asyncio
async def test_create_workspace_on_computer_reuses_caller_conn_on_name_unique_violation(
    monkeypatch,
):
    """Codex #3: on real _USER_NAME_INDEX UniqueViolation, workspace.create_workspace_on_computer
    reuses the passed conn in _name_taken instead of borrowing a second pool connection."""
    from contextlib import asynccontextmanager
    from src.server.database import workspace as ws_db

    existing_ws_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    computer_id = "22222222-2222-4222-8222-222222222222"
    fresh_pool_borrows = {"count": 0}

    @asynccontextmanager
    async def _strict_ws_conn(existing=None):
        if existing is None:
            fresh_pool_borrows["count"] += 1
            raise AssertionError("create_workspace_on_computer borrowed a second pool connection")
        yield existing

    monkeypatch.setattr(ws_db, "get_db_connection", _strict_ws_conn)
    monkeypatch.setattr(
        ws_db,
        "folder_allocation",
        lambda cid, *, conn=None: _strict_ws_conn(conn),
    )
    monkeypatch.setattr(
        ws_db,
        "get_workspace_dir_names_for_computer",
        create_autospec(ws_db.get_workspace_dir_names_for_computer, return_value=set()),
    )
    monkeypatch.setattr(
        ws_db,
        "get_computer",
        create_autospec(ws_db.get_computer, return_value={"kind": "docker"}),
    )

    def _handler(sql: str, params, conn_arg: _FakeConn):
        if "INSERT INTO workspaces" in sql:
            raise _unique_violation(ws_db._USER_NAME_INDEX)
        if "SELECT workspace_id, name FROM workspaces" in sql:
            return {"fetchone": {"workspace_id": existing_ws_id, "name": "Daily Brief"}}
        return {"fetchone": None}

    conn = _FakeConn(_handler)
    with pytest.raises(writes.WorkspaceNameTaken) as exc:
        await ws_db.create_workspace_on_computer(
            COMPANY_SYSTEM_USER_ID,
            "Daily Brief",
            computer_id,
            conn=conn,
        )
    assert exc.value.workspace_id == existing_ws_id
    assert exc.value.name == "Daily Brief"
    assert fresh_pool_borrows["count"] == 0
    assert any("SELECT workspace_id, name FROM workspaces" in sql for sql, _ in conn.executed)


@pytest.mark.asyncio
async def test_explicit_unbound_company_workspace_is_refused_and_plain_company_workspace_is_accepted(
    monkeypatch,
):
    """Admin write entrypoints own their outer transaction (no external conn param);
    explicit workspace rejects reserved/unbound Home rows (422) and accepts ordinary company workspaces."""
    for fn in (
        writes.create_company_agent_for_admin,
        writes.update_company_agent_for_admin,
        writes.pause_company_agent_for_admin,
        writes.resume_company_agent_for_admin,
        writes.delete_company_agent_for_admin,
    ):
        assert "conn" not in inspect.signature(fn).parameters

    _install_admin_env(monkeypatch, auth_mode="local", teams_open=False)
    monkeypatch.setattr(
        writes.auto_db,
        "lock_user_automations",
        create_autospec(writes.auto_db.lock_user_automations, return_value=None),
    )

    unbound_ws_id = "77777777-7777-4777-8777-777777777778"
    normal_ws_id = "77777777-7777-4777-8777-777777777780"
    auto_id = "77777777-7777-4777-8777-777777777779"

    async def _fake_insert(conn_arg, **kwargs):
        return {
            "automation_id": kwargs["automation_id"],
            "workspace_id": kwargs["workspace_id"],
            "scope": "company",
            "user_id": COMPANY_SYSTEM_USER_ID,
        }

    insert_mock = create_autospec(
        writes.company_auto_db.insert_company_agent_automation_in_tx,
        side_effect=_fake_insert,
    )
    monkeypatch.setattr(
        writes.company_auto_db,
        "insert_company_agent_automation_in_tx",
        insert_mock,
    )

    ws_rows = {
        unbound_ws_id: {
            "workspace_id": unbound_ws_id,
            "user_id": COMPANY_SYSTEM_USER_ID,
            "name": "Home",
            "status": "unbound",
            "config": {},
        },
        normal_ws_id: {
            "workspace_id": normal_ws_id,
            "user_id": COMPANY_SYSTEM_USER_ID,
            "name": "Dedicated Company WS",
            "status": "stopped",
            "config": {},
        },
    }

    def _handler(sql: str, params, conn_arg: _FakeConn):
        if "FROM dalton_user_roles" in sql and "FOR SHARE" in sql:
            return {"fetchone": {"tier": "admin"}}
        if "FROM workspaces WHERE workspace_id = %s::uuid FOR SHARE" in sql:
            return {"fetchone": ws_rows.get(params[0])}
        return {"fetchone": None}

    conn_unbound = _FakeConn(_handler)
    _bind_fake_pool(monkeypatch, conn_unbound)
    with pytest.raises(HTTPException) as exc:
        await writes.create_company_agent_for_admin(
            ADMIN_ID,
            name="Unbound Home Row Task",
            instruction="Must be rejected by is_reserved_row.",
            cron_expression="0 9 * * *",
            workspace_id=unbound_ws_id,
            planned_automation_id=auto_id,
        )
    assert exc.value.status_code == 422
    insert_mock.assert_not_awaited()

    conn_normal = _FakeConn(_handler)
    _bind_fake_pool(monkeypatch, conn_normal)
    created = await writes.create_company_agent_for_admin(
        ADMIN_ID,
        name="Dedicated Company WS Task",
        instruction="Run in dedicated company workspace.",
        cron_expression="0 9 * * *",
        workspace_id=normal_ws_id,
        planned_automation_id=auto_id,
    )
    assert created["workspace_id"] == normal_ws_id
    assert created["automation_id"] == auto_id
    insert_mock.assert_awaited_once()
