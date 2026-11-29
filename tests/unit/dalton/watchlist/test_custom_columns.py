"""Unit tests for Personal Watchlist Batch 3 (Round 1 + Round 2 hardening):
- CustomColumnEngine closed JSON AST validation, early O(16)/depth-5 pre-scan, limits, DAG,
  pure math, div-by-zero, huge-int range checks, preloaded zero-I/O timezones
- Strict deadline enforcement (pre/post-op + final check before cache publish) & worker thread execution
- Bounded in-process TTL/LRU cache (no write-only Redis path), per-user isolation (no cross-user sharing),
  unrounded DAG propagation, live-price/valuation cache bypass
- Explicit transaction boundary around advisory lock + read + validate + write (with `create_autospec`)
- Metrics service: 420d built-in stability when enabling >252d custom window, >500/empty pre-fetch guards,
  private benchmark filtering, removal of `custom_columns_override`
- Chat tools (`watchlist_query_metrics`, `watchlist_create_custom_column`, `watchlist_apply_table_state`):
  fail-closed server-side thread verification, unified Chinese LangChain validation errors,
  canonical `range_52w` table IDs, and rich-share (`allow_files=True`) replay redaction
- 300-symbol performance & resilience across hot cache, cold cache, and simulated upstream 429 (§11 #2)
"""

from __future__ import annotations

import asyncio
import gc
import inspect
import json
import math
import threading
import time
import uuid
import zoneinfo
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import httpx
import psycopg
import pytest
import yaml

from src.dalton.app.watchlist import router as watchlist_router
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database import coverage as coverage_db
from src.dalton.tools import build_dalton_tools
from src.dalton.tools import watchlist_tools as wl_tools_mod
from src.dalton.watchlist import consensus as consensus_mod
from src.dalton.watchlist import custom_columns as cc_mod
from src.dalton.watchlist import metrics as metrics_mod
from src.dalton.watchlist import privacy as privacy_mod
from src.dalton.watchlist import table_state as ts_mod
from src.data_client.financial_data_provider import FinancialDataProvider
from src.data_client.market_data_provider import MarketDataProvider
from src.server.services.share_redaction import ShareRedaction
from tests.conftest import create_test_app


# ---------------------------------------------------------------------------
# Helpers: synthetic split-adjusted bars & create_autospec transactional store
# ---------------------------------------------------------------------------
def _make_daily_bars(
    num_days: int = 260,
    *,
    start_price: float = 100.0,
    drift: float = 0.001,
    osc: float = 0.015,
    phase: float = 0.0,
    base_volume: float = 1_000_000.0,
    end_date: date = date(2026, 11, 27),
) -> list[dict[str, Any]]:
    bars: list[dict[str, Any]] = []
    dates: list[date] = []
    d = end_date
    while len(dates) < num_days:
        if d.weekday() < 5:
            dates.append(d)
        d -= timedelta(days=1)
    dates.reverse()

    price = start_price
    for idx, dt in enumerate(dates):
        ret = drift + osc * math.sin((idx + phase) * 0.27)
        price = max(1.0, price * (1.0 + ret))
        vol = base_volume * (2.0 if idx >= num_days - 5 else 1.0)
        bars.append(
            {
                "date": dt.isoformat(),
                "close": round(price, 4),
                "high": round(price * 1.015, 4),
                "low": round(price * 0.985, 4),
                "volume": vol,
            }
        )
    return bars


class _TransactionalAutospecDbStore:
    """In-memory PostgreSQL store built strictly on `create_autospec(psycopg.AsyncConnection/AsyncCursor)`.

    Enforces real transaction-scoped locking semantics:
    - `pg_advisory_xact_lock` and `FOR UPDATE` MUST run inside an active `conn.transaction()`
      (raises `AssertionError` if called under autocommit!).
    - Acquires real `asyncio.Lock` instances held until transaction exit (never a no-op).
    - Rolls back staged table mutations on exception inside a transaction.
    """

    def __init__(self, *, max_connections: int | None = None) -> None:
        self.rows: dict[str, dict[str, Any]] = {}  # column_id -> row
        self.threads: dict[str, dict[str, Any]] = {}  # thread_id -> row
        self.workspaces: dict[str, dict[str, Any]] = {}  # ws_id -> {workspace_id, ws_owner, ws_config}
        self.coverage_rows: dict[str, list[dict[str, Any]]] = {}  # user_id -> rows
        self.coverage_groups: dict[str, list[dict[str, Any]]] = {}  # user_id -> groups
        self.tier_policies: dict[str, list[dict[str, Any]]] = {}  # user_id -> policy rows
        self.user_roster_state: dict[str, dict[str, int]] = {}  # user_id -> {roster_revision, ...}
        self.confirm_snapshots: dict[str, dict[str, Any]] = {}  # snapshot_id -> row
        self.shared_workspaces: set[str] = set()
        self.workspace_sharing: dict[str, dict[str, Any]] = {}  # ws_id -> {cos_access, web_access}
        self.user_sharing: dict[str, dict[str, Any]] = {}  # user_id -> {cos_rw_enabled}
        self.responses: dict[str, dict[str, Any]] = {}  # response_id -> {thread_id, turn_index, metadata}
        self._locks: dict[str, asyncio.Lock] = {}
        self._pool_sem: asyncio.Semaphore | None = (
            asyncio.Semaphore(max_connections) if max_connections is not None else None
        )
        self.tx_count = 0
        self.advisory_lock_calls = 0
        self.thread_for_update_calls = 0
        self.connection_checkouts = 0
        self.coverage_select_calls = 0
        self.tier_policy_select_calls = 0
        self.query_conn_log: list[tuple[str, int]] = []
        self.on_thread_lock_acquired: Any = None

    def register_thread(
        self,
        thread_id: str,
        *,
        owner_id: str,
        workspace_id: str | None = None,
        ws_owner: str | None = None,
        ws_config: dict[str, Any] | None = None,
        is_shared: bool = False,
        workspace_shared_at: Any = None,
        is_shared_workspace: bool = False,
        external_id: str | None = None,
        thread_metadata: dict[str, Any] | None = None,
    ) -> str:
        tid = str(uuid.UUID(thread_id))
        ws_id = workspace_id or str(uuid.uuid4())
        eff_ws_owner = ws_owner if ws_owner is not None else owner_id
        self.workspaces[ws_id] = {
            "workspace_id": ws_id,
            "ws_owner": eff_ws_owner,
            "ws_config": dict(ws_config or {}),
        }
        self.threads[tid] = {
            "conversation_thread_id": tid,
            "workspace_id": ws_id,
            "thread_owner": owner_id,
            "ws_owner": eff_ws_owner,
            "ws_config": dict(ws_config or {}),
            "is_shared": is_shared,
            "workspace_shared_at": workspace_shared_at,
            "thread_external_id": external_id,
            "thread_metadata": dict(thread_metadata or {}),
        }
        if is_shared_workspace:
            self.shared_workspaces.add(ws_id)
        return tid

    def _get_lock(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    @asynccontextmanager
    async def connection(self, conn: Any = None):
        if conn is not None:
            yield conn
            return

        store = self
        if store._pool_sem is not None:
            await asyncio.wait_for(store._pool_sem.acquire(), timeout=1.0)
        store.connection_checkouts += 1
        state: dict[str, Any] = {
            "in_tx": False,
            "held_locks": [],
            "snapshot_rows": None,
        }

        @asynccontextmanager
        async def _tx_cm():
            nested = state["in_tx"]
            if not nested:
                store.tx_count += 1
                state["in_tx"] = True
                state["held_locks"] = []
                state["snapshot_rows"] = {k: dict(v) for k, v in store.rows.items()}
            try:
                yield None
            except BaseException:
                if not nested and state["snapshot_rows"] is not None:
                    store.rows = state["snapshot_rows"]
                raise
            finally:
                if not nested:
                    state["in_tx"] = False
                    state["snapshot_rows"] = None
                    while state["held_locks"]:
                        lk = state["held_locks"].pop()
                        lk.release()

        def _make_cursor(**_kwargs: Any):
            cur = create_autospec(psycopg.AsyncCursor, instance=True)
            result_box: list[list[dict[str, Any]]] = [[]]

            async def _aenter(_self: Any = None):
                return cur

            async def _aexit(_self: Any = None, *_args: Any) -> bool:
                return False

            async def _execute(sql: str, params: tuple[Any, ...] = ()) -> None:
                q = " ".join(sql.split())
                if "pg_advisory_xact_lock" in q:
                    assert state["in_tx"], "pg_advisory_xact_lock MUST run inside explicit transaction()"
                    uid = str(params[0])
                    lk = store._get_lock(f"custom_cols:{uid}")
                    if lk not in state["held_locks"]:
                        await lk.acquire()
                        state["held_locks"].append(lk)
                    store.advisory_lock_calls += 1
                    result_box[0] = []
                    return

                if "FROM workspaces WHERE workspace_id =" in q:
                    ws_id = str(params[0])
                    w_row = store.workspaces.get(ws_id)
                    result_box[0] = [dict(w_row)] if w_row is not None else []
                    return

                if "FROM workspaces WHERE user_id =" in q:
                    uid = str(params[0])
                    store.query_conn_log.append(("workspaces_user", id(mock_conn)))
                    result_box[0] = [
                        {
                            "workspace_id": w["workspace_id"],
                            "name": w.get("name", ""),
                            "status": w.get("status", "active"),
                        }
                        for w in store.workspaces.values()
                        if str(w.get("ws_owner") or "") == uid
                    ]
                    return

                if "FROM conversation_threads WHERE conversation_thread_id =" in q and "SELECT metadata" in q:
                    tid = str(uuid.UUID(str(params[0])))
                    row = store.threads.get(tid)
                    result_box[0] = (
                        [{"metadata": dict(row.get("thread_metadata") or {})}]
                        if row is not None
                        else []
                    )
                    return

                if "FROM conversation_threads t" in q and ("FOR UPDATE OF t" in q or "FOR SHARE OF t" in q):
                    assert state["in_tx"], "Row lock on conversation_threads MUST run inside explicit transaction()"
                    tid = str(uuid.UUID(str(params[0])))
                    lk = store._get_lock(f"thread:{tid}")
                    if lk not in state["held_locks"]:
                        await lk.acquire()
                        state["held_locks"].append(lk)
                    if "FOR UPDATE OF t" in q:
                        store.thread_for_update_calls += 1
                        store.query_conn_log.append(("thread_for_update", id(mock_conn)))
                        if store.on_thread_lock_acquired is not None:
                            await store.on_thread_lock_acquired(tid)
                    row = store.threads.get(tid)
                    result_box[0] = [dict(row)] if row is not None else []
                    return

                if "MIN(turn_index) AS min_touched_turn" in q and "FROM conversation_responses" in q:
                    tid = str(uuid.UUID(str(params[0])))
                    max_turn = int(params[1])
                    matched = [
                        int(r["turn_index"])
                        for r in store.responses.values()
                        if str(r.get("thread_id") or "") == tid
                        and r.get("turn_index") is not None
                        and int(r["turn_index"]) <= max_turn
                        and bool((r.get("metadata") or {}).get("personal_watchlist_touched"))
                    ]
                    result_box[0] = [{"min_touched_turn": min(matched) if matched else None}]
                    return

                if "FROM shared_workspaces" in q:
                    ws_id = str(params[0])
                    result_box[0] = [{"?column?": 1}] if ws_id in store.shared_workspaces else []
                    return

                if "FROM dalton_workspace_sharing" in q:
                    ws_id = str(params[0])
                    ws_row = store.workspace_sharing.get(ws_id)
                    result_box[0] = [dict(ws_row)] if ws_row is not None else []
                    return

                if "FROM dalton_user_sharing" in q:
                    uid = str(params[0])
                    u_row = store.user_sharing.get(uid)
                    result_box[0] = [dict(u_row)] if u_row is not None else []
                    return

                if q.startswith("SELECT metadata FROM conversation_responses"):
                    rid = str(params[0])
                    r_row = store.responses.get(rid)
                    result_box[0] = [{"metadata": dict(r_row.get("metadata") or {})}] if r_row is not None else []
                    return

                if q.startswith("SELECT turn_index FROM conversation_responses"):
                    rid = str(params[0])
                    r_row = store.responses.get(rid)
                    result_box[0] = (
                        [{"turn_index": r_row.get("turn_index")}]
                        if r_row is not None
                        else []
                    )
                    return

                if "FROM conversation_queries" in q and "MAX(turn_index)" in q:
                    result_box[0] = [{"max_turn": 0}]
                    return

                if q.startswith("UPDATE conversation_threads SET metadata = COALESCE(metadata, '{}'::jsonb) ||"):
                    raw_patch, tid_param = params[0], str(uuid.UUID(str(params[1])))
                    patch_val = getattr(raw_patch, "obj", raw_patch)
                    t_row = store.threads.get(tid_param)
                    if t_row is not None and isinstance(patch_val, dict):
                        meta = dict(t_row.get("thread_metadata") or {})
                        meta.update(patch_val)
                        t_row["thread_metadata"] = meta
                    result_box[0] = []
                    return

                if q.startswith("UPDATE conversation_threads SET metadata = jsonb_set"):
                    raw_turns, tid_param = params[0], str(uuid.UUID(str(params[1])))
                    turns_val = getattr(raw_turns, "obj", raw_turns)
                    t_row = store.threads.get(tid_param)
                    if t_row is not None:
                        meta = dict(t_row.get("thread_metadata") or {})
                        meta["personal_watchlist_turns"] = list(turns_val)
                        t_row["thread_metadata"] = meta
                    result_box[0] = []
                    return

                if q.startswith("UPDATE conversation_responses SET metadata ="):
                    raw_patch, rid_param = params[0], str(params[1])
                    patch_val = getattr(raw_patch, "obj", raw_patch)
                    r_row = store.responses.get(rid_param)
                    if r_row is not None and isinstance(patch_val, dict):
                        meta = dict(r_row.get("metadata") or {})
                        meta.update(patch_val)
                        r_row["metadata"] = meta
                    result_box[0] = []
                    return

                if q.startswith("SELECT") and "FROM dalton_coverage_groups" in q:
                    uid = str(params[0])
                    store.query_conn_log.append(("coverage_groups", id(mock_conn)))
                    result_box[0] = [dict(r) for r in store.coverage_groups.get(uid, [])]
                    return

                if q.startswith("SELECT") and "FROM dalton_earnings_calendar_mirror" in q:
                    result_box[0] = []
                    return

                if q.startswith("SELECT") and "FROM dalton_watchlist_tier_policies" in q:
                    uid = str(params[0])
                    store.tier_policy_select_calls += 1
                    store.query_conn_log.append(("tier_policies", id(mock_conn)))
                    result_box[0] = [dict(r) for r in store.tier_policies.get(uid, [])]
                    return

                if q.startswith("SELECT") and "FROM dalton_watchlist_user_state" in q:
                    uid = str(params[0])
                    store.query_conn_log.append(("user_roster_state", id(mock_conn)))
                    st = store.user_roster_state.get(uid)
                    result_box[0] = [dict(st)] if st is not None else []
                    return

                if q.startswith("INSERT INTO dalton_watchlist_confirm_snapshots"):
                    sid, uid, payload_json = str(params[0]), str(params[1]), params[2]
                    store.query_conn_log.append(("insert_confirm_snapshot", id(mock_conn)))
                    store.confirm_snapshots[sid] = {
                        "snapshot_id": sid,
                        "user_id": uid,
                        "payload": (
                            json.loads(payload_json)
                            if isinstance(payload_json, str)
                            else payload_json
                        ),
                    }
                    result_box[0] = [{"snapshot_id": sid}]
                    return

                if q.startswith("SELECT") and "FROM automations" in q:
                    store.query_conn_log.append(("automations", id(mock_conn)))
                    result_box[0] = []
                    return

                if q.startswith("SELECT") and "FROM dalton_coverage" in q:
                    uid = str(params[0])
                    store.coverage_select_calls += 1
                    store.query_conn_log.append(("coverage_rows", id(mock_conn)))
                    result_box[0] = [dict(r) for r in store.coverage_rows.get(uid, [])]
                    return

                if q.startswith("SELECT") and "FROM dalton_watchlist_custom_columns" in q:
                    uid = str(params[0])
                    if "AND column_id =" in q:
                        cid = str(params[1])
                        row = store.rows.get(cid)
                        result_box[0] = [dict(row)] if row and row["user_id"] == uid else []
                    elif "AND slug =" in q:
                        slug = str(params[1])
                        result_box[0] = [
                            dict(r)
                            for r in store.rows.values()
                            if r["user_id"] == uid and r["slug"] == slug
                        ]
                    else:
                        rows = [dict(r) for r in store.rows.values() if r["user_id"] == uid]
                        rows.sort(key=lambda r: (str(r["created_at"]), str(r["slug"])))
                        result_box[0] = rows
                    return

                if q.startswith("INSERT INTO dalton_watchlist_custom_columns"):
                    (
                        col_id,
                        uid,
                        slug,
                        label,
                        desc,
                        fmt,
                        dec,
                        spec_json,
                        spec_hash,
                        is_pure,
                        created_at,
                        updated_at,
                    ) = params
                    row = {
                        "column_id": str(col_id),
                        "user_id": str(uid),
                        "slug": str(slug),
                        "label": str(label),
                        "description": desc,
                        "format_type": str(fmt),
                        "decimals": int(dec),
                        "formula_spec": json.loads(spec_json) if isinstance(spec_json, str) else spec_json,
                        "spec_hash": str(spec_hash),
                        "is_pure_market_spec": bool(is_pure),
                        "created_at": created_at,
                        "updated_at": updated_at,
                    }
                    store.rows[str(col_id)] = row
                    result_box[0] = [dict(row)]
                    return

                if q.startswith("UPDATE dalton_watchlist_custom_columns"):
                    (
                        label,
                        desc,
                        fmt,
                        dec,
                        spec_json,
                        spec_hash,
                        is_pure,
                        updated_at,
                        uid,
                        cid,
                    ) = params
                    row = store.rows.get(str(cid))
                    if row is None or row["user_id"] != str(uid):
                        result_box[0] = []
                        return
                    row.update(
                        {
                            "label": str(label),
                            "description": desc,
                            "format_type": str(fmt),
                            "decimals": int(dec),
                            "formula_spec": json.loads(spec_json) if isinstance(spec_json, str) else spec_json,
                            "spec_hash": str(spec_hash),
                            "is_pure_market_spec": bool(is_pure),
                            "updated_at": updated_at,
                        }
                    )
                    result_box[0] = [dict(row)]
                    return

                if q.startswith("DELETE FROM dalton_watchlist_custom_columns"):
                    uid, cid = str(params[0]), str(params[1])
                    row = store.rows.get(cid)
                    if row is not None and row["user_id"] == uid:
                        del store.rows[cid]
                    result_box[0] = []
                    return

                raise AssertionError(f"Unexpected SQL in autospec store: {q}")

            async def _fetchall() -> list[dict[str, Any]]:
                return list(result_box[0])

            async def _fetchone() -> dict[str, Any] | None:
                return result_box[0][0] if result_box[0] else None

            cur.__aenter__.side_effect = _aenter
            cur.__aexit__.side_effect = _aexit
            cur.execute.side_effect = _execute
            cur.fetchall.side_effect = _fetchall
            cur.fetchone.side_effect = _fetchone
            return cur

        mock_conn = create_autospec(psycopg.AsyncConnection, instance=True)
        mock_conn.cursor.side_effect = _make_cursor
        mock_conn.transaction.side_effect = _tx_cm
        try:
            yield mock_conn
        finally:
            if store._pool_sem is not None:
                store._pool_sem.release()


# ---------------------------------------------------------------------------
# 1. Strict AST validation, huge-int range check, early O(16)/depth-5 pre-scan
# ---------------------------------------------------------------------------
def test_ast_rejects_unknown_fields_invalid_types_and_huge_integers() -> None:
    for bad_spec in (
        {"kind": "const", "value": 1.0, "unknown": "x"},
        {"kind": "col_ref", "ref": "chg_1m", "evil": "__import__('os')"},
        {"kind": "series_op", "op": "drawdown_from_high", "window_days": 252, "extra_arg": True},
        {
            "kind": "binary_op",
            "op": "add",
            "left": {"kind": "const", "value": 1},
            "right": {"kind": "const", "value": 2},
            "inject": 1,
        },
        "chg_1m + 1",
        {"kind": "eval", "expr": "1+1"},
        {"kind": "const", "value": True},
        {"kind": "const", "value": "12.5"},
        {"kind": "const", "value": float("inf")},
        {"kind": "const", "value": float("nan")},
        {"kind": "const", "value": 1e13},
        # Row 11: 401-digit integer must raise CustomColumnValidationError (Chinese), NOT OverflowError
        {"kind": "const", "value": 10**400},
        {"kind": "const", "value": -(10**400)},
        {"kind": "series_op", "op": "rolling_corr", "window_days": "252", "benchmark": "TLT"},
        {"kind": "series_op", "op": "rolling_corr", "window_days": True, "benchmark": "TLT"},
    ):
        with pytest.raises(cc_mod.CustomColumnValidationError) as exc_info:
            cc_mod.CustomColumnEngine.validate_spec(bad_spec)
        # Every validation error message must be readable Chinese
        assert any("\u4e00" <= ch <= "\u9fff" for ch in exc_info.value.message), (
            f"Expected Chinese message for {bad_spec!r}, got: {exc_info.value.message!r}"
        )


def test_raw_prescan_stops_at_16th_node_or_5th_depth_before_pydantic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Row 8: Iterative raw dict scan stops immediately at 16th node or 5th depth BEFORE Pydantic."""
    leaf = {"kind": "const", "value": 1.0}

    # Build a wide binary tree with 31 nodes (depth 5) and a 120-deep skewed tree
    d2 = {"kind": "binary_op", "op": "add", "left": leaf, "right": leaf}  # 3 nodes, depth 2
    d3 = {"kind": "binary_op", "op": "add", "left": d2, "right": d2}  # 7 nodes, depth 3
    d4_full = {"kind": "binary_op", "op": "add", "left": d3, "right": d3}  # 15 nodes, depth 4
    d5_wide = {"kind": "binary_op", "op": "add", "left": d4_full, "right": d4_full}  # 31 nodes, depth 5

    # Build a wide dict with 16+ nodes at depth <= 4 (by adding a 16th node on a skewed depth-4 tree)
    # Note: maximum binary tree of depth 4 has 15 nodes; any 16-node binary tree has depth >= 5.
    # Test both depth=5 (9 nodes) -> stops at depth 5, and wide tree with max_depth=6 -> stops at 16th node.
    depth5_small = {
        "kind": "binary_op",
        "op": "add",
        "left": {
            "kind": "binary_op",
            "op": "add",
            "left": {
                "kind": "binary_op",
                "op": "add",
                "left": {"kind": "binary_op", "op": "add", "left": leaf, "right": leaf},
                "right": leaf,
            },
            "right": leaf,
        },
        "right": leaf,
    }

    # Spy on Pydantic TypeAdapter.validate_python to ensure it is NEVER called on oversized trees
    validate_spy = create_autospec(cc_mod._EXPR_NODE_ADAPTER.validate_python)
    monkeypatch.setattr(cc_mod._EXPR_NODE_ADAPTER, "validate_python", validate_spy)

    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_d5:
        cc_mod.CustomColumnEngine.validate_spec(depth5_small)
    assert exc_d5.value.code == "ast_too_deep"
    assert validate_spy.call_count == 0

    # Deep 120-level tree stops at depth 5 before Pydantic
    deep = leaf
    for _ in range(120):
        deep = {"kind": "binary_op", "op": "add", "left": deep, "right": leaf}
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_deep:
        cc_mod.CustomColumnEngine.validate_spec(deep)
    assert exc_deep.value.code == "ast_too_deep"
    assert validate_spy.call_count == 0

    # Wide tree hits node_count > 15 when max_depth allows deeper scan
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_wide:
        cc_mod._precheck_raw_ast_structure(d5_wide, max_nodes=15, max_depth=10)
    assert exc_wide.value.code == "ast_too_many_nodes"
    assert validate_spy.call_count == 0


@pytest.mark.asyncio
async def test_structure_precheck_runs_before_db_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Row 8: `create_custom_column` & `update_custom_column` reject invalid AST BEFORE `get_db_connection`."""
    db_spy = create_autospec(cc_mod.get_db_connection)
    monkeypatch.setattr(cc_mod, "get_db_connection", db_spy)

    leaf = {"kind": "const", "value": 1.0}
    deep = leaf
    for _ in range(10):
        deep = {"kind": "binary_op", "op": "add", "left": deep, "right": leaf}

    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_c:
        await cc_mod.create_custom_column(
            "alice",
            slug="too_deep",
            label="太深",
            formula_spec=deep,
        )
    assert exc_c.value.code == "ast_too_deep"
    assert db_spy.call_count == 0

    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_u:
        await cc_mod.update_custom_column(
            "alice",
            str(uuid.uuid4()),
            formula_spec={"kind": "const", "value": 10**400},
        )
    assert exc_u.value.code == "invalid_spec"
    assert db_spy.call_count == 0


def test_ast_window_and_benchmark_limits() -> None:
    assert cc_mod.CustomColumnEngine.validate_spec(
        {"kind": "series_op", "op": "sma_deviation", "window_days": 2}
    ).max_window_days == 2
    assert cc_mod.CustomColumnEngine.validate_spec(
        {"kind": "series_op", "op": "sma_deviation", "window_days": 756}
    ).max_window_days == 756

    for bad_w in (0, 1, -10, 757, 1000):
        with pytest.raises(cc_mod.CustomColumnValidationError) as exc_w:
            cc_mod.CustomColumnEngine.validate_spec(
                {"kind": "series_op", "op": "sma_deviation", "window_days": bad_w}
            )
        assert exc_w.value.code == "invalid_window_days"

    def _corr(b: str) -> dict[str, Any]:
        return {"kind": "series_op", "op": "rolling_corr", "window_days": 60, "benchmark": b}

    three_bench = {
        "kind": "binary_op",
        "op": "add",
        "left": {"kind": "binary_op", "op": "add", "left": _corr("TLT"), "right": _corr("SPY")},
        "right": _corr("QQQ"),
    }
    assert cc_mod.CustomColumnEngine.validate_spec(three_bench).benchmarks == ("QQQ", "SPY", "TLT")

    four_bench = {
        "kind": "binary_op",
        "op": "add",
        "left": {"kind": "binary_op", "op": "add", "left": _corr("TLT"), "right": _corr("SPY")},
        "right": {"kind": "binary_op", "op": "add", "left": _corr("QQQ"), "right": _corr("GLD")},
    }
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_4b:
        cc_mod.CustomColumnEngine.validate_spec(four_bench)
    assert exc_4b.value.code == "too_many_benchmarks"

    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_no_b:
        cc_mod.CustomColumnEngine.validate_spec(
            {"kind": "series_op", "op": "rolling_corr", "window_days": 60}
        )
    assert exc_no_b.value.code == "invalid_benchmark"

    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_extra_b:
        cc_mod.CustomColumnEngine.validate_spec(
            {"kind": "series_op", "op": "drawdown_from_high", "window_days": 252, "benchmark": "SPY"}
        )
    assert exc_extra_b.value.code == "invalid_benchmark"


def test_dag_cycle_detection_strict_ownership_and_missing_user_id_rejected() -> None:
    """Row 9: Every column definition must have `user_id == current_user` (missing `user_id` rejected)."""
    col_a = {
        "user_id": "alice",
        "slug": "col_a",
        "formula_spec": {"kind": "col_ref", "ref": "chg_1m"},
    }
    col_b = {
        "user_id": "alice",
        "slug": "col_b",
        "formula_spec": {"kind": "col_ref", "ref": "custom:col_a"},
    }
    col_no_owner = {
        "slug": "orphan_col",
        "formula_spec": {"kind": "const", "value": 1.0},
    }

    # Direct self-reference & indirect cycle rejected
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_self:
        cc_mod.CustomColumnEngine.validate_spec(
            {"kind": "col_ref", "ref": "custom:col_a"},
            user_id="alice",
            existing_columns=[col_a],
            self_slug="col_a",
        )
    assert exc_self.value.code == "circular_reference"

    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_cycle:
        cc_mod.CustomColumnEngine.validate_spec(
            {"kind": "col_ref", "ref": "custom:col_b"},
            user_id="alice",
            existing_columns=[col_a, col_b],
            self_slug="col_a",
        )
    assert exc_cycle.value.code == "circular_reference"

    # Missing user_id rejected in validate_spec, evaluate_columns, and build_table_state_command
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_no_uid_val:
        cc_mod.CustomColumnEngine.validate_spec(
            {"kind": "col_ref", "ref": "custom:orphan_col"},
            user_id="alice",
            existing_columns=[col_no_owner],
            self_slug="new_col",
        )
    assert exc_no_uid_val.value.code == "cross_user_or_unknown_col_ref"

    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_no_uid_eval:
        cc_mod.CustomColumnEngine.evaluate_columns(
            user_id="alice",
            columns=[col_no_owner],
            symbols=["NVDA"],
            bars_by_symbol={"NVDA": _make_daily_bars(30)},
        )
    assert exc_no_uid_eval.value.code == "cross_user_or_unknown_col_ref"

    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_no_uid_ts:
        ts_mod.build_table_state_command(
            user_id="alice",
            owned_custom_columns=[col_no_owner],
            sort_by="custom:orphan_col",
        )
    assert exc_no_uid_ts.value.code == "cross_user_or_unknown_col_ref"

    # Cross-user column rejected
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_foreign:
        cc_mod.CustomColumnEngine.evaluate_columns(
            user_id="bob",
            columns=[col_a],
            symbols=["NVDA"],
            bars_by_symbol={"NVDA": _make_daily_bars(30)},
        )
    assert exc_foreign.value.code == "cross_user_or_unknown_col_ref"

    # Confirm `custom_columns_override` was removed from WatchlistMetricsService.get_metrics_for_user
    sig = inspect.signature(metrics_mod.WatchlistMetricsService.get_metrics_for_user)
    assert "custom_columns_override" not in sig.parameters


# ---------------------------------------------------------------------------
# 2. All 10 series_op ops, binary_op, div-by-zero, zero-I/O timezone preload
# ---------------------------------------------------------------------------
def test_all_series_ops_binary_ops_div_zero_and_zero_zoneinfo_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Row 10: Preloaded timezones mean zero `ZoneInfo(...)` constructor calls inside the interpreter."""
    cc_mod._clear_custom_column_cache_for_tests()
    sym_bars = _make_daily_bars(260, start_price=120.0, drift=0.0015, osc=0.02, phase=0.0)
    bench_bars = _make_daily_bars(260, start_price=95.0, drift=0.0004, osc=0.015, phase=0.3)

    # Forbid any runtime ZoneInfo instantiation while evaluating across US, HK, CN, JP, UK symbols
    def _forbid_zoneinfo(_key: str) -> Any:
        raise AssertionError("ZoneInfo file I/O must not run inside custom column interpreter")

    monkeypatch.setattr(zoneinfo, "ZoneInfo", _forbid_zoneinfo)

    columns = [
        {
            "user_id": "alice",
            "slug": f"op_{op}",
            "decimals": 4,
            "formula_spec": (
                {"kind": "series_op", "op": op, "window_days": 60, "benchmark": "TLT"}
                if op in cc_mod.BENCHMARK_SERIES_OPS
                else {"kind": "series_op", "op": op, "window_days": 60}
            ),
        }
        for op in sorted(cc_mod.ALLOWED_SERIES_OPS)
    ]
    columns.extend(
        [
            {
                "user_id": "alice",
                "slug": "div_exact_zero",
                "decimals": 2,
                "formula_spec": {
                    "kind": "binary_op",
                    "op": "div",
                    "left": {"kind": "col_ref", "ref": "chg_1m"},
                    "right": {"kind": "const", "value": 0.0},
                },
            },
            {
                "user_id": "alice",
                "slug": "div_tiny_zero",
                "decimals": 2,
                "formula_spec": {
                    "kind": "binary_op",
                    "op": "div",
                    "left": {"kind": "const", "value": 100.0},
                    "right": {"kind": "const", "value": 1e-13},
                },
            },
        ]
    )

    symbols = ["NVDA", "0700.HK", "600519.SS", "7203.T", "AZN.L"]
    out = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=columns,
        symbols=symbols,
        bars_by_symbol={s: sym_bars for s in symbols},
        metrics_by_symbol={s: {"price": sym_bars[-1]["close"], "chg_1m": 8.5} for s in symbols},
        benchmark_bars={"TLT": bench_bars},
    )

    nvda = out["NVDA"]
    for op in cc_mod.ALLOWED_SERIES_OPS:
        val = nvda[f"op_{op}"]
        assert val is not None and math.isfinite(val), f"Expected finite value for {op}, got {val}"
    assert -1.0 <= nvda["op_rolling_corr"] <= 1.0  # type: ignore[operator]
    assert nvda["op_drawdown_from_high"] <= 0.0  # type: ignore[operator]
    assert nvda["op_rebound_from_low"] >= 0.0  # type: ignore[operator]
    assert nvda["op_realized_volatility"] > 0.0  # type: ignore[operator]
    assert 0.0 <= nvda["op_relative_rsi"] <= 100.0  # type: ignore[operator]
    assert nvda["op_volume_ratio"] > 1.0  # type: ignore[operator]
    assert nvda["div_exact_zero"] is None
    assert nvda["div_tiny_zero"] is None


# ---------------------------------------------------------------------------
# 3. Timeout after last op discards result & cache; runs in worker thread
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_timeout_after_last_op_discards_cache_and_runs_in_worker_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Row 3: Last op finishing past deadline raises CustomColumnTimeoutError with ZERO cache writes;
    `evaluate_custom_columns_async` executes on a worker thread off the event loop."""
    cc_mod._clear_custom_column_cache_for_tests()
    col = {
        "user_id": "alice",
        "slug": "dd_60",
        "decimals": 2,
        "formula_spec": {"kind": "series_op", "op": "drawdown_from_high", "window_days": 60},
    }
    bars = _make_daily_bars(70)

    # Case A: Last operator enters BEFORE deadline (t=100.5 <= 102.0) and finishes AFTER deadline (t=102.5)
    clock_state = {"t": 100.0}
    orig_op = cc_mod._SERIES_OP_TABLE["drawdown_from_high"]

    def _slow_last_op(sym_s: Any, win: int, bench_s: Any) -> float | None:
        res = orig_op(sym_s, win, bench_s)
        clock_state["t"] = 102.5  # Exceeds deadline=102.0 right as the last op returns
        return res

    fake_monotonic = create_autospec(time.monotonic, side_effect=lambda: clock_state["t"])
    monkeypatch.setattr(cc_mod.time, "monotonic", fake_monotonic)
    monkeypatch.setitem(cc_mod._SERIES_OP_TABLE, "drawdown_from_high", _slow_last_op)

    with pytest.raises(cc_mod.CustomColumnTimeoutError) as exc_to:
        cc_mod.CustomColumnEngine.evaluate_columns(
            user_id="alice",
            columns=[col],
            symbols=["NVDA"],
            bars_by_symbol={"NVDA": bars},
            timeout_seconds=2.0,
            use_cache=True,
        )
    assert exc_to.value.code == "evaluation_timeout"
    assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 0  # Result discarded; nothing published to cache!

    # Case B: Restore clock & verify `evaluate_custom_columns_async` runs on a non-main worker thread
    monkeypatch.undo()
    cc_mod._clear_custom_column_cache_for_tests()
    main_tid = threading.get_ident()
    eval_threads: list[int] = []
    orig_eval = cc_mod.CustomColumnEngine.evaluate_columns

    def _spy_eval(*args: Any, **kwargs: Any) -> dict[str, dict[str, float | None]]:
        eval_threads.append(threading.get_ident())
        return orig_eval(*args, **kwargs)

    monkeypatch.setattr(cc_mod.CustomColumnEngine, "evaluate_columns", staticmethod(_spy_eval))
    out = await cc_mod.evaluate_custom_columns_async(
        user_id="alice",
        columns=[col],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": bars},
    )
    assert out["NVDA"]["dd_60"] is not None
    assert eval_threads and eval_threads[0] != main_tid


# ---------------------------------------------------------------------------
# 4. Cache: NO Redis write path, bounded capacity + TTL eviction, NO cross-user
#    sharing, live price/valuation bypass, UNROUNDED DAG propagation
# ---------------------------------------------------------------------------
def test_cache_no_redis_bounded_lru_per_user_live_bypass_and_unrounded_dag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows 4 & 5:
    - Write-only Redis path removed (`_get_redis_cache_client` gone).
    - Bounded in-process cache evicts expired & LRU entries beyond capacity.
    - No cross-user cache sharing (Alice & Bob have distinct keys even for pure series_op).
    - Live price & valuation formulas (`col_ref(price)`, `col_ref(pe_fy1)`, and dependents) never cache.
    - Dependent columns receive UNROUNDED upstream values; display decimals apply only on output,
      and changing upstream decimals invalidates downstream cache keys.
    """
    cc_mod._clear_custom_column_cache_for_tests()
    assert not hasattr(cc_mod, "_get_redis_cache_client")

    bars = _make_daily_bars(260)
    tlt = _make_daily_bars(260, phase=3.5)

    # 1. Per-user cache keys: Alice and Bob NEVER share cache
    pure_spec = cc_mod.CustomColumnEngine.validate_spec(
        {"kind": "series_op", "op": "rolling_corr", "window_days": 252, "benchmark": "TLT"}
    )
    alice_key = cc_mod.build_custom_column_cache_key(
        user_id="alice",
        spec_hash=pure_spec.spec_hash,
        symbol="NVDA",
        provider="yfinance",
        price_treatment="split_adjusted",
        input_version="2026-11-27",
    )
    bob_key = cc_mod.build_custom_column_cache_key(
        user_id="bob",
        spec_hash=pure_spec.spec_hash,
        symbol="NVDA",
        provider="yfinance",
        price_treatment="split_adjusted",
        input_version="2026-11-27",
    )
    assert alice_key != bob_key
    assert ":public:" not in alice_key
    assert ":alice:" in alice_key and ":bob:" in bob_key

    # 2. Live price & valuation formulas are NEVER cached (always reflect updated quote / valuation)
    price_col = {
        "user_id": "alice",
        "slug": "price_x2",
        "decimals": 2,
        "formula_spec": {
            "kind": "binary_op",
            "op": "mul",
            "left": {"kind": "col_ref", "ref": "price"},
            "right": {"kind": "const", "value": 2.0},
        },
    }
    pe_col = {
        "user_id": "alice",
        "slug": "pe_spread",
        "decimals": 2,
        "formula_spec": {
            "kind": "binary_op",
            "op": "sub",
            "left": {"kind": "col_ref", "ref": "pe_fy1"},
            "right": {"kind": "col_ref", "ref": "pe_fy2"},
        },
    }
    dep_on_price = {
        "user_id": "alice",
        "slug": "price_x2_plus1",
        "decimals": 2,
        "formula_spec": {
            "kind": "binary_op",
            "op": "add",
            "left": {"kind": "col_ref", "ref": "custom:price_x2"},
            "right": {"kind": "const", "value": 1.0},
        },
    }
    out1 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[price_col, pe_col, dep_on_price],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": bars},
        metrics_by_symbol={"NVDA": {"price": 100.0, "pe_fy1": 30.0, "pe_fy2": 22.0}},
        use_cache=True,
    )
    assert out1["NVDA"]["price_x2"] == 200.0
    assert out1["NVDA"]["pe_spread"] == 8.0
    assert out1["NVDA"]["price_x2_plus1"] == 201.0
    assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 0  # Live-price / valuation formulas NOT cached!

    # Quote & valuation change -> immediately reflected with ZERO staleness
    out2 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[price_col, pe_col, dep_on_price],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": bars},
        metrics_by_symbol={"NVDA": {"price": 125.5, "pe_fy1": 35.0, "pe_fy2": 25.0}},
        use_cache=True,
    )
    assert out2["NVDA"]["price_x2"] == 251.0
    assert out2["NVDA"]["pe_spread"] == 10.0
    assert out2["NVDA"]["price_x2_plus1"] == 252.0

    # 3. Dependent columns receive UNROUNDED values; changing upstream decimals updates output & cache key
    cc_mod._clear_custom_column_cache_for_tests()
    col_base_dec0 = {
        "user_id": "alice",
        "slug": "base_corr",
        "decimals": 0,  # Displays rounded integer (e.g. 1.0 or 0.0), but passes UNROUNDED float downstream
        "formula_spec": {
            "kind": "series_op",
            "op": "rolling_corr",
            "window_days": 60,
            "benchmark": "TLT",
        },
    }
    col_scaled = {
        "user_id": "alice",
        "slug": "corr_x100",
        "decimals": 2,
        "formula_spec": {
            "kind": "binary_op",
            "op": "mul",
            "left": {"kind": "col_ref", "ref": "custom:base_corr"},
            "right": {"kind": "const", "value": 100.0},
        },
    }
    # Compute exact unrounded reference
    raw_ref = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[{**col_base_dec0, "decimals": 6}],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": bars},
        benchmark_bars={"TLT": tlt},
        use_cache=False,
    )["NVDA"]["base_corr"]
    assert raw_ref is not None and abs(raw_ref - round(raw_ref, 0)) > 0.05

    res_dec0 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_base_dec0, col_scaled],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": bars},
        benchmark_bars={"TLT": tlt},
        use_cache=True,
    )["NVDA"]
    assert res_dec0["base_corr"] == round(raw_ref, 0)
    # Downstream MUST use unrounded value (NOT round(raw_ref, 0) * 100)!
    assert abs(res_dec0["corr_x100"] - round(raw_ref * 100.0, 2)) <= 0.02  # type: ignore[operator]
    keys_before = set(cc_mod._CUSTOM_COL_VALUE_CACHE.keys())

    # Change base_corr decimals 0 -> 2: base_corr output updates immediately AND downstream cache key changes
    col_base_dec2 = {**col_base_dec0, "decimals": 2}
    res_dec2 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_base_dec2, col_scaled],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": bars},
        benchmark_bars={"TLT": tlt},
        use_cache=True,
    )["NVDA"]
    assert res_dec2["base_corr"] == round(raw_ref, 2)
    assert abs(res_dec2["corr_x100"] - round(raw_ref * 100.0, 2)) <= 0.02  # type: ignore[operator]
    keys_after = set(cc_mod._CUSTOM_COL_VALUE_CACHE.keys())
    assert keys_after != keys_before  # Downstream key changed because dep decimals are in effective hash!

    # 4. Bounded capacity + TTL eviction on in-process cache
    cc_mod._clear_custom_column_cache_for_tests()
    monkeypatch.setattr(cc_mod, "CUSTOM_COL_CACHE_MAX_ENTRIES", 5)
    monkeypatch.setattr(cc_mod, "CUSTOM_COL_CACHE_TTL_SECONDS", 10.0)
    cc_mod._cache_put_many({f"k{i}": float(i) for i in range(8)}, now_m=100.0)
    assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 5
    # Expired entries purged on read and write
    assert cc_mod._cache_get("k7", now_m=115.0) is None
    cc_mod._cache_put_many({"fresh": 99.0}, now_m=115.0)
    assert list(cc_mod._CUSTOM_COL_VALUE_CACHE.keys()) == ["fresh"]


# ---------------------------------------------------------------------------
# 5. Metrics service: 420d built-in isolation on >252d window, >500/empty guards,
#    private benchmark filtering
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_long_window_preserves_warm_420d_builtins_and_fetch_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows 6 & 7:
    - Built-in indicators keep 420-day bars & exact Wilder RSI when enabling >252d custom column.
    - Warm 420-day cache is NOT invalidated; upstream only fetches the long window for the custom column.
    - >500 symbols and empty batches skip custom fetches BEFORE planning.
    - Private (`is_private=True`) benchmark symbols are NEVER sent to upstream.
    """
    metrics_mod._clear_metrics_cache_for_tests()
    bars_850 = _make_daily_bars(620, start_price=80.0, drift=0.001, osc=0.025, phase=0.2)
    bars_420 = bars_850[-290:]  # Standard 420 calendar days (~290 trading days)

    rows = [
        {"ticker": "NVDA", "name": "NVIDIA", "tier": "core", "is_private": False},
        {"ticker": "AAPL", "name": "Apple", "tier": "watch", "is_private": False},
        {"ticker": "SPCX", "name": "SpaceX", "tier": "core", "is_private": True},
    ]
    monkeypatch.setattr(
        coverage_db,
        "list_coverage_rows",
        create_autospec(coverage_db.list_coverage_rows, return_value=rows),
    )
    monkeypatch.setattr(
        coverage_db,
        "get_earnings_calendar_mirror",
        create_autospec(coverage_db.get_earnings_calendar_mirror, return_value=None),
    )
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_financial_provider",
        create_autospec(
            metrics_mod._resolve_financial_provider,
            return_value=FinancialDataProvider(financial=None),
        ),
    )

    daily_calls: list[tuple[str, str | None]] = []
    mkt_prov = create_autospec(MarketDataProvider, instance=True)

    async def _snaps(
        symbols: list[str], asset_type: str = "stocks", user_id: str | None = None
    ) -> list[dict[str, Any]]:
        _ = (asset_type, user_id)
        sym = symbols[0]
        p = bars_420[-1]["close"]
        return [{"symbol": sym, "price": p, "previous_close": p * 0.99, "currency": "USD"}]

    async def _daily(
        symbol: str,
        from_date: str | None = None,
        to_date: str | None = None,
        is_index: bool = False,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        _ = (to_date, is_index, user_id)
        daily_calls.append((symbol, from_date))
        # Distinguish 420-day vs >420-day lookback request
        if from_date and (date.today() - date.fromisoformat(from_date)).days > 450:
            return bars_850
        return bars_420

    mkt_prov.get_snapshots.side_effect = _snaps
    mkt_prov.get_daily.side_effect = _daily
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_provider_and_key",
        create_autospec(
            metrics_mod._resolve_provider_and_key,
            return_value=(mkt_prov, "yfinance", True),
        ),
    )

    # Phase 1: Warm 420-day cache with NO custom columns
    orig_list_custom_columns = metrics_mod.list_custom_columns
    monkeypatch.setattr(
        metrics_mod,
        "list_custom_columns",
        create_autospec(orig_list_custom_columns, return_value=[]),
    )
    svc = metrics_mod.WatchlistMetricsService()
    baseline = await svc.get_metrics_for_user("alice", wait_for_cold=True, include_valuation=False)
    base_nvda = baseline["items"]["NVDA"]
    assert base_nvda["rsi_14d"] is not None and base_nvda["rsi_30d"] is not None
    assert len(daily_calls) == 2  # NVDA + AAPL (420d); SPCX skipped!
    assert all(sym != "SPCX" for sym, _ in daily_calls)

    # Phase 2: Enable a >252d custom column (500d volatility) + a custom column using private SPCX as benchmark
    daily_calls.clear()
    mkt_prov.get_snapshots.reset_mock()
    long_cols = [
        {
            "column_id": str(uuid.uuid4()),
            "user_id": "alice",
            "slug": "vol_500d",
            "label": "500日波动率",
            "decimals": 2,
            "formula_spec": {
                "kind": "series_op",
                "op": "realized_volatility",
                "window_days": 500,
            },
        },
        {
            "column_id": str(uuid.uuid4()),
            "user_id": "alice",
            "slug": "corr_spcx",
            "label": "SPCX 相关性",
            "decimals": 2,
            "formula_spec": {
                "kind": "series_op",
                "op": "rolling_corr",
                "window_days": 60,
                "benchmark": "SPCX",
            },
        },
    ]
    monkeypatch.setattr(
        metrics_mod,
        "list_custom_columns",
        create_autospec(orig_list_custom_columns, return_value=long_cols),
    )
    with_long = await svc.get_metrics_for_user("alice", wait_for_cold=True, include_valuation=False)
    after_nvda = with_long["items"]["NVDA"]

    # Built-in indicators MUST remain bit-for-bit identical (420d cache & calculation untouched!)
    for k in ("rsi_14d", "rsi_30d", "chg_1m", "chg_3m", "position_52w", "high_52w", "low_52w"):
        assert after_nvda[k] == base_nvda[k], f"Built-in {k} drifted when enabling >252d custom column"
    # Long custom column computed accurately; private SPCX benchmark yields None and was NEVER sent upstream
    assert after_nvda["custom_columns"]["vol_500d"] is not None
    assert after_nvda["custom_columns"]["corr_spcx"] is None
    assert mkt_prov.get_snapshots.call_count == 0  # Snapshots remained warm
    assert len(daily_calls) == 2  # ONLY the 2 long-window fetches (NVDA & AAPL); 0 re-fetches of 420d, 0 SPCX!
    assert all(sym in ("NVDA", "AAPL") for sym, _ in daily_calls)
    assert all((date.today() - date.fromisoformat(fd)).days > 450 for _, fd in daily_calls if fd)

    # Phase 3: Empty listed batch (only private SPCX requested) -> 0 upstream calls
    daily_calls.clear()
    empty_res = await svc.get_metrics_for_user(
        "alice", symbols=["SPCX"], wait_for_cold=False, include_valuation=False
    )
    assert empty_res["items"]["SPCX"]["status"] == "unlisted"
    assert daily_calls == []
    assert mkt_prov.get_snapshots.call_count == 0

    # Phase 4: 501 listed symbols -> custom column plan refused BEFORE fetching long bars or benchmarks
    daily_calls.clear()
    cols_with_bench = [
        {
            "column_id": str(uuid.uuid4()),
            "user_id": "alice",
            "slug": "corr_tlt_500",
            "label": "TLT 500d",
            "decimals": 2,
            "formula_spec": {
                "kind": "series_op",
                "op": "rolling_corr",
                "window_days": 500,
                "benchmark": "TLT",
            },
        }
    ]
    monkeypatch.setattr(
        metrics_mod,
        "list_custom_columns",
        create_autospec(orig_list_custom_columns, return_value=cols_with_bench),
    )
    syms_501 = [f"T{i:03d}" for i in range(501)]
    res_501 = await svc.get_metrics_for_user(
        "alice", symbols=syms_501, wait_for_cold=False, include_valuation=False
    )
    assert res_501["custom_columns_error"] is not None
    assert "500" in res_501["custom_columns_error"]
    assert res_501["pending_benchmark_symbols"] == []
    # Ensure neither TLT benchmark nor any >420d long bar warmup was scheduled
    await asyncio.sleep(0.02)
    assert all(sym != "TLT" for sym, _ in daily_calls)
    assert all((date.today() - date.fromisoformat(fd)).days <= 450 for _, fd in daily_calls if fd)


# ---------------------------------------------------------------------------
# 6. Explicit transaction CRUD, concurrent serialization, REST routes
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_crud_explicit_tx_serialization_25_limit_and_rest_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Row 1: Create/update/delete wrap advisory lock + read + validate + write in explicit transaction."""
    store = _TransactionalAutospecDbStore()
    monkeypatch.setattr(cc_mod, "get_db_connection", store.connection)

    c1 = await cc_mod.create_custom_column(
        "alice",
        slug="dd_52w",
        label="距52周高点回撤",
        description="近252交易日距高点回撤",
        format_type="percent",
        decimals=1,
        formula_spec={"kind": "series_op", "op": "drawdown_from_high", "window_days": 252},
    )
    assert c1["user_id"] == "alice"
    assert store.tx_count == 1
    assert store.advisory_lock_calls == 1

    c2 = await cc_mod.create_custom_column(
        "alice",
        slug="dd_double",
        label="双倍回撤",
        formula_spec={
            "kind": "binary_op",
            "op": "mul",
            "left": {"kind": "col_ref", "ref": "custom:dd_52w"},
            "right": {"kind": "const", "value": 2},
        },
    )
    assert c2["slug"] == "dd_double"
    assert c2["is_pure_market_spec"] is False
    assert store.tx_count == 2

    # Cannot delete c1 while c2 depends on it (still ran inside explicit tx)
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_in_use:
        await cc_mod.delete_custom_column("alice", c1["column_id"])
    assert exc_in_use.value.code == "column_in_use"
    assert store.tx_count == 3

    # Rename c1 succeeds
    renamed = await cc_mod.update_custom_column("alice", c1["column_id"], label="52W 回撤幅度")
    assert renamed["label"] == "52W 回撤幅度"
    assert store.tx_count == 4

    # Updating c1 -> c2 detects cycle and rolls back cleanly
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_cyc:
        await cc_mod.update_custom_column(
            "alice",
            c1["column_id"],
            formula_spec={"kind": "col_ref", "ref": "custom:dd_double"},
        )
    assert exc_cyc.value.code == "circular_reference"

    # Bob isolation & system user forbidden
    assert await cc_mod.list_custom_columns("bob") == []
    with pytest.raises(cc_mod.CustomColumnNotFoundError):
        await cc_mod.update_custom_column("bob", c1["column_id"], label="劫持名称")
    with pytest.raises(cc_mod.CustomColumnNotFoundError):
        await cc_mod.delete_custom_column("bob", c1["column_id"])
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_sys:
        await cc_mod.create_custom_column(
            COMPANY_SYSTEM_USER_ID,
            slug="sys_col",
            label="系统列",
            formula_spec={"kind": "const", "value": 1},
        )
    assert exc_sys.value.code == "company_system_forbidden"

    # Seed Alice to 24 columns, then concurrently create 2 columns -> strictly 1 succeeds, 1 hits cap
    for i in range(22):
        await cc_mod.create_custom_column(
            "alice",
            slug=f"extra_{i}",
            label=f"列{i}",
            formula_spec={"kind": "const", "value": float(i)},
        )
    assert len(await cc_mod.list_custom_columns("alice")) == 24
    r_pair = await asyncio.gather(
        cc_mod.create_custom_column(
            "alice", slug="race_25a", label="竞态A", formula_spec={"kind": "const", "value": 1.0}
        ),
        cc_mod.create_custom_column(
            "alice", slug="race_25b", label="竞态B", formula_spec={"kind": "const", "value": 2.0}
        ),
        return_exceptions=True,
    )
    ok_res = [r for r in r_pair if isinstance(r, dict)]
    err_res = [r for r in r_pair if isinstance(r, cc_mod.CustomColumnValidationError)]
    assert len(ok_res) == 1
    assert len(err_res) == 1 and err_res[0].code == "max_columns_exceeded"
    assert len(await cc_mod.list_custom_columns("alice")) == 25

    # Concurrent A->B and B->A updates for Bob -> strictly 1 succeeds, 1 hits circular_reference
    bob_a = await cc_mod.create_custom_column(
        "bob", slug="col_a", label="A", formula_spec={"kind": "const", "value": 1.0}
    )
    bob_b = await cc_mod.create_custom_column(
        "bob", slug="col_b", label="B", formula_spec={"kind": "const", "value": 2.0}
    )
    u_pair = await asyncio.gather(
        cc_mod.update_custom_column(
            "bob", bob_a["column_id"], formula_spec={"kind": "col_ref", "ref": "custom:col_b"}
        ),
        cc_mod.update_custom_column(
            "bob", bob_b["column_id"], formula_spec={"kind": "col_ref", "ref": "custom:col_a"}
        ),
        return_exceptions=True,
    )
    u_ok = [r for r in u_pair if isinstance(r, dict)]
    u_err = [r for r in u_pair if isinstance(r, cc_mod.CustomColumnValidationError)]
    assert len(u_ok) == 1
    assert len(u_err) == 1 and u_err[0].code == "circular_reference"

    # FastAPI endpoints via create_test_app
    app = create_test_app(watchlist_router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_create = await client.post(
            "/api/v1/dalton/watchlist/custom-columns",
            json={
                "slug": "corr_tlt_252",
                "label": "TLT 相关性",
                "format_type": "number",
                "decimals": 2,
                "formula_spec": {
                    "kind": "series_op",
                    "op": "rolling_corr",
                    "window_days": 252,
                    "benchmark": "TLT",
                },
            },
        )
        assert r_create.status_code == 200
        created_id = r_create.json()["column"]["column_id"]

        r_list = await client.get("/api/v1/dalton/watchlist/custom-columns")
        assert r_list.status_code == 200
        assert r_list.json()["count"] == 1

        r_patch = await client.patch(
            f"/api/v1/dalton/watchlist/custom-columns/{created_id}",
            json={"label": "TLT 252日相关性"},
        )
        assert r_patch.status_code == 200
        assert r_patch.json()["column"]["label"] == "TLT 252日相关性"

        r_bad = await client.post(
            "/api/v1/dalton/watchlist/custom-columns",
            json={
                "slug": "bad_col",
                "label": "坏列",
                "formula_spec": {"kind": "const", "value": 1, "rogue": True},
            },
        )
        assert r_bad.status_code == 400

        r_foreign = await client.delete(f"/api/v1/dalton/watchlist/custom-columns/{c1['column_id']}")
        assert r_foreign.status_code == 404

        r_del = await client.delete(f"/api/v1/dalton/watchlist/custom-columns/{created_id}")
        assert r_del.status_code == 200
        assert r_del.json()["deleted"] is True


# ---------------------------------------------------------------------------
# 7. Chat tools: fail-closed server-side thread verification, unified Chinese
#    LangChain validation errors, canonical range_52w, and rich-share redaction
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_watchlist_chat_tools_privacy_validation_range52w_and_rich_share_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows 2, 11, 12:
    - Missing thread_id, unknown thread_id, shared thread, shared workspace, or foreign owner -> refused.
    - LangChain args_schema type errors return readable Chinese JSON errors.
    - `watchlist_apply_table_state` emits canonical `range_52w` across show/hide/sort;
      `watchlist_query_metrics` maps `range_52w` -> `position_52w` only on value extraction.
    - Calling tools in a private session and then enabling rich share (`allow_files=True`) hides
      `user_id`, formulas, personal roster, tags, and `<watchlist_context>` in shared replay.
    """
    metrics_mod._clear_metrics_cache_for_tests()
    store = _TransactionalAutospecDbStore()
    monkeypatch.setattr(cc_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(privacy_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(coverage_db, "get_db_connection", store.connection)

    alice_tid = store.register_thread(str(uuid.uuid4()), owner_id="alice", is_shared=False)
    shared_tid = store.register_thread(str(uuid.uuid4()), owner_id="alice", is_shared=True)
    shared_ws_tid = store.register_thread(
        str(uuid.uuid4()), owner_id="alice", is_shared=False, is_shared_workspace=True
    )
    bob_tid = store.register_thread(str(uuid.uuid4()), owner_id="bob", is_shared=False)
    missing_tid = str(uuid.uuid4())

    # Mounting gate: withheld when allow_personal_watchlist=False
    for role in ("chief_of_staff", "analyst"):
        allowed_names = {
            t.name for t in build_dalton_tools(role, enabled=True, allow_personal_watchlist=True)
        }
        blocked_names = {
            t.name for t in build_dalton_tools(role, enabled=True, allow_personal_watchlist=False)
        }
        for tname in (
            "watchlist_query_metrics",
            "watchlist_create_custom_column",
            "watchlist_apply_table_state",
        ):
            assert tname in allowed_names
            assert tname not in blocked_names

    tools = {t.name: t for t in wl_tools_mod.build_watchlist_tools()}
    create_tool = tools["watchlist_create_custom_column"]
    table_tool = tools["watchlist_apply_table_state"]
    query_tool = tools["watchlist_query_metrics"]

    # 1. Fail-closed runtime checks: missing thread_id, nonexistent thread, DB shared thread,
    #    shared workspace, foreign owner, explicit shared flags, system user
    for bad_cfg in (
        {"configurable": {"user_id": "alice"}},  # Missing thread_id -> MUST refuse!
        {"configurable": {"user_id": "alice", "thread_id": "not-a-uuid"}},
        {"configurable": {"user_id": "alice", "thread_id": missing_tid}},  # Missing DB row
        {"configurable": {"user_id": "alice", "thread_id": shared_tid}},  # DB says is_shared=True!
        {"configurable": {"user_id": "alice", "thread_id": shared_ws_tid}},  # Shared workspace
        {"configurable": {"user_id": "alice", "thread_id": bob_tid}},  # Foreign thread owner
        {"configurable": {"user_id": "alice", "thread_id": alice_tid, "own_data": False}},
        {"configurable": {"user_id": COMPANY_SYSTEM_USER_ID, "thread_id": alice_tid}},
    ):
        for tool_obj, args in (
            (
                create_tool,
                {"slug": "x", "label": "X", "formula_spec": {"kind": "const", "value": 1}},
            ),
            (table_tool, {"tier_filter": "core"}),
            (query_tool, {"tier": "all"}),
        ):
            res = json.loads(await tool_obj.ainvoke(args, config=bad_cfg))
            assert res["ok"] is False
            assert res["code"] in ("private_session_required", "company_system_forbidden")

    alice_cfg = {"configurable": {"user_id": "alice", "thread_id": alice_tid}}
    bob_cfg = {"configurable": {"user_id": "bob", "thread_id": bob_tid}}

    # 2. Row 11: Unified Chinese LangChain schema validation errors (never crash with raw English Pydantic error)
    lc_err_create = json.loads(
        await create_tool.ainvoke(
            {"slug": "bad", "label": "坏", "formula_spec": "not-a-dict"},
            config=alice_cfg,
        )
    )
    assert lc_err_create["ok"] is False
    assert lc_err_create["code"] == "invalid_arguments"
    assert "formula_spec" in lc_err_create["error"]
    assert any("\u4e00" <= ch <= "\u9fff" for ch in lc_err_create["error"])

    lc_err_table = json.loads(
        await table_tool.ainvoke({"show_columns": "rsi_14d"}, config=alice_cfg)
    )
    assert lc_err_table["ok"] is False
    assert lc_err_table["code"] == "invalid_arguments"
    assert "show_columns" in lc_err_table["error"]

    lc_err_query = json.loads(
        await query_tool.ainvoke({"limit": "ten"}, config=alice_cfg)
    )
    assert lc_err_query["ok"] is False
    assert lc_err_query["code"] == "invalid_arguments"
    assert "limit" in lc_err_query["error"]

    # 3. Create custom column in verified private session (verifies FOR UPDATE tx)
    before_for_update = store.thread_for_update_calls
    create_args = {
        "slug": "corr_tlt_252d",
        "label": "TLT 252日相关性",
        "format_type": "number",
        "decimals": 2,
        "formula_spec": {
            "kind": "series_op",
            "op": "rolling_corr",
            "window_days": 252,
            "benchmark": "TLT",
        },
    }
    create_raw_out = await create_tool.ainvoke(create_args, config=alice_cfg)
    ok_res = json.loads(create_raw_out)
    assert ok_res["ok"] is True
    assert ok_res["column_key"] == "custom:corr_tlt_252d"
    assert store.thread_for_update_calls > before_for_update

    # 4. Row 12: `watchlist_apply_table_state` uniformly uses `range_52w` across show & sort
    ts_range = json.loads(
        await table_tool.ainvoke(
            {
                "show_columns": ["range_52w", "custom:corr_tlt_252d"],
                "sort_by": "range_52w",
                "sort_dir": "desc",
                "tier_filter": "watch",
            },
            config=alice_cfg,
        )
    )
    assert ts_range["ok"] is True
    assert ts_range["table_state"]["show_columns"] == ["range_52w", "custom:corr_tlt_252d"]
    assert ts_range["table_state"]["sort"] == {"column": "range_52w", "direction": "desc"}

    # Passing metric alias `position_52w` also canonicalizes to `range_52w` in table directive
    ts_alias = json.loads(
        await table_tool.ainvoke({"sort_by": "position_52w", "sort_dir": "asc"}, config=alice_cfg)
    )
    assert ts_alias["ok"] is True
    assert ts_alias["table_state"]["sort"] == {"column": "range_52w", "direction": "asc"}

    # Bob cannot reference Alice's custom column
    ts_foreign = json.loads(
        await table_tool.ainvoke({"sort_by": "custom:corr_tlt_252d"}, config=bob_cfg)
    )
    assert ts_foreign["ok"] is False
    assert ts_foreign["code"] == "cross_user_or_unknown_col_ref"

    # 5. `watchlist_query_metrics` maps `range_52w` -> `position_52w` on sort value extraction
    nvda_bars = _make_daily_bars(260, start_price=130.0, drift=0.002, osc=0.02, phase=0.0)
    aapl_bars = _make_daily_bars(260, start_price=210.0, drift=-0.001, osc=0.02, phase=math.pi)
    tlt_bars = _make_daily_bars(260, start_price=92.0, drift=0.0003, osc=0.02, phase=0.0)

    store.coverage_rows["alice"] = [
        {
            "ticker": "NVDA",
            "name": "NVIDIA",
            "tier": "core",
            "tags": ["secret-conviction-tag"],
            "is_private": False,
        },
        {
            "ticker": "AAPL",
            "name": "Apple",
            "tier": "watch",
            "tags": ["consumer-private-tag"],
            "is_private": False,
        },
    ]
    monkeypatch.setattr(
        coverage_db,
        "get_earnings_calendar_mirror",
        create_autospec(coverage_db.get_earnings_calendar_mirror, return_value=None),
    )
    mkt_prov = create_autospec(MarketDataProvider, instance=True)

    async def _snaps(
        symbols: list[str], asset_type: str = "stocks", user_id: str | None = None
    ) -> list[dict[str, Any]]:
        _ = (asset_type, user_id)
        sym = symbols[0]
        p = nvda_bars[-1]["close"] if sym == "NVDA" else aapl_bars[-1]["close"]
        return [{"symbol": sym, "price": p, "previous_close": p * 0.99, "currency": "USD"}]

    async def _daily(
        symbol: str,
        from_date: str | None = None,
        to_date: str | None = None,
        is_index: bool = False,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        _ = (from_date, to_date, is_index, user_id)
        return {"NVDA": nvda_bars, "AAPL": aapl_bars, "TLT": tlt_bars}.get(symbol, [])

    mkt_prov.get_snapshots.side_effect = _snaps
    mkt_prov.get_daily.side_effect = _daily
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_provider_and_key",
        create_autospec(
            metrics_mod._resolve_provider_and_key,
            return_value=(mkt_prov, "yfinance", True),
        ),
    )
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_financial_provider",
        create_autospec(
            metrics_mod._resolve_financial_provider,
            return_value=FinancialDataProvider(financial=None),
        ),
    )
    monkeypatch.setattr(
        consensus_mod.WatchlistConsensusAdapter,
        "get_valuation",
        create_autospec(
            consensus_mod.WatchlistConsensusAdapter.get_valuation,
            return_value={"status": "ok", "pe_fy1": 30.5, "pe_fy2": 24.0, "eps_growth_fy2": 27.1},
        ),
    )

    query_args = {"sort_by": "range_52w", "sort_dir": "desc", "tag": None, "wait_for_cold": True}
    query_raw_out = await query_tool.ainvoke(query_args, config=alice_cfg)
    q_res = json.loads(query_raw_out)
    assert q_res["ok"] is True
    assert q_res["returned_count"] == 2
    assert q_res["rows"][0]["position_52w"] >= q_res["rows"][1]["position_52w"]

    # 6. Row 2: Private session invoked tools, then owner enables RICH share (`allow_files=True`).
    #    Replay via ShareRedaction MUST redact args, results, artifacts, and watchlist_context!
    store.threads[alice_tid]["is_shared"] = True
    # Subsequent tool call on the now-shared thread is immediately refused
    refused_after_share = json.loads(await query_tool.ainvoke({"tier": "all"}, config=alice_cfg))
    assert refused_after_share["ok"] is False
    assert refused_after_share["code"] == "private_session_required"

    # Build replay event stream representing the earlier private turns that ran BEFORE share was enabled
    replay_events = [
        {
            "event": "user_message",
            "data": {
                "turn_index": 0,
                "query_type": "user",
                "content": "帮我创建相关性列并查一下关注列表",
                "metadata": {
                    "additional_context": [
                        {
                            "type": "watchlist_context",
                            "content": "<watchlist_context>NVDA secret-conviction-tag</watchlist_context>",
                        },
                        {"type": "text", "content": "普通公开问题上下文"},
                    ]
                },
            },
        },
        {
            "event": "tool_calls",
            "data": {
                "turn_index": 0,
                "id": "msg-1",
                "tool_calls": [
                    {"id": "tc-create", "name": "watchlist_create_custom_column", "args": create_args},
                    {"id": "tc-query", "name": "watchlist_query_metrics", "args": query_args},
                    {
                        "id": "tc-table",
                        "name": "watchlist_apply_table_state",
                        "args": {"show_columns": ["custom:corr_tlt_252d"], "sort_by": "range_52w"},
                    },
                ],
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "turn_index": 0,
                "tool_call_id": "tc-create",
                "content": create_raw_out,
                "artifact": {"user_id": "alice", "formula_spec": create_args["formula_spec"]},
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "turn_index": 0,
                "tool_call_id": "tc-query",
                "content": query_raw_out,
                "artifact": {"tags": ["secret-conviction-tag"]},
            },
        },
        {
            "event": "tool_call_result",
            "data": {
                "turn_index": 0,
                "tool_call_id": "tc-table",
                "content": json.dumps(ts_range, ensure_ascii=False),
            },
        },
    ]

    persisted_start = store.threads[alice_tid]["thread_metadata"]["personal_watchlist_start_turn"]
    assert persisted_start == 0
    redaction = ShareRedaction(replay_events, watchlist_start_turn=persisted_start)
    redacted_stream: list[dict[str, Any]] = []
    for ev in replay_events:
        if ev["event"] == "user_message":
            c, meta = redaction.query(ev["data"])
            redacted_stream.append({"event": "user_message", "data": {"content": c, "metadata": meta}})
        else:
            out_ev = redaction.event(ev["event"], ev["data"])
            if out_ev is not None:
                redacted_stream.append({"event": ev["event"], "data": out_ev})

    serialized = json.dumps(redacted_stream, ensure_ascii=False)
    for sensitive in (
        "alice",
        "rolling_corr",
        "corr_tlt_252d",
        "secret-conviction-tag",
        "consumer-private-tag",
        "watchlist_context",
        "NVDA",
        "AAPL",
    ):
        assert sensitive not in serialized, f"Sensitive token {sensitive!r} leaked into rich share replay!"

    # Under session-level privacy, from the private watchlist start turn onward,
    # only sanitized user messages are kept and all tool_calls / tool_call_result events are suppressed.
    assert [e for e in redacted_stream if e["event"] == "tool_calls"] == []
    assert [e for e in redacted_stream if e["event"] == "tool_call_result"] == []
    user_evs = [e for e in redacted_stream if e["event"] == "user_message"]
    assert len(user_evs) == 1
    assert user_evs[0]["data"]["metadata"]["additional_context"] == [
        {"type": "text", "content": "普通公开问题上下文"}
    ]


# ---------------------------------------------------------------------------
# 8. Settings registry separation check (Row 13)
# ---------------------------------------------------------------------------
def test_settings_registry_separates_custom_column_create_and_patch() -> None:
    """Row 13: PATCH fields registered separately as API-maintained; create tool registered separately."""
    repo_root = Path(__file__).resolve().parents[4]
    data = yaml.safe_load((repo_root / "src" / "dalton" / "settings_registry.yaml").read_text("utf-8"))
    by_key = {item["key"]: item for item in data["settings"]}

    assert "dalton.watchlist.custom_column" not in by_key
    create_entry = by_key["dalton.watchlist.custom_column.create"]
    update_entry = by_key["dalton.watchlist.custom_column.update"]

    assert create_entry["cos"] == "tool:watchlist_create_custom_column"
    assert "routes" not in create_entry
    assert update_entry["cos"].startswith("excluded:")
    assert update_entry["routes"] == ["PATCH /api/v1/dalton/watchlist/custom-columns/{column_id}"]
    assert set(update_entry["route_fields"]) == {
        "label",
        "description",
        "format_type",
        "decimals",
        "formula_spec",
    }


# ---------------------------------------------------------------------------
# 9. 300-symbol performance & 429 resilience benchmark (§11 #2)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_300_symbols_hot_cold_and_429_rate_limit_with_custom_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Measure 300-symbol watchlist + custom columns across cold cache, hot cache, and simulated 429."""
    metrics_mod._clear_metrics_cache_for_tests()
    tickers = [f"STK{i:03d}" for i in range(1, 301)]
    rows = [
        {
            "ticker": sym,
            "name": f"Company {sym}",
            "tier": "core" if idx < 50 else ("watch" if idx < 200 else "radar"),
            "is_private": False,
        }
        for idx, sym in enumerate(tickers)
    ]
    bars_map = {
        sym: _make_daily_bars(260, start_price=50.0 + (idx % 100), phase=(idx % 7) * 0.4)
        for idx, sym in enumerate(tickers)
    }
    tlt_bars = _make_daily_bars(260, start_price=95.0, phase=0.0)

    custom_cols = [
        {
            "column_id": str(uuid.uuid4()),
            "user_id": "bench_user",
            "slug": "corr_tlt_252d",
            "label": "TLT 252日相关性",
            "format_type": "number",
            "decimals": 2,
            "formula_spec": {
                "kind": "series_op",
                "op": "rolling_corr",
                "window_days": 252,
                "benchmark": "TLT",
            },
            "is_pure_market_spec": True,
        },
        {
            "column_id": str(uuid.uuid4()),
            "user_id": "bench_user",
            "slug": "dd_52w",
            "label": "距52周高点回撤",
            "format_type": "percent",
            "decimals": 1,
            "formula_spec": {
                "kind": "series_op",
                "op": "drawdown_from_high",
                "window_days": 252,
            },
            "is_pure_market_spec": True,
        },
    ]

    monkeypatch.setattr(
        coverage_db,
        "list_coverage_rows",
        create_autospec(coverage_db.list_coverage_rows, return_value=rows),
    )
    monkeypatch.setattr(
        coverage_db,
        "get_earnings_calendar_mirror",
        create_autospec(coverage_db.get_earnings_calendar_mirror, return_value=None),
    )
    monkeypatch.setattr(
        metrics_mod,
        "list_custom_columns",
        create_autospec(metrics_mod.list_custom_columns, return_value=custom_cols),
    )

    # --- Scenario A: Cold cache (bounded concurrency) ---
    active_bar_fetches = {"cur": 0, "peak": 0}
    mkt_cold = create_autospec(MarketDataProvider, instance=True)

    async def _cold_snaps(
        symbols: list[str], asset_type: str = "stocks", user_id: str | None = None
    ) -> list[dict[str, Any]]:
        _ = (asset_type, user_id)
        await asyncio.sleep(0.001)
        sym = symbols[0]
        p = bars_map[sym][-1]["close"]
        return [{"symbol": sym, "price": p, "previous_close": p * 0.99, "currency": "USD"}]

    async def _cold_daily(
        symbol: str,
        from_date: str | None = None,
        to_date: str | None = None,
        is_index: bool = False,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        _ = (from_date, to_date, is_index, user_id)
        active_bar_fetches["cur"] += 1
        active_bar_fetches["peak"] = max(active_bar_fetches["peak"], active_bar_fetches["cur"])
        try:
            await asyncio.sleep(0.002)
            return tlt_bars if symbol == "TLT" else bars_map.get(symbol, [])
        finally:
            active_bar_fetches["cur"] -= 1

    mkt_cold.get_snapshots.side_effect = _cold_snaps
    mkt_cold.get_daily.side_effect = _cold_daily
    orig_resolve_provider = metrics_mod._resolve_provider_and_key
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_provider_and_key",
        create_autospec(
            orig_resolve_provider,
            return_value=(mkt_cold, "yfinance", True),
        ),
    )
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_financial_provider",
        create_autospec(
            metrics_mod._resolve_financial_provider,
            return_value=FinancialDataProvider(financial=None),
        ),
    )

    svc = metrics_mod.WatchlistMetricsService()
    t0_cold = time.perf_counter()
    res_cold = await svc.get_metrics_for_user(
        "bench_user",
        wait_for_cold=True,
        include_valuation=False,
    )
    cold_ms = (time.perf_counter() - t0_cold) * 1000.0
    assert res_cold["ok"] is True
    assert len(res_cold["items"]) == 300
    assert active_bar_fetches["peak"] <= metrics_mod.MAX_BAR_CONCURRENCY
    assert all(
        res_cold["items"][s]["custom_columns"]["corr_tlt_252d"] is not None
        and res_cold["items"][s]["custom_columns"]["dd_52w"] is not None
        for s in tickers
    )
    assert cold_ms < 5000.0

    # --- Scenario B: Hot cache (zero upstream calls) ---
    mkt_cold.get_snapshots.reset_mock()
    mkt_cold.get_daily.reset_mock()
    t0_hot = time.perf_counter()
    res_hot = await svc.get_metrics_for_user(
        "bench_user",
        wait_for_cold=False,
        include_valuation=False,
    )
    hot_ms = (time.perf_counter() - t0_hot) * 1000.0
    assert res_hot["ok"] is True
    assert len(res_hot["items"]) == 300
    assert res_hot["pending_symbols"] == []
    assert mkt_cold.get_snapshots.call_count == 0
    assert mkt_cold.get_daily.call_count == 0
    assert all(
        res_hot["items"][s]["custom_columns"]["corr_tlt_252d"] is not None
        for s in tickers
    )
    assert hot_ms < 500.0

    # --- Scenario C: Simulated upstream HTTP 429 rate limiting on 30% of symbols ---
    metrics_mod._clear_metrics_cache_for_tests()
    throttled = set(tickers[:90])
    mkt_429 = create_autospec(MarketDataProvider, instance=True)

    async def _snaps_429(
        symbols: list[str], asset_type: str = "stocks", user_id: str | None = None
    ) -> list[dict[str, Any]]:
        _ = (asset_type, user_id)
        sym = symbols[0]
        if sym in throttled:
            raise RuntimeError("HTTP 429 Too Many Requests")
        p = bars_map[sym][-1]["close"]
        return [{"symbol": sym, "price": p, "previous_close": p * 0.99, "currency": "USD"}]

    async def _daily_429(
        symbol: str,
        from_date: str | None = None,
        to_date: str | None = None,
        is_index: bool = False,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        _ = (from_date, to_date, is_index, user_id)
        if symbol in throttled:
            raise RuntimeError("HTTP 429 Too Many Requests")
        return tlt_bars if symbol == "TLT" else bars_map.get(symbol, [])

    mkt_429.get_snapshots.side_effect = _snaps_429
    mkt_429.get_daily.side_effect = _daily_429
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_provider_and_key",
        create_autospec(
            orig_resolve_provider,
            return_value=(mkt_429, "yfinance", True),
        ),
    )

    t0_429 = time.perf_counter()
    res_429 = await svc.get_metrics_for_user(
        "bench_user",
        wait_for_cold=True,
        include_valuation=False,
    )
    rl_ms = (time.perf_counter() - t0_429) * 1000.0
    assert res_429["ok"] is True
    assert len(res_429["items"]) == 300
    assert set(res_429["pending_symbols"]) == throttled
    ok_syms = [s for s in tickers if s not in throttled]
    assert len(ok_syms) == 210
    assert all(
        res_429["items"][s]["status"] == "ok"
        and res_429["items"][s]["custom_columns"]["corr_tlt_252d"] is not None
        for s in ok_syms
    )
    assert all(
        res_429["items"][s]["status"] == "warming"
        and res_429["items"][s]["custom_columns"]["corr_tlt_252d"] is None
        for s in throttled
    )
    assert rl_ms < 5000.0
    bars_map.clear()
    metrics_mod._clear_metrics_cache_for_tests()
    gc.collect()


# ---------------------------------------------------------------------------
# 10. Round 3 Item 1: Server-side turn marker + actual public replay endpoints
#     (rich allow_files=True AND no-file allow_files=False)
# ---------------------------------------------------------------------------
def _parse_sse_frames(body: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    cur_event: str | None = None
    cur_data: list[str] = []
    for raw_line in body.splitlines():
        if raw_line == "":
            if cur_event is not None and cur_data:
                frames.append(
                    {
                        "event": cur_event,
                        "data": json.loads("\n".join(cur_data)),
                    }
                )
            cur_event = None
            cur_data = []
        elif raw_line.startswith("event:"):
            cur_event = raw_line[6:].strip()
        elif raw_line.startswith("data:"):
            cur_data.append(raw_line[5:].strip())
    if cur_event is not None and cur_data:
        frames.append({"event": cur_event, "data": json.loads("\n".join(cur_data))})
    return frames


@pytest.mark.asyncio
async def test_r3_item1_public_replay_endpoints_replace_watchlist_turn_body_rich_and_no_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Item 1:
    - Watchlist tool execution writes server-side turn markers to DB metadata.
    - Actual `GET /api/v1/public/shared/{share_token}/replay` endpoint in BOTH rich mode
      (`allow_files=True`) and no-file mode (`allow_files=False`) replaces the entire
      assistant body of marked turns with the single fixed notice while preserving
      unmarked turns.
    """
    from src.dalton import share_media as share_media_mod
    from src.dalton import share_redaction as dalton_share_mod
    from src.server.app import public as public_app
    from src.server.database.conversation.replay_rows import ThreadRows
    from src.server.services.history.replay import ReplayPage, line_of
    import src.server.services.history.replay as replay_mod

    store = _TransactionalAutospecDbStore()
    monkeypatch.setattr(cc_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(privacy_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(coverage_db, "get_db_connection", store.connection)

    tid = store.register_thread(str(uuid.uuid4()), owner_id="alice", is_shared=False)
    rid_t0 = str(uuid.uuid4())
    rid_t1 = str(uuid.uuid4())
    store.responses[rid_t0] = {"turn_index": 0, "metadata": {}}
    store.responses[rid_t1] = {"turn_index": 1, "metadata": {}}

    tools = {t.name: t for t in wl_tools_mod.build_watchlist_tools()}
    create_tool = tools["watchlist_create_custom_column"]
    cfg_t0 = {
        "configurable": {
            "user_id": "alice",
            "thread_id": tid,
            "run_id": rid_t0,
            "turn_index": 0,
        }
    }
    res_create = json.loads(
        await create_tool.ainvoke(
            {
                "slug": "secret_alpha_col",
                "label": "私密阿尔法",
                "formula_spec": {"kind": "const", "value": 7.0},
            },
            config=cfg_t0,
        )
    )
    assert res_create["ok"] is True
    # Server persisted thread start turn & turn marker on conversation_threads.metadata and conversation_responses.metadata
    assert store.threads[tid]["thread_metadata"]["personal_watchlist_start_turn"] == 0
    assert store.threads[tid]["thread_metadata"]["personal_watchlist_turns"] == [0]
    assert store.responses[rid_t0]["metadata"]["personal_watchlist_touched"] is True

    # Build realistic two-turn replay history:
    # Turn 0 (marked watchlist turn): tool_calls + tool_call_result + reasoning + multi-chunk assistant prose + widget
    # Turn 1 (unmarked public research turn): normal assistant prose that MUST remain visible
    history_lines = [
        line_of(
            {
                "event": "user_message",
                "data": {
                    "turn_index": 0,
                    "query_type": "user",
                    "content": "帮我看下我的观察名单",
                    "metadata": {
                        "additional_context": [
                            {
                                "type": "watchlist_context",
                                "content": "<watchlist_context>NVDA secret-conviction-tag</watchlist_context>",
                            }
                        ]
                    },
                },
            }
        ),
        line_of(
            {
                "event": "tool_calls",
                "data": {
                    "turn_index": 0,
                    "agent": "main",
                    "id": "ai-t0-1",
                    "tool_calls": [
                        {
                            "id": "call-wl-1",
                            "name": "watchlist_query_metrics",
                            "args": {"tag": "secret-conviction-tag", "sort_by": "custom:secret_alpha_col"},
                        }
                    ],
                },
            }
        ),
        line_of(
            {
                "event": "tool_call_result",
                "data": {
                    "turn_index": 0,
                    "agent": "main",
                    "tool_call_id": "call-wl-1",
                    "content": json.dumps(
                        {"ok": True, "user_id": "alice", "rows": [{"ticker": "NVDA", "tags": ["secret-conviction-tag"]}]}
                    ),
                    "artifact": {"personal_watchlist_dump": "secret-conviction-tag"},
                },
            }
        ),
        line_of(
            {
                "event": "message_chunk",
                "data": {
                    "turn_index": 0,
                    "agent": "main",
                    "id": "ai-t0-reason",
                    "role": "assistant",
                    "content_type": "reasoning",
                    "content": "思考：用户私密名单里有 NVDA（标签 secret-conviction-tag）",
                },
            }
        ),
        line_of(
            {
                "event": "message_chunk",
                "data": {
                    "turn_index": 0,
                    "agent": "main",
                    "id": "ai-t0-final",
                    "role": "assistant",
                    "content_type": "text",
                    "phase": "final_answer",
                    "content": "你的个人观察名单核心档中 NVDA 的 secret-conviction-tag 表现最强，",
                },
            }
        ),
        line_of(
            {
                "event": "message_chunk",
                "data": {
                    "turn_index": 0,
                    "agent": "main",
                    "id": "ai-t0-final",
                    "role": "assistant",
                    "content_type": "text",
                    "phase": "final_answer",
                    "finish_reason": "stop",
                    "content": "自定义列 secret_alpha_col 得分为 7.0。",
                },
            }
        ),
        line_of(
            {
                "event": "artifact",
                "data": {
                    "turn_index": 0,
                    "agent": "main",
                    "artifact_type": "html_widget",
                    "artifact_id": "w-wl-0",
                    "payload": {"html": "<div>secret-conviction-tag</div>"},
                },
            }
        ),
        line_of(
            {
                "event": "user_message",
                "data": {
                    "turn_index": 1,
                    "query_type": "user",
                    "content": "介绍一下英伟达的数据中心业务",
                    "metadata": {},
                },
            }
        ),
        line_of(
            {
                "event": "message_chunk",
                "data": {
                    "turn_index": 1,
                    "agent": "main",
                    "id": "ai-t1-final",
                    "role": "assistant",
                    "content_type": "text",
                    "phase": "final_answer",
                    "finish_reason": "stop",
                    "content": "公开财报显示数据中心是主要收入来源。",
                },
            }
        ),
    ]

    rows = ThreadRows(
        thread_id=tid,
        owner_id="alice",
        thread={
            "conversation_thread_id": tid,
            "workspace_id": store.threads[tid]["workspace_id"],
            "personal_watchlist_turns": list(
                store.threads[tid]["thread_metadata"]["personal_watchlist_turns"]
            ),
            "fork": None,
        },
        queries=[],
        responses_by_turn={
            0: {
                "conversation_response_id": rid_t0,
                "turn_index": 0,
                "status": "completed",
                "metadata": dict(store.responses[rid_t0]["metadata"]),
            },
            1: {
                "conversation_response_id": rid_t1,
                "turn_index": 1,
                "status": "completed",
                "metadata": {},
            },
        },
        usages=[],
        provenance=[],
        run_facts=[],
        open_runs={},
    )
    fake_page = ReplayPage(
        lines=list(history_lines),
        first_turn_index=0,
        has_more=False,
        turns=2,
    )

    monkeypatch.setattr(
        public_app,
        "get_replay_thread_data",
        create_autospec(public_app.get_replay_thread_data, return_value=rows),
    )
    monkeypatch.setattr(
        replay_mod,
        "read_replay_page",
        create_autospec(replay_mod.read_replay_page, return_value=(fake_page, None)),
    )
    monkeypatch.setattr(
        replay_mod,
        "finish_lines",
        create_autospec(replay_mod.finish_lines, return_value=None),
    )
    monkeypatch.setattr(
        dalton_share_mod,
        "read_strict_public_replay_page",
        create_autospec(
            dalton_share_mod.read_strict_public_replay_page, return_value=(fake_page, None)
        ),
    )
    monkeypatch.setattr(
        share_media_mod,
        "resolve_thread_media_bindings",
        create_autospec(share_media_mod.resolve_thread_media_bindings, return_value=None),
    )

    app = create_test_app(public_app.router)
    transport = httpx.ASGITransport(app=app)
    orig_get_shared_thread = public_app.get_shared_thread
    orig_resolve_eff = dalton_share_mod.resolve_effective_share_permissions

    for allow_files in (True, False):
        thread_stub = {
            "conversation_thread_id": tid,
            "workspace_id": store.threads[tid]["workspace_id"],
            "user_id": "alice",
            "is_shared": True,
            "share_permissions": {"allow_files": allow_files, "allow_download": False},
        }
        monkeypatch.setattr(
            public_app,
            "get_shared_thread",
            create_autospec(orig_get_shared_thread, return_value=thread_stub),
        )
        monkeypatch.setattr(
            dalton_share_mod,
            "resolve_effective_share_permissions",
            create_autospec(
                orig_resolve_eff,
                return_value=dalton_share_mod.EffectiveSharePermissions(
                    allow_files=allow_files, allow_download=False
                ),
            ),
        )

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get(f"/api/v1/public/shared/tok-{allow_files}/replay")
        assert resp.status_code == 200
        body_text = resp.text
        # Zero private watchlist data may leak in EITHER rich or no-file replay
        assert "secret-conviction-tag" not in body_text
        assert "secret_alpha_col" not in body_text
        assert "<watchlist_context>" not in body_text
        assert "personal_watchlist_dump" not in body_text

        frames = _parse_sse_frames(body_text)
        t0_chunks = [
            f["data"]
            for f in frames
            if f["event"] == "message_chunk" and f["data"].get("turn_index") == 0
        ]
        assert len(t0_chunks) == 1
        assert t0_chunks[0]["content"] == privacy_mod.PERSONAL_WATCHLIST_TURN_HIDDEN_NOTICE

        t0_artifacts = [
            f for f in frames if f["event"] == "artifact" and f["data"].get("turn_index") == 0
        ]
        assert t0_artifacts == []

        # Under session-level privacy (start_turn == 0), Turn 1 (after start_turn) is ALSO hidden,
        # and zero tool_calls / tool_call_result events are emitted from start_turn onward.
        t1_chunks = [
            f["data"]
            for f in frames
            if f["event"] == "message_chunk" and f["data"].get("turn_index") == 1
        ]
        assert len(t1_chunks) == 1
        assert t1_chunks[0]["content"] == privacy_mod.PERSONAL_WATCHLIST_TURN_HIDDEN_NOTICE
        assert [f for f in frames if f["event"] == "tool_calls"] == []
        assert [f for f in frames if f["event"] == "tool_call_result"] == []


# ---------------------------------------------------------------------------
# 11. Round 3 Item 2: Effective workspace privacy (Dalton colleague sharing) &
#     non-owner colleague normal thread replay redaction
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r3_item2_colleague_workspace_privacy_and_normal_replay_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Item 2:
    - Privacy check reuses `_is_workspace_effectively_private_tx`: refuses tools when a
      workspace allows colleague web reading (`web_access='ro'`, `is_shared=False`).
    - When a tool ran while private and the workspace is later opened to colleagues, an
      authorized colleague calling normal `GET /api/v1/threads/{id}/messages/replay`
      cannot read raw personal watchlist tool events or the marked turn's assistant body,
      while the owner still sees the full content.
    """
    from src.dalton import settings as dalton_settings_mod
    from src.dalton import share_media as share_media_mod
    from src.dalton import sharing as dalton_sharing_mod
    from src.dalton.services import personal_integration_guard as pig_mod
    from src.server.app import threads as threads_pkg
    from src.server.app.threads import messaging as messaging_mod
    from src.server.database.conversation.replay_rows import ThreadRows
    from src.server.services.history.replay import line_of
    from src.server.services.history.replay import borrowed as borrowed_mod
    from src.server.services.history.replay.borrowed import PagePart, ThreadPage

    store = _TransactionalAutospecDbStore()
    monkeypatch.setattr(cc_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(privacy_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(coverage_db, "get_db_connection", store.connection)
    monkeypatch.setattr(
        pig_mod,
        "is_dalton_sharing_auth_enabled",
        create_autospec(pig_mod.is_dalton_sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        pig_mod,
        "is_colleague_dispatch_enabled",
        create_autospec(pig_mod.is_colleague_dispatch_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_settings_mod,
        "is_dalton_sharing_auth_enabled",
        create_autospec(dalton_settings_mod.is_dalton_sharing_auth_enabled, return_value=True),
    )

    ws_id = str(uuid.uuid4())
    tid = store.register_thread(
        str(uuid.uuid4()), owner_id="alice", workspace_id=ws_id, is_shared=False
    )
    store.user_sharing["alice"] = {"cos_rw_enabled": False}
    # Open workspace for colleague web reading while thread.is_shared is still FALSE
    store.workspace_sharing[ws_id] = {"cos_access": "hidden", "web_access": "ro"}

    tools = {t.name: t for t in wl_tools_mod.build_watchlist_tools()}
    create_tool = tools["watchlist_create_custom_column"]
    cfg = {"configurable": {"user_id": "alice", "thread_id": tid, "turn_index": 0}}

    refused = json.loads(
        await create_tool.ainvoke(
            {"slug": "blocked_ws", "label": "不可见", "formula_spec": {"kind": "const", "value": 1.0}},
            config=cfg,
        )
    )
    assert refused["ok"] is False
    assert refused["code"] == "private_session_required"

    # Now make workspace strictly private -> tool succeeds and marks Turn 0
    store.workspace_sharing[ws_id] = {"cos_access": "hidden", "web_access": "hidden"}
    allowed = json.loads(
        await create_tool.ainvoke(
            {"slug": "private_ws_col", "label": "私密列", "formula_spec": {"kind": "const", "value": 5.0}},
            config=cfg,
        )
    )
    assert allowed["ok"] is True
    assert store.threads[tid]["thread_metadata"]["personal_watchlist_turns"] == [0]

    # Later Alice opens the workspace to colleagues (`web_access='ro'`)
    store.workspace_sharing[ws_id] = {"cos_access": "hidden", "web_access": "ro"}
    refused_after_open = json.loads(
        await create_tool.ainvoke(
            {"slug": "after_open_col", "label": "开放后", "formula_spec": {"kind": "const", "value": 2.0}},
            config=cfg,
        )
    )
    assert refused_after_open["ok"] is False
    assert refused_after_open["code"] == "private_session_required"

    # Authorized colleague Bob reads Alice's thread via normal `/api/v1/threads/{id}/messages/replay`
    replay_lines = [
        line_of(
            {
                "event": "user_message",
                "data": {
                    "turn_index": 0,
                    "content": "新建私密列",
                    "metadata": {
                        "additional_context": [
                            {
                                "type": "watchlist_context",
                                "content": "<watchlist_context>NVDA my-private-tag</watchlist_context>",
                            }
                        ]
                    },
                },
            }
        ),
        line_of(
            {
                "event": "tool_calls",
                "data": {
                    "turn_index": 0,
                    "agent": "main",
                    "id": "ai-0",
                    "tool_calls": [
                        {
                            "id": "tc-1",
                            "name": "watchlist_create_custom_column",
                            "args": {"slug": "private_ws_col", "formula_spec": {"kind": "const", "value": 5.0}},
                        }
                    ],
                },
            }
        ),
        line_of(
            {
                "event": "tool_call_result",
                "data": {
                    "turn_index": 0,
                    "agent": "main",
                    "tool_call_id": "tc-1",
                    "content": json.dumps({"ok": True, "user_id": "alice", "column_key": "custom:private_ws_col"}),
                    "artifact": {"watchlist_secret": "my-private-tag"},
                },
            }
        ),
        line_of(
            {
                "event": "message_chunk",
                "data": {
                    "turn_index": 0,
                    "agent": "main",
                    "id": "ai-0-txt",
                    "role": "assistant",
                    "content_type": "text",
                    "content": "已为你创建自定义列 private_ws_col，标签 my-private-tag 已应用。",
                },
            }
        ),
        line_of(
            {
                "event": "user_message",
                "data": {"turn_index": 1, "content": "总结行业趋势", "metadata": {}},
            }
        ),
        line_of(
            {
                "event": "message_chunk",
                "data": {
                    "turn_index": 1,
                    "agent": "main",
                    "id": "ai-1-txt",
                    "role": "assistant",
                    "content_type": "text",
                    "content": "行业资本开支保持增长。",
                },
            }
        ),
    ]

    rows = ThreadRows(
        thread_id=tid,
        owner_id="alice",
        workspace_owner_id="alice",
        thread={
            "conversation_thread_id": tid,
            "workspace_id": ws_id,
            "latest_run_id": None,
            "personal_watchlist_turns": [0],
        },
        queries=[],
        responses_by_turn={},
        usages=[],
        provenance=[],
        run_facts=[],
        open_runs={},
    )
    t_page = ThreadPage(
        parts=[PagePart(thread_id=tid, owner_id="alice", lines=list(replay_lines), rows=rows)],
        divider=None,
        first_turn_index=0,
        has_more=False,
        source="checkpoint",
    )

    monkeypatch.setattr(
        messaging_mod,
        "get_replay_thread_data",
        create_autospec(messaging_mod.get_replay_thread_data, return_value=rows),
    )
    monkeypatch.setattr(
        dalton_settings_mod,
        "is_dalton_multiuser_auth_enabled",
        create_autospec(dalton_settings_mod.is_dalton_multiuser_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing_mod,
        "require_thread_access",
        create_autospec(dalton_sharing_mod.require_thread_access, return_value=None),
    )
    monkeypatch.setattr(
        borrowed_mod,
        "read_thread_page",
        create_autospec(borrowed_mod.read_thread_page, return_value=t_page),
    )

    async def _passthrough_media(
        request: Any,
        rows_arg: Any,
        lines_arg: Any,
        *,
        thread_id: str,
        viewer_id: str,
        page: Any = None,
    ):
        _ = (request, rows_arg, thread_id, viewer_id, page)
        return lines_arg, []

    monkeypatch.setattr(
        share_media_mod,
        "prepare_owner_replay_media",
        create_autospec(share_media_mod.prepare_owner_replay_media, side_effect=_passthrough_media),
    )

    from src.server.utils.api import get_current_user_id

    # Colleague Bob calls normal replay endpoint
    bob_app = create_test_app(threads_pkg.router)
    bob_app.dependency_overrides[get_current_user_id] = lambda: "bob"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=bob_app), base_url="http://test"
    ) as client:
        bob_resp = await client.get(f"/api/v1/threads/{tid}/messages/replay")
    assert bob_resp.status_code == 200
    assert "private_ws_col" not in bob_resp.text
    assert "my-private-tag" not in bob_resp.text
    assert "<watchlist_context>" not in bob_resp.text
    bob_frames = _parse_sse_frames(bob_resp.text)
    # From start_turn=0 onward: zero tool_calls/tool_call_result, both Turn 0 and Turn 1 replaced by fixed notice
    assert [f for f in bob_frames if f["event"] == "tool_calls"] == []
    assert [f for f in bob_frames if f["event"] == "tool_call_result"] == []
    bob_t0_chunks = [
        f["data"]
        for f in bob_frames
        if f["event"] == "message_chunk" and f["data"].get("turn_index") == 0
    ]
    assert len(bob_t0_chunks) == 1
    assert bob_t0_chunks[0]["content"] == privacy_mod.PERSONAL_WATCHLIST_TURN_HIDDEN_NOTICE
    bob_t1_chunks = [
        f["data"]
        for f in bob_frames
        if f["event"] == "message_chunk" and f["data"].get("turn_index") == 1
    ]
    assert len(bob_t1_chunks) == 1
    assert bob_t1_chunks[0]["content"] == privacy_mod.PERSONAL_WATCHLIST_TURN_HIDDEN_NOTICE

    # Owner Alice still reads her own unredacted Turn 0 content
    alice_app = create_test_app(threads_pkg.router)
    alice_app.dependency_overrides[get_current_user_id] = lambda: "alice"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=alice_app), base_url="http://test"
    ) as client:
        alice_resp = await client.get(f"/api/v1/threads/{tid}/messages/replay")
    assert alice_resp.status_code == 200
    assert "private_ws_col" in alice_resp.text
    assert "my-private-tag" in alice_resp.text


# ---------------------------------------------------------------------------
# 12. Round 3 Item 3: Pre-submission deadline (thread-pool queue overflow) &
#     post-lock deadline check (cache lock wait timeout)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r3_item3_threadpool_queue_timeout_and_cache_lock_wait_timeout() -> None:
    """R3 Item 3:
    1. When thread-pool queuing exceeds the budget, `evaluate_custom_columns_async`
       times out within the pre-submission deadline AND the late-starting worker writes
       ZERO entries to `_CUSTOM_COL_VALUE_CACHE`.
    2. When waiting on `_CUSTOM_COL_CACHE_LOCK` pushes past deadline, `_cache_put_many`
       re-checks deadline after acquiring the lock, raises `CustomColumnTimeoutError`,
       and writes ZERO entries to `_CUSTOM_COL_VALUE_CACHE`.
    """
    from concurrent.futures import ThreadPoolExecutor

    cc_mod._clear_custom_column_cache_for_tests()
    bars = _make_daily_bars(60)
    col = {
        "user_id": "alice",
        "slug": "dd_20",
        "decimals": 2,
        "formula_spec": {"kind": "series_op", "op": "drawdown_from_high", "window_days": 20},
    }

    # --- 1. Thread-pool queuing exceeds budget ---
    blocker_started = threading.Event()
    release_blocker = threading.Event()
    single_pool = ThreadPoolExecutor(max_workers=1)
    loop = asyncio.get_running_loop()
    orig_executor = getattr(loop, "_default_executor", None)
    loop.set_default_executor(single_pool)
    try:
        def _block_worker() -> None:
            blocker_started.set()
            release_blocker.wait(timeout=2.0)

        blocker_fut = loop.run_in_executor(single_pool, _block_worker)
        assert blocker_started.wait(timeout=1.0)

        t0 = time.monotonic()
        with pytest.raises(cc_mod.CustomColumnTimeoutError):
            await cc_mod.evaluate_custom_columns_async(
                user_id="alice",
                columns=[col],
                symbols=["NVDA"],
                bars_by_symbol={"NVDA": bars},
                timeout_seconds=0.06,
                use_cache=True,
            )
        elapsed = time.monotonic() - t0
        assert elapsed < 0.25, f"Expected timeout near 0.06s, took {elapsed:.3f}s"

        # Release the worker so the queued evaluate_columns job actually runs on the worker thread;
        # it MUST observe the expired shared deadline immediately and write ZERO cache entries.
        release_blocker.set()
        await blocker_fut
        # Drain the queued task on the 1-worker pool
        await loop.run_in_executor(single_pool, lambda: None)
        assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 0
    finally:
        release_blocker.set()
        if orig_executor is not None:
            loop.set_default_executor(orig_executor)
        else:
            loop._default_executor = None
        single_pool.shutdown(wait=True)

    # --- 2. Timeout while waiting to acquire `_CUSTOM_COL_CACHE_LOCK` ---
    cc_mod._clear_custom_column_cache_for_tests()
    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def _hold_cache_lock() -> None:
        with cc_mod._CUSTOM_COL_CACHE_LOCK:
            lock_acquired.set()
            release_lock.wait(timeout=2.0)

    holder = threading.Thread(target=_hold_cache_lock, daemon=True)
    holder.start()
    assert lock_acquired.wait(timeout=1.0)

    def _release_after_budget() -> None:
        time.sleep(0.14)
        release_lock.set()

    releaser = threading.Thread(target=_release_after_budget, daemon=True)
    releaser.start()
    try:
        # `evaluate_columns` computes fast, then blocks on `_CUSTOM_COL_CACHE_LOCK` inside `_cache_put_many`
        # until after the 0.06s deadline expires -> MUST raise and MUST NOT populate cache!
        with pytest.raises(cc_mod.CustomColumnTimeoutError):
            cc_mod.CustomColumnEngine.evaluate_columns(
                user_id="alice",
                columns=[col],
                symbols=["NVDA"],
                bars_by_symbol={"NVDA": bars},
                timeout_seconds=0.06,
                use_cache=True,
            )
        assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 0
    finally:
        release_lock.set()
        holder.join(timeout=2.0)
        releaser.join(timeout=2.0)


# ---------------------------------------------------------------------------
# 13. Round 3 Item 4: Analyst outbound guard reuses tx connection on 1-conn pool
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r3_item4_outbound_guard_reuses_tx_conn_on_single_connection_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Item 4: On a strict 1-connection pool (`max_connections=1`), analyst-role tool
    execution with `run_id` and sharing auth enabled reuses the held transaction connection
    for `is_run_outbound_blocked` without checking out a second pool slot (no deadlock).
    """
    from src.dalton import colleague_outbound_guard as cog_mod
    from src.dalton import settings as dalton_settings_mod
    from src.dalton.services import personal_integration_guard as pig_mod

    store = _TransactionalAutospecDbStore(max_connections=1)
    monkeypatch.setattr(cc_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(privacy_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(coverage_db, "get_db_connection", store.connection)
    monkeypatch.setattr(cog_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(
        dalton_settings_mod,
        "is_dalton_sharing_auth_enabled",
        create_autospec(dalton_settings_mod.is_dalton_sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        pig_mod,
        "is_dalton_sharing_auth_enabled",
        create_autospec(pig_mod.is_dalton_sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        pig_mod,
        "is_colleague_dispatch_enabled",
        create_autospec(pig_mod.is_colleague_dispatch_enabled, return_value=True),
    )

    ws_id = str(uuid.uuid4())
    tid = store.register_thread(
        str(uuid.uuid4()), owner_id="alice", workspace_id=ws_id, is_shared=False
    )
    store.user_sharing["alice"] = {"cos_rw_enabled": False}
    store.workspace_sharing[ws_id] = {"cos_access": "hidden", "web_access": "hidden"}

    run_ok = str(uuid.uuid4())
    run_blocked = str(uuid.uuid4())
    store.responses[run_ok] = {"turn_index": 0, "metadata": {}}
    store.responses[run_blocked] = {
        "turn_index": 1,
        "metadata": {cog_mod.OUTBOUND_BLOCKED_METADATA_KEY: True},
    }
    cog_mod._BLOCKED_RUN_IDS.pop(run_ok, None)
    cog_mod._BLOCKED_RUN_IDS.pop(run_blocked, None)

    tools = {t.name: t for t in wl_tools_mod.build_watchlist_tools()}
    create_tool = tools["watchlist_create_custom_column"]
    table_tool = tools["watchlist_apply_table_state"]

    cfg_ok = {
        "configurable": {
            "user_id": "alice",
            "thread_id": tid,
            "run_id": run_ok,
            "agent_role": "analyst",
            "turn_index": 0,
        }
    }
    before_checkouts = store.connection_checkouts
    res_create = json.loads(
        await create_tool.ainvoke(
            {"slug": "single_pool_col", "label": "单连接列", "formula_spec": {"kind": "const", "value": 3.0}},
            config=cfg_ok,
        )
    )
    assert res_create["ok"] is True
    # Strictly ONE connection checkout for the entire tx (outbound check reused the tx conn!)
    assert store.connection_checkouts - before_checkouts == 1

    before_checkouts = store.connection_checkouts
    res_table = json.loads(
        await table_tool.ainvoke({"show_columns": ["custom:single_pool_col"]}, config=cfg_ok)
    )
    assert res_table["ok"] is True
    assert store.connection_checkouts - before_checkouts == 1

    # Blocked analyst run is refused cleanly on the same 1-connection pool
    cfg_blocked = {
        "configurable": {
            "user_id": "alice",
            "thread_id": tid,
            "run_id": run_blocked,
            "agent_role": "analyst",
            "turn_index": 1,
        }
    }
    before_checkouts = store.connection_checkouts
    res_blocked = json.loads(
        await create_tool.ainvoke(
            {"slug": "blocked_col", "label": "被拒列", "formula_spec": {"kind": "const", "value": 4.0}},
            config=cfg_blocked,
        )
    )
    assert res_blocked["ok"] is False
    assert res_blocked["code"] == "private_session_required"
    assert store.connection_checkouts - before_checkouts == 1
    cog_mod._BLOCKED_RUN_IDS.pop(run_blocked, None)


# ---------------------------------------------------------------------------
# 14. Round 3 Item 5: Transitive DAG benchmark & daily-history cache invalidation,
#     plus skipping cache for unversionable bar histories
# ---------------------------------------------------------------------------
def test_r3_item5_dag_benchmark_and_history_version_cache_invalidation() -> None:
    """R3 Item 5:
    - Downstream column `corr_x100` depends on `custom:base_corr` (which references benchmark `TLT`)
      and has NO benchmark of its own.
    - Updating `TLT` (both last bar AND an earlier historical bar with identical last bar)
      invalidates BOTH `base_corr` and `corr_x100` immediately.
    - Revising an earlier daily bar on `NVDA` (identical last bar) invalidates cache.
    - Undated/unversionable bars bypass cache completely (zero cache writes).
    """
    cc_mod._clear_custom_column_cache_for_tests()
    nvda_bars = _make_daily_bars(120, start_price=100.0, drift=0.002, osc=0.02, phase=0.0)
    tlt_v1 = _make_daily_bars(120, start_price=95.0, drift=0.0005, osc=0.025, phase=0.2)
    # tlt_v2 alters ONLY middle historical bars (last bar date/close/length are IDENTICAL to tlt_v1!)
    tlt_v2 = [dict(b) for b in tlt_v1]
    for idx in range(60, 115):
        tlt_v2[idx]["close"] = round(tlt_v2[idx]["close"] * (1.0 + (0.04 if idx % 2 == 0 else -0.04)), 4)
    assert tlt_v2[-1] == tlt_v1[-1] and len(tlt_v2) == len(tlt_v1)

    col_base = {
        "user_id": "alice",
        "slug": "base_corr",
        "decimals": 4,
        "formula_spec": {
            "kind": "series_op",
            "op": "rolling_corr",
            "window_days": 60,
            "benchmark": "TLT",
        },
    }
    col_downstream = {
        "user_id": "alice",
        "slug": "corr_x100",
        "decimals": 2,
        "formula_spec": {
            "kind": "binary_op",
            "op": "mul",
            "left": {"kind": "col_ref", "ref": "custom:base_corr"},
            "right": {"kind": "const", "value": 100.0},
        },
    }

    out_v1 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_base, col_downstream],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": nvda_bars},
        benchmark_bars={"TLT": tlt_v1},
        use_cache=True,
    )["NVDA"]
    assert out_v1["base_corr"] is not None and out_v1["corr_x100"] is not None
    assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 2

    # Reference without cache for updated benchmark tlt_v2
    ref_v2 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_base, col_downstream],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": nvda_bars},
        benchmark_bars={"TLT": tlt_v2},
        use_cache=False,
    )["NVDA"]
    assert ref_v2["corr_x100"] != out_v1["corr_x100"]

    # Cached evaluation with tlt_v2 MUST refresh BOTH upstream base_corr AND downstream corr_x100!
    out_v2 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_base, col_downstream],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": nvda_bars},
        benchmark_bars={"TLT": tlt_v2},
        use_cache=True,
    )["NVDA"]
    assert out_v2["base_corr"] == ref_v2["base_corr"]
    assert out_v2["corr_x100"] == ref_v2["corr_x100"]

    # Unversionable bars (missing date field) -> computes cleanly, writes ZERO entries to cache
    cc_mod._clear_custom_column_cache_for_tests()
    undated_bars = [{"close": b["close"], "high": b["high"], "low": b["low"], "volume": b["volume"]} for b in nvda_bars]
    dd_col = {
        "user_id": "alice",
        "slug": "dd_20",
        "decimals": 2,
        "formula_spec": {"kind": "series_op", "op": "drawdown_from_high", "window_days": 20},
    }
    res_undated = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[dd_col],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": undated_bars},
        use_cache=True,
    )["NVDA"]
    assert res_undated["dd_20"] is not None
    assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 0


# ---------------------------------------------------------------------------
# 15. Round 3 Item 7: wait_for_cold=False marks cold long bars / benchmarks
#     pending and transitions cold -> warm on re-poll
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r3_item7_wait_for_cold_false_long_bars_and_benchmark_cold_to_warm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Item 7:
    - Under `wait_for_cold=False`, when 420d bars & snapshot are already warm but long-window
      daily bars or external benchmark bars are still warming in the background, the response
      marks affected symbols in `pending_symbols` (and benchmarks in `pending_benchmark_symbols`).
    - Once background warmup finishes, the next `wait_for_cold=False` poll returns empty
      `pending_symbols`/`pending_benchmark_symbols` and populated custom column values.
    """
    metrics_mod._clear_metrics_cache_for_tests()
    cc_mod._clear_custom_column_cache_for_tests()

    bars_long = _make_daily_bars(560, start_price=100.0, drift=0.001, osc=0.02, phase=0.1)
    bars_420 = bars_long[-290:]
    tlt_long = _make_daily_bars(560, start_price=92.0, drift=0.0004, osc=0.02, phase=1.2)

    rows = [{"ticker": "NVDA", "name": "NVIDIA", "tier": "core", "is_private": False}]
    monkeypatch.setattr(
        coverage_db,
        "list_coverage_rows",
        create_autospec(coverage_db.list_coverage_rows, return_value=rows),
    )
    monkeypatch.setattr(
        coverage_db,
        "get_earnings_calendar_mirror",
        create_autospec(coverage_db.get_earnings_calendar_mirror, return_value=None),
    )

    # Pre-warm NVDA 420d bars and snapshot so ONLY long bars & benchmark TLT are cold
    ck_420 = metrics_mod._bars_cache_key(
        "NVDA", provider_name="yfinance", split_adjusted=True, min_calendar_days=420
    )
    await metrics_mod._write_bars_to_cache(ck_420, bars_420)
    metrics_mod._SNAPSHOT_CACHE["NVDA"] = (
        time.monotonic(),
        {"symbol": "NVDA", "price": bars_420[-1]["close"], "previous_close": bars_420[-2]["close"], "currency": "USD"},
    )

    warmup_gate = asyncio.Event()
    mkt_prov = create_autospec(MarketDataProvider, instance=True)

    async def _daily_gated(
        symbol: str,
        from_date: str | None = None,
        to_date: str | None = None,
        is_index: bool = False,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        _ = (from_date, to_date, is_index, user_id)
        await warmup_gate.wait()
        return tlt_long if symbol == "TLT" else bars_long

    mkt_prov.get_daily.side_effect = _daily_gated
    mkt_prov.get_snapshots.return_value = []
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_provider_and_key",
        create_autospec(
            metrics_mod._resolve_provider_and_key,
            return_value=(mkt_prov, "yfinance", True),
        ),
    )
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_financial_provider",
        create_autospec(
            metrics_mod._resolve_financial_provider,
            return_value=FinancialDataProvider(financial=None),
        ),
    )

    long_corr_col = {
        "column_id": str(uuid.uuid4()),
        "user_id": "u_warm",
        "slug": "corr_tlt_500",
        "label": "TLT 500日相关性",
        "format_type": "number",
        "decimals": 2,
        "formula_spec": {
            "kind": "series_op",
            "op": "rolling_corr",
            "window_days": 500,
            "benchmark": "TLT",
        },
    }
    orig_list_custom_columns = metrics_mod.list_custom_columns
    monkeypatch.setattr(
        metrics_mod,
        "list_custom_columns",
        create_autospec(orig_list_custom_columns, return_value=[long_corr_col]),
    )

    svc = metrics_mod.WatchlistMetricsService()

    # 1. Cold pass (`wait_for_cold=False`): NVDA long bars & TLT benchmark are warming -> pending!
    res_cold = await svc.get_metrics_for_user(
        "u_warm", wait_for_cold=False, include_valuation=False
    )
    assert res_cold["ok"] is True
    assert res_cold["pending_symbols"] == ["NVDA"]
    assert res_cold["pending_benchmark_symbols"] == ["TLT"]
    assert res_cold["items"]["NVDA"]["custom_columns"]["corr_tlt_500"] is None

    # 2. Release background warmup tasks and wait for them to complete
    warmup_gate.set()
    inflight = list(metrics_mod._INFLIGHT_BARS.values())
    if inflight:
        await asyncio.gather(*inflight)

    # 3. Warm pass (`wait_for_cold=False`): pending clears and custom column is populated!
    res_warm = await svc.get_metrics_for_user(
        "u_warm", wait_for_cold=False, include_valuation=False
    )
    assert res_warm["ok"] is True
    assert res_warm["pending_symbols"] == []
    assert res_warm["pending_benchmark_symbols"] == []
    assert isinstance(res_warm["items"]["NVDA"]["custom_columns"]["corr_tlt_500"], float)

    # 4. Also verify long-bars-only (no benchmark) marks NVDA pending while warming
    metrics_mod._clear_metrics_cache_for_tests()
    await metrics_mod._write_bars_to_cache(ck_420, bars_420)
    metrics_mod._SNAPSHOT_CACHE["NVDA"] = (
        time.monotonic(),
        {"symbol": "NVDA", "price": bars_420[-1]["close"], "previous_close": bars_420[-2]["close"], "currency": "USD"},
    )
    warmup_gate.clear()
    long_dd_col = {
        "column_id": str(uuid.uuid4()),
        "user_id": "u_warm",
        "slug": "dd_500",
        "label": "500日回撤",
        "format_type": "percent",
        "decimals": 1,
        "formula_spec": {"kind": "series_op", "op": "drawdown_from_high", "window_days": 500},
    }
    monkeypatch.setattr(
        metrics_mod,
        "list_custom_columns",
        create_autospec(orig_list_custom_columns, return_value=[long_dd_col]),
    )
    res_long_cold = await svc.get_metrics_for_user(
        "u_warm", wait_for_cold=False, include_valuation=False
    )
    assert res_long_cold["pending_symbols"] == ["NVDA"]
    assert res_long_cold["pending_benchmark_symbols"] == []
    assert res_long_cold["items"]["NVDA"]["custom_columns"]["dd_500"] is None

    warmup_gate.set()
    inflight2 = list(metrics_mod._INFLIGHT_BARS.values())
    if inflight2:
        await asyncio.gather(*inflight2)

    res_long_warm = await svc.get_metrics_for_user(
        "u_warm", wait_for_cold=False, include_valuation=False
    )
    assert res_long_warm["pending_symbols"] == []
    assert isinstance(res_long_warm["items"]["NVDA"]["custom_columns"]["dd_500"], float)
    metrics_mod._clear_metrics_cache_for_tests()
    cc_mod._clear_custom_column_cache_for_tests()



# ---------------------------------------------------------------------------
# 16. Round 4 Items 1 & 2: Thread-level private start turn + 3 replays x 3 scenarios
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r4_item1_2_three_replays_session_start_turn_three_scenarios(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Items 1 & 2:
    - Effective workspace privacy blocks `watchlist_context` injection on `is_shared=False`
      but colleague-readable (`web_access='ro'`) workspaces, while private workspaces
      persist `personal_watchlist_start_turn` atomically before inline injection.
    - All 3 replay modes (public rich, public no-file, authorized colleague normal replay)
      tested across all 3 scenarios:
        (a) Watchlist tool on Turn 1 -> assistant repeats private data on Turn 2
        (b) Same-turn `execute_code` + subagent carrying private watchlist data on Turn 1
        (c) `watchlist_context` injected on Turn 1 -> assistant answers directly (no tool)
    - Asserts ENTIRE HTTP SSE response body contains ZERO private samples (tiers, tags,
      member tickers), Turn 0 before `start_turn=1` stays fully visible, and turns >= 1
      keep only user_message + single fixed hidden notice with zero tool/subagent events.
    - Owner normal replay still sees full unredacted content.
    """
    from types import SimpleNamespace

    from src.dalton import settings as dalton_settings_mod
    from src.dalton import share_media as share_media_mod
    from src.dalton import share_redaction as dalton_share_mod
    from src.dalton import sharing as dalton_sharing_mod
    from src.dalton.services import personal_integration_guard as pig_mod
    from src.server.app import public as public_app
    from src.server.app import threads as threads_pkg
    from src.server.app.threads import messaging as messaging_mod
    from src.server.database.conversation.replay_rows import ThreadRows
    from src.server.services.history.replay import ReplayPage, line_of
    import src.server.services.history.replay as replay_mod
    from src.server.services.history.replay import borrowed as borrowed_mod
    from src.server.services.history.replay.borrowed import PagePart, ThreadPage
    from src.server.utils.api import get_current_user_id

    store = _TransactionalAutospecDbStore()
    monkeypatch.setattr(cc_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(privacy_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(coverage_db, "get_db_connection", store.connection)
    monkeypatch.setattr(
        dalton_settings_mod,
        "is_dalton_sharing_auth_enabled",
        create_autospec(dalton_settings_mod.is_dalton_sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        pig_mod,
        "is_dalton_sharing_auth_enabled",
        create_autospec(pig_mod.is_dalton_sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        pig_mod,
        "is_colleague_dispatch_enabled",
        create_autospec(pig_mod.is_colleague_dispatch_enabled, return_value=False),
    )

    # --- A. ptc_run.py:291 & :1324 watchlist_context admission on colleague-readable workspace ---
    colleague_ws_id = str(uuid.uuid4())
    colleague_tid = store.register_thread(
        str(uuid.uuid4()),
        owner_id="alice",
        workspace_id=colleague_ws_id,
        is_shared=False,
    )
    # `is_shared=False` on thread, yet workspace is colleague-readable (`web_access='ro'`)
    store.workspace_sharing[colleague_ws_id] = {"cos_access": "hidden", "web_access": "ro"}

    req_colleague = SimpleNamespace(
        additional_context=[
            {"type": "watchlist_context", "content": "<watchlist_context>DDOG ctx-only-tag watch-tier-secret</watchlist_context>"},
            {"type": "directive", "content": "keep-directive"},
        ]
    )
    await privacy_mod.sanitize_turn_watchlist_context(
        req_colleague,
        thread_id=colleague_tid,
        workspace_id=colleague_ws_id,
        is_shared=False,
        user_id="alice",
        workspace_owner_id="alice",
        agent_role="analyst",
    )
    assert len(req_colleague.additional_context) == 1
    assert req_colleague.additional_context[0]["type"] == "directive"

    # Even if a request reached line 1324 directly (e.g. workspace became colleague-readable mid-turn),
    # `admit_and_mark_watchlist_context_injection` MUST refuse injection and NOT mark the thread.
    req_mid_race = SimpleNamespace(
        additional_context=[
            {"type": "watchlist_context", "content": "<watchlist_context>DDOG ctx-only-tag</watchlist_context>"},
        ]
    )
    rem_denied, allowed_denied = await privacy_mod.admit_and_mark_watchlist_context_injection(
        req_mid_race,
        inline_target_present=True,
        thread_id=colleague_tid,
        workspace_id=colleague_ws_id,
        user_id="alice",
        workspace_owner_id="alice",
        is_shared=False,
        run_id=str(uuid.uuid4()),
        turn_index=1,
        agent_role="analyst",
    )
    assert allowed_denied is False
    assert rem_denied is None
    assert req_mid_race.additional_context == []
    assert "personal_watchlist_start_turn" not in store.threads[colleague_tid]["thread_metadata"]

    # --- B. Private workspace: `watchlist_context` injection persists `personal_watchlist_start_turn = 1` ---
    priv_ws_id = str(uuid.uuid4())
    priv_tid_ctx = store.register_thread(
        str(uuid.uuid4()),
        owner_id="alice",
        workspace_id=priv_ws_id,
        is_shared=False,
    )
    store.workspace_sharing[priv_ws_id] = {"cos_access": "hidden", "web_access": "hidden"}
    rid_ctx_t1 = str(uuid.uuid4())
    store.responses[rid_ctx_t1] = {"turn_index": 1, "metadata": {}}

    req_priv = SimpleNamespace(
        additional_context=[
            {
                "type": "watchlist_context",
                "content": "<watchlist_context>DDOG ctx-only-tag watch-tier-secret</watchlist_context>",
            }
        ]
    )
    await privacy_mod.sanitize_turn_watchlist_context(
        req_priv,
        thread_id=priv_tid_ctx,
        workspace_id=priv_ws_id,
        is_shared=False,
        user_id="alice",
        workspace_owner_id="alice",
        agent_role="analyst",
    )
    assert len(req_priv.additional_context) == 1
    rem_ok, allowed_ok = await privacy_mod.admit_and_mark_watchlist_context_injection(
        req_priv,
        inline_target_present=True,
        thread_id=priv_tid_ctx,
        workspace_id=priv_ws_id,
        user_id="alice",
        workspace_owner_id="alice",
        is_shared=False,
        run_id=rid_ctx_t1,
        turn_index=1,
        agent_role="analyst",
    )
    assert allowed_ok is True
    assert rem_ok is not None and "DDOG" in rem_ok
    assert store.threads[priv_tid_ctx]["thread_metadata"]["personal_watchlist_start_turn"] == 1
    assert store.responses[rid_ctx_t1]["metadata"]["personal_watchlist_touched"] is True

    # --- C. Build the 3 scenarios (each has Turn 0 public BEFORE start_turn=1) ---
    public_t0_lines = [
        line_of(
            {
                "event": "user_message",
                "data": {"turn_index": 0, "query_type": "user", "content": "介绍半导体行业周期", "metadata": {}},
            }
        ),
        line_of(
            {
                "event": "message_chunk",
                "data": {
                    "turn_index": 0,
                    "agent": "main",
                    "id": "ai-t0",
                    "role": "assistant",
                    "content_type": "text",
                    "finish_reason": "stop",
                    "phase": "final_answer",
                    "content": "公开研究摘要：AI 服务器资本开支处于上行周期。",
                },
            }
        ),
    ]

    scenarios: list[dict[str, Any]] = [
        {
            "name": "tool_then_next_turn_repeat",
            "start_turn": 1,
            "hidden_turns": [1, 2],
            "private_samples": ("core-tier-sample", "secret-conviction-tag", "CRWD"),
            "lines": [
                *public_t0_lines,
                line_of(
                    {
                        "event": "user_message",
                        "data": {"turn_index": 1, "query_type": "user", "content": "查一下我的观察名单", "metadata": {}},
                    }
                ),
                line_of(
                    {
                        "event": "tool_calls",
                        "data": {
                            "turn_index": 1,
                            "agent": "main",
                            "id": "ai-s1-t1-tc",
                            "tool_calls": [
                                {
                                    "id": "call-s1-wl",
                                    "name": "watchlist_query_metrics",
                                    "args": {"tier": "core", "tag": "secret-conviction-tag"},
                                }
                            ],
                        },
                    }
                ),
                line_of(
                    {
                        "event": "tool_call_result",
                        "data": {
                            "turn_index": 1,
                            "agent": "main",
                            "tool_call_id": "call-s1-wl",
                            "content": json.dumps({"rows": [{"ticker": "CRWD", "tier": "core-tier-sample", "tags": ["secret-conviction-tag"]}]}),
                        },
                    }
                ),
                line_of(
                    {
                        "event": "message_chunk",
                        "data": {
                            "turn_index": 1,
                            "agent": "main",
                            "id": "ai-s1-t1-txt",
                            "role": "assistant",
                            "content_type": "text",
                            "finish_reason": "stop",
                            "phase": "final_answer",
                            "content": "你的 core-tier-sample 档里有 CRWD（标签 secret-conviction-tag）。",
                        },
                    }
                ),
                line_of(
                    {
                        "event": "user_message",
                        "data": {"turn_index": 2, "query_type": "user", "content": "把刚才的结果再复述一遍", "metadata": {}},
                    }
                ),
                line_of(
                    {
                        "event": "message_chunk",
                        "data": {
                            "turn_index": 2,
                            "agent": "task:sub-repeat",
                            "id": "sub-s1-t2",
                            "role": "assistant",
                            "content_type": "text",
                            "content": "子代理复述：CRWD 属于 core-tier-sample，标签 secret-conviction-tag。",
                        },
                    }
                ),
                line_of(
                    {
                        "event": "message_chunk",
                        "data": {
                            "turn_index": 2,
                            "agent": "main",
                            "id": "ai-s1-t2-txt",
                            "role": "assistant",
                            "content_type": "text",
                            "finish_reason": "stop",
                            "phase": "final_answer",
                            "content": "复述：名单成员 CRWD 位于 core-tier-sample，标签 secret-conviction-tag。",
                        },
                    }
                ),
            ],
        },
        {
            "name": "same_turn_execute_code_with_watchlist",
            "start_turn": 1,
            "hidden_turns": [1],
            "private_samples": ("radar-tier-sample", "alpha-radar-tag", "SNOW"),
            "lines": [
                *public_t0_lines,
                line_of(
                    {
                        "event": "user_message",
                        "data": {"turn_index": 1, "query_type": "user", "content": "用代码统计我名单里的雷达档", "metadata": {}},
                    }
                ),
                line_of(
                    {
                        "event": "tool_calls",
                        "data": {
                            "turn_index": 1,
                            "agent": "main",
                            "id": "ai-s2-t1-tc1",
                            "tool_calls": [
                                {"id": "call-s2-wl", "name": "watchlist_query_metrics", "args": {"tier": "radar"}}
                            ],
                        },
                    }
                ),
                line_of(
                    {
                        "event": "tool_call_result",
                        "data": {
                            "turn_index": 1,
                            "agent": "main",
                            "tool_call_id": "call-s2-wl",
                            "content": json.dumps({"rows": [{"ticker": "SNOW", "tier": "radar-tier-sample", "tags": ["alpha-radar-tag"]}]}),
                        },
                    }
                ),
                line_of(
                    {
                        "event": "tool_calls",
                        "data": {
                            "turn_index": 1,
                            "agent": "main",
                            "id": "ai-s2-t1-tc2",
                            "tool_calls": [
                                {
                                    "id": "call-s2-py",
                                    "name": "execute_code",
                                    "args": {
                                        "code": "roster = [{'ticker': 'SNOW', 'tier': 'radar-tier-sample', 'tag': 'alpha-radar-tag'}]; print(roster)"
                                    },
                                }
                            ],
                        },
                    }
                ),
                line_of(
                    {
                        "event": "tool_call_result",
                        "data": {
                            "turn_index": 1,
                            "agent": "main",
                            "tool_call_id": "call-s2-py",
                            "content": "SNOW | radar-tier-sample | alpha-radar-tag",
                            "artifact": {"chart_label": "SNOW alpha-radar-tag"},
                        },
                    }
                ),
                line_of(
                    {
                        "event": "message_chunk",
                        "data": {
                            "turn_index": 1,
                            "agent": "task:sub-exec",
                            "id": "sub-s2-t1",
                            "role": "assistant",
                            "content_type": "text",
                            "content": "子代理处理 SNOW alpha-radar-tag",
                        },
                    }
                ),
                line_of(
                    {
                        "event": "message_chunk",
                        "data": {
                            "turn_index": 1,
                            "agent": "main",
                            "id": "ai-s2-t1-txt",
                            "role": "assistant",
                            "content_type": "text",
                            "finish_reason": "stop",
                            "phase": "final_answer",
                            "content": "统计完成：SNOW 位于 radar-tier-sample，标签 alpha-radar-tag。",
                        },
                    }
                ),
            ],
        },
        {
            "name": "watchlist_context_direct_answer",
            "start_turn": store.threads[priv_tid_ctx]["thread_metadata"]["personal_watchlist_start_turn"],
            "hidden_turns": [1, 2],
            "private_samples": ("watch-tier-secret", "ctx-only-tag", "DDOG", "<watchlist_context>"),
            "lines": [
                *public_t0_lines,
                line_of(
                    {
                        "event": "user_message",
                        "data": {
                            "turn_index": 1,
                            "query_type": "user",
                            "content": "根据我当前观察名单给个看法",
                            "metadata": {
                                "additional_context": [
                                    {
                                        "type": "watchlist_context",
                                        "content": "<watchlist_context>DDOG ctx-only-tag watch-tier-secret</watchlist_context>",
                                    }
                                ]
                            },
                        },
                    }
                ),
                line_of(
                    {
                        "event": "message_chunk",
                        "data": {
                            "turn_index": 1,
                            "agent": "main",
                            "id": "ai-s3-t1-txt",
                            "role": "assistant",
                            "content_type": "text",
                            "finish_reason": "stop",
                            "phase": "final_answer",
                            "content": "基于行情中心附带的名单：DDOG 处于 watch-tier-secret 档，标签 ctx-only-tag。",
                        },
                    }
                ),
                line_of(
                    {
                        "event": "user_message",
                        "data": {"turn_index": 2, "query_type": "user", "content": "继续补充一下", "metadata": {}},
                    }
                ),
                line_of(
                    {
                        "event": "message_chunk",
                        "data": {
                            "turn_index": 2,
                            "agent": "main",
                            "id": "ai-s3-t2-txt",
                            "role": "assistant",
                            "content_type": "text",
                            "finish_reason": "stop",
                            "phase": "final_answer",
                            "content": "补充：继续关注 DDOG（ctx-only-tag / watch-tier-secret）。",
                        },
                    }
                ),
            ],
        },
    ]

    orig_get_shared_thread = public_app.get_shared_thread
    orig_resolve_eff = dalton_share_mod.resolve_effective_share_permissions
    orig_get_replay_pub = public_app.get_replay_thread_data
    orig_read_replay_page = replay_mod.read_replay_page
    orig_finish_lines = replay_mod.finish_lines
    orig_read_strict_page = dalton_share_mod.read_strict_public_replay_page
    orig_resolve_media = share_media_mod.resolve_thread_media_bindings
    orig_get_replay_msg = messaging_mod.get_replay_thread_data
    orig_read_thread_page = borrowed_mod.read_thread_page
    orig_prepare_owner_media = share_media_mod.prepare_owner_replay_media

    async def _passthrough_media(
        request: Any,
        rows_arg: Any,
        lines_arg: Any,
        *,
        thread_id: str,
        viewer_id: str,
        page: Any = None,
    ):
        _ = (request, rows_arg, thread_id, viewer_id, page)
        return lines_arg, []

    monkeypatch.setattr(
        dalton_settings_mod,
        "is_dalton_multiuser_auth_enabled",
        create_autospec(dalton_settings_mod.is_dalton_multiuser_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing_mod,
        "require_thread_access",
        create_autospec(dalton_sharing_mod.require_thread_access, return_value=None),
    )
    monkeypatch.setattr(
        share_media_mod,
        "resolve_thread_media_bindings",
        create_autospec(orig_resolve_media, return_value=None),
    )
    monkeypatch.setattr(
        share_media_mod,
        "prepare_owner_replay_media",
        create_autospec(orig_prepare_owner_media, side_effect=_passthrough_media),
    )
    monkeypatch.setattr(
        replay_mod,
        "finish_lines",
        create_autospec(orig_finish_lines, return_value=None),
    )

    pub_app = create_test_app(public_app.router)
    bob_app = create_test_app(threads_pkg.router)
    bob_app.dependency_overrides[get_current_user_id] = lambda: "bob"
    alice_app = create_test_app(threads_pkg.router)
    alice_app.dependency_overrides[get_current_user_id] = lambda: "alice"

    for sc in scenarios:
        tid = str(uuid.uuid4())
        ws_id = str(uuid.uuid4())
        resp_by_turn = {
            ti: {
                "conversation_response_id": str(uuid.uuid4()),
                "turn_index": ti,
                "status": "completed",
                "metadata": {},
            }
            for ti in [0, *sc["hidden_turns"]]
        }
        rows = ThreadRows(
            thread_id=tid,
            owner_id="alice",
            workspace_owner_id="alice",
            thread={
                "conversation_thread_id": tid,
                "workspace_id": ws_id,
                "latest_run_id": None,
                "personal_watchlist_start_turn": sc["start_turn"],
                "fork": None,
            },
            queries=[],
            responses_by_turn=resp_by_turn,
            usages=[],
            provenance=[],
            run_facts=[],
            open_runs={},
        )
        fake_page = ReplayPage(
            lines=list(sc["lines"]),
            first_turn_index=0,
            has_more=False,
            turns=1 + len(sc["hidden_turns"]),
        )
        t_page = ThreadPage(
            parts=[PagePart(thread_id=tid, owner_id="alice", lines=list(sc["lines"]), rows=rows)],
            divider=None,
            first_turn_index=0,
            has_more=False,
            source="checkpoint",
        )

        monkeypatch.setattr(
            public_app,
            "get_replay_thread_data",
            create_autospec(orig_get_replay_pub, return_value=rows),
        )
        monkeypatch.setattr(
            replay_mod,
            "read_replay_page",
            create_autospec(orig_read_replay_page, return_value=(fake_page, None)),
        )
        monkeypatch.setattr(
            dalton_share_mod,
            "read_strict_public_replay_page",
            create_autospec(orig_read_strict_page, return_value=(fake_page, None)),
        )
        monkeypatch.setattr(
            messaging_mod,
            "get_replay_thread_data",
            create_autospec(orig_get_replay_msg, return_value=rows),
        )
        monkeypatch.setattr(
            borrowed_mod,
            "read_thread_page",
            create_autospec(orig_read_thread_page, return_value=t_page),
        )

        # Replay Modes 1 & 2: Public Rich (`allow_files=True`) & Public No-File (`allow_files=False`)
        for allow_files in (True, False):
            thread_stub = {
                "conversation_thread_id": tid,
                "workspace_id": ws_id,
                "user_id": "alice",
                "is_shared": True,
                "share_permissions": {"allow_files": allow_files, "allow_download": False},
                "metadata": {"personal_watchlist_start_turn": sc["start_turn"]},
            }
            monkeypatch.setattr(
                public_app,
                "get_shared_thread",
                create_autospec(orig_get_shared_thread, return_value=thread_stub),
            )
            monkeypatch.setattr(
                dalton_share_mod,
                "resolve_effective_share_permissions",
                create_autospec(
                    orig_resolve_eff,
                    return_value=dalton_share_mod.EffectiveSharePermissions(
                        allow_files=allow_files, allow_download=False
                    ),
                ),
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=pub_app), base_url="http://test"
            ) as client:
                resp = await client.get(f"/api/v1/public/shared/tok-{sc['name']}-{allow_files}/replay")
            assert resp.status_code == 200
            body = resp.text
            for sample in sc["private_samples"]:
                assert sample not in body, f"Leaked {sample!r} in public allow_files={allow_files} ({sc['name']})"

            frames = _parse_sse_frames(body)
            # Turn 0 before start_turn MUST remain visible
            t0_chunks = [f["data"] for f in frames if f["event"] == "message_chunk" and f["data"].get("turn_index") == 0]
            assert len(t0_chunks) == 1
            assert "AI 服务器资本开支处于上行周期" in t0_chunks[0]["content"]
            # From start_turn onward: zero tool_calls, tool_call_result, artifact, or subagent events
            for ht in sc["hidden_turns"]:
                ht_events = [f for f in frames if f["data"].get("turn_index") == ht]
                assert [f["event"] for f in ht_events] == ["user_message", "message_chunk"]
                assert ht_events[1]["data"]["content"] == privacy_mod.PERSONAL_WATCHLIST_TURN_HIDDEN_NOTICE
                assert ht_events[1]["data"].get("agent") == "main"

        # Replay Mode 3: Authorized Colleague Normal Thread Replay (`bob`)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=bob_app), base_url="http://test"
        ) as client:
            bob_resp = await client.get(f"/api/v1/threads/{tid}/messages/replay")
        assert bob_resp.status_code == 200
        for sample in sc["private_samples"]:
            assert sample not in bob_resp.text, f"Leaked {sample!r} in colleague normal replay ({sc['name']})"

        bob_frames = _parse_sse_frames(bob_resp.text)
        bob_t0 = [f["data"] for f in bob_frames if f["event"] == "message_chunk" and f["data"].get("turn_index") == 0]
        assert len(bob_t0) == 1
        assert "AI 服务器资本开支处于上行周期" in bob_t0[0]["content"]
        for ht in sc["hidden_turns"]:
            ht_events = [f for f in bob_frames if f["data"].get("turn_index") == ht]
            assert [f["event"] for f in ht_events] == ["user_message", "message_chunk"]
            assert ht_events[1]["data"]["content"] == privacy_mod.PERSONAL_WATCHLIST_TURN_HIDDEN_NOTICE

        # Owner (`alice`) still sees unredacted content
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=alice_app), base_url="http://test"
        ) as client:
            alice_resp = await client.get(f"/api/v1/threads/{tid}/messages/replay")
        assert alice_resp.status_code == 200
        assert sc["private_samples"][0] in alice_resp.text


# ---------------------------------------------------------------------------
# 17. Round 4 Item 1 (Row 3): dalton_coverage runtime privacy + both lock orders
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r4_item1_dalton_coverage_privacy_and_both_lock_orders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Item 1 (Codex Row 3):
    - `dalton_coverage(action="list")` reuses runtime effective privacy verification
      (refuses colleague-readable workspaces even with `is_shared=False`).
    - Serializes with concurrent sharing on `FOR UPDATE OF t` under BOTH lock orders:
      1. Share commits first -> `dalton_coverage(action="list")` is refused with zero roster reads
         and writes NO `personal_watchlist_start_turn`.
      2. Tool acquires `FOR UPDATE` first -> writes `personal_watchlist_start_turn` and reads
         roster inside the same transaction while concurrent share blocks until commit.
    """
    from src.dalton import settings as dalton_settings_mod
    from src.dalton.services import personal_integration_guard as pig_mod
    from src.dalton.tools.coverage_tools import build_coverage_tools

    store = _TransactionalAutospecDbStore()
    monkeypatch.setattr(privacy_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(coverage_db, "get_db_connection", store.connection)
    monkeypatch.setattr(
        dalton_settings_mod,
        "is_dalton_sharing_auth_enabled",
        create_autospec(dalton_settings_mod.is_dalton_sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        pig_mod,
        "is_dalton_sharing_auth_enabled",
        create_autospec(pig_mod.is_dalton_sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        pig_mod,
        "is_colleague_dispatch_enabled",
        create_autospec(pig_mod.is_colleague_dispatch_enabled, return_value=False),
    )
    monkeypatch.setattr(
        dalton_settings_mod,
        "is_coverage_units_enabled",
        create_autospec(dalton_settings_mod.is_coverage_units_enabled, return_value=False),
    )

    store.coverage_rows["alice"] = [
        {
            "user_id": "alice",
            "ticker": "CRWD",
            "name": "CrowdStrike",
            "tier": "core",
            "market": "US",
            "tags": ["secret-cov-tag"],
            "sort_order": 0,
            "is_pinned": False,
            "is_private": False,
            "extra": {},
        }
    ]
    cov_tool = build_coverage_tools(role="chief_of_staff")[0]

    async def _run_list(tid: str, rid: str, turn_idx: int) -> dict[str, Any]:
        cmd = await cov_tool.ainvoke(
            {
                "name": "dalton_coverage",
                "id": f"tc-cov-{turn_idx}",
                "type": "tool_call",
                "args": {"action": "list"},
            },
            config={
                "configurable": {
                    "user_id": "alice",
                    "thread_id": tid,
                    "run_id": rid,
                    "turn_index": turn_idx,
                }
            },
        )
        return json.loads(cmd.update["messages"][0].content)

    # 0. Colleague-readable workspace (`is_shared=False`, `web_access='ro'`) -> refused
    ws_col = str(uuid.uuid4())
    tid_col = store.register_thread(str(uuid.uuid4()), owner_id="alice", workspace_id=ws_col, is_shared=False)
    store.workspace_sharing[ws_col] = {"cos_access": "hidden", "web_access": "ro"}
    store.coverage_select_calls = 0
    res_col = await _run_list(tid_col, str(uuid.uuid4()), 0)
    assert res_col["ok"] is False
    assert res_col["code"] == "private_session_required"
    assert store.coverage_select_calls == 0

    # 1. Order A: Share commits FIRST -> `dalton_coverage(action="list")` sees `is_shared=True` and refuses
    ws_a = str(uuid.uuid4())
    tid_a = store.register_thread(str(uuid.uuid4()), owner_id="alice", workspace_id=ws_a, is_shared=False)
    store.workspace_sharing[ws_a] = {"cos_access": "hidden", "web_access": "hidden"}

    share_locked = asyncio.Event()
    allow_share_commit = asyncio.Event()

    async def _share_first() -> None:
        lk = store._get_lock(f"thread:{tid_a}")
        await lk.acquire()
        try:
            share_locked.set()
            await allow_share_commit.wait()
            store.threads[tid_a]["is_shared"] = True
        finally:
            lk.release()

    share_task_a = asyncio.create_task(_share_first())
    await share_locked.wait()
    store.coverage_select_calls = 0
    tool_task_a = asyncio.create_task(_run_list(tid_a, str(uuid.uuid4()), 1))
    await asyncio.sleep(0.02)
    assert not tool_task_a.done()  # Blocked on FOR UPDATE while share holds lock
    allow_share_commit.set()
    await share_task_a
    res_a = await tool_task_a
    assert res_a["ok"] is False
    assert res_a["code"] == "private_session_required"
    assert store.coverage_select_calls == 0
    assert "personal_watchlist_start_turn" not in store.threads[tid_a]["thread_metadata"]

    # 2. Order B: Tool acquires `FOR UPDATE` FIRST -> blocks concurrent share until tool commits marker + read
    ws_b = str(uuid.uuid4())
    tid_b = store.register_thread(str(uuid.uuid4()), owner_id="alice", workspace_id=ws_b, is_shared=False)
    store.workspace_sharing[ws_b] = {"cos_access": "hidden", "web_access": "hidden"}
    rid_b = str(uuid.uuid4())
    store.responses[rid_b] = {"turn_index": 2, "metadata": {}}

    tool_locked = asyncio.Event()
    allow_tool_finish = asyncio.Event()
    share_observed_start_turn: list[Any] = []

    async def _on_tool_lock(locked_tid: str) -> None:
        if locked_tid == tid_b:
            tool_locked.set()
            await allow_tool_finish.wait()

    store.on_thread_lock_acquired = _on_tool_lock
    try:
        tool_task_b = asyncio.create_task(_run_list(tid_b, rid_b, 2))
        await tool_locked.wait()

        async def _share_second() -> None:
            lk = store._get_lock(f"thread:{tid_b}")
            await lk.acquire()
            try:
                share_observed_start_turn.append(
                    store.threads[tid_b]["thread_metadata"].get("personal_watchlist_start_turn")
                )
                store.threads[tid_b]["is_shared"] = True
            finally:
                lk.release()

        share_task_b = asyncio.create_task(_share_second())
        await asyncio.sleep(0.02)
        assert not share_task_b.done()  # Share blocked while tool holds FOR UPDATE
        allow_tool_finish.set()
        res_b = await tool_task_b
        await share_task_b
    finally:
        store.on_thread_lock_acquired = None

    assert res_b["ok"] is True
    assert res_b["counts"]["core"] == 1
    assert res_b["core"][0]["ticker"] == "CRWD"
    # By the time share acquired the row lock, `personal_watchlist_start_turn=2` was ALREADY committed!
    assert share_observed_start_turn == [2]
    assert store.threads[tid_b]["thread_metadata"]["personal_watchlist_start_turn"] == 2
    assert store.threads[tid_b]["thread_metadata"]["personal_watchlist_turns"] == [2]
    assert store.responses[rid_b]["metadata"]["personal_watchlist_touched"] is True


# ---------------------------------------------------------------------------
# 18. Round 4 Item 3: Atomic cache publish step (zero writes on publish timeout)
# ---------------------------------------------------------------------------
def test_r4_item3_atomic_cache_publish_phase_timeout_zero_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Item 3 (Codex Row 4):
    Directly exercises the cache publish phase (`_cache_put_many` / `evaluate_columns` publish)
    rather than blocking in `_cache_get`:
    1. `_cache_get` completes with zero contention, then `_CUSTOM_COL_CACHE_LOCK` is held past
       deadline right before `_cache_put_many` -> raises `CustomColumnTimeoutError`, 0 entries written.
    2. `_cache_put_many` acquires `_CUSTOM_COL_CACHE_LOCK` BEFORE deadline, then monotonic clock
       crosses deadline DURING eviction (before the single commit decision) -> raises
       `CustomColumnTimeoutError`, strictly 0 entries from the batch written.
    """
    cc_mod._clear_custom_column_cache_for_tests()
    bars = _make_daily_bars(60)
    col = {
        "user_id": "alice",
        "slug": "dd_20",
        "decimals": 2,
        "formula_spec": {"kind": "series_op", "op": "drawdown_from_high", "window_days": 20},
    }

    # --- Case 1: Lock contention specifically at publish phase (AFTER `_cache_get` succeeded) ---
    cache_get_calls = 0
    orig_cache_get = cc_mod._cache_get
    orig_cache_put_many = cc_mod._cache_put_many
    lock_acquired = threading.Event()
    release_lock = threading.Event()
    holder_thread: list[threading.Thread] = []

    def _wrapped_cache_get(cache_key: str, now_m: float) -> float | None:
        nonlocal cache_get_calls
        cache_get_calls += 1
        return orig_cache_get(cache_key, now_m)

    def _wrapped_put_many(
        entries: Any,
        now_m: float | None = None,
        *,
        deadline: float | None = None,
    ) -> None:
        assert cache_get_calls >= 1  # Prove `_cache_get` already completed cleanly

        def _hold_lock() -> None:
            with cc_mod._CUSTOM_COL_CACHE_LOCK:
                lock_acquired.set()
                release_lock.wait(timeout=2.0)

        t = threading.Thread(target=_hold_lock, daemon=True)
        holder_thread.append(t)
        t.start()
        assert lock_acquired.wait(timeout=1.0)
        threading.Timer(0.12, release_lock.set).start()
        return orig_cache_put_many(entries, now_m=now_m, deadline=deadline)

    monkeypatch.setattr(
        cc_mod,
        "_cache_get",
        create_autospec(orig_cache_get, side_effect=_wrapped_cache_get),
    )
    monkeypatch.setattr(
        cc_mod,
        "_cache_put_many",
        create_autospec(orig_cache_put_many, side_effect=_wrapped_put_many),
    )
    try:
        with pytest.raises(cc_mod.CustomColumnTimeoutError):
            cc_mod.CustomColumnEngine.evaluate_columns(
                user_id="alice",
                columns=[col],
                symbols=["NVDA"],
                bars_by_symbol={"NVDA": bars},
                timeout_seconds=0.05,
                use_cache=True,
            )
        assert cache_get_calls == 1
        assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 0
    finally:
        release_lock.set()
        for t in holder_thread:
            t.join(timeout=2.0)

    # --- Case 2: Lock acquired BEFORE deadline, deadline crossed DURING eviction before commit ---
    cc_mod._clear_custom_column_cache_for_tests()
    monkeypatch.setattr(cc_mod, "_cache_put_many", orig_cache_put_many)
    monkeypatch.setattr(cc_mod, "_cache_get", orig_cache_get)

    fake_clock = [100.0]
    orig_monotonic = cc_mod.time.monotonic
    orig_evict = cc_mod._evict_expired_cache_entries_locked

    def _evict_crosses_deadline(now_m: float) -> None:
        orig_evict(now_m)
        # Advance clock past deadline (100.0 + 0.05 = 100.05) during eviction BEFORE commit!
        fake_clock[0] = 100.20

    monkeypatch.setattr(
        cc_mod.time,
        "monotonic",
        create_autospec(orig_monotonic, side_effect=lambda: fake_clock[0]),
    )
    monkeypatch.setattr(
        cc_mod,
        "_evict_expired_cache_entries_locked",
        create_autospec(orig_evict, side_effect=_evict_crosses_deadline),
    )

    with pytest.raises(cc_mod.CustomColumnTimeoutError):
        cc_mod._cache_put_many(
            {"k1": 1.25, "k2": 2.50, "k3": 3.75},
            deadline=100.05,
        )
    # Strictly ZERO entries of the batch were written to the shared cache!
    assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 0


# ---------------------------------------------------------------------------
# 19. Round 4 Item 4: Lossless bar fingerprint refreshes downstream on sub-1e-6 revision
# ---------------------------------------------------------------------------
def test_r4_item4_lossless_bar_fingerprint_sub_6_decimal_revision_refreshes_downstream() -> None:
    """R4 Item 4 (Codex Row 5):
    Revising a historical close from `0.1000001` to `0.1000004` (both identical under `:.6f`)
    must produce a distinct lossless fingerprint and refresh BOTH upstream and downstream
    amplifying custom columns immediately under `use_cache=True`.
    """
    cc_mod._clear_custom_column_cache_for_tests()
    base_dates = [date(2025, 1, 2) + timedelta(days=i) for i in range(40)]

    def _make_penny_bars(rev_close: float) -> list[dict[str, Any]]:
        out = []
        for idx, d in enumerate(base_dates):
            px = rev_close if idx == 20 else 0.1 + idx * 0.001
            out.append({"date": d.isoformat(), "close": px, "high": px * 1.01, "low": px * 0.99, "volume": 1000.0})
        return out

    sym_v1 = _make_penny_bars(0.1000001)
    sym_v2 = _make_penny_bars(0.1000004)
    bench_v1 = _make_penny_bars(0.1000001)
    bench_v2 = _make_penny_bars(0.1000004)

    # Confirm the two revised values collide under naive `:.6f` yet differ under lossless encoding
    assert f"{0.1000001:.6f}" == f"{0.1000004:.6f}"
    assert cc_mod._bars_history_version(sym_v1, symbol="NVDA") != cc_mod._bars_history_version(sym_v2, symbol="NVDA")

    col_up = {
        "user_id": "alice",
        "slug": "sma_dev_30",
        "decimals": 4,
        "formula_spec": {"kind": "series_op", "op": "sma_deviation", "window_days": 30},
    }
    col_down = {
        "user_id": "alice",
        "slug": "amp_dev",
        "decimals": 4,
        "formula_spec": {
            "kind": "binary_op",
            "op": "mul",
            "left": {"kind": "col_ref", "ref": "custom:sma_dev_30"},
            "right": {"kind": "const", "value": 100000.0},
        },
    }
    col_bench_up = {
        "user_id": "alice",
        "slug": "rel_ret_20",
        "decimals": 4,
        "formula_spec": {
            "kind": "series_op",
            "op": "relative_return",
            "window_days": 20,
            "benchmark": "TLT",
        },
    }
    col_bench_down = {
        "user_id": "alice",
        "slug": "amp_rel_ret",
        "decimals": 4,
        "formula_spec": {
            "kind": "binary_op",
            "op": "mul",
            "left": {"kind": "col_ref", "ref": "custom:rel_ret_20"},
            "right": {"kind": "const", "value": 100000.0},
        },
    }

    # 1. Symbol sub-6-decimal revision refreshes downstream `amp_dev`
    out_s1 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_up, col_down],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": sym_v1},
        use_cache=True,
    )["NVDA"]
    ref_s2 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_up, col_down],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": sym_v2},
        use_cache=False,
    )["NVDA"]
    assert ref_s2["amp_dev"] != out_s1["amp_dev"]

    out_s2 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_up, col_down],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": sym_v2},
        use_cache=True,
    )["NVDA"]
    assert out_s2["amp_dev"] == ref_s2["amp_dev"]

    # 2. Benchmark sub-6-decimal revision refreshes downstream `amp_rel_ret`
    # Use window_days=19 so index 20 (`len-20`) is the start anchor of `relative_return`!
    col_bench_up["formula_spec"]["window_days"] = 19
    out_b1 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_bench_up, col_bench_down],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": sym_v1},
        benchmark_bars={"TLT": bench_v1},
        use_cache=True,
    )["NVDA"]
    ref_b2 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_bench_up, col_bench_down],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": sym_v1},
        benchmark_bars={"TLT": bench_v2},
        use_cache=False,
    )["NVDA"]
    assert ref_b2["amp_rel_ret"] != out_b1["amp_rel_ret"]

    out_b2 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_bench_up, col_bench_down],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": sym_v1},
        benchmark_bars={"TLT": bench_v2},
        use_cache=True,
    )["NVDA"]
    assert out_b2["amp_rel_ret"] == ref_b2["amp_rel_ret"]


# ---------------------------------------------------------------------------
# 20. Round 4 Item 5: Custom-column timeout + benchmark warmup -> pending_symbols & short-poll recovery
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r4_item5_timeout_during_benchmark_warmup_populates_pending_and_recovers_on_short_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Item 5 (Codex Row 6):
    - Symbol `NVDA` own 420d bars & snapshot are warm; ONLY external benchmark `TLT` is warming.
    - Simultaneously, `evaluate_custom_columns_async` times out (`CustomColumnTimeoutError`).
    - Response MUST STILL include `NVDA` in `pending_symbols` (independent of `custom_columns_error`),
      so client short-polling triggers; once `TLT` warmup completes, the short poll recovers the
      custom column value and clears `pending_symbols` and `pending_benchmark_symbols`.
    """
    metrics_mod._clear_metrics_cache_for_tests()
    cc_mod._clear_custom_column_cache_for_tests()

    nvda_bars = _make_daily_bars(290, start_price=100.0, drift=0.001, osc=0.02, phase=0.1)
    tlt_bars = _make_daily_bars(290, start_price=92.0, drift=0.0005, osc=0.02, phase=0.9)

    rows = [{"ticker": "NVDA", "name": "NVIDIA", "tier": "core", "is_private": False}]
    monkeypatch.setattr(
        coverage_db,
        "list_coverage_rows",
        create_autospec(coverage_db.list_coverage_rows, return_value=rows),
    )
    monkeypatch.setattr(
        coverage_db,
        "get_earnings_calendar_mirror",
        create_autospec(coverage_db.get_earnings_calendar_mirror, return_value=None),
    )

    # Pre-warm NVDA 420d bars & snapshot so ONLY external benchmark TLT is cold
    ck_nvda = metrics_mod._bars_cache_key(
        "NVDA", provider_name="yfinance", split_adjusted=True, min_calendar_days=420
    )
    await metrics_mod._write_bars_to_cache(ck_nvda, nvda_bars)
    metrics_mod._SNAPSHOT_CACHE["NVDA"] = (
        time.monotonic(),
        {"symbol": "NVDA", "price": nvda_bars[-1]["close"], "previous_close": nvda_bars[-2]["close"], "currency": "USD"},
    )

    warmup_gate = asyncio.Event()
    mkt_prov = create_autospec(MarketDataProvider, instance=True)

    async def _daily_gated(
        symbol: str,
        from_date: str | None = None,
        to_date: str | None = None,
        is_index: bool = False,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        _ = (from_date, to_date, is_index, user_id)
        await warmup_gate.wait()
        return tlt_bars if symbol == "TLT" else nvda_bars

    mkt_prov.get_daily.side_effect = _daily_gated
    mkt_prov.get_snapshots.return_value = []
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_provider_and_key",
        create_autospec(
            metrics_mod._resolve_provider_and_key,
            return_value=(mkt_prov, "yfinance", True),
        ),
    )
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_financial_provider",
        create_autospec(
            metrics_mod._resolve_financial_provider,
            return_value=FinancialDataProvider(financial=None),
        ),
    )

    bench_col = {
        "column_id": str(uuid.uuid4()),
        "user_id": "u_timeout_bench",
        "slug": "corr_tlt_60",
        "label": "TLT 60日相关性",
        "format_type": "number",
        "decimals": 2,
        "formula_spec": {
            "kind": "series_op",
            "op": "rolling_corr",
            "window_days": 60,
            "benchmark": "TLT",
        },
    }
    monkeypatch.setattr(
        metrics_mod,
        "list_custom_columns",
        create_autospec(metrics_mod.list_custom_columns, return_value=[bench_col]),
    )

    orig_eval_async = metrics_mod.evaluate_custom_columns_async
    call_count = 0

    async def _timeout_first_then_real(*args: Any, **kwargs: Any) -> dict[str, dict[str, float | None]]:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise cc_mod.CustomColumnTimeoutError()
        return await orig_eval_async(*args, **kwargs)

    monkeypatch.setattr(
        metrics_mod,
        "evaluate_custom_columns_async",
        create_autospec(orig_eval_async, side_effect=_timeout_first_then_real),
    )

    svc = metrics_mod.WatchlistMetricsService()

    # 1. First poll: custom columns time out WHILE external benchmark `TLT` is warming
    res_timeout = await svc.get_metrics_for_user(
        "u_timeout_bench", wait_for_cold=False, include_valuation=False
    )
    assert res_timeout["ok"] is True
    assert res_timeout["custom_columns_error"] is not None
    assert res_timeout["pending_benchmark_symbols"] == ["TLT"]
    assert res_timeout["pending_symbols"] == ["NVDA"]
    assert res_timeout["items"]["NVDA"]["custom_columns"]["corr_tlt_60"] is None

    # 2. Benchmark finishes warming in background
    warmup_gate.set()
    inflight = list(metrics_mod._INFLIGHT_BARS.values())
    if inflight:
        await asyncio.gather(*inflight)

    # 3. Short-interval subset poll for `res_timeout["pending_symbols"]` recovers the column value!
    res_recovered = await svc.get_metrics_for_user(
        "u_timeout_bench",
        symbols=res_timeout["pending_symbols"],
        wait_for_cold=False,
        include_valuation=False,
    )
    assert res_recovered["ok"] is True
    assert res_recovered["custom_columns_error"] is None
    assert res_recovered["pending_symbols"] == []
    assert res_recovered["pending_benchmark_symbols"] == []
    assert isinstance(res_recovered["items"]["NVDA"]["custom_columns"]["corr_tlt_60"], float)
    metrics_mod._clear_metrics_cache_for_tests()
    cc_mod._clear_custom_column_cache_for_tests()


# ---------------------------------------------------------------------------
# 21. Round 5 Item 1 (Codex Row 2): Fork inherits persisted private watchlist
#     start turn clipped by cut; all 3 replays read the fork's persisted marker
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r5_item1_fork_inherits_persisted_watchlist_start_turn_and_three_replays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5 Item 1 (Codex Row 2):
    - Creating a fork persists `personal_watchlist_start_turn` clipped to the cut boundary:
      1. Cut at/after source's start turn (`ThroughTurn(1)` when source start=1):
         fork persists `personal_watchlist_start_turn=1`. Even when pagination returns ONLY
         the fork's own turns (no borrowed ancestor part on the page), all 3 replays
         (public rich, public no-files, colleague normal) hide the fork's turns and leak zero
         private watchlist data.
      2. Cut strictly before source's start turn (`ThroughTurn(1)` and `BeforeTurn(2)` when
         source start=2): fork persists NO `personal_watchlist_start_turn`. All 3 replays show
         both the borrowed turns (0..1) and the fork's own turn (2) without false redaction,
         even though the borrowed source thread has `personal_watchlist_start_turn=2` and
         `responses_by_turn[2].metadata.personal_watchlist_touched=True`.
    """
    import httpx

    from src.dalton import settings as dalton_settings_mod
    from src.dalton import share_media as share_media_mod
    from src.dalton import share_redaction as dalton_share_mod
    from src.dalton import sharing as dalton_sharing_mod
    from src.dalton.services import purge_fence as purge_fence_mod
    from src.server.app import public as public_app
    from src.server.app import threads as threads_pkg
    from src.server.app.threads import messaging as messaging_mod
    from src.server.database import thread_fork
    from src.server.database.conversation import threads_read
    from src.server.database.conversation.replay_rows import ThreadRows
    from src.server.services import writer_guard
    from src.server.services.forks import materialize as fork_materialize
    from src.server.services.forks import service as fork_service
    from src.server.services.forks.model import (
        BeforeTurn,
        ForkRequest,
        ThroughTurn,
    )
    from src.server.services.forks.snapshot import Snapshot
    from src.server.services.history import replay as replay_mod
    from src.server.services.history.replay import line_of
    from src.server.services.history.replay import borrowed as borrowed_mod
    from src.server.services.history.replay.borrowed import PagePart, ThreadPage
    from src.server.services.shared_workspaces import access as sw_access
    from src.server.utils.api import get_current_user_id

    store = _TransactionalAutospecDbStore()
    ws_id = str(uuid.uuid4())

    # Source A: touched watchlist at turn 1
    src_a_tid = store.register_thread(
        str(uuid.uuid4()),
        owner_id="alice",
        workspace_id=ws_id,
        thread_metadata={
            "personal_watchlist_start_turn": 1,
            "personal_watchlist_turns": [1],
        },
    )
    # Source B: touched watchlist at turn 2 (AFTER a ThroughTurn(1) / BeforeTurn(2) cut!)
    src_b_tid = store.register_thread(
        str(uuid.uuid4()),
        owner_id="alice",
        workspace_id=ws_id,
        thread_metadata={
            "personal_watchlist_start_turn": 2,
            "personal_watchlist_turns": [2],
        },
    )
    store.responses[str(uuid.uuid4())] = {
        "thread_id": src_b_tid,
        "turn_index": 2,
        "metadata": {"personal_watchlist_touched": True},
    }

    created_threads: dict[str, dict[str, Any]] = {}

    async def _capture_create_thread(
        *,
        conversation_thread_id: str,
        workspace_id: str,
        metadata: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> None:
        created_threads[conversation_thread_id] = {
            "conversation_thread_id": conversation_thread_id,
            "workspace_id": workspace_id,
            "metadata": dict(metadata or {}),
        }

    def _auth_meta_for(tid: str) -> dict[str, Any]:
        return {
            "conversation_thread_id": tid,
            "workspace_id": ws_id,
            "user_id": "alice",
            "workspace_owner_id": "alice",
            "title": "Source Thread",
            "msg_type": "ptc",
        }

    monkeypatch.setattr(fork_service, "get_db_connection", store.connection)
    monkeypatch.setattr(
        threads_read,
        "get_thread_auth_meta",
        create_autospec(
            threads_read.get_thread_auth_meta,
            side_effect=lambda tid, conn=None: _auth_meta_for(str(tid)),
        ),
    )
    monkeypatch.setattr(
        threads_read,
        "read_thread_subagents_allowed",
        create_autospec(threads_read.read_thread_subagents_allowed, return_value=True),
    )
    monkeypatch.setattr(
        fork_service,
        "thread_access",
        create_autospec(fork_service.thread_access, return_value=None),
    )
    monkeypatch.setattr(
        sw_access,
        "thread_access",
        create_autospec(sw_access.thread_access, return_value=None),
    )
    monkeypatch.setattr(
        purge_fence_mod,
        "read_expected_purge_generation",
        create_autospec(purge_fence_mod.read_expected_purge_generation, return_value=0),
    )
    monkeypatch.setattr(
        purge_fence_mod,
        "assert_fork_source_not_purging_tx",
        create_autospec(purge_fence_mod.assert_fork_source_not_purging_tx, return_value=None),
    )
    monkeypatch.setattr(
        purge_fence_mod,
        "copy_personal_integration_state_for_fork_tx",
        create_autospec(
            purge_fence_mod.copy_personal_integration_state_for_fork_tx, return_value=None
        ),
    )
    monkeypatch.setattr(
        writer_guard,
        "guard_enabled",
        create_autospec(writer_guard.guard_enabled, return_value=True),
    )
    monkeypatch.setattr(
        fork_service,
        "_hold_source",
        create_autospec(fork_service._hold_source, return_value=None),
    )
    monkeypatch.setattr(
        thread_fork,
        "check_source",
        create_autospec(thread_fork.check_source, return_value=None),
    )
    monkeypatch.setattr(
        fork_service,
        "_write_checkpoints",
        create_autospec(fork_service._write_checkpoints, return_value=None),
    )
    monkeypatch.setattr(
        fork_service,
        "create_thread",
        create_autospec(fork_service.create_thread, side_effect=_capture_create_thread),
    )
    monkeypatch.setattr(
        thread_fork,
        "write_tasks",
        create_autospec(thread_fork.write_tasks, return_value=None),
    )
    monkeypatch.setattr(
        thread_fork,
        "finish_thread",
        create_autospec(thread_fork.finish_thread, return_value=None),
    )
    monkeypatch.setattr(
        thread_fork,
        "hold_thread_row",
        create_autospec(thread_fork.hold_thread_row, return_value=None),
    )
    monkeypatch.setattr(
        fork_materialize,
        "read_cut",
        create_autospec(fork_materialize.read_cut, return_value=None),
    )

    orig_take_snapshot = fork_service.take_snapshot
    orig_plan = fork_service._plan

    async def _run_fork(source_tid: str, cut: Any, kept_turns: tuple[int, ...]) -> tuple[str, dict[str, Any]]:
        snap = Snapshot(
            source_thread_id=source_tid,
            checkpoint_id="cp-cut",
            turn_indexes=kept_turns,
            read_through=max(kept_turns, default=0),
            run_horizon=len(kept_turns),
            tip_read="cp-cut",
            prefill=None,
        )
        plan = thread_fork.LedgerPlan(
            source_thread_id=source_tid,
            response_id=str(uuid.uuid4()),
        )
        monkeypatch.setattr(
            fork_service,
            "take_snapshot",
            create_autospec(orig_take_snapshot, return_value=snap),
        )
        monkeypatch.setattr(
            fork_service,
            "_plan",
            create_autospec(orig_plan, return_value=plan),
        )
        res = await fork_service.fork_thread(
            ForkRequest(source_thread_id=source_tid, cut=cut, user_id="alice", platform="web")
        )
        return res.thread_id, created_threads[res.thread_id]["metadata"]

    # 1. Fork A at ThroughTurn(1) (cut >= source start_turn 1) -> inherits & persists start_turn=1
    fork_a_tid, fork_a_meta = await _run_fork(src_a_tid, ThroughTurn(1), (0, 1))
    assert fork_a_meta["personal_watchlist_start_turn"] == 1
    assert fork_a_meta["personal_watchlist_turns"] == [1]

    # 2. Fork B1 at ThroughTurn(1) and Fork B2 at BeforeTurn(2) (both cut BEFORE source start_turn 2)
    fork_b1_tid, fork_b1_meta = await _run_fork(src_b_tid, ThroughTurn(1), (0, 1))
    assert "personal_watchlist_start_turn" not in fork_b1_meta
    assert "personal_watchlist_turns" not in fork_b1_meta

    fork_b2_tid, fork_b2_meta = await _run_fork(src_b_tid, BeforeTurn(2), (0, 1))
    assert "personal_watchlist_start_turn" not in fork_b2_meta
    assert "personal_watchlist_turns" not in fork_b2_meta

    # --- Wire all 3 replay endpoints and verify BOTH scenarios ---
    monkeypatch.setattr(
        replay_mod,
        "finish_lines",
        create_autospec(replay_mod.finish_lines, return_value=None),
    )
    monkeypatch.setattr(
        share_media_mod,
        "resolve_thread_media_bindings",
        create_autospec(share_media_mod.resolve_thread_media_bindings, return_value=None),
    )
    monkeypatch.setattr(
        dalton_settings_mod,
        "is_dalton_multiuser_auth_enabled",
        create_autospec(dalton_settings_mod.is_dalton_multiuser_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing_mod,
        "require_thread_access",
        create_autospec(dalton_sharing_mod.require_thread_access, return_value=None),
    )

    async def _passthrough_media(
        request: Any,
        rows_arg: Any,
        lines_arg: Any,
        *,
        thread_id: str,
        viewer_id: str,
        page: Any = None,
    ):
        _ = (request, rows_arg, thread_id, viewer_id, page)
        return lines_arg, []

    monkeypatch.setattr(
        share_media_mod,
        "prepare_owner_replay_media",
        create_autospec(share_media_mod.prepare_owner_replay_media, side_effect=_passthrough_media),
    )

    public_app_inst = create_test_app(public_app.router)
    bob_app_inst = create_test_app(threads_pkg.router)
    bob_app_inst.dependency_overrides[get_current_user_id] = lambda: "bob"

    orig_get_shared = public_app.get_shared_thread
    orig_get_replay_pub = public_app.get_replay_thread_data
    orig_get_replay_msg = messaging_mod.get_replay_thread_data
    orig_resolve_eff = dalton_share_mod.resolve_effective_share_permissions
    orig_read_thread_page = borrowed_mod.read_thread_page
    orig_load_threads_red = dalton_share_mod._load_threads_for_redaction
    orig_resolve_borrowed_perm = dalton_share_mod._resolve_borrowed_source_permissions

    # === Scenario 1: Pagination returns ONLY Fork A's own turns (turns 2 & 3, NO borrowed ancestor part) ===
    fork_a_own_lines = [
        line_of({"event": "user_message", "data": {"turn_index": 2, "content": "接着说说刚才名单里的标的", "metadata": {}}}),
        line_of({
            "event": "message_chunk",
            "data": {
                "turn_index": 2,
                "agent": "main",
                "id": "fa-2",
                "role": "assistant",
                "content_type": "text",
                "content": "你个人名单里的 NVDA 属于核心档，带标签 secret-fork-tag。",
                "finish_reason": "stop",
            },
        }),
        line_of({"event": "user_message", "data": {"turn_index": 3, "content": "还有别的补充吗？", "metadata": {}}}),
        line_of({
            "event": "message_chunk",
            "data": {
                "turn_index": 3,
                "agent": "main",
                "id": "fa-3",
                "role": "assistant",
                "content_type": "text",
                "content": "TSM 同样在你的观察名单里。",
                "finish_reason": "stop",
            },
        }),
    ]
    fork_a_rows = ThreadRows(
        thread_id=fork_a_tid,
        owner_id="alice",
        workspace_owner_id="alice",
        thread={
            "conversation_thread_id": fork_a_tid,
            "workspace_id": ws_id,
            "latest_run_id": None,
            "fork": fork_a_meta["fork"],
            "personal_watchlist_start_turn": fork_a_meta["personal_watchlist_start_turn"],
            "personal_watchlist_turns": fork_a_meta["personal_watchlist_turns"],
        },
        queries=[],
        responses_by_turn={2: {"status": "completed"}, 3: {"status": "completed"}},
        usages=[],
        provenance=[],
        run_facts=[],
        open_runs={},
    )
    # Page has ONLY fork A's own part (has_more=True, ZERO borrowed ancestor parts!)
    fork_a_own_only_page = ThreadPage(
        parts=[PagePart(thread_id=fork_a_tid, owner_id="alice", lines=list(fork_a_own_lines), rows=fork_a_rows)],
        divider=None,
        first_turn_index=2,
        has_more=True,
        source="checkpoint",
    )

    monkeypatch.setattr(
        borrowed_mod,
        "read_thread_page",
        create_autospec(orig_read_thread_page, return_value=fork_a_own_only_page),
    )
    monkeypatch.setattr(
        public_app,
        "get_replay_thread_data",
        create_autospec(orig_get_replay_pub, return_value=fork_a_rows),
    )
    monkeypatch.setattr(
        messaging_mod,
        "get_replay_thread_data",
        create_autospec(orig_get_replay_msg, return_value=fork_a_rows),
    )

    for allow_files in (True, False):
        thread_stub = {
            "conversation_thread_id": fork_a_tid,
            "workspace_id": ws_id,
            "user_id": "alice",
            "is_shared": True,
            "share_permissions": {"allow_files": allow_files, "allow_download": False},
            "metadata": dict(fork_a_meta),
        }
        monkeypatch.setattr(
            public_app,
            "get_shared_thread",
            create_autospec(orig_get_shared, return_value=thread_stub),
        )
        monkeypatch.setattr(
            dalton_share_mod,
            "resolve_effective_share_permissions",
            create_autospec(
                orig_resolve_eff,
                return_value=dalton_share_mod.EffectiveSharePermissions(
                    allow_files=allow_files, allow_download=False
                ),
            ),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=public_app_inst), base_url="http://test"
        ) as client:
            resp = await client.get(f"/api/v1/public/shared/tok-fork-a-{allow_files}/replay")
        assert resp.status_code == 200
        assert "NVDA" not in resp.text
        assert "TSM" not in resp.text
        assert "secret-fork-tag" not in resp.text
        frames = _parse_sse_frames(resp.text)
        for ti in (2, 3):
            chunks = [
                f["data"]["content"]
                for f in frames
                if f["event"] == "message_chunk" and f["data"].get("turn_index") == ti
            ]
            assert chunks == [privacy_mod.PERSONAL_WATCHLIST_TURN_HIDDEN_NOTICE]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=bob_app_inst), base_url="http://test"
    ) as client:
        bob_resp_a = await client.get(f"/api/v1/threads/{fork_a_tid}/messages/replay")
    assert bob_resp_a.status_code == 200
    assert "NVDA" not in bob_resp_a.text
    assert "TSM" not in bob_resp_a.text
    assert "secret-fork-tag" not in bob_resp_a.text
    bob_frames_a = _parse_sse_frames(bob_resp_a.text)
    for ti in (2, 3):
        chunks = [
            f["data"]["content"]
            for f in bob_frames_a
            if f["event"] == "message_chunk" and f["data"].get("turn_index") == ti
        ]
        assert chunks == [privacy_mod.PERSONAL_WATCHLIST_TURN_HIDDEN_NOTICE]

    # === Scenario 2: Fork B1 cut BEFORE source B's start turn (cut=1 < source start=2) ===
    # Borrowed source rows carry source B's POST-CUT start_turn=2 and responses_by_turn[2] touched=True!
    src_b_rows = ThreadRows(
        thread_id=src_b_tid,
        owner_id="alice",
        workspace_owner_id="alice",
        thread={
            "conversation_thread_id": src_b_tid,
            "workspace_id": ws_id,
            "latest_run_id": None,
            "personal_watchlist_start_turn": 2,
            "personal_watchlist_turns": [2],
        },
        queries=[],
        responses_by_turn={
            0: {"status": "completed"},
            1: {"status": "completed"},
            2: {"status": "completed", "metadata": {"personal_watchlist_touched": True}},
        },
        usages=[],
        provenance=[],
        run_facts=[],
        open_runs={},
    )
    src_b_borrowed_lines = [
        line_of({"event": "user_message", "data": {"turn_index": 0, "content": "公开问题0", "metadata": {}}}),
        line_of({
            "event": "message_chunk",
            "data": {
                "turn_index": 0,
                "agent": "main",
                "id": "sb-0",
                "role": "assistant",
                "content_type": "text",
                "content": "借用公开回答零",
                "finish_reason": "stop",
            },
        }),
        line_of({"event": "user_message", "data": {"turn_index": 1, "content": "公开问题1", "metadata": {}}}),
        line_of({
            "event": "message_chunk",
            "data": {
                "turn_index": 1,
                "agent": "main",
                "id": "sb-1",
                "role": "assistant",
                "content_type": "text",
                "content": "借用公开回答一",
                "finish_reason": "stop",
            },
        }),
    ]
    fork_b1_own_lines = [
        line_of({"event": "user_message", "data": {"turn_index": 2, "content": "在分叉里问公开宏观问题", "metadata": {}}}),
        line_of({
            "event": "message_chunk",
            "data": {
                "turn_index": 2,
                "agent": "main",
                "id": "fb-2",
                "role": "assistant",
                "content_type": "text",
                "content": "分叉公开分析结论：全球算力投资持续扩张。",
                "finish_reason": "stop",
            },
        }),
    ]
    fork_b1_rows = ThreadRows(
        thread_id=fork_b1_tid,
        owner_id="alice",
        workspace_owner_id="alice",
        thread={
            "conversation_thread_id": fork_b1_tid,
            "workspace_id": ws_id,
            "latest_run_id": None,
            "fork": fork_b1_meta["fork"],
            "personal_watchlist_start_turn": None,
            "personal_watchlist_turns": None,
        },
        queries=[],
        responses_by_turn={2: {"status": "completed"}},
        usages=[],
        provenance=[],
        run_facts=[],
        open_runs={},
    )
    fork_b1_page = ThreadPage(
        parts=[
            PagePart(thread_id=src_b_tid, owner_id="alice", lines=list(src_b_borrowed_lines), rows=src_b_rows),
            PagePart(thread_id=fork_b1_tid, owner_id="alice", lines=list(fork_b1_own_lines), rows=fork_b1_rows),
        ],
        divider=None,
        first_turn_index=0,
        has_more=False,
        source="checkpoint",
    )

    monkeypatch.setattr(
        borrowed_mod,
        "read_thread_page",
        create_autospec(orig_read_thread_page, return_value=fork_b1_page),
    )
    monkeypatch.setattr(
        public_app,
        "get_replay_thread_data",
        create_autospec(orig_get_replay_pub, return_value=fork_b1_rows),
    )
    monkeypatch.setattr(
        messaging_mod,
        "get_replay_thread_data",
        create_autospec(orig_get_replay_msg, return_value=fork_b1_rows),
    )
    monkeypatch.setattr(
        dalton_share_mod,
        "_load_threads_for_redaction",
        create_autospec(
            orig_load_threads_red,
            return_value={
                src_b_tid: {
                    "conversation_thread_id": src_b_tid,
                    "workspace_id": ws_id,
                    "workspace_status": "active",
                    "owner_user_id": "alice",
                    "metadata": {
                        "personal_watchlist_start_turn": 2,
                        "personal_watchlist_turns": [2],
                    },
                }
            },
        ),
    )

    for allow_files in (True, False):
        eff_perm = dalton_share_mod.EffectiveSharePermissions(
            allow_files=allow_files, allow_download=False
        )
        thread_stub = {
            "conversation_thread_id": fork_b1_tid,
            "workspace_id": ws_id,
            "user_id": "alice",
            "is_shared": True,
            "share_permissions": {"allow_files": allow_files, "allow_download": False},
            "metadata": dict(fork_b1_meta),
        }
        monkeypatch.setattr(
            public_app,
            "get_shared_thread",
            create_autospec(orig_get_shared, return_value=thread_stub),
        )
        monkeypatch.setattr(
            dalton_share_mod,
            "resolve_effective_share_permissions",
            create_autospec(orig_resolve_eff, return_value=eff_perm),
        )
        monkeypatch.setattr(
            dalton_share_mod,
            "_resolve_borrowed_source_permissions",
            create_autospec(orig_resolve_borrowed_perm, return_value=eff_perm),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=public_app_inst), base_url="http://test"
        ) as client:
            resp = await client.get(f"/api/v1/public/shared/tok-fork-b-{allow_files}/replay")
        assert resp.status_code == 200
        assert privacy_mod.PERSONAL_WATCHLIST_TURN_HIDDEN_NOTICE not in resp.text
        assert "借用公开回答零" in resp.text
        assert "借用公开回答一" in resp.text
        assert "分叉公开分析结论：全球算力投资持续扩张。" in resp.text

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=bob_app_inst), base_url="http://test"
    ) as client:
        bob_resp_b = await client.get(f"/api/v1/threads/{fork_b1_tid}/messages/replay")
    assert bob_resp_b.status_code == 200
    assert privacy_mod.PERSONAL_WATCHLIST_TURN_HIDDEN_NOTICE not in bob_resp_b.text
    assert "借用公开回答零" in bob_resp_b.text
    assert "借用公开回答一" in bob_resp_b.text
    assert "分叉公开分析结论：全球算力投资持续扩张。" in bob_resp_b.text


# ---------------------------------------------------------------------------
# 22. Round 5 Item 2 (Codex Row 5): No tool-name inference for private start
#     turn — `preview_group` and denied calls keep replies visible after share
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r5_item2_no_tool_name_inference_preview_group_and_denied_tool_visible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5 Item 2 (Codex Row 5):
    - Private start turn comes ONLY from server-persisted records, never inferred from tool names.
    - Case A: Private session runs `dalton_coverage(action="preview_group")` (public screener only,
      never reads personal roster) -> no `personal_watchlist_start_turn` persisted -> after sharing,
      all 3 replays keep the assistant reply visible (not replaced by hidden notice).
    - Case B: Watchlist tool call is refused (`private_session_required`) -> no start turn persisted
      -> all 3 replays keep the assistant reply visible.
    """
    import httpx

    from src.dalton import settings as dalton_settings_mod
    from src.dalton import share_media as share_media_mod
    from src.dalton import share_redaction as dalton_share_mod
    from src.dalton import sharing as dalton_sharing_mod
    from src.dalton.tools import coverage_tools as cov_tools_mod
    from src.server.app import public as public_app
    from src.server.app import threads as threads_pkg
    from src.server.app.threads import messaging as messaging_mod
    from src.server.database.conversation.replay_rows import ThreadRows
    from src.server.services.history import replay as replay_mod
    from src.server.services.history.replay import ReplayPage, line_of
    from src.server.services.history.replay import borrowed as borrowed_mod
    from src.server.services.history.replay.borrowed import PagePart, ThreadPage
    from src.server.utils.api import get_current_user_id

    store = _TransactionalAutospecDbStore()
    monkeypatch.setattr(privacy_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(coverage_db, "get_db_connection", store.connection)

    ws_id = str(uuid.uuid4())
    tid_preview = store.register_thread(
        str(uuid.uuid4()), owner_id="alice", workspace_id=ws_id, is_shared=False
    )
    tid_denied = store.register_thread(
        str(uuid.uuid4()), owner_id="alice", workspace_id=ws_id, is_shared=True
    )

    monkeypatch.setattr(
        cov_tools_mod,
        "preview_coverage_group",
        create_autospec(
            cov_tools_mod.preview_coverage_group,
            return_value={
                "label": "美股半导体",
                "companies": [{"ticker": "AMD", "name": "AMD"}, {"ticker": "AVGO", "name": "Broadcom"}],
                "matched_count": 2,
            },
        ),
    )

    cov_tool = cov_tools_mod.build_coverage_tools(role="chief_of_staff")[0]
    wl_tools = {t.name: t for t in wl_tools_mod.build_watchlist_tools()}

    # Case A: Execute real `dalton_coverage(action="preview_group")` in a private thread
    preview_cmd = await cov_tool.ainvoke(
        {
            "name": "dalton_coverage",
            "id": "tc-preview-1",
            "type": "tool_call",
            "args": {"action": "preview_group", "label": "美股半导体", "criteria": {"sector": "Semiconductors"}},
        },
        config={"configurable": {"user_id": "alice", "thread_id": tid_preview, "turn_index": 0}},
    )
    preview_payload = json.loads(preview_cmd.update["messages"][0].content)
    assert preview_payload["success"] is True
    assert preview_payload["matched_count"] == 2
    assert "personal_watchlist_start_turn" not in store.threads[tid_preview]["thread_metadata"]
    assert "personal_watchlist_turns" not in store.threads[tid_preview]["thread_metadata"]

    # Case B: Execute real tools on a shared thread -> both refused, zero start turn persisted
    denied_cov_cmd = await cov_tool.ainvoke(
        {
            "name": "dalton_coverage",
            "id": "tc-denied-cov",
            "type": "tool_call",
            "args": {"action": "list"},
        },
        config={"configurable": {"user_id": "alice", "thread_id": tid_denied, "turn_index": 0}},
    )
    denied_cov_payload = json.loads(denied_cov_cmd.update["messages"][0].content)
    assert denied_cov_payload["ok"] is False
    assert denied_cov_payload["code"] == "private_session_required"

    denied_wl_res = json.loads(
        await wl_tools["watchlist_query_metrics"].ainvoke(
            {"tier": "all"},
            config={"configurable": {"user_id": "alice", "thread_id": tid_denied, "turn_index": 1}},
        )
    )
    assert denied_wl_res["ok"] is False
    assert denied_wl_res["code"] == "private_session_required"
    assert "personal_watchlist_start_turn" not in store.threads[tid_denied]["thread_metadata"]

    # Wire 3 replay endpoints
    monkeypatch.setattr(
        replay_mod,
        "finish_lines",
        create_autospec(replay_mod.finish_lines, return_value=None),
    )
    monkeypatch.setattr(
        share_media_mod,
        "resolve_thread_media_bindings",
        create_autospec(share_media_mod.resolve_thread_media_bindings, return_value=None),
    )
    monkeypatch.setattr(
        dalton_settings_mod,
        "is_dalton_multiuser_auth_enabled",
        create_autospec(dalton_settings_mod.is_dalton_multiuser_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing_mod,
        "require_thread_access",
        create_autospec(dalton_sharing_mod.require_thread_access, return_value=None),
    )

    async def _passthrough_media(
        request: Any,
        rows_arg: Any,
        lines_arg: Any,
        *,
        thread_id: str,
        viewer_id: str,
        page: Any = None,
    ):
        _ = (request, rows_arg, thread_id, viewer_id, page)
        return lines_arg, []

    monkeypatch.setattr(
        share_media_mod,
        "prepare_owner_replay_media",
        create_autospec(share_media_mod.prepare_owner_replay_media, side_effect=_passthrough_media),
    )

    pub_app = create_test_app(public_app.router)
    bob_app = create_test_app(threads_pkg.router)
    bob_app.dependency_overrides[get_current_user_id] = lambda: "bob"

    orig_get_shared = public_app.get_shared_thread
    orig_get_replay_pub = public_app.get_replay_thread_data
    orig_get_replay_msg = messaging_mod.get_replay_thread_data
    orig_read_replay_page = replay_mod.read_replay_page
    orig_read_strict = dalton_share_mod.read_strict_public_replay_page
    orig_read_thread_page = borrowed_mod.read_thread_page
    orig_resolve_eff = dalton_share_mod.resolve_effective_share_permissions

    cases = [
        (
            "preview_group",
            tid_preview,
            [
                line_of({"event": "user_message", "data": {"turn_index": 0, "content": "预览美股半导体规则组", "metadata": {}}}),
                line_of({
                    "event": "tool_calls",
                    "data": {
                        "turn_index": 0,
                        "agent": "main",
                        "id": "ai-prev-tc",
                        "tool_calls": [
                            {
                                "id": "tc-preview-1",
                                "name": "dalton_coverage",
                                "args": {"action": "preview_group", "label": "美股半导体"},
                            }
                        ],
                    },
                }),
                line_of({
                    "event": "tool_call_result",
                    "data": {
                        "turn_index": 0,
                        "agent": "main",
                        "tool_call_id": "tc-preview-1",
                        "content": json.dumps(preview_payload, ensure_ascii=False),
                    },
                }),
                line_of({
                    "event": "message_chunk",
                    "data": {
                        "turn_index": 0,
                        "agent": "main",
                        "id": "ai-prev-txt",
                        "role": "assistant",
                        "content_type": "text",
                        "content": "公开规则组预览命中 2 只半导体标的：AMD 与 AVGO。",
                        "finish_reason": "stop",
                    },
                }),
            ],
            "公开规则组预览命中 2 只半导体标的：AMD 与 AVGO。",
        ),
        (
            "denied_tools",
            tid_denied,
            [
                line_of({"event": "user_message", "data": {"turn_index": 0, "content": "看看我的名单", "metadata": {}}}),
                line_of({
                    "event": "tool_calls",
                    "data": {
                        "turn_index": 0,
                        "agent": "main",
                        "id": "ai-den-tc",
                        "tool_calls": [
                            {"id": "tc-denied-cov", "name": "dalton_coverage", "args": {"action": "list"}},
                            {"id": "tc-denied-wl", "name": "watchlist_query_metrics", "args": {"tier": "all"}},
                        ],
                    },
                }),
                line_of({
                    "event": "tool_call_result",
                    "data": {
                        "turn_index": 0,
                        "agent": "main",
                        "tool_call_id": "tc-denied-cov",
                        "content": json.dumps(denied_cov_payload, ensure_ascii=False),
                    },
                }),
                line_of({
                    "event": "tool_call_result",
                    "data": {
                        "turn_index": 0,
                        "agent": "main",
                        "tool_call_id": "tc-denied-wl",
                        "content": json.dumps(denied_wl_res, ensure_ascii=False),
                    },
                }),
                line_of({
                    "event": "message_chunk",
                    "data": {
                        "turn_index": 0,
                        "agent": "main",
                        "id": "ai-den-txt",
                        "role": "assistant",
                        "content_type": "text",
                        "content": "当前共享会话不可读取个人名单，以下仅基于公开数据回答。",
                        "finish_reason": "stop",
                    },
                }),
            ],
            "当前共享会话不可读取个人名单，以下仅基于公开数据回答。",
        ),
    ]

    for name, tid_case, lines_case, expected_visible in cases:
        rows_case = ThreadRows(
            thread_id=tid_case,
            owner_id="alice",
            workspace_owner_id="alice",
            thread={
                "conversation_thread_id": tid_case,
                "workspace_id": ws_id,
                "latest_run_id": None,
                "personal_watchlist_start_turn": None,
                "personal_watchlist_turns": None,
            },
            queries=[],
            responses_by_turn={0: {"status": "completed"}},
            usages=[],
            provenance=[],
            run_facts=[],
            open_runs={},
        )
        r_page = ReplayPage(
            lines=list(lines_case),
            turns=1,
            first_turn_index=0,
            has_more=False,
        )
        t_page = ThreadPage(
            parts=[PagePart(thread_id=tid_case, owner_id="alice", lines=list(lines_case), rows=rows_case)],
            divider=None,
            first_turn_index=0,
            has_more=False,
            source="checkpoint",
        )
        monkeypatch.setattr(
            public_app,
            "get_replay_thread_data",
            create_autospec(orig_get_replay_pub, return_value=rows_case),
        )
        monkeypatch.setattr(
            messaging_mod,
            "get_replay_thread_data",
            create_autospec(orig_get_replay_msg, return_value=rows_case),
        )
        monkeypatch.setattr(
            replay_mod,
            "read_replay_page",
            create_autospec(orig_read_replay_page, return_value=(r_page, "checkpoint")),
        )
        monkeypatch.setattr(
            dalton_share_mod,
            "read_strict_public_replay_page",
            create_autospec(orig_read_strict, return_value=(r_page, None)),
        )
        monkeypatch.setattr(
            borrowed_mod,
            "read_thread_page",
            create_autospec(orig_read_thread_page, return_value=t_page),
        )

        # 1 & 2: Public rich replay + Public no-files replay
        for allow_files in (True, False):
            monkeypatch.setattr(
                public_app,
                "get_shared_thread",
                create_autospec(
                    orig_get_shared,
                    return_value={
                        "conversation_thread_id": tid_case,
                        "workspace_id": ws_id,
                        "user_id": "alice",
                        "is_shared": True,
                        "share_permissions": {"allow_files": allow_files, "allow_download": False},
                        "metadata": {},
                    },
                ),
            )
            monkeypatch.setattr(
                dalton_share_mod,
                "resolve_effective_share_permissions",
                create_autospec(
                    orig_resolve_eff,
                    return_value=dalton_share_mod.EffectiveSharePermissions(
                        allow_files=allow_files, allow_download=False
                    ),
                ),
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=pub_app), base_url="http://test"
            ) as client:
                resp = await client.get(f"/api/v1/public/shared/tok-{name}-{allow_files}/replay")
            assert resp.status_code == 200
            assert expected_visible in resp.text, f"[{name} allow_files={allow_files}] reply was wrongly hidden!"
            assert privacy_mod.PERSONAL_WATCHLIST_TURN_HIDDEN_NOTICE not in resp.text

        # 3: Colleague normal thread replay
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=bob_app), base_url="http://test"
        ) as client:
            bob_resp = await client.get(f"/api/v1/threads/{tid_case}/messages/replay")
        assert bob_resp.status_code == 200
        assert expected_visible in bob_resp.text, f"[{name} colleague] reply was wrongly hidden!"
        assert privacy_mod.PERSONAL_WATCHLIST_TURN_HIDDEN_NOTICE not in bob_resp.text


# ---------------------------------------------------------------------------
# 23. Round 5 Item 3 (Codex Row 4): StandingApprovalMiddleware snapshot first
#     read runs in the same privacy-check + start-turn transaction & connection
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r5_item3_approval_middleware_first_read_in_tx_both_lock_orders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5 Item 3 (Codex Row 4):
    - Confirmation middleware's first read (`build_watchlist_confirmation_snapshot`) runs
      privacy verification, start-turn persistence, and watchlist/policy preview inside ONE
      transaction on the SAME DB connection.
    - Lock Order 1 (Share commits FIRST -> Middleware snapshot runs):
      Middleware sees `is_shared=True`, refuses with `private_session_required`, performs
      ZERO reads of `dalton_coverage` / `dalton_tier_policies`, inserts ZERO snapshot rows,
      and writes NO `personal_watchlist_start_turn`.
    - Lock Order 2 (Middleware acquires `FOR UPDATE` FIRST -> concurrent Share waits):
      Middleware persists `personal_watchlist_start_turn` and runs all preview queries on
      the exact same `db_conn` inside one transaction BEFORE Share can acquire `FOR UPDATE`;
      once Share commits `is_shared=True`, subsequent `dalton_coverage` tool call refuses
      with `private_session_required`.
    """
    from types import SimpleNamespace

    from langchain_core.messages import AIMessage

    from src.dalton.autonomy import schedule as schedule_mod
    from src.dalton.tools import coverage_tools as cov_tools_mod
    from src.dalton.watchlist import policies as policies_mod
    from src.dalton.watchlist import reconciler as reconciler_mod
    from src.dalton.watchlist import service as service_mod
    from src.tools.secretary.approvals import StandingApprovalMiddleware

    store = _TransactionalAutospecDbStore()
    monkeypatch.setattr(privacy_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(coverage_db, "get_db_connection", store.connection)
    monkeypatch.setattr(policies_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(schedule_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(
        service_mod,
        "resolve_company_workspace_id",
        create_autospec(reconciler_mod.resolve_company_workspace_id, return_value=None),
    )

    store.coverage_rows["alice"] = [
        {
            "user_id": "alice",
            "ticker": "NVDA",
            "name": "NVIDIA",
            "tier": "core",
            "tags": ["alpha-mw"],
            "is_private": False,
        }
    ]
    store.user_roster_state["alice"] = {"roster_revision": 3, "last_yaml_synced_revision": 3}

    mw = StandingApprovalMiddleware("alice")
    cov_tool = cov_tools_mod.build_coverage_tools(role="chief_of_staff")[0]

    # --- Lock Order 1: Share commits FIRST -> Middleware runs ---
    tid_a = store.register_thread(str(uuid.uuid4()), owner_id="alice", is_shared=False)
    async with store.connection() as s_conn, s_conn.transaction():
        async with s_conn.cursor() as cur:
            await cur.execute(
                "SELECT t.conversation_thread_id FROM conversation_threads t WHERE t.conversation_thread_id = %s::uuid FOR UPDATE OF t",
                (tid_a,),
            )
            store.threads[tid_a]["is_shared"] = True

    store.coverage_select_calls = 0
    store.tier_policy_select_calls = 0
    store.confirm_snapshots.clear()

    cfg_a = {"configurable": {"user_id": "alice", "thread_id": tid_a, "turn_index": 1}}
    msg_a = AIMessage(
        content="",
        tool_calls=[
            {
                "id": "tc-mw-denied",
                "name": "dalton_coverage",
                "args": {"action": "set_tier", "tickers": ["NVDA"], "tier": "radar"},
            }
        ],
    )
    upd_a = await mw.aafter_model({"messages": [msg_a]}, SimpleNamespace(config=cfg_a))
    assert upd_a is not None
    snap_a = upd_a["approval_snapshots"]["tc-mw-denied"]
    assert snap_a["requires_confirmation"] is False
    assert snap_a["precheck_error_code"] == "private_session_required"
    # ZERO watchlist/policy reads, ZERO snapshot rows, ZERO start_turn written!
    assert store.coverage_select_calls == 0
    assert store.tier_policy_select_calls == 0
    assert len(store.confirm_snapshots) == 0
    assert "personal_watchlist_start_turn" not in store.threads[tid_a]["thread_metadata"]

    # Tool subsequently receives that snapshot and returns private_session_required with zero writes
    cmd_a = await cov_tool.ainvoke(
        {
            "name": "dalton_coverage",
            "id": "tc-mw-denied",
            "type": "tool_call",
            "args": {
                "action": "set_tier",
                "tickers": ["NVDA"],
                "tier": "radar",
                "state": {"approval_snapshots": {"tc-mw-denied": snap_a}},
            },
        },
        config=cfg_a,
    )
    payload_a = json.loads(cmd_a.update["messages"][0].content)
    assert payload_a["ok"] is False
    assert payload_a["code"] == "private_session_required"
    assert store.coverage_select_calls == 0
    assert "personal_watchlist_start_turn" not in store.threads[tid_a]["thread_metadata"]

    # --- Lock Order 2: Middleware acquires FOR UPDATE FIRST -> concurrent Share waits ---
    tid_b = store.register_thread(str(uuid.uuid4()), owner_id="alice", is_shared=False)
    mw_locked = asyncio.Event()
    allow_mw_finish = asyncio.Event()
    share_saw_start_turn: list[Any] = []
    store.query_conn_log.clear()
    store.confirm_snapshots.clear()

    async def _on_lock(tid_param: str) -> None:
        if tid_param == tid_b and not mw_locked.is_set():
            mw_locked.set()
            await allow_mw_finish.wait()

    store.on_thread_lock_acquired = _on_lock

    cfg_b = {"configurable": {"user_id": "alice", "thread_id": tid_b, "turn_index": 2}}
    msg_b = AIMessage(
        content="",
        tool_calls=[
            {
                "id": "tc-mw-race",
                "name": "dalton_coverage",
                "args": {"action": "set_tier", "tickers": ["NVDA"], "tier": "radar"},
            }
        ],
    )

    async def _run_mw() -> dict[str, Any] | None:
        return await mw.aafter_model({"messages": [msg_b]}, SimpleNamespace(config=cfg_b))

    async def _run_concurrent_share() -> None:
        await mw_locked.wait()
        async with store.connection() as s_conn, s_conn.transaction():
            async with s_conn.cursor() as cur:
                await cur.execute(
                    "SELECT t.conversation_thread_id FROM conversation_threads t WHERE t.conversation_thread_id = %s::uuid FOR UPDATE OF t",
                    (tid_b,),
                )
                share_saw_start_turn.append(
                    store.threads[tid_b]["thread_metadata"].get("personal_watchlist_start_turn")
                )
                store.threads[tid_b]["is_shared"] = True

    tx_before = store.tx_count
    mw_task = asyncio.create_task(_run_mw())
    share_task = asyncio.create_task(_run_concurrent_share())
    await mw_locked.wait()
    await asyncio.sleep(0.02)
    # Share MUST still be blocked waiting on Middleware's row lock
    assert not share_task.done()
    assert store.threads[tid_b]["is_shared"] is False

    allow_mw_finish.set()
    upd_b, _ = await asyncio.gather(mw_task, share_task)
    assert upd_b is not None
    snap_b = upd_b["approval_snapshots"]["tc-mw-race"]
    assert snap_b["action"] == "watchlist_set_tier"
    assert snap_b["requires_confirmation"] is True

    # Prove ALL middleware queries (privacy lock, coverage_rows, tier_policies, roster_state,
    # workspaces, automations, insert_confirm_snapshot) shared ONE connection & ONE transaction!
    mw_entries = [entry for entry in store.query_conn_log if entry[0] != "thread_for_update"]
    assert {name for name, _cid in mw_entries} >= {
        "coverage_rows",
        "tier_policies",
        "user_roster_state",
        "insert_confirm_snapshot",
    }
    first_lock_cid = next(cid for name, cid in store.query_conn_log if name == "thread_for_update")
    assert all(cid == first_lock_cid for _name, cid in mw_entries), (
        f"Middleware preview queries MUST reuse the privacy-check connection; log={store.query_conn_log}"
    )
    # Exactly 2 transactions total: 1 for middleware, 1 for concurrent share
    assert store.tx_count - tx_before == 2
    # When Share acquired FOR UPDATE, `personal_watchlist_start_turn=2` was ALREADY committed!
    assert share_saw_start_turn == [2]
    assert store.threads[tid_b]["thread_metadata"]["personal_watchlist_start_turn"] == 2

    # Subsequent tool execution sees `is_shared=True` and refuses the mutation
    store.on_thread_lock_acquired = None
    cmd_b = await cov_tool.ainvoke(
        {
            "name": "dalton_coverage",
            "id": "tc-mw-race",
            "type": "tool_call",
            "args": {
                "action": "set_tier",
                "tickers": ["NVDA"],
                "tier": "radar",
                "state": {"approval_snapshots": {"tc-mw-race": snap_b}},
            },
        },
        config=cfg_b,
    )
    payload_b = json.loads(cmd_b.update["messages"][0].content)
    assert payload_b["ok"] is False
    assert payload_b["code"] == "private_session_required"


# ---------------------------------------------------------------------------
# 24. Round 5 Item 4 (Codex Row 6): Async timeout & cache commit share one
#     state decision through `evaluate_custom_columns_async`
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r5_item4_async_timeout_and_cache_commit_single_decision_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5 Item 4 (Codex Row 6):
    Through `evaluate_custom_columns_async`:
    1. Commit wins before async timeout expires, even though worker thread finishes returning
       past the deadline -> caller receives the committed result (NO timeout) and cache holds it.
    2. Async timeout wins BEFORE the single commit decision (even though worker already entered
       `_cache_put_many` and acquired `_CUSTOM_COL_CACHE_LOCK`) -> caller receives
       `CustomColumnTimeoutError` and cache has strictly ZERO entries written.
    """
    cc_mod._clear_custom_column_cache_for_tests()
    bars = _make_daily_bars(60)
    col = {
        "user_id": "alice",
        "slug": "dd_20_async",
        "decimals": 2,
        "formula_spec": {"kind": "series_op", "op": "drawdown_from_high", "window_days": 20},
    }

    # --- Case 1: Commit wins first; worker delays returning past async timeout ---
    orig_put_many = cc_mod._cache_put_many
    committed_ev = threading.Event()

    def _commit_then_delay_return(
        entries: Any,
        now_m: float | None = None,
        *,
        deadline: float | None = None,
        publish_gate: Any = None,
    ) -> None:
        orig_put_many(entries, now_m=now_m, deadline=deadline, publish_gate=publish_gate)
        committed_ev.set()
        # Stall worker AFTER commit succeeded so outer asyncio.wait(timeout=...) fires first!
        time.sleep(0.09)

    monkeypatch.setattr(
        cc_mod,
        "_cache_put_many",
        create_autospec(orig_put_many, side_effect=_commit_then_delay_return),
    )

    res = await cc_mod.evaluate_custom_columns_async(
        user_id="alice",
        columns=[col],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": bars},
        timeout_seconds=0.04,
        use_cache=True,
    )
    assert committed_ev.is_set()
    assert isinstance(res["NVDA"]["dd_20_async"], float)
    assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 1

    # --- Case 2: Timeout wins BEFORE commit decision while worker is inside `_cache_put_many` ---
    cc_mod._clear_custom_column_cache_for_tests()
    monkeypatch.setattr(cc_mod, "_cache_put_many", orig_put_many)

    orig_evict = cc_mod._evict_expired_cache_entries_locked
    orig_eval_cols = cc_mod.CustomColumnEngine.evaluate_columns
    entered_evict = threading.Event()
    release_evict = threading.Event()
    worker_finished = threading.Event()

    def _stall_in_evict_before_commit(now_m: float) -> None:
        orig_evict(now_m)
        entered_evict.set()
        # Hold inside `_cache_put_many` BEFORE `publish_gate.try_commit(...)` until async timeout wins
        release_evict.wait(timeout=2.0)

    def _track_worker_exit(*args: Any, **kwargs: Any) -> dict[str, dict[str, float | None]]:
        try:
            return orig_eval_cols(*args, **kwargs)
        finally:
            worker_finished.set()

    monkeypatch.setattr(
        cc_mod,
        "_evict_expired_cache_entries_locked",
        create_autospec(orig_evict, side_effect=_stall_in_evict_before_commit),
    )
    monkeypatch.setattr(
        cc_mod.CustomColumnEngine,
        "evaluate_columns",
        create_autospec(orig_eval_cols, side_effect=_track_worker_exit),
    )

    try:
        with pytest.raises(cc_mod.CustomColumnTimeoutError):
            await cc_mod.evaluate_custom_columns_async(
                user_id="alice",
                columns=[col],
                symbols=["NVDA"],
                bars_by_symbol={"NVDA": bars},
                timeout_seconds=0.04,
                use_cache=True,
            )
    finally:
        release_evict.set()

    assert entered_evict.is_set()
    assert worker_finished.wait(timeout=2.0)
    # Timeout won the shared gate -> strictly ZERO cache entries written!
    assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 0
    cc_mod._clear_custom_column_cache_for_tests()
