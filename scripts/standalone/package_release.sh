#!/usr/bin/env bash
# Export a clean standalone-core release directory and/or tarball from a git ref
# using an explicit allowlist via `git archive` (never mutates the working tree).
#
# Usage:
#   bash scripts/standalone/package_release.sh --output /tmp/dalton-core-dist
#   bash scripts/standalone/package_release.sh --ref HEAD --tar /tmp/dalton-core.tar.gz
#   bash scripts/standalone/package_release.sh --ref HEAD --include-ci --output /tmp/dist --report /tmp/scan.txt
set -euo pipefail

export COPYFILE_DISABLE=1

TAR_VERSION_STR="$(tar --version 2>&1 || true)"
TAR_CREATE_FLAGS=()
TAR_EXTRACT_FLAGS=()
if [[ "$TAR_VERSION_STR" == *bsdtar* || "$TAR_VERSION_STR" == *libarchive* ]]; then
  TAR_CREATE_FLAGS=(--no-xattrs --no-mac-metadata --no-fflags)
  TAR_EXTRACT_FLAGS=(--no-xattrs --no-mac-metadata --no-fflags)
elif [[ "$TAR_VERSION_STR" == *"GNU tar"* ]]; then
  TAR_CREATE_FLAGS=(--no-xattrs)
  TAR_EXTRACT_FLAGS=(--no-xattrs)
fi

CALLER_PWD="$PWD"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
GIT_REF="HEAD"
OUTPUT_DIR=""
OUTPUT_SET=0
TAR_PATH=""
REPORT_PATH=""
INCLUDE_CI=0
STRICT_SCAN=1

usage() {
  cat <<'EOF'
Usage: scripts/standalone/package_release.sh [options]

Options:
  --repo <dir>        Git repository root to export from (default: this repo)
  --ref <git-ref>     Git commit/tag/branch to export from (default: HEAD)
  --output <dir>      Export clean release tree into this directory (created fresh)
  --tar <file.tar.gz> Write compressed release tarball to this path
  --report <file>     Also write the release verification report to this path
  --include-ci        Also export CI compose overlay & standalone test harness
                      (docker-compose.ci.yml, tests/fakes, tests/standalone)
  --strict-scan       Enforce out-of-package zero-leak check on exported artifact (enabled by default)
  -h, --help          Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo)
      REPO_ROOT="$2"
      shift 2
      ;;
    --ref)
      GIT_REF="$2"
      shift 2
      ;;
    --output)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: --output requires a directory path" >&2
        exit 2
      fi
      OUTPUT_DIR="$2"
      OUTPUT_SET=1
      shift 2
      ;;
    --output=*)
      OUTPUT_DIR="${1#--output=}"
      OUTPUT_SET=1
      shift
      ;;
    --tar)
      TAR_PATH="$2"
      shift 2
      ;;
    --report)
      REPORT_PATH="$2"
      shift 2
      ;;
    --include-ci)
      INCLUDE_CI=1
      shift
      ;;
    --strict-scan)
      STRICT_SCAN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ "$OUTPUT_SET" -eq 0 && -z "$TAR_PATH" ]]; then
  echo "ERROR: Provide at least one of --output <dir> or --tar <file.tar.gz>" >&2
  usage >&2
  exit 2
fi

OUTPUT_DIR_ABS=""
if [[ "$OUTPUT_SET" -eq 1 ]]; then
  OUTPUT_DIR_ABS="$(python3 - "$OUTPUT_DIR" "$CALLER_PWD" "$REPO_ROOT" "${HOME:-}" <<'PY'
import os
import sys
from pathlib import Path

raw_out, caller_pwd, repo_root, home_dir = sys.argv[1:5]
if not raw_out or not raw_out.strip():
    print("ERROR: --output must not be empty", file=sys.stderr)
    sys.exit(2)

raw_stripped = raw_out.strip()
if raw_stripped in (".", "./", "/"):
    print(f"ERROR: Refusing unsafe --output directory: {raw_out!r}", file=sys.stderr)
    sys.exit(2)

base_pwd = Path(caller_pwd).resolve()
candidate = Path(raw_stripped)
if not candidate.is_absolute():
    candidate = base_pwd / candidate
target = candidate.resolve(strict=False)

protected_roots = [Path("/"), base_pwd, Path(repo_root).resolve()]
if home_dir:
    protected_roots.append(Path(home_dir).resolve())

forbidden: set[Path] = set()
for root in protected_roots:
    forbidden.add(root)
    forbidden.update(root.parents)

if target in forbidden:
    print(
        f"ERROR: Refusing unsafe --output directory {str(target)!r} "
        "(cannot be '.', '/', repository root, $HOME, or any of their parent directories)",
        file=sys.stderr,
    )
    sys.exit(2)

if os.path.lexists(str(target)):
    print(
        f"ERROR: Output directory already exists: {str(target)!r} "
        "(refusing to overwrite existing path)",
        file=sys.stderr,
    )
    sys.exit(1)

print(str(target))
PY
)"
fi

cd "$REPO_ROOT"

if ! git rev-parse --verify "${GIT_REF}^{commit}" >/dev/null 2>&1; then
  echo "ERROR: Invalid git ref: ${GIT_REF}" >&2
  exit 1
fi

COMMIT_SHA="$(git rev-parse "${GIT_REF}^{commit}")"
SHORT_SHA="${COMMIT_SHA:0:9}"
RELEASE_TOP_DIR="dalton-core-${SHORT_SHA}"

# Explicit allowlist of paths required to build and run Standalone Core.
# Host-only Everflow runtime, ops, launchd, channel gateway, Everflow-only
# data-asset scripts/skills, and *.dalton.* deployment overlays are excluded
# by omission and post-extract stripping.
ALLOWLIST_REQUIRED=(
  "LICENSE"
  "README.md"
  "Makefile"
  "pyproject.toml"
  "uv.lock"
  "server.py"
  "alembic.ini"
  "config.yaml"
  "config.core.yaml"
  "agent_config.yaml"
  "agent_config.core.yaml"
  "docker-compose.yml"
  ".env.example"
  ".dockerignore"
  "Dockerfile.sandbox"
  "src"
  "libs/market-protocol"
  "libs/chartkit"
  "libs/edgar-engine"
  "migrations"
  "mcp_servers"
  "plugins/README.md"
  "plugins/alternative_data"
  "plugins/dalton"
  "plugins/firecrawl"
  "plugins/langalpha_deliverables"
  "plugins/langalpha_market_data"
  "plugins/langalpha_research"
  "plugins/langalpha_service"
  "plugins/yfinance"
  "workflows"
  "config/dalton/.gitkeep"
  "config/dalton/README.md"
  "deploy/Dockerfile.backend"
  "deploy/Dockerfile.dev"
  "deploy/Dockerfile.web"
  "scripts/configure.sh"
  "scripts/docker_entrypoint.sh"
  "scripts/_errors.py"
  "scripts/dalton/Dockerfile.dalton"
  "scripts/dalton/Dockerfile.postgres"
  "scripts/dalton/docker_entrypoint_dalton.sh"
  "scripts/dalton/configure_minio.sh"
  "scripts/dalton/log_redaction.py"
  "scripts/dalton/sql/personal_integrations_restore_reset.sql"
  "scripts/dalton/monitor_feeds/market_holidays.json"
  "web"
  "docs-site"
)

# Paths added across Batch 1b / Batch 2 / Batch 6 that are included whenever
# present in the target git ref.
ALLOWLIST_OPTIONAL=(
  "docker-compose.core.yml"
  ".env.core.example"
  "NOTICE"
  "docs/dalton/dev-guide/STANDALONE-DEPLOY.md"
  "deploy/standalone"
  "scripts/standalone"
  "scripts/ops/_db.py"
  "scripts/ops/backfill_workspace_file_blobs.py"
  "scripts/dalton/seed_openclaw_data.sh"
  "scripts/dalton/data_assets/scripts"
  "scripts/dalton/data_assets/everflow_only.txt"
  "plugins/dalton_sec"
  "plugins/dalton_macro"
  "plugins/dalton_company_wiki"
  "plugins/dalton_research_all"
  "plugins/dalton_discord_history"
)

# Exported only when `--include-ci` is explicitly passed so customer release
# tarballs never ship test fixtures or CI compose overlays.
ALLOWLIST_CI=(
  "docker-compose.ci.yml"
  "tests/fakes"
  "tests/standalone"
)

ARCHIVE_PATHS=()
for path in "${ALLOWLIST_REQUIRED[@]}"; do
  if ! git cat-file -e "${COMMIT_SHA}:${path}" 2>/dev/null; then
    echo "ERROR: Required allowlist path missing in ${GIT_REF}: ${path}" >&2
    exit 1
  fi
  ARCHIVE_PATHS+=("$path")
done

for path in "${ALLOWLIST_OPTIONAL[@]}"; do
  if git cat-file -e "${COMMIT_SHA}:${path}" 2>/dev/null; then
    ARCHIVE_PATHS+=("$path")
  fi
done

if [[ "$INCLUDE_CI" -eq 1 ]]; then
  for path in "${ALLOWLIST_CI[@]}"; do
    if ! git cat-file -e "${COMMIT_SHA}:${path}" 2>/dev/null; then
      echo "ERROR: Required CI allowlist path missing in ${GIT_REF}: ${path}" >&2
      exit 1
    fi
    ARCHIVE_PATHS+=("$path")
  done
fi

STAGE_DIR="$(mktemp -d)"
SIBLING_TMP=""
cleanup() {
  rm -rf "$STAGE_DIR"
  if [[ -n "$SIBLING_TMP" && -e "$SIBLING_TMP" ]]; then
    rm -rf "$SIBLING_TMP"
  fi
}
trap cleanup EXIT

EXPORT_ROOT="${STAGE_DIR}/release"
mkdir -p "$EXPORT_ROOT"

git archive --format=tar "$COMMIT_SHA" -- "${ARCHIVE_PATHS[@]}" | tar ${TAR_EXTRACT_FLAGS[@]+"${TAR_EXTRACT_FLAGS[@]}"} -xf - -C "$EXPORT_ROOT"

# Defense-in-depth post-extract denylist inside allowlisted parent directories
# (e.g. `web/`, `src/`, `docs-site/`). Never touches the working tree.
# `docs-site/astro.config.mjs` omits the Everflow sidebar section and Feishu guide
# under Core, so stripping them keeps the Core release clean.
DENY_PATHS=(
  "plugins/dalton_data"
  "plugins/dalton/skills/dalton-richard-coverage-weekly"
  "plugins/dalton/skills/dalton-richard-earnings"
  "plugins/dalton/skills/dalton-ai-app-weekly-monitor"
  "scripts/dalton/researchdata_bridge.py"
  "scripts/dalton/research_runtime"
  "scripts/dalton/ops"
  "scripts/dalton/launchd"
  "scripts/standalone/package_release.sh"
  "scripts/standalone/verify_release_tarball.py"
  "src/dalton/data_jobs/everflow_defaults.yaml"
  "web/.env.dalton"
  "docs-site/src/content/docs/everflow"
  "docs-site/src/content/docs/explore/deliver-to-feishu.mdx"
  "docs-site/src/content/docs/explore/deliver-to-feishu.md"
)

for deny in "${DENY_PATHS[@]}"; do
  if [[ -e "${EXPORT_ROOT}/${deny}" ]]; then
    rm -rf "${EXPORT_ROOT:?}/${deny}"
  fi
done

# Customer release artifacts exclude frontend test fixtures unless --include-ci is set.
if [[ "$INCLUDE_CI" -eq 0 ]]; then
  rm -rf "${EXPORT_ROOT}/web/e2e"
  if [[ -d "${EXPORT_ROOT}/web" ]]; then
    find "${EXPORT_ROOT}/web" -type d -name '__tests__' -exec rm -rf {} +
  fi
fi

# Strip Everflow-only `DALTON_CAP:researchdata_bridge`, `DALTON_CAP:cn_hk`, and
# `DALTON_CAP:batch4_connectors` branches (using a stack-based parser so nested cutover
# blocks are handled cleanly) from exported skill docs, YAML configs, and JS workflows so
# proprietary endpoints/connectors never ship inside Standalone Core artifacts.
if [[ -d "${EXPORT_ROOT}/plugins" ]]; then
  python3 - "${EXPORT_ROOT}/plugins" <<'PY'
import re
import sys
from pathlib import Path

plugins_root = Path(sys.argv[1])
html_token_re = re.compile(
    r"<!--\s*(?P<kind>/DALTON_CAP|DALTON_CAP_ELSE|DALTON_CAP:(?P<expr>.*?))\s*-->",
    re.DOTALL,
)
js_token_re = re.compile(
    r"/\*\s*(?P<kind>/DALTON_CAP|DALTON_CAP_ELSE|DALTON_CAP:(?P<expr>.*?))\s*\*/",
    re.DOTALL,
)
STRIP_EXPRS = frozenset({"researchdata_bridge", "cn_hk", "batch4_connectors"})


def strip_everflow_blocks(text: str, *, is_js: bool = False) -> str:
    if "DALTON_CAP:" not in text:
        return text
    token_re = js_token_re if is_js else html_token_re
    out: list[str] = []
    # Each stack item: (is_stripped_target, in_else, parent_emitting)
    stack: list[list[bool]] = []
    cursor = 0
    for m in token_re.finditer(text):
        start, end = m.span()
        emitting = all(
            (frame[1] if frame[0] else True) and frame[2] for frame in stack
        )
        if emitting and start > cursor:
            out.append(text[cursor:start])
        kind = m.group("kind")
        if kind == "/DALTON_CAP":
            if not stack:
                if emitting:
                    out.append(m.group(0))
            else:
                frame = stack.pop()
                if not frame[0] and frame[2]:
                    out.append(m.group(0))
        elif kind == "DALTON_CAP_ELSE":
            if stack:
                frame = stack[-1]
                frame[1] = True
                if not frame[0] and frame[2]:
                    out.append(m.group(0))
            elif emitting:
                out.append(m.group(0))
        else:
            expr = (m.group("expr") or "").strip()
            is_target = expr in STRIP_EXPRS
            stack.append([is_target, False, emitting])
            if not is_target and emitting:
                out.append(m.group(0))
        cursor = end
    emitting = all((frame[1] if frame[0] else True) and frame[2] for frame in stack)
    if emitting and cursor < len(text):
        out.append(text[cursor:])
    return "".join(out)


def _has_strip_target(text: str) -> bool:
    return any(f"DALTON_CAP:{expr}" in text for expr in STRIP_EXPRS)


for doc_path in sorted(plugins_root.rglob("*")):
    if not doc_path.is_file() or doc_path.suffix.lower() not in (".md", ".yaml", ".yml"):
        continue
    original = doc_path.read_text(encoding="utf-8", errors="replace")
    if not _has_strip_target(original):
        continue
    updated = strip_everflow_blocks(original, is_js=False)
    if updated != original:
        doc_path.write_text(updated, encoding="utf-8")

workflows_root = plugins_root.parent / "workflows"
if workflows_root.is_dir():
    for js_path in sorted(workflows_root.rglob("*.js")):
        if not js_path.is_file():
            continue
        original = js_path.read_text(encoding="utf-8", errors="replace")
        if not _has_strip_target(original):
            continue
        updated = strip_everflow_blocks(original, is_js=True)
        if updated != original:
            js_path.write_text(updated, encoding="utf-8")
PY
fi

# Strip Everflow-only data_assets entries listed in everflow_only.txt so
# Standalone Core ships only generic data-task scripts.
strip_everflow_only_data_assets() {
  local export_root="$1"
  local list_file="$2"
  local assets_root="${export_root}/scripts/dalton/data_assets"
  [[ -d "$assets_root" && -f "$list_file" ]] || return 0
  local raw_line entry target
  while IFS= read -r raw_line || [[ -n "$raw_line" ]]; do
    raw_line="${raw_line%$'\r'}"
    entry="${raw_line%%#*}"
    entry="${entry#"${entry%%[![:space:]]*}"}"
    entry="${entry%"${entry##*[![:space:]]}"}"
    [[ -z "$entry" ]] && continue
    if [[ "$entry" == /* || "$entry" == *".."* ]]; then
      echo "ERROR: Unsafe everflow_only.txt entry: ${entry}" >&2
      return 1
    fi
    target="${assets_root}/${entry}"
    if [[ -e "$target" || -L "$target" ]]; then
      rm -rf "$target"
    fi
  done < "$list_file"
  rm -f "${assets_root}/everflow_only.txt"
}

EVERFLOW_ONLY_LIST=""
if [[ -f "${EXPORT_ROOT}/scripts/dalton/data_assets/everflow_only.txt" ]]; then
  EVERFLOW_ONLY_LIST="${EXPORT_ROOT}/scripts/dalton/data_assets/everflow_only.txt"
elif [[ -f "${REPO_ROOT}/scripts/dalton/data_assets/everflow_only.txt" ]]; then
  EVERFLOW_ONLY_LIST="${REPO_ROOT}/scripts/dalton/data_assets/everflow_only.txt"
fi
if [[ -n "$EVERFLOW_ONLY_LIST" ]]; then
  strip_everflow_only_data_assets "$EXPORT_ROOT" "$EVERFLOW_ONLY_LIST"
fi

# Strip any *.dalton.yaml file anywhere in the exported tree
find "$EXPORT_ROOT" -type f -name '*.dalton.yaml' -delete

# Record release provenance metadata (clean, no working-tree state)
printf '%s\n' "$COMMIT_SHA" > "${EXPORT_ROOT}/.release_git_sha"

# Out-of-package release gate check (when invoked from full repo checkout with ops checker present).
# Keeps proprietary scan lists and regex patterns outside package_release.sh and customer releases.
SCAN_OUTPUT="$STAGE_DIR/scan_report.txt"
TOOL_REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
OUT_OF_PKG_CHECKER=""
if [[ -f "${TOOL_REPO_ROOT}/scripts/dalton/ops/check_core_release_package.py" ]]; then
  OUT_OF_PKG_CHECKER="${TOOL_REPO_ROOT}/scripts/dalton/ops/check_core_release_package.py"
elif [[ -f "${REPO_ROOT}/scripts/dalton/ops/check_core_release_package.py" ]]; then
  OUT_OF_PKG_CHECKER="${REPO_ROOT}/scripts/dalton/ops/check_core_release_package.py"
fi
CHECKER_RC=0
if [[ -n "$OUT_OF_PKG_CHECKER" ]]; then
  CHECKER_ARGS=(--export-dir "$EXPORT_ROOT" --repo-root "$REPO_ROOT")
  if [[ "$INCLUDE_CI" -eq 1 ]]; then
    CHECKER_ARGS+=(--include-ci)
  fi
  python3 "$OUT_OF_PKG_CHECKER" "${CHECKER_ARGS[@]}" > "$SCAN_OUTPUT" 2>&1 || CHECKER_RC=$?
else
  {
    echo "=== Standalone Core Release Scan Report (ref=${GIT_REF}, sha=${COMMIT_SHA:0:12}) ==="
    if [[ "$STRICT_SCAN" -eq 1 ]]; then
      echo "status: FAIL"
      echo "ERROR: Out-of-package checker scripts/dalton/ops/check_core_release_package.py not found."
      CHECKER_RC=1
    else
      echo "Exported clean allowlisted Standalone Core release tree."
    fi
  } > "$SCAN_OUTPUT"
fi

cat "$SCAN_OUTPUT"

if [[ -n "$REPORT_PATH" ]]; then
  mkdir -p "$(dirname "$REPORT_PATH")"
  cp "$SCAN_OUTPUT" "$REPORT_PATH"
fi

if [[ "$STRICT_SCAN" -eq 1 && "$CHECKER_RC" -ne 0 ]]; then
  echo "ERROR: Out-of-package Core release failed zero-leak scan (rc=${CHECKER_RC})." >&2
  exit "$CHECKER_RC"
fi

if [[ -n "$OUTPUT_DIR_ABS" ]]; then
  out_parent="$(dirname "$OUTPUT_DIR_ABS")"
  out_base="$(basename "$OUTPUT_DIR_ABS")"
  mkdir -p "$out_parent"
  SIBLING_TMP="$(mktemp -d "${out_parent}/.${out_base}.tmp.XXXXXX")"
  tar ${TAR_CREATE_FLAGS[@]+"${TAR_CREATE_FLAGS[@]}"} -cf - -C "$EXPORT_ROOT" . | tar ${TAR_EXTRACT_FLAGS[@]+"${TAR_EXTRACT_FLAGS[@]}"} -xf - -C "$SIBLING_TMP"
  if [[ -e "$OUTPUT_DIR_ABS" || -L "$OUTPUT_DIR_ABS" ]]; then
    echo "ERROR: Output directory already exists: ${OUTPUT_DIR_ABS}" >&2
    exit 1
  fi
  mv "$SIBLING_TMP" "$OUTPUT_DIR_ABS"
  SIBLING_TMP=""
  echo "[package_release] Exported clean release directory: ${OUTPUT_DIR_ABS}"
fi

if [[ -n "$TAR_PATH" ]]; then
  mkdir -p "$(dirname "$TAR_PATH")"
  TAR_STAGE_DIR="${STAGE_DIR}/${RELEASE_TOP_DIR}"
  mv "$EXPORT_ROOT" "$TAR_STAGE_DIR"
  tar ${TAR_CREATE_FLAGS[@]+"${TAR_CREATE_FLAGS[@]}"} -czf "$TAR_PATH" -C "$STAGE_DIR" "$RELEASE_TOP_DIR"
  VERIFY_ARGS=(--expected-top-dir "$RELEASE_TOP_DIR")
  if [[ "$INCLUDE_CI" -eq 1 ]]; then
    VERIFY_ARGS+=(--include-ci)
  fi
  if ! python3 "${SCRIPT_DIR}/verify_release_tarball.py" "${VERIFY_ARGS[@]}" "$TAR_PATH"; then
    rm -f "$TAR_PATH"
    exit 1
  fi
  echo "[package_release] Wrote clean release tarball: ${TAR_PATH} (top-level dir: ${RELEASE_TOP_DIR}/)"
fi
