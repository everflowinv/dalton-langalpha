#!/usr/bin/env bash
# Everflow production PostgreSQL 18 incremental restore & drill wrapper.
#
# Combines the latest verified full backup + incrementals (or up to --target)
# via `pg_combinebackup` into a brand-new directory and starts a NEW temporary
# container, printing major table row counts. Refuses production containers and
# volumes (`dalton-langalpha-postgres-1`, `langalpha-postgresql-data`).
#
# Usage:
#   bash scripts/dalton/ops/prod/pg_incremental_restore.sh
#   bash scripts/dalton/ops/prod/pg_incremental_restore.sh --target incr-20261201-043000Z --cleanup
set -euo pipefail
umask 077

export PATH="/opt/homebrew/opt/postgresql@18/bin:/usr/local/opt/postgresql@18/bin:/usr/local/bin:/opt/homebrew/bin:/Applications/Docker.app/Contents/Resources/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${DALTON_REPO_ROOT:-$(cd "${SCRIPT_DIR}/../../../.." && pwd)}"
STANDALONE_RESTORE="${REPO_ROOT}/scripts/standalone/pg_incremental_restore.sh"

EXT_MOUNT_ROOT="${DALTON_EXTERNAL_MOUNT_ROOT:-/Volumes/EveSSD}"
BACKUP_ROOT="${DALTON_BACKUP_ROOT:-${EXT_MOUNT_ROOT}/Dalton/backups}"
BASE_BACKUP_DIR="${DALTON_PG_BASE_BACKUP_DIR:-${BACKUP_ROOT}/pg-base}"
PG_CONTAINER="${DALTON_POSTGRES_CONTAINER:-dalton-langalpha-postgres-1}"
DOCKER_IMAGE="${DALTON_PG_RESTORE_DOCKER_IMAGE:-dalton-postgres:18-pgvector}"

exec /bin/bash "${STANDALONE_RESTORE}" \
  --work-dir "${REPO_ROOT}" \
  --backup-dir "${BASE_BACKUP_DIR}" \
  --source-pg-container "${PG_CONTAINER}" \
  --docker-image "${DOCKER_IMAGE}" \
  "$@"
