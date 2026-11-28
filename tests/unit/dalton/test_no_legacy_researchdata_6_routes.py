"""Guard test: forbid legacy `researchdata` calls for the 6 Batch 3b migrated routes.

Zero whitelist. Scans all files under:
  - plugins/
  - workflows/
  - scripts/dalton/research_runtime/skills/
  - scripts/dalton/data_assets/

Migrated routes that MUST use their dedicated split connectors:
  guidepoint, company-wiki, sales-notes, tmtb, funda-ai, all

Unmigrated routes (alphaengine, transcript, tmeet, gcal, discord-history, sec,
estimates, cn-hk, fred, treasury, market-regime, xueqiu, employee, last30days,
x-timeline) are allowed to stay on `researchdata`.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]

MIGRATED_ROUTES: tuple[str, ...] = (
    "guidepoint",
    "company-wiki",
    "sales-notes",
    "tmtb",
    "funda-ai",
    "all",
)
_MIGRATED_ALT = "|".join(re.escape(r) for r in MIGRATED_ROUTES)

SCAN_ROOTS: tuple[Path, ...] = (
    REPO_ROOT / "plugins",
    REPO_ROOT / "workflows",
    REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "skills",
    REPO_ROOT / "scripts" / "dalton" / "data_assets",
)

SCAN_EXTENSIONS: frozenset[str] = frozenset(
    {".md", ".mdx", ".py", ".js", ".ts", ".yaml", ".yml", ".json", ".sh", ".txt"}
)

_SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {"__pycache__", "node_modules", ".venv", "venv", ".git", ".pytest_cache"}
)

# 1. Function-call forms: `researchdata.research(...route="guidepoint"...)` or `research(...route="guidepoint"...)`
_CALL_HEAD_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(?:(?:tools\.)?researchdata\.)?research\s*\("
)
_ROUTE_KW_RE = re.compile(
    rf"""\broute\s*=\s*(?:\\?['"])({_MIGRATED_ALT})(?:\\?['"])"""
)

# 2. Dict / JSON bridge request payloads containing BOTH `"route": "<migrated>"` and `"operation": ...`
_DICT_ROUTE_AND_OP_RE = re.compile(
    rf"""\{{[^{{}}]*['"]route['"]\s*:\s*['"]({_MIGRATED_ALT})['"][^{{}}]*['"]operation['"]\s*:"""
    rf"""|\{{[^{{}}]*['"]operation['"]\s*:[^{{}}]*['"]route['"]\s*:\s*['"]({_MIGRATED_ALT})['"]""",
    re.DOTALL,
)

# 3. Direct prose/JS directing model to query `researchdata` for any of the 6 migrated routes
_PROSE_RESEARCHDATA_ROUTE_RE = re.compile(
    rf"""researchdata\s*(?:的|上的|中的|\.)\s*[^。\n]{{0,40}}\b({_MIGRATED_ALT})\b"""
)


def _find_matching_paren(text: str, open_idx: int) -> int:
    depth = 0
    i = open_idx
    n = len(text)
    in_quote: str | None = None
    while i < n:
        ch = text[i]
        if in_quote is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def scan_text_for_legacy_6_route_calls(text: str, label: str = "<memory>") -> list[str]:
    """Return human-readable violation strings for any legacy 6-route `researchdata` call."""
    violations: list[str] = []

    for m in _CALL_HEAD_RE.finditer(text):
        open_idx = m.end() - 1
        close_idx = _find_matching_paren(text, open_idx)
        arg_slice = text[open_idx + 1 : close_idx] if close_idx > open_idx else text[open_idx + 1 : open_idx + 240]
        rm = _ROUTE_KW_RE.search(arg_slice)
        if rm:
            line_no = text.count("\n", 0, m.start()) + 1
            snippet = text[m.start() : min(len(text), m.start() + 120)].replace("\n", " ")
            violations.append(
                f"{label}:{line_no}: legacy researchdata call for migrated route {rm.group(1)!r}: {snippet}"
            )

    for m in _DICT_ROUTE_AND_OP_RE.finditer(text):
        route = m.group(1) or m.group(2)
        line_no = text.count("\n", 0, m.start()) + 1
        snippet = m.group(0)[:120].replace("\n", " ")
        violations.append(
            f"{label}:{line_no}: legacy bridge request dict for migrated route {route!r}: {snippet}"
        )

    for m in _PROSE_RESEARCHDATA_ROUTE_RE.finditer(text):
        line_no = text.count("\n", 0, m.start()) + 1
        snippet = m.group(0)[:120].replace("\n", " ")
        violations.append(
            f"{label}:{line_no}: prose directs legacy researchdata for migrated route {m.group(1)!r}: {snippet}"
        )

    return violations


def _iter_scanned_files() -> list[Path]:
    files: list[Path] = []
    for root in SCAN_ROOTS:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            if any(part in _SKIP_DIR_NAMES for part in path.parts):
                continue
            if path.suffix.lower() not in SCAN_EXTENSIONS:
                continue
            files.append(path)
    return files


def test_no_legacy_researchdata_calls_for_migrated_6_routes() -> None:
    """Zero-whitelist repository guard across plugins/, workflows/, runtime skills, and data_assets."""
    scanned = _iter_scanned_files()
    assert scanned, "Expected non-empty scan set across plugins/, workflows/, runtime skills, and data_assets"

    all_violations: list[str] = []
    for path in scanned:
        rel = path.relative_to(REPO_ROOT).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        all_violations.extend(scan_text_for_legacy_6_route_calls(text, label=rel))

    assert not all_violations, (
        "Found forbidden legacy `researchdata` calls for the 6 Batch 3b migrated routes "
        f"({', '.join(MIGRATED_ROUTES)}):\n" + "\n".join(all_violations)
    )


def test_guard_scanner_catches_all_six_routes_and_allows_unmigrated() -> None:
    """Self-test the scanner on positive and negative synthetic inputs."""
    for route in MIGRATED_ROUTES:
        assert scan_text_for_legacy_6_route_calls(
            f'researchdata.research(route="{route}", operation="search", query="NVDA")'
        )
        assert scan_text_for_legacy_6_route_calls(
            f'research(\n    route="{route}",\n    query="NVDA",\n)'
        )
        assert scan_text_for_legacy_6_route_calls(
            f'{{"route": "{route}", "operation": "search", "query": "NVDA"}}'
        )

    assert scan_text_for_legacy_6_route_calls(
        "检索 researchdata 的 sales-notes、tmtb、funda-ai、company-wiki（只读）"
    )

    # Unmigrated routes and packet metadata (without operation) must pass cleanly
    allowed_samples = [
        'researchdata.research(route="alphaengine", operation="search_library", query="NVDA")',
        'research(route="transcript", operation="search", query="NVDA")',
        'researchdata.research(route="tmeet", operation="list")',
        'researchdata.finance(route="sec", operation="list-filings", ticker="NVDA")',
        'researchdata.finance(route="cn-hk", operation="filings", ticker="00700")',
        'researchdata.finance(route="estimates", ticker="NVDA")',
        'researchdata.macro(route="fred", series="DGS10")',
        'researchdata.macro(route="market-regime", operation="snapshot")',
        'researchdata.community(route="xueqiu", operation="posts", ticker="00700")',
        'researchdata.community(route="x-timeline", operation="search", query="NVDA")',
        '{"route": "alphaengine", "operation": "search_library", "query": "NVDA"}',
        'entry = {"route": "guidepoint", "term": "AI", "title": "Call"}',
        'dalton_guidepoint.search_library(query="NVDA", start="2026-11-01", end="2026-11-28")',
        'dalton_company_wiki.search(query="NVDA")',
        'dalton_sales_notes.read(document="mail:123")',
        'dalton_tmtb.search(query="NVDA")',
        'dalton_funda_ai.search(query="NVDA")',
        'dalton_research_all.search(query="NVDA")',
    ]
    for sample in allowed_samples:
        assert scan_text_for_legacy_6_route_calls(sample) == [], f"False positive on: {sample}"


def test_connector_transport_guidepoint_preserves_real_schema_and_direct_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify connector_transport keeps Guidepoint top-level start/end/limit + nested params."""
    ct_path = (
        REPO_ROOT
        / "plugins"
        / "dalton"
        / "skills"
        / "dalton-conventions"
        / "scripts"
        / "connector_transport.py"
    )
    spec = importlib.util.spec_from_file_location("_ct_gp_schema_test", ct_path)
    assert spec is not None and spec.loader is not None
    ct_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ct_mod)

    cfg_file = tmp_path / "mcp_client_config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "servers": {
                    "dalton_guidepoint": {
                        "enabled": True,
                        "tools": [
                            {
                                "name": "search_library",
                                "inputSchema": {
                                    "properties": {
                                        "query": {},
                                        "ticker": {},
                                        "start": {},
                                        "end": {},
                                        "limit": {},
                                        "timeout": {},
                                        "params": {},
                                    }
                                },
                            }
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("DALTON_RESEARCHDATA_URL", raising=False)
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(cfg_file))

    recorded: list[tuple[str, str, dict[str, Any]]] = []

    def _fake_mcp(server: str, tool: str, args: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        recorded.append((server, tool, dict(args)))
        return (False, {"ok": True, "results": []})

    fake_mcp_mod = type(sys)("mcp_client")
    fake_mcp_mod.call_mcp_tool_with_error_flag = _fake_mcp  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mcp_client", fake_mcp_mod)

    args = {
        "query": "NVDA Blackwell",
        "start": "2026-11-01",
        "end": "2026-11-28",
        "limit": 20,
        "params": {"keywords": ["NVDA"], "recency_bias": 50},
    }
    res = ct_mod.call_dedicated_connector("dalton_guidepoint", "search_library", args)
    assert res["ok"] is True
    assert recorded[-1] == ("dalton_guidepoint", "search_library", args)

    res_via_route = ct_mod.call_research_route("guidepoint", "search_library", args)
    assert res_via_route["ok"] is True
    assert recorded[-1] == ("dalton_guidepoint", "search_library", args)
