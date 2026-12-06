"""Unit coverage for recycle-bin decisions, auth gates, and purge SQL."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
import re
from unittest.mock import create_autospec

from fastapi import HTTPException
from psycopg.errors import UniqueViolation
import pytest

from ptc_agent.core.paths import AUTOMATION_FILE_NAME

from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database import automation_recycle as recycle_db
from src.dalton.services import automation_recycle as recycle
from src.dalton.services.company_automations import AutomationVersionConflictError
from src.server.dependencies.principal import Principal

NOW = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)
AUTO_ID = "6f1c2a9e-3b4d-4e8f-9a1b-2c3d4e5f6a7b"
OWNER = "recycle-owner"


def _principal(user_id: str) -> Principal:
    return Principal(user_id=user_id, auth="session")


def test_pre_delete_desired_status_follows_live_work() -> None:
    assert recycle.pre_delete_desired_status({"status": "active"}, []) == "active"
    assert (
        recycle.pre_delete_desired_status({"status": "executing"}, ["pending"])
        == "active"
    )
    assert recycle.pre_delete_desired_status({"status": "executing"}, []) == "paused"
    assert recycle.pre_delete_desired_status({"status": "paused"}, ["running"]) == "paused"


def test_restored_file_name_keeps_the_column_limit() -> None:
    assert (
        recycle.restored_file_name("morning-brief.json", "abcd1234")
        == "morning-brief-restored-abcd1234.json"
    )
    long_name = recycle.restored_file_name("a" * 300 + ".json", "abcd1234")
    assert len(long_name) <= 255
    assert long_name.endswith("-restored-abcd1234.json")
    assert len(long_name[:-5]) == 64
    assert re.fullmatch(AUTOMATION_FILE_NAME, long_name)
    assert re.fullmatch(
        AUTOMATION_FILE_NAME,
        recycle.restored_file_name("morning-brief.json", "abcd1234"),
    )


def test_decide_effective_state_covers_the_restore_rules() -> None:
    future = NOW + timedelta(hours=2)
    past = NOW - timedelta(hours=2)
    assert recycle.decide_effective_state(
        trigger_type="cron",
        desired_status="active",
        disable_reason="max_failures",
        once_when=None,
        once_completed=False,
        now=NOW,
        has_price_claim=False,
        cron_next=future,
        kept_once_next=None,
    ) == ("disabled", None)
    assert recycle.decide_effective_state(
        trigger_type="cron",
        desired_status="paused",
        disable_reason=None,
        once_when=None,
        once_completed=False,
        now=NOW,
        has_price_claim=False,
        cron_next=future,
        kept_once_next=None,
    ) == ("paused", None)
    assert recycle.decide_effective_state(
        trigger_type="once",
        desired_status="paused",
        disable_reason=None,
        once_when=past,
        once_completed=False,
        now=NOW,
        has_price_claim=False,
        cron_next=None,
        kept_once_next=past,
    ) == ("paused", past)
    assert recycle.decide_effective_state(
        trigger_type="cron",
        desired_status="active",
        disable_reason=None,
        once_when=None,
        once_completed=False,
        now=NOW,
        has_price_claim=False,
        cron_next=future,
        kept_once_next=None,
    ) == ("active", future)
    assert recycle.decide_effective_state(
        trigger_type="once",
        desired_status="active",
        disable_reason=None,
        once_when=future,
        once_completed=False,
        now=NOW,
        has_price_claim=False,
        cron_next=None,
        kept_once_next=None,
    ) == ("active", future)
    assert recycle.decide_effective_state(
        trigger_type="once",
        desired_status="active",
        disable_reason=None,
        once_when=past,
        once_completed=False,
        now=NOW,
        has_price_claim=False,
        cron_next=None,
        kept_once_next=past,
    ) == ("paused", None)
    assert recycle.decide_effective_state(
        trigger_type="once",
        desired_status="active",
        disable_reason=None,
        once_when=past,
        once_completed=True,
        now=NOW,
        has_price_claim=False,
        cron_next=None,
        kept_once_next=None,
    ) == ("completed", None)
    assert recycle.decide_effective_state(
        trigger_type="price",
        desired_status="active",
        disable_reason=None,
        once_when=None,
        once_completed=False,
        now=NOW,
        has_price_claim=True,
        cron_next=None,
        kept_once_next=None,
    ) == ("executing", None)
    assert recycle.decide_effective_state(
        trigger_type="price",
        desired_status="active",
        disable_reason=None,
        once_when=None,
        once_completed=False,
        now=NOW,
        has_price_claim=False,
        cron_next=None,
        kept_once_next=None,
    ) == ("active", None)


def test_purge_sql_touches_only_old_automations() -> None:
    sql = recycle_db.PURGE_AUTOMATIONS_SQL
    assert "30 days" in sql
    assert "dalton_data_task_defs" not in sql
    assert "pending" in sql and "waiting" in sql and "running" in sql
    assert recycle_db.PURGE_LOCK_NAMESPACE == "dalton"
    assert recycle_db.PURGE_LOCK_NAME == "automation_recycle_purge"


@pytest.mark.asyncio
async def test_purge_outside_the_window_does_not_touch_the_database() -> None:
    outside = datetime(2026, 11, 11, 4, 0, tzinfo=UTC)
    assert await recycle.purge_expired_automations_if_due(outside) == 0


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _Conn:
    def transaction(self):
        return _Tx()


@asynccontextmanager
async def _db(conn=None):
    yield _Conn()


def _row(**overrides):
    data = {
        "automation_id": AUTO_ID,
        "user_id": OWNER,
        "config_version": 1,
        "active_version": 1,
        "audit_history": [],
        "deleted_at": None,
        "scope": "personal",
        "status": "active",
        "trigger_type": "cron",
    }
    data.update(overrides)
    return data


@pytest.mark.asyncio
async def test_rollback_target_must_be_the_previous_version(monkeypatch) -> None:
    async def _lock(automation_id, *, owner_user_id, conn):
        return _row()

    monkeypatch.setattr(recycle, "get_db_connection", _db)
    monkeypatch.setattr(recycle_db, "lock_automation_for_recycle", _lock)
    with pytest.raises(HTTPException) as exc:
        await recycle.rollback_automation(
            AUTO_ID,
            actor_user_id=OWNER,
            expected_config_version=1,
            target_version=1,
            owner_user_id=OWNER,
            company=False,
            prelocked_pref_row={},
        )
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_version_conflict_is_the_patch_error(monkeypatch) -> None:
    async def _lock(automation_id, *, owner_user_id, conn):
        return _row()

    monkeypatch.setattr(recycle, "get_db_connection", _db)
    monkeypatch.setattr(recycle_db, "lock_automation_for_recycle", _lock)
    with pytest.raises(AutomationVersionConflictError) as exc:
        await recycle.soft_delete_automation(
            AUTO_ID,
            actor_user_id=OWNER,
            expected_config_version=4,
            owner_user_id=OWNER,
            company=False,
            prelocked_pref_row={},
        )
    assert "expected 4, current is 1" in str(exc.value)


@pytest.mark.asyncio
async def test_second_delete_is_409(monkeypatch) -> None:
    async def _lock(automation_id, *, owner_user_id, conn):
        return _row(deleted_at=NOW)

    monkeypatch.setattr(recycle, "get_db_connection", _db)
    monkeypatch.setattr(recycle_db, "lock_automation_for_recycle", _lock)
    with pytest.raises(HTTPException) as exc:
        await recycle.soft_delete_automation(
            AUTO_ID,
            actor_user_id=OWNER,
            expected_config_version=1,
            owner_user_id=OWNER,
            company=False,
            prelocked_pref_row={},
        )
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_company_service_account_cannot_delete() -> None:
    with pytest.raises(HTTPException) as exc:
        await recycle.delete_task(_principal(COMPANY_SYSTEM_USER_ID), AUTO_ID, 1)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_other_owner_is_404(monkeypatch) -> None:
    async def _identity(automation_id, *, conn=None):
        return {"user_id": "someone-else", "scope": "personal", "deleted_at": None}

    monkeypatch.setattr(
        recycle.company_data_db,
        "get_automation_owner_identity",
        _identity,
    )
    with pytest.raises(HTTPException) as exc:
        await recycle.delete_task(_principal(OWNER), AUTO_ID, 1)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_external_company_reader_is_forbidden(monkeypatch) -> None:
    async def _identity(automation_id, *, conn=None):
        return {
            "user_id": COMPANY_SYSTEM_USER_ID,
            "scope": "company",
            "deleted_at": None,
        }

    async def _deny(principal):
        raise HTTPException(status_code=403, detail="Forbidden")

    monkeypatch.setattr(
        recycle.company_data_db,
        "get_automation_owner_identity",
        _identity,
    )
    monkeypatch.setattr(recycle, "require_company_scope_read_access", _deny)
    with pytest.raises(HTTPException) as exc:
        await recycle.delete_task(_principal("external-user"), AUTO_ID, 1)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_company_service_account_cannot_delete_a_script(monkeypatch) -> None:
    async def _allow(principal):
        return None

    monkeypatch.setattr(
        "src.dalton.services.company_script_writes.require_company_scope_read_access",
        _allow,
    )
    with pytest.raises(HTTPException) as exc:
        await recycle.delete_task(
            _principal(COMPANY_SYSTEM_USER_ID),
            "data:bbg-data-pull-asia",
            1,
        )
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_invalid_id_is_422() -> None:
    with pytest.raises(HTTPException) as exc:
        await recycle.delete_task(_principal(OWNER), "not-a-uuid", 1)
    assert exc.value.status_code == 422


def test_a_paused_once_rollback_clears_next_run_at() -> None:
    """Rollback leaves the one-shot time in the snapshot. Restore still keeps it."""
    past = NOW - timedelta(hours=2)
    kept = recycle.decide_effective_state(
        trigger_type="once",
        desired_status="paused",
        disable_reason=None,
        once_when=past,
        once_completed=False,
        now=NOW,
        has_price_claim=False,
        cron_next=None,
        kept_once_next=past,
    )
    cleared = recycle.decide_effective_state(
        trigger_type="once",
        desired_status="paused",
        disable_reason=None,
        once_when=past,
        once_completed=False,
        now=NOW,
        has_price_claim=False,
        cron_next=None,
        kept_once_next=past,
        keep_paused_once_next=False,
    )
    assert kept == ("paused", past)
    assert cleared == ("paused", None)


_ONCE = "2026-12-01T09:00:00+00:00"
_OLD = "feishu:user:ou_old"
_NEW = "feishu:user:ou_new"


def _complete_snapshot(**overrides):
    data = {
        "name": "Morning",
        "description": None,
        "desired_status": "paused",
        "trigger_type": "once",
        "cron_expression": None,
        "once_run_at": _ONCE,
        "trigger_config": {},
        "timezone": "UTC",
        "instruction": "run once",
        "workspace_id": None,
        "llm_model": None,
        "additional_context": None,
        "thread_strategy": "new",
        "conversation_thread_id": None,
        "max_failures": 3,
        "notify_enabled": True,
        "notify_routes": [_NEW],
        "delivery_config": {},
    }
    data.update(overrides)
    return data


def _history_row(*, mode: str, trigger_type: str = "once"):
    target = _complete_snapshot(trigger_type=trigger_type)
    current = _complete_snapshot(
        trigger_type=trigger_type,
        notify_enabled=False,
        notify_routes=[_OLD],
        once_run_at=_ONCE if trigger_type == "once" else None,
    )
    if trigger_type != "once":
        target["once_run_at"] = None
        target["cron_expression"] = "0 9 * * *"
        current["cron_expression"] = "0 9 * * *"
    return _row(
        name="Morning",
        description=None,
        trigger_type=trigger_type,
        cron_expression=None if trigger_type == "once" else "0 8 * * *",
        timezone="UTC",
        instruction="run once",
        workspace_id=None,
        llm_model=None,
        additional_context=None,
        thread_strategy="new",
        conversation_thread_id=None,
        max_failures=3,
        trigger_config={},
        delivery_config={},
        notify_enabled=False,
        notify_routes=[_OLD],
        notify_storage_mode=mode,
        file_name="morning.json",
        status="paused",
        next_run_at=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
        config_version=2,
        active_version=2,
        scope="personal",
        disable_reason=None,
        deleted_at=None,
        audit_history=[
            {"version": 1, "prev_version": None, "snapshot": target},
            {"version": 2, "prev_version": 1, "snapshot": current},
        ],
    )


def _install_rollback_fakes(monkeypatch, row):
    captured: dict = {}
    upserts: list = []

    async def _lock(automation_id, *, owner_user_id, conn):
        return row

    async def _update(automation_id, *, expected_config_version, fields, conn):
        captured["fields"] = fields
        return True

    async def _fetch(automation_id, *, conn):
        fields = captured["fields"]
        return {
            "automation_id": AUTO_ID,
            "user_id": OWNER,
            "name": fields["name"],
            "description": fields["description"],
            "trigger_type": fields["trigger_type"],
            "cron_expression": fields["cron_expression"],
            "timezone": fields["timezone"] or "UTC",
            "trigger_config": fields["trigger_config"],
            "next_run_at": fields["next_run_at"],
            "last_run_at": None,
            "instruction": fields["instruction"],
            "workspace_id": fields["workspace_id"],
            "llm_model": fields["llm_model"],
            "additional_context": fields["additional_context"],
            "thread_strategy": fields["thread_strategy"],
            "conversation_thread_id": fields["conversation_thread_id"],
            "status": fields["status"],
            "max_failures": fields["max_failures"],
            "failure_count": 0,
            "disable_reason": None,
            "delivery_config": fields["delivery_config"],
            "metadata": {},
            "created_at": NOW,
            "updated_at": NOW,
            "scope": "personal",
            "notify_storage_mode": row["notify_storage_mode"],
            "notify_enabled": fields["notify_enabled"],
            "notify_routes": fields["notify_routes"],
            "config_version": fields["config_version"],
            "active_version": fields["active_version"],
        }

    async def _upsert(*_args, **kwargs):
        upserts.append(kwargs)
        return {}

    async def _tier(_user_id, *, conn=None):
        return "external"

    async def _not_completed(*_args, **_kwargs):
        return False

    async def _no_rows(*_args, **_kwargs):
        return []

    async def _zero(*_args, **_kwargs):
        return 0

    monkeypatch.setattr(recycle, "get_db_connection", _db)
    monkeypatch.setattr(recycle_db, "lock_automation_for_recycle", _lock)
    monkeypatch.setattr(recycle_db, "update_automation_recycle", _update)
    monkeypatch.setattr(recycle_db, "fetch_automation_read_row", _fetch)
    monkeypatch.setattr(recycle_db, "once_schedule_completed", _not_completed)
    monkeypatch.setattr(recycle_db, "lock_unfinished_executions", _no_rows)
    monkeypatch.setattr(recycle_db, "skip_unstarted_executions", _zero)
    monkeypatch.setattr("src.server.database.user.upsert_user_preferences", _upsert)
    invalidations: list[str] = []

    async def _invalidate(user_id: str) -> None:
        invalidations.append(str(user_id))

    monkeypatch.setattr(
        "src.dalton.database.company_automations.resolve_owner_tier_for_snapshot",
        _tier,
    )
    monkeypatch.setattr(
        "src.server.database.user.invalidate_user_prefs_cache",
        _invalidate,
    )
    return captured, upserts, invalidations


def _old_prefs():
    key = f"automation:{AUTO_ID}"
    return {
        "user_id": OWNER,
        "model_preference": {
            "dalton_notify_enabled": True,
            "dalton_notify_targets": [_OLD, _NEW],
            "dalton_notify_overrides": {key: False},
            "dalton_notify_routes": {key: [_OLD]},
        },
    }


@pytest.mark.asyncio
async def test_legacy_rollback_writes_prefs_and_clears_a_paused_once(monkeypatch) -> None:
    row = _history_row(mode="legacy")
    captured, upserts, invalidations = _install_rollback_fakes(monkeypatch, row)
    result = await recycle.rollback_automation(
        AUTO_ID,
        actor_user_id=OWNER,
        expected_config_version=2,
        target_version=1,
        owner_user_id=OWNER,
        company=False,
        prelocked_pref_row=_old_prefs(),
    )
    fields = captured["fields"]
    snapshot = fields["audit_history"][-1]["snapshot"]
    changes = fields["audit_history"][-1]["changes"]
    assert fields["status"] == "paused"
    assert fields["next_run_at"] is None
    assert snapshot["once_run_at"] == _ONCE
    assert snapshot["desired_status"] == "paused"
    assert snapshot["notify_enabled"] is True
    assert snapshot["notify_routes"] == [_NEW]
    assert fields["notify_enabled"] is True
    assert fields["notify_routes"] == [_NEW]
    assert changes["notify_routes"]["old"] == [_OLD]
    assert changes["notify_routes"]["new"] == [_NEW]
    assert changes["notify_enabled"]["new"] is True
    assert result is not None
    assert result.notify_enabled is True
    assert result.notify_routes == [_NEW]
    assert result.next_run_at is None
    assert len(upserts) == 1
    written = upserts[0]["model_preference"]
    assert written["dalton_notify_routes"][f"automation:{AUTO_ID}"] == [_NEW]
    assert written["dalton_notify_overrides"][f"automation:{AUTO_ID}"] is True
    assert invalidations == [OWNER]


@pytest.mark.asyncio
async def test_task_row_rollback_writes_the_row_and_not_prefs(monkeypatch) -> None:
    row = _history_row(mode="task_row", trigger_type="cron")
    captured, upserts, invalidations = _install_rollback_fakes(monkeypatch, row)
    result = await recycle.rollback_automation(
        AUTO_ID,
        actor_user_id=OWNER,
        expected_config_version=2,
        target_version=1,
        owner_user_id=OWNER,
        company=False,
        prelocked_pref_row=_old_prefs(),
    )
    fields = captured["fields"]
    snapshot = fields["audit_history"][-1]["snapshot"]
    assert upserts == []
    assert fields["notify_enabled"] is True
    assert fields["notify_routes"] == [_NEW]
    assert snapshot["notify_enabled"] is True
    assert snapshot["notify_routes"] == [_NEW]
    assert snapshot["desired_status"] == "paused"
    assert result is not None
    assert result.notify_enabled is True
    assert result.notify_routes == [_NEW]
    assert invalidations == []


@pytest.mark.asyncio
async def test_legacy_rollback_effective_notify_uses_the_written_prefs(
    monkeypatch,
) -> None:
    """The response uses the prefs written in this transaction, after commit."""
    events: list[str] = []
    row = _history_row(mode="legacy")
    _captured, _upserts, invalidations = _install_rollback_fakes(monkeypatch, row)

    class _OrderTx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            if exc_type is None:
                events.append("commit")
            return False

    class _OrderConn:
        def transaction(self):
            return _OrderTx()

    @asynccontextmanager
    async def _order_db(conn=None):
        yield _OrderConn()

    async def _invalidate(user_id: str) -> None:
        invalidations.append(str(user_id))
        events.append("invalidate")

    async def _cache_must_not_be_read(*_args, **_kwargs):
        raise AssertionError("preference cache was read")

    monkeypatch.setattr(recycle, "get_db_connection", _order_db)
    monkeypatch.setattr(
        "src.server.database.user.invalidate_user_prefs_cache",
        _invalidate,
    )
    monkeypatch.setattr(
        "src.dalton.llm.model_prefs.get_user_preferences",
        _cache_must_not_be_read,
    )
    monkeypatch.setattr(
        "src.server.database.user.get_user_preferences",
        _cache_must_not_be_read,
    )

    result = await recycle.rollback_automation(
        AUTO_ID,
        actor_user_id=OWNER,
        expected_config_version=2,
        target_version=1,
        owner_user_id=OWNER,
        company=False,
        prelocked_pref_row=_old_prefs(),
        principal=_principal(OWNER),
    )
    assert events == ["commit", "invalidate"]
    assert invalidations == [OWNER]
    assert result is not None
    assert result.dalton_notify_effective is True
    assert result.dalton_notify_route_targets == [_NEW]


@pytest.mark.asyncio
async def test_restore_unique_violation_is_409(monkeypatch) -> None:
    async def _lock(automation_id, *, owner_user_id, conn):
        return _row(
            deleted_at=NOW,
            file_name="morning.json",
            status="paused",
            pre_delete_desired_status="paused",
            config_version=1,
            active_version=1,
            audit_history=[],
        )

    async def _append(*_args, **_kwargs):
        return ([{"version": 2, "snapshot": {}}], 2)

    async def _effective(*_args, **_kwargs):
        return "paused", None

    async def _free(_row_arg, *, conn):
        return "morning.json"

    async def _update(*_args, **_kwargs):
        raise UniqueViolation("duplicate key")

    monkeypatch.setattr(recycle, "get_db_connection", _db)
    monkeypatch.setattr(recycle_db, "lock_automation_for_recycle", _lock)
    monkeypatch.setattr(recycle, "_append_agent_history", _append)
    monkeypatch.setattr(recycle, "_effective_for_row", _effective)
    monkeypatch.setattr(recycle, "_free_restored_name", _free)
    monkeypatch.setattr(recycle_db, "update_automation_recycle", _update)
    with pytest.raises(HTTPException) as exc:
        await recycle.restore_automation(
            AUTO_ID,
            actor_user_id=OWNER,
            expected_config_version=1,
            owner_user_id=OWNER,
            company=False,
            prelocked_pref_row={},
        )
    assert exc.value.status_code == 409
    assert exc.value.detail == "Could not choose a free file name for the restored automation"


@pytest.mark.asyncio
async def test_restore_before_the_skip_keeps_the_new_execution(
    monkeypatch,
) -> None:
    """One UPDATE reads deleted_at. A restore that lands first keeps the new run."""
    aid = AUTO_ID
    parent = {"deleted_at": NOW}
    executions = [
        {"id": "old", "automation_id": aid, "status": "pending"},
    ]
    statements: list[str] = []

    class _Cur:
        def __init__(self) -> None:
            self.rowcount = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, sql, _params=None):
            text = " ".join(str(sql).split())
            statements.append(text)
            assert text.startswith("UPDATE")
            assert "automation_executions" in text
            assert "EXISTS" in text
            assert "deleted_at IS NOT NULL" in text
            assert "FOR UPDATE" not in text
            assert "SELECT DISTINCT" not in text
            parent_checked = "automations" in text and "deleted_at IS NOT NULL" in text
            # The scan already holds the old pending row. Restore commits and
            # inserts a new execution before this statement reads deleted_at.
            parent["deleted_at"] = None
            executions.append(
                {"id": "new", "automation_id": aid, "status": "pending"}
            )
            skipped = 0
            for row in executions:
                if row["status"] not in ("pending", "waiting"):
                    continue
                if parent_checked and parent["deleted_at"] is None:
                    continue
                row["status"] = "skipped"
                row["skip_reason"] = "task_deleted"
                skipped += 1
            self.rowcount = skipped

    class _Conn:
        def cursor(self):
            return _Cur()

    @asynccontextmanager
    async def _pool(*_args, **_kwargs):
        yield _Conn()

    real_connect = recycle_db.get_db_connection
    monkeypatch.setattr(
        recycle_db,
        "get_db_connection",
        create_autospec(real_connect, side_effect=_pool),
    )
    skipped = await recycle_db.skip_unstarted_executions_of_deleted_parents()

    assert skipped == 0
    assert len(statements) == 1
    assert [row["status"] for row in executions] == ["pending", "pending"]
    assert executions[1]["id"] == "new"


@pytest.mark.asyncio
async def test_legacy_rollback_inherent_category_override_matches_dispatch_for_enabled_and_disabled(
    monkeypatch,
) -> None:
    """r5 #2: Rollback override key (automation:<id>) takes precedence in dispatch for both True and False."""
    from src.dalton.notify import dispatch as dispatch_mod

    auto_name = "dalton-googl-earn-2026q1-t0"

    for restored_enabled, legacy_name_override in ((True, False), (False, True)):
        row = _history_row(mode="legacy", trigger_type="cron")
        row["name"] = auto_name
        row["notify_enabled"] = not restored_enabled
        row["audit_history"] = [
            {
                "version": 1,
                "prev_version": None,
                "snapshot": _complete_snapshot(
                    trigger_type="cron",
                    name=auto_name,
                    notify_enabled=restored_enabled,
                    notify_routes=[_NEW],
                    cron_expression="0 9 * * *",
                    once_run_at=None,
                ),
            },
            {
                "version": 2,
                "prev_version": 1,
                "snapshot": _complete_snapshot(
                    trigger_type="cron",
                    name=auto_name,
                    notify_enabled=not restored_enabled,
                    notify_routes=[_OLD],
                    cron_expression="0 9 * * *",
                    once_run_at=None,
                ),
            },
        ]
        _captured, upserts, _invalidations = _install_rollback_fakes(monkeypatch, row)
        pref_row = {
            "model_preference": {
                "dalton_notify_enabled": True,
                "dalton_notify_targets": [_OLD, _NEW],
                "dalton_notify_routes": {auto_name: [_OLD]},
                "dalton_notify_overrides": {auto_name: legacy_name_override},
            }
        }
        await recycle.rollback_automation(
            AUTO_ID,
            actor_user_id=OWNER,
            expected_config_version=2,
            target_version=1,
            owner_user_id=OWNER,
            company=False,
            prelocked_pref_row=pref_row,
            principal=_principal(OWNER),
        )
        assert len(upserts) == 1
        written = upserts[0]["model_preference"]
        merged_routes = {
            **pref_row["model_preference"]["dalton_notify_routes"],
            **written["dalton_notify_routes"],
        }
        merged_overrides = {
            **pref_row["model_preference"]["dalton_notify_overrides"],
            **written["dalton_notify_overrides"],
        }
        assert merged_overrides[f"automation:{AUTO_ID}"] is restored_enabled

        ok, skip_reason, effective = await dispatch_mod.evaluate_user_notify_eligibility(
            OWNER,
            {"automation_id": AUTO_ID, "name": auto_name},
            resolve_enabled_fn=create_autospec(
                dispatch_mod.resolve_dalton_notify_enabled, return_value=True
            ),
            resolve_overrides_fn=create_autospec(
                dispatch_mod.resolve_dalton_notify_overrides,
                return_value=merged_overrides,
            ),
            resolve_targets_fn=create_autospec(
                dispatch_mod.resolve_dalton_notify_targets,
                return_value=[_OLD, _NEW],
            ),
            resolve_routes_fn=create_autospec(
                dispatch_mod.resolve_dalton_notify_routes,
                return_value=merged_routes,
            ),
            is_admin_fn=create_autospec(
                dispatch_mod._default_notify_admin, return_value=False
            ),
        )
        if restored_enabled:
            assert (ok, skip_reason, effective) == (True, None, [_NEW])
        else:
            assert (ok, skip_reason, effective) == (False, "toggle_off", [])


_PIN_WS_ID = "11111111-1111-4111-8111-111111111111"
_OTHER_WS_ID = "22222222-2222-4222-8222-222222222222"
_PIN_THREAD_ID = "33333333-3333-4333-8333-333333333333"


def _pinned_history_row(*, pinned_thread_id: str | None) -> dict:
    row = _history_row(mode="task_row", trigger_type="cron")
    row["workspace_id"] = _PIN_WS_ID
    row["thread_strategy"] = "continue"
    row["conversation_thread_id"] = None
    row["audit_history"][0]["snapshot"]["workspace_id"] = _PIN_WS_ID
    row["audit_history"][0]["snapshot"]["thread_strategy"] = "continue"
    row["audit_history"][0]["snapshot"]["conversation_thread_id"] = pinned_thread_id
    row["audit_history"][1]["snapshot"]["workspace_id"] = _PIN_WS_ID
    row["audit_history"][1]["snapshot"]["thread_strategy"] = "continue"
    row["audit_history"][1]["snapshot"]["conversation_thread_id"] = None
    return row


def _install_autospec_rollback_fakes(
    monkeypatch: pytest.MonkeyPatch,
    row: dict,
    *,
    thread_meta: dict | None,
):
    from src.dalton.database import company_automations as company_auto_db
    from src.server.database import conversation as conv_db
    from src.server.database import user as user_db

    captured: dict = {}

    async def _update_side_effect(automation_id, *, expected_config_version, fields, conn):
        captured["fields"] = fields
        return True

    async def _fetch_side_effect(automation_id, *, conn):
        fields = captured["fields"]
        return {
            "automation_id": AUTO_ID,
            "user_id": OWNER,
            "name": fields["name"],
            "description": fields["description"],
            "trigger_type": fields["trigger_type"],
            "cron_expression": fields["cron_expression"],
            "timezone": fields["timezone"] or "UTC",
            "trigger_config": fields["trigger_config"],
            "next_run_at": fields["next_run_at"],
            "last_run_at": None,
            "instruction": fields["instruction"],
            "workspace_id": fields["workspace_id"],
            "llm_model": fields["llm_model"],
            "additional_context": fields["additional_context"],
            "thread_strategy": fields["thread_strategy"],
            "conversation_thread_id": fields["conversation_thread_id"],
            "status": fields["status"],
            "max_failures": fields["max_failures"],
            "failure_count": 0,
            "disable_reason": None,
            "delivery_config": fields["delivery_config"],
            "metadata": {},
            "created_at": NOW,
            "updated_at": NOW,
            "scope": "personal",
            "notify_storage_mode": row["notify_storage_mode"],
            "notify_enabled": fields["notify_enabled"],
            "notify_routes": fields["notify_routes"],
            "config_version": fields["config_version"],
            "active_version": fields["active_version"],
        }

    get_meta_mock = create_autospec(
        conv_db.get_thread_auth_meta,
        return_value=thread_meta,
    )
    monkeypatch.setattr(
        recycle,
        "get_db_connection",
        create_autospec(recycle.get_db_connection, side_effect=_db),
    )
    monkeypatch.setattr(
        recycle_db,
        "lock_automation_for_recycle",
        create_autospec(recycle_db.lock_automation_for_recycle, return_value=row),
    )
    monkeypatch.setattr(
        recycle_db,
        "update_automation_recycle",
        create_autospec(recycle_db.update_automation_recycle, side_effect=_update_side_effect),
    )
    monkeypatch.setattr(
        recycle_db,
        "fetch_automation_read_row",
        create_autospec(recycle_db.fetch_automation_read_row, side_effect=_fetch_side_effect),
    )
    monkeypatch.setattr(
        recycle_db,
        "once_schedule_completed",
        create_autospec(recycle_db.once_schedule_completed, return_value=False),
    )
    monkeypatch.setattr(
        recycle_db,
        "lock_unfinished_executions",
        create_autospec(recycle_db.lock_unfinished_executions, return_value=[]),
    )
    monkeypatch.setattr(
        recycle_db,
        "skip_unstarted_executions",
        create_autospec(recycle_db.skip_unstarted_executions, return_value=0),
    )
    monkeypatch.setattr(
        company_auto_db,
        "resolve_owner_tier_for_snapshot",
        create_autospec(company_auto_db.resolve_owner_tier_for_snapshot, return_value="external"),
    )
    monkeypatch.setattr(
        user_db,
        "upsert_user_preferences",
        create_autospec(user_db.upsert_user_preferences, return_value={}),
    )
    monkeypatch.setattr(
        user_db,
        "invalidate_user_prefs_cache",
        create_autospec(user_db.invalidate_user_prefs_cache, return_value=None),
    )
    monkeypatch.setattr(conv_db, "get_thread_auth_meta", get_meta_mock)
    return captured, get_meta_mock


@pytest.mark.asyncio
async def test_rollback_clears_deleted_pinned_thread_and_explains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _pinned_history_row(pinned_thread_id=_PIN_THREAD_ID)
    captured, get_meta_mock = _install_autospec_rollback_fakes(
        monkeypatch, row, thread_meta=None
    )

    result = await recycle.rollback_automation(
        AUTO_ID,
        actor_user_id=OWNER,
        expected_config_version=2,
        target_version=1,
        owner_user_id=OWNER,
        company=False,
        prelocked_pref_row=_old_prefs(),
    )

    fields = captured["fields"]
    assert fields["conversation_thread_id"] is None
    assert fields["thread_strategy"] == "continue"
    assert fields["audit_history"][-1]["snapshot"]["conversation_thread_id"] is None
    assert result is not None
    assert result.conversation_thread_id is None
    assert result.thread_strategy == "continue"
    assert result.rollback_warning
    assert "固定线程" in result.rollback_warning
    assert "rollback_warning" in result.model_dump()
    assert get_meta_mock.await_count == 1
    assert get_meta_mock.await_args.args == (_PIN_THREAD_ID,)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_meta",
    [
        {"workspace_id": _OTHER_WS_ID, "user_id": OWNER},
        {"workspace_id": _PIN_WS_ID, "user_id": "other-user"},
    ],
)
async def test_rollback_clears_pinned_thread_when_workspace_or_owner_mismatches(
    monkeypatch: pytest.MonkeyPatch,
    bad_meta: dict,
) -> None:
    row = _pinned_history_row(pinned_thread_id=_PIN_THREAD_ID)
    captured, _ = _install_autospec_rollback_fakes(
        monkeypatch, row, thread_meta=bad_meta
    )

    result = await recycle.rollback_automation(
        AUTO_ID,
        actor_user_id=OWNER,
        expected_config_version=2,
        target_version=1,
        owner_user_id=OWNER,
        company=False,
        prelocked_pref_row=_old_prefs(),
    )

    assert captured["fields"]["conversation_thread_id"] is None
    assert result is not None
    assert result.conversation_thread_id is None
    assert result.rollback_warning


@pytest.mark.asyncio
async def test_rollback_keeps_live_pinned_thread_with_matching_workspace_and_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from uuid import UUID

    row = _pinned_history_row(pinned_thread_id=_PIN_THREAD_ID)
    captured, get_meta_mock = _install_autospec_rollback_fakes(
        monkeypatch,
        row,
        thread_meta={"workspace_id": _PIN_WS_ID, "user_id": OWNER},
    )

    result = await recycle.rollback_automation(
        AUTO_ID,
        actor_user_id=OWNER,
        expected_config_version=2,
        target_version=1,
        owner_user_id=OWNER,
        company=False,
        prelocked_pref_row=_old_prefs(),
    )

    fields = captured["fields"]
    assert fields["conversation_thread_id"] == UUID(_PIN_THREAD_ID)
    assert fields["audit_history"][-1]["snapshot"]["conversation_thread_id"] == _PIN_THREAD_ID
    assert result is not None
    assert result.conversation_thread_id == UUID(_PIN_THREAD_ID)
    assert result.rollback_warning is None
    assert "rollback_warning" not in result.model_dump()
    assert get_meta_mock.await_count == 1
    assert get_meta_mock.await_args.args == (_PIN_THREAD_ID,)


@pytest.mark.asyncio
async def test_recycle_soft_delete_and_restore_pass_locked_prefs_and_conn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """soft_delete_automation and restore_automation reuse the tx connection and locked pref_row."""
    import src.dalton.notify.delivery_mutex as delivery_mutex
    import src.dalton.settings as dalton_settings

    db_conn = _Conn()
    locked_prefs = {
        "model_preference": {
            "dalton_notify_overrides": {},
            "dalton_notify_routes": {},
        }
    }

    @asynccontextmanager
    async def _same_db(conn=None):
        _ = conn
        yield db_conn

    prepare_prefs_mock = create_autospec(
        recycle._prepare_prefs,
        return_value=locked_prefs,
    )
    finish_agent_mock = create_autospec(
        recycle._finish_agent,
        return_value=None,
    )
    append_history_mock = create_autospec(
        recycle._append_agent_history,
        return_value=([], 2),
    )
    resolve_once_mock = create_autospec(
        recycle._resolve_effective_once_run_at,
        return_value=None,
    )
    effective_mock = create_autospec(
        recycle._effective_for_row,
        return_value=("paused", None),
    )
    free_name_mock = create_autospec(
        recycle._free_restored_name,
        return_value="job.json",
    )
    lock_unfinished_mock = create_autospec(
        recycle_db.lock_unfinished_executions,
        return_value=[],
    )
    skip_unstarted_mock = create_autospec(
        recycle_db.skip_unstarted_executions,
        return_value=0,
    )
    update_recycle_mock = create_autospec(
        recycle_db.update_automation_recycle,
        return_value=True,
    )
    mutex_mock = create_autospec(
        delivery_mutex.assert_no_automation_delivery_notify_conflict,
        return_value=None,
    )
    units_disabled_mock = create_autospec(
        dalton_settings.is_coverage_units_enabled,
        return_value=False,
    )

    monkeypatch.setattr(recycle, "get_db_connection", _same_db)
    monkeypatch.setattr(recycle, "_prepare_prefs", prepare_prefs_mock)
    monkeypatch.setattr(recycle, "_finish_agent", finish_agent_mock)
    monkeypatch.setattr(recycle, "_append_agent_history", append_history_mock)
    monkeypatch.setattr(recycle, "_resolve_effective_once_run_at", resolve_once_mock)
    monkeypatch.setattr(recycle, "_effective_for_row", effective_mock)
    monkeypatch.setattr(recycle, "_free_restored_name", free_name_mock)
    monkeypatch.setattr(recycle_db, "lock_unfinished_executions", lock_unfinished_mock)
    monkeypatch.setattr(recycle_db, "skip_unstarted_executions", skip_unstarted_mock)
    monkeypatch.setattr(recycle_db, "update_automation_recycle", update_recycle_mock)
    monkeypatch.setattr(
        delivery_mutex,
        "assert_no_automation_delivery_notify_conflict",
        mutex_mock,
    )
    monkeypatch.setattr(dalton_settings, "is_coverage_units_enabled", units_disabled_mock)

    live_row = _row(deleted_at=None, config_version=1, active_version=1)
    deleted_row = _row(
        deleted_at=NOW,
        config_version=2,
        active_version=2,
        pre_delete_desired_status="paused",
        delivery_config={"methods": ["feishu"]},
        file_name="job.json",
    )
    monkeypatch.setattr(
        recycle_db,
        "lock_automation_for_recycle",
        create_autospec(
            recycle_db.lock_automation_for_recycle,
            side_effect=[live_row, deleted_row],
        ),
    )

    await recycle.soft_delete_automation(
        AUTO_ID,
        actor_user_id=OWNER,
        expected_config_version=1,
        owner_user_id=OWNER,
        company=False,
        principal=_principal(OWNER),
    )
    assert finish_agent_mock.await_count == 1
    assert finish_agent_mock.await_args.kwargs["conn"] is db_conn
    assert finish_agent_mock.await_args.kwargs["pref_row"] is locked_prefs

    await recycle.restore_automation(
        AUTO_ID,
        actor_user_id=OWNER,
        expected_config_version=2,
        owner_user_id=OWNER,
        company=False,
        principal=_principal(OWNER),
    )
    assert mutex_mock.await_count == 1
    assert mutex_mock.await_args.kwargs["conn"] is db_conn
    assert finish_agent_mock.await_count == 2
    assert finish_agent_mock.await_args.kwargs["conn"] is db_conn
    assert finish_agent_mock.await_args.kwargs["pref_row"] is locked_prefs
