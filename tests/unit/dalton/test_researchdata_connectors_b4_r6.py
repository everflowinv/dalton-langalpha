"""Round 6 final-polish acceptance tests for Batch 4 Step 1 (Codex R5 rows 1–6).

Covers all 5 Round 6 must-fix items:
  1. Pre-cutover `b3b_steady` AlphaEngine startup failures (lock busy, WAL checkpoint busy,
     usage ledger publish failure) degrade cache to passthrough/bypass and keep serving
     AlphaEngine requests directly from upstream; Batch 4 observation state (`b4_forwarding`)
     and rollback state remain fail-closed in standby.
  2. `export_ops_status.py` imports `src.dalton.public_stdio_metrics` when run directly via
     the LaunchAgent script entry (no `PYTHONPATH`), refreshes `short_observation_metrics.json`,
     and logs sampling exceptions without leaking tokens.
  3. Opening the short-observation window establishes a zero baseline atomically (and counts
     first-seen buckets whose `first_sample_at >= t_metrics_live`) so the first real public
     stdio tool call after `t_metrics_live` is counted in `accumulated.ok` rather than swallowed.
  4. Legacy `data_gateway.py` transcript pagination reuses `inspect_alphaengine_upstream_result`
     so a page-2 structured business failure (`isError=false`, `structuredContent.ok=false`)
     is not misclassified as `no_match` / `complete=true`; host `AlphaEngineConnector` handles
     non-timeout transport exceptions per page and preserves `page_errors` + retryable cursor;
     stale 10-page transcript cache responses replace cursor-paging warnings on BOTH top-level
     `warnings` and `coverage.warnings`.
  5. `cn_leverage` CSV parsing uses strict CSV parsing (`strict=True`), rejecting truncated
     unclosed quotes in the last column with matching `invalid_source` errors on both sides.
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from typing import Any
import urllib.request
from unittest.mock import create_autospec

import httpx
import pytest

from src.dalton.capabilities import CapabilityId
from src.dalton.public_stdio_metrics import (
    load_public_stdio_metrics_document,
    record_public_stdio_call,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DALTON_DIR = REPO_ROOT / "scripts" / "dalton"
RESEARCH_RUNTIME_DIR = SCRIPTS_DALTON_DIR / "research_runtime"
RESEARCH_SCRIPTS_DIR = RESEARCH_RUNTIME_DIR / "scripts"
OPS_PROD_DIR = SCRIPTS_DALTON_DIR / "ops" / "prod"

for _p in (
    str(SCRIPTS_DALTON_DIR),
    str(RESEARCH_RUNTIME_DIR),
    str(RESEARCH_SCRIPTS_DIR),
    str(OPS_PROD_DIR),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import alphaengine_lock as ae_lock_mod  # noqa: E402
import alphaengine_search_cache as ae_cache_mod  # noqa: E402
import data_gateway as dg_mod  # noqa: E402
import export_ops_status as ops_status_mod  # noqa: E402
from host_connectors.alphaengine import AlphaEngineConnector  # noqa: E402
from host_connectors.market_regime import MarketRegimeConnector  # noqa: E402
import researchdata_bridge as bridge_mod  # noqa: E402


def _clean_env(monkeypatch: pytest.MonkeyPatch, *, app_env: str = "dalton") -> None:
    for key in (
        "APP_ENV",
        "DALTON_PROFILE",
        "DALTON_ENABLED",
        "DALTON_BATCH4_CONNECTORS_ENABLED",
        "DALTON_BRIDGE_MCP_MODE",
        "DALTON_RESEARCH_HOST_URL",
        "DALTON_RESEARCH_HOST_BASE_URL",
        "DALTON_RESEARCH_HOST_TOKEN",
        "DALTON_RESEARCH_ADMIN_TOKEN",
        "DALTON_ALPHAENGINE_OWNERSHIP_FILE",
        "DALTON_GUIDEPOINT_OWNERSHIP_FILE",
        "DALTON_HOST_OWNERSHIP_FILE",
        "DALTON_PUBLIC_STDIO_METRICS_FILE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APP_ENV", app_env)
    monkeypatch.setenv("DALTON_PROFILE", "everflow" if app_env == "dalton" else "core")
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")


def _make_bridge(base_dir: Path) -> bridge_mod.ResearchDataBridge:
    base_dir.mkdir(parents=True, exist_ok=True)
    cfg = bridge_mod.BridgeConfig()
    cfg.token = "r6-test-token"
    cfg.admin_token = "r6-admin-token"
    cfg.cache_dir = base_dir / "cache"
    cfg.cache_dir.mkdir(parents=True, exist_ok=True)
    cfg.alphaengine_cache_db = cfg.cache_dir / "alphaengine_search_cache.sqlite3"
    cfg.usage_file = base_dir / "bridge-usage.json"
    cfg.alphaengine_usage_file = base_dir / "alphaengine_usage.jsonl"
    cfg.alphaengine_query_log_dir = base_dir / "ae_queries"
    cfg.capability_env = {}
    return bridge_mod.ResearchDataBridge(cfg)


def _rpc_search_ok(req_id: Any, doc_id: str = "ae-r6-doc-1") -> dict[str, Any]:
    body = {
        "ok": True,
        "status": "ok",
        "data": {
            "isError": False,
            "structuredContent": {
                "results": [{"doc_id": doc_id, "title": "NVDA Q4 2026 Review"}],
                "returned": 1,
                "has_more": False,
            },
        },
    }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "isError": False,
            "content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}],
            "structuredContent": body,
        },
    }


def _rpc_doc_ok(req_id: Any, doc_id: str = "ae-r6-doc-1") -> dict[str, Any]:
    body = {
        "ok": True,
        "status": "ok",
        "data": {
            "isError": False,
            "structuredContent": {
                "metadata": {"doc_id": doc_id, "title": "NVDA Q4 2026 Review"},
                "text": "Full document content for NVDA.",
                "returned_chars": 31,
            },
        },
    }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "isError": False,
            "content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}],
            "structuredContent": body,
        },
    }


def _parse_bridge_body(resp: dict[str, Any]) -> dict[str, Any]:
    result = resp.get("result") or {}
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    content = result.get("content") or []
    if content and isinstance(content[0], dict) and isinstance(content[0].get("text"), str):
        return json.loads(content[0]["text"])
    return {}


# ---------------------------------------------------------------------------
# Item 1 (Row 2, High): b3b_steady degraded passthrough vs observation standby
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r6_item1_b3b_steady_degraded_passthrough_vs_observation_standby(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """In pre-cutover `b3b_steady`, lock busy, WAL checkpoint busy, and usage ledger publish
    failure degrade cache to bypass and continue serving AlphaEngine requests from upstream.
    In Batch 4 observation state (`b4_forwarding`), all three stay fail-closed in standby."""
    _clean_env(monkeypatch, app_env="dalton")
    ownership_file = tmp_path / "nonexistent-handoff-journal.json"
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(ownership_file))

    def _wire_fake_upstream(bridge: bridge_mod.ResearchDataBridge) -> list[str]:
        calls: list[str] = []

        async def _fake_rpc(requests: list[dict[str, Any]], timeout_s: float = 30.0) -> list[dict[str, Any]]:
            req = requests[0]
            args = req["params"]["arguments"]
            op = str(args.get("operation") or "search_library")
            calls.append(op)
            if op == "get_document":
                return [_rpc_doc_ok(req["id"])]
            return [_rpc_search_ok(req["id"])]

        monkeypatch.setattr(
            bridge,
            "_run_stdio_rpc",
            create_autospec(bridge._run_stdio_rpc, side_effect=_fake_rpc),
        )
        return calls

    async def _assert_serves_with_cache_bypass(
        bridge: bridge_mod.ResearchDataBridge,
        upstream_calls: list[str],
        case_label: str,
    ) -> None:
        resp_s = await bridge.handle_tools_call(
            f"r6-{case_label}-s",
            {
                "name": "research",
                "arguments": {
                    "route": "alphaengine",
                    "operation": "search_library",
                    "query": "NVDA",
                },
            },
        )
        body_s = _parse_bridge_body(resp_s)
        assert body_s.get("ok") is True, f"{case_label} search_library failed: {body_s}"
        assert (body_s.get("_bridge_cache") or {}).get("status") == "bypass", body_s
        assert "search_library" in upstream_calls

        resp_d = await bridge.handle_tools_call(
            f"r6-{case_label}-d",
            {
                "name": "research",
                "arguments": {
                    "route": "alphaengine",
                    "operation": "get_document",
                    "params": {"doc_id": "ae-r6-doc-1"},
                },
            },
        )
        body_d = _parse_bridge_body(resp_d)
        assert body_d.get("ok") is True, f"{case_label} get_document failed: {body_d}"
        assert "get_document" in upstream_calls

        # Handoff management operation MUST still fail closed with 409 lock_not_acquired.
        code_h, pay_h = await bridge.handle_alphaengine_prepare_handoff("POST", {"operation_id": f"op-{case_label}"})
        assert code_h == 409 and pay_h["error_code"] == "lock_not_acquired"

    # --- Case 1A: b3b_steady + lock busy ---
    case1_dir = tmp_path / "case1_lock_busy"
    holder = _make_bridge(case1_dir)
    holder.initialize_alphaengine_on_startup()
    try:
        bridge_lock = _make_bridge(case1_dir)
        up_calls = _wire_fake_upstream(bridge_lock)
        with caplog.at_level(logging.WARNING):
            res_lock = bridge_lock.initialize_alphaengine_on_startup(timeout_s=0.05)
        assert res_lock["ok"] is True
        assert res_lock["standby"] is False
        assert res_lock["cache_bypass"] is True
        assert bridge_lock._alphaengine_standby is False
        assert bridge_lock._alphaengine_cache_bypass is True
        assert bridge_lock._alphaengine_lock_held() is False
        await _assert_serves_with_cache_bypass(bridge_lock, up_calls, "steady_lock_busy")

        # --- Case 2A: observation state (`b4_forwarding`) + lock busy -> fail-closed standby ---
        monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
        monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
        try:
            bridge_obs_lock = _make_bridge(case1_dir)
            with pytest.raises(ae_lock_mod.AlphaEngineLockBusyError):
                bridge_obs_lock.initialize_alphaengine_on_startup(timeout_s=0.05)
            assert bridge_obs_lock._alphaengine_standby is True
            assert bridge_obs_lock._alphaengine_lock_held() is False
            with pytest.raises(bridge_mod._AlphaEngineRequestDenied) as exc_info:
                async with bridge_obs_lock._admit_alphaengine_request():
                    pass
            assert exc_info.value.status == "standby"
            assert exc_info.value.error_code == "lock_not_acquired"
        finally:
            monkeypatch.delenv("DALTON_BATCH4_CONNECTORS_ENABLED", raising=False)
            monkeypatch.delenv("DALTON_BRIDGE_MCP_MODE", raising=False)

        # --- Case 2A-rollback: rollback journal present under b3b_steady -> local handle_tools_call stays standby ---
        rb_journal = tmp_path / "rb_handoff_journal.json"
        ae_lock_mod.set_alphaengine_target_owner(
            ae_lock_mod.OWNER_LEGACY_BRIDGE,
            ownership_file=rb_journal,
            extra_fields={"operation_id": "op-rb-r6-1"},
        )
        monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(rb_journal))
        try:
            bridge_rb_lock = _make_bridge(case1_dir)
            with pytest.raises(ae_lock_mod.AlphaEngineLockBusyError):
                bridge_rb_lock.initialize_alphaengine_on_startup(timeout_s=0.05)
            assert bridge_rb_lock._alphaengine_standby is True
            denied = await bridge_rb_lock.handle_tools_call(
                "r6-rb-lock",
                {
                    "name": "research",
                    "arguments": {
                        "route": "alphaengine",
                        "operation": "search_library",
                        "query": "NVDA",
                    },
                },
            )
            denied_body = _parse_bridge_body(denied)
            assert denied_body["ok"] is False
            assert denied_body["status"] == "standby"
            assert denied_body["error_code"] == "lock_not_acquired"
            assert denied_body["http_status"] == 503
        finally:
            monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(ownership_file))
    finally:
        holder.release_alphaengine_owner_lock()

    # --- Case 1B & 2B: WAL checkpoint busy (real SQLite reader pinning older WAL snapshot) ---
    case2_dir = tmp_path / "case2_wal_busy"
    seed_bridge = _make_bridge(case2_dir)
    seed_bridge.initialize_alphaengine_on_startup()
    seed_cache = seed_bridge._get_alphaengine_search_cache()
    seed_cache.record_doc_read_and_publish_sync("doc-wal-1", 100, seed_bridge.cfg.usage_file)
    reader_conn = sqlite3.connect(str(seed_bridge.cfg.alphaengine_cache_db), isolation_level=None, timeout=1.0)
    try:
        reader_conn.execute("BEGIN")
        reader_conn.execute("SELECT COUNT(*) FROM ae_daily_usage").fetchone()
        # Write a newer WAL frame while reader_conn pins the older snapshot so TRUNCATE returns busy=1.
        seed_cache.record_doc_read_and_publish_sync("doc-wal-2", 200, seed_bridge.cfg.usage_file)
        seed_bridge.release_alphaengine_owner_lock()

        bridge_wal = _make_bridge(case2_dir)
        up_calls_wal = _wire_fake_upstream(bridge_wal)
        res_wal = bridge_wal.initialize_alphaengine_on_startup()
        assert res_wal["ok"] is True
        assert res_wal["standby"] is False
        assert res_wal["cache_bypass"] is True
        assert bridge_wal._alphaengine_standby is False
        assert bridge_wal._alphaengine_recovery_failed is False
        assert bridge_wal._alphaengine_cache_bypass is True
        assert bridge_wal._alphaengine_lock_held() is False
        await _assert_serves_with_cache_bypass(bridge_wal, up_calls_wal, "steady_wal_busy")

        # Observation state (`b4_forwarding`) + same busy WAL -> fail-closed standby (`wal_recovery_failed`)
        monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
        monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
        try:
            bridge_obs_wal = _make_bridge(case2_dir)
            with pytest.raises(RuntimeError, match="WAL recovery check failed"):
                bridge_obs_wal.initialize_alphaengine_on_startup()
            assert bridge_obs_wal._alphaengine_standby is True
            assert bridge_obs_wal._alphaengine_recovery_failed is True
            assert bridge_obs_wal._alphaengine_lock_held() is False
            with pytest.raises(bridge_mod._AlphaEngineRequestDenied) as exc_wal:
                async with bridge_obs_wal._admit_alphaengine_request():
                    pass
            assert exc_wal.value.status == "recovery_failed"
            assert exc_wal.value.error_code == "wal_recovery_failed"
        finally:
            monkeypatch.delenv("DALTON_BATCH4_CONNECTORS_ENABLED", raising=False)
            monkeypatch.delenv("DALTON_BRIDGE_MCP_MODE", raising=False)
    finally:
        reader_conn.execute("ROLLBACK")
        reader_conn.close()

    # --- Case 1C & 2C: Usage ledger publish failure ---
    case3_dir = tmp_path / "case3_ledger_fail"
    bridge_ledger = _make_bridge(case3_dir)
    up_calls_ledger = _wire_fake_upstream(bridge_ledger)
    cache_l = bridge_ledger._get_alphaengine_search_cache()
    fail_sync = create_autospec(
        cache_l.sync_usage_ledger_on_startup_sync,
        side_effect=PermissionError("usage ledger publish denied"),
    )
    monkeypatch.setattr(cache_l, "sync_usage_ledger_on_startup_sync", fail_sync)
    res_ledger = bridge_ledger.initialize_alphaengine_on_startup()
    assert res_ledger["ok"] is True
    assert res_ledger["standby"] is False
    assert res_ledger["cache_bypass"] is True
    assert bridge_ledger._alphaengine_standby is False
    assert bridge_ledger._alphaengine_recovery_failed is False
    assert bridge_ledger._alphaengine_lock_held() is False
    await _assert_serves_with_cache_bypass(bridge_ledger, up_calls_ledger, "steady_ledger_fail")

    # Observation state (`b4_forwarding`) + usage ledger publish failure -> fail-closed standby
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    try:
        bridge_obs_ledger = _make_bridge(case3_dir)
        cache_obs_l = bridge_obs_ledger._get_alphaengine_search_cache()
        monkeypatch.setattr(
            cache_obs_l,
            "sync_usage_ledger_on_startup_sync",
            create_autospec(
                cache_obs_l.sync_usage_ledger_on_startup_sync,
                side_effect=PermissionError("usage ledger publish denied"),
            ),
        )
        with pytest.raises(PermissionError, match="usage ledger publish denied"):
            bridge_obs_ledger.initialize_alphaengine_on_startup()
        assert bridge_obs_ledger._alphaengine_standby is True
        assert bridge_obs_ledger._alphaengine_recovery_failed is True
        with pytest.raises(bridge_mod._AlphaEngineRequestDenied) as exc_ledger:
            async with bridge_obs_ledger._admit_alphaengine_request():
                pass
        assert exc_ledger.value.status == "recovery_failed"
        assert exc_ledger.value.error_code == "wal_recovery_failed"
    finally:
        monkeypatch.delenv("DALTON_BATCH4_CONNECTORS_ENABLED", raising=False)
        monkeypatch.delenv("DALTON_BRIDGE_MCP_MODE", raising=False)


# ---------------------------------------------------------------------------
# Item 2 (Row 1, High): LaunchAgent entry script import & exception logging
# ---------------------------------------------------------------------------


def test_r6_item2_launchagent_script_entry_refreshes_short_obs_and_logs_errors_without_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Running `scripts/dalton/ops/prod/export_ops_status.py` directly via the LaunchAgent
    command template (without `PYTHONPATH`) MUST import `src.dalton.public_stdio_metrics`
    without `No module named 'src'` and refresh `short_observation_metrics.json`.
    Sampling exceptions MUST be logged without leaking secret tokens."""
    out_ops = tmp_path / "ops_jobs_status.json"
    out_short = tmp_path / "short_observation_metrics.json"
    stdio_file = tmp_path / "public_stdio_metrics.json"
    script_path = REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "export_ops_status.py"

    # Fake `launchctl` reporting every label (including the legacy bridge) as loaded.
    fake_launchctl = tmp_path / "fake_launchctl"
    fake_launchctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_launchctl.chmod(0o755)
    monkeypatch.setenv("LAUNCHCTL_BIN", str(fake_launchctl))

    # Build a clean environment matching LaunchAgent template (NO PYTHONPATH).
    sub_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "DALTON_HOST_PLATFORM": "macos",
        "LAUNCHCTL_BIN": str(fake_launchctl),
    }
    cmd = [
        sys.executable,
        str(script_path),
        "--output",
        str(out_ops),
        "--short-obs-output",
        str(out_short),
        "--public-stdio-metrics",
        str(stdio_file),
        "--pg-backup-log",
        str(tmp_path / "missing-pg.log"),
        "--pg-backup-plist",
        str(tmp_path / "missing-pg.plist"),
        "--watchdog-plist",
        str(tmp_path / "missing-wd.plist"),
        "--watchdog-failures",
        str(tmp_path / "missing-wd.failures"),
        "--redis-diag-dir",
        str(tmp_path / "missing-redis"),
        "--research-host-health-url",
        "http://127.0.0.1:1/healthz",
        "--legacy-bridge-health-url",
        "http://127.0.0.1:1/healthz",
    ]
    run1 = subprocess.run(cmd, cwd=str(REPO_ROOT), env=sub_env, capture_output=True, text=True, timeout=30)
    assert run1.returncode == 0, f"stderr={run1.stderr}"
    assert "No module named 'src'" not in run1.stderr
    assert out_ops.is_file()
    assert out_short.is_file()
    assert stdio_file.is_file(), "Zero-baseline public_stdio_metrics.json should be initialized"
    obs1 = json.loads(out_short.read_text(encoding="utf-8"))
    assert obs1["total_samples"] == 1

    # Second run via exact same LaunchAgent entry refreshes `short_observation_metrics.json`
    run2 = subprocess.run(cmd, cwd=str(REPO_ROOT), env=sub_env, capture_output=True, text=True, timeout=30)
    assert run2.returncode == 0, f"stderr={run2.stderr}"
    assert "No module named 'src'" not in run2.stderr
    obs2 = json.loads(out_short.read_text(encoding="utf-8"))
    assert obs2["total_samples"] == 2

    # Sampling exception MUST be logged (logger + stderr) and NEVER leak tokens!
    secret_token = "SECRET_DALTON_TOKEN_NEVER_LOG_98765"
    failing_sampler = create_autospec(
        ops_status_mod.sample_short_observation_metrics,
        side_effect=RuntimeError(f"upstream failed with Bearer {secret_token}"),
    )
    monkeypatch.setattr(ops_status_mod, "sample_short_observation_metrics", failing_sampler)
    with caplog.at_level(logging.WARNING):
        payload = ops_status_mod.export_once(
            output_path=tmp_path / "ops_err.json",
            pg_backup_log_file=tmp_path / "missing-pg.log",
            pg_backup_plist_file=tmp_path / "missing-pg.plist",
            backend_watchdog_plist_file=tmp_path / "missing-wd.plist",
            watchdog_failures_file=tmp_path / "missing-wd.failures",
            short_obs_output_path=tmp_path / "short_err.json",
            public_stdio_metrics_path=stdio_file,
        )
    assert payload["schema_version"] == ops_status_mod.OPS_STATUS_SCHEMA_VERSION
    captured = capsys.readouterr()
    assert "short_observation sampling failed: RuntimeError" in caplog.text
    assert "short_observation sampling failed: RuntimeError" in captured.err
    assert secret_token not in caplog.text
    assert secret_token not in captured.err

    # Legacy bridge not loaded in launchd: short observation sampling is skipped (no :8960 polling).
    fake_launchctl.write_text("#!/bin/sh\nexit 113\n", encoding="utf-8")
    failing_sampler.reset_mock()
    payload = ops_status_mod.export_once(
        output_path=tmp_path / "ops_unloaded.json",
        pg_backup_log_file=tmp_path / "missing-pg.log",
        pg_backup_plist_file=tmp_path / "missing-pg.plist",
        backend_watchdog_plist_file=tmp_path / "missing-wd.plist",
        watchdog_failures_file=tmp_path / "missing-wd.failures",
        short_obs_output_path=tmp_path / "short_unloaded.json",
        public_stdio_metrics_path=stdio_file,
    )
    assert payload["schema_version"] == ops_status_mod.OPS_STATUS_SCHEMA_VERSION
    failing_sampler.assert_not_called()
    assert not (tmp_path / "short_unloaded.json").exists()


# ---------------------------------------------------------------------------
# Item 3 (Row 3, Medium): First real public stdio call creates file after window opens
# ---------------------------------------------------------------------------


def test_r6_item3_public_stdio_first_real_call_creates_file_after_window_opens(
    tmp_path: Path,
) -> None:
    """Both when `sample_short_observation_metrics` opens the window before any call exists
    AND when `t_metrics_live` is already open before the first real call creates the metrics
    file, the first real call MUST be counted in `accumulated.ok == 1` (never swallowed)."""
    t0 = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=15)
    t2 = t0 + timedelta(seconds=60)
    t3 = t0 + timedelta(seconds=120)

    host_ok = {
        "ok": True,
        "status": "ok",
        "boot_id": "rh-r6-item3",
        "draining": False,
        "connector_metrics": {},
        "ingest_metrics": {},
    }
    bridge_ok = {
        "ok": True,
        "status": "ok",
        "boot_id": "lb-r6-item3",
        "draining": False,
        "bridge_mcp_mode": "forward_migrated",
        "route_metrics": {},
        "legacy_forwarded_calls_by_route": {},
        "legacy_forwarded_ingests_by_target": {},
    }

    def _fetcher(url: str) -> tuple[int | None, dict[str, Any] | None]:
        return (200, host_ok) if "8951" in url else (200, bridge_ok)

    fetcher_stub = create_autospec(_fetcher, side_effect=_fetcher)

    # Part A: End-to-end `sample_short_observation_metrics` with non-existent metrics file at t0
    obs_a = tmp_path / "short_obs_a.json"
    stdio_a = tmp_path / "public_stdio_a.json"
    assert not stdio_a.exists()

    st_a0 = ops_status_mod.sample_short_observation_metrics(
        obs_a,
        public_stdio_metrics_path=stdio_a,
        now=t0,
        fetcher=fetcher_stub,
    )
    assert st_a0["t_metrics_live"] is not None
    assert stdio_a.is_file(), "Zero-baseline file should exist atomically at window open"
    assert st_a0["public_stdio_sources"]["dalton_sec"]["baseline_established"] is True
    assert st_a0["public_stdio_sources"]["dalton_sec"]["accumulated"]["ok"] == 0

    # First real call arrives after window opens
    record_public_stdio_call("dalton_sec", ok=True, kind="real", path=stdio_a, boot_id="w-a", now=t1)
    st_a1 = ops_status_mod.sample_short_observation_metrics(
        obs_a,
        public_stdio_metrics_path=stdio_a,
        now=t2,
        fetcher=fetcher_stub,
    )
    sec_a1 = st_a1["public_stdio_sources"]["dalton_sec"]
    assert sec_a1["last_raw"]["ok"] == 1
    assert sec_a1["accumulated"]["ok"] == 1
    assert sec_a1["accumulated"]["requests"] == 1

    # Part B: Direct `update_short_observation_state` where metrics file did NOT exist at t0
    #         and the first real call at t1 CREATES the file after `t_metrics_live` opened!
    stdio_b = tmp_path / "public_stdio_b.json"
    assert not stdio_b.exists()
    st_b0 = ops_status_mod.update_short_observation_state(
        None,
        research_host_status=200,
        research_host_health=host_ok,
        legacy_bridge_status=200,
        legacy_bridge_health=bridge_ok,
        public_stdio_metrics=None,
        now=t0,
    )
    assert st_b0["t_metrics_live"] is not None
    assert st_b0["public_stdio_sources"] == {}

    # First real call CREATES `stdio_b` at t1 > t0
    record_public_stdio_call("dalton_sec", ok=True, kind="real", path=stdio_b, boot_id="w-b", now=t1)
    src_b1, _ = load_public_stdio_metrics_document(stdio_b)
    assert isinstance(src_b1, dict)
    st_b1 = ops_status_mod.update_short_observation_state(
        st_b0,
        research_host_status=200,
        research_host_health=host_ok,
        legacy_bridge_status=200,
        legacy_bridge_health=bridge_ok,
        public_stdio_metrics=src_b1,
        now=t2,
    )
    sec_b1 = st_b1["public_stdio_sources"]["dalton_sec"]
    assert sec_b1["last_raw"]["ok"] == 1
    assert sec_b1["accumulated"]["ok"] == 1
    assert sec_b1["accumulated"]["requests"] == 1

    # Second real call increments accurately to 2
    record_public_stdio_call("dalton_sec", ok=True, kind="real", path=stdio_b, boot_id="w-b", now=t3)
    src_b2, _ = load_public_stdio_metrics_document(stdio_b)
    st_b2 = ops_status_mod.update_short_observation_state(
        st_b1,
        research_host_status=200,
        research_host_health=host_ok,
        legacy_bridge_status=200,
        legacy_bridge_health=bridge_ok,
        public_stdio_metrics=src_b2,
        now=t3,
    )
    sec_b2 = st_b2["public_stdio_sources"]["dalton_sec"]
    assert sec_b2["last_raw"]["ok"] == 2
    assert sec_b2["accumulated"]["ok"] == 2

    # Sanity check: a historical file created BEFORE t0 (`first_sample_at < t0`) recovering after
    # a read failure STILL establishes a baseline with `accumulated.ok == 0` (no historical backfill).
    stdio_hist = tmp_path / "public_stdio_hist.json"
    record_public_stdio_call(
        "dalton_macro",
        ok=True,
        kind="real",
        path=stdio_hist,
        boot_id="w-hist",
        now=t0 - timedelta(seconds=120),
    )
    src_hist, _ = load_public_stdio_metrics_document(stdio_hist)
    st_hist = ops_status_mod.update_short_observation_state(
        st_b0,
        research_host_status=200,
        research_host_health=host_ok,
        legacy_bridge_status=200,
        legacy_bridge_health=bridge_ok,
        public_stdio_metrics=src_hist,
        now=t2,
    )
    macro_hist = st_hist["public_stdio_sources"]["dalton_macro"]
    assert macro_hist["last_raw"]["ok"] == 1
    assert macro_hist["accumulated"]["ok"] == 0


# ---------------------------------------------------------------------------
# Item 4 (Rows 4 & 5, Medium): Legacy page-2 business failure, host transport
#   exception per-page handling, and stale 10-page cache warning replacement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r6_item4_legacy_page2_business_failure_host_transport_error_and_stale_warning_replace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify all three Row 4 & Row 5 fixes:
    A) Legacy `data_gateway.py` (`native_request` + `fetch_transcripts`) catches page-2
       `isError=false` + `structuredContent.ok=false` via shared failure classifier and
       preserves `page_errors` + retryable `continuation_params.cursor` (not `no_match` / `complete=true`).
    B) Host `AlphaEngineConnector._run_transcript` catches non-timeout transport exceptions
       (`httpx.RemoteProtocolError` / `ConnectionResetError`) per page and preserves
       `page_errors` + retryable `continuation_params.cursor`.
    C) Host stale fallback on a 10-page-capped transcript cache REPLACES the original cursor
       paging warning on BOTH top-level `warnings` and `coverage.warnings`."""
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")

    # --- Part A: Legacy `data_gateway.py` via real `native_request` HTTP response ---
    page_idx = {"n": 0}

    def _make_fake_http_resp(body_dict: dict[str, Any]) -> Any:
        raw_bytes = json.dumps(body_dict, ensure_ascii=False).encode("utf-8")

        class _RespCtx:
            def __enter__(self) -> _RespCtx:
                return self

            def __exit__(self, *_exc: Any) -> bool:
                return False

            def read(self) -> bytes:
                return raw_bytes

        return _RespCtx()

    def _fake_open(req: Any, timeout: float | None = None) -> Any:
        page_idx["n"] += 1
        if page_idx["n"] == 1:
            return _make_fake_http_resp(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "isError": False,
                        "structuredContent": {
                            "results": [],
                            "has_more": True,
                            "cursor": "cur_legacy_p2_retry",
                        },
                    },
                }
            )
        # Page 2: isError=False BUT structuredContent.ok=False (structured business failure!)
        return _make_fake_http_resp(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "isError": False,
                    "structuredContent": {
                        "ok": False,
                        "status": "rate_limited",
                        "error_code": "rate_limited",
                        "status_code": 429,
                        "error": "AlphaEngine search quota exceeded",
                    },
                },
            }
        )

    fake_opener = create_autospec(urllib.request.OpenerDirector, instance=True)
    fake_opener.open.side_effect = _fake_open
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        create_autospec(urllib.request.build_opener, return_value=fake_opener),
    )
    monkeypatch.setattr(
        dg_mod,
        "_ticker_company_name",
        create_autospec(dg_mod._ticker_company_name, return_value="NVIDIA"),
    )

    reg = {"routes": [{"id": "alphaengine", "operations": ["search_library"]}]}
    dg_args = argparse.Namespace(
        ticker="NVDA",
        query="NVDA",
        start="2026-11-01",
        end="2026-11-28",
        limit=4,
        timeout=30,
    )
    leg_out = dg_mod.fetch_transcripts(reg, dg_args, None)
    assert leg_out["ok"] is False
    assert leg_out["status"] == "error", f"Must NOT misclassify as no_match: {leg_out}"
    assert leg_out["coverage"]["complete"] is False
    assert leg_out["coverage"]["pages_scanned"] == 2
    assert len(leg_out["page_errors"]) == 1 and leg_out["page_errors"][0]["page"] == 2
    assert leg_out["coverage"]["continuation_params"]["cursor"] == "cur_legacy_p2_retry"

    # --- Part B & C: Host `AlphaEngineConnector` ---
    own_file = tmp_path / "host_own_r6.json"
    own_file.write_text(
        json.dumps({"alphaengine_target_owner": ae_lock_mod.OWNER_RESEARCH_HOST}),
        encoding="utf-8",
    )
    ae = AlphaEngineConnector(
        cache_db=tmp_path / "ae_r6.sqlite3",
        usage_file=tmp_path / "ae_usage.json",
        alphaengine_usage_file=tmp_path / "ae_usage.jsonl",
        query_log_dir=tmp_path / "ae_qlog",
        ownership_file=own_file,
        company_name_resolver=lambda _t: "NVIDIA",
    )
    ae.initialize_from_ownership()
    orig_call_upstream = ae._call_upstream_mcp
    try:
        # Part B: Non-timeout transport exception on page 2 (`httpx.RemoteProtocolError` & `ConnectionResetError`)
        for exc_case, exc_obj in (
            ("remote_protocol", httpx.RemoteProtocolError("Server disconnected SECRET_DETAIL")),
            ("conn_reset", ConnectionResetError("Connection reset by peer")),
        ):
            call_n = {"n": 0}

            async def _page2_transport_err(
                operation: str,
                arguments: dict[str, Any],
                *,
                timeout_s: float = 30.0,
            ) -> dict[str, Any]:
                call_n["n"] += 1
                if call_n["n"] == 1:
                    return {
                        "ok": True,
                        "status": "ok",
                        "data": {
                            "structuredContent": {
                                "results": [],
                                "has_more": True,
                                "cursor": f"cur_host_{exc_case}",
                            }
                        },
                    }
                raise exc_obj

            monkeypatch.setattr(
                ae,
                "_call_upstream_mcp",
                create_autospec(orig_call_upstream, side_effect=_page2_transport_err),
            )
            host_tr = await ae.call_tool(
                "transcript",
                {
                    "ticker": "NVDA",
                    "query": f"NVDA-{exc_case}",
                    "start": "2026-11-01",
                    "end": "2026-11-28",
                },
                active_caps=frozenset({CapabilityId.ALPHAENGINE}),
            )
            assert host_tr["ok"] is False, exc_case
            assert host_tr["status"] == "error", exc_case
            assert host_tr["error_code"] == "upstream_transport_error", exc_case
            assert host_tr["coverage"]["complete"] is False, exc_case
            assert host_tr["page_errors"] == [{"page": 2, "error_code": "upstream_transport_error"}]
            assert host_tr["coverage"]["continuation_params"]["cursor"] == f"cur_host_{exc_case}"
            assert "SECRET_DETAIL" not in str(host_tr.get("error") or "")

        # Part C: 10-page-capped transcript cached -> stale fallback REPLACES cursor paging warning
        p10_count = {"n": 0}

        async def _ten_pages_with_more(
            operation: str,
            arguments: dict[str, Any],
            *,
            timeout_s: float = 30.0,
        ) -> dict[str, Any]:
            p10_count["n"] += 1
            idx = p10_count["n"]
            rows = (
                [
                    {
                        "doc_id": "tr-10p-1",
                        "title": "NVIDIA Q4 2026 Earnings Call",
                        "publish_time": "2026-11-25 10:00:00",
                    }
                ]
                if idx == 1
                else []
            )
            return {
                "ok": True,
                "status": "ok",
                "data": {
                    "structuredContent": {
                        "results": rows,
                        "has_more": True,
                        "cursor": f"cur_10p_{idx}",
                    }
                },
            }

        monkeypatch.setattr(
            ae,
            "_call_upstream_mcp",
            create_autospec(orig_call_upstream, side_effect=_ten_pages_with_more),
        )
        fresh_10p = await ae.call_tool(
            "transcript",
            {
                "ticker": "NVDA",
                "query": "NVDA-10pages",
                "start": "2026-11-01",
                "end": "2026-11-28",
            },
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert fresh_10p["ok"] is True
        assert fresh_10p["coverage"]["pages_scanned"] == 10
        assert fresh_10p["coverage"]["complete"] is False
        assert any("cursor 继续检索" in w for w in fresh_10p["coverage"]["warnings"])
        assert fresh_10p["coverage"]["continuation_params"]["cursor"] == "cur_10p_10"

        # Now hit rate limit on `fresh=True` -> serves stale copy with replaced actionable warnings!
        async def _rate_limit_429(
            operation: str,
            arguments: dict[str, Any],
            *,
            timeout_s: float = 30.0,
        ) -> dict[str, Any]:
            return {
                "ok": False,
                "status": "rate_limited",
                "error_code": "rate_limited",
                "error": "AlphaEngine upstream rate limited; retry later.",
                "status_code": 429,
                "breaker_reason": "rate_limited",
            }

        monkeypatch.setattr(
            ae,
            "_call_upstream_mcp",
            create_autospec(orig_call_upstream, side_effect=_rate_limit_429),
        )
        stale_10p = await ae.call_tool(
            "transcript",
            {
                "ticker": "NVDA",
                "query": "NVDA-10pages",
                "start": "2026-11-01",
                "end": "2026-11-28",
                "params": {"fresh": True},
            },
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert stale_10p["ok"] is True
        assert stale_10p["stale"] is True
        assert stale_10p["cursor_unavailable"] == "stale"
        assert "continuation_params" not in stale_10p["coverage"]
        assert "continuation_params" not in stale_10p["data"]["coverage"]
        assert stale_10p["warnings"] == [ae_cache_mod.STALE_CONTINUATION_NOTE]
        assert stale_10p["coverage"]["warnings"] == [ae_cache_mod.STALE_CONTINUATION_NOTE]
        assert stale_10p["data"]["coverage"]["warnings"] == [ae_cache_mod.STALE_CONTINUATION_NOTE]
        for w_list in (
            stale_10p["warnings"],
            stale_10p["coverage"]["warnings"],
            stale_10p["data"]["coverage"]["warnings"],
        ):
            assert all("cursor 继续检索" not in w and "通过 alphaengine cursor" not in w for w in w_list)
        assert ae_cache_mod.STALE_CURSOR_NOTE in stale_10p["hint"]
        assert "continuation_params" not in stale_10p["hint"]
    finally:
        await ae.shutdown()


# ---------------------------------------------------------------------------
# Item 5 (Row 6, Medium): Strict CSV parsing rejects unclosed quote in last col
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r6_item5_cn_leverage_strict_csv_unclosed_quote_dual_side_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Truncating a quoted last column (`cn_leverage`) MUST fail with `invalid_source` on
    BOTH legacy bridge and host `MarketRegimeConnector`."""
    _clean_env(monkeypatch, app_env="dalton")
    pipe_json = tmp_path / "pipeline_status.json"
    pipe_json.write_text(
        json.dumps({"两融核心": {"status": "completed", "updated": "2026-11-28T08:00:00Z"}}),
        encoding="utf-8",
    )
    signals_json = tmp_path / "signals.json"
    signals_json.write_text(json.dumps({"ok": True}), encoding="utf-8")
    crowding_json = tmp_path / "crowding.json"
    crowding_json.write_text(json.dumps({"rows": []}), encoding="utf-8")
    csv_path = tmp_path / "cn_leverage_unwind.csv"
    csv_path.write_text(
        'date,unwind_pressure_score,regime\n2026-11-28,50.0,"elevated_truncated',
        encoding="utf-8",
    )

    ref = date(2026, 11, 28)
    bridge = _make_bridge(tmp_path)
    bridge.cfg.sentiment_signals_json = signals_json
    bridge.cfg.cn_crowding_official_json = crowding_json
    bridge.cfg.cn_leverage_status_json = pipe_json
    bridge.cfg.cn_leverage_unwind_csv = csv_path
    bridge._reference_date = lambda: ref

    mr_conn = MarketRegimeConnector(
        data_root=tmp_path,
        environ={
            "DALTON_SENTIMENT_SIGNALS_JSON": str(signals_json),
            "DALTON_INDEX_CROWDING_JSON": str(crowding_json),
            "DALTON_CN_LEVERAGE_STATUS_JSON": str(pipe_json),
            "DALTON_CN_LEVERAGE_UNWIND_CSV": str(csv_path),
        },
        reference_date_fn=lambda: ref,
    )
    try:
        leg_res = bridge._build_market_regime_sync({"route": "market-regime", "operation": "cn_leverage"})
        host_res = await mr_conn.call_tool(
            "cn_leverage",
            {},
            active_caps=frozenset({CapabilityId.DATA_JOBS}),
        )
        assert leg_res["ok"] is False
        assert host_res["ok"] is False
        assert leg_res["status"] == "invalid_source"
        assert host_res["status"] == "invalid_source"
        assert "Failed to parse CSV" in leg_res["error"]
        assert host_res["error"] == leg_res["error"]
    finally:
        await bridge.close()
