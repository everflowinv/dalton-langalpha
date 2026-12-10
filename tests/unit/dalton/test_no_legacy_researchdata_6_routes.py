"""Guard test: forbid legacy `researchdata` calls for the 6 Batch 3b migrated routes.

Scans caller directories across the repository (asserting every scan root exists):
  - plugins/
  - workflows/
  - scripts/dalton/research_runtime/skills/
  - scripts/dalton/research_runtime/scripts/
  - scripts/dalton/research_runtime/extra_plugins/
  - scripts/dalton/research_runtime/host_connectors/
  - scripts/dalton/data_assets/
  - scripts/dalton/realrun/
  - scripts/dalton/monitor_feeds/
  - scripts/dalton/ai_finance/
  - scripts/dalton/ops/
  - src/dalton/data_jobs/
  - src/dalton/data_map/
  - src/harness/agent/prompts/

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

# Fake `launchctl`: only the legacy researchdata-bridge is loaded (check_bridge.sh runs its :8960 checks).
_FAKE_LAUNCHCTL_BRIDGE_LOADED = "#!/bin/sh\ncase \"$*\" in *com.dalton.researchdata-bridge*) exit 0;; esac\nexit 113\n"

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
    REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "host_connectors",
    REPO_ROOT / "scripts" / "dalton" / "data_assets",
    REPO_ROOT / "scripts" / "dalton" / "realrun",
    REPO_ROOT / "scripts" / "dalton" / "monitor_feeds",
    REPO_ROOT / "scripts" / "dalton" / "ai_finance",
    REPO_ROOT / "scripts" / "dalton" / "ops",
    REPO_ROOT / "src" / "dalton" / "data_jobs",
    REPO_ROOT / "src" / "dalton" / "data_map",
    REPO_ROOT / "src" / "harness" / "agent" / "prompts",
)

# Top-level directories whose direct child files (non-recursive) are also scanned.
TOP_LEVEL_SCAN_DIRS: tuple[Path, ...] = (
    REPO_ROOT / "scripts" / "dalton",
)

# Infrastructure files that implement the legacy bridge server itself or the
# migration script that rewrites legacy instructions (not callers).
_NON_CALLER_INFRA_FILES: frozenset[str] = frozenset(
    {
        "scripts/dalton/researchdata_bridge.py",
        "scripts/dalton/ops/prod/migrate_automation_research_calls.py",
        "scripts/dalton/research_runtime/scripts/researchdata_mcp.py",
        "scripts/dalton/research_runtime/scripts/data_gateway.py",
    }
)

# Tightly scoped allowlist for pre-cutover compatibility probe specs whose runtime
# dispatch after cutover is verified by dedicated dispatch tests below.
# Entry format: (repo_relative_posix_path, violation_kind_prefix)
_PRE_CUTOVER_COMPAT_ALLOWLIST: dict[tuple[str, str], str] = {
    (
        "src/dalton/data_map/health.py",
        "dict:guidepoint",
    ): (
        "build_route_probe_spec('guidepoint', ...) holds the shared probe spec used as "
        "pre-cutover bridge fallback when DALTON_RESEARCH_HOST_URL is unset; post-cutover "
        "resolve_route_probe_target('guidepoint') dispatches directly to dalton-research-host "
        "(/mcp/guidepoint), verified by test_data_map_health_probe_dispatches_to_research_host_after_cutover."
    ),
}

SCAN_EXTENSIONS: frozenset[str] = frozenset(
    {".md", ".mdx", ".py", ".js", ".mjs", ".ts", ".yaml", ".yml", ".json", ".sh", ".txt", ".j2"}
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


def scan_text_for_legacy_6_route_calls(
    text: str,
    label: str = "<memory>",
    *,
    allowlist: dict[tuple[str, str], str] | None = None,
) -> list[str]:
    """Return human-readable violation strings for any legacy 6-route `researchdata` call."""
    violations: list[str] = []
    seen_keys: set[tuple[int, str]] = set()

    def _add(line_no: int, kind: str, msg: str) -> None:
        if allowlist and (label, kind) in allowlist:
            return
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
    seen: set[Path] = set()

    def _maybe_add(path: Path) -> None:
        if not path.is_file():
            return
        if any(part in _SKIP_DIR_NAMES for part in path.parts):
            return
        if path.suffix.lower() not in SCAN_EXTENSIONS:
            return
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel in _NON_CALLER_INFRA_FILES:
            return
        if path not in seen:
            seen.add(path)
            files.append(path)

    for root in SCAN_ROOTS:
        assert root.exists(), f"Expected guard scan root to exist: {root}"
        for path in sorted(root.rglob("*")):
            _maybe_add(path)

    for top_dir in TOP_LEVEL_SCAN_DIRS:
        assert top_dir.exists(), f"Expected top-level guard scan dir to exist: {top_dir}"
        for path in sorted(top_dir.iterdir()):
            _maybe_add(path)

    return files


def test_no_legacy_researchdata_calls_for_migrated_6_routes() -> None:
    """Repository guard across all caller roots (plugins, workflows, runtime skills/scripts,
    extra_plugins, host_connectors, data_assets, realrun, monitor_feeds, ai_finance, ops,
    data_jobs, data_map, prompts) including `.mjs` scripts."""
    scanned = _iter_scanned_files()
    assert scanned, "Expected non-empty scan set across configured guard roots"

    all_violations: list[str] = []
    for path in scanned:
        rel = path.relative_to(REPO_ROOT).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        all_violations.extend(
            scan_text_for_legacy_6_route_calls(
                text, label=rel, allowlist=_PRE_CUTOVER_COMPAT_ALLOWLIST
            )
        )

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

    # Directs callers to dedicated `dalton_*` connectors when mounted and defers
    # route lists to `catalog()` rather than hardcoding routes already split in Batch 4.
    assert "dalton_*" in instruction
    assert "catalog()" in instruction
    assert "transcript" in instruction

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


@pytest.mark.asyncio
async def test_skill_assembly_distinguishes_specific_and_cross_library_connectors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify:
    1. Discovering ONLY `dalton_research_all` does not leak individual connector calls
       (`dalton_sales_notes`, `dalton_tmtb`, `dalton_funda_ai`, `dalton_company_wiki`).
    2. Enabling ONLY `tmtb` keeps `dalton_tmtb` examples and omits `dalton_sales_notes`.
    3. Sandbox skill manifest hashing & upload (`assets._compute_skills_module` / `_upload_skills`)
       pass discovered MCP servers from `sync_registry(sandbox)` into the actual read path.
    """
    import hashlib
    from unittest.mock import create_autospec

    from harness.core.mcp_registry import MCPRegistry
    from harness.core.sandbox import assets as assets_mod
    from harness.core.sandbox import skill_sync as skill_sync_mod
    from harness.core.sandbox.sandbox import Sandbox
    from src.dalton.capabilities import CapabilityId, effective_capabilities
    from src.dalton.content_assembly import assemble_text

    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.delenv("DALTON_CAPABILITIES", raising=False)
    monkeypatch.delenv("DALTON_CAPABILITIES_DISABLE", raising=False)

    everflow_caps = effective_capabilities()
    retrieval_path = REPO_ROOT / "plugins/dalton/skills/dalton-earnings-preview/references/retrieval.md"
    stock_move_path = REPO_ROOT / "plugins/dalton/skills/dalton-stock-move/SKILL.md"
    weekly_core_path = REPO_ROOT / "plugins/dalton/skills/dalton-weekly-review/references/core-five-sources.md"
    weekly_watch_path = REPO_ROOT / "plugins/dalton/skills/dalton-weekly-review/references/watch-rules.md"

    # Case 1: ONLY cross-library service `dalton_research_all` discovered
    only_all_discovered = {
        "dalton_research_all": {"enabled": True, "tools": ["search", "read", "list"]},
    }
    ep_only_all = assemble_text(
        retrieval_path.read_text(encoding="utf-8"),
        path=retrieval_path,
        capabilities=everflow_caps,
        discovered_servers=only_all_discovered,
    )
    assert "dalton_research_all.search" in ep_only_all
    assert "dalton_research_all.read" in ep_only_all
    assert "dalton_sales_notes" not in ep_only_all
    assert "dalton_tmtb" not in ep_only_all
    assert "dalton_funda_ai" not in ep_only_all

    sm_only_all = assemble_text(
        stock_move_path.read_text(encoding="utf-8"),
        path=stock_move_path,
        capabilities=everflow_caps,
        discovered_servers=only_all_discovered,
    )
    assert "dalton_research_all.search" in sm_only_all
    assert "dalton_research_all.read" in sm_only_all
    assert "dalton_sales_notes" not in sm_only_all
    assert "dalton_tmtb" not in sm_only_all
    assert "dalton_guidepoint" not in sm_only_all

    wk_only_all = assemble_text(
        weekly_core_path.read_text(encoding="utf-8"),
        path=weekly_core_path,
        capabilities=everflow_caps,
        discovered_servers=only_all_discovered,
    )
    assert "dalton_research_all.search" in wk_only_all
    assert "dalton_sales_notes" not in wk_only_all
    assert "dalton_tmtb" not in wk_only_all
    assert "dalton_funda_ai" not in wk_only_all
    assert "dalton_company_wiki" not in wk_only_all

    # Case 2: ONLY TMTB enabled (both static capability and discovered_servers)
    tmtb_only_caps = frozenset({CapabilityId.TMTB})
    tmtb_only_discovered = {
        "dalton_tmtb": {"enabled": True, "tools": ["search", "read", "list"]},
    }
    for disc in (None, tmtb_only_discovered):
        sm_tmtb = assemble_text(
            stock_move_path.read_text(encoding="utf-8"),
            path=stock_move_path,
            capabilities=tmtb_only_caps,
            discovered_servers=disc,
        )
        assert "dalton_tmtb.search" in sm_tmtb
        assert "dalton_tmtb.read" in sm_tmtb
        assert "dalton_sales_notes" not in sm_tmtb
        assert "Sales Notes" not in sm_tmtb

        wk_tmtb = assemble_text(
            weekly_core_path.read_text(encoding="utf-8"),
            path=weekly_core_path,
            capabilities=tmtb_only_caps,
            discovered_servers=disc,
        )
        assert "dalton_tmtb.search" in wk_tmtb
        assert "dalton_sales_notes" not in wk_tmtb

        watch_tmtb = assemble_text(
            weekly_watch_path.read_text(encoding="utf-8"),
            path=weekly_watch_path,
            capabilities=tmtb_only_caps,
            discovered_servers=disc,
        )
        assert "dalton_tmtb" in watch_tmtb
        assert "dalton_sales_notes" not in watch_tmtb
        assert "卖方 sales desk 日报" not in watch_tmtb
        if disc is not None:
            assert "dalton_research_all" not in wk_tmtb
            assert "dalton_research_all" not in watch_tmtb

    # Case 3: Sandbox skill manifest + upload forwards `sync_registry(sandbox)` discovery
    skill_root = tmp_path / "skills_root"
    sm_dir = skill_root / "dalton-stock-move"
    ep_dir = skill_root / "dalton-earnings-preview" / "references"
    sm_dir.mkdir(parents=True)
    ep_dir.mkdir(parents=True)
    (sm_dir / "SKILL.md").write_text(stock_move_path.read_text(encoding="utf-8"), encoding="utf-8")
    (skill_root / "dalton-earnings-preview" / "SKILL.md").write_text(
        (REPO_ROOT / "plugins/dalton/skills/dalton-earnings-preview/SKILL.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (ep_dir / "retrieval.md").write_text(retrieval_path.read_text(encoding="utf-8"), encoding="utf-8")

    reg = create_autospec(MCPRegistry, instance=True)
    reg.config = None
    reg.get_all_tools.return_value = {
        "dalton_research_all": ["search", "read", "list"],
    }

    sb = create_autospec(Sandbox, instance=True)
    sb._work_dir = "/workspace"
    sb.mcp_registry = reg
    sb.runtime = object()

    manifest = await assets_mod._compute_skills_module(sb, [str(skill_root)])

    uploaded_blobs: dict[str, bytes] = {}

    async def _fake_upload_tree(_sb: Any, entries: list[tuple[bytes, str]], *, dirs: list[str] | None = None) -> None:
        del _sb, dirs
        for data, remote_path in entries:
            uploaded_blobs[remote_path] = data

    async def _fake_install_staged(
        _sb: Any,
        _staging: str,
        _final_skills: Any,
        platform_entries: dict[str, Any],
        *,
        base: str,
    ) -> tuple[dict[str, Any], set[str]]:
        del _sb, _staging, _final_skills, base
        return {"skills": dict(platform_entries)}, set()

    monkeypatch.setattr(
        assets_mod,
        "upload_tree",
        create_autospec(assets_mod.upload_tree, side_effect=_fake_upload_tree),
    )
    monkeypatch.setattr(
        skill_sync_mod,
        "install_staged_skills",
        create_autospec(skill_sync_mod.install_staged_skills, side_effect=_fake_install_staged),
    )

    await assets_mod._upload_skills(sb, [str(skill_root)], manifest=manifest)

    retrieval_uploaded = next(
        v for k, v in uploaded_blobs.items() if k.endswith("/dalton-earnings-preview/references/retrieval.md")
    )
    stock_move_uploaded = next(
        v for k, v in uploaded_blobs.items() if k.endswith("/dalton-stock-move/SKILL.md")
    )
    assert "dalton_research_all.search" in retrieval_uploaded.decode("utf-8")
    assert "dalton_sales_notes" not in retrieval_uploaded.decode("utf-8")
    assert "dalton_tmtb" not in retrieval_uploaded.decode("utf-8")
    assert "dalton_sales_notes" not in stock_move_uploaded.decode("utf-8")
    assert "dalton_tmtb" not in stock_move_uploaded.decode("utf-8")
    # Manifest hashes match the exact discovery-assembled bytes uploaded
    assert manifest["files"]["dalton-earnings-preview/references/retrieval.md"] == hashlib.sha256(
        retrieval_uploaded
    ).hexdigest()
    assert manifest["files"]["dalton-stock-move/SKILL.md"] == hashlib.sha256(
        stock_move_uploaded
    ).hexdigest()


@pytest.mark.asyncio
async def test_topic_research_guidepoint_gating_by_server_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Guidepoint capability is enabled at deployment level but the workspace does NOT
    discover `dalton_guidepoint.search_library`, `topic-research` must skip the expert branch,
    omit `guidepoint.md` from deliverables, and prune `guidepoint.md` from the verified contract."""
    import subprocess
    from unittest.mock import create_autospec

    from harness.agent.backends.sandbox import SandboxBackend
    from harness.core.mcp_registry import MCPRegistry
    from src.dalton.content_assembly import (
        assemble_js_text,
        resolve_launch_discovered_mcp_servers,
        sign_topic_research_internal_memory_decision,
        verify_topic_research_guidepoint_decision,
    )
    from src.dalton.tools.check_done_tools import run_check_done

    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.delenv("DALTON_CAPABILITIES", raising=False)
    monkeypatch.delenv("DALTON_CAPABILITIES_DISABLE", raising=False)

    # 1. Server-side discovery with ONLY wiki (no dalton_guidepoint.search_library)
    reg_wiki_only = create_autospec(MCPRegistry, instance=True)
    reg_wiki_only.config = None
    reg_wiki_only.get_all_tools.return_value = {
        "dalton_company_wiki": ["search", "read", "list", "topic"],
        "dalton_guidepoint": ["list_events"],  # search_library missing!
    }
    resolved_no_gp = await resolve_launch_discovered_mcp_servers(
        None,
        "topic-research",
        {
            "topic": "AI Infra",
            "slug": "ai-infra",
            "workspace_dir": ".",
            "as_of": "2026-11-28",
            "guidepoint_decision": {"run": True},  # caller spoof must be stripped
        },
        mcp_registry=reg_wiki_only,
    )
    assert resolved_no_gp["internal_memory_decision"]["run"] is True
    assert resolved_no_gp["guidepoint_decision"]["run"] is False

    signed_no_gp = sign_topic_research_internal_memory_decision(
        resolved_no_gp,
        short_thread_id="gp123456",
        run_id="wf-nogp-1",
    )
    assert verify_topic_research_guidepoint_decision(
        signed_no_gp["guidepoint_decision"],
        short_thread_id="gp123456",
        run_id="wf-nogp-1",
    ) is not None
    # Forged / cross-run replay must fail verification
    assert verify_topic_research_guidepoint_decision(
        signed_no_gp["guidepoint_decision"],
        short_thread_id="gp123456",
        run_id="wf-other",
    ) is None

    # 2. Completion contract honors verified `guidepoint_decision: {run: false}` and does not require guidepoint.md
    base_files: dict[str, str] = {
        "research/2026-11-28-topic-ai-infra/plan.md": "p" * 120,
        "research/2026-11-28-topic-ai-infra/primary.md": "p" * 120,
        "research/2026-11-28-topic-ai-infra/cluster-a.md": "c" * 120,
        "research/2026-11-28-topic-ai-infra/cluster-b.md": "c" * 120,
        "research/2026-11-28-topic-ai-infra/cluster-c.md": "c" * 120,
        "research/2026-11-28-topic-ai-infra/internal-memory.md": "m" * 120,
        "research/2026-11-28-topic-ai-infra/cross-check.md": ("x" * 120) + "\n盲区检查完成\n",
        "research/2026-11-28-topic-ai-infra/number-audit.md": "n" * 80,
        "research/2026-11-28-topic-ai-infra/knowledge-revision.json": json.dumps({"ok": True, "pad": "x" * 50}),
        "drafts/2026-11-28-topic-ai-infra.md": "d" * 600,
        ".agents/threads/gp123456/workflows/wf-nogp-1/args.json": json.dumps(signed_no_gp),
        ".agents/threads/gp123456/workflows/wf-nogp-1/status.json": json.dumps(
            {"run_id": "wf-nogp-1", "name": "topic-research", "status": "completed", "updated_at": 1.0}
        ),
    }

    be = create_autospec(SandboxBackend, instance=True)
    be.workspace_dir = None

    async def _aread(path: str) -> str | None:
        norm = path[2:] if path.startswith("./") else path.lstrip("/")
        return base_files.get(norm)

    async def _aglob(pattern: str, _root: str = ".") -> list[str]:
        import fnmatch

        return sorted(k for k in base_files if fnmatch.fnmatch(k, pattern))

    be.aread_text.side_effect = _aread
    be.aglob_paths.side_effect = _aglob
    be.aexecute = None

    done_res = await run_check_done(
        workflow="topic-research",
        params={"topic": "AI Infra", "slug": "ai-infra", "workspace_dir": ".", "as_of": "2026-11-28"},
        backend=be,
        workspace_id=None,
        run_id="wf-nogp-1",
        thread_id="gp123456-full",
    )
    assert not any("guidepoint.md" in m for m in done_res["missing"]), done_res["missing"]

    # 3. Positive control: when `search_library` IS discovered, `guidepoint_decision["run"]` is True
    reg_with_gp = create_autospec(MCPRegistry, instance=True)
    reg_with_gp.config = None
    reg_with_gp.get_all_tools.return_value = {
        "dalton_company_wiki": ["search", "read", "list", "topic"],
        "dalton_guidepoint": ["search_library"],
    }
    resolved_with_gp = await resolve_launch_discovered_mcp_servers(
        None,
        "topic-research",
        {"topic": "AI Infra", "slug": "ai-infra", "workspace_dir": ".", "as_of": "2026-11-28"},
        mcp_registry=reg_with_gp,
    )
    assert resolved_with_gp["guidepoint_decision"]["run"] is True

    # 4. Execute assembled `workflows/topic-research/workflow.js` in Node to verify runtime dispatch & deliverables
    wf_path = REPO_ROOT / "workflows" / "topic-research" / "workflow.js"
    assembled_js = assemble_js_text(wf_path.read_text(encoding="utf-8"), path=wf_path)
    body_js = re.sub(r"^export\s+const\s+meta\s*=", "const meta =", assembled_js, flags=re.M)
    runner_js = """
const wfFn = async (args, agent, parallel, phase) => {
""" + body_js + """
};
async function runCase(label, args) {
  const dispatched = [];
  let deliverablesPrompt = '';
  const sha = 'a'.repeat(64);
  const agent = async (prompt, opts) => {
    dispatched.push({ label: opts && opts.label, prompt });
    if (opts && opts.label === '规划') {
      return {
        file: './research/2026-11-28-topic-ai/plan.md',
        clusters: [
          { id: 'c1', name: 'C1', queries: ['q1'] },
          { id: 'c2', name: 'C2', queries: ['q2'] },
          { id: 'c3', name: 'C3', queries: ['q3'] },
        ],
        questions: ['Q1'],
        summary: 'ok',
      };
    }
    if (opts && opts.label === '支线核验') {
      const files = [...prompt.matchAll(/^- ([^（\\n]+)/gm)].map((m) => m[1].trim() + '|ok');
      return { files };
    }
    if (opts && opts.label === '产物核验') {
      deliverablesPrompt = prompt;
      const files = [...prompt.matchAll(/^- (.+)$/gm)].map((m) => m[1].trim() + '|' + sha);
      return { files };
    }
    if (opts && (opts.label === '独立审稿' || opts.label === '终稿审稿')) {
      const mFiles = prompt.match(/必须声明实际检查的全部文件\\s*`(\\[[^\\]]*\\])`/);
      const files = mFiles ? JSON.parse(mFiles[1]) : [];
      return { files, verdict: 'pass', summary: 'ok', items: [1,2,3,4,5,6,7,8,9].map((c) => ({ check: c, result: 'pass' })) };
    }
    return { files: ['ok.md'], summary: 'ok', sha256: sha };
  };
  const parallel = async (tasks) => Promise.all(tasks.map((t) => t()));
  const phase = () => {};
  const result = await wfFn(args, agent, parallel, phase);
  return {
    label,
    ok: result.ok,
    labels: dispatched.map((d) => d.label),
    hasGuidepointDeliverable: deliverablesPrompt.includes('guidepoint.md'),
  };
}
(async () => {
  const noGp = await runCase('no_gp', {
    topic: 'AI',
    slug: 'ai',
    workspace_dir: '.',
    as_of: '2026-11-28',
    discovered_mcp_servers: { dalton_company_wiki: { enabled: true, tools: ['search', 'read', 'list'] } },
    internal_memory_decision: { run: true, mode: 'direct', discovery_status: 'ok' },
    guidepoint_decision: { run: false, discovery_status: 'ok' },
  });
  const withGp = await runCase('with_gp', {
    topic: 'AI',
    slug: 'ai',
    workspace_dir: '.',
    as_of: '2026-11-28',
    discovered_mcp_servers: {
      dalton_company_wiki: { enabled: true, tools: ['search', 'read', 'list'] },
      dalton_guidepoint: { enabled: true, tools: ['search_library'] },
    },
    internal_memory_decision: { run: true, mode: 'direct', discovery_status: 'ok' },
    guidepoint_decision: { run: true, discovery_status: 'ok' },
  });
  console.log(JSON.stringify({ noGp, withGp }));
})();
"""
    proc = subprocess.run(
        ["node", "-e", runner_js],
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["noGp"]["ok"] is True
    assert "专家纪要" not in out["noGp"]["labels"]
    assert out["noGp"]["hasGuidepointDeliverable"] is False
    assert out["withGp"]["ok"] is True
    assert "专家纪要" in out["withGp"]["labels"]
    assert out["withGp"]["hasGuidepointDeliverable"] is True


def test_g4_autonomy_rejects_mcp_is_error_and_ok_false() -> None:
    """G4 internal literature check must fail loudly on `result.isError=true` or payload `ok=false`
    rather than interpreting the error payload as zero hits."""
    from src.dalton.research_host.mcp_protocol import jsonrpc_result, mcp_tool_result

    g4_path = REPO_ROOT / "scripts" / "dalton" / "realrun" / "g4_autonomy.py"
    spec = importlib.util.spec_from_file_location("_g4_autonomy_test", g4_path)
    assert spec is not None and spec.loader is not None
    g4_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(g4_mod)

    # 1. Real host-wrapped timeout error (`isError=True`, `ok=False`)
    timeout_rpc = jsonrpc_result(1, mcp_tool_result({"ok": False, "error": "upstream_timeout"}))
    with pytest.raises(RuntimeError, match="isError=true"):
        g4_mod._extract_mcp_candidates(timeout_rpc, label="dalton_guidepoint", ticker="META")

    # 2. HTTP 200 payload with `isError=False` but inner body `ok=False`
    ok_false_rpc = {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {
            "isError": False,
            "content": [{"type": "text", "text": json.dumps({"ok": False, "error": "rate_limited"})}],
        },
    }
    with pytest.raises(RuntimeError, match="ok=false"):
        g4_mod._extract_mcp_candidates(ok_false_rpc, label="dalton_sales_notes", ticker="GOOGL")

    # 3. Positive control: valid ok=True response returns candidates
    good_rpc = jsonrpc_result(
        3,
        mcp_tool_result({"ok": True, "results": [{"published_at": "2026-11-28T10:00:00+08:00"}]}),
    )
    rows = g4_mod._extract_mcp_candidates(good_rpc, label="dalton_sales_notes", ticker="META")
    assert len(rows) == 1


def test_g7_bridge_probes_dalton_company_wiki_via_research_host_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """G7 real-content check must probe `dalton_company_wiki` on `dalton-research-host` and
    validate its `_sources`, while keeping AlphaEngine and SEC checks."""
    from unittest.mock import create_autospec

    import httpx

    g7_path = REPO_ROOT / "scripts" / "dalton" / "realrun" / "g7_bridge.py"
    spec = importlib.util.spec_from_file_location("_g7_bridge_test", g7_path)
    assert spec is not None and spec.loader is not None
    g7_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(g7_mod)

    class _FakeResp:
        def raise_for_status(self) -> None: ...
        def json(self) -> dict[str, Any]:
            return {"ok": True}

    class _FakeHttpClient:
        def __enter__(self) -> "_FakeHttpClient":
            return self
        def __exit__(self, *args: Any) -> None: ...
        def get(self, url: str) -> _FakeResp:
            assert url.endswith("/healthz")
            return _FakeResp()

    monkeypatch.setattr(g7_mod.httpx, "Client", create_autospec(httpx.Client, return_value=_FakeHttpClient()))

    host_calls: list[tuple[str, str, dict[str, Any]]] = []

    def _fake_host_mcp(
        base_url: str,
        token: str,
        endpoint_path: str,
        tool_name: str,
        arguments: dict[str, Any],
        timeout_s: float = 300.0,
    ) -> tuple[int, float, dict[str, Any], dict[str, Any]]:
        del base_url, token, timeout_s
        host_calls.append((endpoint_path, tool_name, dict(arguments)))
        payload = {"ok": True, "results": [{"document_id": "wiki:1"}], "_sources": [{"document_id": "wiki:1", "identity": "wiki"}]}
        return 200, 0.1, {"jsonrpc": "2.0", "id": 1, "result": {"isError": False}}, payload

    def _fake_bridge_mcp(
        base_url: str,
        token: str,
        tool_name: str,
        arguments: dict[str, Any],
        timeout_s: float = 630.0,
    ) -> tuple[int, float, dict[str, Any], dict[str, Any]]:
        del base_url, token, tool_name, arguments, timeout_s
        payload = {
            "_declared_sources": [{"document_id": "doc:1"}],
            "_sources": [{"document_id": "doc:1"}],
            "ok": True,
        }
        return 200, 0.2, {"jsonrpc": "2.0", "id": 2, "result": {}}, payload

    orig_host_mcp = g7_mod._call_research_host_mcp
    monkeypatch.setattr(
        g7_mod,
        "_call_research_host_mcp",
        create_autospec(orig_host_mcp, side_effect=_fake_host_mcp),
    )
    monkeypatch.setattr(
        g7_mod,
        "_call_bridge_mcp",
        create_autospec(g7_mod._call_bridge_mcp, side_effect=_fake_bridge_mcp),
    )

    res = g7_mod._run_real_content_long_reads(
        live_bridge_url="http://127.0.0.1:8960",
        token="tok",
        research_host_url="http://127.0.0.1:8951",
        research_host_token="host-tok",
    )
    assert host_calls == [("/mcp/company-wiki", "search", {"query": "GOOGL", "limit": 5})]
    assert res["company_wiki_read"]["server"] == "dalton_company_wiki"
    assert res["company_wiki_read"]["sources_count"] == 1
    assert res["alphaengine_read"]["sources_count"] == 1
    assert res["sec_financials_read"]["sources_count"] == 1

    # Missing `_sources` from company-wiki must fail assertion
    def _fake_host_empty(*args: Any, **kwargs: Any) -> tuple[int, float, dict[str, Any], dict[str, Any]]:
        del args, kwargs
        return 200, 0.1, {"jsonrpc": "2.0", "id": 1, "result": {"isError": False}}, {"ok": True, "results": []}

    monkeypatch.setattr(
        g7_mod,
        "_call_research_host_mcp",
        create_autospec(orig_host_mcp, side_effect=_fake_host_empty),
    )
    with pytest.raises(AssertionError, match="dalton_company_wiki probe failed"):
        g7_mod._run_real_content_long_reads(
            live_bridge_url="http://127.0.0.1:8960",
            token="tok",
            research_host_url="http://127.0.0.1:8951",
            research_host_token="host-tok",
        )


@pytest.mark.asyncio
async def test_check_bridge_sh_allows_bridge_community_routes_and_reaches_wiki_and_guidepoint_probes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Item 4: `check_bridge.sh` must accept bridge-served community routes
    (`xueqiu`, `employee`, `last30days`, `x-timeline`), reject migrated routes in
    `community.route.enum`, and actually reach the Wiki and Guidepoint probes
    when given the real `get_filtered_tools()` `tools/list` shape."""
    import urllib.error
    import urllib.request
    from io import BytesIO
    from unittest.mock import create_autospec

    # Build a realistic `tools/list` payload using the real `researchdata_bridge.get_filtered_tools()`
    scripts_dir = str(
        (REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "scripts").resolve()
    )
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import researchdata_mcp as rd_mcp

    bridge_path = REPO_ROOT / "scripts" / "dalton" / "researchdata_bridge.py"
    bridge_spec = importlib.util.spec_from_file_location("_rb_for_check_bridge", bridge_path)
    assert bridge_spec is not None and bridge_spec.loader is not None
    rb_mod = importlib.util.module_from_spec(bridge_spec)
    bridge_spec.loader.exec_module(rb_mod)

    bridge_env = tmp_path / "researchdata-bridge.env"
    bridge_env.write_text(
        "DALTON_BRIDGE_HOST=127.0.0.1\nDALTON_BRIDGE_PORT=8960\nDALTON_BRIDGE_TOKEN=tok-check\n",
        encoding="utf-8",
    )
    host_env = tmp_path / "research-host.env"
    host_env.write_text(
        "DALTON_RESEARCH_HOST_URL=http://127.0.0.1:8951\nDALTON_RESEARCH_HOST_TOKEN=host-tok\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(bridge_env))
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("APP_ENV", "dalton")

    bridge = rb_mod.ResearchDataBridge(rb_mod.BridgeConfig())
    init_stub = create_autospec(bridge.ensure_initialized, spec_set=True)
    init_stub.return_value = {"serverInfo": {"version": "1.0"}}
    stdio_stub = create_autospec(bridge._run_stdio_rpc, spec_set=True)
    stdio_stub.return_value = [{"jsonrpc": "2.0", "id": 2, "result": {"tools": rd_mcp.tool_catalog()}}]
    monkeypatch.setattr(bridge, "ensure_initialized", init_stub)
    monkeypatch.setattr(bridge, "_run_stdio_rpc", stdio_stub)

    real_filtered_tools = await bridge.get_filtered_tools()
    comm_tool = next(t for t in real_filtered_tools if t["name"] == "community")
    assert set(comm_tool["inputSchema"]["properties"]["route"]["enum"]) == {
        "xueqiu",
        "employee",
        "last30days",
        "x-timeline",
    }

    # Extract embedded Python body from scripts/dalton/check_bridge.sh
    sh_text = (REPO_ROOT / "scripts" / "dalton" / "check_bridge.sh").read_text(encoding="utf-8")
    m_py = re.search(r"<<'PY'\n(.*?)\nPY\s*$", sh_text, re.DOTALL)
    assert m_py is not None, "Could not locate embedded Python script in check_bridge.sh"
    py_body = m_py.group(1)

    class _FakeHttpResp:
        def __init__(self, body: dict[str, Any]) -> None:
            self._raw = json.dumps(body, ensure_ascii=False).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> "_FakeHttpResp":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    orig_urlopen = urllib.request.urlopen

    def _run_embedded(tools_payload: list[dict[str, Any]]) -> list[str]:
        probed_urls: list[str] = []

        def _fake_urlopen(req: Any, timeout: float | None = None) -> _FakeHttpResp:
            del timeout
            url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
            probed_urls.append(url)
            if url.endswith("/healthz"):
                return _FakeHttpResp({"ok": True, "server_version": "test", "max_inflight": 4})
            if "/mcp/invalid-token-probe" in url:
                raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, BytesIO(b""))
            body = json.loads((req.data or b"{}").decode("utf-8"))
            method = body.get("method")
            if method == "tools/list":
                return _FakeHttpResp({"jsonrpc": "2.0", "id": 1, "result": {"tools": tools_payload}})
            if url.endswith("/mcp/company-wiki"):
                return _FakeHttpResp(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "result": {
                            "isError": False,
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        {
                                            "ok": True,
                                            "status": "ok",
                                            "_sources": [
                                                {"document_id": "wiki:1", "identity": "internal_note"}
                                            ],
                                        }
                                    ),
                                }
                            ],
                        },
                    }
                )
            if url.endswith("/mcp/guidepoint"):
                return _FakeHttpResp(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "result": {
                            "isError": False,
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        {
                                            "ok": True,
                                            "status": "ok",
                                            "_sources": [
                                                {
                                                    "document_id": "guidepoint:1",
                                                    "identity": "expert",
                                                    "publisher": "Guidepoint",
                                                }
                                            ],
                                        }
                                    ),
                                }
                            ],
                        },
                    }
                )
            params = body.get("params") or {}
            args = params.get("arguments") or {}
            route = args.get("route")
            if route == "alphaengine":
                src = {"document_id": "alphaengine:1", "identity": "broker_report", "publisher": "MS"}
            elif route == "sec":
                src = {"document_id": "sec:0001", "identity": "filing", "publisher": "SEC EDGAR"}
            elif route == "estimates":
                src = {"document_id": "estimates:yahoo:META", "identity": "street_estimate", "publisher": "Yahoo"}
            else:
                raise AssertionError(f"Unexpected probe call: url={url} body={body}")
            return _FakeHttpResp(
                {
                    "jsonrpc": "2.0",
                    "id": body.get("id", 1),
                    "result": {
                        "isError": False,
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {"ok": True, "status": "ok", "_declared_sources": [src]}
                                ),
                            }
                        ],
                    },
                }
            )

        import os as _os

        fake_lctl_bin = tmp_path / "fake_launchctl_bin"
        fake_lctl_bin.mkdir(exist_ok=True)
        fake_lctl = fake_lctl_bin / "launchctl"
        fake_lctl.write_text(_FAKE_LAUNCHCTL_BRIDGE_LOADED, encoding="utf-8")
        fake_lctl.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_lctl_bin}:{_os.environ.get('PATH', '')}")
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            create_autospec(orig_urlopen, side_effect=_fake_urlopen),
        )
        monkeypatch.setattr(sys, "argv", ["check_bridge.py", str(bridge_env), str(host_env)])
        exec(compile(py_body, "scripts/dalton/check_bridge.sh", "exec"), {"__name__": "__main__"})
        return probed_urls

    # 1. Real tools/list shape passes [1/6] and reaches BOTH /mcp/company-wiki and /mcp/guidepoint
    probed = _run_embedded(real_filtered_tools)
    out = capsys.readouterr().out
    assert "http://127.0.0.1:8951/mcp/company-wiki" in probed
    assert "http://127.0.0.1:8951/mcp/guidepoint" in probed
    assert "ALL 6 BRIDGE CHECKS PASSED." in out

    # 2. A migrated route leaking into `community.route.enum` MUST fail [1/6]
    bad_tools = json.loads(json.dumps(real_filtered_tools))
    bad_comm = next(t for t in bad_tools if t["name"] == "community")
    bad_comm["inputSchema"]["properties"]["route"]["enum"].append("guidepoint")
    with pytest.raises(AssertionError, match="guidepoint"):
        _run_embedded(bad_tools)


def test_g4_autonomy_alphaengine_only_today_extracts_structured_content_results_and_publish_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 5: G4 result extraction must support both split-connector top-level `results`
    and AlphaEngine's `data.structuredContent.results` + `publish_time`, so a day whose
    only new internal literature comes from AlphaEngine is counted and triggers the probe."""
    from datetime import datetime
    from unittest.mock import create_autospec

    import httpx

    from src.dalton.research_host.mcp_protocol import jsonrpc_result, mcp_tool_result

    g4_path = REPO_ROOT / "scripts" / "dalton" / "realrun" / "g4_autonomy.py"
    spec = importlib.util.spec_from_file_location("_g4_autonomy_r4_test", g4_path)
    assert spec is not None and spec.loader is not None
    g4_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(g4_mod)

    today_str = datetime.now(g4_mod.SHANGHAI_TZ).date().isoformat()
    today_ts = f"{today_str} 09:30:00"

    # 1. Direct unit checks on `_extract_mcp_candidates` for both shapes
    split_rpc = jsonrpc_result(
        1,
        mcp_tool_result({"ok": True, "results": [{"document_id": "mail:1", "date": today_str}]}),
    )
    assert len(g4_mod._extract_mcp_candidates(split_rpc, label="dalton_sales_notes", ticker="META")) == 1

    ae_rpc = {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {
            "isError": False,
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "ok": True,
                            "data": {
                                "structuredContent": {
                                    "results": [
                                        {
                                            "doc_id": "ae_doc_1",
                                            "title": "Meta AI Capex Note",
                                            "publish_time": today_ts,
                                        }
                                    ],
                                    "has_more": False,
                                }
                            },
                        }
                    ),
                }
            ],
        },
    }
    ae_rows = g4_mod._extract_mcp_candidates(ae_rpc, label="alphaengine", ticker="META")
    assert len(ae_rows) == 1
    assert ae_rows[0]["publish_time"] == today_ts

    # 2. End-to-end `_check_live_internal_literature_today` when today's ONLY new doc is from AlphaEngine
    class _FakeResp:
        def __init__(self, body: dict[str, Any]) -> None:
            self.status_code = 200
            self.text = json.dumps(body)
            self._body = body

        def json(self) -> dict[str, Any]:
            return self._body

    class _FakeHttpxClient:
        def __enter__(self) -> "_FakeHttpxClient":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def post(self, url: str, json: dict[str, Any], headers: dict[str, str]) -> _FakeResp:
            del headers
            req_id = str(json.get("id") or "")
            if "/mcp/sales-notes" in url or "/mcp/guidepoint" in url:
                return _FakeResp(jsonrpc_result(req_id, mcp_tool_result({"ok": True, "results": []})))
            if req_id == "g4-internal-alphaengine-META":
                return _FakeResp(ae_rpc)
            # GOOGL alphaengine has no new docs today
            return _FakeResp(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": False,
                        "content": [
                            {
                                "type": "text",
                                "text": json_module.dumps(
                                    {"ok": True, "data": {"structuredContent": {"results": []}}}
                                ),
                            }
                        ],
                    },
                }
            )

    json_module = json
    monkeypatch.setattr(g4_mod, "_read_bridge_token", create_autospec(g4_mod._read_bridge_token, return_value="br-tok"))
    monkeypatch.setattr(g4_mod, "_read_research_host_token", create_autospec(g4_mod._read_research_host_token, return_value="rh-tok"))
    monkeypatch.setattr(g4_mod.httpx, "Client", create_autospec(httpx.Client, return_value=_FakeHttpxClient()))

    class _FakeRealRunClient:
        def request(self, method: str, path: str, **kwargs: Any) -> tuple[int, dict[str, Any]]:
            del kwargs
            assert method == "POST"
            assert path == "/api/v1/automations/watch-meta/trigger"
            return 200, {"execution_id": "exec-ae-1"}

    fake_client = create_autospec(_FakeRealRunClient, instance=True)
    fake_client.request.side_effect = _FakeRealRunClient().request
    monkeypatch.setattr(
        g4_mod,
        "_wait_for_execution",
        create_autospec(g4_mod._wait_for_execution, return_value={"status": "completed"}),
    )
    monkeypatch.setattr(
        g4_mod,
        "_query_preflight_and_signals",
        create_autospec(
            g4_mod._query_preflight_and_signals,
            return_value={
                "preflight_log": {"signals": [{"signal_key": "internal:meta:ae_doc_1"}]},
                "signals": [
                    {
                        "probe": "internal",
                        "signal_key": "internal:meta:ae_doc_1",
                        "woken_execution_id": "exec-ae-1",
                        "detected_at": datetime.now(g4_mod.SHANGHAI_TZ).isoformat(),
                    }
                ],
            },
        ),
    )

    summary = g4_mod._check_live_internal_literature_today(
        fake_client,
        meta_watch_id="watch-meta",
        meta_ws_id="ws-meta",
        googl_watch_id="watch-googl",
        googl_ws_id="ws-googl",
    )
    assert summary["has_new_docs_today"] is True
    assert summary["meta_new_docs_count"] == 1
    assert summary["googl_new_docs_count"] == 0
    assert summary["status"] == "completed"
    assert len(summary["triggered_runs"]) == 1
    assert summary["triggered_runs"][0]["ticker"] == "META"


@pytest.mark.asyncio
async def test_data_map_health_probe_dispatches_to_research_host_after_cutover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 7: Verify post-cutover `src/dalton/data_map/health.py` dispatches `guidepoint`
    and local library routes (`company-wiki`, `sales-notes`, `tmtb`, `funda-ai`) to
    `research_host_caller` and NEVER sends them to the legacy `call_bridge`."""
    from unittest.mock import create_autospec

    from src.dalton.data_map import health as dm_health

    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "rh-tok")

    for rid in ("guidepoint", "company-wiki", "sales-notes", "tmtb", "funda-ai"):
        assert dm_health.resolve_route_probe_target(rid) == "research_host"
    assert dm_health.resolve_route_probe_target("alphaengine") == "bridge"

    bridge_calls: list[tuple[str, dict[str, Any]]] = []
    rh_calls: list[tuple[str, str, dict[str, Any]]] = []

    async def _fake_bridge(tool_name: str, arguments: dict[str, Any], *, timeout_s: float = 60.0) -> dict[str, Any]:
        del timeout_s
        bridge_calls.append((tool_name, dict(arguments)))
        if tool_name == "catalog":
            return {
                "ok": True,
                "routes": [
                    {"id": "guidepoint", "category": "research"},
                    {"id": "company-wiki", "category": "research"},
                    {"id": "sales-notes", "category": "research"},
                    {"id": "tmtb", "category": "research"},
                    {"id": "funda-ai", "category": "research"},
                    {"id": "alphaengine", "category": "research"},
                ],
            }
        return {"ok": True, "results": [{"date": "2026-11-28"}]}

    async def _fake_rh(
        route_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        timeout_s: float = 60.0,
    ) -> dict[str, Any]:
        del timeout_s
        rh_calls.append((route_id, tool_name, dict(arguments)))
        return {"ok": True, "results": [{"date": "2026-11-28"}]}

    async def _noop_probe(**kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {"source_id": "noop", "category": "extra", "status": "ok", "latency_ms": 1, "latest_date": None, "error_type": None, "detail": {}}

    monkeypatch.setattr(
        dm_health,
        "resolve_researchdata_endpoint_and_token",
        create_autospec(
            dm_health.resolve_researchdata_endpoint_and_token,
            return_value=("http://127.0.0.1:8960/mcp/tok", "tok", set()),
        ),
    )

    bridge_spy = create_autospec(_fake_bridge, side_effect=_fake_bridge)
    rh_spy = create_autospec(_fake_rh, side_effect=_fake_rh)
    noop_spy = create_autospec(_noop_probe, side_effect=_noop_probe)

    await dm_health._execute_probes(
        clamped_timeout=10.0,
        clamped_concurrency=4,
        call_bridge=bridge_spy,
        probe_web=noop_spy,
        probe_x=noop_spy,
        probe_market=noop_spy,
        probe_sec_filings=None,
        probe_conv=noop_spy,
        research_host_caller=rh_spy,
    )

    rh_routes = {r for r, _, _ in rh_calls}
    assert rh_routes == {"guidepoint", "company-wiki", "sales-notes", "tmtb", "funda-ai", "bbg"}
    # Verify `route` and `operation` were stripped before hitting research-host
    for r_id, op_name, args in rh_calls:
        assert "route" not in args
        assert "operation" not in args
        if r_id == "guidepoint":
            assert op_name == "search_library"

    # Legacy bridge must ONLY receive catalog + unmigrated alphaengine, NEVER any of the 5 migrated routes
    bridge_non_catalog_routes = {
        args.get("route") for tool_name, args in bridge_calls if tool_name != "catalog"
    }
    assert bridge_non_catalog_routes == {"alphaengine"}
