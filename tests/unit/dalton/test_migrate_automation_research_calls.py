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


class _FakePoolProto:
    async def open(self) -> None: ...
    async def close(self) -> None: ...


def _make_fake_conn(
    rows: list[dict[str, Any]],
    *,
    fail_rowcount_on_id: str | None = None,
    archive_check_hook: Any = None,
    lock_events: list[str] | None = None,
) -> tuple[Any, dict[str, Any]]:
    state: dict[str, Any] = {
        "rows": {str(r["automation_id"]): dict(r) for r in rows},
        "executed": [],
        "in_tx": False,
        "tx_count": 0,
        "rolled_back": False,
        "committed": False,
        "readonly_seen": False,
        "lock_events": lock_events if lock_events is not None else [],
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
            if sql.startswith("SELECT DISTINCT user_id FROM automations"):
                if params and isinstance(params[0], list):
                    wanted = set(params[0])
                    uids = sorted(
                        {
                            str(v.get("user_id") or "")
                            for k, v in staged_rows.items()
                            if k in wanted
                            and v.get("deleted_at") is None
                            and v.get("status") in ("active", "executing")
                        }
                    )
                else:
                    uids = sorted(
                        {
                            str(v.get("user_id") or "")
                            for v in staged_rows.values()
                            if v.get("deleted_at") is None
                            and v.get("status") in ("active", "executing")
                        }
                    )
                last_rows = [{"user_id": u} for u in uids if u]
                cur.rowcount = len(last_rows)
                return
            if sql.startswith("SELECT ") and "FROM automations" in sql:
                if "FOR UPDATE" in sql:
                    state["lock_events"].append("lock:automations")
                if params and isinstance(params[0], list):
                    wanted = set(params[0])
                    selected = [
                        dict(v)
                        for k, v in sorted(staged_rows.items())
                        if k in wanted
                        and v.get("deleted_at") is None
                        and v.get("status") in ("active", "executing")
                    ]
                else:
                    selected = [
                        dict(v)
                        for _k, v in sorted(staged_rows.items())
                        if v.get("deleted_at") is None
                        and v.get("status") in ("active", "executing")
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
                    (fail_rowcount_on_id is not None and str(aid) == fail_rowcount_on_id)
                    or target is None
                    or target.get("status") not in ("active", "executing")
                    or int(target.get("config_version") or 1) != int(before_cv)
                ):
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
    user_id: str = "user-1",
) -> dict[str, Any]:
    return {
        "automation_id": aid,
        "user_id": user_id,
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
        "created_by": user_id,
        "updated_by": user_id,
        "created_at": "2026-10-01T00:00:00Z",
        "updated_at": "2026-10-01T00:00:00Z",
        "deleted_at": None,
        "deleted_by": None,
    }


def _patch_history_and_lock(
    monkeypatch: pytest.MonkeyPatch,
    *,
    lock_events: list[str] | None = None,
) -> None:
    async def _fake_lock_pref(uid: str, conn: Any = None) -> None:
        del conn
        if lock_events is not None:
            lock_events.append(f"lock:user_preferences:{uid}")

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


def test_rewrite_all_six_routes_and_preserve_unmigrated() -> None:
    text = (
        "请按以下步骤查询：\n"
        "```python\n"
        "from tools.researchdata import research, finance\n"
        'r1 = research(route="guidepoint", operation="search_library", '
        'query="NVDA Blackwell", start="2026-11-01", end="2026-11-28", limit=10, '
        'params={"keywords": ["NVDA"], "recency_bias": 50})\n'
        'r2 = research(route="company-wiki", operation="list", limit=50, params={"indexed_since": "2026-11-01"})\n'
        'r3 = tools.researchdata.research(route="sales-notes", query="META ads", start="2026-11-01", end="2026-11-28")\n'
        "r4 = research(\n"
        '    route="tmtb",\n'
        '    operation="read",\n'
        '    document="tmtb:42",\n'
        ")\n"
        'r5 = research(route="funda-ai", operation="search", query="TSLA")\n'
        'r6 = research(route="all", operation="read", document="mail:123")\n'
        'r7 = research(route="alphaengine", operation="search_library", query="NVDA")\n'
        'r8 = research(route="transcript", operation="search", query="NVDA")\n'
        'r9 = research(route="tmeet", operation="list")\n'
        'r10 = finance(route="sec", operation="list-filings", ticker="NVDA")\n'
        "```\n"
        '11. {"tool": "researchdata.research", "route": "guidepoint", "operation": "search_library", "query": "AI", "limit": 5, "params": {"keywords": ["NVDA"]}}\n'
        '12. {"tool": "researchdata", "arguments": {"route": "sales-notes", "ticker": "META", "query": "ads"}}\n'
        '13. {"tool": "researchdata.research", "route": "alphaengine", "operation": "search_library", "query": "AI"}\n'
    )
    rewritten, manual = mod.rewrite_research_calls_with_report(text)
    assert manual == []

    # Imports synced: research kept because alphaengine/transcript/tmeet remain, connectors added
    assert "from tools.researchdata import research, finance" in rewritten
    for srv in (
        "dalton_company_wiki",
        "dalton_funda_ai",
        "dalton_guidepoint",
        "dalton_research_all",
        "dalton_sales_notes",
        "dalton_tmtb",
    ):
        assert f"from tools import {srv}" in rewritten

    assert 'dalton_guidepoint.search_library(query="NVDA Blackwell", start="2026-11-01", end="2026-11-28", limit=10, params={"keywords": ["NVDA"], "recency_bias": 50})' in rewritten
    assert 'dalton_company_wiki.list(limit=50, params={"indexed_since": "2026-11-01"})' in rewritten
    assert 'dalton_sales_notes.search(query="META ads", start="2026-11-01", end="2026-11-28")' in rewritten
    assert 'dalton_tmtb.read(\n    document="tmtb:42",\n)' in rewritten
    assert 'dalton_funda_ai.search(query="TSLA")' in rewritten
    assert 'dalton_research_all.read(document="mail:123")' in rewritten
    assert '{"server": "dalton_guidepoint", "tool": "search_library", "arguments": {"query": "AI", "limit": 5, "params": {"keywords": ["NVDA"]}}}' in rewritten
    assert '{"server": "dalton_sales_notes", "tool": "search", "arguments": {"query": "META ads"}}' in rewritten

    # Unmigrated routes MUST stay verbatim
    assert 'research(route="alphaengine", operation="search_library", query="NVDA")' in rewritten
    assert 'research(route="transcript", operation="search", query="NVDA")' in rewritten
    assert 'research(route="tmeet", operation="list")' in rewritten
    assert 'finance(route="sec", operation="list-filings", ticker="NVDA")' in rewritten
    assert '{"tool": "researchdata.research", "route": "alphaengine", "operation": "search_library", "query": "AI"}' in rewritten

    # Strictly idempotent
    assert mod.rewrite_research_calls(rewritten) == rewritten


def test_python_import_sync_drops_unused_researchdata_and_validates_ast() -> None:
    """Rewriting Python removes unused `from tools.researchdata import research`, adds target
    connector imports, and rolls back if rewritten code fails AST or has unbound names."""
    # 1. All calls migrated -> `from tools.researchdata import research` is dropped
    src = (
        "from tools.researchdata import research\n"
        'res = research(route="sales-notes", query="META", ticker="META")\n'
    )
    after, manual = mod.rewrite_research_calls_with_report(src)
    assert manual == []
    assert "from tools.researchdata import research" not in after
    assert "from tools import dalton_sales_notes" in after
    assert 'res = dalton_sales_notes.search(query="META")' in after
    assert mod.rewrite_research_calls(after) == after

    # 2. `from tools.researchdata import research, finance` -> only unused `research` is dropped
    src_mixed_imp = (
        "from tools.researchdata import research, finance\n"
        'a = research(route="tmtb", query="NVDA")\n'
        'b = finance(route="sec", operation="list-filings", ticker="NVDA")\n'
    )
    after_mixed, manual_mixed = mod.rewrite_research_calls_with_report(src_mixed_imp)
    assert manual_mixed == []
    assert "from tools.researchdata import finance" in after_mixed
    assert "from tools.researchdata import research" not in after_mixed
    assert "from tools import dalton_tmtb" in after_mixed
    assert 'a = dalton_tmtb.search(query="NVDA")' in after_mixed

    # 3. Direct `tools.researchdata.research(...)` without import line gets `from tools import ...`
    src_direct = 'res = tools.researchdata.research(route="company-wiki", operation="list", limit=20)\n'
    after_direct, manual_direct = mod.rewrite_research_calls_with_report(src_direct)
    assert manual_direct == []
    assert after_direct == (
        "from tools import dalton_company_wiki\n"
        "res = dalton_company_wiki.list(limit=20)\n"
    )

    # 4. Unbound free variable in code -> post-check rolls back to original and flags manual review
    src_unbound = (
        "from tools.researchdata import research\n"
        'res = research(route="sales-notes", query=undefined_query_var)\n'
    )
    after_unbound, manual_unbound = mod.rewrite_research_calls_with_report(src_unbound)
    assert after_unbound == src_unbound
    assert len(manual_unbound) == 1
    assert "undefined_query_var" in manual_unbound[0]["reason"]


def test_unconfirmed_binding_notices_research_prose_and_strings_marked_manual_review() -> None:
    """`from notices import research`, unbound calls, parse failures, string literals, and
    natural-language call-like text must NEVER be rewritten and must be marked 需人工."""
    # 1. `from notices import research` (Codex High 1 repro)
    notices_code = (
        "from notices import research\n"
        'res = research(route="all", query="alerts")\n'
    )
    after_notices, manual_notices = mod.rewrite_research_calls_with_report(notices_code)
    assert after_notices == notices_code
    assert len(manual_notices) == 1
    assert "notices.research" in manual_notices[0]["reason"]

    # 2. Unbound bare `research(route="all", ...)` without `from tools.researchdata import research`
    unbound_call = 'res = research(route="all", query="alerts")\n'
    after_bare, manual_bare = mod.rewrite_research_calls_with_report(unbound_call)
    assert after_bare == unbound_call
    assert len(manual_bare) == 1

    # 3. Unbound `researchdata.research(...)` without `from tools import researchdata`
    unbound_rd = 'res = researchdata.research(route="sales-notes", query="META")\n'
    after_rd, manual_rd = mod.rewrite_research_calls_with_report(unbound_rd)
    assert after_rd == unbound_rd
    assert len(manual_rd) == 1

    # 4. Call-like text inside a Python string literal
    in_string = (
        "from tools.researchdata import research\n"
        'example = \'research(route="sales-notes", query="META")\'\n'
    )
    after_str, manual_str = mod.rewrite_research_calls_with_report(in_string)
    assert after_str == in_string
    assert len(manual_str) == 1
    assert "字符串字面量" in manual_str[0]["reason"]

    # 5. Natural language prose containing call-like text
    prose = '请调用 research(route="sales-notes", query="META") 检索卖方纪要。'
    after_prose, manual_prose = mod.rewrite_research_calls_with_report(prose)
    assert after_prose == prose
    assert len(manual_prose) == 1

    # 6. Syntax-broken Python code block
    broken = '```python\nfrom tools.researchdata import research\nresearch(route="tmtb", query="AI"\n```\n'
    after_broken, manual_broken = mod.rewrite_research_calls_with_report(broken)
    assert after_broken == broken
    assert len(manual_broken) >= 1


def test_jsonrpc_envelopes_and_image_calls_are_never_rewritten_and_marked_manual() -> None:
    """JSON-RPC requests (`jsonrpc`/`method`/`id`/`params`) and all image-related calls/prose
    must be preserved untouched and flagged 需人工."""
    # 1. JSON-RPC request in text
    rpc_text = (
        'Send: {"jsonrpc": "2.0", "id": 7, "method": "tools/call", '
        '"params": {"name": "researchdata.research", '
        '"arguments": {"route": "sales-notes", "query": "META"}}}'
    )
    after_rpc, manual_rpc = mod.rewrite_research_calls_with_report(rpc_text)
    assert after_rpc == rpc_text
    assert len(manual_rpc) == 1
    assert "JSON-RPC" in manual_rpc[0]["reason"]

    # 2. JSON-RPC request directly as an additional_context dict object
    rpc_obj = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "research",
            "arguments": {"route": "tmtb", "query": "NVDA"},
        },
    }
    after_rpc_obj, manual_rpc_obj = mod.rewrite_additional_context_with_report(rpc_obj)
    assert after_rpc_obj == rpc_obj
    assert len(manual_rpc_obj) == 1
    assert "JSON-RPC" in manual_rpc_obj[0]["reason"]

    # 3. Image search (`media="images"` / `media="all"`) and image read (`document="image:..."`)
    img_cases = [
        (
            "from tools.researchdata import research\n"
            'res = research(route="tmtb", query="rack", params={"media": "images"})\n'
        ),
        (
            "from tools.researchdata import research\n"
            'res = research(route="tmtb", query="rack", media="images")\n'
        ),
        (
            "from tools.researchdata import research\n"
            'res = research(route="sales-notes", operation="read", document="image:42")\n'
        ),
        (
            '{"tool": "researchdata.research", "route": "sales-notes", '
            '"operation": "read", "document": "image:99"}'
        ),
        (
            '{"tool": "researchdata.research", "route": "tmtb", '
            '"query": "charts", "params": {"media": "images"}}'
        ),
        "先按公司名搜索图片，找到核心图表后核对数字。",
    ]
    for sample in img_cases:
        after_img, manual_img = mod.rewrite_research_calls_with_report(sample)
        assert after_img == sample, f"Image sample must not be rewritten: {sample}"
        assert len(manual_img) >= 1, f"Image sample must be flagged manual: {sample}"
        assert any("图片" in m["reason"] for m in manual_img), manual_img


def test_plain_json_with_route_is_not_misrewritten() -> None:
    """Plain JSON objects with `route` (no researchdata tool/name) must never be modified."""
    samples = [
        'Config: {"route": "all", "label": "general notices"}',
        'Dispatch: {"route": "all", "mode": "digest", "enabled": true}',
        'Metadata: {"route": "sales-notes", "title": "Daily Wrap", "count": 4}',
        'Not researchdata: {"tool": "notify_router", "route": "all", "channel": "feishu"}',
        'Bare dict without tool/name: {"route": "guidepoint", "operation": "search_library", "query": "AI"}',
    ]
    for sample in samples:
        rewritten, manual = mod.rewrite_research_calls_with_report(sample)
        assert rewritten == sample, f"Mis-rewrote plain JSON: {sample} -> {rewritten}"
        assert manual == []

    # Same guarantee inside additional_context JSONB dicts
    ctx = {
        "notify": {"route": "all", "label": "general notices"},
        "steps": [
            {"route": "tmtb", "mode": "summary"},
            {"tool": "custom_notifier", "route": "all", "target": "pm"},
        ],
    }
    after_ctx, manual_ctx = mod.rewrite_additional_context_with_report(ctx)
    assert after_ctx == ctx
    assert manual_ctx == []


def test_parameter_mapping_and_operation_aliases() -> None:
    """Verify per-route operation aliases and parameter mapping tables match split connector signatures."""
    cases = [
        # sales-notes top-level ticker -> query (no query) & merged into query (with query)
        (
            'from tools import researchdata\nresearchdata.research(route="sales-notes", ticker="NVDA", limit=10)\n',
            'from tools import dalton_sales_notes\ndalton_sales_notes.search(limit=10, query="NVDA")\n',
        ),
        (
            'from tools.researchdata import research\nresearch(route="sales-notes", ticker="META", query="ads bogey", layer="raw")\n',
            'from tools import dalton_sales_notes\ndalton_sales_notes.search(query="META ads bogey", params={"layer": "raw"})\n',
        ),
        # guidepoint operation="search" / "query" alias -> search_library, top-level keywords/size/start_date
        (
            'from tools.researchdata import research\nresearch(route="guidepoint", operation="search", query="GPU demand", start_date="2026-10-01", keywords=["NVDA"], size=10)\n',
            'from tools import dalton_guidepoint\ndalton_guidepoint.search_library(query="GPU demand", start="2026-10-01", limit=10, params={"keywords": ["NVDA"]})\n',
        ),
        (
            'from tools.researchdata import research\nresearch(route="guidepoint", operation="query", ticker="META")\n',
            'from tools import dalton_guidepoint\ndalton_guidepoint.search_library(query="META")\n',
        ),
        # company-wiki get_document alias -> read, doc_id -> document, list ticker -> params.company
        (
            'from tools import researchdata\nresearchdata.research(route="company-wiki", operation="get_document", doc_id="wiki:12", offset=0, max_chars=20000)\n',
            'from tools import dalton_company_wiki\ndalton_company_wiki.read(document="wiki:12", params={"offset": 0, "max_chars": 20000})\n',
        ),
        (
            'from tools.researchdata import research\nresearch(route="company-wiki", operation="list", ticker="AAPL", indexed_since="2026-11-01")\n',
            'from tools import dalton_company_wiki\ndalton_company_wiki.list(params={"indexed_since": "2026-11-01", "company": "AAPL"})\n',
        ),
        # tmtb / funda-ai ticker merged into query & existing params merged cleanly
        (
            'from tools.researchdata import research\nresearch(route="tmtb", ticker="NVDA", query="rack scale", params={"search_mode": "keyword"}, sender="TMTB")\n',
            'from tools import dalton_tmtb\ndalton_tmtb.search(query="NVDA rack scale", params={"search_mode": "keyword", "sender": "TMTB"})\n',
        ),
        (
            'from tools.researchdata import research\nresearch(route="funda-ai", operation="get", doc_id="funda:99")\n',
            'from tools import dalton_funda_ai\ndalton_funda_ai.read(document="funda:99")\n',
        ),
        # all keeps top-level ticker and folds sources into params
        (
            'from tools import researchdata\nresearchdata.research(route="all", ticker="MSFT", query="Azure", sources=["sales-notes", "tmtb"])\n',
            'from tools import dalton_research_all\ndalton_research_all.search(query="Azure", ticker="MSFT", params={"sources": ["sales-notes", "tmtb"]})\n',
        ),
    ]
    for before, expected in cases:
        after, manual = mod.rewrite_research_calls_with_report(before)
        assert manual == [], f"Unexpected manual review for {before}: {manual}"
        assert after == expected, f"Expected {expected!r}, got {after!r}"
        assert mod.rewrite_research_calls(after) == after


def test_unconvertible_calls_left_untouched_and_marked_manual_review() -> None:
    """Calls that cannot be safely mapped to target signatures stay unchanged and are flagged 需人工."""
    unconvertible = [
        # Unknown parameter
        'from tools import researchdata\nresearchdata.research(route="sales-notes", query="META", unknown_flag=True)\n',
        # Unsupported operation for route
        'from tools import researchdata\nresearchdata.research(route="guidepoint", operation="read", document="gp:1")\n',
        # Cannot statically merge ticker into non-literal query variable
        'from tools import researchdata\nmy_ticker = "META"\nmy_query = "ads"\nresearchdata.research(route="sales-notes", ticker=my_ticker, query=my_query)\n',
        # Dynamic route on explicit researchdata.research
        'from tools import researchdata\ntarget_route = "sales-notes"\nresearchdata.research(route=target_route, query="META")\n',
        # Missing required document on read
        'from tools import researchdata\nresearchdata.research(route="tmtb", operation="read")\n',
        # Dynamic params expression when top-level filter needs folding
        'from tools import researchdata\nextra_params = {}\nresearchdata.research(route="company-wiki", query="AI", company="NVDA", params=extra_params)\n',
    ]
    for sample in unconvertible:
        after, manual = mod.rewrite_research_calls_with_report(sample)
        assert after == sample, f"Should not modify unconvertible call: {sample}"
        assert len(manual) == 1, f"Expected 1 manual review entry for {sample}, got {manual}"

    # Preview report prints 需人工 section for unconvertible rows
    row = _sample_row(
        "99999999-9999-9999-9999-999999999999",
        instruction='from tools import researchdata\nresearchdata.research(route="sales-notes", query="META", bogus_param=1)\n',
    )
    diff, manual_items = mod.compute_row_migration_with_manual(row)
    assert diff is None
    assert len(manual_items) == 1
    report = mod.format_diff_report(
        {
            "scanned_count": 1,
            "expected_count": 0,
            "skipped_count": 1,
            "manual_review_count": 1,
            "diffs": [],
            "manual_review": [
                {
                    "automation_id": row["automation_id"],
                    "name": row["name"],
                    "user_id": row["user_id"],
                    "items": manual_items,
                }
            ],
        }
    )
    assert "需人工" in report
    assert "bogus_param" in report


def test_rewrite_additional_context_strings_and_json_call_objects() -> None:
    ctx = [
        {
            "type": "note",
            "content": (
                "```python\n"
                "from tools.researchdata import research\n"
                'res = research(route="company-wiki", operation="topic", query="AI")\n'
                "```\n"
            ),
        },
        {"tool": "researchdata.research", "route": "sales-notes", "ticker": "META", "query": "ads"},
        {
            "name": "researchdata",
            "arguments": {"route": "guidepoint", "operation": "search", "query": "Blackwell", "size": 15},
        },
        {"route": "all", "label": "general notices"},
        {
            "type": "meta",
            "count": 3,
            "nested": {
                "hint": 'from tools.researchdata import research\nresearch(route="alphaengine", operation="search_library", query="AI")\n'
            },
        },
    ]
    after, manual = mod.rewrite_additional_context_with_report(ctx)
    assert manual == []
    assert after[0]["content"] == (
        "```python\n"
        "from tools import dalton_company_wiki\n"
        'res = dalton_company_wiki.topic(query="AI")\n'
        "```\n"
    )
    assert after[1] == {
        "server": "dalton_sales_notes",
        "tool": "search",
        "arguments": {"query": "META ads"},
    }
    assert after[2] == {
        "server": "dalton_guidepoint",
        "tool": "search_library",
        "arguments": {"query": "Blackwell", "limit": 15},
    }
    # Plain JSON object untouched
    assert after[3] == {"route": "all", "label": "general notices"}
    # Unmigrated route untouched
    assert after[4]["nested"]["hint"] == ctx[4]["nested"]["hint"]
    assert mod.rewrite_additional_context(after) == after


@pytest.mark.asyncio
async def test_dry_run_includes_executing_tasks_and_manual_review(tmp_path: Path) -> None:
    r1 = _sample_row(
        "11111111-1111-1111-1111-111111111111",
        instruction=(
            "```python\n"
            "from tools.researchdata import research\n"
            'res = research(route="guidepoint", operation="search", query="NVDA")\n'
            "```\n"
        ),
        additional_context=[
            {
                "note": (
                    "from tools.researchdata import research\n"
                    'doc = research(route="all", operation="read", document="mail:1")\n'
                )
            }
        ],
        config_version=3,
    )
    r2 = _sample_row(
        "22222222-2222-2222-2222-222222222222",
        instruction=(
            "```python\n"
            'res = tools.researchdata.research(route="sales-notes", ticker="AAPL")\n'
            "```\n"
        ),
        status="executing",
        config_version=2,
    )
    r3 = _sample_row(
        "33333333-3333-3333-3333-333333333333",
        instruction='from tools.researchdata import research\nresearch(route="tmtb", query="MSFT")\n',
        status="paused",
    )
    r4 = _sample_row(
        "44444444-4444-4444-4444-444444444444",
        instruction='from tools.researchdata import research\nresearch(route="sales-notes", query="NVDA", bad_arg=1)\n',
    )
    conn, state = _make_fake_conn([r1, r2, r3, r4])
    out_file = tmp_path / "plan.json"

    plan = await mod.run_dry_run(conn=conn, out_path=out_file)

    assert state["readonly_seen"] is True
    assert not any(sql.startswith("UPDATE") for sql, _ in state["executed"])
    assert plan["scanned_count"] == 3  # active + executing (excludes paused)
    assert plan["expected_count"] == 2
    assert plan["skipped_count"] == 1  # r4 unchanged
    assert plan["manual_review_count"] == 1
    assert plan["manual_review"][0]["automation_id"] == r4["automation_id"]
    assert {d["automation_id"] for d in plan["diffs"]} == {r1["automation_id"], r2["automation_id"]}
    assert out_file.exists()
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600

    report = mod.format_diff_report(plan)
    assert "dalton_guidepoint.search_library" in report
    assert "dalton_sales_notes.search" in report
    assert "需人工" in report


@pytest.mark.asyncio
async def test_apply_locks_user_preferences_before_automations_and_is_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r1 = _sample_row(
        "11111111-1111-1111-1111-111111111111",
        user_id="user-b",
        instruction=(
            "```python\n"
            "from tools.researchdata import research\n"
            'res = research(route="sales-notes", operation="search", ticker="NVDA")\n'
            "```\n"
        ),
        additional_context=[
            {
                "hint": (
                    "from tools.researchdata import research\n"
                    'docs = research(route="company-wiki", operation="list", limit=20)\n'
                )
            }
        ],
        config_version=4,
    )
    r2 = _sample_row(
        "22222222-2222-2222-2222-222222222222",
        user_id="user-a",
        instruction=(
            "from tools.researchdata import research\n"
            'res = research(route="tmtb", query="META")\n'
        ),
        config_version=2,
    )

    archive_file = tmp_path / "archive-batch-1.json"
    archive_existed_before_update = False
    lock_events: list[str] = []

    def _check_archive_before_update() -> None:
        nonlocal archive_existed_before_update
        if archive_file.exists():
            snap = json.loads(archive_file.read_text(encoding="utf-8"))
            assert snap["status"] == "pending"
            assert snap["rows"][0]["before_instruction"] == r1["instruction"]
            archive_existed_before_update = True

    conn, state = _make_fake_conn(
        [r1, r2],
        archive_check_hook=_check_archive_before_update,
        lock_events=lock_events,
    )
    plan_file = tmp_path / "reviewed-plan.json"
    plan = await mod.run_dry_run(conn=conn, out_path=plan_file)
    assert plan["expected_count"] == 2
    lock_events.clear()
    state["tx_count"] = 0

    _patch_history_and_lock(monkeypatch, lock_events=lock_events)

    res1 = await mod.run_apply(
        conn=conn,
        plan_path=plan_file,
        batch_id="batch-1",
        archive_file=archive_file,
    )
    assert archive_existed_before_update is True
    assert state["tx_count"] == 1
    assert state["committed"] is True
    assert res1["expected_count"] == 2
    assert res1["updated_count"] == 2
    assert res1["skipped_count"] == 0

    # Verify lock ordering: user_preferences (sorted by user_id) BEFORE automations FOR UPDATE
    assert lock_events == [
        "lock:user_preferences:user-a",
        "lock:user_preferences:user-b",
        "lock:automations",
    ]

    updated = state["rows"][r1["automation_id"]]
    assert updated["instruction"] == (
        "```python\n"
        "from tools import dalton_sales_notes\n"
        'res = dalton_sales_notes.search(query="NVDA")\n'
        "```\n"
    )
    assert updated["additional_context"] == [
        {
            "hint": (
                "from tools import dalton_company_wiki\n"
                "docs = dalton_company_wiki.list(limit=20)\n"
            )
        }
    ]
    assert updated["config_version"] == 5
    assert updated["active_version"] == 5
    assert updated["audit_history"][-1]["batch_id"] == "batch-1"
    assert stat.S_IMODE(archive_file.stat().st_mode) == 0o600
    final_arch = json.loads(archive_file.read_text(encoding="utf-8"))
    assert final_arch["status"] == "applied"
    assert final_arch["rows"][0]["before_config_version"] == 4
    assert final_arch["rows"][0]["after_config_version"] == 5

    # Reusing the exact same archive_file MUST fail exclusively and preserve original archive
    with pytest.raises(mod.OpsRefusalError, match="already exists"):
        await mod.run_apply(
            conn=conn,
            plan_path=plan_file,
            batch_id="batch-1",
            archive_file=archive_file,
        )
    preserved_arch = json.loads(archive_file.read_text(encoding="utf-8"))
    assert preserved_arch["rows"][0]["before_instruction"] == r1["instruction"]

    # Retry with a fresh archive skips already-migrated rows cleanly
    archive_file_2 = tmp_path / "archive-batch-2.json"
    res2 = await mod.run_apply(
        conn=conn,
        plan_path=plan_file,
        batch_id="batch-2",
        archive_file=archive_file_2,
    )
    assert res2["expected_count"] == 0
    assert res2["updated_count"] == 0
    assert res2["skipped_count"] == 2


@pytest.mark.asyncio
async def test_apply_with_plan_executes_only_reviewed_diff_and_skips_drifted_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r_ok = _sample_row(
        "11111111-1111-1111-1111-111111111111",
        instruction='from tools.researchdata import research\nresearch(route="sales-notes", query="NVDA")\n',
        config_version=2,
    )
    r_drifted = _sample_row(
        "22222222-2222-2222-2222-222222222222",
        instruction='from tools.researchdata import research\nresearch(route="tmtb", query="AAPL")\n',
        config_version=3,
    )
    r_paused = _sample_row(
        "33333333-3333-3333-3333-333333333333",
        instruction='from tools.researchdata import research\nresearch(route="funda-ai", query="MSFT")\n',
        config_version=1,
    )
    r_already = _sample_row(
        "44444444-4444-4444-4444-444444444444",
        instruction='from tools.researchdata import research\nresearch(route="guidepoint", query="META")\n',
        config_version=5,
    )

    conn, state = _make_fake_conn([r_ok, r_drifted, r_paused, r_already])
    plan_file = tmp_path / "preview-plan.json"
    plan = await mod.run_dry_run(conn=conn, out_path=plan_file)
    assert plan["expected_count"] == 4

    # Simulate drift AFTER preview was generated:
    # 1) r_drifted was edited by a user (even still containing a legacy call -> must NOT regenerate diff!)
    state["rows"][r_drifted["automation_id"]]["instruction"] = (
        'from tools.researchdata import research\nresearch(route="tmtb", query="AAPL new")\n'
    )
    state["rows"][r_drifted["automation_id"]]["config_version"] = 4
    # 2) r_paused was paused after preview
    state["rows"][r_paused["automation_id"]]["status"] = "paused"
    # 3) r_already was already migrated to the exact planned after_instruction
    state["rows"][r_already["automation_id"]]["instruction"] = (
        'from tools import dalton_guidepoint\ndalton_guidepoint.search_library(query="META")\n'
    )

    _patch_history_and_lock(monkeypatch)
    res = await mod.run_apply(
        conn=conn,
        plan_path=plan_file,
        batch_id="batch-plan-drift",
        archive_dir=tmp_path,
    )

    # Only r_ok matches preview's before_* and config_version -> executed count == 1
    assert res["expected_count"] == 1
    assert res["updated_count"] == 1
    assert res["skipped_count"] == 1
    assert res["skipped_already_migrated"] == [r_already["automation_id"]]
    assert res["skipped_drifted_count"] == 2
    drifted_by_id = {item["automation_id"]: item["reason"] for item in res["skipped_drifted"]}
    assert drifted_by_id[r_drifted["automation_id"]] == "content_changed_since_preview"
    assert drifted_by_id[r_paused["automation_id"]] == "missing_or_inactive"

    # r_ok updated using exact reviewed diff; r_drifted left untouched (NOT re-generated!)
    assert state["rows"][r_ok["automation_id"]]["instruction"] == (
        'from tools import dalton_sales_notes\ndalton_sales_notes.search(query="NVDA")\n'
    )
    assert state["rows"][r_drifted["automation_id"]]["instruction"] == (
        'from tools.researchdata import research\nresearch(route="tmtb", query="AAPL new")\n'
    )
    assert state["rows"][r_drifted["automation_id"]]["config_version"] == 4


@pytest.mark.asyncio
async def test_apply_rolls_back_on_rowcount_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r1 = _sample_row(
        "11111111-1111-1111-1111-111111111111",
        instruction='from tools.researchdata import research\nresearch(route="funda-ai", query="NVDA")\n',
        config_version=1,
    )
    r2 = _sample_row(
        "22222222-2222-2222-2222-222222222222",
        instruction='from tools.researchdata import research\nresearch(route="tmtb", query="AAPL")\n',
        config_version=1,
    )
    conn, state = _make_fake_conn([r1, r2], fail_rowcount_on_id=r2["automation_id"])
    plan = await mod.run_dry_run(conn=conn)
    _patch_history_and_lock(monkeypatch)

    with pytest.raises(mod.OpsRefusalError, match="Rowcount assertion failed"):
        await mod.run_apply(conn=conn, plan_data=plan, batch_id="batch-fail", archive_dir=tmp_path)

    assert state["rolled_back"] is True
    # Even row 1 must be rolled back (single transaction atomicity)
    assert state["rows"][r1["automation_id"]]["instruction"] == r1["instruction"]
    assert state["rows"][r1["automation_id"]]["config_version"] == 1


def test_cli_main_opens_and_closes_sync_pool_for_dry_run_and_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CLI entry calls synchronous `get_or_create_pool()` + `await pool.open()`/`close()`."""
    events: list[str] = []

    fake_pool = create_autospec(_FakePoolProto, instance=True)

    async def _open() -> None:
        events.append("pool.open")

    async def _close() -> None:
        events.append("pool.close")

    fake_pool.open.side_effect = _open
    fake_pool.close.side_effect = _close

    def _sync_get_pool() -> Any:
        events.append("get_or_create_pool")
        return fake_pool

    r1 = _sample_row(
        "11111111-1111-1111-1111-111111111111",
        instruction='from tools.researchdata import research\nresearch(route="sales-notes", query="NVDA")\n',
    )
    conn, _state = _make_fake_conn([r1])

    @asynccontextmanager
    async def _fake_get_db_connection(existing: Any = None) -> Any:
        yield existing or conn

    monkeypatch.setattr(mod, "get_or_create_pool", create_autospec(mod.get_or_create_pool, side_effect=_sync_get_pool))
    monkeypatch.setattr(mod, "get_db_connection", _fake_get_db_connection)
    _patch_history_and_lock(monkeypatch)

    # 1. Dry-run CLI path (saves reviewed plan)
    plan_file = tmp_path / "cli-plan.json"
    rc_dry = mod.main(["--json", "--out", str(plan_file)])
    assert rc_dry == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["expected_count"] == 1
    assert plan_file.exists()
    assert events == ["get_or_create_pool", "pool.open", "pool.close"]

    # 2. --apply CLI path WITH --plan
    events.clear()
    arch = tmp_path / "cli-apply-archive.json"
    rc_apply = mod.main(
        ["--apply", "--plan", str(plan_file), "--archive-file", str(arch), "--batch-id", "cli-b1"]
    )
    assert rc_apply == 0
    apply_out = json.loads(capsys.readouterr().out)
    assert apply_out["updated_count"] == 1
    assert events == ["get_or_create_pool", "pool.open", "pool.close"]


@pytest.mark.asyncio
async def test_apply_without_plan_is_rejected_without_touching_db(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Item 1: `--apply` without `--plan` must exit with an error and never touch the DB."""
    pool_called = False

    def _forbid_pool() -> Any:
        nonlocal pool_called
        pool_called = True
        raise AssertionError("DB pool must not be opened when --apply lacks --plan")

    monkeypatch.setattr(
        mod,
        "get_or_create_pool",
        create_autospec(mod.get_or_create_pool, side_effect=_forbid_pool),
    )

    rc = mod.main(["--apply"])
    assert rc != 0
    assert pool_called is False
    err_text = capsys.readouterr().err
    assert "先运行预览生成计划，审核后用 --plan 执行" in err_text

    # Direct run_apply() without plan_path / plan_data must also refuse before touching DB
    r1 = _sample_row(
        "11111111-1111-1111-1111-111111111111",
        instruction='from tools.researchdata import research\nresearch(route="sales-notes", query="NVDA")\n',
    )
    conn, state = _make_fake_conn([r1])
    with pytest.raises(mod.OpsRefusalError, match="先运行预览生成计划，审核后用 --plan 执行"):
        await mod.run_apply(conn=conn)
    assert state["executed"] == []
    assert state["tx_count"] == 0

    # --help and module docstring both reflect the --plan requirement
    help_text = mod._build_parser().format_help()
    assert "--plan" in help_text
    assert "required with `--apply`" in help_text
    assert "--apply --plan <plan.json>" in (mod.__doc__ or "")


def test_r4_conditional_import_preserves_block_verbatim_and_marks_manual() -> None:
    """Item 2.1: Conditional import (`if`/`try`) in the same block -> whole block preserved & 需人工."""
    samples = [
        (
            "from notices import research\n"
            "if False:\n"
            "    from tools.researchdata import research\n"
            'res = research(route="all", query="alerts")\n'
        ),
        (
            "try:\n"
            "    from tools.researchdata import research\n"
            "except ImportError:\n"
            "    research = None\n"
            'res = research(route="sales-notes", query="META")\n'
        ),
    ]
    for sample in samples:
        after, manual = mod.rewrite_research_calls_with_report(sample)
        assert after == sample
        assert len(manual) >= 1
        assert any("条件导入" in item["reason"] for item in manual)


def test_r4_rebound_research_or_connector_preserves_block_verbatim_and_marks_manual() -> None:
    """Item 2.2: Rebinding `research` or target connector name in a function or before a call -> verbatim & 需人工."""
    samples = [
        # Rebound after def, before run() executes
        (
            "from tools.researchdata import research\n"
            "def run():\n"
            '    return research(route="sales-notes", query="META")\n'
            "research = custom_fn\n"
            "run()\n"
        ),
        # Rebound inside function
        (
            "from tools.researchdata import research\n"
            "def run():\n"
            "    research = custom_fn\n"
            '    return research(route="sales-notes", query="META")\n'
        ),
        # Target connector name rebound as function parameter
        (
            "from tools.researchdata import research\n"
            "def run(dalton_sales_notes):\n"
            '    return research(route="sales-notes", query="META")\n'
        ),
        # Target connector name rebound by assignment before call
        (
            "from tools.researchdata import research\n"
            "dalton_tmtb = object()\n"
            'res = research(route="tmtb", query="NVDA")\n'
        ),
    ]
    for sample in samples:
        after, manual = mod.rewrite_research_calls_with_report(sample)
        assert after == sample
        assert len(manual) >= 1


def test_r4_occupied_target_connector_name_preserves_block_verbatim_and_marks_manual() -> None:
    """Item 2.3: Target connector name already occupied (e.g. aliased to another module) -> verbatim & 需人工."""
    samples = [
        (
            "from tools.researchdata import research\n"
            "import tools.dalton_company_wiki as dalton_research_all\n"
            'res = research(route="all", query="NVDA")\n'
        ),
        (
            "from tools.researchdata import research\n"
            "from custom_pkg import dalton_sales_notes\n"
            'res = research(route="sales-notes", query="META")\n'
        ),
    ]
    for sample in samples:
        after, manual = mod.rewrite_research_calls_with_report(sample)
        assert after == sample
        assert len(manual) >= 1
        assert any("已被占用" in item["reason"] for item in manual)


def test_r4_legacy_response_field_reads_preserve_block_verbatim_and_marks_manual() -> None:
    """Item 2.4: Reading legacy bridge response fields (`["data"]`, `.get("data")`, `data.results`, `data.document`)."""
    samples = [
        (
            "from tools.researchdata import research\n"
            'r = research(route="all", query="NVDA")\n'
            'print(r["data"]["results"])\n'
        ),
        (
            "from tools.researchdata import research\n"
            'r = research(route="company-wiki", operation="read", document="wiki:12")\n'
            'doc = r.get("data", {}).get("document")\n'
        ),
        (
            "from tools.researchdata import research\n"
            'data = research(route="sales-notes", query="META")\n'
            "rows = data.results\n"
        ),
        (
            "from tools.researchdata import research\n"
            'data = research(route="tmtb", operation="read", document="tmtb:7")\n'
            "body = data.document\n"
        ),
    ]
    for sample in samples:
        after, manual = mod.rewrite_research_calls_with_report(sample)
        assert after == sample
        assert len(manual) >= 1
        assert any("旧响应字段" in item["reason"] for item in manual)


def test_r4_json_server_mismatch_or_extra_fields_preserved_verbatim_and_marks_manual() -> None:
    """Item 2.5: JSON call with `server != researchdata` or extra envelope fields (e.g. `save_as`)."""
    mismatch_text = (
        'Call: {"server": "notices", "tool": "researchdata", '
        '"arguments": {"route": "sales-notes", "query": "META"}}'
    )
    after_m, manual_m = mod.rewrite_research_calls_with_report(mismatch_text)
    assert after_m == mismatch_text
    assert len(manual_m) == 1
    assert "server" in manual_m[0]["reason"]

    extra_field_text = (
        'Call: {"tool": "researchdata", "save_as": "notes.json", '
        '"arguments": {"route": "sales-notes", "query": "META"}}'
    )
    after_e, manual_e = mod.rewrite_research_calls_with_report(extra_field_text)
    assert after_e == extra_field_text
    assert len(manual_e) == 1
    assert "save_as" in manual_e[0]["reason"]

    # Same guarantees inside additional_context JSONB dicts
    ctx_mismatch = {
        "server": "notices",
        "tool": "researchdata",
        "arguments": {"route": "sales-notes", "query": "META"},
    }
    after_cm, manual_cm = mod.rewrite_additional_context_with_report(ctx_mismatch)
    assert after_cm == ctx_mismatch
    assert len(manual_cm) == 1

    ctx_extra = {
        "tool": "researchdata",
        "save_as": "out.json",
        "arguments": {"route": "tmtb", "query": "NVDA"},
    }
    after_ce, manual_ce = mod.rewrite_additional_context_with_report(ctx_extra)
    assert after_ce == ctx_extra
    assert len(manual_ce) == 1


def test_r4_python_constructed_jsonrpc_dict_preserves_block_verbatim_and_marks_manual() -> None:
    """Item 2.6: JSON-RPC request dicts constructed in Python code -> verbatim & 需人工."""
    samples = [
        (
            "payload = {\n"
            '    "jsonrpc": "2.0",\n'
            '    "id": 1,\n'
            '    "method": "tools/call",\n'
            '    "params": {\n'
            '        "name": "research",\n'
            '        "arguments": {"route": "sales-notes", "query": "META"},\n'
            "    },\n"
            "}\n"
        ),
        (
            "from tools.researchdata import research\n"
            "req = dict(\n"
            '    jsonrpc="2.0",\n'
            "    id=2,\n"
            '    method="tools/call",\n'
            '    params={"name": "researchdata.research", "arguments": {"route": "tmtb", "query": "NVDA"}},\n'
            ")\n"
            'res = research(route="tmtb", query="NVDA")\n'
        ),
    ]
    for sample in samples:
        after, manual = mod.rewrite_research_calls_with_report(sample)
        assert after == sample
        assert len(manual) >= 1
        assert any("JSON-RPC" in item["reason"] for item in manual)


def test_r4_image_variable_params_or_intent_never_both_rewrites_and_marks_manual() -> None:
    """Item 2.7: Image params via variable or image-search intent -> whole block preserved verbatim & 需人工."""
    samples = [
        # Document ID passed via variable (Codex High 4 repro)
        (
            "from tools.researchdata import research\n"
            'doc = "image:42"\n'
            'res = research(route="tmtb", operation="read", document=doc)\n'
        ),
        # Non-literal document variable even without literal "image:" in block
        (
            "from tools.researchdata import research\n"
            "def fetch_doc(doc_id_var):\n"
            '    return research(route="tmtb", operation="read", document=doc_id_var)\n'
        ),
        # params passed via variable (may hold media="images")
        (
            "from tools.researchdata import research\n"
            'p = {"media": "images"}\n'
            'res = research(route="tmtb", query="rack", params=p)\n'
        ),
        # Image search comment alongside an otherwise clean call (no rewrite+manual contradiction)
        (
            "from tools.researchdata import research\n"
            "# 搜图：拉取最新的机柜架构图\n"
            'res = research(route="tmtb", query="NVDA rack")\n'
        ),
        # Prose with image-search intent alongside a JSON call (must NOT rewrite JSON while flagging)
        (
            '先搜图再调用：{"tool": "researchdata.research", "route": "tmtb", "query": "NVDA rack"}'
        ),
    ]
    for sample in samples:
        after, manual = mod.rewrite_research_calls_with_report(sample)
        assert after == sample, f"Must preserve verbatim without rewriting: {sample!r} -> {after!r}"
        assert len(manual) >= 1
        assert any("图片" in item["reason"] for item in manual)
