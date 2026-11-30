#!/usr/bin/env bash
# Standalone Core PostgreSQL 18 incremental physical restore & drill utility.
#
# Combines the latest verified full backup plus subsequent incrementals (or up
# to a specified --target backup ID) via `pg_combinebackup` into a brand-new
# directory, starts a NEW temporary PostgreSQL container, waits until readable,
# and prints major table row counts. Refuses production containers/volumes.
#
# Usage:
#   bash scripts/standalone/pg_incremental_restore.sh
#   bash scripts/standalone/pg_incremental_restore.sh --target incr-20261201-043000Z
#   bash scripts/standalone/pg_incremental_restore.sh --output-dir /tmp/drill-01 --cleanup
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_PY="${SCRIPT_DIR}/pg_incremental_lib.py"
WORK_DIR="${DALTON_WORK_DIR:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
ENV_FILE="${DALTON_ENV_FILE:-}"
BACKUP_DIR="${DALTON_PG_BASE_BACKUP_DIR:-}"
OUTPUT_DIR="${DALTON_PG_BASE_RESTORE_DIR:-}"
TARGET_ID=""
CONTAINER_NAME=""
VOLUME_NAME=""
DOCKER_IMAGE="dalton-postgres:18-pgvector"
SOURCE_PG_CONTAINER=""
TOOL_MODE="${DALTON_PG_BASE_TOOL_MODE:-auto}"
PG_BIN_DIR="${DALTON_PG_BIN_DIR:-}"
READY_TIMEOUT=180
CLEANUP=0
PRINT_JSON=0

usage() {
  cat <<'EOF'
Usage: bash scripts/standalone/pg_incremental_restore.sh [OPTIONS]

Options:
  --work-dir <dir>              Deployment directory containing .env (default: repo root).
  --env-file <path>             Explicit .env file path (default: <work-dir>/.env).
  --backup-dir <dir>            Backup directory (default: <work-dir>/backups/pg-base or DALTON_PG_BASE_BACKUP_DIR).
  --output-dir <dir>            Brand-new empty directory for combined PGDATA (default: auto temp dir).
  --target <backup_id>          Restore up to this backup ID (default: latest verified backup).
  --container-name <name>       Temporary container name (must not match production or existing containers).
  --volume-name <name>          Optional temporary volume name when bind-mount fallback is used.
  --docker-image <image>        PostgreSQL 18 image for temporary container (default: dalton-postgres:18-pgvector).
  --source-pg-container <name>  Live postgres container name to protect from reuse.
  --tool-mode <mode>            Execution mode: auto | docker | host (default: auto).
  --pg-bin-dir <dir>            Host PostgreSQL 18 bin directory (optional).
  --ready-timeout <seconds>     Seconds to wait for temporary DB recovery (default: 180).
  --cleanup                     Stop and remove the temporary container (and temp volume) after printing counts.
  --json                        Print raw JSON result instead of formatted table.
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
    --output-dir)
      OUTPUT_DIR="$2"
      shift 2
      ;;
    --output-dir=*)
      OUTPUT_DIR="${1#--output-dir=}"
      shift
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
      PRINT_JSON=1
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

PG_USER="postgres"
PG_DB="postgres"
PG_PASSWORD_VAL=""
if [[ -f "$ENV_FILE" ]] && [[ -f "${SCRIPT_DIR}/storage_config.py" ]]; then
  if PG_CFG_JSON="$("${PY_BIN}" "${SCRIPT_DIR}/storage_config.py" resolve-pg-config --env-file "$ENV_FILE" --default-host postgres --caller restore 2>/dev/null)"; then
    PG_USER="$(printf '%s' "$PG_CFG_JSON" | "${PY_BIN}" -c 'import json,sys; print(json.load(sys.stdin).get("user") or "postgres")')"
    PG_DB="$(printf '%s' "$PG_CFG_JSON" | "${PY_BIN}" -c 'import json,sys; print(json.load(sys.stdin).get("dbname") or "postgres")')"
    PG_PASSWORD_VAL="$(printf '%s' "$PG_CFG_JSON" | "${PY_BIN}" -c 'import json,sys; print(json.load(sys.stdin).get("password") or "")')"
  fi
fi

CMD=(
  "${PY_BIN}" "${LIB_PY}" restore
  --base-dir "${BACKUP_DIR}"
  --docker-image "${DOCKER_IMAGE}"
  --pg-user "${PG_USER}"
  --pg-db "${PG_DB}"
  --tool-mode "${TOOL_MODE}"
  --ready-timeout "${READY_TIMEOUT}"
)
if [[ -n "$OUTPUT_DIR" ]]; then
  CMD+=(--output-dir "${OUTPUT_DIR}")
fi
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

JSON_OUT="$(PGPASSWORD="${PG_PASSWORD_VAL}" "${CMD[@]}")"
if [[ "$PRINT_JSON" -eq 1 ]]; then
  printf '%s\n' "${JSON_OUT}"
  exit 0
fi

printf '%s' "${JSON_OUT}" | "${PY_BIN}" -c '
import json, sys
d = json.load(sys.stdin)
print(f"Restore OK: target={d[\"target_backup_id\"]} chain={\" -> \".join(d[\"chain\"])}")
print(f"Combined dir: {d[\"combined_dir\"]}")
print(f"Temp container: {d[\"container_name\"]} (cleaned_up={d[\"cleaned_up\"]})")
if d.get("temp_volume"):
    print(f"Temp volume: {d[\"temp_volume\"]}")
tables = d.get("tables") or []
print(f"Major public tables ({len(tables)}):")
for row in tables:
    print(f"  {row[\"table\"]:<40} {row[\"row_count\"]}")
if not d.get("cleaned_up"):
    cname = d["container_name"]
    print("")
    print(f"Inspect: docker exec -it {cname} psql -U postgres -d postgres")
    if d.get("temp_volume"):
        print(f"Cleanup: docker rm -f {cname} && docker volume rm -f {d[\"temp_volume\"]}")
    else:
        print(f"Cleanup: docker rm -f {cname}")
'
