#!/usr/bin/env bash
# Standalone Core PostgreSQL 18 incremental physical restore & drill utility.
#
# Combines the latest verified full backup plus subsequent incrementals (or up
# to a specified --target backup ID) via `pg_combinebackup` into a brand-new
# unique subdirectory under the isolated restore root (`<work-dir>/backups/pg-restore`
# by default), starts a NEW temporary PostgreSQL container, waits until readable,
# and prints major table row counts. Refuses production containers, volumes, and
# mount paths.
#
# Usage:
#   bash scripts/standalone/pg_incremental_restore.sh
#   bash scripts/standalone/pg_incremental_restore.sh --target incr-20261201-043000Z
#   bash scripts/standalone/pg_incremental_restore.sh --cleanup
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_PY="${SCRIPT_DIR}/pg_incremental_lib.py"
# shellcheck source=scripts/standalone/_compose_env.sh
source "${SCRIPT_DIR}/_compose_env.sh"
WORK_DIR="${DALTON_WORK_DIR:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
ENV_FILE="${DALTON_ENV_FILE:-}"
BACKUP_DIR="${DALTON_PG_BASE_BACKUP_DIR:-}"
RESTORE_ROOT="${DALTON_PG_BASE_RESTORE_DIR:-}"
TARGET_ID=""
CONTAINER_NAME=""
DOCKER_IMAGE="dalton-postgres:18-pgvector"
PROJECT_NAME=""
SOURCE_PG_CONTAINER=""
READY_TIMEOUT=180
CLEANUP=0
OUTPUT_FORMAT="text"

usage() {
  cat <<'EOF'
Usage: bash scripts/standalone/pg_incremental_restore.sh [OPTIONS]

Options:
  --work-dir <dir>              Deployment directory containing .env (default: repo root).
  --env-file <path>             Explicit .env file path (default: <work-dir>/.env).
  --backup-dir <dir>            Backup directory (default: <work-dir>/backups/pg-base or DALTON_PG_BASE_BACKUP_DIR).
  --target <backup_id>          Restore up to this backup ID (default: latest verified backup).
  --container-name <name>       Temporary container name (must be new and outside protected production names).
  --docker-image <image>        PostgreSQL 18 image for temporary container (default: dalton-postgres:18-pgvector).
  --project-name <name>         Docker Compose project name used to locate the running postgres container.
  --source-pg-container <name>  Live postgres container name to protect from reuse and mount overlap.
  --ready-timeout <seconds>     Seconds to wait for temporary DB recovery (default: 180).
  --cleanup                     Remove this run's temporary container and combined directory.
  --json                        Print raw JSON result instead of formatted report.
  -h, --help                    Show this help message.

Environment:
  DALTON_PG_BASE_RESTORE_DIR    Configured isolated restore root (default: <work-dir>/backups/pg-restore).
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --work-dir)
      WORK_DIR="$2"
      shift 2
      ;;
    --work-dir=*)
      WORK_DIR="${1#--work-dir=}"
      shift
      ;;
    --env-file)
      ENV_FILE="$2"
      shift 2
      ;;
    --env-file=*)
      ENV_FILE="${1#--env-file=}"
      shift
      ;;
    --backup-dir)
      BACKUP_DIR="$2"
      shift 2
      ;;
    --backup-dir=*)
      BACKUP_DIR="${1#--backup-dir=}"
      shift
      ;;
    --output-dir|--output-dir=*|--restore-root|--restore-root=*|--volume-name|--volume-name=*|--tool-mode|--tool-mode=*|--pg-bin-dir|--pg-bin-dir=*)
      echo "ERROR: $1 is not supported; restore uses the configured isolated restore root (DALTON_PG_BASE_RESTORE_DIR) and bind mounts only." >&2
      exit 2
      ;;
    --target)
      TARGET_ID="$2"
      shift 2
      ;;
    --target=*)
      TARGET_ID="${1#--target=}"
      shift
      ;;
    --container-name)
      CONTAINER_NAME="$2"
      shift 2
      ;;
    --container-name=*)
      CONTAINER_NAME="${1#--container-name=}"
      shift
      ;;
    --docker-image)
      DOCKER_IMAGE="$2"
      shift 2
      ;;
    --docker-image=*)
      DOCKER_IMAGE="${1#--docker-image=}"
      shift
      ;;
    --project-name)
      PROJECT_NAME="$2"
      shift 2
      ;;
    --project-name=*)
      PROJECT_NAME="${1#--project-name=}"
      shift
      ;;
    --source-pg-container)
      SOURCE_PG_CONTAINER="$2"
      shift 2
      ;;
    --source-pg-container=*)
      SOURCE_PG_CONTAINER="${1#--source-pg-container=}"
      shift
      ;;
    --ready-timeout)
      READY_TIMEOUT="$2"
      shift 2
      ;;
    --ready-timeout=*)
      READY_TIMEOUT="${1#--ready-timeout=}"
      shift
      ;;
    --cleanup)
      CLEANUP=1
      shift
      ;;
    --json)
      OUTPUT_FORMAT="json"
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

PY_BIN="$(command -v python3 || echo /usr/bin/python3)"
WORK_DIR="$("${PY_BIN}" "${LIB_PY}" canonical-path --label "工作目录" --path "${WORK_DIR}")"
if [[ -z "$ENV_FILE" ]]; then
  ENV_FILE="${WORK_DIR}/.env"
fi
if [[ -z "$BACKUP_DIR" ]]; then
  BACKUP_DIR="${WORK_DIR}/backups/pg-base"
fi
if [[ -z "$RESTORE_ROOT" ]]; then
  RESTORE_ROOT="${WORK_DIR}/backups/pg-restore"
fi
BACKUP_DIR="$("${PY_BIN}" "${LIB_PY}" canonical-path --label "备份根目录" --path "${BACKUP_DIR}")"
RESTORE_ROOT="$("${PY_BIN}" "${LIB_PY}" canonical-path --label "隔离恢复根目录" --path "${RESTORE_ROOT}")"

PG_USER="${PGUSER:-postgres}"
PG_DB="${PGDATABASE:-postgres}"
PG_PASSWORD_VAL="${PGPASSWORD:-}"
ENV_PROJECT_NAME=""
if [[ -f "$ENV_FILE" ]] && [[ ! -L "$ENV_FILE" ]]; then
  RAW_ENV_PROJECT="$(standalone_read_env_file_var "${ENV_FILE}" "COMPOSE_PROJECT_NAME" "")"
  if [[ -n "$RAW_ENV_PROJECT" ]]; then
    ENV_PROJECT_NAME="$(standalone_normalize_env_project_name "${RAW_ENV_PROJECT}")"
  fi
  ENV_LINES="$("${PY_BIN}" "${LIB_PY}" read-env-pg --env-file "${ENV_FILE}")"
  PG_USER="$(printf '%s\n' "${ENV_LINES}" | sed -n '2p')"
  PG_DB="$(printf '%s\n' "${ENV_LINES}" | sed -n '3p')"
  if [[ -z "${PG_PASSWORD_VAL}" ]]; then
    PG_PASSWORD_VAL="$(printf '%s\n' "${ENV_LINES}" | sed -n '4p')"
  fi
fi
PG_USER="${PG_USER:-postgres}"
PG_DB="${PG_DB:-postgres}"

if [[ -z "$PROJECT_NAME" ]] && [[ -n "$ENV_PROJECT_NAME" ]]; then
  PROJECT_NAME="${ENV_PROJECT_NAME}"
fi
if [[ -n "$PROJECT_NAME" ]]; then
  standalone_validate_project_name "${PROJECT_NAME}" "COMPOSE_PROJECT_NAME"
fi

if [[ -z "$SOURCE_PG_CONTAINER" ]]; then
  if [[ -n "$PROJECT_NAME" ]]; then
    if ! MATCHED_RAW="$(docker ps --filter "label=com.docker.compose.project=${PROJECT_NAME}" --filter "label=com.docker.compose.service=postgres" --format '{{.Names}}')"; then
      echo "ERROR: docker ps failed while locating postgres container for compose project '${PROJECT_NAME}'" >&2
      exit 1
    fi
    MATCHED_COUNT="$(printf '%s\n' "${MATCHED_RAW}" | sed '/^$/d' | wc -l | tr -d ' ')"
    if [[ "${MATCHED_COUNT}" -ne 1 ]]; then
      echo "ERROR: compose project '${PROJECT_NAME}' matched ${MATCHED_COUNT} running postgres containers (expected 1); pass --source-pg-container <name>" >&2
      exit 1
    fi
    SOURCE_PG_CONTAINER="$(printf '%s\n' "${MATCHED_RAW}" | sed '/^$/d' | head -n 1)"
  else
    if ! MATCHED_RAW="$(docker ps --filter "label=com.docker.compose.service=postgres" --format '{{.Names}}')"; then
      echo "ERROR: docker ps failed while locating running postgres container" >&2
      exit 1
    fi
    MATCHED_COUNT="$(printf '%s\n' "${MATCHED_RAW}" | sed '/^$/d' | wc -l | tr -d ' ')"
    if [[ "${MATCHED_COUNT}" -ne 1 ]]; then
      echo "ERROR: found ${MATCHED_COUNT} running postgres containers (expected 1); pass --project-name <project> or --source-pg-container <name>" >&2
      exit 1
    fi
    SOURCE_PG_CONTAINER="$(printf '%s\n' "${MATCHED_RAW}" | sed '/^$/d' | head -n 1)"
  fi
fi

CMD=(
  "${PY_BIN}" "${LIB_PY}" restore
  --base-dir "${BACKUP_DIR}"
  --restore-root "${RESTORE_ROOT}"
  --docker-image "${DOCKER_IMAGE}"
  --pg-user "${PG_USER}"
  --pg-db "${PG_DB}"
  --ready-timeout "${READY_TIMEOUT}"
  --output-format "${OUTPUT_FORMAT}"
)
if [[ -n "$TARGET_ID" ]]; then
  CMD+=(--target "${TARGET_ID}")
fi
if [[ -n "$CONTAINER_NAME" ]]; then
  CMD+=(--container-name "${CONTAINER_NAME}")
fi
if [[ -n "$SOURCE_PG_CONTAINER" ]]; then
  CMD+=(--source-pg-container "${SOURCE_PG_CONTAINER}")
fi
if [[ -n "$PROJECT_NAME" ]]; then
  CMD+=(--project-name "${PROJECT_NAME}")
fi
if [[ "$CLEANUP" -eq 1 ]]; then
  CMD+=(--cleanup)
fi

PGPASSWORD="${PG_PASSWORD_VAL}" "${CMD[@]}"
