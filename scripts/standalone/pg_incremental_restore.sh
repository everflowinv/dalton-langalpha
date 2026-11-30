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
WORK_DIR="${DALTON_WORK_DIR:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
ENV_FILE="${DALTON_ENV_FILE:-}"
BACKUP_DIR="${DALTON_PG_BASE_BACKUP_DIR:-}"
RESTORE_ROOT="${DALTON_PG_BASE_RESTORE_DIR:-}"
TARGET_ID=""
CONTAINER_NAME=""
VOLUME_NAME=""
DOCKER_IMAGE="dalton-postgres:18-pgvector"
PROJECT_NAME=""
SOURCE_PG_CONTAINER=""
TOOL_MODE="${DALTON_PG_BASE_TOOL_MODE:-auto}"
PG_BIN_DIR="${DALTON_PG_BIN_DIR:-}"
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
  --restore-root <dir>          Isolated parent directory for unique restore subdirectories
                                (default: <work-dir>/backups/pg-restore or DALTON_PG_BASE_RESTORE_DIR).
  --target <backup_id>          Restore up to this backup ID (default: latest verified backup).
  --container-name <name>       Temporary container name (must be new and outside protected production names).
  --volume-name <name>          Optional temporary volume name when bind-mount fallback is used.
  --docker-image <image>        PostgreSQL 18 image for temporary container (default: dalton-postgres:18-pgvector).
  --project-name <name>         Docker Compose project name used to locate the running postgres container.
  --source-pg-container <name>  Live postgres container name to protect from reuse and mount overlap.
  --tool-mode <mode>            Execution mode: auto | docker | host (default: auto).
  --pg-bin-dir <dir>            Host PostgreSQL 18 bin directory (optional).
  --ready-timeout <seconds>     Seconds to wait for temporary DB recovery (default: 180).
  --cleanup                     Remove this run's temporary container, volume (if created), and combined directory.
  --json                        Print raw JSON result instead of formatted report.
  -h, --help                    Show this help message.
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
    --restore-root)
      RESTORE_ROOT="$2"
      shift 2
      ;;
    --restore-root=*)
      RESTORE_ROOT="${1#--restore-root=}"
      shift
      ;;
    --output-dir|--output-dir=*)
      echo "ERROR: --output-dir is not supported; pass --restore-root <dir> so restore creates an isolated unique subdirectory." >&2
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
    --volume-name)
      VOLUME_NAME="$2"
      shift 2
      ;;
    --volume-name=*)
      VOLUME_NAME="${1#--volume-name=}"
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
    --tool-mode)
      TOOL_MODE="$2"
      shift 2
      ;;
    --tool-mode=*)
      TOOL_MODE="${1#--tool-mode=}"
      shift
      ;;
    --pg-bin-dir)
      PG_BIN_DIR="$2"
      shift 2
      ;;
    --pg-bin-dir=*)
      PG_BIN_DIR="${1#--pg-bin-dir=}"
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
WORK_DIR="$(cd "$WORK_DIR" && pwd)"
if [[ -z "$ENV_FILE" ]]; then
  ENV_FILE="${WORK_DIR}/.env"
fi
if [[ -z "$BACKUP_DIR" ]]; then
  BACKUP_DIR="${WORK_DIR}/backups/pg-base"
fi
if [[ -z "$RESTORE_ROOT" ]]; then
  RESTORE_ROOT="${WORK_DIR}/backups/pg-restore"
fi

PG_USER="${PGUSER:-postgres}"
PG_DB="${PGDATABASE:-postgres}"
PG_PASSWORD_VAL="${PGPASSWORD:-}"
ENV_PROJECT_NAME=""
if [[ -f "$ENV_FILE" ]] && [[ ! -L "$ENV_FILE" ]]; then
  ENV_LINES="$("${PY_BIN}" "${LIB_PY}" read-env-pg --env-file "${ENV_FILE}")"
  ENV_PROJECT_NAME="$(printf '%s\n' "${ENV_LINES}" | sed -n '1p')"
  PG_USER="$(printf '%s\n' "${ENV_LINES}" | sed -n '2p')"
  PG_DB="$(printf '%s\n' "${ENV_LINES}" | sed -n '3p')"
  if [[ -z "${PG_PASSWORD_VAL}" ]]; then
    PG_PASSWORD_VAL="$(printf '%s\n' "${ENV_LINES}" | sed -n '4p')"
  fi
fi
PG_USER="${PG_USER:-postgres}"
PG_DB="${PG_DB:-postgres}"

if [[ -z "$SOURCE_PG_CONTAINER" ]]; then
  if [[ -z "$PROJECT_NAME" ]] && [[ -n "$ENV_PROJECT_NAME" ]]; then
    PROJECT_NAME="${ENV_PROJECT_NAME}"
  fi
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
  --tool-mode "${TOOL_MODE}"
  --ready-timeout "${READY_TIMEOUT}"
  --output-format "${OUTPUT_FORMAT}"
)
if [[ -n "$TARGET_ID" ]]; then
  CMD+=(--target "${TARGET_ID}")
fi
if [[ -n "$CONTAINER_NAME" ]]; then
  CMD+=(--container-name "${CONTAINER_NAME}")
fi
if [[ -n "$VOLUME_NAME" ]]; then
  CMD+=(--volume-name "${VOLUME_NAME}")
fi
if [[ -n "$SOURCE_PG_CONTAINER" ]]; then
  CMD+=(--source-pg-container "${SOURCE_PG_CONTAINER}")
fi
if [[ -n "$PG_BIN_DIR" ]]; then
  CMD+=(--pg-bin-dir "${PG_BIN_DIR}")
fi
if [[ "$CLEANUP" -eq 1 ]]; then
  CMD+=(--cleanup)
fi

PGPASSWORD="${PG_PASSWORD_VAL}" "${CMD[@]}"
