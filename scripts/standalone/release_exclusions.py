"""Single source for Standalone Core release exclusions and leak-scan rules.

Read by:
- `scripts/standalone/package_release.sh` (runs this file on the exported tree; it prints one
  deny path per line and writes the package's trimmed-skill list),
- `scripts/standalone/verify_release_tarball.py` (tarball gate),
- `scripts/dalton/ops/check_core_release_package.py` (out-of-package export gate).

This file is itself in `RELEASE_DENY_PATHS`, so the scan terms below never ship in
a Core release.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import sys

_REPO_ROOT = Path(__file__).resolve().parents[2]

# Built-in skills live here. A skill whose SKILL.md frontmatter declares
# `release: everflow_only` ships only with Everflow: the Core package trims it,
# and its name goes to `TRIMMED_SKILLS_FILE` in the package, which the skill
# registry reads (`RELEASE_TRIMMED_FILE` in
# src/harness/agent/middleware/skills/dalton_registry.py).
SKILLS_DIR = "plugins/dalton/skills/"
TRIMMED_SKILLS_FILE = SKILLS_DIR + ".release_trimmed"
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*(?:\n|$)", re.DOTALL)
# Read without PyYAML: package_release.sh runs this file with a bare `python3`.
_EVERFLOW_ONLY_RE = re.compile(
    r"""^["']?release["']?:\s*["']?everflow_only["']?\s*(?:#.*)?$""", re.MULTILINE
)


def trimmed_skill_names(root: Path | str = _REPO_ROOT) -> tuple[str, ...]:
    """Names of the built-in skills under *root* whose SKILL.md declares ``release: everflow_only``."""
    names = []
    for skill_md in sorted((Path(root) / SKILLS_DIR).glob("*/SKILL.md")):
        match = _FRONTMATTER_RE.match(skill_md.read_text(encoding="utf-8"))
        if match and _EVERFLOW_ONLY_RE.search(match.group(1)):
            names.append(skill_md.parent.name)
    return tuple(names)


def packaged_trimmed_skill_names(export_root: Path | str) -> tuple[str, ...]:
    """Names in a package's ``TRIMMED_SKILLS_FILE`` (empty when the file is absent)."""
    target = Path(export_root) / TRIMMED_SKILLS_FILE
    if not target.is_file():
        return ()
    return tuple(line.strip() for line in target.read_text(encoding="utf-8").splitlines() if line.strip())


def release_deny_paths(skill_names: tuple[str, ...]) -> tuple[str, ...]:
    """The deny list with these trimmed skills; the other entries are fixed."""
    return (_DENY_PATHS[0], *(SKILLS_DIR + name for name in skill_names), *_DENY_PATHS[1:])


_REPORT_PROFILES_RE = re.compile(r"""^["']?report_profiles["']?:\s*\[([^\]]*)\]""", re.MULTILINE)


def core_source_skill_name_terms(
    skill_names: tuple[str, ...], root: Path | str | None = None
) -> tuple[str, ...]:
    """Case-insensitive names Core source must not contain: each trimmed skill without its
    `dalton-` prefix, the report profiles it declares (read under *root*), plus the owner
    prefixes of Everflow report profiles."""
    terms = [name.removeprefix("dalton-") for name in skill_names]
    for name in skill_names:
        skill_md = Path(root or _REPO_ROOT) / SKILLS_DIR / name / "SKILL.md"
        match = _FRONTMATTER_RE.match(skill_md.read_text(encoding="utf-8")) if skill_md.is_file() else None
        profiles = _REPORT_PROFILES_RE.search(match.group(1)) if match else None
        if profiles:
            terms += [p.strip().strip("\"'") for p in profiles.group(1).split(",") if p.strip()]
    return tuple(dict.fromkeys([*terms, "richard-", "mark-weekly"]))


# Everflow-only and release-tooling paths (relative to the release root) that are
# removed from the export and must be absent from every Core release. Trimmed
# skills go after the first entry (`release_deny_paths`).
_DENY_PATHS: tuple[str, ...] = (
    "plugins/dalton_data",
    "scripts/dalton/researchdata_bridge.py",
    "scripts/dalton/seed_asr_worker.py",
    "scripts/dalton/research_runtime",
    "scripts/dalton/ops",
    "scripts/dalton/launchd",
    "scripts/dalton/data_assets/skills",
    "scripts/standalone/package_release.sh",
    "scripts/standalone/verify_release_tarball.py",
    "scripts/standalone/release_exclusions.py",
    "web/.env.dalton",
    # `docs-site/astro.config.mjs` omits the Everflow sidebar section and Feishu guide
    # under Core, so stripping them keeps the Core release clean.
    "docs-site/src/content/docs/everflow",
    "docs-site/src/content/docs/explore/deliver-to-feishu.mdx",
    "docs-site/src/content/docs/explore/deliver-to-feishu.md",
)
# The deny list for this checkout. The packager uses the exported tree's own
# declarations instead (`__main__` below); the gates add the package's list.
RELEASE_DENY_PATHS: tuple[str, ...] = release_deny_paths(trimmed_skill_names())

# Case-insensitive proprietary terms scanned in migrated public sources and export targets.
PROPRIETARY_SCAN_TERMS: tuple[str, ...] = (
    "guidepoint",
    "alphaengine",
    "researchdata_bridge",
    "everflowinv",
    "Proprietary",
    "clapi.guidepoint.io",
    "auth0.guidepoint.com",
    "LegacyBridgeAlphaEngineProxy",
    "GuidepointTokenManager",
    "GuidepointOwnerLock",
    "com.dalton.guidepoint-mcp-proxy",
    # Everflow person-named tasks and skills; their declarations live in the deployment's plugins.
    "richard-",
    "mark-weekly",
)

# Commercial host classes/domains that must have zero hits across the whole export.
WHOLE_PACKAGE_FORBIDDEN_COMMERCIAL_TERMS: tuple[str, ...] = (
    "clapi.guidepoint.io",
    "auth0.guidepoint.com",
    "LegacyBridgeAlphaEngineProxy",
    "GuidepointTokenManager",
    "GuidepointOwnerLock",
    "AlphaEngineOwnerLock",
    "AlphaEngineConnector",
    "com.dalton.guidepoint-mcp-proxy",
)

# Regex rules for Everflow proprietary values (company domain, personal/Everflow home paths,
# Windows paths, Feishu/Discord long IDs) that must never ship in Standalone Core.
LEAK_REGEX_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("everflow_company_domain", re.compile(r"everflowinv", re.IGNORECASE)),
    ("personal_home_path", re.compile(r"/Users/richardlu", re.IGNORECASE)),
    ("everflow_home_path", re.compile(r"/Users/everflow", re.IGNORECASE)),
    (
        "windows_eve_path",
        re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[/\\]Eve(?![A-Za-z0-9_])", re.IGNORECASE),
    ),
    ("feishu_chat_id", re.compile(r"oc_[0-9a-f]{20,}", re.IGNORECASE)),
    ("feishu_user_id", re.compile(r"ou_[0-9a-f]{20,}", re.IGNORECASE)),
    ("discord_target_id", re.compile(r"(?:user|channel):[0-9]{15,}", re.IGNORECASE)),
)

# Core source trees (in the repo and in the export) that must not name Everflow-only
# skills or their report profiles. Test files are skipped (CI test-path rules in
# check_core_release_package.py). The names come from `core_source_skill_name_terms`.
CORE_SOURCE_SCAN_DIRS: tuple[str, ...] = ("src/harness", "web/src")
# Paths the scan skips; empty now that the app reads report profiles from the backend.
CORE_SOURCE_SCAN_KNOWN_EXCEPTIONS: tuple[str, ...] = ()

# File suffixes skipped by content scans.
BINARY_SUFFIXES: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".bmp",
        ".pdf",
        ".zip",
        ".gz",
        ".tgz",
        ".tar",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".eot",
        ".parquet",
        ".pyc",
        ".pyo",
        ".so",
        ".dylib",
        ".wasm",
    }
)


# Capabilities whose connectors/runtime never ship in Standalone Core (excluded via
# `_DENY_PATHS` above: `plugins/dalton_data`, `scripts/dalton/researchdata_bridge.py`,
# `scripts/dalton/research_runtime/extra_plugins/*`), plus the Everflow-only Batch 4
# cutover flag. Every other capability stays toggleable at runtime in Core.
EVERFLOW_ONLY_CAPABILITIES: frozenset[str] = frozenset(
    {
        "researchdata_bridge",
        "batch4_connectors",
        "cn_hk",
        "alphaengine",
        "guidepoint",
        "sales_notes",
        "tmtb",
        "funda_ai",
        "bbg",
        "estimates",
        "community_sources",
        "data_jobs",
        "wechat_mp",
    }
)

_PREFERRED_CONNECTORS_FLOW_RE = re.compile(
    r"^(?P<prefix>preferred_connectors:\s*)\[(?P<items>[^\]]*)\](?P<suffix>\s*(?:#.*)?)$",
    re.MULTILINE,
)
_PREFERRED_CONNECTORS_BLOCK_RE = re.compile(
    r"^(?P<header>preferred_connectors:\s*(?:#.*)?\n)(?P<items>(?:[ \t]+-[ \t]+[^\n]+\n?)+)",
    re.MULTILINE,
)

_HTML_CAP_TOKEN_RE = re.compile(
    r"<!--\s*(?P<kind>/DALTON_CAP|DALTON_CAP_ELSE|DALTON_CAP:(?P<expr>.*?))\s*-->",
    re.DOTALL,
)
_JS_CAP_TOKEN_RE = re.compile(
    r"/\*\s*(?P<kind>/DALTON_CAP|DALTON_CAP_ELSE|DALTON_CAP:(?P<expr>.*?))\s*\*/",
    re.DOTALL,
)


def _load_capability_expr():
    """Load the stdlib-only `DALTON_CAP` expression module without requiring `PYTHONPATH`."""
    mod_name = "_dalton_capability_expr"
    mod = sys.modules.get(mod_name)
    if mod is None:
        expr_path = _REPO_ROOT / "src" / "dalton" / "capability_expr.py"
        spec = importlib.util.spec_from_file_location(mod_name, expr_path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Failed to load {expr_path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
    return mod


def _is_frame_stack_emitting(stack: list[list[object]]) -> bool:
    for state, in_else, parent_emit in stack:
        if not parent_emit:
            return False
        if state == "false" and not in_else:
            return False
        if state == "true" and in_else:
            return False
    return True


def strip_everflow_blocks(
    text: str,
    *,
    is_js: bool = False,
    path: Path | str | None = None,
) -> str:
    """Resolve Everflow-only `DALTON_CAP` blocks for a Standalone Core export.

    Evaluates each block via `src/dalton/capability_expr.py` with
    `EVERFLOW_ONLY_CAPABILITIES` fixed to False and all other capabilities left
    symbolic for Core runtime assembly:
    - statically False -> drop THEN body, keep ELSE body, strip markers;
    - statically True -> keep THEN body, drop ELSE body, strip markers;
    - runtime-dependent -> keep markers (simplified to drop Everflow-only terms).
    """
    if "DALTON_CAP:" not in text:
        return text
    partial_eval = _load_capability_expr().partial_eval_capability_expr
    token_re = _JS_CAP_TOKEN_RE if is_js else _HTML_CAP_TOKEN_RE
    out: list[str] = []
    # Each stack item: [state ("true" | "false" | "keep"), in_else, parent_emitting]
    stack: list[list[object]] = []
    cursor = 0
    for m in token_re.finditer(text):
        start, end = m.span()
        emitting = _is_frame_stack_emitting(stack)
        if emitting and start > cursor:
            out.append(text[cursor:start])
        kind = m.group("kind")
        if kind == "/DALTON_CAP":
            if not stack:
                if emitting:
                    out.append(m.group(0))
            else:
                state, _in_else, parent_emit = stack.pop()
                if state == "keep" and parent_emit:
                    out.append(m.group(0))
        elif kind == "DALTON_CAP_ELSE":
            if stack:
                frame = stack[-1]
                frame[1] = True
                if frame[0] == "keep" and frame[2]:
                    out.append(m.group(0))
            elif emitting:
                out.append(m.group(0))
        else:
            expr = (m.group("expr") or "").strip()
            line_no = text.count("\n", 0, start) + 1
            res = partial_eval(
                expr,
                fixed_false=EVERFLOW_ONLY_CAPABILITIES,
                path=path,
                line_no=line_no,
            )
            if res is True:
                stack.append(["true", False, emitting])
            elif res is False:
                stack.append(["false", False, emitting])
            else:
                stack.append(["keep", False, emitting])
                if emitting:
                    if res == expr:
                        out.append(m.group(0))
                    elif is_js:
                        out.append(f"/* DALTON_CAP:{res} */")
                    else:
                        out.append(f"<!-- DALTON_CAP:{res} -->")
        cursor = end
    if _is_frame_stack_emitting(stack) and cursor < len(text):
        out.append(text[cursor:])
    return "".join(out)


def strip_everflow_agent_frontmatter(text: str, plugins_dir: Path) -> str:
    """Remove connectors without a shipped plugin directory under ``plugins_dir`` from YAML ``preferred_connectors``."""
    match = _FRONTMATTER_RE.match(text)
    if not match or "preferred_connectors:" not in match.group(1):
        return text
    front = match.group(1)

    def _has_plugin(raw_item: str) -> bool:
        name = raw_item.strip().strip("\"'")
        return bool(name) and (plugins_dir / name).is_dir()

    def _replace_flow(m: re.Match[str]) -> str:
        raw_items = [item.strip() for item in m.group("items").split(",") if item.strip()]
        kept = [item for item in raw_items if _has_plugin(item)]
        return f"{m.group('prefix')}[{', '.join(kept)}]{m.group('suffix')}"

    def _replace_block(m: re.Match[str]) -> str:
        kept_lines = [
            line
            for line in m.group("items").splitlines(keepends=True)
            if _has_plugin(line.split("-", 1)[1].split("#", 1)[0])
        ]
        if not kept_lines:
            return "preferred_connectors: []\n"
        return m.group("header") + "".join(kept_lines)

    new_front = _PREFERRED_CONNECTORS_FLOW_RE.sub(_replace_flow, front)
    new_front = _PREFERRED_CONNECTORS_BLOCK_RE.sub(_replace_block, new_front)
    if new_front == front:
        return text
    return text[: match.start(1)] + new_front + text[match.end(1) :]


def strip_everflow_blocks_in_export(plugins_root: Path | str) -> None:
    """Strip Everflow-only `DALTON_CAP` blocks and unshipped agent `preferred_connectors` across exported `plugins/` and `workflows/`."""
    plugins_dir = Path(plugins_root)
    if plugins_dir.is_dir():
        for doc_path in sorted(plugins_dir.rglob("*")):
            if not doc_path.is_file() or doc_path.suffix.lower() not in (".md", ".yaml", ".yml"):
                continue
            original = doc_path.read_text(encoding="utf-8", errors="replace")
            updated = original
            if doc_path.suffix.lower() == ".md" and doc_path.parent.name == "agents":
                updated = strip_everflow_agent_frontmatter(updated, plugins_dir)
            if "DALTON_CAP:" in updated:
                updated = strip_everflow_blocks(updated, is_js=False, path=doc_path)
            if updated != original:
                doc_path.write_text(updated, encoding="utf-8")

    workflows_dir = plugins_dir.parent / "workflows"
    if workflows_dir.is_dir():
        for js_path in sorted(workflows_dir.rglob("*.js")):
            if not js_path.is_file():
                continue
            original = js_path.read_text(encoding="utf-8", errors="replace")
            if "DALTON_CAP:" not in original:
                continue
            updated = strip_everflow_blocks(original, is_js=True, path=js_path)
            if updated != original:
                js_path.write_text(updated, encoding="utf-8")


def write_trimmed_skills(export_root: str) -> None:
    """Write the package's trimmed-skill list from the exported tree's own declarations.

    Run before the deny paths are removed: the declarations live in the skills it trims."""
    target = Path(export_root) / TRIMMED_SKILLS_FILE
    if target.parent.is_dir():
        names = trimmed_skill_names(export_root)
        target.write_text("".join(name + "\n" for name in names), encoding="utf-8")


if __name__ == "__main__":
    # `--write-trimmed-skills <export>`: write the package list. `<export>`: print the
    # deny list for that tree. No argument: the deny list for this checkout.
    if len(sys.argv) == 3 and sys.argv[1] == "--write-trimmed-skills":
        write_trimmed_skills(sys.argv[2])
    elif len(sys.argv) == 2:
        print("\n".join(release_deny_paths(trimmed_skill_names(sys.argv[1]))))
    else:
        print("\n".join(RELEASE_DENY_PATHS))
