"""Round 4 acceptance & parity tests for Batch 4 Step 1 (Codex R3 rows 1–10).

Covers every Round 4 must-fix item:
  1. Atomic receipt consumption BEFORE SQLite init & usage sync on both sides; journal
     `operation_id` authoritative (cannot be overridden by `acquire-lock` request body);
     crash during initial startup disk write forces WAL recovery on restart.
  2. Write-thread counters increment inside the worker function so cancellation while queued
     in a busy executor, worker exceptions, and normal completion all settle cleanly to 0
     and never block `prepare-handoff`.
  3. `financemcp_adapter.py` degraded `ask` summary uses fixed diagnostic code & hint (no raw
     exception text), preserves fallback business fields, and neither legacy bridge nor host
     leaks test tokens anywhere in their complete responses.
  4. `prepare-handoff` cancellation waits for the underlying receipt write thread to exit
     before releasing `_handoff_mgmt_lock`, preventing stale receipt overwrite on immediate retry.
  5. Backend tracker-calendar endpoint passes through `503 cutover_mode_conflict` from
     `:8960` or `:8951` verbatim (never downgrading to `upstream_error` / HTTP 200).
  6. Shared `tmeet` parameter whitelist & auth status parser (`unknown command` checked before
     `logged_in`) verified through BOTH legacy bridge and host `OfficeConnector`.
  7. Shared transcript company name resolution (yfinance first, `names[-1]` default query),
     cursor continuation, and incomplete-scan classification (`status="partial"`, NEVER
     `no_matching_transcripts` when `coverage.complete is False`) verified on both sides.
  8. Shared `extract_alphaengine_usage_count` (`sources`, `watchlist_groups`, `stocks`,
     `regions`, `count`, `returned`) verified by comparing written JSONL entries on both sides.
  9. Public stdio sources track baseline establishment separately; first valid reading after
     a read failure only establishes baseline (`accumulated == 0`), and subsequent deltas
     accumulate accurately.
"""

from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any
from unittest.mock import create_autospec

from fastapi import FastAPI
import httpx
import pytest

from src.dalton.app import tracker_calendar_router as tracker_cal_router_mod
from src.dalton.app.tracker_calendar_router import router as tracker_cal_router
from src.dalton.capabilities import CapabilityId
from src.dalton.sandbox_caller_identity import sign_caller_token

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DALTON_DIR = REPO_ROOT / "scripts" / "dalton"
RESEARCH_RUNTIME_DIR = SCRIPTS_DALTON_DIR / "research_runtime"
RESEARCH_SCRIPTS_DIR = RESEARCH_RUNTIME_DIR / "scripts"
CNHK_SCRIPTS_DIR = RESEARCH_RUNTIME_DIR / "skills" / "cn-hk-findata" / "scripts"
OPS_PROD_DIR = SCRIPTS_DALTON_DIR / "ops" / "prod"

for _p in (
    str(SCRIPTS_DALTON_DIR),
    str(RESEARCH_RUNTIME_DIR),
    str(RESEARCH_SCRIPTS_DIR),
    str(CNHK_SCRIPTS_DIR),
    str(OPS_PROD_DIR),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import alphaengine_lock as ae_lock_mod  # noqa: E402
import data_gateway as data_gateway_mod  # noqa: E402
import export_ops_status as ops_status_mod  # noqa: E402
import financemcp_adapter as finmcp_mod  # noqa: E402
from host_connectors import alphaengine as host_ae_mod  # noqa: E402
from host_connectors.alphaengine import AlphaEngineConnector  # noqa: E402
from host_connectors.cnhk import CnHkConnector  # noqa: E402
from host_connectors.office import OfficeConnector  # noqa: E402
import legacy_shared as legacy_shared_mod  # noqa: E402
import researchdata_bridge as bridge_mod  # noqa: E402

from tests.unit.dalton.test_researchdata_connectors_b4_r3 import (  # noqa: E402
    _clean_env,
    _make_bridge,
    _make_httpx_async_client_double,
    _make_httpx_response_double,
)


# ---------------------------------------------------------------------------
# Item 1: Consume receipt BEFORE SQLite init; crash mid-startup forces WAL check
# ---------------------------------------------------------------------------


def test_r4_item1_consume_receipt_before_sqlite_init_and_crash_wal_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    ownership_file = tmp_path / "handoff-journal.json"
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(ownership_file))

    # --- A. Legacy bridge: crash during initial startup write after valid receipt ---
    bridge = _make_bridge(tmp_path / "legacy_case")
    cache_db = bridge.cfg.alphaengine_cache_db
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_LEGACY_BRIDGE,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-legacy-r4-1"},
    )
    ae_lock_mod.write_handoff_receipt_atomic(
        cache_db,
        {
            "operation_id": "op-legacy-r4-1",
            "holder": ae_lock_mod.OWNER_RESEARCH_HOST,
            "sealed": True,
            "consumed": False,
            "wal_checkpoint_busy": 0,
        },
    )

    events_legacy: list[str] = []
    cache_legacy = bridge._get_alphaengine_search_cache()
    orig_init_legacy = cache_legacy.initialize_sync
    orig_wal_legacy = cache_legacy.wal_recover_and_check_sync

    def _crash_init_legacy() -> bool:
        # Receipt MUST ALREADY be persisted as consumed BEFORE SQLite initialize_sync runs!
        on_disk = ae_lock_mod.read_handoff_receipt(cache_db)
        assert isinstance(on_disk, dict) and on_disk.get("consumed") is True
        events_legacy.append("init_after_consume_crash")
        # Simulate writing/touching DB then crashing mid-startup
        assert orig_init_legacy() is True
        raise RuntimeError("simulated_crash_during_startup_disk_write")

    def _spy_wal_legacy() -> dict[str, Any]:
        events_legacy.append("wal_recover")
        return orig_wal_legacy()

    monkeypatch.setattr(cache_legacy, "initialize_sync", _crash_init_legacy)
    monkeypatch.setattr(cache_legacy, "wal_recover_and_check_sync", _spy_wal_legacy)

    with pytest.raises(RuntimeError, match="simulated_crash_during_startup_disk_write"):
        bridge.initialize_alphaengine_on_startup()
    assert events_legacy == ["init_after_consume_crash"]
    assert bridge._alphaengine_lock_held() is False

    # Restart with the SAME `operation_id` -> receipt is already consumed -> MUST run WAL recovery!
    monkeypatch.setattr(cache_legacy, "initialize_sync", orig_init_legacy)
    res_restart = bridge.initialize_alphaengine_on_startup()
    try:
        assert res_restart["ok"] is True and res_restart["standby"] is False
        assert "wal_recover" in events_legacy
    finally:
        bridge.release_alphaengine_owner_lock()

    # --- B. Host AlphaEngineConnector: crash mid-startup + journal op_id cannot be overridden ---
    host_dir = tmp_path / "host_case"
    host_dir.mkdir(parents=True, exist_ok=True)
    host_db = host_dir / "ae.sqlite3"
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-host-r4-1"},
    )
    ae_lock_mod.write_handoff_receipt_atomic(
        host_db,
        {
            "operation_id": "op-host-r4-1",
            "holder": ae_lock_mod.OWNER_LEGACY_BRIDGE,
            "sealed": True,
            "consumed": False,
            "wal_checkpoint_busy": 0,
        },
    )
    ae = AlphaEngineConnector(
        cache_db=host_db,
        usage_file=host_dir / "usage.json",
        alphaengine_usage_file=host_dir / "usage.jsonl",
        query_log_dir=host_dir / "qlog",
        ownership_file=ownership_file,
        environ=dict(os.environ),
    )

    events_host: list[str] = []
    orig_sync_ledger = ae.cache.sync_usage_ledger_on_startup_sync
    orig_wal_host = ae.cache.wal_recover_and_check_sync

    def _crash_usage_sync(usage_file: Path) -> Any:
        on_disk = ae_lock_mod.read_handoff_receipt(host_db)
        assert isinstance(on_disk, dict) and on_disk.get("consumed") is True
        events_host.append("usage_sync_after_consume_crash")
        raise RuntimeError("simulated_crash_during_usage_sync")

    def _spy_wal_host() -> dict[str, Any]:
        events_host.append("wal_recover")
        return orig_wal_host()

    monkeypatch.setattr(ae.cache, "sync_usage_ledger_on_startup_sync", _crash_usage_sync)
    monkeypatch.setattr(ae.cache, "wal_recover_and_check_sync", _spy_wal_host)

    status_fail, body_fail = ae.acquire_lock_for_handoff({"operation_id": "op-host-r4-1"})
    assert status_fail == 503 and body_fail["error_code"] == "wal_recovery_failed"
    assert events_host == ["usage_sync_after_consume_crash"]
    assert ae.lock_held is False

    # Retry acquire-lock after crash -> MUST run WAL recovery (consumed receipt cannot be reused)
    monkeypatch.setattr(ae.cache, "sync_usage_ledger_on_startup_sync", orig_sync_ledger)
    status_ok, body_ok = ae.acquire_lock_for_handoff({"operation_id": "op-host-r4-1"})
    try:
        assert status_ok == 200 and body_ok["ok"] is True
        assert "wal_recover" in events_host
    finally:
        ae.release_owner_lock()

    # --- C. Request body `operation_id` MUST NOT override journal `operation_id` ---
    events_host.clear()
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-journal-new"},
    )
    # Unconsumed receipt on disk belongs to a PREVIOUS round (`op-stale-prev`)
    ae_lock_mod.write_handoff_receipt_atomic(
        host_db,
        {
            "operation_id": "op-stale-prev",
            "holder": ae_lock_mod.OWNER_LEGACY_BRIDGE,
            "sealed": True,
            "consumed": False,
            "wal_checkpoint_busy": 0,
        },
    )
    # Caller passes stale `operation_id="op-stale-prev"` in request body -> MUST be ignored in favor of journal!
    st_override, body_override = ae.acquire_lock_for_handoff({"operation_id": "op-stale-prev"})
    try:
        assert st_override == 200 and body_override["ok"] is True
        assert "wal_recover" in events_host
        # Stale receipt was NOT accepted/consumed
        stale_disk = ae_lock_mod.read_handoff_receipt(host_db)
        assert isinstance(stale_disk, dict) and stale_disk.get("consumed") is False
    finally:
        ae.release_owner_lock()


# ---------------------------------------------------------------------------
# Item 2: Queued write task cancellation, worker exception, and normal completion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_item2_queued_write_task_cancellation_and_handoff_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    ownership_file = tmp_path / "own_item2.json"
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(ownership_file))

    # Setup host AlphaEngineConnector
    host_dir = tmp_path / "host"
    host_dir.mkdir(parents=True, exist_ok=True)
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-item2-host"},
    )
    ae = AlphaEngineConnector(
        cache_db=host_dir / "ae.sqlite3",
        usage_file=host_dir / "usage.json",
        alphaengine_usage_file=host_dir / "usage.jsonl",
        query_log_dir=host_dir / "qlog",
        ownership_file=ownership_file,
        environ=dict(os.environ),
    )
    ae.initialize_from_ownership()

    # Setup legacy bridge
    bridge = _make_bridge(tmp_path / "legacy")
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_LEGACY_BRIDGE,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-item2-legacy"},
    )
    bridge.initialize_alphaengine_on_startup()

    loop = asyncio.get_running_loop()
    orig_default_executor = getattr(loop, "_default_executor", None)
    single_pool = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(single_pool)
    try:
        # Block the single worker thread so all submitted write tasks sit strictly QUEUED!
        head_entered = asyncio.Event()
        head_release = threading.Event()

        def _block_head() -> None:
            loop.call_soon_threadsafe(head_entered.set)
            head_release.wait(timeout=5.0)

        head_task = asyncio.create_task(asyncio.to_thread(_block_head))
        await asyncio.wait_for(head_entered.wait(), timeout=2.0)

        # Queue 4 write tasks across ALL 4 tracked paths while single worker is busy
        t_cache_put = asyncio.create_task(
            ae.cache.put(
                cache_key="k_queued",
                base_key="b_queued",
                op="search_library",
                user_scope="shared",
                req_limit=10,
                result_count=1,
                has_more=False,
                payload={"ok": True},
                date_to="2026-11-28",
            )
        )
        t_qlog = asyncio.create_task(ae.query_logger.log({"query": "queued_q"}))
        t_host_jsonl = asyncio.create_task(ae._append_usage_jsonl({"op": "search", "count": 1}))
        t_legacy_jsonl = asyncio.create_task(
            bridge._record_alphaengine_usage(
                operation="search_library",
                arguments={"query": "queued_legacy"},
                ok=True,
                error_category="",
                count=1,
                caller={"user": "u1"},
            )
        )
        # Let event loop submit all 4 tasks into `single_pool`'s queue
        await asyncio.sleep(0.05)

        # Cancel all 4 tasks WHILE STILL QUEUED (before any of them started running!)
        for t in (t_cache_put, t_qlog, t_host_jsonl, t_legacy_jsonl):
            t.cancel()
        for t in (t_cache_put, t_qlog, t_host_jsonl, t_legacy_jsonl):
            with pytest.raises(asyncio.CancelledError):
                await t

        # Release the head blocker
        head_release.set()
        await asyncio.wait_for(head_task, timeout=2.0)

        # Counters MUST ALL be 0!
        assert ae.cache.active_write_threads == 0
        assert ae.query_logger.active_write_threads == 0
        assert ae.active_write_threads == 0
        assert bridge._alphaengine_active_write_threads() == 0

        # Worker exception path MUST ALSO settle counter to 0
        def _boom() -> None:
            raise RuntimeError("boom_in_write_worker")

        with pytest.raises(RuntimeError, match="boom_in_write_worker"):
            await ae.cache._run_in_write_thread(_boom)
        assert ae.cache.active_write_threads == 0

        # Normal completion path MUST settle counter to 0
        assert await ae.query_logger.log({"query": "normal_ok"}) is True
        assert ae.query_logger.active_write_threads == 0

        # Handoff MUST succeed cleanly on both host and legacy bridge (no permanent counter leak!)
        ho_code_h, ho_body_h = await ae.handle_prepare_handoff(
            "POST", {"operation_id": "op-item2-drain-h", "timeout_s": 2.0}
        )
        assert ho_code_h == 200 and ho_body_h["handoff_ready"] is True

        ho_code_l, ho_body_l = await bridge.handle_alphaengine_prepare_handoff(
            "POST", {"operation_id": "op-item2-drain-l", "timeout_s": 2.0}
        )
        assert ho_code_l == 200 and ho_body_l["handoff_ready"] is True
    finally:
        head_release.set()
        if orig_default_executor is not None:
            loop.set_default_executor(orig_default_executor)
        else:
            loop._default_executor = None  # type: ignore[attr-defined]
        single_pool.shutdown(wait=True)
        ae.release_owner_lock()
        bridge.release_alphaengine_owner_lock()


# ---------------------------------------------------------------------------
# Item 3: `financemcp_adapter.py` degraded ask uses fixed diagnostic code & zero token leak
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_item3_financemcp_degraded_ask_fixed_diag_code_no_token_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "false")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "full")

    secret_token = "SECRET_CANARY_R4_ASK_5511"
    monkeypatch.setattr(finmcp_mod, "_load_name_cache", lambda: {"茅台": "600519"})

    def _fail_intent_with_secret(entry: dict[str, Any], question: str, ticker: str | None) -> Any:
        raise RuntimeError(
            f"ProxyAuthenticationError: Authorization: Bearer {secret_token} "
            f"https://svc:{secret_token}@proxy.internal:8080/api"
        )

    fallback_business = {
        "ok": True,
        "mode": "ask",
        "backend": "akshare",
        "question": "茅台 600519 财务指标",
        "plan": {
            "chosen_function": "stock_dividend_cninfo",
            "kwargs": {"symbol": "600519"},
            "score": 4,
            "multi_hits": ["stock_dividend_cninfo"],
        },
        "summary": "Fallback路由命中 1 个接口，主接口 stock_dividend_cninfo",
        "data": {
            "columns": ["symbol", "dividend_per_share"],
            "rows": [{"symbol": "600519", "dividend_per_share": 25.91}],
            "csv": "symbol,dividend_per_share\n600519,25.91",
        },
        "extra_hits": [],
        "attempts": [{"function": "stock_dividend_cninfo", "score": 4, "status": "ok", "rows": 1}],
    }

    monkeypatch.setattr(finmcp_mod, "_run_registry_entry", _fail_intent_with_secret)
    monkeypatch.setattr(finmcp_mod, "_route_via_score", lambda _q, _m=50: json.loads(json.dumps(fallback_business)))

    # 1) Direct output from REAL `financemcp_adapter.run_ask_akshare`
    raw_ask_out = finmcp_mod.run_ask_akshare("茅台 600519 财务指标", max_rows=10)
    assert raw_ask_out["ok"] is True
    assert raw_ask_out["degraded"] is True
    assert raw_ask_out["degraded_code"] == "upstream_auth_error"
    assert "upstream_auth_error" in raw_ask_out["summary"]
    assert "Fallback路由命中 1 个接口" in raw_ask_out["summary"]
    assert raw_ask_out["data"] == fallback_business["data"]
    assert raw_ask_out["plan"] == fallback_business["plan"]
    assert secret_token not in json.dumps(raw_ask_out, ensure_ascii=False)

    # 2) Drive BOTH legacy bridge `handle_tools_call` AND host `CnHkConnector.call_tool("ask")`
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("cn_filings.py", "a_share_fundamentals.py", "hk_fundamentals.py", "cn_hk_quote.py"):
        (scripts_dir / fname).write_text("# stub\n", encoding="utf-8")

    raw_json_str = json.dumps(raw_ask_out, ensure_ascii=False)
    stderr_with_token = f"ProxyError Authorization: Bearer {secret_token}"

    async def _host_runner(_cmd: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
        return (0, raw_json_str.encode("utf-8"), stderr_with_token.encode("utf-8"))

    cnhk = CnHkConnector(code_root=tmp_path, runner=_host_runner)
    new_resp = await cnhk.call_tool(
        "ask",
        {"query": "茅台 600519 财务指标"},
        active_caps=frozenset({CapabilityId.CN_HK}),
    )

    bridge = _make_bridge(tmp_path)
    real_popen = subprocess.Popen
    proc = create_autospec(real_popen, instance=True)
    proc.returncode = 0
    proc.pid = 88888
    proc.communicate.return_value = (raw_json_str, stderr_with_token)
    popen_cls = create_autospec(real_popen, return_value=proc)
    monkeypatch.setattr(data_gateway_mod.subprocess, "Popen", popen_cls)

    async def _stdio_via_gw(reqs: list[dict[str, Any]], **_kw: Any) -> list[dict[str, Any]]:
        rid = reqs[0].get("id", 1) if reqs else 1
        gw_out = data_gateway_mod.execute(["python3", "stub.py"], timeout=10, route_id="cn-hk", ticker="")
        return [
            {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(gw_out, ensure_ascii=False)}],
                    "structuredContent": gw_out,
                    "isError": not bool(gw_out.get("ok")),
                },
            }
        ]

    monkeypatch.setattr(bridge, "_run_stdio_rpc", _stdio_via_gw)
    old_rpc = await bridge.handle_tools_call(
        303,
        {"name": "finance", "arguments": {"route": "cn-hk", "operation": "ask", "query": "茅台 600519 财务指标"}},
    )
    old_resp = old_rpc["result"]["structuredContent"]

    assert new_resp["ok"] is True and old_resp["ok"] is True
    assert new_resp["data"] == old_resp["data"]
    assert new_resp["data"]["data"]["rows"] == fallback_business["data"]["rows"]
    assert new_resp["data"]["plan"] == fallback_business["plan"]
    assert secret_token not in json.dumps(new_resp, ensure_ascii=False)
    assert secret_token not in json.dumps(old_rpc, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Item 4: `prepare-handoff` cancellation waits for receipt write thread before retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_item4_prepare_handoff_cancel_waits_for_receipt_write_thread_before_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    ownership_file = tmp_path / "own_item4.json"
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-init-4"},
    )
    ae = AlphaEngineConnector(
        cache_db=tmp_path / "ae4.sqlite3",
        usage_file=tmp_path / "usage4.json",
        alphaengine_usage_file=tmp_path / "usage4.jsonl",
        query_log_dir=tmp_path / "qlog4",
        ownership_file=ownership_file,
        environ=dict(os.environ),
    )
    ae.initialize_from_ownership()

    first_write_entered = threading.Event()
    first_write_release = threading.Event()
    write_order: list[str] = []
    orig_write = ae_lock_mod.write_handoff_receipt_atomic

    def _blockable_write(cache_db: Path | str, receipt: dict[str, Any]) -> Path:
        op_id = str(receipt.get("operation_id") or "")
        write_order.append(f"enter:{op_id}")
        if op_id == "op-cancel-1":
            first_write_entered.set()
            first_write_release.wait(timeout=5.0)
        res = orig_write(cache_db, receipt)
        write_order.append(f"done:{op_id}")
        return res

    monkeypatch.setattr(host_ae_mod, "write_handoff_receipt_atomic", _blockable_write)

    try:
        t1 = asyncio.create_task(
            ae.handle_prepare_handoff("POST", {"operation_id": "op-cancel-1", "timeout_s": 5.0})
        )
        assert await asyncio.to_thread(first_write_entered.wait, 2.0) is True

        # Cancel `t1` WHILE its receipt write thread is blocked, and IMMEDIATELY retry with a new operation_id!
        t1.cancel()
        t2 = asyncio.create_task(
            ae.handle_prepare_handoff("POST", {"operation_id": "op-retry-2", "timeout_s": 5.0})
        )
        await asyncio.sleep(0.08)

        # Management lock MUST STILL be held until `op-cancel-1`'s write thread exits -> `t2` MUST NOT have started!
        assert ae._handoff_mgmt_lock.locked() is True
        assert not t1.done()
        assert not t2.done()
        assert "enter:op-retry-2" not in write_order

        # Unblock `op-cancel-1`'s write thread -> `t1` finishes & raises CancelledError -> THEN `t2` runs & wins!
        first_write_release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(t1, timeout=3.0)

        code2, body2 = await asyncio.wait_for(t2, timeout=3.0)
        assert code2 == 200 and body2["handoff_ready"] is True
        assert body2["operation_id"] == "op-retry-2"
        assert write_order == [
            "enter:op-cancel-1",
            "done:op-cancel-1",
            "enter:op-retry-2",
            "done:op-retry-2",
        ]
        # Persisted receipt on disk MUST hold `op-retry-2` (never overwritten by stale `op-cancel-1`!)
        on_disk = ae_lock_mod.read_handoff_receipt(ae.cache_db)
        assert isinstance(on_disk, dict) and on_disk.get("operation_id") == "op-retry-2"
    finally:
        first_write_release.set()
        ae.release_owner_lock()


# ---------------------------------------------------------------------------
# Item 5: Backend passes through `503 cutover_mode_conflict` from callback side
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_item5_backend_tracker_calendar_passthrough_503_cutover_mode_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_GCAL_BACKEND", "legacy_gws")
    monkeypatch.setenv("DALTON_BRIDGE_URL", "http://127.0.0.1:8960")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "bridge-admin-tok")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "host-admin-tok")
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", "owner-cal")

    app = FastAPI()
    app.include_router(tracker_cal_router)

    # Test BOTH rolling-deploy skew cases:
    #   (a) Backend in valid `b3b_steady` calling `:8960`, which rejects with 503 cutover_mode_conflict
    #   (b) Backend in valid `b4_forwarding` calling `:8951`, which rejects with 503 cutover_mode_conflict
    cases = [
        ("b3b_steady", "false", "full", "bridge-admin-tok"),
        ("b4_forwarding", "true", "forward_migrated", "host-admin-tok"),
    ]
    for label, b4_flag, mcp_mode, admin_tok in cases:
        monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", b4_flag)
        monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", mcp_mode)

        async def _remote_503_post(url: str, **kwargs: Any) -> Any:
            return _make_httpx_response_double(
                503,
                {
                    "ok": False,
                    "status": "cutover_mode_conflict",
                    "error_code": "cutover_mode_conflict",
                    "error": f"Remote callback ({label}) cutover_mode_conflict",
                },
            )

        fake_client = _make_httpx_async_client_double(_remote_503_post)
        monkeypatch.setattr(tracker_cal_router_mod, "get_router_legacy_gws_http_client", lambda c=fake_client: c)

        async def _allow_authz(**_kw: Any) -> dict[str, Any]:
            return {"ok": True}

        monkeypatch.setattr(tracker_cal_router_mod, "authorize_tracker_calendar_execution", _allow_authz)

        caller_tok = sign_caller_token(
            {
                "user": "owner-cal",
                "workspace": "ws-cal",
                "thread": "th-cal",
                "run_origin": "automation",
                "run_id": "run-1",
                "turn_origin_automation_id": "11111111-1111-4111-8111-111111111111",
                "automation_execution_id": "exec-1",
            },
        )
        assert caller_tok
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://backend.test",
        ) as client:
            resp = await client.post(
                "/api/v1/dalton/mcp/tracker-calendar",
                headers={
                    "X-Dalton-Bridge-Token": admin_tok,
                    "X-Dalton-Caller-Scope": "per-request",
                    "X-Dalton-Caller-Token": caller_tok,
                },
                json={"operation": "list_events", "arguments": {}, "timeout_s": 10.0},
            )
        assert resp.status_code == 503, f"{label}: expected 503, got {resp.status_code} ({resp.text})"
        body = resp.json()
        detail = body.get("detail") or {}
        assert detail.get("code") == "cutover_mode_conflict", f"{label}: {body}"
        assert detail.get("error_code") == "cutover_mode_conflict", f"{label}: {body}"


# ---------------------------------------------------------------------------
# Item 6: Shared `tmeet` param whitelist & `unknown command` auth status check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_item6_tmeet_shared_param_whitelist_and_unknown_command_auth_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "false")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "full")

    fake_tmeet = tmp_path / "tmeet"
    fake_tmeet.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_tmeet.chmod(0o755)
    monkeypatch.setenv("TMEET_BIN", str(fake_tmeet))

    cli_calls: list[list[str]] = []

    async def _ambiguous_auth_runner(argv: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
        cli_calls.append(list(argv))
        # Simultaneously contains BOTH `unknown command` AND login text (`logged in` / `已登录`)!
        return (
            1,
            b"Error: unknown command 'status' for tmeet auth\n",
            "hint: logged in / 已登录 refresh_token 剩余 10 天".encode("utf-8"),
        )

    bridge = _make_bridge(tmp_path)
    bridge.cfg.tmeet_bin = fake_tmeet
    monkeypatch.setattr(bridge, "_exec_tmeet", _ambiguous_auth_runner)

    office = OfficeConnector(
        data_root=tmp_path,
        environ={"TMEET_BIN": str(fake_tmeet)},
        tmeet_runner=_ambiguous_auth_runner,
    )

    # 1) `record_content` with `action="minutes"` and disallowed `pid` -> BOTH reject with `unknown_parameters`
    bad_args = {
        "route": "tmeet",
        "operation": "record_content",
        "action": "minutes",
        "record_file_id": "123456789",
        "pid": "12",
    }
    internal_cid = {"_caller_verified": True, "user": "u-int", "workspace": "ws-1", "thread": "th-1", "tier": "internal"}
    old_extra_rpc = await bridge.handle_tools_call(
        601,
        {"name": "research", "arguments": bad_args},
        caller_identity=internal_cid,
    )
    old_extra = old_extra_rpc["result"]["structuredContent"]
    new_extra = await office.call_tool(
        "tmeet",
        {k: v for k, v in bad_args.items() if k != "route"},
        active_caps=frozenset({CapabilityId.FUND_AUTOMATIONS}),
    )
    assert old_extra["ok"] is False and new_extra["ok"] is False
    assert old_extra["error_code"] == "unknown_parameters"
    assert new_extra["error_code"] == "unknown_parameters"
    assert cli_calls == []  # Rejected BEFORE invoking CLI on both sides!

    # 2) `auth_status` when CLI outputs BOTH `unknown command` and login text -> BOTH reject as `cli_contract_changed`
    old_auth_rpc = await bridge.handle_tools_call(
        602,
        {"name": "research", "arguments": {"route": "tmeet", "operation": "auth_status"}},
        caller_identity=internal_cid,
    )
    old_auth = old_auth_rpc["result"]["structuredContent"]
    new_auth = await office.call_tool(
        "tmeet",
        {"operation": "auth_status"},
        active_caps=frozenset({CapabilityId.FUND_AUTOMATIONS}),
    )
    assert old_auth["ok"] is False and new_auth["ok"] is False
    assert old_auth["error_code"] == "cli_contract_changed"
    assert new_auth["error_code"] == "cli_contract_changed"
    assert old_auth["status"] == new_auth["status"] == "cli_contract_changed"


# ---------------------------------------------------------------------------
# Item 7: Transcript yfinance-first query, cursor, and incomplete scan parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_item7_transcript_yfinance_first_query_and_incomplete_pagination_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    ownership_file = tmp_path / "own_item7.json"
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-item7"},
    )

    # Replace external yfinance call via create_autospec (NO live network)
    yf_stub = create_autospec(
        legacy_shared_mod._default_yfinance_company_name,
        side_effect=lambda t, **_kw: "Amazon.com, Inc." if str(t).upper() == "AMZN" else None,
    )
    monkeypatch.setattr(legacy_shared_mod, "_default_yfinance_company_name", yf_stub)
    monkeypatch.setattr(data_gateway_mod._get_legacy_shared(), "_default_yfinance_company_name", yf_stub)

    # Simulate 10 pages of unrelated documents with `has_more=True` and page-10 cursor `ae_cursor_p11`
    def _page_sc(page_idx_1based: int) -> dict[str, Any]:
        return {
            "results": [
                {
                    "doc_id": f"unrelated_p{page_idx_1based}",
                    "title": f"Unrelated Sector Update Page {page_idx_1based}",
                    "publish_time": "2026-11-20T00:00:00Z",
                    "companies": ["Other Corp"],
                }
            ],
            "returned": 1,
            "has_more": True,
            "cursor": f"ae_cursor_p{page_idx_1based + 1}",
        }

    # --- Legacy path (`data_gateway.fetch_transcripts` + bridge `_apply_error_and_empty_contract`) ---
    old_requests: list[tuple[str, str | None]] = []

    def _fake_old_native(_route: Any, ae_args: Any, _strict: bool) -> dict[str, Any]:
        params = json.loads(ae_args.params_json)
        old_requests.append((str(ae_args.query), params.get("cursor")))
        page_num = len(old_requests)
        return {"ok": True, "data": {"structuredContent": _page_sc(page_num)}}

    monkeypatch.setattr(data_gateway_mod, "native_request", _fake_old_native)
    ns = argparse.Namespace(
        ticker="AMZN",
        query="",
        start="2026-01-01",
        end="2026-11-28",
        limit=4,
        timeout=30,
    )
    old_raw = data_gateway_mod.fetch_transcripts({"routes": [{"id": "alphaengine"}]}, ns, fallback_cmd=None)
    old_final = json.loads(json.dumps(old_raw))
    bridge_mod._apply_error_and_empty_contract(
        "research",
        "transcript",
        "",
        old_final,
        {"ticker": "AMZN", "start": "2026-01-01", "end": "2026-11-28"},
    )

    # --- Host path (`AlphaEngineConnector.call_tool("transcript", ...)`) ---
    host_requests: list[tuple[str, str | None]] = []

    async def _fake_host_post(url: str, **kwargs: Any) -> Any:
        body = kwargs.get("json") or {}
        args = (body.get("params") or {}).get("arguments") or {}
        host_requests.append((str(args.get("query") or ""), args.get("cursor")))
        page_num = len(host_requests)
        sc = _page_sc(page_num)
        return _make_httpx_response_double(
            200,
            {
                "jsonrpc": "2.0",
                "id": body.get("id", 1),
                "result": {"content": [{"type": "text", "text": json.dumps(sc)}], "structuredContent": sc, "isError": False},
            },
        )

    ae = AlphaEngineConnector(
        cache_db=tmp_path / "ae7.sqlite3",
        usage_file=tmp_path / "usage7.json",
        alphaengine_usage_file=tmp_path / "usage7.jsonl",
        query_log_dir=tmp_path / "qlog7",
        ownership_file=ownership_file,
        http_client_factory=lambda **_kw: _make_httpx_async_client_double(_fake_host_post),
        environ=dict(os.environ),
    )
    ae.initialize_from_ownership()
    try:
        new_final = await ae.call_tool(
            "transcript",
            {"ticker": "AMZN", "start": "2026-01-01", "end": "2026-11-28", "limit": 4},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
            caller_key="thread:th-tr-7",
        )
    finally:
        ae.release_owner_lock()

    # 1) Exact same queries (yfinance-first -> `Amazon.com, Inc.` -> `names[-1] == "Amazon"`) & cursors across all 10 pages!
    expected_requests = [
        ("Amazon", None if i == 1 else f"ae_cursor_p{i}")
        for i in range(1, 11)
    ]
    assert old_requests == expected_requests
    assert host_requests == expected_requests

    # 2) Incomplete scan MUST NOT be classified as `no_matching_transcripts`!
    assert old_final["ok"] is True and new_final["ok"] is True
    assert old_final["status"] == "partial" and new_final["status"] == "partial"
    assert "empty_reason" not in old_final
    assert "empty_reason" not in new_final
    assert new_final["coverage"] == old_final["coverage"]
    assert new_final["coverage"]["complete"] is False
    assert new_final["coverage"]["pages_scanned"] == 10
    assert new_final["coverage"]["records_scanned"] == 10
    assert new_final["coverage"]["continuation_params"]["cursor"] == "ae_cursor_p11"
    assert new_final["coverage"]["continuation_params"]["query"] == "Amazon"
    assert new_final["warnings"] == old_final["warnings"]
    assert new_final["hint"] == old_final["hint"]
    assert new_final["data"]["names_tried"] == ["AMZN", "Amazon.com", "Amazon"]
    assert old_final["data"]["names_tried"] == ["AMZN", "Amazon.com", "Amazon"]
    assert new_final["data"]["transcripts"] == []


# ---------------------------------------------------------------------------
# Item 8: Shared `extract_alphaengine_usage_count` across `list_filters` variants
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_item8_alphaengine_usage_count_shared_list_filters_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    ownership_file = tmp_path / "own_item8.json"
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(ownership_file))

    bridge = _make_bridge(tmp_path / "legacy8")
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_LEGACY_BRIDGE,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-item8-l"},
    )
    bridge.initialize_alphaengine_on_startup()

    host_dir = tmp_path / "host8"
    host_dir.mkdir(parents=True, exist_ok=True)
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-item8-h"},
    )
    ae = AlphaEngineConnector(
        cache_db=host_dir / "ae8.sqlite3",
        usage_file=host_dir / "usage8.json",
        alphaengine_usage_file=host_dir / "usage8.jsonl",
        query_log_dir=host_dir / "qlog8",
        ownership_file=ownership_file,
        environ=dict(os.environ),
    )
    ae.initialize_from_ownership()

    samples: list[tuple[str, dict[str, Any], int]] = [
        ("sources", {"ok": True, "data": {"structuredContent": {"sources": ["s1", "s2", "s3"]}}}, 3),
        ("watchlist_groups", {"ok": True, "data": {"structuredContent": {"watchlist_groups": ["g1", "g2"]}}}, 2),
        ("stocks", {"ok": True, "data": {"structuredContent": {"stocks": ["NVDA", "MSFT", "AAPL", "GOOGL"]}}}, 4),
        ("regions", {"ok": True, "data": {"structuredContent": {"regions": ["US", "CN", "HK", "JP", "EU"]}}}, 5),
        ("count_only", {"ok": True, "data": {"structuredContent": {"count": 7}}}, 7),
        ("returned", {"ok": True, "data": {"structuredContent": {"returned": 9, "sources": ["s1"]}}}, 9),
    ]

    try:
        for label, resp_payload, expected_cnt in samples:
            old_cnt = bridge._extract_alphaengine_usage_count("list_filters", resp_payload)
            new_cnt = legacy_shared_mod.extract_alphaengine_usage_count("list_filters", resp_payload)
            assert old_cnt == expected_cnt, f"{label}: legacy got {old_cnt}, expected {expected_cnt}"
            assert new_cnt == expected_cnt, f"{label}: host got {new_cnt}, expected {expected_cnt}"

            await bridge._record_alphaengine_usage(
                operation="list_filters",
                arguments={"params": {"filter_type": label}},
                ok=True,
                error_category="",
                count=old_cnt,
                caller={"user": "u8", "workspace": "ws8", "thread": "th8"},
            )
            host_entry = legacy_shared_mod.build_alphaengine_usage_entry(
                operation="list_filters",
                arguments={"params": {"filter_type": label}},
                ok=True,
                error_category="",
                count=new_cnt,
                caller={"user": "u8", "workspace": "ws8", "thread": "th8"},
            )
            await ae._append_usage_jsonl(host_entry)

        legacy_lines = [
            json.loads(line)
            for line in bridge.cfg.alphaengine_usage_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        host_lines = [
            json.loads(line)
            for line in ae.alphaengine_usage_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(legacy_lines) == len(host_lines) == len(samples)
        compare_keys = ("op", "operation", "ok", "error_category", "count", "user", "workspace", "thread", "upstream")
        for (label, _p, exp_cnt), l_ent, h_ent in zip(samples, legacy_lines, host_lines, strict=True):
            assert l_ent["count"] == exp_cnt and h_ent["count"] == exp_cnt, label
            for k in compare_keys:
                assert l_ent.get(k) == h_ent.get(k), f"{label} mismatch on key={k}: {l_ent} vs {h_ent}"
    finally:
        bridge.release_alphaengine_owner_lock()
        ae.release_owner_lock()


# ---------------------------------------------------------------------------
# Item 9: Public stdio source separate baseline & recovery increment
# ---------------------------------------------------------------------------


def test_r4_item9_public_stdio_baseline_after_read_failure_recovery() -> None:
    t0 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=60)
    t2 = t0 + timedelta(seconds=120)

    host_ok = {
        "ok": True,
        "status": "ok",
        "boot_id": "rh-boot-9",
        "draining": False,
        "connector_metrics": {},
        "ingest_metrics": {},
    }
    bridge_ok = {
        "ok": True,
        "status": "ok",
        "boot_id": "lb-boot-9",
        "draining": False,
        "bridge_mcp_mode": "forward_migrated",
        "route_metrics": {},
        "legacy_forwarded_calls_by_route": {},
        "legacy_forwarded_ingests_by_target": {},
    }

    # Sample 0: both health endpoints valid -> t_metrics_live opens, BUT public_stdio file failed to read (`None`)
    st0 = ops_status_mod.update_short_observation_state(
        None,
        research_host_status=200,
        research_host_health=host_ok,
        legacy_bridge_status=200,
        legacy_bridge_health=bridge_ok,
        public_stdio_metrics=None,
        now=t0,
    )
    assert st0["t_metrics_live"] is not None
    assert st0["public_stdio_baseline_established"] is False
    assert st0["public_stdio_sources"] == {}

    # Sample 1: public_stdio recovers with pre-existing historical counts -> ONLY establishes baseline (accumulated == 0)!
    st1 = ops_status_mod.update_short_observation_state(
        st0,
        research_host_status=200,
        research_host_health=host_ok,
        legacy_bridge_status=200,
        legacy_bridge_health=bridge_ok,
        public_stdio_metrics={
            "dalton_sec": {
                "series_id": "s-9",
                "workers": {"w1": {"requests": 50, "ok": 48, "failures": 2, "timeouts": 0}},
            }
        },
        now=t1,
    )
    assert st1["public_stdio_baseline_established"] is True
    sec1 = st1["public_stdio_sources"]["dalton_sec"]
    assert sec1["baseline_established"] is True
    assert sec1["accumulated"] == {"requests": 0, "ok": 0, "failures": 0, "timeouts": 0}

    # Sample 2: post-recovery increment (including a second worker `w2`) -> accumulates ONLY the delta!
    st2 = ops_status_mod.update_short_observation_state(
        st1,
        research_host_status=200,
        research_host_health=host_ok,
        legacy_bridge_status=200,
        legacy_bridge_health=bridge_ok,
        public_stdio_metrics={
            "dalton_sec": {
                "series_id": "s-9",
                "workers": {
                    "w1": {"requests": 52, "ok": 49, "failures": 3, "timeouts": 1},
                    "w2": {"requests": 2, "ok": 2, "failures": 0, "timeouts": 0},
                },
            }
        },
        now=t2,
    )
    sec2 = st2["public_stdio_sources"]["dalton_sec"]
    assert sec2["accumulated"] == {"requests": 4, "ok": 3, "failures": 1, "timeouts": 1}
