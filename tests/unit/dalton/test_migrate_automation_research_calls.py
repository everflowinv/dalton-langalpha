"""Unit tests for scripts/dalton/ops/prod/migrate_automation_research_calls.py."""

from __future__ import annotations

import importlib.util
import json
import stat
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = (
    REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "migrate_automation_research_calls.py"
)


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location(
        "migrate_automation_research_calls_under_test", SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mod = _load_script()


class _FakeCursorProto:
    rowcount: int = 0

    async def execute(self, query: str, params: Any = None) -> None: ...
    async def fetchall(self) -> list[dict[str, Any]]: ...
    async def fetchone(self) -> dict[str, Any] | None: ...


class _FakeConnProto:
    def transaction(self) -> Any: ...
    def cursor(self, row_factory: Any = None) -> Any: ...


def _make_fake_conn(
    rows: list[dict[str, Any]],
    *,
    fail_rowcount_on_id: str | None = None,
    archive_check_hook: Any = None,
) -> tuple[Any, dict[str, Any]]:
    state: dict[str, Any] = {
        "rows": {str(r["automation_id"]): dict(r) for r in rows},
        "executed": [],
        "in_tx": False,
        "tx_count": 0,
        "rolled_back": False,
        "committed": False,
        "readonly_seen": False,
    }
    staged_rows: dict[str, dict[str, Any]] = {}

    @asynccontextmanager
    async def _tx() -> Any:
        nonlocal staged_rows
        state["tx_count"] += 1
        state["in_tx"] = True
        staged_rows = {k: dict(v) for k, v in state["rows"].items()}
        try:
            yield
        except Exception:
            state["rolled_back"] = True
            state["in_tx"] = False
            raise
        else:
            state["rows"] = staged_rows
            state["committed"] = True
            state["in_tx"] = False

    @asynccontextmanager
    async def _cursor(row_factory: Any = None) -> Any:
        del row_factory
        cur = create_autospec(_FakeCursorProto, instance=True)
        cur.rowcount = 0
        last_rows: list[dict[str, Any]] = []

        async def _execute(query: str, params: Any = None) -> None:
            nonlocal last_rows
            sql = " ".join(query.split())
            state["executed"].append((sql, params))
            if sql.startswith("SET TRANSACTION READ ONLY"):
                state["readonly_seen"] = True
                cur.rowcount = 0
                last_rows = []
                return
            if sql.startswith("SELECT ") and "FROM automations" in sql:
                if params and isinstance(params[0], list):
                    wanted = set(params[0])
                    selected = [
                        dict(v)
                        for k, v in sorted(staged_rows.items())
                        if k in wanted and v.get("deleted_at") is None and v.get("status") == "active"
                    ]
                else:
                    selected = [
                        dict(v)
                        for _k, v in sorted(staged_rows.items())
                        if v.get("deleted_at") is None and v.get("status") == "active"
                    ]
                last_rows = selected
                cur.rowcount = len(selected)
                return
            if sql.startswith("SELECT ") and "FROM user_preferences" in sql:
                last_rows = []
                cur.rowcount = 0
                return
            if sql.startswith("UPDATE automations"):
                if archive_check_hook is not None:
                    archive_check_hook()
                (
                    after_instruction,
                    after_ctx,
                    new_cv,
                    new_av,
                    updated_by,
                    audit_hist,
                    aid,
                    before_cv,
                ) = params
                target = staged_rows.get(str(aid))
                if (
                    fail_rowcount_on_id is not None
                    and str(aid) == fail_rowcount_on_id
                ) or target is None or int(target.get("config_version") or 1) != int(before_cv):
                    cur.rowcount = 0
                    return
                target["instruction"] = after_instruction
                target["additional_context"] = (
                    after_ctx.obj if hasattr(after_ctx, "obj") else after_ctx
                )
                target["config_version"] = int(new_cv)
                target["active_version"] = new_av
                target["updated_by"] = updated_by
                target["audit_history"] = (
                    audit_hist.obj if hasattr(audit_hist, "obj") else audit_hist
                )
                cur.rowcount = 1
                return
            raise AssertionError(f"Unexpected SQL: {sql}")

        async def _fetchall() -> list[dict[str, Any]]:
            return list(last_rows)

        async def _fetchone() -> dict[str, Any] | None:
            return last_rows[0] if last_rows else None

        cur.execute.side_effect = _execute
        cur.fetchall.side_effect = _fetchall
        cur.fetchone.side_effect = _fetchone
        yield cur

    conn = create_autospec(_FakeConnProto, instance=True)
    conn.transaction.side_effect = _tx
    conn.cursor.side_effect = _cursor
    return conn, state


def _sample_row(
    aid: str,
    *,
    instruction: str,
    additional_context: Any = None,
    status: str = "active",
    config_version: int = 1,
) -> dict[str, Any]:
    return {
        "automation_id": aid,
        "user_id": "user-1",
        "name": f"auto-{aid[:8]}",
        "file_name": None,
        "description": None,
        "trigger_type": "cron",
        "cron_expression": "0 8 * * 1-5",
        "timezone": "America/New_York",
        "trigger_config": {},
        "next_run_at": None,
        "last_run_at": None,
        "instruction": instruction,
        "workspace_id": "ws-1",
        "llm_model": None,
        "reasoning_effort": None,
        "additional_context": additional_context,
        "thread_strategy": "new",
        "conversation_thread_id": None,
        "status": status,
        "max_failures": 3,
        "failure_count": 0,
        "disable_reason": None,
        "delivery_config": {},
        "metadata": {},
        "scope": "personal",
        "notify_enabled": False,
        "notify_routes": [],
        "notify_storage_mode": "task_row",
        "config_version": config_version,
        "active_version": config_version,
        "audit_history": [],
        "created_by": "user-1",
        "updated_by": "user-1",
        "created_at": "2026-10-01T00:00:00Z",
        "updated_at": "2026-10-01T00:00:00Z",
        "deleted_at": None,
        "deleted_by": None,
    }


def test_rewrite_all_six_routes_and_preserve_unmigrated() -> None:
    text = (
        '1. researchdata.research(route="guidepoint", operation="search_library", '
        'query="NVDA Blackwell", start="2026-11-01", end="2026-11-28", limit=10, '
        'params={"keywords": ["NVDA"], "recency_bias": 50})\n'
        '2. research(route="company-wiki", operation="list", limit=50, params={"indexed_since": "2026-11-01"})\n'
        '3. tools.researchdata.research(route="sales-notes", query="META ads", start="2026-11-01", end="2026-11-28")\n'
        '4. researchdata.research(\n'
        '       route="tmtb",\n'
        '       operation="read",\n'
        '       document="tmtb:42",\n'
        '   )\n'
        '5. research(route="funda-ai", operation="search", query="TSLA")\n'
        '6. researchdata.research(route="all", operation="read", document="mail:123")\n'
        '7. researchdata.research(route="alphaengine", operation="search_library", query="NVDA")\n'
        '8. research(route="transcript", operation="search", query="NVDA")\n'
        '9. researchdata.research(route="tmeet", operation="list")\n'
        '10. researchdata.finance(route="sec", operation="list-filings", ticker="NVDA")\n'
        '11. {"route": "guidepoint", "operation": "search_library", "query": "AI", "limit": 5}\n'
        '12. {"route": "alphaengine", "operation": "search_library", "query": "AI"}\n'
    )
    rewritten = mod.rewrite_research_calls(text)

    assert 'dalton_guidepoint.search_library(query="NVDA Blackwell", start="2026-11-01", end="2026-11-28", limit=10, params={"keywords": ["NVDA"], "recency_bias": 50})' in rewritten
    assert 'dalton_company_wiki.list(limit=50, params={"indexed_since": "2026-11-01"})' in rewritten
    assert 'dalton_sales_notes.search(query="META ads", start="2026-11-01", end="2026-11-28")' in rewritten
    assert 'dalton_tmtb.read(\n       document="tmtb:42",\n   )' in rewritten
    assert 'dalton_funda_ai.search(query="TSLA")' in rewritten
    assert 'dalton_research_all.read(document="mail:123")' in rewritten
    assert '{"server": "dalton_guidepoint", "tool": "search_library", "arguments": {"query": "AI", "limit": 5}}' in rewritten

    # Unmigrated routes MUST stay verbatim
    assert 'researchdata.research(route="alphaengine", operation="search_library", query="NVDA")' in rewritten
    assert 'research(route="transcript", operation="search", query="NVDA")' in rewritten
    assert 'researchdata.research(route="tmeet", operation="list")' in rewritten
    assert 'researchdata.finance(route="sec", operation="list-filings", ticker="NVDA")' in rewritten
    assert '{"route": "alphaengine", "operation": "search_library", "query": "AI"}' in rewritten

    # Strictly idempotent
    assert mod.rewrite_research_calls(rewritten) == rewritten


def test_rewrite_additional_context_recursive() -> None:
    ctx = [
        {"type": "note", "content": 'Use researchdata.research(route="company-wiki", operation="topic", query="AI")'},
        {"type": "meta", "count": 3, "nested": {"hint": 'research(route="alphaengine", operation="search_library", query="AI")'}},
    ]
    after = mod.rewrite_additional_context(ctx)
    assert after[0]["content"] == 'Use dalton_company_wiki.topic(query="AI")'
    assert after[1]["count"] == 3
    assert after[1]["nested"]["hint"] == ctx[1]["nested"]["hint"]
    assert mod.rewrite_additional_context(after) == after


@pytest.mark.asyncio
async def test_dry_run_is_readonly_and_prints_diffs(tmp_path: Path) -> None:
    r1 = _sample_row(
        "11111111-1111-1111-1111-111111111111",
        instruction='Run researchdata.research(route="guidepoint", query="NVDA")',
        additional_context=[{"note": 'Read research(route="all", operation="read", document="mail:1")'}],
        config_version=3,
    )
    r2 = _sample_row(
        "22222222-2222-2222-2222-222222222222",
        instruction='Already migrated dalton_sales_notes.search(query="AAPL")',
        config_version=2,
    )
    r3 = _sample_row(
        "33333333-3333-3333-3333-333333333333",
        instruction='Disabled task researchdata.research(route="tmtb", query="MSFT")',
        status="paused",
    )
    conn, state = _make_fake_conn([r1, r2, r3])
    out_file = tmp_path / "plan.json"

    plan = await mod.run_dry_run(conn=conn, out_path=out_file)

    assert state["readonly_seen"] is True
    assert not any(sql.startswith("UPDATE") for sql, _ in state["executed"])
    assert plan["scanned_count"] == 2
    assert plan["expected_count"] == 1
    assert plan["skipped_count"] == 1
    assert plan["diffs"][0]["automation_id"] == r1["automation_id"]
    assert plan["diffs"][0]["instruction_changed"] is True
    assert plan["diffs"][0]["additional_context_changed"] is True
    assert out_file.exists()
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600

    report = mod.format_diff_report(plan)
    assert r1["automation_id"] in report
    assert "dalton_guidepoint.search_library" in report
    assert "dalton_research_all.read" in report


@pytest.mark.asyncio
async def test_apply_archives_before_update_advances_version_and_is_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r1 = _sample_row(
        "11111111-1111-1111-1111-111111111111",
        instruction='Call researchdata.research(route="sales-notes", operation="search", query="NVDA")',
        additional_context=[{"hint": 'research(route="company-wiki", operation="list", limit=20)'}],
        config_version=4,
    )
    r2 = _sample_row(
        "22222222-2222-2222-2222-222222222222",
        instruction='Already using dalton_tmtb.search(query="META")',
        config_version=2,
    )

    archive_file = tmp_path / "archive-batch-1.json"
    archive_existed_before_update = False

    def _check_archive_before_update() -> None:
        nonlocal archive_existed_before_update
        if archive_file.exists():
            snap = json.loads(archive_file.read_text(encoding="utf-8"))
            assert snap["status"] == "pending"
            assert snap["rows"][0]["before_instruction"] == r1["instruction"]
            archive_existed_before_update = True

    conn, state = _make_fake_conn([r1, r2], archive_check_hook=_check_archive_before_update)

    async def _fake_lock_pref(_uid: str, conn: Any = None) -> None:
        del conn

    async def _fake_prep_history(
        locked_row: dict[str, Any],
        update_fields: dict[str, Any],
        *,
        actor_user_id: str | None,
        action: str = "update",
        **kwargs: Any,
    ) -> tuple[dict[str, Any], bool]:
        del update_fields, kwargs
        next_cv = int(locked_row.get("config_version") or 1) + 1
        hist = list(locked_row.get("audit_history") or [])
        hist.append({"version": next_cv, "action": action, "actor_user_id": actor_user_id})
        return (
            {
                "config_version": next_cv,
                "active_version": next_cv,
                "updated_by": actor_user_id,
                "audit_history": hist,
            },
            False,
        )

    monkeypatch.setattr(
        mod,
        "lock_user_preferences",
        create_autospec(mod.lock_user_preferences, side_effect=_fake_lock_pref),
    )
    monkeypatch.setattr(
        mod,
        "prepare_update_history_columns",
        create_autospec(mod.prepare_update_history_columns, side_effect=_fake_prep_history),
    )

    res1 = await mod.run_apply(
        conn=conn,
        batch_id="batch-1",
        archive_file=archive_file,
    )
    assert archive_existed_before_update is True
    assert state["tx_count"] == 1
    assert state["committed"] is True
    assert res1["expected_count"] == 1
    assert res1["updated_count"] == 1
    assert res1["skipped_count"] == 1

    updated = state["rows"][r1["automation_id"]]
    assert updated["instruction"] == 'Call dalton_sales_notes.search(query="NVDA")'
    assert updated["additional_context"] == [{"hint": "dalton_company_wiki.list(limit=20)"}]
    assert updated["config_version"] == 5
    assert updated["active_version"] == 5
    assert updated["audit_history"][-1]["batch_id"] == "batch-1"
    assert stat.S_IMODE(archive_file.stat().st_mode) == 0o600
    final_arch = json.loads(archive_file.read_text(encoding="utf-8"))
    assert final_arch["status"] == "applied"
    assert final_arch["rows"][0]["before_config_version"] == 4
    assert final_arch["rows"][0]["after_config_version"] == 5

    # Retry skips already-migrated rows cleanly
    archive_file_2 = tmp_path / "archive-batch-2.json"
    res2 = await mod.run_apply(
        conn=conn,
        batch_id="batch-2",
        archive_file=archive_file_2,
    )
    assert res2["expected_count"] == 0
    assert res2["updated_count"] == 0
    assert res2["skipped_count"] == 2


@pytest.mark.asyncio
async def test_apply_rolls_back_on_rowcount_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r1 = _sample_row(
        "11111111-1111-1111-1111-111111111111",
        instruction='research(route="funda-ai", query="NVDA")',
        config_version=1,
    )
    r2 = _sample_row(
        "22222222-2222-2222-2222-222222222222",
        instruction='research(route="tmtb", query="AAPL")',
        config_version=1,
    )
    conn, state = _make_fake_conn([r1, r2], fail_rowcount_on_id=r2["automation_id"])

    async def _fake_lock_pref(_uid: str, conn: Any = None) -> None:
        del conn

    async def _fake_prep_history(
        locked_row: dict[str, Any],
        update_fields: dict[str, Any],
        *,
        actor_user_id: str | None,
        action: str = "update",
        **kwargs: Any,
    ) -> tuple[dict[str, Any], bool]:
        del update_fields, kwargs
        next_cv = int(locked_row.get("config_version") or 1) + 1
        return (
            {
                "config_version": next_cv,
                "active_version": next_cv,
                "updated_by": actor_user_id,
                "audit_history": [{"version": next_cv, "action": action}],
            },
            False,
        )

    monkeypatch.setattr(
        mod,
        "lock_user_preferences",
        create_autospec(mod.lock_user_preferences, side_effect=_fake_lock_pref),
    )
    monkeypatch.setattr(
        mod,
        "prepare_update_history_columns",
        create_autospec(mod.prepare_update_history_columns, side_effect=_fake_prep_history),
    )

    with pytest.raises(mod.OpsRefusalError, match="Rowcount assertion failed"):
        await mod.run_apply(conn=conn, batch_id="batch-fail", archive_dir=tmp_path)

    assert state["rolled_back"] is True
    # Even row 1 must be rolled back (single transaction atomicity)
    assert state["rows"][r1["automation_id"]]["instruction"] == r1["instruction"]
    assert state["rows"][r1["automation_id"]]["config_version"] == 1
