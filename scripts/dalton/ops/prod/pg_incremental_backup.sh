#!/usr/bin/env bash
# Everflow production PostgreSQL 18 incremental physical backup wrapper.
#
# Weekly full + daily incremental physical backups stored on external SSD
# (`/Volumes/EveSSD/Dalton/backups/pg-base` by default). Always verifies that
# the backup root, `.staging`, and restore root reside on the mounted external
# drive before delegating to shared `scripts/standalone/pg_incremental_lib.py`.
#
# Usage:
#   bash scripts/dalton/ops/prod/pg_incremental_backup.sh
#   bash scripts/dalton/ops/prod/pg_incremental_backup.sh --full --tag init
#   bash scripts/dalton/ops/prod/pg_incremental_backup.sh --incremental --tag deploy
#
# Emits a single terminal summary line consistent with `backup.sh`:
#   "YYYY-mm-dd HH:MM:SS ok  <size> <backup_path> id=<id> kind=<full|incremental> tag=<tag> verified=true"
set -euo pipefail
umask 077

export PATH="${PATH:+${PATH}:}/usr/local/bin:/opt/homebrew/bin:/Applications/Docker.app/Contents/Resources/bin:/usr/bin:/bin:/usr/sbin:/sbin"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OPS_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
REPO_ROOT="${DALTON_REPO_ROOT:-$(cd "${SCRIPT_DIR}/../../../.." && pwd)}"
BACKUP_LIB="${OPS_DIR}/backup_lib.py"
INCR_LIB="${REPO_ROOT}/scripts/standalone/pg_incremental_lib.py"

MODE="auto"
TAG="scheduled"
EXT_MOUNT_ROOT="${DALTON_EXTERNAL_MOUNT_ROOT:-/Volumes/EveSSD}"
BACKUP_ROOT="${DALTON_BACKUP_ROOT:-${EXT_MOUNT_ROOT}/Dalton/backups}"
BASE_BACKUP_DIR="${DALTON_PG_BASE_BACKUP_DIR:-${BACKUP_ROOT}/pg-base}"
RESTORE_ROOT="${DALTON_PG_BASE_RESTORE_DIR:-${BACKUP_ROOT}/pg-restore}"
PG_CONTAINER="${DALTON_POSTGRES_CONTAINER:-dalton-langalpha-postgres-1}"
RETAIN_FULLS="${DALTON_PG_BASE_RETAIN_FULLS:-${DALTON_PG_BASE_RETAIN_WEEKS:-2}}"
MIN_FREE_GB="${DALTON_PG_BASE_MIN_FREE_GB:-0}"
DETAIL_LOG="${DALTON_PG_BASEBACKUP_DETAIL_LOG:-${HOME}/Library/Logs/dalton-pg-basebackup-detail.log}"

usage() {
  cat <<'EOF'
Usage: pg_incremental_backup.sh [--full | --incremental] [--tag <label>] [--backup-dir <dir>] [--pg-container <name>] [--retain-fulls <N>] [--min-free-gb <N>]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --full)
      MODE="full"
      shift
      ;;
    --incremental)
      MODE="incremental"
      shift
      ;;
    --tag)
      TAG="$2"
      shift 2
      ;;
    --tag=*)
      TAG="${1#--tag=}"
      shift
      ;;
    --backup-dir)
      BASE_BACKUP_DIR="$2"
      shift 2
      ;;
    --backup-dir=*)
      BASE_BACKUP_DIR="${1#--backup-dir=}"
      shift
      ;;
    --pg-container)
      PG_CONTAINER="$2"
      shift 2
      ;;
    --pg-container=*)
      PG_CONTAINER="${1#--pg-container=}"
      shift
      ;;
    --retain-fulls|--retain-weeks)
      RETAIN_FULLS="$2"
      shift 2
      ;;
    --retain-fulls=*)
      RETAIN_FULLS="${1#--retain-fulls=}"
      shift
      ;;
    --retain-weeks=*)
      RETAIN_FULLS="${1#--retain-weeks=}"
      shift
      ;;
    --min-free-gb)
      MIN_FREE_GB="$2"
      shift 2
      ;;
    --min-free-gb=*)
      MIN_FREE_GB="${1#--min-free-gb=}"
      shift
      ;;
    --tool-mode|--tool-mode=*|--pg-bin-dir|--pg-bin-dir=*)
      echo "$(date '+%F %T') fail unsupported option ($1): Everflow production backup runs strictly in Docker container mode" >&2
      exit 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "$(date '+%F %T') fail unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

resolve_py() {
  if [[ -n "${DALTON_REPO_PYTHON:-}" ]]; then
    printf '%s\n' "${DALTON_REPO_PYTHON}"
  elif [[ -x "${REPO_ROOT}/.venv/bin/python" ]]; then
    printf '%s\n' "${REPO_ROOT}/.venv/bin/python"
  elif [[ -x "/opt/homebrew/bin/python3" ]]; then
    printf '%s\n' "/opt/homebrew/bin/python3"
  else
    command -v python3 || echo "/usr/bin/python3"
  fi
}

PY_BIN="$(resolve_py)"
if [[ -z "${PY_BIN}" ]] || [[ ! -x "${PY_BIN}" ]]; then
  echo "$(date '+%F %T') fail python_check: Python 解释器不可执行 (${PY_BIN:-<empty>})" >&2
  exit 1
fi

# Test-hygiene guard: refuse to write to production ~/Library/Logs during pytest runs.
if [[ -n "${PYTEST_CURRENT_TEST:-}" ]]; then
  if ! "${PY_BIN}" -c '
import os, sys
from pathlib import Path

detail = Path(os.path.expanduser(sys.argv[1])).resolve(strict=False)
prod_logs = (Path(os.path.expanduser("~")) / "Library" / "Logs").resolve(strict=False)
if detail == prod_logs or detail.is_relative_to(prod_logs):
    sys.stderr.write(f"refusing production detail log under ~/Library/Logs during tests: {detail}\n")
    sys.exit(1)
' "${DETAIL_LOG}"; then
    echo "$(date '+%F %T') fail test_log_guard: DALTON_PG_BASEBACKUP_DETAIL_LOG must not resolve under ~/Library/Logs during tests (${DETAIL_LOG})" >&2
    exit 1
  fi
fi

cd "${REPO_ROOT}"

# Load only PostgreSQL connection keys from repo `.env` via python-dotenv when available.
if [[ "${DALTON_BACKUP_LOAD_ENV:-1}" == "1" ]] && [[ -f "${REPO_ROOT}/.env" ]] && [[ ! -L "${REPO_ROOT}/.env" ]]; then
  if "${PY_BIN}" -c 'import dotenv' >/dev/null 2>&1; then
    ENV_ERR_TMP="$(mktemp "/tmp/pg-basebackup-dotenv-err.XXXXXX")"
    trap 'rm -f "${ENV_ERR_TMP}" 2>/dev/null || true' EXIT
    set +e
    ENV_EXPORTS="$("${PY_BIN}" "${BACKUP_LIB}" export-dotenv \
      --env-file "${REPO_ROOT}/.env" \
      --allow-key DB_USER \
      --allow-key DB_PASSWORD \
      --allow-key DB_NAME \
      --allow-key PG_HOST_PORT \
      --allow-key POSTGRES_USER \
      --allow-key POSTGRES_PASSWORD \
      --allow-key POSTGRES_DB 2>"${ENV_ERR_TMP}")"
    ENV_RC=$?
    set -e
    if [[ "${ENV_RC}" -ne 0 ]]; then
      ENV_ERR_LINE="$(tr '\n' ' ' < "${ENV_ERR_TMP}" 2>/dev/null | sed -e 's/[[:space:]]*$//' || true)"
      rm -f "${ENV_ERR_TMP}" 2>/dev/null || true
      echo "$(date '+%F %T') fail dotenv_parse: ${ENV_ERR_LINE}" >&2
      exit "${ENV_RC}"
    fi
    rm -f "${ENV_ERR_TMP}" 2>/dev/null || true
    trap - EXIT
    if [[ -n "${ENV_EXPORTS}" ]]; then
      eval "${ENV_EXPORTS}"
    fi
    unset ENV_EXPORTS
  fi
fi

# Canonicalize paths ONCE (rejecting literal ~ and symlinks) so mount check and execution use the exact same real paths.
if ! EXT_MOUNT_ROOT="$("${PY_BIN}" "${INCR_LIB}" canonical-path --label "外置盘挂载根" --path "${EXT_MOUNT_ROOT}" 2>&1)"; then
  echo "$(date '+%F %T') fail path_check: ${EXT_MOUNT_ROOT}"
  exit 1
fi
if ! BASE_BACKUP_DIR="$("${PY_BIN}" "${INCR_LIB}" canonical-path --label "备份根目录" --path "${BASE_BACKUP_DIR}" 2>&1)"; then
  echo "$(date '+%F %T') fail path_check: ${BASE_BACKUP_DIR}"
  exit 1
fi
if ! RESTORE_ROOT="$("${PY_BIN}" "${INCR_LIB}" canonical-path --label "隔离恢复根目录" --path "${RESTORE_ROOT}" 2>&1)"; then
  echo "$(date '+%F %T') fail path_check: ${RESTORE_ROOT}"
  exit 1
fi

# Always verify external drive mount and identical device ID across backup root, .staging, and restore root.
if ! MOUNT_ERR="$("${PY_BIN}" "${BACKUP_LIB}" verify-mount \
    --mount-root "${EXT_MOUNT_ROOT}" \
    --target-path "${BASE_BACKUP_DIR}" "${BASE_BACKUP_DIR}/.staging" "${RESTORE_ROOT}" 2>&1)"; then
  MOUNT_ERR_LINE="$(printf '%s\n' "${MOUNT_ERR}" | tr '\n' ' ' | sed -e 's/[[:space:]]*$//')"
  echo "$(date '+%F %T') fail mount_check: ${MOUNT_ERR_LINE}"
  exit 1
fi

PG_USER_VAL="${DB_USER:-${POSTGRES_USER:-postgres}}"
PG_DB_VAL="${DB_NAME:-${POSTGRES_DB:-postgres}}"
PG_PASSWORD_VAL="${DB_PASSWORD:-${POSTGRES_PASSWORD:-}}"
PG_PORT_VAL="${PG_HOST_PORT:-5432}"

mkdir -p "$(dirname "${DETAIL_LOG}")" 2>/dev/null || true
ERR_TMP="$(mktemp "/tmp/pg-basebackup-err.XXXXXX")"
trap 'rm -f "${ERR_TMP}" 2>/dev/null || true' EXIT

CMD=(
  "${PY_BIN}" "${INCR_LIB}" backup
  --base-dir "${BASE_BACKUP_DIR}"
  --pg-container "${PG_CONTAINER}"
  --mode "${MODE}"
  --tag "${TAG}"
  --retain-fulls "${RETAIN_FULLS}"
  --min-free-gb "${MIN_FREE_GB}"
  --tool-mode docker
  --pg-host "127.0.0.1"
  --pg-port "${PG_PORT_VAL}"
  --pg-user "${PG_USER_VAL}"
  --pg-db "${PG_DB_VAL}"
  --output-format summary
)

set +e
SUMMARY_OUT="$(PGPASSWORD="${PG_PASSWORD_VAL}" "${CMD[@]}" 2>"${ERR_TMP}")"
RC=$?
set -e

if [[ -s "${ERR_TMP}" ]]; then
  cat "${ERR_TMP}" >> "${DETAIL_LOG}" 2>/dev/null || true
fi

if [[ "${RC}" -ne 0 ]] || [[ -z "${SUMMARY_OUT}" ]]; then
  ERR_LINE="$(tail -n 1 "${ERR_TMP}" 2>/dev/null | tr '\n' ' ' || true)"
  echo "$(date '+%F %T') fail rc=${RC} mode=${MODE} tag=${TAG} ${ERR_LINE}"
  if [[ "${RC}" -ne 0 ]]; then
    exit "${RC}"
  fi
  exit 1
fi

printf '%s\n' "${SUMMARY_OUT}"
