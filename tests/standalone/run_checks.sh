#!/usr/bin/env bash
# Standalone Core E2E check runner.
#
# Scans `tests/standalone/checks/b*.py`, groups scripts by their `# auth: <mode>`
# file header (`oss`, `local`), brings up a clean Docker Compose stack per auth
# group (migrated to current Alembic heads), verifies the backend container's
# active DALTON_AUTH_MODE matches the group, runs every matching check script,
# collects logs/artifacts (with secret-leak verification), and tears the stack
# down between groups.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

WORK_DIR="$PWD"
CHECKS_DIR="${SCRIPT_DIR}/checks"
CI_COMPOSE_FILE=""
ARTIFACTS_DIR=""
AUTH_FILTER="all"
KEEP_UP=0
PROJECT_NAME=""

usage() {
  cat <<'EOF'
Usage: tests/standalone/run_checks.sh [options]

Options:
  --work-dir <dir>        Directory with docker-compose.yml, docker-compose.core.yml, .env (default: $PWD)
  --checks-dir <dir>      Directory containing b*.py check scripts (default: tests/standalone/checks)
  --ci-compose <file>     Path to docker-compose.ci.yml (default: <work-dir>/docker-compose.ci.yml)
  --artifacts-dir <dir>   Directory for logs and exported baseline dumps (default: <work-dir>/ci-artifacts)
  --auth <all|oss|local>  Run only the named auth group (default: all)
  --project-name <name>   Override generated isolated Compose project name
  --keep-up               Do not tear down the last stack on exit
  -h, --help              Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --work-dir)
      WORK_DIR="$2"
      shift 2
      ;;
    --checks-dir)
      CHECKS_DIR="$2"
      shift 2
      ;;
    --ci-compose)
      CI_COMPOSE_FILE="$2"
      shift 2
      ;;
    --artifacts-dir)
      ARTIFACTS_DIR="$2"
      shift 2
      ;;
    --auth)
      AUTH_FILTER="$2"
      shift 2
      ;;
    --project-name)
      if [[ $# -lt 2 || -z "${2:-}" ]]; then
        echo "ERROR: --project-name requires a non-empty value" >&2
        exit 2
      fi
      PROJECT_NAME="$2"
      shift 2
      ;;
    --project-name=*)
      PROJECT_NAME="${1#--project-name=}"
      if [[ -z "$PROJECT_NAME" ]]; then
        echo "ERROR: --project-name requires a non-empty value" >&2
        exit 2
      fi
      shift
      ;;
    --keep-up)
      KEEP_UP=1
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

WORK_DIR="$(cd "$WORK_DIR" && pwd)"
CHECKS_DIR="$(cd "$CHECKS_DIR" && pwd)"
if [[ -z "$CI_COMPOSE_FILE" ]]; then
  if [[ -f "${WORK_DIR}/docker-compose.ci.yml" ]]; then
    CI_COMPOSE_FILE="${WORK_DIR}/docker-compose.ci.yml"
  else
    CI_COMPOSE_FILE="${REPO_ROOT}/docker-compose.ci.yml"
  fi
fi
CI_COMPOSE_FILE="$(cd "$(dirname "$CI_COMPOSE_FILE")" && pwd)/$(basename "$CI_COMPOSE_FILE")"
if [[ -z "$ARTIFACTS_DIR" ]]; then
  ARTIFACTS_DIR="${WORK_DIR}/ci-artifacts"
fi
mkdir -p "$ARTIFACTS_DIR"
ARTIFACTS_DIR="$(cd "$ARTIFACTS_DIR" && pwd)"

BASE_COMPOSE="${WORK_DIR}/docker-compose.yml"
CORE_COMPOSE="${WORK_DIR}/docker-compose.core.yml"

for required in "$BASE_COMPOSE" "$CORE_COMPOSE" "$CI_COMPOSE_FILE"; do
  if [[ ! -f "$required" ]]; then
    echo "ERROR: Required compose file not found: $required" >&2
    exit 1
  fi
done

PYTHON_BIN="${PYTHON_BIN:-python3}"

# Discover and group check scripts by `# auth: <mode>` header.
GROUP_MANIFEST="$("$PYTHON_BIN" - "$CHECKS_DIR" "$AUTH_FILTER" <<'PY'
import sys
from pathlib import Path

checks_dir = Path(sys.argv[1])
auth_filter = sys.argv[2]
sys.path.insert(0, str(checks_dir))
import _lib

groups = _lib.discover_checks(checks_dir)
if auth_filter != "all":
    groups = {k: v for k, v in groups.items() if k == auth_filter}

for mode, paths in groups.items():
    print(f"{mode}\t" + "\t".join(str(p) for p in paths))
PY
)"

if [[ -z "$GROUP_MANIFEST" ]]; then
  echo "ERROR: No check scripts matched (checks_dir=${CHECKS_DIR}, auth=${AUTH_FILTER})" >&2
  exit 1
fi

# Resolve isolated Compose project name so checks never touch an existing
# deployment's containers, networks, or volumes.
if [[ -z "$PROJECT_NAME" ]]; then
  _ts="$(date -u +%Y%m%d%H%M%S)"
  _rand4="$("$PYTHON_BIN" -c 'import secrets; print(secrets.token_hex(2))')"
  PROJECT_NAME="dalton-core-check-${_ts}-${_rand4}"
fi

# Refuse to run if the target project already has containers or volumes so
# `down -v` can never delete existing deployment data.
PREFLIGHT_LOG="${ARTIFACTS_DIR}/compose-preflight.txt"
PREFLIGHT_LOG_NAME="$(basename "$PREFLIGHT_LOG")"
set +e
existing_containers="$(docker ps -a -q --filter "label=com.docker.compose.project=${PROJECT_NAME}" 2>>"$PREFLIGHT_LOG")"
ps_rc=$?
existing_volumes="$(docker volume ls -q --filter "label=com.docker.compose.project=${PROJECT_NAME}" 2>>"$PREFLIGHT_LOG")"
vol_rc=$?
set -e
if [[ "$ps_rc" -ne 0 || "$vol_rc" -ne 0 ]]; then
  echo "ERROR: Docker preflight check failed (ps_exit=${ps_rc}, volume_exit=${vol_rc}, log=${PREFLIGHT_LOG_NAME})" >&2
  exit 1
fi
if [[ -n "$existing_containers" || -n "$existing_volumes" ]]; then
  printf '=== preflight collision for %s ===\ncontainers:\n%s\nvolumes:\n%s\n' \
    "$PROJECT_NAME" "$existing_containers" "$existing_volumes" >> "$PREFLIGHT_LOG"
  echo "ERROR: Compose project '${PROJECT_NAME}' already has existing Docker containers or volumes; refusing to run so existing deployment data is not deleted (log=${PREFLIGHT_LOG_NAME})." >&2
  exit 1
fi

# Resolve CI mount root from the directory containing docker-compose.ci.yml so
# exported `--include-ci` trees are 100% self-contained.
export CI_REPO_ROOT="$(cd "$(dirname "$CI_COMPOSE_FILE")" && pwd)"
export COMPOSE_PROJECT_NAME="$PROJECT_NAME"
export SANDBOX_DOCKER_NETWORK="${PROJECT_NAME}_sandbox"
export STANDALONE_WORK_DIR="$WORK_DIR"
export STANDALONE_ARTIFACTS_DIR="$ARTIFACTS_DIR"
export STANDALONE_COMPOSE_FILES="${BASE_COMPOSE}:${CORE_COMPOSE}:${CI_COMPOSE_FILE}"

# Private 0600 sidecar file (outside ARTIFACTS_DIR) where check scripts record
# runtime-generated credentials (access tokens, WS tickets, invite tokens,
# refresh cookies, passwords) so the post-run secret scan covers them too.
_OWN_RUNTIME_SECRETS_FILE=0
if [[ -z "${STANDALONE_RUNTIME_SECRETS_FILE:-}" ]]; then
  STANDALONE_RUNTIME_SECRETS_FILE="$(mktemp "${TMPDIR:-/tmp}/dalton-runtime-secrets.XXXXXX")"
  chmod 600 "$STANDALONE_RUNTIME_SECRETS_FILE"
  export STANDALONE_RUNTIME_SECRETS_FILE
  _OWN_RUNTIME_SECRETS_FILE=1
  trap 'rm -f "$STANDALONE_RUNTIME_SECRETS_FILE"' EXIT
fi

echo "[run_checks] Using isolated Compose project '${PROJECT_NAME}' (sandbox network: '${SANDBOX_DOCKER_NETWORK}')"

compose_run() {
  docker compose \
    -p "$PROJECT_NAME" \
    --project-directory "$WORK_DIR" \
    -f "$BASE_COMPOSE" \
    -f "$CORE_COMPOSE" \
    -f "$CI_COMPOSE_FILE" \
    "$@"
}

run_compose_logged() {
  local mode="$1"
  local label="$2"
  shift 2
  local ops_log="${ARTIFACTS_DIR}/compose-ops-${mode}.txt"
  local ops_log_name
  ops_log_name="$(basename "$ops_log")"
  local op_start op_rc op_elapsed
  op_start="$(date +%s)"
  printf '\n=== docker compose %s (auth=%s) ===\n' "$label" "$mode" >> "$ops_log"
  set +e
  compose_run "$@" >> "$ops_log" 2>&1
  op_rc=$?
  set -e
  op_elapsed=$(( $(date +%s) - op_start ))
  if [[ "$op_rc" -ne 0 ]]; then
    echo "ERROR: compose ${label} failed (auth=${mode}, exit=${op_rc}, elapsed=${op_elapsed}s, log=${ops_log_name})" >&2
    return "$op_rc"
  fi
  echo "[run_checks] PASS compose ${label} (auth=${mode}, elapsed=${op_elapsed}s, log=${ops_log_name})"
}

collect_logs() {
  local mode="$1"
  local log_file="${ARTIFACTS_DIR}/compose-logs-${mode}.txt"
  local log_name
  log_name="$(basename "$log_file")"
  {
    echo "=== docker compose ps (auth=${mode}) ==="
    compose_run ps -a || true
    echo ""
    echo "=== docker compose logs (auth=${mode}) ==="
    compose_run logs --no-color --timestamps || true
  } > "$log_file" 2>&1 || true
  echo "[run_checks] Saved stack logs to ${log_name}"
}

verify_backend_auth_mode() {
  local expected_mode="$1"
  local probe_log="${ARTIFACTS_DIR}/auth-probe-${expected_mode}.txt"
  local probe_log_name
  probe_log_name="$(basename "$probe_log")"
  local probe_out_tmp
  probe_out_tmp="$(mktemp "${TMPDIR:-/tmp}/run-checks-probe.XXXXXX")"
  local probe_start probe_rc probe_elapsed raw_mode validated_mode
  probe_start="$(date +%s)"
  printf '\n=== auth-mode probe (expected=%s) ===\n' "$expected_mode" >> "$probe_log"
  set +e
  compose_run exec -T backend uv run --no-sync python -c \
    "from src.dalton.settings import get_dalton_auth_mode; print(get_dalton_auth_mode())" \
    >"$probe_out_tmp" 2>>"$probe_log"
  probe_rc=$?
  set -e
  cat "$probe_out_tmp" >> "$probe_log" 2>/dev/null || true
  raw_mode="$(tr -d '\r' < "$probe_out_tmp" | awk 'NF { line = $0 } END { print line }')"
  rm -f "$probe_out_tmp"
  probe_elapsed=$(( $(date +%s) - probe_start ))
  if [[ "$probe_rc" -ne 0 ]]; then
    echo "ERROR: Backend DALTON_AUTH_MODE probe failed (expected=${expected_mode}, exit=${probe_rc}, elapsed=${probe_elapsed}s, log=${probe_log_name})" >&2
    return 1
  fi
  case "$raw_mode" in
    oss|local|supabase)
      validated_mode="$raw_mode"
      ;;
    *)
      validated_mode="unknown"
      ;;
  esac
  if [[ "$validated_mode" != "$expected_mode" ]]; then
    echo "ERROR: Backend DALTON_AUTH_MODE mismatch: expected '${expected_mode}', actual '${validated_mode}' (elapsed=${probe_elapsed}s, log=${probe_log_name})" >&2
    return 1
  fi
  echo "[run_checks] Verified backend active DALTON_AUTH_MODE=${validated_mode} (elapsed=${probe_elapsed}s, log=${probe_log_name})"
  if [[ "$expected_mode" == "oss" ]]; then
    local owner_out_tmp owner_start owner_rc owner_elapsed raw_owner owner_state
    owner_out_tmp="$(mktemp "${TMPDIR:-/tmp}/run-checks-owner-probe.XXXXXX")"
    owner_start="$(date +%s)"
    printf '\n=== owner-secret probe (expected=oss) ===\n' >> "$probe_log"
    set +e
    compose_run exec -T backend uv run --no-sync python -c \
      "import os; print('1' if os.environ.get('LANGALPHA_OWNER_SECRET', '').strip() else '0')" \
      >"$owner_out_tmp" 2>>"$probe_log"
    owner_rc=$?
    set -e
    cat "$owner_out_tmp" >> "$probe_log" 2>/dev/null || true
    raw_owner="$(tr -d '\r' < "$owner_out_tmp" | awk 'NF { line = $0 } END { print line }')"
    rm -f "$owner_out_tmp"
    owner_elapsed=$(( $(date +%s) - owner_start ))
    if [[ "$owner_rc" -ne 0 ]]; then
      echo "ERROR: Backend LANGALPHA_OWNER_SECRET probe failed (exit=${owner_rc}, elapsed=${owner_elapsed}s, log=${probe_log_name})" >&2
      return 1
    fi
    case "$raw_owner" in
      1)
        owner_state="configured"
        ;;
      0)
        owner_state="missing"
        ;;
      *)
        owner_state="unknown"
        ;;
    esac
    if [[ "$owner_state" != "configured" ]]; then
      echo "ERROR: Backend container LANGALPHA_OWNER_SECRET check failed (state=${owner_state}, elapsed=${owner_elapsed}s, log=${probe_log_name})" >&2
      return 1
    fi
    echo "[run_checks] Verified backend LANGALPHA_OWNER_SECRET state=${owner_state} (elapsed=${owner_elapsed}s, log=${probe_log_name})"
  fi
}

OVERALL_RC=0
STACK_CREATED=0
LAST_AUTH_MODE=""

while IFS=$'\t' read -r auth_mode scripts_rest; do
  [[ -z "$auth_mode" ]] && continue
  echo "================================================================"
  echo "[run_checks] Starting clean stack for auth group: ${auth_mode}"
  echo "================================================================"

  export APP_ENV="core"
  export DALTON_PROFILE="core"
  export DALTON_AUTH_MODE="$auth_mode"
  # The core profile accepts "oss" only with the explicit trial flag.
  # For "local", explicitly export empty DALTON_ALLOW_DEV_OSS_AUTH so it overrides .env,
  # disable Secure cookie flag for loopback HTTP CI, expose the fake-llm operator allowlist
  # to host-side check scripts, and enable the market-data WS route for WS ticket checks.
  if [[ "$auth_mode" == "oss" ]]; then
    export DALTON_ALLOW_DEV_OSS_AUTH=1
    export DALTON_AUTH_COOKIE_SECURE=""
    export CI_LANGALPHA_DATA_URL=""
    unset LANGALPHA_OWNER_SECRET || true
    # Generate a random LANGALPHA_OWNER_SECRET into .env (mode 0600, never printed)
    # so oss-group checks authenticate through Caddy edge via X-LangAlpha-Owner.
    owner_init_log="${ARTIFACTS_DIR}/compose-ops-${auth_mode}.txt"
    set +e
    "$PYTHON_BIN" - "$CHECKS_DIR" "${WORK_DIR}/.env" >>"$owner_init_log" 2>&1 <<'PY'
from pathlib import Path
import sys

checks_dir, env_path = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(checks_dir))
import _lib

_lib.ensure_oss_owner_secret(env_path)
PY
    owner_init_rc=$?
    set -e
    if [[ "$owner_init_rc" -ne 0 ]]; then
      echo "ERROR: Failed to configure LANGALPHA_OWNER_SECRET (exit=${owner_init_rc}, log=$(basename "$owner_init_log"))" >&2
      exit 1
    fi
    echo "[run_checks] Configured random LANGALPHA_OWNER_SECRET in .env for auth=oss (value not printed)."
  else
    export DALTON_ALLOW_DEV_OSS_AUTH=""
    export DALTON_AUTH_COOKIE_SECURE="false"
    export DALTON_OPERATOR_LLM_ENDPOINTS="${DALTON_OPERATOR_LLM_ENDPOINTS:-http://fake-llm:8099/v1}"
    export CI_LANGALPHA_DATA_URL="${CI_LANGALPHA_DATA_URL:-http://header-echo:8098}"
  fi
  export STANDALONE_AUTH_MODE="$auth_mode"
  export HOST_MODE="oss"

  # Only tear down stacks created by this run (when transitioning between auth groups).
  if [[ "$STACK_CREATED" -eq 1 ]]; then
    run_compose_logged "${LAST_AUTH_MODE:-$auth_mode}" "down" down -v --remove-orphans || true
    STACK_CREATED=0
  fi

  STACK_CREATED=1
  LAST_AUTH_MODE="$auth_mode"
  if ! run_compose_logged "$auth_mode" "up" up -d; then
    echo "ERROR: Failed to start compose stack for auth=${auth_mode} (log=compose-ops-${auth_mode}.txt)" >&2
    collect_logs "$auth_mode"
    if [[ "$KEEP_UP" -eq 0 ]]; then
      run_compose_logged "$auth_mode" "down" down -v --remove-orphans || true
      STACK_CREATED=0
    fi
    exit 1
  fi

  if ! verify_backend_auth_mode "$auth_mode"; then
    collect_logs "$auth_mode"
    if [[ "$KEEP_UP" -eq 0 ]]; then
      run_compose_logged "$auth_mode" "down" down -v --remove-orphans || true
      STACK_CREATED=0
    fi
    exit 1
  fi

  IFS=$'\t' read -r -a check_scripts <<< "$scripts_rest"
  group_rc=0
  check_output_log="${ARTIFACTS_DIR}/check-output-${auth_mode}.txt"
  check_output_name="$(basename "$check_output_log")"
  : > "$check_output_log"
  for script in "${check_scripts[@]}"; do
    [[ -z "$script" ]] && continue
    script_name="$(basename "$script")"
    echo "[run_checks] Running ${script_name} (auth=${auth_mode}, log=${check_output_name})..."
    printf '\n=== %s (auth=%s) ===\n' "$script_name" "$auth_mode" >> "$check_output_log"
    script_start_ts="$(date +%s)"
    set +e
    "$PYTHON_BIN" "$script" >> "$check_output_log" 2>&1
    script_rc=$?
    set -e
    script_elapsed=$(( $(date +%s) - script_start_ts ))
    if [[ "$script_rc" -ne 0 ]]; then
      echo "ERROR: Check failed: ${script_name} (auth=${auth_mode}, exit=${script_rc}, elapsed=${script_elapsed}s, log=${check_output_name})" >&2
      group_rc=1
      break
    fi
    echo "[run_checks] PASS ${script_name} (auth=${auth_mode}, elapsed=${script_elapsed}s, log=${check_output_name})"
  done

  collect_logs "$auth_mode"

  if [[ "$KEEP_UP" -eq 0 ]]; then
    run_compose_logged "$auth_mode" "down" down -v --remove-orphans || true
    STACK_CREATED=0
  fi

  if [[ "$group_rc" -ne 0 ]]; then
    OVERALL_RC="$group_rc"
    break
  fi
done <<< "$GROUP_MANIFEST"

# Fail if any collected log/report/check-output artifact contains a secret from
# .env (including Research Host & owner tokens) or runtime-generated credentials.
if ! "$PYTHON_BIN" - "$CHECKS_DIR" "$ARTIFACTS_DIR" "${WORK_DIR}/.env" "$STANDALONE_RUNTIME_SECRETS_FILE" <<'PY'
from pathlib import Path
import sys

checks_dir, artifacts_dir, env_path, rt_path = (
    Path(sys.argv[1]),
    Path(sys.argv[2]),
    Path(sys.argv[3]),
    Path(sys.argv[4]),
)
sys.path.insert(0, str(checks_dir))
import _lib

leaks = _lib.scan_artifacts_for_secrets(
    artifacts_dir,
    env_path,
    runtime_secrets_path=rt_path,
)
if leaks:
    print("ERROR: Secret leak detected in collected artifacts:", file=sys.stderr)
    for hit in leaks:
        print(f"  - {hit}", file=sys.stderr)
    sys.exit(1)
print("[run_checks] Secret scan passed (0 leaked secrets in artifacts).")
PY
then
  OVERALL_RC=1
fi

if [[ "$OVERALL_RC" -ne 0 ]]; then
  echo "[run_checks] FAILED (exit=${OVERALL_RC})" >&2
  exit "$OVERALL_RC"
fi

echo "[run_checks] ALL AUTH GROUPS PASSED."
