"""Single source for Standalone Core release exclusions and leak-scan rules.

Read by:
- `scripts/standalone/package_release.sh` (runs this file; it prints one deny path per line),
- `scripts/standalone/verify_release_tarball.py` (tarball gate),
- `scripts/dalton/ops/check_core_release_package.py` (out-of-package export gate).

This file is itself in `RELEASE_DENY_PATHS`, so the scan terms below never ship in
a Core release.
"""

from __future__ import annotations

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
_EVERFLOW_ONLY_RE = re.compile(r"""^release:\s*["']?everflow_only["']?\s*(?:#.*)?$""", re.MULTILINE)


def trimmed_skill_names() -> tuple[str, ...]:
    """Names of the built-in skills whose SKILL.md declares ``release: everflow_only``."""
    names = []
    for skill_md in sorted((_REPO_ROOT / SKILLS_DIR).glob("*/SKILL.md")):
        match = _FRONTMATTER_RE.match(skill_md.read_text(encoding="utf-8"))
        if match and _EVERFLOW_ONLY_RE.search(match.group(1)):
            names.append(skill_md.parent.name)
    return tuple(names)


# Everflow-only and release-tooling paths (relative to the release root) that are
# removed from the export and must be absent from every Core release.
RELEASE_DENY_PATHS: tuple[str, ...] = (
    "plugins/dalton_data",
    *(SKILLS_DIR + name for name in trimmed_skill_names()),
    "scripts/dalton/researchdata_bridge.py",
    "scripts/dalton/research_runtime",
    "scripts/dalton/ops",
    "scripts/dalton/launchd",
    "scripts/dalton/data_assets/skills",
    "scripts/standalone/package_release.sh",
    "scripts/standalone/verify_release_tarball.py",
    "scripts/standalone/release_exclusions.py",
    "src/dalton/data_jobs/everflow_defaults.yaml",
    "web/.env.dalton",
    # `docs-site/astro.config.mjs` omits the Everflow sidebar section and Feishu guide
    # under Core, so stripping them keeps the Core release clean.
    "docs-site/src/content/docs/everflow",
    "docs-site/src/content/docs/explore/deliver-to-feishu.mdx",
    "docs-site/src/content/docs/explore/deliver-to-feishu.md",
)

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
# check_core_release_package.py). Written with `[-]` so this list does not match itself.
CORE_SOURCE_SCAN_DIRS: tuple[str, ...] = ("src/harness", "web/src")
CORE_SOURCE_SKILL_NAME_PATTERN: re.Pattern[str] = re.compile(r"richard[-]|mark[-]weekly", re.IGNORECASE)
# Known exceptions until the frontend reads report profiles and their display names
# from the backend instead of its own tables (planned next step).
CORE_SOURCE_SCAN_KNOWN_EXCEPTIONS: tuple[str, ...] = (
    "web/src/lib/dalton/industryReportRadar.ts",
    "web/src/lib/dalton/reportProfileUtils.ts",
    "web/src/locales/automation/en-US.json",
    "web/src/locales/automation/zh-CN.json",
)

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


def write_trimmed_skills(export_root: str) -> None:
    target = Path(export_root) / TRIMMED_SKILLS_FILE
    if target.parent.is_dir():
        target.write_text("".join(name + "\n" for name in trimmed_skill_names()), encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--write-trimmed-skills":
        write_trimmed_skills(sys.argv[2])
    else:
        print("\n".join(RELEASE_DENY_PATHS))
