"""Full-repository guard test: forbid legacy `researchdata` calls across all Batch 3b & Batch 4 callers.

Implements `docs/dalton/features/researchdata-connectors.md` §7.1 #6:
Scans:
  - `src/` (including `src/**/*.j2` Jinja2 templates)
  - `plugins/` (excluding `plugins/dalton_data/`: its legacy bridge declarations are retired in Step C; `data_jobs/` stays as the live task manifest)
  - `workflows/`
  - `web/src/`
  - `scripts/dalton/`
  - root configs (`agent_config*.yaml`, `config*.yaml`, `docker-compose*.yml`, `.env*.example`)

Detects all legacy call shapes:
  1. Direct sandbox wrapper calls (`tools.researchdata.*`, `researchdata.{research,finance,macro,community,catalog}`,
     and unqualified `research|finance|macro|community(route=...)` targeting any Batch 3b or Batch 4 route).
  2. Python import-alias & indirect calls (AST-verified):
     - `import tools.researchdata as rd` / `from tools import researchdata as rd` -> `rd.finance(...)`
     - `from tools.researchdata import research as r` -> `r(...)`
     - `getattr(researchdata, ...)` / `getattr(rd, ...)` / `getattr(tools, "researchdata")`
     - `importlib.import_module("tools.researchdata")` / `__import__("tools.researchdata")`
  3. Direct legacy HTTP/env endpoints (`DALTON_RESEARCHDATA_URL`, `:8960/mcp`, `/wiki/ingest`, `/sales-notes/ingest`).
  4. Dynamic route-dict mappings (`{"route": "<migrated>", "operation": ...}` via regex + AST).
  5. Host in-process indirect callbacks (`_ai_finance_transport` / `ai_finance_access.py`).

Exemptions are strictly narrowed to specific compatibility branches rather than whole
directories or whole skill/probe files:
  - **Zero** skill Markdown/YAML docs, agent declarations, or JS workflows are exempted;
    legacy references in those files are permitted ONLY inside explicit
    `DALTON_CAP:batch4_connectors` `DALTON_CAP_ELSE` fallback branches (and MUST be
    completely absent when assembled in Batch 4 states).
  - Weekly plan scripts and `check_bridge.sh` are NOT whole-file exempted; legacy
    references are permitted ONLY inside explicitly marked `# b3b_steady-compat` branches.
  - Blanket `scripts/dalton/*/` directory prefixes are eliminated; only exact named
    infrastructure / migration / Step-3 pending files remain.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from src.dalton.capabilities import effective_capabilities
from src.dalton.content_assembly import (
    _HTML_TOKEN_RE,
    _JS_TOKEN_RE,
    assemble_js_text,
    assemble_markdown_text,
)
from src.dalton.profile import DeploymentProfile

REPO_ROOT = Path(__file__).resolve().parents[3]

ALL_MIGRATED_ROUTES: tuple[str, ...] = (
    # Batch 3b
    "guidepoint",
    "company-wiki",
    "sales-notes",
    "tmtb",
    "funda-ai",
    "all",
    "sec",
    "fred",
    "treasury",
    # Batch 4
    "alphaengine",
    "transcript",
    "tmeet",
    "gcal",
    "estimates",
    "cn-hk",
    "market-regime",
    "xueqiu",
    "employee",
    "last30days",
    "x-timeline",
)

_MIGRATED_ROUTES_SET: frozenset[str] = frozenset(ALL_MIGRATED_ROUTES)
_MIGRATED_ALT = "|".join(re.escape(r) for r in ALL_MIGRATED_ROUTES)
_LEGACY_WRAPPER_FNS: frozenset[str] = frozenset(
    {"research", "finance", "macro", "community", "catalog"}
)

SCAN_DIRS: tuple[Path, ...] = (
    REPO_ROOT / "src",
    REPO_ROOT / "plugins",
    REPO_ROOT / "workflows",
    REPO_ROOT / "web" / "src",
    REPO_ROOT / "scripts" / "dalton",
)

ROOT_CONFIG_GLOBS: tuple[str, ...] = (
    "agent_config*.yaml",
    "config*.yaml",
    "docker-compose*.yml",
    ".env*.example",
)

SCAN_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".md",
        ".mdx",
        ".js",
        ".mjs",
        ".ts",
        ".tsx",
        ".yaml",
        ".yml",
        ".json",
        ".j2",
        ".sh",
        ".txt",
        ".example",
    }
)

_SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {"__pycache__", "node_modules", ".venv", "venv", ".git", ".pytest_cache", "dist"}
)

# Only the legacy bridge plugin directory is a prefix exemption (its bridge declarations are retired in Step C; `data_jobs/` stays).
# No `scripts/dalton/*/` directory prefixes are exempted.
_INFRA_EXEMPT_PREFIXES: tuple[str, ...] = (
    "plugins/dalton_data/",
)

# Narrowed fixed infrastructure files (bridge implementation, centralized dual-state
# transport adapters, migration scripts, Step 3 pending probes, Step C pending configs).
# Weekly plan scripts (`china_consumer_weekly.py`, `global_consumer_weekly.py`,
# `humanoid_robot_weekly.py`, `tob_industry_weekly.py`), `check_bridge.sh`, and ALL
# skill Markdown/YAML, agents/*.md, workflows/*.js are NOT in this set.
_INFRA_EXEMPT_FILES: frozenset[str] = frozenset(
    {
        # Legacy bridge server, launcher, subprocess env helper, and shared legacy runtime
        "scripts/dalton/researchdata_bridge.py",
        "scripts/dalton/bridge_subprocess_env.py",
        "scripts/dalton/install_bridge.sh",
        "scripts/dalton/export_review_window.sh",
        "scripts/dalton/ai_finance_access.py",
        "scripts/dalton/ai_finance/alphaengine_earnings_ai_scan.py",
        "scripts/dalton/research_runtime/legacy_shared.py",
        "scripts/dalton/research_runtime/scripts/data_gateway.py",
        # Host connectors (internal parity / fallback / compatibility references)
        "scripts/dalton/research_runtime/host_connectors/alphaengine.py",
        "scripts/dalton/research_runtime/host_connectors/bridge_alphaengine_proxy.py",
        "scripts/dalton/research_runtime/host_connectors/cnhk.py",
        "scripts/dalton/research_runtime/host_connectors/estimates.py",
        "scripts/dalton/research_runtime/host_connectors/market_regime.py",
        # Migration & pre-cutover ops scripts (inherently reference legacy patterns / probe `:8960`
        # forwarding & rollback readiness before Batch 4 cutover and Step C bridge retirement)
        "scripts/dalton/ops/prod/migrate_automation_instructions_b4.py",
        "scripts/dalton/ops/prod/migrate_automation_research_calls.py",
        "scripts/dalton/ops/prod/preflight.py",
        # Step 3 pending realrun probes (explicitly scheduled in design §6.5 Step 3)
        "scripts/dalton/realrun/g4_autonomy.py",
        "scripts/dalton/realrun/g7_bridge.py",
        # Recognizes legacy bridge server configs in order to gate them (lane 197); calls nothing
        "src/dalton/research_source_access.py",
        # Split MCP server docstring referencing legacy contract parity
        "plugins/dalton_macro/dalton_macro_mcp_server.py",
        # Upstream market-data MCP server whose docstring is pinned by agent_docstring_lock.json & check_hooks.sh
        "plugins/langalpha_market_data/fundamentals_mcp_server.py",
        # Centralized dual-state backend infra (cutover-state gated)
        "src/dalton/capabilities.py",
        "src/dalton/settings.py",
        "src/dalton/data_map/health.py",
        "src/dalton/autonomy/probes/cnhk.py",
        "src/dalton/autonomy/system_jobs.py",
        "src/dalton/tools/ingest_tools.py",
        "src/dalton/tools/wiki_tools.py",
        "src/dalton/research_host/app.py",
        "src/dalton/research_host/connector_registry.py",
        "src/harness/core/sandbox/execution.py",
        "src/harness/agent/prompts/templates/components/tool_guide.md.j2",
        # Centralized sandbox script transport adapters (dedicated highest priority, legacy fallback in b3b_steady)
        "plugins/dalton/skills/dalton-conventions/scripts/connector_transport.py",
        "plugins/dalton/skills/dalton-thesis-delta/scripts/collect.py",
        # Skill scripts whose internal request helpers dispatch through connector_transport
        # (dedicated Batch 4 servers strictly above legacy fallback; verified behaviorally)
        "plugins/dalton/skills/dalton-bullbear-tracker/scripts/collect.py",
        "plugins/dalton/skills/dalton-richard-coverage-weekly/scripts/richard_coverage_weekly_cli.py",
        "plugins/dalton/skills/dalton-richard-earnings/scripts/richard_earnings.py",
        "plugins/dalton/skills/dalton-tmeet-weekly-minutes/scripts/tmeet_minutes.py",
        "plugins/dalton/skills/dalton-wiki-auto-ingest/scripts/wiki_ingest.py",
        # Step C pending root configs carrying transition/rollback env & server declarations
        "agent_config.dalton.yaml",
        "config.dalton.yaml",
        "docker-compose.dalton.yml",
        ".env.dalton.example",
        ".env.example",
    }
)

# Files allowed to carry narrow `# b3b_steady-compat` fallback branches ONLY (NOT whole-file exempt).
_BRANCH_COMPAT_FILES: frozenset[str] = frozenset(
    {
        "plugins/dalton/skills/dalton-china-consumer-weekly/scripts/china_consumer_weekly.py",
        "plugins/dalton/skills/dalton-global-consumer-weekly/scripts/global_consumer_weekly.py",
        "plugins/dalton/skills/dalton-humanoid-robot-weekly/scripts/humanoid_robot_weekly.py",
        "plugins/dalton/skills/dalton-mark-weekly-newenergy/scripts/mark_weekly.py",
        "plugins/dalton/skills/dalton-mark-weekly-newenergy/scripts/rd_transport.py",
        "plugins/dalton/skills/dalton-richard-coverage-weekly/scripts/richard_cov_transport.py",
        "plugins/dalton/skills/dalton-stock-move/scripts/cn_price_fallback.py",
        "plugins/dalton/skills/dalton-tob-industry-weekly/scripts/tob_industry_weekly.py",
        "scripts/dalton/check_bridge.sh",
        # 仅 b3b_steady 分支使用旧桥路由（与主分支 e47e1f770 一致），第 4 批切换完成后删除
        "src/dalton/tools/model_audit_tools.py",
    }
)

# Pattern 1: Legacy sandbox wrapper calls & direct route calls
_WRAPPER_CALL_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(?:tools\.)?researchdata\.(?:research|finance|macro|community|catalog)\s*\("
)
_BARE_ROUTE_CALL_RE = re.compile(
    rf"""(?<![A-Za-z0-9_.])(?:research|finance|macro|community)\s*\([^)]*\broute\s*=\s*['"]({_MIGRATED_ALT})['"]""",
    re.DOTALL,
)

# Pattern 2: Direct legacy HTTP / env endpoints
_LEGACY_ENDPOINT_RE = re.compile(
    r"\bDALTON_RESEARCHDATA_URL\b|:8960/mcp\b|/wiki/ingest\b|/sales-notes/ingest\b"
)

# Pattern 3: Dynamic route-dict payloads targeting migrated routes
_DYNAMIC_ROUTE_DICT_RE = re.compile(
    rf"""\{{[^{{}}]{{0,300}}['"]route['"]\s*:\s*['"]({_MIGRATED_ALT})['"][^{{}}]{{0,300}}['"]operation['"]\s*:"""
    rf"""|\{{[^{{}}]{{0,300}}['"]operation['"]\s*:[^{{}}]{{0,300}}['"]route['"]\s*:\s*['"]({_MIGRATED_ALT})['"]""",
    re.DOTALL,
)


def _is_exempt(rel_posix: str) -> bool:
    if rel_posix in _INFRA_EXEMPT_FILES:
        return True
    return any(rel_posix.startswith(prefix) for prefix in _INFRA_EXEMPT_PREFIXES)


def _iter_scan_files() -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for root in SCAN_DIRS:
        assert root.exists(), f"Expected scan root missing: {root}"
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            if any(part in _SKIP_DIR_NAMES for part in p.parts):
                continue
            if p.suffix.lower() not in SCAN_EXTENSIONS:
                continue
            if p not in seen:
                seen.add(p)
                files.append(p)
    for pattern in ROOT_CONFIG_GLOBS:
        for p in sorted(REPO_ROOT.glob(pattern)):
            if p.is_file() and p not in seen:
                seen.add(p)
                files.append(p)
    return files


def _strip_batch4_else_branches(text: str, *, is_js: bool) -> str:
    """Remove ONLY the `DALTON_CAP_ELSE` fallback branches of `DALTON_CAP:batch4_connectors` blocks,
    preserving line count so violation line numbers stay accurate.

    Any legacy reference outside a `batch4_connectors` fallback branch remains visible and fails.
    """
    token_re = _JS_TOKEN_RE if is_js else _HTML_TOKEN_RE
    if "DALTON_CAP" not in text:
        return text
    out: list[str] = []
    # stack frames: [is_batch4_block, in_else]
    stack: list[list[bool]] = []
    cursor = 0
    for m in token_re.finditer(text):
        start, end = m.span()
        in_b4_else = any(frame[0] and frame[1] for frame in stack)
        chunk = text[cursor:start]
        if in_b4_else:
            out.append("\n" * chunk.count("\n"))
        else:
            out.append(chunk)
        kind = m.group("kind")
        if kind == "/DALTON_CAP":
            if stack:
                stack.pop()
        elif kind == "DALTON_CAP_ELSE":
            if stack:
                stack[-1][1] = True
        else:
            expr = (m.group("expr") or "").strip()
            stack.append([expr == "batch4_connectors", False])
        out.append("\n" * m.group(0).count("\n"))
        cursor = end
    tail = text[cursor:]
    if any(frame[0] and frame[1] for frame in stack):
        out.append("\n" * tail.count("\n"))
    else:
        out.append(tail)
    return "".join(out)


def _collect_b3b_compat_lines(text: str) -> frozenset[int]:
    """Collect 1-based line numbers belonging ONLY to explicitly tagged `# b3b_steady-compat`
    expressions/blocks, without mutating the source text.

    Supports:
    - Single-line expression/statement tagged with `# b3b_steady-compat`
    - Multi-line dict/call literal whose opening line has `# b3b_steady-compat` (balanced `{...}` or `(...)`)
    """
    lines = text.splitlines()
    compat: set[int] = set()
    depth = 0
    skipping = False
    for idx, line in enumerate(lines, start=1):
        if not skipping and "# b3b_steady-compat" in line:
            code_part = line.split("#", 1)[0]
            opens = code_part.count("{") + code_part.count("(") + code_part.count("[")
            closes = code_part.count("}") + code_part.count(")") + code_part.count("]")
            depth = opens - closes
            compat.add(idx)
            if depth > 0:
                skipping = True
            continue
        if skipping:
            code_part = line.split("#", 1)[0]
            depth += (
                code_part.count("{")
                + code_part.count("(")
                + code_part.count("[")
                - code_part.count("}")
                - code_part.count(")")
                - code_part.count("]")
            )
            compat.add(idx)
            if depth <= 0:
                skipping = False
                depth = 0
    return frozenset(compat)


def _strip_b3b_compat_branches(text: str) -> str:
    """Blank out ONLY explicitly tagged `# b3b_steady-compat` lines for regex scanning while preserving line numbers."""
    compat_lines = _collect_b3b_compat_lines(text)
    if not compat_lines:
        return text
    out: list[str] = []
    for idx, line in enumerate(text.splitlines(keepends=True), start=1):
        if idx in compat_lines:
            out.append("\n" if line.endswith("\n") else "")
        else:
            out.append(line)
    return "".join(out)


def _const_str(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _node_within_exempt_lines(node: ast.AST, exempt_lines: frozenset[int]) -> bool:
    if not exempt_lines:
        return False
    start = getattr(node, "lineno", None)
    if start is None:
        return False
    end = getattr(node, "end_lineno", None) or start
    return all(ln in exempt_lines for ln in range(start, end + 1))


def scan_python_ast_for_legacy_calls(
    text: str,
    *,
    rel_posix: str,
    exempt_lines: frozenset[int] = frozenset(),
) -> list[str]:
    """AST-based detector over FULL unmodified Python source catching import aliases,
    indirect getattr/import_module calls, and route dicts.

    Syntax errors are treated as hard guard failures (never silently swallowed).
    Nodes whose full line span lies inside ``exempt_lines`` (``# b3b_steady-compat``
    branches) are exempted by AST position.
    """
    try:
        tree = ast.parse(text, filename=rel_posix)
    except SyntaxError as exc:
        return [
            f"{rel_posix}:{exc.lineno or 1}: SyntaxError during legacy AST scan: {exc.msg}"
        ]

    violations: list[str] = []
    # Local names bound to the `tools.researchdata` module (e.g. `import tools.researchdata as rd`,
    # `from tools import researchdata as rd`).
    rd_module_aliases: set[str] = {"researchdata"}
    # Local names bound to `tools` package (e.g. `import tools as t`).
    tools_pkg_aliases: set[str] = {"tools"}
    # Local names bound directly to a legacy wrapper function (e.g. `from tools.researchdata import research as r`).
    rd_fn_aliases: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[-1]
                if alias.name == "tools.researchdata":
                    rd_module_aliases.add(bound)
                    if not _node_within_exempt_lines(node, exempt_lines):
                        violations.append(
                            f"{rel_posix}:{node.lineno}: legacy import `import {alias.name}` (as `{bound}`)"
                        )
                elif alias.name == "tools":
                    tools_pkg_aliases.add(bound)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "tools":
                for alias in node.names:
                    if alias.name == "researchdata":
                        bound = alias.asname or alias.name
                        rd_module_aliases.add(bound)
                        if not _node_within_exempt_lines(node, exempt_lines):
                            violations.append(
                                f"{rel_posix}:{node.lineno}: legacy import `from tools import researchdata` (as `{bound}`)"
                            )
            elif mod == "tools.researchdata":
                for alias in node.names:
                    bound = alias.asname or alias.name
                    rd_fn_aliases[bound] = alias.name
                    if not _node_within_exempt_lines(node, exempt_lines):
                        violations.append(
                            f"{rel_posix}:{node.lineno}: legacy import `from tools.researchdata import {alias.name}` (as `{bound}`)"
                        )

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if _node_within_exempt_lines(node, exempt_lines):
                continue
            fn = node.func
            # 1. Direct or aliased module attribute call: `rd.finance(...)`, `t.researchdata.research(...)`
            if isinstance(fn, ast.Attribute):
                attr = fn.attr
                if isinstance(fn.value, ast.Name) and fn.value.id in rd_module_aliases:
                    if attr in _LEGACY_WRAPPER_FNS:
                        violations.append(
                            f"{rel_posix}:{node.lineno}: aliased/direct legacy call `{fn.value.id}.{attr}(...)`"
                        )
                elif (
                    isinstance(fn.value, ast.Attribute)
                    and fn.value.attr == "researchdata"
                    and isinstance(fn.value.value, ast.Name)
                    and fn.value.value.id in tools_pkg_aliases
                    and attr in _LEGACY_WRAPPER_FNS
                ):
                    violations.append(
                        f"{rel_posix}:{node.lineno}: aliased legacy call `{fn.value.value.id}.researchdata.{attr}(...)`"
                    )
                # `importlib.import_module("tools.researchdata")`
                if attr == "import_module" and node.args:
                    mod_arg = _const_str(node.args[0])
                    if mod_arg == "tools.researchdata":
                        violations.append(
                            f"{rel_posix}:{node.lineno}: indirect legacy import `import_module('tools.researchdata')`"
                        )
            # 2. Direct call via aliased function import: `from tools.researchdata import research as r; r(...)`
            elif isinstance(fn, ast.Name):
                if fn.id in rd_fn_aliases:
                    violations.append(
                        f"{rel_posix}:{node.lineno}: aliased legacy wrapper call `{fn.id}(...)` (from `tools.researchdata.{rd_fn_aliases[fn.id]}`)"
                    )
                # `getattr(rd, "finance")` or `getattr(tools, "researchdata")`
                elif fn.id == "getattr" and len(node.args) >= 2:
                    target_obj = node.args[0]
                    attr_name = _const_str(node.args[1])
                    if isinstance(target_obj, ast.Name):
                        if target_obj.id in rd_module_aliases and (
                            attr_name is None or attr_name in _LEGACY_WRAPPER_FNS
                        ):
                            violations.append(
                                f"{rel_posix}:{node.lineno}: indirect legacy getattr call `getattr({target_obj.id}, {attr_name!r})`"
                            )
                        elif target_obj.id in tools_pkg_aliases and attr_name == "researchdata":
                            violations.append(
                                f"{rel_posix}:{node.lineno}: indirect legacy getattr call `getattr({target_obj.id}, 'researchdata')`"
                            )
                elif fn.id == "__import__" and node.args:
                    mod_arg = _const_str(node.args[0])
                    if mod_arg == "tools.researchdata":
                        violations.append(
                            f"{rel_posix}:{node.lineno}: indirect legacy `__import__('tools.researchdata')`"
                        )

        # 3. AST route-dict check: `{"route": "<migrated>", "operation": ...}` or `{"server": "researchdata", ...}`
        elif isinstance(node, ast.Dict):
            if _node_within_exempt_lines(node, exempt_lines):
                continue
            kv: dict[str, str] = {}
            for k_node, v_node in zip(node.keys, node.values):
                ks = _const_str(k_node)
                vs = _const_str(v_node)
                if ks is not None and vs is not None:
                    kv[ks] = vs
            if kv.get("server") == "researchdata":
                violations.append(
                    f"{rel_posix}:{node.lineno}: legacy server dict `server='researchdata'`"
                )
            elif kv.get("route") in _MIGRATED_ROUTES_SET and "operation" in kv:
                violations.append(
                    f"{rel_posix}:{node.lineno}: legacy route dict `route={kv['route']!r}, operation={kv['operation']!r}`"
                )

    return violations


def scan_text_for_legacy_calls(
    text: str,
    *,
    rel_posix: str,
    ast_source_text: str | None = None,
    ast_exempt_lines: frozenset[int] = frozenset(),
) -> list[str]:
    """Return human-readable violation strings for legacy calls in ``text``.

    For Python files, AST scanning always runs on ``ast_source_text`` (full unmodified
    source when supplied) with node-position exemptions via ``ast_exempt_lines``.
    """
    violations: list[str] = []
    for m in _WRAPPER_CALL_RE.finditer(text):
        ln = text.count("\n", 0, m.start()) + 1
        violations.append(f"{rel_posix}:{ln}: legacy wrapper call `{m.group(0)}`")
    for m in _BARE_ROUTE_CALL_RE.finditer(text):
        ln = text.count("\n", 0, m.start()) + 1
        snippet = m.group(0).replace("\n", " ")[:100]
        violations.append(f"{rel_posix}:{ln}: legacy routed call `{snippet}`")
    for m in _LEGACY_ENDPOINT_RE.finditer(text):
        ln = text.count("\n", 0, m.start()) + 1
        violations.append(f"{rel_posix}:{ln}: legacy bridge endpoint `{m.group(0)}`")
    for m in _DYNAMIC_ROUTE_DICT_RE.finditer(text):
        ln = text.count("\n", 0, m.start()) + 1
        snippet = m.group(0).replace("\n", " ")[:120]
        violations.append(f"{rel_posix}:{ln}: legacy route dict `{snippet}`")
    if rel_posix.endswith(".py"):
        violations.extend(
            scan_python_ast_for_legacy_calls(
                text if ast_source_text is None else ast_source_text,
                rel_posix=rel_posix,
                exempt_lines=ast_exempt_lines,
            )
        )
    return violations


def test_no_legacy_researchdata_calls_repo_wide() -> None:
    """Forbid legacy `researchdata` calls, aliases, indirect calls, endpoints, and route dicts
    outside narrowed infrastructure exemptions and explicit cutover compatibility branches."""
    violations: list[str] = []
    scanned_count = 0
    for path in _iter_scan_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        if _is_exempt(rel):
            continue
        scanned_count += 1
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        # Strip ONLY explicit compatibility branches for regex scanning; for Python files,
        # always AST-parse the FULL unmodified source and exempt nodes by position.
        effective_text = text
        compat_lines: frozenset[int] = frozenset()
        if rel.endswith((".md", ".mdx", ".yaml", ".yml", ".js")):
            effective_text = _strip_batch4_else_branches(text, is_js=rel.endswith(".js"))
        elif rel in _BRANCH_COMPAT_FILES:
            compat_lines = _collect_b3b_compat_lines(text)
            effective_text = _strip_b3b_compat_branches(text)
        violations.extend(
            scan_text_for_legacy_calls(
                effective_text,
                rel_posix=rel,
                ast_source_text=text if rel.endswith(".py") else None,
                ast_exempt_lines=compat_lines,
            )
        )

    assert scanned_count > 100, f"Scan covered unexpectedly few files: {scanned_count}"
    assert not violations, (
        f"Found {len(violations)} legacy researchdata call(s) outside narrowed exemptions:\n"
        + "\n".join(violations[:40])
    )


def test_assembled_batch4_skills_agents_and_workflows_have_zero_legacy_calls() -> None:
    """When assembled in Batch 4 (`batch4_connectors=True`), EVERY skill doc/YAML, agent prompt,
    and JS workflow MUST contain zero legacy `researchdata` calls."""
    everflow_caps = effective_capabilities(profile=DeploymentProfile.EVERFLOW)
    violations: list[str] = []
    checked = 0
    for root in (REPO_ROOT / "plugins" / "dalton", REPO_ROOT / "workflows"):
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in (".md", ".yaml", ".yml", ".js"):
                continue
            rel = path.relative_to(REPO_ROOT).as_posix()
            raw = path.read_text(encoding="utf-8")
            if path.suffix.lower() == ".js":
                assembled = assemble_js_text(
                    raw,
                    path=path,
                    capabilities=everflow_caps,
                    runtime_flags={"batch4_connectors": True},
                )
            else:
                assembled = assemble_markdown_text(
                    raw,
                    path=path,
                    capabilities=everflow_caps,
                    runtime_flags={"batch4_connectors": True},
                )
            checked += 1
            violations.extend(scan_text_for_legacy_calls(assembled, rel_posix=f"[b4]{rel}"))
    assert checked >= 50
    assert not violations, (
        f"Found {len(violations)} legacy call(s) in Batch 4 assembled skills/agents/workflows:\n"
        + "\n".join(violations[:40])
    )


def test_exemptions_never_include_skills_docs_agents_workflows_or_broad_script_dirs() -> None:
    """Guarantee zero skill Markdown/YAML, agent definitions, JS workflows, or broad script directories are exempted."""
    assert _INFRA_EXEMPT_PREFIXES == ("plugins/dalton_data/",), (
        f"Broad directory prefixes must not be exempted: {_INFRA_EXEMPT_PREFIXES}"
    )
    assert "scripts/dalton/check_bridge.sh" not in _INFRA_EXEMPT_FILES
    for rel in _INFRA_EXEMPT_FILES:
        assert not (
            rel.startswith("plugins/dalton/skills/")
            and rel.endswith((".md", ".yaml", ".yml"))
        ), f"Skill doc must not be exempted: {rel}"
        assert not rel.startswith("plugins/dalton/agents/"), (
            f"Agent prompt must not be exempted: {rel}"
        )
        assert not rel.startswith("workflows/"), f"Workflow must not be exempted: {rel}"


def test_check_bridge_sh_is_cutover_state_aware_for_discord_only() -> None:
    """`scripts/dalton/check_bridge.sh` must resolve cutover state via `resolve_connector_cutover_state`,
    verify controlled Discord reading, reject migrated MCP routes (`bridge_mcp_discord_only`),
    and reject both legacy ingest endpoints (`route_migrated`, HTTP 410) under `b4_discord_only`."""
    src = (REPO_ROOT / "scripts/dalton/check_bridge.sh").read_text(encoding="utf-8")
    assert "resolve_connector_cutover_state" in src
    assert "B4_DISCORD_ONLY" in src
    assert "bridge_mcp_discord_only" in src
    assert "route_migrated" in src
    assert "list_messages" in src
    assert "/wiki/ingest" in src
    assert "/sales-notes/ingest" in src
    assert '"/mcp/alphaengine"' in src
    assert '"/mcp/estimates"' in src
    assert 'set(tools.keys()) == {"research"}' in src


def test_branch_compat_weekly_scripts_parse_full_ast_and_catch_aliases_and_syntax_errors() -> None:
    """All weekly plan scripts (including `mark_weekly.py`) must be branch-compat only (never whole-file
    exempt), parse cleanly via full-source AST, catch injected import aliases outside `# b3b_steady-compat`,
    and treat Python SyntaxError as a hard guard failure."""
    weekly_scripts = (
        "plugins/dalton/skills/dalton-china-consumer-weekly/scripts/china_consumer_weekly.py",
        "plugins/dalton/skills/dalton-global-consumer-weekly/scripts/global_consumer_weekly.py",
        "plugins/dalton/skills/dalton-humanoid-robot-weekly/scripts/humanoid_robot_weekly.py",
        "plugins/dalton/skills/dalton-mark-weekly-newenergy/scripts/mark_weekly.py",
        "plugins/dalton/skills/dalton-mark-weekly-newenergy/scripts/rd_transport.py",
        "plugins/dalton/skills/dalton-richard-coverage-weekly/scripts/richard_cov_transport.py",
        "plugins/dalton/skills/dalton-stock-move/scripts/cn_price_fallback.py",
        "plugins/dalton/skills/dalton-tob-industry-weekly/scripts/tob_industry_weekly.py",
    )
    for rel in weekly_scripts:
        assert rel not in _INFRA_EXEMPT_FILES, f"{rel} must not be whole-file exempted"
        assert rel in _BRANCH_COMPAT_FILES, f"{rel} must be in _BRANCH_COMPAT_FILES"
        raw = (REPO_ROOT / rel).read_text(encoding="utf-8")
        # 1. Clean unmodified file parses & passes with zero violations
        compat_lines = _collect_b3b_compat_lines(raw)
        clean_hits = scan_text_for_legacy_calls(
            _strip_b3b_compat_branches(raw),
            rel_posix=rel,
            ast_source_text=raw,
            ast_exempt_lines=compat_lines,
        )
        assert not clean_hits, f"Unexpected violations in clean {rel}: {clean_hits}"

        # 2. Injecting an aliased import + call outside `# b3b_steady-compat` MUST be caught by AST
        injected = raw + '\nimport tools.researchdata as _leaked_rd\n_leaked_rd.finance(route="estimates", ticker="NVDA")\n'
        injected_compat = _collect_b3b_compat_lines(injected)
        injected_hits = scan_text_for_legacy_calls(
            _strip_b3b_compat_branches(injected),
            rel_posix=rel,
            ast_source_text=injected,
            ast_exempt_lines=injected_compat,
        )
        assert any("legacy import" in h for h in injected_hits), (
            f"AST scanner missed injected import alias in {rel}: {injected_hits}"
        )
        assert any("_leaked_rd.finance" in h for h in injected_hits), (
            f"AST scanner missed injected aliased call in {rel}: {injected_hits}"
        )

    # 3. SyntaxError MUST fail loudly (never silently return [])
    syn_hits = scan_python_ast_for_legacy_calls("def broken(:\n    pass\n", rel_posix="synthetic/broken.py")
    assert syn_hits and any("SyntaxError" in h for h in syn_hits), (
        f"Expected SyntaxError violation, got {syn_hits}"
    )


def test_tool_guide_template_uses_batch4_connector_when_enabled() -> None:
    """`tool_guide.md.j2` must point to `dalton_market_regime` when `batch4_connectors_enabled` is True."""
    tpl = (
        REPO_ROOT
        / "src/harness/agent/prompts/templates/components/tool_guide.md.j2"
    ).read_text(encoding="utf-8")
    assert "batch4_connectors_enabled" in tpl
    assert "dalton_market_regime" in tpl
    assert "research_connectors_enabled" in tpl
    assert "market_regime_enabled" in tpl


def test_host_indirect_ai_finance_callback_uses_research_host_in_b4() -> None:
    """Structural guard: `_ai_finance_transport` and `ai_finance_access.py`
    must route AlphaEngine calls through `:8951/mcp/alphaengine` in B4 states rather than
    unconditionally calling `bridge.handle_tools_call`."""
    bridge_src = (REPO_ROOT / "scripts/dalton/researchdata_bridge.py").read_text(
        encoding="utf-8"
    )
    fn_match = re.search(
        r"def _ai_finance_transport\(.*?(?=\nasync def |\ndef |\nclass |\n_AI_FINANCE_)",
        bridge_src,
        re.DOTALL,
    )
    assert fn_match is not None, "_ai_finance_transport not found in researchdata_bridge.py"
    fn_body = fn_match.group(0)
    assert "/mcp/alphaengine" in fn_body
    assert "X-Dalton-Caller-Token" in fn_body
    assert "X-Dalton-Request-Timeout-Ms" in fn_body
    assert "b4_forwarding" in fn_body and "b4_discord_only" in fn_body

    access_src = (REPO_ROOT / "scripts/dalton/ai_finance_access.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(access_src)
    fn_names = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert "alphaengine_connector_params" in fn_names


def test_guard_detector_catches_direct_aliased_and_indirect_legacy_shapes() -> None:
    """Self-test ensuring regex + AST guard catches direct, aliased, indirect, endpoint, and route-dict forms."""
    samples = [
        'tools.researchdata.finance(route="estimates", ticker="NVDA")',
        'researchdata.research(route="alphaengine", operation="search_library", query="x")',
        'research(route="tmeet", operation="list_meetings")',
        'community(route="x-timeline", operation="tweets", handle="foo")',
        'url = os.getenv("DALTON_RESEARCHDATA_URL")',
        'endpoint = "http://host.docker.internal:8960/mcp"',
        'endpoint = "http://host.docker.internal:8960/wiki/ingest"',
        'payload = {"route": "cn-hk", "operation": "filings", "ticker": "00700"}',
        # Import aliases & indirect calls (Item 7)
        'from tools import researchdata as rd\nrd.finance(route="estimates", ticker="NVDA")\n',
        'import tools.researchdata as trd\ntrd.macro(route="market-regime", operation="snapshot")\n',
        'from tools.researchdata import research as legacy_r\nlegacy_r(route="alphaengine", query="x")\n',
        'import tools as t\nfn = getattr(t, "researchdata")\n',
        'fn = getattr(researchdata, "finance")\n',
        'import importlib\nm = importlib.import_module("tools.researchdata")\n',
        'm = __import__("tools.researchdata")\n',
        'req = {"server": "researchdata", "tool": "finance"}\n',
    ]
    for sample in samples:
        hits = scan_text_for_legacy_calls(sample, rel_posix="synthetic/sample.py")
        assert hits, f"Guard failed to detect legacy pattern: {sample!r}"


@pytest.mark.parametrize(
    "allowed",
    [
        'dalton_alphaengine.search_library(query="NVDA", limit=10)',
        'dalton_office.gcal(operation="list_events", query="NVDA")',
        'dalton_estimates.consensus(ticker="NVDA")',
        'dalton_cnhk.filings(ticker="00700", start="2026-01-01", end="2026-01-31")',
        'dalton_market_regime.snapshot()',
        'dalton_community.x_timeline(operation="tweets", handle="foo")',
        'dalton_discord_history.research(route="discord-history", operation="list_messages", channel_id="1")',
    ],
)
def test_guard_allows_migrated_batch4_calls(allowed: str) -> None:
    """Self-test ensuring migrated Batch 4 dedicated connector calls pass cleanly."""
    hits = scan_text_for_legacy_calls(allowed, rel_posix="synthetic/migrated.py")
    assert not hits, f"Unexpected guard false positive on {allowed}: {hits}"
