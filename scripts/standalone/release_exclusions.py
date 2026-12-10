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
