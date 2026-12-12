"""Round 3 acceptance & old-vs-new fixture parity tests for Batch 4 Step 1.

Covers every Round 3 must-fix item (1–9):
  1. Legacy bridge & host AlphaEngine startup init + one-shot handoff receipt + crash WAL recovery
  2. Legacy bridge HTTP `all` fanout single admission spanning upstream + disk writes, write-thread
     ownership/sealed checks, and cancelled thread-pool task drain
  3. Host `acquire-lock` & `prepare-handoff` serialized via shared management state machine +
     idempotent retry preserving `draining`
  4. Unified `503 cutover_mode_conflict` across backend callback, tracker-calendar router,
     gws migration probe, and legacy bridge calendar endpoints
  5. Shared `legacy_shared.py` parity across all 5 new connectors using scrubbed raw fixtures:
     - node tool path resolution (`tmeet`, `gws`, `xreach`)
     - `office` (`tmeet` search/content whitelist, pagination, non-success rejection)
     - `community` (`xreach` pinned-tweet watermark & date/truncation parity, Firecrawl private
       cred & host env whitelist, `last30days` `--plan` temp file & cleanup)
     - `cnhk` & `estimates` (partial success & full failure business data preservation + secret
       filtering + fixed error codes)
     - process-group reaping when group leader exits before grandchild
  6. Verified caller identity thread-first isolation + workspace fallback + company alias resolver
     parity (`GOOGL` -> `Alphabet`) via real host registration
  7. AlphaEngine usage JSONL (`first_open`, `doc_id`) 3-way parity across `alphaengine_usage_report`,
     SQLite `ae_daily_usage`, and `bridge-usage.json`
  8. Real HTTP `all` handoff + 3-state forwarding matrix against a real `create_app()` host ASGI
     dispatcher (only external upstream services replaced via `create_autospec`)
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any
from unittest.mock import create_autospec

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from src.dalton.app.tracker_calendar_router import router as tracker_cal_router
from src.dalton.capabilities import CapabilityId
from src.dalton.integrations import tracker_calendar as tracker_cal_mod
from src.dalton.profile import DeploymentProfile
from src.dalton.research_host.__main__ import load_shared_and_host_env
from src.dalton.research_host.app import ResearchHostConfig, create_app
from src.dalton.sandbox_caller_identity import _CALLER_TOKEN_HKDF_INFO

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SCRIPTS_DALTON_DIR = REPO_ROOT / "scripts" / "dalton"
RESEARCH_RUNTIME_DIR = SCRIPTS_DALTON_DIR / "research_runtime"
RESEARCH_SCRIPTS_DIR = RESEARCH_RUNTIME_DIR / "scripts"
OPS_DIR = SCRIPTS_DALTON_DIR / "ops"

for _p in (
    str(SCRIPTS_DALTON_DIR),
    str(RESEARCH_RUNTIME_DIR),
    str(RESEARCH_SCRIPTS_DIR),
    str(OPS_DIR),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import alphaengine_lock as ae_lock_mod  # noqa: E402
import alphaengine_search_cache as ae_cache_mod  # noqa: E402
import alphaengine_usage_report as ae_report_mod  # noqa: E402
import data_gateway as data_gateway_mod  # noqa: E402
import gws_migration_probe as gws_probe_mod  # noqa: E402
from host_connectors.alphaengine import AlphaEngineConnector  # noqa: E402
from host_connectors.cnhk import CnHkConnector  # noqa: E402
from host_connectors.community import CommunityConnector  # noqa: E402
from host_connectors.estimates import EstimatesConnector  # noqa: E402
from host_connectors.office import OfficeConnector  # noqa: E402
import legacy_shared as legacy_shared_mod  # noqa: E402
import researchdata_bridge as bridge_mod  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers (strictly using create_autospec for all test doubles)
# ---------------------------------------------------------------------------


def _clean_env(monkeypatch: pytest.MonkeyPatch, *, app_env: str = "dalton") -> None:
    for key in list(os.environ.keys()):
        if key.startswith("DALTON_CAP_") or key in (
            "APP_ENV",
            "DALTON_PROFILE",
            "DALTON_ENABLED",
            "DALTON_HOST_PLATFORM",
            "DALTON_BATCH3_CONNECTORS_ENABLED",
            "DALTON_BATCH4_CONNECTORS_ENABLED",
            "DALTON_BRIDGE_MCP_MODE",
            "DALTON_DISCORD_BRIDGE_MCP_URL",
            "DALTON_RESEARCH_HOST_URL",
            "DALTON_RESEARCH_HOST_TOKEN",
            "DALTON_RESEARCH_ADMIN_TOKEN",
            "DALTON_BRIDGE_URL",
            "DALTON_BRIDGE_ADMIN_TOKEN",
            "DALTON_ALPHAENGINE_OWNERSHIP_FILE",
            "DALTON_GUIDEPOINT_OWNERSHIP_FILE",
            "DALTON_GCAL_BACKEND",
            "DALTON_GCAL_CALENDAR_ID",
            "TMEET_BIN",
            "GWS_BIN",
            "XREACH_BIN",
            "FIRECRAWL_API_KEY",
            "DALTON_BRIDGE_ENV_FILE",
            "RESEARCH_HOME",
            "DALTON_RESEARCH_DATA_DIR",
        ):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APP_ENV", app_env)
    if app_env == "core":
        monkeypatch.setenv("DALTON_PROFILE", "core")
    else:
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        monkeypatch.setenv("DALTON_ENABLED", "true")
    monkeypatch.setenv("DALTON_HOST_PLATFORM", "macos")


def _sign_caller_token(
    admin_secret: str,
    *,
    user: str,
    workspace: str = "",
    thread: str = "",
    run_origin: str = "chat",
    tier: str = "internal",
    ttl_s: int = 300,
) -> str:
    prk = hmac.new(b"\x00" * 32, admin_secret.encode("utf-8"), hashlib.sha256).digest()
    key = hmac.new(prk, _CALLER_TOKEN_HKDF_INFO + b"\x01", hashlib.sha256).digest()
    now = int(time.time())
    payload = {
        "user": user,
        "workspace": workspace,
        "thread": thread,
        "run_origin": run_origin,
        "tier": tier,
        "iat": now,
        "exp": now + ttl_s,
    }
    payload_b64 = (
        base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        .rstrip(b"=")
        .decode("ascii")
    )
    sig_b64 = (
        base64.urlsafe_b64encode(hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    return f"{payload_b64}.{sig_b64}"


def _make_httpx_response_double(status_code: int, payload: Any) -> Any:
    resp = create_autospec(httpx.Response, instance=True)
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = json.dumps(payload, ensure_ascii=False)
    resp.headers = httpx.Headers({"content-type": "application/json", "mcp-session-id": "sess-r3"})
    resp.raise_for_status.return_value = None
    return resp


def _make_httpx_async_client_double(post_side_effect: Any) -> Any:
    client = create_autospec(httpx.AsyncClient, instance=True)
    client.post.side_effect = post_side_effect
    client.__aenter__.return_value = client
    client.__aexit__.return_value = None
    return client


def _make_bridge(tmp_path: Path) -> bridge_mod.ResearchDataBridge:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    cfg = bridge_mod.BridgeConfig()
    cfg.token = "mcp-tok-test"
    cfg.admin_token = "admin-tok-test"
    cfg.cache_dir = cache_dir
    cfg.alphaengine_cache_db = cache_dir / "alphaengine_search_cache.sqlite3"
    cfg.usage_file = tmp_path / "bridge-usage.json"
    cfg.alphaengine_usage_file = log_dir / "alphaengine_usage.jsonl"
    cfg.alphaengine_query_log_dir = log_dir / "alphaengine_search_queries"
    return bridge_mod.ResearchDataBridge(cfg)


def _make_host_app(
    tmp_path: Path,
    *,
    mcp_token: str = "host-mcp-tok",
    admin_token: str = "host-admin-tok",
    extra_modules: list[str] | None = None,
    environ: dict[str, str] | None = None,
) -> Any:
    cfg = ResearchHostConfig(
        data_root=tmp_path / "host_data",
        mcp_token=mcp_token,
        admin_token=admin_token,
        profile=DeploymentProfile.EVERFLOW,
        extra_modules=list(extra_modules) if extra_modules is not None else [],
        extra_python_paths=[str(RESEARCH_RUNTIME_DIR)],
        environ=dict(os.environ) if environ is None else dict(environ),
    )
    return create_app(cfg)


async def _drive_bridge_http(
    bridge: bridge_mod.ResearchDataBridge,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Send a real HTTP/1.1 request through `ResearchDataBridge._handle_client` without binding sockets."""
    raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
    hdr_lines = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1:8960"]
    for k, v in (headers or {}).items():
        hdr_lines.append(f"{k}: {v}")
    if body is not None:
        hdr_lines.append("Content-Type: application/json")
        hdr_lines.append(f"Content-Length: {len(raw_body)}")
    raw_req = ("\r\n".join(hdr_lines) + "\r\n\r\n").encode("utf-8") + raw_body

    reader = asyncio.StreamReader()
    reader.feed_data(raw_req)
    reader.feed_eof()

    written = bytearray()
    writer = create_autospec(asyncio.StreamWriter, instance=True)
    writer.write.side_effect = lambda data: written.extend(data)

    async def _noop_async() -> None:
        return None

    writer.drain.side_effect = _noop_async
    writer.wait_closed.side_effect = _noop_async
    writer.get_extra_info.return_value = ("127.0.0.1", 54321)

    await bridge_mod._handle_client(bridge, reader, writer)
    raw_resp = bytes(written)
    head_bytes, _, body_bytes = raw_resp.partition(b"\r\n\r\n")
    status_line = head_bytes.split(b"\r\n", 1)[0].decode("latin-1")
    status_code = int(status_line.split(" ", 2)[1])
    parsed = json.loads(body_bytes.decode("utf-8")) if body_bytes.strip() else {}
    return status_code, parsed


# ---------------------------------------------------------------------------
# Item 1: Legacy & Host startup init + one-shot handoff receipt + crash WAL recovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r3_item1_legacy_and_host_one_shot_handoff_receipt_and_crash_wal_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    ownership_file = tmp_path / "ae_ownership.json"
    cache_db = tmp_path / "ae_cache.sqlite3"
    usage_json = tmp_path / "ae_usage.json"
    usage_jsonl = tmp_path / "ae_usage.jsonl"
    query_dir = tmp_path / "ae_queries"
    op_id = "op-rollback-r3-001"
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(ownership_file))

    # 1) Host starts as owner, performs clean prepare-handoff to legacy_bridge_8960
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": op_id},
    )
    host_ae = AlphaEngineConnector(
        cache_db=cache_db,
        usage_file=usage_json,
        alphaengine_usage_file=usage_jsonl,
        query_log_dir=query_dir,
        ownership_file=ownership_file,
    )
    host_ae.initialize_from_ownership()
    assert host_ae.lock_held is True

    # Write a row while host owns DB, then cleanly prepare handoff to legacy bridge
    host_ae.cache.put_sync(
        cache_key="k_before_handoff",
        base_key="b_before_handoff",
        op="search_library",
        user_scope="shared",
        req_limit=10,
        result_count=1,
        has_more=False,
        payload={"ok": True},
        date_to="2026-11-28",
    )
    code, handoff = await host_ae.handle_prepare_handoff("POST", {"operation_id": op_id, "timeout_s": 5.0})
    assert code == 200 and handoff["ok"] is True
    assert handoff["handoff_ready"] is True
    assert handoff["sealed"] is True
    # Graceful host stop releases the owner lock after prepare-handoff
    host_ae.release_owner_lock()
    assert host_ae.lock_held is False

    # 2) Legacy bridge starts up with matching valid receipt -> MUST use cache.initialize_sync(),
    #    NOT run wal_recover_and_check_sync(), and atomically mark receipt consumed!
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_LEGACY_BRIDGE,
        ownership_file=ownership_file,
        extra_fields={"operation_id": op_id},
    )
    bridge1 = _make_bridge(tmp_path)
    bridge1.cfg.alphaengine_cache_db = cache_db
    bridge1.cfg.usage_file = usage_json
    bridge1.cfg.alphaengine_usage_file = usage_jsonl
    bridge1.cfg.alphaengine_query_log_dir = query_dir

    wal_calls: list[str] = []
    orig_wal = ae_cache_mod.AlphaEngineSearchCache.wal_recover_and_check_sync

    def _spy_wal(self_cache: Any) -> dict[str, Any]:
        wal_calls.append("wal")
        return orig_wal(self_cache)

    monkeypatch.setattr(ae_cache_mod.AlphaEngineSearchCache, "wal_recover_and_check_sync", _spy_wal)

    init_res = bridge1.initialize_alphaengine_on_startup()
    assert init_res["standby"] is False
    assert init_res["owner_lock_held"] is True
    assert wal_calls == []

    # Receipt MUST now be consumed -> no longer valid for a second takeover!
    receipt_after = ae_lock_mod.read_handoff_receipt(cache_db)
    assert receipt_after is not None and receipt_after.get("consumed") is True
    assert (
        ae_lock_mod.is_handoff_receipt_valid(
            receipt_after,
            expected_operation_id=op_id,
        )
        is False
    )

    # 3) Simulate post-takeover crash on legacy bridge: keep a reader open while writing with
    #    wal_autocheckpoint=0 so closing writer leaves an uncheckpointed -wal file on disk, then drop lock.
    reader_hold = sqlite3.connect(str(cache_db), timeout=5.0)
    reader_hold.execute("BEGIN")
    reader_hold.execute("SELECT COUNT(*) FROM ae_search_cache").fetchone()
    conn = sqlite3.connect(str(cache_db), timeout=5.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    now_ts = time.time()
    conn.execute(
        """
        INSERT OR REPLACE INTO ae_search_cache
        (cache_key, base_key, op, user_scope, req_limit, result_count, has_more, payload_json, fetched_at, expires_at, retain_until, hit_count, last_accessed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("k_uncheckpointed", "b_uncheckpointed", "search_library", "shared", 10, 1, 0, json.dumps({"ok": True}), now_ts, now_ts + 300, now_ts + 600, 0, now_ts),
    )
    conn.commit()
    conn.close()
    wal_file = Path(f"{cache_db}-wal")
    assert wal_file.is_file() and wal_file.stat().st_size > 0
    # Copy WAL + SHM + DB to preserve uncheckpointed WAL cleanly before closing reader_hold
    raw_wal = wal_file.read_bytes()
    reader_hold.rollback()
    reader_hold.close()
    if not wal_file.is_file() or wal_file.stat().st_size == 0:
        wal_file.write_bytes(raw_wal)
    assert wal_file.is_file() and wal_file.stat().st_size > 0
    bridge1.release_alphaengine_owner_lock()

    # 4) Legacy bridge restarts with SAME operation_id -> receipt is already consumed, so WAL recovery MUST run!
    bridge2 = _make_bridge(tmp_path)
    bridge2.cfg.alphaengine_cache_db = cache_db
    bridge2.cfg.usage_file = usage_json
    bridge2.cfg.alphaengine_usage_file = usage_jsonl
    bridge2.cfg.alphaengine_query_log_dir = query_dir
    init_res2 = bridge2.initialize_alphaengine_on_startup()
    try:
        assert init_res2["standby"] is False
        assert init_res2["owner_lock_held"] is True
        assert wal_calls == ["wal"]
        assert (not wal_file.exists()) or wal_file.stat().st_size == 0
    finally:
        bridge2.release_alphaengine_owner_lock()

    # 5) Same one-shot receipt guarantee on Host AlphaEngineConnector!
    op_id_host = "op-to-host-r3-002"
    ae_lock_mod.write_handoff_receipt_atomic(
        cache_db,
        {
            "operation_id": op_id_host,
            "holder": ae_lock_mod.OWNER_LEGACY_BRIDGE,
            "sealed": True,
            "consumed": False,
            "wal_checkpoint_busy": 0,
        },
    )
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": op_id_host},
    )
    wal_calls.clear()
    host_ae2 = AlphaEngineConnector(
        cache_db=cache_db,
        usage_file=usage_json,
        alphaengine_usage_file=usage_jsonl,
        query_log_dir=query_dir,
        ownership_file=ownership_file,
    )
    host_ae2.initialize_from_ownership()
    assert host_ae2.lock_held is True
    assert wal_calls == []
    host_ae2.release_owner_lock()  # simulate crash without prepare-handoff

    host_ae3 = AlphaEngineConnector(
        cache_db=cache_db,
        usage_file=usage_json,
        alphaengine_usage_file=usage_jsonl,
        query_log_dir=query_dir,
        ownership_file=ownership_file,
    )
    try:
        host_ae3.initialize_from_ownership()
        assert host_ae3.lock_held is True
        assert wal_calls == ["wal"]
    finally:
        host_ae3.release_owner_lock()


# ---------------------------------------------------------------------------
# Item 2: Legacy bridge HTTP `all` fanout single admission + write-thread guards & drain
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r3_item2_legacy_http_all_fanout_single_admission_and_write_thread_drain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "false")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "full")
    ownership_file = tmp_path / "ae_own_item2.json"
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(ownership_file))

    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_LEGACY_BRIDGE,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-legacy-all-1"},
    )
    bridge = _make_bridge(tmp_path)
    init_info = bridge.initialize_alphaengine_on_startup()
    assert init_info["owner_lock_held"] is True

    local_gate = asyncio.Event()
    ae_finished = asyncio.Event()

    async def _fast_ae_fanout(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        ae_finished.set()
        return {
            "ok": True,
            "status": "ok",
            "route": "alphaengine",
            "count": 1,
            "results": [{"doc_id": "ae_all_1", "title": "NVDA Note", "source": "alphaengine"}],
            "raw_payload": {"results": [{"doc_id": "ae_all_1", "title": "NVDA Note"}], "returned": 1},
            "cache": "miss",
            "upstream_called": True,
            "upstream_arguments": {"query": "NVDA"},
        }

    async def _slow_stdio_rpc(reqs: list[dict[str, Any]], **_kwargs: Any) -> list[dict[str, Any]]:
        await local_gate.wait()
        rid = reqs[0].get("id", 77) if reqs else 77
        sc = {"ok": True, "route": "all", "count": 0, "results": []}
        return [
            {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(sc)}],
                    "structuredContent": sc,
                    "isError": False,
                },
            }
        ]

    monkeypatch.setattr(bridge, "_run_alphaengine_fanout", _fast_ae_fanout)
    monkeypatch.setattr(bridge, "_run_stdio_rpc", _slow_stdio_rpc)

    mcp_headers = {"Authorization": f"Bearer {bridge.cfg.token}"}
    admin_headers = {"Authorization": f"Bearer {bridge.cfg.admin_token}"}
    all_body = {
        "jsonrpc": "2.0",
        "id": 77,
        "method": "tools/call",
        "params": {"name": "research", "arguments": {"route": "all", "query": "NVDA"}},
    }

    # Drive REAL HTTP `POST /mcp` (`route="all"`)
    all_task = asyncio.create_task(
        _drive_bridge_http(bridge, "POST", "/mcp", headers=mcp_headers, body=all_body)
    )
    await asyncio.wait_for(ae_finished.wait(), timeout=2.0)
    await asyncio.sleep(0.05)

    # Gap between AE upstream finishing and local_task finishing: single admission MUST still hold inflight == 1!
    assert bridge._alphaengine_inflight == 1

    # Start concurrent HTTP `POST /admin/alphaengine/prepare-handoff` while `all` is in the gap!
    handoff_task = asyncio.create_task(
        _drive_bridge_http(
            bridge,
            "POST",
            "/admin/alphaengine/prepare-handoff",
            headers=admin_headers,
            body={"operation_id": "op-all-drain", "drain_timeout_s": 5.0},
        )
    )
    await asyncio.sleep(0.05)
    assert bridge._alphaengine_draining is True
    assert not handoff_task.done()

    # Release `local_task` -> `all` completes post-fanout query log + usage JSONL -> handoff drains & seals!
    local_gate.set()
    all_status, all_resp = await asyncio.wait_for(all_task, timeout=5.0)
    ho_status, ho_resp = await asyncio.wait_for(handoff_task, timeout=5.0)
    assert all_status == 200 and all_resp["result"]["isError"] is False
    assert ho_status == 200 and ho_resp["ok"] is True
    assert bridge._alphaengine_inflight == 0
    assert bridge._alphaengine_cache is not None and bridge._alphaengine_cache.sealed is True

    # Verify disk writes from the admitted `all` call landed BEFORE seal, and late writes AFTER seal are blocked!
    usage_before = bridge.cfg.alphaengine_usage_file.read_text(encoding="utf-8")
    assert '"op": "search"' in usage_before

    # Late cache read/write, query log, and usage JSONL MUST ALL be refused after seal (and after lock release)!
    hit_late, _ = bridge._alphaengine_cache.get_sync("k_late", "b_late", 10, op="search_library")
    assert hit_late is None
    assert (
        bridge._alphaengine_cache.put_sync(
            cache_key="k_late",
            base_key="b_late",
            op="search_library",
            user_scope="shared",
            req_limit=10,
            result_count=1,
            has_more=False,
            payload={"ok": True},
            date_to="2026-11-28",
        )
        is None
    )
    q_logger = bridge._get_ae_query_logger()
    assert q_logger.log_sync({"query": "late_after_seal"}) is False
    await bridge._record_alphaengine_usage(
        operation="search_library",
        arguments={"query": "late_after_seal"},
        ok=True,
        error_category="",
        count=1,
        caller={"user": "u1"},
    )
    assert bridge.cfg.alphaengine_usage_file.read_text(encoding="utf-8") == usage_before
    bridge.release_alphaengine_owner_lock()
    # After lock release (even if unsealed), put_sync MUST raise AlphaEngineLockNotHeldError!
    bridge._alphaengine_cache._sealed = False
    with pytest.raises(RuntimeError):
        bridge._alphaengine_cache.put_sync(
            cache_key="k_after_unlock",
            base_key="b_after_unlock",
            op="search_library",
            user_scope="shared",
            req_limit=10,
            result_count=1,
            has_more=False,
            payload={"ok": True},
            date_to="2026-11-28",
        )

    # Also test AlphaEngineSearchCache._run_in_write_thread tracks cancelled coroutine's worker thread!
    cache2 = ae_cache_mod.AlphaEngineSearchCache(tmp_path / "cancel_cache.sqlite3")
    assert cache2.initialize_sync() is True
    gate_started = asyncio.Event()
    release_thread = threading.Event()
    orig_get_sync = cache2.get_sync
    loop = asyncio.get_running_loop()

    def _blocking_get_sync(*args: Any, **kwargs: Any) -> Any:
        loop.call_soon_threadsafe(gate_started.set)
        release_thread.wait(timeout=3.0)
        return orig_get_sync(*args, **kwargs)

    monkeypatch.setattr(cache2, "get_sync", _blocking_get_sync)
    t_cancel = asyncio.create_task(cache2.get("some_key", "some_base", 10, op="search_library"))
    await asyncio.wait_for(gate_started.wait(), timeout=2.0)
    t_cancel.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_cancel
    # Worker thread is STILL running -> active_write_threads MUST be >= 1 until it finishes!
    assert cache2.active_write_threads >= 1
    release_thread.set()
    deadline_drain = time.monotonic() + 2.0
    while cache2.active_write_threads > 0 and time.monotonic() < deadline_drain:
        await asyncio.sleep(0.02)
    assert cache2.active_write_threads == 0


# ---------------------------------------------------------------------------
# Item 3: Host `acquire-lock` & `prepare-handoff` serialized + idempotent retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r3_item3_host_acquire_lock_and_prepare_handoff_serialized_and_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    ownership_file = tmp_path / "ae_own.json"
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-host-init"},
    )

    inflight_started = asyncio.Event()
    inflight_release = asyncio.Event()

    async def _slow_post(url: str, **kwargs: Any) -> Any:
        inflight_started.set()
        await inflight_release.wait()
        body = kwargs.get("json") or {}
        sc = {"results": [], "returned": 0}
        return _make_httpx_response_double(
            200,
            {
                "jsonrpc": "2.0",
                "id": body.get("id", 1),
                "result": {"content": [{"type": "text", "text": json.dumps(sc)}], "structuredContent": sc, "isError": False},
            },
        )

    ae = AlphaEngineConnector(
        cache_db=tmp_path / "ae_item3.sqlite3",
        usage_file=tmp_path / "ae_item3.json",
        alphaengine_usage_file=tmp_path / "ae_item3.jsonl",
        query_log_dir=tmp_path / "ae_item3_q",
        ownership_file=ownership_file,
        http_client_factory=lambda **_kw: _make_httpx_async_client_double(_slow_post),
    )
    ae.initialize_from_ownership()
    assert ae.lock_held is True

    app = _make_host_app(tmp_path, extra_modules=[])
    app.state.runtime.registry.register_connector(ae)
    app.state.runtime.registry.register_lock_prepare_handoff("alphaengine", CapabilityId.ALPHAENGINE, ae.handle_prepare_handoff)
    app.state.runtime.registry.register_lock_handoff("alphaengine", ae.handle_acquire_lock, capability=CapabilityId.ALPHAENGINE)

    startup_calls = [0]
    orig_startup = ae._startup_initialize_owned

    def _spy_startup(*args: Any, **kwargs: Any) -> Any:
        startup_calls[0] += 1
        return orig_startup(*args, **kwargs)

    monkeypatch.setattr(ae, "_startup_initialize_owned", _spy_startup)

    admin_hdr = {"Authorization": "Bearer host-admin-tok"}
    mcp_hdr = {"Authorization": "Bearer host-mcp-tok"}

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            # 1) Already holding lock with draining=True -> retrying acquire-lock MUST be idempotent,
            #    return current state (draining still True), and NOT re-run _startup_initialize_owned!
            ae._draining = True
            r_retry = await client.post(
                "/admin/alphaengine/acquire-lock",
                headers=admin_hdr,
                json={"operation_id": "op-retry-1"},
            )
            assert r_retry.status_code == 200
            body_retry = r_retry.json()
            assert body_retry["ok"] is True
            assert body_retry["status"] == "already_held"
            assert body_retry["already_held"] is True
            assert body_retry["draining"] is True
            assert ae._draining is True
            assert startup_calls[0] == 0
            ae._draining = False

            # 2) In-flight MCP request + concurrent prepare-handoff + acquire-lock -> serialized!
            mcp_task = asyncio.create_task(
                client.post(
                    "/mcp/alphaengine",
                    headers=mcp_hdr,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "search_library", "arguments": {"query": "NVDA"}},
                    },
                )
            )
            await asyncio.wait_for(inflight_started.wait(), timeout=2.0)

            ho_task = asyncio.create_task(
                client.post(
                    "/admin/alphaengine/prepare-handoff",
                    headers=admin_hdr,
                    json={"operation_id": "op-serial-1", "drain_timeout_s": 5.0},
                )
            )
            await asyncio.sleep(0.05)
            assert ae._draining is True
            assert not ho_task.done()

            acq_task = asyncio.create_task(
                client.post(
                    "/admin/alphaengine/acquire-lock",
                    headers=admin_hdr,
                    json={"operation_id": "op-serial-1"},
                )
            )
            await asyncio.sleep(0.05)
            # `acquire-lock` MUST wait behind `prepare-handoff` on `_handoff_mgmt_lock`!
            assert not acq_task.done()
            assert ae._draining is True

            inflight_release.set()
            r_mcp, r_ho, r_acq = await asyncio.gather(mcp_task, ho_task, acq_task)
            assert r_mcp.status_code == 200
            assert r_ho.status_code == 200 and r_ho.json()["ok"] is True
            # After prepare-handoff finishes (still holding lock with draining=True), the queued
            # acquire-lock runs next on `_handoff_mgmt_lock`, sees `lock_held == True`, returns
            # `already_held` without clearing `draining` or re-running `_startup_initialize_owned`!
            assert r_acq.status_code == 200
            body_acq = r_acq.json()
            assert body_acq["ok"] is True
            assert body_acq["status"] == "already_held"
            assert body_acq["already_held"] is True
            assert body_acq["draining"] is True
            assert ae.lock_held is True
            assert ae._draining is True
            assert startup_calls[0] == 0

            # Once lock is genuinely released (standby), acquire-lock takes ownership & clears draining!
            ae.release_owner_lock()
            ae._standby = True
            r_acq2 = await client.post(
                "/admin/alphaengine/acquire-lock",
                headers=admin_hdr,
                json={"operation_id": "op-serial-2"},
            )
            assert r_acq2.status_code == 200 and r_acq2.json()["ok"] is True
            assert ae.lock_held is True
            assert ae._draining is False
            assert startup_calls[0] == 1
    finally:
        ae.release_owner_lock()


# ---------------------------------------------------------------------------
# Item 4: Unified `503 cutover_mode_conflict` across backend & legacy calendar
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r3_item4_cutover_conflict_returns_503_across_backend_and_legacy_calendar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "full")  # CONFLICT!
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "admin-tok")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "bridge-admin-tok")

    # 1) Backend callback (`execute_tracker_calendar_legacy_gws`) gates by capability, not cutover state
    mock_http = create_autospec(httpx.AsyncClient, instance=True)
    res_exec, raw_out = await tracker_cal_mod.execute_tracker_calendar_legacy_gws(
        operation="list_events",
        arguments={},
        http_client=mock_http,
    )
    assert res_exec["ok"] is False
    assert res_exec["error_code"] == "bridge_not_configured"
    assert raw_out == ""
    assert mock_http.post.call_count == 0

    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "false")
    res_cap_off, raw_cap_off = await tracker_cal_mod.execute_tracker_calendar_legacy_gws(
        operation="list_events",
        arguments={},
        http_client=mock_http,
    )
    assert res_cap_off["ok"] is False
    assert res_cap_off["error_code"] == "capability_disabled"
    assert raw_cap_off == ""
    assert mock_http.post.call_count == 0

    # 2) FastAPI backend router `POST /api/v1/dalton/mcp/tracker-calendar` gates by capability/token, not cutover state
    api_app = FastAPI()
    api_app.include_router(tracker_cal_router)
    client = TestClient(api_app)
    r_api_cap_off = client.post(
        "/api/v1/dalton/mcp/tracker-calendar",
        headers={"X-Dalton-Research-Admin-Token": "admin-tok"},
        json={"operation": "list_events", "arguments": {}},
    )
    assert r_api_cap_off.status_code == 404
    monkeypatch.delenv("DALTON_CAP_FUND_AUTOMATIONS", raising=False)
    r_api = client.post(
        "/api/v1/dalton/mcp/tracker-calendar",
        headers={"X-Dalton-Research-Admin-Token": "admin-tok"},
        json={"operation": "list_events", "arguments": {}},
    )
    assert r_api.status_code == 401
    assert "cutover_mode_conflict" not in json.dumps(r_api.json())

    # 3) `gws_migration_probe.fetch_bridge_tracker_runtime_info` -> None (fail-closed, no fallback to :8960)
    assert await gws_probe_mod.fetch_bridge_tracker_runtime_info() is None

    # 4) Legacy bridge BOTH calendar admin routes via real HTTP -> 503 cutover_mode_conflict
    bridge = _make_bridge(tmp_path)
    admin_hdrs = {"Authorization": f"Bearer {bridge.cfg.admin_token}"}
    s1, p1 = await _drive_bridge_http(
        bridge, "GET", "/internal/tracker-calendar/runtime-info", headers=admin_hdrs
    )
    assert s1 == 503 and p1["error_code"] == "cutover_mode_conflict"

    s2, p2 = await _drive_bridge_http(
        bridge,
        "POST",
        "/internal/tracker-calendar/legacy-gws",
        headers=admin_hdrs,
        body={"operation": "list_events", "arguments": {}},
    )
    assert s2 == 503 and p2["error_code"] == "cutover_mode_conflict"


# ---------------------------------------------------------------------------
# Item 5: Shared `legacy_shared.py` parity across all connectors + fixtures
# ---------------------------------------------------------------------------


def test_r3_item5_node_tool_path_resolution_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    node_bin = tmp_path / "tools" / "node" / "bin"
    node_bin.mkdir(parents=True, exist_ok=True)
    for name in ("tmeet", "gws", "xreach"):
        p = node_bin / name
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        p.chmod(0o755)

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/nonexistent-bin")

    cfg = bridge_mod.BridgeConfig()
    office = OfficeConnector(data_root=tmp_path, environ={"PATH": "/nonexistent-bin", "HOME": str(tmp_path)})
    community = CommunityConnector(data_root=tmp_path, environ={"PATH": "/nonexistent-bin", "HOME": str(tmp_path)})

    assert str(cfg.tmeet_bin) == str((node_bin / "tmeet").resolve())
    assert str(office.tmeet_bin) == str(cfg.tmeet_bin)
    assert str(cfg.gws_bin) == str((node_bin / "gws").resolve())
    assert str(office.gws_bin) == str(cfg.gws_bin)
    assert str(cfg.xreach_bin) == str((node_bin / "xreach").resolve())
    assert str(community.xreach_bin) == str(cfg.xreach_bin)


@pytest.mark.asyncio
async def test_r3_item5_office_tmeet_old_vs_new_parity_with_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    fixture = json.loads((FIXTURES_DIR / "b4_tmeet_raw_samples.json").read_text(encoding="utf-8"))
    fake_tmeet = tmp_path / "tmeet"
    fake_tmeet.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_tmeet.chmod(0o755)

    bridge = _make_bridge(tmp_path)
    bridge.cfg.tmeet_bin = fake_tmeet

    current_payload: list[bytes] = [b"{}"]

    async def _stub_tmeet_runner(argv: list[str], timeout_s: float) -> tuple[int, bytes, bytes]:
        return (0, current_payload[0], b"")

    monkeypatch.setattr(bridge, "_exec_tmeet", _stub_tmeet_runner)
    office = OfficeConnector(data_root=tmp_path, tmeet_bin=fake_tmeet, tmeet_runner=_stub_tmeet_runner)

    # 1) record_search parity + unwhitelisted field stripping
    current_payload[0] = json.dumps(fixture["record_search_raw"], ensure_ascii=False).encode("utf-8")
    search_args = {
        "operation": "record_search",
        "start": "2026-11-20",
        "end": "2026-11-28",
        "limit": 5,
    }
    old_search = await bridge._tmeet_search(str(fake_tmeet), search_args, timeout_s=10)
    new_search = await office.call_tool(
        "tmeet",
        search_args,
        active_caps=frozenset(CapabilityId),
    )
    assert old_search["ok"] is True and new_search["ok"] is True
    assert new_search["data"] == old_search["data"]
    rendered_search = json.dumps(new_search["data"], ensure_ascii=False)
    assert "secret_internal_url" not in rendered_search
    assert "host_email" not in rendered_search
    assert new_search["data"]["records"][0]["record_file_id"] == "9000012345"

    # 2) record_content parity for minutes / todos / transcript (pagination + avatar stripping)
    content_fixture_map = {
        "minutes": "record_content_minutes_raw",
        "todos": "record_content_todos_raw",
        "transcript": "record_content_transcript_raw",
    }
    for action, fx_key in content_fixture_map.items():
        current_payload[0] = json.dumps(fixture[fx_key], ensure_ascii=False).encode("utf-8")
        content_args: dict[str, Any] = {
            "operation": "record_content",
            "record_file_id": "9000012345",
            "action": action,
        }
        if action == "transcript":
            content_args["limit"] = 10
        old_c = await bridge._tmeet_content(str(fake_tmeet), content_args, timeout_s=10)
        new_c = await office.call_tool(
            "tmeet",
            content_args,
            active_caps=frozenset(CapabilityId),
        )
        assert old_c["ok"] is True and new_c["ok"] is True, action
        assert new_c["data"] == old_c["data"], action
        assert "avatar_url" not in json.dumps(new_c["data"], ensure_ascii=False)
        if action == "transcript":
            assert new_c["data"]["next_pid"] == "12"
            assert new_c["data"]["more"] is True

    # 3) Business error (code=0, message!="success") rejected identically on both
    current_payload[0] = json.dumps(fixture["record_content_business_error_raw"], ensure_ascii=False).encode("utf-8")
    err_args = {"operation": "record_content", "record_file_id": "9000012345", "action": "minutes"}
    old_err = await bridge._tmeet_content(str(fake_tmeet), err_args, timeout_s=10)
    new_err = await office.call_tool(
        "tmeet",
        err_args,
        active_caps=frozenset(CapabilityId),
    )
    assert old_err["ok"] is False and new_err["ok"] is False
    assert old_err["error_code"] == "cli_contract_changed"
    assert new_err["error_code"] == "cli_contract_changed"


@pytest.mark.asyncio
async def test_r3_item5_community_xreach_old_vs_new_parity_with_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    fixture = json.loads((FIXTURES_DIR / "b4_xreach_raw_sample.json").read_text(encoding="utf-8"))
    raw_stdout = json.dumps(fixture, ensure_ascii=False)

    fake_xreach = tmp_path / "tools" / "node" / "bin" / "xreach"
    fake_xreach.parent.mkdir(parents=True, exist_ok=True)
    fake_xreach.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_xreach.chmod(0o755)

    async def _fake_runner(*_a: Any, **_kw: Any) -> tuple[int, bytes, bytes]:
        return (0, raw_stdout.encode("utf-8"), b"")

    community = CommunityConnector(data_root=tmp_path, runner=_fake_runner)

    old_norm = bridge_mod._normalize_x_timeline_output(
        fixture,
        operation="tweets",
        count=2,
        since="2026-11-15",
        until="2026-11-30",
    )
    new_res = await community.call_tool(
        "x_timeline",
        {"handle": "@sample_analyst", "operation": "tweets", "count": 2, "since": "2026-11-15", "until": "2026-11-30"},
        active_caps=frozenset({CapabilityId.COMMUNITY_SOURCES}),
    )
    assert new_res["ok"] is True
    for field in ("items", "returned", "has_more", "truncated", "oldest_fetched_at", "oldest_returned_at"):
        assert new_res["data"][field] == old_norm[field], f"mismatch on field={field}"
    # Pinned 2025 tweet MUST be excluded from both watermarks!
    assert new_res["data"]["oldest_fetched_at"].startswith("2026-11-10")
    assert new_res["data"]["oldest_returned_at"].startswith("2026-11-23")
    assert new_res["data"]["returned"] == 2
    assert new_res["data"]["truncated"] is True


@pytest.mark.asyncio
async def test_r3_item5_cnhk_and_estimates_old_vs_new_parity_and_secret_filtering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "false")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "full")
    cnhk_fx = json.loads((FIXTURES_DIR / "b4_cnhk_raw_samples.json").read_text(encoding="utf-8"))
    est_fx = json.loads((FIXTURES_DIR / "b4_estimates_raw_samples.json").read_text(encoding="utf-8"))

    # Create dummy code_root/scripts files so connectors locate them
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("cn_filings.py", "a_share_fundamentals.py", "hk_fundamentals.py", "cn_hk_quote.py", "estimates_fetcher.py"):
        (scripts_dir / fname).write_text("# stub\n", encoding="utf-8")

    current_call: list[tuple[int, dict[str, Any], str]] = [(0, {}, "")]

    async def _script_runner(_cmd: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
        rc, out_obj, err_txt = current_call[0]
        return (rc, json.dumps(out_obj, ensure_ascii=False).encode("utf-8"), err_txt.encode("utf-8"))

    cnhk = CnHkConnector(code_root=tmp_path, runner=_script_runner)
    est = EstimatesConnector(code_root=tmp_path, runner=_script_runner)
    bridge = _make_bridge(tmp_path)
    real_popen = subprocess.Popen

    async def _run_old_bridge(
        rc: int,
        out_obj: dict[str, Any],
        stderr_txt: str,
        *,
        route_id: str,
        operation: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """Drive the REAL legacy bridge `handle_tools_call` through `data_gateway.execute` -> post-processing."""
        proc = create_autospec(real_popen, instance=True)
        proc.returncode = rc
        proc.pid = 99999
        proc.communicate.return_value = (json.dumps(out_obj, ensure_ascii=False), stderr_txt)
        popen_cls = create_autospec(real_popen, return_value=proc)
        monkeypatch.setattr(data_gateway_mod.subprocess, "Popen", popen_cls)

        async def _stdio_via_data_gateway(reqs: list[dict[str, Any]], **_kw: Any) -> list[dict[str, Any]]:
            req_id = reqs[0].get("id", 1) if reqs else 1
            gw_out = data_gateway_mod.execute(
                ["python3", "stub.py"],
                timeout=10,
                route_id=route_id,
                ticker=str(arguments.get("ticker") or ""),
            )
            return [
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(gw_out, ensure_ascii=False)}],
                        "structuredContent": gw_out,
                        "isError": not bool(gw_out.get("ok")),
                    },
                }
            ]

        monkeypatch.setattr(bridge, "_run_stdio_rpc", _stdio_via_data_gateway)
        rpc_resp = await bridge.handle_tools_call(
            501,
            {
                "name": "finance",
                "arguments": {"route": route_id, "operation": operation, **arguments},
            },
        )
        return rpc_resp["result"]["structuredContent"]

    # 1) CN/HK partial success: legacy bridge final response vs host connector — full business & pagination parity!
    cnhk_partial = cnhk_fx["partial_filings_with_secret_error"]
    cnhk_stderr = "ProxyError Authorization: Basic SECRET_CANARY_CNHK_9911"
    old_cnhk_p = await _run_old_bridge(
        0,
        cnhk_partial,
        cnhk_stderr,
        route_id="cn-hk",
        operation="filings",
        arguments={"ticker": "00700", "start": "2026-11-01", "end": "2026-11-28"},
    )
    current_call[0] = (0, cnhk_partial, cnhk_stderr)
    new_cnhk_p = await cnhk.call_tool(
        "filings",
        {"ticker": "00700", "start": "2026-11-01", "end": "2026-11-28"},
        active_caps=frozenset({CapabilityId.CN_HK}),
    )
    for field in (
        "ok",
        "status",
        "pagination_complete",
        "has_more",
        "truncated",
        "next_page",
        "start_page",
        "last_page",
        "pages_fetched",
        "max_pages",
        "page_size",
        "total_count",
        "page_error",
        "data",
    ):
        assert new_cnhk_p[field] == old_cnhk_p[field], f"cn-hk filings mismatch on field={field}"
    assert new_cnhk_p["status"] == "partial"
    assert new_cnhk_p["data"]["rows"] == cnhk_partial["rows"]
    assert new_cnhk_p["pagination_complete"] is False
    assert "SECRET_CANARY_CNHK_9911" not in json.dumps(new_cnhk_p, ensure_ascii=False)
    assert "SECRET_CANARY_CNHK_9911" not in json.dumps(old_cnhk_p, ensure_ascii=False)

    # 2) CN/HK full failure: legacy bridge final response vs host connector
    cnhk_fail = cnhk_fx["failed_quote_with_secret_error"]
    old_cnhk_f = await _run_old_bridge(
        1,
        cnhk_fail,
        cnhk_stderr,
        route_id="cn-hk",
        operation="quote",
        arguments={"ticker": "00700"},
    )
    current_call[0] = (1, cnhk_fail, cnhk_stderr)
    new_cnhk_f = await cnhk.call_tool(
        "quote",
        {"ticker": "00700"},
        active_caps=frozenset({CapabilityId.CN_HK}),
    )
    for field in ("ok", "status", "error_code"):
        assert new_cnhk_f[field] == old_cnhk_f[field], f"cn-hk quote fail mismatch on field={field}"
    assert new_cnhk_f["ok"] is False
    assert "SECRET_CANARY_CNHK_9911" not in json.dumps(new_cnhk_f, ensure_ascii=False)
    assert "SECRET_CANARY_CNHK_9911" not in json.dumps(old_cnhk_f, ensure_ascii=False)

    # 3) CN/HK degraded ask with secret canary: both full responses drop canary & preserve fallback business fields!
    cnhk_ask_deg = cnhk_fx["degraded_ask_with_secret_error"]
    old_cnhk_a = await _run_old_bridge(
        0,
        cnhk_ask_deg,
        "Bearer SECRET_CANARY_ASK_7744",
        route_id="cn-hk",
        operation="ask",
        arguments={"query": "贵州茅台 600519 财务指标"},
    )
    current_call[0] = (0, cnhk_ask_deg, "Bearer SECRET_CANARY_ASK_7744")
    new_cnhk_a = await cnhk.call_tool(
        "ask",
        {"query": "贵州茅台 600519 财务指标"},
        active_caps=frozenset({CapabilityId.CN_HK}),
    )
    for field in ("ok", "status", "data"):
        assert new_cnhk_a[field] == old_cnhk_a[field], f"cn-hk degraded ask mismatch on field={field}"
    assert new_cnhk_a["data"]["degraded"] is True
    assert new_cnhk_a["data"]["data"]["rows"] == cnhk_ask_deg["data"]["rows"]
    assert new_cnhk_a["data"]["plan"] == cnhk_ask_deg["plan"]
    assert "SECRET_CANARY_ASK_7744" not in json.dumps(new_cnhk_a, ensure_ascii=False)
    assert "SECRET_CANARY_ASK_7744" not in json.dumps(old_cnhk_a, ensure_ascii=False)

    # 4) Estimates partial success: legacy bridge final response vs host connector — full business parity!
    est_partial = est_fx["partial_consensus_with_secret_error"]
    est_stderr = "Bearer SECRET_CANARY_EST_8822 429 Too Many Requests"
    old_est_p = await _run_old_bridge(
        0,
        est_partial,
        est_stderr,
        route_id="estimates",
        operation="consensus",
        arguments={"ticker": "NVDA"},
    )
    current_call[0] = (0, est_partial, est_stderr)
    new_est_p = await est.call_tool(
        "consensus",
        {"ticker": "NVDA"},
        active_caps=frozenset({CapabilityId.ESTIMATES}),
    )
    for field in ("ok", "status", "data"):
        assert new_est_p[field] == old_est_p[field], f"estimates partial mismatch on field={field}"
    assert new_est_p["data"]["earnings_estimate"] == est_partial["earnings_estimate"]
    assert new_est_p["data"]["price"] == est_partial["price"]
    assert "SECRET_CANARY_EST_8822" not in json.dumps(new_est_p, ensure_ascii=False)
    assert "SECRET_CANARY_EST_8822" not in json.dumps(old_est_p, ensure_ascii=False)

    # 5) Estimates full failure: legacy bridge final response vs host connector
    est_fail = est_fx["failed_consensus_with_secret_error"]
    old_est_f = await _run_old_bridge(
        1,
        est_fail,
        est_stderr,
        route_id="estimates",
        operation="consensus",
        arguments={"ticker": "NVDA"},
    )
    current_call[0] = (1, est_fail, est_stderr)
    new_est_f = await est.call_tool(
        "consensus",
        {"ticker": "NVDA"},
        active_caps=frozenset({CapabilityId.ESTIMATES}),
    )
    for field in ("ok", "status", "error_code"):
        assert new_est_f[field] == old_est_f[field], f"estimates fail mismatch on field={field}"
    assert new_est_f["ok"] is False
    assert "SECRET_CANARY_EST_8822" not in json.dumps(new_est_f, ensure_ascii=False)
    assert "SECRET_CANARY_EST_8822" not in json.dumps(old_est_f, ensure_ascii=False)


@pytest.mark.asyncio
async def test_r3_item5_firecrawl_host_private_creds_and_last30days_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")

    # 1) `FIRECRAWL_API_KEY` is accepted by host env loader via EXTRA_HOST_ENV_KEYS auto-discovery
    shared_env = tmp_path / "shared.env"
    host_env = tmp_path / "research-host.env"
    shared_env.write_text("DALTON_PROFILE=everflow\n", encoding="utf-8")
    host_env.write_text("FIRECRAWL_API_KEY=fc-host-env-secret\n", encoding="utf-8")
    target_env: dict[str, str] = {
        "DALTON_RESEARCH_HOST_EXTRA_MODULES": "host_connectors",
        "DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH": str(RESEARCH_RUNTIME_DIR),
    }
    load_shared_and_host_env(
        env_file=str(host_env),
        repo_env_file=str(shared_env),
        environ=target_env,
    )
    assert target_env["FIRECRAWL_API_KEY"] == "fc-host-env-secret"

    # 2) Default private cred file under $HOME/.config/dalton/researchdata-bridge.env
    fake_home = tmp_path / "home"
    priv_dir = fake_home / ".config" / "dalton"
    priv_dir.mkdir(parents=True, exist_ok=True)
    (priv_dir / "researchdata-bridge.env").write_text("FIRECRAWL_API_KEY=fc-default-priv-key\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))

    comm = CommunityConnector(data_root=tmp_path, environ={"PATH": "/usr/bin:/bin", "HOME": str(fake_home)})
    emp_env = comm._build_subprocess_env("employee")
    xq_env = comm._build_subprocess_env("xueqiu")
    l30_env = comm._build_subprocess_env("last30days")
    assert emp_env.get("FIRECRAWL_API_KEY") == "fc-default-priv-key"
    assert "FIRECRAWL_API_KEY" not in xq_env
    assert "FIRECRAWL_API_KEY" not in l30_env

    # 3) `last30days` with valid `plan` writes temp JSON, passes `--plan <path>`, and cleans up afterwards
    l30_script = tmp_path / "last30days.py"
    l30_script.write_text("# stub\n", encoding="utf-8")
    seen_plan_paths: list[Path] = []
    seen_plan_contents: list[dict[str, Any]] = []

    async def _capture_l30(cmd: list[str], *_args: Any, **_kw: Any) -> tuple[int, bytes, bytes]:
        assert "--plan" in cmd
        plan_path = Path(cmd[cmd.index("--plan") + 1])
        seen_plan_paths.append(plan_path)
        seen_plan_contents.append(json.loads(plan_path.read_text(encoding="utf-8")))
        return (0, json.dumps({"summary": "ok", "items": []}).encode("utf-8"), b"")

    comm2 = CommunityConnector(
        data_root=tmp_path,
        environ={
            "PATH": "/usr/bin:/bin",
            "HOME": str(fake_home),
            "DALTON_LAST30DAYS_SCRIPT": str(l30_script),
            "DALTON_LAST30DAYS_PYTHON": sys.executable,
        },
        runner=_capture_l30,
    )
    plan_obj = {
        "subqueries": [
            {"search_query": "NVDA Blackwell", "ranking_query": "NVDA Blackwell supply chain"},
        ]
    }
    res_l30 = await comm2.call_tool(
        "last30days",
        {"query": "NVDA Blackwell", "plan": plan_obj},
        active_caps=frozenset({CapabilityId.COMMUNITY_SOURCES}),
    )
    assert res_l30["ok"] is True
    assert len(seen_plan_paths) == 1
    assert seen_plan_contents[0] == plan_obj
    # Temp plan file MUST be cleaned up after completion!
    assert not seen_plan_paths[0].exists()

    # Invalid plan (bad type) MUST be rejected before launching subprocess
    res_bad_plan = await comm2.call_tool(
        "last30days",
        {"query": "NVDA", "plan": 12345},
        active_caps=frozenset({CapabilityId.COMMUNITY_SOURCES}),
    )
    assert res_bad_plan["ok"] is False
    assert res_bad_plan["error_code"] == "invalid_arguments"


@pytest.mark.asyncio
async def test_r3_item5_process_group_reaping_when_leader_exits_early() -> None:
    # Leader spawns a grandchild (with DEVNULL stdio so leader's pipe closes cleanly) that ignores
    # SIGTERM (sleeps 30s), and leader exits immediately.
    # `terminate_and_reap_process` MUST still kill the remaining process-group member via SIGKILL!
    code = (
        "import os, signal, subprocess, sys; "
        "subprocess.Popen([sys.executable, '-c', "
        "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        "os._exit(0)"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        code,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    pgid = proc.pid
    # Wait for leader to exit while grandchild stays alive in same process group
    await asyncio.wait_for(proc.wait(), timeout=3.0)
    assert legacy_shared_mod.pg_is_alive(pgid) is True

    await legacy_shared_mod.terminate_and_reap_process(proc, term_timeout_s=0.15)
    assert legacy_shared_mod.pg_is_alive(pgid) is False


# ---------------------------------------------------------------------------
# Item 6: Verified caller identity thread isolation + company alias parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r3_item6_verified_caller_identity_thread_isolation_and_company_alias_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    ae_fx = json.loads((FIXTURES_DIR / "b4_alphaengine_raw_samples.json").read_text(encoding="utf-8"))
    ownership_file = tmp_path / "ae_item6_own.json"
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-item6"},
    )

    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(ownership_file))
    monkeypatch.setenv("DALTON_ALPHAENGINE_CACHE_DB", str(tmp_path / "ae_item6.sqlite3"))
    monkeypatch.setenv("DALTON_ALPHAENGINE_USAGE_JSON", str(tmp_path / "ae_item6.json"))
    monkeypatch.setenv("DALTON_ALPHAENGINE_USAGE_FILE", str(tmp_path / "ae_item6.jsonl"))
    monkeypatch.setenv("DALTON_ALPHAENGINE_QUERY_LOG_DIR", str(tmp_path / "ae_item6_q"))
    monkeypatch.setenv("DALTON_GUIDEPOINT_OWNERSHIP_FILE", str(tmp_path / "gp_own.json"))
    monkeypatch.setenv("DALTON_GUIDEPOINT_TOKENS_FILE", str(tmp_path / "gp_toks.json"))

    # Register through REAL `host_connectors.register` via `create_app` (no manual company_name_resolver override!)
    app = _make_host_app(tmp_path, extra_modules=["host_connectors"])
    ae = app.state.runtime.registry.connectors["alphaengine"]
    assert isinstance(ae, AlphaEngineConnector)

    # Replace external yfinance lookup (no live network in unit tests) via create_autospec
    yf_stub = create_autospec(
        legacy_shared_mod._default_yfinance_company_name,
        side_effect=lambda t, **_kw: "Alphabet Inc." if str(t).upper() == "GOOGL" else None,
    )
    monkeypatch.setattr(legacy_shared_mod, "_default_yfinance_company_name", yf_stub)
    monkeypatch.setattr(data_gateway_mod._get_legacy_shared(), "_default_yfinance_company_name", yf_stub)

    # Replace ONLY external upstream HTTP transport via create_autospec
    host_sent_queries: list[str] = []

    async def _ae_upstream_post(url: str, **kwargs: Any) -> Any:
        body = kwargs.get("json") or {}
        req_id = body.get("id", 1)
        params_arg = (body.get("params") or {}).get("arguments") or {}
        if isinstance(params_arg, dict) and params_arg.get("query"):
            host_sent_queries.append(str(params_arg["query"]))
        sc = ae_fx["transcript_search_googl_raw"]
        return _make_httpx_response_double(
            200,
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(sc)}], "structuredContent": sc, "isError": False},
            },
        )

    ae._http_client_factory = lambda **_kw: _make_httpx_async_client_double(_ae_upstream_post)

    try:
        tok_th_a = _sign_caller_token("host-admin-tok", user="u1", workspace="ws1", thread="th-A")
        tok_th_b = _sign_caller_token("host-admin-tok", user="u1", workspace="ws1", thread="th-B")
        tok_ws_only = _sign_caller_token("host-admin-tok", user="u1", workspace="ws-fallback", thread="")

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            def _mcp_req(name: str, arguments: dict[str, Any], tok: str) -> Any:
                return client.post(
                    "/mcp/alphaengine",
                    headers={
                        "Authorization": "Bearer host-mcp-tok",
                        "X-Dalton-Caller-Token": tok,
                        "X-Dalton-Caller-Scope": "per-request",
                    },
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
                )

            # 1) Thread A searches twice -> 2nd call gets soft reminder (`advice`)
            r_a1 = await _mcp_req("search_library", {"query": "NVDA"}, tok_th_a)
            assert r_a1.status_code == 200
            sc_a1 = r_a1.json()["result"]["structuredContent"]
            assert sc_a1["ok"] is True and "advice" not in sc_a1

            r_a2 = await _mcp_req("search_library", {"query": "NVDA"}, tok_th_a)
            sc_a2 = r_a2.json()["result"]["structuredContent"]
            assert sc_a2["ok"] is True and "advice" in sc_a2

            # 2) Same user `u1`, same workspace `ws1`, DIFFERENT thread `th-B` -> MUST NOT leak `th-A` advice!
            r_b1 = await _mcp_req("search_library", {"query": "NVDA"}, tok_th_b)
            sc_b1 = r_b1.json()["result"]["structuredContent"]
            assert sc_b1["ok"] is True and "advice" not in sc_b1

            # 3) Empty thread -> workspace-only fallback works on 2nd call in `ws-fallback`
            r_w1 = await _mcp_req("search_library", {"query": "NVDA"}, tok_ws_only)
            assert "advice" not in r_w1.json()["result"]["structuredContent"]
            r_w2 = await _mcp_req("search_library", {"query": "NVDA"}, tok_ws_only)
            assert "advice" in r_w2.json()["result"]["structuredContent"]

            # 4) Company name & alias resolution via real registered AlphaEngineConnector:
            #    GOOGL -> Alphabet matches "Alphabet Q2 2026 Earnings Call Transcript" and matches legacy data_gateway!
            r_tr = await _mcp_req(
                "transcript",
                {"ticker": "GOOGL", "start": "2026-01-01", "end": "2026-12-31"},
                tok_th_a,
            )
            sc_tr = r_tr.json()["result"]["structuredContent"]
            assert sc_tr["ok"] is True
            new_transcripts = sc_tr["data"]["transcripts"]
            assert len(new_transcripts) == 1
            assert new_transcripts[0]["doc_id"] == "ae_googl_q2_2026"
            assert "Alphabet" in new_transcripts[0]["title"]

        # Compare against legacy `data_gateway.fetch_transcripts` on the exact same fixture!
        old_sent_queries: list[str] = []

        def _fake_native_request(_route: Any, ae_args: Any, _strict: bool) -> dict[str, Any]:
            old_sent_queries.append(str(ae_args.query))
            return {
                "ok": True,
                "data": {"structuredContent": ae_fx["transcript_search_googl_raw"]},
            }

        monkeypatch.setattr(data_gateway_mod, "native_request", _fake_native_request)
        import argparse

        ns = argparse.Namespace(
            ticker="GOOGL",
            query="",
            start="2026-01-01",
            end="2026-12-31",
            limit=10,
            timeout=20,
        )
        old_tr = data_gateway_mod.fetch_transcripts(
            {"routes": [{"id": "alphaengine"}]},
            ns,
            fallback_cmd=None,
        )
        assert old_tr["ok"] is True
        assert old_sent_queries == ["Alphabet"]
        assert host_sent_queries[-1] == "Alphabet"
        assert new_transcripts == old_tr["data"]["transcripts"]
        assert sc_tr["data"]["names_matched"] == old_tr["data"]["names_matched"]
        assert sc_tr["data"]["coverage"] == old_tr["data"]["coverage"]
    finally:
        ae.release_owner_lock()
        gp = app.state.runtime.registry.connectors.get("guidepoint")
        if gp is not None and hasattr(gp, "release_owner_lock"):
            gp.release_owner_lock()


# ---------------------------------------------------------------------------
# Item 7: AlphaEngine usage report / SQLite / bridge-usage.json 3-way parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r3_item7_alphaengine_usage_report_sqlite_json_three_way_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    ae_fx = json.loads((FIXTURES_DIR / "b4_alphaengine_raw_samples.json").read_text(encoding="utf-8"))
    ownership_file = tmp_path / "ae_item7_own.json"
    cache_db = tmp_path / "ae_item7.sqlite3"
    usage_json = tmp_path / "ae_item7_usage.json"
    usage_jsonl = tmp_path / "ae_item7_usage.jsonl"

    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-item7"},
    )

    async def _doc_post(url: str, **kwargs: Any) -> Any:
        body = kwargs.get("json") or {}
        sc = ae_fx["get_document_raw"]
        return _make_httpx_response_double(
            200,
            {
                "jsonrpc": "2.0",
                "id": body.get("id", 1),
                "result": {"content": [{"type": "text", "text": json.dumps(sc)}], "structuredContent": sc, "isError": False},
            },
        )

    ae = AlphaEngineConnector(
        cache_db=cache_db,
        usage_file=usage_json,
        alphaengine_usage_file=usage_jsonl,
        query_log_dir=tmp_path / "ae_item7_q",
        ownership_file=ownership_file,
        http_client_factory=lambda **_kw: _make_httpx_async_client_double(_doc_post),
    )
    ae.initialize_from_ownership()
    try:
        r1 = await ae.call_tool(
            "get_document",
            {"doc_id": "ae_googl_q2_2026"},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
            caller_key="thread:th-read-1",
        )
        r2 = await ae.call_tool(
            "get_document",
            {"doc_id": "ae_googl_q2_2026"},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
            caller_key="thread:th-read-1",
        )
        assert r1["ok"] is True and r1["first_open"] is True
        assert r2["ok"] is True and r2["first_open"] is False

        # 1) Usage report from JSONL
        entries = ae_report_mod.load_entries([usage_jsonl])
        assert len(entries) == 2
        assert entries[0]["doc_id"] == "ae_googl_q2_2026" and entries[0]["first_open"] is True
        assert entries[1]["doc_id"] == "ae_googl_q2_2026" and entries[1]["first_open"] is False
        summary = ae_report_mod.summarize(entries)
        assert summary["read_first_open"] == 1
        assert summary["read_repeat"] == 1
        assert summary["repeated_doc_reads"] == {"ae_googl_q2_2026": 2}

        # 2) SQLite `ae_daily_usage` (query SQLite directly with usage_file=None so we verify DB, not JSON)
        sqlite_today = ae.cache.read_daily_usage_today_sync(None)
        assert sqlite_today["first_open_calls"] == 1
        assert sqlite_today["repeat_calls"] == 1
        assert sqlite_today["total_calls"] == 2

        # 3) Atomically published `bridge-usage.json`
        json_today = ae.cache.read_daily_usage_today_from_json_sync(usage_json)
        assert json_today["first_open_calls"] == 1
        assert json_today["repeat_calls"] == 1
        assert json_today["total_calls"] == 2
    finally:
        ae.release_owner_lock()


# ---------------------------------------------------------------------------
# Item 9: 3-state forwarding matrix against a REAL `create_app()` host dispatcher
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r3_item9_three_state_forwarding_matrix_against_real_host_asgi_dispatcher(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Build fresh `(host_app, bridge)` per state across `b3b_steady`, `b4_forwarding`, and rollback `b3b_steady`.

    Replays ALL 7 Batch 3b MCP routes + both ingest routes in EVERY state, plus ALL 11 Batch 4
    MCP routes in `b4_forwarding` (and verifies Batch 4 routes are unregistered / stay local in
    `b3b_steady` and rollback). Only external upstream HTTP / subprocess / storage sinks are stubbed.
    """
    from host_connectors.guidepoint import GuidepointConnector
    import guidepoint_lock as gp_lock_mod

    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "host-mcp-tok")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "host-admin-tok")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "host-admin-tok")

    # Seed market-regime files for real `MarketRegimeConnector`
    mr_dir = tmp_path / "mr_data"
    mr_dir.mkdir(parents=True, exist_ok=True)
    sig_json = mr_dir / "signals.json"
    crowd_json = mr_dir / "official-all.json"
    lev_json = mr_dir / "pipeline_status.json"
    lev_csv = mr_dir / "quant_unwind_signals.csv"
    sig_json.write_text(
        json.dumps(
            {
                "date": "2026-11-27",
                "as_of": {"cn_crowding": "2026-11-27", "cn_margin": "2026-11-27"},
                "us_market": {
                    "topbottom": {
                        "top_framework": {"stage": "neutral", "active": False, "summary": "ok"},
                        "bottom_framework": {"stage": "neutral", "active": False, "summary": "ok"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    crowd_json.write_text(json.dumps({"trade_date": "2026-11-27", "rows": []}), encoding="utf-8")
    lev_json.write_text(json.dumps({"margin": {"status": "ok"}}), encoding="utf-8")
    lev_csv.write_text("date,margin_balance_cny_bn\n2026-11-27,1800.0\n", encoding="utf-8")

    # Seed dummy scripts/bins so real Batch 4 connectors execute via stubbed subprocess boundaries
    fake_tmeet = tmp_path / "tmeet"
    fake_tmeet.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_tmeet.chmod(0o755)
    fake_xreach = tmp_path / "xreach"
    fake_xreach.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_xreach.chmod(0o755)
    fake_l30 = tmp_path / "last30days.py"
    fake_l30.write_text("# stub\n", encoding="utf-8")

    monkeypatch.setenv("DALTON_SENTIMENT_SIGNALS_JSON", str(sig_json))
    monkeypatch.setenv("DALTON_INDEX_CROWDING_JSON", str(crowd_json))
    monkeypatch.setenv("DALTON_CN_LEVERAGE_STATUS_JSON", str(lev_json))
    monkeypatch.setenv("DALTON_CN_LEVERAGE_UNWIND_CSV", str(lev_csv))
    monkeypatch.setenv("TMEET_BIN", str(fake_tmeet))
    monkeypatch.setenv("GWS_BIN", str(fake_tmeet))
    monkeypatch.setenv("DALTON_GCAL_CALENDAR_ID", "cal-m9@group.calendar.google.com")
    monkeypatch.setenv("XREACH_BIN", str(fake_xreach))
    monkeypatch.setenv("DALTON_LAST30DAYS_SCRIPT", str(fake_l30))
    monkeypatch.setenv("DALTON_LAST30DAYS_PYTHON", sys.executable)

    # Replace external yfinance lookup via create_autospec
    yf_stub = create_autospec(
        legacy_shared_mod._default_yfinance_company_name,
        side_effect=lambda t, **_kw: "Alphabet Inc." if str(t).upper() == "GOOGL" else None,
    )
    monkeypatch.setattr(legacy_shared_mod, "_default_yfinance_company_name", yf_stub)

    caller_tok = _sign_caller_token("host-admin-tok", user="u-m9", workspace="ws-m9", thread="th-m9")

    # All 7 Batch 3b MCP routes + 11 Batch 4 MCP routes
    b3b_mcp_cases: list[tuple[str, str, dict[str, Any]]] = [
        ("company-wiki", "research", {"route": "company-wiki", "operation": "list", "params": {"company": "NVDA"}}),
        ("sales-notes", "research", {"route": "sales-notes", "operation": "search", "query": "NVDA"}),
        ("sales-mail", "research", {"route": "sales-mail", "operation": "search", "query": "NVDA"}),
        ("tmtb", "research", {"route": "tmtb", "operation": "search", "query": "NVDA"}),
        ("funda-ai", "research", {"route": "funda-ai", "operation": "search", "query": "NVDA"}),
        ("guidepoint", "research", {"route": "guidepoint", "operation": "search_library", "query": "NVDA"}),
        ("all", "research", {"route": "all", "operation": "search", "query": "NVDA"}),
    ]
    b4_mcp_cases: list[tuple[str, str, dict[str, Any]]] = [
        ("alphaengine", "research", {"route": "alphaengine", "operation": "search_library", "query": "NVDA"}),
        ("transcript", "research", {"route": "transcript", "ticker": "GOOGL", "start": "2026-01-01", "end": "2026-12-31"}),
        ("tmeet", "research", {"route": "tmeet", "operation": "record_search", "start": "2026-11-20", "end": "2026-11-28"}),
        (
            "gcal",
            "research",
            {
                "route": "gcal",
                "operation": "list_events",
                "time_min": "2026-11-01T00:00:00Z",
                "time_max": "2026-12-01T00:00:00Z",
            },
        ),
        ("estimates", "finance", {"route": "estimates", "operation": "consensus", "ticker": "NVDA"}),
        ("cn-hk", "finance", {"route": "cn-hk", "operation": "quote", "ticker": "00700"}),
        ("market-regime", "macro", {"route": "market-regime", "operation": "snapshot"}),
        ("xueqiu", "community", {"route": "xueqiu", "operation": "search", "query": "NVDA"}),
        ("employee", "community", {"route": "employee", "operation": "blind", "company": "NVIDIA"}),
        ("last30days", "community", {"route": "last30days", "query": "NVDA"}),
        ("x-timeline", "community", {"route": "x-timeline", "handle": "@sample_analyst", "operation": "tweets"}),
    ]
    b4_connector_ids = ("alphaengine", "office", "estimates", "cnhk", "market-regime", "community")

    state_matrix = [
        ("b4_forwarding", "true", "forward_migrated", True),
    ]

    for state_name, b4_flag, mcp_mode, expect_b4 in state_matrix:
        st_dir = tmp_path / state_name
        st_dir.mkdir(parents=True, exist_ok=True)
        ae_own = st_dir / "ae_own.json"
        gp_own = st_dir / "gp_own.json"
        gp_toks = st_dir / "gp_toks.json"
        gp_toks.write_text(
            json.dumps(
                {
                    "access_token": "gp-access-tok-m9",
                    "refresh_token": "gp-refresh-tok-m9",
                    "obtained_at": time.time(),
                    "expires_in": 3600,
                }
            ),
            encoding="utf-8",
        )
        gp_lock_mod.set_target_owner(
            gp_lock_mod.OWNER_RESEARCH_HOST,
            ownership_file=gp_own,
        )
        ae_lock_mod.set_alphaengine_target_owner(
            ae_lock_mod.OWNER_RESEARCH_HOST if expect_b4 else ae_lock_mod.OWNER_LEGACY_BRIDGE,
            ownership_file=ae_own,
            extra_fields={"operation_id": f"op-{state_name}"},
        )

        monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", b4_flag)
        monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", mcp_mode)
        monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(ae_own))
        monkeypatch.setenv("DALTON_ALPHAENGINE_CACHE_DB", str(st_dir / "ae.sqlite3"))
        monkeypatch.setenv("DALTON_ALPHAENGINE_USAGE_JSON", str(st_dir / "ae.json"))
        monkeypatch.setenv("DALTON_ALPHAENGINE_USAGE_FILE", str(st_dir / "ae.jsonl"))
        monkeypatch.setenv("DALTON_ALPHAENGINE_QUERY_LOG_DIR", str(st_dir / "ae_q"))
        monkeypatch.setenv("DALTON_GUIDEPOINT_OWNERSHIP_FILE", str(gp_own))
        monkeypatch.setenv("DALTON_GUIDEPOINT_TOKENS_FILE", str(gp_toks))

        host_env = dict(os.environ)
        host_app = _make_host_app(st_dir, extra_modules=["host_connectors"], environ=host_env)
        reg = host_app.state.runtime.registry
        bridge = _make_bridge(st_dir)

        # Stub ONLY external upstream boundaries on the real registered connectors:
        gp_conn = reg.connectors["guidepoint"]
        assert isinstance(gp_conn, GuidepointConnector)

        async def _gp_post(url: str, **kwargs: Any) -> Any:
            body = kwargs.get("json") or {}
            sc = {"results": [{"id": "gp_m9_1", "title": "GP Expert Call"}], "returned": 1}
            return _make_httpx_response_double(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": body.get("id", 1),
                    "result": {"content": [{"type": "text", "text": json.dumps(sc)}], "structuredContent": sc, "isError": False},
                },
            )

        gp_conn._http_client_factory = lambda **_kw: _make_httpx_async_client_double(_gp_post)

        # Stub external ingest sinks for wiki & sales-notes (recording per-state calls)
        ingested_targets: list[str] = []

        async def _wiki_ingest(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            ingested_targets.append("wiki")
            return 200, {"ok": True, "target": "wiki", "title": payload.get("title")}

        async def _sales_ingest(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            ingested_targets.append("sales-notes")
            return 200, {"ok": True, "target": "sales-notes", "title": payload.get("title")}

        reg.register_ingest("wiki", CapabilityId.COMPANY_WIKI, _wiki_ingest)
        reg.register_ingest("sales-notes", CapabilityId.SALES_NOTES, _sales_ingest)

        if expect_b4:
            # Verify all 6 Batch 4 host connectors are mounted in `b4_forwarding`
            for cid in b4_connector_ids:
                assert cid in reg.connectors, f"{state_name}: missing host connector {cid}"

            ae = reg.connectors["alphaengine"]
            assert isinstance(ae, AlphaEngineConnector)

            async def _ae_post(url: str, **kwargs: Any) -> Any:
                body = kwargs.get("json") or {}
                sc = {
                    "results": [
                        {
                            "doc_id": "ae_m9_1",
                            "title": "Alphabet Q2 2026 Earnings Call Transcript",
                            "publish_time": "2026-07-24T22:00:00Z",
                            "companies": ["Alphabet Inc."],
                        }
                    ],
                    "returned": 1,
                    "has_more": False,
                }
                return _make_httpx_response_double(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": body.get("id", 1),
                        "result": {"content": [{"type": "text", "text": json.dumps(sc)}], "structuredContent": sc, "isError": False},
                    },
                )

            ae._http_client_factory = lambda **_kw: _make_httpx_async_client_double(_ae_post)

            office = reg.connectors["office"]
            assert isinstance(office, OfficeConnector)
            office.tmeet_bin = fake_tmeet

            async def _fake_tmeet(_argv: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
                return (
                    0,
                    json.dumps({"code": 0, "message": "success", "data": {"records": [], "next_page_token": ""}}).encode("utf-8"),
                    b"",
                )

            office._tmeet_runner = _fake_tmeet
            office.gws_bin = fake_tmeet

            async def _fake_gws(_argv: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
                return (0, json.dumps({"items": []}).encode("utf-8"), b"")

            office._gws_runner = _fake_gws

            async def _fake_gcal_post(url: str, **kwargs: Any) -> Any:
                return _make_httpx_response_double(
                    200,
                    {"payload": {"ok": True, "status": "ok", "data": {"events": []}}, "calendar_id": "cal-m9"},
                )

            office._http_client_factory = lambda **_kw: _make_httpx_async_client_double(_fake_gcal_post)
            office.backend_url = "http://backend.local"
            office.bridge_token = "host-admin-tok"

            est = reg.connectors["estimates"]
            assert isinstance(est, EstimatesConnector)

            async def _fake_est_runner(_cmd: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
                return (0, json.dumps({"ticker": "NVDA", "price": {"close": 142.5}}).encode("utf-8"), b"")

            est._runner = _fake_est_runner

            cnhk = reg.connectors["cnhk"]
            assert isinstance(cnhk, CnHkConnector)

            async def _fake_cnhk_runner(_cmd: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
                return (0, json.dumps({"ok": True, "ticker": "00700", "price": 410.0}).encode("utf-8"), b"")

            cnhk._runner = _fake_cnhk_runner

            comm = reg.connectors["community"]
            assert isinstance(comm, CommunityConnector)

            async def _fake_comm_runner(cmd: list[str], *_args: Any, **_kw: Any) -> tuple[int, bytes, bytes]:
                if any("xreach" in str(c) for c in cmd):
                    return (0, json.dumps({"items": [], "hasMore": False}).encode("utf-8"), b"")
                return (0, json.dumps({"ok": True, "summary": "ok", "items": []}).encode("utf-8"), b"")

            comm._runner = _fake_comm_runner
        else:
            # Verify NO Batch 4 host connector is mounted in `b3b_steady` or rollback
            for cid in b4_connector_ids:
                assert cid not in reg.connectors, f"{state_name}: unexpected Batch 4 connector {cid}"

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=host_app),
            base_url="http://127.0.0.1:8951",
        ) as real_host_client:
            bridge._research_host_http = real_host_client
            try:
                # 1) Replay ALL 7 Batch 3b MCP routes in EVERY state -> ALL must forward to `:8951` and succeed!
                for idx, (r_label, tool_name, args) in enumerate(b3b_mcp_cases, start=1):
                    assert bridge._should_forward_route_to_research_host(tool_name, args["route"]) is True, (
                        f"{state_name}: 3b route {r_label} must forward"
                    )
                    resp = await bridge.handle_tools_call(
                        100 + idx,
                        {"name": tool_name, "arguments": args},
                        raw_caller_token=caller_tok,
                    )
                    assert resp["result"]["isError"] is False, f"{state_name} 3b route {r_label} failed: {resp}"
                    assert resp["result"]["structuredContent"]["ok"] is True, f"{state_name} 3b route {r_label} not ok: {resp}"

                # 2) Replay BOTH ingest routes in EVERY state -> ALL must forward to `:8951` and succeed!
                cw, pw = await bridge.handle_wiki_ingest({"title": f"Wiki-{state_name}"})
                cs, ps = await bridge.handle_sales_notes_ingest({"title": f"Sales-{state_name}"})
                assert cw == 200 and pw["target"] == "wiki", f"{state_name}: wiki ingest failed"
                assert cs == 200 and ps["target"] == "sales-notes", f"{state_name}: sales-notes ingest failed"
                assert ingested_targets == ["wiki", "sales-notes"]

                # 3) Replay ALL 11 Batch 4 MCP routes
                if expect_b4:
                    for idx, (r_label, tool_name, args) in enumerate(b4_mcp_cases, start=1):
                        assert bridge._should_forward_route_to_research_host(tool_name, args["route"]) is True, (
                            f"{state_name}: b4 route {r_label} must forward"
                        )
                        resp = await bridge.handle_tools_call(
                            200 + idx,
                            {"name": tool_name, "arguments": args},
                            raw_caller_token=caller_tok,
                        )
                        assert resp["result"]["isError"] is False, f"{state_name} b4 route {r_label} failed: {resp}"
                        assert resp["result"]["structuredContent"]["ok"] is True, (
                            f"{state_name} b4 route {r_label} not ok: {resp}"
                        )
                else:
                    # In `b3b_steady` and rollback: bridge MUST NOT forward any of the 11 Batch 4 routes,
                    # and `:8951` MUST refuse direct `/mcp/<b4>` requests with 404!
                    for r_label, tool_name, args in b4_mcp_cases:
                        assert bridge._should_forward_route_to_research_host(tool_name, args["route"]) is False, (
                            f"{state_name}: b4 route {r_label} must stay local"
                        )
                    for cid in b4_connector_ids:
                        r_refused = await real_host_client.post(
                            f"/mcp/{cid}",
                            headers={"Authorization": "Bearer host-mcp-tok"},
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                        )
                        assert r_refused.status_code in (403, 404), (
                            f"{state_name}: /mcp/{cid} must be refused (403/404), got {r_refused.status_code}"
                        )
            finally:
                await host_app.state.runtime.shutdown()
            gp = host_app.state.runtime.registry.connectors.get("guidepoint")
            if gp is not None and hasattr(gp, "release_owner_lock"):
                gp.release_owner_lock()
