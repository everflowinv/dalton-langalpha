#!/usr/bin/env bash
# Standalone Core smooth in-place upgrade utility.
#
# Pipeline (Compose-managed PostgreSQL only):
#   1. Take a full zero-downtime pre-upgrade backup using the EXISTING (old)
#      scripts/standalone/backup.sh BEFORE modifying any release files.
#   2. Tag the existing `backend`, `edge`, and `crawler` images as
#      `pre-upgrade-<timestamp>` and snapshot the old release files into
#      `<work-dir>/.upgrade-backup/<timestamp>/`.
#   3. Extract the new release into a temporary directory, validate required
#      files, and then replace the release files in `--work-dir` (preserving
#      `.env`, `backups/`, `.upgrade-backup/`, custom certs, and extra snippets).
#   4. Build updated images (unless `--skip-build`), run `migrate` + `minio-init`,
#      rolling-replace `backend` (wait `/health`), `crawler`, and `edge`, run a
#      plain `docker compose up -d` to converge all services, and verify health
#      and Alembic heads (supporting `--ca-file`).
#
# On failure at any step, prints shell-escaped (`%q`) rollback commands using
# the preserved `pre-upgrade-<timestamp>` image tags, release snapshot, backup
# directory, and exact `--compose-files`.
#
# Usage (always run upgrade.sh from the unpacked NEW release with --work-dir):
#   mkdir -p /tmp/dalton-core-next && tar -xzf /path/to/dalton-core-v1.2.0.tar.gz --strip-components=1 -C /tmp/dalton-core-next
#   bash /tmp/dalton-core-next/scripts/standalone/upgrade.sh --work-dir /opt/dalton --release-dir /tmp/dalton-core-next --backup-dir /var/backups/dalton
#   bash /tmp/dalton-core-next/scripts/standalone/upgrade.sh --work-dir /opt/dalton --release-tar /path/to/dalton-core-v1.2.0.tar.gz --backup-dir /var/backups/dalton
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# shellcheck source=scripts/standalone/env_tokens.sh
source "${SCRIPT_DIR}/env_tokens.sh"
# shellcheck source=scripts/standalone/_compose_env.sh
source "${SCRIPT_DIR}/_compose_env.sh"
SCRIPT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd -P)"
WORK_DIR="$SCRIPT_ROOT"
RELEASE_TAR=""
RELEASE_DIR=""
BACKUP_OUTPUT_DIR=""
RETAIN=7
RETAIN_MAX=3650
ENV_PASSPHRASE_FILE="${DALTON_BACKUP_PASSPHRASE_FILE:-}"
COMPOSE_FILES_RAW=""
PROJECT_NAME_ARG=""
PROJECT_NAME_EXPLICIT=0
CA_FILE=""
SKIP_BUILD=0
UNLOCK_WEB_SETTINGS=0
BUILD_ARGS=()

usage() {
  cat <<'EOF'
Usage: bash scripts/standalone/upgrade.sh (--release-tar <file.tar.gz> | --release-dir <dir>) [OPTIONS]

Options:
  --release-tar <file.tar.gz> New release tarball produced by package_release.sh.
  --release-dir <dir>         Already-extracted new release directory.
  --work-dir <dir>            Active deployment directory (default: repo / release root).
  --backup-dir <dir>          Parent directory for the pre-upgrade backup (default: <work-dir>/backups).
  --retain <N>                Backup retention count passed to backup.sh (default: 7; max: 3650).
  --env-passphrase-file <f>   Passphrase file passed to backup.sh to encrypt .env into env.enc.
  --compose-files <f1:f2>     Colon-separated Docker Compose files
                              (default: from .env COMPOSE_FILE / DALTON_TLS_MODE).
  --project-name <name>       Explicit Docker Compose project name (overrides .env
                              COMPOSE_PROJECT_NAME and work-dir basename).
  --ca-file <path>            CA certificate PEM file used to verify HTTPS in custom/auto mode.
  --build-arg <KEY=VAL>       Extra --build-arg passed to `docker compose build` (repeatable).
  --skip-build                Skip `docker compose build` (use when new images are already loaded).
  --unlock-web-settings       Comment out SANDBOX_PROVIDER, BRAND_NAME, VITE_BRAND_NAME, and
                              DALTON_TIMEZONE in .env (including unmarked entries) so they can
                              be managed in the web UI; writes a 0600 backup to
                              .upgrade-backup/.env.pre-unlock-<timestamp> before rewriting .env.
  -h, --help                  Show this help message.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --release-tar)
      RELEASE_TAR="$2"
      shift 2
      ;;
    --release-tar=*)
      RELEASE_TAR="${1#--release-tar=}"
      shift
      ;;
    --release-dir)
      RELEASE_DIR="$2"
      shift 2
      ;;
    --release-dir=*)
      RELEASE_DIR="${1#--release-dir=}"
      shift
      ;;
    --work-dir)
      WORK_DIR="$2"
      shift 2
      ;;
    --work-dir=*)
      WORK_DIR="${1#--work-dir=}"
      shift
      ;;
    --backup-dir)
      BACKUP_OUTPUT_DIR="$2"
      shift 2
      ;;
    --backup-dir=*)
      BACKUP_OUTPUT_DIR="${1#--backup-dir=}"
      shift
      ;;
    --retain)
      RETAIN="$2"
      shift 2
      ;;
    --retain=*)
      RETAIN="${1#--retain=}"
      shift
      ;;
    --env-passphrase-file)
      ENV_PASSPHRASE_FILE="$2"
      shift 2
      ;;
    --env-passphrase-file=*)
      ENV_PASSPHRASE_FILE="${1#--env-passphrase-file=}"
      shift
      ;;
    --compose-files)
      COMPOSE_FILES_RAW="$2"
      shift 2
      ;;
    --compose-files=*)
      COMPOSE_FILES_RAW="${1#--compose-files=}"
      shift
      ;;
    --project-name)
      if [[ $# -lt 2 || -z "${2:-}" ]]; then
        echo "ERROR: --project-name requires a non-empty value." >&2
        exit 2
      fi
      PROJECT_NAME_ARG="$2"
      PROJECT_NAME_EXPLICIT=1
      shift 2
      ;;
    --project-name=*)
      PROJECT_NAME_ARG="${1#--project-name=}"
      if [[ -z "$PROJECT_NAME_ARG" ]]; then
        echo "ERROR: --project-name requires a non-empty value." >&2
        exit 2
      fi
      PROJECT_NAME_EXPLICIT=1
      shift
      ;;
    --ca-file)
      CA_FILE="$2"
      shift 2
      ;;
    --ca-file=*)
      CA_FILE="${1#--ca-file=}"
      shift
      ;;
    --build-arg)
      BUILD_ARGS+=("--build-arg" "$2")
      shift 2
      ;;
    --build-arg=*)
      BUILD_ARGS+=("--build-arg" "${1#--build-arg=}")
      shift
      ;;
    --skip-build)
      SKIP_BUILD=1
      shift
      ;;
    --unlock-web-settings)
      UNLOCK_WEB_SETTINGS=1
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

info() { printf "[upgrade] %s\n" "$1"; }
ok()   { printf "[upgrade] OK: %s\n" "$1"; }
warn() { printf "[upgrade] WARN: %s\n" "$1" >&2; }
err()  { printf "[upgrade] ERROR: %s\n" "$1" >&2; }

fmt_cmd() {
  local out="" arg
  for arg in "$@"; do
    if [[ -n "$out" ]]; then
      out+=" "
    fi
    out+="$(printf '%q' "$arg")"
  done
  printf '%s' "$out"
}

validate_project_name() {
  standalone_validate_project_name "$@"
}

normalize_env_project_name() {
  standalone_normalize_env_project_name "$@"
}

sanitize_project_name() {
  standalone_sanitize_project_name "$@"
}

if [[ "$PROJECT_NAME_EXPLICIT" -eq 1 ]]; then
  validate_project_name "$PROJECT_NAME_ARG" "--project-name"
fi

if [[ -n "$RELEASE_TAR" && -n "$RELEASE_DIR" ]]; then
  err "Specify only one of --release-tar or --release-dir."
  exit 2
fi
if [[ -z "$RELEASE_TAR" && -z "$RELEASE_DIR" ]]; then
  err "Provide --release-tar <file.tar.gz> or --release-dir <dir>."
  usage >&2
  exit 2
fi
if ! [[ "$RETAIN" =~ ^[0-9]+$ ]]; then
  err "--retain must be a non-negative integer (got '${RETAIN}')."
  exit 2
fi
# Check decimal string bounds BEFORE Bash 64-bit arithmetic conversion to prevent overflow wrap.
RETAIN_STRIPPED="${RETAIN#"${RETAIN%%[!0]*}"}"
RETAIN_STRIPPED="${RETAIN_STRIPPED:-0}"
if (( ${#RETAIN_STRIPPED} > ${#RETAIN_MAX} )); then
  err "--retain exceeds maximum allowed value of ${RETAIN_MAX} (got '${RETAIN}')."
  exit 2
fi
RETAIN=$((10#$RETAIN_STRIPPED))
if (( RETAIN > RETAIN_MAX )); then
  err "--retain exceeds maximum allowed value of ${RETAIN_MAX} (got ${RETAIN})."
  exit 2
fi
if [[ -n "$CA_FILE" && ( ! -r "$CA_FILE" || ! -s "$CA_FILE" ) ]]; then
  err "CA file is missing, unreadable, or empty: ${CA_FILE}"
  exit 1
fi

WORK_DIR="$(cd "$WORK_DIR" && pwd -P)"
ENV_FILE="${WORK_DIR}/.env"
if [[ ! -f "$ENV_FILE" ]]; then
  err "Missing ${ENV_FILE}. Run scripts/standalone/init.sh first or pass --work-dir."
  exit 1
fi

read_env_file_var() {
  standalone_read_env_file_var "$@"
}

# Read deployment settings strictly from .env (never shell environment).
DB_HOST="$(read_env_file_var "$ENV_FILE" "DB_HOST" "postgres")"
if [[ "$DB_HOST" != "postgres" ]]; then
  err "External PostgreSQL detected (DB_HOST='${DB_HOST}'; expected Compose-managed 'postgres')."
  err "upgrade.sh requires Compose-managed PostgreSQL for pre-upgrade backup and rollback. For external databases, back up with pg_dump and upgrade manually."
  exit 1
fi

ASR_STORAGE_ENDPOINT_URL="$(read_env_file_var "$ENV_FILE" "DALTON_ASR_STORAGE_ENDPOINT_URL" "")"
standalone_validate_asr_storage_endpoint "$ASR_STORAGE_ENDPOINT_URL" || exit $?

if [[ "$PROJECT_NAME_EXPLICIT" -eq 1 ]]; then
  standalone_load_compose_env "$WORK_DIR" "$ENV_FILE" "$PROJECT_NAME_ARG" "$COMPOSE_FILES_RAW"
else
  standalone_load_compose_env "$WORK_DIR" "$ENV_FILE" "" "$COMPOSE_FILES_RAW"
fi

if [[ -z "$BACKUP_OUTPUT_DIR" ]]; then
  BACKUP_OUTPUT_DIR="${WORK_DIR}/backups"
fi
if [[ ! -d "$BACKUP_OUTPUT_DIR" ]]; then
  mkdir -p "$BACKUP_OUTPUT_DIR"
  chmod 700 "$BACKUP_OUTPUT_DIR"
fi
BACKUP_OUTPUT_DIR="$(cd "$BACKUP_OUTPUT_DIR" && pwd)"

# Unset .env keys, compose-interpolated keys, and COMPOSE_*/DB_* variables so
# shell exports never shadow .env (ensuring migrate, minio-init, backend, and psql
# share the same .env and compose defaults). Re-invoked after Step 3 replaces
# compose files so newly introduced compose variables (e.g. STORAGE_*) are also
# isolated from host shell exports.
ENV_UNSET_ARGS=()
refresh_env_unset_args() {
  ENV_UNSET_ARGS=()
  while IFS= read -r env_key; do
    [[ -n "$env_key" ]] && ENV_UNSET_ARGS+=(-u "$env_key")
  done < <(python3 - "$ENV_FILE" "${NORMALIZED_COMPOSE_FILES[@]}" <<'PY'
import re, sys

env_path = sys.argv[1]
compose_files = sys.argv[2:]
line_re = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*[=:]")
interp_re = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)")
seen: set[str] = set()
for key in (
    "COMPOSE_PROJECT_NAME",
    "COMPOSE_FILE",
    "COMPOSE_PROFILES",
    "DB_HOST",
    "DB_PORT",
    "DB_USER",
    "DB_PASSWORD",
    "DB_NAME",
    "DALTON_RESEARCH_HOST_TOKEN",
    "DALTON_RESEARCH_ADMIN_TOKEN",
    "SANDBOX_PROVIDER",
    "DALTON_TIMEZONE",
):
    seen.add(key)
    print(key)
with open(env_path, encoding="utf-8") as fh:
    for raw in fh:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = line_re.match(raw)
        if not m:
            continue
        key = m.group(1)
        if key != "PATH" and key not in seen:
            seen.add(key)
            print(key)
for cf in compose_files:
    with open(cf, encoding="utf-8") as fh:
        text = fh.read()
    for m in interp_re.finditer(text):
        key = m.group(1)
        if key != "PATH" and key not in seen:
            seen.add(key)
            print(key)
PY
  )
}
refresh_env_unset_args

compose_cmd() {
  env "${ENV_UNSET_ARGS[@]}" docker compose -p "$PROJECT_NAME" "${COMPOSE_FILE_ARGS[@]}" --env-file "$ENV_FILE" --project-directory "$WORK_DIR" "$@"
}

if [[ -n "$RELEASE_TAR" && ! -f "$RELEASE_TAR" ]]; then
  err "Release tarball not found: ${RELEASE_TAR}"
  exit 1
fi
if [[ -n "$RELEASE_DIR" && ! -d "$RELEASE_DIR" ]]; then
  err "Release directory not found: ${RELEASE_DIR}"
  exit 1
fi

UPGRADE_TS="$(date -u +%Y%m%d-%H%M%SZ)"
PRE_UPGRADE_TAG="pre-upgrade-${UPGRADE_TS}"
SNAPSHOT_DIR="${WORK_DIR}/.upgrade-backup/${UPGRADE_TS}"

PREV_RELEASE_SHA=""
if [[ -f "${WORK_DIR}/.release_git_sha" ]]; then
  PREV_RELEASE_SHA="$(tr -d '[:space:]' < "${WORK_DIR}/.release_git_sha")"
fi

BACKEND_IMAGE="$(read_env_file_var "$ENV_FILE" "DALTON_BACKEND_IMAGE" "dalton-core-backend:local")"
EDGE_IMAGE="$(read_env_file_var "$ENV_FILE" "DALTON_EDGE_IMAGE" "dalton-core-edge:local")"
CRAWLER_IMAGE="$(read_env_file_var "$ENV_FILE" "DALTON_CRAWLER_IMAGE" "$BACKEND_IMAGE")"
BACKEND_REPO="${BACKEND_IMAGE%:*}"
EDGE_REPO="${EDGE_IMAGE%:*}"

PRE_BACKEND_TAG=""
PRE_EDGE_TAG=""
PRE_CRAWLER_TAG=""
ENV_SNAPSHOT_FILE="${SNAPSHOT_DIR}/.env"
ENV_SNAPSHOT_SAVED=0
ENV_PRE_UNLOCK_FILE="${WORK_DIR}/.upgrade-backup/.env.pre-unlock-${UPGRADE_TS}"
ENV_PRE_UNLOCK_SAVED=0
ENV_UNLOCK_ATTEMPTED=0
ENV_REWRITE_SKIPPED=0
MISSING_RH_TOKENS_MANUAL=""
CONFIG_SERVICES_LIST=""
ENV_AUTO_RESTORED=0
UNLOCKED_WEB_KEYS=""
ENV_MODIFIED=0
SNAPSHOT_CREATED=0
FILES_REPLACED=0
IMAGES_BUILT=0
# Migration state:
#   "before"      - failure occurred strictly BEFORE `migrate` was invoked
#   "rolled_back" - `migrate` failed, versions stayed identical, upstream was already
#                   at head and Dalton was at d046 attempting only pure-transactional d049
#   "migrated"    - both pre/post versions read cleanly and at least one version changed
#   "unknown"     - `migrate` was invoked and either pre/post versions could not be read
#                   OR versions stayed identical without proving pure-transactional d049 only
MIGRATION_STATE="before"
AUTO_RECOVERY_ATTEMPTED=0
AUTO_FILES_RESTORED=0
AUTO_UP_RC=0
AUTO_HEALTH_OK=0
STOPPED_SERVICES=()
PRE_MIGRATE_UP=""
PRE_MIGRATE_DA=""
POST_MIGRATE_UP=""
POST_MIGRATE_DA=""

STAGE_RELEASE=""
PRE_UPGRADE_BACKUP=""
UPGRADE_SUCCEEDED=0
MANUAL_OVERWRITE_REF="docs/dalton/dev-guide/STANDALONE-DEPLOY.md (§6.2 在已有实例上覆盖恢复)"

print_rollback_steps() {
  printf "\n==================== UPGRADE FAILED — ROLLBACK GUIDE ====================\n" >&2
  if [[ "$AUTO_RECOVERY_ATTEMPTED" -eq 1 && "$AUTO_FILES_RESTORED" -eq 1 ]]; then
    if [[ "$MIGRATION_STATE" == "rolled_back" ]]; then
      printf "  Database migration failed cleanly before advancing any Alembic version (upstream was\n" >&2
      printf "  already at head and Dalton was at d046 attempting only pure-transactional d049).\n" >&2
    else
      printf "  Upgrade aborted BEFORE database migrations started (database was not modified).\n" >&2
    fi
    if [[ "$AUTO_UP_RC" -eq 0 && "$AUTO_HEALTH_OK" -eq 1 ]]; then
      printf "  upgrade.sh has ALREADY restored the pre-upgrade release files, .env, container image tags,\n" >&2
      printf "  and restarted the previous services (%s) — backend /health passed.\n" "${STOPPED_SERVICES[*]:-backend crawler}" >&2
    else
      printf "  WARNING: Pre-upgrade .env, release files, and container image tags WERE restored, but\n" >&2
      printf "           previous services (%s) did NOT start cleanly or failed /health\n" "${STOPPED_SERVICES[*]:-backend crawler}" >&2
      printf "           (compose up exit=%s, health_ok=%s). Do NOT wipe volumes or restore data.\n" "$AUTO_UP_RC" "$AUTO_HEALTH_OK" >&2
      printf "  Manually restart and inspect the restored previous services:\n" >&2
      printf "    1. %s\n" "$(fmt_cmd docker compose "${COMPOSE_PRINT_ARGS[@]}" up -d "${STOPPED_SERVICES[@]:-backend}")" >&2
      printf "    2. %s\n" "$(fmt_cmd docker compose "${COMPOSE_PRINT_ARGS[@]}" logs --tail=100 backend edge)" >&2
    fi
    if [[ -n "$PRE_UPGRADE_BACKUP" && -d "$PRE_UPGRADE_BACKUP" ]]; then
      printf "  Pre-upgrade backup : %s (no data restore required)\n" "$PRE_UPGRADE_BACKUP" >&2
    fi
    if [[ "$SNAPSHOT_CREATED" -eq 1 && -d "$SNAPSHOT_DIR" ]]; then
      printf "  Release snapshot   : %s\n" "$SNAPSHOT_DIR" >&2
    fi
    printf "  Verify service status and inspect the error above:\n" >&2
    printf "    %s\n" "$(fmt_cmd docker compose "${COMPOSE_PRINT_ARGS[@]}" ps)" >&2
    printf "=========================================================================\n" >&2
    return 0
  fi
  if [[ "$FILES_REPLACED" -eq 0 && "$ENV_MODIFIED" -eq 0 && "$IMAGES_BUILT" -eq 0 && "$MIGRATION_STATE" == "before" ]]; then
    printf "  Failure occurred BEFORE release files, container images, or the database were modified.\n" >&2
    if [[ -n "$PRE_UPGRADE_BACKUP" && -d "$PRE_UPGRADE_BACKUP" ]]; then
      printf "  Pre-upgrade backup : %s (no data restore required)\n" "$PRE_UPGRADE_BACKUP" >&2
    fi
    printf "  Do NOT wipe volumes or restore data; your running stack and data were not changed.\n" >&2
    printf "  Inspect the error above and check:\n" >&2
    printf "    %s\n" "$(fmt_cmd docker compose "${COMPOSE_PRINT_ARGS[@]}" ps)" >&2
    printf "=========================================================================\n" >&2
    return 0
  fi

  if [[ -n "$PRE_UPGRADE_BACKUP" && -d "$PRE_UPGRADE_BACKUP" ]]; then
    printf "  Pre-upgrade backup : %s\n" "$PRE_UPGRADE_BACKUP" >&2
  fi
  if [[ "$SNAPSHOT_CREATED" -eq 1 && -d "$SNAPSHOT_DIR" ]]; then
    printf "  Release snapshot   : %s\n" "$SNAPSHOT_DIR" >&2
  fi
  if [[ "$ENV_AUTO_RESTORED" -eq 1 && -f "$ENV_PRE_UNLOCK_FILE" ]]; then
    printf "  Pre-unlock .env    : %s (already automatically restored to %s)\n" "$ENV_PRE_UNLOCK_FILE" "$ENV_FILE" >&2
  fi

  if [[ "$MIGRATION_STATE" == "migrated" ]]; then
    printf "  NOTE: Database schema versions changed during migration\n" >&2
    printf "        (upstream: %s -> %s, dalton: %s -> %s).\n" \
      "${PRE_MIGRATE_UP:-unknown}" "${POST_MIGRATE_UP:-unknown}" \
      "${PRE_MIGRATE_DA:-unknown}" "${POST_MIGRATE_DA:-unknown}" >&2
    printf "        Rolling back requires restoring release files/images AND following the manual\n" >&2
    printf "        reset-and-restore steps in %s.\n" "$MANUAL_OVERWRITE_REF" >&2
    printf "        Writes acknowledged after the pre-upgrade backup are not in that backup.\n\n" >&2
  elif [[ "$MIGRATION_STATE" == "unknown" ]]; then
    printf "  NOTE: Database migration state is UNCERTAIN (migrate was started, and Alembic versions were unreadable or unchanged — partial DDL such as autocommit_block may still have committed).\n" >&2
    printf "        Do NOT assume migrations already ran and do NOT wipe volumes yet.\n" >&2
    printf "        First manually check current Alembic versions and schema objects, and compare with %s/manifest.json:\n" "${PRE_UPGRADE_BACKUP:-<pre-upgrade-backup>}" >&2
    printf "          %s\n" "$(fmt_cmd docker compose "${COMPOSE_PRINT_ARGS[@]}" exec -T postgres psql -U "${MIG_DB_USER:-postgres}" -d "${MIG_DB_NAME:-postgres}" -Atqc "SELECT 'upstream=' || version_num FROM alembic_version UNION ALL SELECT 'dalton=' || version_num FROM alembic_version_dalton;")" >&2
    printf "        - If both versions match manifest.json and no partial DDL broke the old code: only restore release files & image tags and run '%s' (do NOT touch data).\n" "$(fmt_cmd docker compose "${COMPOSE_PRINT_ARGS[@]}" up -d)" >&2
    printf "          If the new backend already wrote files to the main bucket, stop writes first and run '%s' with the new backend; when main-bucket references exist, run backfill_workspace_file_blobs.py --reverse --apply and re-check before switching back.\n" "$(fmt_cmd docker compose "${COMPOSE_PRINT_ARGS[@]}" exec -T backend uv run --no-sync python -m src.dalton.storage_refs check --strict)" >&2
    printf "        - If either version or schema changed incompatibly: restore release files & image tags, then follow %s.\n\n" "$MANUAL_OVERWRITE_REF" >&2
  else
    printf "  NOTE: Failure occurred BEFORE database migrations started. Do NOT wipe volumes or restore data\n" >&2
    printf "        (only restore release files and container image tags so writes made after the backup are kept).\n\n" >&2
  fi

  printf "  To roll back safely:\n" >&2
  local step_no=1
  if [[ "$ENV_MODIFIED" -eq 1 && "$ENV_AUTO_RESTORED" -ne 1 ]]; then
    local manual_env_src=""
    if [[ "$ENV_PRE_UNLOCK_SAVED" -eq 1 && -f "$ENV_PRE_UNLOCK_FILE" ]]; then
      manual_env_src="$ENV_PRE_UNLOCK_FILE"
    elif [[ "$ENV_SNAPSHOT_SAVED" -eq 1 && -f "$ENV_SNAPSHOT_FILE" ]]; then
      manual_env_src="$ENV_SNAPSHOT_FILE"
    fi
    if [[ -n "$manual_env_src" ]]; then
      printf "    %d. Restore the pre-upgrade .env (before restoring release files and images):\n" "$step_no" >&2
      printf "         %s && %s\n" "$(fmt_cmd cp "$manual_env_src" "$ENV_FILE")" "$(fmt_cmd chmod 600 "$ENV_FILE")" >&2
      step_no=$(( step_no + 1 ))
    fi
  fi
  if [[ "$FILES_REPLACED" -eq 1 && "$SNAPSHOT_CREATED" -eq 1 && -d "$SNAPSHOT_DIR" ]]; then
    local rsync_cmd=(
      rsync -a --delete
      --exclude=/.env
      --exclude=/backups
      --exclude=/.upgrade-backup
      --exclude=/.restore-backup
      --exclude=/ci-artifacts
      --exclude=/.git
      --exclude=/deploy/standalone/certs
      --exclude=/deploy/standalone/extra
    )
    if [[ "$MIGRATION_STATE" != "before" && ! -f "${SNAPSHOT_DIR}/scripts/standalone/restore.sh" ]]; then
      rsync_cmd+=(--exclude=/scripts/standalone/restore.sh)
    fi
    rsync_cmd+=("${SNAPSHOT_DIR}/" "${WORK_DIR}/")
    printf "    %d. Restore the previous release files (removes files newly added by the failed release;\n" "$step_no" >&2
    printf "       preserves .env, backups, .upgrade-backup, .restore-backup, certs, and extra snippets):\n" >&2
    printf "         %s\n" "$(fmt_cmd "${rsync_cmd[@]}")" >&2
    step_no=$(( step_no + 1 ))
  fi
  if [[ -n "$PRE_BACKEND_TAG" || -n "$PRE_EDGE_TAG" || -n "$PRE_CRAWLER_TAG" ]]; then
    printf "    %d. Restore the pre-upgrade container image tags:\n" "$step_no" >&2
    if [[ -n "$PRE_BACKEND_TAG" ]]; then
      printf "         %s\n" "$(fmt_cmd docker tag "$PRE_BACKEND_TAG" "$BACKEND_IMAGE")" >&2
    fi
    if [[ -n "$PRE_EDGE_TAG" ]]; then
      printf "         %s\n" "$(fmt_cmd docker tag "$PRE_EDGE_TAG" "$EDGE_IMAGE")" >&2
    fi
    if [[ -n "$PRE_CRAWLER_TAG" && "$PRE_CRAWLER_TAG" != "$PRE_BACKEND_TAG" ]]; then
      printf "         %s\n" "$(fmt_cmd docker tag "$PRE_CRAWLER_TAG" "$CRAWLER_IMAGE")" >&2
    fi
    step_no=$(( step_no + 1 ))
  fi
  if [[ "$MIGRATION_STATE" == "migrated" && -n "$PRE_UPGRADE_BACKUP" && -d "$PRE_UPGRADE_BACKUP" ]]; then
    local restore_cmd=(
      bash "${WORK_DIR}/scripts/standalone/restore.sh"
      --work-dir "$WORK_DIR"
      --backup-dir "$PRE_UPGRADE_BACKUP"
      --compose-files "$COMPOSE_FILES_JOINED"
      --skip-edge-build
    )
    if [[ "$PROJECT_NAME_EXPLICIT" -eq 1 ]]; then
      restore_cmd+=(--project-name "$PROJECT_NAME")
    fi
    if [[ -n "$CA_FILE" ]]; then
      restore_cmd+=(--ca-file "$CA_FILE")
    fi
    printf "    %d. Follow %s to reset and restore from the pre-upgrade backup:\n" "$step_no" "$MANUAL_OVERWRITE_REF" >&2
    printf "         a) Verify backup integrity: (cd %s && sha256sum -c SHA256SUMS)\n" "$(printf '%q' "$PRE_UPGRADE_BACKUP")" >&2
    printf "         b) List and confirm ALL volumes belonging to project '%s':\n" "$PROJECT_NAME" >&2
    printf "            %s\n" "$(fmt_cmd docker volume ls --filter "label=com.docker.compose.project=${PROJECT_NAME}")" >&2
    printf "            Then remove this project's containers and volumes:\n" >&2
    printf "            %s\n" "$(fmt_cmd docker compose "${COMPOSE_PRINT_ARGS[@]}" down -v)" >&2
    printf "         c) Restore into the now-empty instance:\n" >&2
    printf "            %s\n" "$(fmt_cmd "${restore_cmd[@]}")" >&2
    step_no=$(( step_no + 1 ))
  elif [[ "$MIGRATION_STATE" == "before" ]]; then
    printf "    %d. Restart services with the restored files and image tags (without touching data):\n" "$step_no" >&2
    printf "         %s\n" "$(fmt_cmd docker compose "${COMPOSE_PRINT_ARGS[@]}" up -d)" >&2
    step_no=$(( step_no + 1 ))
  fi
  printf "    %d. Check service status and logs:\n" "$step_no" >&2
  printf "         %s\n" "$(fmt_cmd docker compose "${COMPOSE_PRINT_ARGS[@]}" ps)" >&2
  printf "         %s\n" "$(fmt_cmd docker compose "${COMPOSE_PRINT_ARGS[@]}" logs --tail=100 backend edge)" >&2
  printf "=========================================================================\n" >&2
}

restore_pre_upgrade_env() {
  local restore_src=""
  if [[ ( "$ENV_PRE_UNLOCK_SAVED" -eq 1 || "$ENV_UNLOCK_ATTEMPTED" -eq 1 ) && -f "$ENV_PRE_UNLOCK_FILE" ]]; then
    restore_src="$ENV_PRE_UNLOCK_FILE"
  elif [[ "$ENV_MODIFIED" -eq 1 && "$ENV_SNAPSHOT_SAVED" -eq 1 && -f "$ENV_SNAPSHOT_FILE" ]]; then
    restore_src="$ENV_SNAPSHOT_FILE"
  fi
  if [[ -n "$restore_src" ]]; then
    python3 - "$restore_src" "$ENV_FILE" <<'PY' || return 1
import os
import shutil
import stat
import sys

src_path, dst_path = sys.argv[1], sys.argv[2]
orig_mode = 0o600
orig_gid = None
try:
    st_info = os.stat(dst_path)
    orig_mode = stat.S_IMODE(st_info.st_mode)
    orig_gid = st_info.st_gid
except OSError:
    pass
target_mode = 0o600 if (orig_mode & 0o027) else orig_mode
tmp_path = f"{dst_path}.tmp-restore-env-{os.getpid()}"
fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
try:
    with os.fdopen(fd, "wb") as out, open(src_path, "rb") as inp:
        shutil.copyfileobj(inp, out)
        out.flush()
        os.fsync(out.fileno())
    if orig_gid is not None:
        group_preserved = False
        try:
            os.chown(tmp_path, -1, orig_gid)
            group_preserved = os.stat(tmp_path).st_gid == orig_gid
        except OSError:
            group_preserved = False
        if not group_preserved:
            target_mode = 0o600
    os.chmod(tmp_path, target_mode)
    os.replace(tmp_path, dst_path)
except Exception:
    try:
        os.unlink(tmp_path)
    except OSError:
        pass
    raise
PY
    ENV_AUTO_RESTORED=1
  fi
  return 0
}

BACKEND_DRAIN_STARTED=0
BACKEND_DRAIN_ID=""
BACKEND_DRAIN_TARGET="${DALTON_DRAIN_TARGET:-default}"

cleanup() {
  local rc=$?
  set +e
  if [[ "${BACKEND_DRAIN_STARTED:-0}" == "1" ]] && declare -F stop_backend_drain_if_started >/dev/null 2>&1; then
    stop_backend_drain_if_started || true
  fi
  if [[ "$rc" -ne 0 && "$UPGRADE_SUCCEEDED" -ne 1 ]]; then
    if [[ "$ENV_AUTO_RESTORED" -ne 1 && ( "$ENV_PRE_UNLOCK_SAVED" -eq 1 || ( "$ENV_UNLOCK_ATTEMPTED" -eq 1 && -f "$ENV_PRE_UNLOCK_FILE" ) ) ]]; then
      restore_pre_upgrade_env
      local env_restore_rc=$?
      if [[ "$env_restore_rc" -eq 0 ]]; then
        warn "Automatically restored ${ENV_FILE} from ${ENV_PRE_UNLOCK_FILE} after upgrade failure."
      else
        err "Failed to automatically restore ${ENV_FILE} from ${ENV_PRE_UNLOCK_FILE} (exit ${env_restore_rc}); follow the manual rollback steps below."
      fi
    fi
  fi
  if [[ -n "$STAGE_RELEASE" && -d "$STAGE_RELEASE" ]]; then
    rm -rf "$STAGE_RELEASE"
    local stage_rm_rc=$?
    if [[ "$stage_rm_rc" -ne 0 ]]; then
      warn "Failed to remove temporary staging directory ${STAGE_RELEASE} (exit ${stage_rm_rc}); remove it manually."
    fi
  fi
  if [[ "$rc" -ne 0 && "$UPGRADE_SUCCEEDED" -ne 1 ]]; then
    print_rollback_steps
  fi
  return "$rc"
}
trap cleanup EXIT

# Pre-stage and validate the new release package in a temporary directory BEFORE running
# backup or modifying WORK_DIR (also supplies backup.sh on first upgrade from Batch 1 / #480).
info "Staging and validating new release package before backing up or modifying ${WORK_DIR}..."
RELEASE_SRC=""
if [[ -n "$RELEASE_TAR" ]]; then
  STAGE_RELEASE="$(mktemp -d)"
  tar -xzf "$RELEASE_TAR" -C "$STAGE_RELEASE"
  if [[ -f "${STAGE_RELEASE}/docker-compose.core.yml" ]]; then
    RELEASE_SRC="$(cd "$STAGE_RELEASE" && pwd -P)"
  else
    shopt -s nullglob
    top_dirs=("${STAGE_RELEASE}"/*/)
    shopt -u nullglob
    if [[ "${#top_dirs[@]}" -eq 1 && -f "${top_dirs[0]}docker-compose.core.yml" ]]; then
      RELEASE_SRC="$(cd "${top_dirs[0]%/}" && pwd -P)"
    else
      err "Invalid release tarball: docker-compose.core.yml not found at archive root."
      exit 1
    fi
  fi
else
  RELEASE_SRC="$(cd "$RELEASE_DIR" && pwd -P)"
fi

for req in docker-compose.yml docker-compose.core.yml scripts/standalone/migrate.sh scripts/standalone/backup.sh scripts/standalone/restore.sh deploy/standalone/Caddyfile; do
  if [[ ! -f "${RELEASE_SRC}/${req}" ]]; then
    err "Release package is missing required file: ${req}"
    exit 1
  fi
done
ok "Validated new release package."

# Step 1: Take a full zero-downtime pre-upgrade backup using the OLD backup.sh when present,
# or fall back to the new release package's backup.sh on first upgrade from Batch 1 (#480).
BACKUP_SCRIPT=""
if [[ -f "${WORK_DIR}/scripts/standalone/backup.sh" ]]; then
  BACKUP_SCRIPT="${WORK_DIR}/scripts/standalone/backup.sh"
  info "1/4 Running pre-upgrade backup using existing scripts/standalone/backup.sh..."
else
  BACKUP_SCRIPT="${RELEASE_SRC}/scripts/standalone/backup.sh"
  info "1/4 Existing deployment has no scripts/standalone/backup.sh (first upgrade from #480); running backup.sh from the new release package against the old stack..."
fi
BACKUP_CMD=(
  bash "$BACKUP_SCRIPT"
  --work-dir "$WORK_DIR"
  --output-dir "$BACKUP_OUTPUT_DIR"
  --retain "$RETAIN"
  --compose-files "$COMPOSE_FILES_JOINED"
  --project-name "$PROJECT_NAME"
)
if [[ -n "$ENV_PASSPHRASE_FILE" ]]; then
  BACKUP_CMD+=(--env-passphrase-file "$ENV_PASSPHRASE_FILE")
fi

BACKUP_LOG="$(mktemp)"
if ! "${BACKUP_CMD[@]}" | tee "$BACKUP_LOG"; then
  rm -f "$BACKUP_LOG"
  err "Pre-upgrade backup failed; aborting upgrade before modifying any files or containers."
  exit 1
fi
PRE_UPGRADE_BACKUP="$(awk -F': ' '/Backup directory[[:space:]]*:/ {print $2; exit}' "$BACKUP_LOG" | tr -d '\r\n')"
rm -f "$BACKUP_LOG"
if [[ -z "$PRE_UPGRADE_BACKUP" || ! -d "$PRE_UPGRADE_BACKUP" ]]; then
  err "Could not determine pre-upgrade backup directory from backup.sh output."
  exit 1
fi
ok "Pre-upgrade backup ready at ${PRE_UPGRADE_BACKUP}."

# Step 2: Tag old backend/edge/crawler images as pre-upgrade-<ts> and snapshot old release files
info "2/4 Tagging pre-upgrade images (${PRE_UPGRADE_TAG}) and snapshotting old release files..."
tag_service_image() {
  local svc="$1" target_tag="$2"
  local img_id
  img_id="$(compose_cmd images -q "$svc" 2>/dev/null | head -n 1 || true)"
  if [[ -n "$img_id" ]]; then
    docker tag "$img_id" "$target_tag"
    printf '%s' "$target_tag"
  fi
}

PRE_BACKEND_TAG="$(tag_service_image "backend" "${BACKEND_REPO}:${PRE_UPGRADE_TAG}")"
PRE_EDGE_TAG="$(tag_service_image "edge" "${EDGE_REPO}:${PRE_UPGRADE_TAG}")"
PRE_CRAWLER_TAG="$(tag_service_image "crawler" "dalton-core-crawler:${PRE_UPGRADE_TAG}")"
ok "Tagged pre-upgrade images: backend=${PRE_BACKEND_TAG:-none}, edge=${PRE_EDGE_TAG:-none}, crawler=${PRE_CRAWLER_TAG:-none}."

mkdir -p "${WORK_DIR}/.upgrade-backup"
chmod 700 "${WORK_DIR}/.upgrade-backup"
mkdir -p "$SNAPSHOT_DIR"
chmod 700 "$SNAPSHOT_DIR"
(
  cd "$WORK_DIR"
  tar -cf - \
    --exclude='./.env' \
    --exclude='.env' \
    --exclude='./backups' \
    --exclude='backups' \
    --exclude='./.upgrade-backup' \
    --exclude='.upgrade-backup' \
    --exclude='./.restore-backup' \
    --exclude='.restore-backup' \
    --exclude='./ci-artifacts' \
    --exclude='ci-artifacts' \
    --exclude='./.git' \
    --exclude='.git' \
    --exclude='./deploy/standalone/certs' \
    --exclude='deploy/standalone/certs' \
    --exclude='./deploy/standalone/extra' \
    --exclude='deploy/standalone/extra' \
    .
) | tar -xf - -C "$SNAPSHOT_DIR"
# Save original .env into the protected snapshot (mode 0600) before any in-place
# .env rewrites so automatic and manual rollback can restore it byte-for-byte
# before restoring release files and images. (umask 077 is active at script top.)
cp "$ENV_FILE" "$ENV_SNAPSHOT_FILE"
chmod 600 "$ENV_SNAPSHOT_FILE"
ENV_SNAPSHOT_SAVED=1
SNAPSHOT_CREATED=1
ok "Snapshotted previous release files and .env (0600) to ${SNAPSHOT_DIR}."

# Step 3: Replace release files in WORK_DIR from validated RELEASE_SRC
info "3/4 Applying validated new release files to ${WORK_DIR}..."
if [[ "$RELEASE_SRC" != "$WORK_DIR" ]]; then
  FILES_REPLACED=1
  (
    cd "$RELEASE_SRC"
    tar -cf - \
      --exclude='./.env' \
      --exclude='.env' \
      --exclude='./backups' \
      --exclude='backups' \
      --exclude='./.upgrade-backup' \
      --exclude='.upgrade-backup' \
      --exclude='./.restore-backup' \
      --exclude='.restore-backup' \
      --exclude='./ci-artifacts' \
      --exclude='ci-artifacts' \
      --exclude='./.git' \
      --exclude='.git' \
      --exclude='./deploy/standalone/certs' \
      --exclude='deploy/standalone/certs' \
      --exclude='./deploy/standalone/extra' \
      --exclude='deploy/standalone/extra' \
      .
  ) | tar -xf - -C "$WORK_DIR"
  mkdir -p "${WORK_DIR}/deploy/standalone/certs" "${WORK_DIR}/deploy/standalone/extra"
  ok "Replaced release files in ${WORK_DIR} (.env, backups, .upgrade-backup, .restore-backup, certs, and extra snippets preserved)."
else
  info "Release directory is already ${WORK_DIR}; continuing in place."
fi

# Refresh ENV_UNSET_ARGS so newly added variables in the updated compose files
# (such as STORAGE_* and DALTON_MINIO_MEM_LIMIT) cannot be shadowed by host shell env.
refresh_env_unset_args

# Reload the target release's env_tokens.sh after release files are applied so
# token backfill, rename migration, and legacy-key detection use the new rules.
if [[ -f "${WORK_DIR}/scripts/standalone/env_tokens.sh" ]]; then
  # shellcheck source=scripts/standalone/env_tokens.sh
  source "${WORK_DIR}/scripts/standalone/env_tokens.sh"
fi

# Release installer-default (or explicitly requested `--unlock-web-settings`) entries for
# SANDBOX_PROVIDER, BRAND_NAME, VITE_BRAND_NAME, and DALTON_TIMEZONE so they can be
# managed in the web UI. Always preserves unmarked operator entries in default mode,
# always preserves all DALTON_INVITE_EMAIL_DOMAIN entries, skips rewriting with a notice
# when `.env` contains syntax that cannot be parsed safely under Compose quoting/escape
# rules, and writes a 0600 backup to `.upgrade-backup/.env.pre-unlock-<timestamp>`
# before rewriting `.env`.
unlock_web_settings_env() {
  local env_path="$1" pre_unlock_path="$2" unlock_all="$3"
  python3 - "$env_path" "$pre_unlock_path" "$unlock_all" <<'PY'
from __future__ import annotations

import os
import re
import stat
import sys
from pathlib import Path

env_path, pre_unlock_path, unlock_all_raw = sys.argv[1], sys.argv[2], sys.argv[3]
unlock_all = unlock_all_raw == "1"

TARGET_KEYS = (
    "SANDBOX_PROVIDER",
    "BRAND_NAME",
    "VITE_BRAND_NAME",
    "DALTON_TIMEZONE",
)
TARGET_SET = frozenset(TARGET_KEYS)
LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*[=:](.*)$")
MARKER_RE = re.compile(r"#\s*generated-by:\s*dalton-init-default(?:\s|$)")


def _scan_quoted_line(text: str, start: int, quote_char: str) -> tuple[int, bool, bool]:
    """Scan inside a Compose single- or double-quoted value starting at ``start``.

    Returns ``(close_idx, trailing_backslash, ambiguous_sq_escape)`` where
    ``close_idx == -1`` means the quoted value continues onto the next line.
    Any ``\\'`` inside a single-quoted value is flagged as ``ambiguous_sq_escape``
    so the caller treats the file as not safely parseable and leaves ``.env``
    unchanged with a NOTICE. Double-quoted values honor backslash escapes
    (``\\"``, ``\\\\``, etc.).
    """
    if quote_char == "'":
        close_idx = text.find("'", start)
        if close_idx > start and text[close_idx - 1] == "\\":
            return -1, False, True
        return close_idx, False, False
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 < n:
                i += 2
                continue
            return -1, True, False
        if ch == quote_char:
            return i, False, False
        i += 1
    return -1, False, False


def _line_ending(raw: str) -> str:
    if raw.endswith("\r\n"):
        return "\r\n"
    if raw.endswith("\n"):
        return "\n"
    return ""


orig_bytes = Path(env_path).read_bytes()
try:
    text = orig_bytes.decode("utf-8")
except UnicodeDecodeError:
    print(
        f"NOTICE: unlock_web_settings_env skipped {env_path} (file is not valid UTF-8); "
        "file left unchanged. Manage SANDBOX_PROVIDER, BRAND_NAME, VITE_BRAND_NAME, "
        "or DALTON_TIMEZONE manually if needed.",
        file=sys.stderr,
    )
    sys.exit(2)

lines = text.splitlines(keepends=True)

# Collect top-level assignment spans: key -> list of (start_idx, end_idx, has_marker)
key_spans: dict[str, list[tuple[int, int, bool]]] = {}
in_quote: str | None = None
pending_span: tuple[int, str] | None = None
unsupported_reason: str | None = None

for idx, raw in enumerate(lines):
    body = raw.rstrip("\r\n")
    if in_quote is not None:
        close_idx, trailing_bs, ambiguous_sq = _scan_quoted_line(body, 0, in_quote)
        if ambiguous_sq:
            unsupported_reason = (
                f"line {idx + 1}: backslash before single quote (\\') inside single-quoted value"
            )
            break
        if trailing_bs:
            unsupported_reason = f"line {idx + 1}: trailing backslash inside quoted value"
            break
        if pending_span is not None and pending_span[1] in TARGET_SET:
            seg = body[:close_idx] if close_idx >= 0 else body
            if "\\'" in seg:
                unsupported_reason = (
                    f"line {idx + 1}: backslash before single quote (\\') in {pending_span[1]} assignment"
                )
                break
        if close_idx >= 0:
            tail = body[close_idx + 1 :]
            tail_stripped = tail.lstrip(" \t")
            if tail_stripped and not tail_stripped.startswith("#"):
                unsupported_reason = f"line {idx + 1}: trailing content after closing quote"
                break
            in_quote = None
            if pending_span is not None:
                start_idx, p_key = pending_span
                if p_key in TARGET_SET:
                    key_spans.setdefault(p_key, []).append(
                        (start_idx, idx, bool(MARKER_RE.search(tail)))
                    )
                pending_span = None
        continue

    stripped = body.strip()
    if not stripped or stripped.startswith("#"):
        continue
    m = LINE_RE.match(body)
    if not m:
        unsupported_reason = f"line {idx + 1}: non-assignment or unexpected continuation line"
        break
    key, raw_rhs = m.group(1), m.group(2)
    rest = raw_rhs.lstrip(" \t")
    if not rest:
        if key in TARGET_SET:
            key_spans.setdefault(key, []).append((idx, idx, False))
        continue
    if rest[0] in ("'", '"'):
        quote_char = rest[0]
        close_idx, trailing_bs, ambiguous_sq = _scan_quoted_line(rest, 1, quote_char)
        if ambiguous_sq:
            unsupported_reason = (
                f"line {idx + 1}: backslash before single quote (\\') inside single-quoted value"
            )
            break
        if trailing_bs:
            unsupported_reason = f"line {idx + 1}: trailing backslash inside quoted value"
            break
        if key in TARGET_SET:
            seg = rest[1:close_idx] if close_idx >= 0 else rest[1:]
            if "\\'" in seg:
                unsupported_reason = (
                    f"line {idx + 1}: backslash before single quote (\\') in {key} assignment"
                )
                break
        if close_idx >= 0:
            tail = rest[close_idx + 1 :]
            tail_stripped = tail.lstrip(" \t")
            if tail_stripped and not tail_stripped.startswith("#"):
                unsupported_reason = f"line {idx + 1}: trailing content after closing quote"
                break
            if key in TARGET_SET:
                key_spans.setdefault(key, []).append(
                    (idx, idx, bool(MARKER_RE.search(tail)))
                )
        else:
            in_quote = quote_char
            pending_span = (idx, key)
    elif rest[0] == "`":
        unsupported_reason = f"line {idx + 1}: backtick-quoted value"
        break
    else:
        if rest.startswith("#"):
            val_part = ""
            tail = rest
        else:
            m_comment = re.search(r"[ \t]+#", rest)
            if m_comment:
                val_part = rest[: m_comment.start()]
                tail = rest[m_comment.start() :]
            else:
                val_part = rest
                tail = ""
        if key in TARGET_SET and "\\'" in val_part:
            unsupported_reason = (
                f"line {idx + 1}: backslash before single quote (\\') in {key} assignment"
            )
            break
        trimmed = val_part.rstrip(" \t")
        bs_count = len(trimmed) - len(trimmed.rstrip("\\"))
        if bs_count % 2 == 1:
            unsupported_reason = f"line {idx + 1}: trailing backslash line continuation"
            break
        if key in TARGET_SET:
            key_spans.setdefault(key, []).append(
                (idx, idx, bool(MARKER_RE.search(tail)))
            )

if unsupported_reason is None and in_quote is not None:
    start_line = (pending_span[0] + 1) if pending_span is not None else len(lines)
    unsupported_reason = f"line {start_line}: unclosed {in_quote}-quoted value"

if unsupported_reason is not None:
    print(
        f"NOTICE: unlock_web_settings_env skipped {env_path} ({unsupported_reason}); "
        "file left unchanged. Manage SANDBOX_PROVIDER, BRAND_NAME, VITE_BRAND_NAME, "
        "or DALTON_TIMEZONE manually if needed.",
        file=sys.stderr,
    )
    sys.exit(2)

unlocked_keys: list[str] = []
comment_indices: set[int] = set()
for key in TARGET_KEYS:
    spans = key_spans.get(key)
    if not spans:
        continue
    if unlock_all or all(has_marker for _, _, has_marker in spans):
        unlocked_keys.append(key)
        for start_idx, end_idx, _ in spans:
            for line_idx in range(start_idx, end_idx + 1):
                comment_indices.add(line_idx)

if not unlocked_keys:
    sys.exit(0)

# 1. Write 0600 pre-unlock backup atomically BEFORE touching .env.
bak_dir = os.path.dirname(pre_unlock_path)
if bak_dir:
    os.makedirs(bak_dir, mode=0o700, exist_ok=True)
tmp_bak = f"{pre_unlock_path}.tmp-{os.getpid()}"
fd_bak = os.open(tmp_bak, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
try:
    with os.fdopen(fd_bak, "wb") as out:
        out.write(orig_bytes)
        out.flush()
        os.fsync(out.fileno())
    os.chmod(tmp_bak, 0o600)
    os.replace(tmp_bak, pre_unlock_path)
except Exception:
    try:
        os.unlink(tmp_bak)
    except OSError:
        pass
    raise

# 2. Rewrite .env atomically commenting out only the released lines.
new_lines: list[str] = []
for idx, raw in enumerate(lines):
    if idx in comment_indices:
        nl = _line_ending(raw)
        body = raw[: len(raw) - len(nl)] if nl else raw
        new_lines.append(f"# unlocked-for-web-settings: {body}{nl}")
    else:
        new_lines.append(raw)

st_info = os.stat(env_path)
orig_mode = stat.S_IMODE(st_info.st_mode)
orig_gid = st_info.st_gid
target_mode = 0o600 if (orig_mode & 0o027) else orig_mode
tmp_env = f"{env_path}.tmp-unlock-{os.getpid()}"
fd_env = os.open(tmp_env, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
try:
    with os.fdopen(fd_env, "w", encoding="utf-8") as out:
        out.writelines(new_lines)
        out.flush()
        os.fsync(out.fileno())
    group_preserved = False
    try:
        os.chown(tmp_env, -1, orig_gid)
        group_preserved = os.stat(tmp_env).st_gid == orig_gid
    except OSError:
        group_preserved = False
    if not group_preserved:
        target_mode = 0o600
    os.chmod(tmp_env, target_mode)
    os.replace(tmp_env, env_path)
except Exception:
    try:
        os.unlink(tmp_env)
    except OSError:
        pass
    raise

print(" ".join(unlocked_keys))
PY
}

eval_compose_env_query() {
  local env_path="$1" mode="$2" key_arg="${3:-}"
  env "${ENV_UNSET_ARGS[@]}" python3 - "$env_path" "$mode" "$key_arg" <<'PY'
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

env_path, mode, key_arg = sys.argv[1], sys.argv[2], sys.argv[3]
PLACEHOLDER_VALUES = {"langalpha-local-dev-encryption-key"}
TARGET_KEYS = ("DALTON_RESEARCH_HOST_TOKEN", "DALTON_RESEARCH_ADMIN_TOKEN")
# Same truthy set as src.dalton.profile.parse_env_bool (the backend's one boolean parser).
TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})
FALSY_VALUES = frozenset({"0", "false", "no", "off"})
LINE_RE = re.compile(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)(\s*[=:])(.*)$")
BARE_KEY_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*(?:#.*)?$")
IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _find_matching_brace(text: str, open_idx: int, *, double_quoted: bool) -> int:
    depth = 1
    i = open_idx + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if double_quoted and ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "$":
            i += 2
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "{":
            depth += 1
            i += 2
            continue
        if ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_brace_expr(inner: str) -> tuple[str, str, str] | None:
    m = IDENT_RE.match(inner)
    if not m:
        return None
    name = m.group(0)
    rest = inner[m.end() :]
    if not rest:
        return name, "", ""
    for op in (":-", "-", ":+", "+", ":?", "?"):
        if rest.startswith(op):
            return name, op, rest[len(op) :]
    return None


def _eval_template(
    text: str,
    lookup_env: dict[str, str],
    unconfirmable: set[str],
    *,
    double_quoted: bool,
) -> tuple[str, bool]:
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if double_quoted and ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            esc_map = {'"': '"', "\\": "\\", "n": "\n", "r": "\r", "t": "\t", "$": "$"}
            out.append(esc_map.get(nxt, "\\" + nxt))
            i += 2
            continue
        if ch == "$":
            if i + 1 < n and text[i + 1] == "$":
                out.append("$")
                i += 2
                continue
            if i + 1 < n and text[i + 1] == "{":
                close_idx = _find_matching_brace(text, i + 1, double_quoted=double_quoted)
                if close_idx == -1:
                    return "", False
                inner = text[i + 2 : close_idx]
                parsed = _split_brace_expr(inner)
                if parsed is None:
                    return "", False
                name, op, arg = parsed
                if name in unconfirmable:
                    return "", False
                is_set = name in lookup_env
                val = lookup_env.get(name, "")
                if op == "":
                    out.append(val)
                elif op == ":-":
                    if is_set and val != "":
                        out.append(val)
                    else:
                        arg_val, ok = _eval_template(
                            arg, lookup_env, unconfirmable, double_quoted=double_quoted
                        )
                        if not ok:
                            return "", False
                        out.append(arg_val)
                elif op == "-":
                    if is_set:
                        out.append(val)
                    else:
                        arg_val, ok = _eval_template(
                            arg, lookup_env, unconfirmable, double_quoted=double_quoted
                        )
                        if not ok:
                            return "", False
                        out.append(arg_val)
                elif op == ":+":
                    if is_set and val != "":
                        arg_val, ok = _eval_template(
                            arg, lookup_env, unconfirmable, double_quoted=double_quoted
                        )
                        if not ok:
                            return "", False
                        out.append(arg_val)
                elif op == "+":
                    if is_set:
                        arg_val, ok = _eval_template(
                            arg, lookup_env, unconfirmable, double_quoted=double_quoted
                        )
                        if not ok:
                            return "", False
                        out.append(arg_val)
                elif op == ":?":
                    if is_set and val != "":
                        out.append(val)
                    else:
                        return "", False
                elif op == "?":
                    if is_set:
                        out.append(val)
                    else:
                        return "", False
                i = close_idx + 1
                continue
            elif i + 1 < n:
                m = IDENT_RE.match(text, i + 1)
                if m:
                    name = m.group(0)
                    if name in unconfirmable:
                        return "", False
                    out.append(lookup_env.get(name, ""))
                    i = m.end()
                    continue
        out.append(ch)
        i += 1
    return "".join(out), True


def _find_sq_close(text: str, start: int, *, sq_escape: bool) -> tuple[int, bool]:
    saw_bs_sq = False
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] == "'":
            saw_bs_sq = True
            if sq_escape:
                i += 2
                continue
        if ch == "'":
            return i, saw_bs_sq
        i += 1
    return -1, saw_bs_sq


def _find_dq_close(text: str, start: int) -> tuple[int, bool]:
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 < n:
                i += 2
                continue
            return -1, True
        if ch == '"':
            return i, False
        i += 1
    return -1, False


def _eval_dotenv(
    lines: list[str],
    base_env: dict[str, str],
    *,
    sq_escape: bool,
) -> tuple[dict[str, str], set[str], bool]:
    lookup_env = dict(base_env)
    file_env: dict[str, str] = {}
    unconfirmable: set[str] = set()
    saw_bs_sq = False
    in_quote: str | None = None
    pending_key: str | None = None
    pending_parts: list[str] = []
    pending_unconfirmable = False

    def _commit(key: str, val: str, ok: bool) -> None:
        if ok:
            file_env[key] = val
            lookup_env[key] = val
            unconfirmable.discard(key)
        else:
            file_env.pop(key, None)
            lookup_env.pop(key, None)
            unconfirmable.add(key)

    for raw in lines:
        if in_quote is not None:
            if in_quote == "'":
                close_idx, line_bs_sq = _find_sq_close(raw, 0, sq_escape=sq_escape)
                saw_bs_sq = saw_bs_sq or line_bs_sq
                if close_idx >= 0:
                    pending_parts.append(raw[:close_idx])
                    tail = raw[close_idx + 1 :].lstrip(" \t")
                    ok = (not pending_unconfirmable) and (not tail or tail.startswith("#"))
                    if pending_key is not None:
                        _commit(pending_key, "\n".join(pending_parts), ok)
                    in_quote = None
                    pending_key = None
                    pending_parts = []
                    pending_unconfirmable = False
                else:
                    pending_parts.append(raw)
            else:
                close_idx, trailing_bs = _find_dq_close(raw, 0)
                if trailing_bs:
                    pending_unconfirmable = True
                if close_idx >= 0:
                    pending_parts.append(raw[:close_idx])
                    tail = raw[close_idx + 1 :].lstrip(" \t")
                    if pending_unconfirmable or (tail and not tail.startswith("#")):
                        val, ok = "", False
                    else:
                        val, ok = _eval_template(
                            "\n".join(pending_parts),
                            lookup_env,
                            unconfirmable,
                            double_quoted=True,
                        )
                    if pending_key is not None:
                        _commit(pending_key, val, ok)
                    in_quote = None
                    pending_key = None
                    pending_parts = []
                    pending_unconfirmable = False
                else:
                    pending_parts.append(raw)
            continue

        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = LINE_RE.match(raw)
        if not m:
            bm = BARE_KEY_RE.match(raw)
            if bm:
                bkey = bm.group(1)
                if bkey in base_env:
                    _commit(bkey, base_env[bkey], True)
            continue
        key = m.group(2)
        rest = m.group(4).lstrip(" \t")
        if not rest:
            _commit(key, "", True)
        elif rest[0] == "'":
            close_idx, line_bs_sq = _find_sq_close(rest, 1, sq_escape=sq_escape)
            saw_bs_sq = saw_bs_sq or line_bs_sq
            if close_idx < 0:
                in_quote = "'"
                pending_key = key
                pending_parts = [rest[1:]]
                pending_unconfirmable = False
            else:
                tail = rest[close_idx + 1 :].lstrip(" \t")
                ok = not tail or tail.startswith("#")
                _commit(key, rest[1:close_idx], ok)
        elif rest[0] == '"':
            close_idx, trailing_bs = _find_dq_close(rest, 1)
            if close_idx < 0:
                in_quote = '"'
                pending_key = key
                pending_parts = [rest[1:]]
                pending_unconfirmable = trailing_bs
            else:
                tail = rest[close_idx + 1 :].lstrip(" \t")
                if trailing_bs or (tail and not tail.startswith("#")):
                    _commit(key, "", False)
                else:
                    val, ok = _eval_template(
                        rest[1:close_idx],
                        lookup_env,
                        unconfirmable,
                        double_quoted=True,
                    )
                    _commit(key, val, ok)
        elif rest[0] == "`":
            _commit(key, "", False)
        elif rest.startswith("#"):
            _commit(key, "", True)
        else:
            val_part = re.split(r"[ \t]+#", rest, maxsplit=1)[0].rstrip(" \t")
            bs_count = len(val_part) - len(val_part.rstrip("\\"))
            if bs_count % 2 == 1:
                _commit(key, "", False)
            else:
                val, ok = _eval_template(
                    val_part,
                    lookup_env,
                    unconfirmable,
                    double_quoted=False,
                )
                _commit(key, val, ok)

    if in_quote is not None and pending_key is not None:
        _commit(pending_key, "", False)

    return file_env, unconfirmable, saw_bs_sq


raw_bytes = Path(env_path).read_bytes()
try:
    raw_text = raw_bytes.decode("utf-8")
except UnicodeDecodeError:
    if mode == "missing-rh-tokens":
        print(" ".join(TARGET_KEYS))
    elif mode == "wiki-enabled":
        print("enabled")
    sys.exit(0)

base_env = dict(os.environ)
lines = raw_text.splitlines()
env_lit, unc_lit, saw_bs_sq = _eval_dotenv(lines, base_env, sq_escape=False)
passes = [(env_lit, unc_lit)]
if saw_bs_sq:
    env_esc, unc_esc, _ = _eval_dotenv(lines, base_env, sq_escape=True)
    passes.append((env_esc, unc_esc))

if mode == "missing-rh-tokens":
    missing: list[str] = []
    for key in TARGET_KEYS:
        is_missing = False
        for f_env, f_unc in passes:
            if key in f_unc:
                is_missing = True
                break
            val = (f_env.get(key) or "").strip()
            if not val or val in PLACEHOLDER_VALUES:
                is_missing = True
                break
        if is_missing:
            missing.append(key)
    print(" ".join(missing))
elif mode == "wiki-enabled":
    def _pass_wiki_enabled(f_env: dict[str, str], f_unc: set[str]) -> bool:
        if "DALTON_ENABLED" in f_unc or "DALTON_CAP_COMPANY_WIKI" in f_unc:
            return True
        if "DALTON_ENABLED" in f_env:
            if f_env["DALTON_ENABLED"].strip().lower() not in TRUTHY_VALUES:
                return False
        if "DALTON_CAP_COMPANY_WIKI" in f_env:
            cleaned = f_env["DALTON_CAP_COMPANY_WIKI"].strip().lower()
            if cleaned:
                if cleaned in TRUTHY_VALUES:
                    return True
                if cleaned in FALSY_VALUES:
                    return False
                return False
        return True

    enabled = any(_pass_wiki_enabled(f_env, f_unc) for f_env, f_unc in passes)
    print("enabled" if enabled else "disabled")
elif mode == "get-var" and key_arg:
    vals: list[str] = []
    ok_all = True
    for f_env, f_unc in passes:
        if key_arg in f_unc:
            ok_all = False
            break
        vals.append((f_env.get(key_arg) or "").strip())
    if ok_all and vals and len(set(vals)) == 1 and vals[0]:
        sys.stdout.write(vals[0])
PY
}

detect_missing_research_host_tokens() {
  eval_compose_env_query "$1" "missing-rh-tokens"
}

detect_company_wiki_enabled() {
  eval_compose_env_query "$1" "wiki-enabled"
}

resolve_compose_env_var() {
  local env_path="$1" key="$2" default_val="${3:-}"
  local val
  val="$(eval_compose_env_query "$env_path" "get-var" "$key" 2>/dev/null || true)"
  if [[ -n "$val" ]]; then
    printf '%s' "$val"
  else
    printf '%s' "$default_val"
  fi
}

# Backfill STORAGE_ACCESS_KEY_ID / STORAGE_SECRET_ACCESS_KEY from MINIO_ROOT_*
# in .env when upgrading an installation whose main bucket uses built-in MinIO
# (STORAGE_PROVIDER != none and STORAGE_ENDPOINT_URL unset or http://minio:9000).
# Only fills missing or empty keys; never overwrites existing non-empty values
# and never writes credentials for external S3 endpoints or STORAGE_PROVIDER=none.
ensure_builtin_main_storage_creds() {
  local env_path="$1"
  if [[ -z "$env_path" || ! -f "$env_path" ]]; then
    return 0
  fi
  python3 - "$env_path" <<'PY'
from __future__ import annotations

import os
import re
import stat
import sys

env_path = sys.argv[1]
line_re = re.compile(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)(\s*[=:])(.*)$")


def _scan_quoted_close(text: str, start: int, quote_char: str) -> int:
    if quote_char == "'":
        return text.find("'", start)
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == '"':
            return i
        i += 1
    return -1


def _parse_single_line_val(raw_rhs: str) -> tuple[str, str | None]:
    rest = raw_rhs.lstrip(" \t")
    if not rest:
        return "", None
    if rest[0] in ("'", '"'):
        q = rest[0]
        close_idx = _scan_quoted_close(rest, 1, q)
        if close_idx < 0:
            return rest[1:], q
        inner = rest[1:close_idx]
        if q == '"':
            out: list[str] = []
            i = 0
            while i < len(inner):
                if inner[i] == "\\" and i + 1 < len(inner):
                    nxt = inner[i + 1]
                    esc = {'"': '"', "\\": "\\", "n": "\n", "r": "\r", "t": "\t", "$": "$"}
                    out.append(esc.get(nxt, "\\" + nxt))
                    i += 2
                    continue
                out.append(inner[i])
                i += 1
            return "".join(out), None
        return inner, None
    if rest.startswith("#"):
        return "", None
    val = re.split(r"[ \t]+#", rest, maxsplit=1)[0].strip()
    return val, None


def _format_env_val(val: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9._:/@+-]+", val):
        return val
    if "'" not in val and "\n" not in val and "\r" not in val:
        return f"'{val}'"
    escaped = (
        val.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "$$")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


with open(env_path, encoding="utf-8") as fh:
    lines = fh.readlines()

existing: dict[str, tuple[int, str]] = {}
in_quote: str | None = None
for idx, raw in enumerate(lines):
    body = raw.rstrip("\r\n")
    if in_quote is not None:
        if _scan_quoted_close(body, 0, in_quote) >= 0:
            in_quote = None
        continue
    stripped = body.strip()
    if not stripped or stripped.startswith("#"):
        continue
    m = line_re.match(body)
    if not m:
        continue
    key = m.group(2)
    val, opened = _parse_single_line_val(m.group(4))
    if opened is not None:
        in_quote = opened
        existing[key] = (idx, val or "<multiline>")
    else:
        existing[key] = (idx, val)

provider = existing.get("STORAGE_PROVIDER", (-1, ""))[1].strip().lower()
if provider == "none":
    sys.exit(0)

raw_ep = existing.get("STORAGE_ENDPOINT_URL", (-1, ""))[1].strip()
norm_ep = (raw_ep or "http://minio:9000").strip().rstrip("/").lower()
if norm_ep != "http://minio:9000":
    sys.exit(0)

minio_user = existing.get("MINIO_ROOT_USER", (-1, ""))[1].strip()
minio_pass = existing.get("MINIO_ROOT_PASSWORD", (-1, ""))[1].strip()

targets = [
    ("STORAGE_ACCESS_KEY_ID", minio_user),
    ("STORAGE_SECRET_ACCESS_KEY", minio_pass),
]

added_keys: list[str] = []
for key, fallback_val in targets:
    if not fallback_val:
        continue
    cur_idx, cur_val = existing.get(key, (-1, ""))
    if cur_val.strip():
        continue
    new_line = f"{key}={_format_env_val(fallback_val)}\n"
    if cur_idx >= 0:
        lines[cur_idx] = new_line
    else:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] = lines[-1] + "\n"
        lines.append(new_line)
    added_keys.append(key)

if added_keys:
    st_info = os.stat(env_path)
    orig_mode = stat.S_IMODE(st_info.st_mode)
    orig_gid = st_info.st_gid
    target_mode = 0o600 if (orig_mode & 0o027) else orig_mode
    tmp_path = f"{env_path}.tmp-storage-creds-{os.getpid()}"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.writelines(lines)
            out.flush()
            os.fsync(out.fileno())
        group_preserved = False
        try:
            os.chown(tmp_path, -1, orig_gid)
            group_preserved = os.stat(tmp_path).st_gid == orig_gid
        except OSError:
            group_preserved = False
        if not group_preserved:
            target_mode = 0o600
        os.chmod(tmp_path, target_mode)
        os.replace(tmp_path, env_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise

print(" ".join(added_keys))
PY
}

ENV_UNLOCK_ATTEMPTED=1
set +e
unlocked_web_keys="$(unlock_web_settings_env "$ENV_FILE" "$ENV_PRE_UNLOCK_FILE" "$UNLOCK_WEB_SETTINGS")"
unlock_rc=$?
set -e
if [[ "$unlock_rc" -eq 2 ]]; then
  ENV_REWRITE_SKIPPED=1
elif [[ "$unlock_rc" -ne 0 ]]; then
  exit "$unlock_rc"
elif [[ -n "$unlocked_web_keys" ]]; then
  ENV_PRE_UNLOCK_SAVED=1
  ENV_MODIFIED=1
  UNLOCKED_WEB_KEYS="$unlocked_web_keys"
  ok "Released web-managed .env setting(s): ${UNLOCKED_WEB_KEYS} (pre-unlock backup saved to ${ENV_PRE_UNLOCK_FILE}, mode 0600)."
fi

# Ensure research-host auth tokens exist in .env for upgrades from pre-Batch-3a installs
# (shared helper in scripts/standalone/env_tokens.sh: fills missing keys only, mode 600).
# When unlock_web_settings_env kept .env untouched due to unsupported syntax, skip all
# .env rewrites for this upgrade; if the target deployment includes `research-host` with
# company-wiki enabled and required token(s) are missing, abort BEFORE stopping services
# or migrating the database so the operator can add them manually first.
if [[ "$ENV_REWRITE_SKIPPED" -eq 1 ]]; then
  MISSING_RH_TOKENS_MANUAL="$(detect_missing_research_host_tokens "$ENV_FILE" 2>/dev/null || printf 'DALTON_RESEARCH_HOST_TOKEN DALTON_RESEARCH_ADMIN_TOKEN')"
  if [[ -n "$MISSING_RH_TOKENS_MANUAL" ]]; then
    CONFIG_SERVICES_LIST="$(compose_cmd config --services 2>/dev/null || true)"
    if grep -qx "research-host" <<<"$CONFIG_SERVICES_LIST"; then
      RH_WIKI_PREFLIGHT="$(detect_company_wiki_enabled "$ENV_FILE" 2>/dev/null || printf 'enabled')"
      if [[ "$RH_WIKI_PREFLIGHT" == "disabled" ]]; then
        warn "Skipped automatic .env token backfill because ${ENV_FILE} was left unchanged (company-wiki is disabled; continuing upgrade); manually add missing token(s) if you enable company-wiki later: ${MISSING_RH_TOKENS_MANUAL}."
      else
        err "Upgrade aborted BEFORE stopping services or migrating the database: target deployment includes 'research-host' with company-wiki enabled, ${ENV_FILE} was left unchanged due to unrecognized syntax, and required research-host token(s) are missing or unconfirmable: ${MISSING_RH_TOKENS_MANUAL}."
        err "Manually generate a 64-char hex secret for each missing key (e.g. 'openssl rand -hex 32' or 'python3 -c \"import secrets; print(secrets.token_hex(32))\"'), append '<KEY>=<token>' to ${ENV_FILE} (chmod 600), and re-run upgrade.sh:"
        for _missing_tok in $MISSING_RH_TOKENS_MANUAL; do
          err "  ${_missing_tok}=<64-char-hex-token>"
        done
        exit 1
      fi
    else
      warn "Skipped automatic .env token backfill because ${ENV_FILE} was left unchanged; manually add missing token(s): ${MISSING_RH_TOKENS_MANUAL}."
    fi
  else
    info "Skipped automatic .env token backfill because ${ENV_FILE} was left unchanged."
  fi
else
  added_rh_tokens="$(ensure_research_host_tokens "$ENV_FILE")"
  if [[ -n "$added_rh_tokens" ]]; then
    ENV_MODIFIED=1
    ok "Generated missing research-host token(s) in ${ENV_FILE}: ${added_rh_tokens} (existing values preserved)."
  fi
  added_storage_creds="$(ensure_builtin_main_storage_creds "$ENV_FILE")"
  if [[ -n "$added_storage_creds" ]]; then
    ENV_MODIFIED=1
    ok "Backfilled built-in MinIO main storage credential(s) in ${ENV_FILE}: ${added_storage_creds} (existing values preserved)."
  fi
  if [[ "$ENV_MODIFIED" -eq 1 ]]; then
    refresh_env_unset_args
  fi
fi
# Former setting names are left as they are: the backend accepts them with a warning,
# and the end of the upgrade tells the operator how to rename them (env_tokens.sh).

NEW_RELEASE_SHA=""
if [[ -f "${WORK_DIR}/.release_git_sha" ]]; then
  NEW_RELEASE_SHA="$(tr -d '[:space:]' < "${WORK_DIR}/.release_git_sha")"
fi

# Step 4: Build, migrate, rolling-replace services, converge with `up -d`, and verify health
info "4/4 Building, migrating, replacing services, and verifying health..."
if [[ "$SKIP_BUILD" -eq 0 ]]; then
  info "Building updated service images (backend, edge)..."
  IMAGES_BUILT=1
  build_sha="${NEW_RELEASE_SHA:-standalone}"
  compose_cmd build --build-arg "BUILD_GIT_SHA=${build_sha}" --build-arg "BUILD_GIT_DIRTY=false" ${BUILD_ARGS[@]+"${BUILD_ARGS[@]}"} backend edge
  ok "Updated images built."
else
  info "Skipping image build (--skip-build)."
fi

run_with_timeout() {
  local secs="$1"
  shift
  if command -v timeout >/dev/null 2>&1; then
    timeout -k 2 "$secs" "$@"
  else
    python3 - "$secs" "$@" <<'PY'
import os, signal, subprocess, sys

secs = float(sys.argv[1])
cmd = sys.argv[2:]
proc = subprocess.Popen(cmd, start_new_session=True)
try:
    rc = proc.wait(timeout=secs)
    sys.exit(rc)
except subprocess.TimeoutExpired:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    sys.exit(124)
PY
  fi
}

compose_cmd_timeout() {
  local secs="$1"
  shift
  run_with_timeout "$secs" env "${ENV_UNSET_ARGS[@]}" docker compose -p "$PROJECT_NAME" "${COMPOSE_FILE_ARGS[@]}" --env-file "$ENV_FILE" --project-directory "$WORK_DIR" "$@"
}

read_alembic_versions() {
  local q_timeout="${DALTON_ALEMBIC_QUERY_TIMEOUT_S:-10}"
  if [[ ! "$q_timeout" =~ ^[0-9]+$ || "$q_timeout" -lt 1 ]]; then
    q_timeout=10
  fi
  local up da
  if ! up="$(compose_cmd_timeout "$q_timeout" exec -T postgres psql -U "$MIG_DB_USER" -d "$MIG_DB_NAME" -v ON_ERROR_STOP=1 -Atqc "SELECT version_num FROM alembic_version ORDER BY version_num;" 2>/dev/null)"; then
    return 1
  fi
  if ! da="$(compose_cmd_timeout "$q_timeout" exec -T postgres psql -U "$MIG_DB_USER" -d "$MIG_DB_NAME" -v ON_ERROR_STOP=1 -Atqc "SELECT version_num FROM alembic_version_dalton ORDER BY version_num;" 2>/dev/null)"; then
    return 1
  fi
  up="$(printf '%s' "$up" | tr -d '[:space:]')"
  da="$(printf '%s' "$da" | tr -d '[:space:]')"
  if [[ -z "$up" || -z "$da" ]]; then
    return 1
  fi
  printf '%s\t%s\n' "$up" "$da"
}

resolve_alembic_head() {
  local mig_dir="$1"
  if [[ ! -d "$mig_dir" ]]; then
    return 1
  fi
  python3 - "$mig_dir" <<'PY' 2>/dev/null
import ast, glob, os, sys

mig_dir = sys.argv[1]
revs: set[str] = set()
parents: set[str] = set()
for path in sorted(glob.glob(os.path.join(mig_dir, "*.py"))):
    try:
        tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
    except Exception:
        continue
    rev = None
    down = None
    for node in tree.body:
        targets = []
        val = None
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            val = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target.id]
            val = node.value
        if val is None:
            continue
        if "revision" in targets and isinstance(val, ast.Constant) and isinstance(val.value, str):
            rev = val.value.strip()
        elif "down_revision" in targets:
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                down = [val.value.strip()]
            elif isinstance(val, (ast.Tuple, ast.List)):
                down = [
                    el.value.strip()
                    for el in val.elts
                    if isinstance(el, ast.Constant) and isinstance(el.value, str)
                ]
    if rev:
        revs.add(rev)
        if down:
            parents.update(down)
heads = sorted(revs - parents)
if len(heads) == 1:
    sys.stdout.write(heads[0])
else:
    sys.exit(1)
PY
}

restore_pre_upgrade_files_and_images() {
  # Explicit per-step exit checks so failures propagate even when invoked under `set +e`.
  # Restore original .env BEFORE restoring old compose files and image tags.
  restore_pre_upgrade_env || return 1
  if [[ "$FILES_REPLACED" -eq 1 && "$SNAPSHOT_CREATED" -eq 1 && -d "$SNAPSHOT_DIR" ]]; then
    if command -v rsync >/dev/null 2>&1; then
      rsync -aI --delete \
        --exclude=/.env \
        --exclude=/backups \
        --exclude=/.upgrade-backup \
        --exclude=/.restore-backup \
        --exclude=/ci-artifacts \
        --exclude=/.git \
        --exclude=/deploy/standalone/certs \
        --exclude=/deploy/standalone/extra \
        "${SNAPSHOT_DIR}/" "${WORK_DIR}/" || return 1
    else
      # Clean replacement without rsync: extract snapshot into a fresh temp stage,
      # remove non-preserved files from WORK_DIR (purging any newly added files from
      # the failed release), then move the clean snapshot tree into WORK_DIR.
      local restore_stage
      restore_stage="$(mktemp -d)" || return 1
      (
        cd "$SNAPSHOT_DIR" || exit 1
        tar -cf - \
          --exclude='./.env' \
          --exclude='.env' \
          --exclude='./backups' \
          --exclude='backups' \
          --exclude='./.upgrade-backup' \
          --exclude='.upgrade-backup' \
          --exclude='./.restore-backup' \
          --exclude='.restore-backup' \
          --exclude='./ci-artifacts' \
          --exclude='ci-artifacts' \
          --exclude='./.git' \
          --exclude='.git' \
          --exclude='./deploy/standalone/certs' \
          --exclude='deploy/standalone/certs' \
          --exclude='./deploy/standalone/extra' \
          --exclude='deploy/standalone/extra' \
          .
      ) | tar -xf - -C "$restore_stage"
      local tar_pipe=("${PIPESTATUS[@]}")
      if [[ "${tar_pipe[0]:-1}" -ne 0 || "${tar_pipe[1]:-1}" -ne 0 ]]; then
        rm -rf "$restore_stage"
        return 1
      fi
      python3 - "$WORK_DIR" "$restore_stage" <<'PY'
import os, shutil, sys

work_dir = os.path.abspath(sys.argv[1])
stage_dir = os.path.abspath(sys.argv[2])
preserved_top = {
    ".env",
    "backups",
    ".upgrade-backup",
    ".restore-backup",
    "ci-artifacts",
    ".git",
}
preserved_rel = {
    os.path.normpath("deploy/standalone/certs"),
    os.path.normpath("deploy/standalone/extra"),
}

def _purge_non_preserved(cur_dir: str, rel_prefix: str = "") -> None:
    for name in os.listdir(cur_dir):
        rel = os.path.normpath(os.path.join(rel_prefix, name)) if rel_prefix else name
        full = os.path.join(cur_dir, name)
        if not rel_prefix and name in preserved_top:
            continue
        if rel in preserved_rel:
            continue
        if os.path.isdir(full) and not os.path.islink(full):
            if any(p.startswith(rel + os.sep) for p in preserved_rel):
                _purge_non_preserved(full, rel)
            else:
                shutil.rmtree(full)
        else:
            os.unlink(full)

def _merge_stage(src_dir: str, dst_dir: str) -> None:
    os.makedirs(dst_dir, exist_ok=True)
    for name in os.listdir(src_dir):
        s_path = os.path.join(src_dir, name)
        d_path = os.path.join(dst_dir, name)
        if os.path.isdir(s_path) and not os.path.islink(s_path):
            _merge_stage(s_path, d_path)
        else:
            if os.path.lexists(d_path):
                if os.path.isdir(d_path) and not os.path.islink(d_path):
                    shutil.rmtree(d_path)
                else:
                    os.unlink(d_path)
            shutil.move(s_path, d_path)

_purge_non_preserved(work_dir)
_merge_stage(stage_dir, work_dir)
PY
      local py_rc=$?
      rm -rf "$restore_stage"
      if [[ "$py_rc" -ne 0 ]]; then
        return 1
      fi
    fi
  fi
  if [[ -n "$PRE_BACKEND_TAG" ]]; then
    docker tag "$PRE_BACKEND_TAG" "$BACKEND_IMAGE" || return 1
  fi
  if [[ -n "$PRE_EDGE_TAG" ]]; then
    docker tag "$PRE_EDGE_TAG" "$EDGE_IMAGE" || return 1
  fi
  if [[ -n "$PRE_CRAWLER_TAG" ]]; then
    docker tag "$PRE_CRAWLER_TAG" "$CRAWLER_IMAGE" || return 1
  fi
  return 0
}

probe_service_health_once() {
  local svc="$1"
  local crawler_port="$2"
  local gw_port="$3"
  local gw_token="$4"
  case "$svc" in
    backend)
      compose_cmd_timeout 10 exec -T backend curl -sf http://127.0.0.1:8000/health >/dev/null 2>&1
      ;;
    crawler)
      compose_cmd_timeout 10 exec -T crawler curl -sf "http://127.0.0.1:${crawler_port}/health" >/dev/null 2>&1
      ;;
    channel-gateway)
      if [[ -z "$gw_token" ]]; then
        return 1
      fi
      # R13/R14 (Codex #1, #9 / Grok high): Gateway readiness is signaled solely by GET /health
      # returning HTTP 200 with JSON `{"ok": true, "ready": true}` (startup snapshot applied
      # and write gate open). Missing `ready` or `ready: false` is treated as not ready until
      # timeout; do not fall back to /agent/settings or substring matching.
      DALTON_HEALTH_TOKEN="$gw_token" compose_cmd_timeout 10 exec -T -e DALTON_HEALTH_TOKEN channel-gateway sh -c \
        'if [ -z "${DALTON_HEALTH_TOKEN:-}" ]; then exit 1; fi; if command -v node >/dev/null 2>&1; then node -e "const base=process.argv[1]; const hdr={\"X-Service-Token\": process.env.DALTON_HEALTH_TOKEN || \"\"}; (async()=>{const r=await fetch(base+\"/health\",{headers:hdr}); if(!r.ok) process.exit(1); const d=await r.json(); process.exit(d&&d.ok===true&&d.ready===true?0:1);})().catch(()=>process.exit(1));" "$1"; elif command -v curl >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1; then body="$(curl -sf -H "X-Service-Token: ${DALTON_HEALTH_TOKEN}" "$1/health")" || exit 1; printf "%s" "$body" | python3 -c "import json,sys; d=json.loads(sys.stdin.read(), parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c))); sys.exit(0 if isinstance(d, dict) and d.get(\"ok\") is True and d.get(\"ready\") is True else 1)" 2>/dev/null; else exit 1; fi' \
        _ "http://127.0.0.1:${gw_port}" >/dev/null 2>&1
      ;;
    research-host)
      local rh_port rh_token rh_wiki_state
      rh_port="$(read_env_file_var "$ENV_FILE" "DALTON_RESEARCH_HOST_PORT" "8951")"
      if [[ ! "$rh_port" =~ ^[0-9]+$ ]]; then rh_port=8951; fi
      rh_token="$(resolve_compose_env_var "$ENV_FILE" "DALTON_RESEARCH_HOST_TOKEN" "")"
      # Query the running research-host `/healthz` for its actual effective capability state
      # (never self-parse `DALTON_CAP_*` in bash); run authenticated MCP tools/list ONLY when
      # `company-wiki` is enabled by the running service.
      rh_wiki_state="$(compose_cmd_timeout 10 exec -T research-host sh -c \
        'body="$(curl -sf "$1/healthz")" || exit 1; printf "%s" "$body" | python3 -c "import json,sys; d=json.loads(sys.stdin.read()); sys.exit(1) if not (isinstance(d, dict) and d.get(\"ok\") is True) else None; connectors=d.get(\"connectors\") if isinstance(d.get(\"connectors\"), dict) else {}; print(\"enabled\" if connectors.get(\"company-wiki\") is True else \"disabled\")"' \
        _ "http://127.0.0.1:${rh_port}" 2>/dev/null)" || return 1
      if [[ "$rh_wiki_state" == "enabled" ]]; then
        if [[ -z "$rh_token" ]]; then
          return 1
        fi
        DALTON_RH_PROBE_TOKEN="$rh_token" compose_cmd_timeout 10 exec -T -e DALTON_RH_PROBE_TOKEN research-host sh -c \
          'body="$(curl -sf -X POST -H "Content-Type: application/json" -H "Authorization: Bearer ${DALTON_RH_PROBE_TOKEN}" -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/list\",\"params\":{}}" "$1/mcp/company-wiki")" || exit 1; printf "%s" "$body" | python3 -c "import json,sys; d=json.loads(sys.stdin.read()); tools=((d.get(\"result\") or {}).get(\"tools\") or []) if isinstance(d, dict) else []; sys.exit(0 if any(isinstance(t, dict) and t.get(\"name\") == \"search\" for t in tools) else 1)"' \
          _ "http://127.0.0.1:${rh_port}" >/dev/null 2>&1 || return 1
      elif [[ "$rh_wiki_state" != "disabled" ]]; then
        return 1
      fi
      ;;
    *)
      return 0
      ;;
  esac
}

wait_services_healthy() {
  local retries="$1"
  local sleep_s="$2"
  shift 2
  local svcs=("$@")
  LAST_UNHEALTHY_SERVICES=""
  local crawler_port gw_port gw_token
  crawler_port="$(read_env_file_var "$ENV_FILE" "CRAWL_SERVICE_PORT" "8100")"
  if [[ ! "$crawler_port" =~ ^[0-9]+$ ]]; then crawler_port=8100; fi
  gw_port="$(read_env_file_var "$ENV_FILE" "GATEWAY_PORT" "8962")"
  if [[ ! "$gw_port" =~ ^[0-9]+$ ]]; then gw_port=8962; fi
  gw_token="$(read_env_file_var "$ENV_FILE" "INTERNAL_SERVICE_TOKEN" "")"

  for _ in $(seq 1 "$retries"); do
    local running_svcs=""
    running_svcs="$(compose_cmd_timeout 10 ps --status running --services 2>/dev/null || true)"
    local unhealthy_svcs=""
    local svc
    for svc in "${svcs[@]}"; do
      if ! grep -qx "$svc" <<<"$running_svcs"; then
        unhealthy_svcs="${unhealthy_svcs:+${unhealthy_svcs} }${svc}(not-running)"
        continue
      fi
      if ! probe_service_health_once "$svc" "$crawler_port" "$gw_port" "$gw_token"; then
        unhealthy_svcs="${unhealthy_svcs:+${unhealthy_svcs} }${svc}(/health)"
      fi
    done
    if [[ -z "$unhealthy_svcs" ]]; then
      LAST_UNHEALTHY_SERVICES=""
      return 0
    fi
    LAST_UNHEALTHY_SERVICES="$unhealthy_svcs"
    if [[ "$sleep_s" -gt 0 ]]; then
      sleep "$sleep_s"
    fi
  done
  return 1
}

recover_previous_services_after_abort() {
  local target_state="$1"
  AUTO_RECOVERY_ATTEMPTED=1
  MIGRATION_STATE="$target_state"
  set +e
  restore_pre_upgrade_files_and_images
  local restore_rc=$?
  set -e
  if [[ "$restore_rc" -ne 0 ]]; then
    err "Failed to restore pre-upgrade files or image tags (exit ${restore_rc})."
    return 1
  fi
  AUTO_FILES_RESTORED=1

  set +e
  compose_cmd up -d "${STOPPED_SERVICES[@]}"
  AUTO_UP_RC=$?
  set -e
  if [[ "$AUTO_UP_RC" -ne 0 ]]; then
    err "Pre-upgrade files and image tags were restored, but restarting previous services failed (exit ${AUTO_UP_RC})."
    return 1
  fi

  local health_retries="${DALTON_RECOVERY_HEALTH_RETRIES:-15}"
  local health_sleep="${DALTON_RECOVERY_HEALTH_SLEEP_S:-2}"
  if [[ ! "$health_retries" =~ ^[0-9]+$ || "$health_retries" -lt 1 ]]; then
    health_retries=15
  fi
  if [[ ! "$health_sleep" =~ ^[0-9]+$ ]]; then
    health_sleep=2
  fi
  AUTO_HEALTH_OK=0
  info "Verifying restored previous services (${STOPPED_SERVICES[*]}) are running and pass their /health endpoints (up to ${health_retries} attempts)..."
  if wait_services_healthy "$health_retries" "$health_sleep" "${STOPPED_SERVICES[@]}"; then
    AUTO_HEALTH_OK=1
    stop_backend_drain_if_started
    ok "Restored previous services (${STOPPED_SERVICES[*]}) are healthy."
    return 0
  fi
  err "Restored previous services did not pass health check after ${health_retries} attempts (unhealthy/not running: ${LAST_UNHEALTHY_SERVICES:-unknown})."
  return 1
}

MIG_DB_USER="$(read_env_file_var "$ENV_FILE" "DB_USER" "postgres")"
MIG_DB_NAME="$(read_env_file_var "$ENV_FILE" "DB_NAME" "postgres")"

sanitize_drain_token() {
  local val="${1:-}" fallback="${2:-}"
  if [[ "$val" =~ ^[A-Za-z0-9_.:-]+$ ]]; then
    printf '%s' "$val"
  else
    printf '%s' "$fallback"
  fi
}

drain_monotonic_now_s() {
  if command -v python3 >/dev/null 2>&1; then
    python3 -B -c 'import time; print(int(time.monotonic()))' 2>/dev/null && return 0
  elif command -v python >/dev/null 2>&1; then
    python -B -c 'import time; print(int(time.monotonic()))' 2>/dev/null && return 0
  fi
  date +%s
}

stop_backend_drain_via_postgres() {
  local target="$1" drain_id="$2" timeout_s="${3:-10}"
  local safe_target="" safe_id="" where_clause="" sql="" out="" rc=0
  safe_target="$(sanitize_drain_token "$target" "default")"
  safe_id="$(sanitize_drain_token "$drain_id" "")"
  where_clause="target = '${safe_target}' AND draining = TRUE"
  if [[ -n "$safe_id" ]]; then
    where_clause="${where_clause} AND (drain_id IS NULL OR drain_id = '${safe_id}')"
  fi
  sql="BEGIN; SET LOCAL statement_timeout = '8000'; SET LOCAL lock_timeout = '5000'; SELECT pg_advisory_xact_lock(hashtext('dalton_backend_drain:${safe_target}')); UPDATE dalton_backend_drain SET draining = FALSE, drain_id = NULL, phase = 'draining', started_at = NULL, deadline_at = NULL, lease_expires_at = NULL, heartbeat_at = NULL, heartbeat_ttl_seconds = NULL, initiator = NULL, reason = NULL, updated_at = NOW() WHERE ${where_clause}; COMMIT; SELECT 'DALTON_DRAIN_STOPPED';"
  set +e
  out="$(compose_cmd_timeout "$timeout_s" exec -T postgres psql -U "${MIG_DB_USER:-postgres}" -d "${MIG_DB_NAME:-postgres}" -v ON_ERROR_STOP=1 -Atc "$sql" 2>&1)"
  rc=$?
  set -e
  if [[ "$rc" -eq 0 ]] && grep -qx 'DALTON_DRAIN_STOPPED' <<<"$out"; then
    return 0
  fi
  if grep -qiE 'relation "dalton_backend_drain" does not exist|42P01' <<<"$out"; then
    return 0
  fi
  printf '%s' "$out"
  return 1
}

drain_id_is_active_in_postgres() {
  local target="$1" drain_id="$2" timeout_s="${3:-5}"
  local safe_target="" safe_id="" sql="" out="" rc=0
  safe_target="$(sanitize_drain_token "$target" "default")"
  safe_id="$(sanitize_drain_token "$drain_id" "")"
  [[ -n "$safe_id" ]] || return 1
  sql="SET statement_timeout = '3000'; SELECT 'DALTON_DRAIN_ACTIVE' FROM dalton_backend_drain WHERE target = '${safe_target}' AND draining = TRUE AND drain_id = '${safe_id}' LIMIT 1;"
  set +e
  out="$(compose_cmd_timeout "$timeout_s" exec -T postgres psql -U "${MIG_DB_USER:-postgres}" -d "${MIG_DB_NAME:-postgres}" -v ON_ERROR_STOP=1 -Atc "$sql" 2>/dev/null)"
  rc=$?
  set -e
  [[ "$rc" -eq 0 ]] && grep -qx 'DALTON_DRAIN_ACTIVE' <<<"$out"
}

mark_backend_drain_restarting() {
  if [[ "${BACKEND_DRAIN_STARTED:-0}" != "1" ]]; then
    return 0
  fi
  local deadline_mono="${1:-}" now_mono=0 rem=0 pg_t=4 cli_t=4
  local target="" safe_id="" where_clause="" sql="" out="" rc=0
  if [[ -n "$deadline_mono" ]]; then
    now_mono="$(drain_monotonic_now_s)"
    rem=$((deadline_mono - now_mono))
    if [[ "$rem" -gt 0 && "$rem" -lt "$pg_t" ]]; then
      pg_t="$rem"
    fi
  fi
  target="$(sanitize_drain_token "${BACKEND_DRAIN_TARGET:-default}" "default")"
  safe_id="$(sanitize_drain_token "${BACKEND_DRAIN_ID:-}" "")"
  where_clause="target = '${target}' AND draining = TRUE"
  if [[ -n "$safe_id" ]]; then
    where_clause="${where_clause} AND (drain_id IS NULL OR drain_id = '${safe_id}')"
  fi
  sql="BEGIN; SET LOCAL statement_timeout = '3000'; SET LOCAL lock_timeout = '2000'; SELECT pg_advisory_xact_lock(hashtext('dalton_backend_drain:${target}')); UPDATE dalton_backend_drain SET phase = 'restarting', heartbeat_at = NOW(), updated_at = NOW() WHERE ${where_clause}; COMMIT; SELECT 'DALTON_DRAIN_RESTARTING';"
  set +e
  out="$(compose_cmd_timeout "$pg_t" exec -T postgres psql -U "${MIG_DB_USER:-postgres}" -d "${MIG_DB_NAME:-postgres}" -v ON_ERROR_STOP=1 -Atc "$sql" 2>&1)"
  rc=$?
  set -e
  if [[ "$rc" -eq 0 ]] && grep -qx 'DALTON_DRAIN_RESTARTING' <<<"$out"; then
    return 0
  fi
  if [[ -n "$deadline_mono" ]]; then
    now_mono="$(drain_monotonic_now_s)"
    rem=$((deadline_mono - now_mono))
    if [[ "$rem" -gt 0 && "$rem" -lt "$cli_t" ]]; then
      cli_t="$rem"
    fi
  fi
  local cli_inner_t=$((cli_t > 1 ? cli_t - 1 : 1))
  local -a cli_args=(mark-restarting --target "$target" --timeout-seconds "$cli_inner_t")
  if [[ -n "$safe_id" ]]; then
    cli_args+=(--drain-id "$safe_id")
  fi
  set +e
  out="$(compose_cmd_timeout "$cli_t" exec -T backend /app/.venv/bin/python -m src.server.ops.drain "${cli_args[@]}" 2>&1)"
  rc=$?
  set -e
  if [[ "$rc" -ne 0 && "$rc" -ne 3 ]]; then
    warn "Could not mark backend drain phase=restarting (exit ${rc}: ${out:-no output})."
  fi
  return 0
}

stop_backend_drain_if_started() {
  if [[ "${BACKEND_DRAIN_STARTED:-0}" != "1" ]]; then
    return 0
  fi
  local target="" safe_id="" attempt=1 pg_out="" pg_rc=0 stop_out="" stop_rc=0
  target="$(sanitize_drain_token "${BACKEND_DRAIN_TARGET:-default}" "default")"
  safe_id="$(sanitize_drain_token "${BACKEND_DRAIN_ID:-}" "")"
  local -a cli_args=(stop --target "$target" --timeout-seconds 8)
  if [[ -n "$safe_id" ]]; then
    cli_args+=(--drain-id "$safe_id")
  fi

  while [[ "$attempt" -le 3 ]]; do
    pg_rc=0
    set +e
    pg_out="$(stop_backend_drain_via_postgres "$target" "$safe_id" 10)"
    pg_rc=$?
    set -e
    if [[ "$pg_rc" -eq 0 ]]; then
      BACKEND_DRAIN_STARTED=0
      ok "Backend drain mode cleared (target=${target}, drain_id=${safe_id:-none}, via=postgres)."
      return 0
    fi
    stop_rc=0
    set +e
    stop_out="$(compose_cmd_timeout 10 exec -T backend /app/.venv/bin/python -m src.server.ops.drain "${cli_args[@]}" 2>&1)"
    stop_rc=$?
    set -e
    if [[ "$stop_rc" -eq 0 ]] && grep -q '"draining"' <<<"$stop_out"; then
      BACKEND_DRAIN_STARTED=0
      ok "Backend drain mode cleared (target=${target}, drain_id=${safe_id:-none}, via=backend_cli)."
      return 0
    fi
    if [[ "$stop_rc" -eq 3 ]]; then
      BACKEND_DRAIN_STARTED=0
      return 0
    fi
    warn "Backend drain stop attempt ${attempt}/3 failed (pg_rc=${pg_rc}: ${pg_out:-none}; cli_rc=${stop_rc}: ${stop_out:-none})."
    if [[ "$attempt" -lt 3 ]]; then
      sleep 1
    fi
    attempt=$((attempt + 1))
  done
  err "Could not clear backend drain mode after 3 attempts (target=${target}, drain_id=${safe_id:-none}); clear manually in postgres: UPDATE dalton_backend_drain SET draining = FALSE, drain_id = NULL, phase = 'draining', updated_at = NOW() WHERE target = '${target}';"
  return 1
}

fallback_readonly_drain_wait() {
  local deadline_mono="$1" poll_s="$2" deadline_min="$3"
  local sql="" out="" rc=0 now_mono=0 wall_rem=0 cmd_timeout=15 sleep_s=0 line=""
  local last_counts="unknown" last_items="" cur_items="" counts_line=""
  local _tag="" conv="0" sub="0" claimed="0" running="0" outbox_n="0" total="0"
  sql="SET statement_timeout = '8000'; SELECT 'COUNTS|' || (SELECT count(*) FROM conversation_threads ct WHERE ct.current_status = 'in_progress' AND NOT (ct.updated_at < NOW() - INTERVAL '15 minutes' AND EXISTS (SELECT 1 FROM automation_executions ae WHERE ae.conversation_thread_id = ct.conversation_thread_id) AND NOT EXISTS (SELECT 1 FROM automation_executions ae WHERE ae.conversation_thread_id = ct.conversation_thread_id AND ae.status NOT IN ('completed', 'failed', 'skipped', 'cancelled', 'timeout')) AND NOT EXISTS (SELECT 1 FROM conversation_responses cr WHERE cr.conversation_thread_id = ct.conversation_thread_id AND cr.status = 'in_progress'))) || '|' || (SELECT count(*) FROM subagent_runs WHERE status = 'in_progress') || '|' || (SELECT count(*) FROM automation_executions WHERE status = 'pending') || '|' || (SELECT count(*) FROM automation_executions WHERE status = 'running') || '|' || (SELECT count(*) FROM hook_outbox WHERE hook_type IN ('wakeup','market_target') AND status = 'claimed' AND lease_expires_at > NOW()) UNION ALL SELECT 'ITEM|conversation|' || replace(COALESCE(NULLIF(u.name,''),NULLIF(u.email,''),ct.user_id,w.user_id,'unknown'),'|','/') || '|' || replace(COALESCE(NULLIF(ct.title,''),'(untitled)'),'|','/') || '|' || COALESCE(to_char(ct.updated_at AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),'unknown') FROM conversation_threads ct LEFT JOIN workspaces w ON w.workspace_id = ct.workspace_id LEFT JOIN users u ON u.user_id = COALESCE(ct.user_id, w.user_id) WHERE ct.current_status = 'in_progress' UNION ALL SELECT 'ITEM|subagent|' || replace(COALESCE(NULLIF(u.name,''),NULLIF(u.email,''),ct.user_id,w.user_id,'unknown'),'|','/') || '|' || replace(COALESCE(NULLIF(st.description,''),NULLIF(ct.title,''),sr.task_id),'|','/') || '|' || COALESCE(to_char(sr.started_at AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),'unknown') FROM subagent_runs sr LEFT JOIN subagent_tasks st ON st.thread_id = sr.thread_id AND st.task_id = sr.task_id LEFT JOIN conversation_threads ct ON ct.conversation_thread_id = sr.thread_id LEFT JOIN workspaces w ON w.workspace_id = ct.workspace_id LEFT JOIN users u ON u.user_id = COALESCE(ct.user_id, w.user_id) WHERE sr.status = 'in_progress' UNION ALL SELECT 'ITEM|automation:' || ae.status || '|' || replace(COALESCE(NULLIF(u.name,''),NULLIF(u.email,''),a.user_id,'unknown'),'|','/') || '|' || replace(COALESCE(NULLIF(a.name,''),ae.automation_id::text),'|','/') || '|' || COALESCE(to_char(COALESCE(ae.started_at,ae.created_at) AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),'unknown') FROM automation_executions ae JOIN automations a ON a.automation_id = ae.automation_id LEFT JOIN users u ON u.user_id = a.user_id WHERE ae.status IN ('pending','running') UNION ALL SELECT 'ITEM|outbox:' || COALESCE(o.hook_type,'notification') || '|' || replace(COALESCE(NULLIF(u.name,''),NULLIF(u.email,''),ct.user_id,w.user_id,o.payload->>'user_id','unknown'),'|','/') || '|' || replace(COALESCE(NULLIF(ct.title,''),o.hook_type,'(untitled)'),'|','/') || '|' || COALESCE(to_char(o.created_at AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),'unknown') FROM hook_outbox o LEFT JOIN conversation_threads ct ON ct.conversation_thread_id = o.conversation_thread_id LEFT JOIN workspaces w ON w.workspace_id = ct.workspace_id LEFT JOIN users u ON u.user_id = COALESCE(ct.user_id, w.user_id) WHERE o.hook_type IN ('wakeup','market_target') AND o.status = 'claimed' AND o.lease_expires_at > NOW();"

  while true; do
    now_mono="$(drain_monotonic_now_s)"
    wall_rem=$((deadline_mono - now_mono))
    if [[ "$wall_rem" -le 0 ]]; then
      warn "Backend drain deadline reached (${deadline_min}m, fallback readonly mode) with work remaining (${last_counts}); proceeding with upgrade."
      print_interrupted_upgrade_items "$last_items"
      return 0
    fi
    cmd_timeout=15
    if [[ "$wall_rem" -lt "$cmd_timeout" ]]; then
      cmd_timeout="$wall_rem"
    fi
    set +e
    out="$(compose_cmd_timeout "$cmd_timeout" exec -T postgres psql -U "${MIG_DB_USER:-postgres}" -d "${MIG_DB_NAME:-postgres}" -v ON_ERROR_STOP=1 -At -c "$sql" 2>/dev/null)"
    rc=$?
    set -e
    counts_line=""
    cur_items=""
    if [[ "$rc" -eq 0 && -n "$out" ]]; then
      while IFS= read -r line; do
        case "$line" in
          COUNTS\|*) counts_line="$line" ;;
          ITEM\|*) cur_items="${cur_items:+${cur_items}$'\n'}${line}" ;;
        esac
      done <<<"$out"
      if [[ -n "$counts_line" && "$counts_line" =~ ^COUNTS\|[0-9]+\|[0-9]+\|[0-9]+\|[0-9]+\|[0-9]+$ ]]; then
        IFS='|' read -r _tag conv sub claimed running outbox_n <<<"$counts_line"
        total=$((conv + sub + claimed + running + outbox_n))
        last_counts="conversations=${conv}, subagents=${sub}, claimed_automations=${claimed}, running_automations=${running}, outbox_notifications=${outbox_n}"
        last_items="$cur_items"
        if [[ "$total" -eq 0 ]]; then
          ok "Backend fallback idle (${last_counts}); proceeding to stop services."
          return 0
        fi
      else
        local last_raw=""
        last_raw="$(printf '%s\n' "$out" | tail -1)"
        if [[ "$last_raw" =~ ^[0-9]+\|[0-9]+\|[0-9]+\|[0-9]+$ ]]; then
          IFS='|' read -r conv sub claimed running <<<"$last_raw"
          total=$((conv + sub + claimed + running))
          last_counts="conversations=${conv}, subagents=${sub}, claimed_automations=${claimed}, running_automations=${running}"
          last_items="$cur_items"
          if [[ "$total" -eq 0 ]]; then
            ok "Backend fallback idle (${last_counts}); proceeding to stop services."
            return 0
          fi
        elif [[ "$last_raw" =~ ^[0-9]+$ ]]; then
          total="$last_raw"
          last_counts="busy_total=${total}"
          last_items="$cur_items"
          if [[ "$total" -eq 0 ]]; then
            ok "Backend fallback idle (${last_counts}); proceeding to stop services."
            return 0
          fi
        else
          warn "Backend fallback readonly idle query returned invalid output; treating as busy until deadline."
        fi
      fi
    else
      warn "Backend fallback readonly idle query failed (rc=${rc}); treating as busy until deadline."
    fi

    now_mono="$(drain_monotonic_now_s)"
    wall_rem=$((deadline_mono - now_mono))
    if [[ "$wall_rem" -le 0 ]]; then
      warn "Backend drain deadline reached (${deadline_min}m, fallback readonly mode) with work remaining (${last_counts}); proceeding with upgrade."
      print_interrupted_upgrade_items "$last_items"
      return 0
    fi
    info "Waiting for backend idle (fallback readonly): ${last_counts} (remaining=${wall_rem}s)"
    sleep_s="$poll_s"
    if [[ "$sleep_s" -gt "$wall_rem" ]]; then
      sleep_s="$wall_rem"
    fi
    if [[ "$sleep_s" -gt 0 ]]; then
      sleep "$sleep_s"
    fi
  done
}

print_interrupted_upgrade_items() {
  local item_lines="${1:-}" line="" _tag="" _ikind="" _iuser="" _ititle="" _istart=""
  [[ -n "$item_lines" ]] || return 0
  while IFS= read -r line; do
    [[ -n "$line" ]] || continue
    IFS='|' read -r _tag _ikind _iuser _ititle _istart <<<"$line"
    warn "  interrupted [${_ikind}] user=${_iuser} title=${_ititle} started_at=${_istart}"
  done <<<"$item_lines"
}

drain_backend_before_stop() {
  local running_svcs="" ps_rc=1 ps_attempt=1
  while [[ "$ps_attempt" -le 3 ]]; do
    ps_rc=0
    set +e
    running_svcs="$(compose_cmd_timeout 10 ps --status running --services 2>/dev/null)"
    ps_rc=$?
    set -e
    if [[ "$ps_rc" -eq 0 ]]; then
      break
    fi
    warn "Failed to query running services before drain (attempt ${ps_attempt}/3, exit ${ps_rc})."
    if [[ "$ps_attempt" -lt 3 ]]; then
      sleep 1
    fi
    ps_attempt=$((ps_attempt + 1))
  done
  if [[ "$ps_rc" -ne 0 ]]; then
    err "Could not confirm whether backend is running after 3 attempts (last exit ${ps_rc}); aborting upgrade."
    return 1
  fi
  if ! grep -qx "backend" <<<"$running_svcs"; then
    return 0
  fi

  local deadline_min="${DALTON_DRAIN_DEADLINE_MIN:-15}"
  local poll_s="${DALTON_DRAIN_POLL_S:-30}"
  if [[ ! "$deadline_min" =~ ^[1-9][0-9]*$ ]]; then
    warn "Invalid DALTON_DRAIN_DEADLINE_MIN='${deadline_min}'; falling back to 15m."
    deadline_min=15
  fi
  if [[ ! "$poll_s" =~ ^[1-9][0-9]*$ ]]; then
    warn "Invalid DALTON_DRAIN_POLL_S='${poll_s}'; falling back to 30s."
    poll_s=30
  fi
  local hb_ttl=$((poll_s * 3))
  if [[ "$hb_ttl" -lt 120 ]]; then
    hb_ttl=120
  fi

  local target=""
  target="$(sanitize_drain_token "${BACKEND_DRAIN_TARGET:-default}" "default")"
  # Arm drain_id and cleanup flag BEFORE issuing `drain start` so timeout/signal
  # after a committed write still runs id-scoped cleanup on exit.
  BACKEND_DRAIN_ID="upgrade-$(date -u +%Y%m%dT%H%M%SZ)-$$"
  BACKEND_DRAIN_STARTED=1

  local start_mono=0 now_mono=0 deadline_mono=0 wall_rem=0 cmd_timeout=15
  start_mono="$(drain_monotonic_now_s)"
  deadline_mono=$((start_mono + deadline_min * 60))

  local start_out="" start_rc=0 start_attempt=1 start_ok=0
  while [[ "$start_attempt" -le 3 ]]; do
    now_mono="$(drain_monotonic_now_s)"
    wall_rem=$((deadline_mono - now_mono))
    if [[ "$wall_rem" -le 0 ]]; then
      break
    fi
    cmd_timeout=15
    if [[ "$wall_rem" -lt "$cmd_timeout" ]]; then
      cmd_timeout="$wall_rem"
    fi
    start_rc=0
    set +e
    start_out="$(compose_cmd_timeout "$cmd_timeout" exec -T backend /app/.venv/bin/python -m src.server.ops.drain start --target "$target" --deadline-minutes "$deadline_min" --heartbeat-ttl-seconds "$hb_ttl" --drain-id "$BACKEND_DRAIN_ID" --reason "standalone upgrade" --initiator "upgrade.sh" --timeout-seconds "$cmd_timeout" 2>&1)"
    start_rc=$?
    set -e
    if [[ "$start_rc" -eq 0 ]]; then
      start_ok=1
      info "Backend drain mode started (target=${target}, drain_id=${BACKEND_DRAIN_ID}, deadline=${deadline_min}m, poll=${poll_s}s, hb_ttl=${hb_ttl}s)..."
      break
    elif [[ "$start_rc" -eq 3 ]] || grep -q "No module named" <<<"$start_out"; then
      BACKEND_DRAIN_STARTED=0
      warn "Backend drain table/module not yet available on running container; falling back to bounded readonly idle wait."
      fallback_readonly_drain_wait "$deadline_mono" "$poll_s" "$deadline_min"
      return 0
    fi
    if drain_id_is_active_in_postgres "$target" "$BACKEND_DRAIN_ID" 4; then
      start_ok=1
      info "Backend drain confirmed active in postgres after start rc=${start_rc} (target=${target}, drain_id=${BACKEND_DRAIN_ID})."
      break
    fi
    warn "Backend drain start attempt ${start_attempt}/3 failed (exit ${start_rc}: ${start_out:-no output})."
    if [[ "$start_attempt" -lt 3 ]]; then
      sleep 1
    fi
    start_attempt=$((start_attempt + 1))
  done

  if [[ "$start_ok" -ne 1 ]]; then
    err "Failed to start backend drain mode after retries; aborting upgrade before stopping services."
    stop_backend_drain_if_started || true
    return 1
  fi

  local py_bin=""
  if command -v python3 >/dev/null 2>&1; then
    py_bin="python3"
  elif command -v python >/dev/null 2>&1; then
    py_bin="python"
  else
    warn "No host python found to parse backend drain status; falling back to bounded readonly idle wait."
    fallback_readonly_drain_wait "$deadline_mono" "$poll_s" "$deadline_min"
    mark_backend_drain_restarting "$deadline_mono"
    return 0
  fi

  local status_out="" status_rc=0 parsed="" parse_rc=0
  local summary_line="" item_lines="" last_summary="" last_items="" line=""
  local _tag="" idle="0" expired="0" draining="0" rem="-1"
  local conv="0" sub="0" claimed_auto="0" run_auto="0" due_auto="0" parked_auto="0" pend_auto="0" outbox_notif="0"
  local display_rem=0 sleep_s=0 marked_restarting=0 before_mark=0 mark_elapsed=0

  while true; do
    now_mono="$(drain_monotonic_now_s)"
    wall_rem=$((deadline_mono - now_mono))
    if [[ "$wall_rem" -le 0 ]]; then
      if [[ -n "$last_summary" ]]; then
        IFS='|' read -r _tag idle expired draining rem conv sub claimed_auto run_auto due_auto parked_auto pend_auto outbox_notif <<<"$last_summary"
        warn "Backend drain deadline reached (${deadline_min}m) with in-progress work remaining (conversations=${conv}, subagents=${sub}, claimed_automations=${claimed_auto}, running_automations=${run_auto}, outbox_notifications=${outbox_notif}, due_automations=${due_auto}, parked_automations=${parked_auto}, pending_automations=${pend_auto}); proceeding with upgrade."
        print_interrupted_upgrade_items "$last_items"
      else
        warn "Backend drain deadline reached (${deadline_min}m) with status unreadable; proceeding with upgrade."
      fi
      if [[ "$marked_restarting" != "1" ]]; then
        mark_backend_drain_restarting "$deadline_mono"
        marked_restarting=1
      fi
      return 0
    fi

    cmd_timeout=15
    if [[ "$wall_rem" -lt "$cmd_timeout" ]]; then
      cmd_timeout="$wall_rem"
    fi

    status_rc=0
    set +e
    status_out="$(compose_cmd_timeout "$cmd_timeout" exec -T backend /app/.venv/bin/python -m src.server.ops.drain status --target "$target" --heartbeat-drain-id "$BACKEND_DRAIN_ID" --timeout-seconds "$cmd_timeout" 2>/dev/null)"
    status_rc=$?
    set -e
    parse_rc=1
    parsed=""
    if [[ "$status_rc" -eq 0 && -n "$status_out" ]]; then
      set +e
      parsed="$(printf '%s' "$status_out" | "$py_bin" -B -c '
import json, sys
try:
    data = json.loads(sys.stdin.read())
except Exception:
    sys.exit(1)
if not isinstance(data, dict):
    sys.exit(1)
req = ("in_progress_conversations", "in_progress_subagents", "running_automations", "pending_automations")
if not all(k in data for k in req):
    sys.exit(1)
conv = int(data["in_progress_conversations"])
sub = int(data["in_progress_subagents"])
claimed_auto = int(data.get("claimed_pending_automations") or 0)
run_auto = int(data["running_automations"])
active_auto = int(data["active_automations"]) if "active_automations" in data else (claimed_auto + run_auto)
due_auto = int(data.get("due_automations") or 0)
parked_auto = int(data.get("parked_automations") or 0)
pend_auto = int(data["pending_automations"])
outbox_notif = int(data.get("in_progress_outbox_notifications") or 0)
idle = 1 if (conv == 0 and sub == 0 and active_auto == 0 and outbox_notif == 0) else 0
expired = 1 if data.get("expired") else 0
draining = 1 if data.get("draining") else 0
rem_raw = data.get("remaining_seconds")
rem = int(rem_raw) if isinstance(rem_raw, (int, float)) and not isinstance(rem_raw, bool) else -1
print(f"SUMMARY|{idle}|{expired}|{draining}|{rem}|{conv}|{sub}|{claimed_auto}|{run_auto}|{due_auto}|{parked_auto}|{pend_auto}|{outbox_notif}")
def clean(val):
    return str(val if val is not None else "").replace("|", "/").replace("\n", " ").replace("\r", " ").strip()
for item in data.get("in_progress_items") or []:
    if isinstance(item, dict):
        kind = clean(item.get("kind") or "work")
        status = clean(item.get("status") or "")
        if kind == "automation" and status:
            kind = f"{kind}:{status}"
        user = clean(item.get("user") or "unknown")
        title = clean(item.get("title") or "(untitled)")
        started = clean(item.get("started_at") or "unknown")
        print(f"ITEM|{kind}|{user}|{title}|{started}")
' 2>/dev/null)"
      parse_rc=$?
      set -e
    fi

    if [[ "$status_rc" -ne 0 || "$parse_rc" -ne 0 || -z "$parsed" ]]; then
      now_mono="$(drain_monotonic_now_s)"
      wall_rem=$((deadline_mono - now_mono))
      warn "Backend drain status unavailable or invalid (status_rc=${status_rc}, parse_rc=${parse_rc}); treating as busy (remaining=${wall_rem}s)."
      if [[ "$wall_rem" -le 0 ]]; then
        if [[ -n "$last_summary" ]]; then
          IFS='|' read -r _tag idle expired draining rem conv sub claimed_auto run_auto due_auto parked_auto pend_auto outbox_notif <<<"$last_summary"
          warn "Backend drain deadline reached (${deadline_min}m) with status unreadable on final check (last known: conversations=${conv}, subagents=${sub}, claimed_automations=${claimed_auto}, running_automations=${run_auto}, outbox_notifications=${outbox_notif}, pending_automations=${pend_auto}); proceeding with upgrade."
          print_interrupted_upgrade_items "$last_items"
        else
          warn "Backend drain deadline reached (${deadline_min}m) with status unreadable; proceeding with upgrade."
        fi
        if [[ "$marked_restarting" != "1" ]]; then
          mark_backend_drain_restarting "$deadline_mono"
          marked_restarting=1
        fi
        return 0
      fi
      sleep_s="$poll_s"
      if [[ "$sleep_s" -gt "$wall_rem" ]]; then
        sleep_s="$wall_rem"
      fi
      if [[ "$marked_restarting" != "1" && "$wall_rem" -le "$poll_s" ]]; then
        mark_backend_drain_restarting "$deadline_mono"
        marked_restarting=1
        now_mono="$(drain_monotonic_now_s)"
        wall_rem=$((deadline_mono - now_mono))
        if [[ "$wall_rem" -le 0 ]]; then
          sleep_s=0
        elif [[ "$sleep_s" -gt "$wall_rem" ]]; then
          sleep_s="$wall_rem"
        fi
      fi
      if [[ "$sleep_s" -gt 0 ]]; then
        sleep "$sleep_s"
      fi
      continue
    fi

    summary_line=""
    item_lines=""
    while IFS= read -r line; do
      case "$line" in
        SUMMARY\|*) summary_line="$line" ;;
        ITEM\|*) item_lines="${item_lines:+${item_lines}$'\n'}${line}" ;;
      esac
    done <<<"$parsed"
    last_summary="$summary_line"
    last_items="$item_lines"

    IFS='|' read -r _tag idle expired draining rem conv sub claimed_auto run_auto due_auto parked_auto pend_auto outbox_notif <<<"$summary_line"
    if [[ "$idle" == "1" ]]; then
      ok "Backend drain idle (conversations=0, subagents=0, claimed_automations=0, running_automations=0, outbox_notifications=0, due_automations=${due_auto}, parked_automations=${parked_auto}, pending_automations=${pend_auto}); proceeding to stop services."
      if [[ "$marked_restarting" != "1" ]]; then
        mark_backend_drain_restarting "$deadline_mono"
        marked_restarting=1
      fi
      return 0
    fi

    now_mono="$(drain_monotonic_now_s)"
    wall_rem=$((deadline_mono - now_mono))
    if [[ "$expired" == "1" || ( "$rem" -ge 0 && "$rem" -le 0 ) || "$wall_rem" -le 0 ]]; then
      warn "Backend drain deadline reached (${deadline_min}m) with in-progress work remaining (conversations=${conv}, subagents=${sub}, claimed_automations=${claimed_auto}, running_automations=${run_auto}, outbox_notifications=${outbox_notif}, due_automations=${due_auto}, parked_automations=${parked_auto}, pending_automations=${pend_auto}); proceeding with upgrade."
      print_interrupted_upgrade_items "$item_lines"
      if [[ "$marked_restarting" != "1" ]]; then
        mark_backend_drain_restarting "$deadline_mono"
        marked_restarting=1
      fi
      return 0
    fi

    display_rem="$wall_rem"
    if [[ "$rem" -gt 0 && "$rem" -lt "$display_rem" ]]; then
      display_rem="$rem"
    fi
    info "Draining backend: conversations=${conv} subagents=${sub} claimed_automations=${claimed_auto} running_automations=${run_auto} outbox_notifications=${outbox_notif} due_automations=${due_auto} parked_automations=${parked_auto} pending_automations=${pend_auto} (remaining=${display_rem}s)"
    sleep_s="$poll_s"
    if [[ "$sleep_s" -gt "$display_rem" ]]; then
      sleep_s="$display_rem"
    fi
    if [[ "$marked_restarting" != "1" && "$display_rem" -le "$poll_s" ]]; then
      before_mark="$now_mono"
      mark_backend_drain_restarting "$deadline_mono"
      marked_restarting=1
      now_mono="$(drain_monotonic_now_s)"
      wall_rem=$((deadline_mono - now_mono))
      mark_elapsed=$((now_mono - before_mark))
      if [[ "$mark_elapsed" -gt 0 ]]; then
        sleep_s=$((sleep_s - mark_elapsed))
      fi
      if [[ "$wall_rem" -le 0 ]]; then
        sleep_s=0
      elif [[ "$sleep_s" -gt "$wall_rem" ]]; then
        sleep_s="$wall_rem"
      fi
    fi
    if [[ "$sleep_s" -gt 0 ]]; then
      sleep "$sleep_s"
    fi
  done
}

if ! drain_backend_before_stop; then
  exit 1
fi

info "Stopping application services before database migrations (prevents lock contention on hot tables)..."
if [[ -z "$CONFIG_SERVICES_LIST" ]]; then
  CONFIG_SERVICES_LIST="$(compose_cmd config --services 2>/dev/null || true)"
fi
STOP_BEFORE_MIGRATE_SERVICES=()
for candidate_svc in channel-gateway backend crawler; do
  if grep -qx "$candidate_svc" <<<"$CONFIG_SERVICES_LIST"; then
    STOP_BEFORE_MIGRATE_SERVICES+=("$candidate_svc")
  fi
done
if [[ "${#STOP_BEFORE_MIGRATE_SERVICES[@]}" -eq 0 ]]; then
  STOP_BEFORE_MIGRATE_SERVICES=(backend crawler)
fi
compose_cmd stop "${STOP_BEFORE_MIGRATE_SERVICES[@]}"
STOPPED_SERVICES=("${STOP_BEFORE_MIGRATE_SERVICES[@]}")
ok "Stopped services before migrate: ${STOPPED_SERVICES[*]}."

MIGRATE_DRAIN_TIMEOUT_S="${DALTON_MIGRATE_DRAIN_TIMEOUT_S:-30}"
if [[ ! "$MIGRATE_DRAIN_TIMEOUT_S" =~ ^[0-9]+$ || "$MIGRATE_DRAIN_TIMEOUT_S" -lt 1 ]]; then
  MIGRATE_DRAIN_TIMEOUT_S=30
fi
MIGRATE_DRAIN_EXEC_TIMEOUT_S="${DALTON_MIGRATE_DRAIN_EXEC_TIMEOUT_S:-10}"
if [[ ! "$MIGRATE_DRAIN_EXEC_TIMEOUT_S" =~ ^[0-9]+$ || "$MIGRATE_DRAIN_EXEC_TIMEOUT_S" -lt 1 ]]; then
  MIGRATE_DRAIN_EXEC_TIMEOUT_S=10
fi
info "Waiting up to ${MIGRATE_DRAIN_TIMEOUT_S}s (wall-clock total) for database connections to drain (per-query cap ${MIGRATE_DRAIN_EXEC_TIMEOUT_S}s)..."
db_drained=0
active_conns=""
drain_start_ts="$(date +%s)"
drain_deadline=$((drain_start_ts + MIGRATE_DRAIN_TIMEOUT_S))
while true; do
  now_ts="$(date +%s)"
  remaining=$((drain_deadline - now_ts))
  if [[ "$remaining" -le 0 ]]; then
    break
  fi
  q_timeout="$MIGRATE_DRAIN_EXEC_TIMEOUT_S"
  if [[ "$remaining" -lt "$q_timeout" ]]; then
    q_timeout="$remaining"
  fi
  active_conns="$(compose_cmd_timeout "$q_timeout" exec -T postgres psql -U "$MIG_DB_USER" -d "$MIG_DB_NAME" -v ON_ERROR_STOP=1 -Atqc "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() AND state IS NOT NULL AND state <> 'idle';" 2>/dev/null | tr -d '[:space:]' || true)"
  if [[ "$active_conns" == "0" ]]; then
    db_drained=1
    break
  fi
  if [[ ! "$active_conns" =~ ^[0-9]+$ ]]; then
    # The count could not be read as a non-negative integer; stop waiting immediately.
    break
  fi
  now_ts="$(date +%s)"
  if [[ "$now_ts" -ge "$drain_deadline" ]]; then
    break
  fi
  sleep 1
done
if [[ "$db_drained" -eq 1 ]]; then
  ok "Database connections drained cleanly."
else
  err "Could not confirm database connections drained to 0 (last count=${active_conns:-unreadable}); aborting before migrate and restoring previous services..."
  recover_previous_services_after_abort "before" || true
  exit 1
fi

info "Running new version database migrations..."
NEW_UPSTREAM_HEAD="$(resolve_alembic_head "${WORK_DIR}/migrations/versions" || true)"
NEW_DALTON_HEAD="$(resolve_alembic_head "${WORK_DIR}/src/dalton/migrations/versions" || true)"
PRE_MIGRATE_OK=0
if pre_vers="$(read_alembic_versions)"; then
  IFS=$'\t' read -r PRE_MIGRATE_UP PRE_MIGRATE_DA <<< "$pre_vers"
  PRE_MIGRATE_OK=1
else
  warn "Could not read Alembic schema versions before running migrate."
fi

set +e
compose_cmd run --rm migrate
MIGRATE_RC=$?
set -e

POST_MIGRATE_OK=0
if post_vers="$(read_alembic_versions)"; then
  IFS=$'\t' read -r POST_MIGRATE_UP POST_MIGRATE_DA <<< "$post_vers"
  POST_MIGRATE_OK=1
else
  warn "Could not read Alembic schema versions after running migrate."
fi

# Determine migration state once `migrate` has been invoked:
# - If both pre/post versions read cleanly and either changed -> "migrated".
# - Otherwise (unreadable OR unchanged — partial DDL e.g. autocommit_block may
#   have committed before version_num advanced) -> "unknown" (require manual check).
if [[ "$PRE_MIGRATE_OK" -eq 1 && "$POST_MIGRATE_OK" -eq 1 && ( "$POST_MIGRATE_UP" != "$PRE_MIGRATE_UP" || "$POST_MIGRATE_DA" != "$PRE_MIGRATE_DA" ) ]]; then
  MIGRATION_STATE="migrated"
else
  MIGRATION_STATE="unknown"
fi

if [[ "$MIGRATE_RC" -ne 0 ]]; then
  err "Database migrations failed (exit ${MIGRATE_RC})."
  # Safe automatic recovery (§6.3, R7 Decision #5): ONLY when ALL hold:
  #   1) pre & post Alembic versions read cleanly and stayed identical;
  #   2) upstream was ALREADY at the new release's upstream head (no upstream migrations ran);
  #   3) pre-upgrade Dalton version was EXACTLY d046 AND new release Dalton head is d049
  #      (confirming ONLY pure-transactional d049 was attempted and rolled back cleanly).
  # All other cases (e.g. upgrading from <= d044 with autocommit_block migrations) stay
  # MIGRATION_STATE="unknown" and require manual inspection / backup restore.
  if [[ "$PRE_MIGRATE_OK" -eq 1 && "$POST_MIGRATE_OK" -eq 1 \
        && "$POST_MIGRATE_UP" == "$PRE_MIGRATE_UP" \
        && "$POST_MIGRATE_DA" == "$PRE_MIGRATE_DA" \
        && -n "$NEW_UPSTREAM_HEAD" \
        && "$PRE_MIGRATE_UP" == "$NEW_UPSTREAM_HEAD" \
        && "$PRE_MIGRATE_DA" == "d046" \
        && "$NEW_DALTON_HEAD" == "d049" ]]; then
    warn "Alembic versions unchanged (upstream at head ${NEW_UPSTREAM_HEAD}, Dalton d046 -> d049 only); automatically restoring pre-upgrade files, image tags, and services..."
    recover_previous_services_after_abort "rolled_back" || true
  fi
  exit "$MIGRATE_RC"
fi
compose_cmd run --rm minio-init
ok "Database migrations and bucket check succeeded."

info "Performing rolling replacement of backend, crawler, and edge..."
compose_cmd up -d --no-deps --force-recreate backend

info "Waiting for new backend container to pass /health..."
backend_healthy=0
for _ in $(seq 1 60); do
  if compose_cmd exec -T backend curl -sf http://127.0.0.1:8000/health >/dev/null 2>&1; then
    backend_healthy=1
    break
  fi
  sleep 2
done
if [[ "$backend_healthy" -ne 1 ]]; then
  err "New backend failed /health check within 120s."
  exit 1
fi
ok "New backend is healthy."
stop_backend_drain_if_started

compose_cmd up -d --no-deps --force-recreate crawler
compose_cmd up -d --no-deps --force-recreate edge
ok "Replaced crawler and edge containers."

# Converge all services (picks up infrastructure image bumps or newly added services)
info "Running plain 'docker compose up -d' to converge all services..."
compose_cmd up -d
ok "All services converged."

# Post-upgrade application service /health verification (crawler + configured channel-gateway / research-host)
POST_UPGRADE_HEALTH_SERVICES=(crawler)
if grep -qx "channel-gateway" <<<"$CONFIG_SERVICES_LIST"; then
  POST_UPGRADE_HEALTH_SERVICES+=(channel-gateway)
fi
if grep -qx "research-host" <<<"$CONFIG_SERVICES_LIST"; then
  POST_UPGRADE_HEALTH_SERVICES+=(research-host)
fi
POST_UPGRADE_HEALTH_RETRIES="${DALTON_POST_UPGRADE_HEALTH_RETRIES:-30}"
POST_UPGRADE_HEALTH_SLEEP_S="${DALTON_POST_UPGRADE_HEALTH_SLEEP_S:-2}"
if [[ ! "$POST_UPGRADE_HEALTH_RETRIES" =~ ^[0-9]+$ || "$POST_UPGRADE_HEALTH_RETRIES" -lt 1 ]]; then
  POST_UPGRADE_HEALTH_RETRIES=30
fi
if [[ ! "$POST_UPGRADE_HEALTH_SLEEP_S" =~ ^[0-9]+$ ]]; then
  POST_UPGRADE_HEALTH_SLEEP_S=2
fi
info "Verifying upgraded services (${POST_UPGRADE_HEALTH_SERVICES[*]}) are running and pass /health..."
if ! wait_services_healthy "$POST_UPGRADE_HEALTH_RETRIES" "$POST_UPGRADE_HEALTH_SLEEP_S" "${POST_UPGRADE_HEALTH_SERVICES[@]}"; then
  err "Upgraded services failed post-upgrade /health check (unhealthy/not running: ${LAST_UNHEALTHY_SERVICES:-unknown})."
  exit 1
fi
ok "Upgraded services (${POST_UPGRADE_HEALTH_SERVICES[*]}) are healthy."

# Post-upgrade health & schema verification (strictly from .env, same DB_NAME as migrate)
DB_USER="$(read_env_file_var "$ENV_FILE" "DB_USER" "postgres")"
DB_NAME="$(read_env_file_var "$ENV_FILE" "DB_NAME" "postgres")"
DOMAIN="$(read_env_file_var "$ENV_FILE" "DOMAIN" "localhost")"
TLS_MODE="$(read_env_file_var "$ENV_FILE" "DALTON_TLS_MODE" "loopback")"
EDGE_PORT="$(read_env_file_var "$ENV_FILE" "DALTON_EDGE_PORT" "8088")"
EDGE_HTTPS_PORT="$(read_env_file_var "$ENV_FILE" "DALTON_EDGE_HTTPS_PORT" "18443")"
EDGE_TLS_BIND="$(read_env_file_var "$ENV_FILE" "DALTON_EDGE_TLS_BIND" "")"

if ! compose_cmd ps --status running --services | grep -qx "edge"; then
  err "Edge container is not running after upgrade."
  exit 1
fi

resolve_probe_bind_addr() {
  local raw="$1"
  raw="${raw#"${raw%%[![:space:]]*}"}"
  raw="${raw%"${raw##*[![:space:]]}"}"
  local inner="${raw#[}"
  inner="${inner%]}"
  if [[ -z "$inner" || "$inner" == "0.0.0.0" ]]; then
    printf '127.0.0.1'
  elif [[ "$inner" == "::" ]]; then
    printf '[::1]'
  elif [[ "$inner" == *:* ]]; then
    printf '[%s]' "$inner"
  else
    printf '%s' "$inner"
  fi
}

probe_domain="${DOMAIN#[}"
probe_domain="${probe_domain%]}"
probe_url_host="$probe_domain"
probe_curl_extra=()
if [[ "$probe_domain" == *:* ]]; then
  probe_url_host="[${probe_domain}]"
  probe_curl_extra=(-g)
else
  probe_resolve_addr="$(resolve_probe_bind_addr "$EDGE_TLS_BIND")"
  probe_curl_extra=(--resolve "${probe_url_host}:${EDGE_HTTPS_PORT}:${probe_resolve_addr}")
fi

edge_ok=0
if [[ "$TLS_MODE" == "loopback" ]]; then
  for _ in $(seq 1 30); do
    if curl -sf "http://127.0.0.1:${EDGE_PORT}/api/v1/auth/cli" >/dev/null 2>&1; then
      edge_ok=1
      break
    fi
    sleep 2
  done
elif [[ "$TLS_MODE" == "internal" ]]; then
  tmp_ca="$(mktemp)"
  for _ in $(seq 1 30); do
    if compose_cmd exec -T edge cat /data/caddy/pki/authorities/local/root.crt > "$tmp_ca" 2>/dev/null && [[ -s "$tmp_ca" ]]; then
      if curl -sf "${probe_curl_extra[@]}" --cacert "$tmp_ca" \
          "https://${probe_url_host}:${EDGE_HTTPS_PORT}/api/v1/auth/cli" >/dev/null 2>&1; then
        edge_ok=1
        break
      fi
    fi
    sleep 2
  done
  rm -f "$tmp_ca"
else
  curl_ca_args=()
  if [[ -n "$CA_FILE" ]]; then
    curl_ca_args=(--cacert "$CA_FILE")
  fi
  for _ in $(seq 1 30); do
    if curl -sf "${probe_curl_extra[@]}" ${curl_ca_args[@]+"${curl_ca_args[@]}"} \
        "https://${probe_url_host}:${EDGE_HTTPS_PORT}/api/v1/auth/cli" >/dev/null 2>&1; then
      edge_ok=1
      break
    fi
    sleep 2
  done
fi

if [[ "$edge_ok" -ne 1 ]]; then
  err "Edge gateway failed post-upgrade health probe (mode=${TLS_MODE})."
  if [[ "$TLS_MODE" == "custom" && -z "$CA_FILE" ]]; then
    err "For certificates signed by an enterprise/private CA, pass --ca-file <ca.pem>."
  elif [[ "$TLS_MODE" == "auto" ]]; then
    err "For public ACME mode, verify DNS resolution and inbound TCP ports 80/443."
  fi
  exit 1
fi
ok "Edge gateway probe passed (mode=${TLS_MODE})."

UPSTREAM_VER="$(compose_cmd exec -T postgres psql -U "$DB_USER" -d "$DB_NAME" -Atqc "SELECT version_num FROM alembic_version ORDER BY version_num;" | tr -d '\r\n')"
DALTON_VER="$(compose_cmd exec -T postgres psql -U "$DB_USER" -d "$DB_NAME" -Atqc "SELECT version_num FROM alembic_version_dalton ORDER BY version_num;" | tr -d '\r\n')"
ok "Schema versions at head (upstream=${UPSTREAM_VER}, dalton=${DALTON_VER})."

UPGRADE_SUCCEEDED=1

printf "\n== Upgrade Complete ==\n"
printf "  Release SHA      : %s -> %s\n" "${PREV_RELEASE_SHA:-unknown}" "${NEW_RELEASE_SHA:-unknown}"
printf "  Pre-upgrade bak  : %s\n" "$PRE_UPGRADE_BACKUP"
printf "  Release snapshot : %s\n" "$SNAPSHOT_DIR"
if [[ "$ENV_PRE_UNLOCK_SAVED" -eq 1 ]]; then
  printf "  Pre-unlock .env  : %s\n" "$ENV_PRE_UNLOCK_FILE"
fi
printf "  Pre-upgrade tags : backend=%s edge=%s crawler=%s\n" \
  "${PRE_BACKEND_TAG:-none}" "${PRE_EDGE_TAG:-none}" "${PRE_CRAWLER_TAG:-none}"
printf "  Schema versions  : upstream=%s, dalton=%s\n" "$UPSTREAM_VER" "$DALTON_VER"
printf "  Edge TLS mode    : %s\n" "$TLS_MODE"
printf "\n  Next steps:\n"
printf "  - Verify running containers: %s\n" "$(fmt_cmd docker compose "${COMPOSE_PRINT_ARGS[@]}" ps)"
printf "  - Keep %s and %s until you confirm normal operation.\n" "$PRE_UPGRADE_BACKUP" "$SNAPSHOT_DIR"
if [[ "$ENV_PRE_UNLOCK_SAVED" -eq 1 ]]; then
  printf "  - Released .env keys (%s) for web UI management; pre-unlock backup kept at %s (mode 0600) for manual rollback.\n" "$UNLOCKED_WEB_KEYS" "$ENV_PRE_UNLOCK_FILE"
fi
if [[ "$ENV_REWRITE_SKIPPED" -eq 1 && -n "$MISSING_RH_TOKENS_MANUAL" ]]; then
  printf "  - %s was left unchanged due to unsupported syntax; manually add missing token(s): %s\n" "$ENV_FILE" "$MISSING_RH_TOKENS_MANUAL"
fi
if declare -F detect_renamed_env_keys >/dev/null 2>&1; then
  REMAINING_LEGACY_KEYS="$(detect_renamed_env_keys "$ENV_FILE" 2>/dev/null || true)"
  if [[ -n "$REMAINING_LEGACY_KEYS" ]]; then
    ENV_TOKENS_HINT="${WORK_DIR}/scripts/standalone/env_tokens.sh"
    if [[ ! -f "$ENV_TOKENS_HINT" ]]; then
      ENV_TOKENS_HINT="${SCRIPT_DIR}/env_tokens.sh"
    fi
    printf "  - 检测到旧配置名（%s），后端已兼容读取；建议运行 env_tokens.sh 的改名迁移清理配置：\n" "$REMAINING_LEGACY_KEYS"
    printf "      %s\n" "$(fmt_cmd bash -c 'source "$1" && migrate_renamed_env_keys "$2"' _ "$ENV_TOKENS_HINT" "$ENV_FILE")"
  fi
fi

UPGRADED_AUTH_MODE="$(read_env_file_var "$ENV_FILE" "DALTON_AUTH_MODE" "")"
UPGRADED_OWNER_SECRET="$(read_env_file_var "$ENV_FILE" "LANGALPHA_OWNER_SECRET" "")"
if [[ "$UPGRADED_AUTH_MODE" == "oss" && -z "$UPGRADED_OWNER_SECRET" ]]; then
  warn "Detected DALTON_AUTH_MODE=oss without LANGALPHA_OWNER_SECRET behind the Compose Caddy 'edge' proxy."
  warn "Owner API & WebSocket requests proxied through 'edge' now return HTTP 401 (public /s/* and /a/* links remain accessible)."
  warn "To switch this instance to local sign-in:"
  warn "  1. In ${ENV_FILE}, set DALTON_AUTH_MODE=local, VITE_DALTON_AUTH=local, and remove DALTON_ALLOW_DEV_OSS_AUTH."
  warn "     (If JWT_SIGNING_SECRET or BOOTSTRAP_SETUP_TOKEN is missing, run: bash scripts/standalone/init.sh --domain ${DOMAIN})"
  warn "  2. Rebuild & restart: env -u VITE_DALTON_AUTH $(fmt_cmd docker compose "${COMPOSE_PRINT_ARGS[@]}" build backend edge) && $(fmt_cmd docker compose "${COMPOSE_PRINT_ARGS[@]}" up -d)"
  warn "  3. Open /setup/admin with BOOTSTRAP_SETUP_TOKEN to create the first local admin account."
fi
