#!/usr/bin/env bash
# Daily / tagged Everflow Dalton consistent backup set (§3.1):
#   verify-mount -> GC advisory locks -> REPEATABLE READ pg_export_snapshot ->
#   pg_dump -Fc --snapshot -> list_object_versions + mirror pool -> terminal asr_jobs ->
#   storage_refs full reconciliation -> atomic same-disk promote -> tiered retention & pool prune.
#
# Always emits a single terminal summary line compatible with deploy_main.sh:
#   "YYYY-mm-dd HH:MM:SS ok <size> <dump_path> set=<backup_set_id>"
set -euo pipefail
umask 077

export PATH="/usr/local/bin:/opt/homebrew/bin:/Applications/Docker.app/Contents/Resources/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OPS_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
REPO_ROOT="${DALTON_REPO_ROOT:-$(cd "${SCRIPT_DIR}/../../../.." && pwd)}"
BACKUP_LIB="${OPS_DIR}/backup_lib.py"
LOCAL_BACKUP_SET_PY="${SCRIPT_DIR}/local_backup_set.py"

TAG="${DALTON_BACKUP_TAG:-auto}"
SKIP_MOUNT_CHECK=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --tag)
            TAG="$2"
            shift 2
            ;;
        --tag=*)
            TAG="${1#--tag=}"
            shift
            ;;
        --skip-mount-check)
            SKIP_MOUNT_CHECK=1
            shift
            ;;
        -h|--help)
            cat <<'EOF'
Usage: backup.sh [--tag auto|daily|weekly|deploy|manual-<label>] [--skip-mount-check]
EOF
            exit 0
            ;;
        *)
            echo "$(date '+%F %T') fail unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

# Resolve --tag auto: consume one-shot deploy/manual tag hint written by deploy_main.sh,
# otherwise use "weekly" on Sunday (weekday 0) and "daily" Monday-Saturday.
if [[ "${TAG}" == "auto" ]]; then
    TAG_HINT_FILE="${DALTON_PG_BACKUP_TAG_FILE:-${HOME}/Library/Logs/.dalton-pg-backup.next-tag}"
    HINT_VAL=""
    if [[ -f "${TAG_HINT_FILE}" ]] && [[ ! -L "${TAG_HINT_FILE}" ]]; then
        HINT_VAL="$(tr -d '[:space:]' < "${TAG_HINT_FILE}" 2>/dev/null || true)"
        rm -f "${TAG_HINT_FILE}" 2>/dev/null || true
    fi
    case "${HINT_VAL}" in
        daily|weekly|deploy|manual-*)
            TAG="${HINT_VAL}"
            ;;
        *)
            WEEKDAY_NUM="${DALTON_BACKUP_WEEKDAY:-$(date +%w)}"
            if [[ "${WEEKDAY_NUM}" == "0" ]]; then
                TAG="weekly"
            else
                TAG="daily"
            fi
            ;;
    esac
fi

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
EXT_MOUNT_ROOT="${DALTON_EXTERNAL_MOUNT_ROOT:-/Volumes/EveSSD}"
BACKUP_ROOT="${DALTON_BACKUP_ROOT:-${EXT_MOUNT_ROOT}/Dalton/backups}"
BACKUP_DIR="${DALTON_BACKUP_DIR:-${BACKUP_ROOT}/pg}"
ASR_JOBS_DIR="${DALTON_ASR_JOBS_DIR:-${REPO_ROOT}/var/dalton/asr_jobs}"
COMPOSE_FILES="${DALTON_BACKUP_COMPOSE_FILES:-docker-compose.yml:docker-compose.dalton.yml}"
DETAIL_LOG="${DALTON_BACKUP_DETAIL_LOG:-${HOME}/Library/Logs/dalton-pg-backup-detail.log}"

# Resolve backup set ID early so any early failure (python_check, dotenv parse error, unmounted drive)
# still emits `set=<ID>` and deploy_main.sh aborts immediately instead of timing out.
NEXT_ID_FILE="${DALTON_PG_BACKUP_NEXT_ID_FILE:-${HOME}/Library/Logs/.dalton-pg-backup.next-set-id}"
ACTIVE_ID_FILE="${DALTON_PG_BACKUP_ACTIVE_ID_FILE:-${HOME}/Library/Logs/.dalton-pg-backup.active-set-id}"
SET_ID_HINT=""
if [[ -f "${NEXT_ID_FILE}" ]] && [[ ! -L "${NEXT_ID_FILE}" ]]; then
    SET_ID_HINT="$(tr -d '[:space:]' < "${NEXT_ID_FILE}" 2>/dev/null || true)"
    rm -f "${NEXT_ID_FILE}" 2>/dev/null || true
fi
if [[ -n "${SET_ID_HINT}" ]] && [[ "${SET_ID_HINT}" =~ ^[A-Za-z0-9._-]{1,128}$ ]]; then
    RUN_SET_ID="${SET_ID_HINT}"
else
    RUN_SET_ID="$(date +%Y%m%d-%H%M%S)"
fi

# Verify the selected Python interpreter can import python-dotenv before proceeding.
# Never silently fall back to another interpreter when the selected one lacks python-dotenv.
if [[ -z "${PY_BIN}" ]] || [[ ! -x "${PY_BIN}" ]]; then
    echo "$(date '+%F %T') fail set=${RUN_SET_ID} python_check: Python 解释器不可执行 (${PY_BIN:-<empty>})；请用仓库 .venv 或设置 DALTON_REPO_PYTHON" >&2
    exit 1
fi
if ! "${PY_BIN}" -c 'import dotenv' >/dev/null 2>&1; then
    echo "$(date '+%F %T') fail set=${RUN_SET_ID} python_check: Python 解释器 (${PY_BIN}) 无法导入 python-dotenv；请用仓库 .venv 或设置 DALTON_REPO_PYTHON" >&2
    exit 1
fi

cd "${REPO_ROOT}"

# Explicit allowlist of Postgres, object-storage, and backup keys loaded from repo `.env`.
# Parsed with python-dotenv (`dotenv_values(..., interpolate=True)`), never `source .env`,
# so unquoted values containing spaces never trigger shell execution or exit 127.
BACKUP_DOTENV_KEYS=(
    DATABASE_URL
    DB_HOST
    DB_PORT
    DB_NAME
    DB_USER
    DB_PASSWORD
    DB_SSLMODE
    POSTGRES_USER
    POSTGRES_DB
    POSTGRES_PASSWORD
    DALTON_BACKUP_PG_DSN
    STORAGE_PROVIDER
    STORAGE_ENDPOINT_URL
    STORAGE_BROWSER_ENDPOINT_URL
    STORAGE_BUCKET_NAME
    STORAGE_ACCESS_KEY_ID
    STORAGE_SECRET_ACCESS_KEY
    STORAGE_REGION
    STORAGE_ADDRESSING_STYLE
    STORAGE_KEY_PREFIX
    STORAGE_PUBLIC_URL_BASE
    DALTON_HOST_STORAGE_ENDPOINT_URL
    S3_ENDPOINT_URL
    S3_BUCKET_NAME
    S3_ACCESS_KEY_ID
    S3_SECRET_ACCESS_KEY
    S3_REGION
    S3_PUBLIC_URL_BASE
    AWS_ACCESS_KEY_ID
    AWS_SECRET_ACCESS_KEY
    AWS_SESSION_TOKEN
    AWS_DEFAULT_REGION
    AWS_REGION
    OSS_BUCKET_NAME
    OSS_ENDPOINT
    MINIO_ROOT_USER
    MINIO_ROOT_PASSWORD
    PUBLIC_APP_URL
    DALTON_ASR_STORAGE_ENDPOINT_URL
    DALTON_ASR_STORAGE_BUCKET_NAME
    DALTON_ASR_STORAGE_ACCESS_KEY_ID
    DALTON_ASR_STORAGE_SECRET_ACCESS_KEY
    DALTON_ASR_STORAGE_REGION
    DALTON_ASR_STORAGE_ADDRESSING_STYLE
    DALTON_ASR_STORAGE_KEY_PREFIX
    DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL
    DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME
    DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID
    DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY
    DALTON_CHAT_UPLOAD_STORAGE_REGION
    DALTON_CHAT_UPLOAD_STORAGE_ADDRESSING_STYLE
    DALTON_CHAT_UPLOAD_STORAGE_KEY_PREFIX
    APP_ENV
    DALTON_PROFILE
    COMPOSE_PROJECT_NAME
    COMPOSE_PROFILES
    DALTON_BACKUP_MAX_MISSING_REFS
    DALTON_BACKUP_LOCK_TIMEOUT_S
    DALTON_BACKUP_PG_DUMP_TIMEOUT_S
    DALTON_BACKUP_MIRROR_TIMEOUT_S
    DALTON_BACKUP_SNAPSHOT_IMPORT_TIMEOUT_S
    DALTON_BACKUP_SET_MODE
    DALTON_PRUNE_SCRIPT
    DALTON_BACKUP_ALERTS_FILE
    DALTON_OPS_ALERTS_FILE
)

# Parse repo `.env` strictly via Python dotenv parser (allowlisted keys only, fail loud on syntax error).
if [[ "${DALTON_BACKUP_LOAD_ENV:-1}" == "1" ]] && [[ -f "${REPO_ROOT}/.env" ]] && [[ ! -L "${REPO_ROOT}/.env" ]]; then
    BACKUP_ENV_KEY_ARGS=()
    for _bk_key in "${BACKUP_DOTENV_KEYS[@]}"; do
        BACKUP_ENV_KEY_ARGS+=(--allow-key "${_bk_key}")
    done
    ENV_ERR_TMP="$(mktemp "/tmp/backup-sh-dotenv-err.XXXXXX")"
    trap 'rm -f "${ENV_ERR_TMP}" 2>/dev/null || true' EXIT
    ENV_EXPORTS=""
    set +e
    ENV_EXPORTS="$("${PY_BIN}" "${BACKUP_LIB}" export-dotenv \
        --env-file "${REPO_ROOT}/.env" \
        "${BACKUP_ENV_KEY_ARGS[@]}" 2>"${ENV_ERR_TMP}")"
    ENV_RC=$?
    set -e
    if [[ "${ENV_RC}" -ne 0 ]]; then
        ENV_ERR_LINE="$(tr '\n' ' ' < "${ENV_ERR_TMP}" 2>/dev/null | sed -e 's/[[:space:]]*$//' || true)"
        rm -f "${ENV_ERR_TMP}" 2>/dev/null || true
        echo "$(date '+%F %T') fail set=${RUN_SET_ID} dotenv_parse: ${ENV_ERR_LINE}" >&2
        exit "${ENV_RC}"
    fi
    rm -f "${ENV_ERR_TMP}" 2>/dev/null || true
    trap - EXIT
    if [[ -n "${ENV_EXPORTS}" ]]; then
        eval "${ENV_EXPORTS}"
    fi
    unset ENV_EXPORTS
fi

if [[ "${DALTON_BACKUP_SET_MODE:-consistent}" == "legacy" ]]; then
    mkdir -p "${BACKUP_DIR}"
    OUT="${BACKUP_DIR}/dalton-pg-$(date +%Y%m%d-%H%M%S).dump"
    docker compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "${OUT}.tmp"
    [ -s "${OUT}.tmp" ] && mv "${OUT}.tmp" "${OUT}"
    PRUNE_SCRIPT="${DALTON_PRUNE_SCRIPT:-${BACKUP_DIR}/prune_backups.py}"
    if [[ -f "${PRUNE_SCRIPT}" ]]; then
        /usr/bin/python3 "${PRUNE_SCRIPT}" --apply >/dev/null
    fi
    echo "$(date '+%F %T') ok $(du -h "${OUT}" | cut -f1) ${OUT}"
    exit 0
fi

# Verify external drive mount & standard layout before writing anything.
if [[ "${SKIP_MOUNT_CHECK}" != "1" ]]; then
    if ! MOUNT_ERR="$("${PY_BIN}" "${BACKUP_LIB}" verify-mount \
        --mount-root "${EXT_MOUNT_ROOT}" \
        --backups-root "${BACKUP_ROOT}" 2>&1)"; then
        MOUNT_ERR_LINE="$(printf '%s\n' "${MOUNT_ERR}" | tr '\n' ' ' | sed -e 's/[[:space:]]*$//')"
        echo "$(date '+%F %T') fail set=${RUN_SET_ID} mount_check: ${MOUNT_ERR_LINE}"
        exit 1
    fi
fi

mkdir -p "$(dirname "${DETAIL_LOG}")" 2>/dev/null || true

# Publish active set ID while running so deploy_main.sh can track and resume after completion.
mkdir -p "$(dirname "${ACTIVE_ID_FILE}")" 2>/dev/null || true
printf '%s\n' "${RUN_SET_ID}" > "${ACTIVE_ID_FILE}" 2>/dev/null || true

RUN_ARGS=(
    run
    --mount-root "${EXT_MOUNT_ROOT}"
    --backups-root "${BACKUP_ROOT}"
    --tag "${TAG}"
    --set-id "${RUN_SET_ID}"
    --compose-files "${COMPOSE_FILES}"
)
if [[ -d "${ASR_JOBS_DIR}" ]]; then
    RUN_ARGS+=(--asr-jobs-dir "${ASR_JOBS_DIR}")
fi
if [[ "${SKIP_MOUNT_CHECK}" == "1" ]]; then
    RUN_ARGS+=(--skip-mount-check)
fi

ERR_TMP="$(mktemp "${BACKUP_ROOT}/.tmp/backup-sh-err.XXXXXX" 2>/dev/null || mktemp "/tmp/backup-sh-err.XXXXXX")"
trap 'rm -f "${ERR_TMP}" "${ACTIVE_ID_FILE}" 2>/dev/null || true' EXIT

set +e
JSON_OUT="$("${PY_BIN}" "${LOCAL_BACKUP_SET_PY}" "${RUN_ARGS[@]}" 2>"${ERR_TMP}")"
RC=$?
set -e

if [[ -s "${ERR_TMP}" ]]; then
    cat "${ERR_TMP}" >> "${DETAIL_LOG}" 2>/dev/null || true
fi

if [[ "${RC}" -ne 0 ]] || [[ -z "${JSON_OUT}" ]]; then
    ERR_LINE="$(tail -n 1 "${ERR_TMP}" 2>/dev/null | tr '\n' ' ' || true)"
    echo "$(date '+%F %T') fail rc=${RC} set=${RUN_SET_ID} ${ERR_LINE}"
    exit "${RC:-1}"
fi

PARSED="$(printf '%s' "${JSON_OUT}" | "${PY_BIN}" "${SCRIPT_DIR}/offsite_sync.py" read-json-field --field dump_path --field backup_set_id)"
DUMP_PATH="$(printf '%s\n' "${PARSED}" | sed -n '1p')"
SET_ID="$(printf '%s\n' "${PARSED}" | sed -n '2p')"
HUMAN_SIZE="$(du -h "${DUMP_PATH}" | awk '{print $1}')"

echo "$(date '+%F %T') ok  ${HUMAN_SIZE} ${DUMP_PATH} set=${SET_ID}"
