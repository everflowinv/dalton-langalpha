"""Regression tests for lane 168 step 1 round 2 review fixes (items 1-5, 8)."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.dalton.app.router import router as dalton_router
from src.dalton.channels.deliverable_text import AUTOMATION_EMPTY_AFTER_TOOLS_SUMMARY
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database import automation_reports as reports_db
from src.dalton.data_jobs import scheduler as data_scheduler
from src.dalton.notify import dispatch as notify_dispatch
from src.dalton.services import automation_recycle as recycle_svc
from src.dalton.services import company_automations as company_svc
from src.server.dependencies.principal import Principal, get_principal
from src.server.services import automation_settlement as settlement_svc
from src.server.services.automation_excerpt import RunAnswer


class _FakeTx:
    async def __aenter__(self) -> _FakeTx:
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False


class _FakeAgentStore:
    """Minimal in-memory backing store for company agent notify PATCH tests."""

    def __init__(self, row: dict[str, Any]) -> None:
        self.row = dict(row)

    @asynccontextmanager
    async def connect(self, conn: Any = None):
        _ = conn
        yield _FakeAgentConn(self)


class _FakeAgentConn:
    def __init__(self, store: _FakeAgentStore) -> None:
        self._store = store

    def transaction(self) -> _FakeTx:
        return _FakeTx()

    @asynccontextmanager
    async def cursor(self, row_factory: Any = None):
        _ = row_factory
        yield _FakeAgentCursor(self._store)


class _FakeAgentCursor:
    def __init__(self, store: _FakeAgentStore) -> None:
        self._store = store
        self._result: Any = None
        self.rowcount = 0

    async def execute(self, sql: str, params: Any = None) -> None:
        q = " ".join(sql.split())
        if "FROM automations" in q and "FOR UPDATE" in q:
            target_id = str(params[0])
            self._result = (
                dict(self._store.row)
                if str(self._store.row["automation_id"]) == target_id
                else None
            )
            return
        if q.startswith("UPDATE automations"):
            new_enabled, new_routes, new_ver, new_active, updated_by, audit_hist, aid, exp_ver = params
            if (
                str(self._store.row["automation_id"]) == str(aid)
                and int(self._store.row["config_version"]) == int(exp_ver)
            ):
                self._store.row["notify_enabled"] = bool(new_enabled)
                self._store.row["notify_routes"] = list(getattr(new_routes, "obj", new_routes))
                self._store.row["config_version"] = int(new_ver)
                self._store.row["active_version"] = int(new_active)
                self._store.row["updated_by"] = updated_by
                self._store.row["audit_history"] = list(getattr(audit_hist, "obj", audit_hist))
                self.rowcount = 1
            else:
                self.rowcount = 0
            return
        self._result = None

    async def fetchone(self) -> Any:
        return self._result


def _company_agent_row(automation_id: str | None = None) -> dict[str, Any]:
    aid = automation_id or str(uuid4())
    return {
        "automation_id": aid,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "name": "AI 行业日报",
        "file_name": "ai-daily.md",
        "description": "Company daily agent",
        "trigger_type": "cron",
        "cron_expression": "0 8 * * 1-5",
        "timezone": "Asia/Shanghai",
        "trigger_config": {},
        "next_run_at": None,
        "last_run_at": None,
        "instruction": "Generate daily brief",
        "workspace_id": None,
        "llm_model": "gpt-5",
        "reasoning_effort": None,
        "additional_context": None,
        "thread_strategy": "new",
        "conversation_thread_id": None,
        "status": "active",
        "max_failures": 3,
        "failure_count": 0,
        "disable_reason": None,
        "delivery_config": {},
        "metadata": {},
        "scope": "company",
        "notify_enabled": True,
        "notify_routes": ["feishu:chat:oc_old_group"],
        "notify_storage_mode": "task_row",
        "config_version": 1,
        "active_version": 1,
        "created_by": "admin-1",
        "updated_by": "admin-1",
        "deleted_at": None,
        "deleted_by": None,
        "created_at": "2026-11-01T00:00:00+00:00",
        "updated_at": "2026-11-01T00:00:00+00:00",
        "audit_history": [
            {
                "version": 1,
                "prev_version": None,
                "restored_from_version": None,
                "actor_user_id": "admin-1",
                "changed_at": "2026-11-01T00:00:00+00:00",
                "action": "seed",
                "changes": {},
                "snapshot": {
                    "name": "AI 行业日报",
                    "description": "Company daily agent",
                    "trigger_type": "cron",
                    "cron_expression": "0 8 * * 1-5",
                    "timezone": "Asia/Shanghai",
                    "once_run_at": None,
                    "instruction": "Generate daily brief",
                    "workspace_id": None,
                    "llm_model": "gpt-5",
                    "reasoning_effort": None,
                    "additional_context": None,
                    "thread_strategy": "new",
                    "conversation_thread_id": None,
                    "max_failures": 3,
                    "trigger_config": {},
                    "delivery_config": {},
                    "desired_status": "active",
                    "notify_enabled": True,
                    "notify_routes": ["feishu:chat:oc_old_group"],
                },
            }
        ],
    }


def test_company_agent_notify_patch_endpoint_toggle_routes_conflict_and_capability_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Items 1 & 8: PATCH /company-automations/{id}/notify handles toggle, routes, 409 conflict, and channel capability gate."""
    aid = str(uuid4())
    store = _FakeAgentStore(_company_agent_row(aid))
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "1")
    monkeypatch.setattr("src.server.database.pool.get_db_connection", store.connect)
    monkeypatch.setattr(
        "src.dalton.access_tiers.get_user_tier",
        AsyncMock(side_effect=lambda uid: "admin" if uid == "admin-1" else "internal"),
    )

    caller = {"uid": "admin-1"}
    app = FastAPI()
    app.include_router(dalton_router)
    app.dependency_overrides[get_principal] = lambda: Principal(
        user_id=caller["uid"], auth="jwt", computer_id=None
    )
    client = TestClient(app)

    # 1. Toggle notify_enabled off -> 200, version 1 -> 2
    r1 = client.patch(
        f"/api/v1/dalton/company-automations/{aid}/notify",
        json={"notify_enabled": False, "expected_config_version": 1},
    )
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert b1["ok"] is True
    assert b1["dalton_notify_effective"] is False
    assert b1["dalton_notify_route_targets"] == ["feishu:chat:oc_old_group"]
    assert b1["config_version"] == 2
    assert store.row["notify_enabled"] is False
    assert len(store.row["audit_history"]) == 2
    assert store.row["audit_history"][-1]["changed_at"]

    # 2. Update notify_routes -> 200, version 2 -> 3
    r2 = client.patch(
        f"/api/v1/dalton/company-automations/{aid}/notify",
        json={
            "notify_enabled": True,
            "notify_routes": ["feishu:chat:oc_new_group"],
            "expected_config_version": 2,
        },
    )
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert b2["dalton_notify_effective"] is True
    assert b2["dalton_notify_route_targets"] == ["feishu:chat:oc_new_group"]
    assert b2["config_version"] == 3
    assert store.row["notify_routes"] == ["feishu:chat:oc_new_group"]

    # 3. Stale expected_config_version -> 409 conflict
    r3 = client.patch(
        f"/api/v1/dalton/company-automations/{aid}/notify",
        json={"notify_enabled": False, "expected_config_version": 2},
    )
    assert r3.status_code == 409

    # 4. Non-admin member -> 403
    caller["uid"] = "member-1"
    r4 = client.patch(
        f"/api/v1/dalton/company-automations/{aid}/notify",
        json={"notify_enabled": False, "expected_config_version": 3},
    )
    assert r4.status_code == 403

    # 5. Item 8: disabling channel capabilities hides/gates the endpoint with 404
    caller["uid"] = "admin-1"
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "0")
    r5 = client.patch(
        f"/api/v1/dalton/company-automations/{aid}/notify",
        json={"notify_enabled": False, "expected_config_version": 3},
    )
    assert r5.status_code == 404


@pytest.mark.asyncio
async def test_company_agent_and_task_row_script_use_saved_task_config_not_owner_prefs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 2: company agent completion, report verification, retry, and task_row script use saved task config."""
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "1")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "1")
    monkeypatch.setattr(notify_dispatch, "notify_via_gateway_enabled", lambda: False)
    monkeypatch.setattr(
        "src.dalton.services.personal_integration_guard.is_thread_personal_private",
        AsyncMock(return_value=False),
    )

    owner_enabled = AsyncMock(return_value=True)
    owner_overrides = AsyncMock(return_value={})
    owner_targets = AsyncMock(return_value=["feishu:user:ou_owner"])
    owner_routes = AsyncMock(
        return_value={
            "automation:comp-1": ["feishu:chat:oc_legacy_old"],
            "data:semi-monitor": ["feishu:chat:oc_pm_old"],
        }
    )

    # A) Company agent with notify_enabled=False must NOT deliver even though owner prefs are ON with old group
    post_fn = AsyncMock(
        side_effect=lambda targets, *args, **kwargs: {
            "ok": True,
            "results": [{"target": t, "ok": True} for t in targets],
        }
    )
    sent_off = await notify_dispatch.on_automation_settled(
        automation={
            "automation_id": "comp-1",
            "user_id": "owner-1",
            "name": "公司周报",
            "scope": "company",
            "notify_storage_mode": "task_row",
            "notify_enabled": False,
            "notify_routes": ["feishu:chat:oc_legacy_old"],
            "metadata": {},
        },
        execution_id="exec-comp-off",
        final_text="## 核心结论\n- 业绩超预期\n- 指引上调",
        resolve_enabled_fn=owner_enabled,
        resolve_overrides_fn=owner_overrides,
        resolve_targets_fn=owner_targets,
        resolve_routes_fn=owner_routes,
        get_verdict_fn=AsyncMock(return_value=None),
        claim_target_fn=AsyncMock(return_value=True),
        mark_target_fn=AsyncMock(),
        post_notify_fn=post_fn,
    )
    assert sent_off is False
    post_fn.assert_not_awaited()
    owner_enabled.assert_not_awaited()

    # B) Admin removed old group and kept only oc_new_group -> delivers ONLY to oc_new_group
    sent_on = await notify_dispatch.on_automation_settled(
        automation={
            "automation_id": "comp-1",
            "user_id": "owner-1",
            "name": "公司周报",
            "scope": "company",
            "notify_storage_mode": "task_row",
            "notify_enabled": True,
            "notify_routes": ["feishu:chat:oc_new_group"],
            "metadata": {},
        },
        execution_id="exec-comp-new",
        final_text="## 核心结论\n- 业绩超预期\n- 指引上调",
        resolve_enabled_fn=owner_enabled,
        resolve_overrides_fn=owner_overrides,
        resolve_targets_fn=owner_targets,
        resolve_routes_fn=owner_routes,
        get_verdict_fn=AsyncMock(return_value=None),
        claim_target_fn=AsyncMock(return_value=True),
        mark_target_fn=AsyncMock(),
        post_notify_fn=post_fn,
    )
    assert sent_on is True
    assert post_fn.await_count == 1
    assert post_fn.await_args.args[0] == ["feishu:chat:oc_new_group"]

    # C) Retry eligibility for company agent skips removed old target
    reconstructed = notify_dispatch._reconstruct_automation_from_delivery_row(
        {
            "automation_id": "comp-1",
            "automation_name": "公司周报",
            "automation_scope": "company",
            "automation_notify_storage_mode": "task_row",
            "automation_notify_enabled": True,
            "automation_notify_routes": ["feishu:chat:oc_new_group"],
        },
        {"source": "automation_completion"},
    )
    allowed_old, reason_old, _ = await notify_dispatch.evaluate_user_notify_eligibility(
        "owner-1",
        reconstructed,
        target="feishu:chat:oc_legacy_old",
        resolve_enabled_fn=owner_enabled,
        resolve_overrides_fn=owner_overrides,
        resolve_targets_fn=owner_targets,
        resolve_routes_fn=owner_routes,
    )
    assert allowed_old is False
    assert reason_old == "target_removed"

    # D) Report verification uses company task_row config to reject removed target or disabled switch
    report_profile = {
        "profile": "ai-finance-daily",
        "report_targets": ["feishu:chat:oc_legacy_old"],
        "failure_targets": [],
    }
    monkeypatch.setattr(
        "src.dalton.database.channel_gateway.get_user_tier",
        AsyncMock(return_value="admin"),
    )
    targets_removed, err_removed = await reports_db._authorize_all_targets(
        AsyncMock(),
        object(),
        owner_user_id="owner-1",
        automation={
            "automation_id": "comp-1",
            "user_id": "owner-1",
            "name": "AI 日报",
            "scope": "company",
            "notify_storage_mode": "task_row",
            "notify_enabled": True,
            "notify_routes": ["feishu:chat:oc_new_group"],
            "metadata": {"report_profile": report_profile},
        },
        profile=report_profile,
        content_kind="cards",
        resolve_enabled_fn=owner_enabled,
        resolve_overrides_fn=owner_overrides,
        resolve_targets_fn=owner_targets,
        resolve_routes_fn=owner_routes,
        is_admin_fn=AsyncMock(return_value=True),
    )
    assert targets_removed is None
    assert err_removed == "no_authorized_target"

    # E) task_row data script scheduler uses task_row notify_routes, not PM prefs
    class _FakeDataConn:
        def transaction(self) -> _FakeTx:
            return _FakeTx()

        @asynccontextmanager
        async def cursor(self, row_factory: Any = None):
            _ = row_factory
            cur = AsyncMock()
            cur.fetchall = AsyncMock(
                return_value=[
                    {
                        "run_id": str(uuid4()),
                        "job_key": "semi-monitor",
                        "outbox_payload": {
                            "text": "Semiconductor update",
                            "card": {"schema": "2.0", "body": {"elements": []}},
                        },
                        "log_tail": None,
                        "task_enabled": True,
                        "notify_enabled": True,
                        "notify_storage_mode": "task_row",
                        "notify_routes": ["feishu:chat:oc_task_row_grp"],
                    }
                ]
            )
            yield cur

    from unittest.mock import create_autospec
    import src.dalton.access_tiers as access_tiers_mod

    monkeypatch.setattr(data_scheduler, "check_scheduler_lock", AsyncMock())
    monkeypatch.setattr(
        access_tiers_mod,
        "get_primary_admin_user_id",
        create_autospec(access_tiers_mod.get_primary_admin_user_id, return_value="pm-1"),
    )

    dispatched_targets: list[str] = []

    async def _fake_data_post(
        targets: list[str],
        *,
        run_id: str = "",
        gateway_url: str | None = None,
    ) -> dict[str, Any]:
        _ = (run_id, gateway_url)
        dispatched_targets.extend(targets)
        return {"ok": True, "results": [{"target": t, "ok": True} for t in targets]}

    async def _eval_using_real_elig(uid: str, auto: Mapping[str, Any]) -> tuple[bool, str | None, list[str]]:
        return await notify_dispatch.evaluate_user_notify_eligibility(
            uid,
            auto,
            resolve_enabled_fn=owner_enabled,
            resolve_overrides_fn=owner_overrides,
            resolve_targets_fn=owner_targets,
            resolve_routes_fn=owner_routes,
            is_admin_fn=AsyncMock(return_value=True),
        )

    res = await data_scheduler.dispatch_pending_data_task_notifications(
        _FakeDataConn(),
        lock_conn=object(),
        evaluate_eligibility_fn=_eval_using_real_elig,
        claim_target_fn=AsyncMock(return_value=(True, 1)),
        post_notify_fn=_fake_data_post,
        mark_target_fn=AsyncMock(return_value=True),
    )
    assert len(res) == 1 and res[0][1] == "dispatched"
    assert dispatched_targets == ["feishu:chat:oc_task_row_grp"]

    # F) Personal task and legacy script still use legacy preference routing
    allowed_personal, _, targets_personal = await notify_dispatch.evaluate_user_notify_eligibility(
        "owner-1",
        {
            "automation_id": "comp-1",
            "user_id": "owner-1",
            "name": "个人任务",
            "scope": "personal",
            "notify_storage_mode": "legacy",
            "metadata": {},
        },
        resolve_enabled_fn=owner_enabled,
        resolve_overrides_fn=owner_overrides,
        resolve_targets_fn=owner_targets,
        resolve_routes_fn=owner_routes,
        is_admin_fn=AsyncMock(return_value=True),
    )
    assert allowed_personal is True
    assert targets_personal == ["feishu:chat:oc_legacy_old"]

    legacy_script_auto = data_scheduler.build_data_task_notify_automation(
        "semi-monitor",
        notify_storage_mode="legacy",
        notify_enabled=True,
        notify_routes=[],
    )
    allowed_legacy_script, _, targets_legacy_script = await notify_dispatch.evaluate_user_notify_eligibility(
        "pm-1",
        legacy_script_auto,
        resolve_enabled_fn=owner_enabled,
        resolve_overrides_fn=owner_overrides,
        resolve_targets_fn=owner_targets,
        resolve_routes_fn=owner_routes,
        is_admin_fn=AsyncMock(return_value=True),
    )
    assert allowed_legacy_script is True
    assert targets_legacy_script == ["feishu:chat:oc_pm_old"]


@pytest.mark.asyncio
async def test_legacy_script_two_route_updates_then_rollback_restores_target_and_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 3: legacy script updates A -> B -> C (with switch change), then rollback restores B and switch."""
    from src.dalton.autonomy import system_jobs as system_jobs_mod
    from tests.unit.dalton.test_system_jobs import (
        USER_ID,
        _InMemoryAutomationsStore,
        _InMemoryDataTaskStore,
        _wire_store,
    )

    store = _InMemoryAutomationsStore()
    _wire_store(monkeypatch, store)
    data_store = _InMemoryDataTaskStore()
    data_store.wire(monkeypatch, {USER_ID: "admin", "internal-a": "internal"})
    monkeypatch.setattr(
        system_jobs_mod,
        "_call_host_bridge",
        AsyncMock(return_value=(200, {"ok": True, "jobs": []})),
    )
    job_key = next(iter(system_jobs_mod._get_data_tasks_manifest_map()))

    # Legacy task starts with route A in PM prefs and empty row notify_routes
    data_store.defs[job_key] = {
        "job_key": job_key,
        "enabled": True,
        "paused_by_user": False,
        "notify_enabled": True,
        "notify_routes": [],
        "notify_storage_mode": "legacy",
        "migration_state": {},
        "config_version": 1,
        "active_version": 1,
        "cron_expr": "0 8 * * *",
        "timezone": "Asia/Shanghai",
        "deleted_at": None,
        "consecutive_failures": 0,
        "updated_by": USER_ID,
        "updated_at": "2026-11-08T00:00:00+00:00",
        "audit_history": [
            {
                "version": 1,
                "prev_version": None,
                "action": "seed",
                "snapshot": {
                    "enabled": True,
                    "paused_by_user": False,
                    "notify_routes": ["feishu:chat:oc_group_a"],
                    "cron_expr": "0 8 * * *",
                    "timezone": "Asia/Shanghai",
                    "notify_enabled": True,
                    "notify_storage_mode": "legacy",
                },
            }
        ],
    }
    data_store.user_model_prefs[USER_ID]["dalton_notify_routes"] = {
        f"data:{job_key}": ["feishu:chat:oc_group_a"]
    }

    async def _fake_lock_script(jk: str, *, conn: Any = None) -> dict[str, Any] | None:
        _ = conn
        row = data_store.defs.get(jk)
        return dict(row) if row is not None else None

    # Extend _InMemoryDataTaskStore cursor UPDATE for update_company_automation_notify's legacy SQL
    class _CompatCursor:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self.rowcount = 1

        async def execute(self, sql: str, params: Any = None) -> None:
            q = " ".join(sql.split())
            if (
                q.startswith("UPDATE dalton_data_task_defs")
                and "SET notify_enabled = %s, config_version = %s" in q
            ):
                new_en, new_ver, new_act, upd_by, hist, jk, cur_ver = params
                row = data_store.defs[str(jk)]
                if int(row["config_version"]) == int(cur_ver):
                    row["notify_enabled"] = bool(new_en)
                    row["config_version"] = int(new_ver)
                    row["active_version"] = int(new_act)
                    row["updated_by"] = upd_by
                    row["audit_history"] = [dict(x) for x in getattr(hist, "obj", hist)]
                    self.rowcount = 1
                else:
                    self.rowcount = 0
                return
            await self._inner.execute(sql, params)
            self.rowcount = getattr(self._inner, "rowcount", 1)

        async def fetchone(self) -> Any:
            return await self._inner.fetchone()

        async def fetchall(self) -> Any:
            return await self._inner.fetchall()

    class _CompatConn:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def transaction(self) -> Any:
            return self._inner.transaction()

        @asynccontextmanager
        async def cursor(self, row_factory: Any = None):
            async with self._inner.cursor(row_factory=row_factory) as cur:
                yield _CompatCursor(cur)

    @asynccontextmanager
    async def _compat_connect(conn: Any = None):
        _ = conn
        yield _CompatConn(data_store.conn)

    monkeypatch.setattr("src.server.database.pool.get_db_connection", _compat_connect)
    monkeypatch.setattr(
        "src.dalton.database.company_data_tasks.lock_script_def_for_update",
        _fake_lock_script,
    )
    monkeypatch.setattr(
        "src.server.database.user.invalidate_user_prefs_cache",
        AsyncMock(),
    )

    admin_principal = Principal(user_id=USER_ID, auth="jwt", computer_id=None)

    # Update 1: A -> B (notify_enabled stays True)
    u1 = await company_svc.update_company_automation_notify(
        admin_principal,
        f"data:{job_key}",
        notify_routes=["feishu:chat:oc_group_b"],
        expected_config_version=1,
    )
    assert u1["config_version"] == 2
    assert u1["dalton_notify_route_targets"] == ["feishu:chat:oc_group_b"]
    # Snapshot of v2 must record effective new_routes (B), not empty task-row []
    assert data_store.defs[job_key]["audit_history"][-1]["snapshot"]["notify_routes"] == [
        "feishu:chat:oc_group_b"
    ]

    # Update 2: B -> C and turn notify_enabled off
    u2 = await company_svc.update_company_automation_notify(
        admin_principal,
        f"data:{job_key}",
        notify_enabled=False,
        notify_routes=["feishu:chat:oc_group_c"],
        expected_config_version=2,
    )
    assert u2["config_version"] == 3
    assert data_store.defs[job_key]["notify_enabled"] is False
    assert data_store.user_model_prefs[USER_ID]["dalton_notify_routes"][f"data:{job_key}"] == [
        "feishu:chat:oc_group_c"
    ]

    # Rollback v3 -> v2: restores both group B in PM prefs AND notify_enabled=True on task row
    rb = await system_jobs_mod.rollback_data_task_config(USER_ID, job_key)
    assert rb["ok"] is True
    assert rb["restored_from_version"] == 2
    assert data_store.defs[job_key]["notify_enabled"] is True
    assert data_store.user_model_prefs[USER_ID]["dalton_notify_routes"][f"data:{job_key}"] == [
        "feishu:chat:oc_group_b"
    ]

    # Next delivery eligibility check routes to group B
    allowed, _, targets = await notify_dispatch.evaluate_user_notify_eligibility(
        USER_ID,
        data_scheduler.build_data_task_notify_automation(job_key),
        resolve_enabled_fn=AsyncMock(return_value=True),
        resolve_overrides_fn=AsyncMock(return_value={}),
        resolve_targets_fn=AsyncMock(return_value=[]),
        resolve_routes_fn=AsyncMock(
            return_value=dict(data_store.user_model_prefs[USER_ID]["dalton_notify_routes"])
        ),
        is_admin_fn=AsyncMock(return_value=True),
    )
    assert allowed is True
    assert targets == ["feishu:chat:oc_group_b"]


@pytest.mark.asyncio
async def test_company_agent_rollback_requires_admin_only_when_notify_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 4: internal member can roll back non-notify fields on a company agent, but needs admin if notify changes."""
    aid = str(uuid4())
    base_snap = _company_agent_row(aid)["audit_history"][0]["snapshot"]

    # Case 1: v2 removed a group compared to v1 -> rolling back v2 -> v1 changes notify_routes
    row_notify_changed = _company_agent_row(aid)
    row_notify_changed["notify_routes"] = []
    row_notify_changed["config_version"] = 2
    row_notify_changed["active_version"] = 2
    row_notify_changed["audit_history"].append(
        {
            "version": 2,
            "prev_version": 1,
            "restored_from_version": None,
            "actor_user_id": "admin-1",
            "changed_at": "2026-11-02T00:00:00+00:00",
            "action": "update",
            "changes": {"notify_routes": {"old": ["feishu:chat:oc_old_group"], "new": []}},
            "snapshot": {**base_snap, "notify_routes": []},
        }
    )

    @asynccontextmanager
    async def _fake_conn(conn: Any = None):
        _ = conn
        yield _FakeAgentConn(_FakeAgentStore(row_notify_changed))

    monkeypatch.setattr(recycle_svc, "get_db_connection", _fake_conn)
    monkeypatch.setattr(
        "src.dalton.database.automation_recycle.lock_automation_for_recycle",
        AsyncMock(return_value=dict(row_notify_changed)),
    )
    monkeypatch.setattr(
        "src.dalton.access_tiers.get_user_tier",
        AsyncMock(side_effect=lambda uid: "admin" if uid == "admin-1" else "internal"),
    )
    monkeypatch.setattr(
        "src.dalton.services.team_model_catalog.service.assert_model_not_retired_under_lock",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "src.dalton.database.team_model_catalog.acquire_catalog_shared_lock",
        AsyncMock(),
    )

    with pytest.raises(HTTPException) as exc_info:
        await recycle_svc.rollback_automation(
            aid,
            actor_user_id="member-1",
            expected_config_version=2,
            target_version=1,
            owner_user_id=None,
            company=True,
        )
    assert exc_info.value.status_code == 403

    # Case 2: v2 only changed name (notify_enabled and notify_routes unchanged) -> internal member can roll back
    row_name_only = _company_agent_row(aid)
    row_name_only["name"] = "AI 行业日报（改名）"
    row_name_only["config_version"] = 2
    row_name_only["active_version"] = 2
    row_name_only["audit_history"].append(
        {
            "version": 2,
            "prev_version": 1,
            "restored_from_version": None,
            "actor_user_id": "member-1",
            "changed_at": "2026-11-02T00:00:00+00:00",
            "action": "update",
            "changes": {"name": {"old": "AI 行业日报", "new": "AI 行业日报（改名）"}},
            "snapshot": {**base_snap, "name": "AI 行业日报（改名）"},
        }
    )
    monkeypatch.setattr(
        "src.dalton.database.automation_recycle.lock_automation_for_recycle",
        AsyncMock(return_value=dict(row_name_only)),
    )
    monkeypatch.setattr(
        "src.dalton.database.automation_recycle.update_automation_recycle",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        recycle_svc,
        "_finish_agent",
        AsyncMock(return_value={"ok": True, "name": "AI 行业日报"}),
    )

    ok_res = await recycle_svc.rollback_automation(
        aid,
        actor_user_id="member-1",
        expected_config_version=2,
        target_version=1,
        owner_user_id=None,
        company=True,
    )
    assert ok_res == {"ok": True, "name": "AI 行业日报"}


@pytest.mark.asyncio
async def test_real_settlement_tool_only_placeholder_excerpt_skips_notify_empty_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 5a: real settle_by_run writes placeholder result_excerpt but skips notify with skipped/empty_content."""
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "1")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "1")
    monkeypatch.setattr("src.dalton.settings.is_strict_deliverable_text_enabled", lambda: True)
    monkeypatch.setattr("src.dalton.settings.is_failure_notice_enabled", lambda: False)
    monkeypatch.setattr(notify_dispatch, "notify_via_gateway_enabled", lambda: False)
    monkeypatch.setattr(
        "src.dalton.services.personal_integration_guard.is_thread_personal_private",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        "src.dalton.database.automation_recycle.automation_is_soft_deleted",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        "src.dalton.services.automation_subscription_fallback.get_execution_fallback_notice",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "src.dalton.database.channel_gateway.get_execution_agent_send_delivery_status",
        AsyncMock(
            return_value={
                "has_delivered_agent_send": False,
                "has_delivered_files_only": False,
                "has_delivered_text_agent_send": False,
                "delivered_text_delivery_keys": [],
            }
        ),
    )
    monkeypatch.setattr(
        settlement_svc,
        "read_run_answer",
        AsyncMock(return_value=RunAnswer(text=None, sent=None)),
    )
    monkeypatch.setattr(
        settlement_svc.WebhookClient,
        "fire_event",
        AsyncMock(return_value=None),
    )

    settled_record: dict[str, Any] = {}

    async def _fake_settle_execution(execution_id: str, **kwargs: Any) -> dict[str, Any]:
        settled_record.update(kwargs)
        return {
            "automation_execution_id": execution_id,
            "conversation_thread_id": kwargs.get("conversation_thread_id"),
            "conversation_response_id": kwargs.get("conversation_response_id"),
            "result_excerpt": kwargs.get("result_excerpt"),
            "settled_from": "running",
            "delivery": None,
            "delivery_result": None,
        }

    monkeypatch.setattr(settlement_svc.exec_db, "settle_execution", _fake_settle_execution)

    post_fn = AsyncMock(return_value={"ok": True})
    claim_fn = AsyncMock(return_value=True)
    mark_fn = AsyncMock()
    monkeypatch.setattr(notify_dispatch, "post_bridge_notify", post_fn)
    monkeypatch.setattr(notify_dispatch, "claim_target_delivery", claim_fn)
    monkeypatch.setattr(notify_dispatch, "mark_target_delivery", mark_fn)
    monkeypatch.setattr(
        notify_dispatch,
        "get_verdict_for_execution",
        AsyncMock(return_value=None),
    )

    real_on_settled = notify_dispatch.on_automation_settled

    async def _wired_on_settled(**kwargs: Any) -> bool:
        return await real_on_settled(
            **kwargs,
            claim_target_fn=claim_fn,
            mark_target_fn=mark_fn,
            post_notify_fn=post_fn,
            get_verdict_fn=AsyncMock(return_value=None),
        )

    monkeypatch.setattr(notify_dispatch, "on_automation_settled", _wired_on_settled)

    automation = {
        "automation_id": str(uuid4()),
        "user_id": "owner-1",
        "name": "常规工具任务",
        "trigger_type": "cron",
        "scope": "company",
        "notify_storage_mode": "task_row",
        "notify_enabled": True,
        "notify_routes": ["feishu:chat:oc_team"],
        "metadata": {},
    }
    outcome = await settlement_svc.settle_by_run(
        automation,
        execution_id=str(uuid4()),
        run_id=str(uuid4()),
        run={"status": "completed"},
        thread_id=str(uuid4()),
        workspace_id=str(uuid4()),
    )

    assert outcome == settlement_svc.Outcome.COMPLETED
    assert settled_record["result_excerpt"] == AUTOMATION_EMPTY_AFTER_TOOLS_SUMMARY
    post_fn.assert_not_awaited()
    claim_fn.assert_awaited_once()
    mark_fn.assert_awaited_once()
    assert mark_fn.await_args.kwargs["status"] == "skipped"
    assert mark_fn.await_args.kwargs["reason"] == "empty_content"
    assert mark_fn.await_args.kwargs["error_code"] == "empty_content"


@pytest.mark.asyncio
async def test_feishu_heading_only_text_skips_with_empty_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 5b: when Feishu card extraction produces no body (e.g. heading-only '## 结论'), Feishu target is skipped."""
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "1")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "1")
    monkeypatch.setattr(notify_dispatch, "notify_via_gateway_enabled", lambda: False)
    monkeypatch.setattr(
        "src.dalton.services.personal_integration_guard.is_thread_personal_private",
        AsyncMock(return_value=False),
    )

    post_fn = AsyncMock(return_value={"ok": True})
    claim_fn = AsyncMock(return_value=True)
    mark_fn = AsyncMock()

    sent = await notify_dispatch.on_automation_settled(
        automation={
            "automation_id": str(uuid4()),
            "user_id": "owner-1",
            "name": "仅标题输出任务",
            "scope": "company",
            "notify_storage_mode": "task_row",
            "notify_enabled": True,
            "notify_routes": ["feishu:chat:oc_team"],
            "metadata": {},
        },
        execution_id="exec-heading-only",
        final_text="## 结论",
        get_verdict_fn=AsyncMock(return_value=None),
        claim_target_fn=claim_fn,
        mark_target_fn=mark_fn,
        post_notify_fn=post_fn,
    )

    assert sent is False
    post_fn.assert_not_awaited()
    claim_fn.assert_awaited_once()
    mark_fn.assert_awaited_once()
    assert mark_fn.await_args.kwargs["status"] == "skipped"
    assert mark_fn.await_args.kwargs["reason"] == "empty_content"
    assert mark_fn.await_args.kwargs["error_code"] == "empty_content"


@pytest.mark.asyncio
async def test_company_report_submit_uses_locked_task_row_notify_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 3 #1: real submit_automation_report preserves task-row notify fields via lock_report_execution."""
    import json

    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "1")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "1")
    monkeypatch.setattr("src.dalton.settings.is_coverage_units_enabled", lambda: False)
    monkeypatch.setattr(
        "src.dalton.database.channel_gateway.get_user_tier",
        AsyncMock(return_value="admin"),
    )
    monkeypatch.setattr(
        "src.dalton.database.channel_gateway._verify_group_target_deliverable",
        AsyncMock(return_value=(True, None, "公司报告群")),
    )

    auto_id = str(uuid4())
    exec_id = str(uuid4())
    ws_id = str(uuid4())
    th_id = str(uuid4())
    rn_id = str(uuid4())
    target_group = "feishu:chat:oc_company_report_grp"
    report_profile = {
        "profile": "ai-finance-daily",
        "report_targets": [target_group],
        "failure_targets": [],
    }
    automation_row = {
        "automation_id": auto_id,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "workspace_id": ws_id,
        "name": "AI 行业日报",
        "metadata": {"report_profile": report_profile},
        "delivery_config": {},
        "scope": "company",
        "notify_storage_mode": "task_row",
        "notify_enabled": True,
        "notify_routes": [target_group],
    }
    execution_row = {
        "automation_execution_id": exec_id,
        "automation_id": auto_id,
        "status": "running",
        "conversation_thread_id": th_id,
        "conversation_response_id": rn_id,
        "coverage_unit_id": None,
        "coverage_unit_version": None,
        "execution_delivery": None,
        "execution_delivery_result": None,
    }
    stored_rows: list[dict[str, Any]] = []

    class _FakeReportCur:
        def __init__(self) -> None:
            self._one: Any = None
            self._rows: list[dict[str, Any]] = []

        async def __aenter__(self) -> _FakeReportCur:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def execute(self, sql: str, params: Any = None) -> None:
            norm = " ".join(sql.split())
            self._one = None
            self._rows = []
            if "pg_advisory_xact_lock" in norm:
                return
            if "SELECT automation_id::text AS automation_id FROM automation_executions" in norm:
                self._one = {"automation_id": auto_id}
            elif "FROM automations" in norm and "FOR UPDATE" in norm:
                self._one = dict(automation_row)
            elif "FROM automation_executions" in norm and "FOR UPDATE" in norm:
                self._one = dict(execution_row)
            elif "INSERT INTO dalton_notify_deliveries" in norm:
                did, eid, aid, uid, ch, tgt, pjson = params
                stored_rows.append(
                    {
                        "delivery_id": str(did),
                        "execution_id": str(eid),
                        "automation_id": str(aid),
                        "user_id": str(uid),
                        "channel": str(ch),
                        "target": str(tgt),
                        "status": "pending",
                        "attempt_count": 0,
                        "error_code": None,
                        "payload_json": json.loads(pjson),
                    }
                )
            elif "FROM dalton_notify_deliveries" in norm and "payload_json->>'report_run_id' <>" in norm:
                self._one = None
            elif "FROM dalton_notify_deliveries" in norm:
                self._rows = list(stored_rows)

        async def fetchone(self) -> Any:
            return self._one

        async def fetchall(self) -> list[dict[str, Any]]:
            return list(self._rows)

    class _FakeReportConn:
        def cursor(self, **_kw: Any) -> _FakeReportCur:
            return _FakeReportCur()

        @asynccontextmanager
        async def transaction(self):
            yield

    @asynccontextmanager
    async def _fake_conn(_conn: Any = None):
        yield _FakeReportConn()

    monkeypatch.setattr(reports_db, "get_db_connection", _fake_conn)

    sample_card = {
        "schema": "2.0",
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": "AI 日报"}},
        "body": {
            "elements": [
                {"tag": "markdown", "content": "**核心结论**\n算力需求持续超预期。"}
            ]
        },
    }

    # Company system account has NO legacy preference routes/targets and prefs switch OFF:
    # real submit_automation_report must still authorize using the locked task row's notify config.
    resolve_enabled = AsyncMock(return_value=False)
    resolve_routes = AsyncMock(return_value={})
    res = await reports_db.submit_automation_report(
        user_id=COMPANY_SYSTEM_USER_ID,
        workspace_id=ws_id,
        thread_id=th_id,
        run_id=rn_id,
        automation_id=auto_id,
        execution_id=exec_id,
        report_run_id="ai-finance-daily:2026-12-02",
        material="yes",
        cards=[sample_card],
        resolve_enabled_fn=resolve_enabled,
        resolve_overrides_fn=AsyncMock(return_value={}),
        resolve_targets_fn=AsyncMock(return_value=[]),
        resolve_routes_fn=resolve_routes,
        is_admin_fn=AsyncMock(return_value=True),
    )

    assert res["ok"] is True, res
    assert res["created"] is True
    assert res["targets"] == [target_group]
    assert len(stored_rows) == 1
    assert stored_rows[0]["target"] == target_group
    resolve_enabled.assert_not_awaited()
    resolve_routes.assert_not_awaited()

    # Flipping notify_enabled=False on the locked task row rejects a new submit via task-row config
    stored_rows.clear()
    automation_row["notify_enabled"] = False
    res_off = await reports_db.submit_automation_report(
        user_id=COMPANY_SYSTEM_USER_ID,
        workspace_id=ws_id,
        thread_id=th_id,
        run_id=rn_id,
        automation_id=auto_id,
        execution_id=exec_id,
        report_run_id="ai-finance-daily:2026-12-03",
        material="yes",
        cards=[sample_card],
        resolve_enabled_fn=AsyncMock(return_value=True),
        resolve_overrides_fn=AsyncMock(return_value={}),
        resolve_targets_fn=AsyncMock(return_value=[]),
        resolve_routes_fn=AsyncMock(return_value={f"automation:{auto_id}": [target_group]}),
        is_admin_fn=AsyncMock(return_value=True),
    )
    assert res_off["ok"] is False
    assert res_off["code"] == "toggle_off"
    assert stored_rows == []


@pytest.mark.asyncio
async def test_legacy_script_schedule_edit_then_notify_off_then_rollback_preserves_group_a(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 3 #2: legacy script schedule edit (null routes) -> notify off -> rollback restores switch without wiping group A."""
    from src.dalton.autonomy import system_jobs as system_jobs_mod
    from src.dalton.services import company_script_writes as script_writes
    from src.server.models.automation import CompanyScriptUpdate
    from tests.unit.dalton.test_system_jobs import (
        USER_ID,
        _InMemoryAutomationsStore,
        _InMemoryDataTaskStore,
        _wire_store,
    )

    store = _InMemoryAutomationsStore()
    _wire_store(monkeypatch, store)
    data_store = _InMemoryDataTaskStore()
    data_store.wire(monkeypatch, {USER_ID: "admin", "internal-a": "internal"})
    monkeypatch.setattr(
        system_jobs_mod,
        "_call_host_bridge",
        AsyncMock(return_value=(200, {"ok": True, "jobs": []})),
    )
    job_key = next(iter(system_jobs_mod._get_data_tasks_manifest_map()))

    data_store.defs[job_key] = {
        "job_key": job_key,
        "enabled": True,
        "paused_by_user": False,
        "notify_enabled": True,
        "notify_routes": None,
        "notify_storage_mode": "legacy",
        "migration_state": {},
        "config_version": 1,
        "active_version": 1,
        "cron_expr": "0 8 * * *",
        "timezone": "Asia/Shanghai",
        "deleted_at": None,
        "consecutive_failures": 0,
        "updated_by": USER_ID,
        "updated_at": "2026-11-08T00:00:00+00:00",
        "audit_history": [
            {
                "version": 1,
                "prev_version": None,
                "action": "seed",
                "snapshot": {
                    "enabled": True,
                    "notify_routes": [],
                    "cron_expr": "0 8 * * *",
                    "timezone": "Asia/Shanghai",
                },
            }
        ],
    }
    data_store.user_model_prefs[USER_ID]["dalton_notify_routes"] = {
        f"data:{job_key}": ["feishu:chat:oc_group_a"]
    }

    async def _fake_lock_script(jk: str, *, conn: Any = None) -> dict[str, Any] | None:
        _ = conn
        row = data_store.defs.get(jk)
        return dict(row) if row is not None else None

    async def _fake_update_locked_script(
        jk: str,
        *,
        enabled: bool,
        paused_by_user: bool,
        cron_expr: str,
        timezone: str,
        config_version: int,
        active_version: int,
        updated_by: str,
        audit_history: list[dict[str, Any]],
        expected_config_version: int,
        conn: Any = None,
    ) -> bool:
        _ = conn
        row = data_store.defs[jk]
        if int(row["config_version"]) != int(expected_config_version):
            return False
        row["enabled"] = bool(enabled)
        row["paused_by_user"] = bool(paused_by_user)
        row["cron_expr"] = cron_expr
        row["timezone"] = timezone
        row["config_version"] = int(config_version)
        row["active_version"] = int(active_version)
        row["updated_by"] = updated_by
        row["audit_history"] = [dict(x) for x in audit_history]
        return True

    class _CompatCursor:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self.rowcount = 1

        async def execute(self, sql: str, params: Any = None) -> None:
            q = " ".join(sql.split())
            if (
                q.startswith("UPDATE dalton_data_task_defs")
                and "SET notify_enabled = %s, config_version = %s" in q
            ):
                new_en, new_ver, new_act, upd_by, hist, jk, cur_ver = params
                row = data_store.defs[str(jk)]
                if int(row["config_version"]) == int(cur_ver):
                    row["notify_enabled"] = bool(new_en)
                    row["config_version"] = int(new_ver)
                    row["active_version"] = int(new_act)
                    row["updated_by"] = upd_by
                    row["audit_history"] = [dict(x) for x in getattr(hist, "obj", hist)]
                    self.rowcount = 1
                else:
                    self.rowcount = 0
                return
            await self._inner.execute(sql, params)
            self.rowcount = getattr(self._inner, "rowcount", 1)

        async def fetchone(self) -> Any:
            return await self._inner.fetchone()

        async def fetchall(self) -> Any:
            return await self._inner.fetchall()

    class _CompatConn:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def transaction(self) -> Any:
            return self._inner.transaction()

        @asynccontextmanager
        async def cursor(self, row_factory: Any = None):
            async with self._inner.cursor(row_factory=row_factory) as cur:
                yield _CompatCursor(cur)

    @asynccontextmanager
    async def _compat_connect(conn: Any = None):
        _ = conn
        yield _CompatConn(data_store.conn)

    monkeypatch.setattr("src.server.database.pool.get_db_connection", _compat_connect)
    monkeypatch.setattr(
        "src.dalton.database.company_data_tasks.get_db_connection",
        _compat_connect,
    )
    monkeypatch.setattr(
        "src.dalton.database.company_data_tasks.lock_script_def_for_update",
        _fake_lock_script,
    )
    monkeypatch.setattr(
        "src.dalton.database.company_data_tasks.update_locked_script_def",
        _fake_update_locked_script,
    )
    monkeypatch.setattr(
        "src.dalton.database.company_data_tasks.cancel_queued_script_runs",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        script_writes,
        "require_company_scope_read_access",
        AsyncMock(),
    )
    monkeypatch.setattr(
        script_writes,
        "get_script_automation",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "src.server.database.user.invalidate_user_prefs_cache",
        AsyncMock(),
    )

    admin_principal = Principal(user_id=USER_ID, auth="jwt", computer_id=None)

    # Step 1: Schedule change (v1 -> v2) writes notify_routes=None, notify_enabled=True
    await script_writes.update_company_script(
        admin_principal,
        job_key,
        CompanyScriptUpdate.model_validate(
            {"cron_expression": "30 9 * * *", "expected_config_version": 1}
        ),
    )
    assert data_store.defs[job_key]["config_version"] == 2
    assert data_store.defs[job_key]["audit_history"][-1]["snapshot"]["notify_routes"] is None
    assert data_store.defs[job_key]["audit_history"][-1]["snapshot"]["notify_enabled"] is True

    # Step 2: Turn off notify (v2 -> v3)
    u3 = await company_svc.update_company_automation_notify(
        admin_principal,
        f"data:{job_key}",
        notify_enabled=False,
        expected_config_version=2,
    )
    assert u3["config_version"] == 3
    assert data_store.defs[job_key]["notify_enabled"] is False

    # Step 3: Rollback v3 -> v2 (schedule-change version with null notify_routes)
    rb = await system_jobs_mod.rollback_data_task_config(USER_ID, job_key)
    assert rb["ok"] is True
    assert rb["restored_from_version"] == 2
    assert data_store.defs[job_key]["notify_enabled"] is True
    assert data_store.user_model_prefs[USER_ID]["dalton_notify_routes"][f"data:{job_key}"] == [
        "feishu:chat:oc_group_a"
    ]
    assert rb["job"]["notify_routes"] == ["feishu:chat:oc_group_a"]

    # Group A still receives notifications
    allowed, _, targets = await notify_dispatch.evaluate_user_notify_eligibility(
        USER_ID,
        data_scheduler.build_data_task_notify_automation(job_key),
        resolve_enabled_fn=AsyncMock(return_value=True),
        resolve_overrides_fn=AsyncMock(return_value={}),
        resolve_targets_fn=AsyncMock(return_value=[]),
        resolve_routes_fn=AsyncMock(
            return_value=dict(data_store.user_model_prefs[USER_ID]["dalton_notify_routes"])
        ),
        is_admin_fn=AsyncMock(return_value=True),
    )
    assert allowed is True
    assert targets == ["feishu:chat:oc_group_a"]

    # Bonus check: inherited legacy route (absent key in PM prefs) vs explicit [] in seed snapshot:
    # internal member must NOT be allowed to roll back into explicit [] and truncate inherited routes;
    # admin rolling back to seed without notify_enabled keeps current notify_enabled.
    del data_store.user_model_prefs[USER_ID]["dalton_notify_routes"][f"data:{job_key}"]
    data_store.defs[job_key]["notify_enabled"] = False
    with pytest.raises(PermissionError, match="管理员"):
        await system_jobs_mod.rollback_data_task_config("internal-a", job_key)
    assert f"data:{job_key}" not in data_store.user_model_prefs[USER_ID]["dalton_notify_routes"]

    rb_seed = await system_jobs_mod.rollback_data_task_config(USER_ID, job_key)
    assert rb_seed["restored_from_version"] == 1
    assert data_store.defs[job_key]["notify_enabled"] is False


@pytest.mark.asyncio
async def test_price_move_verdict_without_summary_still_delivers_all_channels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 3 #3: price_move with THESIS_STRENGTHENED and empty summary delivers to Feishu, Discord, and Weixin."""
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "1")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "1")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "1")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_WEIXIN", "1")
    monkeypatch.setattr(notify_dispatch, "notify_via_gateway_enabled", lambda: False)
    monkeypatch.setattr(
        "src.dalton.services.personal_integration_guard.is_thread_personal_private",
        AsyncMock(return_value=False),
    )

    feishu_tgt = "feishu:chat:oc_pm_alert"
    discord_tgt = "discord:user:123456789012345678"
    weixin_tgt = "weixin:user:wx_pm_001"

    dispatched: list[tuple[list[str], str, dict[str, Any] | None]] = []
    gateway_payloads: dict[str, dict[str, Any]] = {}

    class _ClaimRes(tuple):
        delivery_id: str

        def __new__(cls, claimed: bool, attempt: int, delivery_id: str) -> _ClaimRes:
            obj = super().__new__(cls, (claimed, attempt))
            obj.delivery_id = delivery_id
            return obj

    async def _fake_claim_with_attempt(
        _eid: str,
        _ch: str,
        tgt: str,
        *,
        payload: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> _ClaimRes:
        did = f"deliv-{tgt}"
        gateway_payloads[did] = dict(payload or {})
        return _ClaimRes(True, 1, did)

    async def _fake_post(
        targets: list[str],
        text: str,
        *,
        card: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        dispatched.append((list(targets), text, card))
        return {"ok": True, "results": [{"target": t, "ok": True} for t in targets]}

    async def _fake_gateway_post(
        delivery_id: str,
        *,
        target: str = "",
        **_kwargs: Any,
    ) -> dict[str, Any]:
        rec = gateway_payloads.get(delivery_id, {})
        dispatched.append(([target], str(rec.get("text") or ""), rec.get("card")))
        return {"ok": True, "results": [{"target": target, "ok": True}]}

    monkeypatch.setattr(
        notify_dispatch,
        "claim_target_delivery_with_attempt",
        _fake_claim_with_attempt,
    )
    monkeypatch.setattr(
        notify_dispatch,
        "post_automation_gateway_notify",
        _fake_gateway_post,
    )

    mark_fn = AsyncMock()
    sent = await notify_dispatch.on_automation_settled(
        automation={
            "automation_id": str(uuid4()),
            "user_id": "owner-1",
            "name": "NVDA · 价格异动",
            "trigger_type": "price_move",
            "scope": "company",
            "notify_storage_mode": "task_row",
            "notify_enabled": True,
            "notify_routes": [feishu_tgt, discord_tgt, weixin_tgt],
            "metadata": {"dalton_category": "price_move"},
        },
        execution_id="exec-price-move-verdict-only",
        final_text="",
        get_verdict_fn=AsyncMock(return_value={"word": "THESIS_STRENGTHENED"}),
        claim_target_fn=AsyncMock(return_value=True),
        mark_target_fn=mark_fn,
        post_notify_fn=_fake_post,
    )

    assert sent is True
    sent_targets = [t for batch, _, _ in dispatched for t in batch]
    assert set(sent_targets) == {feishu_tgt, discord_tgt, weixin_tgt}
    for _, text, card in dispatched:
        assert "结论：原看法增强" in text
        assert card is not None
        assert "结论：原看法增强" in card["header"]["subtitle"]["content"]
    for call in mark_fn.await_args_list:
        assert call.kwargs.get("reason") != "empty_content"
