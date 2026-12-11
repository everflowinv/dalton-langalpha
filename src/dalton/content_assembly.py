"""Capability-aware conditional content assembly for Dalton skills, agents, and workflows (Standalone Core Batch 3).

Supports inline conditional markers with proper stack-based nesting and strict
validation so malformed or unclosed markers fail loudly with the file path:
- Markdown / text / YAML (`.md`, `.mdx`, `.txt`, `.yaml`, `.yml`):
  ``<!-- DALTON_CAP:<expr> -->...<!-- /DALTON_CAP -->``
  ``<!-- DALTON_CAP:<expr> -->...<!-- DALTON_CAP_ELSE -->...<!-- /DALTON_CAP -->``
- JavaScript (`.js`):
  ``/* DALTON_INCLUDE:_shared/<file>.js */`` (inlined recursively before capability pruning, confined to ``workflows/_shared/`` with cycle detection)
  ``/* DALTON_CAP:<expr> */.../* /DALTON_CAP */``
  ``/* DALTON_CAP:<expr> */.../* DALTON_CAP_ELSE */.../* /DALTON_CAP */``
- JSON (`.json`): keeps valid JSON on disk; applies structured capability pruning for
  ``workflows/topic-research/contract.json``, ``dalton-thesis-delta/contract.json``,
  ``dalton-sector-delta/contract.json``, and ``common.schema.json`` when optional
  capabilities are disabled, returning the exact original bytes when all referenced
  capabilities are enabled.

``<expr>`` evaluates against ``src.dalton.capabilities.effective_capabilities()``:
- ``cap``: capability enabled
- ``a,b``: all listed capabilities enabled (AND)
- ``a|b``: at least one listed capability enabled (OR)
- ``!cap``: capability disabled
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
from pathlib import Path
import re
from typing import Any

from src.dalton.capabilities import (
    CapabilityId,
    ConnectorCutoverState,
    effective_capabilities,
    is_research_source_enabled,
    resolve_connector_cutover_state,
)

logger = logging.getLogger(__name__)


class ContentAssemblyError(ValueError):
    """Raised when a conditional ``DALTON_CAP`` marker is malformed, unclosed, or invalid."""


_VALID_EXPR_CHARS_RE = re.compile(r"^[a-z0-9_,|!]+$")

_HTML_TOKEN_RE = re.compile(
    r"<!--\s*(?P<kind>/DALTON_CAP|DALTON_CAP_ELSE|DALTON_CAP:(?P<expr>.*?))\s*-->",
    re.DOTALL,
)
_JS_TOKEN_RE = re.compile(
    r"/\*\s*(?P<kind>/DALTON_CAP|DALTON_CAP_ELSE|DALTON_CAP:(?P<expr>.*?))\s*\*/",
    re.DOTALL,
)
_JS_INCLUDE_RE = re.compile(
    r"/\*\s*DALTON_INCLUDE:(?P<target>.*?)\s*\*/",
    re.DOTALL,
)

# Detect stray/malformed marker prefixes that failed to match a valid token
# (e.g., missing closing `-->` / `*/`, or wrong spacing/casing).
_STRAY_MARKER_RE = re.compile(r"(?:/?DALTON_CAP(?:_ELSE|:)?)", re.IGNORECASE)
_STRAY_INCLUDE_RE = re.compile(r"DALTON_INCLUDE", re.IGNORECASE)

_DEFAULT_WORKFLOWS_DIR = Path(__file__).resolve().parents[2] / "workflows"
_PLUGINS_DIR = Path(__file__).resolve().parents[2] / "plugins"

# Strip developer-only DALTON hook HTML comments from assembled markdown so they never reach the model.
_DALTON_HOOK_HTML_COMMENT_RE = re.compile(
    r"<!--\s*DALTON-" r"HOOK\([^)]*\)[\s\S]*?-->\n?"
)

_SKILL_PATH_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_/-])\.agents/skills/([a-z0-9_-]+)/([A-Za-z0-9_/-]+(?:\.[A-Za-z0-9_-]+)*)"
)

_ASSEMBLED_TEXT_EXTENSIONS: frozenset[str] = frozenset(
    {".md", ".mdx", ".txt", ".js", ".json", ".yaml", ".yml"}
)


def _is_artifact_comments_enabled() -> bool:
    from src.dalton.settings import is_artifact_publishing_enabled

    return bool(is_artifact_publishing_enabled())


_RUNTIME_SWITCH_EVALUATORS: dict[str, Any] = {
    "artifact_comments": _is_artifact_comments_enabled,
    "wechat_mp": lambda: is_research_source_enabled("wechat-mp"),
}

_ASSEMBLY_RUNTIME_FLAGS: frozenset[str] = frozenset({"research_all", "batch4_connectors"})

_VALID_CAPABILITY_VALUES: str = ", ".join(
    sorted(
        [
            *(c.value for c in CapabilityId),
            *_RUNTIME_SWITCH_EVALUATORS.keys(),
            *_ASSEMBLY_RUNTIME_FLAGS,
        ]
    )
)


def _format_loc(path: Path | str | None, text: str | None = None, pos: int | None = None) -> str:
    label = Path(path).as_posix() if path is not None else "<string>"
    if text is not None and pos is not None:
        line_no = text.count("\n", 0, pos) + 1
        return f"{label}:{line_no}"
    return label


def evaluate_capability_expr(
    expr: str,
    active_caps: frozenset[CapabilityId],
    *,
    path: Path | str | None = None,
    line_no: int | None = None,
    runtime_flags: Mapping[str, bool] | None = None,
) -> bool:
    """Validate and evaluate a capability expression against ``active_caps``.

    Raises :class:`ContentAssemblyError` (including file path) on empty,
    syntactically invalid, uppercase, or unknown capability names.
    """
    loc = Path(path).as_posix() if path is not None else "<string>"
    if line_no is not None:
        loc = f"{loc}:{line_no}"

    raw = expr.strip()
    if not raw:
        raise ContentAssemblyError(f"{loc}: empty DALTON_CAP expression")
    if not _VALID_EXPR_CHARS_RE.fullmatch(raw):
        raise ContentAssemblyError(
            f"{loc}: invalid DALTON_CAP expression {expr!r} "
            "(only lowercase [a-z0-9_], ',', '|', '!' are allowed)"
        )

    or_parts = raw.split("|")
    matched = False
    for or_part in or_parts:
        if not or_part:
            raise ContentAssemblyError(
                f"{loc}: invalid DALTON_CAP expression {expr!r} (empty OR operand)"
            )
        and_terms = or_part.split(",")
        all_ok = True
        for term in and_terms:
            if not term or term == "!":
                raise ContentAssemblyError(
                    f"{loc}: invalid DALTON_CAP expression {expr!r} (empty AND operand)"
                )
            negate = term.startswith("!")
            cap_name = term[1:] if negate else term
            if "!" in cap_name or not cap_name:
                raise ContentAssemblyError(
                    f"{loc}: invalid DALTON_CAP expression {expr!r} (misplaced '!')"
                )
            if cap_name in _RUNTIME_SWITCH_EVALUATORS:
                present = bool(_RUNTIME_SWITCH_EVALUATORS[cap_name]())
            elif cap_name == "batch4_connectors":
                present = _is_batch4_connectors_active(
                    active_caps,
                    runtime_flags=runtime_flags,
                )
            elif cap_name == "research_all":
                if runtime_flags is not None and "research_all" in runtime_flags:
                    present = bool(runtime_flags["research_all"])
                else:
                    # Static fallback when MCP tool discovery is unavailable:
                    # `dalton_research_all` is available when commercial research libraries are active
                    # (and absent in wiki-only standalone Core).
                    present = any(
                        c in active_caps
                        for c in (
                            CapabilityId.SALES_NOTES,
                            CapabilityId.TMTB,
                            CapabilityId.FUNDA_AI,
                        )
                    ) or bool(_primary_extra_internal_library_servers())
            else:
                try:
                    cap = CapabilityId(cap_name)
                except ValueError as exc:
                    raise ContentAssemblyError(
                        f"{loc}: unknown capability {cap_name!r} in DALTON_CAP expression {expr!r} "
                        f"(valid: {_VALID_CAPABILITY_VALUES})"
                    ) from exc
                if cap is CapabilityId.UPSTREAM_RESEARCH_SKILLS:
                    from src.dalton.capabilities import is_upstream_research_skills_enabled

                    present = is_upstream_research_skills_enabled(capabilities=active_caps)
                else:
                    present = cap in active_caps
            if negate:
                present = not present
            if not present:
                all_ok = False
        if all_ok:
            matched = True
    return matched


@dataclass
class _BlockFrame:
    parent_active: bool
    cond_true: bool
    in_else: bool
    open_line: int

    @property
    def active(self) -> bool:
        if not self.parent_active:
            return False
        return (not self.cond_true) if self.in_else else self.cond_true


def _check_stray_marker(chunk: str, chunk_start: int, full_text: str, path: Path | str | None) -> None:
    m = _STRAY_MARKER_RE.search(chunk)
    if m is not None:
        loc = _format_loc(path, full_text, chunk_start + m.start())
        snippet = chunk[max(0, m.start() - 8) : min(len(chunk), m.end() + 24)].strip()
        raise ContentAssemblyError(
            f"{loc}: malformed or unclosed DALTON_CAP marker near {snippet!r}"
        )


def _assemble_stacked(
    text: str,
    token_re: re.Pattern[str],
    active_caps: frozenset[CapabilityId],
    *,
    path: Path | str | None = None,
    runtime_flags: Mapping[str, bool] | None = None,
) -> str:
    if "DALTON_CAP" not in text and "dalton_cap" not in text.lower():
        return text

    out_parts: list[str] = []
    stack: list[_BlockFrame] = []
    cursor = 0

    for match in token_re.finditer(text):
        start, end = match.span()
        between = text[cursor:start]
        if between:
            _check_stray_marker(between, cursor, text, path)
            if not stack or stack[-1].active:
                out_parts.append(between)

        kind = match.group("kind")
        line_no = text.count("\n", 0, start) + 1
        loc = _format_loc(path, text, start)

        if kind == "/DALTON_CAP":
            if not stack:
                raise ContentAssemblyError(
                    f"{loc}: unexpected closing /DALTON_CAP without matching opening tag"
                )
            stack.pop()
        elif kind == "DALTON_CAP_ELSE":
            if not stack:
                raise ContentAssemblyError(
                    f"{loc}: unexpected DALTON_CAP_ELSE without matching opening tag"
                )
            if stack[-1].in_else:
                raise ContentAssemblyError(
                    f"{loc}: duplicate DALTON_CAP_ELSE for block opened at line {stack[-1].open_line}"
                )
            stack[-1].in_else = True
        else:
            expr = match.group("expr") or ""
            # Always validate every expression even inside an inactive outer branch.
            cond_true = evaluate_capability_expr(
                expr,
                active_caps,
                path=path,
                line_no=line_no,
                runtime_flags=runtime_flags,
            )
            parent_active = stack[-1].active if stack else True
            stack.append(
                _BlockFrame(
                    parent_active=parent_active,
                    cond_true=cond_true,
                    in_else=False,
                    open_line=line_no,
                )
            )
        cursor = end

    tail = text[cursor:]
    if tail:
        _check_stray_marker(tail, cursor, text, path)
        if not stack or stack[-1].active:
            out_parts.append(tail)

    if stack:
        unclosed = stack[-1]
        label = Path(path).as_posix() if path is not None else "<string>"
        raise ContentAssemblyError(
            f"{label}:{unclosed.open_line}: unclosed DALTON_CAP block (missing closing /DALTON_CAP)"
        )

    return "".join(out_parts)


_PROPRIETARY_RESEARCH_CAPS: tuple[CapabilityId, ...] = (
    CapabilityId.RESEARCHDATA_BRIDGE,
    CapabilityId.ALPHAENGINE,
    CapabilityId.GUIDEPOINT,
    CapabilityId.SALES_NOTES,
    CapabilityId.TMTB,
    CapabilityId.FUNDA_AI,
)


_LANGALPHA_DOC_DRIVE_BULLET_RE = re.compile(
    r"^- \*\*The Drive\*\*,[^\n]*\.agents/skills/langalpha-doc/references/drive\.md`\.\n?",
    re.MULTILINE,
)
_LANGALPHA_DOC_BROKERAGES_SECTION_RE = re.compile(
    r"\n## Brokerages\n.*?(?=\n## )",
    re.DOTALL,
)


def _assemble_langalpha_doc_markdown(text: str, path_str: str) -> str:
    """Prune Dalton-disabled feature guidance from ``langalpha-doc`` skill pages at assembly time."""
    if "langalpha-doc/" not in path_str:
        return text

    from src.config.features import system_flag
    from src.dalton.settings import is_computer_cli_tokens_enabled

    cli_tokens_enabled = is_computer_cli_tokens_enabled()
    drive_enabled = bool(system_flag("drive").enabled)
    scratchpad_enabled = bool(system_flag("scratchpad").enabled)

    out = text
    if path_str.endswith("langalpha-doc/SKILL.md"):
        out = out.replace(
            "MCP servers, brokerages or plugins",
            "MCP servers or plugins",
        )
        out = out.replace(
            "MCP server, brokerage connection or plugin",
            "MCP server or plugin",
        )
        if not drive_enabled:
            out = _LANGALPHA_DOC_DRIVE_BULLET_RE.sub("", out)
        return out

    if path_str.endswith("langalpha-doc/references/skills.md"):
        if not cli_tokens_enabled:
            out = out.replace(
                "Two steps add a skill: put its folder at `.agents/skills/<name>/`, "
                "then run `la skills save <name>`. The folder comes one of three ways:",
                "Put the skill folder at `.agents/skills/<name>/`. "
                "The folder comes one of three ways:",
            )
            out = out.replace(
                "removed by the next save, the command's included.",
                "removed by the next save.",
            )
            out = out.replace(
                "- Run `la skills save <name>` after you add a skill and after every change "
                "to one, `npx skills update` included, once for each skill. It prints "
                "`Saved <name>`, `<name> is already saved as it stands`, or "
                "`Not saved: <reason>` with a non-zero exit; fix what the reason names "
                "and run it again.\n",
                "",
            )
            out = out.replace(
                "- Saves also run without the command: when a turn completes, when the "
                "computer next starts, and when the user changes this workspace's skills. "
                "Such a save refuses a folder without a message, so the command is how "
                "you know a skill was saved.",
                "- Saves run automatically when a turn completes, when the computer next "
                "starts, and when the user changes this workspace's skills. Such a save "
                "refuses a folder without a message, so check the rules above before finishing.",
            )
        return out

    if path_str.endswith("langalpha-doc/references/plugins.md"):
        out = out.replace(
            "# MCP Servers, Brokerages, Secrets and Plugins",
            "# MCP Servers, Secrets and Plugins",
        )
        out = out.replace(
            "Packages, Brokerages, Connectors, Skills and Secrets",
            "Packages, Connectors, Skills and Secrets",
        )
        out = out.replace(
            ", tool settings or order approvals.",
            " or tool settings.",
        )
        out = _LANGALPHA_DOC_BROKERAGES_SECTION_RE.sub("", out)
        return out

    if path_str.endswith("langalpha-doc/references/drive.md"):
        if not drive_enabled:
            # Keep only the Dalton admin-enablement intro; omit operational Drive & `la drive` CLI sections.
            if "\n## What it is\n" in out:
                out = out.split("\n## What it is\n", 1)[0].rstrip() + "\n"
            return out
        if not cli_tokens_enabled:
            out = out.replace(
                "| A machine the user brought | yes | refused; use `la drive` |",
                "| A machine the user brought | yes | refused |",
            )
            out = out.replace(
                '- The same on any computer: `la drive put task/model.xlsx models/model.xlsx`, '
                'or a folder: `la drive put task/data datasets/q3` sends every file under it. '
                '`la drive` takes paths as they sit inside `personal/`. Add `--note "why"` to '
                "record the reason in the file's history. If `put` is interrupted, run the same "
                "command again; it continues from what the Drive already holds.\n",
                "",
            )
            out = out.replace(
                " `la drive usage` shows what the Drive counts against its allowance. "
                "Only the user clears earlier versions: `la drive history clear` is refused from a computer.",
                " Only the user clears earlier versions.",
            )
            out = out.replace(
                " Where Bash does not reach the Drive, copy it out with "
                "`la drive get models/model.xlsx -o task/model.xlsx`; run it again "
                "to continue an interrupted download.",
                "",
            )
            out = out.replace(
                " `la drive history <path>` says what a file keeps.",
                "",
            )
            out = out.replace(
                "- `la drive history <path>` lists a file's versions; "
                "`la drive restore <path> --rev N` makes an older one current, as a new version.\n",
                "",
            )
            out = out.replace(
                "Use `mv` and `rm` where Bash reaches the Drive, else "
                "`la drive mv <from> <to>` and `la drive rm <path>`.",
                "Use `mv` and `rm` where Bash reaches the Drive.",
            )
            out = out.replace(
                ": `la drive trash` lists it and `la drive trash restore <id>` puts an item back",
                "",
            )
        return out

    if path_str.endswith("langalpha-doc/references/files.md"):
        if not scratchpad_enabled:
            out = out.replace(
                ".agents/scratchpad/<thread>/        a thread's temporary files and "
                "checkpoint notes; deleted when the thread is archived\n",
                "",
            )
            out = out.replace(
                "(`threads/`, `transcripts/`, `large_tool_results/`, `scratchpad/`)",
                "(`threads/`, `transcripts/`, `large_tool_results/`)",
            )
        return out

    if path_str.endswith("langalpha-doc/references/history.md"):
        if not scratchpad_enabled:
            out = out.replace(
                "`.agents/large_tool_results/`, `.agents/scratchpad/` and `.agents/tmp/`",
                "`.agents/large_tool_results/` and `.agents/tmp/`",
            )
        return out

    return out


def _is_builtin_skill_path(path: Path | str | None) -> bool:
    """Return True only for built-in (shipped plugin) skill files, never user content."""
    if path is None:
        return False
    p = Path(path)
    if p.is_absolute():
        try:
            rel = p.resolve().relative_to(_PLUGINS_DIR.resolve())
        except ValueError:
            return False
        return len(rel.parts) >= 3 and rel.parts[1] == "skills"
    parts = p.parts
    return (len(parts) >= 4 and parts[0] == "plugins" and parts[2] == "skills") or (
        len(parts) >= 3 and parts[0] == "skills"
    )


def _rewrite_superseded_skill_paths(text: str, path: Path | str | None) -> str:
    """Redirect `.agents/skills/<superseded>/...` pointers in built-in skills to Dalton replacements.

    Only built-in skill files are rewritten; user-uploaded skills and user subagent
    prompts stay verbatim. Sub-files mapped via ``SUPERSEDED_UPSTREAM_FILE_REPLACEMENTS``
    point at their Dalton equivalent, falling back to ``SKILL.md`` only when no target
    sub-file exists.
    """
    if not _is_builtin_skill_path(path) or ".agents/skills/" not in text:
        return text
    from harness.agent.middleware.skills.dalton_registry import (
        DALTON_SKILLS_DIR,
        SUPERSEDED_UPSTREAM_FILE_REPLACEMENTS,
        SUPERSEDED_UPSTREAM_REPLACEMENTS,
    )

    def _replace(match: re.Match[str]) -> str:
        skill_name, rel_path = match.group(1), match.group(2)
        replacement = SUPERSEDED_UPSTREAM_REPLACEMENTS.get(skill_name)
        if replacement is None:
            return match.group(0)
        target_rel = SUPERSEDED_UPSTREAM_FILE_REPLACEMENTS.get((skill_name, rel_path), rel_path)
        if (DALTON_SKILLS_DIR / replacement / target_rel).is_file():
            return f".agents/skills/{replacement}/{target_rel}"
        return f".agents/skills/{replacement}/SKILL.md"

    return _SKILL_PATH_REF_RE.sub(_replace, text)


def assemble_markdown_text(
    text: str,
    *,
    path: Path | str | None = None,
    capabilities: frozenset[CapabilityId] | None = None,
    runtime_flags: Mapping[str, bool] | None = None,
) -> str:
    """Assemble Markdown/text content with ``<!-- DALTON_CAP:... -->`` blocks."""
    active_caps = effective_capabilities() if capabilities is None else capabilities
    out = _assemble_stacked(
        text,
        _HTML_TOKEN_RE,
        active_caps,
        path=path,
        runtime_flags=runtime_flags,
    )
    if "<!--" in out:
        out = _DALTON_HOOK_HTML_COMMENT_RE.sub("", out)
    if path is not None:
        out = _assemble_langalpha_doc_markdown(out, Path(path).as_posix())
    out = _rewrite_superseded_skill_paths(out, path)
    if not any(cap in active_caps for cap in _PROPRIETARY_RESEARCH_CAPS) and not (
        runtime_flags or {}
    ).get("research_all"):
        if "、内部研究库与卖方增量" in out:
            out = out.replace("、内部研究库与卖方增量", "、公开市场新闻与卖方动态")
        if "以行业名与成员公司名检索内部研究库" in out:
            out = out.replace(
                "以行业名与成员公司名检索内部研究库",
                "以行业名与成员公司名检索行业公开资讯与增量资料",
            )
        if "searches the fund research library, wiki, SEC and market data" in out:
            out = out.replace(
                "searches the fund research library, wiki, SEC and market data",
                "searches SEC filings, public sources and market data",
            )
    return out


def _resolve_workflows_root(path: Path | str | None) -> Path:
    """Resolve the ``workflows/`` root directory for JS ``DALTON_INCLUDE`` targets."""
    if path is not None:
        p = Path(path)
        candidates = (p.resolve(),) if p.is_absolute() or p.exists() else (p,)
        for cand in candidates:
            for parent in cand.parents:
                if (parent / "_shared").is_dir() or parent.name == "workflows":
                    return parent
    return _DEFAULT_WORKFLOWS_DIR


def _check_stray_include(
    chunk: str, chunk_start: int, full_text: str, path: Path | str | None
) -> None:
    m = _STRAY_INCLUDE_RE.search(chunk)
    if m is not None:
        loc = _format_loc(path, full_text, chunk_start + m.start())
        snippet = chunk[max(0, m.start() - 8) : min(len(chunk), m.end() + 24)].strip()
        raise ContentAssemblyError(
            f"{loc}: malformed or unclosed DALTON_INCLUDE marker near {snippet!r}"
        )


def _expand_js_includes(
    text: str,
    *,
    path: Path | str | None = None,
    workflows_root: Path | None = None,
    _stack: tuple[Path, ...] = (),
) -> str:
    """Recursively inline ``/* DALTON_INCLUDE:_shared/*.js */`` fragments before capability pruning."""
    if "DALTON_INCLUDE" not in text and "dalton_include" not in text.lower():
        return text

    wf_root = (workflows_root or _resolve_workflows_root(path)).resolve()
    shared_root = (wf_root / "_shared").resolve()
    current_stack = _stack
    if not current_stack and path is not None:
        p = Path(path)
        if p.exists():
            current_stack = (p.resolve(),)

    out_parts: list[str] = []
    cursor = 0
    for match in _JS_INCLUDE_RE.finditer(text):
        start, end = match.span()
        between = text[cursor:start]
        if between:
            _check_stray_include(between, cursor, text, path)
            out_parts.append(between)

        loc = _format_loc(path, text, start)
        target = (match.group("target") or "").strip()
        if (
            not target
            or "\\" in target
            or "\x00" in target
            or target.startswith("/")
            or ".." in Path(target).parts
            or not target.startswith("_shared/")
            or not target.endswith(".js")
        ):
            raise ContentAssemblyError(
                f"{loc}: invalid DALTON_INCLUDE target {target!r} "
                "(must be a relative path under _shared/*.js)"
            )
        inc_path = (wf_root / target).resolve()
        if not inc_path.is_relative_to(shared_root) or inc_path.suffix.lower() != ".js":
            raise ContentAssemblyError(
                f"{loc}: DALTON_INCLUDE target escapes workflows/_shared/: {target!r}"
            )
        if not inc_path.is_file():
            raise ContentAssemblyError(
                f"{loc}: DALTON_INCLUDE target not found: {target!r} ({inc_path})"
            )
        if inc_path in current_stack:
            chain = " -> ".join(p.name for p in (*current_stack, inc_path))
            raise ContentAssemblyError(
                f"{loc}: circular DALTON_INCLUDE detected ({chain})"
            )

        raw_inc = inc_path.read_text(encoding="utf-8")
        expanded_inc = _expand_js_includes(
            raw_inc,
            path=inc_path,
            workflows_root=wf_root,
            _stack=(*current_stack, inc_path),
        )
        out_parts.append(expanded_inc)
        cursor = end

    tail = text[cursor:]
    if tail:
        _check_stray_include(tail, cursor, text, path)
        out_parts.append(tail)

    return "".join(out_parts)


def assemble_js_text(
    text: str,
    *,
    path: Path | str | None = None,
    capabilities: frozenset[CapabilityId] | None = None,
    runtime_flags: Mapping[str, bool] | None = None,
) -> str:
    """Assemble JavaScript workflow content: expand ``DALTON_INCLUDE`` then prune ``DALTON_CAP``."""
    active_caps = effective_capabilities() if capabilities is None else capabilities
    expanded = _expand_js_includes(text, path=path)
    return _assemble_stacked(
        expanded,
        _JS_TOKEN_RE,
        active_caps,
        path=path,
        runtime_flags=runtime_flags,
    )


def assemble_json_text(
    text: str,
    *,
    path: Path | str | None = None,
    capabilities: frozenset[CapabilityId] | None = None,
) -> str:
    """Apply structured capability pruning to known JSON contracts/schemas.

    Returns ``text`` verbatim when all referenced capabilities are active so
    Everflow formatting and byte snapshots stay unchanged.
    """
    active_caps = effective_capabilities() if capabilities is None else capabilities
    path_str = Path(path).as_posix() if path is not None else ""

    if path_str.endswith("workflows/topic-research/contract.json") or (
        '"name": "topic-research"' in text and "guidepoint.md" in text
    ):
        internal_on = any(
            cap in active_caps
            for cap in (
                CapabilityId.COMPANY_WIKI,
                CapabilityId.SALES_NOTES,
                CapabilityId.TMTB,
                CapabilityId.FUNDA_AI,
            )
        )
        gp_on = CapabilityId.GUIDEPOINT in active_caps
        if internal_on and gp_on:
            return text
        doc: dict[str, Any] = json.loads(text)
        for stage in doc.get("stages") or []:
            if not isinstance(stage, dict) or not isinstance(stage.get("artifacts"), list):
                continue
            filtered = []
            for art in stage["artifacts"]:
                art_path = str((art or {}).get("path") or "") if isinstance(art, dict) else ""
                if not internal_on and art_path.endswith("/internal-memory.md"):
                    continue
                if not gp_on and art_path.endswith("/guidepoint.md"):
                    continue
                filtered.append(art)
            stage["artifacts"] = filtered
        return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"

    if path_str.endswith("dalton-thesis-delta/contract.json") or path_str.endswith(
        "dalton-sector-delta/contract.json"
    ):
        if path_str.endswith("dalton-sector-delta/contract.json"):
            sector_sources_on = any(
                cap in active_caps
                for cap in (
                    CapabilityId.SALES_NOTES,
                    CapabilityId.TMTB,
                    CapabilityId.FUNDA_AI,
                    CapabilityId.GUIDEPOINT,
                )
            )
            if sector_sources_on:
                return text
        elif CapabilityId.RESEARCHDATA_BRIDGE in active_caps:
            return text
        doc = json.loads(text)
        if path_str.endswith("dalton-thesis-delta/contract.json"):
            doc["description"] = (
                "thesis 增量跟踪的完成契约（公开数据源模式）：事件五词 verdict（必带 payoff_assessment）；"
                "存在实质增量时产出增量笔记并更新受影响知识文档，无实质变化时无笔记为合法结果。"
            )
        else:
            doc["description"] = (
                "行业资料增量跟踪的完成契约（公开数据源模式）：行业五词 verdict；"
                "存在实质增量时产出行业增量笔记并更新受影响行业知识文档，无实质变化时无笔记为合法结果。"
            )
        material_artifacts: list[dict[str, Any]] = []
        for stage in doc.get("stages") or []:
            if not isinstance(stage, dict) or not isinstance(stage.get("artifacts"), list):
                continue
            for art in stage["artifacts"]:
                art_path = str((art or {}).get("path") or "") if isinstance(art, dict) else ""
                if art_path in ("research/tracker/last_run.json", "research/tracker/updates.log"):
                    continue
                if isinstance(art, dict):
                    cleaned_art = dict(art)
                    cleaned_art.pop("requires_json", None)
                    material_artifacts.append(cleaned_art)
        doc["stages"] = [
            {
                "name": "增量核对（实质变化时在收尾契约强制核对增量笔记与知识文档）",
                "artifacts": [],
            }
        ]
        closing = doc.get("closing")
        if isinstance(closing, dict):
            closing = dict(closing)
            docs_any: list[str] = []
            for rule in closing.pop("knowledge_docs_if_json", None) or []:
                if isinstance(rule, dict):
                    docs_any.extend(str(d) for d in (rule.get("docs_any") or []) if d)
            material_req: dict[str, Any] = {}
            if material_artifacts:
                material_req["artifacts"] = material_artifacts
            if docs_any:
                material_req["docs_any"] = list(dict.fromkeys(docs_any))
            if material_req:
                closing["material_verdict_requires"] = material_req
            doc["closing"] = closing
        return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"

    if path_str.endswith("common.schema.json") or "AlphaEngine ASR 稿" in text:
        if CapabilityId.ALPHAENGINE in active_caps:
            return text
        updated = text.replace("，含 AlphaEngine ASR 稿", "").replace(
            "，包括 AlphaEngine ASR 稿", ""
        )
        # Validate JSON stays well-formed after string cleanup.
        json.loads(updated)
        return updated

    if path_str.endswith(".json") and (
        "/dalton-bullbear-tracker/config/" in path_str
        or path_str.startswith("dalton-bullbear-tracker/config/")
    ):
        bridge_on = CapabilityId.RESEARCHDATA_BRIDGE in active_caps
        ae_on = CapabilityId.ALPHAENGINE in active_caps
        doc = json.loads(text)
        if isinstance(doc, dict):
            sources = doc.get("sources")
            sources_copy = dict(sources) if isinstance(sources, dict) else {}
            changed = False
            if not bridge_on:
                sources_copy["alphaengine"] = False
                sources_copy["sec"] = False
                sources_copy["x"] = False
                doc["_dalton_cap_researchdata_bridge"] = False
                doc["_dalton_cap_alphaengine"] = False
                changed = True
            elif not ae_on:
                sources_copy["alphaengine"] = False
                doc["_dalton_cap_alphaengine"] = False
                changed = True

            # Internal library routes (`company-wiki`, `sales-notes`, `tmtb`, `funda-ai`)
            # run on dedicated split connectors independently of `researchdata_bridge`.
            disabled_internal_routes: list[str] = []
            effective_routes_count: int | None = None
            raw_routes = sources_copy.get("internal_routes")
            if isinstance(raw_routes, list):
                filtered_routes = [
                    r
                    for r in raw_routes
                    if is_research_source_enabled(str(r), capabilities=active_caps)
                ]
                effective_routes_count = len(filtered_routes)
                if len(filtered_routes) != len(raw_routes):
                    for r in raw_routes:
                        rs = str(r)
                        if (
                            not is_research_source_enabled(rs, capabilities=active_caps)
                            and rs not in disabled_internal_routes
                        ):
                            disabled_internal_routes.append(rs)
                    sources_copy["internal_routes"] = filtered_routes
                    changed = True
            top_routes = doc.get("internal_routes")
            if isinstance(top_routes, list):
                filtered_top = [
                    r
                    for r in top_routes
                    if is_research_source_enabled(str(r), capabilities=active_caps)
                ]
                if effective_routes_count is None:
                    effective_routes_count = len(filtered_top)
                if len(filtered_top) != len(top_routes):
                    for r in top_routes:
                        rs = str(r)
                        if (
                            not is_research_source_enabled(rs, capabilities=active_caps)
                            and rs not in disabled_internal_routes
                        ):
                            disabled_internal_routes.append(rs)
                    doc["internal_routes"] = filtered_top
                    changed = True
            has_any_internal_cap = any(
                cap in active_caps
                for cap in (
                    CapabilityId.COMPANY_WIKI,
                    CapabilityId.SALES_NOTES,
                    CapabilityId.TMTB,
                    CapabilityId.FUNDA_AI,
                )
            )
            if not has_any_internal_cap or effective_routes_count == 0:
                if sources_copy.get("internal") is not False:
                    sources_copy["internal"] = False
                    changed = True
            if disabled_internal_routes:
                doc["_dalton_cap_disabled_internal_routes"] = disabled_internal_routes
            if not changed:
                return text
            doc["sources"] = sources_copy
            return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"

    if path_str.endswith("/dalton-thesis-delta/config/default-thresholds.json") or (
        path_str == "dalton-thesis-delta/config/default-thresholds.json"
    ):
        bridge_on = CapabilityId.RESEARCHDATA_BRIDGE in active_caps
        ae_on = CapabilityId.ALPHAENGINE in active_caps
        all_internal_routes = ("company-wiki", "guidepoint", "funda-ai", "sales-notes", "tmtb")
        enabled_internal_routes = [
            r for r in all_internal_routes if is_research_source_enabled(r, capabilities=active_caps)
        ]
        all_internal_on = len(enabled_internal_routes) == len(all_internal_routes)
        if bridge_on and ae_on and all_internal_on:
            return text
        doc = json.loads(text)
        if isinstance(doc, dict):
            # Core-visible skill config must stay free of proprietary source names:
            # emit neutral `_skip_sellside_library` and an allowlist `_enabled_internal_routes`
            # (never listing disabled proprietary names).
            if not (bridge_on and ae_on):
                doc["_skip_sellside_library"] = True
            if not all_internal_on:
                doc["_enabled_internal_routes"] = enabled_internal_routes
            return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"

    return text


_DEDICATED_RESEARCH_SERVER_CAPS: dict[str, CapabilityId] = {
    "dalton_company_wiki": CapabilityId.COMPANY_WIKI,
    "dalton_sales_notes": CapabilityId.SALES_NOTES,
    "dalton_tmtb": CapabilityId.TMTB,
    "dalton_funda_ai": CapabilityId.FUNDA_AI,
}

_SERVER_REQUIRED_ANY_TOOLS: dict[str, frozenset[str]] = {
    "dalton_company_wiki": frozenset({"search", "list", "read"}),
    "dalton_sales_notes": frozenset({"search", "list", "read"}),
    "dalton_tmtb": frozenset({"search", "list", "read"}),
    "dalton_funda_ai": frozenset({"search", "list", "read"}),
    "dalton_bbg": frozenset({"list_series", "get_series"}),
    "dalton_research_all": frozenset({"search", "list", "read", "sales_mail"}),
    "dalton_guidepoint": frozenset({"search_library"}),
    "dalton_alphaengine": frozenset({"search_library", "get_document", "transcript"}),
    "dalton_office": frozenset({"tmeet", "gcal"}),
    "dalton_estimates": frozenset({"consensus"}),
    "dalton_cnhk": frozenset({"filings", "ask", "quote"}),
    "dalton_market_regime": frozenset({"snapshot", "us_topbottom", "crowding", "cn_leverage"}),
    "dalton_community": frozenset({"xueqiu", "employee", "last30days", "x_timeline"}),
    "dalton_discord_history": frozenset({"research"}),
    "researchdata": frozenset({"research"}),
}

_BATCH4_COMMERCIAL_SERVER_CAPS: dict[str, CapabilityId] = {
    "dalton_alphaengine": CapabilityId.ALPHAENGINE,
    "dalton_cnhk": CapabilityId.CN_HK,
    "dalton_estimates": CapabilityId.ESTIMATES,
    "dalton_community": CapabilityId.COMMUNITY_SOURCES,
}

_BATCH4_EVERFLOW_CAP_IDS: frozenset[CapabilityId] = frozenset(
    {
        CapabilityId.ALPHAENGINE,
        CapabilityId.CN_HK,
        CapabilityId.ESTIMATES,
        CapabilityId.COMMUNITY_SOURCES,
        CapabilityId.FUND_AUTOMATIONS,
        CapabilityId.RESEARCHDATA_BRIDGE,
    }
)


def _is_batch4_connectors_active(
    active_caps: frozenset[CapabilityId],
    *,
    discovered_servers: Mapping[str, Any] | Iterable[str] | None = None,
    runtime_flags: Mapping[str, bool] | None = None,
) -> bool:
    """Return True when Everflow Batch 4 cutover branch should be assembled.

    ``batch4_connectors`` selects the **cutover branch** (Batch 4 vs retired legacy
    bridge), while per-connector availability is narrowed individually by
    ``filter_capabilities_by_discovered_servers()`` (``alphaengine``, ``cn_hk``,
    ``estimates``, ``community_sources``). That way:
    - Partial B4 discovery (e.g. only ``dalton_alphaengine`` mounted) keeps B4 mode
      and renders gap notices for unmounted connectors instead of teaching unmounted
      Batch 4 calls.
    - Zero commercial connectors discovered under B4 never falls back to emitting
      retired legacy bridge calls.

    Precedence:
    1. Explicit ``runtime_flags["batch4_connectors"]`` override (when supplied).
    2. Deployment profile & unified cutover state (``resolve_connector_cutover_state()``)
       plus active Everflow capabilities:
       - ``core_split_public`` / ``b3b_steady`` / rollback / ``cutover_mode_conflict`` -> ``False``.
       - Core capability sets (no Everflow Batch 4 capability enabled) -> ``False``.
    """
    del discovered_servers
    if runtime_flags is not None and "batch4_connectors" in runtime_flags:
        return bool(runtime_flags["batch4_connectors"])
    try:
        state = resolve_connector_cutover_state()
    except ValueError:
        return False
    if state not in (
        ConnectorCutoverState.B4_FORWARDING,
        ConnectorCutoverState.B4_DISCORD_ONLY,
    ):
        return False
    return any(cap in active_caps for cap in _BATCH4_EVERFLOW_CAP_IDS)


def _discovered_server_usable(
    discovered_servers: Mapping[str, Any] | Iterable[str],
    server_name: str,
) -> bool:
    """Return True only when `server_name` is present, enabled, and exposes at least one usable tool."""
    if not isinstance(discovered_servers, Mapping):
        return False
    if server_name not in discovered_servers:
        return False
    entry = discovered_servers.get(server_name)
    if not isinstance(entry, Mapping):
        return False
    if entry.get("enabled") is False:
        return False
    tools_meta = entry.get("tools")
    if tools_meta is None:
        return False
    wanted = _SERVER_REQUIRED_ANY_TOOLS.get(server_name, frozenset())
    if isinstance(tools_meta, Mapping):
        names = {str(k) for k in tools_meta.keys() if k}
    elif isinstance(tools_meta, (list, tuple, set, frozenset)):
        names = {
            str(item if isinstance(item, str) else item.get("name") or "")
            for item in tools_meta
            if isinstance(item, (str, Mapping))
        }
        names.discard("")
    else:
        return False
    if not names:
        return False
    if wanted and not (names & wanted):
        return False
    return True


def filter_capabilities_by_discovered_servers(
    active_caps: frozenset[CapabilityId],
    discovered_servers: Mapping[str, Any] | Iterable[str],
) -> tuple[frozenset[CapabilityId], bool, bool]:
    """Narrow research/bridge capabilities to actually discovered usable MCP servers.

    Each dedicated connector capability (`company_wiki`, `sales_notes`, `tmtb`,
    `funda_ai`, `guidepoint`) is kept ONLY when that specific connector server is
    discovered as usable; discovering `dalton_research_all` alone never turns on
    individual connector capabilities (tracked separately via the `research_all`
    assembly flag).

    Returns ``(effective_caps, has_dedicated_research, has_legacy_bridge)``.
    """
    filtered = set(active_caps)
    has_legacy_bridge = (
        CapabilityId.RESEARCHDATA_BRIDGE in active_caps
        and _discovered_server_usable(discovered_servers, "researchdata")
    )
    if not has_legacy_bridge:
        filtered.discard(CapabilityId.RESEARCHDATA_BRIDGE)

    has_dedicated_research = False
    for srv_name, cap in _DEDICATED_RESEARCH_SERVER_CAPS.items():
        if cap not in active_caps:
            continue
        if _discovered_server_usable(discovered_servers, srv_name):
            has_dedicated_research = True
        else:
            filtered.discard(cap)

    if CapabilityId.GUIDEPOINT in active_caps:
        gp_usable = _discovered_server_usable(discovered_servers, "dalton_guidepoint")
        if not gp_usable:
            filtered.discard(CapabilityId.GUIDEPOINT)

    try:
        cutover_state = resolve_connector_cutover_state()
    except ValueError:
        cutover_state = ConnectorCutoverState.CUTOVER_MODE_CONFLICT

    if cutover_state in (
        ConnectorCutoverState.B4_FORWARDING,
        ConnectorCutoverState.B4_DISCORD_ONLY,
    ) and not has_legacy_bridge:
        for srv_name, cap in _BATCH4_COMMERCIAL_SERVER_CAPS.items():
            if cap in active_caps and not _discovered_server_usable(discovered_servers, srv_name):
                filtered.discard(cap)

    return frozenset(filtered), has_dedicated_research, has_legacy_bridge


def assemble_text(
    text: str,
    *,
    path: Path | str | None = None,
    capabilities: frozenset[CapabilityId] | None = None,
    discovered_servers: Mapping[str, Any] | Iterable[str] | None = None,
) -> str:
    """Assemble *text* according to file suffix, active capabilities, and discovered MCP servers."""
    base_caps = effective_capabilities() if capabilities is None else capabilities
    if discovered_servers is not None:
        effective_caps, _, _ = filter_capabilities_by_discovered_servers(
            base_caps,
            discovered_servers,
        )
        has_any_research_cap = any(
            cap in base_caps for cap in _DEDICATED_RESEARCH_SERVER_CAPS.values()
        ) or bool(_primary_extra_internal_library_servers())
        has_research_all = has_any_research_cap and _discovered_server_usable(
            discovered_servers, "dalton_research_all"
        )
        has_batch4 = _is_batch4_connectors_active(
            base_caps,
            discovered_servers=discovered_servers,
        )
        runtime_flags: dict[str, bool] | None = {
            "research_all": has_research_all,
            "batch4_connectors": has_batch4,
        }
    else:
        effective_caps = base_caps
        runtime_flags = None

    suffix = Path(path).suffix.lower() if path is not None else ".md"
    if suffix == ".js":
        return assemble_js_text(
            text,
            path=path,
            capabilities=effective_caps,
            runtime_flags=runtime_flags,
        )
    if suffix == ".json":
        return assemble_json_text(text, path=path, capabilities=effective_caps)
    return assemble_markdown_text(
        text,
        path=path,
        capabilities=effective_caps,
        runtime_flags=runtime_flags,
    )


def build_minimal_discovered_mcp_servers(
    mcp_registry: Any | None,
) -> tuple[dict[str, dict[str, Any]], str]:
    """Build minimal ``{server: {"enabled": True, "tools": [...]}}`` from server-side ``mcp_registry``.

    Returns ``(minimal_servers, discovery_status)`` where ``discovery_status`` is
    ``"ok"``, ``"unavailable"``, or ``"error"``. Servers without discovered tools
    are excluded so name-and-enabled-only configs never count as usable.
    """
    if mcp_registry is None:
        return {}, "unavailable"
    get_all_tools = getattr(mcp_registry, "get_all_tools", None)
    if not callable(get_all_tools):
        return {}, "unavailable"
    try:
        tools_by_server = get_all_tools()
    except Exception as exc:
        logger.warning(
            "Server-side MCP tool discovery failed for workflow launch; falling back to empty tool set: %s",
            exc,
        )
        return {}, "error"
    if not isinstance(tools_by_server, Mapping):
        return {}, "error"

    disabled_servers: set[str] = set()
    cfg = getattr(mcp_registry, "config", None)
    mcp_cfg = getattr(cfg, "mcp", None) if cfg is not None else None
    cfg_servers = getattr(mcp_cfg, "servers", None) if mcp_cfg is not None else None
    if isinstance(cfg_servers, Iterable) and not isinstance(cfg_servers, (str, bytes)):
        for srv in cfg_servers:
            srv_name = getattr(srv, "name", None)
            if isinstance(srv_name, str) and getattr(srv, "enabled", True) is False:
                disabled_servers.add(srv_name)

    minimal: dict[str, dict[str, Any]] = {}
    for srv_name, tools_list in tools_by_server.items():
        name_str = str(srv_name)
        if name_str in disabled_servers:
            continue
        tool_names: list[str] = []
        if isinstance(tools_list, Iterable) and not isinstance(tools_list, (str, bytes)):
            for item in tools_list:
                if isinstance(item, str):
                    tname = item.strip()
                elif isinstance(item, Mapping):
                    tname = str(item.get("name") or "").strip()
                else:
                    tname = str(getattr(item, "name", "") or "").strip()
                if tname:
                    tool_names.append(tname)
        unique_tools = sorted(set(tool_names))
        if unique_tools:
            minimal[name_str] = {"enabled": True, "tools": unique_tools}
    return minimal, "ok"


_OPTIONAL_INTERNAL_LIBRARY_SERVERS: frozenset[str] = frozenset({"dalton_wechat_mp"})


def _primary_extra_internal_library_servers() -> tuple[str, ...]:
    """Return enabled extra internal-library servers excluding optional supplemental ones."""
    from src.dalton.capabilities import extra_internal_library_servers

    return tuple(
        srv
        for srv in extra_internal_library_servers()
        if srv not in _OPTIONAL_INTERNAL_LIBRARY_SERVERS
    )


def decide_topic_research_internal_memory(
    discovered_servers: Mapping[str, Any],
    active_caps: frozenset[CapabilityId],
    *,
    discovery_status: str = "ok",
) -> dict[str, Any]:
    """Decide whether `topic-research` runs internal-memory retrieval from server-discovered tools."""
    active_direct_servers = [
        srv for srv, cap in _DEDICATED_RESEARCH_SERVER_CAPS.items() if cap in active_caps
    ]
    for extra_srv in _primary_extra_internal_library_servers():
        if extra_srv not in active_direct_servers:
            active_direct_servers.append(extra_srv)
    direct_ok = any(
        _discovered_server_usable(discovered_servers, srv) for srv in active_direct_servers
    )
    fed_ok = (
        bool(active_direct_servers)
        and not direct_ok
        and _discovered_server_usable(discovered_servers, "dalton_research_all")
    )
    if direct_ok:
        mode = "direct"
        run_internal = True
    elif fed_ok:
        mode = "federated"
        run_internal = True
    else:
        mode = "skip"
        run_internal = False
    return {
        "run": run_internal,
        "mode": mode,
        "discovery_status": discovery_status,
    }


def decide_topic_research_guidepoint(
    discovered_servers: Mapping[str, Any],
    active_caps: frozenset[CapabilityId],
    *,
    discovery_status: str = "ok",
) -> dict[str, Any]:
    """Decide whether `topic-research` runs the Guidepoint expert branch from server-discovered tools."""
    run_gp = (
        CapabilityId.GUIDEPOINT in active_caps
        and _discovered_server_usable(discovered_servers, "dalton_guidepoint")
    )
    return {
        "run": run_gp,
        "discovery_status": discovery_status,
    }


def _guidepoint_decision_mac(
    *,
    workflow: str = "topic-research",
    short_thread_id: str,
    run_id: str,
    run: bool,
    discovery_status: str,
) -> str:
    from src.dalton.settings import get_dalton_workflow_decision_hmac_key

    canonical = json.dumps(
        {
            "kind": "guidepoint",
            "workflow": str(workflow),
            "short_thread_id": short_thread_id,
            "run_id": run_id,
            "run": bool(run),
            "discovery_status": str(discovery_status),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    return hmac.new(
        get_dalton_workflow_decision_hmac_key(),
        canonical,
        hashlib.sha256,
    ).hexdigest()


def _internal_memory_decision_mac(
    *,
    workflow: str = "topic-research",
    short_thread_id: str,
    run_id: str,
    run: bool,
    mode: str,
    discovery_status: str,
) -> str:
    from src.dalton.settings import get_dalton_workflow_decision_hmac_key

    canonical = json.dumps(
        {
            "workflow": str(workflow),
            "short_thread_id": short_thread_id,
            "run_id": run_id,
            "run": bool(run),
            "mode": str(mode),
            "discovery_status": str(discovery_status),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    return hmac.new(
        get_dalton_workflow_decision_hmac_key(),
        canonical,
        hashlib.sha256,
    ).hexdigest()


def sign_topic_research_internal_memory_decision(
    params: dict[str, Any],
    *,
    short_thread_id: str,
    run_id: str,
    workflow_name: str = "topic-research",
) -> dict[str, Any]:
    """Bind server-computed `internal_memory_decision` and `guidepoint_decision` for
    `topic-research` to `(workflow, short_thread_id, run_id)` with an HMAC.

    For any non-`topic-research` workflow, strips both decision fields instead of
    signing them so caller-supplied fields can never receive a valid signature.
    """
    if not isinstance(params, dict):
        return params
    if workflow_name != "topic-research":
        if "internal_memory_decision" in params or "guidepoint_decision" in params:
            return {
                k: v
                for k, v in params.items()
                if k not in ("internal_memory_decision", "guidepoint_decision")
            }
        return params
    thread_key = str(short_thread_id or "").strip()
    run_key = str(run_id or "").strip()
    if not thread_key or not run_key:
        return params

    out = dict(params)
    changed = False

    decision = params.get("internal_memory_decision")
    if isinstance(decision, dict) and isinstance(decision.get("run"), bool):
        mode = str(decision.get("mode") or "")
        discovery_status = str(decision.get("discovery_status") or "")
        sig = _internal_memory_decision_mac(
            workflow="topic-research",
            short_thread_id=thread_key,
            run_id=run_key,
            run=decision["run"],
            mode=mode,
            discovery_status=discovery_status,
        )
        out["internal_memory_decision"] = {
            **decision,
            "workflow": "topic-research",
            "short_thread_id": thread_key,
            "run_id": run_key,
            "signature": sig,
        }
        changed = True

    gp_decision = params.get("guidepoint_decision")
    if isinstance(gp_decision, dict) and isinstance(gp_decision.get("run"), bool):
        gp_status = str(gp_decision.get("discovery_status") or "")
        gp_sig = _guidepoint_decision_mac(
            workflow="topic-research",
            short_thread_id=thread_key,
            run_id=run_key,
            run=gp_decision["run"],
            discovery_status=gp_status,
        )
        out["guidepoint_decision"] = {
            **gp_decision,
            "workflow": "topic-research",
            "short_thread_id": thread_key,
            "run_id": run_key,
            "signature": gp_sig,
        }
        changed = True

    return out if changed else params


def verify_topic_research_guidepoint_decision(
    decision: Any,
    *,
    short_thread_id: str | None,
    run_id: str | None,
    workflow_name: str = "topic-research",
) -> dict[str, Any] | None:
    """Verify a server-signed `guidepoint_decision` for `(workflow, short_thread_id, run_id)`."""
    if workflow_name != "topic-research" or not isinstance(decision, dict):
        return None
    run_val = decision.get("run")
    sig = decision.get("signature")
    if not isinstance(run_val, bool) or not isinstance(sig, str) or not sig:
        return None
    thread_key = str(short_thread_id or "").strip()
    run_key = str(run_id or "").strip()
    if not thread_key or not run_key:
        return None
    if (
        decision.get("workflow") != "topic-research"
        or decision.get("short_thread_id") != thread_key
        or decision.get("run_id") != run_key
    ):
        return None
    expected = _guidepoint_decision_mac(
        workflow="topic-research",
        short_thread_id=thread_key,
        run_id=run_key,
        run=run_val,
        discovery_status=str(decision.get("discovery_status") or ""),
    )
    if not hmac.compare_digest(sig, expected):
        return None
    return decision


def verify_topic_research_internal_memory_decision(
    decision: Any,
    *,
    short_thread_id: str | None,
    run_id: str | None,
    workflow_name: str = "topic-research",
) -> dict[str, Any] | None:
    """Verify a server-signed `internal_memory_decision` for `(workflow, short_thread_id, run_id)`.

    Returns the verified decision dict on success, or ``None`` if unsigned,
    forged, tampered, or bound to a different workflow/thread/run.
    """
    if workflow_name != "topic-research" or not isinstance(decision, dict):
        return None
    run_val = decision.get("run")
    sig = decision.get("signature")
    if not isinstance(run_val, bool) or not isinstance(sig, str) or not sig:
        return None
    thread_key = str(short_thread_id or "").strip()
    run_key = str(run_id or "").strip()
    if not thread_key or not run_key:
        return None
    if (
        decision.get("workflow") != "topic-research"
        or decision.get("short_thread_id") != thread_key
        or decision.get("run_id") != run_key
    ):
        return None
    expected = _internal_memory_decision_mac(
        workflow="topic-research",
        short_thread_id=thread_key,
        run_id=run_key,
        run=run_val,
        mode=str(decision.get("mode") or ""),
        discovery_status=str(decision.get("discovery_status") or ""),
    )
    if not hmac.compare_digest(sig, expected):
        return None
    return decision


async def resolve_launch_discovered_mcp_servers(
    backend: Any,
    workflow_name: str,
    params: dict[str, Any],
    *,
    mcp_registry: Any | None = None,
) -> dict[str, Any]:
    """Attach server-discovered MCP tools, internal-memory decision, and Guidepoint decision
    for `topic-research`.

    Always strips any caller-supplied `discovered_mcp_servers`, `mcp_servers`,
    `internal_memory_decision`, or `guidepoint_decision` across ALL workflows so
    callers can never smuggle or spoof a skip decision.
    """
    _ = backend
    if not isinstance(params, dict):
        return params

    cleaned = {
        k: v
        for k, v in params.items()
        if k
        not in (
            "discovered_mcp_servers",
            "mcp_servers",
            "internal_memory_decision",
            "guidepoint_decision",
        )
    }
    if workflow_name != "topic-research":
        return cleaned
    active_caps = effective_capabilities()

    minimal_servers, discovery_status = build_minimal_discovered_mcp_servers(mcp_registry)
    decision = decide_topic_research_internal_memory(
        minimal_servers,
        active_caps,
        discovery_status=discovery_status,
    )
    gp_decision = decide_topic_research_guidepoint(
        minimal_servers,
        active_caps,
        discovery_status=discovery_status,
    )
    if discovery_status != "ok" and (
        any(cap in active_caps for cap in _DEDICATED_RESEARCH_SERVER_CAPS.values())
        or CapabilityId.GUIDEPOINT in active_caps
    ):
        logger.warning(
            "topic-research MCP tool discovery %s; falling back to skipping unavailable discovery-gated branches",
            discovery_status,
        )
    return {
        **cleaned,
        "discovered_mcp_servers": minimal_servers,
        "internal_memory_decision": decision,
        "guidepoint_decision": gp_decision,
    }


def read_assembled_text(
    path: Path,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    discovered_servers: Mapping[str, Any] | Iterable[str] | None = None,
) -> str:
    """Read UTF-8 file *path* and assemble conditional capability fragments."""
    raw = path.read_text(encoding="utf-8")
    return assemble_text(
        raw,
        path=path,
        capabilities=capabilities,
        discovered_servers=discovered_servers,
    )


def assemble_file_bytes(
    path: Path,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    discovered_servers: Mapping[str, Any] | Iterable[str] | None = None,
) -> bytes:
    """Return capability-assembled bytes for *path* (raw bytes for non-text files)."""
    if path.suffix.lower() not in _ASSEMBLED_TEXT_EXTENSIONS:
        return path.read_bytes()
    try:
        raw = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return path.read_bytes()
    assembled = assemble_text(
        raw,
        path=path,
        capabilities=capabilities,
        discovered_servers=discovered_servers,
    )
    return assembled.encode("utf-8")


def sha256_assembled_file(
    path: Path,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    discovered_servers: Mapping[str, Any] | Iterable[str] | None = None,
) -> str:
    """SHA-256 hex digest of *path*'s capability-assembled bytes."""
    return hashlib.sha256(
        assemble_file_bytes(
            path,
            capabilities=capabilities,
            discovered_servers=discovered_servers,
        )
    ).hexdigest()
