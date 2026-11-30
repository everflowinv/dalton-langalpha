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
WORK_DIR="${DALTON_WORK_DIR:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
ENV_FILE="${DALTON_ENV_FILE:-}"
PROJECT_NAME="${DALTON_PROJECT_NAME:-}"
PG_CONTAINER=""
BACKUP_DIR="${DALTON_PG_BASE_BACKUP_DIR:-}"
MODE="auto"
TAG="scheduled"
RETAIN_WEEKS="${DALTON_PG_BASE_RETAIN_WEEKS:-4}"
MIN_FREE_GB="${DALTON_PG_BASE_MIN_FREE_GB:-1}"
TOOL_MODE="${DALTON_PG_BASE_TOOL_MODE:-auto}"
PG_BIN_DIR="${DALTON_PG_BIN_DIR:-}"
PG_HOST="127.0.0.1"
PG_PORT="${PG_HOST_PORT:-5432}"
DOCKER_IMAGE=""

usage() {
  cat <<'EOF'
Usage: bash scripts/standalone/pg_incremental_backup.sh [OPTIONS]

Options:
  --work-dir <dir>         Deployment directory containing .env (default: repo root).
  --env-file <path>        Explicit .env file path (default: <work-dir>/.env).
  --backup-dir <dir>       Backup directory (default: <work-dir>/backups/pg-base or DALTON_PG_BASE_BACKUP_DIR).
  --project-name <name>    Docker Compose project name (used to locate the postgres container).
  --pg-container <name>    Explicit PostgreSQL Docker container name.
  --full                   Force a full base backup.
  --incremental            Force an incremental backup based on the latest verified backup_manifest.
  --tag <label>            Tag label (e.g. scheduled, deploy, init, manual-check).
  --retain-weeks <N>       Weeks to keep full backup chains (default: 4).
  --min-free-gb <N>        Minimum free disk space floor in GB (default: 1).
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
    --retain-weeks)
      RETAIN_WEEKS="$2"
      shift 2
      ;;
    --retain-weeks=*)
      RETAIN_WEEKS="${1#--retain-weeks=}"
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
      shift 2
      ;;
    --pg-port=*)
      PG_PORT="${1#--pg-port=}"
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
WORK_DIR="$(cd "$WORK_DIR" && pwd)"
if [[ -z "$ENV_FILE" ]]; then
  ENV_FILE="${WORK_DIR}/.env"
fi
if [[ -z "$BACKUP_DIR" ]]; then
  BACKUP_DIR="${WORK_DIR}/backups/pg-base"
fi

PG_USER="postgres"
PG_DB="postgres"
PG_PASSWORD_VAL=""
if [[ -f "$ENV_FILE" ]] && [[ -f "${SCRIPT_DIR}/storage_config.py" ]]; then
  if PG_CFG_JSON="$("${PY_BIN}" "${SCRIPT_DIR}/storage_config.py" resolve-pg-config --env-file "$ENV_FILE" --default-host postgres --caller backup 2>/dev/null)"; then
    PG_USER="$(printf '%s' "$PG_CFG_JSON" | "${PY_BIN}" -c 'import json,sys; print(json.load(sys.stdin).get("user") or "postgres")')"
    PG_DB="$(printf '%s' "$PG_CFG_JSON" | "${PY_BIN}" -c 'import json,sys; print(json.load(sys.stdin).get("dbname") or "postgres")')"
    PG_PASSWORD_VAL="$(printf '%s' "$PG_CFG_JSON" | "${PY_BIN}" -c 'import json,sys; print(json.load(sys.stdin).get("password") or "")')"
  fi
fi

if [[ -z "$PG_CONTAINER" ]]; then
  if [[ -z "$PROJECT_NAME" ]] && [[ -f "$ENV_FILE" ]]; then
    PROJECT_NAME="$("${PY_BIN}" - "$ENV_FILE" <<'PY'
import re, sys
for raw in open(sys.argv[1], encoding="utf-8"):
    line = raw.strip()
    if not line or line.startswith("#"):
        continue
    m = re.match(r"^(?:export\s+)?COMPOSE_PROJECT_NAME\s*=\s*(.+)$", line)
    if m:
        val = m.group(1).strip().strip('"').strip("'")
        if val:
            print(val)
            break
PY
)"
  fi
  if [[ -n "$PROJECT_NAME" ]]; then
    PG_CONTAINER="$(docker ps --filter "label=com.docker.compose.project=${PROJECT_NAME}" --filter "label=com.docker.compose.service=postgres" --format '{{.Names}}' | head -n 1 || true)"
  fi
  if [[ -z "$PG_CONTAINER" ]]; then
    PG_CONTAINER="$(docker ps --filter "label=com.docker.compose.service=postgres" --format '{{.Names}}' | head -n 1 || true)"
  fi
  if [[ -z "$PG_CONTAINER" ]]; then
    echo "$(date '+%F %T') fail could not locate a running postgres container; pass --pg-container <name>" >&2
    exit 1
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
  --retain-full-weeks "${RETAIN_WEEKS}"
  --min-free-gb "${MIN_FREE_GB}"
  --tool-mode "${TOOL_MODE}"
  --pg-host "${PG_HOST}"
  --pg-port "${PG_PORT}"
  --pg-user "${PG_USER}"
  --pg-db "${PG_DB}"
)
if [[ -n "$PG_BIN_DIR" ]]; then
  CMD+=(--pg-bin-dir "${PG_BIN_DIR}")
fi
if [[ -n "$DOCKER_IMAGE" ]]; then
  CMD+=(--docker-image "${DOCKER_IMAGE}")
fi

set +e
JSON_OUT="$(PGPASSWORD="${PG_PASSWORD_VAL}" "${CMD[@]}" 2>"${ERR_TMP}")"
RC=$?
set -e

if [[ "${RC}" -ne 0 ]] || [[ -z "${JSON_OUT}" ]]; then
  ERR_LINE="$(tail -n 1 "${ERR_TMP}" 2>/dev/null | tr '\n' ' ' || true)"
  echo "$(date '+%F %T') fail rc=${RC} mode=${MODE} tag=${TAG} ${ERR_LINE}"
  exit "${RC:-1}"
fi

SUMMARY_LINE="$(printf '%s' "${JSON_OUT}" | "${PY_BIN}" -c '
import json, sys
d = json.load(sys.stdin)
print(f"{d[\"human_size\"]} {d[\"backup_path\"]} id={d[\"backup_id\"]} kind={d[\"kind\"]} tag={d[\"tag\"]} verified={str(bool(d[\"verified\"])).lower()}")
')"
echo "$(date '+%F %T') ok  ${SUMMARY_LINE}"
