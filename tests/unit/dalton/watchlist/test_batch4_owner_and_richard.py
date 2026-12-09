"""Unit tests for Watchlist Batch 4: company task owner binding, isolated input, Richard skills, and prod seed."""

from __future__ import annotations

import importlib.util
import json
import sys
from contextlib import asynccontextmanager, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest
import yaml
from fastapi import HTTPException

from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database import company_automations as company_auto_db
from src.dalton.database import coverage as coverage_db
from src.dalton.services import company_agent_writes as writes
from src.dalton.services import company_automations as company_auto_svc
from src.dalton.watchlist import task_owner
from src.server.dependencies.principal import Principal
from src.server.models.automation import AutomationUpdate
from src.server.services.automations import lifecycle
from src.server.services.automations.lifecycle import PreparedAutomationUpdate

REPO_ROOT = Path(__file__).resolve().parents[4]
SEED_SCRIPT_PATH = REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "watchlist_b4_seed_richard.py"
WEEKLY_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-richard-coverage-weekly"
EARNINGS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-richard-earnings"


def _load_mod(mod_name: str, path: Path) -> Any:
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


class _MemoryBackend:
    """Minimal in-memory sandbox backend capturing isolated workspace writes and age-based pruning."""

    def __init__(self, *, fail_write: bool = False) -> None:
        self.files: dict[str, str] = {}
        self.stale_files: set[str] = set()
        self.fail_write = fail_write
        self.commands: list[str] = []

    async def aexecute(self, command: str, *, timeout: int | None = None) -> Any:
        self.commands.append(command)
        if "-mmin +1440 -delete" in command:
            for k in list(self.stale_files):
                self.files.pop(k, None)
            self.stale_files.clear()
        elif command.startswith("rm -f -- "):
            target = command.split("rm -f -- ", 1)[1].strip().strip("'\"")
            self.files.pop(target, None)
            self.stale_files.discard(target)
        return type("_ExecRes", (), {"exit_code": 0, "output": ""})()

    async def awrite_text(self, rel_path: str, content: str) -> bool:
        if self.fail_write:
            self.files[rel_path] = "partial"
            raise OSError("disk full")
        self.files[rel_path] = content
        return True


def _company_automation(
    *,
    owner_user_id: str | None = None,
    report_profile: str = "richard-coverage-weekly",
    workspace_id: str = "22222222-2222-4222-8222-222222222222",
    name: str = "Richard 覆盖周报",
    instruction: str = "按 dalton-richard-coverage-weekly 执行周报",
) -> dict[str, Any]:
    meta: dict[str, Any] = {"report_profile": {"profile": report_profile}} if report_profile else {}
    if owner_user_id is not None:
        meta["watchlist_owner_user_id"] = owner_user_id
    return {
        "automation_id": "11111111-1111-4111-8111-111111111111",
        "user_id": COMPANY_SYSTEM_USER_ID,
        "scope": "company",
        "name": name,
        "workspace_id": workspace_id,
        "instruction": instruction,
        "metadata": meta,
    }


# ---------------------------------------------------------------------------
# 1. Scope narrowing, fail-closed owner resolution, per-run isolation & preflight skip
# ---------------------------------------------------------------------------


def test_automation_uses_owner_watchlist_narrowed_to_richard_tasks_only() -> None:
    assert task_owner.automation_uses_owner_watchlist(_company_automation()) is True
    assert (
        task_owner.automation_uses_owner_watchlist(
            _company_automation(
                report_profile="richard-earnings",
                name="Richard 财报扫描",
                instruction="run dalton-richard-earnings",
            )
        )
        is True
    )
    # Having metadata.watchlist_owner_user_id on an unrelated company task MUST NOT trigger!
    unrelated = _company_automation(
        owner_user_id="user-owner-1",
        report_profile="daily-filing-alert",
        name="覆盖池公告日报",
        instruction="按 dalton-daily-filing-alert 执行",
    )
    assert task_owner.automation_uses_owner_watchlist(unrelated) is False

    # Task name alone containing skill slug (without report_profile or skill in instruction) MUST NOT trigger!
    name_only = _company_automation(
        report_profile="daily-filing-alert",
        name="dalton-richard-coverage-weekly 测试备注",
        instruction="按 dalton-daily-filing-alert 执行",
    )
    assert task_owner.automation_uses_owner_watchlist(name_only) is False


@pytest.mark.asyncio
async def test_standing_suspended_none_is_treated_as_owner_check_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.server.services import account as account_mod

    monkeypatch.setattr(
        account_mod,
        "read_standing",
        create_autospec(
            account_mod.read_standing,
            return_value=type("_Standing", (), {"suspended": None})(),
        ),
    )
    assert await task_owner._check_user_standing("user-unknown-standing") == "check_failed"


def test_admin_rebind_notice_matches_actual_reason() -> None:
    auto = _company_automation(owner_user_id="user-1")
    _, check_failed_text = task_owner.format_admin_rebind_notice(
        auto,
        task_owner.WatchlistOwnerResolution(None, "owner_inactive", "user-1", "owner_check_failed"),
    )
    assert "无法确认负责人状态，请检查后再决定是否改绑" in check_failed_text
    assert "已停用、移除或降级" not in check_failed_text

    _, confirmed_inactive_text = task_owner.format_admin_rebind_notice(
        auto,
        task_owner.WatchlistOwnerResolution(None, "owner_inactive", "user-1", "owner_removed"),
    )
    assert "当前不是可用的内部成员或管理员" in confirmed_inactive_text


@pytest.mark.asyncio
async def test_resolve_owner_fail_closed_on_lookup_errors_and_unknown_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unbound when key missing
    res_unbound = await task_owner.resolve_company_task_watchlist_owner(
        _company_automation(owner_user_id=None)
    )
    assert res_unbound.status == "owner_unbound"
    assert not res_unbound.is_valid

    # Company system user rejected
    res_sys = await task_owner.resolve_company_task_watchlist_owner(
        _company_automation(owner_user_id=COMPANY_SYSTEM_USER_ID)
    )
    assert res_sys.status == "owner_inactive"
    assert res_sys.reason == "company_system_user"

    # Tier lookup exception -> fail closed (owner_check_failed)
    tier_mock = create_autospec(task_owner.get_user_tier, side_effect=RuntimeError("db down"))
    monkeypatch.setattr(task_owner, "get_user_tier", tier_mock)
    res_tier_err = await task_owner.resolve_company_task_watchlist_owner(
        _company_automation(owner_user_id="user-1")
    )
    assert res_tier_err.status == "owner_inactive"
    assert res_tier_err.reason == "owner_check_failed"

    # Demoted to external -> owner_inactive
    tier_mock.side_effect = None
    tier_mock.return_value = "external"
    res_ext = await task_owner.resolve_company_task_watchlist_owner(
        _company_automation(owner_user_id="user-ext")
    )
    assert res_ext.status == "owner_inactive"
    assert res_ext.reason == "owner_tier_external"

    # check_team_member_status_live returning lookup_error -> fail closed (owner_check_failed)
    tier_mock.return_value = "internal"
    member_mock = create_autospec(
        task_owner.check_team_member_status_live, return_value="lookup_error"
    )
    monkeypatch.setattr(task_owner, "check_team_member_status_live", member_mock)
    res_lookup_err = await task_owner.resolve_company_task_watchlist_owner(
        _company_automation(owner_user_id="user-lookup")
    )
    assert res_lookup_err.status == "owner_inactive"
    assert res_lookup_err.reason == "owner_check_failed"

    # Removed member -> owner_removed
    member_mock.return_value = "removed"
    res_rem = await task_owner.resolve_company_task_watchlist_owner(
        _company_automation(owner_user_id="user-removed")
    )
    assert res_rem.status == "owner_inactive"
    assert res_rem.reason == "owner_removed"

    # Account standing check_failed (AccountUnknown / exception) -> fail closed
    member_mock.return_value = "active"
    standing_mock = create_autospec(task_owner._check_user_standing, return_value="check_failed")
    monkeypatch.setattr(task_owner, "_check_user_standing", standing_mock)
    res_stand_err = await task_owner.resolve_company_task_watchlist_owner(
        _company_automation(owner_user_id="user-unknown")
    )
    assert res_stand_err.status == "owner_inactive"
    assert res_stand_err.reason == "owner_check_failed"

    # Suspended user -> owner_suspended
    standing_mock.return_value = "suspended"
    res_susp = await task_owner.resolve_company_task_watchlist_owner(
        _company_automation(owner_user_id="user-suspended")
    )
    assert res_susp.status == "owner_inactive"
    assert res_susp.reason == "owner_suspended"

    # Active internal/admin -> ok
    standing_mock.return_value = "active"
    res_ok = await task_owner.resolve_company_task_watchlist_owner(
        _company_automation(owner_user_id="user-owner-1")
    )
    assert res_ok.status == "ok"
    assert res_ok.owner_user_id == "user-owner-1"
    assert res_ok.is_valid


@pytest.mark.asyncio
async def test_prepare_isolated_per_run_file_strips_personal_fields_and_cleans_stale_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _MemoryBackend()
    backend.files["state/watchlist_input/stale-prev-run.yaml"] = "companies: [{ticker: STALE}]\n"
    backend.stale_files.add("state/watchlist_input/stale-prev-run.yaml")
    backend.files["state/watchlist_input/concurrent-active.yaml"] = "companies: [{ticker: ACTIVE}]\n"
    sent_notices: list[dict[str, Any]] = []
    notify_ok_flag = {"notified": False}

    async def _fake_notify(automation, resolution, **_kwargs):
        payload = {
            "status": resolution.status,
            "automation_id": automation["automation_id"],
            "notified": notify_ok_flag["notified"],
        }
        sent_notices.append(payload)
        return payload

    monkeypatch.setattr(
        task_owner,
        "notify_admins_watchlist_owner_rebind",
        create_autospec(task_owner.notify_admins_watchlist_owner_rebind, side_effect=_fake_notify),
    )

    # Unbound with notified=False -> prunes >24h stale file, preserves concurrent <24h file,
    # leaves NO file for this run, and wake_note truthfully says "未能通知管理员..."
    prep_unbound = await task_owner.prepare_company_task_watchlist_input(
        _company_automation(owner_user_id=None),
        execution_id="exec-unbound-1",
        backend=backend,
    )
    assert prep_unbound.applicable is True
    assert prep_unbound.status == "owner_unbound"
    assert prep_unbound.skipped_personal_watchlist is True
    assert prep_unbound.written is False
    assert prep_unbound.input_rel_path is None
    assert "state/watchlist_input/stale-prev-run.yaml" not in backend.files
    assert "state/watchlist_input/concurrent-active.yaml" in backend.files
    assert len(sent_notices) == 1
    assert prep_unbound.wake_note is not None
    assert "未能通知管理员，请管理员在任务设置中绑定观察名单负责人" in prep_unbound.wake_note
    assert "已提示管理员重新绑定观察名单负责人" not in prep_unbound.wake_note

    # When notified=True -> wake_note says "已提示管理员重新绑定观察名单负责人"
    notify_ok_flag["notified"] = True
    prep_unbound_sent = await task_owner.prepare_company_task_watchlist_input(
        _company_automation(owner_user_id=None),
        execution_id="exec-unbound-2",
        backend=backend,
    )
    assert prep_unbound_sent.wake_note is not None
    assert "已提示管理员重新绑定观察名单负责人" in prep_unbound_sent.wake_note
    assert "已向管理员发送" not in prep_unbound_sent.wake_note

    # Active owner -> writes per-run minimal YAML without personal or unused fields
    monkeypatch.setattr(
        task_owner,
        "get_user_tier",
        create_autospec(task_owner.get_user_tier, return_value="admin"),
    )
    monkeypatch.setattr(
        task_owner,
        "check_team_member_status_live",
        create_autospec(task_owner.check_team_member_status_live, return_value="active"),
    )
    monkeypatch.setattr(
        task_owner,
        "_check_user_standing",
        create_autospec(task_owner._check_user_standing, return_value="active"),
    )
    sample_rows = [
        {
            "user_id": "user-admin-1",
            "ticker": "GOOGL",
            "name": "Alphabet",
            "tier": "core",
            "market": "US",
            "peer_group": "megacap",
            "peers": ["AMZN"],
            "aliases": {
                "search_names": ["Alphabet", "GOOGL"],
                "earnings_tracker": "GOOGL",
                "adr": "GOOG-ADR",
            },
            "earnings": {
                "group": "A",
                "fiscal_year_end": "Dec",
                "schedule_hint": "SHOULD NOT APPEAR",
                "ir_url": "https://private-ir.example.com/secret",
            },
            "extra": {
                "sheet_section": "Live Position",
                "note": "PERSONAL SECRET THESIS",
                "workspace": {"workspace_id": "ws-secret", "status": "active"},
            },
            "tags": ["my-private-tag"],
            "is_private": True,
            "task_overrides": {"watch_enabled": True},
        },
        {
            "user_id": "user-admin-1",
            "ticker": "NET",
            "name": "Cloudflare",
            "tier": "radar",
            "market": "US",
            "peer_group": "saas",
            "peers": [],
            "aliases": {},
            "earnings": {},
            "extra": {},
            "tags": [],
        },
    ]
    list_rows_mock = create_autospec(coverage_db.list_coverage_rows, return_value=sample_rows)
    monkeypatch.setattr(coverage_db, "list_coverage_rows", list_rows_mock)

    backend.files["state/watchlist_input/old-run-0.yaml"] = "stale: true\n"
    backend.stale_files.add("state/watchlist_input/old-run-0.yaml")
    prep_ok = await task_owner.prepare_company_task_watchlist_input(
        _company_automation(owner_user_id="user-admin-1"),
        execution_id="exec-run-42",
        backend=backend,
    )
    assert prep_ok.applicable is True
    assert prep_ok.status == "ok"
    assert prep_ok.written is True
    assert prep_ok.input_rel_path == "state/watchlist_input/exec-run-42.yaml"
    assert "state/watchlist_input/old-run-0.yaml" not in backend.files
    assert "state/watchlist_input/concurrent-active.yaml" in backend.files
    assert "state/watchlist_input/exec-run-42.yaml" in backend.files
    assert prep_ok.wake_note and "state/watchlist_input/exec-run-42.yaml" in prep_ok.wake_note

    written_text = backend.files["state/watchlist_input/exec-run-42.yaml"]
    assert "PERSONAL SECRET THESIS" not in written_text
    assert "my-private-tag" not in written_text
    assert "ir_url" not in written_text
    assert "private-ir.example.com" not in written_text
    assert "ws-secret" not in written_text
    assert "task_overrides" not in written_text
    assert "is_private" not in written_text
    assert "GOOG-ADR" not in written_text
    assert "schedule_hint" not in written_text
    assert "SHOULD NOT APPEAR" not in written_text
    parsed = yaml.safe_load(written_text)
    assert len(parsed["companies"]) == 2
    assert parsed["companies"][0]["sheet_section"] == "Live Position"
    assert parsed["companies"][0]["earnings"] == {"group": "A", "fiscal_year_end": "Dec"}

    # Write failure -> removes ONLY this run's partial file, preserves concurrent run's file
    failing_backend = _MemoryBackend(fail_write=True)
    failing_backend.files["state/watchlist_input/exec-run-42.yaml"] = written_text
    prep_fail = await task_owner.prepare_company_task_watchlist_input(
        _company_automation(owner_user_id="user-admin-1"),
        execution_id="exec-run-43",
        backend=failing_backend,
    )
    assert prep_fail.status == "write_failed"
    assert prep_fail.written is False
    assert prep_fail.input_rel_path is None
    assert prep_fail.skipped_personal_watchlist is True
    assert "state/watchlist_input/exec-run-43.yaml" not in failing_backend.files
    assert "state/watchlist_input/exec-run-42.yaml" in failing_backend.files
    assert prep_fail.wake_note is not None
    assert "write_failed" in prep_fail.wake_note
    assert "OSError" in prep_fail.wake_note


@pytest.mark.asyncio
async def test_preflight_skips_company_home_sync_for_richard_owner_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.autonomy import preflight

    render_company_mock = create_autospec(preflight.render_company_coverage_yaml, return_value="companies: []\n")
    sync_home_mock = create_autospec(preflight.sync_user_coverage_to_home, return_value=True)
    monkeypatch.setattr(preflight, "render_company_coverage_yaml", render_company_mock)
    monkeypatch.setattr(preflight, "sync_user_coverage_to_home", sync_home_mock)

    # Richard owner-watchlist company task -> MUST skip shared company Home sync
    await preflight._sync_home_coverage_for_preflight(
        user_id=COMPANY_SYSTEM_USER_ID,
        kind="director_weekly",
        ticker=None,
        persist=True,
        automation=_company_automation(report_profile="richard-coverage-weekly"),
    )
    assert render_company_mock.await_count == 0
    assert sync_home_mock.await_count == 0

    # Other company task (e.g. daily-filing-alert) -> still syncs company Home as before
    await preflight._sync_home_coverage_for_preflight(
        user_id=COMPANY_SYSTEM_USER_ID,
        kind="director_daily",
        ticker=None,
        persist=True,
        automation=_company_automation(
            report_profile="daily-filing-alert",
            name="覆盖池公告日报",
            instruction="按 dalton-daily-filing-alert 执行",
        ),
    )
    assert render_company_mock.await_count == 1
    assert sync_home_mock.await_count == 1


# ---------------------------------------------------------------------------
# 2. Admin binding + audit_history recording
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_history_records_watchlist_owner_binding_and_preserves_in_sanitize() -> None:
    locked_row = {
        "automation_id": "11111111-1111-4111-8111-111111111111",
        "user_id": COMPANY_SYSTEM_USER_ID,
        "scope": "company",
        "name": "Richard 覆盖周报",
        "description": None,
        "status": "active",
        "trigger_type": "cron",
        "cron_expression": "0 9 * * 0",
        "timezone": "Asia/Shanghai",
        "instruction": "run weekly",
        "workspace_id": "22222222-2222-4222-8222-222222222222",
        "llm_model": None,
        "reasoning_effort": None,
        "additional_context": None,
        "thread_strategy": "new",
        "conversation_thread_id": None,
        "max_failures": 3,
        "notify_storage_mode": "task_row",
        "notify_enabled": True,
        "notify_routes": [],
        "delivery_config": {},
        "config_version": 1,
        "active_version": 1,
        "audit_history": [],
        "metadata": {"report_profile": {"profile": "richard-coverage-weekly"}},
    }
    hist_cols, is_noop = await company_auto_db.prepare_update_history_columns(
        locked_row,
        {
            "metadata": {
                "report_profile": {"profile": "richard-coverage-weekly"},
                "watchlist_owner_user_id": "user-owner-1",
            }
        },
        actor_user_id="user-admin-1",
        action="update",
        skip_if_unchanged=True,
        pref_row={},
        changed_at_iso="2026-12-01T10:00:00+00:00",
    )
    assert is_noop is False
    assert hist_cols["config_version"] == 2
    latest = hist_cols["audit_history"][-1]
    assert latest["actor_user_id"] == "user-admin-1"
    assert latest["changes"]["watchlist_owner_user_id"] == {"old": None, "new": "user-owner-1"}

    sanitized = company_auto_svc.sanitize_automation_changes(latest["changes"])
    assert "watchlist_owner_user_id" in sanitized
    assert sanitized["watchlist_owner_user_id"].old is None
    assert sanitized["watchlist_owner_user_id"].new == "user-owner-1"


@pytest.mark.asyncio
async def test_company_agent_write_enforces_admin_and_active_internal_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auto_id = "11111111-1111-4111-8111-111111111111"
    base_row = {
        "automation_id": auto_id,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "scope": "company",
        "deleted_at": None,
        "notify_storage_mode": "task_row",
        "notify_enabled": True,
        "notify_routes": [],
        "status": "active",
        "trigger_type": "cron",
        "thread_strategy": "new",
        "llm_model": None,
        "workspace_id": None,
        "conversation_thread_id": None,
        "cron_expression": "0 9 * * 0",
        "timezone": "Asia/Shanghai",
        "metadata": {"watchlist_owner_user_id": "user-old-owner"},
    }

    monkeypatch.setattr(
        writes.company_data_db,
        "get_automation_owner_identity",
        create_autospec(writes.company_data_db.get_automation_owner_identity, return_value=base_row),
    )
    monkeypatch.setattr(
        company_auto_svc,
        "is_internal_or_admin",
        create_autospec(company_auto_svc.is_internal_or_admin, return_value=True),
    )
    monkeypatch.setattr(
        "src.server.services.claude_code.hosted.checks_automations",
        lambda: False,
    )

    async def _fake_prepare(automation_id, user_id, fields, **_kwargs):
        upd = AutomationUpdate.model_validate(fields, context={"trigger_type": "cron"})
        return PreparedAutomationUpdate(
            current=dict(base_row),
            update=upd,
            update_kwargs={"metadata": dict(fields["metadata"])},
            stored_in=None,
            stored_pin=None,
            new_cron=None,
            new_tz=None,
        )

    monkeypatch.setattr(lifecycle, "prepare_owned_automation_update", _fake_prepare)

    committed: list[dict[str, Any]] = []

    async def _fake_update(automation_id, user_id, *, conn=None, **kwargs):
        ctx = company_auto_svc.get_current_history_context()
        eff = dict(kwargs)
        if ctx is not None and ctx.locked_row_reconciler is not None:
            await ctx.locked_row_reconciler(base_row, eff, conn)
        committed.append(eff)
        return {"automation_id": automation_id, "user_id": user_id, **eff}

    monkeypatch.setattr(writes.auto_db, "update_automation", _fake_update)

    from src.dalton import access_tiers as tiers_mod

    admin_mock = create_autospec(tiers_mod.is_admin_user, return_value=False)
    monkeypatch.setattr(tiers_mod, "is_admin_user", admin_mock)
    with pytest.raises(HTTPException) as exc_non_admin:
        await writes.update_company_agent(
            Principal(user_id="user-internal-a", auth="session"),
            auto_id,
            {"metadata": {"watchlist_owner_user_id": "user-new-owner"}},
            expected_config_version=1,
        )
    assert exc_non_admin.value.status_code == 403

    res_preserved = await writes.update_company_agent(
        Principal(user_id="user-internal-a", auth="session"),
        auto_id,
        {"metadata": {"note": "hello"}},
        expected_config_version=1,
    )
    assert res_preserved is not None
    assert committed[-1]["metadata"]["watchlist_owner_user_id"] == "user-old-owner"

    admin_mock.return_value = True
    validate_mock = create_autospec(
        task_owner.validate_watchlist_owner_candidate,
        return_value=task_owner.WatchlistOwnerResolution(None, "owner_inactive", "user-ext", "owner_tier_external"),
    )
    monkeypatch.setattr(task_owner, "validate_watchlist_owner_candidate", validate_mock)
    with pytest.raises(HTTPException) as exc_bad_target:
        await writes.update_company_agent(
            Principal(user_id="user-admin-a", auth="session"),
            auto_id,
            {"metadata": {"watchlist_owner_user_id": "user-ext"}},
            expected_config_version=1,
        )
    assert exc_bad_target.value.status_code == 422

    validate_mock.return_value = task_owner.WatchlistOwnerResolution("user-new-owner", "ok", "user-new-owner", None)
    res_bound = await writes.update_company_agent(
        Principal(user_id="user-admin-a", auth="session"),
        auto_id,
        {"metadata": {"watchlist_owner_user_id": "user-new-owner"}},
        expected_config_version=1,
    )
    assert res_bound is not None
    assert committed[-1]["metadata"]["watchlist_owner_user_id"] == "user-new-owner"


# ---------------------------------------------------------------------------
# 3. Richard skills: graceful skip on owner_status, new Radar company apply, ignore universe.csv
# ---------------------------------------------------------------------------


def test_richard_earnings_graceful_skip_and_new_radar_company_apply(tmp_path: Path) -> None:
    mod = _load_mod("dalton_richard_earnings_b4_test", EARNINGS_DIR / "scripts" / "richard_earnings.py")
    ws = tmp_path / "ws"
    ws.mkdir()

    orig_call = mod.call_research
    gcal_responses = [
        {"ok": True, "status": "ok", "data": {"calendar_ok": True}},  # self-test missing
        {"ok": True, "status": "ok", "data": {"calendar_ok": True}},  # self-test owner_status
        {"ok": True, "status": "ok", "data": {"events": [], "event_count": 0}},  # apply list_events for NET
        {"ok": True, "status": "ok", "data": {"id": "evt-net-radar-1"}},  # apply insert_event for NET
    ]
    call_iter = iter(gcal_responses)
    mod.call_research = create_autospec(orig_call, side_effect=lambda **_kw: next(call_iter))
    try:
        # A per-run path that was never written, without owner_status -> self-test fails
        # (without --coverage-file at all it is an operator's calendar-only check).
        buf = StringIO()
        with redirect_stdout(buf):
            code = mod.main(
                [
                    "--json",
                    "self-test",
                    "--workspace-dir",
                    str(ws),
                    "--coverage-file",
                    str(ws / "state" / "watchlist_input" / "never-written.yaml"),
                ]
            )
        body = json.loads(buf.getvalue())
        assert code == 1
        assert body["universe_ok"] is False

        # With --owner-status -> self-test succeeds cleanly (ok=True), roll runs, summary emits skip notice
        wl_path = ws / "state" / "richard-earnings" / "watchlist.json"
        wl_path.parent.mkdir(parents=True, exist_ok=True)
        wl_path.write_text(
            json.dumps({"updated": "2026-01-01", "confirmed": [], "pending": [], "reported": []}),
            encoding="utf-8",
        )
        buf = StringIO()
        with redirect_stdout(buf):
            code = mod.main(
                ["--json", "self-test", "--workspace-dir", str(ws), "--owner-status", "owner_unbound"]
            )
        body = json.loads(buf.getvalue())
        assert code == 0
        assert body["ok"] is True
        assert body["owner_status"] == "owner_unbound"
        assert body["skipped_personal_watchlist"] is True
        assert body["report_run_id"].endswith("-skipped")

        buf = StringIO()
        with redirect_stdout(buf):
            code = mod.main(["--json", "roll", "--workspace-dir", str(ws)])
        assert code == 0

        # summary with missing coverage file returns skip text cleanly (does not raise) and uses -skipped id
        buf = StringIO()
        with redirect_stdout(buf):
            code = mod.main(["--json", "summary", "--workspace-dir", str(ws)])
        summary_missing = json.loads(buf.getvalue())
        assert code == 0
        assert summary_missing["ok"] is True
        assert summary_missing["skipped_personal_watchlist"] is True
        assert summary_missing["report_run_id"].endswith("-skipped")
        assert "本轮未读取个人名单" in summary_missing["text"]

        buf = StringIO()
        with redirect_stdout(buf):
            code = mod.main(
                [
                    "--json",
                    "summary",
                    "--workspace-dir",
                    str(ws),
                    "--owner-status",
                    "owner_unbound",
                    "--owner-reason",
                    "missing_watchlist_owner_user_id",
                ]
            )
        summary_skip = json.loads(buf.getvalue())
        assert code == 0
        assert summary_skip["ok"] is True
        assert summary_skip["skipped_personal_watchlist"] is True
        assert summary_skip["report_run_id"].endswith("-skipped")
        assert "本轮未读取个人名单" in summary_skip["text"]
        assert "missing_watchlist_owner_user_id" in summary_skip["text"]

        # New Radar company in per-run input file (not in legacy watchlist.json) -> apply writes normally!
        run_cov = ws / "state" / "watchlist_input" / "run-new-radar.yaml"
        run_cov.parent.mkdir(parents=True, exist_ok=True)
        run_cov.write_text(
            yaml.safe_dump(
                {
                    "schema_version": 1,
                    "companies": [
                        {"ticker": "NET", "name": "Cloudflare", "tier": "radar", "market": "US"},
                        {"ticker": "NVDA", "name": "NVIDIA", "tier": "core", "market": "US"},
                    ],
                },
                allow_unicode=True,
            ),
            encoding="utf-8",
        )
        day_str = mod.today_et().isoformat()
        future_date = (mod.today_et() + __import__("datetime").timedelta(days=10)).isoformat()
        inbox_file = ws / "state" / "richard-earnings" / "scans" / day_str / "inbox" / "NET.json"
        inbox_file.parent.mkdir(parents=True, exist_ok=True)
        inbox_file.write_text(
            json.dumps(
                {
                    "ticker": "NET",
                    "name": "Cloudflare",
                    "status": "announced",
                    "earnings_date": future_date,
                    "timing": "AMC",
                    "quarter_label": "Q4 2026",
                    "confidence": "high",
                    "source_url": "https://cloudflare.net/ir",
                    "evidence": "Official IR press release",
                    "notes": None,
                    "group": "B",
                }
            ),
            encoding="utf-8",
        )
        buf = StringIO()
        with redirect_stdout(buf):
            code = mod.main(
                [
                    "--json",
                    "record",
                    "--workspace-dir",
                    str(ws),
                    "--coverage-file",
                    "state/watchlist_input/run-new-radar.yaml",
                    "--input",
                    f"state/richard-earnings/scans/{day_str}/inbox/NET.json",
                ]
            )
        assert code == 0

        buf = StringIO()
        with redirect_stdout(buf):
            code = mod.main(
                [
                    "--json",
                    "apply",
                    "--workspace-dir",
                    str(ws),
                    "--coverage-file",
                    "state/watchlist_input/run-new-radar.yaml",
                ]
            )
        applied = json.loads(buf.getvalue())
        assert code == 0
        assert applied["ok"] is True
        assert applied["skipped"] == []
        assert len(applied["applied"]) == 1
        assert applied["applied"][0]["ticker"] == "NET"
        assert applied["confirmed"] == 1

        # Summary does NOT error even though union (1) != input roster size (2)
        buf = StringIO()
        with redirect_stdout(buf):
            code = mod.main(
                [
                    "--json",
                    "summary",
                    "--workspace-dir",
                    str(ws),
                    "--coverage-file",
                    "state/watchlist_input/run-new-radar.yaml",
                ]
            )
        summ = json.loads(buf.getvalue())
        assert code == 0
        assert "日历未写入：并集" not in summ["text"]
        assert summ["text"].startswith("已核查 1/2")
    finally:
        mod.call_research = orig_call


def test_richard_coverage_weekly_ignores_legacy_universe_csv_when_coverage_file_passed(
    tmp_path: Path,
) -> None:
    sm = _load_mod("dalton_richard_cov_sm_b4_test", WEEKLY_DIR / "scripts" / "screen_movers.py")
    ws = tmp_path / "ws"
    legacy_csv = ws / "state" / "richard-coverage-weekly" / "universe.csv"
    legacy_csv.parent.mkdir(parents=True, exist_ok=True)
    legacy_csv.write_text(
        "Header,Col\nSub,Col2\nLegacy,Core,,,,\nApple,Watch,x,x,x,x\n",
        encoding="utf-8",
    )
    cov_path = ws / "state" / "watchlist_input" / "run-123.yaml"
    cov_path.parent.mkdir(parents=True, exist_ok=True)
    cov_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "companies": [
                    {
                        "ticker": "AAPL",
                        "name": "Apple",
                        "tier": "core",
                        "peer_group": "megacap",
                        "sheet_section": "Live Position",
                    }
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    # _resolve_sheet_path MUST return None when coverage_file is given
    assert sm._resolve_sheet_path(None, str(ws), coverage_file=cov_path) is None
    assert (
        sm._resolve_sheet_path(
            "state/richard-coverage-weekly/universe.csv", str(ws), coverage_file=cov_path
        )
        is None
    )

    # Even if universe.csv path is passed directly to build_universe alongside coverage_file, ignore it!
    uni, unmapped = sm.build_universe(legacy_csv, coverage_file=cov_path)
    assert uni["Apple"][3] == "Core"
    assert unmapped == []


# ---------------------------------------------------------------------------
# 4. Production seed script (watchlist_b4_seed_richard.py) including real main() test
# ---------------------------------------------------------------------------


def test_seed_script_cli_requires_explicit_automation_ids_and_dry_run_main_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_src = SEED_SCRIPT_PATH.read_text(encoding="utf-8")
    assert "richard.lu@" not in seed_src
    assert "991a99ad" not in seed_src
    assert "0134013f" not in seed_src
    assert "company_dict_to_db_row" not in seed_src
    assert "company_to_row" in seed_src

    seed_mod = _load_mod("watchlist_b4_seed_richard_under_test", SEED_SCRIPT_PATH)

    # Missing required --coverage-automation-id / --earnings-automation-id -> parser rejects
    with pytest.raises(SystemExit):
        seed_mod.build_parser().parse_args(["--owner-user-id", "u-1"])

    # Verify merged roster never copies historical note into schedule_hint, and
    # plan_coverage_changes recognizes equivalent spellings/aliases (601100.SH, BRK.B, MPNGY)
    merged = seed_mod.build_merged_richard_roster()
    assert len(merged) == 106
    assert all("schedule_hint" not in (row.get("earnings") or {}) for row in merged)
    to_insert, diffs, existing = seed_mod.plan_coverage_changes(
        merged,
        [
            {
                "ticker": "GOOGL",
                "tier": "watch",  # differs from historical core -> MUST NOT overwrite on apply
                "extra": {"sheet_section": "Old Wrong Section"},  # aligns on apply
                "earnings": {"group": "B"},  # aligns on apply
            },
            {
                "ticker": "601100.SH",  # equivalent to 601100.SS via normalize_ticker_key
                "tier": "watch",
                "extra": {"sheet_section": "Wrong CN Section"},
                "earnings": {"group": "B"},
            },
            {
                "ticker": "BRK.B",  # equivalent to BRK-B via normalize_ticker_key
                "tier": "watch",
                "extra": {"sheet_section": "US Financial"},
                "earnings": {"group": "C"},
            },
            {
                "ticker": "MPNGY",  # equivalent to 3690.HK via aliases.earnings_tracker/adr
                "tier": "core",
                "extra": {"sheet_section": "CN Tech"},
                "earnings": {"group": "A"},
            },
        ],
    )
    assert set(existing) == {"GOOGL", "601100.SS", "BRK-B", "3690.HK"}
    assert len(to_insert) == 102
    googl_diff = next(d for d in diffs if d["ticker"] == "GOOGL")
    assert googl_diff["sheet_section"] == {
        "current": "Old Wrong Section",
        "historical": "Live Position",
    }
    assert googl_diff["earnings_group"] == {"current": "B", "historical": "A"}
    assert googl_diff["tier"] == {"current": "watch", "historical": "core"}
    cn_diff = next(d for d in diffs if d["ticker"] == "601100.SS")
    assert cn_diff["existing_ticker"] == "601100.SH"
    assert cn_diff["earnings_group"] == {"current": "B", "historical": "D"}

    # Real main() end-to-end --dry-run test with fake DB connection -> ZERO writes!
    executed_sql: list[str] = []

    class _FakeCursor:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def execute(self, sql: str, params: Any = None):
            executed_sql.append(sql.strip())

        async def fetchall(self):
            return [
                {
                    "automation_id": "11111111-1111-4111-8111-111111111111",
                    "name": "Richard 覆盖周报",
                    "metadata": {"report_profile": {"profile": "richard-coverage-weekly"}},
                },
                {
                    "automation_id": "22222222-2222-4222-8222-222222222222",
                    "name": "Richard 财报扫描",
                    "metadata": {"report_profile": {"profile": "richard-earnings"}},
                },
            ]

        async def fetchone(self):
            return None

    class _FakeConn:
        def cursor(self, **_kwargs):
            return _FakeCursor()

    class _FakePool:
        closed = True
        opened = False
        closed_called = False

        async def open(self):
            self.opened = True
            self.closed = False

        async def close(self):
            self.closed_called = True
            self.closed = True

    fake_pool = _FakePool()
    fake_conn = _FakeConn()

    @asynccontextmanager
    async def _fake_get_db_connection(conn=None):
        yield fake_conn

    import src.server.database.pool as pool_mod

    monkeypatch.setattr(pool_mod, "get_or_create_pool", lambda: fake_pool)
    monkeypatch.setattr(pool_mod, "get_db_connection", _fake_get_db_connection)
    monkeypatch.setattr(
        task_owner,
        "validate_watchlist_owner_candidate",
        create_autospec(
            task_owner.validate_watchlist_owner_candidate,
            return_value=task_owner.WatchlistOwnerResolution("user-target-1", "ok", "user-target-1", None),
        ),
    )
    monkeypatch.setattr(
        coverage_db,
        "list_coverage_rows",
        create_autospec(
            coverage_db.list_coverage_rows,
            return_value=[
                {
                    "ticker": "GOOGL",
                    "tier": "watch",
                    "extra": {"sheet_section": "Wrong"},
                    "earnings": {"group": "B"},
                }
            ],
        ),
    )
    upsert_mock = create_autospec(coverage_db.upsert_coverage_rows)
    monkeypatch.setattr(coverage_db, "upsert_coverage_rows", upsert_mock)

    buf = StringIO()
    with redirect_stdout(buf):
        rc = seed_mod.main(
            [
                "--owner-user-id",
                "user-target-1",
                "--coverage-automation-id",
                "11111111-1111-4111-8111-111111111111",
                "--earnings-automation-id",
                "22222222-2222-4222-8222-222222222222",
                "--dry-run",
                "--json",
            ]
        )
    assert rc == 0
    assert fake_pool.opened is True
    assert fake_pool.closed_called is True
    assert upsert_mock.await_count == 0
    assert all(not sql.upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in executed_sql)
    out = json.loads(buf.getvalue())
    assert out["ok"] is True
    assert out["mode"] == "dry_run"
    assert out["inserted_count"] == 0
    assert out["aligned_existing_count"] == 0
    assert out["to_add_count"] == 105
    assert out["existing_diffs"][0]["ticker"] == "GOOGL"
    assert out["existing_diffs"][0]["tier"] == {"current": "watch", "historical": "core"}
    assert all(a["found"] and a["changed"] and not a["applied"] for a in out["automations"])


@pytest.mark.asyncio
async def test_seed_script_apply_aligns_sheet_section_and_earnings_group_but_preserves_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_mod = _load_mod("watchlist_b4_seed_richard_under_test", SEED_SCRIPT_PATH)
    updates: list[tuple[str, Any]] = []

    class _ApplyCursor:
        def __init__(self, state: dict[str, Any]) -> None:
            self._state = state
            self._last_sql = ""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def execute(self, sql: str, params: Any = None):
            self._last_sql = sql.strip()
            if self._last_sql.upper().startswith("UPDATE"):
                updates.append((self._last_sql, params))

        async def fetchall(self):
            return list(self._state["automations"])

        async def fetchone(self):
            for row in self._state["automations"]:
                if row["automation_id"] in str(updates):
                    continue
            return self._state["automations"][0]

    state = {
        "automations": [
            {
                "automation_id": "11111111-1111-4111-8111-111111111111",
                "name": "Richard 覆盖周报",
                "metadata": {
                    "report_profile": {"profile": "richard-coverage-weekly"},
                    "watchlist_owner_user_id": "user-target-1",
                },
            },
            {
                "automation_id": "22222222-2222-4222-8222-222222222222",
                "name": "Richard 财报扫描",
                "metadata": {
                    "report_profile": {"profile": "richard-earnings"},
                    "watchlist_owner_user_id": "user-target-1",
                },
            },
        ]
    }

    class _ApplyConn:
        def cursor(self, **_kwargs):
            return _ApplyCursor(state)

    monkeypatch.setattr(
        task_owner,
        "validate_watchlist_owner_candidate",
        create_autospec(
            task_owner.validate_watchlist_owner_candidate,
            return_value=task_owner.WatchlistOwnerResolution("user-target-1", "ok", "user-target-1", None),
        ),
    )
    monkeypatch.setattr(
        coverage_db,
        "acquire_coverage_advisory_lock",
        create_autospec(coverage_db.acquire_coverage_advisory_lock),
    )
    monkeypatch.setattr(
        coverage_db,
        "list_coverage_rows",
        create_autospec(
            coverage_db.list_coverage_rows,
            return_value=[
                {
                    "ticker": "GOOGL",
                    "tier": "watch",  # owner intentionally changed tier -> MUST stay untouched
                    "extra": {"sheet_section": "Wrong"},
                    "earnings": {"group": "B"},
                }
            ],
        ),
    )
    inserted_batches: list[list[dict[str, Any]]] = []

    async def _fake_upsert(uid, rows, **kwargs):
        inserted_batches.append(list(rows))
        return 1, list(rows)

    monkeypatch.setattr(
        coverage_db,
        "upsert_coverage_rows",
        create_autospec(coverage_db.upsert_coverage_rows, side_effect=_fake_upsert),
    )

    res = await seed_mod.run_seed_and_bind(
        owner_user_id="user-target-1",
        coverage_automation_id="11111111-1111-4111-8111-111111111111",
        earnings_automation_id="22222222-2222-4222-8222-222222222222",
        apply=True,
        conn=_ApplyConn(),
    )
    assert res["ok"] is True
    assert res["inserted_count"] == 105
    assert res["aligned_existing_count"] == 1
    assert res["aligned_existing_tickers"] == ["GOOGL"]
    # Verify UPDATE aligned extra.sheet_section & earnings.group and did NOT touch tier column
    assert len(updates) == 1
    upd_sql, upd_params = updates[0]
    assert "tier" not in upd_sql.lower()
    assert json.loads(upd_params[0])["sheet_section"] == "Live Position"
    assert json.loads(upd_params[1])["group"] == "A"


# ---------------------------------------------------------------------------
# 5. Standalone Core release exclusion & Everflow-gated Chief of Staff prompt
# ---------------------------------------------------------------------------


def test_standalone_release_excludes_dalton_richard_earnings() -> None:
    spec = importlib.util.spec_from_file_location(
        "_release_exclusions_richard_earnings",
        REPO_ROOT / "scripts" / "standalone" / "release_exclusions.py",
    )
    assert spec is not None and spec.loader is not None
    exclusions = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(exclusions)
    assert "plugins/dalton/skills/dalton-richard-earnings" in exclusions.RELEASE_DENY_PATHS


def test_cos_tool_and_prompt_gate_industry_weekly_radar_on_everflow_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness.agent.prompts import PromptLoader
    from src.dalton import capabilities as caps_mod
    from src.dalton.tools.coverage_tools import build_coverage_tools

    real_caps = caps_mod.effective_capabilities()
    with_fund = frozenset(real_caps | {caps_mod.CapabilityId.FUND_AUTOMATIONS})
    without_fund = frozenset(real_caps - {caps_mod.CapabilityId.FUND_AUTOMATIONS})

    # fund_automations on (Everflow default) -> shows industry weekly Radar guidance
    monkeypatch.setattr(caps_mod, "effective_capabilities", lambda: with_fund)
    tool_ef = build_coverage_tools(role="chief_of_staff")[0]
    assert "行业周报" in tool_ef.description
    assert "降档" in tool_ef.description
    assert "超过 5 只" in tool_ef.description

    rendered_ef = PromptLoader().render("components/chief_of_staff.md.j2")
    assert "行业周报" in rendered_ef
    assert "降档" in rendered_ef
    assert "超过 5 只" in rendered_ef

    # fund_automations off (core default) -> omits the industry weekly Radar sentence
    monkeypatch.setattr(caps_mod, "effective_capabilities", lambda: without_fund)
    tool_core = build_coverage_tools(role="chief_of_staff")[0]
    assert "行业周报" not in tool_core.description

    rendered_core = PromptLoader().render("components/chief_of_staff.md.j2")
    assert "行业周报" not in rendered_core
