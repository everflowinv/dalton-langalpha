"""Guard test: forbid legacy `researchdata` calls for the 6 Batch 3b migrated routes.

Scans caller directories across the repository (asserting every scan root exists):
  - plugins/
  - workflows/
  - scripts/dalton/research_runtime/skills/
  - scripts/dalton/research_runtime/scripts/
  - scripts/dalton/research_runtime/extra_plugins/
  - scripts/dalton/data_assets/
  - scripts/dalton/realrun/
  - scripts/dalton/monitor_feeds/
  - scripts/dalton/ai_finance/
  - scripts/dalton/ops/
  - src/dalton/data_jobs/
  - src/ptc_agent/agent/prompts/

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
    REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "scripts",
    REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "extra_plugins",
    REPO_ROOT / "scripts" / "dalton" / "data_assets",
    REPO_ROOT / "scripts" / "dalton" / "realrun",
    REPO_ROOT / "scripts" / "dalton" / "monitor_feeds",
    REPO_ROOT / "scripts" / "dalton" / "ai_finance",
    REPO_ROOT / "scripts" / "dalton" / "ops",
    REPO_ROOT / "src" / "dalton" / "data_jobs",
    REPO_ROOT / "src" / "ptc_agent" / "agent" / "prompts",
)

# Infrastructure files that implement the legacy bridge server itself or the
# migration script that rewrites legacy instructions (not callers).
_NON_CALLER_INFRA_FILES: frozenset[str] = frozenset(
    {
        "scripts/dalton/ops/prod/migrate_automation_research_calls.py",
        "scripts/dalton/research_runtime/scripts/researchdata_mcp.py",
        "scripts/dalton/research_runtime/scripts/data_gateway.py",
    }
)

SCAN_EXTENSIONS: frozenset[str] = frozenset(
    {".md", ".mdx", ".py", ".js", ".ts", ".yaml", ".yml", ".json", ".sh", ".txt", ".j2"}
)

_SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {"__pycache__", "node_modules", ".venv", "venv", ".git", ".pytest_cache"}
)

# 1. Function-call forms: `researchdata.research(...route="guidepoint"...)` or `research(...route="guidepoint"...)`
_CALL_HEAD_RE = re.compile(
    r"(?<![A-Za-z0-9_.])((?:tools\.)?researchdata\.)?research\s*\("
)
_ROUTE_KW_RE = re.compile(
    rf"""\broute\s*=\s*(?:\\?['"])({_MIGRATED_ALT})(?:\\?['"])"""
)
_ROUTE_VAR_KW_RE = re.compile(r"""\broute\s*=\s*([A-Za-z_][A-Za-z0-9_]*)\b""")

# 2. Dict / JSON bridge request payloads (supports nested `{...}` and omitted `operation`)
_DICT_ROUTE_VAL_RE = re.compile(rf"""['"]route['"]\s*:\s*['"]({_MIGRATED_ALT})['"]""")
_DICT_ROUTE_VAR_RE = re.compile(r"""['"]route['"]\s*:\s*([A-Za-z_][A-Za-z0-9_]*)\b""")
_DICT_OP_OR_ACTION_KEY_RE = re.compile(r"""['"](?:operation|action)['"]\s*:""")
_DICT_BRIDGE_REQUEST_KEY_RE = re.compile(
    r"""['"](?:query|document|doc_id|start|end|limit|params)['"]\s*:"""
)
_DICT_METADATA_KEY_RE = re.compile(
    r"""['"](?:title|snippet|matched_terms|term|from|qa|source_type|identity|publisher|provider|as_of|label|mode|channel)['"]\s*:"""
)
_DICT_JSONRPC_RESEARCH_RE = re.compile(r"""['"]name['"]\s*:\s*['"](?:research|researchdata\.research)['"]""")

# 3. Direct prose/JS directing model to query `researchdata` for any of the 6 migrated routes
_PROSE_RESEARCHDATA_ROUTE_RE = re.compile(
    rf"""researchdata\s*(?:的|上的|中的|\.)\s*[^。\n]{{0,40}}\b({_MIGRATED_ALT})\b"""
)


def _find_matching_delimiter(text: str, open_idx: int, open_ch: str, close_ch: str) -> int:
    """Delimiter matcher that properly skips single/double/triple-quoted strings."""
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
            if len(in_quote) == 3:
                if text[i : i + 3] == in_quote:
                    in_quote = None
                    i += 3
                    continue
            elif ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            if text[i : i + 3] in ("'''", '"""'):
                in_quote = text[i : i + 3]
                i += 3
                continue
            in_quote = ch
            i += 1
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _find_matching_paren(text: str, open_idx: int) -> int:
    return _find_matching_delimiter(text, open_idx, "(", ")")


def _find_matching_brace(text: str, open_idx: int) -> int:
    return _find_matching_delimiter(text, open_idx, "{", "}")


def _extract_top_level_dict_view(block: str) -> str:
    """Replace nested `{...}` / `[...]` bodies inside `block` with `{}` / `[]` so
    key regexes inspect only top-level keys of the dict."""
    if len(block) < 2 or block[0] != "{":
        return block
    out: list[str] = ["{"]
    i = 1
    n = len(block) - 1
    depth_brace = 0
    depth_bracket = 0
    in_quote: str | None = None
    while i < n:
        ch = block[i]
        if in_quote is not None:
            if depth_brace == 0 and depth_bracket == 0:
                out.append(ch)
            if ch == "\\" and i + 1 < n:
                if depth_brace == 0 and depth_bracket == 0:
                    out.append(block[i + 1])
                i += 2
                continue
            if len(in_quote) == 3:
                if block[i : i + 3] == in_quote:
                    if depth_brace == 0 and depth_bracket == 0:
                        out.append(block[i + 1 : i + 3])
                    in_quote = None
                    i += 3
                    continue
            elif ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            if block[i : i + 3] in ("'''", '"""'):
                in_quote = block[i : i + 3]
                if depth_brace == 0 and depth_bracket == 0:
                    out.append(in_quote)
                i += 3
                continue
            in_quote = ch
            if depth_brace == 0 and depth_bracket == 0:
                out.append(ch)
            i += 1
            continue
        if ch == "{":
            if depth_brace == 0 and depth_bracket == 0:
                out.append("{}")
            depth_brace += 1
        elif ch == "}":
            depth_brace = max(0, depth_brace - 1)
        elif ch == "[":
            if depth_brace == 0 and depth_bracket == 0:
                out.append("[]")
            depth_bracket += 1
        elif ch == "]":
            depth_bracket = max(0, depth_bracket - 1)
        elif depth_brace == 0 and depth_bracket == 0:
            out.append(ch)
        i += 1
    out.append("}")
    return "".join(out)


def _var_bound_to_migrated_routes(text: str, var_name: str, use_pos: int) -> list[str]:
    """Detect whether `var_name` is bound in a nearby loop/assignment to any migrated route."""
    window_start = max(0, use_pos - 1200)
    prefix = text[window_start:use_pos]
    for_re = re.compile(
        rf"""\bfor\s+{re.escape(var_name)}\s+in\s+([^\n:]+):""",
    )
    assign_re = re.compile(
        rf"""\b{re.escape(var_name)}\s*=\s*['"]({_MIGRATED_ALT})['"]""",
    )
    found: list[str] = []
    for fm in for_re.finditer(prefix):
        for rm in re.finditer(rf"""['"]({_MIGRATED_ALT})['"]""", fm.group(1)):
            if rm.group(1) not in found:
                found.append(rm.group(1))
    for am in assign_re.finditer(prefix):
        if am.group(1) not in found:
            found.append(am.group(1))
    return found


def scan_text_for_legacy_6_route_calls(text: str, label: str = "<memory>") -> list[str]:
    """Return human-readable violation strings for any legacy 6-route `researchdata` call."""
    violations: list[str] = []
    seen_keys: set[tuple[int, str]] = set()

    def _add(line_no: int, kind: str, msg: str) -> None:
        key = (line_no, kind)
        if key not in seen_keys:
            seen_keys.add(key)
            violations.append(msg)

    # 1. Function-call forms (literal route= and dynamic route=var bound to migrated routes)
    for m in _CALL_HEAD_RE.finditer(text):
        open_idx = m.end() - 1
        close_idx = _find_matching_paren(text, open_idx)
        arg_slice = (
            text[open_idx + 1 : close_idx]
            if close_idx > open_idx
            else text[open_idx + 1 : open_idx + 240]
        )
        rm = _ROUTE_KW_RE.search(arg_slice)
        if rm:
            line_no = text.count("\n", 0, m.start()) + 1
            snippet = text[m.start() : min(len(text), m.start() + 120)].replace("\n", " ")
            _add(
                line_no,
                f"call:{rm.group(1)}",
                f"{label}:{line_no}: legacy researchdata call for migrated route {rm.group(1)!r}: {snippet}",
            )
            continue
        vm = _ROUTE_VAR_KW_RE.search(arg_slice)
        if vm and (m.group(1) or "researchdata" in text[max(0, m.start() - 300) : m.start()]):
            bound = _var_bound_to_migrated_routes(text, vm.group(1), m.start())
            if bound:
                line_no = text.count("\n", 0, m.start()) + 1
                snippet = text[m.start() : min(len(text), m.start() + 120)].replace("\n", " ")
                _add(
                    line_no,
                    f"dyn_call:{','.join(bound)}",
                    f"{label}:{line_no}: dynamic legacy researchdata call bound to migrated routes {bound}: {snippet}",
                )

    # 2. Dict / JSON bridge request payloads (balanced brace scan supporting nested params)
    pos = 0
    n = len(text)
    while pos < n:
        open_idx = text.find("{", pos)
        if open_idx < 0:
            break
        close_idx = _find_matching_brace(text, open_idx)
        if close_idx < 0:
            pos = open_idx + 1
            continue
        block = text[open_idx : close_idx + 1]
        top_view = _extract_top_level_dict_view(block)
        route_m = _DICT_ROUTE_VAL_RE.search(top_view)
        if route_m:
            route = route_m.group(1)
            has_op = bool(_DICT_OP_OR_ACTION_KEY_RE.search(top_view))
            has_req_keys = bool(_DICT_BRIDGE_REQUEST_KEY_RE.search(top_view))
            has_meta_keys = bool(_DICT_METADATA_KEY_RE.search(top_view))
            nearby_before = text[max(0, open_idx - 220) : open_idx]
            in_jsonrpc_research = bool(_DICT_JSONRPC_RESEARCH_RE.search(nearby_before))
            if has_op or in_jsonrpc_research or (has_req_keys and not has_meta_keys):
                line_no = text.count("\n", 0, open_idx) + 1
                snippet = block[:120].replace("\n", " ")
                _add(
                    line_no,
                    f"dict:{route}",
                    f"{label}:{line_no}: legacy bridge request dict for migrated route {route!r}: {snippet}",
                )
        else:
            var_m = _DICT_ROUTE_VAR_RE.search(top_view)
            if var_m:
                nearby_before = text[max(0, open_idx - 220) : open_idx]
                if _DICT_JSONRPC_RESEARCH_RE.search(nearby_before):
                    bound = _var_bound_to_migrated_routes(text, var_m.group(1), open_idx)
                    if bound:
                        line_no = text.count("\n", 0, open_idx) + 1
                        snippet = block[:120].replace("\n", " ")
                        _add(
                            line_no,
                            f"dyn_dict:{','.join(bound)}",
                            f"{label}:{line_no}: dynamic legacy bridge JSON-RPC request bound to migrated routes {bound}: {snippet}",
                        )
        pos = open_idx + 1

    # 3. Direct prose/JS directing model to query `researchdata` for any of the 6 migrated routes
    for m in _PROSE_RESEARCHDATA_ROUTE_RE.finditer(text):
        line_no = text.count("\n", 0, m.start()) + 1
        snippet = m.group(0)[:120].replace("\n", " ")
        _add(
            line_no,
            f"prose:{m.group(1)}",
            f"{label}:{line_no}: prose directs legacy researchdata for migrated route {m.group(1)!r}: {snippet}",
        )

    return violations


def _iter_scanned_files() -> list[Path]:
    files: list[Path] = []
    for root in SCAN_ROOTS:
        assert root.exists(), f"Expected guard scan root to exist: {root}"
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            if any(part in _SKIP_DIR_NAMES for part in path.parts):
                continue
            if path.suffix.lower() not in SCAN_EXTENSIONS:
                continue
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel in _NON_CALLER_INFRA_FILES:
                continue
            files.append(path)
    return files


def test_no_legacy_researchdata_calls_for_migrated_6_routes() -> None:
    """Repository guard across all caller roots (plugins, workflows, runtime skills/scripts,
    extra_plugins, data_assets, realrun, monitor_feeds, ai_finance, ops, data_jobs, prompts)."""
    scanned = _iter_scanned_files()
    assert scanned, "Expected non-empty scan set across configured guard roots"

    all_violations: list[str] = []
    for path in scanned:
        rel = path.relative_to(REPO_ROOT).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        all_violations.extend(scan_text_for_legacy_6_route_calls(text, label=rel))

    assert not all_violations, (
        "Found forbidden legacy `researchdata` calls for the 6 Batch 3b migrated routes "
        f"({', '.join(MIGRATED_ROUTES)}):\n" + "\n".join(all_violations)
    )


def test_dalton_data_plugin_json_excludes_migrated_6_routes() -> None:
    """`plugins/dalton_data/plugin.json` must not advertise the 6 migrated routes under `researchdata`."""
    plugin_path = REPO_ROOT / "plugins" / "dalton_data" / "plugin.json"
    data = json.loads(plugin_path.read_text(encoding="utf-8"))
    rd = data["extensions"]["ai.langalpha"]["servers"]["researchdata"]
    instruction = str(rd.get("instruction") or "")
    description = str(rd.get("description") or "")

    # Must keep unmigrated routes
    assert "alphaengine" in instruction
    assert "transcript" in instruction
    assert "cn-hk" in instruction

    # Must NOT direct the model to call any of the 6 migrated routes via researchdata
    forbidden_patterns = (
        r"→\s*guidepoint",
        r"→\s*company-wiki",
        r"→\s*sales-notes",
        r"→\s*tmtb",
        r"→\s*funda-ai",
        r"→\s*all\b",
        r"Guidepoint\s+expert\s+calls",
        r"sales\s+notes",
    )
    combined = f"{description}\n{instruction}"
    for pat in forbidden_patterns:
        assert not re.search(pat, combined, re.IGNORECASE), (
            f"plugins/dalton_data/plugin.json still advertises migrated route pattern {pat!r}"
        )


def test_guard_scanner_catches_all_six_routes_nested_omitted_op_and_dynamic_vars() -> None:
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
        # Nested params dict
        assert scan_text_for_legacy_6_route_calls(
            f'{{"route": "{route}", "operation": "search", "params": {{"keywords": ["NVDA"]}}}}'
        )
        # Omitted operation default-search bridge dict
        assert scan_text_for_legacy_6_route_calls(
            f'{{"route": "{route}", "query": "NVDA", "limit": 10}}'
        )

    # Triple-quoted string containing parentheses inside research(...) call
    assert scan_text_for_legacy_6_route_calls(
        'researchdata.research(query="""foo ) bar""", route="sales-notes")'
    )

    # Dynamic route variable loop feeding JSON-RPC research call
    dyn_sample = (
        'for route in ("sales-notes", "alphaengine", "guidepoint"):\n'
        '    payload = {"method": "tools/call", "params": {"name": "research", '
        '"arguments": {"route": route, "query": "META"}}}\n'
    )
    assert scan_text_for_legacy_6_route_calls(dyn_sample)

    assert scan_text_for_legacy_6_route_calls(
        "检索 researchdata 的 sales-notes、tmtb、funda-ai、company-wiki（只读）"
    )

    # Unmigrated routes, plain config JSON, and packet metadata must pass cleanly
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
        '{"route": "all", "label": "general notices"}',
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


def test_core_wiki_only_skills_do_not_expose_undiscovered_dalton_research_all() -> None:
    """When Core discovers only `dalton_company_wiki` (no `dalton_research_all`),
    assembled skills must not advertise `dalton_research_all` or disabled commercial connectors."""
    from src.dalton.capabilities import CapabilityId
    from src.dalton.content_assembly import assemble_text

    wiki_only_caps = frozenset({CapabilityId.COMPANY_WIKI})
    discovered_wiki_only = {
        "dalton_company_wiki": {"enabled": True, "tools": ["search", "read", "list", "topic"]},
    }
    skill_paths = (
        "plugins/dalton/skills/dalton-bullbear/SKILL.md",
        "plugins/dalton/skills/dalton-bullbear/references/v42-structure.md",
        "plugins/dalton/skills/dalton-conventions/SKILL.md",
        "plugins/dalton/skills/dalton-conventions/references/evidence-and-sources.md",
        "plugins/dalton/skills/dalton-full-coverage/references/branch-b-sellside-expert.md",
        "plugins/dalton/skills/dalton-pm-qa/SKILL.md",
        "plugins/dalton/skills/dalton-topic-research/SKILL.md",
        "plugins/dalton/skills/dalton-weekly-review/references/core-five-sources.md",
        "plugins/dalton/skills/dalton-weekly-review/references/watch-rules.md",
    )
    for rel in skill_paths:
        p = REPO_ROOT / rel
        assembled = assemble_text(
            p.read_text(encoding="utf-8"),
            path=p,
            capabilities=wiki_only_caps,
            discovered_servers=discovered_wiki_only,
        )
        assert "dalton_research_all" not in assembled, f"{rel} leaked dalton_research_all in wiki-only Core"
        for commercial in ("dalton_sales_notes", "dalton_tmtb", "dalton_funda_ai", "dalton_guidepoint"):
            assert commercial not in assembled, f"{rel} leaked {commercial} in wiki-only Core"

    # Partial commercial enablement in earnings-preview must only show enabled source examples
    retrieval_path = REPO_ROOT / "plugins/dalton/skills/dalton-earnings-preview/references/retrieval.md"
    sales_only = assemble_text(
        retrieval_path.read_text(encoding="utf-8"),
        path=retrieval_path,
        capabilities=frozenset({CapabilityId.SALES_NOTES}),
    )
    assert "dalton_sales_notes.search" in sales_only
    assert "dalton_tmtb.search" not in sales_only
    assert "dalton_funda_ai.search" not in sales_only
    assert 'route="alphaengine"' not in sales_only
    assert 'media": "images"' not in sales_only
    assert "image:<id>" not in sales_only


def test_sector_delta_and_thesis_delta_capability_gating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify sector-delta works without `researchdata_bridge` and thesis-delta/bullbear honor per-route caps."""
    from src.dalton.capabilities import CapabilityId
    from src.dalton.content_assembly import assemble_text

    # 1. collect_sector.resolve_enabled_sector_routes works when only split connectors are mounted (no researchdata)
    sector_script = (
        REPO_ROOT
        / "plugins"
        / "dalton"
        / "skills"
        / "dalton-sector-delta"
        / "scripts"
        / "collect_sector.py"
    )
    spec = importlib.util.spec_from_file_location("_sector_cap_test", sector_script)
    assert spec is not None and spec.loader is not None
    sec_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sec_mod)

    cfg_file = tmp_path / "mcp_client_config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "servers": {
                    "dalton_sales_notes": {"enabled": True, "tools": ["search", "read", "list"]},
                    "dalton_tmtb": {"enabled": True, "tools": ["search", "read", "list"]},
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(cfg_file))
    enabled_routes, disabled_entries, err = sec_mod.resolve_enabled_sector_routes()
    assert err == ""
    assert enabled_routes == ["sales-notes", "tmtb"]
    assert {d["source"] for d in disabled_entries} == {"funda-ai", "guidepoint"}

    # 2. thesis-delta default-thresholds.json emits neutral allowlist in Core (zero proprietary names)
    thr_path = (
        REPO_ROOT
        / "plugins"
        / "dalton"
        / "skills"
        / "dalton-thesis-delta"
        / "config"
        / "default-thresholds.json"
    )
    core_thr_txt = assemble_text(
        thr_path.read_text(encoding="utf-8"),
        path=thr_path,
        capabilities=frozenset({CapabilityId.COMPANY_WIKI}),
    )
    core_thr = json.loads(core_thr_txt)
    assert core_thr["_enabled_internal_routes"] == ["company-wiki"]
    assert core_thr["_skip_sellside_library"] is True
    for forbidden in ("guidepoint", "sales-notes", "tmtb", "funda-ai", "alphaengine"):
        assert forbidden not in core_thr_txt

    # 3. bullbear-tracker keeps internal=True when researchdata_bridge=False and company_wiki=True
    bb_cfg = json.dumps(
        {
            "sources": {
                "internal": True,
                "internal_routes": ["company-wiki", "sales-notes", "tmtb", "funda-ai"],
                "alphaengine": True,
                "sec": True,
                "x": True,
            }
        }
    )
    bb_assembled = json.loads(
        assemble_text(
            bb_cfg,
            path=REPO_ROOT / "plugins/dalton/skills/dalton-bullbear-tracker/config/meta.json",
            capabilities=frozenset({CapabilityId.COMPANY_WIKI}),
        )
    )
    assert bb_assembled["sources"]["internal"] is True
    assert bb_assembled["sources"]["internal_routes"] == ["company-wiki"]
    assert bb_assembled["sources"]["alphaengine"] is False
