#!/usr/bin/env bash
# Standalone Core PostgreSQL 18 incremental physical backup utility.
#
# Runs weekly full + daily incremental physical backups using PostgreSQL 18's
# built-in `pg_basebackup -Fp -X stream [--incremental=...]` and verifies each
# backup with `pg_verifybackup` before atomic promotion and retention pruning.
#
# Usage:
#   bash scripts/standalone/pg_incremental_backup.sh
#   bash scripts/standalone/pg_incremental_backup.sh --full
#   bash scripts/standalone/pg_incremental_backup.sh --incremental --tag deploy
#   bash scripts/standalone/pg_incremental_backup.sh --backup-dir /var/backups/dalton/pg-base
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_PY="${SCRIPT_DIR}/pg_incremental_lib.py"
# shellcheck source=scripts/standalone/_compose_env.sh
source "${SCRIPT_DIR}/_compose_env.sh"
WORK_DIR="${DALTON_WORK_DIR:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
ENV_FILE="${DALTON_ENV_FILE:-}"
PROJECT_NAME="${DALTON_PROJECT_NAME:-}"
PG_CONTAINER=""
BACKUP_DIR="${DALTON_PG_BASE_BACKUP_DIR:-}"
MODE="auto"
TAG="scheduled"
RETAIN_FULLS="${DALTON_PG_BASE_RETAIN_FULLS:-${DALTON_PG_BASE_RETAIN_WEEKS:-2}}"
MIN_FREE_GB="${DALTON_PG_BASE_MIN_FREE_GB:-0}"
TOOL_MODE="${DALTON_PG_BASE_TOOL_MODE:-auto}"
PG_BIN_DIR="${DALTON_PG_BIN_DIR:-}"
PG_HOST="127.0.0.1"
PG_PORT="${PG_HOST_PORT:-5432}"
PG_PORT_EXPLICIT=0
DOCKER_IMAGE=""

usage() {
  cat <<'EOF'
Usage: bash scripts/standalone/pg_incremental_backup.sh [OPTIONS]

Options:
  --work-dir <dir>         Deployment directory containing .env (default: repo root).
  --env-file <path>        Explicit .env file path (default: <work-dir>/.env).
  --backup-dir <dir>       Backup directory (default: <work-dir>/backups/pg-base or DALTON_PG_BASE_BACKUP_DIR).
  --project-name <name>    Docker Compose project name (fails if no running postgres exists in this project).
  --pg-container <name>    Explicit PostgreSQL Docker container name.
  --full                   Force a full base backup.
  --incremental            Force an incremental backup based on the latest verified backup_manifest.
  --tag <label>            Tag label (e.g. scheduled, deploy, init, manual-check).
  --retain-fulls <N>       Number of verified full backup chains to retain (default: 2).
  --min-free-gb <N>        Optional extra free disk space floor in GB (default: 0; uses 1.2x estimated backup size).
  --tool-mode <mode>       Execution mode: auto | docker | host (default: auto).
  --pg-bin-dir <dir>       Host PostgreSQL 18 bin directory (optional, used in host/auto fallback).
  --pg-host <host>         Host PostgreSQL address for host mode (default: 127.0.0.1).
  --pg-port <port>         Host PostgreSQL port for host mode (default: 5432).
  --docker-image <image>   Override PostgreSQL 18 Docker image for backup tools.
  -h, --help               Show this help message.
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
    --project-name)
      PROJECT_NAME="$2"
      shift 2
      ;;
    --project-name=*)
      PROJECT_NAME="${1#--project-name=}"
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
    --pg-host)
      PG_HOST="$2"
      shift 2
      ;;
    --pg-host=*)
      PG_HOST="${1#--pg-host=}"
      shift
      ;;
    --pg-port)
      PG_PORT="$2"
      PG_PORT_EXPLICIT=1
      shift 2
      ;;
    --pg-port=*)
      PG_PORT="${1#--pg-port=}"
      PG_PORT_EXPLICIT=1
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

PY_BIN="$(command -v python3 || echo /usr/bin/python3)"
WORK_DIR="$("${PY_BIN}" "${LIB_PY}" canonical-path --label "工作目录" --path "${WORK_DIR}")"
if [[ -z "$ENV_FILE" ]]; then
  ENV_FILE="${WORK_DIR}/.env"
fi
if [[ -z "$BACKUP_DIR" ]]; then
  BACKUP_DIR="${WORK_DIR}/backups/pg-base"
fi
BACKUP_DIR="$("${PY_BIN}" "${LIB_PY}" canonical-path --label "备份根目录" --path "${BACKUP_DIR}")"

PG_USER="${PGUSER:-postgres}"
PG_DB="${PGDATABASE:-postgres}"
PG_PASSWORD_VAL="${PGPASSWORD:-}"
ENV_PROJECT_NAME=""
ENV_PG_PORT=""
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
  ENV_PG_PORT="$(printf '%s\n' "${ENV_LINES}" | sed -n '5p')"
  if [[ "$PG_PORT_EXPLICIT" -eq 0 ]] && [[ -n "$ENV_PG_PORT" ]]; then
    PG_PORT="${ENV_PG_PORT}"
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

if [[ -z "$PG_CONTAINER" ]]; then
  if [[ -n "$PROJECT_NAME" ]]; then
    # Strictly scope to the named Compose project; never fall back to another project's postgres.
    MATCHED_RAW="$(docker ps --filter "label=com.docker.compose.project=${PROJECT_NAME}" --filter "label=com.docker.compose.service=postgres" --format '{{.Names}}' || true)"
    MATCHED_COUNT="$(printf '%s\n' "${MATCHED_RAW}" | sed '/^$/d' | wc -l | tr -d ' ')"
    if [[ "${MATCHED_COUNT}" -ne 1 ]]; then
      echo "$(date '+%F %T') fail compose project '${PROJECT_NAME}' matched ${MATCHED_COUNT} running postgres containers (expected 1); pass --pg-container <name>" >&2
      exit 1
    fi
    PG_CONTAINER="$(printf '%s\n' "${MATCHED_RAW}" | sed '/^$/d' | head -n 1)"
  else
    MATCHED_RAW="$(docker ps --filter "label=com.docker.compose.service=postgres" --format '{{.Names}}' || true)"
    MATCHED_COUNT="$(printf '%s\n' "${MATCHED_RAW}" | sed '/^$/d' | wc -l | tr -d ' ')"
    if [[ "${MATCHED_COUNT}" -ne 1 ]]; then
      echo "$(date '+%F %T') fail found ${MATCHED_COUNT} running postgres containers (expected 1); pass --project-name <project> or --pg-container <name>" >&2
      exit 1
    fi
    PG_CONTAINER="$(printf '%s\n' "${MATCHED_RAW}" | sed '/^$/d' | head -n 1)"
  fi
fi

ERR_TMP="$(mktemp "/tmp/pg-incr-backup-err.XXXXXX")"
trap 'rm -f "${ERR_TMP}" 2>/dev/null || true' EXIT

CMD=(
  "${PY_BIN}" "${LIB_PY}" backup
  --base-dir "${BACKUP_DIR}"
  --pg-container "${PG_CONTAINER}"
  --mode "${MODE}"
  --tag "${TAG}"
  --retain-fulls "${RETAIN_FULLS}"
  --min-free-gb "${MIN_FREE_GB}"
  --tool-mode "${TOOL_MODE}"
  --pg-host "${PG_HOST}"
  --pg-port "${PG_PORT}"
  --pg-user "${PG_USER}"
  --pg-db "${PG_DB}"
  --output-format summary
)
if [[ -n "$PG_BIN_DIR" ]]; then
  CMD+=(--pg-bin-dir "${PG_BIN_DIR}")
fi
if [[ -n "$DOCKER_IMAGE" ]]; then
  CMD+=(--docker-image "${DOCKER_IMAGE}")
fi

set +e
SUMMARY_OUT="$(PGPASSWORD="${PG_PASSWORD_VAL}" "${CMD[@]}" 2>"${ERR_TMP}")"
RC=$?
set -e

if [[ "${RC}" -ne 0 ]] || [[ -z "${SUMMARY_OUT}" ]]; then
  ERR_LINE="$(tail -n 1 "${ERR_TMP}" 2>/dev/null | tr '\n' ' ' || true)"
  echo "$(date '+%F %T') fail rc=${RC} mode=${MODE} tag=${TAG} ${ERR_LINE}"
  if [[ "${RC}" -ne 0 ]]; then
    exit "${RC}"
  fi
  exit 1
fi

printf '%s\n' "${SUMMARY_OUT}"
