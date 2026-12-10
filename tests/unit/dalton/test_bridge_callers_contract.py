"""Contract and behavior tests for researchdata bridge callers, watch probes, and nightly delta collect."""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

from scripts.dalton.researchdata_bridge import (
    PARAM_ALIAS_TABLE,
    ROUTE_CONTRACT_SPECS,
    _normalize_and_validate_call_args,
)
from src.dalton.autonomy.probes import COMPANY_PROBES
from src.dalton.autonomy.probes.cnhk import build_cnhk_filings_request
from src.dalton.data_map.health import build_route_probe_spec

REPO_ROOT = Path(__file__).resolve().parents[3]
COLLECT_SCRIPT_PATH = (
    REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-thesis-delta" / "scripts" / "collect.py"
)


def _load_collect_module():
    spec = importlib.util.spec_from_file_location("dalton_thesis_delta_collect", COLLECT_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Every file under src/dalton, plugins/dalton/**/scripts, scripts/dalton that constructs
# a JSON-RPC `"method": "tools/call"` request must either be covered by contract assertions
# below or listed here with an explicit reason.
COVERED_BRIDGE_CALLER_FILES: set[str] = {
    "src/dalton/autonomy/probes/cnhk.py",
    "src/dalton/data_map/health.py",
    "scripts/dalton/research_runtime/host_connectors/bridge_alphaengine_proxy.py",
    "scripts/dalton/ops/prod/preflight.py",
    "src/dalton/tools/model_audit_tools.py",
}

DOCUMENTED_TOOLS_CALL_EXCEPTIONS: dict[str, str] = {
    "scripts/dalton/research_runtime/host_connectors/alphaengine.py": (
        "Research host AlphaEngine connector (research bridge batch 4) forwarding native "
        "AlphaEngine MCP tools to the local upstream server; it serves the host route "
        "/mcp/alphaengine and is not an external caller of the bridge route contract."
    ),
    "scripts/dalton/ai_finance/alphaengine_earnings_ai_scan.py": (
        "Optional explicit-URL transport calls native AlphaEngine MCP tools "
        "auth_status/search_library/get_document, without bridge route arguments. "
        "The scheduled automation injects the authenticated ResearchDataBridge adapter."
    ),
    "scripts/dalton/researchdata_bridge.py": (
        "Bridge server internal stdio transport forwarding (_call_alphaengine_stdio_direct, "
        "_call_guidepoint_stdio_direct, _forward_stdio_rpc) to upstream MCP subprocesses, "
        "not an external caller of the bridge route contract."
    ),
    "scripts/dalton/realrun/check_env.py": (
        "Environment readiness check calling catalog(action='list'), which is the catalog "
        "listing tool rather than a route-dispatched research/finance tool."
    ),
    "scripts/dalton/realrun/g7_bridge.py": (
        "One-off G7 live acceptance evidence script exercising sec:financials and company-wiki:search."
    ),
    "scripts/dalton/realrun/g4_autonomy.py": (
        "Historical G4 real-run evidence script (_check_live_internal_literature_today), not production runtime."
    ),
    "scripts/dalton/ops/prod/migrate_automation_instructions_b4.py": (
        "Batch 4 offline automation instruction migration tool; references 'tools/call' only inside "
        "read-only regex/AST detectors for legacy JSON-RPC envelopes in stored instructions and never "
        "issues live bridge HTTP requests."
    ),
    "scripts/dalton/research_runtime/scripts/data_gateway.py": (
        "Migrated OpenClaw downstream MCP gateway inside research_runtime: invokes upstream MCP servers "
        "(per data_sources.json) rather than calling Dalton's HTTP bridge route contract."
    ),
    "scripts/dalton/research_runtime/extra_plugins/dalton-wechat-mp/sync.py": (
        "Extra plugin sync job inside research_runtime: calls the local AlphaEngine MCP tools directly "
        "over local HTTP (same as the TMTB sync) rather than Dalton's HTTP bridge route contract."
    ),
    "scripts/dalton/research_runtime/scripts/tmtb_alphaengine_sync.py": (
        "Migrated OpenClaw TMTB AlphaEngine sync helper inside research_runtime: calls upstream AlphaEngine "
        "MCP tools directly over local HTTP/stdio rather than Dalton's HTTP bridge route contract."
    ),
    "scripts/dalton/research_runtime/skills/employee-reviews/scripts/employee_reviews_cli.py": (
        "Migrated OpenClaw employee-reviews skill CLI inside research_runtime: forwards downstream MCP "
        "tools/call to upstream skill backends rather than calling Dalton's HTTP bridge route contract."
    ),
    "scripts/dalton/research_runtime/skills/guidepoint-transcript-search/scripts/gp_search.py": (
        "Migrated OpenClaw guidepoint-transcript-search skill CLI inside research_runtime: forwards downstream "
        "MCP tools/call to the local Guidepoint proxy service rather than calling Dalton's HTTP bridge route contract."
    ),
    "scripts/dalton/research_runtime/host_connectors/guidepoint.py": (
        "Commercial Guidepoint connector on dalton-research-host: calls vendor native Guidepoint MCP "
        "(https://clapi.guidepoint.io/mcp-server/v1/mcp) with OAuth Bearer token rather than Dalton's HTTP bridge."
    ),
    "src/dalton/integrations/google_calendar.py": (
        "Personal Google Calendar integration client: calls Google's official Calendar MCP endpoint "
        "(https://calendarmcp.googleapis.com/mcp/v1) with user OAuth Bearer token rather than Dalton's HTTP bridge."
    ),
    "src/dalton/mcp_gateway/research_client.py": (
        "MCP gateway Batch 4 research-host JSON-RPC client: invokes dalton-research-host "
        "POST /mcp/{connector_id} directly with signed per-request X-Dalton-Caller-Token "
        "rather than Dalton's legacy HTTP researchdata bridge route contract."
    ),
}


def _accepted_param_and_alias_names(route: str, spec: dict[str, Any]) -> set[str]:
    accepted = {"route", "operation"} | set(spec.get("accepted_params") or [])
    nested_accepted = set(spec.get("accepted_nested_params") or [])
    for scope in ("*", route):
        alias_map = PARAM_ALIAS_TABLE.get(scope) or {}
        for alias_name, target in alias_map.items():
            if target.startswith("params."):
                if target.split(".", 1)[1] in nested_accepted:
                    accepted.add(alias_name)
            elif target in accepted:
                accepted.add(alias_name)
    return accepted


def assert_valid_bridge_call(tool_name: str, arguments: dict[str, Any]) -> None:
    """Assert that a bridge tool call conforms to ROUTE_CONTRACT_SPECS and passes bridge validation."""
    assert isinstance(arguments, dict), f"arguments must be a dict, got {type(arguments)}"
    route = arguments.get("route")
    assert isinstance(route, str) and route in ROUTE_CONTRACT_SPECS, (
        f"Unknown or missing route {route!r}; must exist in ROUTE_CONTRACT_SPECS"
    )
    spec = ROUTE_CONTRACT_SPECS[route]

    # 1. Tool name matches route spec
    assert tool_name == spec["tool"], (
        f"Route {route!r} expects tool {spec['tool']!r}, got {tool_name!r}"
    )

    # 2. Operation is supported by this route (canonical operations or operation_aliases)
    op = arguments.get("operation") or arguments.get("action") or spec.get("default_operation")
    supported_ops = set(spec.get("operations") or []) | set((spec.get("operation_aliases") or {}).keys())
    assert op in supported_ops, (
        f"Route {route!r} does not support operation {op!r}; supported={sorted(supported_ops)}"
    )

    # 3. Every top-level parameter is in accepted_params or a registered schema alias for this route
    allowed_top = _accepted_param_and_alias_names(route, spec)
    unknown_top = set(arguments.keys()) - allowed_top
    assert not unknown_top, (
        f"Route {route!r} received unsupported top-level params {sorted(unknown_top)}; "
        f"allowed={sorted(allowed_top)}"
    )

    # 4. Every nested `params` key is in accepted_nested_params
    nested = arguments.get("params")
    if nested is not None:
        assert isinstance(nested, dict), f"Route {route!r} nested 'params' must be a dict"
        allowed_nested = set(spec.get("accepted_nested_params") or [])
        unknown_nested = set(nested.keys()) - allowed_nested
        assert not unknown_nested, (
            f"Route {route!r} received unsupported nested params {sorted(unknown_nested)}; "
            f"allowed={sorted(allowed_nested)}"
        )

    # 5. Bridge's own _normalize_and_validate_call_args accepts the call without error
    _, _, validation_err = _normalize_and_validate_call_args(tool_name, dict(arguments))
    assert validation_err is None, (
        f"Bridge _normalize_and_validate_call_args rejected ({tool_name}, {arguments}): {validation_err}"
    )


def test_watch_probes_exclude_internal() -> None:
    """Verify watch COMPANY_PROBES does not contain 'internal' and internal.py is removed."""
    assert "internal" not in COMPANY_PROBES
    assert COMPANY_PROBES == ("sec", "cnhk", "agenda", "earnings")
    assert not (REPO_ROOT / "src" / "dalton" / "autonomy" / "probes" / "internal.py").exists()
    assert importlib.util.find_spec("src.dalton.autonomy.probes.internal") is None


def test_all_tools_call_sites_covered_or_explicitly_documented() -> None:
    """Ensure every Python file constructing `'method': 'tools/call'` in dalton directories is covered or documented."""
    scan_roots = [
        REPO_ROOT / "src" / "dalton",
        REPO_ROOT / "plugins" / "dalton",
        REPO_ROOT / "scripts" / "dalton",
    ]
    found_files: set[str] = set()
    for root in scan_roots:
        for py_file in root.rglob("*.py"):
            text = py_file.read_text(encoding="utf-8", errors="replace")
            if '"method": "tools/call"' in text or "'method': 'tools/call'" in text:
                found_files.add(str(py_file.relative_to(REPO_ROOT)))

    accounted_for = COVERED_BRIDGE_CALLER_FILES | set(DOCUMENTED_TOOLS_CALL_EXCEPTIONS.keys())
    unaccounted = found_files - accounted_for
    assert not unaccounted, (
        f"Found uncovered 'tools/call' sites not in COVERED_BRIDGE_CALLER_FILES or "
        f"DOCUMENTED_TOOLS_CALL_EXCEPTIONS: {sorted(unaccounted)}"
    )
    for rel_path in COVERED_BRIDGE_CALLER_FILES:
        assert rel_path in found_files, f"Expected covered caller file {rel_path} to contain tools/call"
    for rel_path, reason in DOCUMENTED_TOOLS_CALL_EXCEPTIONS.items():
        assert reason.strip(), f"Exception {rel_path} must document a non-empty reason"


def test_cnhk_probe_request_matches_bridge_route_contract() -> None:
    """Verify probes/cnhk.py request construction conforms to ROUTE_CONTRACT_SPECS['cn-hk']."""
    tool_name, arguments = build_cnhk_filings_request(
        ticker="00700",
        start="2026-10-01",
        end="2026-10-24",
        limit=50,
    )
    assert_valid_bridge_call(tool_name, arguments)

    tool_name_pag, arguments_pag = build_cnhk_filings_request(
        ticker="00700",
        start="2026-10-22",
        end="2026-10-22",
        limit=50,
        start_page=2,
        max_pages=3,
    )
    assert arguments_pag["params"] == {"start_page": 2, "max_pages": 3}
    assert_valid_bridge_call(tool_name_pag, arguments_pag)

    tool_name_da, arguments_da = build_cnhk_filings_request(
        ticker="00700",
        start="2026-10-22",
        end="2026-10-22",
        limit=50,
        deadline_at=1_795_000_008.0,
    )
    assert arguments_da["params"] == {"deadline_at": 1_795_000_008.0}
    assert_valid_bridge_call(tool_name_da, arguments_da)

    tool_name_dl, arguments_dl = build_cnhk_filings_request(
        ticker="00700",
        start="2026-10-22",
        end="2026-10-22",
        limit=50,
        deadline_s=8.0,
    )
    assert arguments_dl["params"] == {"deadline_s": 8.0}
    assert_valid_bridge_call(tool_name_dl, arguments_dl)

    _, _, err_quote_params = _normalize_and_validate_call_args(
        "finance",
        {"route": "cn-hk", "operation": "quote", "ticker": "00700", "params": {"max_pages": 2}},
    )
    assert err_quote_params is not None
    assert err_quote_params["error_code"] == "unsupported_parameters"

    _, _, err_bad_pages = _normalize_and_validate_call_args(
        "finance",
        {
            "route": "cn-hk",
            "operation": "filings",
            "ticker": "00700",
            "start": "2026-10-22",
            "end": "2026-10-22",
            "params": {"max_pages": 0},
        },
    )
    assert err_bad_pages is not None
    assert err_bad_pages["error_code"] == "invalid_nested_param_value"

    for bad_deadline_at in (0, -1, 1e12, True, "1795000008"):
        _, _, err_bad_da = _normalize_and_validate_call_args(
            "finance",
            {
                "route": "cn-hk",
                "operation": "filings",
                "ticker": "00700",
                "start": "2026-10-22",
                "end": "2026-10-22",
                "params": {"deadline_at": bad_deadline_at},
            },
        )
        assert err_bad_da is not None
        assert err_bad_da["error_code"] == "invalid_nested_param_value"

    for bad_deadline in (0, -1, 601, True, "8"):
        _, _, err_bad_dl = _normalize_and_validate_call_args(
            "finance",
            {
                "route": "cn-hk",
                "operation": "filings",
                "ticker": "00700",
                "start": "2026-10-22",
                "end": "2026-10-22",
                "params": {"deadline_s": bad_deadline},
            },
        )
        assert err_bad_dl is not None
        assert err_bad_dl["error_code"] == "invalid_nested_param_value"


def test_cn_price_fallback_quote_request_matches_bridge_route_contract() -> None:
    """cn_price_fallback 的 cn-hk 备用报价请求符合路由契约（quote 只收 ticker）。"""
    import importlib.util

    guard_path = (
        REPO_ROOT
        / "plugins"
        / "dalton"
        / "skills"
        / "dalton-stock-move"
        / "scripts"
        / "cn_price_fallback.py"
    )
    spec = importlib.util.spec_from_file_location("cn_price_fallback_contract", guard_path)
    assert spec is not None and spec.loader is not None
    guard_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard_mod)

    tool_name, arguments = guard_mod.build_cn_hk_quote_request("02525")
    assert tool_name == "finance"
    assert arguments == {"route": "cn-hk", "operation": "quote", "ticker": "02525"}
    assert_valid_bridge_call(tool_name, arguments)


def test_collect_six_internal_sources_and_sec_requests_match_bridge_route_contract() -> None:
    """Verify collect.py builds contract-compliant requests for all 6 internal sources and SEC filings."""
    collect_mod = _load_collect_module()

    expected_six = ["company-wiki", "guidepoint", "funda-ai", "sales-notes", "tmtb", "alphaengine"]
    assert list(collect_mod.ALL_INTERNAL_SOURCES) == expected_six
    assert set(collect_mod.INTERNAL_ROUTES) == {
        "company-wiki",
        "guidepoint",
        "funda-ai",
        "sales-notes",
        "tmtb",
    }

    meta = {
        "ticker": "META",
        "name": "Meta Platforms",
        "aliases": ["META", "Meta Platforms", "Facebook"],
        "sec_forms": list(collect_mod.DEFAULT_SEC_FORMS),
    }
    since = "2026-10-21"
    until = "2026-10-24"

    expected_dedicated_tools = {
        "company-wiki": "dalton_company_wiki.list",
        "guidepoint": "dalton_guidepoint.search_library",
        "sales-notes": "dalton_sales_notes.search",
        "tmtb": "dalton_tmtb.search",
        "funda-ai": "dalton_funda_ai.search",
    }
    for route in collect_mod.ALL_INTERNAL_SOURCES:
        tool_name, req_args = collect_mod.build_internal_route_request(route, meta, since, until)
        if route in expected_dedicated_tools:
            assert tool_name == expected_dedicated_tools[route]
            assert "route" not in req_args
            assert "operation" not in req_args
        else:
            assert req_args["route"] == route
            assert_valid_bridge_call(tool_name, req_args)

    # Guidepoint specific contract checks: dedicated connector, company name + ticker in query, time window start/end
    gp_tool, gp_args = collect_mod.build_internal_route_request("guidepoint", meta, since, until)
    assert gp_tool == "dalton_guidepoint.search_library"
    assert "META" in gp_args["query"] and "Meta Platforms" in gp_args["query"]
    assert gp_args["start"] == since
    assert gp_args["end"] == until
    assert "ticker" not in gp_args

    # SEC filings requests
    for form in collect_mod.DEFAULT_SEC_FORMS:
        sec_tool, sec_args = collect_mod.build_sec_filing_request("META", form, limit=5)
        assert_valid_bridge_call(sec_tool, sec_args)

    # Data map health probe specs for all routes in ROUTE_CONTRACT_SPECS
    for route_id, spec in ROUTE_CONTRACT_SPECS.items():
        probe_tool, probe_args = build_route_probe_spec(route_id, spec["tool"])
        assert_valid_bridge_call(probe_tool, probe_args)

    # Positive check: document_categories is accepted on alphaengine search_library
    assert_valid_bridge_call(
        "research",
        {
            "route": "alphaengine",
            "operation": "search_library",
            "query": "Meta Platforms",
            "params": {"sort": "relevance", "document_categories": ["sell_side_report"]},
        },
    )

    # Guard verification: invalid parameter names or nested params fail immediately
    with pytest.raises(AssertionError):
        assert_valid_bridge_call(
            "research",
            {
                "route": "alphaengine",
                "operation": "search_library",
                "query": "Meta Platforms",
                "params": {"sort": "relevance", "nonexistent_nested_param": ["sell_side_report"]},
            },
        )


def test_collect_scans_all_six_internal_sources_and_normalizes_guidepoint_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify collect_internal_and_ae queries all 6 internal sources and formats guidepoint:<id>."""
    collect_mod = _load_collect_module()

    called_routes: list[str] = []

    _DEDICATED_TOOL_TO_ROUTE = {
        "dalton_company_wiki.list": "company-wiki",
        "dalton_guidepoint.search_library": "guidepoint",
        "dalton_sales_notes.search": "sales-notes",
        "dalton_tmtb.search": "tmtb",
        "dalton_funda_ai.search": "funda-ai",
    }

    def _fake_bridge(tool_name: str, arguments: dict[str, Any], timeout: int = 120) -> dict[str, Any]:
        if tool_name in _DEDICATED_TOOL_TO_ROUTE:
            route = _DEDICATED_TOOL_TO_ROUTE[tool_name]
        else:
            assert_valid_bridge_call(tool_name, arguments)
            route = arguments["route"]
        called_routes.append(route)
        if route == "company-wiki":
            return {
                "ok": True,
                "status": "ok",
                "data": {
                    "ok": True,
                    "status": "ok",
                    "results": [
                        {
                            "document_id": "wiki:meta-ai-2026",
                            "company": "META",
                            "title": "Meta AI Capex Notes",
                            "date": "2026-10-23",
                        }
                    ],
                },
            }
        if route == "guidepoint":
            return {
                "ok": True,
                "status": "ok",
                "data": {
                    "ok": True,
                    "status": "ok",
                    "data": {
                        "structuredContent": {
                            "data": [
                                {
                                    "id": "library_ts:gp-1001",
                                    "transcript_name": "Former Meta Reels Ads Director",
                                    "date": "2026-10-23",
                                    "snippet": "CPM grew 12% YoY.",
                                },
                                {
                                    "id": "gp-old-999",
                                    "transcript_name": "Out of window transcript",
                                    "date": "2026-09-01",
                                    "snippet": "Should be filtered out by date window.",
                                },
                            ]
                        }
                    },
                },
            }
        if route == "alphaengine":
            return {
                "ok": True,
                "status": "ok",
                "data": {
                    "ok": True,
                    "status": "ok",
                    "results": [
                        {
                            "doc_id": "ae-501",
                            "title": "Meta Q3 Preview",
                            "publish_time": "2026-10-22",
                            "snippet": "Raising FY26 EPS.",
                        }
                    ],
                },
            }
        return {
            "ok": True,
            "status": "ok",
            "data": {
                "ok": True,
                "status": "ok",
                "results": [
                    {
                        "document_id": f"{route}:doc-1",
                        "title": f"{route} note on META",
                        "date": "2026-10-22",
                        "snippet": "META ad demand check",
                    }
                ],
            },
        }

    mock_bridge = create_autospec(collect_mod.call_bridge_jsonrpc, side_effect=_fake_bridge)
    monkeypatch.setattr(collect_mod, "call_bridge_jsonrpc", mock_bridge)

    meta = {
        "ticker": "META",
        "name": "Meta Platforms",
        "aliases": ["META", "Meta Platforms"],
        "sec_forms": ["8-K"],
    }
    internal_data, ae_data = collect_mod.collect_internal_and_ae(
        meta=meta,
        since="2026-10-21",
        until="2026-10-24",
        seen=set(),
        skip_ae=False,
    )

    assert set(called_routes) == {
        "company-wiki",
        "guidepoint",
        "funda-ai",
        "sales-notes",
        "tmtb",
        "alphaengine",
    }
    assert set(internal_data["status"].keys()) == {
        "company-wiki",
        "guidepoint",
        "funda-ai",
        "sales-notes",
        "tmtb",
        "alphaengine",
    }
    assert all(st["ok"] is True for st in internal_data["status"].values())
    assert "guidepoint:gp-1001" in internal_data["new"]
    assert "guidepoint:gp-old-999" not in internal_data["new"]
    assert internal_data["new"]["guidepoint:gp-1001"]["route"] == "guidepoint"
    assert "alphaengine:ae-501" in ae_data["new"]


def test_collect_source_failure_never_short_circuits_and_surfaces_status(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify that when any source returns ok:false, short-circuit is blocked and failure is surfaced in outputs."""
    collect_mod = _load_collect_module()

    def _fake_bridge_with_gp_failure(
        tool_name: str,
        arguments: dict[str, Any],
        timeout: int = 120,
    ) -> dict[str, Any]:
        route = arguments.get("route")
        if tool_name == "dalton_guidepoint.search_library" or route == "guidepoint":
            return {
                "ok": False,
                "status": "error",
                "error": "[参数错误] guidepoint 不支持 --ticker",
                "data": {"ok": False, "status": "error", "error": "[参数错误] guidepoint 不支持 --ticker"},
            }
        if tool_name == "finance":
            return {"ok": True, "status": "ok", "data": {"ok": True, "rows": []}}
        return {"ok": True, "status": "ok", "data": {"ok": True, "status": "ok", "results": []}}

    mock_bridge = create_autospec(
        collect_mod.call_bridge_jsonrpc,
        side_effect=_fake_bridge_with_gp_failure,
    )
    mock_consensus = create_autospec(
        collect_mod.fetch_consensus_snapshot,
        return_value={
            "ticker": "META",
            "fetched_at": "2026-10-24T21:30:00-04:00",
            "earnings_estimate": {},
            "revenue_estimate": {},
            "eps_trend": {},
            "eps_revisions": {},
            "price_targets": {},
            "price": {},
        },
    )
    monkeypatch.setattr(collect_mod, "call_bridge_jsonrpc", mock_bridge)
    monkeypatch.setattr(collect_mod, "fetch_consensus_snapshot", mock_consensus)
    # cmd_collect 启动即核 researchdata 调用路；本测试用桥替身，绕过探测
    monkeypatch.setattr(
        collect_mod,
        "resolve_researchdata_transport",
        create_autospec(
            collect_mod.resolve_researchdata_transport,
            return_value={"mode": "bridge", "call": "http://bridge.test/rpc", "error": ""},
        ),
    )

    rc = collect_mod.cmd_collect(
        argparse.Namespace(
            ticker="META",
            workspace_dir=str(tmp_path),
            since="2026-10-21",
            run_id="20261024-2130",
            no_ae=False,
            no_web=True,
            json=True,
        )
    )
    assert rc == 0
    stdout_summary = json.loads(capsys.readouterr().out)

    # All new document counts are 0 and auto_flags is empty, yet guidepoint failed:
    assert stdout_summary["counts"] == {"internal": 0, "alphaengine": 0, "sec": 0, "x": 0}
    assert stdout_summary["auto_flags"] == []
    assert stdout_summary["internal_status"]["guidepoint"]["ok"] is False
    assert stdout_summary["all_sources_ok"] is False
    assert stdout_summary["short_circuit_eligible"] is False
    assert any(
        f["source"] == "guidepoint" and "guidepoint" in f["error"]
        for f in stdout_summary["failed_sources"]
    )

    pkt_md = (tmp_path / stdout_summary["packet_md"]).read_text(encoding="utf-8")
    assert "guidepoint 本轮取数失败" in pkt_md
    assert "（`short_circuit_eligible`）**：`false`" in pkt_md


def test_connector_transport_legacy_fallback_matches_bridge_route_contract(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify connector_transport.py legacy fallback calls conform to ROUTE_CONTRACT_SPECS."""
    import importlib.util

    ct_path = (
        REPO_ROOT
        / "plugins"
        / "dalton"
        / "skills"
        / "dalton-conventions"
        / "scripts"
        / "connector_transport.py"
    )
    spec = importlib.util.spec_from_file_location("connector_transport_contract", ct_path)
    assert spec is not None and spec.loader is not None
    ct_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ct_mod)

    import sys
    import types

    from harness.core.sandbox import mcp_client_runtime

    captured: list[tuple[str, dict[str, Any]]] = []

    def _capture_call(
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> tuple[bool, Any]:
        assert server_name == "researchdata"
        assert_valid_bridge_call(tool_name, arguments)
        captured.append((tool_name, dict(arguments)))
        return False, {"ok": True, "status": "ok", "results": []}

    cfg = tmp_path / "mcp_client_config.json"
    cfg.write_text(json.dumps({"servers": {"researchdata": {"enabled": True}}}), encoding="utf-8")
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(cfg))
    fake_mcp = types.ModuleType("mcp_client")
    fake_mcp.call_mcp_tool_with_error_flag = create_autospec(  # type: ignore[attr-defined]
        mcp_client_runtime.call_mcp_tool_with_error_flag, side_effect=_capture_call
    )
    monkeypatch.setitem(sys.modules, "mcp_client", fake_mcp)

    assert ct_mod.call_sec_operation("list-filings", {"ticker": "NVDA", "limit": 2})["ok"] is True
    assert ct_mod.call_macro_operation("fred", {"series": "DGS10", "start": "2026-01-01", "end": "2026-06-01", "limit": 5})["ok"] is True
    assert ct_mod.call_macro_operation("tga", {"start": "2026-01-01", "end": "2026-06-01", "limit": 5})["ok"] is True
    assert ct_mod.call_research_route("company-wiki", "search", {"query": "NVDA", "limit": 3})["ok"] is True

    assert [t for t, _ in captured] == ["finance", "macro", "macro", "research"]
    assert captured[1][1]["route"] == "fred"
    assert captured[2][1]["route"] == "treasury"
    assert captured[2][1]["dataset"] == "tga"


@pytest.mark.asyncio
async def test_federated_alphaengine_proxy_matches_bridge_route_contract() -> None:
    """Verify LegacyBridgeAlphaEngineProxy sends a contract-compliant research/alphaengine tools/call."""
    import httpx
    from pathlib import Path
    import sys

    runtime_dir = str(Path(__file__).resolve().parents[3] / "scripts" / "dalton" / "research_runtime")
    if runtime_dir not in sys.path:
        sys.path.insert(0, runtime_dir)
    from host_connectors.bridge_alphaengine_proxy import LegacyBridgeAlphaEngineProxy

    seen_bodies: list[dict[str, Any]] = []
    seen_headers: list[dict[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        seen_headers.append(dict(request.headers))
        params = body["params"]
        assert_valid_bridge_call(params["name"], params["arguments"])
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "structuredContent": {
                        "ok": True,
                        "status": "ok",
                        "results": [{"document_id": "ae:1", "title": "NVDA"}],
                    }
                },
            },
        )

    transport = httpx.MockTransport(_handler)

    def _make_client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("trust_env", None)
        return httpx.AsyncClient(transport=transport, **kwargs)

    proxy = LegacyBridgeAlphaEngineProxy(
        bridge_mcp_url="http://127.0.0.1:8960/mcp",
        bridge_token="bridge-secret-tok",
        client_factory=_make_client,
    )
    res = await proxy.search("NVDA", "2026-01-01", "2026-06-01", 5, {"sort": "relevance"}, "user:alice")
    assert res["ok"] is True
    assert len(seen_bodies) == 1
    assert seen_headers[0]["authorization"] == "Bearer bridge-secret-tok"
    assert seen_headers[0]["x-dalton-caller-key"] == "user:alice"


def test_preflight_probe_services_legacy_requests_match_bridge_route_contract() -> None:
    import sys

    preflight_path = REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "preflight.py"
    spec = importlib.util.spec_from_file_location("dalton_preflight_contract_check", preflight_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    for route, op in (("company-wiki", "search"), ("guidepoint", "search_library")):
        rpc = mod.build_legacy_bridge_probe_rpc(route, op, "cloud", req_id=1, limit=1)
        assert rpc["method"] == "tools/call"
        params = rpc["params"]
        assert_valid_bridge_call(params["name"], params["arguments"])


@pytest.mark.asyncio
async def test_model_audit_research_host_requests_match_bridge_route_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify model_audit_tools._fetch_default_research_host_facts uses Batch 4 connectors in B4
    (`/mcp/cnhk` + `dalton_sec`) AND falls back cleanly to legacy bridge CN/HK in pre-cutover `b3b_steady`."""
    import io
    import urllib.request

    from src.dalton import data_map
    from src.dalton import settings as dalton_settings
    from src.dalton.tools import model_audit_tools

    captured: list[tuple[str, dict[str, Any], dict[str, str]]] = []
    sec_calls: list[str] = []

    class _FakeResp(io.BytesIO):
        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 10.0) -> _FakeResp:
        del timeout
        body = json.loads((req.data or b"{}").decode("utf-8"))
        assert body["method"] == "tools/call"
        hdrs = {k.lower(): v for k, v in req.header_items()}
        captured.append((req.full_url, body, hdrs))
        return _FakeResp(
            json.dumps(
                {"jsonrpc": "2.0", "id": body["id"], "result": {"structuredContent": {"facts": []}}}
            ).encode("utf-8")
        )

    async def _fake_sec(
        ticker: str,
        *,
        fiscal_year_end_month: int | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        del fiscal_year_end_month
        sec_calls.append(ticker)
        return [], None

    monkeypatch.setattr(
        model_audit_tools,
        "has_capability",
        create_autospec(model_audit_tools.has_capability, return_value=True),
    )
    monkeypatch.setattr(
        model_audit_tools,
        "_fetch_default_sec_facts",
        create_autospec(model_audit_tools._fetch_default_sec_facts, side_effect=_fake_sec),
    )
    monkeypatch.setattr(
        dalton_settings,
        "get_dalton_research_host_base_url",
        create_autospec(dalton_settings.get_dalton_research_host_base_url, return_value="http://127.0.0.1:8951"),
    )
    monkeypatch.setattr(
        dalton_settings,
        "get_dalton_research_host_token",
        create_autospec(dalton_settings.get_dalton_research_host_token, return_value="rh-tok-test"),
    )
    monkeypatch.setattr(
        data_map,
        "resolve_researchdata_endpoint_and_token",
        create_autospec(
            data_map.resolve_researchdata_endpoint_and_token,
            return_value=("http://127.0.0.1:8960/mcp", "br-tok-test", set()),
        ),
    )
    monkeypatch.setattr(urllib.request, "urlopen", create_autospec(urllib.request.urlopen, side_effect=_fake_urlopen))

    # 1) Batch 4 active (`b4_forwarding`) -> CN/HK calls `:8951/mcp/cnhk` native `filings`; US calls `dalton_sec`
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_BATCH3_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")

    facts_us, _err_us = await model_audit_tools._fetch_default_research_host_facts("NVDA")
    assert facts_us == []
    facts_hk, _err_hk = await model_audit_tools._fetch_default_research_host_facts("0700.HK")
    assert facts_hk == []

    assert sec_calls == ["NVDA"]
    assert len(captured) == 1
    assert captured[0][0] == "http://127.0.0.1:8951/mcp/cnhk"
    assert captured[0][1]["params"]["name"] == "filings"
    assert captured[0][1]["params"]["arguments"]["ticker"] == "0700.HK"
    assert "start" in captured[0][1]["params"]["arguments"] and "end" in captured[0][1]["params"]["arguments"]
    assert "route" not in captured[0][1]["params"]["arguments"]
    assert captured[0][2]["authorization"] == "Bearer rh-tok-test"
    assert "x-dalton-bridge-token" not in captured[0][2]

    # 2) Pre-cutover `b3b_steady` (Batch 4 connectors NOT enabled on :8951 yet) -> field-for-field
    #    identical to baseline e47e1f770 for BOTH non-CN/HK (`finance(route="sec", operation="financials")`)
    #    and CN/HK (`finance(route="cn-hk", operation="filings")`), with both auth headers, and
    #    WITHOUT calling `_fetch_default_sec_facts`.
    captured.clear()
    sec_calls.clear()
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "false")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "full")

    await model_audit_tools._fetch_default_research_host_facts("NVDA")
    await model_audit_tools._fetch_default_research_host_facts("0700.HK")
    assert sec_calls == []
    assert len(captured) == 2

    us_url, us_body, us_hdrs = captured[0]
    assert us_url == "http://127.0.0.1:8960/mcp"
    assert us_body == {
        "jsonrpc": "2.0",
        "id": "model-audit-facts-NVDA",
        "method": "tools/call",
        "params": {
            "name": "finance",
            "arguments": {
                "route": "sec",
                "operation": "financials",
                "ticker": "NVDA",
            },
        },
    }
    assert us_hdrs["authorization"] == "Bearer br-tok-test"
    assert us_hdrs["x-dalton-bridge-token"] == "br-tok-test"
    assert_valid_bridge_call(us_body["params"]["name"], us_body["params"]["arguments"])

    hk_url, hk_body, hk_hdrs = captured[1]
    assert hk_url == "http://127.0.0.1:8960/mcp"
    assert hk_body["jsonrpc"] == "2.0"
    assert hk_body["id"] == "model-audit-facts-0700.HK"
    assert hk_body["method"] == "tools/call"
    assert hk_body["params"]["name"] == "finance"
    hk_args = hk_body["params"]["arguments"]
    assert set(hk_args.keys()) == {"route", "operation", "ticker", "start", "end", "limit"}
    assert hk_args["route"] == "cn-hk"
    assert hk_args["operation"] == "filings"
    assert hk_args["ticker"] == "0700.HK"
    assert hk_args["limit"] == 10
    assert hk_hdrs["authorization"] == "Bearer br-tok-test"
    assert hk_hdrs["x-dalton-bridge-token"] == "br-tok-test"
    assert_valid_bridge_call(hk_body["params"]["name"], hk_args)
