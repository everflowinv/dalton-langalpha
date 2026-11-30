#!/usr/bin/env bash
# Everflow production PostgreSQL 18 incremental restore & drill wrapper.
#
# Combines the latest verified full backup + incrementals (or up to --target)
# via `pg_combinebackup` into a brand-new unique directory inside the isolated
# external-SSD restore root (`/Volumes/EveSSD/Dalton/backups/pg-restore` by
# default) and starts a NEW temporary container, printing major table row counts.
# Always verifies external SSD mount on backup root, `.staging`, and restore root
# before touching anything, and refuses production containers/volumes/mounts.
#
# Usage:
#   bash scripts/dalton/ops/prod/pg_incremental_restore.sh
#   bash scripts/dalton/ops/prod/pg_incremental_restore.sh --target incr-20261201-043000Z --cleanup
set -euo pipefail
umask 077

export PATH="${PATH:+${PATH}:}/usr/local/bin:/opt/homebrew/bin:/Applications/Docker.app/Contents/Resources/bin:/usr/bin:/bin:/usr/sbin:/sbin"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OPS_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
REPO_ROOT="${DALTON_REPO_ROOT:-$(cd "${SCRIPT_DIR}/../../../.." && pwd)}"
BACKUP_LIB="${OPS_DIR}/backup_lib.py"
INCR_LIB="${REPO_ROOT}/scripts/standalone/pg_incremental_lib.py"
STANDALONE_RESTORE="${REPO_ROOT}/scripts/standalone/pg_incremental_restore.sh"

for arg in "$@"; do
  if [[ "$arg" == "-h" || "$arg" == "--help" ]]; then
    exec /bin/bash "${STANDALONE_RESTORE}" --help
  fi
done

EXT_MOUNT_ROOT="${DALTON_EXTERNAL_MOUNT_ROOT:-/Volumes/EveSSD}"
BACKUP_ROOT="${DALTON_BACKUP_ROOT:-${EXT_MOUNT_ROOT}/Dalton/backups}"
BASE_BACKUP_DIR="${DALTON_PG_BASE_BACKUP_DIR:-${BACKUP_ROOT}/pg-base}"
RESTORE_ROOT="${DALTON_PG_BASE_RESTORE_DIR:-${BACKUP_ROOT}/pg-restore}"
PG_CONTAINER="${DALTON_POSTGRES_CONTAINER:-dalton-langalpha-postgres-1}"
DOCKER_IMAGE="${DALTON_PG_RESTORE_DOCKER_IMAGE:-dalton-postgres:18-pgvector}"

# Reject custom output/restore-root/volume/host-mode options; restore root is fixed to configuration.
EFF_BACKUP_DIR="${BASE_BACKUP_DIR}"
expect_val=""
for cur in "$@"; do
  if [[ -n "$expect_val" ]]; then
    if [[ "$expect_val" == "backup_dir" ]]; then
      EFF_BACKUP_DIR="$cur"
    fi
    expect_val=""
    continue
  fi
  case "$cur" in
    --output-dir|--output-dir=*|--restore-root|--restore-root=*|--volume-name|--volume-name=*|--tool-mode|--tool-mode=*|--pg-bin-dir|--pg-bin-dir=*)
      echo "ERROR: $cur is not supported; restore uses the configured isolated restore root and bind mounts only." >&2
      exit 2
      ;;
    --backup-dir)
      expect_val="backup_dir"
      ;;
    --backup-dir=*)
      EFF_BACKUP_DIR="${cur#--backup-dir=}"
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
  echo "ERROR: Python 解释器不可执行 (${PY_BIN:-<empty>})" >&2
  exit 1
fi

# Canonicalize paths ONCE (rejecting literal ~ and symlinks) and pass the exact same real paths to both verify-mount and restore.
if ! EXT_MOUNT_ROOT="$("${PY_BIN}" "${INCR_LIB}" canonical-path --label "外置盘挂载根" --path "${EXT_MOUNT_ROOT}" 2>&1)"; then
  echo "ERROR: ${EXT_MOUNT_ROOT}" >&2
  exit 1
fi
if ! EFF_BACKUP_DIR="$("${PY_BIN}" "${INCR_LIB}" canonical-path --label "备份根目录" --path "${EFF_BACKUP_DIR}" 2>&1)"; then
  echo "ERROR: ${EFF_BACKUP_DIR}" >&2
  exit 1
fi
if ! RESTORE_ROOT="$("${PY_BIN}" "${INCR_LIB}" canonical-path --label "隔离恢复根目录" --path "${RESTORE_ROOT}" 2>&1)"; then
  echo "ERROR: ${RESTORE_ROOT}" >&2
  exit 1
fi

if ! MOUNT_ERR="$("${PY_BIN}" "${BACKUP_LIB}" verify-mount \
    --mount-root "${EXT_MOUNT_ROOT}" \
    --target-path "${EFF_BACKUP_DIR}" "${EFF_BACKUP_DIR}/.staging" "${RESTORE_ROOT}" 2>&1)"; then
  echo "ERROR: 外置盘挂载检查失败：${MOUNT_ERR}" >&2
  exit 1
fi

DALTON_PG_BASE_RESTORE_DIR="${RESTORE_ROOT}" exec /bin/bash "${STANDALONE_RESTORE}" \
  --work-dir "${REPO_ROOT}" \
  --backup-dir "${EFF_BACKUP_DIR}" \
  --source-pg-container "${PG_CONTAINER}" \
  --docker-image "${DOCKER_IMAGE}" \
  "$@"
