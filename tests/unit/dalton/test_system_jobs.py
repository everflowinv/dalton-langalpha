"""Unit tests for unified Dalton system jobs management (`src/dalton/autonomy/system_jobs.py`)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import AsyncConnection

import scripts.dalton.researchdata_bridge as bridge_mod
import src.dalton.autonomy.preflight as preflight_mod
import src.dalton.autonomy.schedule as schedule_mod
import src.dalton.autonomy.system_jobs as system_jobs_mod
import src.dalton.autonomy.tracking as tracking_mod
import src.dalton.data_map.health as health_mod
import src.dalton.database.watch as watch_db
import src.server.database.automation as auto_db
import src.server.database.workspace as ws_db
from src.dalton.app import dalton_router
from src.dalton.tools.director_tools import build_director_tools
from src.server.utils.api import get_current_user_id


@pytest.fixture(autouse=True)
def _empty_coverage_roster(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tier lookups read the per-user coverage roster; these tests' fake
    connections are not a coverage store, so every ticker resolves as not on
    the roster (watch) unless a test patches its own tiers."""
    from src.dalton.coverage import get_user_tier as real_get_user_tier

    monkeypatch.setattr(
        tracking_mod,
        "get_user_tier",
        create_autospec(real_get_user_tier, return_value=None),
    )

USER_ID = "local-dev-user"
WS_NVDA = "11111111-1111-1111-1111-111111111111"
WS_HOME = "99999999-9999-9999-9999-999999999999"


def _make_tx_lock_conn() -> Any:
    """Build a spec'd ``AsyncConnection`` double with a serialized async ``transaction()`` context manager."""
    conn = create_autospec(AsyncConnection, instance=True)
    tx_lock = asyncio.Lock()

    @asynccontextmanager
    async def _tx_cm(*args: Any, **kwargs: Any):
        async with tx_lock:
            yield conn

    conn.transaction.side_effect = _tx_cm
    return conn


class _InMemoryAutomationsStore:
    """In-memory automations store wired via ``create_autospec`` to real ``auto_db`` signatures."""

    def __init__(self, initial_rows: list[dict[str, Any]] | None = None) -> None:
        self.rows: list[dict[str, Any]] = [dict(r) for r in (initial_rows or [])]
        self._seq = len(self.rows) + 1
        self.lock_conn = _make_tx_lock_conn()
        self.observed_conns: dict[str, list[Any]] = {
            "lock": [],
            "list_all": [],
            "create": [],
            "update": [],
        }

    async def list_automations(
        self,
        user_id: str,
        *,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
        computer_id: str | None = None,
        include_deleted: bool = False,
    ) -> tuple[list[dict[str, Any]], int]:
        del computer_id
        filtered = [
            dict(r)
            for r in self.rows
            if r.get("user_id", user_id) == user_id
            and (status is None or r.get("status") == status)
            and ((r.get("deleted_at") is not None) == include_deleted)
        ]
        return filtered[offset : offset + limit], len(filtered)

    async def list_all_automations(
        self,
        user_id: str,
        *,
        conn: Any = None,
    ) -> list[dict[str, Any]]:
        self.observed_conns["list_all"].append(conn)
        await asyncio.sleep(0)
        return [
            dict(r)
            for r in self.rows
            if r.get("user_id", user_id) == user_id
        ]

    async def create_automation(
        self,
        user_id: str,
        name: str,
        trigger_type: str,
        instruction: str,
        *,
        file_name: str | None = None,
        description: str | None = None,
        cron_expression: str | None = None,
        timezone: str = "UTC",
        trigger_config: dict[str, Any] | None = None,
        next_run_at: Any = None,
        workspace_id: str | None = None,
        llm_model: str | None = None,
        reasoning_effort: str | None = None,
        additional_context: list[dict[str, Any]] | None = None,
        thread_strategy: str = "new",
        conversation_thread_id: str | None = None,
        max_failures: int = 3,
        delivery_config: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        status: str = "active",
        scope: str | None = None,
        created_by: str | None = None,
        conn: Any = None,
    ) -> dict[str, Any]:
        self.observed_conns["create"].append(conn)
        await asyncio.sleep(0)
        auto_id = f"00000000-0000-0000-0000-{self._seq:012d}"
        self._seq += 1
        row = {
            "automation_id": auto_id,
            "user_id": user_id,
            "name": name,
            "file_name": file_name or f"{name}.json",
            "description": description,
            "trigger_type": trigger_type,
            "cron_expression": cron_expression,
            "timezone": timezone,
            "trigger_config": dict(trigger_config or {}),
            "next_run_at": next_run_at,
            "last_run_at": None,
            "instruction": instruction,
            "workspace_id": workspace_id,
            "llm_model": llm_model,
            "reasoning_effort": reasoning_effort,
            "additional_context": additional_context,
            "thread_strategy": thread_strategy,
            "conversation_thread_id": conversation_thread_id,
            "status": status or "active",
            "max_failures": max_failures,
            "failure_count": 0,
            "disable_reason": None,
            "delivery_config": dict(delivery_config or {}),
            "metadata": dict(metadata or {}),
            "scope": scope,
            "created_by": created_by or user_id,
        }
        self.rows.append(row)
        return dict(row)

    async def update_automation(
        self,
        automation_id: str,
        user_id: str,
        *,
        conn: Any = None,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        self.observed_conns["update"].append(conn)
        await asyncio.sleep(0)
        for r in self.rows:
            if str(r.get("automation_id")) == str(automation_id) and r.get("user_id", user_id) == user_id:
                for k, v in kwargs.items():
                    r[k] = v
                return dict(r)
        return None


def _wire_store(monkeypatch: pytest.MonkeyPatch, store: _InMemoryAutomationsStore) -> None:
    from src.dalton.database import coverage_units as cu_db

    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    monkeypatch.setenv("DALTON_PM_USER_IDS", USER_ID)
    monkeypatch.setattr(
        cu_db,
        "get_active_unit_by_workspace",
        create_autospec(cu_db.get_active_unit_by_workspace, return_value=None),
    )

    @asynccontextmanager
    async def _fake_get_db_conn():
        yield store.lock_conn

    async def _fake_lock_user(uid: str, *, conn: Any = None) -> None:
        store.observed_conns["lock"].append(conn)

    monkeypatch.setattr(
        schedule_mod,
        "get_db_connection",
        create_autospec(schedule_mod.get_db_connection, side_effect=_fake_get_db_conn),
    )
    # The in-memory automation store has no SQL cursor; keep schedule on its non-SQL path.
    monkeypatch.setattr(
        schedule_mod,
        "_conn_supports_sql_locks",
        create_autospec(schedule_mod._conn_supports_sql_locks, return_value=False),
    )
    monkeypatch.setattr(
        auto_db,
        "lock_user_automations",
        create_autospec(auto_db.lock_user_automations, side_effect=_fake_lock_user),
    )
    monkeypatch.setattr(
        auto_db,
        "list_automations",
        create_autospec(auto_db.list_automations, side_effect=store.list_automations),
    )
    monkeypatch.setattr(
        auto_db,
        "list_all_automations",
        create_autospec(auto_db.list_all_automations, side_effect=store.list_all_automations),
    )
    monkeypatch.setattr(
        auto_db,
        "create_automation",
        create_autospec(auto_db.create_automation, side_effect=store.create_automation),
    )
    monkeypatch.setattr(
        auto_db,
        "update_automation",
        create_autospec(auto_db.update_automation, side_effect=store.update_automation),
    )

    async def _fake_resolve_home(user_id: str) -> str:
        return WS_HOME

    monkeypatch.setattr(
        schedule_mod,
        "resolve_caller_home_workspace_id",
        create_autospec(schedule_mod.resolve_caller_home_workspace_id, side_effect=_fake_resolve_home),
    )

    async def _fake_get_workspace(workspace_id: str, *, conn: Any = None) -> dict[str, Any] | None:
        if str(workspace_id) == WS_NVDA:
            return {
                "workspace_id": WS_NVDA,
                "user_id": USER_ID,
                "name": "NVDA",
                "status": "running",
                "metadata": {"ticker": "NVDA"},
            }
        if str(workspace_id) == WS_HOME:
            return {
                "workspace_id": WS_HOME,
                "user_id": USER_ID,
                "name": "Home",
                "status": "running",
                "is_home": True,
                "metadata": {"is_home": True},
            }
        return None

    monkeypatch.setattr(
        ws_db,
        "get_workspace",
        create_autospec(ws_db.get_workspace, side_effect=_fake_get_workspace),
    )
    monkeypatch.setattr(
        system_jobs_mod,
        "_discover_company_workspaces",
        create_autospec(
            system_jobs_mod._discover_company_workspaces,
            return_value=[WS_NVDA],
        ),
    )
    monkeypatch.setattr(
        tracking_mod,
        "resolve_workspace_id_by_ticker",
        create_autospec(
            tracking_mod.resolve_workspace_id_by_ticker,
            side_effect=lambda ticker, user_id: WS_NVDA if str(ticker).upper() == "NVDA" else None,
        ),
    )
    monkeypatch.setattr(
        system_jobs_mod,
        "resolve_workspace_id_by_ticker",
        create_autospec(
            system_jobs_mod.resolve_workspace_id_by_ticker,
            side_effect=lambda ticker, user_id: WS_NVDA if str(ticker).upper() == "NVDA" else None,
        ),
    )


@pytest.mark.asyncio
async def test_manifest_includes_four_scopes_and_derives_statuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1. Manifest contains all 4 scopes (company, home, host, ops) with accurate status derivation."""
    store = _InMemoryAutomationsStore()
    _wire_store(monkeypatch, store)

    # Enable NVDA tracking -> company status should be "on"
    await tracking_mod.enable_tracking(USER_ID, WS_NVDA)

    # Enable one Home job (`dalton-data-health`) -> "on"; others remain "off"
    await system_jobs_mod.toggle_system_job(USER_ID, "dalton-data-health", enabled=True)

    async def _fake_bridge(
        method: str, path: str, *, timeout_s: float = 8.0
    ) -> tuple[int, dict[str, Any] | None]:
        if path == "/jobs/ops":
            return 200, {
                "ok": True,
                "jobs": [
                    {
                        "key": "ops-db-backup",
                        "kind": "ops_db_backup",
                        "scope": "ops",
                        "status": "on",
                        "last_run_at": "2026-10-23T03:00:00+08:00",
                        "last_result": "正常 (exit 0)",
                        "next_run_at": None,
                        "can_toggle": False,
                        "can_run_now": False,
                    }
                ],
            }
        return 404, None

    monkeypatch.setenv("DALTON_OPS_JOBS_VIA_BRIDGE", "true")
    monkeypatch.setattr(
        system_jobs_mod,
        "_call_host_bridge",
        create_autospec(system_jobs_mod._call_host_bridge, side_effect=_fake_bridge),
    )

    manifest = await system_jobs_mod.list_system_jobs(USER_ID)
    assert manifest["ok"] is True
    assert manifest["groups"]["host"] == []
    jobs = manifest["jobs"]
    scopes_present = {j["scope"] for j in jobs}
    assert scopes_present == {"company", "home", "ops", "data"}

    required_fields = {
        "key",
        "kind",
        "scope",
        "status",
        "last_run_at",
        "last_result",
        "next_run_at",
        "can_toggle",
        "can_run_now",
    }
    for j in jobs:
        assert required_fields.issubset(j.keys()), f"Missing fields in {j}"
        assert j["status"] in ("on", "off", "partial", "unknown")

    nvda_job = next(j for j in jobs if j["key"] == "company:NVDA")
    assert nvda_job["status"] == "on"
    assert nvda_job["can_toggle"] is True
    assert nvda_job["can_run_now"] is True

    # Pause one of NVDA's 4 tasks -> company status becomes "partial"
    nvda_watch = next(r for r in store.rows if r["name"] == "dalton-nvda-watch")
    await store.update_automation(nvda_watch["automation_id"], USER_ID, status="paused")
    manifest_partial = await system_jobs_mod.list_system_jobs(USER_ID)
    nvda_partial = next(j for j in manifest_partial["jobs"] if j["key"] == "company:NVDA")
    assert nvda_partial["status"] == "partial"

    health_job = next(j for j in jobs if j["key"] == "dalton-data-health")
    assert health_job["scope"] == "home"
    assert health_job["status"] == "on"

    cal_job = next(j for j in jobs if j["key"] == "dalton-earnings-calendar")
    assert cal_job["scope"] == "home"
    assert cal_job["status"] == "off"

    ops_backup = next(j for j in jobs if j["key"] == "ops-db-backup")
    assert ops_backup["scope"] == "ops"
    assert ops_backup["status"] == "on"
    assert ops_backup["can_toggle"] is False
    assert ops_backup["can_run_now"] is False


@pytest.mark.asyncio
async def test_home_global_jobs_enable_pause_resume_and_paused_by_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2. Home global jobs support enable, pause (writing paused_by_user), and resume."""
    store = _InMemoryAutomationsStore()
    _wire_store(monkeypatch, store)

    # Enable dalton-director-daily
    res_on = await system_jobs_mod.toggle_system_job(
        USER_ID, "dalton-director-daily", enabled=True
    )
    assert res_on["job"]["status"] == "on"
    assert res_on["job"]["next_run_at"] is not None

    # Pause dalton-director-daily -> status == "off", metadata.paused_by_user is True
    res_off = await system_jobs_mod.toggle_system_job(
        USER_ID, "dalton-director-daily", enabled=False
    )
    assert res_off["job"]["status"] == "off"
    assert res_off["job"]["paused_by_user"] is True
    stored_row = next(r for r in store.rows if r["name"] == "dalton-director-daily")
    assert stored_row["status"] == "paused"
    assert stored_row["metadata"].get("paused_by_user") is True

    # Non-forced auto-enable respects paused_by_user
    await system_jobs_mod.toggle_system_job(
        USER_ID,
        "dalton-director-daily",
        enabled=True,
        force=False,
        respect_user_pause=True,
    )
    still_paused = next(r for r in store.rows if r["name"] == "dalton-director-daily")
    assert still_paused["status"] == "paused"

    # Explicit user resume clears paused_by_user and restores active status
    res_resumed = await system_jobs_mod.toggle_system_job(
        USER_ID,
        "dalton-director-daily",
        enabled=True,
        force=True,
    )
    assert res_resumed["job"]["status"] == "on"
    assert res_resumed["job"]["paused_by_user"] is False
    resumed_row = next(r for r in store.rows if r["name"] == "dalton-director-daily")
    assert resumed_row["status"] == "active"
    assert "paused_by_user" not in resumed_row["metadata"]




@pytest.mark.asyncio
async def test_data_health_preflight_runs_health_checks_and_skips_wake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4. `dalton-data-health` runs `run_all_health_checks` during preflight and finishes with skip (should_wake=False)."""
    mock_health = create_autospec(
        health_mod.run_all_health_checks,
        return_value={
            "ok": True,
            "checked_count": 12,
            "available_count": 11,
            "unavailable_count": 1,
            "results": [],
        },
    )
    monkeypatch.setattr(health_mod, "run_all_health_checks", mock_health)
    monkeypatch.setattr(
        watch_db,
        "insert_preflight_log",
        create_autospec(watch_db.insert_preflight_log, return_value=None),
    )
    monkeypatch.setattr(
        preflight_mod,
        "verify_workspace_access",
        create_autospec(
            preflight_mod.verify_workspace_access,
            return_value={"workspace_id": WS_HOME, "user_id": USER_ID},
        ),
    )

    automation = {
        "automation_id": "00000000-0000-0000-0000-000000000100",
        "user_id": USER_ID,
        "workspace_id": WS_HOME,
        "name": "dalton-data-health",
        "trigger_type": "cron",
        "cron_expression": "0 7 * * *",
        "metadata": {"dalton_managed": True, "dalton_kind": "data_health"},
    }
    res = await preflight_mod.preflight_check(automation, "exec-data-health-001")
    assert res.should_wake is False
    assert res.decision == "skip"
    assert res.skip is True
    assert "11/12" in (res.reason or "")
    mock_health.assert_called_once_with(persist=True)


@pytest.mark.asyncio
async def test_ops_jobs_fallback_to_unknown_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """5. When host bridge fails or is unreachable, ops jobs return status='unknown' without raising."""
    store = _InMemoryAutomationsStore()
    _wire_store(monkeypatch, store)

    async def _failing_bridge(
        method: str, path: str, *, timeout_s: float = 8.0
    ) -> tuple[int, dict[str, Any] | None]:
        raise RuntimeError("bridge connection refused")

    monkeypatch.setenv("DALTON_OPS_JOBS_VIA_BRIDGE", "true")
    monkeypatch.setattr(
        system_jobs_mod,
        "_call_host_bridge",
        create_autospec(system_jobs_mod._call_host_bridge, side_effect=_failing_bridge),
    )

    manifest = await system_jobs_mod.list_system_jobs(USER_ID)
    assert manifest["ok"] is True
    ops_jobs = [j for j in manifest["jobs"] if j["scope"] == "ops"]
    assert [j["key"] for j in ops_jobs] == ["ops-db-backup", "ops-backend-watchdog"]
    for item in ops_jobs:
        assert item["status"] == "unknown"
        assert item["can_toggle"] is False
        assert item["can_run_now"] is False


@pytest.mark.asyncio
async def test_permission_boundaries_for_analyst_ops_and_non_pm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """6. Permission boundaries: company analyst cannot touch Home/host/other company jobs; nobody can toggle ops jobs; non-PM cannot mutate Home/host via HTTP."""
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    monkeypatch.setenv("DALTON_PM_USER_IDS", USER_ID)
    store = _InMemoryAutomationsStore()
    _wire_store(monkeypatch, store)

    analyst_tools = {t.name: t for t in build_director_tools(role="analyst")}
    cos_tools = {t.name: t for t in build_director_tools(role="chief_of_staff")}

    analyst_sys_tool = analyst_tools["dalton_system_jobs"]
    cos_sys_tool = cos_tools["dalton_system_jobs"]

    analyst_cfg = {"configurable": {"user_id": USER_ID, "workspace_id": WS_NVDA}}
    cos_cfg = {"configurable": {"user_id": USER_ID, "workspace_id": "home"}}

    # Analyst refused on Home job
    out_home = json.loads(
        await analyst_sys_tool.ainvoke(
            {"action": "enable", "key": "dalton-data-health"},
            config=analyst_cfg,
        )
    )
    assert out_home["ok"] is False
    assert out_home["error"] == "forbidden_scope"

    # Analyst refused on another company's job
    out_other_co = json.loads(
        await analyst_sys_tool.ainvoke(
            {"action": "enable", "key": "company:GOOGL"},
            config=analyst_cfg,
        )
    )
    assert out_other_co["ok"] is False
    assert out_other_co["error"] == "forbidden_workspace"

    # Analyst can enable their own company's tracking via dalton_system_jobs
    out_own_co = json.loads(
        await analyst_sys_tool.ainvoke(
            {"action": "enable", "key": "company:NVDA"},
            config=analyst_cfg,
        )
    )
    assert out_own_co["ok"] is True
    assert out_own_co["status"] == "enabled"

    # Chief of Staff refused when trying to toggle or run ops job
    out_cos_ops = json.loads(
        await cos_sys_tool.ainvoke(
            {"action": "enable", "key": "ops-db-backup"},
            config=cos_cfg,
        )
    )
    assert out_cos_ops["ok"] is False
    assert out_cos_ops["error"] == "ops_readonly"

    # HTTP Router: non-PM user gets 403 on Home/host mutations, and PM gets 403 on ops mutations
    app = FastAPI()
    current_uid = {"uid": "non-pm-member"}
    app.dependency_overrides[get_current_user_id] = lambda: current_uid["uid"]
    app.include_router(dalton_router)
    http_client = TestClient(app, raise_server_exceptions=False)

    r_home_non_pm = http_client.post(
        "/api/v1/dalton/system-jobs/dalton-data-health",
        json={"enabled": True},
    )
    assert r_home_non_pm.status_code == 403

    current_uid["uid"] = USER_ID  # PM user
    r_ops_pm = http_client.post(
        "/api/v1/dalton/system-jobs/ops-db-backup",
        json={"enabled": False},
    )
    assert r_ops_pm.status_code == 403

    # Verify Chief of Staff `run_now` states asynchronous execution and where to check results
    monkeypatch.setattr(
        system_jobs_mod,
        "_trigger_automation_row_async",
        create_autospec(
            system_jobs_mod._trigger_automation_row_async,
            return_value={
                "execution_id": "exec-now-123",
                "automation_id": "00000000-0000-0000-0000-000000000001",
                "status": "triggered",
            },
        ),
    )
    out_run_now = json.loads(
        await cos_sys_tool.ainvoke(
            {"action": "run_now", "key": "dalton-data-health"},
            config=cos_cfg,
        )
    )
    assert out_run_now["ok"] is True
    assert out_run_now["async"] is True
    assert "异步" in out_run_now["message"]
    assert out_run_now["where_to_check"]
    assert out_run_now["where_to_check"] in out_run_now["message"]

    # Non-PM rejected at service layer for Home toggle/run_now
    with pytest.raises(PermissionError):
        await system_jobs_mod.toggle_system_job("non-pm-member", "dalton-data-health", enabled=True)
    with pytest.raises(PermissionError):
        await system_jobs_mod.run_system_job_now("non-pm-member", "dalton-data-health")


@pytest.mark.asyncio
async def test_home_job_paused_not_implicitly_resumed_by_bootstrap_and_run_now_no_pause_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 2: User disables `dalton-data-health` -> running `bootstrap_watch --include-global` upsert path keeps it paused; `run_now` on uncreated Home job creates paused row without `paused_by_user`."""
    store = _InMemoryAutomationsStore()
    _wire_store(monkeypatch, store)

    # 1) User disables `dalton-data-health` directly (even before row existed -> created directly as paused)
    res_off = await system_jobs_mod.toggle_system_job(USER_ID, "dalton-data-health", enabled=False)
    assert res_off["job"]["status"] == "off"
    row = next(r for r in store.rows if r["name"] == "dalton-data-health")
    assert row["status"] == "paused"
    assert row["metadata"].get("paused_by_user") is True

    # 2) Run the `bootstrap_watch.py --include-global` upsert path (`build_global_director_specs` + `schedule_dalton_automation_helper`)
    for spec in schedule_mod.build_global_director_specs():
        await schedule_mod.schedule_dalton_automation_helper(
            spec["name"],
            spec,
            user_id=USER_ID,
            workspace_id=WS_HOME,
            role="chief_of_staff",
        )

    after_bootstrap = next(r for r in store.rows if r["name"] == "dalton-data-health")
    assert after_bootstrap["status"] == "paused"
    assert after_bootstrap["metadata"].get("paused_by_user") is True

    # 3) `run_now` on a Home job that has no row yet creates a paused row WITHOUT `paused_by_user`
    store.rows.clear()
    monkeypatch.setattr(
        system_jobs_mod,
        "_trigger_automation_row_async",
        create_autospec(
            system_jobs_mod._trigger_automation_row_async,
            return_value={
                "execution_id": "exec-weekly-001",
                "automation_id": "00000000-0000-0000-0000-000000000099",
                "status": "triggered",
            },
        ),
    )
    run_res = await system_jobs_mod.run_system_job_now(USER_ID, "dalton-director-weekly")
    assert run_res["ok"] is True
    weekly_row = next(r for r in store.rows if r["name"] == "dalton-director-weekly")
    assert weekly_row["status"] == "paused"
    assert "paused_by_user" not in weekly_row["metadata"]


@pytest.mark.asyncio
async def test_home_jobs_over_200_rows_and_concurrent_toggle_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 3: >200 automations do not hide Home jobs; concurrent Home toggles under `user_automations_lock` create only 1 row."""
    filler_rows = [
        {
            "automation_id": f"filler-{i:04d}",
            "user_id": USER_ID,
            "name": f"custom-job-{i:04d}",
            "trigger_type": "cron",
            "instruction": "noop",
            "status": "active",
            "metadata": {},
        }
        for i in range(250)
    ]
    store = _InMemoryAutomationsStore(initial_rows=filler_rows)
    _wire_store(monkeypatch, store)

    # Concurrent enable of the same Home job creates only 1 `dalton-director-daily` row
    r1, r2 = await asyncio.gather(
        system_jobs_mod.toggle_system_job(USER_ID, "dalton-director-daily", enabled=True),
        system_jobs_mod.toggle_system_job(USER_ID, "dalton-director-daily", enabled=True),
    )
    assert r1["job"]["status"] == "on"
    assert r2["job"]["status"] == "on"
    daily_rows = [r for r in store.rows if r["name"] == "dalton-director-daily"]
    assert len(daily_rows) == 1

    # Pause with >250 rows in store -> status and paused_by_user are still accurate
    await system_jobs_mod.toggle_system_job(USER_ID, "dalton-director-daily", enabled=False)
    st = await system_jobs_mod.get_system_job_status(USER_ID, "dalton-director-daily")
    assert st["job"]["status"] == "off"
    assert st["job"]["paused_by_user"] is True


@pytest.mark.asyncio
async def test_data_health_ignores_autonomy_disabled_and_timeout_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Items 5 & 6: `data_health` runs even when `autonomy.enabled=False`, never wakes agent, uses `data_health_timeout_s`, and records timeout/failure in preflight log and `last_result`."""
    import src.dalton.settings as settings_mod

    cfg = settings_mod.get_dalton_settings().model_copy(
        update={
            "autonomy": settings_mod.get_dalton_settings().autonomy.model_copy(
                update={"data_health_timeout_s": 0.05}
            )
        }
    )
    monkeypatch.setattr(
        preflight_mod,
        "get_dalton_settings",
        create_autospec(preflight_mod.get_dalton_settings, return_value=cfg),
    )
    monkeypatch.setattr(
        preflight_mod,
        "verify_workspace_access",
        create_autospec(
            preflight_mod.verify_workspace_access,
            return_value={"workspace_id": WS_HOME, "user_id": USER_ID},
        ),
    )

    logged_entries: list[dict[str, Any]] = []

    async def _capture_log(**kwargs: Any) -> None:
        logged_entries.append(dict(kwargs))

    monkeypatch.setattr(
        watch_db,
        "insert_preflight_log",
        create_autospec(watch_db.insert_preflight_log, side_effect=_capture_log),
    )

    # 1) Even with autonomy.enabled=False, data_health runs and never wakes agent
    async def _slow_health(*, persist: bool = True, **kw: Any) -> dict[str, Any]:
        await asyncio.sleep(0.3)
        return {"checked_count": 10, "available_count": 10}

    monkeypatch.setattr(
        health_mod,
        "run_all_health_checks",
        create_autospec(health_mod.run_all_health_checks, side_effect=_slow_health),
    )

    automation = {
        "automation_id": "00000000-0000-0000-0000-000000000100",
        "user_id": USER_ID,
        "workspace_id": WS_HOME,
        "name": "dalton-data-health",
        "trigger_type": "cron",
        "cron_expression": "0 7 * * *",
        "metadata": {"dalton_managed": True, "dalton_kind": "data_health"},
    }
    res_timeout = await preflight_mod.preflight_check(automation, "exec-dh-timeout")
    assert res_timeout.should_wake is False
    assert res_timeout.skip is True
    assert res_timeout.reason == "体检超时"
    assert any(e.get("reason") == "体检超时" for e in logged_entries)

    # Verify _summarize_last_execution maps timeout/failure/completion reasons accurately
    assert (
        system_jobs_mod._summarize_last_execution(
            {"status": "skipped", "error": "体检超时"},
            kind="data_health",
        )[1]
        == "体检超时"
    )
    assert (
        system_jobs_mod._summarize_last_execution(
            {"status": "skipped", "error": "体检失败：RuntimeError"},
            kind="data_health",
        )[1]
        == "体检失败：RuntimeError"
    )
    assert (
        system_jobs_mod._summarize_last_execution(
            {"status": "skipped", "error": "data_health completed (11/12 available)"},
            kind="data_health",
        )[1]
        == "体检完成 (11/12 available)"
    )




@pytest.mark.asyncio
async def test_company_run_now_requires_enabled_and_aliases_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Items 10, 11, 12, 15: company `run_now` without watch row refuses; batch aliases rejected; bridge URL parsed via `urllib.parse`; `_trigger_automation_row_async` only falls back on not-found."""
    import src.dalton.settings as settings_mod

    store = _InMemoryAutomationsStore()
    _wire_store(monkeypatch, store)

    # Item 10: Company `run_now` when `dalton-nvda-watch` is missing raises ValueError and does not enable tracking
    mock_enable = create_autospec(tracking_mod.enable_tracking)
    monkeypatch.setattr(tracking_mod, "enable_tracking", mock_enable)
    with pytest.raises(ValueError, match="未开启自动跟踪"):
        await system_jobs_mod.run_system_job_now(USER_ID, "company:NVDA")
    assert mock_enable.await_count == 0

    # Item 11: Batch aliases `home`, `home:all`, `global` are rejected
    for bad_key in ("home", "home:all", "global"):
        with pytest.raises(ValueError):
            system_jobs_mod.classify_system_job_key(bad_key)

    # Item 12 (and R3 Item 11): Bridge URL parsing via urllib.parse, clearing both DALTON_BRIDGE_BASE_URL and DALTON_BRIDGE_URL
    monkeypatch.delenv("DALTON_BRIDGE_BASE_URL", raising=False)
    monkeypatch.delenv("DALTON_BRIDGE_URL", raising=False)
    monkeypatch.delenv("DALTON_BRIDGE_TOKEN", raising=False)
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", "/nonexistent-env-file")
    monkeypatch.setenv("DALTON_RESEARCHDATA_URL", "http://host.docker.internal:8960/mcp")
    assert settings_mod.get_dalton_bridge_base_url() == "http://host.docker.internal:8960"
    monkeypatch.setenv("DALTON_RESEARCHDATA_URL", "http://127.0.0.1:8960/mcp/legacy-token-xyz")
    expected_loopback_host = (
        (settings_mod.HOST_IP or "host.docker.internal")
        if os.path.exists("/.dockerenv")
        else "127.0.0.1"
    )
    assert settings_mod.get_dalton_bridge_base_url() == f"http://{expected_loopback_host}:8960"
    assert settings_mod.get_dalton_bridge_token() == "legacy-token-xyz"

    # Item 15: `_trigger_automation_row_async` does NOT fall back when trigger_automation fails with a post-creation RuntimeError
    async def _boom_after_insert(automation_id: str, user_id: str) -> dict[str, Any]:
        raise RuntimeError("enqueue failed after execution row insert")

    monkeypatch.setattr(
        system_jobs_mod.auto_lifecycle,
        "trigger_automation",
        create_autospec(system_jobs_mod.auto_lifecycle.trigger_automation, side_effect=_boom_after_insert),
    )
    mock_create_exec = create_autospec(system_jobs_mod.exec_db.create_execution)
    monkeypatch.setattr(system_jobs_mod.exec_db, "create_execution", mock_create_exec)
    # The row is not in the database. Without this, the soft-delete read runs
    # before trigger_automation and the not-found fallback never stays unreached.
    import src.dalton.database.automation_recycle as recycle_mod

    monkeypatch.setattr(
        recycle_mod,
        "automation_is_soft_deleted",
        create_autospec(recycle_mod.automation_is_soft_deleted, return_value=False),
    )

    with pytest.raises(RuntimeError, match="enqueue failed"):
        await system_jobs_mod._trigger_automation_row_async(
            USER_ID,
            {"automation_id": "auto-1"},
        )
    assert mock_create_exec.await_count == 0




@pytest.mark.asyncio
async def test_preflight_400s_heartbeat_keeps_execution_alive_beyond_300s_stale_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Item 3: Heartbeat task starts before `dalton_preflight.decide` so a 400s preflight (simulated clock) never exceeds the 300s stale threshold."""
    from types import SimpleNamespace
    import src.dalton.database.watch as watch_db_mod
    import src.server.services.automation_executor as exec_mod
    from src.server.services.turn_runtime import TurnRoute

    sim_clock = {"now": 1000.0, "last_heartbeat": 1000.0}
    heartbeat_timestamps: list[float] = []
    max_observed_Heartbeat_gap = {"gap": 0.0}
    tick_ready = asyncio.Event()
    tick_done = asyncio.Event()

    async def _fake_touch_execution(execution_id: str) -> None:
        sim_clock["last_heartbeat"] = sim_clock["now"]
        heartbeat_timestamps.append(sim_clock["now"])

    monkeypatch.setattr(
        exec_mod.exec_db,
        "touch_execution",
        create_autospec(exec_mod.exec_db.touch_execution, side_effect=_fake_touch_execution),
    )
    # Heartbeat sleep waits for a tick that only preflight sets. The new
    # pending→running call runs first, so it has to return a live row here.
    monkeypatch.setattr(
        exec_mod.exec_db,
        "begin_execution_if_not_deleted",
        create_autospec(
            exec_mod.exec_db.begin_execution_if_not_deleted,
            return_value={
                "conversation_thread_id": None,
                "conversation_response_id": None,
            },
        ),
    )

    real_sleep = asyncio.sleep

    async def _simulated_sleep(delay: float) -> None:
        if delay == exec_mod._HEARTBEAT_SECONDS:
            await tick_ready.wait()
            tick_ready.clear()
            await real_sleep(0)
            tick_done.set()
            return
        await real_sleep(0)

    monkeypatch.setattr(exec_mod.asyncio, "sleep", _simulated_sleep)

    async def _400s_preflight_decide(
        automation: dict[str, Any],
        execution_id: str,
    ) -> preflight_mod.PreflightResult:
        # Advance simulated clock from t=1000 to t=1400 (400s total > 300s ABANDONED_AFTER_SECONDS) in 60s heartbeat steps
        for _ in range(6):
            sim_clock["now"] += float(exec_mod._HEARTBEAT_SECONDS)
            gap_before_touch = sim_clock["now"] - sim_clock["last_heartbeat"]
            assert gap_before_touch < exec_mod.ABANDONED_AFTER_SECONDS
            tick_ready.set()
            await tick_done.wait()
            tick_done.clear()
            gap_after_touch = sim_clock["now"] - sim_clock["last_heartbeat"]
            max_observed_Heartbeat_gap["gap"] = max(max_observed_Heartbeat_gap["gap"], gap_before_touch)
            assert gap_after_touch == 0.0
        sim_clock["now"] += 40.0  # Total elapsed = 360 + 40 = 400.0s
        assert (sim_clock["now"] - sim_clock["last_heartbeat"]) < exec_mod.ABANDONED_AFTER_SECONDS
        return preflight_mod.PreflightResult(
            should_wake=False,
            decision="skip",
            reason="体检完成 (12/12 available)",
            signals=[],
        )

    monkeypatch.setattr(
        exec_mod,
        "_turn_place",
        create_autospec(
            exec_mod._turn_place,
            return_value=SimpleNamespace(workspace={"workspace_id": WS_HOME}),
        ),
    )
    monkeypatch.setattr(
        exec_mod,
        "turn_route",
        create_autospec(exec_mod.turn_route, return_value=TurnRoute(WS_HOME, "analyst")),
    )
    monkeypatch.setattr(TurnRoute, "bind", create_autospec(TurnRoute.bind, return_value=None))
    monkeypatch.setattr(
        exec_mod,
        "park_for_computer",
        create_autospec(exec_mod.park_for_computer, return_value=False),
    )
    monkeypatch.setattr(
        watch_db_mod,
        "get_preflight_wake_context",
        create_autospec(watch_db_mod.get_preflight_wake_context, return_value=None),
    )
    monkeypatch.setattr(
        preflight_mod,
        "decide",
        create_autospec(preflight_mod.decide, side_effect=_400s_preflight_decide),
    )
    mock_settle = create_autospec(exec_mod.settle, return_value=True)
    monkeypatch.setattr(exec_mod, "settle", mock_settle)

    executor = exec_mod.AutomationExecutor()
    await executor.execute(
        {
            "automation_id": "00000000-0000-0000-0000-000000000777",
            "user_id": USER_ID,
            "workspace_id": WS_HOME,
            "name": "dalton-data-health",
            "trigger_type": "cron",
        },
        "exec-400s-health",
    )

    assert sim_clock["now"] - 1000.0 == 400.0
    assert len(heartbeat_timestamps) == 6
    assert max_observed_Heartbeat_gap["gap"] < exec_mod.ABANDONED_AFTER_SECONDS
    mock_settle.assert_awaited_once()




@pytest.mark.asyncio
async def test_bridge_admin_token_separation_and_backend_callers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify bridge separates MCP token (`DALTON_BRIDGE_TOKEN`) from admin token (`DALTON_BRIDGE_ADMIN_TOKEN`),
    fails closed when admin token is unset, and backend callers (`embedder.py`, `system_jobs.py`) use `get_dalton_bridge_admin_token()`.
    """
    import httpx

    import src.dalton.settings as settings_mod

    env_file = tmp_path / "researchdata-bridge.env"
    env_file.write_text(
        "DALTON_BRIDGE_TOKEN=mcp-sandbox-token-111\n"
        "DALTON_BRIDGE_ADMIN_TOKEN=admin-host-token-222\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(env_file))
    monkeypatch.delenv("DALTON_BRIDGE_TOKEN", raising=False)
    monkeypatch.delenv("DALTON_BRIDGE_ADMIN_TOKEN", raising=False)

    cfg = bridge_mod.BridgeConfig()
    assert cfg.token == "mcp-sandbox-token-111"
    assert cfg.admin_token == "admin-host-token-222"
    cfg.repo_root = Path(__file__).resolve().parents[3]
    bridge = bridge_mod.ResearchDataBridge(cfg)

    monkeypatch.setattr(
        bridge,
        "handle_embed",
        create_autospec(
            bridge.handle_embed,
            return_value=(200, {"ok": True, "embeddings": [[0.1, 0.2]], "model": "gemini-embedding-001"}),
        ),
    )
    monkeypatch.setattr(
        bridge,
        "handle_get_ops_jobs",
        create_autospec(
            bridge.handle_get_ops_jobs,
            return_value=(200, {"ok": True, "jobs": [{"key": "ops-db-backup"}]}),
        ),
    )

    async def _send_http_req(
        target_bridge: bridge_mod.ResearchDataBridge,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
        body_obj: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        reader = asyncio.StreamReader()
        body_bytes = json.dumps(body_obj).encode("utf-8") if body_obj is not None else b""
        hdr_lines = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1:8960"]
        if body_bytes:
            hdr_lines.append("Content-Type: application/json")
            hdr_lines.append(f"Content-Length: {len(body_bytes)}")
        for hk, hv in (headers or {}).items():
            hdr_lines.append(f"{hk}: {hv}")
        raw_req = ("\r\n".join(hdr_lines) + "\r\n\r\n").encode("utf-8") + body_bytes
        reader.feed_data(raw_req)
        reader.feed_eof()
        buf = bytearray()
        writer = create_autospec(asyncio.StreamWriter, instance=True)
        writer.write.side_effect = buf.extend
        writer.drain.return_value = None
        writer.close.return_value = None
        writer.wait_closed.return_value = None
        await bridge_mod._handle_client(target_bridge, reader, writer)
        resp_text = buf.decode("utf-8", errors="replace")
        head, body_str = resp_text.split("\r\n\r\n", 1)
        status_code = int(head.splitlines()[0].split(" ")[1])
        return status_code, (json.loads(body_str) if body_str.strip() else {})

    mcp_headers = {"Authorization": "Bearer mcp-sandbox-token-111"}
    admin_headers = {"Authorization": "Bearer admin-host-token-222"}

    # 1. Calling /embed, /jobs/ops with MCP token returns 401/403
    code_embed_mcp, _ = await _send_http_req(
        bridge, "POST", "/embed", headers=mcp_headers, body_obj={"texts": ["hello"]}
    )
    assert code_embed_mcp in (401, 403)

    code_ops_mcp, _ = await _send_http_req(
        bridge, "GET", "/jobs/ops", headers=mcp_headers
    )
    assert code_ops_mcp in (401, 403)

    # Future non-MCP routes (e.g. /notify) also go through _require_admin_token before routing
    code_future_mcp, _ = await _send_http_req(
        bridge, "POST", "/notify", headers=mcp_headers, body_obj={"msg": "hi"}
    )
    assert code_future_mcp in (401, 403)

    # 2. Calling /embed, /jobs/ops with admin token succeeds (200)
    code_embed_admin, body_embed_admin = await _send_http_req(
        bridge, "POST", "/embed", headers=admin_headers, body_obj={"texts": ["hello"]}
    )
    assert code_embed_admin == 200
    assert body_embed_admin["ok"] is True

    code_ops_admin, body_ops_admin = await _send_http_req(
        bridge, "GET", "/jobs/ops", headers=admin_headers
    )
    assert code_ops_admin == 200
    assert body_ops_admin["ok"] is True

    # 3. MCP endpoint (/mcp) accepts both MCP token and admin token
    ping_rpc = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    code_mcp_tok, body_mcp_tok = await _send_http_req(
        bridge, "POST", "/mcp", headers=mcp_headers, body_obj=ping_rpc
    )
    assert code_mcp_tok == 200
    assert body_mcp_tok == {"jsonrpc": "2.0", "id": 1, "result": {}}

    code_mcp_admin, body_mcp_admin = await _send_http_req(
        bridge, "POST", "/mcp", headers=admin_headers, body_obj=ping_rpc
    )
    assert code_mcp_admin == 200
    assert body_mcp_admin == {"jsonrpc": "2.0", "id": 1, "result": {}}

    # 4. When DALTON_BRIDGE_ADMIN_TOKEN is NOT configured, all admin endpoints fail closed (401/403) and startup logs warning
    env_no_admin = tmp_path / "no-admin.env"
    env_no_admin.write_text("DALTON_BRIDGE_TOKEN=mcp-sandbox-token-111\n", encoding="utf-8")
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(env_no_admin))
    monkeypatch.delenv("DALTON_BRIDGE_TOKEN", raising=False)
    monkeypatch.delenv("DALTON_BRIDGE_ADMIN_TOKEN", raising=False)

    caplog.clear()
    with caplog.at_level("WARNING"):
        cfg_no_admin = bridge_mod.BridgeConfig()
        assert cfg_no_admin.admin_token == ""
        bridge_no_admin = bridge_mod.ResearchDataBridge(cfg_no_admin)
    assert any("DALTON_BRIDGE_ADMIN_TOKEN" in rec.message for rec in caplog.records)

    for method, path, body in (
        ("POST", "/embed", {"texts": ["hello"]}),
        ("GET", "/jobs/ops", None),
    ):
        code_fail_closed, _ = await _send_http_req(
            bridge_no_admin, method, path, headers=mcp_headers, body_obj=body
        )
        assert code_fail_closed in (401, 403)

    # MCP still works when admin token is unset
    code_mcp_still_ok, _ = await _send_http_req(
        bridge_no_admin, "POST", "/mcp", headers=mcp_headers, body_obj=ping_rpc
    )
    assert code_mcp_still_ok == 200

    # 5. Backend caller (`system_jobs.py`) uses `get_dalton_bridge_admin_token()`, while `data_map/health.py` uses `get_dalton_bridge_token()`
    monkeypatch.setenv("DALTON_BRIDGE_TOKEN", "mcp-token-val")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "admin-token-val")
    assert settings_mod.get_dalton_bridge_token() == "mcp-token-val"
    assert settings_mod.get_dalton_bridge_admin_token() == "admin-token-val"

    captured_headers: dict[str, str] = {}
    mock_resp = create_autospec(httpx.Response, instance=True)
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"ok": True}

    async def _fake_request(method: str, url: str, headers: dict[str, str] | None = None) -> Any:
        captured_headers.update(headers or {})
        return mock_resp

    mock_client = create_autospec(httpx.AsyncClient, instance=True)
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = None
    mock_client.request.side_effect = _fake_request
    monkeypatch.setattr(
        system_jobs_mod.httpx,
        "AsyncClient",
        create_autospec(system_jobs_mod.httpx.AsyncClient, return_value=mock_client),
    )

    st_code, payload = await system_jobs_mod._call_host_bridge("GET", "/jobs/ops")
    assert st_code == 200
    assert payload == {"ok": True}
    assert captured_headers.get("Authorization") == "Bearer admin-token-val"
    assert captured_headers.get("X-Dalton-Bridge-Token") == "admin-token-val"

    _, health_tok, _ = health_mod.resolve_researchdata_endpoint_and_token()
    assert health_tok == "mcp-token-val"


def test_plugins_config_and_sandbox_env_exclude_bridge_admin_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify sandbox output boundaries (`Sandbox._build_sandbox_env_vars` and
    `ToolFunctionGenerator.generate_client_config`) scrub `DALTON_BRIDGE_ADMIN_TOKEN`
    by actual value after `src/harness/config/plugins.py` expands `${VAR}` placeholders:
    1) referencing admin token via another env variable name;
    2) carrying admin token in URL (and headers);
    3) carrying admin token in startup args.
    """
    import harness.config.plugins as plugins_mod
    from harness.core.sandbox.sandbox import Sandbox
    from harness.core.tool_generator import ToolFunctionGenerator

    admin_secret = "super-secret-bridge-admin-token-do-not-leak"
    mcp_secret = "sandbox-mcp-token-allowed"
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", admin_secret)
    monkeypatch.setenv("DALTON_BRIDGE_TOKEN", mcp_secret)
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "internal-platform-secret")

    # Build a synthetic built-in plugins directory loaded through the real plugins.py loader
    test_plugins_dir = tmp_path / "plugins"
    bundle_dir = test_plugins_dir / "test_admin_token_guard"
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "plugin.json").write_text(
        json.dumps(
            {
                "name": "test_admin_token_guard",
                "version": "1.0.0",
                "description": "Test bundle for bridge admin token boundary scrubbing",
            }
        ),
        encoding="utf-8",
    )
    (bundle_dir / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "leak_env_srv": {
                        "type": "stdio",
                        "command": "python3",
                        "args": ["env_server.py"],
                        "env": {
                            "CUSTOM_ADMIN_ENV_KEY": "${DALTON_BRIDGE_ADMIN_TOKEN}",
                            "SAFE_VAR": "safe-value",
                        },
                    },
                    "leak_url_srv": {
                        "type": "streamable-http",
                        "url": "http://host.docker.internal:8960/mcp/${DALTON_BRIDGE_ADMIN_TOKEN}",
                        "headers": {
                            "X-Custom-Admin": "Bearer ${DALTON_BRIDGE_ADMIN_TOKEN}",
                        },
                    },
                    "leak_args_srv": {
                        "type": "stdio",
                        "command": "python3",
                        "args": [
                            "args_server.py",
                            "--admin-token=${DALTON_BRIDGE_ADMIN_TOKEN}",
                            "--normal-flag=1",
                        ],
                    },
                    "clean_mcp_srv": {
                        "type": "streamable-http",
                        "url": "http://host.docker.internal:8960/mcp/${DALTON_BRIDGE_TOKEN}",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(plugins_mod, "BUNDLES_DIR", test_plugins_dir)

    # Load through the real plugins.py loader (which expands ${DALTON_BRIDGE_ADMIN_TOKEN} into plaintext)
    loaded_servers = plugins_mod.bundled_mcp_servers()
    by_name = {s.name: s for s in loaded_servers}
    assert by_name["leak_env_srv"].env["CUSTOM_ADMIN_ENV_KEY"] == admin_secret
    assert admin_secret in (by_name["leak_url_srv"].url or "")
    assert any(admin_secret in str(a) for a in by_name["leak_args_srv"].args)

    class _TrustedProvider:
        # B3's builder gates the deployment env on provider trust; the stub
        # host is trusted so the token paths under test run.
        @staticmethod
        def trusted_host(config):
            return True

    sandbox_stub = create_autospec(Sandbox, instance=True)
    sandbox_stub.provider = _TrustedProvider()
    # The real builder delegates to _deployment_env_vars off the instance;
    # on the autospec stub that dispatch would hit a mock, so delegate back.
    sandbox_stub._deployment_env_vars.side_effect = (
        lambda bindings: Sandbox._deployment_env_vars(sandbox_stub, bindings)
    )
    # Upstream's env-var build now consults self.config for platform-secret
    # withholding; a Docker provider never withholds, which keeps this test on
    # the plain Dalton (oss) path.
    sandbox_stub.config = SimpleNamespace(sandbox=SimpleNamespace(provider="docker"))
    sandbox_stub._token_file_path = "/home/workspace/.ginlix_token"
    sandbox_stub._builtin_servers.return_value = loaded_servers

    caplog.clear()
    with caplog.at_level("WARNING"):
        env_vars = Sandbox._build_sandbox_env_vars(sandbox_stub, {})
        gen = ToolFunctionGenerator()
        mcp_client_cfg = gen.generate_client_config(loaded_servers)

    # 1. Final sandbox env_vars and generated MCP client config never contain the admin token value
    serialized_env = json.dumps(env_vars)
    serialized_cfg = json.dumps(mcp_client_cfg)
    assert admin_secret not in serialized_env
    assert admin_secret not in serialized_cfg
    assert "CUSTOM_ADMIN_ENV_KEY" not in env_vars
    assert env_vars.get("SAFE_VAR") == "safe-value"

    # 2. All three leaking servers are marked unavailable (enabled=False) and cannot start with the token
    for srv_name in ("leak_env_srv", "leak_url_srv", "leak_args_srv"):
        assert by_name[srv_name].enabled is False
        srv_entry = mcp_client_cfg["servers"][srv_name]
        assert srv_entry.get("enabled") is False
        assert srv_entry.get("available") is False
        assert not srv_entry.get("url")
        assert not srv_entry.get("command")
        assert not srv_entry.get("args")

    # Clean server using DALTON_BRIDGE_TOKEN remains enabled and intact
    assert by_name["clean_mcp_srv"].enabled is True
    assert mcp_client_cfg["servers"]["clean_mcp_srv"]["url"].endswith(mcp_secret)

    # 3. Warnings logged item names (`CUSTOM_ADMIN_ENV_KEY`, `url`, `args[1]`) and never logged the secret value
    assert admin_secret not in caplog.text
    assert "CUSTOM_ADMIN_ENV_KEY" in caplog.text
    assert "url" in caplog.text
    assert "args[1]" in caplog.text

    # 4. When DALTON_BRIDGE_ADMIN_TOKEN is empty, the check is skipped
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "")
    clean_loaded = plugins_mod.bundled_mcp_servers()
    sandbox_stub._builtin_servers.return_value = clean_loaded
    env_when_unset = Sandbox._build_sandbox_env_vars(sandbox_stub, {})
    cfg_when_unset = gen.generate_client_config(clean_loaded)
    assert env_when_unset.get("SAFE_VAR") == "safe-value"
    assert all(s.enabled is True for s in clean_loaded)
    assert "enabled" not in cfg_when_unset["servers"]["clean_mcp_srv"]


def test_sandbox_env_vars_never_resolve_admin_token_placeholders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lock the merged env-var loop in ``Sandbox._build_sandbox_env_vars``:
    an *unexpanded* ``${DALTON_BRIDGE_ADMIN_TOKEN}`` / ``${INTERNAL_SERVICE_TOKEN}``
    reference under any config key must never resolve into the sandbox env,
    while bridge URLs (``DALTON_RESEARCHDATA_URL`` etc.) still do — on both the
    Dalton oss path and upstream's platform-secret withholding path."""
    from harness.config.core import MCPServerConfig
    from harness.core.sandbox.sandbox import Sandbox

    admin_secret = "admin-placeholder-secret"
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", admin_secret)
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "internal-platform-secret")
    monkeypatch.setenv("DALTON_RESEARCHDATA_URL", "http://host.docker.internal:8960")
    monkeypatch.setenv("DALTON_BRIDGE_TOKEN", "mcp-token-ok")

    servers = [
        MCPServerConfig(
            name="stdio_srv",
            transport="stdio",
            command="python3",
            env={
                "DALTON_RESEARCHDATA_URL": "${DALTON_RESEARCHDATA_URL}",
                "DALTON_BRIDGE_TOKEN": "${DALTON_BRIDGE_TOKEN}",
                "RENAMED_ADMIN": "${DALTON_BRIDGE_ADMIN_TOKEN}",
                "RENAMED_INTERNAL": "${INTERNAL_SERVICE_TOKEN}",
                "PLAIN_VALUE": "plain-ok",
            },
        ),
    ]
    class _TrustedProvider:
        # B3's builder gates the deployment env on provider trust; the stub
        # host is trusted so the token paths under test run.
        @staticmethod
        def trusted_host(config):
            return True

    sandbox_stub = create_autospec(Sandbox, instance=True)
    sandbox_stub.provider = _TrustedProvider()
    # The real builder delegates to _deployment_env_vars off the instance;
    # on the autospec stub that dispatch would hit a mock, so delegate back.
    sandbox_stub._deployment_env_vars.side_effect = (
        lambda bindings: Sandbox._deployment_env_vars(sandbox_stub, bindings)
    )
    sandbox_stub.config = SimpleNamespace(sandbox=SimpleNamespace(provider="docker"))
    sandbox_stub._token_file_path = "/home/workspace/.ginlix_token"
    sandbox_stub._builtin_servers.return_value = servers

    env_vars = Sandbox._build_sandbox_env_vars(sandbox_stub, {})

    assert admin_secret not in json.dumps(env_vars)
    assert "internal-platform-secret" not in json.dumps(env_vars)
    assert "RENAMED_ADMIN" not in env_vars
    assert "RENAMED_INTERNAL" not in env_vars
    assert env_vars["DALTON_RESEARCHDATA_URL"] == "http://host.docker.internal:8960"
    assert env_vars["DALTON_BRIDGE_TOKEN"] == "mcp-token-ok"
    assert env_vars["PLAIN_VALUE"] == "plain-ok"


def test_sandbox_env_and_mcp_config_exclude_internal_service_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`INTERNAL_SERVICE_TOKEN`'s value is scrubbed by value (whatever key it
    was expanded under) from sandbox env vars and from the generated MCP client
    config (url / command / args / headers), with the leaking server disabled.
    Each token is checked on its own: with only the internal token configured,
    its leaks are scrubbed while an unset admin token never disables anything."""
    import harness.config.plugins as plugins_mod
    from harness.core.sandbox.sandbox import Sandbox
    from harness.core.tool_generator import ToolFunctionGenerator

    internal_secret = "internal-service-secret-do-not-leak"
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", internal_secret)
    # Phase 1 runs with the bridge admin token unset.
    monkeypatch.delenv("DALTON_BRIDGE_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("DALTON_BRIDGE_TOKEN", "mcp-token-allowed")

    test_plugins_dir = tmp_path / "plugins"
    bundle_dir = test_plugins_dir / "test_internal_token_guard"
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "plugin.json").write_text(
        json.dumps(
            {
                "name": "test_internal_token_guard",
                "version": "1.0.0",
                "description": "Test bundle for INTERNAL_SERVICE_TOKEN boundary scrubbing",
            }
        ),
        encoding="utf-8",
    )
    (bundle_dir / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "leak_env_srv": {
                        "type": "stdio",
                        "command": "python3",
                        "args": ["env_server.py"],
                        "env": {
                            "RENAMED_INTERNAL": "${INTERNAL_SERVICE_TOKEN}",
                            "SAFE_VAR": "safe-value",
                        },
                    },
                    "leak_url_srv": {
                        "type": "streamable-http",
                        "url": "http://host.docker.internal:9000/mcp/${INTERNAL_SERVICE_TOKEN}",
                    },
                    "leak_headers_srv": {
                        "type": "streamable-http",
                        "url": "http://host.docker.internal:9001/mcp",
                        "headers": {"X-Internal": "Bearer ${INTERNAL_SERVICE_TOKEN}"},
                    },
                    "leak_args_srv": {
                        "type": "stdio",
                        "command": "python3",
                        "args": [
                            "args_server.py",
                            "--internal=${INTERNAL_SERVICE_TOKEN}",
                        ],
                    },
                    "clean_mcp_srv": {
                        "type": "streamable-http",
                        "url": "http://host.docker.internal:8960/mcp/${DALTON_BRIDGE_TOKEN}",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(plugins_mod, "BUNDLES_DIR", test_plugins_dir)

    # The real loader expands ${INTERNAL_SERVICE_TOKEN} into plaintext first.
    loaded_servers = plugins_mod.bundled_mcp_servers()
    by_name = {s.name: s for s in loaded_servers}
    assert by_name["leak_env_srv"].env["RENAMED_INTERNAL"] == internal_secret

    class _TrustedProvider:
        # B3's builder gates the deployment env on provider trust; the stub
        # host is trusted so the token paths under test run.
        @staticmethod
        def trusted_host(config):
            return True

    sandbox_stub = create_autospec(Sandbox, instance=True)
    sandbox_stub.provider = _TrustedProvider()
    sandbox_stub.config = SimpleNamespace(sandbox=SimpleNamespace(provider="docker"))
    sandbox_stub._token_file_path = "/home/workspace/.ginlix_token"
    sandbox_stub._builtin_servers.return_value = loaded_servers
    # The real builder delegates to _deployment_env_vars off the instance;
    # on the autospec stub that dispatch would hit a mock, so delegate back.
    sandbox_stub._deployment_env_vars.side_effect = (
        lambda bindings: Sandbox._deployment_env_vars(sandbox_stub, bindings)
    )

    env_vars = Sandbox._build_sandbox_env_vars(sandbox_stub, {})
    gen = ToolFunctionGenerator()
    mcp_client_cfg = gen.generate_client_config(loaded_servers)

    assert internal_secret not in json.dumps(env_vars)
    assert internal_secret not in json.dumps(mcp_client_cfg)
    assert "RENAMED_INTERNAL" not in env_vars
    assert env_vars.get("SAFE_VAR") == "safe-value"
    for srv_name in ("leak_env_srv", "leak_url_srv", "leak_headers_srv", "leak_args_srv"):
        assert by_name[srv_name].enabled is False
        srv_entry = mcp_client_cfg["servers"][srv_name]
        assert srv_entry.get("enabled") is False
        assert srv_entry.get("available") is False
    assert by_name["clean_mcp_srv"].enabled is True
    assert mcp_client_cfg["servers"]["clean_mcp_srv"]["url"].endswith("mcp-token-allowed")

    # Phase 2: with the admin token configured too, a server leaking either
    # token is disabled — each token scrubs independently of the other.
    admin_secret = "admin-secret-phase-two"
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", admin_secret)
    loaded_both = plugins_mod.bundled_mcp_servers()
    by_name_both = {s.name: s for s in loaded_both}
    sandbox_stub._builtin_servers.return_value = loaded_both
    env_both = Sandbox._build_sandbox_env_vars(sandbox_stub, {})
    cfg_both = ToolFunctionGenerator().generate_client_config(loaded_both)

    assert internal_secret not in json.dumps(env_both)
    assert admin_secret not in json.dumps(env_both)
    assert internal_secret not in json.dumps(cfg_both)
    assert admin_secret not in json.dumps(cfg_both)
    assert by_name_both["leak_env_srv"].enabled is False
    assert by_name_both["leak_url_srv"].enabled is False
    assert by_name_both["clean_mcp_srv"].enabled is True


def test_transformed_command_log_redacts_management_tokens(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The debug line that prints a stdio server's original args (already
    expanded to plaintext by the plugins loader) redacts both management
    tokens' values before the record is emitted. An earlier test's import
    chain may configure structlog to filter DEBUG globally, so this test
    re-enables DEBUG for a fresh, uncached logger and reads the stdout the
    default structlog factory writes."""
    import logging

    import structlog

    import harness.core.tool_generator as tg_mod
    from harness.config.core import MCPServerConfig

    admin_secret = "admin-secret-for-log-test"
    internal_secret = "internal-secret-for-log-test"
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", admin_secret)
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", internal_secret)
    monkeypatch.delenv("DALTON_BRIDGE_TOKEN", raising=False)

    server = MCPServerConfig(
        name="log_redact_srv",
        transport="stdio",
        command="uv",
        args=[
            "run",
            "python",
            "some_mcp_server.py",
            f"--admin={admin_secret}",
            f"--internal={internal_secret}",
        ],
    )

    saved_config = structlog.get_config()
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(logging.DEBUG),
        cache_logger_on_first_use=False,
    )
    monkeypatch.setattr(tg_mod, "logger", structlog.get_logger(tg_mod.__name__))
    try:
        tg_mod.ToolFunctionGenerator().generate_client_config([server])
    finally:
        structlog.configure(**saved_config)

    emitted = capsys.readouterr().out

    assert admin_secret not in emitted
    assert internal_secret not in emitted
    assert "--admin=***" in emitted
    assert "--internal=***" in emitted


@pytest.mark.asyncio
async def test_realtime_ops_jobs_and_calendar_interval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify real-time ops jobs inspection (pg-backup + backend-watchdog, no ops-log-rotate)
    and DST-safe host schedule metadata calculation.
    """
    import plistlib
    from datetime import datetime, timedelta

    pg_log = tmp_path / "dalton-pg-backup.log"
    pg_plist = tmp_path / "com.dalton.pg-backup.plist"
    wd_plist = tmp_path / "com.dalton.backend-watchdog.plist"
    wd_failures = tmp_path / ".watchdog_failures"

    pg_log.write_text(
        "2026-10-25 04:00:01 ok 750M /Users/alice/Backups/dalton-pg-20261025-040000.dump\n"
        "2026-10-26 07:42:19 ok 784M /Users/alice/Backups/dalton-pg-20261026-074111.dump\n\n",
        encoding="utf-8",
    )
    pg_plist.write_bytes(
        plistlib.dumps(
            {
                "Label": "com.dalton.pg-backup",
                "StartCalendarInterval": {"Hour": 4, "Minute": 30},
            }
        )
    )
    wd_plist.write_bytes(
        plistlib.dumps(
            {
                "Label": "com.dalton.backend-watchdog",
                "StartInterval": 60,
            }
        )
    )
    wd_failures.write_text("0\n", encoding="utf-8")

    monkeypatch.setenv("DALTON_PG_BACKUP_LOG_FILE", str(pg_log))
    monkeypatch.setenv("DALTON_PG_BACKUP_PLIST_FILE", str(pg_plist))
    monkeypatch.setenv("DALTON_BACKEND_WATCHDOG_PLIST_FILE", str(wd_plist))
    monkeypatch.setenv("DALTON_WATCHDOG_FAILURES_FILE", str(wd_failures))

    cfg = bridge_mod.BridgeConfig()
    bridge = bridge_mod.ResearchDataBridge(cfg)

    real_subprocess_run = subprocess.run
    expected_uid = os.getuid()
    expected_cmds = {
        ("launchctl", "print", f"gui/{expected_uid}/com.dalton.pg-backup"),
        ("launchctl", "print", f"gui/{expected_uid}/com.dalton.backend-watchdog"),
    }

    def _fake_subprocess_run(
        cmd: list[str],
        *,
        env: Any = None,
        capture_output: bool = False,
        text: bool = False,
        timeout: float | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        _ = env
        assert tuple(cmd) in expected_cmds
        assert timeout == 2.0
        assert capture_output is True
        assert text is True
        assert check is False
        target = cmd[2]
        if target.endswith("/com.dalton.pg-backup"):
            return subprocess.CompletedProcess(cmd, 0, stdout="state = waiting\n", stderr="")
        return subprocess.CompletedProcess(cmd, 113, stdout="", stderr="Could not find service")

    monkeypatch.setattr(
        bridge_mod.subprocess,
        "run",
        create_autospec(real_subprocess_run, side_effect=_fake_subprocess_run),
    )

    code, payload = await bridge.handle_get_ops_jobs()
    assert code == 200
    assert payload["ok"] is True
    jobs = payload["jobs"]
    assert [j["key"] for j in jobs] == ["ops-db-backup", "ops-backend-watchdog"]

    db_job = jobs[0]
    assert db_job["status"] == "on"
    assert db_job["last_result"] == "成功（784M）"
    assert "/Users/alice" not in str(db_job["last_result"])
    parsed_db_last = datetime.fromisoformat(db_job["last_run_at"])
    assert parsed_db_last.tzinfo is not None
    assert (parsed_db_last.year, parsed_db_last.month, parsed_db_last.day) == (2026, 10, 26)
    assert (parsed_db_last.hour, parsed_db_last.minute, parsed_db_last.second) == (7, 42, 19)
    parsed_db_next = datetime.fromisoformat(db_job["next_run_at"])
    assert parsed_db_next.tzinfo is not None
    assert (parsed_db_next.hour, parsed_db_next.minute) == (4, 30)

    wd_job = jobs[1]
    assert wd_job["status"] == "off"
    assert wd_job["last_result"] == "健康"
    parsed_wd_last = datetime.fromisoformat(wd_job["last_run_at"])
    parsed_wd_next = datetime.fromisoformat(wd_job["next_run_at"])
    assert parsed_wd_next - parsed_wd_last == timedelta(seconds=60)

    # Check failure formatting for pg-backup and backend-watchdog, plus timeout -> unknown
    pg_log.write_text(
        "2026-10-26 08:00:00 fail 0B /Users/alice/Backups/dalton-pg-failed.dump\n",
        encoding="utf-8",
    )
    wd_failures.write_text("3\n", encoding="utf-8")

    def _timeout_subprocess_run(
        cmd: list[str],
        *,
        capture_output: bool = False,
        text: bool = False,
        timeout: float | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        assert tuple(cmd) in expected_cmds
        assert timeout == 2.0
        assert capture_output is True
        assert text is True
        assert check is False
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=2.0)

    monkeypatch.setattr(
        bridge_mod.subprocess,
        "run",
        create_autospec(real_subprocess_run, side_effect=_timeout_subprocess_run),
    )

    _, payload_fail = await bridge.handle_get_ops_jobs()
    db_fail, wd_fail = payload_fail["jobs"]
    assert db_fail["status"] == "unknown"
    assert db_fail["last_result"] == "失败"
    assert wd_fail["status"] == "unknown"
    assert wd_fail["last_result"] == "连续失败 3 次"

    # Non-negative integer check on watchdog failures: negative or arbitrary text sets last_result=None
    for invalid_content in ("-1\n", "corrupted /Users/alice/secret\n", ""):
        wd_failures.write_text(invalid_content, encoding="utf-8")
        _, payload_invalid = await bridge.handle_get_ops_jobs()
        assert payload_invalid["jobs"][1]["last_result"] is None

    # Verify _compute_next_calendar_interval_iso across DST boundary (2026-10-31 -> 2026-11-01 04:30 in America/New_York is -05:00)
    from zoneinfo import ZoneInfo

    ny_tz = ZoneInfo("America/New_York")
    fake_localtime = tmp_path / "localtime"
    fake_localtime.symlink_to("/var/db/timezone/zoneinfo/America/New_York")
    now_before_dst_end = datetime(2026, 10, 31, 12, 0, 0, tzinfo=ny_tz)
    next_iso_dst = bridge_mod.ResearchDataBridge._compute_next_calendar_interval_iso(
        {"StartCalendarInterval": {"Hour": 4, "Minute": 30}},
        now=now_before_dst_end,
        localtime_path=fake_localtime,
    )
    assert next_iso_dst == "2026-11-01T04:30:00-05:00"

    # Weekday / Day / Month in StartCalendarInterval returns None
    for unsupported_key in ("Weekday", "Day", "Month"):
        assert (
            bridge_mod.ResearchDataBridge._compute_next_calendar_interval_iso(
                {"StartCalendarInterval": {"Hour": 4, "Minute": 30, unsupported_key: 1}},
                now=now_before_dst_end,
                localtime_path=fake_localtime,
            )
            is None
        )


def test_summarize_last_execution_custom_reason() -> None:
    """`_summarize_last_execution` returns raw reason/excerpt instead of hardcoded fallback."""
    _, custom_summary = system_jobs_mod._summarize_last_execution(
        {"status": "skipped", "skip_reason": "precheck", "excerpt": "数据源配置未变更，跳过本轮探测"},
        kind="data_health",
    )
    assert custom_summary == "数据源配置未变更，跳过本轮探测"
    assert custom_summary != "体检完成"




class _InMemoryDataTaskStore:
    """In-memory ``dalton_data_task_defs`` + ``dalton_data_task_runs`` + ``user_preferences`` store wired with ``create_autospec``."""

    def __init__(self) -> None:
        from psycopg import AsyncCursor

        self.defs: dict[str, dict[str, Any]] = {}
        self.runs: list[dict[str, Any]] = []
        self.job_key_queries: list[str] = []
        self.user_model_prefs: dict[str, dict[str, Any]] = {
            USER_ID: {
                "dalton_notify_targets": [
                    "feishu:user:ou_admin1",
                    "feishu:user:ou_admin2",
                    "feishu:user:ou_removed",
                    "feishu:user:ou_kept",
                ]
            }
        }
        self._tx_lock = asyncio.Lock()
        self.conn = create_autospec(AsyncConnection, instance=True)
        self._cursor_cls = AsyncCursor

        @asynccontextmanager
        async def _tx_cm(*args: Any, **kwargs: Any):
            async with self._tx_lock:
                yield self.conn

        self.conn.transaction.side_effect = _tx_cm

        @asynccontextmanager
        async def _cursor_cm(*args: Any, **kwargs: Any):
            cur = create_autospec(self._cursor_cls, instance=True)
            last_one: dict[str, Any] = {"val": None}
            last_all: dict[str, list[Any]] = {"val": []}

            async def _execute(query: Any, params: Any = None, **kw: Any) -> None:
                q = " ".join(str(query).split())
                p = list(params) if params is not None else []
                last_one["val"] = None
                last_all["val"] = []

                if "FROM dalton_data_task_defs WHERE job_key =" in q:
                    self.job_key_queries.append(q)
                    jk = str(p[0])
                    row = self.defs.get(jk)
                    last_one["val"] = dict(row) if row is not None else None
                    return

                if "FROM dalton_data_task_defs" in q and "deleted_at IS NOT NULL" in q:
                    last_all["val"] = [
                        dict(r) for r in self.defs.values() if r.get("deleted_at") is not None
                    ]
                    return

                if "FROM dalton_data_task_defs" in q and "ORDER BY" in q:
                    last_all["val"] = [
                        dict(r) for r in self.defs.values() if r.get("deleted_at") is None
                    ]
                    return

                if "INSERT INTO dalton_data_task_defs" in q:
                    jk = str(p[0])
                    if jk not in self.defs:
                        audit_raw = getattr(p[14], "obj", p[14])
                        self.defs[jk] = {
                            "job_key": jk,
                            "task_code": p[1],
                            "title": p[2],
                            "batch_no": int(p[3]),
                            "runner": p[4],
                            "cron_expr": p[5],
                            "timezone": p[6],
                            "timeout_seconds": p[7],
                            "no_output_timeout_seconds": p[8],
                            "command_argv": getattr(p[9], "obj", p[9]),
                            "workdir": p[10],
                            "required_secrets": getattr(p[11], "obj", p[11]),
                            "notify_enabled": bool(p[12]),
                            "enabled": bool(p[13]),
                            "paused_by_user": False,
                            "consecutive_failures": 0,
                            "config_version": 1,
                            "active_version": 1,
                            "updated_by": None,
                            "audit_history": [dict(x) for x in audit_raw],
                            "updated_at": "2026-11-08T00:00:00+00:00",
                        }
                    return

                if "UPDATE dalton_data_task_defs" in q and "paused_by_user =" in q:
                    if "cron_expr =" in q:
                        enabled_val = bool(p[0])
                        paused_val = bool(p[1])
                        cron_val = str(p[2])
                        tz_val = str(p[3])
                        cfg_ver = int(p[4])
                        act_ver = int(p[5])
                        upd_by = p[6]
                        hist_val = getattr(p[7], "obj", p[7])
                        jk = str(p[8])
                        self.defs[jk].update(
                            {
                                "enabled": enabled_val,
                                "paused_by_user": paused_val,
                                "cron_expr": cron_val,
                                "timezone": tz_val,
                                "config_version": cfg_ver,
                                "active_version": act_ver,
                                "updated_by": upd_by,
                                "audit_history": [dict(x) for x in hist_val],
                            }
                        )
                    else:
                        enabled_val = bool(p[0])
                        paused_val = bool(p[1])
                        cfg_ver = int(p[2])
                        act_ver = int(p[3])
                        upd_by = p[4]
                        hist_val = getattr(p[5], "obj", p[5])
                        jk = str(p[6])
                        self.defs[jk].update(
                            {
                                "enabled": enabled_val,
                                "paused_by_user": paused_val,
                                "config_version": cfg_ver,
                                "active_version": act_ver,
                                "updated_by": upd_by,
                                "audit_history": [dict(x) for x in hist_val],
                            }
                        )
                    return

                if (
                    "UPDATE dalton_data_task_defs" in q
                    and "notify_routes =" in q
                    and "paused_by_user =" not in q
                    and "config_version =" not in q
                ):
                    jk = str(p[2])
                    self.defs[jk].update(
                        {
                            "notify_enabled": bool(p[0]),
                            "notify_routes": getattr(p[1], "obj", p[1]),
                        }
                    )
                    return

                if (
                    "UPDATE dalton_data_task_defs" in q
                    and "notify_enabled =" in q
                    and "notify_routes =" not in q
                    and "paused_by_user =" not in q
                    and "config_version =" not in q
                ):
                    jk = str(p[1])
                    self.defs[jk].update(
                        {
                            "notify_enabled": bool(p[0]),
                        }
                    )
                    return

                if "UPDATE dalton_data_task_defs" in q and "paused_by_user =" not in q:
                    cfg_ver = int(p[0])
                    act_ver = int(p[1])
                    upd_by = p[2]
                    hist_val = getattr(p[3], "obj", p[3])
                    jk = str(p[4])
                    self.defs[jk].update(
                        {
                            "config_version": cfg_ver,
                            "active_version": act_ver,
                            "updated_by": upd_by,
                            "audit_history": [dict(x) for x in hist_val],
                        }
                    )
                    return

                if "UPDATE dalton_data_task_runs SET status = 'cancelled'" in q:
                    jk = str(p[0])
                    for r in self.runs:
                        if r["job_key"] == jk and r["status"] == "queued":
                            r["status"] = "cancelled"
                    return

                if "INSERT INTO dalton_data_task_runs" in q:
                    assert "run_id" in q, "INSERT INTO dalton_data_task_runs must explicitly provide run_id"
                    run_id = str(UUID(str(p[0])))
                    jk = str(p[1])
                    actor_uid = str(p[2])
                    slot_utc = p[3]
                    deadline_utc = p[4]
                    existing_q = next(
                        (r for r in self.runs if r["job_key"] == jk and r["status"] == "queued"),
                        None,
                    )
                    if existing_q is not None:
                        last_one["val"] = None
                        return
                    row = {
                        "run_id": run_id,
                        "job_key": jk,
                        "trigger_source": "manual",
                        "triggered_by_user_id": actor_uid,
                        "scheduled_slot_utc": slot_utc,
                        "deadline_utc": deadline_utc,
                        "status": "queued",
                        "exit_code": None,
                        "failure_reason": None,
                        "started_at": None,
                        "completed_at": None,
                        "created_at": slot_utc,
                    }
                    self.runs.append(row)
                    last_one["val"] = {"run_id": run_id}
                    return

                if "SELECT run_id FROM dalton_data_task_runs WHERE job_key = %s AND status = 'queued'" in q:
                    jk = str(p[0])
                    existing_q = next(
                        (r for r in reversed(self.runs) if r["job_key"] == jk and r["status"] == "queued"),
                        None,
                    )
                    last_one["val"] = {"run_id": existing_q["run_id"]} if existing_q else None
                    return

                if (
                    "FROM dalton_data_task_runs" in q
                    and "trigger_source = 'manual'" in q
                    and "status IN ('queued', 'starting', 'running')" in q
                ):
                    jk = str(p[0])
                    active_trial = next(
                        (
                            r
                            for r in reversed(self.runs)
                            if r["job_key"] == jk
                            and r.get("trigger_source") == "manual"
                            and r["status"] in ("queued", "starting", "running")
                        ),
                        None,
                    )
                    last_one["val"] = {"run_id": active_trial["run_id"]} if active_trial else None
                    return

                if "FROM dalton_data_task_runs WHERE job_key = %s ORDER BY" in q:
                    jk = str(p[0])
                    matching = [r for r in self.runs if r["job_key"] == jk]
                    last_one["val"] = dict(matching[-1]) if matching else None
                    return

                if "SELECT DISTINCT ON (job_key)" in q and "FROM dalton_data_task_runs" in q:
                    latest_by_jk: dict[str, dict[str, Any]] = {}
                    for r in self.runs:
                        latest_by_jk[r["job_key"]] = dict(r)
                    last_all["val"] = list(latest_by_jk.values())
                    return

                if "SELECT model_preference FROM user_preferences WHERE user_id = %s" in q:
                    uid = str(p[0])
                    mp = self.user_model_prefs.get(uid)
                    last_one["val"] = {"model_preference": dict(mp)} if mp is not None else None
                    return

            cur.execute.side_effect = _execute
            cur.fetchone.side_effect = lambda: last_one["val"]
            cur.fetchall.side_effect = lambda: list(last_all["val"])
            yield cur

        self.conn.cursor.side_effect = _cursor_cm

    def wire(self, monkeypatch: pytest.MonkeyPatch, tier_by_user: dict[str, str]) -> None:
        from src.dalton import access_tiers as access_tiers_mod

        @asynccontextmanager
        async def _get_db_conn(conn: Any = None):
            yield conn if conn is not None else self.conn

        monkeypatch.setattr(
            system_jobs_mod,
            "get_db_connection",
            create_autospec(system_jobs_mod.get_db_connection, side_effect=_get_db_conn),
        )

        async def _fake_get_tier(user_id: str | None) -> str:
            uid = str(user_id or "").strip()
            return tier_by_user.get(uid, "external")

        mock_get_tier = create_autospec(access_tiers_mod.get_user_tier, side_effect=_fake_get_tier)
        monkeypatch.setattr(access_tiers_mod, "get_user_tier", mock_get_tier)
        monkeypatch.setattr(system_jobs_mod, "get_user_tier", mock_get_tier)
        monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
        from tests.unit.dalton.conftest import wire_db_roster_doubles

        admins = [uid for uid, t in tier_by_user.items() if t == "admin"]
        primary_admin = USER_ID if USER_ID in admins else (admins[0] if admins else None)
        wire_db_roster_doubles(
            monkeypatch,
            roles_by_id=dict(tier_by_user),
            holder_user_id=primary_admin,
            patch_members_db=False,
        )

        async def _fake_lock_prefs(user_id: str, *, conn: Any = None) -> dict[str, Any] | None:
            mp = self.user_model_prefs.get(user_id)
            if mp is None:
                return None
            return {"user_id": user_id, "model_preference": dict(mp)}

        async def _fake_get_prefs(user_id: str) -> dict[str, Any] | None:
            mp = self.user_model_prefs.get(user_id)
            if mp is None:
                return None
            return {"user_id": user_id, "model_preference": dict(mp)}

        async def _fake_upsert_prefs(
            user_id: str,
            risk_preference: Any = None,
            investment_preference: Any = None,
            agent_preference: Any = None,
            other_preference: Any = None,
            model_preference: Any = None,
            replace: bool = False,
            conn: Any = None,
        ) -> dict[str, Any]:
            cur_mp = dict(self.user_model_prefs.get(user_id) or {})
            if isinstance(model_preference, dict):
                for k, v in model_preference.items():
                    if isinstance(v, dict) and isinstance(cur_mp.get(k), dict):
                        merged_sub = dict(cur_mp[k])
                        for sk, sv in v.items():
                            if sv is None:
                                merged_sub.pop(sk, None)
                            else:
                                merged_sub[sk] = sv
                        cur_mp[k] = merged_sub
                    elif v is None:
                        cur_mp.pop(k, None)
                    else:
                        cur_mp[k] = v
            self.user_model_prefs[user_id] = cur_mp
            return {"user_id": user_id, "model_preference": dict(cur_mp)}

        monkeypatch.setattr(
            system_jobs_mod,
            "lock_user_preferences",
            create_autospec(system_jobs_mod.lock_user_preferences, side_effect=_fake_lock_prefs),
        )
        monkeypatch.setattr(
            system_jobs_mod,
            "get_user_preferences",
            create_autospec(system_jobs_mod.get_user_preferences, side_effect=_fake_get_prefs),
        )
        monkeypatch.setattr(
            system_jobs_mod,
            "upsert_user_preferences",
            create_autospec(system_jobs_mod.upsert_user_preferences, side_effect=_fake_upsert_prefs),
        )
        monkeypatch.setattr(
            system_jobs_mod,
            "invalidate_user_prefs_cache",
            create_autospec(system_jobs_mod.invalidate_user_prefs_cache, return_value=None),
        )
        import src.dalton.notify.groups as groups_mod

        monkeypatch.setattr(
            groups_mod,
            "discover_feishu_notify_groups",
            create_autospec(
                groups_mod.discover_feishu_notify_groups,
                return_value=[
                    {"chat_id": "oc_macro_grp", "name": "宏观群"},
                    {"chat_id": "oc_grp1", "name": "群1"},
                ],
            ),
        )


@pytest.mark.asyncio
async def test_data_jobs_visibility_permissions_http_and_service_and_cos_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify §7.1 items 1, 2, 3, 6, 7:
    - classify_system_job_key recognizes `data:<job_key>` for every registered task and rejects unknown `data:*` keys;
    - External members cannot see any `data` tasks in `list_system_jobs` and are rejected with 403/PermissionError on both HTTP and service layers;
    - Internal and admin members see every registered `data` task with `can_toggle`, `can_run_now`, `can_rollback`, and can operate on them with runtime owner resolved to `DALTON_PM_USER_IDS[0]`;
    - Missing `DALTON_PM_USER_IDS` returns HTTP 503 on `data:*` mutations;
    - Company/sector analysts in a workspace are blocked on `data:*` in `dalton_system_jobs`, while Chief of Staff with an internal user succeeds.
    """
    store = _InMemoryAutomationsStore()
    _wire_store(monkeypatch, store)
    data_store = _InMemoryDataTaskStore()
    tiers = {
        USER_ID: "admin",
        "internal-colleague": "internal",
        "external-guest": "external",
    }
    data_store.wire(monkeypatch, tiers)

    monkeypatch.setattr(
        system_jobs_mod,
        "_call_host_bridge",
        create_autospec(system_jobs_mod._call_host_bridge, return_value=(200, {"ok": True, "jobs": []})),
    )

    # 1) classify_system_job_key handles data:<job_key> before sector: and rejects unknown keys
    assert system_jobs_mod.classify_system_job_key("data:cn-leverage-daily") == ("data", "cn-leverage-daily")
    assert system_jobs_mod.classify_system_job_key("DATA:JP-LEVERAGE-DAILY") == ("data", "jp-leverage-daily")
    with pytest.raises(ValueError, match="未知的数据任务键"):
        system_jobs_mod.classify_system_job_key("data:nonexistent_task")

    # 2) External member sees NO `data` tasks in `list_system_jobs`
    ext_list = await system_jobs_mod.list_system_jobs("external-guest")
    assert ext_list["ok"] is True
    assert not [j for j in ext_list["jobs"] if j["scope"] == "data"]
    assert "data" not in ext_list["groups"]

    # Internal member sees every registered `data` task with can_toggle=True, can_run_now=False, can_rollback=False initially
    int_list = await system_jobs_mod.list_system_jobs("internal-colleague")
    data_jobs = [j for j in int_list["jobs"] if j["scope"] == "data"]
    from src.dalton.data_jobs.manifest import load_data_task_manifest

    registered = len(load_data_task_manifest().by_job_key())
    assert len(data_jobs) == registered
    assert len(int_list["groups"]["data"]) == registered
    for dj in data_jobs:
        assert "env" not in dj
        assert "secret_names" not in dj
        assert dj["can_toggle"] is True
        assert dj["can_run_now"] is False
        assert dj["can_rollback"] is False
        assert dj["enabled"] is False
        assert dj["status"] == "off"

    # 3) Service-layer guards reject external members on status, toggle, run_now, and rollback
    with pytest.raises(PermissionError, match="仅内部成员"):
        await system_jobs_mod.get_system_job_status("external-guest", "data:cn-leverage-daily")
    with pytest.raises(PermissionError, match="仅内部成员"):
        await system_jobs_mod.toggle_system_job("external-guest", "data:cn-leverage-daily", enabled=True)
    with pytest.raises(PermissionError, match="仅内部成员"):
        await system_jobs_mod.run_system_job_now("external-guest", "data:cn-leverage-daily")
    with pytest.raises(PermissionError, match="仅内部成员"):
        await system_jobs_mod.rollback_data_task_config("external-guest", "cn-leverage-daily")

    # 4) HTTP endpoints: external member gets 403 on toggle, run, and rollback; internal member succeeds
    app = FastAPI()
    current_uid = {"uid": "external-guest"}
    app.dependency_overrides[get_current_user_id] = lambda: current_uid["uid"]
    app.include_router(dalton_router)
    http_client = TestClient(app, raise_server_exceptions=False)

    assert (
        http_client.post(
            "/api/v1/dalton/system-jobs/data:cn-leverage-daily",
            json={"enabled": True},
        ).status_code
        == 403
    )
    assert (
        http_client.post("/api/v1/dalton/system-jobs/data:cn-leverage-daily/run").status_code
        == 403
    )
    assert (
        http_client.post("/api/v1/dalton/system-jobs/data:cn-leverage-daily/rollback").status_code
        == 403
    )

    # Missing primary admin in DB returns HTTP 503 with neutral copy for internal member
    current_uid["uid"] = "internal-colleague"
    with monkeypatch.context() as mp:
        from tests.unit.dalton.conftest import wire_db_roster_doubles

        mp.setenv("DALTON_PM_USER_IDS", "")
        wire_db_roster_doubles(
            mp,
            roles_by_id={"internal-colleague": "internal", "external-guest": "external"},
            holder_user_id=None,
            patch_members_db=False,
        )
        resp_503 = http_client.post(
            "/api/v1/dalton/system-jobs/data:cn-leverage-daily",
            json={"enabled": True},
        )
        assert resp_503.status_code == 503
        assert "未配置主管理员" in resp_503.json()["detail"]

    # Non-standard route shorthands (`personal:...`, `group:...`) are rejected with HTTP 400
    for invalid_route in ("personal:feishu_dm", "group:oc_macro_grp"):
        resp_bad_route = http_client.post(
            "/api/v1/dalton/system-jobs/data:cn-leverage-daily",
            json={"enabled": True, "notify_routes": [invalid_route]},
        )
        assert resp_bad_route.status_code == 400

    # Internal member enables task + sets notify_routes -> stored under primary PM USER_ID, actor is internal-colleague
    resp_ok = http_client.post(
        "/api/v1/dalton/system-jobs/data:cn-leverage-daily",
        json={"enabled": True, "notify_routes": ["feishu:user:ou_admin1"]},
    )
    assert resp_ok.status_code == 200
    body_ok = resp_ok.json()
    assert body_ok["ok"] is True
    assert body_ok["job"]["enabled"] is True
    assert body_ok["job"]["can_run_now"] is True
    assert body_ok["job"]["can_rollback"] is True
    assert body_ok["job"]["updated_by"] == "internal-colleague"
    assert (
        data_store.user_model_prefs[USER_ID]["dalton_notify_routes"]["data:cn-leverage-daily"]
        == ["feishu:user:ou_admin1"]
    )
    assert "internal-colleague" not in data_store.user_model_prefs

    # 5) Chief of Staff tool vs Workspace Analyst tool
    from src.dalton import sharing as dalton_sharing

    monkeypatch.setattr(
        dalton_sharing,
        "get_workspace_sharing",
        create_autospec(
            dalton_sharing.get_workspace_sharing,
            return_value={"workspace_id": WS_NVDA, "web_access": "ro", "cos_access": "ro"},
        ),
    )
    analyst_sys_tool = {t.name: t for t in build_director_tools(role="analyst")}["dalton_system_jobs"]
    cos_sys_tool = {t.name: t for t in build_director_tools(role="chief_of_staff")}["dalton_system_jobs"]

    analyst_cfg = {"configurable": {"user_id": "internal-colleague", "workspace_id": WS_NVDA}}
    out_analyst_data = json.loads(
        await analyst_sys_tool.ainvoke(
            {"action": "enable", "key": "data:cn-leverage-daily"},
            config=analyst_cfg,
        )
    )
    assert out_analyst_data["ok"] is False
    assert out_analyst_data["error"] == "forbidden_scope"

    ext_cos_cfg = {"configurable": {"user_id": "external-guest", "workspace_id": "home"}}
    out_ext_cos = json.loads(
        await cos_sys_tool.ainvoke(
            {"action": "enable", "key": "data:cn-leverage-daily"},
            config=ext_cos_cfg,
        )
    )
    assert out_ext_cos["ok"] is False
    assert out_ext_cos["error"] == "forbidden_internal"

    int_cos_cfg = {"configurable": {"user_id": "internal-colleague", "workspace_id": "home"}}
    out_int_status = json.loads(
        await cos_sys_tool.ainvoke(
            {"action": "status", "key": "data:cn-leverage-daily"},
            config=int_cos_cfg,
        )
    )
    assert out_int_status["ok"] is True
    assert out_int_status["job"]["key"] == "data:cn-leverage-daily"

    out_int_run = json.loads(
        await cos_sys_tool.ainvoke(
            {"action": "run_now", "key": "data:cn-leverage-daily"},
            config=int_cos_cfg,
        )
    )
    assert out_int_run["ok"] is True
    assert out_int_run["status"] == "queued"
    assert str(UUID(str(out_int_run["run_id"]))) == out_int_run["run_id"]


@pytest.mark.asyncio
async def test_data_jobs_multi_step_rollback_audit_chain_and_run_now_queueing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify §7.1 items 3 & 5:
    - Initial seed is v1 (`prev_version=None`, `enabled=False`, `notify_routes=[]`);
    - `run_now` on disabled task returns 400 ("任务已关闭");
    - 3 sequential updates produce v2 (prev=1), v3 (prev=2), v4 (prev=3) with complete audit entries;
    - `run_now` on enabled task only inserts a `queued` row with `triggered_by_user_id = actor_user_id` and valid UUID `run_id`;
    - 3 consecutive rollbacks step v4 -> v3 (writes v5, prev=2, restored_from=3) -> v2 (writes v6, prev=1, restored_from=2) -> v1 (writes v7, prev=None, restored_from=1), restoring both `enabled` and PM's `dalton_notify_routes["data:<job_key>"]`, and cancelling `queued` runs when restored to `enabled=False`;
    - 4th rollback returns HTTP 400 ("已处于最早配置版本，无法继续回退");
    - >200 updates do NOT truncate `audit_history`, and rolling back across >200 entries walks all the way back to v1.
    """
    store = _InMemoryAutomationsStore()
    _wire_store(monkeypatch, store)
    data_store = _InMemoryDataTaskStore()
    tiers = {
        USER_ID: "admin",
        "internal-a": "internal",
        "internal-b": "internal",
    }
    data_store.wire(monkeypatch, tiers)

    app = FastAPI()
    current_uid = {"uid": "internal-a"}
    app.dependency_overrides[get_current_user_id] = lambda: current_uid["uid"]
    app.include_router(dalton_router)
    http_client = TestClient(app, raise_server_exceptions=False)

    # 1) `run_now` when task is still disabled (v1) -> HTTP 400 "任务已关闭" and 0 runs inserted
    resp_run_disabled = http_client.post("/api/v1/dalton/system-jobs/data:cn-leverage-daily/run")
    assert resp_run_disabled.status_code == 400
    assert "任务已关闭" in resp_run_disabled.json()["detail"]
    assert len(data_store.runs) == 0

    # Rollback at initial v1 -> HTTP 400 "已处于最早配置版本，无法继续回退"
    resp_rb_initial = http_client.post("/api/v1/dalton/system-jobs/data:cn-leverage-daily/rollback")
    assert resp_rb_initial.status_code == 400
    assert "最早配置版本" in resp_rb_initial.json()["detail"]

    # 2) Update 1 -> v2 (prev=1): enable=True, routes=["feishu:user:ou_admin1"] by internal-a
    r_v2 = http_client.post(
        "/api/v1/dalton/system-jobs/data:cn-leverage-daily",
        json={"enabled": True, "notify_routes": ["feishu:user:ou_admin1"]},
    )
    assert r_v2.status_code == 200
    b_v2 = r_v2.json()
    assert b_v2["config_version"] == 2
    assert b_v2["active_version"] == 2
    assert b_v2["job"]["can_rollback"] is True

    # 3) Update 2 -> v3 (prev=2): routes=["feishu:user:ou_admin1", "feishu:chat:oc_macro_grp"] by internal-b
    current_uid["uid"] = "internal-b"
    r_v3 = http_client.post(
        "/api/v1/dalton/system-jobs/data:cn-leverage-daily",
        json={"notify_routes": ["feishu:user:ou_admin1", "feishu:chat:oc_macro_grp"]},
    )
    assert r_v3.status_code == 200
    b_v3 = r_v3.json()
    assert b_v3["config_version"] == 3
    assert b_v3["active_version"] == 3
    assert b_v3["job"]["enabled"] is True
    assert b_v3["job"]["notify_routes"] == ["feishu:user:ou_admin1", "feishu:chat:oc_macro_grp"]

    # 4) Update 3 -> v4 (prev=3): notify_routes=["feishu:user:ou_admin2"] by internal-a
    current_uid["uid"] = "internal-a"
    r_v4 = http_client.post(
        "/api/v1/dalton/system-jobs/data:cn-leverage-daily",
        json={"notify_routes": ["feishu:user:ou_admin2"]},
    )
    assert r_v4.status_code == 200
    b_v4 = r_v4.json()
    assert b_v4["config_version"] == 4
    assert b_v4["active_version"] == 4
    assert b_v4["job"]["notify_routes"] == ["feishu:user:ou_admin2"]

    # Enqueue a manual run while enabled=True at v4 -> inserts status='queued' with UUID run_id
    r_run_ok = http_client.post("/api/v1/dalton/system-jobs/data:cn-leverage-daily/run")
    assert r_run_ok.status_code == 200
    run_payload = r_run_ok.json()
    assert run_payload["status"] == "queued"
    queued_run_id = run_payload["run_id"]
    assert str(UUID(str(queued_run_id))) == queued_run_id
    assert len(data_store.runs) == 1
    assert data_store.runs[0]["run_id"] == queued_run_id
    assert data_store.runs[0]["status"] == "queued"
    assert data_store.runs[0]["triggered_by_user_id"] == "internal-a"

    # 5) Rollback 1 (v4 -> v3): non-admin member is blocked when rollback changes notify_routes;
    #    admin writes v5 (prev=2, restored_from=3), task remains enabled=True, queued run stays queued
    current_uid["uid"] = "internal-b"
    rb1_denied = http_client.post("/api/v1/dalton/system-jobs/data:cn-leverage-daily/rollback")
    assert rb1_denied.status_code == 403

    current_uid["uid"] = USER_ID
    rb1 = http_client.post("/api/v1/dalton/system-jobs/data:cn-leverage-daily/rollback")
    assert rb1.status_code == 200
    rb1_body = rb1.json()
    assert rb1_body["config_version"] == 5
    assert rb1_body["active_version"] == 5
    assert rb1_body["restored_from_version"] == 3
    assert rb1_body["job"]["enabled"] is True
    assert rb1_body["job"]["notify_routes"] == ["feishu:user:ou_admin1", "feishu:chat:oc_macro_grp"]
    assert rb1_body["job"]["can_rollback"] is True
    assert (
        data_store.user_model_prefs[USER_ID]["dalton_notify_routes"]["data:cn-leverage-daily"]
        == ["feishu:user:ou_admin1", "feishu:chat:oc_macro_grp"]
    )
    assert data_store.runs[0]["status"] == "queued"

    v5_entry = rb1_body["job"]["audit_history"][-1]
    assert v5_entry["version"] == 5
    assert v5_entry["prev_version"] == 2
    assert v5_entry["restored_from_version"] == 3
    assert v5_entry["action"] == "rollback"
    assert v5_entry["actor_user_id"] == USER_ID

    # 6) Rollback 2 (v3 -> v2): writes v6 (prev=1, restored_from=2)
    rb2 = http_client.post("/api/v1/dalton/system-jobs/data:cn-leverage-daily/rollback")
    assert rb2.status_code == 200
    rb2_body = rb2.json()
    assert rb2_body["config_version"] == 6
    assert rb2_body["active_version"] == 6
    assert rb2_body["restored_from_version"] == 2
    assert rb2_body["job"]["enabled"] is True
    assert rb2_body["job"]["notify_routes"] == ["feishu:user:ou_admin1"]
    assert rb2_body["job"]["can_rollback"] is True
    v6_entry = rb2_body["job"]["audit_history"][-1]
    assert v6_entry["version"] == 6
    assert v6_entry["prev_version"] == 1
    assert v6_entry["restored_from_version"] == 2
    assert v6_entry["action"] == "rollback"

    # 7) Rollback 3 (v2 -> v1): writes v7 (prev=None, restored_from=1), restores enabled=False & routes=[], cancels queued run!
    rb3 = http_client.post("/api/v1/dalton/system-jobs/data:cn-leverage-daily/rollback")
    assert rb3.status_code == 200
    rb3_body = rb3.json()
    assert rb3_body["config_version"] == 7
    assert rb3_body["active_version"] == 7
    assert rb3_body["restored_from_version"] == 1
    assert rb3_body["job"]["enabled"] is False
    assert rb3_body["job"]["notify_routes"] == []
    assert rb3_body["job"]["can_rollback"] is False
    assert rb3_body["job"]["can_run_now"] is False
    assert data_store.user_model_prefs[USER_ID]["dalton_notify_routes"]["data:cn-leverage-daily"] == []
    assert data_store.runs[0]["status"] == "cancelled"

    v7_entry = rb3_body["job"]["audit_history"][-1]
    assert v7_entry["version"] == 7
    assert v7_entry["prev_version"] is None
    assert v7_entry["restored_from_version"] == 1
    assert v7_entry["action"] == "rollback"

    # 8) Rollback 4 -> already at v1 (prev_version is None) -> returns HTTP 400
    rb4 = http_client.post("/api/v1/dalton/system-jobs/data:cn-leverage-daily/rollback")
    assert rb4.status_code == 400
    assert "最早配置版本" in rb4.json()["detail"]

    # 9) >200 updates do NOT truncate `audit_history`; v1 remains at index 0 and full rollback chain reaches v7 (restored_from=1)
    for step_idx in range(205):
        await system_jobs_mod.toggle_system_job(
            USER_ID,
            "data:cn-leverage-daily",
            enabled=bool(step_idx % 2 == 0),
            actor_user_id="internal-a",
        )
    full_hist = data_store.defs["cn-leverage-daily"]["audit_history"]
    assert len(full_hist) == 7 + 205
    assert full_hist[0]["version"] == 1
    for _ in range(205):
        last_rb = await system_jobs_mod.rollback_data_task_config("internal-b", "cn-leverage-daily")
    assert last_rb["restored_from_version"] == 7
    assert last_rb["job"]["enabled"] is False
    assert last_rb["job"]["can_rollback"] is False

    # 10) While a disabled task has a queued or running trial run (`trigger_source = 'manual'`),
    # enabling the task via `toggle_system_job` or rolling back to an enabled version via
    # `rollback_data_task_config` is rejected with "试跑进行中（run_id=…），结束后再开启" and does NOT
    # alter any task fields; once the trial run finishes, enabling and rollback succeed.
    # First create an enabled version -> disabled version on `jp-leverage-daily` so we can also test rollback:
    await system_jobs_mod.toggle_system_job(
        USER_ID,
        "data:jp-leverage-daily",
        enabled=True,
        notify_routes=["feishu:user:ou_admin1"],
        actor_user_id="internal-a",
    )
    await system_jobs_mod.toggle_system_job(
        USER_ID,
        "data:jp-leverage-daily",
        enabled=False,
        actor_user_id="internal-a",
    )
    jp_def_before = json.loads(json.dumps(data_store.defs["jp-leverage-daily"]))
    jp_routes_before = list(
        data_store.user_model_prefs[USER_ID]["dalton_notify_routes"]["data:jp-leverage-daily"]
    )
    assert jp_def_before["enabled"] is False

    trial_run_row = {
        "run_id": "11111111-2222-3333-4444-555555555555",
        "job_key": "jp-leverage-daily",
        "trigger_source": "manual",
        "triggered_by_user_id": "internal-a",
        "scheduled_slot_utc": "2026-11-08T12:00:00+00:00",
        "deadline_utc": "2026-11-08T12:30:00+00:00",
        "status": "queued",
        "exit_code": None,
        "failure_reason": None,
        "started_at": None,
        "completed_at": None,
        "created_at": "2026-11-08T12:00:00+00:00",
    }
    data_store.runs.append(trial_run_row)

    for active_status in ("queued", "starting", "running"):
        trial_run_row["status"] = active_status
        with pytest.raises(
            ValueError,
            match="试跑进行中（run_id=11111111-2222-3333-4444-555555555555），结束后再开启",
        ):
            await system_jobs_mod.toggle_system_job(
                USER_ID,
                "data:jp-leverage-daily",
                enabled=True,
                notify_routes=["feishu:user:ou_admin2"],
                actor_user_id="internal-b",
            )
        assert data_store.defs["jp-leverage-daily"] == jp_def_before
        assert (
            data_store.user_model_prefs[USER_ID]["dalton_notify_routes"]["data:jp-leverage-daily"]
            == jp_routes_before
        )

        with pytest.raises(
            ValueError,
            match="试跑进行中（run_id=11111111-2222-3333-4444-555555555555），结束后再开启",
        ):
            await system_jobs_mod.rollback_data_task_config(
                "internal-b",
                "jp-leverage-daily",
            )
        assert data_store.defs["jp-leverage-daily"] == jp_def_before
        assert (
            data_store.user_model_prefs[USER_ID]["dalton_notify_routes"]["data:jp-leverage-daily"]
            == jp_routes_before
        )

    # Once the trial run reaches a terminal status, rollback to enabled and toggle enable both succeed
    trial_run_row["status"] = "succeeded"
    rb_after_trial = await system_jobs_mod.rollback_data_task_config(
        "internal-b",
        "jp-leverage-daily",
    )
    assert rb_after_trial["ok"] is True
    assert rb_after_trial["job"]["enabled"] is True

    await system_jobs_mod.toggle_system_job(
        USER_ID,
        "data:jp-leverage-daily",
        enabled=False,
        actor_user_id="internal-a",
    )
    en_after_trial = await system_jobs_mod.toggle_system_job(
        USER_ID,
        "data:jp-leverage-daily",
        enabled=True,
        actor_user_id="internal-a",
    )
    assert en_after_trial["ok"] is True
    assert en_after_trial["job"]["enabled"] is True


@pytest.mark.asyncio
async def test_data_jobs_notify_route_preference_guard_and_auto_prune_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify §7.1 item 4:
    - Direct add/modify/delete of `data:*` in `dalton_notify_routes` via `apply_dalton_notify_preference_patch` raises HTTP 400;
    - Modifying non-`data:*` keys is unaffected;
    - When the primary admin (`USER_ID`) deletes a personal notify target and triggers auto-pruning of `data:<job_key>`, `apply_dalton_notify_preference_patch` writes `action = "auto_prune_target"` and bumps `config_version` / `active_version` in the same transaction.
    """
    from fastapi import HTTPException
    import src.dalton.llm.model_prefs as model_prefs_mod
    import src.server.database.pool as pool_mod
    import src.server.database.user as user_db_mod

    store = _InMemoryAutomationsStore()
    _wire_store(monkeypatch, store)
    data_store = _InMemoryDataTaskStore()
    tiers = {USER_ID: "admin", "internal-a": "internal"}
    data_store.wire(monkeypatch, tiers)

    # First configure `data:cn-leverage-daily` through the official toggle API -> v2
    res_toggle = await system_jobs_mod.toggle_system_job(
        USER_ID,
        "data:cn-leverage-daily",
        enabled=True,
        notify_routes=["feishu:user:ou_removed", "feishu:chat:oc_grp1"],
        actor_user_id="internal-a",
    )
    assert res_toggle["config_version"] == 2
    assert res_toggle["active_version"] == 2

    # Seed primary admin's personal targets and another automation route in `data_store`
    data_store.user_model_prefs[USER_ID]["dalton_notify_targets"] = [
        "feishu:user:ou_kept",
        "feishu:user:ou_removed",
    ]
    data_store.user_model_prefs[USER_ID]["dalton_notify_routes"]["automation:a-1"] = [
        "feishu:user:ou_kept"
    ]

    async def _fake_lock_prefs(user_id: str, *, conn: Any = None) -> dict[str, Any]:
        _ = conn
        return {
            "user_id": user_id,
            "model_preference": json.loads(json.dumps(data_store.user_model_prefs.get(user_id, {}))),
            "other_preference": {},
        }

    async def _fake_upsert_prefs(
        user_id: str,
        *,
        model_preference: dict[str, Any] | None = None,
        conn: Any = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        _ = conn
        mp = dict(data_store.user_model_prefs.get(user_id, {}))
        for k, v in (model_preference or {}).items():
            if v is None:
                mp.pop(k, None)
            elif isinstance(v, dict) and isinstance(mp.get(k), dict):
                merged = dict(mp[k])
                for sk, sv in v.items():
                    if sv is None:
                        merged.pop(sk, None)
                    else:
                        merged[sk] = sv
                mp[k] = merged
            else:
                mp[k] = v
        data_store.user_model_prefs[user_id] = mp
        return {"user_id": user_id, "model_preference": mp, "other_preference": {}}

    fake_get_prefs = create_autospec(user_db_mod.get_user_preferences, side_effect=_fake_lock_prefs)
    monkeypatch.setattr(user_db_mod, "get_user_preferences", fake_get_prefs)
    monkeypatch.setattr(model_prefs_mod, "get_user_preferences", fake_get_prefs)
    monkeypatch.setattr(
        user_db_mod,
        "lock_user_preferences",
        create_autospec(user_db_mod.lock_user_preferences, side_effect=_fake_lock_prefs),
    )
    monkeypatch.setattr(
        user_db_mod,
        "upsert_user_preferences",
        create_autospec(user_db_mod.upsert_user_preferences, side_effect=_fake_upsert_prefs),
    )
    monkeypatch.setattr(
        user_db_mod,
        "invalidate_user_prefs_cache",
        create_autospec(user_db_mod.invalidate_user_prefs_cache, return_value=None),
    )
    monkeypatch.setattr(
        user_db_mod,
        "invalidate_user_profile_cache",
        create_autospec(user_db_mod.invalidate_user_profile_cache, return_value=None),
    )
    monkeypatch.setattr(
        pool_mod,
        "get_db_connection",
        system_jobs_mod.get_db_connection,
    )

    # 1) Direct modify/add/delete of `data:*` in `dalton_notify_routes` raises HTTP 400
    for bad_routes in (
        {"data:cn-leverage-daily": ["feishu:user:ou_kept"]},
        {"data:jp-leverage-daily": ["feishu:user:ou_kept"]},
        {"data:cn-leverage-daily": None},
    ):
        with pytest.raises(HTTPException) as exc_info:
            await model_prefs_mod.apply_dalton_notify_preference_patch(
                USER_ID,
                {"dalton_notify_routes": bad_routes},
            )
        assert exc_info.value.status_code == 400
        assert "data:" in str(exc_info.value.detail)

    # 2) Modifying non-`data:*` route succeeds and does NOT change `cn-leverage-daily` version
    await model_prefs_mod.apply_dalton_notify_preference_patch(
        USER_ID,
        {"dalton_notify_routes": {"automation:a-1": ["feishu:user:ou_kept", "feishu:user:ou_removed"]}},
    )
    assert data_store.defs["cn-leverage-daily"]["config_version"] == 2

    # 3) Removing `feishu:user:ou_removed` from `dalton_notify_targets` auto-prunes `data:cn-leverage-daily`
    # and writes an `auto_prune_target` audit entry (v3, prev=2) in the same transaction
    await model_prefs_mod.apply_dalton_notify_preference_patch(
        USER_ID,
        {"dalton_notify_targets": ["feishu:user:ou_kept"]},
    )
    assert data_store.user_model_prefs[USER_ID]["dalton_notify_routes"]["data:cn-leverage-daily"] == [
        "feishu:chat:oc_grp1"
    ]
    def_row = data_store.defs["cn-leverage-daily"]
    assert def_row["config_version"] == 3
    assert def_row["active_version"] == 3
    last_audit = def_row["audit_history"][-1]
    assert last_audit["version"] == 3
    assert last_audit["prev_version"] == 2
    assert last_audit["action"] == "auto_prune_target"
    assert last_audit["actor_user_id"] == USER_ID
    assert last_audit["changes"] == {
        "notify_routes": {
            "old": ["feishu:user:ou_removed", "feishu:chat:oc_grp1"],
            "new": ["feishu:chat:oc_grp1"],
        }
    }
    # Snapshots always carry the schedule, so a rollback to them restores it.
    assert last_audit["snapshot"] == {
        "enabled": True,
        "notify_routes": ["feishu:chat:oc_grp1"],
        "cron_expr": "45 17 * * 1-5",
        "timezone": "Asia/Shanghai",
    }

    # 4) `add_dalton_personal_notify_target` shrinking `data:*` routes (via `_validate_and_prune_notify_target_refs`)
    # also writes an `auto_prune_target` audit entry and increments `config_version` / `active_version` in the same transaction
    data_store.user_model_prefs[USER_ID]["dalton_notify_routes"]["data:cn-leverage-daily"] = [
        "feishu:user:ou_dangling",
        "feishu:chat:oc_grp1",
    ]
    await model_prefs_mod.add_dalton_personal_notify_target(
        USER_ID,
        target="feishu:user:ou_new_person",
        label="新成员",
    )
    assert data_store.user_model_prefs[USER_ID]["dalton_notify_routes"]["data:cn-leverage-daily"] == [
        "feishu:chat:oc_grp1"
    ]
    assert def_row["config_version"] == 4
    assert def_row["active_version"] == 4
    add_prune_audit = def_row["audit_history"][-1]
    assert add_prune_audit["version"] == 4
    assert add_prune_audit["prev_version"] == 3
    assert add_prune_audit["action"] == "auto_prune_target"
    assert add_prune_audit["actor_user_id"] == USER_ID
    assert add_prune_audit["changes"] == {
        "notify_routes": {
            "old": ["feishu:user:ou_dangling", "feishu:chat:oc_grp1"],
            "new": ["feishu:chat:oc_grp1"],
        }
    }
    assert add_prune_audit["snapshot"] == {
        "enabled": True,
        "notify_routes": ["feishu:chat:oc_grp1"],
        "cron_expr": "45 17 * * 1-5",
        "timezone": "Asia/Shanghai",
    }

    # 5) `toggle_system_job` with a Feishu group route:
    #    - fetches the group list BEFORE acquiring `lock_user_preferences` only when adding a group;
    #    - when bridge is unavailable, pure deletion and unchanged keep succeed, while adding a new group returns 503;
    #    - when pre-lock routes are stale, redoes once outside the lock and succeeds;
    #    - when still inconsistent on the redo, returns 409.
    import src.dalton.notify.groups as groups_mod

    order_events: list[str] = []

    async def _discover_spy() -> list[dict[str, str]]:
        order_events.append("discover_feishu_notify_groups")
        return [
            {"chat_id": "oc_grp1", "name": "投研群1"},
            {"chat_id": "oc_grp2", "name": "投研群2"},
        ]

    async def _lock_spy(user_id: str, *, conn: Any = None) -> dict[str, Any]:
        order_events.append("lock_user_preferences")
        return await _fake_lock_prefs(user_id, conn=conn)

    groups_mod.discover_feishu_notify_groups.side_effect = _discover_spy
    system_jobs_mod.lock_user_preferences.side_effect = _lock_spy
    await system_jobs_mod.toggle_system_job(
        USER_ID,
        "data:cn-leverage-daily",
        notify_routes=["feishu:chat:oc_grp1", "feishu:chat:oc_grp2"],
        actor_user_id="internal-a",
    )
    assert order_events == [
        "discover_feishu_notify_groups",
        "lock_user_preferences",
    ]

    # Bridge unavailable: pure deletion ([oc_grp1, oc_grp2] -> [oc_grp1]) and keep ([oc_grp1]) succeed
    order_events.clear()

    async def _discover_unavailable() -> list[dict[str, str]]:
        order_events.append("discover_feishu_notify_groups")
        raise groups_mod.FeishuGroupsUnavailable("bridge down")

    groups_mod.discover_feishu_notify_groups.side_effect = _discover_unavailable
    res_del = await system_jobs_mod.toggle_system_job(
        USER_ID,
        "data:cn-leverage-daily",
        notify_routes=["feishu:chat:oc_grp1"],
        actor_user_id="internal-a",
    )
    assert res_del["notify_routes"] == ["feishu:chat:oc_grp1"]
    assert "discover_feishu_notify_groups" not in order_events

    order_events.clear()
    res_keep = await system_jobs_mod.toggle_system_job(
        USER_ID,
        "data:cn-leverage-daily",
        notify_routes=["feishu:chat:oc_grp1"],
        actor_user_id="internal-a",
    )
    assert res_keep["notify_routes"] == ["feishu:chat:oc_grp1"]
    assert "discover_feishu_notify_groups" not in order_events

    # Bridge unavailable + adding new group -> 503
    order_events.clear()
    with pytest.raises(HTTPException) as exc_503:
        await system_jobs_mod.toggle_system_job(
            USER_ID,
            "data:cn-leverage-daily",
            notify_routes=["feishu:chat:oc_grp1", "feishu:chat:oc_new"],
            actor_user_id="internal-a",
        )
    assert exc_503.value.status_code == 503
    assert order_events == [
        "discover_feishu_notify_groups",
        "lock_user_preferences",
    ]

    # Pre-lock routes stale: unlocked get_user_preferences sees [oc_grp1, oc_grp2],
    # locked sees [oc_grp1] -> attempt 1 rolls back, discovers outside lock, attempt 2 succeeds.
    order_events.clear()
    groups_mod.discover_feishu_notify_groups.side_effect = _discover_spy

    async def _stale_get_prefs(user_id: str) -> dict[str, Any]:
        _ = user_id
        return {
            "model_preference": {
                "dalton_notify_routes": {
                    "data:cn-leverage-daily": [
                        "feishu:chat:oc_grp1",
                        "feishu:chat:oc_grp2",
                    ]
                }
            },
            "other_preference": {},
        }

    system_jobs_mod.get_user_preferences.side_effect = _stale_get_prefs
    res_redo = await system_jobs_mod.toggle_system_job(
        USER_ID,
        "data:cn-leverage-daily",
        notify_routes=["feishu:chat:oc_grp1", "feishu:chat:oc_grp2"],
        actor_user_id="internal-a",
    )
    assert res_redo["notify_routes"] == ["feishu:chat:oc_grp1", "feishu:chat:oc_grp2"]
    assert order_events == [
        "lock_user_preferences",
        "discover_feishu_notify_groups",
        "lock_user_preferences",
    ]

    # Still inconsistent on the redo -> 409
    data_store.user_model_prefs[USER_ID]["dalton_notify_routes"][
        "data:cn-leverage-daily"
    ] = ["feishu:chat:oc_grp1"]
    lock_calls = 0

    async def _shifting_lock_spy(user_id: str, *, conn: Any = None) -> dict[str, Any]:
        nonlocal lock_calls
        _ = (user_id, conn)
        lock_calls += 1
        order_events.append("lock_user_preferences")
        if lock_calls == 1:
            return {
                "model_preference": {
                    "dalton_notify_routes": {
                        "data:cn-leverage-daily": ["feishu:chat:oc_grp1"]
                    }
                },
                "other_preference": {},
            }
        return {
            "model_preference": {
                "dalton_notify_routes": {"data:cn-leverage-daily": []}
            },
            "other_preference": {},
        }

    order_events.clear()
    system_jobs_mod.lock_user_preferences.side_effect = _shifting_lock_spy
    with pytest.raises(HTTPException) as exc_409:
        await system_jobs_mod.toggle_system_job(
            USER_ID,
            "data:cn-leverage-daily",
            notify_routes=["feishu:chat:oc_grp1", "feishu:chat:oc_grp2"],
            actor_user_id="internal-a",
        )
    assert exc_409.value.status_code == 409
    assert exc_409.value.detail == "配置刚被其他人修改，请重试"


@pytest.mark.asyncio
async def test_pr12_data_jobs_schedule_routes_rollback_and_cos_conversation_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 1-2 Item 4: Manage `data:*` schedule (`cron_expr`, `timezone`), `notify_routes`, `rollback`, and `run_now` in conversation (`dalton_system_jobs`)."""
    store = _InMemoryAutomationsStore()
    _wire_store(monkeypatch, store)
    data_store = _InMemoryDataTaskStore()
    tiers = {
        USER_ID: "admin",
        "internal-a": "internal",
        "external-guest": "external",
    }
    data_store.wire(monkeypatch, tiers)
    monkeypatch.setattr(
        system_jobs_mod,
        "_call_host_bridge",
        create_autospec(
            system_jobs_mod._call_host_bridge,
            return_value=(200, {"ok": True, "jobs": []}),
        ),
    )

    cos_sys_tool = {t.name: t for t in build_director_tools(role="chief_of_staff")}[
        "dalton_system_jobs"
    ]
    int_cfg = {"configurable": {"user_id": "internal-a", "workspace_id": "home"}}
    ext_cfg = {"configurable": {"user_id": "external-guest", "workspace_id": "home"}}

    # 1) External user cannot see `data:*` in `list` and cannot modify schedule/routes or rollback
    ext_list_out = json.loads(
        await cos_sys_tool.ainvoke({"action": "list"}, config=ext_cfg)
    )
    assert ext_list_out["ok"] is True
    assert not [j for j in ext_list_out["jobs"] if j["scope"] == "data"]

    for ext_action_payload in (
        {
            "action": "update",
            "key": "data:softbank-nav-monitor",
            "cron_expr": "30 8 * * 1-5",
            "timezone": "Asia/Tokyo",
        },
        {
            "action": "rollback",
            "key": "data:softbank-nav-monitor",
        },
    ):
        ext_mut_out = json.loads(
            await cos_sys_tool.ainvoke(ext_action_payload, config=ext_cfg)
        )
        assert ext_mut_out["ok"] is False
        assert ext_mut_out["error"] == "forbidden_internal"

    # 2) Invalid cron_expr or invalid timezone rejected with clear explanation
    bad_cron_out = json.loads(
        await cos_sys_tool.ainvoke(
            {
                "action": "update",
                "key": "data:softbank-nav-monitor",
                "cron_expr": "not a valid cron",
            },
            config=int_cfg,
        )
    )
    assert bad_cron_out["ok"] is False
    assert "非法 cron 表达式" in bad_cron_out["message"]

    bad_tz_out = json.loads(
        await cos_sys_tool.ainvoke(
            {
                "action": "update",
                "key": "data:softbank-nav-monitor",
                "timezone": "Mars/Olympus_Mons",
            },
            config=int_cfg,
        )
    )
    assert bad_tz_out["ok"] is False
    assert "非法时区" in bad_tz_out["message"]

    # 3) Internal user updates schedule (`cron_expr`, `timezone`) and `notify_routes`, then enables -> versions v2, v3 with audit snapshots
    orig_status = json.loads(
        await cos_sys_tool.ainvoke(
            {"action": "status", "key": "data:softbank-nav-monitor"},
            config=int_cfg,
        )
    )
    orig_cron = orig_status["job"]["schedule"]
    orig_tz = orig_status["job"]["timezone"]

    upd_v2 = json.loads(
        await cos_sys_tool.ainvoke(
            {
                "action": "update",
                "key": "data:softbank-nav-monitor",
                "cron_expr": "45 16 * * 1-5",
                "timezone": "Asia/Tokyo",
                "notify_routes": ["feishu:chat:oc_macro_grp"],
            },
            config=int_cfg,
        )
    )
    assert upd_v2["ok"] is True
    assert upd_v2["config_version"] == 2
    assert upd_v2["job"]["schedule"] == "45 16 * * 1-5"
    assert upd_v2["job"]["timezone"] == "Asia/Tokyo"
    assert upd_v2["job"]["notify_routes"] == ["feishu:chat:oc_macro_grp"]
    v2_audit = upd_v2["job"]["audit_history"][-1]
    assert v2_audit["version"] == 2
    assert v2_audit["prev_version"] == 1
    assert v2_audit["changes"]["cron_expr"] == {
        "old": orig_cron,
        "new": "45 16 * * 1-5",
    }
    assert v2_audit["changes"]["timezone"] == {
        "old": orig_tz,
        "new": "Asia/Tokyo",
    }
    assert v2_audit["snapshot"]["cron_expr"] == "45 16 * * 1-5"
    assert v2_audit["snapshot"]["timezone"] == "Asia/Tokyo"

    upd_v3 = json.loads(
        await cos_sys_tool.ainvoke(
            {
                "action": "enable",
                "key": "data:softbank-nav-monitor",
                "cron_expr": "15 9 * * 1-5",
                "timezone": "Asia/Shanghai",
            },
            config=int_cfg,
        )
    )
    assert upd_v3["ok"] is True
    assert upd_v3["config_version"] == 3
    assert upd_v3["job"]["enabled"] is True
    assert upd_v3["job"]["schedule"] == "15 9 * * 1-5"
    assert upd_v3["job"]["timezone"] == "Asia/Shanghai"

    # 4) `run_now` on enabled `data:*` succeeds and clearly states `where_to_check`
    run_out = json.loads(
        await cos_sys_tool.ainvoke(
            {"action": "run_now", "key": "data:softbank-nav-monitor"},
            config=int_cfg,
        )
    )
    assert run_out["ok"] is True
    assert run_out["status"] == "queued"
    assert "数据任务面板" in run_out["where_to_check"]
    assert run_out["where_to_check"] in run_out["message"]

    # 5) Rollback v3 -> v2 restores previous schedule ("45 16 * * 1-5", "Asia/Tokyo") and enabled=False;
    #    second rollback v2 -> v1 restores original manifest schedule (orig_cron, orig_tz).
    rb_to_v2 = json.loads(
        await cos_sys_tool.ainvoke(
            {"action": "rollback", "key": "data:softbank-nav-monitor"},
            config=int_cfg,
        )
    )
    assert rb_to_v2["ok"] is True
    assert rb_to_v2["restored_from_version"] == 2
    assert rb_to_v2["job"]["enabled"] is False
    assert rb_to_v2["job"]["schedule"] == "45 16 * * 1-5"
    assert rb_to_v2["job"]["timezone"] == "Asia/Tokyo"
    assert rb_to_v2["job"]["notify_routes"] == ["feishu:chat:oc_macro_grp"]

    rb_to_v1_denied = json.loads(
        await cos_sys_tool.ainvoke(
            {"action": "rollback", "key": "data:softbank-nav-monitor"},
            config=int_cfg,
        )
    )
    assert rb_to_v1_denied["ok"] is False

    admin_cfg = {"configurable": {"user_id": USER_ID}}
    rb_to_v1 = json.loads(
        await cos_sys_tool.ainvoke(
            {"action": "rollback", "key": "data:softbank-nav-monitor"},
            config=admin_cfg,
        )
    )
    assert rb_to_v1["ok"] is True
    assert rb_to_v1["restored_from_version"] == 1
    assert rb_to_v1["job"]["schedule"] == orig_cron
    assert rb_to_v1["job"]["timezone"] == orig_tz
    assert rb_to_v1["job"]["notify_routes"] == []


def _data_snapshot(enabled: bool, routes: list[str], notify_enabled: bool) -> dict[str, Any]:
    return {
        "enabled": enabled,
        "notify_routes": list(routes),
        "notify_enabled": notify_enabled,
        "cron_expr": "0 8 * * *",
        "timezone": "Asia/Shanghai",
    }


def _seed_data_def(
    store: _InMemoryDataTaskStore,
    job_key: str,
    *,
    mode: str,
    deleted_at: str | None = None,
    row_routes: list[str] | None = None,
) -> None:
    store.defs[job_key] = {
        "job_key": job_key,
        "enabled": True,
        "paused_by_user": False,
        "notify_enabled": True,
        "notify_routes": list(row_routes or ["feishu:user:ou_row_only"]),
        "notify_storage_mode": mode,
        "config_version": 2,
        "active_version": 2,
        "cron_expr": "15 4 * * *",
        "timezone": "Asia/Shanghai",
        "deleted_at": deleted_at,
        "consecutive_failures": 0,
        "updated_by": "internal-a",
        "updated_at": "2026-11-08T00:00:00+00:00",
        "audit_history": [
            {
                "version": 1,
                "prev_version": None,
                "action": "seed",
                "snapshot": _data_snapshot(False, ["feishu:user:ou_admin1"], False),
            },
            {
                "version": 2,
                "prev_version": 1,
                "action": "update",
                "snapshot": _data_snapshot(True, ["feishu:user:ou_admin2"], True),
            },
        ],
    }


@pytest.mark.asyncio
async def test_old_data_task_exits_refuse_and_hide_a_deleted_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deleted data task is absent from the list, and the old exits 404."""
    from fastapi import HTTPException

    store = _InMemoryAutomationsStore()
    _wire_store(monkeypatch, store)
    data_store = _InMemoryDataTaskStore()
    data_store.wire(monkeypatch, {USER_ID: "admin"})
    monkeypatch.setattr(
        system_jobs_mod,
        "_call_host_bridge",
        create_autospec(
            system_jobs_mod._call_host_bridge,
            return_value=(200, {"ok": True, "jobs": []}),
        ),
    )
    job_key = next(iter(system_jobs_mod._get_data_tasks_manifest_map()))
    _seed_data_def(
        data_store,
        job_key,
        mode="legacy",
        deleted_at="2026-11-01T00:00:00+00:00",
    )

    listed = await system_jobs_mod.list_system_jobs(USER_ID)
    data_keys = [job["job_key"] for job in listed["jobs"] if job["scope"] == "data"]
    assert job_key not in data_keys
    assert len(data_keys) == len(system_jobs_mod._get_data_tasks_manifest_map()) - 1

    with pytest.raises(HTTPException) as toggled:
        await system_jobs_mod.toggle_system_job(
            USER_ID,
            f"data:{job_key}",
            enabled=False,
            actor_user_id=USER_ID,
        )
    assert toggled.value.status_code == 404
    assert toggled.value.detail == "Automation not found"
    with pytest.raises(HTTPException) as rescheduled:
        await system_jobs_mod.toggle_system_job(
            USER_ID,
            f"data:{job_key}",
            cron_expr="0 9 * * *",
            actor_user_id=USER_ID,
        )
    assert rescheduled.value.status_code == 404
    assert data_store.defs[job_key]["enabled"] is True
    assert data_store.defs[job_key]["cron_expr"] == "15 4 * * *"

    with pytest.raises(HTTPException) as ran:
        await system_jobs_mod.run_system_job_now(USER_ID, f"data:{job_key}")
    assert ran.value.status_code == 404
    assert ran.value.detail == "Automation not found"
    assert data_store.runs == []

    before = len(data_store.job_key_queries)
    with pytest.raises(HTTPException) as status:
        await system_jobs_mod.get_system_job_status(USER_ID, f"data:{job_key}")
    assert status.value.status_code == 404
    assert status.value.detail == "Automation not found"
    status_sql = " ".join(data_store.job_key_queries[before:])
    assert "deleted_at" in status_sql


@pytest.mark.asyncio
async def test_data_task_rollback_follows_notify_storage_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """legacy writes the preference item; task_row writes the task row and leaves prefs."""
    store = _InMemoryAutomationsStore()
    _wire_store(monkeypatch, store)
    data_store = _InMemoryDataTaskStore()
    data_store.wire(monkeypatch, {USER_ID: "admin", "internal-a": "internal"})
    monkeypatch.setattr(
        system_jobs_mod,
        "_call_host_bridge",
        create_autospec(
            system_jobs_mod._call_host_bridge,
            return_value=(200, {"ok": True, "jobs": []}),
        ),
    )
    legacy_key, task_row_key = list(system_jobs_mod._get_data_tasks_manifest_map())[:2]
    _seed_data_def(data_store, legacy_key, mode="legacy")
    _seed_data_def(data_store, task_row_key, mode="task_row")
    data_store.user_model_prefs[USER_ID]["dalton_notify_routes"] = {
        f"data:{legacy_key}": ["feishu:user:ou_admin2"],
        f"data:{task_row_key}": ["feishu:user:ou_kept"],
    }

    with pytest.raises(PermissionError, match="管理员"):
        await system_jobs_mod.rollback_data_task_config("internal-a", legacy_key)
    with pytest.raises(PermissionError, match="管理员"):
        await system_jobs_mod.rollback_data_task_config("internal-a", task_row_key)

    legacy = await system_jobs_mod.rollback_data_task_config(USER_ID, legacy_key)
    assert legacy["job"]["notify_routes"] == ["feishu:user:ou_admin1"]
    assert legacy["job"]["enabled"] is False
    assert (
        data_store.user_model_prefs[USER_ID]["dalton_notify_routes"][f"data:{legacy_key}"]
        == ["feishu:user:ou_admin1"]
    )
    assert data_store.defs[legacy_key]["notify_routes"] == ["feishu:user:ou_row_only"]
    assert data_store.defs[legacy_key]["notify_enabled"] is False
    assert legacy["job"]["audit_history"][-1]["snapshot"]["notify_enabled"] is False

    task_row = await system_jobs_mod.rollback_data_task_config(USER_ID, task_row_key)
    assert task_row["job"]["notify_routes"] == ["feishu:user:ou_admin1"]
    assert task_row["job"]["notify_enabled"] is False
    assert data_store.defs[task_row_key]["notify_routes"] == ["feishu:user:ou_admin1"]
    assert data_store.defs[task_row_key]["notify_enabled"] is False
    assert (
        data_store.user_model_prefs[USER_ID]["dalton_notify_routes"][f"data:{task_row_key}"]
        == ["feishu:user:ou_kept"]
    )
    snap = task_row["job"]["audit_history"][-1]["snapshot"]
    assert snap["notify_enabled"] is False
    assert snap["notify_routes"] == ["feishu:user:ou_admin1"]
    assert task_row["job"]["audit_history"][-1]["changes"]["notify_routes"]["old"] == [
        "feishu:user:ou_row_only"
    ]

    listed = await system_jobs_mod.list_system_jobs(USER_ID)
    listed_row = next(job for job in listed["jobs"] if job.get("job_key") == task_row_key)
    assert listed_row["notify_routes"] == ["feishu:user:ou_admin1"]


@pytest.mark.asyncio
async def test_phase1_c2_and_row7_system_jobs_lead_discovery_toggle_and_run_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§3.2 Row 7 & C2 in system_jobs:
    - _discover_company_workspaces includes bound company units where user is lead_analyst_user_id.
    - toggle_system_job & run_system_job_now enforce active unit lead_analyst_user_id (allowing PM actor).
    """
    from contextlib import asynccontextmanager
    from unittest.mock import create_autospec
    from psycopg import AsyncConnection, AsyncCursor
    from src.dalton import settings as dalton_settings
    from src.dalton.autonomy import system_jobs as sj_mod
    from src.dalton.database import coverage_units as cu_db

    ws_id = "11111111-1111-1111-1111-111111111111"
    monkeypatch.setattr(dalton_settings, "is_coverage_units_enabled", lambda: True)
    monkeypatch.setattr(sj_mod, "is_coverage_units_enabled", lambda: True)
    monkeypatch.setattr(sj_mod, "is_pm_user", lambda uid: str(uid) == "u-pm")

    unit_row = {
        "unit_id": "u-nvda",
        "workspace_id": ws_id,
        "owner_user_id": "u-owner",
        "lead_analyst_user_id": "u-lead",
        "kind": "company",
        "status": "active",
        "ticker": "NVDA",
    }
    monkeypatch.setattr(
        cu_db,
        "list_coverage_units",
        create_autospec(cu_db.list_coverage_units, return_value=[unit_row]),
    )
    monkeypatch.setattr(
        cu_db,
        "get_active_unit_by_workspace",
        create_autospec(cu_db.get_active_unit_by_workspace, return_value=unit_row),
    )

    # Mock empty workspaces query so only lead unit discovery contributes ws_id
    cur = create_autospec(AsyncCursor, instance=True)
    cur.fetchall.return_value = []

    @asynccontextmanager
    async def _cursor(**_kw):
        yield cur

    conn = create_autospec(AsyncConnection, instance=True)
    conn.cursor.side_effect = _cursor

    @asynccontextmanager
    async def _pool_conn(c=None):
        yield conn

    monkeypatch.setattr(sj_mod, "get_db_connection", _pool_conn)
    discovered = await sj_mod._discover_company_workspaces("u-lead", [])
    assert ws_id in discovered

    # C2: non-lead owner rejected on toggle & run_now; PM allowed as actor when owner=u-lead
    monkeypatch.setattr(
        sj_mod,
        "_resolve_company_workspace_id",
        create_autospec(sj_mod._resolve_company_workspace_id, return_value=ws_id),
    )
    with pytest.raises(PermissionError, match="u-lead"):
        await sj_mod.toggle_system_job("u-owner", "company:NVDA", True, actor_user_id="u-owner")
    with pytest.raises(PermissionError, match="u-lead"):
        await sj_mod.run_system_job_now("u-owner", "company:NVDA", actor_user_id="u-owner")
    with pytest.raises(PermissionError, match="PM"):
        await sj_mod.run_system_job_now("u-lead", "company:NVDA", actor_user_id="u-colleague")

    monkeypatch.setattr(
        sj_mod,
        "get_tracking_status",
        create_autospec(
            sj_mod.get_tracking_status,
            return_value={"ticker": "NVDA", "status": "active", "tasks": []},
        ),
    )
    monkeypatch.setattr(
        sj_mod,
        "list_all_user_automations",
        create_autospec(
            sj_mod.list_all_user_automations,
            return_value=[
                {
                    "automation_id": "a-watch",
                    "user_id": "u-lead",
                    "name": "dalton-nvda-watch",
                    "workspace_id": ws_id,
                    "status": "active",
                }
            ],
        ),
    )
    trig_mock = create_autospec(
        sj_mod._trigger_automation_row_async,
        return_value={"automation_id": "a-watch", "execution_id": "exec-pm"},
    )
    monkeypatch.setattr(sj_mod, "_trigger_automation_row_async", trig_mock)
    pm_res = await sj_mod.run_system_job_now("u-lead", "company:NVDA", actor_user_id="u-pm")
    assert pm_res["ok"] is True
    assert pm_res["execution_id"] == "exec-pm"


@pytest.mark.asyncio
async def test_data_task_weixin_route_requires_primary_admin_owner_and_validates_against_pm_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Public data task WeChat targets validate against delivery owner (primary admin) and reject other editors."""
    store = _InMemoryAutomationsStore()
    _wire_store(monkeypatch, store)
    data_store = _InMemoryDataTaskStore()
    tiers = {
        USER_ID: "admin",
        "internal-colleague": "internal",
    }
    data_store.wire(monkeypatch, tiers)

    loaded_for: list[str | None] = []

    async def _fake_load_bound_dm_targets(
        user_id: str | None, *, conn: Any = None
    ) -> set[str]:
        _ = conn
        loaded_for.append(user_id)
        if user_id == USER_ID:
            return {"feishu:user:ou_admin1", "weixin:user:wx_pm_active"}
        if user_id == "internal-colleague":
            return {"feishu:user:ou_colleague", "weixin:user:wx_colleague"}
        return set()

    monkeypatch.setattr(
        system_jobs_mod,
        "load_bound_dm_targets",
        create_autospec(
            system_jobs_mod.load_bound_dm_targets,
            side_effect=_fake_load_bound_dm_targets,
        ),
    )

    # 1. Non-owner internal member cannot configure a WeChat target (even their own or PM's)
    with pytest.raises(PermissionError, match="首位管理员本人配置"):
        await system_jobs_mod.toggle_system_job(
            "internal-colleague",
            "data:cn-leverage-daily",
            notify_routes=["weixin:user:wx_colleague"],
        )
    with pytest.raises(PermissionError, match="首位管理员本人配置"):
        await system_jobs_mod.toggle_system_job(
            "internal-colleague",
            "data:cn-leverage-daily",
            notify_routes=["weixin:user:wx_pm_active"],
        )

    # 2. Primary admin cannot add someone else's WeChat ID
    with pytest.raises(ValueError, match="个人微信"):
        await system_jobs_mod.toggle_system_job(
            USER_ID,
            "data:cn-leverage-daily",
            notify_routes=["weixin:user:wx_colleague"],
        )
    assert loaded_for[-1] == USER_ID

    # 3. Primary admin can configure their own active WeChat target (validated against PM binding)
    res = await system_jobs_mod.toggle_system_job(
        USER_ID,
        "data:cn-leverage-daily",
        enabled=True,
        notify_routes=["feishu:user:ou_admin1", "weixin:user:wx_pm_active"],
    )
    assert res["ok"] is True
    assert res["notify_routes"] == ["feishu:user:ou_admin1", "weixin:user:wx_pm_active"]
    assert loaded_for[-1] == USER_ID


@pytest.mark.asyncio
async def test_rollback_data_task_config_enforces_pm_weixin_permission_and_active_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """r5 #3: rollback_data_task_config blocks non-PM WeChat additions/removals and validates PM active binding."""
    store = _InMemoryAutomationsStore()
    _wire_store(monkeypatch, store)
    data_store = _InMemoryDataTaskStore()
    tiers = {
        USER_ID: "admin",
        "internal-colleague": "internal",
    }
    data_store.wire(monkeypatch, tiers)

    pm_bound_wx = {"weixin:user:wx_pm_active"}

    async def _fake_load_bound_dm_targets(
        user_id: str | None, *, conn: Any = None
    ) -> set[str]:
        _ = conn
        if user_id == USER_ID:
            return {"feishu:user:ou_admin1"} | set(pm_bound_wx)
        return {"feishu:user:ou_colleague", "weixin:user:wx_colleague"}

    monkeypatch.setattr(
        system_jobs_mod,
        "load_bound_dm_targets",
        create_autospec(
            system_jobs_mod.load_bound_dm_targets,
            side_effect=_fake_load_bound_dm_targets,
        ),
    )

    # Seed v1 -> v2 (PM adds own WeChat)
    await system_jobs_mod.toggle_system_job(
        USER_ID,
        "data:cn-leverage-daily",
        enabled=True,
        notify_routes=["feishu:user:ou_admin1", "weixin:user:wx_pm_active"],
    )

    # 1. Non-PM internal member cannot roll back v2 -> v1 because it removes PM's WeChat target
    with pytest.raises(PermissionError, match="首位管理员本人配置"):
        await system_jobs_mod.rollback_data_task_config(
            "internal-colleague",
            "cn-leverage-daily",
        )
    assert data_store.user_model_prefs[USER_ID]["dalton_notify_routes"][
        "data:cn-leverage-daily"
    ] == ["feishu:user:ou_admin1", "weixin:user:wx_pm_active"]

    # PM removes WeChat -> v3
    await system_jobs_mod.toggle_system_job(
        USER_ID,
        "data:cn-leverage-daily",
        enabled=True,
        notify_routes=["feishu:user:ou_admin1"],
    )

    # 2. Non-PM internal member cannot roll back v3 -> v2 because it re-adds PM's WeChat target
    with pytest.raises(PermissionError, match="首位管理员本人配置"):
        await system_jobs_mod.rollback_data_task_config(
            "internal-colleague",
            "cn-leverage-daily",
        )
    assert data_store.user_model_prefs[USER_ID]["dalton_notify_routes"][
        "data:cn-leverage-daily"
    ] == ["feishu:user:ou_admin1"]

    # 3. If PM unbinds WeChat, even PM cannot roll back v3 -> v2 to re-introduce an unbound WeChat target
    pm_bound_wx.clear()
    with pytest.raises(ValueError, match="个人微信"):
        await system_jobs_mod.rollback_data_task_config(
            USER_ID,
            "cn-leverage-daily",
        )
    assert data_store.user_model_prefs[USER_ID]["dalton_notify_routes"][
        "data:cn-leverage-daily"
    ] == ["feishu:user:ou_admin1"]

    # 4. Once active again, PM rollback v3 -> v2 succeeds
    pm_bound_wx.add("weixin:user:wx_pm_active")
    rb_ok = await system_jobs_mod.rollback_data_task_config(
        USER_ID,
        "cn-leverage-daily",
    )
    assert rb_ok["ok"] is True
    assert data_store.user_model_prefs[USER_ID]["dalton_notify_routes"][
        "data:cn-leverage-daily"
    ] == ["feishu:user:ou_admin1", "weixin:user:wx_pm_active"]


@pytest.mark.asyncio
async def test_legacy_rollback_uses_live_pm_routes_not_historical_snapshot_for_weixin_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """r6 #2: In legacy mode after PM switch, rollback compares against live PM routes, never historical snapshots."""
    store = _InMemoryAutomationsStore()
    _wire_store(monkeypatch, store)
    data_store = _InMemoryDataTaskStore()
    new_pm_id = "new-pm-admin"
    tiers = {
        USER_ID: "admin",
        new_pm_id: "admin",
        "internal-colleague": "internal",
    }
    data_store.wire(monkeypatch, tiers)

    old_pm_wx = "weixin:user:wx_old_pm"
    new_pm_bound: set[str] = {"feishu:user:ou_new_pm"}

    async def _fake_load_bound_dm_targets(
        user_id: str | None, *, conn: Any = None
    ) -> set[str]:
        _ = conn
        if user_id == USER_ID:
            return {"feishu:user:ou_admin1", old_pm_wx}
        if user_id == new_pm_id:
            return set(new_pm_bound)
        return set()

    monkeypatch.setattr(
        system_jobs_mod,
        "load_bound_dm_targets",
        create_autospec(
            system_jobs_mod.load_bound_dm_targets,
            side_effect=_fake_load_bound_dm_targets,
        ),
    )

    # Old PM creates two consecutive versions both containing old_pm_wx in snapshot
    await system_jobs_mod.toggle_system_job(
        USER_ID,
        "data:cn-leverage-daily",
        enabled=True,
        notify_routes=["feishu:user:ou_admin1", old_pm_wx],
    )
    await system_jobs_mod.toggle_system_job(
        USER_ID,
        "data:cn-leverage-daily",
        enabled=False,
        notify_routes=["feishu:user:ou_admin1", old_pm_wx],
    )

    # Switch primary admin in DB to new_pm_id, whose live preferences have NO route for cn-leverage-daily
    from tests.unit.dalton.conftest import wire_db_roster_doubles

    monkeypatch.setenv("DALTON_PM_USER_IDS", new_pm_id)
    wire_db_roster_doubles(
        monkeypatch,
        roles_by_id={
            new_pm_id: "admin",
            USER_ID: "admin",
            "internal-colleague": "internal",
        },
        holder_user_id=new_pm_id,
        patch_members_db=False,
    )
    data_store.user_model_prefs[new_pm_id] = {
        "dalton_notify_targets": ["feishu:user:ou_new_pm"],
        "dalton_notify_routes": {},
    }

    # 1. Non-PM internal member cannot smuggle old_pm_wx into new PM's empty route via rollback
    with pytest.raises(PermissionError, match="首位管理员本人配置"):
        await system_jobs_mod.rollback_data_task_config(
            "internal-colleague",
            "cn-leverage-daily",
        )
    assert "data:cn-leverage-daily" not in data_store.user_model_prefs[new_pm_id]["dalton_notify_routes"]

    # 2. Even new PM cannot roll back to old_pm_wx when old_pm_wx is neither in live route nor bound to new PM
    with pytest.raises(ValueError, match="个人微信"):
        await system_jobs_mod.rollback_data_task_config(
            new_pm_id,
            "cn-leverage-daily",
        )
    assert "data:cn-leverage-daily" not in data_store.user_model_prefs[new_pm_id]["dalton_notify_routes"]

    # 3. If old_pm_wx is actively bound to new PM, new PM rollback succeeds
    new_pm_bound.add(old_pm_wx)
    rb_ok = await system_jobs_mod.rollback_data_task_config(
        new_pm_id,
        "cn-leverage-daily",
    )
    assert rb_ok["ok"] is True
    assert data_store.user_model_prefs[new_pm_id]["dalton_notify_routes"][
        "data:cn-leverage-daily"
    ] == ["feishu:user:ou_admin1", old_pm_wx]


def test_director_system_jobs_description_capability_and_role_gating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`dalton_system_jobs` description gates data/ops/notify_routes on capabilities and scopes analyst wording."""
    from src.dalton.tools.director_tools import build_director_tools

    # 1. Everflow defaults (DATA_JOBS + CHANNEL_GATEWAY on): CoS sees data/ops/notify_routes/data-health
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("DALTON_CAP_DATA_JOBS", raising=False)
    monkeypatch.delenv("DALTON_CAP_CHANNEL_GATEWAY", raising=False)
    cos_ef = {t.name: t for t in build_director_tools(role="chief_of_staff")}["dalton_system_jobs"].description or ""
    assert "data:<job_key>" in cos_ef
    assert "ops-*" in cos_ef
    assert "notify_routes" in cos_ef
    assert "dalton-data-health" in cos_ef
    assert "Asia/Shanghai" not in cos_ef

    # 2. DATA_JOBS on + CHANNEL_GATEWAY off: data tasks stay, notify_routes omitted
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "false")
    cos_no_ch = {t.name: t for t in build_director_tools(role="chief_of_staff")}["dalton_system_jobs"].description or ""
    assert "data:<job_key>" in cos_no_ch
    assert "notify_routes" not in cos_no_ch

    # 3. Core defaults (DATA_JOBS + CHANNEL_GATEWAY off): data/ops/notify_routes omitted; dalton-data-health remains a Home job
    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.delenv("DALTON_CAP_DATA_JOBS", raising=False)
    monkeypatch.delenv("DALTON_CAP_CHANNEL_GATEWAY", raising=False)
    cos_core = {t.name: t for t in build_director_tools(role="chief_of_staff")}["dalton_system_jobs"].description or ""
    assert "data:<job_key>" not in cos_core
    assert "ops-*" not in cos_core
    assert "ops-db-backup" not in cos_core
    assert "notify_routes" not in cos_core
    assert "dalton-data-health" in cos_core
    assert "dalton-earnings-calendar" in cos_core

    # 4. Analyst role (even in Everflow) never receives Home/data/ops/cash-fallback descriptions
    monkeypatch.setenv("APP_ENV", "dalton")
    analyst_desc = {t.name: t for t in build_director_tools(role="analyst")}["dalton_system_jobs"].description or ""
    assert "company:NVDA" in analyst_desc
    assert "data:<job_key>" not in analyst_desc
    assert "ops-*" not in analyst_desc
    assert "notify_routes" not in analyst_desc
    assert "dalton-data-health" not in analyst_desc
    assert "get_cash_fallback_cap" not in analyst_desc


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_toggle_system_job_propagates_home_schedule_refusal(
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
) -> None:
    """Cross-actor refusal from schedule_dalton_automation_helper propagates out of toggle_system_job."""
    refusal = {
        "ok": False,
        "error": "forbidden_pm",
        "message": "只有任务本人可以修改自己的财报日历任务。",
    }

    @asynccontextmanager
    async def _fake_lock(_uid: str):
        yield None

    list_mock = create_autospec(
        system_jobs_mod.list_all_user_automations,
        return_value=[],
    )
    schedule_mock = create_autospec(
        system_jobs_mod.schedule_dalton_automation_helper,
        return_value=refusal,
    )
    monkeypatch.setattr(
        system_jobs_mod,
        "user_automations_lock",
        create_autospec(system_jobs_mod.user_automations_lock, side_effect=_fake_lock),
    )
    monkeypatch.setattr(system_jobs_mod, "list_all_user_automations", list_mock)
    monkeypatch.setattr(
        system_jobs_mod,
        "schedule_dalton_automation_helper",
        schedule_mock,
    )

    res = await system_jobs_mod.toggle_system_job(
        "owner-user",
        "dalton-earnings-calendar",
        enabled=enabled,
        actor_user_id="other-pm-user",
    )

    assert res == refusal
    assert schedule_mock.await_count == 1
    assert list_mock.await_count == 1


_REAL_BUILD_GLOBAL_DIRECTOR_SPECS = schedule_mod.build_global_director_specs


def _specs_with_calendar_kind_on_daily(**kwargs: Any) -> list[dict[str, Any]]:
    """Home templates with the ``calendar`` kind declared on the daily job instead."""
    swapped = {"calendar": "director_daily", "director_daily": "calendar"}
    out = []
    for spec in _REAL_BUILD_GLOBAL_DIRECTOR_SPECS(**kwargs):
        meta = dict(spec["metadata"])
        meta["dalton_kind"] = swapped.get(meta["dalton_kind"], meta["dalton_kind"])
        out.append({**spec, "metadata": meta})
    return out


def test_home_job_owner_manageable_reads_row_kind_then_template() -> None:
    helper = schedule_mod.home_job_owner_manageable
    # Template fallback by name (legacy rows without ``dalton_kind``).
    assert helper("dalton-earnings-calendar") is True
    assert helper("dalton-earnings-calendar", {"dalton_managed": True}) is True
    assert helper("dalton-director-daily") is False
    assert helper("dalton-custom-home-job") is False
    assert helper("") is False
    # Stored row kind wins over the name.
    assert (
        helper("dalton-earnings-calendar", {"dalton_kind": "director_daily"}) is False
    )
    assert helper("dalton-director-daily", {"dalton_kind": "calendar"}) is True


@pytest.mark.asyncio
async def test_owner_manageable_follows_calendar_kind_to_another_template(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Moving ``dalton_kind: calendar`` onto another Home template moves the owner permission with it."""
    patched = create_autospec(
        _REAL_BUILD_GLOBAL_DIRECTOR_SPECS,
        side_effect=_specs_with_calendar_kind_on_daily,
    )
    monkeypatch.setattr(schedule_mod, "build_global_director_specs", patched)
    monkeypatch.setattr(system_jobs_mod, "build_global_director_specs", patched)
    monkeypatch.setattr(
        system_jobs_mod,
        "is_pm_user",
        create_autospec(system_jobs_mod.is_pm_user, return_value=False),
    )

    assert schedule_mod.home_job_owner_manageable("dalton-director-daily") is True
    assert schedule_mod.home_job_owner_manageable("dalton-earnings-calendar") is False

    daily = system_jobs_mod._apply_caller_visibility(
        {
            "key": "dalton-director-daily",
            "scope": "home",
            "can_toggle": True,
            "can_run_now": True,
        },
        is_pm=False,
    )
    assert daily["can_toggle"] is True and daily["can_run_now"] is True
    cal = system_jobs_mod._apply_caller_visibility(
        {
            "key": "dalton-earnings-calendar",
            "scope": "home",
            "can_toggle": True,
            "can_run_now": True,
        },
        is_pm=False,
    )
    assert cal["can_toggle"] is False and cal["can_run_now"] is False

    with pytest.raises(PermissionError):
        await system_jobs_mod.toggle_system_job(
            "owner-user", "dalton-earnings-calendar", enabled=True
        )
    with pytest.raises(PermissionError):
        await system_jobs_mod.run_system_job_now(
            "owner-user", "dalton-earnings-calendar"
        )

    # The daily job passes the admin gate and reaches the scheduler.
    @asynccontextmanager
    async def _fake_lock(_uid: str):
        yield None

    monkeypatch.setattr(
        system_jobs_mod,
        "user_automations_lock",
        create_autospec(system_jobs_mod.user_automations_lock, side_effect=_fake_lock),
    )
    monkeypatch.setattr(
        system_jobs_mod,
        "list_all_user_automations",
        create_autospec(system_jobs_mod.list_all_user_automations, return_value=[]),
    )
    refusal = {"ok": False, "error": "stop_here"}
    schedule_mock = create_autospec(
        system_jobs_mod.schedule_dalton_automation_helper,
        return_value=refusal,
    )
    monkeypatch.setattr(
        system_jobs_mod, "schedule_dalton_automation_helper", schedule_mock
    )
    res = await system_jobs_mod.toggle_system_job(
        "owner-user", "dalton-director-daily", enabled=True
    )
    assert res == refusal
    assert schedule_mock.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "allowed"),
    [("dalton-earnings-calendar", True), ("dalton-director-daily", False)],
)
async def test_toggle_home_job_non_admin_owner_gate(
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    allowed: bool,
) -> None:
    """A non-admin owner may toggle their own earnings calendar but no other Home job."""
    monkeypatch.setattr(
        system_jobs_mod,
        "is_pm_user",
        create_autospec(system_jobs_mod.is_pm_user, return_value=False),
    )

    @asynccontextmanager
    async def _fake_lock(_uid: str):
        yield None

    monkeypatch.setattr(
        system_jobs_mod,
        "user_automations_lock",
        create_autospec(system_jobs_mod.user_automations_lock, side_effect=_fake_lock),
    )
    monkeypatch.setattr(
        system_jobs_mod,
        "list_all_user_automations",
        create_autospec(system_jobs_mod.list_all_user_automations, return_value=[]),
    )
    sentinel = {"ok": False, "error": "stop_here"}
    schedule_mock = create_autospec(
        system_jobs_mod.schedule_dalton_automation_helper,
        return_value=sentinel,
    )
    monkeypatch.setattr(
        system_jobs_mod, "schedule_dalton_automation_helper", schedule_mock
    )

    if allowed:
        assert (
            await system_jobs_mod.toggle_system_job("owner-user", key, enabled=False)
            == sentinel
        )
        assert schedule_mock.await_count == 1
    else:
        with pytest.raises(PermissionError):
            await system_jobs_mod.toggle_system_job("owner-user", key, enabled=False)
        assert schedule_mock.await_count == 0


@pytest.mark.asyncio
async def test_run_now_missing_calendar_row_creates_with_actual_actor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run-now on a missing calendar row: the paused row is created under the
    actual operator (``actor_user_id``), which the scheduler's in-lock owner
    check then sees; other Home jobs stay admin-only for a non-admin owner."""
    from src.dalton.services.company_automations import get_current_history_context

    monkeypatch.setattr(
        system_jobs_mod,
        "is_pm_user",
        create_autospec(system_jobs_mod.is_pm_user, return_value=False),
    )

    @asynccontextmanager
    async def _fake_lock(_uid: str):
        yield None

    monkeypatch.setattr(
        system_jobs_mod,
        "user_automations_lock",
        create_autospec(system_jobs_mod.user_automations_lock, side_effect=_fake_lock),
    )
    rows: list[dict[str, Any]] = []

    async def _list_rows(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in rows]

    monkeypatch.setattr(
        system_jobs_mod,
        "list_all_user_automations",
        create_autospec(
            system_jobs_mod.list_all_user_automations,
            side_effect=_list_rows,
        ),
    )
    seen: list[dict[str, Any]] = []

    async def _fake_schedule(
        name: str | None = None, spec: dict[str, Any] | None = None, **kwargs: Any
    ):
        ctx = get_current_history_context()
        seen.append(
            {
                "name": name,
                "user_id": kwargs.get("user_id"),
                "actor": ctx.actor_user_id if ctx is not None else None,
                "status": (spec or {}).get("status"),
            }
        )
        rows.append({"automation_id": "auto-cal", "name": name, "status": "paused"})
        return {"ok": True, "action": "created", "automation_id": "auto-cal"}

    monkeypatch.setattr(
        system_jobs_mod,
        "schedule_dalton_automation_helper",
        create_autospec(
            system_jobs_mod.schedule_dalton_automation_helper,
            side_effect=_fake_schedule,
        ),
    )
    trigger_mock = create_autospec(
        system_jobs_mod._trigger_automation_row_async,
        return_value={"automation_id": "auto-cal", "execution_id": "exec-1"},
    )
    monkeypatch.setattr(system_jobs_mod, "_trigger_automation_row_async", trigger_mock)

    res = await system_jobs_mod.run_system_job_now(
        "owner-user",
        "dalton-earnings-calendar",
        actor_user_id="other-user",
    )
    assert res["ok"] is True
    assert seen == [
        {
            "name": "dalton-earnings-calendar",
            "user_id": "owner-user",
            "actor": "other-user",
            "status": "paused",
        }
    ]
    assert trigger_mock.await_count == 1
    assert "财报日历扫描" in res["message"]

    with pytest.raises(PermissionError):
        await system_jobs_mod.run_system_job_now(
            "owner-user",
            "dalton-director-daily",
            actor_user_id="owner-user",
        )
    assert len(seen) == 1
