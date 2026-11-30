#!/usr/bin/env bash
# Single-level idempotent rollback script for Batch 4 connectors cutover (B4 -> b3b_steady).
#
# Enforces single-level rollback guard (`preflight.py verify-rollback-target`):
#   - Rejects stale snapshots (non-b4_pre or mismatched snapshot_dir) and cross-batch calls.
#   - Records `operation=rollback_b4`, `completed=false`, and `pending_transition` BEFORE
#     closing the gate or stopping any service.
#   - Inspects the LIVE `.alphaengine.owner.lock` holder (`alphaengine-lock-holder`) to pick
#     Branch A (:8951 holds lock), Branch B (:8960 still holds lock), or Branch C (both stopped
#     / no live holder; preserves SQLite + WAL/SHM when no valid handoff receipt exists).
#   - Calls `restore_cutover_snapshot(..., stage=b4_pre, preserve_live_journal=true)` so the live
#     `handoff-journal.json` survives mid-restore interruptions for idempotent reruns.
#   - Optionally rolls back migrated PostgreSQL automations via `migrate_automation_instructions_b4.py
#     --rollback` (strictly judged by dual-field SHA-256).
#   - Updates `baseline-snapshot.json` (`active_batch="b3b"`, `rollback_snapshot_dir=null`,
#     `pending_transition=null`) BEFORE reopening the admission gate and setting `completed=true`.
#
# Compatible with macOS Bash 3.2.

set -euo pipefail

export PYTHONDONTWRITEBYTECODE=1

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_research_host_handoff_lib.sh
source "${SCRIPT_DIR}/_research_host_handoff_lib.sh"

SNAPSHOT_DIR=""
DRY_RUN=0
KEEP_ADMISSION_PAUSED=0
SKIP_IDLE_WAIT=0
SKIP_SANDBOX_REFRESH=0
IDLE_WAIT_SECONDS="${DALTON_ROLLBACK_IDLE_WAIT_S:-120}"
SERVICE_TIMEOUT="${DALTON_ROLLBACK_SERVICE_TIMEOUT_S:-30}"
BRIDGE_DRAIN_TIMEOUT="${DALTON_ROLLBACK_BRIDGE_DRAIN_TIMEOUT_S:-240}"
HANDOFF_TIMEOUT="${DALTON_ROLLBACK_HANDOFF_TIMEOUT_S:-60}"
GATE_CLOSE_LOCK_TIMEOUT="${DALTON_ROLLBACK_GATE_CLOSE_LOCK_TIMEOUT_S:-10}"
GATE_VERIFY_TIMEOUT="${DALTON_ROLLBACK_GATE_VERIFY_TIMEOUT_S:-30}"
PROBE_TIMEOUT="${DALTON_ROLLBACK_PROBE_TIMEOUT_S:-15}"
PROBE_RETRIES="${DALTON_ROLLBACK_PROBE_RETRIES:-3}"
PROBE_RETRY_DELAY="${DALTON_ROLLBACK_PROBE_RETRY_DELAY_S:-1}"
BACKEND_URL="${DALTON_BACKEND_URL:-http://127.0.0.1:8000}"
EDGE_URL="${DALTON_EDGE_URL:-http://127.0.0.1:${DALTON_EDGE_PORT:-8088}}"
BRIDGE_URL="${DALTON_BRIDGE_LOCAL_URL:-http://127.0.0.1:8960}"
RESEARCH_HOST_URL="${DALTON_RESEARCH_HOST_LOCAL_URL:-http://127.0.0.1:8951}"
CONTAINER_NAME="${DALTON_BACKEND_CONTAINER:-dalton-langalpha-backend-1}"
PLIST_DIR_OVERRIDE="${DALTON_LAUNCH_AGENTS_DIR:-}"
ARCHIVE_FILE="${DALTON_B4_MIGRATION_ARCHIVE:-}"
EXPLICIT_ARCHIVE_CLI=0
if [[ -n "${ARCHIVE_FILE}" ]]; then
  EXPLICIT_ARCHIVE_CLI=1
fi
EXPECTED_OPERATION_ID=""
PLAN_FILES=()
NO_DB_LOCK=0

usage() {
  cat <<'EOF'
Usage: rollback_batch4_connectors.sh [--dry-run] [snapshot_dir] [options]

Single-level idempotent rollback from Batch 4 (b4) back to Batch 3b steady state
(b3b_steady: :8951 holds Guidepoint lock, :8960 holds AlphaEngine lock in full mode).

Options:
  --snapshot-dir DIR             Explicit b4_pre snapshot directory to restore
  --operation-id ID              Optional operation_id guard (must match active journal/pending_transition)
  --dry-run                      Verify batch guard + snapshot and print planned steps only (no changes)
  --archive FILE                 Optional automation migration archive JSON for --rollback
  --plan-file FILE               Reviewed plan JSON for archive verification (repeatable for merged archives)
  --keep-admission-paused        Keep maintenance admission gate closed after rollback
  --skip-idle-wait               Skip wait_backend_idle.sh check (for emergency recovery)
  --skip-sandbox-refresh         Skip stopping active langalpha-sandbox-* containers
  --idle-wait-seconds N          Max seconds to wait for backend idle (default: 120)
  --service-timeout N            Max seconds to wait for service start/stop (default: 30)
  --bridge-drain-timeout N       Max seconds to wait for :8960 /admin/drain (default: 240)
  --handoff-timeout N            Max seconds to wait for prepare-handoff (default: 60)
  --gate-close-lock-timeout N    Max seconds to wait for DB-locked initial gate close (default: 10)
  --gate-verify-timeout N        Max seconds to wait for container gate check (default: 30)
  --probe-timeout N              HTTP timeout per live probe call in seconds (default: 15)
  --probe-retries N              Retry count per live probe (default: 3)
  --backend-url URL              Backend URL (default: http://127.0.0.1:8000)
  --edge-url URL                 Frontend edge URL for /version.json check (default: http://127.0.0.1:8088)
  --bridge-url URL               Legacy bridge URL (default: http://127.0.0.1:8960)
  --research-host-url URL        Research Host URL (default: http://127.0.0.1:8951)
  --container-name NAME          Backend container name (default: dalton-langalpha-backend-1)
  --plist-dir DIR                Override LaunchAgents plist directory
  --no-db-lock                   Write maintenance-admission.json without PG advisory lock
  -h, --help                     Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --snapshot-dir)
      SNAPSHOT_DIR="${2:?missing --snapshot-dir value}"
      shift 2
      ;;
    --snapshot-dir=*)
      SNAPSHOT_DIR="${1#--snapshot-dir=}"
      shift
      ;;
    --operation-id)
      EXPECTED_OPERATION_ID="${2:?missing --operation-id value}"
      shift 2
      ;;
    --operation-id=*)
      EXPECTED_OPERATION_ID="${1#--operation-id=}"
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --archive)
      ARCHIVE_FILE="${2:?missing --archive value}"
      EXPLICIT_ARCHIVE_CLI=1
      shift 2
      ;;
    --archive=*)
      ARCHIVE_FILE="${1#--archive=}"
      EXPLICIT_ARCHIVE_CLI=1
      shift
      ;;
    --plan-file)
      PLAN_FILES+=("${2:?missing --plan-file value}")
      shift 2
      ;;
    --plan-file=*)
      PLAN_FILES+=("${1#--plan-file=}")
      shift
      ;;
    --keep-admission-paused)
      KEEP_ADMISSION_PAUSED=1
      shift
      ;;
    --skip-idle-wait)
      SKIP_IDLE_WAIT=1
      shift
      ;;
    --skip-sandbox-refresh)
      SKIP_SANDBOX_REFRESH=1
      shift
      ;;
    --idle-wait-seconds)
      IDLE_WAIT_SECONDS="${2:?missing --idle-wait-seconds value}"
      shift 2
      ;;
    --service-timeout)
      SERVICE_TIMEOUT="${2:?missing --service-timeout value}"
      shift 2
      ;;
    --bridge-drain-timeout)
      BRIDGE_DRAIN_TIMEOUT="${2:?missing --bridge-drain-timeout value}"
      shift 2
      ;;
    --handoff-timeout)
      HANDOFF_TIMEOUT="${2:?missing --handoff-timeout value}"
      shift 2
      ;;
    --gate-close-lock-timeout)
      GATE_CLOSE_LOCK_TIMEOUT="${2:?missing --gate-close-lock-timeout value}"
      shift 2
      ;;
    --gate-verify-timeout)
      GATE_VERIFY_TIMEOUT="${2:?missing --gate-verify-timeout value}"
      shift 2
      ;;
    --probe-timeout)
      PROBE_TIMEOUT="${2:?missing --probe-timeout value}"
      shift 2
      ;;
    --probe-retries)
      PROBE_RETRIES="${2:?missing --probe-retries value}"
      shift 2
      ;;
    --backend-url)
      BACKEND_URL="${2:?missing --backend-url value}"
      shift 2
      ;;
    --edge-url)
      EDGE_URL="${2:?missing --edge-url value}"
      shift 2
      ;;
    --bridge-url)
      BRIDGE_URL="${2:?missing --bridge-url value}"
      shift 2
      ;;
    --research-host-url)
      RESEARCH_HOST_URL="${2:?missing --research-host-url value}"
      shift 2
      ;;
    --container-name)
      CONTAINER_NAME="${2:?missing --container-name value}"
      shift 2
      ;;
    --plist-dir)
      PLIST_DIR_OVERRIDE="${2:?missing --plist-dir value}"
      shift 2
      ;;
    --no-db-lock)
      NO_DB_LOCK=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "ERROR: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
    *)
      if [[ -n "${SNAPSHOT_DIR}" ]]; then
        echo "ERROR: multiple snapshot directories specified (${SNAPSHOT_DIR} and $1)" >&2
        exit 2
      fi
      SNAPSHOT_DIR="$1"
      shift
      ;;
  esac
done

rh_paths

DOCKER_BIN_EFF="${DOCKER_BIN:-docker}"
CURL_BIN_EFF="${CURL_BIN:-curl}"
WAIT_IDLE_SH="${SCRIPT_DIR}/wait_backend_idle.sh"
if [[ ! -f "${WAIT_IDLE_SH}" ]]; then
  WAIT_IDLE_SH="${RH_REPO_ROOT}/scripts/dalton/ops/prod/wait_backend_idle.sh"
fi
MIGRATE_B4_PY="${RH_REPO_ROOT}/scripts/dalton/ops/prod/migrate_automation_instructions_b4.py"

ROLLBACK_RERUN_SCRIPT="scripts/dalton/ops/prod/rollback_batch4_connectors.sh"
if [[ "${SCRIPT_DIR}" == *"recovery-bin"* || "${SCRIPT_DIR}" == *".recovery-bin.rel."* ]]; then
  ROLLBACK_RERUN_SCRIPT="var/dalton/cutover-snapshots/recovery-bin/rollback_batch4_connectors.sh"
fi

format_rerun_cmd() {
  local cmd="bash ${ROLLBACK_RERUN_SCRIPT}"
  if [[ -n "${SNAPSHOT_DIR}" ]]; then
    cmd="${cmd} ${SNAPSHOT_DIR}"
  fi
  if [[ -n "${ARCHIVE_FILE}" ]]; then
    cmd="${cmd} --archive ${ARCHIVE_FILE}"
  fi
  if [[ ${#PLAN_FILES[@]} -gt 0 ]]; then
    local pf=""
    for pf in "${PLAN_FILES[@]}"; do
      cmd="${cmd} --plan-file ${pf}"
    done
  fi
  printf '%s\n' "${cmd}"
}

CURRENT_STEP="init"
ROLLBACK_EXIT_REPORTED=0
ROLLBACK_CLEAN_EXIT=0
GATE_CLOSE_STARTED=0
ROLLBACK_INTENT_WRITTEN=0

record_failure_journal_state() {
  local step="$1"
  local gate_state="$2"
  local next_cmd="$3"
  local hint="$4"
  if [[ "${RH_OPS_LOCK_HELD:-0}" -ne 1 ]]; then
    return 0
  fi
  if [[ "${ROLLBACK_INTENT_WRITTEN:-0}" -ne 1 ]]; then
    return 0
  fi
  local step_slug=""
  step_slug="$(printf '%s' "${step}" | tr '/ ' '__' | tr -cd 'A-Za-z0-9_-')"
  if [[ -z "${step_slug}" ]]; then
    step_slug="unknown"
  fi
  rh_journal_set \
    phase="failed_${step_slug}" \
    completed=false \
    gate_state="${gate_state}" \
    last_error_step="${step}" \
    last_error="${hint}" \
    next_action="${next_cmd}" >/dev/null 2>&1 || true
}

detect_current_gate_state_label() {
  if rh_is_gate_fully_closed >/dev/null 2>&1; then
    echo "closed"
    return 0
  fi
  if [[ ! -f "${RH_ADMISSION_FILE}" ]]; then
    echo "open"
    return 0
  fi
  local st=""
  st="$(PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B - "${RH_ADMISSION_FILE}" <<'PY' 2>/dev/null || echo "unknown"
import json, sys
from pathlib import Path
try:
    d = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
except Exception:
    print("unknown")
    sys.exit(0)
if isinstance(d, dict) and d.get("paused") is False:
    print("open")
else:
    print("unknown")
PY
)"
  if [[ "${st}" == "open" ]]; then
    echo "open"
  else
    echo "unknown"
  fi
}

fail_pre_mutation_reject() {
  local step="$1"
  local hint="$2"
  local next_cmd="${3:-}"
  ROLLBACK_EXIT_REPORTED=1
  if [[ -z "${next_cmd}" ]]; then
    next_cmd="$(format_rerun_cmd)"
  fi
  local cur_gate=""
  cur_gate="$(detect_current_gate_state_label)"
  local gate_upper="UNKNOWN (${RH_ADMISSION_FILE})"
  if [[ "${cur_gate}" == "open" ]]; then
    gate_upper="OPEN (unchanged; rejected before mutating journal, pointer, or gate)"
  elif [[ "${cur_gate}" == "closed" ]]; then
    gate_upper="CLOSED (unchanged; rejected before mutating journal, pointer, or gate)"
  fi
  echo "" >&2
  echo "================================================================" >&2
  echo "ROLLBACK B4 REJECTED BEFORE STATE CHANGE AT STEP: ${step}" >&2
  echo "GATE STATE: ${gate_upper}" >&2
  echo "ZERO state modified (handoff-journal.json, baseline-snapshot.json, admission gate, and services remain untouched)." >&2
  echo "Reason: ${hint}" >&2
  echo "Next command:" >&2
  echo "  ${next_cmd}" >&2
  echo "================================================================" >&2
  exit 1
}

fail_pre_gate_registration() {
  local step="$1"
  local hint="$2"
  ROLLBACK_EXIT_REPORTED=1
  local rerun_cmd=""
  rerun_cmd="$(format_rerun_cmd)"
  local cur_gate=""
  cur_gate="$(detect_current_gate_state_label)"
  local gate_upper="UNKNOWN"
  if [[ "${cur_gate}" == "open" ]]; then
    gate_upper="OPEN (unchanged; failed before closing admission gate)"
  elif [[ "${cur_gate}" == "closed" ]]; then
    gate_upper="CLOSED (preserved from prior step)"
  else
    gate_upper="UNKNOWN (${RH_ADMISSION_FILE})"
  fi
  record_failure_journal_state "${step}" "${cur_gate}" "${rerun_cmd}" "${hint}"
  echo "" >&2
  echo "================================================================" >&2
  echo "ROLLBACK B4 STOPPED AT STEP: ${step}" >&2
  echo "GATE STATE: ${gate_upper}" >&2
  echo "Pre-gate registration failed BEFORE this script modified the admission gate." >&2
  echo "Manual guidance: ${hint} Repair disk/permissions and verify baseline-snapshot.json / handoff-journal.json first (do NOT force-close the gate before fixing registration)." >&2
  echo "Next command (fix registration issue, then re-run):" >&2
  echo "  ${rerun_cmd}" >&2
  echo "================================================================" >&2
  exit 1
}

fail_gate_state_unknown() {
  local step="$1"
  local hint="$2"
  ROLLBACK_EXIT_REPORTED=1
  local rerun_cmd=""
  rerun_cmd="$(format_rerun_cmd)"
  local close_cmd="PYTHONDONTWRITEBYTECODE=1 ${RH_PYTHON_BIN} -B ${RH_PREFLIGHT_PY} gate-set --repo ${RH_REPO_ROOT} --paused true --pause-host-direct true --operation rollback_b4 --reason manual_emergency_close --no-db-lock && ${rerun_cmd}"
  record_failure_journal_state "${step}" "unknown" "${close_cmd}" "${hint}"
  echo "" >&2
  echo "================================================================" >&2
  echo "ROLLBACK B4 STOPPED AT STEP: ${step}" >&2
  echo "GATE STATE: UNKNOWN (${RH_ADMISSION_FILE})" >&2
  echo "CRITICAL: MAINTENANCE ADMISSION GATE COULD NOT BE VERIFIED CLOSED (${RH_ADMISSION_FILE})" >&2
  echo "Manual guidance: ${hint}" >&2
  echo "Next command (close gate explicitly, then re-run):" >&2
  echo "  ${close_cmd}" >&2
  echo "================================================================" >&2
  exit 1
}

fail_with_gate_closed() {
  local step="$1"
  local hint="$2"
  if ! rh_is_gate_fully_closed >/dev/null 2>&1; then
    fail_gate_state_unknown "${step}" "${hint} (gate file could not be verified closed on disk)"
  fi
  ROLLBACK_EXIT_REPORTED=1
  local rerun_cmd=""
  rerun_cmd="$(format_rerun_cmd)"
  record_failure_journal_state "${step}" "closed" "${rerun_cmd}" "${hint}"
  echo "" >&2
  echo "================================================================" >&2
  echo "ROLLBACK B4 STOPPED AT STEP: ${step}" >&2
  echo "GATE STATE: CLOSED (${RH_ADMISSION_FILE})" >&2
  echo "MAINTENANCE ADMISSION GATE REMAINS CLOSED (${RH_ADMISSION_FILE})" >&2
  echo "Manual guidance: ${hint}" >&2
  echo "Next command (re-run after resolving the issue):" >&2
  echo "  ${rerun_cmd}" >&2
  echo "================================================================" >&2
  exit 1
}

fail_gate_open_journal_pending() {
  local step="$1"
  local hint="$2"
  ROLLBACK_EXIT_REPORTED=1
  local rerun_cmd=""
  rerun_cmd="$(format_rerun_cmd)"
  local finalize_cmd="PYTHONDONTWRITEBYTECODE=1 ${RH_PYTHON_BIN} -B ${RH_PREFLIGHT_PY} journal-set --repo ${RH_REPO_ROOT} phase=completed completed=true gate_state=open"
  echo "" >&2
  echo "================================================================" >&2
  echo "ROLLBACK B4 PARTIALLY COMPLETE AT STEP: ${step}" >&2
  echo "GATE STATE: OPEN (${BACKEND_URL} accepting requests)" >&2
  echo "ADMISSION GATE IS ALREADY OPEN AND VERIFIED (${BACKEND_URL} accepting requests)." >&2
  echo "ONLY handoff-journal.json phase=completed completed=true failed to write." >&2
  echo "Manual guidance: ${hint}" >&2
  echo "Next command (finalize journal directly):" >&2
  echo "  ${finalize_cmd}" >&2
  echo "Or re-run rollback to finalize idempotently:" >&2
  echo "  ${rerun_cmd}" >&2
  echo "================================================================" >&2
  exit 1
}

report_unexpected_exit() {
  local step="$1"
  local reason="$2"
  local code="$3"
  if [[ "${ROLLBACK_EXIT_REPORTED:-0}" -eq 1 || "${DRY_RUN:-0}" -eq 1 ]]; then
    return 0
  fi
  ROLLBACK_EXIT_REPORTED=1
  local rerun_cmd=""
  rerun_cmd="$(format_rerun_cmd)"
  local cur_gate=""
  cur_gate="$(detect_current_gate_state_label)"
  local next_cmd="${rerun_cmd}"
  local gate_banner="UNKNOWN (${RH_ADMISSION_FILE})"
  if [[ "${cur_gate}" == "closed" ]]; then
    gate_banner="CLOSED (${RH_ADMISSION_FILE})"
  elif [[ "${cur_gate}" == "open" ]]; then
    gate_banner="OPEN (${RH_ADMISSION_FILE})"
  else
    next_cmd="PYTHONDONTWRITEBYTECODE=1 ${RH_PYTHON_BIN} -B ${RH_PREFLIGHT_PY} gate-set --repo ${RH_REPO_ROOT} --paused true --pause-host-direct true --operation rollback_b4 --reason manual_emergency_close --no-db-lock && ${rerun_cmd}"
  fi
  if [[ "${ROLLBACK_INTENT_WRITTEN:-0}" -ne 1 ]]; then
    echo "" >&2
    echo "================================================================" >&2
    echo "ROLLBACK B4 INTERRUPTED BEFORE STATE CHANGE AT STEP: ${step}" >&2
    echo "GATE STATE: ${gate_banner} (unchanged)" >&2
    echo "未做任何改动 (ZERO state modified: handoff-journal.json, baseline-snapshot.json, admission gate, and services remain untouched)." >&2
    echo "Reason: ${reason} (exit=${code})" >&2
    echo "================================================================" >&2
    return 0
  fi
  record_failure_journal_state "${step}" "${cur_gate}" "${next_cmd}" "${reason} (exit=${code})"
  echo "" >&2
  echo "================================================================" >&2
  echo "ROLLBACK B4 STOPPED AT STEP: ${step}" >&2
  echo "GATE STATE: ${gate_banner}" >&2
  echo "Reason: ${reason} (exit=${code})" >&2
  echo "Next command:" >&2
  echo "  ${next_cmd}" >&2
  echo "================================================================" >&2
}

read_json_field() {
  local raw_json="$1"
  local field="$2"
  PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B - "${raw_json}" "${field}" <<'PY'
import json
import sys

d = json.loads(sys.argv[1])
val = d.get(sys.argv[2])
if isinstance(val, bool):
    print("1" if val else "0")
elif val is None:
    print("")
else:
    print(str(val))
PY
}

read_manifest_field() {
  local key="$1"
  PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B - "${SNAPSHOT_DIR}/snapshot-manifest.json" "${key}" <<'PY'
import json
import sys

m = json.loads(open(sys.argv[1], encoding="utf-8").read())
k = sys.argv[2]
if k == "plist_dir":
    print(m.get("plist_dir", ""))
else:
    print((m.get("files", {}).get(k, {}) or {}).get("source_path", ""))
PY
}

load_snapshot_manifest_paths() {
  SNAP_PLIST_DIR="$(read_manifest_field "plist_dir")"
  EFF_PLIST_DIR="${PLIST_DIR_OVERRIDE:-${SNAP_PLIST_DIR:-${RH_HOME}/Library/LaunchAgents}}"
  BRIDGE_PLIST="$(read_manifest_field "plist_bridge")"
  RH_PLIST="$(read_manifest_field "plist_research_host")"
  REPO_ENV_PATH="$(read_manifest_field "repo_env")"
  BRIDGE_ENV_PATH="$(read_manifest_field "bridge_env")"
  RH_ENV_PATH="$(read_manifest_field "research_host_env")"
  GP_ENV_PATH="$(read_manifest_field "guidepoint_env")"
  TOKENS_PATH="$(read_manifest_field "guidepoint_tokens")"

  if [[ -z "${BRIDGE_PLIST}" ]]; then BRIDGE_PLIST="${EFF_PLIST_DIR}/com.dalton.researchdata-bridge.plist"; fi
  if [[ -z "${RH_PLIST}" ]]; then RH_PLIST="${EFF_PLIST_DIR}/com.dalton.research-host.plist"; fi
  return 0
}

resolve_compose_args_array() {
  local env_override="${1:-}"
  COMPOSE_ARGS=()
  local compose_lines=""
  if [[ -n "${env_override}" && -f "${env_override}" ]]; then
    compose_lines="$(rh_compose_args --repo-env "${env_override}")" || return 1
  else
    compose_lines="$(rh_compose_args)" || return 1
  fi
  local line=""
  while IFS= read -r line; do
    if [[ -n "${line}" ]]; then
      COMPOSE_ARGS+=("${line}")
    fi
  done <<EOF
${compose_lines}
EOF
  return 0
}

PRE_RESTORE_BACKEND_TOKEN_FILE=""

cleanup_rollback() {
  if [[ -n "${PRE_RESTORE_BACKEND_TOKEN_FILE}" && -f "${PRE_RESTORE_BACKEND_TOKEN_FILE}" ]]; then
    rm -f "${PRE_RESTORE_BACKEND_TOKEN_FILE}" 2>/dev/null || true
  fi
  rh_release_ops_lock || true
}

on_exit_trap() {
  local rc=$?
  if [[ "${rc}" -ne 0 && "${ROLLBACK_CLEAN_EXIT:-0}" -ne 1 && "${ROLLBACK_EXIT_REPORTED:-0}" -ne 1 && "${DRY_RUN:-0}" -eq 0 ]]; then
    report_unexpected_exit "${CURRENT_STEP:-unknown}" "Unexpected error interrupted rollback" "${rc}"
  fi
  cleanup_rollback
}

on_signal_exit() {
  local sig="$1"
  local rc="$2"
  report_unexpected_exit "${CURRENT_STEP:-unknown}" "Interrupted by signal ${sig}" "${rc}"
  cleanup_rollback
  exit "${rc}"
}

run_guard_verify_and_load() {
  local verify_args=(--script "rollback_batch4_connectors.sh" --expected-stage "b4_pre" --json)
  if [[ -n "${SNAPSHOT_DIR}" ]]; then
    verify_args+=(--snapshot-dir "${SNAPSHOT_DIR}")
  fi
  if [[ -n "${EXPECTED_OPERATION_ID}" ]]; then
    verify_args+=(--operation-id "${EXPECTED_OPERATION_ID}")
  fi
  GUARD_JSON=""
  local guard_rc=0
  set +e
  GUARD_JSON="$(rh_verify_rollback_target "${verify_args[@]}" 2>&1)"
  guard_rc=$?
  set -e
  if [[ "${guard_rc}" -ne 0 ]]; then
    echo "ERROR: Batch 4 single-level rollback guard rejected request (zero state modified):" >&2
    echo "${GUARD_JSON}" >&2
    return 1
  fi
  SNAPSHOT_DIR="$(read_json_field "${GUARD_JSON}" "snapshot_dir")"
  POINTER_ALREADY_REVERTED="$(read_json_field "${GUARD_JSON}" "pointer_already_reverted")"
  EARLY_SWITCH_PENDING="$(read_json_field "${GUARD_JSON}" "early_switch_pending")"
  ACTIVE_BATCH="$(read_json_field "${GUARD_JSON}" "active_batch")"
  ORIGIN_TRANSITION="$(read_json_field "${GUARD_JSON}" "origin_transition")"
  GUARD_OPERATION_ID="$(read_json_field "${GUARD_JSON}" "operation_id")"
  GUARD_PREV_OPERATION_ID="$(read_json_field "${GUARD_JSON}" "previous_operation_id")"
  load_snapshot_manifest_paths
  return 0
}

if [[ "${DRY_RUN}" -eq 1 ]]; then
  run_guard_verify_and_load || exit 1
  dry_env="${SNAPSHOT_DIR}/files/repo.env"
  if [[ ! -f "${dry_env}" ]]; then
    dry_env="${REPO_ENV_PATH}"
  fi
  if ! resolve_compose_args_array "${dry_env}"; then
    echo "ERROR: failed to resolve Docker Compose arguments for ${RH_REPO_ROOT}" >&2
    exit 1
  fi
  HOLDER_JSON=""
  HOLDER_RC=0
  set +e
  HOLDER_JSON="$(rh_alphaengine_lock_holder \
    --bridge-url "${BRIDGE_URL}" \
    --research-host-url "${RESEARCH_HOST_URL}" \
    --bridge-env "${BRIDGE_ENV_PATH}" \
    --research-host-env "${RH_ENV_PATH}" 2>&1)"
  HOLDER_RC=$?
  set -e
  if [[ "${HOLDER_RC}" -ne 0 ]]; then
    echo "ERROR: failed to determine .alphaengine.owner.lock holder cleanly during --dry-run:" >&2
    echo "${HOLDER_JSON}" >&2
    exit 1
  fi
  DRY_BRANCH="$(read_json_field "${HOLDER_JSON}" "branch")"
  DRY_HOLDER="$(read_json_field "${HOLDER_JSON}" "holder")"
  echo "=== DRY-RUN: Batch 4 Connectors Rollback Plan (B4 -> b3b_steady) ==="
  echo "Snapshot: ${SNAPSHOT_DIR} (stage=b4_pre, SHA-256 verified)"
  echo "Detected live .alphaengine.owner.lock holder: ${DRY_HOLDER} (Branch ${DRY_BRANCH})"
  echo "Pointer already reverted: ${POINTER_ALREADY_REVERTED} (early_switch_pending=${EARLY_SWITCH_PENDING})"
  echo "1. Acquire .ops.lock, verify batch guard under lock, write handoff-journal (operation=rollback_b4, completed=false) and pending_transition, close & verify admission gate, wait backend idle"
  echo "2. Stop/prepare services by live .alphaengine.owner.lock holder (Branch ${DRY_BRANCH}):"
  echo "   - Early switch interruption (b3b->b4 pending, :8960 holds lock, config matches snapshot, b3b_steady probes pass): skip teardown/restore and directly clear pending_transition + reopen gate"
  echo "   - Branch A (:8951 holds lock): drain/stop :8960 first -> Guidepoint TTL<=60s refresh + POST :8951/admin/alphaengine/prepare-handoff -> stop :8951 -> wait both locks free"
  echo "   - Branch B (:8960 holds lock): Guidepoint TTL<=60s refresh + stop standby :8951 -> keep healthy unsealed matching :8960 online OR drain + prepare-handoff + stop :8960"
  echo "   - Branch C (both stopped / kernel lock confirmed free): verify receipt or preserve SQLite + WAL/SHM for :8960 native WAL recovery"
  echo "3. Restore b4_pre snapshot files (preserving live handoff-journal.json & newer Guidepoint tokens):"
  rh_snapshot_restore --snapshot-dir "${SNAPSHOT_DIR}" --stage "b4_pre" --preserve-live-journal --dry-run
  if [[ -n "${ARCHIVE_FILE}" ]]; then
    echo "   + Rollback migrated automations from archive: ${ARCHIVE_FILE}"
  fi
  echo "4. Start :8951 (verify Guidepoint lock held) and :8960 (verify AlphaEngine lock held & full mode)"
  echo "5. Force-recreate backend & edge containers (${DOCKER_BIN_EFF} compose ${COMPOSE_ARGS[*]} up -d --no-deps --force-recreate backend edge) and refresh active sandboxes"
  echo "6. Run b3b-steady live probes (dual locks, :8951 wiki/guidepoint/ingest, :8960 alphaengine/ingest-forward/ai-finance-prepare) and verify ${EDGE_URL}/version.json"
  echo "7. Atomically update baseline-snapshot.json (active_batch=b3b, rollback_snapshot_dir=null, pending_transition=null), then reopen admission gate & write completed=true"
  echo "=== DRY-RUN complete: zero files modified ==="
  exit 0
fi

# Acquire exclusive ops lock BEFORE reading/validating mutable batch state (eliminates TOCTOU)
trap on_exit_trap EXIT
trap 'on_signal_exit INT 130' INT
trap 'on_signal_exit TERM 143' TERM
trap 'on_signal_exit HUP 129' HUP
CURRENT_STEP="0/7 acquire-ops-lock"
rh_acquire_ops_lock "rollback_batch4_connectors" || { ROLLBACK_EXIT_REPORTED=1; exit 1; }

# Re-validate rollback target strictly UNDER .ops.lock
CURRENT_STEP="0/7 verify-rollback-target"
run_guard_verify_and_load || { ROLLBACK_EXIT_REPORTED=1; exit 1; }

# Reuse existing incomplete rollback_b4 operation_id (and linked previous_operation_id) ONLY on rollback resume;
# when starting a new rollback from switch_b4 (or Step-2 interrupted switch), always build the new rollback chain
# directly from the current switch operation_id (never inherit a stale previous_operation_id from an earlier round).
OP_ID=""
PREV_OP_ID=""
EXISTING_OP="$(PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B "${RH_PREFLIGHT_PY}" journal-read --repo "${RH_REPO_ROOT}" --key operation 2>/dev/null || true)"
EXISTING_COMPLETED="$(PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B "${RH_PREFLIGHT_PY}" journal-read --repo "${RH_REPO_ROOT}" --key completed 2>/dev/null || true)"
EXISTING_PROBES_VERIFIED="$(PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B "${RH_PREFLIGHT_PY}" journal-read --repo "${RH_REPO_ROOT}" --key b3b_probes_verified 2>/dev/null || true)"
if [[ "${EXISTING_OP}" == "rollback_b4" && "${EXISTING_COMPLETED}" == "false" ]]; then
  OP_ID="$(PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B "${RH_PREFLIGHT_PY}" journal-read --repo "${RH_REPO_ROOT}" --key operation_id 2>/dev/null || true)"
  PREV_OP_ID="${GUARD_PREV_OPERATION_ID:-}"
  if [[ -z "${PREV_OP_ID}" ]]; then
    PREV_OP_ID="$(PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B "${RH_PREFLIGHT_PY}" journal-read --repo "${RH_REPO_ROOT}" --key previous_operation_id 2>/dev/null || true)"
  fi
else
  if [[ -n "${GUARD_OPERATION_ID:-}" ]]; then
    PREV_OP_ID="${GUARD_OPERATION_ID}"
  fi
fi
if [[ -z "${OP_ID}" ]]; then
  OP_ID="$(PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B - <<'PY'
import secrets
print("rb4-" + secrets.token_hex(6))
PY
)"
fi

# Load persisted automation migration tracking from handoff-journal.json BEFORE mutating journal,
# baseline pointer, or closing the admission gate.
MIG_STATE="$(PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B "${RH_PREFLIGHT_PY}" journal-read --repo "${RH_REPO_ROOT}" --key automation_migration_state 2>/dev/null || true)"
MIG_OP_ID="$(PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B "${RH_PREFLIGHT_PY}" journal-read --repo "${RH_REPO_ROOT}" --key automation_migration_operation_id 2>/dev/null || true)"
MIG_PLAN_ID="$(PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B "${RH_PREFLIGHT_PY}" journal-read --repo "${RH_REPO_ROOT}" --key automation_migration_plan_id 2>/dev/null || true)"
MIG_PLAN_SHA256_RECORDED="$(PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B "${RH_PREFLIGHT_PY}" journal-read --repo "${RH_REPO_ROOT}" --key automation_migration_plan_sha256 2>/dev/null || true)"
MIG_ARCHIVE_RECORDED="$(PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B "${RH_PREFLIGHT_PY}" journal-read --repo "${RH_REPO_ROOT}" --key automation_migration_archive 2>/dev/null || true)"
MIG_RECEIPT_FILE="$(PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B "${RH_PREFLIGHT_PY}" journal-read --repo "${RH_REPO_ROOT}" --key automation_migration_receipt 2>/dev/null || true)"

# Distinguish leftover migration audit fields from an earlier completed rollback/cutover vs current operation chain.
# If the journal still holds an older operation's `rolled_back` / `not_needed` migration fields (or a completed
# prior non-switch_b4 journal while Step 2 already started a new pending switch), treat them as historical
# leftovers so they NEVER block or deadlock the new cutover's rollback.
CLEAR_STALE_MIG_FIELDS_ON_WRITE=0
MIG_OP_MATCHES_CHAIN=0
if [[ -z "${MIG_OP_ID}" ]]; then
  MIG_OP_MATCHES_CHAIN=1
elif [[ -n "${PREV_OP_ID}" && "${MIG_OP_ID}" == "${PREV_OP_ID}" ]]; then
  MIG_OP_MATCHES_CHAIN=1
elif [[ -n "${OP_ID}" && "${MIG_OP_ID}" == "${OP_ID}" ]]; then
  MIG_OP_MATCHES_CHAIN=1
fi

IS_PRIOR_COMPLETED_NON_CURRENT_JOURNAL=0
if [[ "${EXISTING_COMPLETED}" == "true" && "${EXISTING_OP}" != "switch_b4" ]]; then
  IS_PRIOR_COMPLETED_NON_CURRENT_JOURNAL=1
fi

if [[ ( "${MIG_STATE}" == "rolled_back" || "${MIG_STATE}" == "not_needed" ) && "${MIG_OP_MATCHES_CHAIN}" -ne 1 ]]; then
  echo "  Ignoring historical completed migration record from prior operation (${MIG_OP_ID}, state=${MIG_STATE}); not part of current operation chain (${PREV_OP_ID:-unset} / ${OP_ID})."
  MIG_STATE=""
  MIG_OP_ID=""
  MIG_PLAN_ID=""
  MIG_PLAN_SHA256_RECORDED=""
  MIG_ARCHIVE_RECORDED=""
  MIG_RECEIPT_FILE=""
  CLEAR_STALE_MIG_FIELDS_ON_WRITE=1
elif [[ "${IS_PRIOR_COMPLETED_NON_CURRENT_JOURNAL}" -eq 1 && ( -z "${MIG_STATE}" || "${MIG_STATE}" == "rolled_back" || "${MIG_STATE}" == "not_needed" ) ]]; then
  MIG_STATE=""
  MIG_OP_ID=""
  MIG_PLAN_ID=""
  MIG_PLAN_SHA256_RECORDED=""
  MIG_ARCHIVE_RECORDED=""
  MIG_RECEIPT_FILE=""
  CLEAR_STALE_MIG_FIELDS_ON_WRITE=1
fi

if [[ -z "${ARCHIVE_FILE}" ]]; then
  ARCHIVE_FILE="${MIG_ARCHIVE_RECORDED}"
fi
if [[ ${#PLAN_FILES[@]} -eq 0 && "${CLEAR_STALE_MIG_FIELDS_ON_WRITE}" -eq 0 ]]; then
  recorded_plans="$(PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B - "${RH_JOURNAL_FILE}" <<'PY'
import json
import sys
from pathlib import Path

p = Path(sys.argv[1])
if not p.is_file():
    sys.exit(0)
try:
    data = json.loads(p.read_text(encoding="utf-8"))
except Exception:
    sys.exit(0)
if not isinstance(data, dict):
    sys.exit(0)
raw = data.get("automation_migration_plan_files")
if isinstance(raw, list):
    for item in raw:
        s = str(item or "").strip()
        if s:
            print(s)
elif isinstance(raw, str) and raw.strip():
    for part in raw.split(","):
        s = part.strip()
        if s:
            print(s)
PY
)"
  while IFS= read -r _pf_line; do
    if [[ -n "${_pf_line}" ]]; then
      PLAN_FILES+=("${_pf_line}")
    fi
  done <<EOF
${recorded_plans}
EOF
fi

MIG_HAS_CURRENT_RECORD=0
if [[ -n "${MIG_STATE}" || -n "${MIG_OP_ID}" || -n "${MIG_ARCHIVE_RECORDED}" || -n "${MIG_RECEIPT_FILE}" ]]; then
  MIG_HAS_CURRENT_RECORD=1
fi

validate_migration_archive_and_plans() {
  local arch_path="$1"
  local expected_plan_id="$2"
  shift 2
  local err_out=""
  local rc=0
  set +e
  err_out="$(PYTHONPATH="${RH_REPO_ROOT}" PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B - "${MIGRATE_B4_PY}" "${arch_path}" "${expected_plan_id}" "$@" <<'PY' 2>&1
import importlib.util
import json
import sys
from pathlib import Path

mig_py = Path(sys.argv[1])
arch_path = Path(sys.argv[2])
expected_plan_id = sys.argv[3].strip()
plan_paths = [Path(p) for p in sys.argv[4:] if p.strip()]

try:
    archive_obj = json.loads(arch_path.read_text(encoding="utf-8"))
except Exception as exc:
    print(f"archive unreadable/invalid JSON ({arch_path}): {exc}")
    sys.exit(1)

if not isinstance(archive_obj, dict):
    print(f"archive must be a JSON object ({arch_path})")
    sys.exit(1)

arch_plan_id = str(archive_obj.get("plan_id") or "").strip()
if not arch_plan_id:
    print(f"archive missing plan_id ({arch_path})")
    sys.exit(1)
if expected_plan_id and arch_plan_id != expected_plan_id:
    print(f"archive plan_id mismatch: archive={arch_plan_id!r}, recorded journal plan_id={expected_plan_id!r}")
    sys.exit(1)

loaded_plans = []
for pp in plan_paths:
    if not pp.is_file():
        print(f"plan file missing: {pp}")
        sys.exit(1)
    try:
        p_obj = json.loads(pp.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"plan file unreadable/invalid JSON ({pp}): {exc}")
        sys.exit(1)
    if not isinstance(p_obj, dict):
        print(f"plan file must be a JSON object ({pp})")
        sys.exit(1)
    p_pid = str(p_obj.get("plan_id") or "").strip()
    if not p_pid:
        print(f"plan file missing plan_id ({pp})")
        sys.exit(1)
    if expected_plan_id and p_pid != expected_plan_id:
        print(f"plan file {pp} plan_id={p_pid!r} does not match recorded journal plan_id={expected_plan_id!r}")
        sys.exit(1)
    if p_pid != arch_plan_id:
        print(f"plan file {pp} plan_id={p_pid!r} does not match archive plan_id={arch_plan_id!r}")
        sys.exit(1)
    loaded_plans.append(p_obj)

if not mig_py.is_file():
    print(f"migration validator script missing: {mig_py}")
    sys.exit(1)

spec = importlib.util.spec_from_file_location("_dalton_mig_b4_validator", str(mig_py))
if spec is None or spec.loader is None:
    print(f"cannot load migration validator from {mig_py}")
    sys.exit(1)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

try:
    mod._validate_archive_payload(
        archive_obj,
        expected_plan=(loaded_plans if loaded_plans else None),
    )
except Exception as exc:
    print(f"archive/plan integrity verification failed: {exc}")
    sys.exit(1)
PY
)"
  rc=$?
  set -e
  if [[ "${rc}" -ne 0 ]]; then
    VALIDATION_ERR="${err_out}"
    return 1
  fi
  return 0
}

verify_zero_update_receipt() {
  local rec_path="$1"
  local expected_plan_id="${2:-}"
  [[ -n "${rec_path}" && -f "${rec_path}" ]] || { echo "missing"; return 0; }
  PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B - "${rec_path}" "${expected_plan_id}" <<'PY'
import json
import sys
from pathlib import Path

try:
    rec = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
except Exception:
    print("invalid")
    sys.exit(0)
if not isinstance(rec, dict):
    print("invalid")
    sys.exit(0)
expected_pid = sys.argv[2].strip()
rec_pid = str(rec.get("plan_id") or "").strip()
if expected_pid and rec_pid and rec_pid != expected_pid:
    print("invalid")
    sys.exit(0)
u_cnt = rec.get("updated_count")
s_cnt = rec.get("skipped_already_migrated_count")
if (
    isinstance(u_cnt, bool)
    or not isinstance(u_cnt, int)
    or isinstance(s_cnt, bool)
    or not isinstance(s_cnt, int)
):
    print("invalid")
    sys.exit(0)
ok = rec.get("archive_path") is None and u_cnt == 0 and s_cnt == 0
print("1" if ok else "0")
PY
}

# === ALL PRE-MUTATION REJECTION CHECKS (BEFORE writing journal, baseline pointer, or closing gate) ===
CURRENT_STEP="0/7 verify-migration-state"

# 1) Operation binding check for active migration state (pending/applied/non-historical)
if [[ -n "${MIG_OP_ID}" ]]; then
  mig_op_matches=0
  if [[ -n "${PREV_OP_ID}" && "${MIG_OP_ID}" == "${PREV_OP_ID}" ]]; then
    mig_op_matches=1
  elif [[ -n "${OP_ID}" && "${MIG_OP_ID}" == "${OP_ID}" ]]; then
    mig_op_matches=1
  elif [[ -z "${PREV_OP_ID}" ]]; then
    mig_op_matches=1
  fi
  if [[ "${mig_op_matches}" -ne 1 ]]; then
    fail_pre_mutation_reject \
      "0/7 verify-migration-operation-id" \
      "handoff-journal.json 中的未完成迁移记录 automation_migration_operation_id=${MIG_OP_ID} (state=${MIG_STATE:-unset}) 与当前操作链 (prev=${PREV_OP_ID:-unset}, rollback=${OP_ID}) 不一致，拒绝修改日志或落闸。请核对当前切换与数据库迁移状态后再操作。" \
      "PYTHONDONTWRITEBYTECODE=1 ${RH_PYTHON_BIN} -B ${RH_PREFLIGHT_PY} journal-read --repo ${RH_REPO_ROOT}"
  fi
fi

# 2) Explicit --archive MUST be verifiably bound to a migration recorded for the current operation chain
if [[ "${EXPLICIT_ARCHIVE_CLI}" -eq 1 ]]; then
  if [[ "${MIG_HAS_CURRENT_RECORD}" -ne 1 ]]; then
    no_arch_cmd="bash ${ROLLBACK_RERUN_SCRIPT}"
    if [[ -n "${SNAPSHOT_DIR}" ]]; then
      no_arch_cmd="${no_arch_cmd} ${SNAPSHOT_DIR}"
    fi
    fail_pre_mutation_reject \
      "0/7 verify-migration-archive-binding" \
      "当前切换操作未在 handoff-journal.json 中登记定时任务迁移记录，拒绝接受未绑定的显式 --archive (${ARCHIVE_FILE}) 以防误用上一轮旧存档。如确认本次切换未执行定时任务迁移，请去掉 --archive 重新运行一键回滚。" \
      "${no_arch_cmd}"
  fi
  if [[ -n "${MIG_ARCHIVE_RECORDED}" && -n "${ARCHIVE_FILE}" ]]; then
    arch_path_match="$(PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B - "${ARCHIVE_FILE}" "${MIG_ARCHIVE_RECORDED}" <<'PY' 2>/dev/null || echo "0"
import sys
from pathlib import Path
try:
    p1 = Path(sys.argv[1]).expanduser().resolve()
    p2 = Path(sys.argv[2]).expanduser().resolve()
    print("1" if p1 == p2 else "0")
except Exception:
    print("0")
PY
)"
    if [[ "${arch_path_match}" != "1" ]]; then
      fail_pre_mutation_reject \
        "0/7 verify-migration-archive-binding" \
        "显式传入的 --archive (${ARCHIVE_FILE}) 与当前操作在 handoff-journal.json 中登记的 automation_migration_archive (${MIG_ARCHIVE_RECORDED}) 不一致，拒绝修改日志或落闸。"
    fi
  fi
fi

# 3) Decide whether automation migration still requires rollback & verify archive/receipt/unapplied DB BEFORE any mutation
MIGRATION_NEEDS_ROLLBACK=0
MIG_MARK_ROLLED_BACK_AFTER_JOURNAL=0
if [[ "${MIG_STATE}" == "rolled_back" || "${MIG_STATE}" == "not_needed" ]]; then
  if [[ "${EXPLICIT_ARCHIVE_CLI}" -eq 1 && -n "${ARCHIVE_FILE}" ]]; then
    if [[ ! -f "${ARCHIVE_FILE}" ]]; then
      fail_pre_mutation_reject \
        "0/7 verify-migration-archive" \
        "显式传入的 --archive (${ARCHIVE_FILE}) 在磁盘上不存在（即使 automation_migration_state=${MIG_STATE}），拒绝修改日志或落闸。"
    fi
    VALIDATION_ERR=""
    if ! validate_migration_archive_and_plans "${ARCHIVE_FILE}" "${MIG_PLAN_ID}" ${PLAN_FILES[@]+"${PLAN_FILES[@]}"}; then
      fail_pre_mutation_reject \
        "0/7 verify-migration-archive" \
        "显式 --archive/plan 校验失败 (${VALIDATION_ERR})，拒绝修改日志或落闸。"
    fi
    echo "  Automation migration state is already '${MIG_STATE}'; verified archive binding and skipping repeat DB rollback/teardown."
  fi
  MIGRATION_NEEDS_ROLLBACK=0
elif [[ "${MIG_STATE}" == "pending" || "${MIG_STATE}" == "applied" ]]; then
  MIGRATION_NEEDS_ROLLBACK=1
elif [[ -z "${MIG_STATE}" && -n "${ARCHIVE_FILE}" ]]; then
  MIGRATION_NEEDS_ROLLBACK=1
elif [[ -n "${MIG_STATE}" ]]; then
  MIGRATION_NEEDS_ROLLBACK=1
fi

if [[ "${MIGRATION_NEEDS_ROLLBACK}" -eq 1 ]]; then
  if [[ -n "${ARCHIVE_FILE}" && -f "${ARCHIVE_FILE}" ]]; then
    VALIDATION_ERR=""
    if ! validate_migration_archive_and_plans "${ARCHIVE_FILE}" "${MIG_PLAN_ID}" ${PLAN_FILES[@]+"${PLAN_FILES[@]}"}; then
      fail_pre_mutation_reject \
        "0/7 verify-migration-archive" \
        "迁移存档或计划文件完整性校验失败 (${ARCHIVE_FILE}: ${VALIDATION_ERR})，拒绝修改日志或落闸；请核对存档与计划文件后重跑。"
    fi
  else
    zero_migrated_verified="$(verify_zero_update_receipt "${MIG_RECEIPT_FILE}" "${MIG_PLAN_ID}")"
    if [[ "${zero_migrated_verified}" == "invalid" ]]; then
      fail_pre_mutation_reject \
        "0/7 verify-migration-receipt" \
        "已登记的定时任务迁移回执 (${MIG_RECEIPT_FILE}) 损坏、字段类型非法或与 plan_id=${MIG_PLAN_ID:-any} 不一致，拒绝修改日志或落闸；请核查数据库与回执后重跑。"
    elif [[ "${zero_migrated_verified}" == "1" ]]; then
      echo "  Automation migration receipt confirms 0 rows updated and no archive required; will record rolled_back."
      MIG_MARK_ROLLED_BACK_AFTER_JOURNAL=1
      MIG_STATE="rolled_back"
      MIGRATION_NEEDS_ROLLBACK=0
    elif [[ "${MIG_STATE}" == "pending" && ${#PLAN_FILES[@]} -gt 0 ]]; then
      plan_bind_err=""
      plan_bind_err="$(PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B - \
        "${RH_JOURNAL_FILE}" "${MIG_PLAN_ID}" "${MIG_PLAN_SHA256_RECORDED}" "${PLAN_FILES[@]}" <<'PY' 2>&1 || true
import hashlib
import json
import sys
from pathlib import Path

journal_path = Path(sys.argv[1])
expected_plan_id = str(sys.argv[2] or "").strip()
expected_plan_sha_raw = str(sys.argv[3] or "").strip()
passed_paths = [str(p) for p in sys.argv[4:] if str(p).strip()]

def _compute_plan_sha256(obj):
    body = {k: v for k, v in obj.items() if k != "plan_sha256"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()

def _parse_recorded_paths(j_path):
    if not j_path.is_file():
        return []
    try:
        data = json.loads(j_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    raw = data.get("automation_migration_plan_files")
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        return [p.strip() for p in raw.split(",") if p.strip()]
    return []

def _parse_expected_shas(raw_sha):
    if not raw_sha:
        return []
    if raw_sha.startswith("["):
        try:
            arr = json.loads(raw_sha)
            if isinstance(arr, list):
                return [str(x).strip().lower() for x in arr if str(x).strip()]
        except Exception:
            pass
    return [p.strip().lower() for p in raw_sha.split(",") if p.strip()]

recorded_raw = _parse_recorded_paths(journal_path)
if not recorded_raw:
    print("ERR:handoff-journal.json 未登记 automation_migration_plan_files，无法核验 --plan-file 归属")
    sys.exit(0)

try:
    recorded_resolved = sorted({str(Path(p).expanduser().resolve()) for p in recorded_raw})
    passed_resolved = sorted({str(Path(p).expanduser().resolve()) for p in passed_paths})
except Exception as exc:
    print(f"ERR:计划文件路径解析失败 ({exc})")
    sys.exit(0)

if passed_resolved != recorded_resolved:
    print(
        f"ERR:传入的 --plan-file 集合与登记不一致；应传入已登记的计划文件: {', '.join(recorded_raw)}"
    )
    sys.exit(0)

expected_shas = _parse_expected_shas(expected_plan_sha_raw)
actual_shas = []
total_apply_rows = 0

for pf_str in passed_paths:
    pf = Path(pf_str)
    if not pf.is_file():
        print(f"ERR:计划文件不存在 ({pf_str})；请找回已登记的计划文件: {', '.join(recorded_raw)}")
        sys.exit(0)
    try:
        plan_obj = json.loads(pf.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"ERR:计划文件不是合法 JSON ({pf_str}: {exc})")
        sys.exit(0)
    if not isinstance(plan_obj, dict) or plan_obj.get("schema_version") not in (1, 2):
        print(f"ERR:计划文件 schema_version 非法 ({pf_str}: {plan_obj.get('schema_version')!r})")
        sys.exit(0)
    pid = str(plan_obj.get("plan_id") or "").strip()
    if not pid:
        print(f"ERR:计划文件缺少 plan_id ({pf_str})")
        sys.exit(0)
    if expected_plan_id and pid != expected_plan_id:
        print(
            f"ERR:计划文件 plan_id={pid} 与登记的 automation_migration_plan_id={expected_plan_id} 不一致；"
            f"应传入已登记的计划文件: {', '.join(recorded_raw)}"
        )
        sys.exit(0)
    recorded_in_file = str(plan_obj.get("plan_sha256") or "").strip().lower()
    computed = _compute_plan_sha256(plan_obj).lower()
    if not recorded_in_file or recorded_in_file != computed:
        print(f"ERR:计划文件内容摘要校验失败 ({pf_str}: 声明 {recorded_in_file or '空'} != 实际 {computed})")
        sys.exit(0)
    rows = plan_obj.get("rows")
    if not isinstance(rows, list):
        print(f"ERR:计划文件缺少 rows 列表 ({pf_str})")
        sys.exit(0)
    for row in rows:
        if isinstance(row, dict) and str(row.get("decision") or "").strip().lower() == "apply":
            total_apply_rows += 1
    actual_shas.append(computed)

if expected_shas:
    if sorted(actual_shas) != sorted(expected_shas):
        print(
            f"ERR:计划文件内容摘要与登记的 automation_migration_plan_sha256 不一致 "
            f"(实际={','.join(sorted(actual_shas))}, 登记={','.join(sorted(expected_shas))})；"
            f"应传入原始已审阅的计划文件: {', '.join(recorded_raw)}"
        )
        sys.exit(0)
elif total_apply_rows == 0:
    print(
        f"ERR:计划文件全部为 skip（0 条 apply 行）且缺少 automation_migration_plan_sha256 绑定，"
        f"拒绝仅凭空计划放行 --verify-unapplied；应传入原始已审阅计划文件: {', '.join(recorded_raw)}"
    )
    sys.exit(0)

print("OK")
PY
)"
      if [[ "${plan_bind_err}" != "OK" ]]; then
        plan_bind_reason="${plan_bind_err#ERR:}"
        fail_pre_mutation_reject \
          "0/7 verify-migration-plan-binding" \
          "${plan_bind_reason:-计划文件归属与摘要核验失败}，拒绝查询数据库、改写日志或落闸。"
      fi
      echo "  Migration state is pending with no archive on disk; verified plan binding/digests and running read-only --verify-unapplied check before mutating state..."
      verify_cmd=()
      if [[ -n "${DALTON_MIGRATE_B4_BIN:-}" ]]; then
        verify_cmd=("${DALTON_MIGRATE_B4_BIN}" --verify-unapplied)
      else
        verify_cmd=("${RH_PYTHON_BIN}" "${MIGRATE_B4_PY}" --verify-unapplied)
      fi
      for pf in "${PLAN_FILES[@]}"; do
        verify_cmd+=(--plan-file "${pf}")
      done
      verify_rc=0
      set +e
      PYTHONPATH="${RH_REPO_ROOT}" "${verify_cmd[@]}" >/dev/null 2>&1
      verify_rc=$?
      set -e
      if [[ "${verify_rc}" -eq 0 ]]; then
        echo "  Read-only DB verification confirmed 0 rows were modified by --apply; will record automation_migration_state=rolled_back."
        MIG_MARK_ROLLED_BACK_AFTER_JOURNAL=1
        MIG_STATE="rolled_back"
        MIGRATION_NEEDS_ROLLBACK=0
      else
        fail_pre_mutation_reject \
          "0/7 rollback-automations-archive-missing" \
          "定时任务迁移状态为 pending、存档缺失且只读 --verify-unapplied 未能证明数据库未改动 (rc=${verify_rc})，拒绝修改日志或落闸；请先核查 automations 表并找回存档后再重跑。"
      fi
    else
      fail_pre_mutation_reject \
        "0/7 rollback-automations-archive-missing" \
        "已登记定时任务迁移 (state=${MIG_STATE:-explicit}, archive=${ARCHIVE_FILE:-unset}) 但存档文件缺失或不可读，且无有效零更新回执，拒绝修改日志或落闸；请先核实或找回存档后再重跑。"
    fi
  fi
fi

gate_set_extra=()
if [[ "${NO_DB_LOCK}" -eq 1 ]]; then
  gate_set_extra+=(--no-db-lock)
fi

run_gate_set() {
  if [[ ${#gate_set_extra[@]} -gt 0 ]]; then
    rh_gate_set "$@" "${gate_set_extra[@]}" >/dev/null
  else
    rh_gate_set "$@" >/dev/null
  fi
}

LAST_CLOSE_USED_NO_DB_LOCK=0

run_locked_gate_set_with_timeout() {
  local timeout_s="$1"
  shift
  rh_paths
  local marker=""
  marker="$(mktemp "${TMPDIR:-/tmp}/dalton_gate_to.XXXXXX")" || return 1
  rm -f "${marker}"
  PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B "${RH_PREFLIGHT_PY}" gate-set \
    --repo "${RH_REPO_ROOT}" \
    --lock-timeout-s "${timeout_s}" \
    "$@" >/dev/null &
  local cmd_pid=$!
  (
    sleep_pid=""
    trap 'if [[ -n "${sleep_pid}" ]]; then kill "${sleep_pid}" 2>/dev/null || true; fi; exit 0' TERM INT
    sleep "${timeout_s}" &
    sleep_pid=$!
    wait "${sleep_pid}" 2>/dev/null || exit 0
    if kill -0 "${cmd_pid}" 2>/dev/null; then
      : > "${marker}"
      kill -TERM "${cmd_pid}" 2>/dev/null || true
      sleep 1 &
      sleep_pid=$!
      wait "${sleep_pid}" 2>/dev/null || exit 0
      if kill -0 "${cmd_pid}" 2>/dev/null; then
        kill -KILL "${cmd_pid}" 2>/dev/null || true
      fi
    fi
  ) </dev/null >/dev/null 2>&1 &
  local timer_pid=$!
  local rc=0
  set +e
  wait "${cmd_pid}"
  rc=$?
  set -e
  kill "${timer_pid}" 2>/dev/null || true
  wait "${timer_pid}" 2>/dev/null || true
  if [[ -f "${marker}" ]]; then
    rm -f "${marker}"
    return 124
  fi
  rm -f "${marker}"
  return "${rc}"
}

close_gate_with_emergency_fallback() {
  local reason="$1"
  LAST_CLOSE_USED_NO_DB_LOCK=0
  if [[ "${NO_DB_LOCK}" -eq 1 ]]; then
    rh_gate_set --paused true --pause-host-direct true --operation rollback_b4 --reason "${reason}" --no-db-lock >/dev/null || return 1
    rh_is_gate_fully_closed || return 1
    return 0
  fi
  local locked_rc=0
  set +e
  run_locked_gate_set_with_timeout "${GATE_CLOSE_LOCK_TIMEOUT}" \
    --paused true --pause-host-direct true --operation rollback_b4 --reason "${reason}"
  locked_rc=$?
  set -e
  if [[ "${locked_rc}" -ne 0 ]]; then
    if [[ "${locked_rc}" -eq 124 ]]; then
      echo "  WARN: locked gate close timed out after ${GATE_CLOSE_LOCK_TIMEOUT}s; falling back to emergency --no-db-lock write..." >&2
    else
      echo "  WARN: locked gate close failed (rc=${locked_rc}); falling back to emergency --no-db-lock write..." >&2
    fi
    if rh_gate_set --paused true --pause-host-direct true --operation rollback_b4 --reason "${reason}" --no-db-lock >/dev/null; then
      LAST_CLOSE_USED_NO_DB_LOCK=1
    else
      return 1
    fi
  fi
  rh_is_gate_fully_closed || return 1
  return 0
}

# Step 1: Record rollback_b4 intent + pending_transition, close gate, verify migration state, wait idle
echo "[1/7] Recording rollback_b4 intent, closing admission gate, and waiting for idle..."

# Write incomplete journal FIRST so any interruption during rollback is re-entrant,
# linking `previous_operation_id` so the guard accepts mid-registration reruns for the same operation chain.
CURRENT_STEP="1/7 write-journal"
journal_init_pairs=(
  operation=rollback_b4
  operation_id="${OP_ID}"
  snapshot_dir="${SNAPSHOT_DIR}"
  phase=closing_gate
  completed=false
  gate_state=closing
  alphaengine_target_owner=legacy_bridge_8960
)
if [[ -n "${ORIGIN_TRANSITION}" ]]; then
  journal_init_pairs+=(origin_transition="${ORIGIN_TRANSITION}")
fi
if [[ -n "${PREV_OP_ID}" ]]; then
  journal_init_pairs+=(previous_operation_id="${PREV_OP_ID}")
fi
if [[ "${CLEAR_STALE_MIG_FIELDS_ON_WRITE}" -eq 1 ]]; then
  journal_init_pairs+=(
    automation_migration_operation_id=null
    automation_migration_state=null
    automation_migration_plan_id=null
    automation_migration_plan_sha256=null
    automation_migration_archive=null
    automation_migration_receipt=null
    automation_migration_plan_files=null
  )
elif [[ "${MIG_MARK_ROLLED_BACK_AFTER_JOURNAL}" -eq 1 ]]; then
  journal_init_pairs+=(automation_migration_state=rolled_back)
fi
rh_journal_set "${journal_init_pairs[@]}" >/dev/null \
  || fail_pre_gate_registration "1/7 write-journal" "Failed to persist rollback_b4 intent to handoff-journal.json."
ROLLBACK_INTENT_WRITTEN=1

# Always persist rollback pending_transition BEFORE closing the admission gate (unless pointer already reverted),
# preserving origin_transition & previous_operation_id so reruns still recognize the same operation chain.
if [[ "${POINTER_ALREADY_REVERTED}" != "1" ]]; then
  CURRENT_STEP="1/7 write-pending-transition"
  PENDING_JSON="$(PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B - "${SNAPSHOT_DIR}" "${OP_ID}" "${ORIGIN_TRANSITION}" "${PREV_OP_ID}" <<'PY'
import json
import sys
obj = {
    "op": "rollback",
    "from_batch": "b4",
    "to_batch": "b3b",
    "snapshot_dir": sys.argv[1],
    "operation_id": sys.argv[2],
}
if sys.argv[3]:
    obj["origin_transition"] = sys.argv[3]
if sys.argv[4]:
    obj["previous_operation_id"] = sys.argv[4]
print(json.dumps(obj, ensure_ascii=False))
PY
)"
  rh_baseline_set --pending-transition-json "${PENDING_JSON}" >/dev/null \
    || fail_pre_gate_registration "1/7 write-pending-transition" "Failed to persist pending_transition to baseline-snapshot.json."
fi

CURRENT_STEP="1/7 close-gate"
GATE_CLOSE_STARTED=1
if ! close_gate_with_emergency_fallback "manual_rollback_batch4_connectors"; then
  fail_gate_state_unknown "1/7 close-gate" "Could not write or verify closed maintenance-admission.json."
fi
rh_journal_set gate_state=closed >/dev/null || true

SNAPSHOT_REPO_ENV="${SNAPSHOT_DIR}/files/repo.env"
LIVE_REPO_ENV="${REPO_ENV_PATH:-${RH_REPO_ROOT}/.env}"

preserve_pre_restore_backend_token() {
  [[ -n "${LIVE_REPO_ENV}" && -f "${LIVE_REPO_ENV}" ]] || return 0
  if [[ -f "${SNAPSHOT_REPO_ENV}" ]] && cmp -s "${LIVE_REPO_ENV}" "${SNAPSHOT_REPO_ENV}"; then
    return 0
  fi
  if [[ -z "${PRE_RESTORE_BACKEND_TOKEN_FILE}" ]]; then
    PRE_RESTORE_BACKEND_TOKEN_FILE="$(mktemp "${TMPDIR:-/tmp}/dalton_b4_pre_restore_token.XXXXXX")" || return 1
    chmod 0600 "${PRE_RESTORE_BACKEND_TOKEN_FILE}" || return 1
  fi
  PYTHONDONTWRITEBYTECODE=1 "${RH_PYTHON_BIN}" -B - \
    "${LIVE_REPO_ENV}" "${SNAPSHOT_REPO_ENV}" "${PRE_RESTORE_BACKEND_TOKEN_FILE}" <<'PY'
import os
import re
import secrets
import sys
from pathlib import Path

def _strip_val(raw_val: str) -> str:
    val = raw_val.strip()
    if not val:
        return ""
    if val[0] == '"':
        end = val.find('"', 1)
        return val[1:end] if end > 0 else val[1:]
    if val[0] == "'":
        end = val.find("'", 1)
        return val[1:end] if end > 0 else val[1:]
    return re.sub(r"[ \t]+#.*$", "", val).strip()

def _parse_service_token(path: Path) -> str:
    if not path.is_file():
        return ""
    tok = ""
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, val = line.split("=", 1)
        if key.strip() == "INTERNAL_SERVICE_TOKEN":
            tok = _strip_val(val).strip()
    return tok

live_path = Path(sys.argv[1])
snap_path = Path(sys.argv[2])
out_path = Path(sys.argv[3])
if out_path.is_symlink():
    raise SystemExit(f"ERROR: refusing symlink pre-restore token file: {out_path}")
live_tok = _parse_service_token(live_path)
snap_tok = _parse_service_token(snap_path) if snap_path.is_file() else ""
if not live_tok or live_tok == snap_tok:
    sys.exit(0)
out_path.parent.mkdir(parents=True, exist_ok=True)
tmp_path = out_path.parent / f".pre-restore-backend-token.{os.getpid()}.{secrets.token_hex(4)}.tmp"
fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(f"INTERNAL_SERVICE_TOKEN={live_tok}\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, out_path)
except BaseException:
    try:
        if tmp_path.exists():
            tmp_path.unlink()
    except OSError:
        pass
    raise
PY
}

pre_verify_args=(
  --expected-paused true
  --backend-url "${BACKEND_URL}"
  --container-name "${CONTAINER_NAME}"
  --deadline-s "${GATE_VERIFY_TIMEOUT}"
  --allow-unavailable
  --fallback-container-env
)
if [[ -f "${SNAPSHOT_REPO_ENV}" ]]; then
  pre_verify_args+=(--repo-env "${SNAPSHOT_REPO_ENV}")
  if [[ -f "${PRE_RESTORE_BACKEND_TOKEN_FILE}" && ! -L "${PRE_RESTORE_BACKEND_TOKEN_FILE}" ]]; then
    pre_verify_args+=(--fallback-repo-env "${PRE_RESTORE_BACKEND_TOKEN_FILE}")
  fi
  if [[ -n "${LIVE_REPO_ENV}" && -f "${LIVE_REPO_ENV}" ]]; then
    pre_verify_args+=(--fallback-repo-env "${LIVE_REPO_ENV}")
  fi
elif [[ -n "${LIVE_REPO_ENV}" ]]; then
  pre_verify_args+=(--repo-env "${LIVE_REPO_ENV}")
fi
rh_gate_verify "${pre_verify_args[@]}" >/dev/null \
  || fail_gate_state_unknown "1/7 verify-gate" "Backend rejected closed-gate verification; gate file remains closed."

gate_verify_extra=()
if [[ -n "${REPO_ENV_PATH}" ]]; then
  gate_verify_extra+=(--repo-env "${REPO_ENV_PATH}")
fi
run_gate_verify() {
  if [[ ${#gate_verify_extra[@]} -gt 0 ]]; then
    rh_gate_verify "$@" "${gate_verify_extra[@]}"
  else
    rh_gate_verify "$@"
  fi
}

probe_args=(
  --target b3b-steady
  --backend-url "${BACKEND_URL}"
  --bridge-url "${BRIDGE_URL}"
  --research-host-url "${RESEARCH_HOST_URL}"
  --timeout "${PROBE_TIMEOUT}"
  --retries "${PROBE_RETRIES}"
  --retry-delay "${PROBE_RETRY_DELAY}"
)
if [[ -n "${REPO_ENV_PATH}" ]]; then probe_args+=(--repo-env "${REPO_ENV_PATH}"); fi
if [[ -n "${BRIDGE_ENV_PATH}" ]]; then probe_args+=(--bridge-env "${BRIDGE_ENV_PATH}"); fi
if [[ -n "${RH_ENV_PATH}" ]]; then probe_args+=(--research-host-env "${RH_ENV_PATH}"); fi

fe_verify_args=(
  --edge-url "${EDGE_URL}"
  --snapshot-dir "${SNAPSHOT_DIR}"
  --timeout "${PROBE_TIMEOUT}"
)
if [[ -n "${REPO_ENV_PATH}" ]]; then fe_verify_args+=(--repo-env "${REPO_ENV_PATH}"); fi

check_b3b_steady_intact_for_safe_reopen() {
  [[ "${MIGRATION_NEEDS_ROLLBACK}" -eq 0 ]] || return 1
  local h_json=""
  local h_rc=0
  set +e
  h_json="$(rh_alphaengine_lock_holder \
    --bridge-url "${BRIDGE_URL}" \
    --research-host-url "${RESEARCH_HOST_URL}" \
    --bridge-env "${BRIDGE_ENV_PATH}" \
    --research-host-env "${RH_ENV_PATH}" \
    --operation-id "${OP_ID}" 2>&1)"
  h_rc=$?
  set -e
  [[ "${h_rc}" -eq 0 ]] || return 1
  local h_branch=""
  local h_br_sealed=""
  local h_rh_alive=""
  h_branch="$(read_json_field "${h_json}" "branch")"
  h_br_sealed="$(read_json_field "${h_json}" "bridge_draining_or_sealed")"
  h_rh_alive="$(read_json_field "${h_json}" "research_host_alive")"
  [[ "${h_branch}" == "B" && "${h_br_sealed}" == "0" && "${h_rh_alive}" == "1" ]] || return 1
  [[ -f "${SNAPSHOT_DIR}/files/repo.env" ]] && cmp -s "${SNAPSHOT_DIR}/files/repo.env" "${LIVE_REPO_ENV}" || return 1
  if [[ -f "${SNAPSHOT_DIR}/files/researchdata-bridge.env" ]]; then
    cmp -s "${SNAPSHOT_DIR}/files/researchdata-bridge.env" "${BRIDGE_ENV_PATH}" || return 1
  fi
  if [[ -f "${SNAPSHOT_DIR}/files/research-host.env" ]]; then
    cmp -s "${SNAPSHOT_DIR}/files/research-host.env" "${RH_ENV_PATH}" || return 1
  fi
  if [[ -f "${SNAPSHOT_DIR}/files/plists/com.dalton.researchdata-bridge.plist" ]]; then
    cmp -s "${SNAPSHOT_DIR}/files/plists/com.dalton.researchdata-bridge.plist" "${BRIDGE_PLIST}" || return 1
  fi
  if [[ -f "${SNAPSHOT_DIR}/files/plists/com.dalton.research-host.plist" ]]; then
    cmp -s "${SNAPSHOT_DIR}/files/plists/com.dalton.research-host.plist" "${RH_PLIST}" || return 1
  fi
  rh_probe_services "${probe_args[@]}" >/dev/null 2>&1 || return 1
  rh_verify_frontend_version "${fe_verify_args[@]}" >/dev/null 2>&1 || return 1
  return 0
}

# Fast convergence for Breakpoint #3 (baseline-snapshot.json already reverted to b3b before gate reopen)
# and Breakpoint #1 (early switch interruption: only gate closed, b3b->b4 pending).
FAST_REOPEN_OK=0
if [[ "${POINTER_ALREADY_REVERTED}" == "1" && "${MIGRATION_NEEDS_ROLLBACK}" -eq 0 ]]; then
  echo "  Detected pointer_already_reverted=true (incomplete rollback_b4 before gate reopen); verifying b3b_steady probes..."
  if rh_probe_services "${probe_args[@]}" >/dev/null 2>&1 && rh_verify_frontend_version "${fe_verify_args[@]}" >/dev/null 2>&1; then
    echo "  b3b_steady probes and frontend version already healthy; converging directly to gate reopen."
    FAST_REOPEN_OK=1
  else
    echo "  b3b_steady probes not yet healthy; executing full idempotent restore path..."
  fi
elif [[ "${EARLY_SWITCH_PENDING}" == "1" && "${MIGRATION_NEEDS_ROLLBACK}" -eq 0 ]]; then
  echo "  Detected early switch interruption (active_batch=b3b, origin b3b->b4); verifying :8960 lock, snapshot config parity, and b3b_steady probes..."
  if check_b3b_steady_intact_for_safe_reopen; then
    echo "  :8960 still holds .alphaengine.owner.lock, config matches SNAP_B4_DIR, and b3b_steady probes pass; skipping teardown/restore and converging directly to clear pending_transition + reopen gate."
    FAST_REOPEN_OK=1
  else
    echo "  Early fast-reopen conditions not all met; executing full idempotent restore path..."
  fi
elif [[ "${EXISTING_OP}" == "rollback_b4" && "${EXISTING_COMPLETED}" == "false" && "${EXISTING_PROBES_VERIFIED}" == "true" && "${MIGRATION_NEEDS_ROLLBACK}" -eq 0 ]]; then
  echo "  Detected prior rollback already verified b3b_steady services/containers/probes (b3b_probes_verified=true); re-verifying intact state before updating baseline pointer..."
  if check_b3b_steady_intact_for_safe_reopen; then
    echo "  b3b_steady lock, snapshot config parity, probes, and frontend version remain intact; skipping repeat teardown/restore and resuming directly at Step 7."
    FAST_REOPEN_OK=1
  else
    echo "  State changed since prior probe verification; executing full idempotent restore path..."
  fi
fi

if [[ "${FAST_REOPEN_OK}" -eq 0 ]]; then
  if [[ "${SKIP_IDLE_WAIT}" -eq 0 ]]; then
    echo "  Waiting for active database threads and data tasks to become idle (max ${IDLE_WAIT_SECONDS}s)..."
    idle_rc=0
    set +e
    PYTHON_BIN="${RH_PYTHON_BIN}" DOCKER_BIN="${DOCKER_BIN_EFF}" CURL_BIN="${CURL_BIN_EFF}" \
      bash "${WAIT_IDLE_SH}" --max-wait-seconds "${IDLE_WAIT_SECONDS}"
    idle_rc=$?
    set -e
    if [[ "${idle_rc}" -ne 0 ]]; then
      if check_b3b_steady_intact_for_safe_reopen; then
        echo "  wait_backend_idle timed out, but b3b_steady is verified completely intact (all probes + config + lock + frontend pass); safely converging to reopen gate."
        FAST_REOPEN_OK=1
      else
        fail_with_gate_closed "1/7 wait-backend-idle" "Database still has active work after ${IDLE_WAIT_SECONDS}s and b3b_steady is not confirmed intact."
      fi
    fi
  else
    echo "  Skipping database idle wait (--skip-idle-wait)."
  fi
fi

if [[ "${FAST_REOPEN_OK}" -eq 0 ]]; then
  drain_common_args=()
  if [[ -n "${EFF_PLIST_DIR}" ]]; then drain_common_args+=(--plist-dir "${EFF_PLIST_DIR}"); fi
  if [[ -n "${REPO_ENV_PATH}" ]]; then drain_common_args+=(--repo-env "${REPO_ENV_PATH}"); fi
  if [[ -n "${BRIDGE_ENV_PATH}" ]]; then drain_common_args+=(--bridge-env "${BRIDGE_ENV_PATH}"); fi
  if [[ -n "${RH_ENV_PATH}" ]]; then drain_common_args+=(--research-host-env "${RH_ENV_PATH}"); fi
  if [[ -n "${GP_ENV_PATH}" ]]; then drain_common_args+=(--guidepoint-env "${GP_ENV_PATH}"); fi
  if [[ -n "${TOKENS_PATH}" ]]; then drain_common_args+=(--tokens-file "${TOKENS_PATH}"); fi

  bridge_drain_args=()
  if [[ -n "${EFF_PLIST_DIR}" ]]; then bridge_drain_args+=(--plist-dir "${EFF_PLIST_DIR}"); fi
  if [[ -n "${REPO_ENV_PATH}" ]]; then bridge_drain_args+=(--repo-env "${REPO_ENV_PATH}"); fi
  if [[ -n "${BRIDGE_ENV_PATH}" ]]; then bridge_drain_args+=(--bridge-env "${BRIDGE_ENV_PATH}"); fi
  if [[ -n "${SNAPSHOT_DIR}" ]]; then bridge_drain_args+=(--snapshot-dir "${SNAPSHOT_DIR}"); fi

  prepare_common_args=()
  if [[ -n "${REPO_ENV_PATH}" ]]; then prepare_common_args+=(--repo-env "${REPO_ENV_PATH}"); fi
  if [[ -n "${BRIDGE_ENV_PATH}" ]]; then prepare_common_args+=(--bridge-env "${BRIDGE_ENV_PATH}"); fi
  if [[ -n "${RH_ENV_PATH}" ]]; then prepare_common_args+=(--research-host-env "${RH_ENV_PATH}"); fi
  if [[ -n "${SNAPSHOT_DIR}" ]]; then prepare_common_args+=(--snapshot-dir "${SNAPSHOT_DIR}"); fi

  # Step 2: Inspect live .alphaengine.owner.lock holder and stop/prepare in branch order
  echo "[2/7] Inspecting live .alphaengine.owner.lock holder to select safe handoff branch..."
  HOLDER_JSON=""
  HOLDER_RC=0
  set +e
  HOLDER_JSON="$(rh_alphaengine_lock_holder \
    --bridge-url "${BRIDGE_URL}" \
    --research-host-url "${RESEARCH_HOST_URL}" \
    --bridge-env "${BRIDGE_ENV_PATH}" \
    --research-host-env "${RH_ENV_PATH}" \
    --operation-id "${OP_ID}" 2>&1)"
  HOLDER_RC=$?
  set -e
  if [[ "${HOLDER_RC}" -ne 0 ]]; then
    fail_with_gate_closed "2/7 detect-alphaengine-lock-holder" "Could not safely determine .alphaengine.owner.lock holder (kernel lock state unknown, holder unconfirmed, or healthz mismatch/timeout). Admission remains paused and services remain untouched. Detail: ${HOLDER_JSON}"
  fi
  LOCK_BRANCH="$(read_json_field "${HOLDER_JSON}" "branch")"
  LOCK_HOLDER="$(read_json_field "${HOLDER_JSON}" "holder")"
  BRIDGE_DRAINING_OR_SEALED="$(read_json_field "${HOLDER_JSON}" "bridge_draining_or_sealed")"
  RECEIPT_VALID="$(read_json_field "${HOLDER_JSON}" "receipt_valid")"
  RH_ALIVE="$(read_json_field "${HOLDER_JSON}" "research_host_alive")"
  BR_ALIVE="$(read_json_field "${HOLDER_JSON}" "bridge_alive")"
  KEEP_BRIDGE_ONLINE=0

  if [[ "${LOCK_BRANCH}" != "A" && "${LOCK_BRANCH}" != "B" && "${LOCK_BRANCH}" != "C" ]]; then
    fail_with_gate_closed "2/7 detect-alphaengine-lock-holder" "Refusing unexpected lock holder branch='${LOCK_BRANCH}' (holder='${LOCK_HOLDER}'). Admission remains paused and services remain untouched."
  fi

  echo "  Detected lock holder=${LOCK_HOLDER}, branch=${LOCK_BRANCH}, bridge_draining_or_sealed=${BRIDGE_DRAINING_OR_SEALED}, receipt_valid=${RECEIPT_VALID}"
  rh_journal_set phase="stopping_services_branch_${LOCK_BRANCH}" >/dev/null || true

  if [[ "${LOCK_BRANCH}" == "A" ]]; then
    # Branch A: :8951 holds .alphaengine.owner.lock
    # 1. Stop non-holder :8960 first
    echo "  [Branch A] Draining and stopping non-holder :8960 first..."
    rh_drain_bridge \
      --url "${BRIDGE_URL}" \
      --timeout "${BRIDGE_DRAIN_TIMEOUT}" \
      --allow-down \
      "${bridge_drain_args[@]}" >/dev/null \
      || fail_with_gate_closed "2/7 branch-a-drain-bridge" "Failed to drain :8960 before stopping."
    rh_launchctl_bootout "com.dalton.researchdata-bridge" "${BRIDGE_PLIST}" \
      || fail_with_gate_closed "2/7 branch-a-stop-bridge" "Failed to bootout com.dalton.researchdata-bridge."
    rh_wait_url_down "${BRIDGE_URL%/}/healthz" "${SERVICE_TIMEOUT}" \
      || fail_with_gate_closed "2/7 branch-a-wait-bridge-down" "${BRIDGE_URL}/healthz still responding after ${SERVICE_TIMEOUT}s."

    # 2. Controlled Guidepoint TTL<=60s refresh + prepare-handoff on lock holder :8951
    echo "  [Branch A] Performing Guidepoint controlled refresh & AlphaEngine prepare-handoff on lock holder :8951..."
    rh_drain_refresher \
      --target research-host \
      --url "${RESEARCH_HOST_URL}" \
      --timeout "${SERVICE_TIMEOUT}" \
      "${drain_common_args[@]}" >/dev/null \
      || fail_with_gate_closed "2/7 branch-a-drain-rh" "Failed to drain Guidepoint refresher on :8951."
    rh_prepare_alphaengine_handoff \
      --target research-host \
      --url "${RESEARCH_HOST_URL}" \
      --operation-id "${OP_ID}" \
      --timeout "${HANDOFF_TIMEOUT}" \
      "${prepare_common_args[@]}" >/dev/null \
      || fail_with_gate_closed "2/7 branch-a-prepare-handoff-rh" "POST :8951/admin/alphaengine/prepare-handoff did not return handoff_ready=true (e.g. wal_checkpoint_busy != 0 or active write threads). Lock holder :8951 remains online for retry/diagnostics."
    rh_launchctl_bootout "com.dalton.research-host" "${RH_PLIST}" \
      || fail_with_gate_closed "2/7 branch-a-stop-rh" "Failed to bootout com.dalton.research-host."
    rh_wait_url_down "${RESEARCH_HOST_URL%/}/healthz" "${SERVICE_TIMEOUT}" \
      || fail_with_gate_closed "2/7 branch-a-wait-rh-down" "${RESEARCH_HOST_URL}/healthz still responding after ${SERVICE_TIMEOUT}s."

    rh_wait_lock_free --lock guidepoint --timeout "${SERVICE_TIMEOUT}" "${drain_common_args[@]}" >/dev/null \
      || fail_with_gate_closed "2/7 branch-a-wait-gp-lock" ".guidepoint.owner.lock still held after stopping :8951."
    rh_wait_lock_free --lock alphaengine --timeout "${SERVICE_TIMEOUT}" "${drain_common_args[@]}" >/dev/null \
      || fail_with_gate_closed "2/7 branch-a-wait-ae-lock" ".alphaengine.owner.lock still held after stopping :8951."

  elif [[ "${LOCK_BRANCH}" == "B" ]]; then
    # Branch B: :8960 still holds .alphaengine.owner.lock (early interruption rollback)
    # 1. Stop standby :8951 first (with Guidepoint TTL<=60s refresh)
    echo "  [Branch B] Draining Guidepoint refresher and stopping AlphaEngine-standby :8951 first..."
    rh_drain_refresher \
      --target research-host \
      --url "${RESEARCH_HOST_URL}" \
      --timeout "${SERVICE_TIMEOUT}" \
      --allow-down \
      "${drain_common_args[@]}" >/dev/null \
      || fail_with_gate_closed "2/7 branch-b-drain-rh" "Failed to drain Guidepoint refresher on :8951."
    rh_launchctl_bootout "com.dalton.research-host" "${RH_PLIST}" \
      || fail_with_gate_closed "2/7 branch-b-stop-rh" "Failed to bootout com.dalton.research-host."
    rh_wait_url_down "${RESEARCH_HOST_URL%/}/healthz" "${SERVICE_TIMEOUT}" \
      || fail_with_gate_closed "2/7 branch-b-wait-rh-down" "${RESEARCH_HOST_URL}/healthz still responding after ${SERVICE_TIMEOUT}s."
    rh_wait_lock_free --lock guidepoint --timeout "${SERVICE_TIMEOUT}" "${drain_common_args[@]}" >/dev/null \
      || fail_with_gate_closed "2/7 branch-b-wait-gp-lock" ".guidepoint.owner.lock still held after stopping :8951."

    # 2. Check if :8960 config matches snapshot and is healthy/unsealed; if so keep online, else prepare-handoff + stop
    bridge_cfg_matches=1
    if [[ ! -f "${SNAPSHOT_DIR}/files/repo.env" ]] || ! cmp -s "${SNAPSHOT_DIR}/files/repo.env" "${LIVE_REPO_ENV}"; then
      bridge_cfg_matches=0
    fi
    if [[ -f "${SNAPSHOT_DIR}/files/researchdata-bridge.env" ]] && ! cmp -s "${SNAPSHOT_DIR}/files/researchdata-bridge.env" "${BRIDGE_ENV_PATH}"; then
      bridge_cfg_matches=0
    fi
    if [[ -f "${SNAPSHOT_DIR}/files/plists/com.dalton.researchdata-bridge.plist" ]] && ! cmp -s "${SNAPSHOT_DIR}/files/plists/com.dalton.researchdata-bridge.plist" "${BRIDGE_PLIST}"; then
      bridge_cfg_matches=0
    fi

    if [[ "${bridge_cfg_matches}" -eq 1 && "${BRIDGE_DRAINING_OR_SEALED}" == "0" ]]; then
      echo "  [Branch B] :8960 config matches SNAP_B4_DIR and is healthy/unsealed; keeping lock-holding :8960 online."
      KEEP_BRIDGE_ONLINE=1
    else
      echo "  [Branch B] :8960 requires config restore or is draining/sealed; running drain + prepare-handoff on :8960 before reload..."
      rh_drain_bridge \
        --url "${BRIDGE_URL}" \
        --timeout "${BRIDGE_DRAIN_TIMEOUT}" \
        "${bridge_drain_args[@]}" >/dev/null \
        || fail_with_gate_closed "2/7 branch-b-drain-bridge" "Failed to drain lock holder :8960."
      rh_prepare_alphaengine_handoff \
        --target legacy-bridge \
        --url "${BRIDGE_URL}" \
        --operation-id "${OP_ID}" \
        --timeout "${HANDOFF_TIMEOUT}" \
        "${prepare_common_args[@]}" >/dev/null \
        || fail_with_gate_closed "2/7 branch-b-prepare-handoff-bridge" "POST :8960/admin/alphaengine/prepare-handoff failed; lock holder :8960 remains online for retry/diagnostics."
      rh_launchctl_bootout "com.dalton.researchdata-bridge" "${BRIDGE_PLIST}" \
        || fail_with_gate_closed "2/7 branch-b-stop-bridge" "Failed to bootout com.dalton.researchdata-bridge."
      rh_wait_url_down "${BRIDGE_URL%/}/healthz" "${SERVICE_TIMEOUT}" \
        || fail_with_gate_closed "2/7 branch-b-wait-bridge-down" "${BRIDGE_URL}/healthz still responding after ${SERVICE_TIMEOUT}s."
      rh_wait_lock_free --lock alphaengine --timeout "${SERVICE_TIMEOUT}" "${drain_common_args[@]}" >/dev/null \
        || fail_with_gate_closed "2/7 branch-b-wait-ae-lock" ".alphaengine.owner.lock still held after stopping :8960."
    fi

  else
    # Branch C: Kernel .alphaengine.owner.lock is confirmed free; handle each service's liveness individually.
    # Note: alphaengine-lock-holder already verified that any service with alive=0 is NOT still running in launchd
    # (preventing un-drained bootout when /healthz merely timed out).
    CURRENT_STEP="2/7 branch-c-stop-services"
    echo "  [Branch C] No live AlphaEngine lock holder detected (research_host_alive=${RH_ALIVE}, bridge_alive=${BR_ALIVE})."
    if [[ "${BR_ALIVE}" == "1" ]]; then
      echo "  [Branch C] :8960 is still alive without AlphaEngine lock; draining before stop..."
      rh_drain_bridge \
        --url "${BRIDGE_URL}" \
        --timeout "${BRIDGE_DRAIN_TIMEOUT}" \
        --allow-down \
        "${bridge_drain_args[@]}" >/dev/null \
        || fail_with_gate_closed "2/7 branch-c-drain-bridge" "Failed to drain live :8960 in Branch C."
      rh_launchctl_bootout "com.dalton.researchdata-bridge" "${BRIDGE_PLIST}" \
        || fail_with_gate_closed "2/7 branch-c-stop-bridge" "Failed to bootout com.dalton.researchdata-bridge in Branch C."
    else
      rh_launchctl_bootout "com.dalton.researchdata-bridge" "${BRIDGE_PLIST}" \
        || fail_with_gate_closed "2/7 branch-c-stop-bridge-down" "Failed to bootout com.dalton.researchdata-bridge in Branch C."
    fi

    if [[ "${RH_ALIVE}" == "1" ]]; then
      echo "  [Branch C] :8951 is still alive (holds Guidepoint lock); running Guidepoint TTL<=60s controlled refresh & drain before stop..."
      rh_drain_refresher \
        --target research-host \
        --url "${RESEARCH_HOST_URL}" \
        --timeout "${SERVICE_TIMEOUT}" \
        "${drain_common_args[@]}" >/dev/null \
        || fail_with_gate_closed "2/7 branch-c-drain-rh" "Failed to drain Guidepoint refresher on live :8951 in Branch C."
      rh_launchctl_bootout "com.dalton.research-host" "${RH_PLIST}" \
        || fail_with_gate_closed "2/7 branch-c-stop-rh" "Failed to bootout com.dalton.research-host in Branch C."
    else
      rh_drain_refresher \
        --target research-host \
        --url "${RESEARCH_HOST_URL}" \
        --timeout "${SERVICE_TIMEOUT}" \
        --allow-down \
        "${drain_common_args[@]}" >/dev/null \
        || fail_with_gate_closed "2/7 branch-c-drain-rh-down" "Guidepoint refresher check failed while :8951 is down in Branch C."
      rh_launchctl_bootout "com.dalton.research-host" "${RH_PLIST}" \
        || fail_with_gate_closed "2/7 branch-c-stop-rh-down" "Failed to bootout com.dalton.research-host in Branch C."
    fi

    rh_wait_url_down "${RESEARCH_HOST_URL%/}/healthz" "${SERVICE_TIMEOUT}" \
      || fail_with_gate_closed "2/7 branch-c-wait-rh-down" "${RESEARCH_HOST_URL}/healthz still responding."
    rh_wait_url_down "${BRIDGE_URL%/}/healthz" "${SERVICE_TIMEOUT}" \
      || fail_with_gate_closed "2/7 branch-c-wait-bridge-down" "${BRIDGE_URL}/healthz still responding."
    rh_wait_lock_free --lock guidepoint --timeout "${SERVICE_TIMEOUT}" "${drain_common_args[@]}" >/dev/null \
      || fail_with_gate_closed "2/7 branch-c-wait-gp-lock" ".guidepoint.owner.lock is still held."
    rh_wait_lock_free --lock alphaengine --timeout "${SERVICE_TIMEOUT}" "${drain_common_args[@]}" >/dev/null \
      || fail_with_gate_closed "2/7 branch-c-wait-ae-lock" ".alphaengine.owner.lock is still held."
    if [[ "${RECEIPT_VALID}" == "1" ]]; then
      echo "  [Branch C] Valid sealed handoff receipt confirmed (wal_checkpoint_busy=0); proceeding to restore."
    else
      echo "  [Branch C] No valid handoff receipt; preserving .sqlite3, .sqlite3-wal, and .sqlite3-shm verbatim for :8960 native WAL recovery on startup."
    fi
  fi

  # Step 3: Restore snapshot (preserving live handoff-journal.json) and optionally rollback automations
  echo "[3/7] Restoring b4_pre snapshot (preserving live handoff-journal.json & newer Guidepoint tokens)..."
  preserve_pre_restore_backend_token \
    || fail_with_gate_closed "3/7 preserve-backend-token" "Failed to save pre-restore INTERNAL_SERVICE_TOKEN."
  rh_journal_set phase=restoring_snapshot >/dev/null || true

  rh_snapshot_restore \
    --snapshot-dir "${SNAPSHOT_DIR}" \
    --stage "b4_pre" \
    --preserve-live-journal \
    || fail_with_gate_closed "3/7 restore-snapshot" "Failed to restore files from ${SNAPSHOT_DIR}."

  if [[ "${MIGRATION_NEEDS_ROLLBACK}" -eq 1 ]]; then
    if [[ -n "${ARCHIVE_FILE}" && -f "${ARCHIVE_FILE}" ]]; then
      echo "  Rolling back migrated automations from archive ${ARCHIVE_FILE}..."
      mig_cmd=()
      if [[ -n "${DALTON_MIGRATE_B4_BIN:-}" ]]; then
        mig_cmd=("${DALTON_MIGRATE_B4_BIN}" --rollback --archive "${ARCHIVE_FILE}")
      else
        mig_cmd=("${RH_PYTHON_BIN}" "${MIGRATE_B4_PY}" --rollback --archive "${ARCHIVE_FILE}")
      fi
      if [[ ${#PLAN_FILES[@]} -gt 0 ]]; then
        for pf in "${PLAN_FILES[@]}"; do
          mig_cmd+=(--plan-file "${pf}")
        done
      fi
      PYTHONPATH="${RH_REPO_ROOT}" "${mig_cmd[@]}" \
        || fail_with_gate_closed "3/7 rollback-automations" "migrate_automation_instructions_b4.py --rollback failed for ${ARCHIVE_FILE}."
      rh_journal_set automation_migration_state=rolled_back >/dev/null \
        || fail_with_gate_closed "3/7 record-migration-rolled-back" "Automation rollback succeeded, but failed to persist automation_migration_state=rolled_back to handoff-journal.json."
      MIG_STATE="rolled_back"
      MIGRATION_NEEDS_ROLLBACK=0
    else
      fail_with_gate_closed "3/7 rollback-automations-archive-missing" "Automation migration rollback still required (state=${MIG_STATE:-explicit}, archive=${ARCHIVE_FILE:-unset}), but archive file is missing. Refusing to reopen admission gate until DB automations are verified/restored."
    fi
  fi

  rh_journal_set \
    phase=starting_services \
    target_owner=research_host_8951 \
    alphaengine_target_owner=legacy_bridge_8960 >/dev/null \
    || fail_with_gate_closed "3/7 update-journal-owners" "Failed to update handoff-journal owners before service start."

  # Step 4: Start :8951 (Guidepoint lock) and :8960 (AlphaEngine lock in full mode)
  echo "[4/7] Starting :8951 (Guidepoint lock) and :8960 (AlphaEngine lock, full mode)..."
  rh_launchctl_bootstrap "com.dalton.research-host" "${RH_PLIST}" \
    || fail_with_gate_closed "4/7 start-research-host" "Failed to bootstrap ${RH_PLIST}."
  rh_wait_owner --target research-host --url "${RESEARCH_HOST_URL}" --timeout "${SERVICE_TIMEOUT}" >/dev/null \
    || fail_with_gate_closed "4/7 wait-research-host" ":8951 did not report healthy + Guidepoint lock held within ${SERVICE_TIMEOUT}s."

  if [[ "${KEEP_BRIDGE_ONLINE}" -eq 0 ]]; then
    rh_launchctl_bootstrap "com.dalton.researchdata-bridge" "${BRIDGE_PLIST}" \
      || fail_with_gate_closed "4/7 start-bridge" "Failed to bootstrap ${BRIDGE_PLIST}."
  fi
  rh_wait_owner --target legacy-bridge-alphaengine --url "${BRIDGE_URL}" --timeout "${SERVICE_TIMEOUT}" >/dev/null \
    || fail_with_gate_closed "4/7 wait-bridge-alphaengine" ":8960 did not report healthy + AlphaEngine lock held within ${SERVICE_TIMEOUT}s."

  # Step 5: Force-recreate backend & edge containers and stop active sandboxes
  CURRENT_STEP="5/7 recreate-backend-edge"
  echo "[5/7] Force-recreating backend & edge containers and refreshing active sandboxes..."
  resolve_compose_args_array "${REPO_ENV_PATH}" \
    || fail_with_gate_closed "5/7 resolve-compose-args" "Failed to resolve Docker Compose arguments."
  (
    cd "${RH_REPO_ROOT}"
    "${DOCKER_BIN_EFF}" compose "${COMPOSE_ARGS[@]}" up -d --no-deps --force-recreate backend edge
  ) || fail_with_gate_closed "5/7 recreate-backend-edge" "Docker Compose failed to recreate backend & edge."

  if [[ "${SKIP_SANDBOX_REFRESH}" -eq 0 ]]; then
    CURRENT_STEP="5/7 list-sandboxes"
    sandbox_ids=""
    sandbox_ps_rc=0
    set +e
    sandbox_ids="$("${DOCKER_BIN_EFF}" ps -q --filter "name=langalpha-sandbox-" 2>&1)"
    sandbox_ps_rc=$?
    set -e
    if [[ "${sandbox_ps_rc}" -ne 0 ]]; then
      fail_with_gate_closed "5/7 list-sandboxes" "Failed to enumerate active langalpha-sandbox-* containers (docker ps rc=${sandbox_ps_rc}: ${sandbox_ids}). Keeping admission gate closed so stale sandbox MCP mounts are not left running."
    fi
    if [[ -n "${sandbox_ids}" ]]; then
      CURRENT_STEP="5/7 stop-sandboxes"
      echo "  Stopping active langalpha-sandbox-* containers for clean MCP mount refresh..."
      # shellcheck disable=SC2086
      "${DOCKER_BIN_EFF}" stop ${sandbox_ids} >/dev/null \
        || fail_with_gate_closed "5/7 stop-sandboxes" "Failed to stop active langalpha-sandbox-* containers."
    fi
  fi

  CURRENT_STEP="5/7 wait-backend-health"
  rh_wait_health --url "${BACKEND_URL%/}/health" --timeout "${SERVICE_TIMEOUT}" >/dev/null \
    || fail_with_gate_closed "5/7 wait-backend-health" "Backend (${BACKEND_URL}/health) did not report healthy HTTP 200."

  CURRENT_STEP="5/7 verify-post-recreate-gate"
  run_gate_verify --expected-paused true --backend-url "${BACKEND_URL}" --container-name "${CONTAINER_NAME}" --deadline-s "${GATE_VERIFY_TIMEOUT}" >/dev/null \
    || fail_with_gate_closed "5/7 verify-post-recreate-gate" "Backend came up but closed-gate verification failed."
  if [[ -n "${PRE_RESTORE_BACKEND_TOKEN_FILE}" ]]; then
    rm -f "${PRE_RESTORE_BACKEND_TOKEN_FILE}"
    PRE_RESTORE_BACKEND_TOKEN_FILE=""
  fi

  # Step 6: Run b3b-steady live probes and verify served frontend /version.json
  CURRENT_STEP="6/7 live-probes"
  echo "[6/7] Running b3b_steady live probes and verifying frontend /version.json..."
  rh_probe_services "${probe_args[@]}" \
    || fail_with_gate_closed "6/7 live-probes" "b3b_steady live probes failed (check :8951, :8960, and :8000)."
  CURRENT_STEP="6/7 verify-frontend-version"
  rh_verify_frontend_version "${fe_verify_args[@]}" >/dev/null \
    || fail_with_gate_closed "6/7 verify-frontend-version" "Served frontend ${EDGE_URL}/version.json does not match SNAP_B4_DIR."
  rh_journal_set phase=probes_verified_ready_for_baseline b3b_probes_verified=true >/dev/null || true
fi

# Step 7: Atomically update baseline-snapshot.json FIRST, then reopen admission gate & set completed=true
CURRENT_STEP="7/7 update-baseline-snapshot"
echo "[7/7] Updating baseline-snapshot.json to active_batch=b3b, then reopening admission gate..."
rh_baseline_set \
  --active-batch b3b \
  --rollback-snapshot-dir null \
  --pending-transition-json null >/dev/null \
  || fail_with_gate_closed "7/7 update-baseline-snapshot" "Failed to update baseline-snapshot.json to b3b."

if [[ "${KEEP_ADMISSION_PAUSED}" -eq 1 ]]; then
  CURRENT_STEP="7/7 mark-gate-paused"
  reopen_next_cmd="PYTHONDONTWRITEBYTECODE=1 ${RH_PYTHON_BIN} -B ${RH_PREFLIGHT_PY} gate-set --repo ${RH_REPO_ROOT} --paused false --pause-host-direct false --operation rollback_b4 --reason rollback_b4_manual_open && PYTHONDONTWRITEBYTECODE=1 ${RH_PYTHON_BIN} -B ${RH_PREFLIGHT_PY} gate-verify --repo ${RH_REPO_ROOT} --expected-paused false --backend-url ${BACKEND_URL} && PYTHONDONTWRITEBYTECODE=1 ${RH_PYTHON_BIN} -B ${RH_PREFLIGHT_PY} journal-set --repo ${RH_REPO_ROOT} phase=completed completed=true gate_state=open b3b_probes_verified=null automation_migration_operation_id=null automation_migration_state=null automation_migration_plan_id=null automation_migration_plan_sha256=null automation_migration_archive=null automation_migration_receipt=null automation_migration_plan_files=null"
  rh_journal_set \
    phase=completed_gate_paused \
    completed=false \
    gate_state=closed \
    next_action="${reopen_next_cmd}" >/dev/null \
    || fail_with_gate_closed "7/7 mark-gate-paused" "Baseline updated to b3b, but failed to persist phase=completed_gate_paused to handoff-journal.json."
  echo "ROLLBACK_B4_OK (gate kept paused): baseline updated to b3b; restored from ${SNAPSHOT_DIR}"
  echo "GATE STATE: CLOSED (${RH_ADMISSION_FILE}, kept paused by --keep-admission-paused)"
  echo "Next command (required to reopen gate and mark completed=true before routine deploy_main.sh):"
  echo "  ${reopen_next_cmd}"
  ROLLBACK_CLEAN_EXIT=1
  exit 0
fi

reclose_after_open_failure() {
  local fail_step="$1"
  local fail_msg="$2"
  local reclose_ok=1
  if ! close_gate_with_emergency_fallback "rollback_b4_open_verify_failed"; then
    reclose_ok=0
  fi
  if [[ "${reclose_ok}" -eq 1 ]]; then
    if ! run_gate_verify --expected-paused true --backend-url "${BACKEND_URL}" --container-name "${CONTAINER_NAME}" --deadline-s "${GATE_VERIFY_TIMEOUT}" --allow-unavailable >/dev/null; then
      reclose_ok=0
    fi
  fi
  if [[ "${reclose_ok}" -eq 1 ]]; then
    fail_with_gate_closed "${fail_step}" "${fail_msg} Maintenance admission gate was re-closed and verified."
  else
    fail_gate_state_unknown "${fail_step}" "${fail_msg} CRITICAL: failed to re-close admission gate."
  fi
}

CURRENT_STEP="7/7 open-gate"
if ! run_gate_set --paused false --pause-host-direct false --operation rollback_b4 --reason "rollback_b4_verified"; then
  reclose_after_open_failure "7/7 open-gate" "Failed to reopen maintenance admission gate."
fi
CURRENT_STEP="7/7 verify-open-gate"
if ! run_gate_verify --expected-paused false --backend-url "${BACKEND_URL}" --container-name "${CONTAINER_NAME}" --deadline-s "${GATE_VERIFY_TIMEOUT}" >/dev/null; then
  reclose_after_open_failure "7/7 verify-open-gate" "Backend did not accept admission after gate reopen."
fi

CURRENT_STEP="7/7 mark-completed"
rh_journal_set \
  phase=completed \
  completed=true \
  gate_state=open \
  b3b_probes_verified=null \
  automation_migration_operation_id=null \
  automation_migration_state=null \
  automation_migration_plan_id=null \
  automation_migration_plan_sha256=null \
  automation_migration_archive=null \
  automation_migration_receipt=null \
  automation_migration_plan_files=null \
  last_error_step=null \
  last_error=null \
  next_action=null >/dev/null \
  || fail_gate_open_journal_pending "7/7 mark-completed" "Check disk space/permissions on ${RH_JOURNAL_FILE} and finalize completed=true."

ROLLBACK_CLEAN_EXIT=1
echo "ROLLBACK_B4_OK: restored b3b_steady from ${SNAPSHOT_DIR}"
