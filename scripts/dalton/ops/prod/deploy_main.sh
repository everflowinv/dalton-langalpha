#!/bin/bash
# Deploy origin/dalton/main: acquire exclusive flock, reject if pending image state exists,
# validate production .env via Python dotenv parser (without sourcing or printing values),
# wait idle, fetch once and pin TARGET=origin/dalton/main, backup (fresh unless reused),
# persist pending image state before ff when image build inputs change, ff to TARGET,
# re-exec if updated, sync host .venv, run offline -B --self-test for bridge when loaded in
# launchd (and research-host with --bridge), auto-rebuild backend candidate-<TARGET[:12]> when
# Python/Dockerfile/chart-render inputs change (state in <lock-dir>/deploy_pending_image.state,
# rollback-<PRE_FF[:12]>, 45m/2m timeouts, explicit -f docker-compose.yml -f docker-compose.dalton.yml
# JSON config check via stdin & force-recreate), build web/releases/<build-id>/ & gateway,
# restart services, verify /health & /version.json, then clear pending image state and verify removal.
# 首次上线本版脚本时，目标提交不应同时改动镜像构建输入。
# Usage: deploy_main.sh [--local-build] [--bridge] [--research-host] [--gateway] [--recreate] [--expect-migration dNNN] [--reuse-backup-minutes N]
# --reuse-backup-minutes N: reuse latest verified physical backup (incremental/full) <= N min old
#             when both migration chains match TARGET heads; otherwise take a fresh incremental
#             physical backup (aborting with ops alert on failure; no com.dalton.pg-backup fallback).
# --recreate: recreate backend/crawler containers with explicit Compose files after config check.
# --bridge:   update com.dalton.research-host (:8951: -B --self-test, pin Guidepoint owner, drain,
#             kickstart + new-PID check, :8951/healthz matching pinned owner), com.dalton.alphaengine-mcp
#             (:8950: kickstart + read-only /mcp tools/list when loaded), then com.dalton.researchdata-bridge
#             (:8960, when loaded in launchd; otherwise prints a skip notice: -B --self-test, kickstart, :8960/healthz ok:true & server_version!=unknown, 35s/req,
#             120s budget), and com.dalton.host-task-daemon (:8952: -B --self-test, drain, kickstart,
#             :8952/healthz when loaded), then re-check backend idle before backend restart/health.
# --gateway:  build integrations/dalton-channel-gateway/ inside .deploy-releases/<id>/
#             before backend restart, atomically switch .deploy-current (symlinking dist
#             and node_modules), verify import, kickstart com.dalton.channel-gateway,
#             check /health, and record the healthy tree hash in .deploy-deployed-tree.
set -uo pipefail
DEPLOY_RESUME_PROTOCOL=2
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_FILE="${SCRIPT_DIR}/$(basename "${BASH_SOURCE[0]}")"
REPO_ROOT="${DALTON_REPO_ROOT:-$(cd "${SCRIPT_DIR}/../../../.." && pwd)}"
WAIT_IDLE_SCRIPT="${DALTON_WAIT_IDLE_SCRIPT:-${SCRIPT_DIR}/wait_backend_idle.sh}"
DEPLOY_LOCK_FILE="${DALTON_DEPLOY_LOCK_FILE:-${HOME:-/tmp}/Library/Logs/Dalton/deploy_main.lock}"
FRONTEND_KEEP_RELEASES=3
EDGE_PORT="${DALTON_EDGE_PORT:-8088}"
EDGE_WAIT_TIMEOUT=60
EDGE_COMPOSE_TIMEOUT="${DALTON_EDGE_COMPOSE_TIMEOUT:-120}"
EDGE_HEALTH_EXPECTED_BODY="dalton-edge-ok releases-v1"
GATEWAY_PORT="${DALTON_GATEWAY_PORT:-8962}"
GATEWAY_WAIT_TIMEOUT="${DALTON_GATEWAY_WAIT_TIMEOUT:-60}"
GATEWAY_POLL_INTERVAL="${DALTON_GATEWAY_POLL_INTERVAL:-1}"
GATEWAY_ENV_FILE="${DALTON_CHANNEL_GATEWAY_ENV_FILE:-${HOME:-/tmp}/.config/dalton/channel-gateway.env}"
LAUNCH_AGENTS_DIR="${DALTON_LAUNCH_AGENTS_DIR:-${HOME:-/tmp}/Library/LaunchAgents}"
BRIDGE_PLIST_FILE="${DALTON_BRIDGE_PLIST_FILE:-${LAUNCH_AGENTS_DIR}/com.dalton.researchdata-bridge.plist}"
RESEARCH_HOST_PLIST_FILE="${DALTON_RESEARCH_HOST_PLIST_FILE:-${LAUNCH_AGENTS_DIR}/com.dalton.research-host.plist}"
RESEARCH_HOST_ENV_FILE="${DALTON_RESEARCH_HOST_ENV_FILE:-${HOME:-/tmp}/.config/dalton/research-host.env}"
HOST_TASK_DAEMON_PLIST_FILE="${DALTON_HOST_TASK_DAEMON_PLIST_FILE:-${LAUNCH_AGENTS_DIR}/com.dalton.host-task-daemon.plist}"
HOST_TASK_DAEMON_ENV_FILE="${DALTON_HOST_TASK_DAEMON_ENV_FILE:-${HOME:-/tmp}/.config/dalton/host-task-daemon.env}"
HOST_TASK_DAEMON_PORT="${DALTON_HOST_TASK_DAEMON_PORT:-8952}"
HOST_TASK_DAEMON_DRAIN_TIMEOUT="${DALTON_HOST_TASK_DAEMON_DRAIN_TIMEOUT:-60}"
HOST_TASK_DAEMON_WAIT_TIMEOUT="${DALTON_HOST_TASK_DAEMON_WAIT_TIMEOUT:-30}"
HOST_TASK_DAEMON_POLL_INTERVAL="${DALTON_HOST_TASK_DAEMON_POLL_INTERVAL:-1}"
BRIDGE_PORT="${DALTON_BRIDGE_PORT:-8960}"
BRIDGE_ENV_FILE="${DALTON_BRIDGE_ENV_FILE:-${HOME:-/tmp}/.config/dalton/researchdata-bridge.env}"
BRIDGE_DRAIN_TIMEOUT="${DALTON_BRIDGE_DRAIN_TIMEOUT:-240}"
BRIDGE_WAIT_TIMEOUT="${DALTON_BRIDGE_WAIT_TIMEOUT:-300}"
BRIDGE_HEALTH_REQUEST_TIMEOUT="${DALTON_BRIDGE_HEALTH_REQUEST_TIMEOUT:-35}"
BRIDGE_POLL_INTERVAL="${DALTON_BRIDGE_POLL_INTERVAL:-1}"
BRIDGE_DRAIN_POLL_INTERVAL="${DALTON_BRIDGE_DRAIN_POLL_INTERVAL:-$BRIDGE_POLL_INTERVAL}"
ALPHAENGINE_MCP_PORT="${DALTON_ALPHAENGINE_MCP_PORT:-8950}"
ALPHAENGINE_MCP_WAIT_TIMEOUT="${DALTON_ALPHAENGINE_MCP_WAIT_TIMEOUT:-30}"
ALPHAENGINE_MCP_POLL_INTERVAL="${DALTON_ALPHAENGINE_MCP_POLL_INTERVAL:-1}"
RESEARCH_HOST_PORT="${DALTON_RESEARCH_HOST_PORT:-8951}"
RESEARCH_HOST_DRAIN_TIMEOUT="${DALTON_RESEARCH_HOST_DRAIN_TIMEOUT:-30}"
RESEARCH_HOST_DRAIN_CHECK_TIMEOUT="${DALTON_RESEARCH_HOST_DRAIN_CHECK_TIMEOUT:-10}"
RESEARCH_HOST_WAIT_TIMEOUT="${DALTON_RESEARCH_HOST_WAIT_TIMEOUT:-30}"
RESEARCH_HOST_PID_WAIT_TIMEOUT="${DALTON_RESEARCH_HOST_PID_WAIT_TIMEOUT:-5}"
RESEARCH_HOST_POLL_INTERVAL="${DALTON_RESEARCH_HOST_POLL_INTERVAL:-1}"
SELF_TEST_TIMEOUT_S="${DALTON_SELF_TEST_TIMEOUT_S:-30}"
BACKEND_IMAGE_REPO="${DALTON_BACKEND_IMAGE_REPO:-dalton-langalpha-backend}"
BACKEND_IMAGE_TAG="${DALTON_BACKEND_IMAGE_TAG:-latest}"
BACKEND_IMAGE_BUILD_SCRIPT="${DALTON_BACKEND_IMAGE_BUILD_SCRIPT:-scripts/dalton/docker_build_backend.sh}"
BACKEND_IMAGE_BUILD_TIMEOUT="${DALTON_BACKEND_IMAGE_BUILD_TIMEOUT:-2700}"
REMOTE_BUILD_TIMEOUT="${DALTON_REMOTE_BUILD_TIMEOUT:-5400}"
BACKEND_IMAGE_IMPORT_CHECK_TIMEOUT="${DALTON_BACKEND_IMAGE_IMPORT_CHECK_TIMEOUT:-120}"
BACKEND_IMAGE_IMPORT_CHECK_CODE='import uvloop, uvicorn, src.dalton.crawl_service, src.dalton.crawl_service.__main__, src.dalton.download_ticket, src.server.http_protocol, src.server.app'
CONTAINER_LOG_DIR="${DALTON_CONTAINER_LOG_DIR:-${HOME:-/tmp}/Library/Logs/Dalton/containers}"
CONTAINER_LOG_RETENTION_DAYS=14
BACKEND_CONTAINER="${DALTON_BACKEND_CONTAINER:-dalton-langalpha-backend-1}"
DRAIN_DEADLINE_MIN="${DALTON_DRAIN_DEADLINE_MIN:-15}"
DRAIN_POLL_S="${DALTON_DRAIN_POLL_S:-30}"
DRAIN_TARGET="${DALTON_DRAIN_TARGET:-default}"
LONG_TASK_MIN="${DALTON_DRAIN_LONG_TASK_MIN:-30}"
LONG_TASK_WAIT_MAX_MIN="${DALTON_DRAIN_LONG_TASK_WAIT_MAX_MIN:-60}"
NO_WAIT_LONG_TASKS=0
BACKEND_DRAIN_STARTED=0
BACKEND_DRAIN_ID=""
LOCAL_BUILD="${DALTON_LOCAL_BUILD:-0}"; BRIDGE=0; RESEARCH_HOST=0; GATEWAY=0; RECREATE=0; WAIT_FULL_IDLE=0; EXPECT=""; REUSE_BACKUP_MIN=""

_resolve_remote_build_script() {
  if [ -n "${DALTON_REMOTE_BUILD_SCRIPT:-}" ]; then
    printf '%s' "$DALTON_REMOTE_BUILD_SCRIPT"
  elif [ -f "${REPO_ROOT}/scripts/dalton/ops/prod/remote_build.sh" ]; then
    printf '%s' "${REPO_ROOT}/scripts/dalton/ops/prod/remote_build.sh"
  else
    printf '%s' "${SCRIPT_DIR}/remote_build.sh"
  fi
}

_resolve_pg_incremental_backup_script() {
  if [ -n "${DALTON_PG_INCREMENTAL_BACKUP_SCRIPT:-}" ]; then
    printf '%s' "$DALTON_PG_INCREMENTAL_BACKUP_SCRIPT"
  elif [ -f "${REPO_ROOT}/scripts/dalton/ops/prod/pg_incremental_backup.sh" ]; then
    printf '%s' "${REPO_ROOT}/scripts/dalton/ops/prod/pg_incremental_backup.sh"
  elif [ -z "${DALTON_REPO_ROOT:-}" ] && [ -f "${SCRIPT_DIR}/pg_incremental_backup.sh" ]; then
    printf '%s' "${SCRIPT_DIR}/pg_incremental_backup.sh"
  fi
}

_resolve_pg_incremental_lib() {
  if [ -n "${DALTON_PG_INCREMENTAL_LIB:-}" ]; then
    printf '%s' "$DALTON_PG_INCREMENTAL_LIB"
  elif [ -f "${REPO_ROOT}/scripts/standalone/pg_incremental_lib.py" ]; then
    printf '%s' "${REPO_ROOT}/scripts/standalone/pg_incremental_lib.py"
  elif [ -f "${SCRIPT_DIR}/../../../../scripts/standalone/pg_incremental_lib.py" ]; then
    printf '%s' "${SCRIPT_DIR}/../../../../scripts/standalone/pg_incremental_lib.py"
  fi
}

_resolve_deploy_backup_root() {
  if [ -n "${DEPLOY_BACKUP_PATH:-}" ]; then
    dirname "$DEPLOY_BACKUP_PATH"
  elif [ -n "${DALTON_PG_BASE_BACKUP_DIR:-}" ]; then
    printf '%s\n' "$DALTON_PG_BASE_BACKUP_DIR"
  elif [ -n "${DALTON_BACKUP_ROOT:-}" ]; then
    printf '%s\n' "${DALTON_BACKUP_ROOT}/pg-base"
  else
    printf '%s\n' "${DALTON_EXTERNAL_MOUNT_ROOT:-/Volumes/EveSSD}/Dalton/backups/pg-base"
  fi
}

usage() {
  cat <<'EOF'
Usage: deploy_main.sh [--local-build] [--bridge] [--research-host] [--gateway] [--recreate] [--wait-full-idle] [--no-wait-long-tasks] [--expect-migration dNNN] [--reuse-backup-minutes N]
  Waits for backend idle, reads pre-deploy DB revisions, fetches origin once and pins
  TARGET=origin/dalton/main, verifies HEAD is an ancestor of TARGET and migration directories
  are clean (ignoring __pycache__/ and *.pyc), re-checks migration directories and heads right
  before backend restart, compares pre-deploy DB revisions against TARGET heads (dalton +
  upstream) for backup reuse, against post-ff HEAD for migrating status, and against PRE_FF
  before auto-revert (unreadable DB revisions are treated as migrating).
  Syncs host .venv and runs offline -B --self-test for researchdata-bridge when it is loaded in
  launchd (and research-host with host_connectors when --bridge is given and loaded in launchd)
  before backend restart.
  When pyproject.toml, uv.lock, scripts/dalton/Dockerfile.dalton, or Dockerfile build inputs
  (libs/*/pyproject.toml, web/package.json, web/pnpm-lock.yaml, web/pnpm-workspace.yaml,
  web/patches/, web/chart-render.html, web/vite.chart-render.config.js, web/postcss.config.js,
  web/tsconfig*.json, web/scripts/react-plugins.ts, web/scripts/vite-plugins/, web/widget-render.html,
  web/vite.widget-render.config.js) change between PRE_FF and TARGET,
  persists PRE_FF/TARGET/candidate tag/started time in <lock-dir>/deploy_pending_image.state
  BEFORE fast-forwarding, tags dalton-langalpha-backend:rollback-<PRE_FF[:12]>, builds
  candidate image dalton-langalpha-backend:candidate-<TARGET[:12]> sequentially via
  docker_build_backend.sh --build-only --tag (about 3-10 minutes, 45m timeout), verifies
  backend/crawler imports on the candidate in a named container (2m timeout) using the same
  explicit -f docker-compose.yml -f docker-compose.dalton.yml project, promotes the verified
  candidate to :latest inside a signal-deferred critical section, verifies backend & crawler
  resolved images via docker compose config --format json (stdin only), force-recreates
  backend and crawler containers, and removes the state file once backend and crawler pass
  health checks and deployment completes. Regular frontend source edits under web/src/ reuse
  the existing image.
  On pre-container build/check failure, :latest stays intact; when both live DB migration
  chains match PRE_FF and containers are untouched, code reverts to PRE_FF and the state file
  is removed; in all other failure or interrupt cases, the state file is preserved and the
  script exits non-zero. If <lock-dir>/deploy_pending_image.state is present at startup,
  deploy_main.sh refuses to deploy, prints the state file contents and manual recovery steps,
  and exits non-zero. Post-recreate rollback restores the rollback tag to :latest and
  force-recreates backend and crawler containers.
  Builds integrations/dalton-channel-gateway/ in .deploy-releases/<id>/ before backend restart,
  then atomically switches .deploy-current (with dist and node_modules symlinked to
  .deploy-current/*), verifies import, restarts com.dalton.channel-gateway, checks /health
  after backend health passes, and records the deployed tree hash in .deploy-deployed-tree
  whenever integrations/dalton-channel-gateway/ differs from .deploy-deployed-tree or
  PRE_FF..TARGET changes integrations/dalton-channel-gateway/ or --gateway is given.
  --local-build             Build backend image (when needed), frontend/help, and gateway locally on this machine
                            instead of using the default remote builder (scripts/dalton/ops/prod/remote_build.sh).
  --reuse-backup-minutes N  Reuse latest verified ' ok ' physical backup (incremental or full) <= N min old when DB
                            revisions match TARGET heads. Full logical dumps are no longer used as deploy restore
                            points. Otherwise takes a fresh incremental physical backup (aborts deploy with an ops
                            alert on failure; does not fall back to com.dalton.pg-backup).
  --expect-migration dNNN   Verify post-deploy dalton migration starts with dNNN.
  --recreate                Recreate backend/crawler containers using explicit Compose files after config check.
  --wait-full-idle          Use legacy wait_backend_idle.sh full-idle waiting before backup and restart instead of
                            bounded Postgres backend drain mode (default deadline: DALTON_DRAIN_DEADLINE_MIN=15 min).
  --no-wait-long-tasks      Skip two waits, each polling every DALTON_DRAIN_POLL_S for at most
                            DALTON_DRAIN_LONG_TASK_WAIT_MAX_MIN (default 60) minutes before going on as usual:
                            before research-host/bridge restarts, for running automations; before the backend
                            drain, for conversations running longer than DALTON_DRAIN_LONG_TASK_MIN (default 30)
                            minutes that still have active subagents. For urgent deploys.
  --bridge                  Update com.dalton.research-host (pin expected Guidepoint ownership + drain + kickstart
                            with confirmed new-PID check + /healthz matching pinned owner/lock/standby for both
                            research_host_8951 and legacy_proxy_8943), com.dalton.alphaengine-mcp (:8950, when
                            loaded in launchd: kickstart + read-only /mcp tools/list check),
                            com.dalton.researchdata-bridge (when loaded in launchd, otherwise skipped with a notice:
                            kickstart + /healthz with 35s/req, 120s total budget
                            requiring ok:true and initialized server_version), and com.dalton.host-task-daemon
                            (:8952, when loaded in launchd: -B --self-test + /admin/drain + kickstart + /healthz),
                            then re-check backend idle before touching backend.
  --research-host           Update com.dalton.research-host (self-test, pin expected Guidepoint ownership, drain,
                            kickstart with confirmed new-PID check, /healthz, then re-check backend idle before
                            touching backend).
  --gateway                 Force build and restart of com.dalton.channel-gateway (auto when integrations/dalton-channel-gateway/ changes).
  --first-releases-rollout [--pre-ff <sha>]
                            One-time first rollout from legacy web/dist to web/releases/current after fast-forward.
EOF
}

parse_deploy_args() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --local-build) LOCAL_BUILD=1;;
      --bridge) BRIDGE=1;;
      --research-host) RESEARCH_HOST=1;;
      --gateway) GATEWAY=1;;
      --recreate) RECREATE=1;;
      --wait-full-idle) WAIT_FULL_IDLE=1;;
      --no-wait-long-tasks) NO_WAIT_LONG_TASKS=1;;
      --expect-migration)
        if [ $# -lt 2 ] || [ -z "${2:-}" ] || [[ "${2:-}" == -* ]]; then
          echo "ERROR: --expect-migration requires a revision argument (e.g. dNNN)" >&2
          usage >&2
          return 2
        fi
        if ! _is_valid_dalton_rev "$2"; then
          echo "ERROR: invalid --expect-migration revision '$2' (expected dNNN, e.g. d040)" >&2
          usage >&2
          return 2
        fi
        EXPECT="$2"
        shift
        ;;
      --reuse-backup-minutes)
        if [ $# -lt 2 ] || ! [[ "${2:-}" =~ ^[1-9][0-9]*$ ]]; then
          echo "ERROR: --reuse-backup-minutes requires a positive whole number of minutes" >&2
          usage >&2
          return 2
        fi
        REUSE_BACKUP_MIN="$2"
        shift
        ;;
      *)
        echo "ERROR: unknown argument: $1" >&2
        usage >&2
        return 2
        ;;
    esac
    shift
  done
}

_is_valid_dalton_rev() {
  [[ "${1:-}" =~ ^d[0-9]{3,}$ ]]
}

_is_valid_upstream_rev() {
  [[ "${1:-}" =~ ^([0-9]{1,6}|[0-9a-fA-F]{8,40})$ ]]
}

_is_valid_finance_rev() {
  [[ "${1:-}" =~ ^[0-9]{4,}$ ]]
}

parse_strict_migration_version() {
  local raw="${1-}" chain="${2:-}"
  local candidate=""
  [ -n "$raw" ] || return 1
  # Strip at most one trailing newline from psql -Atc output; any remaining newline
  # indicates multiple rows or trailing blank lines.
  candidate="${raw%$'\n'}"
  case "$candidate" in
    ""|*$'\n'*|*$'\r'*) return 1 ;;
  esac
  # Reject any whitespace anywhere (leading/trailing spaces, tabs, trailing text).
  case "$candidate" in
    *[[:space:]]*) return 1 ;;
  esac
  case "$chain" in
    dalton)
      _is_valid_dalton_rev "$candidate" || return 1
      ;;
    upstream)
      _is_valid_upstream_rev "$candidate" || return 1
      ;;
    finance)
      _is_valid_finance_rev "$candidate" || return 1
      ;;
    *)
      return 1
      ;;
  esac
  printf '%s' "$candidate"
}

_psql_query_with_retry() {
  local sql="$1"
  local raw="" psql_rc=0 attempt=0 max_attempts=3
  local retry_delay="${DALTON_ALEMBIC_QUERY_RETRY_DELAY_S:-1}"
  local query_timeout="${DALTON_ALEMBIC_QUERY_TIMEOUT_S:-10}"
  local statement_timeout_ms=$((query_timeout * 1000))
  while [ "$attempt" -lt "$max_attempts" ]; do
    attempt=$((attempt + 1))
    psql_rc=0
    raw=$(
      perl -e 'my $t = shift; alarm $t; exec @ARGV' "$query_timeout" \
        docker exec -e "PGOPTIONS=-c statement_timeout=${statement_timeout_ms}" dalton-langalpha-postgres-1 \
        psql -U postgres -d postgres -Atc "$sql" 2>/dev/null
      printf ':%d' "$?"
    )
    psql_rc="${raw##*:}"
    raw="${raw%:*}"
    if [ "$psql_rc" = "0" ]; then
      # Suffix preserves trailing newlines across command substitution.
      printf '%s:ok' "$raw"
      return 0
    fi
    if [ "$attempt" -lt "$max_attempts" ]; then
      sleep "$retry_delay"
    fi
  done
  return 1
}

_query_alembic_version_table() {
  local table="$1" chain="$2"
  local raw="" rev=""
  raw=$(_psql_query_with_retry "SELECT version_num FROM ${table}") || return 1
  raw="${raw%:ok}"
  rev=$(parse_strict_migration_version "$raw" "$chain") || return 1
  printf '%s' "$rev"
}

_query_optional_alembic_version_table() {
  local table="$1" chain="$2"
  local reg="" raw="" rev=""
  reg=$(_psql_query_with_retry "SELECT to_regclass('${table}')") || return 1
  reg="${reg%:ok}"
  reg="${reg%$'\n'}"
  if [ -z "$reg" ]; then
    printf '未建'
    return 0
  fi
  case "$reg" in
    "$table"|*."$table") ;;
    *) return 1 ;;
  esac
  raw=$(_psql_query_with_retry "SELECT version_num FROM ${table}") || return 1
  raw="${raw%:ok}"
  if [ -z "${raw%$'\n'}" ]; then
    # An empty version table (finance chain downgraded to base) holds no applied
    # revision, the same as a table never created; report both alike so a commit
    # without the chain still matches after a rollback.
    printf '未建'
    return 0
  fi
  rev=$(parse_strict_migration_version "$raw" "$chain") || return 1
  printf '%s' "$rev"
}

get_dalton_alembic_version() {
  _query_alembic_version_table "alembic_version_dalton" "dalton"
}

get_upstream_alembic_version() {
  _query_alembic_version_table "alembic_version" "upstream"
}

get_finance_alembic_version() {
  _query_optional_alembic_version_table "alembic_version_finance" "finance"
}

health() { curl -sf -m3 --noproxy '*' http://127.0.0.1:8000/health >/dev/null; }
_expected_edge_health_mode() {
  local caddyfile="${1:-${REPO_ROOT}/deploy/dalton/Caddyfile}"
  if [ -f "$caddyfile" ]; then
    if grep -q -- "$EDGE_HEALTH_EXPECTED_BODY" "$caddyfile" 2>/dev/null; then
      printf 'body:%s' "$EDGE_HEALTH_EXPECTED_BODY"
    elif grep -q '/__edge_health' "$caddyfile" 2>/dev/null; then
      printf 'body:ok'
    else
      printf 'root:200'
    fi
  else
    printf 'body:%s' "$EDGE_HEALTH_EXPECTED_BODY"
  fi
}

_record_deferred_signal() {
  DEFERRED_SIGNAL="${1:-TERM}"
}

_wait_pid_ignoring_signals() {
  local pid="${1:-}" wrc=0
  [ -n "$pid" ] || return 0
  while :; do
    wrc=0
    wait "$pid" || wrc=$?
    if kill -0 "$pid" 2>/dev/null; then
      continue
    fi
    return "$wrc"
  done
}

edge_ready() {
  local max_time="${1:-2}" caddyfile="${2:-${REPO_ROOT}/deploy/dalton/Caddyfile}"
  local mode="" expected_body="" url="" probe_out="" raw="" code="" body="" rc=0
  mode=$(_expected_edge_health_mode "$caddyfile")
  case "$mode" in
    body:*)
      expected_body="${mode#body:}"
      url="http://127.0.0.1:${EDGE_PORT}/__edge_health"
      ;;
    root:200)
      url="http://127.0.0.1:${EDGE_PORT}/"
      ;;
    *)
      return 1
      ;;
  esac
  probe_out=$(mktemp "${TMPDIR:-/tmp}/dalton-edge-ready.XXXXXX") || return 1
  ACTIVE_STEP_OUT_FILE="$probe_out"
  if _spawn_in_new_pgid "$probe_out" curl -s --max-time "$max_time" --noproxy '*' -w $'\n%{http_code}' "$url"; then
    if [ "${ROLLBACK_IN_PROGRESS:-0}" = "1" ]; then
      _wait_pid_ignoring_signals "$ACTIVE_STEP_CHILD_PID" || rc=$?
    else
      wait "$ACTIVE_STEP_CHILD_PID" || rc=$?
    fi
    ACTIVE_STEP_CHILD_PID=""
    ACTIVE_STEP_PGID=""
  else
    rc=1
  fi
  raw=$(cat "$probe_out" 2>/dev/null || true)
  rm -f "$probe_out"
  ACTIVE_STEP_OUT_FILE=""
  [ "$rc" -eq 0 ] || return 1
  code="${raw##*$'\n'}"
  body="${raw%$'\n'*}"
  body="${body%$'\r'}"
  if [ "$mode" = "root:200" ]; then
    [ "$code" = "200" ]
  else
    [ "$code" = "200" ] && [ "$body" = "$expected_body" ]
  fi
}

extract_edge_config() {
  awk '
    function lindent(s) {
      match(s, /^[ ]*/)
      return RLENGTH
    }
    function trim(s) {
      sub(/^[[:space:]]+/, "", s)
      sub(/[[:space:]]+$/, "", s)
      return s
    }
    function strip_comment(s) {
      sub(/[[:space:]]+#.*$/, "", s)
      sub(/^#.*$/, "", s)
      return s
    }
    function unquote(s, q) {
      s = trim(strip_comment(s))
      q = sprintf("%c", 39)
      if (length(s) >= 2) {
        if ((substr(s, 1, 1) == "\"" && substr(s, length(s), 1) == "\"") ||
            (substr(s, 1, 1) == q && substr(s, length(s), 1) == q)) {
          s = substr(s, 2, length(s) - 2)
        }
      }
      return s
    }
    function flush_vol() {
      if (vol_source != "") {
        if (vol_type == "volume" || (vol_type == "" && vol_source !~ /^[.\/~]/)) {
          ref_vol[vol_source] = 1
        }
      }
      vol_type = ""
      vol_source = ""
      vol_item_indent = -1
    }
    function extract_section(sec,    k, line, ind, in_sec, entry_indent, capture, printed_hdr, key, entry_name) {
      in_sec = 0; entry_indent = -1; capture = 0; printed_hdr = 0
      for (k = 1; k <= total_lines; k++) {
        line = lines[k]
        if (!in_sec) {
          if (lindent(line) == 0 && line ~ ("^" sec ":[[:space:]]*(#.*)?$")) {
            in_sec = 1
          }
          continue
        }
        if (line ~ /^[[:space:]]*$/ || line ~ /^[[:space:]]*#/) {
          if (capture) print line
          continue
        }
        ind = lindent(line)
        if (ind == 0) {
          in_sec = 0
          capture = 0
          continue
        }
        if (entry_indent == -1) entry_indent = ind
        if (ind <= entry_indent) {
          key = line
          sub(/:.*/, "", key)
          entry_name = unquote(key)
          if ((sec == "networks" && (entry_name in ref_net)) ||
              (sec == "configs" && (entry_name in ref_cfg)) ||
              (sec == "secrets" && (entry_name in ref_sec)) ||
              (sec == "volumes" && (entry_name in ref_vol))) {
            capture = 1
            if (!printed_hdr) {
              print sec ":"
              printed_hdr = 1
            }
            print line
          } else {
            capture = 0
          }
        } else if (capture) {
          print line
        }
      }
    }
    { lines[++total_lines] = $0 }
    END {
      in_services = 0; svc_indent = -1; in_edge = 0; edge_indent = -1; svc_prop_indent = -1
      in_sub = ""; sub_indent = -1
      vol_type = ""; vol_source = ""; vol_item_indent = -1
      cfg_item_indent = -1
      edge_count = 0

      for (i = 1; i <= total_lines; i++) {
        line = lines[i]
        if (!in_services) {
          if (lindent(line) == 0 && line ~ /^services:[[:space:]]*(#.*)?$/) {
            in_services = 1
            svc_indent = -1
          }
          continue
        }
        if (line ~ /^[[:space:]]*$/ || line ~ /^[[:space:]]*#/) {
          if (in_edge) edge_lines[++edge_count] = line
          continue
        }
        ind = lindent(line)
        if (ind == 0) {
          flush_vol()
          in_services = 0; svc_indent = -1; in_edge = 0; in_sub = ""
          continue
        }
        if (svc_indent == -1) svc_indent = ind
        if (!in_edge) {
          if (ind == svc_indent && line ~ /^[[:space:]]+edge:[[:space:]]*(#.*)?$/) {
            edge_indent = ind
            in_edge = 1
            edge_lines[++edge_count] = line
          }
          continue
        }
        if (ind <= edge_indent) {
          flush_vol()
          in_edge = 0; in_sub = ""
          continue
        }
        edge_lines[++edge_count] = line
        if (svc_prop_indent == -1) svc_prop_indent = ind
        if (ind == svc_prop_indent) {
          flush_vol()
          in_sub = ""; sub_indent = -1; cfg_item_indent = -1
          if (line ~ /^[[:space:]]*networks:[[:space:]]*(#.*)?$/) in_sub = "networks"
          else if (line ~ /^[[:space:]]*configs:[[:space:]]*(#.*)?$/) in_sub = "configs"
          else if (line ~ /^[[:space:]]*secrets:[[:space:]]*(#.*)?$/) in_sub = "secrets"
          else if (line ~ /^[[:space:]]*volumes:[[:space:]]*(#.*)?$/) in_sub = "volumes"
          continue
        }
        if (in_sub == "") continue
        if (sub_indent == -1) sub_indent = ind

        if (in_sub == "networks" && ind == sub_indent) {
          if (line ~ /^[[:space:]]*-[[:space:]]+/) {
            rest = line
            sub(/^[[:space:]]*-[[:space:]]+/, "", rest)
            name = unquote(rest)
            if (name != "") ref_net[name] = 1
          } else if (index(line, ":") > 0) {
            key = line
            sub(/:.*/, "", key)
            name = unquote(key)
            if (name != "") ref_net[name] = 1
          }
        } else if (in_sub == "configs" || in_sub == "secrets") {
          if (ind == sub_indent && line ~ /^[[:space:]]*-[[:space:]]+/) {
            cfg_item_indent = -1
            rest = line
            sub(/^[[:space:]]*-[[:space:]]+/, "", rest)
            if (rest ~ /^source:[[:space:]]*/) {
              sub(/^source:[[:space:]]*/, "", rest)
              name = unquote(rest)
              if (name != "") { if (in_sub == "secrets") ref_sec[name] = 1; else ref_cfg[name] = 1 }
            } else if (rest !~ /^[a-zA-Z0-9_.-]+:[[:space:]]+/ && index(rest, ":") == 0) {
              name = unquote(rest)
              if (name != "") { if (in_sub == "secrets") ref_sec[name] = 1; else ref_cfg[name] = 1 }
            }
          } else if (ind > sub_indent) {
            if (cfg_item_indent == -1) cfg_item_indent = ind
            if (ind == cfg_item_indent && line ~ /^[[:space:]]*source:[[:space:]]*/) {
              rest = line
              sub(/^[[:space:]]*source:[[:space:]]*/, "", rest)
              name = unquote(rest)
              if (name != "") { if (in_sub == "secrets") ref_sec[name] = 1; else ref_cfg[name] = 1 }
            }
          }
        } else if (in_sub == "volumes") {
          if (ind == sub_indent && line ~ /^[[:space:]]*-([[:space:]]|$)/) {
            flush_vol()
            rest = line
            sub(/^[[:space:]]*-[[:space:]]*/, "", rest)
            if (rest ~ /^type:[[:space:]]*/) {
              sub(/^type:[[:space:]]*/, "", rest)
              vol_type = unquote(rest)
            } else if (rest ~ /^source:[[:space:]]*/) {
              sub(/^source:[[:space:]]*/, "", rest)
              vol_source = unquote(rest)
            } else if (rest != "" && rest !~ /^[a-zA-Z0-9_.-]+:[[:space:]]+/) {
              split(rest, parts, ":")
              vol_source = unquote(parts[1])
            }
          } else if (ind > sub_indent) {
            if (vol_item_indent == -1) vol_item_indent = ind
            if (ind == vol_item_indent) {
              if (line ~ /^[[:space:]]*type:[[:space:]]*/) {
                rest = line
                sub(/^[[:space:]]*type:[[:space:]]*/, "", rest)
                vol_type = unquote(rest)
              } else if (line ~ /^[[:space:]]*source:[[:space:]]*/) {
                rest = line
                sub(/^[[:space:]]*source:[[:space:]]*/, "", rest)
                vol_source = unquote(rest)
              }
            }
          }
        }
      }
      flush_vol()
      if (edge_count == 0) exit 0
      for (i = 1; i <= edge_count; i++) print edge_lines[i]
      extract_section("networks")
      extract_section("configs")
      extract_section("secrets")
      extract_section("volumes")
    }
  '
}

compose_files_list() {
  local cf="${COMPOSE_FILE:-}" sep="${COMPOSE_PATH_SEPARATOR:-:}" f ovr
  if [ -z "$cf" ] && [ -f "${REPO_ROOT}/.env" ]; then
    cf=$(awk '
      /^[[:space:]]*(export[[:space:]]+)?COMPOSE_FILE=/ {
        line = $0
        sub(/^[[:space:]]*(export[[:space:]]+)?COMPOSE_FILE=[[:space:]]*/, "", line)
        if (line ~ /^"/) {
          sub(/^"/, "", line); sub(/".*$/, "", line)
        } else if (line ~ /^'\''/) {
          sub(/^'\''/, "", line); sub(/'\''.*$/, "", line)
        } else {
          sub(/[[:space:]]*#.*$/, "", line)
          sub(/[[:space:]]+$/, "", line)
        }
        val = line
      }
      END { print val }
    ' "${REPO_ROOT}/.env")
  fi
  if [ -n "$cf" ]; then
    while [ -n "$cf" ]; do
      case "$cf" in
        *"$sep"*)
          f=${cf%%"$sep"*}
          cf=${cf#*"$sep"}
          ;;
        *)
          f=$cf
          cf=""
          ;;
      esac
      [ -n "$f" ] && printf '%s\n' "$f"
    done
    return 0
  fi
  for f in compose.yaml compose.yml docker-compose.yaml docker-compose.yml; do
    if [ -f "${REPO_ROOT}/${f}" ] || git cat-file -e "${PRE_FF}:${f}" 2>/dev/null; then
      printf '%s\n' "$f"
      for ovr in compose.override.yaml compose.override.yml docker-compose.override.yaml docker-compose.override.yml; do
        if [ -f "${REPO_ROOT}/${ovr}" ] || git cat-file -e "${PRE_FF}:${ovr}" 2>/dev/null; then
          printf '%s\n' "$ovr"
          break
        fi
      done
      return 0
    fi
  done
}

edge_compose_changed() {
  [ "$PRE_FF" = "$(git rev-parse HEAD 2>/dev/null)" ] && return 1
  local tmp_dir="" f="" old_edge_sha="" new_edge_sha="" old_rc=0 new_rc=0 py="" rc_file=""
  local -a old_f_args=() env_args=()
  py=$(_resolve_deploy_python) || return 0
  tmp_dir=$(mktemp -d) || return 0
  if [ -f "${REPO_ROOT}/.env" ]; then
    ln -s "${REPO_ROOT}/.env" "${tmp_dir}/.env"
    env_args=(--env-file "${REPO_ROOT}/.env")
  fi
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    if git cat-file -e "${PRE_FF}:${f}" 2>/dev/null; then
      mkdir -p "$(dirname "${tmp_dir}/${f}")"
      git show "${PRE_FF}:${f}" > "${tmp_dir}/${f}" 2>/dev/null || { rm -rf "$tmp_dir"; return 0; }
      old_f_args+=(-f "${tmp_dir}/${f}")
    fi
  done <<EOF
$(compose_files_list)
EOF
  rc_file="${tmp_dir}/.compose.rc"
  new_edge_sha=$(
    {
      local _c_rc=0
      docker compose config 2>/dev/null || _c_rc=$?
      printf '%s\n' "$_c_rc" > "$rc_file"
    } | extract_edge_config | "$py" -B -c '
import hashlib, sys
data = sys.stdin.read().encode("utf-8", errors="replace")
print(hashlib.sha256(data).hexdigest(), end="")
' 2>/dev/null
  ) || { rm -rf "$tmp_dir"; return 0; }
  new_rc=$(tr -d '[:space:]' < "$rc_file" 2>/dev/null || echo 1)
  if ! [[ "$new_rc" =~ ^[0-9]+$ ]] || [ "$new_rc" -ne 0 ]; then
    rm -rf "$tmp_dir"
    return 0
  fi
  if [ "${#old_f_args[@]}" -eq 0 ]; then
    old_edge_sha=$("$py" -B -c 'import hashlib; print(hashlib.sha256(b"").hexdigest(), end="")' 2>/dev/null || true)
    old_rc=0
  else
    old_edge_sha=$(
      {
        local _c_rc=0
        docker compose --project-directory "$REPO_ROOT" "${env_args[@]}" "${old_f_args[@]}" config 2>/dev/null || _c_rc=$?
        printf '%s\n' "$_c_rc" > "$rc_file"
      } | extract_edge_config | "$py" -B -c '
import hashlib, sys
src_prefix, dst_prefix = sys.argv[1:3]
text = sys.stdin.read().replace(src_prefix, dst_prefix)
print(hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest(), end="")
' "${tmp_dir}/" "${REPO_ROOT}/" 2>/dev/null
    ) || { rm -rf "$tmp_dir"; return 0; }
    old_rc=$(tr -d '[:space:]' < "$rc_file" 2>/dev/null || echo 1)
  fi
  rm -rf "$tmp_dir"
  if ! [[ "$old_rc" =~ ^[0-9]+$ ]] || [ "$old_rc" -ne 0 ]; then
    return 0
  fi
  [ "$old_edge_sha" != "$new_edge_sha" ]
}

_edge_compose_project_name() {
  local proj=""
  proj=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' dalton-langalpha-edge-1 2>/dev/null || true)
  proj="${proj%$'\r'}"
  if [ -n "$proj" ] && [ "$proj" != "<no value>" ] && [[ "$proj" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    printf '%s' "$proj"
    return 0
  fi
  if [ -n "${COMPOSE_PROJECT_NAME:-}" ] && [[ "${COMPOSE_PROJECT_NAME}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    printf '%s' "${COMPOSE_PROJECT_NAME}"
    return 0
  fi
  if [ -f "${REPO_ROOT}/.env" ]; then
    proj=$(awk '
      /^[[:space:]]*(export[[:space:]]+)?COMPOSE_PROJECT_NAME=/ {
        line = $0
        sub(/^[[:space:]]*(export[[:space:]]+)?COMPOSE_PROJECT_NAME=[[:space:]]*/, "", line)
        if (line ~ /^"/) { sub(/^"/, "", line); sub(/".*$/, "", line) }
        else if (line ~ /^'\''/) { sub(/^'\''/, "", line); sub(/'\''.*$/, "", line) }
        else { sub(/[[:space:]]*#.*$/, "", line); sub(/[[:space:]]+$/, "", line) }
        val = line
      }
      END { print val }
    ' "${REPO_ROOT}/.env")
    if [ -n "$proj" ] && [[ "$proj" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
      printf '%s' "$proj"
      return 0
    fi
  fi
  return 1
}

_edge_compose_files_list() {
  local commit_ref="${1:-}" f="" has_dalton=0 base=""
  local saved_pre_ff="${PRE_FF:-}"
  [ -n "$commit_ref" ] && PRE_FF="$commit_ref"
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    printf '%s\n' "$f"
    base=$(basename "$f")
    [ "$base" = "docker-compose.dalton.yml" ] && has_dalton=1
  done <<EOF
$(compose_files_list)
EOF
  PRE_FF="$saved_pre_ff"
  if [ "$has_dalton" = "0" ]; then
    if [ -n "$commit_ref" ]; then
      if git cat-file -e "${commit_ref}:docker-compose.dalton.yml" 2>/dev/null; then
        printf '%s\n' "docker-compose.dalton.yml"
      fi
    elif [ -f "${REPO_ROOT}/docker-compose.dalton.yml" ]; then
      printf '%s\n' "docker-compose.dalton.yml"
    fi
  fi
}

_resolve_compose_file_path() {
  local f="${1:-}"
  case "$f" in
    /*) printf '%s' "$f" ;;
    *) printf '%s/%s' "$REPO_ROOT" "$f" ;;
  esac
}

_has_explicit_compose_file_setting() {
  [ -n "${COMPOSE_FILE:-}" ] && return 0
  [ -f "${REPO_ROOT}/.env" ] && grep -qE '^[[:space:]]*(export[[:space:]]+)?COMPOSE_FILE=' "${REPO_ROOT}/.env"
}

EDGE_COMPOSE_ARGS=()

_populate_edge_compose_args() {
  local proj="" f="" resolved="" explicit_cf=0
  local -a c_args=() f_args=()
  EDGE_COMPOSE_ARGS=()
  _has_explicit_compose_file_setting && explicit_cf=1
  proj=$(_edge_compose_project_name || true)
  if [ -n "$proj" ]; then
    c_args+=(-p "$proj")
  fi
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    resolved=$(_resolve_compose_file_path "$f")
    if [ -f "$resolved" ]; then
      f_args+=(-f "$resolved")
    elif [ "$explicit_cf" = "1" ]; then
      echo "ERROR: explicit COMPOSE_FILE entry not found: ${resolved}" >&2
      return 1
    fi
  done <<EOF
$(_edge_compose_files_list)
EOF
  if [ "${#f_args[@]}" -gt 0 ]; then
    c_args+=(--project-directory "$REPO_ROOT")
    if [ -f "${REPO_ROOT}/.env" ]; then
      c_args+=(--env-file "${REPO_ROOT}/.env")
    fi
    c_args+=("${f_args[@]}")
  fi
  if [ "${#c_args[@]}" -gt 0 ]; then
    EDGE_COMPOSE_ARGS=("${c_args[@]}")
  fi
  return 0
}

_run_edge_compose() {
  _populate_edge_compose_args || return 1
  if [ "${#EDGE_COMPOSE_ARGS[@]}" -gt 0 ]; then
    docker compose "${EDGE_COMPOSE_ARGS[@]}" "$@"
  else
    docker compose "$@"
  fi
}

_edge_live_running() {
  local state=""
  state=$(docker inspect -f '{{.State.Running}}' dalton-langalpha-edge-1 2>/dev/null || true)
  state="${state%$'\r'}"
  [ "$state" = "true" ]
}

_edge_live_mounts() {
  docker inspect -f '{{range .Mounts}}{{.Type}}|{{.Source}}->{{.Destination}}{{"\n"}}{{end}}' dalton-langalpha-edge-1 2>/dev/null || true
}

# Parse edge service volume mounts from stdin (resolved `docker compose config` YAML piped
# through extract_edge_config, never stored in shell variables or Python argv), supporting
# both short syntax (`- src:dst[:ro]`) and long syntax (`- type: bind / source: ... / target: ...`).
# Prints `type|resolved_source|target` lines; exits 3 when stdin has no edge config block.
_parse_edge_mounts_from_compose_stdin() {
  local py=""
  py=$(_resolve_deploy_python) || return 1
  "$py" -B -c '
import os
import re
import sys

repo_root = sys.argv[1]
text = sys.stdin.read()
if not text.strip():
    sys.exit(3)

def unquote(val: str) -> str:
    val = re.sub(r"\s+#.*$", "", val).strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in (chr(39), chr(34)):
        val = val[1:-1]
    return val.strip()

def resolve_src(mtype: str, src: str) -> str:
    if not src:
        return ""
    if mtype != "bind":
        return src
    if os.path.isabs(src):
        return os.path.realpath(src)
    return os.path.realpath(os.path.join(repo_root, src))

lines = text.splitlines()
mounts = []
in_volumes = False
vol_indent = -1
item_indent = -1
cur_type = ""
cur_src = ""
cur_dst = ""

def flush():
    global cur_type, cur_src, cur_dst
    if cur_dst:
        mtype = cur_type or ("bind" if (cur_src.startswith((".", "/", "~")) or "/" in cur_src) else "volume")
        mounts.append((mtype.lower(), resolve_src(mtype.lower(), cur_src), cur_dst))
    cur_type = ""
    cur_src = ""
    cur_dst = ""

for raw in lines:
    if not raw.strip() or raw.lstrip().startswith("#"):
        continue
    ind = len(raw) - len(raw.lstrip(" "))
    stripped = raw.strip()
    if not in_volumes:
        if re.match(r"^volumes:\s*(#.*)?$", stripped):
            in_volumes = True
            vol_indent = ind
            item_indent = -1
        continue
    if ind <= vol_indent:
        flush()
        in_volumes = False
        continue
    if stripped.startswith("- ") or stripped == "-":
        flush()
        item_indent = ind
        rest = stripped[1:].strip()
        if not rest:
            continue
        if rest.startswith("type:"):
            cur_type = unquote(rest.split(":", 1)[1])
        elif rest.startswith("source:"):
            cur_src = unquote(rest.split(":", 1)[1])
        elif rest.startswith("target:"):
            cur_dst = unquote(rest.split(":", 1)[1])
        elif not re.match(r"^[A-Za-z0-9_.-]+:\s+", rest):
            short = unquote(rest)
            parts = short.split(":")
            if len(parts) >= 2:
                src, dst = parts[0].strip(), parts[1].strip()
                mtype = "bind" if (src.startswith((".", "/", "~")) or "/" in src) else "volume"
                mounts.append((mtype, resolve_src(mtype, src), dst))
    elif item_indent >= 0 and ind > item_indent:
        if stripped.startswith("type:"):
            cur_type = unquote(stripped.split(":", 1)[1])
        elif stripped.startswith("source:"):
            cur_src = unquote(stripped.split(":", 1)[1])
        elif stripped.startswith("target:"):
            cur_dst = unquote(stripped.split(":", 1)[1])

flush()
for mtype, src, dst in mounts:
    print(f"{mtype}|{src}|{dst}")
' "$REPO_ROOT"
}

_parse_edge_mounts_from_compose_yaml() {
  local yaml_text="${1:-}"
  [ -n "$yaml_text" ] || return 1
  printf '%s\n' "$yaml_text" | _parse_edge_mounts_from_compose_stdin
}

# Print all parsed edge mounts (`type|resolved_source|destination` lines) from resolved
# `docker compose config` piped directly into extract_edge_config + Python stdin
# (falling back to docker-compose.dalton.yml only if config has no edge block).
_edge_resolved_target_mounts() {
  local parsed="" py_rc=0
  parsed=$(
    { _run_edge_compose config 2>/dev/null || true; } | extract_edge_config | _parse_edge_mounts_from_compose_stdin 2>/dev/null
  ) || py_rc=$?
  if [ "$py_rc" -eq 3 ] && [ -f "${REPO_ROOT}/docker-compose.dalton.yml" ]; then
    py_rc=0
    parsed=$(
      extract_edge_config < "${REPO_ROOT}/docker-compose.dalton.yml" | _parse_edge_mounts_from_compose_stdin 2>/dev/null
    ) || py_rc=$?
  fi
  [ "$py_rc" -eq 0 ] || return 1
  [ -n "$parsed" ] && printf '%s\n' "$parsed"
  return 0
}

# Print `type|resolved_source|destination` for edge's web root mount (/srv-releases or /srv)
# as resolved by `docker compose config`.
_edge_target_web_mount() {
  local parsed="" line="" found_srv=""
  parsed=$(_edge_resolved_target_mounts 2>/dev/null || true)
  [ -n "$parsed" ] || return 1
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    case "$line" in
      *"|/srv-releases")
        printf '%s' "$line"
        return 0
        ;;
      *"|/srv")
        found_srv="$line"
        ;;
    esac
  done <<<"$parsed"
  if [ -n "$found_srv" ]; then
    printf '%s' "$found_srv"
    return 0
  fi
  return 1
}

_edge_target_uses_releases() {
  local spec=""
  spec=$(_edge_target_web_mount 2>/dev/null || true)
  case "$spec" in
    *"|/srv-releases") return 0 ;;
  esac
  return 1
}

_edge_mounts_check() {
  local mode="$1" expected_src="$2" expected_dst="$3" expected_type="${4:-bind}" mounts="" py=""
  mounts=$(_edge_live_mounts)
  printf '%s\n' "$mounts" | grep -q -- '->' || return 2
  py=$(_resolve_deploy_python) || return 2
  "$py" - "$mode" "$expected_src" "$expected_dst" "$expected_type" "$REPO_ROOT" "$mounts" <<'PY'
import os
import sys

mode, expected_src, expected_dst, expected_type, repo_root, mounts_raw = sys.argv[1:7]
expected_type = (expected_type or "bind").strip().lower()
mounts = []
for raw in mounts_raw.splitlines():
    line = raw.strip()
    if "->" not in line:
        continue
    if "|" in line and line.index("|") < line.index("->"):
        mtype, rest = line.split("|", 1)
    else:
        mtype, rest = "bind", line
    src, dst = rest.rsplit("->", 1)
    mounts.append((mtype.strip().lower(), src.strip(), dst.strip()))

if not mounts:
    sys.exit(2)

expected_real = os.path.realpath(expected_src) if (expected_src and expected_type == "bind") else expected_src
std_caddy_real = os.path.realpath(os.path.join(repo_root, "deploy/dalton/Caddyfile"))
has_releases = any(dst == "/srv-releases" for _, _, dst in mounts)
has_legacy_srv = any(dst == "/srv" for _, _, dst in mounts)

def _src_eq(mtype: str, src: str, target_real: str) -> bool:
    if mtype == "bind":
        return os.path.realpath(src) == target_real
    return src == target_real

if mode == "exact_legacy_dist":
    ok = (not has_releases) and any(
        mtype == "bind" and dst == expected_dst and _src_eq(mtype, src, expected_real)
        for mtype, src, dst in mounts
    )
    sys.exit(0 if ok else 1)
elif mode == "any_legacy_srv":
    ok = has_legacy_srv and not has_releases
    sys.exit(0 if ok else 1)
elif mode == "matches_target":
    web_ok = any(
        mtype == expected_type and dst == expected_dst and _src_eq(mtype, src, expected_real)
        for mtype, src, dst in mounts
    )
    caddy_live = [(mtype, src, dst) for mtype, src, dst in mounts if dst == "/etc/caddy/Caddyfile"]
    caddy_ok = True
    if caddy_live:
        caddy_ok = any(
            mtype == "bind" and _src_eq(mtype, src, std_caddy_real)
            for mtype, src, _ in caddy_live
        )
    sys.exit(0 if (web_ok and caddy_ok) else 1)
sys.exit(2)
PY
}

_edge_live_mounts_legacy_dist() {
  _edge_live_running || return 1
  _edge_mounts_check "exact_legacy_dist" "${REPO_ROOT}/web/dist" "/srv" "bind"
}

_edge_live_mounts_any_legacy_srv() {
  _edge_mounts_check "any_legacy_srv" "" "/srv" "bind"
}

# Enforce the two supported production edge mount layouts after `docker compose config`:
#   1) Legacy:   bind ${REPO_ROOT}/web/dist      -> /srv
#   2) Releases: bind ${REPO_ROOT}/web/releases  -> /srv-releases
# And when /etc/caddy/Caddyfile is mounted, it must be bind ${REPO_ROOT}/deploy/dalton/Caddyfile.
# Rejects any non-standard mount (override to another dir, tmpfs, volume, etc.) before recreate.
_validate_edge_standard_mounts() {
  local require_dest="${1:-}" parsed="" py="" parse_rc=0
  parsed=$(
    { _run_edge_compose config 2>/dev/null || true; } | extract_edge_config | _parse_edge_mounts_from_compose_stdin 2>/dev/null
  ) || parse_rc=$?
  if [ "$parse_rc" -eq 3 ] && [ -f "${REPO_ROOT}/docker-compose.dalton.yml" ]; then
    parse_rc=0
    parsed=$(
      extract_edge_config < "${REPO_ROOT}/docker-compose.dalton.yml" | _parse_edge_mounts_from_compose_stdin 2>/dev/null
    ) || parse_rc=$?
  fi
  # Minimal unit-test repos with no edge service definition are skipped unless require_dest is explicit.
  if [ "$parse_rc" -eq 3 ]; then
    [ -z "$require_dest" ] && return 0
    echo "ERROR: edge service definition missing from compose configuration (required ${require_dest})" >&2
    return 1
  fi
  if [ "$parse_rc" -ne 0 ]; then
    return 1
  fi
  py=$(_resolve_deploy_python) || return 1
  "$py" -B - "$REPO_ROOT" "$require_dest" "$parsed" <<'PY'
import os
import sys

repo_root, require_dest, mounts_raw = sys.argv[1:4]
std_releases = os.path.realpath(os.path.join(repo_root, "web/releases"))
std_dist = os.path.realpath(os.path.join(repo_root, "web/dist"))
std_caddy = os.path.realpath(os.path.join(repo_root, "deploy/dalton/Caddyfile"))

mounts = []
for line in mounts_raw.splitlines():
    parts = line.strip().split("|")
    if len(parts) == 3:
        mounts.append((parts[0].lower(), parts[1], parts[2]))

web_mounts = [(t, s, d) for t, s, d in mounts if d in ("/srv", "/srv-releases")]
caddy_mounts = [(t, s, d) for t, s, d in mounts if d == "/etc/caddy/Caddyfile"]

supported_msg = (
    f"Supported standard edge mounts are bind {std_dist}->/srv (legacy) or "
    f"bind {std_releases}->/srv-releases (releases), with bind {std_caddy}->/etc/caddy/Caddyfile."
)

if len(web_mounts) != 1:
    print(f"ERROR: unsupported edge web-root mounts ({web_mounts}). {supported_msg}", file=sys.stderr)
    sys.exit(1)

wtype, wsrc, wdst = web_mounts[0]
expected_src = std_releases if wdst == "/srv-releases" else std_dist
if wtype != "bind" or not wsrc or os.path.realpath(wsrc) != expected_src:
    print(
        f"ERROR: unsupported edge web-root mount {wtype}|{wsrc}->{wdst} (must be bind {expected_src}->{wdst}). {supported_msg}",
        file=sys.stderr,
    )
    sys.exit(1)

if require_dest and wdst != require_dest:
    print(f"ERROR: expected edge web-root mount destination {require_dest}, got {wdst}. {supported_msg}", file=sys.stderr)
    sys.exit(1)

for ctype, csrc, cdst in caddy_mounts:
    if ctype != "bind" or not csrc or os.path.realpath(csrc) != std_caddy:
        print(
            f"ERROR: unsupported edge Caddyfile mount {ctype}|{csrc}->{cdst} (must be bind {std_caddy}->/etc/caddy/Caddyfile). {supported_msg}",
            file=sys.stderr,
        )
        sys.exit(1)

print(f"{wtype}|{expected_src}|{wdst}")
PY
}

_commit_mounts_legacy_dist() {
  local commit_sha="${1:-}" parsed="" py=""
  [ -n "$commit_sha" ] || return 1
  git cat-file -e "${commit_sha}:docker-compose.dalton.yml" 2>/dev/null || return 1
  git cat-file -e "${commit_sha}:deploy/dalton/Caddyfile" 2>/dev/null || return 1
  parsed=$( { git show "${commit_sha}:docker-compose.dalton.yml" 2>/dev/null || true; } | extract_edge_config | _parse_edge_mounts_from_compose_stdin 2>/dev/null || true )
  [ -n "$parsed" ] || return 1
  py=$(_resolve_deploy_python) || return 1
  "$py" -B - "$REPO_ROOT" "$parsed" <<'PY'
import os
import sys

repo_root, mounts_raw = sys.argv[1:3]
std_dist = os.path.realpath(os.path.join(repo_root, "web/dist"))
mounts = [tuple(line.strip().split("|")) for line in mounts_raw.splitlines() if len(line.strip().split("|")) == 3]
has_legacy = any(t == "bind" and d == "/srv" and os.path.realpath(s) == std_dist for t, s, d in mounts)
has_releases = any(d == "/srv-releases" for _, _, d in mounts)
sys.exit(0 if (has_legacy and not has_releases) else 1)
PY
}

_commit_requires_releases_mount() {
  local commit_sha="${1:-}" has_compose=0 has_caddy=0 parsed="" caddy_cfg=""
  [ -n "$commit_sha" ] || return 1
  git cat-file -e "${commit_sha}:docker-compose.dalton.yml" 2>/dev/null && has_compose=1
  git cat-file -e "${commit_sha}:deploy/dalton/Caddyfile" 2>/dev/null && has_caddy=1
  if [ "$has_compose" = "1" ]; then
    parsed=$( { git show "${commit_sha}:docker-compose.dalton.yml" 2>/dev/null || true; } | extract_edge_config | _parse_edge_mounts_from_compose_stdin 2>/dev/null || true )
    if [ -n "$parsed" ] && printf '%s\n' "$parsed" | grep -q '|/srv-releases$'; then
      return 0
    fi
  fi
  if [ "$has_caddy" = "1" ]; then
    caddy_cfg=$(git show "${commit_sha}:deploy/dalton/Caddyfile" 2>/dev/null || true)
    if printf '%s\n' "$caddy_cfg" | grep -q '/srv-releases/current'; then
      return 0
    fi
  fi
  if [ "$has_compose" = "0" ] && [ "$has_caddy" = "0" ]; then
    _edge_target_uses_releases
    return $?
  fi
  return 1
}

_edge_live_mount_mismatches_target() {
  local spec="" target_type="" target_src="" target_dst="" rc=0 mounts="" py=""
  spec=$(_edge_target_web_mount 2>/dev/null || true)
  if [ -n "$spec" ]; then
    IFS='|' read -r target_type target_src target_dst <<<"$spec"
    _edge_mounts_check "matches_target" "$target_src" "$target_dst" "$target_type" || rc=$?
  elif _edge_target_uses_releases; then
    _edge_mounts_check "matches_target" "${REPO_ROOT}/web/releases" "/srv-releases" "bind" || rc=$?
  else
    _edge_mounts_check "matches_target" "${REPO_ROOT}/web/dist" "/srv" "bind" || rc=$?
  fi
  # rc=2 means no mount info available (minimal mock); rc=1 means web-root drift!
  [ "$rc" -eq 1 ] && return 0
  [ "$rc" -eq 2 ] && return 1
  # Also check /etc/caddy/Caddyfile live bind source when reported by docker inspect.
  mounts=$(_edge_live_mounts)
  if printf '%s\n' "$mounts" | grep -q -- '->/etc/caddy/Caddyfile$'; then
    py=$(_resolve_deploy_python) || return 1
    if ! "$py" - "$REPO_ROOT" "$mounts" <<'PY'
import os, sys
repo_root, mounts_raw = sys.argv[1:3]
std_caddy = os.path.realpath(os.path.join(repo_root, "deploy/dalton/Caddyfile"))
for raw in mounts_raw.splitlines():
    line = raw.strip()
    if "->" not in line:
        continue
    mtype, rest = line.split("|", 1) if ("|" in line and line.index("|") < line.index("->")) else ("bind", line)
    src, dst = rest.rsplit("->", 1)
    if dst.strip() == "/etc/caddy/Caddyfile":
        if mtype.strip().lower() != "bind" or os.path.realpath(src.strip()) != std_caddy:
            sys.exit(1)
sys.exit(0)
PY
    then
      return 0
    fi
  fi
  return 1
}

cleanup_old_container_logs() {
  [ -d "$CONTAINER_LOG_DIR" ] || return 0
  find "$CONTAINER_LOG_DIR" -maxdepth 1 -type f \( \
    -name 'backend-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z.log.gz' \
    -o -name 'crawler-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z.log.gz' \
    -o -name 'edge-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z.log.gz' \
  \) -mtime +"$CONTAINER_LOG_RETENTION_DAYS" -delete 2>/dev/null || true
  return 0
}

save_container_logs() {
  local service="${1:-}" container="${2:-}"
  local ts out_file tmp_file
  [ -n "$service" ] && [ -n "$container" ] || return 0
  if ! docker ps -aq --filter "name=${container}" 2>/dev/null | grep -q .; then
    return 0
  fi
  if ! mkdir -p "$CONTAINER_LOG_DIR" 2>/dev/null; then
    echo "WARN: failed to create container log dir $CONTAINER_LOG_DIR; continuing deploy" >&2
    return 0
  fi
  ts="$(date -u +%Y%m%dT%H%M%SZ)"
  out_file="${CONTAINER_LOG_DIR}/${service}-${ts}.log.gz"
  tmp_file="${out_file}.tmp.$$"
  if docker logs --timestamps "$container" 2>&1 | gzip -c > "$tmp_file"; then
    if ! mv -f "$tmp_file" "$out_file"; then
      rm -f "$tmp_file"
      echo "WARN: failed to save container logs for ${service} (${container}); continuing deploy" >&2
    fi
  else
    rm -f "$tmp_file"
    echo "WARN: failed to save container logs for ${service} (${container}); continuing deploy" >&2
  fi
  cleanup_old_container_logs
  return 0
}

BACKEND_COMPOSE_ARGS=()
BACKEND_COMPOSE_PROJECT=""
ACTIVE_CANDIDATE_OVERRIDE_FILE=""
ACTIVE_IMPORT_CHECK_CONTAINER=""

_pending_backend_image_state_file() {
  if [ -n "${DALTON_DEPLOY_PENDING_IMAGE_FILE:-}" ]; then
    printf '%s' "$DALTON_DEPLOY_PENDING_IMAGE_FILE"
  else
    printf '%s/deploy_pending_image.state' "$(dirname "$DEPLOY_LOCK_FILE")"
  fi
}

_write_pending_backend_image_state() {
  local pre_ff="${1:-}" target="${2:-}" candidate="${3:-}" rollback="${4:-}" started_at="${5:-}" stage="${6:-pre_ff}" import_container="${7:-}"
  local state_file="" state_dir="" tmp_file=""
  if [ -z "$started_at" ]; then
    started_at="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  fi
  state_file=$(_pending_backend_image_state_file)
  state_dir=$(dirname "$state_file")
  mkdir -p "$state_dir" 2>/dev/null || return 1
  tmp_file=$(mktemp "${state_dir}/.deploy_pending_image.XXXXXX") || return 1
  {
    printf 'PENDING_PRE_FF=%s\n' "$pre_ff"
    printf 'PENDING_TARGET=%s\n' "$target"
    printf 'PENDING_CANDIDATE_TAG=%s\n' "$candidate"
    printf 'PENDING_ROLLBACK_TAG=%s\n' "$rollback"
    printf 'PENDING_STARTED_AT=%s\n' "$started_at"
    printf 'PENDING_STAGE=%s\n' "$stage"
    if [ -n "$import_container" ]; then
      printf 'PENDING_IMPORT_CHECK_CONTAINER=%s\n' "$import_container"
    fi
  } > "$tmp_file" || { rm -f "$tmp_file"; return 1; }
  mv -f "$tmp_file" "$state_file" || { rm -f "$tmp_file"; return 1; }
  return 0
}

_read_pending_backend_image_started_at() {
  local state_file="" line=""
  state_file=$(_pending_backend_image_state_file)
  if [ ! -f "$state_file" ] || [ -L "$state_file" ] || [ ! -r "$state_file" ]; then
    return 1
  fi
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    case "$line" in
      PENDING_STARTED_AT=*)
        printf '%s' "${line#PENDING_STARTED_AT=}"
        return 0
        ;;
    esac
  done < "$state_file"
  return 1
}

_clear_pending_backend_image_state() {
  local state_file="" rm_rc=0
  state_file=$(_pending_backend_image_state_file)
  if [ ! -e "$state_file" ] && [ ! -L "$state_file" ]; then
    return 0
  fi
  rm -f "$state_file" 2>/dev/null || rm_rc=$?
  if [ "$rm_rc" -ne 0 ] || [ -e "$state_file" ] || [ -L "$state_file" ]; then
    echo "ERROR: failed to remove pending backend image state file ${state_file} (rm_exit=${rm_rc})" >&2
    return 1
  fi
  return 0
}

_reject_if_pending_backend_image_state_exists() {
  local state_file="" line="" key="" val=""
  local st_pre_ff="" st_target="" st_cand="" st_rb="" st_import_container=""
  local image_ref="${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG}"
  state_file=$(_pending_backend_image_state_file)
  if [ ! -e "$state_file" ] && [ ! -L "$state_file" ]; then
    return 0
  fi
  echo "ERROR: pending backend image deploy state file exists at ${state_file}; refusing to deploy until resolved manually." >&2
  if [ -f "$state_file" ] && [ ! -L "$state_file" ] && [ -r "$state_file" ]; then
    echo "--- state file contents (${state_file}) ---" >&2
    cat "$state_file" >&2
    echo "--- end state file ---" >&2
    while IFS= read -r line || [ -n "$line" ]; do
      line="${line%$'\r'}"
      case "$line" in
        *=*) ;;
        *) continue ;;
      esac
      key="${line%%=*}"
      val="${line#*=}"
      case "$key" in
        PENDING_PRE_FF) st_pre_ff="$val" ;;
        PENDING_TARGET) st_target="$val" ;;
        PENDING_CANDIDATE_TAG) st_cand="$val" ;;
        PENDING_ROLLBACK_TAG) st_rb="$val" ;;
        PENDING_IMPORT_CHECK_CONTAINER) st_import_container="$val" ;;
      esac
    done < "$state_file"
  else
    echo "ERROR: state file ${state_file} is unreadable or not a regular file; inspect permissions/type before removing." >&2
  fi
  st_pre_ff="${st_pre_ff:-<PRE_FF>}"
  st_target="${st_target:-<TARGET>}"
  st_cand="${st_cand:-${BACKEND_IMAGE_REPO}:candidate-<TARGET[:12]>}"
  st_rb="${st_rb:-${BACKEND_IMAGE_REPO}:rollback-<PRE_FF[:12]>}"
  cat >&2 <<EOF
人工恢复步骤（在部署检出根目录执行: cd ${REPO_ROOT}）：
1. 核对当前代码提交：
     git rev-parse HEAD
2. 核对数据库三条 Alembic 迁移链版本（Dalton 链、上游链与 finance pack 链）：
     docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -Atc "SELECT version_num FROM alembic_version_dalton"
     docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -Atc "SELECT version_num FROM alembic_version"
     docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -Atc "SELECT version_num FROM alembic_version_finance"   # 表不存在时表示未建，不属异常
3. 核对当前 ${image_ref}、回退标签与候选标签指向的镜像：
     docker image inspect --format '{{.Id}} {{.RepoTags}}' "${image_ref}" "${st_rb}" "${st_cand}"
4. 按核对结果二选一恢复镜像标签并重建 backend 与 crawler：
   - 恢复旧版本（代码与双链迁移版本均匹配 PRE_FF=${st_pre_ff}）：
       git reset --keep "${st_pre_ff}"
       docker tag "${st_rb}" "${image_ref}"
       docker compose -f docker-compose.yml -f docker-compose.dalton.yml up -d --no-deps --force-recreate backend crawler
   - 切到候选版本（代码与双链迁移版本均匹配 TARGET=${st_target} 且候选镜像已验证）：
       docker tag "${st_cand}" "${image_ref}"
       docker compose -f docker-compose.yml -f docker-compose.dalton.yml up -d --no-deps --force-recreate backend crawler
5. 核验 backend (/health) 与 crawler (:8100/health) 均健康后，删除状态文件再重新执行部署：
     rm -f "${state_file}"
EOF
  if [ -n "$st_import_container" ]; then
    echo "注意：上次导入检查容器 ${st_import_container} 清理状态未确认，请先确认并清理：" >&2
    echo "     docker rm -f \"${st_import_container}\"" >&2
  fi
  return 1
}

_backend_compose_project_name() {
  local proj="" container=""
  for container in dalton-langalpha-backend-1 dalton-langalpha-edge-1; do
    proj=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$container" 2>/dev/null || true)
    proj="${proj%$'\r'}"
    if [ -n "$proj" ] && [ "$proj" != "<no value>" ] && [[ "$proj" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
      printf '%s' "$proj"
      return 0
    fi
  done
  if [ -n "${COMPOSE_PROJECT_NAME:-}" ] && [[ "${COMPOSE_PROJECT_NAME}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    printf '%s' "${COMPOSE_PROJECT_NAME}"
    return 0
  fi
  if [ -f "${REPO_ROOT}/.env" ]; then
    proj=$(awk '
      /^[[:space:]]*(export[[:space:]]+)?COMPOSE_PROJECT_NAME=/ {
        line = $0
        sub(/^[[:space:]]*(export[[:space:]]+)?COMPOSE_PROJECT_NAME=[[:space:]]*/, "", line)
        if (line ~ /^"/) { sub(/^"/, "", line); sub(/".*$/, "", line) }
        else if (line ~ /^'\''/) { sub(/^'\''/, "", line); sub(/'\''.*$/, "", line) }
        else { sub(/[[:space:]]*#.*$/, "", line); sub(/[[:space:]]+$/, "", line) }
        val = line
      }
      END { print val }
    ' "${REPO_ROOT}/.env")
    if [ -n "$proj" ] && [[ "$proj" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
      printf '%s' "$proj"
      return 0
    fi
  fi
  return 1
}

_populate_backend_compose_args() {
  local proj=""
  BACKEND_COMPOSE_ARGS=()
  BACKEND_COMPOSE_PROJECT=""
  proj=$(_backend_compose_project_name || true)
  if [ -n "$proj" ]; then
    BACKEND_COMPOSE_PROJECT="$proj"
    BACKEND_COMPOSE_ARGS+=(-p "$proj")
  fi
  BACKEND_COMPOSE_ARGS+=(-f docker-compose.yml -f docker-compose.dalton.yml)
  return 0
}

# Verify via `docker compose config --format json` piped over stdin (never shell vars or argv,
# keeping credentials out of process args and `bash -x` traces) that both `backend` and `crawler`
# resolve to the expected image (default dalton-langalpha-backend:latest).
# Extracts and prints ONLY project name, service names, and image fields in diagnostics.
_verify_backend_crawler_compose_config() {
  local expected_img="${1:-${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG}}"
  local py="" rc_file="" compose_rc=0 py_rc=0
  _populate_backend_compose_args || return 1
  py=$(_resolve_deploy_python) || return 1
  rc_file=$(mktemp "${TMPDIR:-/tmp}/dalton-compose-cfg-rc.XXXXXX") || return 1
  {
    local _c_rc=0
    docker compose "${BACKEND_COMPOSE_ARGS[@]}" config --format json 2>/dev/null || _c_rc=$?
    printf '%s\n' "$_c_rc" >"$rc_file"
  } | "$py" -B -c '
import json
import os
import sys

expected_raw, cli_proj, repo_root = sys.argv[1:4]

def norm_image(ref: str) -> str:
    s = str(ref or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in (chr(39), chr(34)):
        s = s[1:-1].strip()
    if not s:
        return ""
    if "@" in s:
        return s
    last_slash = s.rfind("/")
    last_colon = s.rfind(":")
    if last_colon > last_slash:
        return s
    return f"{s}:latest"

expected_img = norm_image(expected_raw)
raw_stdin = sys.stdin.read()
if not raw_stdin.strip():
    sys.exit(2)

try:
    parsed = json.loads(raw_stdin)
except Exception:
    proj_hint = cli_proj or os.path.basename(os.path.abspath(repo_root))
    print(
        f"ERROR: compose config verification failed (project={proj_hint}): invalid JSON output",
        file=sys.stderr,
    )
    sys.exit(1)

if not isinstance(parsed, dict):
    proj_hint = cli_proj or os.path.basename(os.path.abspath(repo_root))
    print(
        f"ERROR: compose config verification failed (project={proj_hint}): top-level JSON is not an object",
        file=sys.stderr,
    )
    sys.exit(1)

proj_name = str(parsed.get("name") or cli_proj or os.path.basename(os.path.abspath(repo_root))).strip()
services = parsed.get("services")
if not isinstance(services, dict):
    print(
        f"ERROR: compose config verification failed (project={proj_name}): missing services mapping",
        file=sys.stderr,
    )
    sys.exit(1)

service_names = sorted(str(k) for k in services.keys())
svc_info = {}
for sname in ("backend", "crawler"):
    sdata = services.get(sname)
    if isinstance(sdata, dict):
        svc_info[sname] = {
            "image": str(sdata.get("image") or "").strip(),
            "has_build": bool(sdata.get("build")),
        }

errors = []
for sname in ("backend", "crawler"):
    if sname not in svc_info:
        errors.append(f"service {sname} missing (services={service_names})")
        continue
    raw_img = str(svc_info[sname].get("image") or "").strip()
    has_build = bool(svc_info[sname].get("has_build"))
    if raw_img:
        resolved_img = norm_image(raw_img)
    elif sname == "backend" and has_build and proj_name:
        resolved_img = norm_image(f"{proj_name}-backend:latest")
    else:
        resolved_img = ""
    if resolved_img != expected_img:
        img_display = resolved_img or "<unset>"
        errors.append(
            f"service {sname} resolves to image {img_display}, expected {expected_img}"
        )

if errors:
    for err in errors:
        print(
            f"ERROR: compose config verification failed (project={proj_name}, services={service_names}): {err}",
            file=sys.stderr,
        )
    sys.exit(1)
sys.exit(0)
' "$expected_img" "$BACKEND_COMPOSE_PROJECT" "$REPO_ROOT" || py_rc=$?
  compose_rc=$(tr -d '[:space:]' <"$rc_file" 2>/dev/null || echo 1)
  rm -f "$rc_file"
  if ! [[ "$compose_rc" =~ ^[0-9]+$ ]]; then
    compose_rc=1
  fi
  if [ "$compose_rc" -ne 0 ]; then
    echo "ERROR: docker compose config failed before container recreate (project=${BACKEND_COMPOSE_PROJECT:-<default>}, exit=${compose_rc})" >&2
    return 1
  fi
  if [ "$py_rc" -ne 0 ]; then
    if [ "$py_rc" -eq 2 ]; then
      echo "ERROR: docker compose config returned empty JSON output (project=${BACKEND_COMPOSE_PROJECT:-<default>})" >&2
    fi
    return 1
  fi
  return 0
}

# Returns: 0 = crawler present, 1 = crawler not present, 2 = compose config error (must abort!).
_compose_has_crawler_strict() {
  local svcs="" rc=0
  _populate_backend_compose_args || return 2
  svcs=$(docker compose "${BACKEND_COMPOSE_ARGS[@]}" config --services 2>&1) || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "ERROR: docker compose config --services failed (exit=${rc}):" >&2
    if [ -n "$svcs" ]; then
      printf '%s\n' "$svcs" | tail -10 >&2
    fi
    return 2
  fi
  if printf '%s\n' "$svcs" | grep -qx crawler; then
    return 0
  fi
  return 1
}

apply_backend() {
  local out="" rc=0
  if [ "$RECREATE" = "1" ]; then
    _populate_backend_compose_args || return 1
    save_container_logs "backend" "dalton-langalpha-backend-1"
    out=$(docker compose "${BACKEND_COMPOSE_ARGS[@]}" up -d --no-deps --no-build backend 2>&1) || rc=$?
    [ -n "$out" ] && printf '%s\n' "$out" | tail -2
    if [ "$rc" -ne 0 ]; then
      echo "ERROR: docker compose up --no-build backend 失败 (exit=${rc})；若本机缺少后端镜像，请先通过远程构建或 --local-build 生成镜像后再执行部署" >&2
    fi
    return "$rc"
  fi
  docker restart dalton-langalpha-backend-1 >/dev/null
}

apply_crawler() {
  local out rc
  if [ "$RECREATE" = "1" ]; then
    _populate_backend_compose_args || return 1
    save_container_logs "crawler" "dalton-langalpha-crawler-1"
    out=$(docker compose "${BACKEND_COMPOSE_ARGS[@]}" up -d --no-deps --no-build crawler 2>&1)
    rc=$?
    if [ -n "$out" ]; then
      printf '%s\n' "$out" | tail -1
    fi
    return "$rc"
  elif docker ps -q --filter name=dalton-langalpha-crawler-1 | grep -q .; then
    docker restart dalton-langalpha-crawler-1 >/dev/null
  else
    _populate_backend_compose_args || return 1
    save_container_logs "crawler" "dalton-langalpha-crawler-1"
    out=$(docker compose "${BACKEND_COMPOSE_ARGS[@]}" up -d --no-deps --no-build crawler 2>&1)
    rc=$?
    if [ -n "$out" ]; then
      printf '%s\n' "$out" | tail -1
    fi
    return "$rc"
  fi
}

# Returns: 0 = image build inputs changed, 1 = unchanged, 2 = git diff error.
# Matches all non-source COPY inputs in scripts/dalton/Dockerfile.dalton (chart-render deps/config/patches + Python deps).
# Regular frontend app source edits under web/src/ do not trigger an image rebuild.
_backend_image_inputs_changed() {
  local base_ref="${1:-${PRE_FF:-}}" head_ref="${2:-HEAD}" rc=0
  if [ -z "$base_ref" ]; then
    return 1
  fi
  git diff --quiet "$base_ref" "$head_ref" -- \
    pyproject.toml \
    uv.lock \
    scripts/dalton/Dockerfile.dalton \
    libs/market-protocol/pyproject.toml \
    libs/chartkit/pyproject.toml \
    libs/edgar-engine/pyproject.toml \
    web/package.json \
    web/pnpm-lock.yaml \
    web/pnpm-workspace.yaml \
    web/patches/ \
    web/chart-render.html \
    web/vite.chart-render.config.js \
    web/postcss.config.js \
    'web/tsconfig*.json' \
    web/scripts/react-plugins.ts \
    web/scripts/vite-plugins/ \
    web/widget-render.html \
    web/vite.widget-render.config.js \
    2>/dev/null || rc=$?
  if [ "$rc" -eq 1 ]; then
    return 0
  elif [ "$rc" -eq 0 ]; then
    return 1
  fi
  return 2
}

# Broad path matcher for all three host-resident Python daemons (research-host,
# researchdata-bridge, host-task-daemon): any non-doc, non-test file under src/
# or scripts/dalton/ (including src/dalton/migrations/versions/), plus pyproject.toml / uv.lock
# and the data-task manifest files under plugins/dalton_data/data_jobs/.
# Prefer over-restarting over leaving stale code resident.
_is_python_host_daemon_affected_path() {
  local p="${1:-}"
  [ -n "$p" ] || return 1
  case "$p" in
    pyproject.toml|uv.lock)
      return 0
      ;;
    src/dalton/migrations/versions/*.py)
      return 0
      ;;
    plugins/dalton_data/data_jobs/*)
      return 0
      ;;
    src/*|scripts/dalton/*)
      ;;
    *)
      return 1
      ;;
  esac
  case "$p" in
    *.md|*.MD) return 1 ;;
    docs/*|*/docs/*) return 1 ;;
    web/*) return 1 ;;
    tests/*|*/tests/*|*/test_*.py|*_test.py|*/conftest.py) return 1 ;;
    *) return 0 ;;
  esac
}

_is_research_host_affected_path() {
  _is_python_host_daemon_affected_path "${1:-}"
}

_is_bridge_affected_path() {
  _is_python_host_daemon_affected_path "${1:-}"
}

_is_host_task_daemon_affected_path() {
  _is_python_host_daemon_affected_path "${1:-}"
}

# Resident Node service com.dalton.alphaengine-mcp (:8950).
# desktop-watchdog.sh runs periodically via launchd StartInterval=120, not as a resident daemon.
_is_alphaengine_mcp_affected_path() {
  local p="${1:-}"
  [ -n "$p" ] || return 1
  case "$p" in
    scripts/dalton/research_runtime/scripts/alphaengine-mcp/desktop-watchdog.sh)
      return 1
      ;;
    scripts/dalton/research_runtime/scripts/alphaengine-mcp/*.md|scripts/dalton/research_runtime/scripts/alphaengine-mcp/*.MD)
      return 1
      ;;
    scripts/dalton/research_runtime/scripts/alphaengine-mcp/*)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

# Enumerate changed paths with NUL delimiters and --no-renames so non-ASCII paths are
# never escaped and git mv out of scope still emits the original source path.
# Returns: 0 = affected files changed, 1 = unchanged, 2 = git diff error / missing base ref.
_host_daemon_code_changed() {
  local matcher="${1:-}" base_ref="${2:-${PRE_FF:-}}" head_ref="${3:-HEAD}"
  local tmp_out="" rc=0 p=""
  [ -n "$matcher" ] || return 2
  [ -n "$base_ref" ] || return 2
  tmp_out=$(mktemp "${TMPDIR:-/tmp}/dalton-diff-paths.XXXXXX") || return 2
  git diff -z --no-renames --name-only "$base_ref" "$head_ref" >"$tmp_out" 2>/dev/null || rc=$?
  if [ "$rc" -ne 0 ]; then
    rm -f "$tmp_out"
    return 2
  fi
  while IFS= read -r -d '' p; do
    [ -n "$p" ] || continue
    if "$matcher" "$p"; then
      rm -f "$tmp_out"
      return 0
    fi
  done <"$tmp_out"
  rm -f "$tmp_out"
  return 1
}

_research_host_code_changed() {
  _host_daemon_code_changed _is_research_host_affected_path "${1:-${PRE_FF:-}}" "${2:-HEAD}"
}

_bridge_code_changed() {
  _host_daemon_code_changed _is_bridge_affected_path "${1:-${PRE_FF:-}}" "${2:-HEAD}"
}

_host_task_daemon_code_changed() {
  _host_daemon_code_changed _is_host_task_daemon_affected_path "${1:-${PRE_FF:-}}" "${2:-HEAD}"
}

_alphaengine_mcp_code_changed() {
  _host_daemon_code_changed _is_alphaengine_mcp_affected_path "${1:-${PRE_FF:-}}" "${2:-HEAD}"
}

# Pending host daemon restart state file: records daemons skipped on drain timeout or
# unconfirmed undrain so the next deploy automatically retries even without new code changes.
_pending_host_restarts_file() {
  if [ -n "${DALTON_PENDING_HOST_RESTARTS_FILE:-}" ]; then
    printf '%s' "$DALTON_PENDING_HOST_RESTARTS_FILE"
  else
    printf '%s/deploy_pending_host_restarts.state' "$(dirname "$DEPLOY_LOCK_FILE")"
  fi
}

_has_pending_host_restart() {
  local svc="${1:-}" f="" line=""
  [ -n "$svc" ] || return 1
  f=$(_pending_host_restarts_file)
  [ -f "$f" ] || return 1
  while IFS= read -r line; do
    line="${line%$'\r'}"
    if [ "$line" = "$svc" ]; then
      return 0
    fi
  done <"$f"
  return 1
}

_add_pending_host_restart() {
  local svc="${1:-}" f="" dir="" tmp_f="" line=""
  [ -n "$svc" ] || return 1
  f=$(_pending_host_restarts_file)
  dir=$(dirname "$f")
  mkdir -p "$dir" || return 1
  tmp_f=$(mktemp "${dir}/.deploy_pending_host_restarts.XXXXXX") || return 1
  {
    if [ -f "$f" ]; then
      while IFS= read -r line; do
        line="${line%$'\r'}"
        [ -n "$line" ] && printf '%s\n' "$line"
      done <"$f"
    fi
    printf '%s\n' "$svc"
  } | LC_ALL=C sort -u >"$tmp_f" || { rm -f "$tmp_f"; return 1; }
  mv -f "$tmp_f" "$f" || { rm -f "$tmp_f"; return 1; }
  return 0
}

_clear_pending_host_restart() {
  local svc="${1:-}" f="" dir="" tmp_f="" line="" kept=0
  [ -n "$svc" ] || return 1
  f=$(_pending_host_restarts_file)
  [ -f "$f" ] || return 0
  dir=$(dirname "$f")
  tmp_f=$(mktemp "${dir}/.deploy_pending_host_restarts.XXXXXX") || return 1
  while IFS= read -r line; do
    line="${line%$'\r'}"
    if [ -n "$line" ] && [ "$line" != "$svc" ]; then
      printf '%s\n' "$line" >>"$tmp_f"
      kept=1
    fi
  done <"$f"
  if [ "$kept" = "1" ]; then
    mv -f "$tmp_f" "$f" || { rm -f "$tmp_f"; return 1; }
  else
    rm -f "$tmp_f" "$f"
  fi
  return 0
}

_list_pending_host_restarts() {
  local f="" line="" out=""
  f=$(_pending_host_restarts_file)
  if [ -f "$f" ]; then
    while IFS= read -r line; do
      line="${line%$'\r'}"
      [ -n "$line" ] || continue
      if [ -n "$out" ]; then
        out="${out},${line}"
      else
        out="$line"
      fi
    done <"$f"
  fi
  printf '%s' "${out:-none}"
}

_restore_backend_image_tag() {
  local image_ref="${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG}"
  if [ "${IMAGE_ROLLBACK_TAG_CREATED:-0}" != "1" ] || [ -z "${IMAGE_ROLLBACK_TAG:-}" ]; then
    echo "WARN: no backend image rollback tag recorded; cannot restore ${image_ref}" >&2
    return 1
  fi
  docker tag "$IMAGE_ROLLBACK_TAG" "$image_ref"
}

recreate_backend_and_crawler() {
  local out="" rc=0
  _verify_backend_crawler_compose_config "${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG}" || return 1
  save_container_logs "backend" "dalton-langalpha-backend-1"
  save_container_logs "crawler" "dalton-langalpha-crawler-1"
  out=$(docker compose "${BACKEND_COMPOSE_ARGS[@]}" up -d --no-deps --no-build --force-recreate backend crawler 2>&1) || rc=$?
  if [ -n "$out" ]; then
    printf '%s\n' "$out" | tail -3
  fi
  if [ "$rc" -ne 0 ]; then
    echo "ERROR: docker compose up --no-build --force-recreate backend crawler 失败 (exit=${rc})；若本机缺少后端镜像，请先通过远程构建或 --local-build 生成镜像后再执行部署" >&2
  fi
  return "$rc"
}

_get_docker_image_id() {
  local ref="${1:-}" out="" rc=0
  [ -n "$ref" ] || return 1
  out=$(docker image inspect --format '{{.Id}}' "$ref" 2>/dev/null) || rc=$?
  if [ "$rc" -ne 0 ]; then
    return 1
  fi
  out="${out%$'\r'}"
  case "$out" in
    ""|*$'\n'*|*$'\r'*) return 1 ;;
  esac
  printf '%s' "$out"
  return 0
}

_latest_image_matches_pre_build_id() {
  local image_ref="${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG}" cur_id=""
  [ -n "${IMAGE_PRE_BUILD_ID:-}" ] || return 1
  cur_id=$(_get_docker_image_id "$image_ref") || return 1
  [ "$cur_id" = "$IMAGE_PRE_BUILD_ID" ]
}

# Query import-check container state via Docker daemon.
# Returns:
#   0 = Docker daemon responded and container EXISTS
#   1 = Docker daemon responded and CONFIRMED container does NOT exist
#   2 = Docker daemon query failed / unreachable (status unknown)
_import_check_container_status() {
  local cname="${1:-}" out="" rc=0
  [ -n "$cname" ] || return 1
  out=$(docker inspect -f '{{.State.Status}}' "$cname" 2>&1) || rc=$?
  if [ "$rc" -eq 0 ]; then
    return 0
  fi
  case "$out" in
    *"No such object"*|*"No such container"*|*"no such object"*|*"no such container"*)
      return 1
      ;;
  esac
  return 2
}

# Stop and remove the named import-check container.
# Returns 0 ONLY when Docker daemon responds and confirms the container no longer exists.
# Returns 1 when container still exists after stop/kill/rm attempts.
# Returns 2 when Docker daemon query fails and existence cannot be confirmed.
_cleanup_import_check_container() {
  local cname="${1:-${ACTIVE_IMPORT_CHECK_CONTAINER:-}}" st_rc=0
  [ -n "$cname" ] || return 0
  _import_check_container_status "$cname" || st_rc=$?
  if [ "$st_rc" -eq 1 ]; then
    return 0
  fi
  if [ "$st_rc" -eq 2 ]; then
    echo "ERROR: cannot confirm cleanup of import check container ${cname} (docker inspect failed; daemon unreachable or error)" >&2
    return 2
  fi
  docker stop -t 2 "$cname" >/dev/null 2>&1 || true
  docker rm -f "$cname" >/dev/null 2>&1 || true
  st_rc=0
  _import_check_container_status "$cname" || st_rc=$?
  if [ "$st_rc" -eq 1 ]; then
    return 0
  fi
  if [ "$st_rc" -eq 2 ]; then
    echo "ERROR: cannot confirm cleanup of import check container ${cname} after stop/rm (docker inspect failed)" >&2
    return 2
  fi
  docker kill "$cname" >/dev/null 2>&1 || true
  docker rm -f "$cname" >/dev/null 2>&1 || true
  st_rc=0
  _import_check_container_status "$cname" || st_rc=$?
  if [ "$st_rc" -eq 1 ]; then
    return 0
  fi
  if [ "$st_rc" -eq 2 ]; then
    echo "ERROR: cannot confirm cleanup of import check container ${cname} after kill/rm (docker inspect failed)" >&2
    return 2
  fi
  echo "ERROR: import check container ${cname} still present after stop/kill/rm cleanup attempts" >&2
  return 1
}

# Prepare backend image rebuild state & rollback tag when inputs changed.
# Returns: 0 = rebuild needed & prepared, 2 = inputs unchanged (skip), 1 = error.
_prepare_backend_image_rebuild() {
  local diff_rc=0 eff_pre_ff="" eff_target="" short_pre_ff="" short_target="" image_ref=""

  _backend_image_inputs_changed "${PRE_FF:-}" HEAD || diff_rc=$?
  if [ "$diff_rc" -eq 2 ]; then
    echo "ERROR: git diff failed while checking backend image build inputs (exit=${diff_rc})" >&2
    return 1
  fi
  if [ "$diff_rc" -eq 1 ]; then
    IMAGE_REBUILD_NEEDED=0
    IMAGE_REBUILT=0
    return 2
  fi

  IMAGE_REBUILD_NEEDED=1
  IMAGE_PRE_BUILD_ID=""
  IMAGE_PROMOTING_REACHED=0
  IMAGE_IMPORT_CLEANUP_UNCERTAIN=0
  eff_pre_ff="${PRE_FF:-}"
  eff_target=$(git rev-parse HEAD 2>/dev/null || printf '%s' "${TARGET:-}")
  short_pre_ff="${eff_pre_ff:0:12}"
  short_target="${eff_target:0:12}"
  if [ -z "$short_pre_ff" ] || [ -z "$short_target" ]; then
    echo "ERROR: PRE_FF or TARGET is empty; cannot compute backend image candidate/rollback tags" >&2
    return 1
  fi
  if [ -z "${IMAGE_BUILD_STARTED_AT:-}" ]; then
    IMAGE_BUILD_STARTED_AT=$(_read_pending_backend_image_started_at || date -u '+%Y-%m-%dT%H:%M:%SZ')
  fi
  image_ref="${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG}"
  IMAGE_CANDIDATE_TAG="${BACKEND_IMAGE_REPO}:candidate-${short_target}"
  IMAGE_ROLLBACK_TAG="${BACKEND_IMAGE_REPO}:rollback-${short_pre_ff}"

  _populate_backend_compose_args || return 1

  if ! IMAGE_PRE_BUILD_ID=$(_get_docker_image_id "$image_ref"); then
    echo "ERROR: failed to inspect pre-build image ID for ${image_ref}" >&2
    return 1
  fi

  echo "$(date '+%T') backend image build inputs changed; tagging ${image_ref} -> ${IMAGE_ROLLBACK_TAG}"
  if ! docker tag "$image_ref" "$IMAGE_ROLLBACK_TAG"; then
    echo "ERROR: failed to tag rollback image ${IMAGE_ROLLBACK_TAG} from ${image_ref}" >&2
    return 1
  fi
  IMAGE_ROLLBACK_TAG_CREATED=1

  if ! _write_pending_backend_image_state "$eff_pre_ff" "$eff_target" "$IMAGE_CANDIDATE_TAG" "$IMAGE_ROLLBACK_TAG" "$IMAGE_BUILD_STARTED_AT" "building"; then
    echo "ERROR: failed to write pending backend image state file $(_pending_backend_image_state_file)" >&2
    return 1
  fi
  return 0
}

# Verify candidate backend image imports inside a named Compose container, then promote to :latest.
_verify_and_promote_backend_candidate() {
  local eff_pre_ff="${PRE_FF:-}" eff_target="" image_ref="${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG}"
  local check_out_file="" check_rc=0 check_out=""
  local candidate_override_file="" import_container_name="" cleanup_rc=0 promote_rc=0 deferred_sig="" actual_latest_id=""

  eff_target=$(git rev-parse HEAD 2>/dev/null || printf '%s' "${TARGET:-}")
  if ! _write_pending_backend_image_state "$eff_pre_ff" "$eff_target" "$IMAGE_CANDIDATE_TAG" "$IMAGE_ROLLBACK_TAG" "$IMAGE_BUILD_STARTED_AT" "checking"; then
    echo "ERROR: failed to update pending backend image state file to checking" >&2
    return 1
  fi

  check_out_file=$(mktemp "${TMPDIR:-/tmp}/dalton-img-check.XXXXXX") || {
    echo "ERROR: failed to create temp output file for backend image import check" >&2
    return 1
  }
  candidate_override_file=$(mktemp "${TMPDIR:-/tmp}/dalton-img-cand.XXXXXX") || {
    rm -f "$check_out_file"
    echo "ERROR: failed to create temp compose override file for backend image import check" >&2
    return 1
  }
  printf 'services:\n  backend:\n    image: "%s"\n' "$IMAGE_CANDIDATE_TAG" > "$candidate_override_file"
  ACTIVE_CANDIDATE_OVERRIDE_FILE="$candidate_override_file"
  import_container_name="dalton-import-check-$$"
  ACTIVE_IMPORT_CHECK_CONTAINER="$import_container_name"
  echo "$(date '+%T') verifying Python imports inside candidate image ${IMAGE_CANDIDATE_TAG} (container=${import_container_name}, timeout=${BACKEND_IMAGE_IMPORT_CHECK_TIMEOUT}s)"
  # The image installs the root package (ptc_agent) editable only when the entrypoint's
  # `uv run` starts; bare .venv python needs /app/src on its path, as the server has at runtime.
  _run_cmd_in_pgid_with_timeout "$BACKEND_IMAGE_IMPORT_CHECK_TIMEOUT" 0 "$check_out_file" \
    docker compose "${BACKEND_COMPOSE_ARGS[@]}" -f "$candidate_override_file" \
    run --rm --no-deps -T --name "$import_container_name" --entrypoint "" \
    -e PYTHONPATH=/app/src \
    backend /app/.venv/bin/python -B -c "$BACKEND_IMAGE_IMPORT_CHECK_CODE" || check_rc=$?
  cleanup_rc=0
  _cleanup_import_check_container "$import_container_name" || cleanup_rc=$?
  if [ "$cleanup_rc" -eq 0 ]; then
    ACTIVE_IMPORT_CHECK_CONTAINER=""
  else
    IMAGE_IMPORT_CLEANUP_UNCERTAIN=1
    _write_pending_backend_image_state \
      "$eff_pre_ff" \
      "$eff_target" \
      "$IMAGE_CANDIDATE_TAG" \
      "$IMAGE_ROLLBACK_TAG" \
      "$IMAGE_BUILD_STARTED_AT" \
      "import_check_cleanup_unconfirmed" \
      "$import_container_name" 2>/dev/null || true
    echo "ERROR: import check container ${import_container_name} cleanup could not be confirmed (rc=${cleanup_rc}); preserving state file and container name" >&2
  fi
  check_out=$(cat "$check_out_file" 2>/dev/null || true)
  rm -f "$check_out_file" "$candidate_override_file"
  ACTIVE_CANDIDATE_OVERRIDE_FILE=""
  if [ "$check_rc" -eq 124 ]; then
    echo "ERROR: rebuilt backend image import check timed out after ${BACKEND_IMAGE_IMPORT_CHECK_TIMEOUT}s (${IMAGE_CANDIDATE_TAG})" >&2
    if [ -n "$check_out" ]; then
      printf '%s\n' "$check_out" | tail -20 >&2
    fi
    return 1
  fi
  if [ "$check_rc" -ne 0 ]; then
    echo "ERROR: rebuilt backend image import check failed (exit=${check_rc}):" >&2
    if [ -n "$check_out" ]; then
      printf '%s\n' "$check_out" | tail -20 >&2
    fi
    return 1
  fi
  if [ "$cleanup_rc" -ne 0 ]; then
    return 1
  fi

  # Enter promoting stage: any error from here onward MUST preserve the state file and exit non-zero.
  # Persist "promoting" before touching :latest, and defer INT/TERM across tag promotion +
  # setting IMAGE_REBUILT=1 so a signal cannot leave :latest promoted with IMAGE_REBUILT=0.
  IMAGE_PROMOTING_REACHED=1
  if ! _write_pending_backend_image_state "$eff_pre_ff" "$eff_target" "$IMAGE_CANDIDATE_TAG" "$IMAGE_ROLLBACK_TAG" "$IMAGE_BUILD_STARTED_AT" "promoting"; then
    echo "ERROR: failed to update pending backend image state file to promoting; preserving state file" >&2
    return 1
  fi
  echo "$(date '+%T') promoting verified candidate ${IMAGE_CANDIDATE_TAG} -> ${image_ref}"
  DEFERRED_SIGNAL=""
  trap '_record_deferred_signal INT' INT
  trap '_record_deferred_signal TERM' TERM
  promote_rc=0
  docker tag "$IMAGE_CANDIDATE_TAG" "$image_ref" || promote_rc=$?
  if [ "$promote_rc" -eq 0 ]; then
    IMAGE_REBUILT=1
    if ! _write_pending_backend_image_state "$eff_pre_ff" "$eff_target" "$IMAGE_CANDIDATE_TAG" "$IMAGE_ROLLBACK_TAG" "$IMAGE_BUILD_STARTED_AT" "promoted"; then
      echo "WARN: failed to update pending backend image state file to promoted" >&2
    fi
  fi
  deferred_sig="${DEFERRED_SIGNAL:-}"
  DEFERRED_SIGNAL=""
  trap '_on_deploy_interrupt_signal INT' INT
  trap '_on_deploy_interrupt_signal TERM' TERM
  if [ -n "$deferred_sig" ]; then
    _on_deploy_interrupt_signal "$deferred_sig"
  fi
  if [ "$promote_rc" -ne 0 ]; then
    actual_latest_id=$(_get_docker_image_id "$image_ref" || true)
    echo "ERROR: failed to promote ${IMAGE_CANDIDATE_TAG} to ${image_ref} (exit=${promote_rc}, actual_latest_id=${actual_latest_id:-unknown}, pre_build_id=${IMAGE_PRE_BUILD_ID:-unknown}); preserving pending image state file" >&2
    return 1
  fi
  echo "backend image rebuilt and import check ok (${IMAGE_CANDIDATE_TAG} -> ${image_ref}, rollback=${IMAGE_ROLLBACK_TAG})"
  return 0
}

_rebuild_backend_image_if_needed() {
  local prep_rc=0 build_out_file="" build_rc=0 out=""
  local -a build_args=()

  _prepare_backend_image_rebuild || prep_rc=$?
  if [ "$prep_rc" -eq 2 ]; then
    return 0
  fi
  if [ "$prep_rc" -ne 0 ]; then
    return 1
  fi

  build_out_file=$(mktemp "${TMPDIR:-/tmp}/dalton-img-build.XXXXXX") || {
    echo "ERROR: failed to create temp output file for backend image build" >&2
    return 1
  }
  build_args=(--build-only --tag "$IMAGE_CANDIDATE_TAG")
  if [ -n "$BACKEND_COMPOSE_PROJECT" ]; then
    build_args+=(--project-name "$BACKEND_COMPOSE_PROJECT")
  fi
  echo "$(date '+%T') rebuilding backend candidate image ${IMAGE_CANDIDATE_TAG} sequentially via ${BACKEND_IMAGE_BUILD_SCRIPT} (timeout=${BACKEND_IMAGE_BUILD_TIMEOUT}s)"
  _run_cmd_in_pgid_with_timeout "$BACKEND_IMAGE_BUILD_TIMEOUT" 0 "$build_out_file" \
    env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy -u ALL_PROXY -u all_proxy \
    DALTON_PYPI_MIRROR="${DALTON_PYPI_MIRROR-https://pypi.tuna.tsinghua.edu.cn/simple}" \
    bash "$BACKEND_IMAGE_BUILD_SCRIPT" "${build_args[@]}" || build_rc=$?
  out=$(cat "$build_out_file" 2>/dev/null || true)
  rm -f "$build_out_file"
  if [ "$build_rc" -eq 124 ]; then
    echo "ERROR: backend image build timed out after ${BACKEND_IMAGE_BUILD_TIMEOUT}s (${IMAGE_CANDIDATE_TAG})" >&2
    if [ -n "$out" ]; then
      printf '%s\n' "$out" | tail -20 >&2
    fi
    return 1
  fi
  if [ "$build_rc" -ne 0 ]; then
    echo "ERROR: backend image build failed (exit=${build_rc}):" >&2
    if [ -n "$out" ]; then
      printf '%s\n' "$out" | tail -20 >&2
    fi
    return 1
  fi
  if [ -n "$out" ]; then
    printf '%s\n' "$out" | tail -5
  fi
  _verify_and_promote_backend_candidate
}

# Run remote_build.sh for a pinned commit and verify pulled artifacts locally.
# Does not touch git HEAD, :latest, live containers, web/releases/current, or gateway .deploy-current.
# On failure, cleans up newly created frontend/gateway staging directories and prints --local-build hint.
_run_remote_build_and_verify() {
  local target_commit="$1"
  local rel_dir="" short_target="" remote_script="" remote_out_file="" remote_rc=0 remote_out=""
  local gw_dir="" gw_rel_id="" rel_tree=""
  local -a remote_args=()

  rel_dir=$(_frontend_releases_dir)
  short_target="${target_commit:0:12}"
  short_target="${short_target:-deploy}"
  NEW_FRONTEND_RELEASE_ID="${short_target}-$(date -u +%Y%m%dT%H%M%SZ)-$$"
  ACTIVE_FRONTEND_RELEASE_DIR="${rel_dir}/${NEW_FRONTEND_RELEASE_ID}"
  if [ -e "$ACTIVE_FRONTEND_RELEASE_DIR" ] || [ -L "$ACTIVE_FRONTEND_RELEASE_DIR" ]; then
    echo "ERROR: frontend release directory already exists: ${ACTIVE_FRONTEND_RELEASE_DIR}; 可用 --local-build 在本机构建" >&2
    ACTIVE_FRONTEND_RELEASE_DIR=""
    return 1
  fi

  remote_args=(
    --commit "$target_commit"
    --frontend-out-dir "$ACTIVE_FRONTEND_RELEASE_DIR"
    --frontend-release-id "$NEW_FRONTEND_RELEASE_ID"
  )
  if [ "${IMAGE_REBUILD_NEEDED:-0}" = "1" ]; then
    _populate_backend_compose_args || {
      cleanup_frontend_staging || true
      return 1
    }
    remote_args+=(--backend-tag "$IMAGE_CANDIDATE_TAG" --skip-import-check)
    if [ -n "${BACKEND_COMPOSE_PROJECT:-}" ]; then
      remote_args+=(--project-name "$BACKEND_COMPOSE_PROJECT")
    fi
  fi
  if [ "${DEPLOY_GATEWAY:-0}" = "1" ]; then
    gw_dir=$(_gateway_dir)
    rm -rf "${gw_dir}/.deploy-staging" 2>/dev/null || true
    GATEWAY_RELEASE_SEQ=$(( ${GATEWAY_RELEASE_SEQ:-0} + 1 ))
    gw_rel_id="rel-$(date -u +%Y%m%dT%H%M%SZ)-$$-${GATEWAY_RELEASE_SEQ}"
    ACTIVE_GATEWAY_STAGING_DIR="${gw_dir}/.deploy-releases/${gw_rel_id}"
    STAGED_GATEWAY_RELEASE_ID="$gw_rel_id"
    remote_args+=(--gateway-out-dir "$ACTIVE_GATEWAY_STAGING_DIR")
  fi

  remote_script=$(_resolve_remote_build_script)
  if [ ! -f "$remote_script" ]; then
    echo "ERROR: 远程构建脚本不存在 (${remote_script})，已中止部署（生产检出与线上服务未改动）；可用 --local-build 在本机构建" >&2
    cleanup_frontend_staging || true
    cleanup_gateway_staging || true
    return 1
  fi

  remote_out_file=$(mktemp "${TMPDIR:-/tmp}/dalton-remote-build.XXXXXX") || {
    echo "ERROR: failed to create temp output file for remote build; 可用 --local-build 在本机构建" >&2
    cleanup_frontend_staging || true
    cleanup_gateway_staging || true
    return 1
  }
  echo "$(date '+%T') running remote build via ${remote_script} (commit=${short_target}, backend_image=${IMAGE_REBUILD_NEEDED:-0}, frontend=1, gateway=${DEPLOY_GATEWAY:-0}, timeout=${REMOTE_BUILD_TIMEOUT}s)"
  _run_cmd_in_pgid_with_timeout "$REMOTE_BUILD_TIMEOUT" 0 "$remote_out_file" \
    env DALTON_REPO_ROOT="$REPO_ROOT" \
    DALTON_PYPI_MIRROR="${DALTON_PYPI_MIRROR-https://pypi.tuna.tsinghua.edu.cn/simple}" \
    bash "$remote_script" "${remote_args[@]}" || remote_rc=$?
  remote_out=$(cat "$remote_out_file" 2>/dev/null || true)
  rm -f "$remote_out_file"
  if [ "$remote_rc" -ne 0 ]; then
    if [ "$remote_rc" -eq 124 ]; then
      echo "ERROR: 远程构建超时 (${REMOTE_BUILD_TIMEOUT}s)，已中止部署（生产检出与线上服务未改动）；可用 --local-build 在本机构建" >&2
    else
      echo "ERROR: 远程构建失败 (exit=${remote_rc})，已中止部署（生产检出与线上服务未改动）；可用 --local-build 在本机构建" >&2
    fi
    [ -n "$remote_out" ] && printf '%s\n' "$remote_out" | tail -20 >&2
    cleanup_frontend_staging || true
    cleanup_gateway_staging || true
    return 1
  fi
  [ -n "$remote_out" ] && printf '%s\n' "$remote_out" | tail -10

  if [ "${IMAGE_REBUILD_NEEDED:-0}" = "1" ]; then
    if ! _get_docker_image_id "$IMAGE_CANDIDATE_TAG" >/dev/null; then
      echo "ERROR: 远程构建完成后本机未找到候选镜像 ${IMAGE_CANDIDATE_TAG}，已中止部署（生产检出与线上服务未改动）；可用 --local-build 在本机构建" >&2
      cleanup_frontend_staging || true
      cleanup_gateway_staging || true
      return 1
    fi
  fi
  if ! _is_servable_frontend_release_dir "$ACTIVE_FRONTEND_RELEASE_DIR"; then
    echo "ERROR: 远程构建拉回的前端静态包不完整 (${ACTIVE_FRONTEND_RELEASE_DIR})，已中止部署（生产检出与线上服务未改动）；可用 --local-build 在本机构建" >&2
    cleanup_frontend_staging || true
    cleanup_gateway_staging || true
    return 1
  fi
  if [ "${DEPLOY_GATEWAY:-0}" = "1" ]; then
    rel_tree="${TARGET_GATEWAY_TREE:-}"
    if [ -z "$rel_tree" ]; then
      rel_tree=$(git rev-parse "${target_commit}:integrations/dalton-channel-gateway" 2>/dev/null || true)
    fi
    if [ -n "$rel_tree" ]; then
      if ! printf '%s\n' "$rel_tree" > "${ACTIVE_GATEWAY_STAGING_DIR}/.deploy-tree"; then
        echo "ERROR: failed to write release tree hash to ${ACTIVE_GATEWAY_STAGING_DIR}/.deploy-tree; 可用 --local-build 在本机构建" >&2
        cleanup_frontend_staging || true
        cleanup_gateway_staging || true
        return 1
      fi
    fi
    if ! verify_gateway_release_import "$ACTIVE_GATEWAY_STAGING_DIR"; then
      echo "ERROR: 远程构建拉回的渠道网关产物在本机 Node 导入校验失败，已中止部署（生产检出与线上服务未改动）；可用 --local-build 在本机构建" >&2
      cleanup_frontend_staging || true
      cleanup_gateway_staging || true
      return 1
    fi
  fi
  REMOTE_BUILD_DONE=1
  return 0
}

recreate_edge() {
  local up_out="" out="" rc=0
  _populate_edge_compose_args || return 1
  save_container_logs "edge" "dalton-langalpha-edge-1"
  up_out=$(mktemp "${TMPDIR:-/tmp}/dalton-edge-up.XXXXXX") || return 1
  if [ "${#EDGE_COMPOSE_ARGS[@]}" -gt 0 ]; then
    _run_cmd_in_pgid_with_timeout "$EDGE_COMPOSE_TIMEOUT" 0 "$up_out" docker compose "${EDGE_COMPOSE_ARGS[@]}" up -d --no-deps --force-recreate edge || rc=$?
  else
    _run_cmd_in_pgid_with_timeout "$EDGE_COMPOSE_TIMEOUT" 0 "$up_out" docker compose up -d --no-deps --force-recreate edge || rc=$?
  fi
  out=$(cat "$up_out" 2>/dev/null || true)
  rm -f "$up_out"
  [ -n "$out" ] && printf '%s\n' "$out" | tail -2
  if [ "$rc" -eq 124 ]; then
    echo "ERROR: docker compose edge recreate timed out after ${EDGE_COMPOSE_TIMEOUT}s" >&2
  fi
  return "$rc"
}

wait_backend_health() {
  local ok=0 code rc i
  # The production backend takes ~90s+ to serve after a recreate (entrypoint migrations + uv run),
  # and longer under VM memory pressure; 11-30 D10 reverted on a too-short wait. Default ~10 min.
  local tries="${DALTON_BACKEND_HEALTH_WAIT_TRIES:-200}"
  case "$tries" in ''|*[!0-9]*|0) tries=200 ;; esac
  for i in $(seq 1 "$tries"); do
    if health; then
      ok=1
      break
    fi
    [ "$i" -lt "$tries" ] && sleep 3
  done
  code=$(curl -s -m3 --noproxy '*' -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/health)
  rc=$?
  echo "backend health ${code:-000}"
  [ "$ok" = "1" ] && [ "$rc" -eq 0 ] && [ "$code" = "200" ]
}

wait_crawler_health() {
  local ok=0 out rc i
  # the crawler takes ~15s to start serving; retry up to 45s before calling it unreachable
  for i in $(seq 1 15); do
    if docker exec dalton-langalpha-backend-1 sh -c 'curl -sf -m3 -o /dev/null http://crawler:8100/health' 2>/dev/null; then
      ok=1
      break
    fi
    [ "$i" -lt 15 ] && sleep 3
  done
  out=$(docker exec dalton-langalpha-backend-1 sh -c 'curl -sf -m5 -o /dev/null -w "crawler health %{http_code}\n" http://crawler:8100/health' 2>/dev/null)
  rc=$?
  if [ "$rc" -eq 0 ] && [ -n "$out" ]; then
    printf '%s\n' "$out"
  else
    echo "crawler health: unreachable"
  fi
  [ "$ok" = "1" ] && [ "$rc" -eq 0 ]
}

wait_edge_ready() {
  local caddyfile="${1:-${REPO_ROOT}/deploy/dalton/Caddyfile}"
  local ok=0 deadline now remaining max_time i
  deadline=$(( $(date +%s) + EDGE_WAIT_TIMEOUT ))
  for i in $(seq 1 "$EDGE_WAIT_TIMEOUT"); do
    now=$(date +%s)
    remaining=$(( deadline - now ))
    [ "$remaining" -le 0 ] && break
    max_time=2
    [ "$remaining" -lt "$max_time" ] && max_time="$remaining"
    if edge_ready "$max_time" "$caddyfile"; then
      if [ "$(date +%s)" -le "$deadline" ]; then
        ok=1
      fi
      break
    fi
    [ "$(date +%s)" -ge "$deadline" ] && break
    [ "$i" -lt "$EDGE_WAIT_TIMEOUT" ] && sleep 1
  done
  [ "$ok" = "1" ]
}

_gateway_dir() {
  printf '%s/integrations/dalton-channel-gateway' "$REPO_ROOT"
}

_gateway_deployed_tree_file() {
  printf '%s/.deploy-deployed-tree' "$(_gateway_dir)"
}

_gateway_pending_file() {
  printf '%s/.deploy-gateway-pending' "$(_gateway_dir)"
}

_write_gateway_pending() {
  local val="${1:-pending}" f="" tmp=""
  f=$(_gateway_pending_file)
  [ -d "$(dirname "$f")" ] || return 1
  tmp="${f}.tmp.$$"
  if ! printf '%s\n' "$val" > "$tmp"; then
    rm -f "$tmp" 2>/dev/null || true
    return 1
  fi
  if ! mv -f "$tmp" "$f"; then
    rm -f "$tmp" 2>/dev/null || true
    return 1
  fi
  return 0
}

_clear_gateway_pending() {
  local f=""
  f=$(_gateway_pending_file)
  if [ -e "$f" ] || [ -L "$f" ]; then
    rm -f "$f" || return 1
  fi
  return 0
}

_read_gateway_deployed_tree() {
  local f="" val=""
  f=$(_gateway_deployed_tree_file)
  [ -f "$f" ] && [ -r "$f" ] || return 1
  IFS= read -r val < "$f" || [ -n "$val" ] || return 1
  val="${val%$'\r'}"
  case "$val" in
    ""|*[[:space:]]*) return 1 ;;
  esac
  printf '%s' "$val"
}

_read_release_tree_file() {
  local f="${1:-}" val=""
  [ -n "$f" ] && [ -f "$f" ] && [ -r "$f" ] || return 1
  IFS= read -r val < "$f" || [ -n "$val" ] || return 1
  val="${val%$'\r'}"
  case "$val" in
    ""|*[[:space:]]*) return 1 ;;
  esac
  printf '%s' "$val"
}

_write_gateway_deployed_tree() {
  local tree_hash="${1:-}" f="" tmp=""
  [ -n "$tree_hash" ] || return 1
  f=$(_gateway_deployed_tree_file)
  [ -d "$(dirname "$f")" ] || return 1
  tmp="${f}.tmp.$$"
  if ! printf '%s\n' "$tree_hash" > "$tmp"; then
    rm -f "$tmp" 2>/dev/null || true
    return 1
  fi
  if ! mv -f "$tmp" "$f"; then
    rm -f "$tmp" 2>/dev/null || true
    return 1
  fi
  return 0
}

_atomic_replace_symlink() {
  local target_rel="$1" current_link="$2"
  local tmp_link="${current_link}.tmp.$$" py=""
  py=$(_resolve_deploy_python) || return 1
  rm -f "$tmp_link" || return 1
  if ! ln -s "$target_rel" "$tmp_link"; then
    rm -f "$tmp_link" 2>/dev/null || true
    return 1
  fi
  if ! "$py" -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' "$tmp_link" "$current_link"; then
    rm -f "$tmp_link" 2>/dev/null || true
    return 1
  fi
  return 0
}

_atomic_swap_paths() {
  local path_a="${1:-}" path_b="${2:-}" py=""
  [ -n "$path_a" ] && [ -n "$path_b" ] || return 1
  py=$(_resolve_deploy_python) || return 1
  "$py" - "$path_a" "$path_b" <<'PY'
import ctypes
import errno
import os
import sys

a = os.fsencode(sys.argv[1])
b = os.fsencode(sys.argv[2])
if sys.platform == "darwin":
    RENAME_SWAP = 0x00000002
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    libc.renamex_np.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    libc.renamex_np.restype = ctypes.c_int
    rc = libc.renamex_np(a, b, RENAME_SWAP)
    if rc != 0:
        err = ctypes.get_errno()
        print(
            f"ERROR: renamex_np(RENAME_SWAP) failed ({sys.argv[1]} <-> {sys.argv[2]}): [Errno {err}] {os.strerror(err)}",
            file=sys.stderr,
        )
        sys.exit(1)
elif sys.platform.startswith("linux"):
    AT_FDCWD = -100
    RENAME_EXCHANGE = 2
    libc = ctypes.CDLL(None, use_errno=True)
    if not hasattr(libc, "renameat2"):
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
    if not hasattr(libc, "renameat2"):
        print("ERROR: renameat2 not available in libc on Linux", file=sys.stderr)
        sys.exit(1)
    libc.renameat2.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    libc.renameat2.restype = ctypes.c_int
    rc = libc.renameat2(AT_FDCWD, a, AT_FDCWD, b, RENAME_EXCHANGE)
    if rc != 0:
        err = ctypes.get_errno()
        if err == errno.ENOSYS:
            print("ERROR: renameat2(RENAME_EXCHANGE) returned ENOSYS", file=sys.stderr)
        else:
            print(
                f"ERROR: renameat2(RENAME_EXCHANGE) failed ({sys.argv[1]} <-> {sys.argv[2]}): [Errno {err}] {os.strerror(err)}",
                file=sys.stderr,
            )
        sys.exit(1)
else:
    print(f"ERROR: unsupported platform for _atomic_swap_paths: {sys.platform}", file=sys.stderr)
    sys.exit(1)
PY
}

_frontend_releases_dir() {
  printf '%s/web/releases' "$REPO_ROOT"
}

_frontend_current_link() {
  printf '%s/current' "$(_frontend_releases_dir)"
}

_is_valid_frontend_release_id() {
  local rel_id="${1:-}"
  [ -n "$rel_id" ] || return 1
  case "$rel_id" in
    .|..|current|*/*|.*) return 1 ;;
  esac
  [[ "$rel_id" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]
}

_read_frontend_current_release() {
  local cur_link="" target=""
  cur_link=$(_frontend_current_link)
  [ -L "$cur_link" ] || return 1
  target=$(readlink "$cur_link" 2>/dev/null || true)
  _is_valid_frontend_release_id "$target" || return 1
  printf '%s' "$target"
}

_read_frontend_build_id() {
  local rel_dir="${1:-}" py=""
  [ -n "$rel_dir" ] && [ -s "${rel_dir}/version.json" ] || return 1
  py=$(_resolve_deploy_python) || return 1
  "$py" -c 'import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
build = data.get("build") if isinstance(data, dict) else None
if not isinstance(build, str) or not build.strip():
    sys.exit(1)
print(build.strip(), end="")' "${rel_dir}/version.json" 2>/dev/null
}

_read_frontend_release_tag() {
  local rel_dir="${1:-}" py=""
  [ -n "$rel_dir" ] && [ -s "${rel_dir}/version.json" ] || return 1
  py=$(_resolve_deploy_python) || return 1
  "$py" -c 'import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
rel = data.get("release") if isinstance(data, dict) else None
if not isinstance(rel, str) or not rel.strip():
    sys.exit(1)
print(rel.strip(), end="")' "${rel_dir}/version.json" 2>/dev/null
}

_is_servable_legacy_dist_dir() {
  local rel_dir="${1:-}"
  [ -n "$rel_dir" ] && [ -d "$rel_dir" ] && [ ! -L "$rel_dir" ] \
    && [ -s "${rel_dir}/index.html" ] && [ -d "${rel_dir}/assets" ] && [ -s "${rel_dir}/help/index.html" ]
}

_is_servable_frontend_release_dir() {
  local rel_dir="${1:-}"
  _is_servable_legacy_dist_dir "$rel_dir" && [ -s "${rel_dir}/version.json" ]
}

_is_complete_frontend_release_dir() {
  _is_servable_frontend_release_dir "${1:-}"
}

_finalize_frontend_version_manifest() {
  local rel_dir="${1:-}" rel_id="${2:-}" legacy_mode="${3:-0}" py=""
  [ -n "$rel_dir" ] && [ -d "$rel_dir" ] || return 1
  rel_id="${rel_id:-$(basename "$rel_dir")}"
  py=$(_resolve_deploy_python) || return 1
  "$py" - "$rel_dir" "$rel_id" "$legacy_mode" <<'PY'
import datetime
import hashlib
import json
import os
import re
import sys
from pathlib import Path

rel_dir = Path(sys.argv[1])
rel_id = sys.argv[2].strip()
legacy_mode = sys.argv[3] == "1"
version_file = rel_dir / "version.json"
index_file = rel_dir / "index.html"
assets_dir = rel_dir / "assets"
help_dir = rel_dir / "help"

payload = {}
if version_file.is_file():
    try:
        loaded = json.loads(version_file.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            payload = loaded
    except Exception:
        payload = {}

entry_raw = payload.get("entry") or payload.get("build")
if not isinstance(entry_raw, str) or not entry_raw.strip():
    if not legacy_mode:
        print(f"ERROR: missing valid build/entry id in {version_file}", file=sys.stderr)
        sys.exit(1)
    legacy_ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    legacy_tag = rel_id if rel_id.startswith("legacy-") else f"legacy-{legacy_ts}"
    detected_entry = ""
    if index_file.is_file():
        html = index_file.read_text(encoding="utf-8", errors="replace")
        for match in re.finditer(r'src=["\']/assets/([^"\'?#]+)["\']', html):
            cand = match.group(1).strip()
            if cand and "/" not in cand and (assets_dir / cand).is_file():
                detected_entry = cand
                break
    entry_id = detected_entry or legacy_tag
    payload["legacy_generated"] = True
    payload["legacy_id"] = legacy_tag
else:
    entry_id = entry_raw.strip()

hasher = hashlib.sha256()
if help_dir.is_dir():
    for root, dirs, files in os.walk(help_dir):
        dirs.sort()
        for name in sorted(files):
            fp = Path(root) / name
            if fp.is_symlink() or not fp.is_file():
                continue
            rel = fp.relative_to(help_dir).as_posix()
            hasher.update(rel.encode("utf-8"))
            hasher.update(b"\0")
            hasher.update(fp.read_bytes())
            hasher.update(b"\0")
help_hash = hasher.hexdigest()[:16]

composite_build = f"{entry_id}+help-{help_hash}@{rel_id}"
payload["entry"] = entry_id
# Legacy copied JS reads only `build`; keep `build == entry` during legacy migration so
# existing browsers do not show false stale-build prompts, while `release` still carries
# the unique legacy release identity verified by check_public_edge.sh.
payload["build"] = entry_id if legacy_mode else composite_build
payload["help_hash"] = help_hash
payload["release_id"] = rel_id
payload["release"] = composite_build

tmp = version_file.with_name(f"version.json.tmp.{os.getpid()}")
tmp.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
os.replace(tmp, version_file)
PY
}

_is_active_frontend_release_dir() {
  local dir="${1:-}" rel_dir="" cur_id="" base=""
  [ -n "$dir" ] || return 1
  rel_dir=$(_frontend_releases_dir)
  cur_id=$(_read_frontend_current_release || true)
  [ -n "$cur_id" ] || return 1
  base=$(basename "$dir")
  if [ "$dir" = "${rel_dir}/${cur_id}" ] || [ "$base" = "$cur_id" ]; then
    return 0
  fi
  return 1
}

# One-time migration from legacy web/dist into web/releases/legacy-<ts>-<pid> with
# web/releases/current pointing at it. Keeps web/dist intact on disk so rollback to a
# pre-releases compose/Caddyfile still works without rebuilding.
ensure_frontend_releases_initialized() {
  local rel_dir="" cur_link="" cur_id="" legacy_dist="" legacy_id="" legacy_dir=""
  rel_dir=$(_frontend_releases_dir)
  cur_link=$(_frontend_current_link)
  if [ -L "$rel_dir" ]; then
    echo "ERROR: ${rel_dir} must be a real directory, not a symlink" >&2
    return 1
  fi
  if [ -e "$rel_dir" ] && [ ! -d "$rel_dir" ]; then
    echo "ERROR: ${rel_dir} exists and is not a directory" >&2
    return 1
  fi
  mkdir -p "$rel_dir" || return 1
  cur_id=$(_read_frontend_current_release || true)
  if [ -n "$cur_id" ] && _is_servable_frontend_release_dir "${rel_dir}/${cur_id}"; then
    PREV_FRONTEND_RELEASE_ID="$cur_id"
    return 0
  fi
  legacy_dist="${REPO_ROOT}/web/dist"
  if _is_servable_legacy_dist_dir "$legacy_dist"; then
    legacy_id="legacy-$(date -u +%Y%m%dT%H%M%SZ)-$$"
    legacy_dir="${rel_dir}/${legacy_id}"
    if ! mkdir "$legacy_dir" || ! cp -Rp "${legacy_dist}/." "${legacy_dir}/"; then
      rm -rf "$legacy_dir" 2>/dev/null || true
      echo "ERROR: failed to migrate ${legacy_dist} into ${legacy_dir}" >&2
      return 1
    fi
    if ! _finalize_frontend_version_manifest "$legacy_dir" "$legacy_id" 1; then
      rm -rf "$legacy_dir" 2>/dev/null || true
      echo "ERROR: failed to finalize version.json for migrated release ${legacy_dir}" >&2
      return 1
    fi
    if ! _record_own_frontend_assets "$legacy_dir"; then
      rm -rf "$legacy_dir" 2>/dev/null || true
      echo "ERROR: failed to record asset manifest for migrated release ${legacy_dir}" >&2
      return 1
    fi
    if ! _is_servable_frontend_release_dir "$legacy_dir"; then
      rm -rf "$legacy_dir" 2>/dev/null || true
      echo "ERROR: migrated frontend release incomplete: ${legacy_dir}" >&2
      return 1
    fi
    if ! _atomic_replace_symlink "$legacy_id" "$cur_link"; then
      rm -rf "$legacy_dir" 2>/dev/null || true
      echo "ERROR: failed to set ${cur_link} -> ${legacy_id}" >&2
      return 1
    fi
    PREV_FRONTEND_RELEASE_ID="$legacy_id"
    echo "$(date '+%T') migrated legacy web/dist into web/releases/${legacy_id} (web/dist preserved)"
  fi
  return 0
}

_record_own_frontend_assets() {
  local rel_dir="${1:-}" py=""
  [ -n "$rel_dir" ] && [ -d "${rel_dir}/assets" ] || return 1
  py=$(_resolve_deploy_python) || return 1
  "$py" - "$rel_dir" <<'PY'
import os
import sys
from pathlib import Path

rel_dir = Path(sys.argv[1])
pagefind_hashed_suffixes = (".pf_fragment", ".pf_index", ".pf_meta", ".pf_filter")
own = []
for sub in ("assets", "help/_astro", "help/pagefind"):
    root_dir = rel_dir / sub
    if not root_dir.is_dir() or root_dir.is_symlink():
        continue
    for cur_root, dirs, files in os.walk(root_dir):
        dirs.sort()
        for name in sorted(files):
            fp = Path(cur_root) / name
            if fp.is_symlink() or not fp.is_file():
                continue
            if sub == "help/pagefind" and not name.endswith(pagefind_hashed_suffixes):
                continue
            own.append(fp.relative_to(rel_dir).as_posix())
own.sort()
manifest = rel_dir / ".deploy-own-assets"
with manifest.open("w", encoding="utf-8") as fh:
    fh.write("# format=v2\n")
    for item in own:
        fh.write(f"{item}\n")
PY
}

# Copy (hard-link with copy fallback) a release's own hashed files under assets/,
# help/_astro/, and content-addressed help/pagefind/ files (*.pf_fragment, *.pf_index,
# *.pf_meta, *.pf_filter) into target_dir without overwriting target files, so open tabs
# loading old (or rolled-back new) lazy chunks/search shards never hit 404 and assets do
# not accumulate unboundedly across generations.
_carry_over_hashed_assets() {
  local src_dir="${1:-}" dst_dir="${2:-}" py=""
  [ -n "$src_dir" ] && [ -n "$dst_dir" ] || return 0
  [ "$src_dir" != "$dst_dir" ] || return 0
  [ -d "$src_dir" ] && [ -d "$dst_dir" ] || return 0
  py=$(_resolve_deploy_python) || return 1
  "$py" - "$src_dir" "$dst_dir" <<'PY'
import os
import re
import shutil
import sys
from pathlib import Path

src_dir = Path(sys.argv[1])
dst_dir = Path(sys.argv[2])
# Match Vite (-<hash>.<ext>) or Astro/hashed (.<hash>.<ext>) filenames in top-level assets/.
top_asset_hashed_re = re.compile(r"(?:-[A-Za-z0-9_-]+|\.[A-Za-z0-9_-]{6,})\.[A-Za-z0-9]+$")
pagefind_hashed_suffixes = (".pf_fragment", ".pf_index", ".pf_meta", ".pf_filter")


def _scan_sub(sub: str, only_pagefind_hashed: bool = False) -> list[str]:
    found = []
    sub_dir = src_dir / sub
    if not sub_dir.is_dir() or sub_dir.is_symlink():
        return found
    for cur_root, dirs, files in os.walk(sub_dir):
        dirs.sort()
        for name in sorted(files):
            fp = Path(cur_root) / name
            if fp.is_symlink() or not fp.is_file():
                continue
            if only_pagefind_hashed and not name.endswith(pagefind_hashed_suffixes):
                continue
            found.append(fp.relative_to(src_dir).as_posix())
    return found


manifest = src_dir / ".deploy-own-assets"
candidates = []
if manifest.is_file():
    lines = [raw.strip() for raw in manifest.read_text(encoding="utf-8").splitlines() if raw.strip()]
    is_v2 = bool(lines and lines[0] == "# format=v2")
    for line in lines:
        if line.startswith("#"):
            continue
        if "/" not in line:
            candidates.append(f"assets/{line}")
        else:
            candidates.append(line)
    # Legacy r2 manifests only listed assets/ files; supplement with help/_astro and hashed help/pagefind.
    if not is_v2:
        candidates.extend(_scan_sub("help/_astro"))
        candidates.extend(_scan_sub("help/pagefind", only_pagefind_hashed=True))
else:
    candidates.extend(_scan_sub("assets"))
    candidates.extend(_scan_sub("help/_astro"))
    candidates.extend(_scan_sub("help/pagefind", only_pagefind_hashed=True))

seen = set()
for rel in candidates:
    if not rel or rel in seen or rel.startswith("/") or "\\" in rel:
        continue
    seen.add(rel)
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        continue
    if parts[0] == "assets":
        if len(parts) == 2 and not top_asset_hashed_re.search(parts[1]):
            continue
    elif len(parts) >= 3 and parts[0] == "help" and parts[1] == "_astro":
        pass
    elif len(parts) >= 3 and parts[0] == "help" and parts[1] == "pagefind":
        if not parts[-1].endswith(pagefind_hashed_suffixes):
            continue
    else:
        continue
    src = src_dir / rel
    dst = dst_dir / rel
    if src.is_symlink() or not src.is_file():
        continue
    if dst.exists() or dst.is_symlink():
        continue
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        tmp_dst = dst.with_name(f".{dst.name}.tmp.{os.getpid()}")
        try:
            shutil.copy2(src, tmp_dst)
            os.replace(tmp_dst, dst)
        except Exception:
            try:
                if tmp_dst.exists() or tmp_dst.is_symlink():
                    tmp_dst.unlink()
            except OSError:
                pass
            raise
PY
}

_carry_over_prev_hashed_assets() {
  _carry_over_hashed_assets "${1:-}" "${2:-}"
}

cleanup_frontend_staging() {
  local rel_dir="" rc=0
  rel_dir=$(_frontend_releases_dir)
  rm -f "${rel_dir}/current.tmp.$$" 2>/dev/null || true
  if [ -n "${ACTIVE_FRONTEND_RELEASE_DIR:-}" ] && { [ -e "${ACTIVE_FRONTEND_RELEASE_DIR}" ] || [ -L "${ACTIVE_FRONTEND_RELEASE_DIR}" ]; }; then
    if _is_active_frontend_release_dir "${ACTIVE_FRONTEND_RELEASE_DIR}"; then
      ACTIVE_FRONTEND_RELEASE_DIR=""
    else
      rm -rf "${ACTIVE_FRONTEND_RELEASE_DIR}" || rc=$?
    fi
  fi
  if [ "$rc" -eq 0 ]; then
    ACTIVE_FRONTEND_RELEASE_DIR=""
  fi
  return "$rc"
}

switch_frontend_from_staging() {
  local rel_dir="" cur_link="" new_id="${NEW_FRONTEND_RELEASE_ID:-}" new_dir="" cur_id=""
  rel_dir=$(_frontend_releases_dir)
  cur_link=$(_frontend_current_link)
  new_dir="${ACTIVE_FRONTEND_RELEASE_DIR:-${rel_dir}/${new_id}}"
  if ! _is_valid_frontend_release_id "$new_id" || ! _is_servable_frontend_release_dir "$new_dir"; then
    echo "ERROR: frontend release directory incomplete: ${new_dir:-unset}" >&2
    return 1
  fi
  cur_id=$(_read_frontend_current_release || true)
  if [ -n "$cur_id" ] && [ "$cur_id" != "$new_id" ]; then
    PREV_FRONTEND_RELEASE_ID="$cur_id"
  fi
  # Reuse the single atomic symlink replacement helper shared with channel-gateway
  if ! _atomic_replace_symlink "$new_id" "$cur_link"; then
    echo "ERROR: failed to atomically switch ${cur_link} -> ${new_id}" >&2
    return 1
  fi
  ACTIVE_FRONTEND_RELEASE_DIR=""
  FRONTEND_SWITCHED=1
  return 0
}

restore_frontend_from_prev() {
  local rel_dir="" cur_link="" prev_id="${PREV_FRONTEND_RELEASE_ID:-}" active_id=""
  rel_dir=$(_frontend_releases_dir)
  cur_link=$(_frontend_current_link)
  FRONTEND_CARRY_OVER_FAILED=0
  if ! _is_valid_frontend_release_id "$prev_id" || ! _is_servable_frontend_release_dir "${rel_dir}/${prev_id}"; then
    echo "ERROR: previous frontend release unavailable for rollback: ${prev_id:-unset}" >&2
    FRONTEND_REVERT_STATE="restore_failed"
    return 1
  fi
  # Before switching current back, carry over the outgoing new release's hashed assets
  # (assets/, help/_astro/, and hashed help/pagefind/) into prev_id so browsers that fetched
  # the new HTML during public edge checks keep receiving 200 after rollback.
  active_id=$(_read_frontend_current_release || printf '%s' "${NEW_FRONTEND_RELEASE_ID:-}")
  if [ -n "$active_id" ] && [ "$active_id" != "$prev_id" ] && [ -d "${rel_dir}/${active_id}" ]; then
    if ! _carry_over_hashed_assets "${rel_dir}/${active_id}" "${rel_dir}/${prev_id}"; then
      FRONTEND_CARRY_OVER_FAILED=1
      echo "WARN: failed to carry over outgoing release (${active_id}) hashed assets into ${prev_id}; restoring current to ${prev_id} and preserving ${active_id}" >&2
    fi
  fi
  if ! _atomic_replace_symlink "$prev_id" "$cur_link"; then
    echo "ERROR: failed to atomically restore ${cur_link} -> ${prev_id}" >&2
    FRONTEND_REVERT_STATE="restore_failed"
    return 1
  fi
  FRONTEND_SWITCHED=0
  FRONTEND_REVERT_STATE="reverted"
  return 0
}

prune_old_frontend_releases() {
  local keep="${1:-$FRONTEND_KEEP_RELEASES}" rel_dir="" cur_id="" prev_id="" py="" local_lock=0 rc=0
  _ensure_deploy_lock_held || return 1
  local_lock="$_ENSURED_LOCAL_LOCK"
  if [ "$local_lock" = "1" ]; then
    trap '_on_deploy_interrupt_signal INT' INT
    trap '_on_deploy_interrupt_signal TERM' TERM
  fi
  rel_dir=$(_frontend_releases_dir)
  if [ ! -d "$rel_dir" ]; then
    if [ "$local_lock" = "1" ]; then
      trap - INT TERM
      release_deploy_lock || true
    fi
    return 0
  fi
  cur_id=$(_read_frontend_current_release || true)
  prev_id="${PREV_FRONTEND_RELEASE_ID:-}"
  if ! py=$(_resolve_deploy_python); then
    if [ "$local_lock" = "1" ]; then
      trap - INT TERM
      release_deploy_lock || true
    fi
    return 1
  fi
  "$py" - "$rel_dir" "$keep" "$cur_id" "$prev_id" <<'PY' || rc=$?
import os
import shutil
import sys

rel_dir, keep_raw, cur_id, prev_id = sys.argv[1:5]
keep = max(1, int(keep_raw))
pinned = {x for x in (cur_id, prev_id) if x}
protected = set()
pin_dir = os.path.join(rel_dir, ".pinned-releases")
if os.path.isdir(pin_dir):
    for pin_name in os.listdir(pin_dir):
        if pin_name and not pin_name.startswith("."):
            protected.add(pin_name)

dirs = []
for name in os.listdir(rel_dir):
    if name == "current" or name.startswith("."):
        continue
    full = os.path.join(rel_dir, name)
    if os.path.islink(full) or not os.path.isdir(full):
        continue
    st = os.stat(full)
    dirs.append((st.st_mtime_ns, name, full))

dirs.sort(key=lambda item: (item[0], item[1]), reverse=True)
kept = set(pinned)
for _mtime, name, _full in dirs:
    if len(kept) >= keep:
        break
    kept.add(name)
kept.update(protected)

for _mtime, name, full in dirs:
    if name not in kept:
        shutil.rmtree(full)
PY
  if [ "$local_lock" = "1" ]; then
    trap - INT TERM
    release_deploy_lock || true
  fi
  return "$rc"
}

manual_switch_frontend_release() {
  local rel_id="${1:-}" rel_dir="" cur_link="" cur_id="" local_lock=0 rc=0
  _ensure_deploy_lock_held || return 1
  local_lock="$_ENSURED_LOCAL_LOCK"
  if [ "$local_lock" = "1" ]; then
    trap '_on_deploy_interrupt_signal INT' INT
    trap '_on_deploy_interrupt_signal TERM' TERM
  fi
  rel_dir=$(_frontend_releases_dir)
  cur_link=$(_frontend_current_link)
  if ! _is_valid_frontend_release_id "$rel_id" || ! _is_servable_frontend_release_dir "${rel_dir}/${rel_id}"; then
    echo "ERROR: manual_switch_frontend_release: invalid or incomplete release '${rel_id}' under ${rel_dir}" >&2
    if [ "$local_lock" = "1" ]; then
      trap - INT TERM
      release_deploy_lock || true
    fi
    return 1
  fi
  cur_id=$(_read_frontend_current_release || true)
  if [ -n "$cur_id" ] && [ "$cur_id" != "$rel_id" ] && [ -d "${rel_dir}/${cur_id}" ]; then
    if ! _carry_over_hashed_assets "${rel_dir}/${cur_id}" "${rel_dir}/${rel_id}"; then
      echo "ERROR: manual_switch_frontend_release: failed to carry over hashed assets from ${cur_id} into ${rel_id}; aborting switch" >&2
      if [ "$local_lock" = "1" ]; then
        trap - INT TERM
        release_deploy_lock || true
      fi
      return 1
    fi
  fi
  if ! _atomic_replace_symlink "$rel_id" "$cur_link"; then
    rc=1
  else
    echo "switched ${cur_link} -> ${rel_id}"
  fi
  if [ "$local_lock" = "1" ]; then
    trap - INT TERM
    release_deploy_lock || true
  fi
  return "$rc"
}

manual_build_frontend_release() {
  local rel_dir="" cur_id="" short_head="" new_id="" new_dir="" local_lock=0 build_out_file="" build_rc=0
  _ensure_deploy_lock_held || return 1
  local_lock="$_ENSURED_LOCAL_LOCK"
  if [ "$local_lock" = "1" ]; then
    trap '_on_deploy_interrupt_signal INT' INT
    trap '_on_deploy_interrupt_signal TERM' TERM
  fi
  if ! cd "$REPO_ROOT"; then
    if [ "$local_lock" = "1" ]; then
      trap - INT TERM
      release_deploy_lock || true
    fi
    return 1
  fi
  if ! ensure_frontend_releases_initialized; then
    if [ "$local_lock" = "1" ]; then
      trap - INT TERM
      release_deploy_lock || true
    fi
    return 1
  fi
  rel_dir=$(_frontend_releases_dir)
  cur_id=$(_read_frontend_current_release || true)
  short_head=$(git rev-parse --short=12 HEAD 2>/dev/null || echo "manual")
  new_id="${short_head}-$(date -u +%Y%m%dT%H%M%SZ)-$$"
  new_dir="${rel_dir}/${new_id}"
  build_out_file=$(mktemp "${TMPDIR:-/tmp}/dalton-manual-fe-build.XXXXXX") || {
    if [ "$local_lock" = "1" ]; then
      trap - INT TERM
      release_deploy_lock || true
    fi
    return 1
  }
  ACTIVE_FRONTEND_RELEASE_DIR="$new_dir"
  ACTIVE_STEP_OUT_FILE="$build_out_file"
  build_rc=0
  if _spawn_in_new_pgid "$build_out_file" bash scripts/dalton/build_frontend_prod.sh --require-supabase --out-dir "$new_dir"; then
    wait "$ACTIVE_STEP_CHILD_PID" || build_rc=$?
    ACTIVE_STEP_CHILD_PID=""
    ACTIVE_STEP_PGID=""
  else
    build_rc=1
  fi
  cat "$build_out_file" 2>/dev/null || true
  rm -f "$build_out_file"
  ACTIVE_STEP_OUT_FILE=""
  if [ "$build_rc" -ne 0 ] || ! _is_servable_frontend_release_dir "$new_dir"; then
    rm -rf "$new_dir" 2>/dev/null || true
    ACTIVE_FRONTEND_RELEASE_DIR=""
    if [ "$local_lock" = "1" ]; then
      trap - INT TERM
      release_deploy_lock || true
    fi
    return 1
  fi
  if ! _finalize_frontend_version_manifest "$new_dir" "$new_id" 0 \
     || ! _record_own_frontend_assets "$new_dir"; then
    rm -rf "$new_dir" 2>/dev/null || true
    ACTIVE_FRONTEND_RELEASE_DIR=""
    if [ "$local_lock" = "1" ]; then
      trap - INT TERM
      release_deploy_lock || true
    fi
    return 1
  fi
  if [ -n "$cur_id" ] && [ -d "${rel_dir}/${cur_id}" ]; then
    if ! _carry_over_hashed_assets "${rel_dir}/${cur_id}" "$new_dir"; then
      rm -rf "$new_dir" 2>/dev/null || true
      ACTIVE_FRONTEND_RELEASE_DIR=""
      if [ "$local_lock" = "1" ]; then
        trap - INT TERM
        release_deploy_lock || true
      fi
      return 1
    fi
  fi
  if ! _atomic_replace_symlink "$new_id" "$(_frontend_current_link)"; then
    rm -rf "$new_dir" 2>/dev/null || true
    ACTIVE_FRONTEND_RELEASE_DIR=""
    if [ "$local_lock" = "1" ]; then
      trap - INT TERM
      release_deploy_lock || true
    fi
    return 1
  fi
  ACTIVE_FRONTEND_RELEASE_DIR=""
  echo "built and activated web/releases/${new_id}"
  if [ "$local_lock" = "1" ]; then
    trap - INT TERM
    release_deploy_lock || true
  fi
  return 0
}

_is_active_gateway_release_path() {
  local dir="${1:-}" gw_dir="" live_rel="" live_dir="" cand_real="" live_real="" rel_from_gw=""
  [ -n "$dir" ] || return 1
  gw_dir=$(_gateway_dir)
  [ -L "${gw_dir}/.deploy-current" ] || return 1
  live_rel=$(readlink "${gw_dir}/.deploy-current" 2>/dev/null || true)
  [ -n "$live_rel" ] || return 1
  if [ -n "${STAGED_GATEWAY_RELEASE_ID:-}" ] && [ ".deploy-releases/${STAGED_GATEWAY_RELEASE_ID}" = "$live_rel" ]; then
    return 0
  fi
  rel_from_gw="${dir#"${gw_dir}/"}"
  if [ "$rel_from_gw" = "$live_rel" ]; then
    return 0
  fi
  case "$live_rel" in
    /*) live_dir="$live_rel" ;;
    *) live_dir="${gw_dir}/${live_rel}" ;;
  esac
  if [ -d "$dir" ] && [ -d "$live_dir" ]; then
    cand_real=$(cd "$dir" 2>/dev/null && pwd -P || true)
    live_real=$(cd "$live_dir" 2>/dev/null && pwd -P || true)
    if [ -n "$cand_real" ] && [ "$cand_real" = "$live_real" ]; then
      return 0
    fi
  fi
  return 1
}

_join_by_comma_space() {
  local out="" item=""
  for item in "$@"; do
    if [ -z "$out" ]; then
      out="$item"
    else
      out="${out}, ${item}"
    fi
  done
  printf '%s' "$out"
}

_describe_gateway_disk_state() {
  local _prefer_prev="${1:-0}" _cur_head="${2:-}"
  local gw_dir="" current_target="" d="" known_tree="" pending_state="否"
  local -a missing=() complete_releases=() other_saved=()
  local missing_str="" complete_str="无" other_str="无" layout_desc="" dist_kind="" nm_kind=""
  gw_dir=$(_gateway_dir)
  if [ -L "${gw_dir}/.deploy-current" ]; then
    current_target=$(readlink "${gw_dir}/.deploy-current" 2>/dev/null || true)
  fi
  if [ ! -f "${gw_dir}/dist/index.mjs" ]; then
    missing+=("dist")
  fi
  if [ ! -d "${gw_dir}/node_modules" ]; then
    missing+=("node_modules")
  fi
  if [ -L "${gw_dir}/dist" ] && [ "$(readlink "${gw_dir}/dist" 2>/dev/null)" = ".deploy-current/dist" ] \
     && [ -L "${gw_dir}/node_modules" ] && [ "$(readlink "${gw_dir}/node_modules" 2>/dev/null)" = ".deploy-current/node_modules" ]; then
    layout_desc="symlink -> .deploy-current/*"
  elif [ -d "${gw_dir}/dist" ] && [ ! -L "${gw_dir}/dist" ] \
       && [ -d "${gw_dir}/node_modules" ] && [ ! -L "${gw_dir}/node_modules" ]; then
    layout_desc="真实目录 dist 与 node_modules"
  else
    dist_kind="缺失"
    nm_kind="缺失"
    if [ -L "${gw_dir}/dist" ]; then
      dist_kind="symlink($(readlink "${gw_dir}/dist" 2>/dev/null || true))"
    elif [ -e "${gw_dir}/dist" ]; then
      dist_kind="真实目录"
    fi
    if [ -L "${gw_dir}/node_modules" ]; then
      nm_kind="symlink($(readlink "${gw_dir}/node_modules" 2>/dev/null || true))"
    elif [ -e "${gw_dir}/node_modules" ]; then
      nm_kind="真实目录"
    fi
    layout_desc="非标准布局(dist=${dist_kind}, node_modules=${nm_kind})"
  fi
  case "$current_target" in
    .deploy-releases/*)
      known_tree=$(_read_release_tree_file "${gw_dir}/${current_target}/.deploy-tree" || true)
      ;;
  esac
  if [ -z "$known_tree" ]; then
    known_tree=$(_read_gateway_deployed_tree || true)
  fi
  if [ -f "$(_gateway_pending_file)" ]; then
    pending_state="是"
  fi
  for d in "${gw_dir}"/.deploy-releases/*; do
    if [ -d "$d" ]; then
      if [ -f "${d}/dist/index.mjs" ] && [ -d "${d}/node_modules" ]; then
        complete_releases+=("${d#"${REPO_ROOT}/"}")
      else
        other_saved+=("${d#"${REPO_ROOT}/"}")
      fi
    fi
  done
  for d in "${gw_dir}"/.deploy-legacy-backup-* "${gw_dir}/.deploy-prev" "${gw_dir}"/.deploy-failed.*; do
    if [ -d "$d" ]; then
      other_saved+=("${d#"${REPO_ROOT}/"}")
    fi
  done
  if [ "${#complete_releases[@]}" -gt 0 ]; then
    complete_str=$(_join_by_comma_space "${complete_releases[@]}")
  fi
  if [ "${#other_saved[@]}" -gt 0 ]; then
    other_str=$(_join_by_comma_space "${other_saved[@]}")
  fi
  if [ "${#missing[@]}" -gt 0 ]; then
    missing_str=$(_join_by_comma_space "${missing[@]}")
    printf '不完整（缺失: %s；.deploy-current=%s；布局: %s；已知树哈希: %s；pending=%s；可恢复完整 release: %s；其他保留路径: %s）' \
      "$missing_str" "${current_target:-未设置}" "$layout_desc" "${known_tree:-未知}" "$pending_state" "$complete_str" "$other_str"
    return 0
  fi
  printf '完整（dist/index.mjs 与 node_modules 均存在；.deploy-current=%s；布局: %s；已知树哈希: %s；pending=%s；可恢复完整 release: %s；其他保留路径: %s）' \
    "${current_target:-未设置}" "$layout_desc" "${known_tree:-未知}" "$pending_state" "$complete_str" "$other_str"
}

cleanup_gateway_staging() {
  local gw_dir="" rc=0
  gw_dir=$(_gateway_dir)
  if [ -n "${ACTIVE_GATEWAY_STAGING_DIR:-}" ] && [ -e "${ACTIVE_GATEWAY_STAGING_DIR}" ]; then
    if _is_active_gateway_release_path "${ACTIVE_GATEWAY_STAGING_DIR}"; then
      ACTIVE_GATEWAY_STAGING_DIR=""
      STAGED_GATEWAY_RELEASE_ID=""
    else
      rm -rf "${ACTIVE_GATEWAY_STAGING_DIR}" || rc=$?
    fi
  fi
  if [ -e "${gw_dir}/.deploy-staging" ]; then
    rm -rf "${gw_dir}/.deploy-staging" || rc=$?
  fi
  if [ "$rc" -eq 0 ]; then
    ACTIVE_GATEWAY_STAGING_DIR=""
    STAGED_GATEWAY_RELEASE_ID=""
  fi
  return "$rc"
}

ACTIVE_STEP_WATCHDOG_PID=""
ACTIVE_STEP_TIMEOUT_MARKER=""

_stop_active_step_watchdog() {
  if [ -n "${ACTIVE_STEP_WATCHDOG_PID:-}" ]; then
    kill -KILL "${ACTIVE_STEP_WATCHDOG_PID}" 2>/dev/null || true
    _wait_pid_ignoring_signals "${ACTIVE_STEP_WATCHDOG_PID}" || true
    ACTIVE_STEP_WATCHDOG_PID=""
  fi
  if [ -n "${ACTIVE_STEP_TIMEOUT_MARKER:-}" ]; then
    rm -f "${ACTIVE_STEP_TIMEOUT_MARKER}" 2>/dev/null || true
    ACTIVE_STEP_TIMEOUT_MARKER=""
  fi
}

_spawn_in_new_pgid() {
  local out_file="$1" py=""
  shift
  py=$(_resolve_deploy_python) || return 1
  "$py" -c 'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' "$@" 9>&- >"$out_file" 2>&1 &
  ACTIVE_STEP_CHILD_PID=$!
  ACTIVE_STEP_PGID="$ACTIVE_STEP_CHILD_PID"
}

_run_cmd_in_pgid_with_timeout() {
  local timeout_sec="${1:-120}" ignore_signals="${2:-0}" out_file="$3"
  shift 3
  local py="" marker="" rc=0 timed_out=0 child_pid="" child_pgid=""
  py=$(_resolve_deploy_python) || return 1
  marker=$(mktemp "${TMPDIR:-/tmp}/dalton-step-timeout.XXXXXX") || return 1
  rm -f "$marker"
  ACTIVE_STEP_OUT_FILE="$out_file"
  ACTIVE_STEP_TIMEOUT_MARKER="$marker"
  if ! _spawn_in_new_pgid "$out_file" "$@"; then
    ACTIVE_STEP_OUT_FILE=""
    ACTIVE_STEP_TIMEOUT_MARKER=""
    return 1
  fi
  child_pid="$ACTIVE_STEP_CHILD_PID"
  child_pgid="${ACTIVE_STEP_PGID:-$child_pid}"
  "$py" - "$timeout_sec" "$child_pgid" "$child_pid" "$marker" 9>&- >/dev/null 2>&1 <<'PY' &
import os, signal, sys, time
signal.signal(signal.SIGINT, signal.SIG_IGN)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
try:
    os.setsid()
except OSError:
    pass
timeout_sec = float(sys.argv[1])
pgid = int(sys.argv[2])
pid = int(sys.argv[3])
marker = sys.argv[4]

def _alive() -> bool:
    for fn, target in ((os.killpg, pgid), (os.kill, pid)):
        try:
            fn(target, 0)
            return True
        except ProcessLookupError:
            pass
        except PermissionError:
            return True
    return False

deadline = time.monotonic() + timeout_sec
while time.monotonic() < deadline:
    if not _alive():
        sys.exit(0)
    time.sleep(min(0.05, max(0.01, deadline - time.monotonic())))

if not _alive():
    sys.exit(0)
try:
    with open(marker, "w", encoding="utf-8") as fh:
        fh.write("timeout\n")
except OSError:
    pass
for fn, target in ((os.killpg, pgid), (os.kill, pid)):
    try:
        fn(target, signal.SIGTERM)
    except OSError:
        pass
term_deadline = time.monotonic() + 2.0
while time.monotonic() < term_deadline:
    if not _alive():
        sys.exit(0)
    time.sleep(0.05)
for fn, target in ((os.killpg, pgid), (os.kill, pid)):
    try:
        fn(target, signal.SIGKILL)
    except OSError:
        pass
kill_deadline = time.monotonic() + 5.0
while time.monotonic() < kill_deadline:
    if not _alive():
        sys.exit(0)
    time.sleep(0.05)
PY
  ACTIVE_STEP_WATCHDOG_PID=$!

  if [ "$ignore_signals" = "1" ]; then
    _wait_pid_ignoring_signals "$child_pid" || rc=$?
  else
    wait "$child_pid" || rc=$?
  fi

  if [ -f "$marker" ]; then
    timed_out=1
  fi
  _stop_active_step_watchdog
  if [ "$timed_out" = "1" ]; then
    _terminate_active_step_pgid "$child_pid" "$child_pgid"
    rc=124
  fi
  ACTIVE_STEP_CHILD_PID=""
  ACTIVE_STEP_PGID=""
  ACTIVE_STEP_OUT_FILE=""
  return "$rc"
}

_terminate_active_step_pgid() {
  local pid="${1:-}" pgid="${2:-}" py="" killer_pid=""
  [ -n "$pid" ] || return 0
  pgid="${pgid:-$pid}"
  kill -TERM -- "-${pgid}" 2>/dev/null || true
  kill -TERM "$pid" 2>/dev/null || true
  py=$(_resolve_deploy_python 2>/dev/null || true)
  if [ -n "$py" ]; then
    "$py" - "$pgid" "$pid" 9>&- >/dev/null 2>&1 <<'PY' &
import os, signal, sys, time
signal.signal(signal.SIGINT, signal.SIG_IGN)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
try:
    os.setsid()
except OSError:
    pass
pgid, pid = int(sys.argv[1]), int(sys.argv[2])
time.sleep(5.0)
for fn, target in ((os.killpg, pgid), (os.kill, pid)):
    try:
        fn(target, signal.SIGKILL)
    except OSError:
        pass
PY
    killer_pid=$!
  fi
  _wait_pid_ignoring_signals "$pid" || true
  if [ -n "$killer_pid" ]; then
    kill -KILL "$killer_pid" 2>/dev/null || true
    _wait_pid_ignoring_signals "$killer_pid" || true
  fi
  if [ -n "$py" ]; then
    # Run PGID reaper in its own session ignoring INT/TERM so a second multicast signal
    # to the caller's process group cannot abort waiting for build descendants to exit.
    "$py" - "$pgid" 9>&- >/dev/null 2>&1 <<'PY' &
import os, signal, sys, time
signal.signal(signal.SIGINT, signal.SIG_IGN)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
try:
    os.setsid()
except OSError:
    pass
pgid = int(sys.argv[1])

def _pgid_alive() -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

if not _pgid_alive():
    sys.exit(0)
try:
    os.killpg(pgid, signal.SIGTERM)
except OSError:
    pass
deadline = time.monotonic() + 3.0
while time.monotonic() < deadline:
    if not _pgid_alive():
        sys.exit(0)
    time.sleep(0.05)
try:
    os.killpg(pgid, signal.SIGKILL)
except OSError:
    pass
kill_deadline = time.monotonic() + 5.0
while time.monotonic() < kill_deadline:
    if not _pgid_alive():
        sys.exit(0)
    time.sleep(0.05)
PY
    local reaper_pid=$!
    _wait_pid_ignoring_signals "$reaper_pid" || true
  fi
}

_on_deploy_interrupt_signal() {
  local sig="${1:-TERM}" code=143 gw_dir="" live_rel="" fe_cur=""
  # Defer any subsequent INT/TERM signals so PGID cleanup and first-rollout rollback
  # finish atomically instead of being aborted mid-way by a second signal.
  trap '_record_deferred_signal INT' INT
  trap '_record_deferred_signal TERM' TERM
  [ "$sig" = "INT" ] && code=130
  if [ -n "${ACTIVE_REEXEC_CHILD_PID:-}" ]; then
    # Backgrounded children in non-interactive shells ignore SIGINT, so always forward SIGTERM.
    kill -TERM "${ACTIVE_REEXEC_CHILD_PID}" 2>/dev/null || true
    _wait_pid_ignoring_signals "${ACTIVE_REEXEC_CHILD_PID}" || true
    ACTIVE_REEXEC_CHILD_PID=""
    if [ -n "${ACTIVE_REEXEC_TMP_DIR:-}" ] && [ -e "${ACTIVE_REEXEC_TMP_DIR}" ]; then
      rm -rf "${ACTIVE_REEXEC_TMP_DIR}" 2>/dev/null || true
      ACTIVE_REEXEC_TMP_DIR=""
    fi
    release_deploy_lock || true
    echo "ERROR: deploy interrupted by SIG${sig} while re-executed child was running" >&2
    exit "$code"
  fi
  _stop_active_step_watchdog
  if [ -n "${ACTIVE_SLEEP_PID:-}" ]; then
    kill -TERM "${ACTIVE_SLEEP_PID}" 2>/dev/null || true
    _wait_pid_ignoring_signals "${ACTIVE_SLEEP_PID}" || true
    ACTIVE_SLEEP_PID=""
  fi
  if [ -n "${ACTIVE_STEP_CHILD_PID:-}" ]; then
    _terminate_active_step_pgid "${ACTIVE_STEP_CHILD_PID}" "${ACTIVE_STEP_PGID:-$ACTIVE_STEP_CHILD_PID}"
    ACTIVE_STEP_CHILD_PID=""
    ACTIVE_STEP_PGID=""
  fi
  if [ -n "${ACTIVE_IMPORT_CHECK_CONTAINER:-}" ]; then
    local _ic_rc=0
    _cleanup_import_check_container "${ACTIVE_IMPORT_CHECK_CONTAINER}" || _ic_rc=$?
    if [ "$_ic_rc" -eq 0 ]; then
      ACTIVE_IMPORT_CHECK_CONTAINER=""
    else
      IMAGE_IMPORT_CLEANUP_UNCERTAIN=1
      echo "ERROR: import check container ${ACTIVE_IMPORT_CHECK_CONTAINER} cleanup unconfirmed after SIG${sig} (rc=${_ic_rc}); preserving container name and pending image state file" >&2
      if [ -n "${IMAGE_CANDIDATE_TAG:-}" ]; then
        _write_pending_backend_image_state \
          "${PRE_FF:-}" \
          "${TARGET:-}" \
          "${IMAGE_CANDIDATE_TAG}" \
          "${IMAGE_ROLLBACK_TAG:-}" \
          "${IMAGE_BUILD_STARTED_AT:-}" \
          "import_check_cleanup_unconfirmed" \
          "${ACTIVE_IMPORT_CHECK_CONTAINER}" 2>/dev/null || true
      fi
    fi
  fi
  if [ -n "${ACTIVE_STEP_OUT_FILE:-}" ] && [ -e "${ACTIVE_STEP_OUT_FILE}" ]; then
    rm -f "${ACTIVE_STEP_OUT_FILE}" 2>/dev/null || true
    ACTIVE_STEP_OUT_FILE=""
  fi
  if [ -n "${ACTIVE_CANDIDATE_OVERRIDE_FILE:-}" ] && [ -e "${ACTIVE_CANDIDATE_OVERRIDE_FILE}" ]; then
    rm -f "${ACTIVE_CANDIDATE_OVERRIDE_FILE}" 2>/dev/null || true
    ACTIVE_CANDIDATE_OVERRIDE_FILE=""
  fi
  if [ "${RESEARCH_HOST_DRAINED:-0}" = "1" ] || [ "${RESEARCH_HOST_RESTART_INITIATED:-0}" = "1" ]; then
    _add_pending_host_restart "research_host" 2>/dev/null || true
    if _ensure_research_host_not_draining; then
      if [ "${RESEARCH_HOST_UNDRAIN_STATE:-none}" = "ok" ]; then
        echo "research-host restored to accepting requests after SIG${sig}" >&2
      fi
    else
      echo "ERROR: failed to confirm research-host accepting requests after SIG${sig} (state=${RESEARCH_HOST_UNDRAIN_STATE:-unknown}, failed_step=research_host_undrain); run manually:" >&2
      echo "     DALTON_REPO_ROOT=\"${REPO_ROOT}\" DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && undrain_research_host'" >&2
      echo "     curl -fsS -m5 http://127.0.0.1:${RESEARCH_HOST_PORT}/healthz" >&2
    fi
  fi
  if [ "${BRIDGE_DRAINED:-0}" = "1" ]; then
    _add_pending_host_restart "bridge" 2>/dev/null || true
    if undrain_bridge; then
      echo "researchdata-bridge restored to accepting requests after SIG${sig}" >&2
    else
      echo "ERROR: failed to confirm researchdata-bridge accepting requests after SIG${sig}; run manually:" >&2
      echo "     DALTON_REPO_ROOT=\"${REPO_ROOT}\" DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && undrain_bridge'" >&2
      echo "     curl -fsS -m5 http://127.0.0.1:${BRIDGE_PORT}/healthz" >&2
    fi
  fi
  if [ "${HOST_TASK_DAEMON_DRAINED:-0}" = "1" ] && [ "${HOST_TASK_DAEMON_RESTARTED:-0}" = "0" ]; then
    _add_pending_host_restart "host_task_daemon" 2>/dev/null || true
    if undrain_host_task_daemon; then
      echo "host-task-daemon restored to accepting requests after SIG${sig}" >&2
    else
      echo "ERROR: failed to confirm host-task-daemon accepting requests after SIG${sig}; run manually:" >&2
      echo "     DALTON_REPO_ROOT=\"${REPO_ROOT}\" DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && undrain_host_task_daemon'" >&2
      echo "     curl -fsS -m5 http://127.0.0.1:${HOST_TASK_DAEMON_PORT}/healthz" >&2
    fi
  fi
  if [ "${BACKEND_DRAIN_STARTED:-0}" = "1" ]; then
    _stop_backend_drain || true
  fi
  if [ "${IMAGE_REBUILT:-0}" = "1" ] && [ "${BACKEND_TOUCHED:-0}" = "0" ] && [ "${CRAWLER_TOUCHED:-0}" = "0" ] && [ "${IMAGE_ROLLBACK_TAG_CREATED:-0}" = "1" ]; then
    echo "WARN: deploy interrupted by SIG${sig} after backend image promotion (before container recreate); restoring ${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG} from ${IMAGE_ROLLBACK_TAG} and preserving pending image state" >&2
    if _restore_backend_image_tag; then
      IMAGE_REBUILT=0
      if [ -n "${IMAGE_CANDIDATE_TAG:-}" ]; then
        _write_pending_backend_image_state \
          "${PRE_FF:-}" \
          "${TARGET:-}" \
          "${IMAGE_CANDIDATE_TAG}" \
          "${IMAGE_ROLLBACK_TAG}" \
          "${IMAGE_BUILD_STARTED_AT:-}" \
          "interrupted_latest_restored" 2>/dev/null || true
      fi
    else
      echo "ERROR: failed to restore ${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG} from ${IMAGE_ROLLBACK_TAG} after SIG${sig}" >&2
    fi
  fi
  if [ "${FIRST_ROLLOUT_EDGE_TOUCHED:-0}" = "1" ] && [ -n "${FIRST_ROLLOUT_ROLLBACK_PRE_FF:-}" ]; then
    echo "ERROR: first-releases-rollout interrupted by SIG${sig} after edge recreate started; rolling edge back to web/dist (PRE_FF=${FIRST_ROLLOUT_ROLLBACK_PRE_FF})" >&2
    ROLLBACK_IN_PROGRESS=1
    if _rollback_first_rollout_edge "${FIRST_ROLLOUT_ROLLBACK_PRE_FF}"; then
      FIRST_ROLLOUT_EDGE_TOUCHED=0
      ROLLBACK_IN_PROGRESS=0
      FIRST_ROLLOUT_ROLLBACK_PRE_FF=""
      echo "first-releases-rollout rollback: edge restored onto web/dist after SIG${sig}"
      release_deploy_lock || true
      [ "${DEFERRED_SIGNAL:-}" = "INT" ] && code=130
      [ "${DEFERRED_SIGNAL:-}" = "TERM" ] && code=143
      exit "$code"
    else
      ROLLBACK_IN_PROGRESS=0
      _mark_rollback_failed_lock "${FIRST_ROLLOUT_ROLLBACK_PRE_FF}" "interrupt_rollback_failed_SIG${sig}"
      echo "ERROR: first-releases-rollout rollback failed after SIG${sig} (PRE_FF=${FIRST_ROLLOUT_ROLLBACK_PRE_FF}); preserving failure lock and rollback snapshot" >&2
      _print_first_rollout_manual_recovery_steps "${FIRST_ROLLOUT_ROLLBACK_PRE_FF}"
      exit "$code"
    fi
  fi
  gw_dir=$(_gateway_dir)
  rm -f "$(_frontend_releases_dir)/current.tmp.$$" 2>/dev/null || true
  if [ -n "${ACTIVE_FRONTEND_RELEASE_DIR:-}" ] && { [ -e "${ACTIVE_FRONTEND_RELEASE_DIR}" ] || [ -L "${ACTIVE_FRONTEND_RELEASE_DIR}" ]; }; then
    if _is_active_frontend_release_dir "${ACTIVE_FRONTEND_RELEASE_DIR}"; then
      fe_cur=$(_read_frontend_current_release || printf '%s' "${ACTIVE_FRONTEND_RELEASE_DIR}")
      ACTIVE_FRONTEND_RELEASE_DIR=""
      echo "WARN: deploy interrupted by SIG${sig}; preserving active frontend release ${fe_cur}" >&2
    elif rm -rf "${ACTIVE_FRONTEND_RELEASE_DIR}" 2>/dev/null; then
      ACTIVE_FRONTEND_RELEASE_DIR=""
    else
      echo "WARN: deploy interrupted by SIG${sig}; failed to clean up unswitched frontend release dir ${ACTIVE_FRONTEND_RELEASE_DIR}" >&2
    fi
  else
    ACTIVE_FRONTEND_RELEASE_DIR=""
  fi
  if [ -n "${ACTIVE_GATEWAY_IMPORT_TMP:-}" ] && [ -e "${ACTIVE_GATEWAY_IMPORT_TMP}" ]; then
    if rm -rf "${ACTIVE_GATEWAY_IMPORT_TMP}" 2>/dev/null; then
      ACTIVE_GATEWAY_IMPORT_TMP=""
    else
      echo "WARN: deploy interrupted by SIG${sig}; failed to clean up gateway import temp dir ${ACTIVE_GATEWAY_IMPORT_TMP}" >&2
    fi
  else
    ACTIVE_GATEWAY_IMPORT_TMP=""
  fi
  if [ -n "${ACTIVE_GATEWAY_STAGING_DIR:-}" ] && [ -e "${ACTIVE_GATEWAY_STAGING_DIR}" ]; then
    if _is_active_gateway_release_path "${ACTIVE_GATEWAY_STAGING_DIR}"; then
      live_rel=$(readlink "${gw_dir}/.deploy-current" 2>/dev/null || printf '%s' "${ACTIVE_GATEWAY_STAGING_DIR}")
      ACTIVE_GATEWAY_STAGING_DIR=""
      STAGED_GATEWAY_RELEASE_ID=""
      release_deploy_lock || true
      echo "ERROR: deploy interrupted by SIG${sig}; preserving active gateway release ${live_rel}" >&2
      exit "$code"
    fi
    if rm -rf "${ACTIVE_GATEWAY_STAGING_DIR}" 2>/dev/null; then
      ACTIVE_GATEWAY_STAGING_DIR=""
      STAGED_GATEWAY_RELEASE_ID=""
      echo "ERROR: deploy interrupted by SIG${sig}; cleaned up unswitched gateway staging release" >&2
    else
      echo "ERROR: deploy interrupted by SIG${sig}; failed to clean up unswitched gateway staging release ${ACTIVE_GATEWAY_STAGING_DIR}" >&2
    fi
    release_deploy_lock || true
    exit "$code"
  fi
  ACTIVE_GATEWAY_STAGING_DIR=""
  STAGED_GATEWAY_RELEASE_ID=""
  release_deploy_lock || true
  echo "ERROR: deploy interrupted by SIG${sig}" >&2
  exit "$code"
}

build_gateway_staging() {
  local gw_dir="" release_id="" staging="" out="" rc=0 item="" rel_tree=""
  gw_dir=$(_gateway_dir)
  if [ ! -d "$gw_dir" ]; then
    echo "ERROR: gateway directory not found: ${gw_dir}" >&2
    return 1
  fi
  rm -rf "${gw_dir}/.deploy-staging" 2>/dev/null || true
  GATEWAY_RELEASE_SEQ=$(( ${GATEWAY_RELEASE_SEQ:-0} + 1 ))
  release_id="rel-$(date -u +%Y%m%dT%H%M%SZ)-$$-${GATEWAY_RELEASE_SEQ}"
  staging="${gw_dir}/.deploy-releases/${release_id}"
  ACTIVE_GATEWAY_STAGING_DIR="$staging"
  STAGED_GATEWAY_RELEASE_ID="$release_id"
  if ! mkdir -p "$staging"; then
    ACTIVE_GATEWAY_STAGING_DIR=""
    STAGED_GATEWAY_RELEASE_ID=""
    return 1
  fi
  for item in package.json pnpm-lock.yaml pnpm-workspace.yaml build.mjs tsconfig.json src; do
    # Older revisions have no pnpm-workspace.yaml; pnpm 11+ then refuses the install (ERR_PNPM_IGNORED_BUILDS),
    # so staging gets the same build-script approvals the current gateway declares.
    if [ "$item" = "pnpm-workspace.yaml" ] && [ ! -e "${gw_dir}/${item}" ]; then
      if ! printf 'allowBuilds:\n  esbuild: true\n  protobufjs: false\n' > "${staging}/${item}"; then
        echo "ERROR: failed to write default pnpm-workspace.yaml into gateway staging" >&2
        cleanup_gateway_staging || true
        return 1
      fi
      continue
    fi
    if [ ! -e "${gw_dir}/${item}" ]; then
      echo "ERROR: gateway staging source missing: ${gw_dir}/${item}" >&2
      cleanup_gateway_staging || true
      return 1
    fi
    if ! cp -Rp "${gw_dir}/${item}" "${staging}/${item}"; then
      echo "ERROR: failed to copy ${item} into gateway staging" >&2
      cleanup_gateway_staging || true
      return 1
    fi
  done
  out=$(cd "$staging" && pnpm install --frozen-lockfile 2>&1)
  rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "ERROR: gateway pnpm install failed in staging" >&2
    [ -n "$out" ] && printf '%s\n' "$out" | tail -20 >&2
    cleanup_gateway_staging || true
    return 1
  fi
  out=$(cd "$staging" && node build.mjs 2>&1)
  rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "ERROR: gateway build (node build.mjs) failed in staging" >&2
    [ -n "$out" ] && printf '%s\n' "$out" | tail -20 >&2
    cleanup_gateway_staging || true
    return 1
  fi
  if [ ! -d "${staging}/dist" ] || [ ! -d "${staging}/node_modules" ] || [ ! -f "${staging}/dist/index.mjs" ]; then
    echo "ERROR: gateway staging missing dist/ or node_modules/ after build" >&2
    cleanup_gateway_staging || true
    return 1
  fi
  rel_tree="${TARGET_GATEWAY_TREE:-}"
  if [ -z "$rel_tree" ]; then
    rel_tree=$(git rev-parse HEAD:integrations/dalton-channel-gateway 2>/dev/null || true)
  fi
  if [ -n "$rel_tree" ]; then
    if ! printf '%s\n' "$rel_tree" > "${staging}/.deploy-tree"; then
      echo "ERROR: failed to write release tree hash to ${staging}/.deploy-tree" >&2
      cleanup_gateway_staging || true
      return 1
    fi
  fi
  return 0
}

verify_gateway_release_import() {
  local rel_dir="${1:-}" abs_rel="" tmp_iso="" out="" rc=0
  if [ -z "$rel_dir" ] || [ ! -f "${rel_dir}/dist/index.mjs" ]; then
    echo "ERROR: gateway release bundle missing: ${rel_dir}/dist/index.mjs" >&2
    return 1
  fi
  abs_rel=$(cd "$rel_dir" 2>/dev/null && pwd -P) || {
    echo "ERROR: gateway release directory inaccessible: ${rel_dir}" >&2
    return 1
  }
  tmp_iso=$(mktemp -d "${TMPDIR:-/tmp}/dalton-gw-import.XXXXXX") || {
    echo "ERROR: failed to create isolated temp dir for gateway release import check" >&2
    return 1
  }
  ACTIVE_GATEWAY_IMPORT_TMP="$tmp_iso"
  if ! cp -R "${abs_rel}/dist" "${tmp_iso}/dist"; then
    rm -rf "$tmp_iso"
    ACTIVE_GATEWAY_IMPORT_TMP=""
    return 1
  fi
  if [ -d "${abs_rel}/node_modules" ]; then
    if ! ln -s "${abs_rel}/node_modules" "${tmp_iso}/node_modules"; then
      rm -rf "$tmp_iso"
      ACTIVE_GATEWAY_IMPORT_TMP=""
      return 1
    fi
  fi
  # The entry path goes in through the environment, not argv: the gateway starts itself when
  # process.argv[1] ends with index.mjs, and an import check must only load the module.
  out=$(DALTON_GATEWAY_IMPORT_PATH="${tmp_iso}/dist/index.mjs" node --input-type=module -e 'import { resolve } from "node:path"; import { pathToFileURL } from "node:url"; await import(pathToFileURL(resolve(process.env.DALTON_GATEWAY_IMPORT_PATH)).href);' 2>&1) || rc=$?
  rm -rf "$tmp_iso"
  ACTIVE_GATEWAY_IMPORT_TMP=""
  if [ "$rc" -ne 0 ]; then
    echo "ERROR: gateway release import check failed in ${rel_dir}" >&2
    [ -n "$out" ] && printf '%s\n' "$out" | tail -20 >&2
    return 1
  fi
  return 0
}

switch_gateway_from_staging() {
  local gw_dir="" staging="" release_id="" new_rel="" current_target=""
  local prev_id="" prev_rel="" prev_dir="" prev_tree="" legacy_backup=""
  local dist_is_cur_link=0 nm_is_cur_link=0 swapped_legacy_dist=0 created_dist_link=0 restore_err=0
  local saved_staging="" saved_release_id=""
  gw_dir=$(_gateway_dir)
  GATEWAY_SWITCH_RESTORE_FAILED=0
  staging="${ACTIVE_GATEWAY_STAGING_DIR:-}"
  release_id="${STAGED_GATEWAY_RELEASE_ID:-}"
  if [ -z "$staging" ] && [ -n "$release_id" ]; then
    staging="${gw_dir}/.deploy-releases/${release_id}"
  fi
  if [ -z "$staging" ] || [ -z "$release_id" ] || [ ! -f "${staging}/dist/index.mjs" ] || [ ! -d "${staging}/node_modules" ]; then
    echo "ERROR: gateway staging release missing dist/index.mjs or node_modules/: ${staging:-unset}" >&2
    return 1
  fi
  new_rel=".deploy-releases/${release_id}"
  if ! verify_gateway_release_import "$staging"; then
    return 1
  fi

  if [ -L "${gw_dir}/dist" ] && [ "$(readlink "${gw_dir}/dist" 2>/dev/null)" = ".deploy-current/dist" ]; then
    dist_is_cur_link=1
  fi
  if [ -L "${gw_dir}/node_modules" ] && [ "$(readlink "${gw_dir}/node_modules" 2>/dev/null)" = ".deploy-current/node_modules" ]; then
    nm_is_cur_link=1
  fi
  if [ -L "${gw_dir}/.deploy-current" ]; then
    current_target=$(readlink "${gw_dir}/.deploy-current" 2>/dev/null || true)
  fi

  prev_tree="${PREV_DEPLOYED_GATEWAY_TREE:-${PRE_FF_GATEWAY_TREE:-}}"
  if [ "$dist_is_cur_link" = "1" ] && [ "$nm_is_cur_link" = "1" ] && [ -n "$current_target" ]; then
    if [ -f "${gw_dir}/${current_target}/dist/index.mjs" ] && [ -d "${gw_dir}/${current_target}/node_modules" ]; then
      PREV_GATEWAY_RELEASE_REL="$current_target"
      if [ ! -f "${gw_dir}/${current_target}/.deploy-tree" ] && [ -n "$prev_tree" ]; then
        printf '%s\n' "$prev_tree" > "${gw_dir}/${current_target}/.deploy-tree" 2>/dev/null || true
      fi
    fi
  else
    if [ -n "$current_target" ] && [ -f "${gw_dir}/${current_target}/dist/index.mjs" ] && [ -d "${gw_dir}/${current_target}/node_modules" ]; then
      PREV_GATEWAY_RELEASE_REL="$current_target"
      if [ ! -f "${gw_dir}/${current_target}/.deploy-tree" ] && [ -n "$prev_tree" ]; then
        printf '%s\n' "$prev_tree" > "${gw_dir}/${current_target}/.deploy-tree" 2>/dev/null || true
      fi
    elif [ -d "${gw_dir}/dist" ] || [ -d "${gw_dir}/node_modules" ]; then
      prev_id="prev-$(date -u +%Y%m%dT%H%M%SZ)-$$-${GATEWAY_RELEASE_SEQ:-1}"
      prev_rel=".deploy-releases/${prev_id}"
      prev_dir="${gw_dir}/${prev_rel}"
      mkdir -p "$prev_dir" || return 1
      if [ -d "${gw_dir}/dist" ]; then
        if ! cp -Rp "${gw_dir}/dist" "${prev_dir}/dist"; then
          rm -rf "$prev_dir"
          return 1
        fi
      fi
      if [ -d "${gw_dir}/node_modules" ]; then
        if ! cp -Rp "${gw_dir}/node_modules" "${prev_dir}/node_modules"; then
          rm -rf "$prev_dir"
          return 1
        fi
      fi
      if [ ! -f "${prev_dir}/dist/index.mjs" ] || [ ! -d "${prev_dir}/node_modules" ]; then
        rm -rf "$prev_dir"
        return 1
      fi
      if [ -n "$prev_tree" ]; then
        if ! printf '%s\n' "$prev_tree" > "${prev_dir}/.deploy-tree"; then
          rm -rf "$prev_dir"
          return 1
        fi
      fi
      if ! _atomic_replace_symlink "$prev_rel" "${gw_dir}/.deploy-current"; then
        rm -rf "$prev_dir"
        return 1
      fi
      PREV_GATEWAY_RELEASE_REL="$prev_rel"
    else
      if ! _atomic_replace_symlink "$new_rel" "${gw_dir}/.deploy-current"; then
        return 1
      fi
    fi

    legacy_backup="${gw_dir}/.deploy-legacy-backup-$$"
    rm -rf "$legacy_backup" || return 1
    mkdir -p "$legacy_backup" || return 1
    if [ "$dist_is_cur_link" != "1" ]; then
      if [ -e "${gw_dir}/dist" ] || [ -L "${gw_dir}/dist" ]; then
        if ! ln -s ".deploy-current/dist" "${legacy_backup}/dist"; then
          rm -rf "$legacy_backup" 2>/dev/null || true
          return 1
        fi
        if ! _atomic_swap_paths "${legacy_backup}/dist" "${gw_dir}/dist"; then
          rm -rf "$legacy_backup" 2>/dev/null || true
          return 1
        fi
        swapped_legacy_dist=1
      else
        if ! _atomic_replace_symlink ".deploy-current/dist" "${gw_dir}/dist"; then
          rm -rf "$legacy_backup" 2>/dev/null || true
          return 1
        fi
        created_dist_link=1
      fi
    fi

    if [ "$nm_is_cur_link" != "1" ]; then
      if [ -e "${gw_dir}/node_modules" ] || [ -L "${gw_dir}/node_modules" ]; then
        if ! ln -s ".deploy-current/node_modules" "${legacy_backup}/node_modules" \
           || ! _atomic_swap_paths "${legacy_backup}/node_modules" "${gw_dir}/node_modules"; then
          if [ "$swapped_legacy_dist" = "1" ]; then
            if ! _atomic_swap_paths "${legacy_backup}/dist" "${gw_dir}/dist"; then
              restore_err=1
            fi
          elif [ "$created_dist_link" = "1" ]; then
            rm -f "${gw_dir}/dist" || restore_err=1
          fi
          if [ "$restore_err" -ne 0 ]; then
            GATEWAY_SWITCH_RESTORE_FAILED=1
            echo "ERROR: failed to restore ${gw_dir}/dist from ${legacy_backup}/dist after node_modules swap failure; preserving backup directories" >&2
          else
            rm -rf "$legacy_backup" 2>/dev/null || true
          fi
          return 1
        fi
      else
        if ! _atomic_replace_symlink ".deploy-current/node_modules" "${gw_dir}/node_modules"; then
          if [ "$swapped_legacy_dist" = "1" ]; then
            if ! _atomic_swap_paths "${legacy_backup}/dist" "${gw_dir}/dist"; then
              restore_err=1
            fi
          elif [ "$created_dist_link" = "1" ]; then
            rm -f "${gw_dir}/dist" || restore_err=1
          fi
          if [ "$restore_err" -ne 0 ]; then
            GATEWAY_SWITCH_RESTORE_FAILED=1
            echo "ERROR: failed to restore ${gw_dir}/dist from ${legacy_backup}/dist; preserving backup directories" >&2
          else
            rm -rf "$legacy_backup" 2>/dev/null || true
          fi
          return 1
        fi
      fi
    fi

    if [ -L "${gw_dir}/dist" ] && [ -L "${gw_dir}/node_modules" ] \
       && [ -f "${gw_dir}/dist/index.mjs" ] && [ -d "${gw_dir}/node_modules" ]; then
      rm -rf "$legacy_backup"
    fi
  fi

  saved_staging="$ACTIVE_GATEWAY_STAGING_DIR"
  saved_release_id="$STAGED_GATEWAY_RELEASE_ID"
  ACTIVE_GATEWAY_STAGING_DIR=""
  STAGED_GATEWAY_RELEASE_ID=""
  if ! _atomic_replace_symlink "$new_rel" "${gw_dir}/.deploy-current"; then
    ACTIVE_GATEWAY_STAGING_DIR="$saved_staging"
    STAGED_GATEWAY_RELEASE_ID="$saved_release_id"
    return 1
  fi
  CURRENT_GATEWAY_RELEASE_REL="$new_rel"
  GATEWAY_SWITCHED=1
  return 0
}

prune_old_gateway_releases() {
  local gw_dir="" current_rel="" prev_rel="" current_name="" prev_name="" d="" base=""
  gw_dir=$(_gateway_dir)
  if [ -L "${gw_dir}/.deploy-current" ]; then
    current_rel=$(readlink "${gw_dir}/.deploy-current" 2>/dev/null || true)
  fi
  current_rel="${current_rel:-${CURRENT_GATEWAY_RELEASE_REL:-}}"
  prev_rel="${PREV_GATEWAY_RELEASE_REL:-}"
  current_name="${current_rel#.deploy-releases/}"
  prev_name="${prev_rel#.deploy-releases/}"
  [ -n "$current_name" ] || return 0
  if [ -d "${gw_dir}/.deploy-releases" ]; then
    for d in "${gw_dir}/.deploy-releases"/*; do
      [ -e "$d" ] || continue
      base=$(basename "$d")
      if [ "$base" = "$current_name" ] || { [ -n "$prev_name" ] && [ "$base" = "$prev_name" ]; }; then
        continue
      fi
      rm -rf "$d"
    done
  fi
  rm -rf "${gw_dir}/.deploy-staging" "${gw_dir}/.deploy-prev" 2>/dev/null || true
  return 0
}

restore_gateway_from_prev() {
  local gw_dir="" prev_rel="" current_rel=""
  local dist_is_cur_link=0 nm_is_cur_link=0 tmp_bad="" moved_new_dist=0 moved_new_nm=0 restore_err=0
  local rel_tree_val="" tree_to_record=""
  gw_dir=$(_gateway_dir)
  ACTUAL_RESTORED_GATEWAY_TREE=""
  if [ -L "${gw_dir}/.deploy-current" ]; then
    current_rel=$(readlink "${gw_dir}/.deploy-current" 2>/dev/null || true)
  fi
  if [ -n "${PREV_GATEWAY_RELEASE_REL:-}" ] && [ "${PREV_GATEWAY_RELEASE_REL}" != "$current_rel" ]; then
    prev_rel="$PREV_GATEWAY_RELEASE_REL"
  fi
  if [ -z "$prev_rel" ] || [ ! -f "${gw_dir}/${prev_rel}/dist/index.mjs" ] || [ ! -d "${gw_dir}/${prev_rel}/node_modules" ]; then
    echo "WARN: no valid previous gateway release (with dist/index.mjs and node_modules) confirmed for rollback; cannot restore previous gateway" >&2
    return 1
  fi
  if ! verify_gateway_release_import "${gw_dir}/${prev_rel}"; then
    echo "ERROR: previous gateway release (${prev_rel}) failed pre-restore import check; refusing rollback switch" >&2
    return 1
  fi

  if [ -L "${gw_dir}/dist" ] && [ "$(readlink "${gw_dir}/dist" 2>/dev/null)" = ".deploy-current/dist" ]; then
    dist_is_cur_link=1
  fi
  if [ -L "${gw_dir}/node_modules" ] && [ "$(readlink "${gw_dir}/node_modules" 2>/dev/null)" = ".deploy-current/node_modules" ]; then
    nm_is_cur_link=1
  fi

  if [ "$dist_is_cur_link" != "1" ] || [ "$nm_is_cur_link" != "1" ]; then
    tmp_bad="${gw_dir}/.deploy-failed.$$"
    rm -rf "$tmp_bad" || return 1
    mkdir -p "$tmp_bad" || return 1
    if [ "$dist_is_cur_link" != "1" ]; then
      if [ -e "${gw_dir}/dist" ] || [ -L "${gw_dir}/dist" ]; then
        if ! mv "${gw_dir}/dist" "${tmp_bad}/dist"; then
          rmdir "$tmp_bad" 2>/dev/null || true
          return 1
        fi
        moved_new_dist=1
      fi
      if ! _atomic_replace_symlink ".deploy-current/dist" "${gw_dir}/dist"; then
        if [ "$moved_new_dist" = "1" ]; then
          if ! mv "${tmp_bad}/dist" "${gw_dir}/dist"; then
            echo "ERROR: failed to restore ${gw_dir}/dist from ${tmp_bad}/dist; preserving ${tmp_bad}" >&2
            return 1
          fi
        fi
        rmdir "$tmp_bad" 2>/dev/null || true
        return 1
      fi
    fi
    if [ "$nm_is_cur_link" != "1" ]; then
      if [ -e "${gw_dir}/node_modules" ] || [ -L "${gw_dir}/node_modules" ]; then
        if ! mv "${gw_dir}/node_modules" "${tmp_bad}/node_modules"; then
          if [ "$moved_new_dist" = "1" ]; then
            rm -f "${gw_dir}/dist" || restore_err=1
            if ! mv "${tmp_bad}/dist" "${gw_dir}/dist"; then
              restore_err=1
            fi
          fi
          if [ "$restore_err" -ne 0 ]; then
            echo "ERROR: failed to restore ${gw_dir}/dist from ${tmp_bad}/dist; preserving ${tmp_bad}" >&2
          else
            rmdir "$tmp_bad" 2>/dev/null || true
          fi
          return 1
        fi
        moved_new_nm=1
      fi
      if ! _atomic_replace_symlink ".deploy-current/node_modules" "${gw_dir}/node_modules"; then
        if [ "$moved_new_nm" = "1" ]; then
          if ! mv "${tmp_bad}/node_modules" "${gw_dir}/node_modules"; then
            restore_err=1
          fi
        fi
        if [ "$moved_new_dist" = "1" ]; then
          rm -f "${gw_dir}/dist" || restore_err=1
          if ! mv "${tmp_bad}/dist" "${gw_dir}/dist"; then
            restore_err=1
          fi
        fi
        if [ "$restore_err" -ne 0 ]; then
          echo "ERROR: failed to restore directories from ${tmp_bad}; preserving ${tmp_bad}" >&2
        else
          rmdir "$tmp_bad" 2>/dev/null || true
        fi
        return 1
      fi
    fi
  fi

  if ! _atomic_replace_symlink "$prev_rel" "${gw_dir}/.deploy-current"; then
    if [ -n "$tmp_bad" ] && [ -d "$tmp_bad" ]; then
      if [ "$moved_new_nm" = "1" ]; then
        rm -f "${gw_dir}/node_modules" || restore_err=1
        if ! mv "${tmp_bad}/node_modules" "${gw_dir}/node_modules"; then
          restore_err=1
        fi
      fi
      if [ "$moved_new_dist" = "1" ]; then
        rm -f "${gw_dir}/dist" || restore_err=1
        if ! mv "${tmp_bad}/dist" "${gw_dir}/dist"; then
          restore_err=1
        fi
      fi
      if [ "$restore_err" -ne 0 ]; then
        echo "ERROR: failed to restore directories from ${tmp_bad} after .deploy-current switch failure; preserving ${tmp_bad}" >&2
      else
        rmdir "$tmp_bad" 2>/dev/null || true
      fi
    fi
    return 1
  fi

  rel_tree_val=$(_read_release_tree_file "${gw_dir}/${prev_rel}/.deploy-tree" || true)
  tree_to_record="${rel_tree_val:-${PREV_DEPLOYED_GATEWAY_TREE:-${PRE_FF_GATEWAY_TREE:-}}}"
  if [ -z "$tree_to_record" ] && [ -n "${PRE_FF:-}" ]; then
    if ! tree_to_record=$(git -C "$REPO_ROOT" rev-parse "${PRE_FF}:integrations/dalton-channel-gateway" 2>/dev/null) || [ -z "$tree_to_record" ]; then
      _write_gateway_pending "${TARGET_GATEWAY_TREE:-pending}" 2>/dev/null || true
      echo "ERROR: failed to resolve PRE_FF gateway tree hash during rollback" >&2
      return 1
    fi
  fi
  if [ -z "$tree_to_record" ] || ! _write_gateway_deployed_tree "$tree_to_record"; then
    _write_gateway_pending "${TARGET_GATEWAY_TREE:-pending}" 2>/dev/null || true
    echo "ERROR: failed to write restored gateway tree hash to $(_gateway_deployed_tree_file)" >&2
    return 1
  fi
  ACTUAL_RESTORED_GATEWAY_TREE="$tree_to_record"

  [ -n "$tmp_bad" ] && [ -d "$tmp_bad" ] && rm -rf "$tmp_bad"
  if [ -n "$current_rel" ] && [ "$current_rel" != "$prev_rel" ]; then
    case "$current_rel" in
      .deploy-releases/*) rm -rf "${gw_dir}/${current_rel}" ;;
    esac
  fi
  CURRENT_GATEWAY_RELEASE_REL="$prev_rel"
  PREV_GATEWAY_RELEASE_REL=""
  return 0
}

manual_switch_gateway_release() {
  local rel_path="${1:-}" gw_dir="" backup_dir="" rel_tree=""
  local orig_prev_current="" orig_had_prev_current=0
  local dist_was_real_dir=0 nm_was_real_dir=0
  local dist_was_link=0 nm_was_link=0 orig_dist_link="" orig_nm_link=""
  local swapped_dist=0 swapped_nm=0 replaced_dist_link=0 replaced_nm_link=0
  local temp_prev_id="" temp_prev_rel="" temp_prev_dir=""
  gw_dir=$(_gateway_dir)
  case "$rel_path" in
    .deploy-releases/*) ;;
    *)
      echo "ERROR: manual_switch_gateway_release requires a path under .deploy-releases/ (got '${rel_path}')" >&2
      return 1
      ;;
  esac
  case "$rel_path" in
    *..*|*/.*)
      echo "ERROR: manual_switch_gateway_release rejects traversal in '${rel_path}'" >&2
      return 1
      ;;
  esac
  if [ ! -f "${gw_dir}/${rel_path}/dist/index.mjs" ] || [ ! -d "${gw_dir}/${rel_path}/node_modules" ]; then
    echo "ERROR: manual_switch_gateway_release: target release incomplete: ${gw_dir}/${rel_path}" >&2
    return 1
  fi
  if ! verify_gateway_release_import "${gw_dir}/${rel_path}"; then
    return 1
  fi

  if [ -L "${gw_dir}/.deploy-current" ]; then
    orig_prev_current=$(readlink "${gw_dir}/.deploy-current" 2>/dev/null || true)
    [ -n "$orig_prev_current" ] && orig_had_prev_current=1
  fi
  if [ -L "${gw_dir}/dist" ]; then
    dist_was_link=1
    orig_dist_link=$(readlink "${gw_dir}/dist" 2>/dev/null || true)
  elif [ -d "${gw_dir}/dist" ]; then
    dist_was_real_dir=1
  fi
  if [ -L "${gw_dir}/node_modules" ]; then
    nm_was_link=1
    orig_nm_link=$(readlink "${gw_dir}/node_modules" 2>/dev/null || true)
  elif [ -d "${gw_dir}/node_modules" ]; then
    nm_was_real_dir=1
  fi

  _rollback_manual_switch() {
    local rollback_ok=1
    if [ "$orig_had_prev_current" = "1" ]; then
      if ! _atomic_replace_symlink "$orig_prev_current" "${gw_dir}/.deploy-current"; then
        echo "ERROR: manual_switch_gateway_release rollback: failed to restore .deploy-current to ${orig_prev_current}" >&2
        rollback_ok=0
      fi
    elif [ -n "$temp_prev_rel" ] && [ -d "${gw_dir}/${temp_prev_rel}" ]; then
      if ! _atomic_replace_symlink "$temp_prev_rel" "${gw_dir}/.deploy-current"; then
        echo "ERROR: manual_switch_gateway_release rollback: failed to restore .deploy-current to ${temp_prev_rel}" >&2
        rollback_ok=0
      fi
    fi
    if [ "$swapped_nm" = "1" ]; then
      if [ ! -e "${backup_dir}/node_modules" ] || ! _atomic_swap_paths "${backup_dir}/node_modules" "${gw_dir}/node_modules"; then
        echo "ERROR: manual_switch_gateway_release rollback: failed to swap back ${gw_dir}/node_modules from ${backup_dir}/node_modules; preserving ${backup_dir}" >&2
        rollback_ok=0
      fi
    elif [ "$replaced_nm_link" = "1" ]; then
      if [ "$nm_was_link" = "1" ] && [ -n "$orig_nm_link" ]; then
        if ! _atomic_replace_symlink "$orig_nm_link" "${gw_dir}/node_modules"; then
          echo "ERROR: manual_switch_gateway_release rollback: failed to restore ${gw_dir}/node_modules symlink" >&2
          rollback_ok=0
        fi
      else
        if ! rm -f "${gw_dir}/node_modules"; then
          echo "ERROR: manual_switch_gateway_release rollback: failed to remove temporary ${gw_dir}/node_modules symlink" >&2
          rollback_ok=0
        fi
      fi
    fi
    if [ "$swapped_dist" = "1" ]; then
      if [ ! -e "${backup_dir}/dist" ] || ! _atomic_swap_paths "${backup_dir}/dist" "${gw_dir}/dist"; then
        echo "ERROR: manual_switch_gateway_release rollback: failed to swap back ${gw_dir}/dist from ${backup_dir}/dist; preserving ${backup_dir}" >&2
        rollback_ok=0
      fi
    elif [ "$replaced_dist_link" = "1" ]; then
      if [ "$dist_was_link" = "1" ] && [ -n "$orig_dist_link" ]; then
        if ! _atomic_replace_symlink "$orig_dist_link" "${gw_dir}/dist"; then
          echo "ERROR: manual_switch_gateway_release rollback: failed to restore ${gw_dir}/dist symlink" >&2
          rollback_ok=0
        fi
      else
        if ! rm -f "${gw_dir}/dist"; then
          echo "ERROR: manual_switch_gateway_release rollback: failed to remove temporary ${gw_dir}/dist symlink" >&2
          rollback_ok=0
        fi
      fi
    fi
    if [ "$orig_had_prev_current" != "1" ] && [ "$rollback_ok" = "1" ]; then
      rm -f "${gw_dir}/.deploy-current" 2>/dev/null || true
      [ -n "$temp_prev_dir" ] && [ -d "$temp_prev_dir" ] && rm -rf "$temp_prev_dir" 2>/dev/null || true
    fi
    if [ "$rollback_ok" = "1" ]; then
      [ -n "$backup_dir" ] && [ -d "$backup_dir" ] && rm -rf "$backup_dir" 2>/dev/null || true
    fi
  }

  backup_dir="${gw_dir}/.deploy-legacy-backup-$$"
  rm -rf "$backup_dir" || return 1

  # Step 3: If either top-level dist or node_modules is a real directory, back up / swap before moving .deploy-current to target
  if [ "$dist_was_real_dir" = "1" ] || [ "$nm_was_real_dir" = "1" ]; then
    if [ "$orig_had_prev_current" != "1" ] && [ -f "${gw_dir}/dist/index.mjs" ] && [ -d "${gw_dir}/node_modules" ]; then
      temp_prev_id="prev-manual-$(date -u +%Y%m%dT%H%M%SZ)-$$"
      temp_prev_rel=".deploy-releases/${temp_prev_id}"
      temp_prev_dir="${gw_dir}/${temp_prev_rel}"
      mkdir -p "$temp_prev_dir" || return 1
      if ! cp -Rp "${gw_dir}/dist" "${temp_prev_dir}/dist" \
         || ! cp -Rp "${gw_dir}/node_modules" "${temp_prev_dir}/node_modules"; then
        rm -rf "$temp_prev_dir"
        return 1
      fi
      if ! _atomic_replace_symlink "$temp_prev_rel" "${gw_dir}/.deploy-current"; then
        rm -rf "$temp_prev_dir"
        return 1
      fi
    fi
    mkdir -p "$backup_dir" || {
      [ -n "$temp_prev_dir" ] && rm -rf "$temp_prev_dir" 2>/dev/null || true
      [ "$orig_had_prev_current" != "1" ] && rm -f "${gw_dir}/.deploy-current" 2>/dev/null || true
      return 1
    }
    if [ "$dist_was_real_dir" = "1" ]; then
      if ! ln -s ".deploy-current/dist" "${backup_dir}/dist" \
         || ! _atomic_swap_paths "${backup_dir}/dist" "${gw_dir}/dist"; then
        _rollback_manual_switch
        unset -f _rollback_manual_switch
        return 1
      fi
      swapped_dist=1
    fi
    if [ "$nm_was_real_dir" = "1" ]; then
      if ! ln -s ".deploy-current/node_modules" "${backup_dir}/node_modules" \
         || ! _atomic_swap_paths "${backup_dir}/node_modules" "${gw_dir}/node_modules"; then
        _rollback_manual_switch
        unset -f _rollback_manual_switch
        return 1
      fi
      swapped_nm=1
    fi
  fi

  # Step 4: Repair any missing or wrong top-level symlink BEFORE switching .deploy-current to target rel_path
  if [ "$dist_was_real_dir" != "1" ]; then
    if [ "$dist_was_link" != "1" ] || [ "$orig_dist_link" != ".deploy-current/dist" ]; then
      if ! _atomic_replace_symlink ".deploy-current/dist" "${gw_dir}/dist"; then
        _rollback_manual_switch
        unset -f _rollback_manual_switch
        return 1
      fi
      replaced_dist_link=1
    fi
  fi
  if [ "$nm_was_real_dir" != "1" ]; then
    if [ "$nm_was_link" != "1" ] || [ "$orig_nm_link" != ".deploy-current/node_modules" ]; then
      if ! _atomic_replace_symlink ".deploy-current/node_modules" "${gw_dir}/node_modules"; then
        _rollback_manual_switch
        unset -f _rollback_manual_switch
        return 1
      fi
      replaced_nm_link=1
    fi
  fi

  # Now atomically switch .deploy-current to target release
  if ! _atomic_replace_symlink "$rel_path" "${gw_dir}/.deploy-current"; then
    _rollback_manual_switch
    unset -f _rollback_manual_switch
    return 1
  fi

  # Step 5: Verify production import; if it fails, roll back .deploy-current and top-level paths
  if ! verify_gateway_production_import; then
    _rollback_manual_switch
    unset -f _rollback_manual_switch
    return 1
  fi

  [ -d "$backup_dir" ] && rm -rf "$backup_dir"
  unset -f _rollback_manual_switch

  # Step 6: Update .deploy-deployed-tree only after everything passes; never clear .deploy-gateway-pending here
  rel_tree=$(_read_release_tree_file "${gw_dir}/${rel_path}/.deploy-tree" || true)
  if [ -n "$rel_tree" ]; then
    if ! _write_gateway_deployed_tree "$rel_tree"; then
      echo "ERROR: manual_switch_gateway_release: failed to write $(_gateway_deployed_tree_file)" >&2
      return 1
    fi
  fi
  CURRENT_GATEWAY_RELEASE_REL="$rel_path"
  return 0
}

manual_rebuild_gateway_release() {
  local head_gw_tree=""
  cd "$REPO_ROOT" || return 1
  head_gw_tree=$(git rev-parse HEAD:integrations/dalton-channel-gateway 2>/dev/null) || {
    echo "ERROR: manual_rebuild_gateway_release: failed to resolve HEAD:integrations/dalton-channel-gateway" >&2
    return 1
  }
  TARGET_GATEWAY_TREE="$head_gw_tree"
  PREV_DEPLOYED_GATEWAY_TREE=$(_read_gateway_deployed_tree || true)
  if ! build_gateway_staging; then
    return 1
  fi
  if ! verify_gateway_release_import "$ACTIVE_GATEWAY_STAGING_DIR"; then
    cleanup_gateway_staging || true
    return 1
  fi
  if ! switch_gateway_from_staging; then
    return 1
  fi
  if ! verify_gateway_production_import; then
    return 1
  fi
  if ! _write_gateway_deployed_tree "$head_gw_tree"; then
    echo "ERROR: manual_rebuild_gateway_release: failed to write $(_gateway_deployed_tree_file)" >&2
    return 1
  fi
  if ! _clear_gateway_pending; then
    echo "ERROR: manual_rebuild_gateway_release: failed to clear $(_gateway_pending_file)" >&2
    return 1
  fi
  return 0
}

verify_gateway_production_import() {
  local gw_dir="" out="" rc=0
  gw_dir=$(_gateway_dir)
  if [ ! -f "${gw_dir}/dist/index.mjs" ]; then
    echo "ERROR: gateway production bundle missing: ${gw_dir}/dist/index.mjs" >&2
    return 1
  fi
  out=$(cd "$gw_dir" && node --input-type=module -e 'import { resolve } from "node:path"; import { pathToFileURL } from "node:url"; await import(pathToFileURL(resolve("dist/index.mjs")).href);' 2>&1)
  rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "ERROR: gateway production import check failed" >&2
    [ -n "$out" ] && printf '%s\n' "$out" | tail -20 >&2
    return 1
  fi
  return 0
}

_read_gateway_service_token() {
  local _xtrace_was_on=0 rc=0
  case "$-" in
    *x*) _xtrace_was_on=1; set +x ;;
  esac
  local env_file="${GATEWAY_ENV_FILE:-$HOME/.config/dalton/channel-gateway.env}"
  if [ ! -f "$env_file" ] || [ ! -r "$env_file" ]; then
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 1
  fi
  awk '
    {
      line = $0
      sub(/\r$/, "", line)
      sub(/^[[:space:]]+/, "", line)
      sub(/[[:space:]]+$/, "", line)
      if (line == "" || line ~ /^#/) next
      if (line ~ /^export[[:space:]]+/) {
        sub(/^export[[:space:]]+/, "", line)
      }
      idx = index(line, "=")
      if (idx <= 1) next
      key = substr(line, 1, idx - 1)
      sub(/[[:space:]]+$/, "", key)
      if (key != "INTERNAL_SERVICE_TOKEN") next
      val = substr(line, idx + 1)
      sub(/^[[:space:]]+/, "", val)
      sub(/[[:space:]]+$/, "", val)
      q = sprintf("%c", 39)
      if (length(val) >= 2 && ((substr(val, 1, 1) == "\"" && substr(val, length(val), 1) == "\"") || (substr(val, 1, 1) == q && substr(val, length(val), 1) == q))) {
        val = substr(val, 2, length(val) - 2)
      }
      found = 1
      token = val
    }
    END {
      if (found && token != "") printf "%s", token
      else exit 1
    }
  ' "$env_file" || rc=$?
  [ "$_xtrace_was_on" = "1" ] && set -x
  return "$rc"
}

_gateway_health_body_ok() {
  local body="${1:-}" py=""
  [ -n "$body" ] || return 1
  py=$(_resolve_deploy_python) || return 1
  "$py" -c 'import json, sys
try:
    data = json.loads(sys.stdin.read())
except Exception:
    sys.exit(1)
if not isinstance(data, dict):
    sys.exit(1)
if "ready" in data:
    ok = data["ready"] is True
else:
    ok = data.get("ok") is True
sys.exit(0 if ok else 1)' <<<"$body"
}

_gateway_probe_with_token() {
  local max_time="${1:-5}" token="${2:-}" body=""
  [ -n "$token" ] || return 1
  body=$(curl -q -sf --max-time "$max_time" --noproxy '*' -H @- "http://127.0.0.1:${GATEWAY_PORT}/health" <<<"X-Service-Token: ${token}" 2>/dev/null) || return 1
  _gateway_health_body_ok "$body"
}

gateway_ready() {
  local _xtrace_was_on=0
  case "$-" in
    *x*) _xtrace_was_on=1; set +x ;;
  esac
  local max_time="${1:-5}" token="${2:-}" rc=1
  if [ -z "$token" ]; then
    token=$(_read_gateway_service_token) || {
      [ "$_xtrace_was_on" = "1" ] && set -x
      return 1
    }
  fi
  if _gateway_probe_with_token "$max_time" "$token"; then
    rc=0
  fi
  token=""
  [ "$_xtrace_was_on" = "1" ] && set -x
  return "$rc"
}

wait_gateway_health() {
  local _xtrace_was_on=0
  case "$-" in
    *x*) _xtrace_was_on=1; set +x ;;
  esac
  local timeout="${1:-$GATEWAY_WAIT_TIMEOUT}"
  local ok=0 deadline now remaining max_time sleep_s token=""
  if ! token=$(_read_gateway_service_token); then
    echo "ERROR: cannot read INTERNAL_SERVICE_TOKEN from ${GATEWAY_ENV_FILE}" >&2
    token=""
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 1
  fi
  deadline=$(( $(date +%s) + timeout ))
  while :; do
    now=$(date +%s)
    remaining=$(( deadline - now ))
    if [ "$remaining" -le 0 ]; then
      break
    fi
    max_time=5
    if [ "$remaining" -lt "$max_time" ]; then
      max_time="$remaining"
    fi
    if _gateway_probe_with_token "$max_time" "$token"; then
      if [ "$(date +%s)" -lt "$deadline" ]; then
        ok=1
      fi
      break
    fi
    now=$(date +%s)
    remaining=$(( deadline - now ))
    if [ "$remaining" -le 0 ]; then
      break
    fi
    sleep_s="${GATEWAY_POLL_INTERVAL}"
    if [ "$sleep_s" -gt 0 ] 2>/dev/null; then
      if [ "$remaining" -lt "$sleep_s" ]; then
        sleep_s="$remaining"
      fi
      sleep "$sleep_s"
    fi
  done
  token=""
  if [ "$ok" = "1" ]; then
    echo "gateway health ok"
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 0
  fi
  echo "gateway health: failed (not ready within ${timeout}s)"
  [ "$_xtrace_was_on" = "1" ] && set -x
  return 1
}

_is_launchd_service_loaded() {
  local label="${1:-}"
  [ -n "$label" ] || return 1
  launchctl print "gui/$(id -u)/${label}" >/dev/null 2>&1
}

_is_bridge_loaded() {
  _is_launchd_service_loaded "com.dalton.researchdata-bridge"
}

_is_research_host_loaded() {
  _is_launchd_service_loaded "com.dalton.research-host"
}

_is_host_task_daemon_loaded() {
  _is_launchd_service_loaded "com.dalton.host-task-daemon"
}

_get_launchd_service_pid() {
  local label="${1:-}" pid=""
  [ -n "$label" ] || return 1
  # Pipe launchctl print directly into awk so full output (including injected LaunchAgent env tokens)
  # is never stored in a shell variable or exposed in `bash -x` traces.
  pid=$( { launchctl print "gui/$(id -u)/${label}" 2>/dev/null || true; } | awk '/^[[:space:]]*pid = [0-9]+$/ { print $3; exit }' )
  if [ -n "$pid" ]; then
    printf '%s' "$pid"
    return 0
  fi
  pid=$( { launchctl list 2>/dev/null || true; } | awk -v lbl="$label" '$3 == lbl && $1 ~ /^[0-9]+$/ { print $1; exit }' )
  if [ -n "$pid" ]; then
    printf '%s' "$pid"
    return 0
  fi
  return 1
}

# Wait within a bounded budget for a non-empty PID strictly different from old_pid.
# Prints confirmed new PID and returns 0 ONLY when BOTH old_pid and cur_pid are non-empty
# and cur_pid != old_pid.
# Distinguishes unchanged (1) vs unknown (2) strictly by the observation at the deadline:
#   Returns 1 ONLY when the final observation at deadline is non-empty and equals old_pid.
#   Returns 2 when the final observation at deadline is empty/unqueryable or old_pid is unknown.
_wait_research_host_new_pid() {
  local old_pid="${1:-}" timeout="${2:-$RESEARCH_HOST_PID_WAIT_TIMEOUT}"
  local deadline=0 now=0 cur_pid="" final_pid=""
  if ! [[ "$timeout" =~ ^[0-9]+$ ]]; then
    timeout=5
  fi
  deadline=$(( $(date +%s) + timeout ))
  while :; do
    cur_pid=$(_get_launchd_service_pid "com.dalton.research-host" || true)
    final_pid="$cur_pid"
    if [ -n "$cur_pid" ] && [ -n "$old_pid" ] && [ "$cur_pid" != "$old_pid" ]; then
      printf '%s' "$cur_pid"
      return 0
    fi
    now=$(date +%s)
    if [ "$now" -ge "$deadline" ]; then
      break
    fi
    sleep 0.2 2>/dev/null || sleep 1
  done
  if [ -n "$old_pid" ] && [ -n "$final_pid" ] && [ "$final_pid" = "$old_pid" ]; then
    return 1
  fi
  return 2
}

# Tri-state query of GET :8951/admin/drain:
#   0 = confirmed draining == true  (排空中)
#   1 = confirmed draining == false (已接单)
#   2 = query unknown               (查询未知: token missing, curl error/timeout, HTTP != 200, or invalid JSON)
_query_research_host_drain_state() {
  local _xtrace_was_on=0 rc=0 token="" raw_resp="" body="" http_code="" py=""
  case "$-" in
    *x*) _xtrace_was_on=1; set +x ;;
  esac
  if ! token=$(_read_research_host_admin_token); then
    token=""
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 2
  fi
  raw_resp=$(curl -q -sS --max-time 5 --noproxy '*' -w '\n%{http_code}' -H @- "http://127.0.0.1:${RESEARCH_HOST_PORT}/admin/drain" <<<"Authorization: Bearer ${token}" 2>/dev/null) || rc=$?
  token=""
  if [ "$rc" -ne 0 ]; then
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 2
  fi
  _split_curl_body_and_code "$raw_resp"
  body="$CURL_RESP_BODY"
  http_code="$CURL_RESP_CODE"
  if [ "$http_code" != "200" ] || [ -z "$body" ]; then
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 2
  fi
  py=$(_resolve_deploy_python 2>/dev/null || true)
  if [ -z "$py" ]; then
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 2
  fi
  rc=0
  "$py" -B -c 'import json, sys
try:
    data = json.loads(sys.stdin.read())
except Exception:
    sys.exit(2)
if not isinstance(data, dict) or not isinstance(data.get("draining"), bool):
    sys.exit(2)
sys.exit(0 if data["draining"] is True else 1)' <<<"$body" || rc=$?
  if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
  return "$rc"
}

# Ensure research-host is confirmed accepting requests (draining == false) after drain or restart failure.
# Retries within a bounded budget while drain status is unknown (2).
# Sets RESEARCH_HOST_UNDRAIN_STATE to: "ok", "already_active", "failed", or "unknown".
# Returns 0 when confirmed active ("ok" or "already_active"), 1 otherwise.
_ensure_research_host_not_draining() {
  local timeout="${1:-${RESEARCH_HOST_DRAIN_CHECK_TIMEOUT:-10}}"
  local deadline=0 now=0 remaining=0 sleep_s=0 qrc=0
  if ! [[ "$timeout" =~ ^[0-9]+$ ]]; then
    timeout=10
  fi
  deadline=$(( $(date +%s) + timeout ))
  while :; do
    qrc=0
    _query_research_host_drain_state || qrc=$?
    if [ "$qrc" -eq 0 ]; then
      echo "$(date '+%T') research-host :${RESEARCH_HOST_PORT}/admin/drain reports draining=true (replaced=${RESEARCH_HOST_REPLACED:-0}, state=${RESEARCH_HOST_REPLACEMENT_STATE:-unknown}); restoring drain=false"
      if undrain_research_host; then
        RESEARCH_HOST_UNDRAIN_STATE="ok"
        return 0
      else
        RESEARCH_HOST_UNDRAIN_STATE="failed"
        return 1
      fi
    elif [ "$qrc" -eq 1 ]; then
      RESEARCH_HOST_DRAINED=0
      RESEARCH_HOST_UNDRAIN_STATE="already_active"
      return 0
    fi
    now=$(date +%s)
    remaining=$(( deadline - now ))
    if [ "$remaining" -le 0 ]; then
      break
    fi
    sleep_s="${RESEARCH_HOST_POLL_INTERVAL:-1}"
    if [ "$sleep_s" -gt 0 ] 2>/dev/null; then
      if [ "$remaining" -lt "$sleep_s" ]; then
        sleep_s="$remaining"
      fi
      sleep "$sleep_s"
    fi
  done
  echo "$(date '+%T') research-host :${RESEARCH_HOST_PORT}/admin/drain status unknown after ${timeout}s; sending drain=false once anyway"
  if undrain_research_host; then
    RESEARCH_HOST_UNDRAIN_STATE="ok"
    return 0
  fi
  RESEARCH_HOST_UNDRAIN_STATE="unknown"
  echo "ERROR: research-host :${RESEARCH_HOST_PORT}/admin/drain status remained unknown after ${timeout}s; cannot confirm accepting requests" >&2
  return 1
}

_service_uses_repo_venv() {
  local service="${1:-}" py=""
  py=$(_resolve_deploy_python 2>/dev/null || true)
  if [ -z "$py" ]; then
    return 0
  fi
  "$py" -B - "$REPO_ROOT" "$BRIDGE_PLIST_FILE" "$RESEARCH_HOST_PLIST_FILE" "$HOST_TASK_DAEMON_PLIST_FILE" "$service" <<'PY'
import os
import plistlib
import sys

repo_root, bridge_plist, host_plist, daemon_plist, service = sys.argv[1:6]
default_py = os.path.join(repo_root, ".venv", "bin", "python")
repo_venv_abs = os.path.abspath(os.path.join(repo_root, ".venv"))
repo_venv_real = os.path.join(os.path.realpath(repo_root), ".venv")

def resolve_path(raw: str, wd: str, eff_home: str) -> str:
    p = str(raw or "").strip()
    if not p:
        return ""
    if p == "~":
        p = eff_home or os.path.expanduser("~")
    elif p.startswith("~/"):
        p = os.path.join(eff_home or os.path.expanduser("~"), p[2:])
    elif p.startswith("~"):
        p = os.path.expanduser(p)
    if not os.path.isabs(p):
        p = os.path.join(wd, p)
    return os.path.abspath(p)

def resolve_interp(plist_path: str, default_wd: str) -> str:
    eff_home = os.environ.get("HOME", "")
    wd = default_wd
    interp = default_py
    if plist_path and os.path.isfile(plist_path):
        try:
            with open(plist_path, "rb") as fh:
                data = plistlib.load(fh)
            if isinstance(data, dict):
                env_dict = data.get("EnvironmentVariables")
                if isinstance(env_dict, dict):
                    h = env_dict.get("HOME")
                    if isinstance(h, str) and h.strip():
                        eff_home = h.strip()
                raw_wd = data.get("WorkingDirectory")
                if isinstance(raw_wd, str) and raw_wd.strip():
                    wd = resolve_path(raw_wd.strip(), repo_root, eff_home)
                prog = data.get("ProgramArguments")
                if isinstance(prog, list) and prog and isinstance(prog[0], str) and prog[0].strip():
                    interp = prog[0].strip()
        except Exception:
            pass
    if "/" in interp or interp.startswith("~"):
        return resolve_path(interp, wd, eff_home)
    return interp

def in_repo_venv(interp: str) -> bool:
    if not os.path.isabs(interp):
        return False
    cand = os.path.abspath(interp)
    for base in (repo_venv_abs, repo_venv_real):
        if cand == base or cand.startswith(base + os.sep):
            return True
    return False

if service == "bridge":
    targets = [(bridge_plist, os.path.join(repo_root, "scripts", "dalton", "research_runtime"))]
elif service == "research_host":
    targets = [(host_plist, repo_root)]
elif service == "host_task_daemon":
    targets = [(daemon_plist, repo_root)]
else:
    targets = [
        (bridge_plist, os.path.join(repo_root, "scripts", "dalton", "research_runtime")),
        (host_plist, repo_root),
    ]

for p, wd in targets:
    if in_repo_venv(resolve_interp(p, wd)):
        sys.exit(0)
sys.exit(1)
PY
}

_self_test_uses_repo_venv() {
  if _is_bridge_loaded && _service_uses_repo_venv "bridge"; then
    return 0
  fi
  if { [ "${BRIDGE:-0}" = "1" ] || [ "${RESEARCH_HOST:-0}" = "1" ]; } && _is_research_host_loaded && _service_uses_repo_venv "research_host"; then
    return 0
  fi
  return 1
}

_run_host_service_self_test() {
  local service="${1:-}" py="" rc=0
  py=$(_resolve_deploy_python) || {
    echo "ERROR: ${service} pre-deploy self-test failed: deploy python not found" >&2
    return 1
  }
  "$py" -B - "$service" "$REPO_ROOT" "$BRIDGE_PLIST_FILE" "$RESEARCH_HOST_PLIST_FILE" "$RESEARCH_HOST_ENV_FILE" "$SELF_TEST_TIMEOUT_S" "$HOST_TASK_DAEMON_PLIST_FILE" "$HOST_TASK_DAEMON_ENV_FILE" <<'PY' || rc=$?
import importlib
import importlib.util
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

service, repo_root, bridge_plist, host_plist, host_env_file, timeout_raw, daemon_plist, daemon_env_file = sys.argv[1:9]
try:
    timeout_s = max(1.0, float(timeout_raw))
except ValueError:
    timeout_s = 30.0

default_py = os.path.join(repo_root, ".venv", "bin", "python")
default_pythonpath = f"{repo_root}/src:{repo_root}"

if service == "bridge":
    label = "researchdata-bridge"
    plist_path = bridge_plist
    default_args = [os.path.join(repo_root, "scripts", "dalton", "researchdata_bridge.py")]
    default_workdir = os.path.join(repo_root, "scripts", "dalton", "research_runtime")
elif service == "research_host":
    label = "research-host"
    plist_path = host_plist
    default_args = [
        "-m",
        "src.dalton.research_host",
        "--env-file",
        host_env_file,
        "--repo-env-file",
        os.path.join(repo_root, ".env"),
    ]
    default_workdir = repo_root
elif service == "host_task_daemon":
    label = "host-task-daemon"
    plist_path = daemon_plist
    default_args = [
        os.path.join(repo_root, "scripts", "dalton", "ops", "prod", "host_task_daemon.py"),
        "--env-file",
        daemon_env_file,
    ]
    default_workdir = repo_root
else:
    print(f"ERROR: unknown self-test service: {service}", file=sys.stderr)
    sys.exit(2)

interp = default_py
cmd_args = list(default_args)
pythonpath = default_pythonpath
raw_workdir = default_workdir
plist_env: dict[str, str] = {}

if plist_path and os.path.isfile(plist_path):
    try:
        with open(plist_path, "rb") as fh:
            data = plistlib.load(fh)
        if isinstance(data, dict):
            prog = data.get("ProgramArguments")
            if isinstance(prog, list) and prog and isinstance(prog[0], str) and prog[0].strip():
                interp = prog[0].strip()
                if len(prog) >= 2 and all(isinstance(x, str) for x in prog[1:]):
                    cmd_args = list(prog[1:])
            env_dict = data.get("EnvironmentVariables")
            if isinstance(env_dict, dict):
                for k, v in env_dict.items():
                    if isinstance(k, str) and isinstance(v, str):
                        plist_env[k] = v
                if plist_env.get("PYTHONPATH", "").strip():
                    pythonpath = plist_env["PYTHONPATH"].strip()
            wd = data.get("WorkingDirectory")
            if isinstance(wd, str) and wd.strip():
                raw_workdir = wd.strip()
    except Exception:
        pass

if service == "host_task_daemon" and not any(
    tok == "--env-file" or tok.startswith("--env-file=") for tok in cmd_args
):
    cmd_args.extend(["--env-file", daemon_env_file])

if "--self-test" not in cmd_args:
    cmd_args.append("--self-test")

child_env = dict(os.environ)
for k, v in plist_env.items():
    if k != "PATH":
        child_env[k] = v
child_env["PYTHONPATH"] = pythonpath
child_env["PYTHONUNBUFFERED"] = "1"
child_env["PYTHONDONTWRITEBYTECODE"] = "1"

effective_home = str(child_env.get("HOME") or os.environ.get("HOME") or "").strip()

def _resolve_service_path(raw: str, wd: str, eff_home: str) -> str:
    p = str(raw or "").strip()
    if not p:
        return ""
    if p == "~":
        p = eff_home or os.path.expanduser("~")
    elif p.startswith("~/"):
        p = os.path.join(eff_home or os.path.expanduser("~"), p[2:])
    elif p.startswith("~"):
        p = os.path.expanduser(p)
    if not os.path.isabs(p):
        p = os.path.join(wd, p)
    return os.path.abspath(p)

workdir = _resolve_service_path(raw_workdir, repo_root, effective_home)

if service == "research_host":
    runtime_dir = os.path.join(repo_root, "scripts", "dalton", "research_runtime")
    if not str(child_env.get("DALTON_RESEARCH_HOST_EXTRA_MODULES") or "").strip() and os.path.isdir(
        os.path.join(runtime_dir, "host_connectors")
    ):
        child_env["DALTON_RESEARCH_HOST_EXTRA_MODULES"] = "host_connectors"
        if not str(child_env.get("DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH") or "").strip():
            child_env["DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH"] = runtime_dir

def _extract_cli_opt(args: list[str], opt: str) -> str:
    prefix = opt + "="
    for idx, tok in enumerate(args):
        if tok == opt and idx + 1 < len(args):
            return args[idx + 1].strip()
        if tok.startswith(prefix):
            return tok[len(prefix):].strip()
    return ""

_BRIDGE_MOD_CACHE = {"loaded": False, "mod": None}

def _load_bridge_module():
    if _BRIDGE_MOD_CACHE["loaded"]:
        return _BRIDGE_MOD_CACHE["mod"]
    _BRIDGE_MOD_CACHE["loaded"] = True
    bridge_script = os.path.join(repo_root, "scripts", "dalton", "researchdata_bridge.py")
    if os.path.isfile(bridge_script):
        try:
            with open(bridge_script, "r", encoding="utf-8", errors="replace") as bfh:
                bridge_src = bfh.read()
            if "def _read_env_file_dict(" in bridge_src:
                spec = importlib.util.spec_from_file_location("_dalton_bridge_redact_loader", bridge_script)
                if spec is not None and spec.loader is not None:
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    _BRIDGE_MOD_CACHE["mod"] = mod
                    return mod
        except BaseException:
            pass
    return None

def _parse_bridge_kv_file(path: str) -> dict[str, str]:
    """Match scripts/dalton/researchdata_bridge.py:_read_env_file_dict (literal KEY=VALUE, no ${...} expansion)."""
    mod = _load_bridge_module()
    if mod is not None:
        try:
            reader = getattr(mod, "_read_env_file_dict", None)
            if callable(reader):
                res = reader(Path(path))
                if isinstance(res, dict):
                    return {str(k): str(v) for k, v in res.items()}
        except BaseException:
            pass
    out: dict[str, str] = {}
    if not path or not os.path.isfile(path):
        return out
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip("'").strip('"')
                if k:
                    out[k] = v
    except OSError:
        return {}
    return out

def _parse_dotenv_file(path: str, base_env: dict[str, str]) -> dict[str, str]:
    try:
        from dotenv.main import DotEnv
        from dotenv.variables import parse_variables
        raw_items = DotEnv(
            dotenv_path=path,
            verbose=False,
            encoding="utf-8",
            interpolate=False,
            override=False,
        ).parse()
        resolved: dict[str, str] = {}
        for name, raw_val in raw_items:
            if not name or raw_val is None:
                continue
            atoms = parse_variables(raw_val)
            lookup: dict[str, str | None] = {}
            lookup.update(resolved)
            lookup.update(base_env)
            resolved[name] = "".join(atom.resolve(lookup) for atom in atoms)
        return resolved
    except Exception:
        pass
    resolved = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip()
                if not k:
                    continue
                try:
                    parts = shlex.split(v, comments=True, posix=True)
                    val = parts[0] if len(parts) == 1 else " ".join(parts)
                except ValueError:
                    if " #" in v:
                        v = v.split(" #", 1)[0].strip()
                    if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
                        v = v[1:-1]
                    val = v
                val = re.sub(
                    r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
                    lambda m: base_env.get(m.group(1), resolved.get(m.group(1), "")),
                    val,
                )
                resolved[k] = val
    except OSError:
        return {}
    return resolved

SECRET_KEY_RE = re.compile(
    r"(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|AUTHORIZATION|CREDENTIAL|PRIVATE_KEY|COOKIE|ACCESS_KEY|REFRESH_KEY)",
    re.IGNORECASE,
)

def _add_secrets_from_mapping(target: set[str], mapping: dict[str, str]) -> None:
    for k, v in mapping.items():
        val = str(v or "").strip()
        if SECRET_KEY_RE.search(str(k)) and len(val) >= 6:
            target.add(val)

def collect_secret_literals() -> list[str]:
    found: set[str] = set()
    _add_secrets_from_mapping(found, child_env)

    arg_env_file = _extract_cli_opt(cmd_args, "--env-file")
    arg_repo_env_file = _extract_cli_opt(cmd_args, "--repo-env-file")

    # Resolve paths under the LaunchAgent's WorkingDirectory and HOME.
    orig_cwd = os.getcwd()
    orig_home = os.environ.get("HOME")
    try:
        if effective_home:
            os.environ["HOME"] = effective_home
        if os.path.isdir(workdir):
            os.chdir(workdir)
        for p in reversed([
            *[_resolve_service_path(x.strip(), workdir, effective_home) for x in pythonpath.split(":") if x.strip()],
            os.path.join(repo_root, "src"),
            repo_root,
        ]):
            if p and os.path.isdir(p) and p not in sys.path:
                sys.path.insert(0, p)

        if service == "bridge":
            # Bridge loads shared repo .env via dotenv/capabilities and service env via
            # resolve_bridge_env_file_path + _read_env_file_dict (KEY=VALUE, no ${...} expansion).
            bridge_mod = _load_bridge_module()
            path_resolver = getattr(bridge_mod, "resolve_bridge_env_file_path", None) if bridge_mod is not None else None
            if callable(path_resolver):
                bridge_env_path = str(path_resolver(environ=child_env, working_dir=workdir))
            else:
                bridge_env_raw = str(child_env.get("DALTON_BRIDGE_ENV_FILE") or "").strip() or os.path.join(
                    effective_home or os.path.expanduser("~"), ".config", "dalton", "researchdata-bridge.env"
                )
                bridge_env_path = _resolve_service_path(bridge_env_raw, workdir, effective_home)
            if os.path.isfile(bridge_env_path):
                _add_secrets_from_mapping(found, _parse_bridge_kv_file(bridge_env_path))
                _add_secrets_from_mapping(found, _parse_dotenv_file(bridge_env_path, dict(child_env)))

            repo_candidates = [
                child_env.get("DALTON_DOTENV_PATH", ""),
                child_env.get("DALTON_REPO_ENV_FILE", ""),
                os.path.join(repo_root, ".env"),
            ]
            seen_repo: set[str] = set()
            accum: dict[str, str] = dict(child_env)
            for cand in repo_candidates:
                rp = _resolve_service_path(cand, workdir, effective_home)
                if not rp or rp in seen_repo or not os.path.isfile(rp):
                    continue
                seen_repo.add(rp)
                parsed_repo = _parse_dotenv_file(rp, accum)
                for k, v in parsed_repo.items():
                    accum.setdefault(k, v)
                _add_secrets_from_mapping(found, parsed_repo)
        elif service == "host_task_daemon":
            raw_candidates = [
                arg_env_file,
                child_env.get("DALTON_HOST_TASK_DAEMON_ENV_FILE", ""),
                daemon_env_file,
                os.path.join(repo_root, ".env"),
            ]
            seen_paths: set[str] = set()
            accum_env: dict[str, str] = dict(child_env)
            for cand in raw_candidates:
                ep = _resolve_service_path(cand, workdir, effective_home)
                if not ep or ep in seen_paths or not os.path.isfile(ep):
                    continue
                seen_paths.add(ep)
                _add_secrets_from_mapping(found, _parse_bridge_kv_file(ep))
                parsed = _parse_dotenv_file(ep, accum_env)
                for k, v in parsed.items():
                    accum_env.setdefault(k, v)
                _add_secrets_from_mapping(found, parsed)
        else:
            # research_host loads shared repo .env + host env via load_shared_and_host_env (dotenv).
            eff_host_raw = (
                arg_env_file
                or str(child_env.get("DALTON_RESEARCH_HOST_ENV_FILE") or "").strip()
                or host_env_file
            )
            eff_repo_raw = (
                arg_repo_env_file
                or str(child_env.get("DALTON_DOTENV_PATH") or "").strip()
                or str(child_env.get("DALTON_REPO_ENV_FILE") or "").strip()
                or os.path.join(repo_root, ".env")
            )
            try:
                rh_file = os.path.join(repo_root, "src", "dalton", "research_host", "__main__.py")
                rh_has_loader = False
                if os.path.isfile(rh_file):
                    with open(rh_file, "r", encoding="utf-8", errors="replace") as rfh:
                        rh_has_loader = "def load_shared_and_host_env(" in rfh.read()
                if rh_has_loader:
                    rh_mod = importlib.import_module("src.dalton.research_host.__main__")
                    loader = getattr(rh_mod, "load_shared_and_host_env", None)
                    if callable(loader):
                        merged_native = dict(child_env)
                        loader(
                            env_file=eff_host_raw or None,
                            repo_env_file=eff_repo_raw or None,
                            environ=merged_native,
                        )
                        _add_secrets_from_mapping(found, merged_native)
            except BaseException:
                pass

            # Supplement via direct dotenv parsing of resolved repo & host env files (covers import failures / extra keys).
            raw_candidates = [
                arg_repo_env_file,
                child_env.get("DALTON_DOTENV_PATH", ""),
                child_env.get("DALTON_REPO_ENV_FILE", ""),
                os.path.join(repo_root, ".env"),
                arg_env_file,
                child_env.get("DALTON_RESEARCH_HOST_ENV_FILE", ""),
                host_env_file,
            ]
            seen_paths: set[str] = set()
            accum_env: dict[str, str] = dict(child_env)
            for cand in raw_candidates:
                ep = _resolve_service_path(cand, workdir, effective_home)
                if not ep or ep in seen_paths or not os.path.isfile(ep):
                    continue
                seen_paths.add(ep)
                parsed = _parse_dotenv_file(ep, accum_env)
                for k, v in parsed.items():
                    accum_env.setdefault(k, v)
                _add_secrets_from_mapping(found, parsed)
    finally:
        try:
            os.chdir(orig_cwd)
        except OSError:
            pass
        if orig_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = orig_home

    return sorted(found, key=len, reverse=True)

def redact_text(text: str) -> str:
    out = text
    out = re.sub(r"(?i)\b(Bearer|Basic)\s+(?!\[REDACTED\])[A-Za-z0-9._~+/=-]{4,}", r"\1 [REDACTED]", out)
    out = re.sub(
        r'(?i)("[^"]*(?:token|secret|password|passwd|api_key|apikey|authorization|credential|private_key|cookie|access_key|refresh_key)[^"]*")\s*:\s*"[^"]*"',
        r'\1: "[REDACTED]"',
        out,
    )
    out = re.sub(
        r"""(?i)(\b[A-Za-z0-9_.-]*(?:token|secret|password|passwd|api_key|apikey|authorization|credential|private_key|cookie|access_key|refresh_key)[A-Za-z0-9_.-]*\b)\s*([=:])\s*(?!\[REDACTED\])(?:"[^"]*"|'[^']*'|[^\s,;)}\]]+)""",
        r"\1\2[REDACTED]",
        out,
    )
    out = re.sub(
        r"\b(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{8,}|xox[baprs]-[A-Za-z0-9-]{8,}|eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,})\b",
        "[REDACTED]",
        out,
    )
    for literal in collect_secret_literals():
        out = out.replace(literal, "[REDACTED]")
    return out

def fail_with_output(exit_code: int, raw_output: str) -> None:
    redacted = redact_text(raw_output)
    lines = redacted.splitlines()
    tail_lines = lines[-20:] if lines else []
    print(f"ERROR: {label} pre-deploy self-test failed (exit={exit_code}):", file=sys.stderr)
    if tail_lines:
        print("\n".join(tail_lines), file=sys.stderr)
    sys.exit(exit_code if exit_code != 0 else 1)

if not os.path.isdir(workdir):
    fail_with_output(1, f"WorkingDirectory does not exist: {workdir}")

if "/" in interp or interp.startswith("~"):
    cand_interp = _resolve_service_path(interp, workdir, effective_home)
    resolved_interp = cand_interp if (os.path.isfile(cand_interp) and os.access(cand_interp, os.X_OK)) else None
else:
    resolved_interp = shutil.which(interp)
if not resolved_interp:
    fail_with_output(1, f"Interpreter not found or not executable: {interp}")

run_argv = [resolved_interp]
if not (cmd_args and cmd_args[0] == "-B"):
    run_argv.append("-B")
run_argv.extend(cmd_args)

try:
    proc = subprocess.run(
        run_argv,
        cwd=workdir,
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=timeout_s,
    )
except subprocess.TimeoutExpired as exc:
    partial = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout.decode("utf-8", errors="replace") if exc.stdout else "")
    fail_with_output(124, f"{partial}\nSelf-test timed out after {timeout_s}s".strip())
except OSError as exc:
    fail_with_output(1, f"Failed to run self-test: {exc}")

if proc.returncode != 0:
    fail_with_output(proc.returncode, proc.stdout or "")

print(f"{label} pre-deploy self-test ok")
sys.exit(0)
PY
  return "$rc"
}

run_bridge_self_test() {
  _run_host_service_self_test "bridge"
}

run_research_host_self_test() {
  _run_host_service_self_test "research_host"
}

run_host_task_daemon_self_test() {
  _run_host_service_self_test "host_task_daemon"
}

_read_research_host_admin_token() {
  local _xtrace_was_on=0 rc=0 py=""
  case "$-" in
    *x*) _xtrace_was_on=1; set +x ;;
  esac
  py=$(_resolve_deploy_python 2>/dev/null || true)
  if [ -z "$py" ]; then
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  "$py" -B - "$REPO_ROOT" "$RESEARCH_HOST_PLIST_FILE" "${RESEARCH_HOST_ENV_FILE:-$HOME/.config/dalton/research-host.env}" <<'PY' || rc=$?
import importlib
import os
import plistlib
import re
import shlex
import sys

repo_root, plist_path, default_host_env = sys.argv[1:4]

prog_args: list[str] = []
plist_env: dict[str, str] = {}
raw_workdir = repo_root
if plist_path and os.path.isfile(plist_path):
    try:
        with open(plist_path, "rb") as fh:
            data = plistlib.load(fh)
        if isinstance(data, dict):
            prog = data.get("ProgramArguments")
            if isinstance(prog, list) and all(isinstance(x, str) for x in prog):
                prog_args = list(prog[1:])
            env_dict = data.get("EnvironmentVariables")
            if isinstance(env_dict, dict):
                for k, v in env_dict.items():
                    if isinstance(k, str) and isinstance(v, str):
                        plist_env[k] = v
            wd = data.get("WorkingDirectory")
            if isinstance(wd, str) and wd.strip():
                raw_workdir = wd.strip()
    except Exception:
        pass

effective_home = str(plist_env.get("HOME") or os.environ.get("HOME") or "").strip()

def _resolve_service_path(raw: str, wd: str, eff_home: str) -> str:
    p = str(raw or "").strip()
    if not p:
        return ""
    if p == "~":
        p = eff_home or os.path.expanduser("~")
    elif p.startswith("~/"):
        p = os.path.join(eff_home or os.path.expanduser("~"), p[2:])
    elif p.startswith("~"):
        p = os.path.expanduser(p)
    if not os.path.isabs(p):
        p = os.path.join(wd, p)
    return os.path.abspath(p)

workdir = _resolve_service_path(raw_workdir, repo_root, effective_home)

def _extract_opt(args: list[str], opt: str) -> str:
    prefix = opt + "="
    for idx, tok in enumerate(args):
        if tok == opt and idx + 1 < len(args):
            return args[idx + 1].strip()
        if tok.startswith(prefix):
            return tok[len(prefix):].strip()
    return ""

arg_env_file = _extract_opt(prog_args, "--env-file")
arg_repo_env_file = _extract_opt(prog_args, "--repo-env-file")

effective_host_env = (
    arg_env_file
    or str(plist_env.get("DALTON_RESEARCH_HOST_ENV_FILE") or "").strip()
    or default_host_env
)
effective_repo_env = (
    arg_repo_env_file
    or str(plist_env.get("DALTON_DOTENV_PATH") or "").strip()
    or str(plist_env.get("DALTON_REPO_ENV_FILE") or "").strip()
    or os.path.join(repo_root, ".env")
)

orig_cwd = os.getcwd()
orig_home = os.environ.get("HOME")
token = ""
try:
    if effective_home:
        os.environ["HOME"] = effective_home
    if os.path.isdir(workdir):
        os.chdir(workdir)

    # 1) Reuse research_host's own load_shared_and_host_env under plist WorkingDirectory & HOME.
    for p in reversed([
        *[_resolve_service_path(x.strip(), workdir, effective_home) for x in str(plist_env.get("PYTHONPATH") or "").split(":") if x.strip()],
        os.path.join(repo_root, "src"),
        repo_root,
    ]):
        if p and os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, p)

    used_native = False
    try:
        rh_file = os.path.join(repo_root, "src", "dalton", "research_host", "__main__.py")
        rh_has_loader = False
        if os.path.isfile(rh_file):
            with open(rh_file, "r", encoding="utf-8", errors="replace") as rfh:
                rh_has_loader = "def load_shared_and_host_env(" in rfh.read()
        if rh_has_loader:
            rh_mod = importlib.import_module("src.dalton.research_host.__main__")
            loader = getattr(rh_mod, "load_shared_and_host_env", None)
            if callable(loader):
                merged_env = dict(plist_env)
                if effective_home:
                    merged_env.setdefault("HOME", effective_home)
                loader(
                    env_file=effective_host_env or None,
                    repo_env_file=effective_repo_env or None,
                    environ=merged_env,
                )
                token = str(merged_env.get("DALTON_RESEARCH_ADMIN_TOKEN") or "").strip()
                used_native = True
    except BaseException:
        used_native = False

    # 2) Fallback with identical precedence, path resolution & python-dotenv parsing (for minimal test checkouts).
    if not used_native:
        def _parse_dotenv(path: str, base: dict[str, str]) -> dict[str, str]:
            try:
                from dotenv.main import DotEnv
                from dotenv.variables import parse_variables
                raw_items = DotEnv(
                    dotenv_path=path,
                    verbose=False,
                    encoding="utf-8",
                    interpolate=False,
                    override=False,
                ).parse()
                out: dict[str, str] = {}
                for name, raw_val in raw_items:
                    if not name or raw_val is None:
                        continue
                    atoms = parse_variables(raw_val)
                    lookup: dict[str, str | None] = {}
                    lookup.update(out)
                    lookup.update(base)
                    out[name] = "".join(atom.resolve(lookup) for atom in atoms)
                return out
            except Exception:
                pass
            out = {}
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    for raw in fh:
                        line = raw.strip()
                        if not line or line.startswith("#"):
                            continue
                        if line.startswith("export "):
                            line = line[7:].strip()
                        if "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip()
                        if not k:
                            continue
                        try:
                            parts = shlex.split(v, comments=True, posix=True)
                            val = parts[0] if len(parts) == 1 else " ".join(parts)
                        except ValueError:
                            if " #" in v:
                                v = v.split(" #", 1)[0].strip()
                            if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
                                v = v[1:-1]
                            val = v
                        val = re.sub(
                            r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
                            lambda m: base.get(m.group(1), out.get(m.group(1), "")),
                            val,
                        )
                        out[k] = val
            except OSError:
                return {}
            return out

        merged_env = dict(plist_env)
        if effective_home:
            merged_env.setdefault("HOME", effective_home)
        disabled_raw = merged_env.get("PYTHON_DOTENV_DISABLED", os.environ.get("PYTHON_DOTENV_DISABLED", ""))
        dotenv_disabled = str(disabled_raw).strip().casefold() in {"1", "true", "t", "yes", "y"}
        if not dotenv_disabled and effective_repo_env:
            rp = _resolve_service_path(effective_repo_env, workdir, effective_home)
            if os.path.isfile(rp):
                for k, v in _parse_dotenv(rp, merged_env).items():
                    merged_env.setdefault(k, v)
        if effective_host_env:
            hp = _resolve_service_path(effective_host_env, workdir, effective_home)
            if os.path.isfile(hp):
                for k, v in _parse_dotenv(hp, merged_env).items():
                    merged_env.setdefault(k, v)
        token = str(merged_env.get("DALTON_RESEARCH_ADMIN_TOKEN") or "").strip()
finally:
    try:
        os.chdir(orig_cwd)
    except OSError:
        pass
    if orig_home is None:
        os.environ.pop("HOME", None)
    else:
        os.environ["HOME"] = orig_home

if token:
    sys.stdout.write(token)
    sys.exit(0)
sys.exit(1)
PY
  if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
  return "$rc"
}

_research_host_drain_body_drained() {
  local body="${1:-}" py=""
  if [ -z "$body" ]; then
    return 1
  fi
  py=$(_resolve_deploy_python) || return 1
  "$py" -B -c 'import json, sys
try:
    data = json.loads(sys.stdin.read())
except Exception:
    sys.exit(1)
if not isinstance(data, dict):
    sys.exit(1)
ok = (data.get("ok") is True) and (data.get("draining") is True) and (data.get("in_flight") == 0)
sys.exit(0 if ok else 1)' <<<"$body"
}

_research_host_drain_body_active() {
  local body="${1:-}" py=""
  if [ -z "$body" ]; then
    return 1
  fi
  py=$(_resolve_deploy_python) || return 1
  "$py" -B -c 'import json, sys
try:
    data = json.loads(sys.stdin.read())
except Exception:
    sys.exit(1)
if not isinstance(data, dict):
    sys.exit(1)
ok = (data.get("ok") is True) and (data.get("draining") is False)
sys.exit(0 if ok else 1)' <<<"$body"
}

_bridge_health_body_ok() {
  local body="${1:-}" py=""
  if [ -z "$body" ]; then
    return 1
  fi
  py=$(_resolve_deploy_python) || return 1
  "$py" -B -c 'import json, sys
try:
    data = json.loads(sys.stdin.read())
except Exception:
    sys.exit(1)
if not isinstance(data, dict):
    sys.exit(1)
sv = data.get("server_version")
sv_ok = isinstance(sv, str) and bool(sv.strip()) and sv.strip().lower() != "unknown"
ok = (data.get("ok") is True) and (data.get("draining") is not True) and sv_ok
sys.exit(0 if ok else 1)' <<<"$body"
}

_fetch_research_host_health_body() {
  local max_time="${1:-5}"
  local _xtrace_was_on=0 token="" rc=0 body=""
  case "$-" in
    *x*) _xtrace_was_on=1; set +x ;;
  esac
  if token=$(_read_research_host_admin_token 2>/dev/null) && [ -n "$token" ]; then
    body=$(curl -q -sf --max-time "$max_time" --noproxy '*' -H @- "http://127.0.0.1:${RESEARCH_HOST_PORT}/admin/health" <<<"Authorization: Bearer ${token}" 2>/dev/null) || rc=$?
    token=""
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    if [ "$rc" -eq 0 ] && [ -n "$body" ]; then
      printf '%s' "$body"
      return 0
    fi
    return "${rc:-1}"
  fi
  token=""
  body=$(curl -q -sf --max-time "$max_time" --noproxy '*' "http://127.0.0.1:${RESEARCH_HOST_PORT}/healthz" 2>/dev/null) || rc=$?
  if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
  if [ "$rc" -eq 0 ] && [ -n "$body" ]; then
    printf '%s' "$body"
    return 0
  fi
  return "${rc:-1}"
}

# Resolve and pin the expected Guidepoint target_owner BEFORE draining/restarting research-host.
# Prints one of: "research_host_8951", "legacy_proxy_8943", or "none" (only when Guidepoint is
# not configured/active in this checkout or running host). Returns non-zero if production ownership
# cannot be confirmed so deploy aborts before restarting research-host.
_resolve_expected_guidepoint_owner() {
  local py="" live_body=""
  py=$(_resolve_deploy_python) || return 1
  live_body=$(_fetch_research_host_health_body 5 || true)
  "$py" -B - "$REPO_ROOT" "$RESEARCH_HOST_PLIST_FILE" "${RESEARCH_HOST_ENV_FILE:-$HOME/.config/dalton/research-host.env}" "$live_body" <<'PY'
import importlib
import json
import os
import plistlib
import sys

repo_root, plist_path, default_host_env, live_body = sys.argv[1:5]
VALID_OWNERS = {"legacy_proxy_8943", "research_host_8951"}

prog_args: list[str] = []
plist_env: dict[str, str] = {}
raw_workdir = repo_root
if plist_path and os.path.isfile(plist_path):
    try:
        with open(plist_path, "rb") as fh:
            plist_data = plistlib.load(fh)
        if isinstance(plist_data, dict):
            prog = plist_data.get("ProgramArguments")
            if isinstance(prog, list) and all(isinstance(x, str) for x in prog):
                prog_args = list(prog[1:])
            env_dict = plist_data.get("EnvironmentVariables")
            if isinstance(env_dict, dict):
                for k, v in env_dict.items():
                    if isinstance(k, str) and isinstance(v, str):
                        plist_env[k] = v
            wd = plist_data.get("WorkingDirectory")
            if isinstance(wd, str) and wd.strip():
                raw_workdir = wd.strip()
    except Exception:
        pass

effective_home = str(plist_env.get("HOME") or os.environ.get("HOME") or "").strip()

def _resolve_path(raw: str, wd: str, eff_home: str) -> str:
    p = str(raw or "").strip()
    if not p:
        return ""
    if p == "~":
        p = eff_home or os.path.expanduser("~")
    elif p.startswith("~/"):
        p = os.path.join(eff_home or os.path.expanduser("~"), p[2:])
    elif p.startswith("~"):
        p = os.path.expanduser(p)
    if not os.path.isabs(p):
        p = os.path.join(wd, p)
    return os.path.abspath(p)

workdir = _resolve_path(raw_workdir, repo_root, effective_home)

def _extract_opt(args: list[str], opt: str) -> str:
    prefix = opt + "="
    for idx, tok in enumerate(args):
        if tok == opt and idx + 1 < len(args):
            return args[idx + 1].strip()
        if tok.startswith(prefix):
            return tok[len(prefix):].strip()
    return ""

# Merge plist env + research-host env files so DALTON_GUIDEPOINT_OWNERSHIP_FILE in host env is honored.
service_env = dict(plist_env)
orig_cwd = os.getcwd()
orig_home = os.environ.get("HOME")
try:
    if effective_home:
        os.environ["HOME"] = effective_home
    if os.path.isdir(workdir):
        os.chdir(workdir)
    for p in reversed([
        *[_resolve_path(x.strip(), workdir, effective_home) for x in str(plist_env.get("PYTHONPATH") or "").split(":") if x.strip()],
        os.path.join(repo_root, "src"),
        repo_root,
    ]):
        if p and os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, p)
    eff_host_env = _extract_opt(prog_args, "--env-file") or str(plist_env.get("DALTON_RESEARCH_HOST_ENV_FILE") or "").strip() or default_host_env
    eff_repo_env = (
        _extract_opt(prog_args, "--repo-env-file")
        or str(plist_env.get("DALTON_DOTENV_PATH") or "").strip()
        or str(plist_env.get("DALTON_REPO_ENV_FILE") or "").strip()
        or os.path.join(repo_root, ".env")
    )
    try:
        rh_file = os.path.join(repo_root, "src", "dalton", "research_host", "__main__.py")
        rh_has_loader = False
        if os.path.isfile(rh_file):
            with open(rh_file, "r", encoding="utf-8", errors="replace") as rfh:
                rh_has_loader = "def load_shared_and_host_env(" in rfh.read()
        if rh_has_loader:
            rh_mod = importlib.import_module("src.dalton.research_host.__main__")
            loader = getattr(rh_mod, "load_shared_and_host_env", None)
            if callable(loader):
                loader(env_file=eff_host_env or None, repo_env_file=eff_repo_env or None, environ=service_env)
    except BaseException:
        pass
finally:
    try:
        os.chdir(orig_cwd)
    except OSError:
        pass
    if orig_home is None:
        os.environ.pop("HOME", None)
    else:
        os.environ["HOME"] = orig_home

explicit_raw = (
    str(service_env.get("DALTON_GUIDEPOINT_OWNERSHIP_FILE") or "").strip()
    or str(service_env.get("DALTON_HOST_OWNERSHIP_FILE") or "").strip()
    or str(os.environ.get("DALTON_GUIDEPOINT_OWNERSHIP_FILE") or "").strip()
    or str(os.environ.get("DALTON_HOST_OWNERSHIP_FILE") or "").strip()
)
canonical_path = os.path.abspath(
    os.path.join(repo_root, "var", "dalton", "cutover-snapshots", "research-host", "handoff-journal.json")
)
target_path = _resolve_path(explicit_raw, workdir, effective_home) if explicit_raw else canonical_path

gp_probe = None
if live_body:
    try:
        live_obj = json.loads(live_body)
        if isinstance(live_obj, dict):
            probes = live_obj.get("probes")
            if isinstance(probes, dict) and isinstance(probes.get("guidepoint"), dict):
                gp_probe = probes.get("guidepoint")
    except Exception:
        gp_probe = None

host_connectors_dir = os.path.join(repo_root, "scripts", "dalton", "research_runtime", "host_connectors")
production_gp_active = (
    (gp_probe is not None)
    or bool(explicit_raw)
    or os.path.isdir(host_connectors_dir)
    or os.path.exists(target_path)
)

file_owner = ""
file_err = ""
if not os.path.isfile(target_path):
    file_err = "missing"
else:
    try:
        with open(target_path, "r", encoding="utf-8") as fh:
            obj = json.load(fh)
        if not isinstance(obj, dict):
            file_err = "not a JSON object"
        else:
            raw = str(obj.get("target_owner") or "").strip()
            if raw in VALID_OWNERS:
                file_owner = raw
            else:
                file_err = f"invalid target_owner={raw!r}"
    except Exception as exc:
        file_err = f"unreadable ({type(exc).__name__})"

if file_owner:
    if isinstance(gp_probe, dict) and gp_probe.get("owner_lock_held") is True and file_owner != "research_host_8951":
        print(
            f"ERROR: Guidepoint ownership conflict before restart: running research-host holds owner lock "
            f"but ownership file {target_path} declares target_owner={file_owner!r}",
            file=sys.stderr,
        )
        sys.exit(1)
    print(file_owner)
    sys.exit(0)

if production_gp_active:
    print(
        f"ERROR: cannot confirm expected Guidepoint ownership before restarting research-host "
        f"(ownership file {target_path}: {file_err}); aborting before drain/restart",
        file=sys.stderr,
    )
    sys.exit(1)

print("none")
sys.exit(0)
PY
}

_research_host_health_body_ok() {
  local body="${1:-}" pinned_owner="${2:-${EXPECTED_GUIDEPOINT_OWNER:-}}" py=""
  if [ -z "$body" ]; then
    return 1
  fi
  py=$(_resolve_deploy_python) || return 1
  "$py" -B - "$REPO_ROOT" "$RESEARCH_HOST_PLIST_FILE" "$pinned_owner" "$body" <<'PY'
import json
import os
import plistlib
import sys

repo_root, plist_path, pinned_owner, body_raw = sys.argv[1:5]
try:
    data = json.loads(body_raw)
except Exception:
    sys.exit(1)
if not isinstance(data, dict):
    sys.exit(1)
if data.get("ok") is not True or data.get("draining") is True:
    sys.exit(1)

VALID_OWNERS = {"legacy_proxy_8943", "research_host_8951"}
pinned = str(pinned_owner or "").strip()

effective_target_owner = ""
if pinned in VALID_OWNERS:
    effective_target_owner = pinned
elif pinned == "none":
    effective_target_owner = ""
else:
    # Fallback when called directly without pre-pinned EXPECTED_GUIDEPOINT_OWNER.
    raw_workdir = repo_root
    plist_env: dict[str, str] = {}
    if plist_path and os.path.isfile(plist_path):
        try:
            with open(plist_path, "rb") as fh:
                plist_data = plistlib.load(fh)
            if isinstance(plist_data, dict):
                env_dict = plist_data.get("EnvironmentVariables")
                if isinstance(env_dict, dict):
                    for k, v in env_dict.items():
                        if isinstance(k, str) and isinstance(v, str):
                            plist_env[k] = v
                wd = plist_data.get("WorkingDirectory")
                if isinstance(wd, str) and wd.strip():
                    raw_workdir = wd.strip()
        except Exception:
            pass
    eff_home = str(plist_env.get("HOME") or os.environ.get("HOME") or "").strip()
    def _res(raw: str, wd: str) -> str:
        p = str(raw or "").strip()
        if not p:
            return ""
        if p == "~":
            p = eff_home or os.path.expanduser("~")
        elif p.startswith("~/"):
            p = os.path.join(eff_home or os.path.expanduser("~"), p[2:])
        elif p.startswith("~"):
            p = os.path.expanduser(p)
        if not os.path.isabs(p):
            p = os.path.join(wd, p)
        return os.path.abspath(p)
    wd = _res(raw_workdir, repo_root)
    explicit = (
        str(plist_env.get("DALTON_GUIDEPOINT_OWNERSHIP_FILE") or "").strip()
        or str(plist_env.get("DALTON_HOST_OWNERSHIP_FILE") or "").strip()
        or str(os.environ.get("DALTON_GUIDEPOINT_OWNERSHIP_FILE") or "").strip()
        or str(os.environ.get("DALTON_HOST_OWNERSHIP_FILE") or "").strip()
    )
    cand_path = _res(explicit, wd) if explicit else os.path.abspath(
        os.path.join(repo_root, "var", "dalton", "cutover-snapshots", "research-host", "handoff-journal.json")
    )
    if os.path.isfile(cand_path):
        try:
            with open(cand_path, "r", encoding="utf-8") as fh:
                obj = json.load(fh)
            raw = str(obj.get("target_owner") or "").strip() if isinstance(obj, dict) else ""
            if raw in VALID_OWNERS:
                effective_target_owner = raw
            else:
                sys.exit(1)
        except Exception:
            sys.exit(1)

probes = data.get("probes")
gp_probe = probes.get("guidepoint") if isinstance(probes, dict) else None
probe_owner = str(gp_probe.get("target_owner") or "").strip() if isinstance(gp_probe, dict) else ""

if effective_target_owner in VALID_OWNERS:
    # Both production Guidepoint ownerships require an explicit Guidepoint probe matching
    # target_owner, owner_lock_held, and standby; responses lacking probes.guidepoint are not ready.
    if not isinstance(gp_probe, dict):
        sys.exit(1)
    if probe_owner != effective_target_owner:
        sys.exit(1)
    if effective_target_owner == "research_host_8951":
        if gp_probe.get("owner_lock_held") is not True or gp_probe.get("standby") is not False:
            sys.exit(1)
    elif effective_target_owner == "legacy_proxy_8943":
        if gp_probe.get("owner_lock_held") is not False or gp_probe.get("standby") is not True:
            sys.exit(1)
elif isinstance(gp_probe, dict) and probe_owner in VALID_OWNERS:
    if probe_owner == "research_host_8951":
        if gp_probe.get("owner_lock_held") is not True or gp_probe.get("standby") is not False:
            sys.exit(1)
    elif probe_owner == "legacy_proxy_8943":
        if gp_probe.get("owner_lock_held") is not False or gp_probe.get("standby") is not True:
            sys.exit(1)

sys.exit(0)
PY
}

_research_service_health_body_ok() {
  _bridge_health_body_ok "${1:-}"
}

_split_curl_body_and_code() {
  local raw="${1:-}"
  CURL_RESP_BODY=""
  CURL_RESP_CODE=""
  if [ -z "$raw" ]; then
    return 0
  fi
  local last_line=""
  last_line=$(printf '%s' "$raw" | awk 'END{print}')
  case "$last_line" in
    [0-9][0-9][0-9])
      CURL_RESP_CODE="$last_line"
      CURL_RESP_BODY=$(printf '%s\n' "$raw" | sed '$d')
      ;;
    *)
      CURL_RESP_BODY="$raw"
      CURL_RESP_CODE="200"
      ;;
  esac
}

drain_research_host() {
  local _xtrace_was_on=0
  case "$-" in
    *x*) _xtrace_was_on=1; set +x ;;
  esac
  local timeout="${1:-$RESEARCH_HOST_DRAIN_TIMEOUT}"
  local token="" raw_resp="" body="" http_code="" rc=0 ok=0 deadline=0 now=0 remaining=0 max_time=5 sleep_s=0
  if ! token=$(_read_research_host_admin_token); then
    echo "ERROR: cannot read DALTON_RESEARCH_ADMIN_TOKEN (checked plist ${RESEARCH_HOST_PLIST_FILE} and ${RESEARCH_HOST_ENV_FILE})" >&2
    token=""
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  RESEARCH_HOST_DRAINED=1
  RESEARCH_HOST_TOUCHED=1
  deadline=$(( $(date +%s) + timeout ))
  max_time=5
  if [ "$timeout" -lt "$max_time" ] 2>/dev/null; then
    max_time="$timeout"
  fi
  if [ "$max_time" -lt 1 ] 2>/dev/null; then
    max_time=1
  fi
  rc=0
  raw_resp=$(curl -q -sS --max-time "$max_time" --noproxy '*' -w '\n%{http_code}' -X POST -H "Content-Type: application/json" -H @- -d '{"drain":true}' "http://127.0.0.1:${RESEARCH_HOST_PORT}/admin/drain" <<<"Authorization: Bearer ${token}" 2>/dev/null) || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "ERROR: research-host POST /admin/drain failed (exit=${rc})" >&2
    token=""
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  _split_curl_body_and_code "$raw_resp"
  body="$CURL_RESP_BODY"
  http_code="$CURL_RESP_CODE"
  if [ "$http_code" = "401" ]; then
    echo "ERROR: research-host POST /admin/drain returned HTTP 401 (unauthorized)" >&2
    RESEARCH_HOST_DRAINED=0
    token=""
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  if [ "$http_code" != "200" ]; then
    echo "ERROR: research-host POST /admin/drain returned HTTP ${http_code:-unknown}" >&2
    token=""
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  if _research_host_drain_body_drained "$body"; then
    token=""
    echo "research-host drained (in_flight=0)"
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 0
  fi
  while :; do
    now=$(date +%s)
    remaining=$(( deadline - now ))
    if [ "$remaining" -le 0 ]; then
      break
    fi
    max_time=5
    if [ "$remaining" -lt "$max_time" ]; then
      max_time="$remaining"
    fi
    rc=0
    raw_resp=$(curl -q -sS --max-time "$max_time" --noproxy '*' -w '\n%{http_code}' -H @- "http://127.0.0.1:${RESEARCH_HOST_PORT}/admin/drain" <<<"Authorization: Bearer ${token}" 2>/dev/null) || rc=$?
    if [ "$rc" -eq 0 ]; then
      _split_curl_body_and_code "$raw_resp"
      body="$CURL_RESP_BODY"
      http_code="$CURL_RESP_CODE"
      if [ "$http_code" = "401" ]; then
        echo "ERROR: research-host GET /admin/drain returned HTTP 401 (unauthorized)" >&2
        token=""
        if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
        return 1
      fi
      if [ "$http_code" = "200" ] && _research_host_drain_body_drained "$body"; then
        ok=1
        break
      fi
    fi
    now=$(date +%s)
    remaining=$(( deadline - now ))
    if [ "$remaining" -le 0 ]; then
      break
    fi
    sleep_s="${RESEARCH_HOST_POLL_INTERVAL}"
    if [ "$sleep_s" -gt 0 ] 2>/dev/null; then
      if [ "$remaining" -lt "$sleep_s" ]; then
        sleep_s="$remaining"
      fi
      sleep "$sleep_s" &
      ACTIVE_SLEEP_PID=$!
      wait "$ACTIVE_SLEEP_PID" 2>/dev/null || true
      ACTIVE_SLEEP_PID=""
    fi
  done
  token=""
  if [ "$ok" = "1" ]; then
    echo "research-host drained (in_flight=0)"
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 0
  fi
  echo "ERROR: research-host drain timed out after ${timeout}s (in_flight did not reach 0)" >&2
  if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
  return 2
}

undrain_research_host() {
  local _xtrace_was_on=0
  case "$-" in
    *x*) _xtrace_was_on=1; set +x ;;
  esac
  local timeout="${1:-$RESEARCH_HOST_WAIT_TIMEOUT}"
  local token="" raw_resp="" body="" http_code="" rc=0 max_time=5
  if ! token=$(_read_research_host_admin_token); then
    echo "ERROR: cannot read DALTON_RESEARCH_ADMIN_TOKEN to restore research-host drain=false" >&2
    token=""
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  if [ "$timeout" -lt "$max_time" ] 2>/dev/null; then
    max_time="$timeout"
  fi
  if [ "$max_time" -lt 1 ] 2>/dev/null; then
    max_time=1
  fi
  rc=0
  raw_resp=$(curl -q -sS --max-time "$max_time" --noproxy '*' -w '\n%{http_code}' -X POST -H "Content-Type: application/json" -H @- -d '{"drain":false}' "http://127.0.0.1:${RESEARCH_HOST_PORT}/admin/drain" <<<"Authorization: Bearer ${token}" 2>/dev/null) || rc=$?
  token=""
  if [ "$rc" -ne 0 ]; then
    echo "ERROR: research-host POST /admin/drain (drain=false) failed (exit=${rc})" >&2
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  _split_curl_body_and_code "$raw_resp"
  body="$CURL_RESP_BODY"
  http_code="$CURL_RESP_CODE"
  if [ "$http_code" != "200" ] || ! _research_host_drain_body_active "$body"; then
    echo "ERROR: research-host POST /admin/drain (drain=false) did not confirm active state (http=${http_code:-unknown})" >&2
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  if ! wait_research_host_health "$timeout"; then
    echo "ERROR: research-host did not confirm accepting requests on /healthz after drain=false" >&2
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  RESEARCH_HOST_DRAINED=0
  echo "research-host undrained and accepting requests"
  if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
  return 0
}

wait_research_host_health() {
  local timeout="${1:-$RESEARCH_HOST_WAIT_TIMEOUT}"
  local ok=0 deadline=0 now=0 remaining=0 max_time=5 sleep_s=0 body="" rc=0
  deadline=$(( $(date +%s) + timeout ))
  while :; do
    now=$(date +%s)
    remaining=$(( deadline - now ))
    if [ "$remaining" -le 0 ]; then
      break
    fi
    max_time=5
    if [ "$remaining" -lt "$max_time" ]; then
      max_time="$remaining"
    fi
    if [ "$max_time" -lt 1 ] 2>/dev/null; then
      max_time=1
    fi
    rc=0
    body=$(_fetch_research_host_health_body "$max_time") || rc=$?
    if [ "$rc" -eq 0 ] && _research_host_health_body_ok "$body"; then
      ok=1
      break
    fi
    now=$(date +%s)
    remaining=$(( deadline - now ))
    if [ "$remaining" -le 0 ]; then
      break
    fi
    sleep_s="${RESEARCH_HOST_POLL_INTERVAL}"
    if [ "$sleep_s" -gt 0 ] 2>/dev/null; then
      if [ "$remaining" -lt "$sleep_s" ]; then
        sleep_s="$remaining"
      fi
      sleep "$sleep_s"
    fi
  done
  if [ "$ok" = "1" ]; then
    echo "research-host health ok"
    return 0
  fi
  echo "research-host health: failed (not ready within ${timeout}s)"
  return 1
}

_resolve_bridge_env_file() {
  local py="" resolved=""
  py=$(_resolve_deploy_python) || {
    printf '%s' "$BRIDGE_ENV_FILE"
    return 0
  }
  resolved=$("$py" -B - "$BRIDGE_PLIST_FILE" "$BRIDGE_ENV_FILE" "$REPO_ROOT" <<'PY'
import os, plistlib, sys

plist_path, default_env, repo_root = sys.argv[1:4]
eff_home = os.path.expanduser("~")
workdir = os.path.join(repo_root, "scripts", "dalton", "research_runtime")
env_raw = ""
if plist_path and os.path.isfile(plist_path):
    try:
        with open(plist_path, "rb") as fh:
            data = plistlib.load(fh)
        if isinstance(data, dict):
            raw_wd = data.get("WorkingDirectory")
            if isinstance(raw_wd, str) and raw_wd.strip():
                workdir = raw_wd.strip()
            env_vars = data.get("EnvironmentVariables")
            if isinstance(env_vars, dict):
                raw_h = env_vars.get("HOME")
                if isinstance(raw_h, str) and raw_h.strip():
                    eff_home = raw_h.strip()
                raw_e = env_vars.get("DALTON_BRIDGE_ENV_FILE")
                if isinstance(raw_e, str) and raw_e.strip():
                    env_raw = raw_e.strip()
    except Exception:
        pass

cand = env_raw or default_env
if cand == "~":
    cand = eff_home
elif cand.startswith("~/"):
    cand = os.path.join(eff_home, cand[2:])
if not os.path.isabs(cand):
    cand = os.path.join(workdir, cand)
print(os.path.abspath(cand), end="")
PY
  ) || resolved="$BRIDGE_ENV_FILE"
  printf '%s' "${resolved:-$BRIDGE_ENV_FILE}"
}

_read_bridge_admin_token() {
  local _xtrace_was_on=0
  case "$-" in
    *x*) _xtrace_was_on=1; set +x ;;
  esac
  local py="" resolved_env_file="" token=""
  py=$(_resolve_deploy_python) || {
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 1
  }
  resolved_env_file=$(_resolve_bridge_env_file)
  token=$("$py" -B - "$BRIDGE_PLIST_FILE" "$resolved_env_file" <<'PY'
import os, plistlib, sys

plist_path, env_path = sys.argv[1:3]
if plist_path and os.path.isfile(plist_path):
    try:
        with open(plist_path, "rb") as fh:
            data = plistlib.load(fh)
        env_vars = data.get("EnvironmentVariables") if isinstance(data, dict) else None
        if isinstance(env_vars, dict):
            tok = str(env_vars.get("DALTON_BRIDGE_ADMIN_TOKEN") or "").strip()
            if tok:
                print(tok, end="")
                sys.exit(0)
    except Exception:
        pass

vals = {}
if env_path and os.path.isfile(env_path):
    try:
        with open(env_path, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export "):].strip()
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                    v = v[1:-1]
                if k:
                    vals[k] = v
    except OSError:
        pass
tok = str(vals.get("DALTON_BRIDGE_ADMIN_TOKEN") or "").strip()
if tok:
    print(tok, end="")
    sys.exit(0)
sys.exit(1)
PY
  ) || {
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 1
  }
  if [ -z "$token" ]; then
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 1
  fi
  printf '%s' "$token"
  token=""
  [ "$_xtrace_was_on" = "1" ] && set -x
  return 0
}

_bridge_drain_body_drained() {
  local body="${1:-}" py=""
  py=$(_resolve_deploy_python) || return 1
  "$py" -B -c '
import json, sys
try:
    data = json.loads(sys.stdin.read())
except Exception:
    sys.exit(1)
if not isinstance(data, dict) or data.get("draining") is not True:
    sys.exit(1)
for key in ("inflight", "queued", "ingest_inflight"):
    v = data.get(key)
    if isinstance(v, bool) or not isinstance(v, int) or v != 0:
        sys.exit(1)
sys.exit(0)
' <<<"$body" 2>/dev/null
}

_bridge_drain_body_active() {
  local body="${1:-}" py=""
  py=$(_resolve_deploy_python) || return 1
  "$py" -B -c '
import json, sys
try:
    data = json.loads(sys.stdin.read())
except Exception:
    sys.exit(1)
if not isinstance(data, dict):
    sys.exit(1)
sys.exit(0 if data.get("draining") is False else 1)
' <<<"$body" 2>/dev/null
}

# Drain researchdata-bridge (:8960/admin/drain) matching rh_drain_bridge / preflight.py drain-bridge:
# POST {"drain":true}, then poll GET /admin/drain until draining==true and inflight/queued/ingest_inflight==0.
# Returns: 0 = drained, 1 = auth/transport/config error, 2 = drain timeout (work still in flight).
drain_bridge() {
  local _xtrace_was_on=0
  case "$-" in
    *x*) _xtrace_was_on=1; set +x ;;
  esac
  local timeout="${1:-$BRIDGE_DRAIN_TIMEOUT}"
  if ! [[ "$timeout" =~ ^[1-9][0-9]*$ ]]; then
    timeout=240
  fi
  local token="" raw_resp="" body="" http_code="" rc=0 ok=0 deadline=0 now=0 remaining=0 max_time=5 sleep_s=0
  if ! token=$(_read_bridge_admin_token); then
    echo "ERROR: cannot read DALTON_BRIDGE_ADMIN_TOKEN (checked plist ${BRIDGE_PLIST_FILE} and $(_resolve_bridge_env_file))" >&2
    token=""
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 1
  fi
  BRIDGE_DRAINED=1
  deadline=$(( $(date +%s) + timeout ))
  max_time=5
  if [ "$timeout" -lt "$max_time" ] 2>/dev/null; then
    max_time="$timeout"
  fi
  if [ "$max_time" -lt 1 ] 2>/dev/null; then
    max_time=1
  fi
  rc=0
  raw_resp=$(curl -q -sS --max-time "$max_time" --noproxy '*' -w '\n%{http_code}' -X POST -H "Content-Type: application/json" -H @- -d '{"drain":true}' "http://127.0.0.1:${BRIDGE_PORT}/admin/drain" <<<"Authorization: Bearer ${token}" 2>/dev/null) || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "ERROR: researchdata-bridge POST /admin/drain failed (exit=${rc})" >&2
    token=""
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 1
  fi
  _split_curl_body_and_code "$raw_resp"
  body="$CURL_RESP_BODY"
  http_code="$CURL_RESP_CODE"
  if [ "$http_code" = "401" ] || [ "$http_code" = "403" ]; then
    echo "ERROR: researchdata-bridge POST /admin/drain returned HTTP ${http_code} (unauthorized)" >&2
    BRIDGE_DRAINED=0
    token=""
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 1
  fi
  if [ "$http_code" != "200" ]; then
    echo "ERROR: researchdata-bridge POST /admin/drain returned HTTP ${http_code:-unknown}" >&2
    token=""
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 1
  fi
  if _bridge_drain_body_drained "$body"; then
    token=""
    echo "researchdata-bridge drained (inflight=0, queued=0, ingest_inflight=0)"
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 0
  fi
  while :; do
    now=$(date +%s)
    remaining=$(( deadline - now ))
    if [ "$remaining" -le 0 ]; then
      break
    fi
    max_time=5
    if [ "$remaining" -lt "$max_time" ]; then
      max_time="$remaining"
    fi
    rc=0
    raw_resp=$(curl -q -sS --max-time "$max_time" --noproxy '*' -w '\n%{http_code}' -H @- "http://127.0.0.1:${BRIDGE_PORT}/admin/drain" <<<"Authorization: Bearer ${token}" 2>/dev/null) || rc=$?
    if [ "$rc" -eq 0 ]; then
      _split_curl_body_and_code "$raw_resp"
      body="$CURL_RESP_BODY"
      http_code="$CURL_RESP_CODE"
      if [ "$http_code" = "401" ] || [ "$http_code" = "403" ]; then
        echo "ERROR: researchdata-bridge GET /admin/drain returned HTTP ${http_code} (unauthorized)" >&2
        token=""
        [ "$_xtrace_was_on" = "1" ] && set -x
        return 1
      fi
      if [ "$http_code" = "200" ] && _bridge_drain_body_drained "$body"; then
        ok=1
        break
      fi
    fi
    now=$(date +%s)
    remaining=$(( deadline - now ))
    if [ "$remaining" -le 0 ]; then
      break
    fi
    sleep_s="${BRIDGE_DRAIN_POLL_INTERVAL}"
    if [ "$sleep_s" -gt 0 ] 2>/dev/null; then
      if [ "$remaining" -lt "$sleep_s" ]; then
        sleep_s="$remaining"
      fi
      sleep "$sleep_s" &
      ACTIVE_SLEEP_PID=$!
      wait "$ACTIVE_SLEEP_PID" 2>/dev/null || true
      ACTIVE_SLEEP_PID=""
    fi
  done
  token=""
  if [ "$ok" = "1" ]; then
    echo "researchdata-bridge drained (inflight=0, queued=0, ingest_inflight=0)"
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 0
  fi
  echo "ERROR: researchdata-bridge drain timed out after ${timeout}s (inflight/queued/ingest_inflight did not reach 0)" >&2
  [ "$_xtrace_was_on" = "1" ] && set -x
  return 2
}

undrain_bridge() {
  local _xtrace_was_on=0
  case "$-" in
    *x*) _xtrace_was_on=1; set +x ;;
  esac
  local timeout="${1:-30}"
  local token="" raw_resp="" body="" http_code="" rc=0 max_time=5
  if ! token=$(_read_bridge_admin_token); then
    echo "ERROR: cannot read DALTON_BRIDGE_ADMIN_TOKEN to restore researchdata-bridge drain=false" >&2
    token=""
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 1
  fi
  if [ "$timeout" -lt "$max_time" ] 2>/dev/null; then
    max_time="$timeout"
  fi
  if [ "$max_time" -lt 1 ] 2>/dev/null; then
    max_time=1
  fi
  rc=0
  raw_resp=$(curl -q -sS --max-time "$max_time" --noproxy '*' -w '\n%{http_code}' -X POST -H "Content-Type: application/json" -H @- -d '{"drain":false}' "http://127.0.0.1:${BRIDGE_PORT}/admin/drain" <<<"Authorization: Bearer ${token}" 2>/dev/null) || rc=$?
  token=""
  if [ "$rc" -ne 0 ]; then
    echo "ERROR: researchdata-bridge POST /admin/drain (drain=false) failed (exit=${rc})" >&2
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 1
  fi
  _split_curl_body_and_code "$raw_resp"
  body="$CURL_RESP_BODY"
  http_code="$CURL_RESP_CODE"
  if [ "$http_code" != "200" ] || ! _bridge_drain_body_active "$body"; then
    echo "ERROR: researchdata-bridge POST /admin/drain (drain=false) did not confirm active state (http=${http_code:-unknown})" >&2
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 1
  fi
  if ! wait_bridge_health "$timeout"; then
    echo "ERROR: researchdata-bridge did not confirm accepting requests on /healthz after drain=false" >&2
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 1
  fi
  BRIDGE_DRAINED=0
  echo "researchdata-bridge undrained and accepting requests"
  [ "$_xtrace_was_on" = "1" ] && set -x
  return 0
}

wait_bridge_health() {
  local timeout="${1:-$BRIDGE_WAIT_TIMEOUT}"
  local req_max="${BRIDGE_HEALTH_REQUEST_TIMEOUT:-35}"
  local progress_interval=30
  local ok=0 start_ts=0 deadline=0 next_progress=0 now=0 elapsed=0 remaining=0 max_time=0 sleep_s=0 body="" rc=0
  start_ts=$(date +%s)
  deadline=$(( start_ts + timeout ))
  next_progress=$(( start_ts + progress_interval ))
  while :; do
    now=$(date +%s)
    remaining=$(( deadline - now ))
    if [ "$remaining" -le 0 ]; then
      break
    fi
    max_time="$req_max"
    if [ "$remaining" -lt "$max_time" ] 2>/dev/null; then
      max_time="$remaining"
    fi
    if [ "$max_time" -lt 1 ] 2>/dev/null; then
      max_time=1
    fi
    rc=0
    body=$(curl -q -sf --max-time "$max_time" --noproxy '*' "http://127.0.0.1:${BRIDGE_PORT}/healthz" 2>/dev/null) || rc=$?
    if [ "$rc" -eq 0 ] && _bridge_health_body_ok "$body"; then
      ok=1
      break
    fi
    now=$(date +%s)
    remaining=$(( deadline - now ))
    if [ "$remaining" -le 0 ]; then
      break
    fi
    if [ "$now" -ge "$next_progress" ]; then
      elapsed=$(( now - start_ts ))
      echo "bridge health: still waiting (${elapsed}s/${timeout}s elapsed, ${remaining}s remaining)"
      while [ "$next_progress" -le "$now" ]; do
        next_progress=$(( next_progress + progress_interval ))
      done
    fi
    sleep_s="${BRIDGE_POLL_INTERVAL}"
    if [ "$sleep_s" -gt 0 ] 2>/dev/null; then
      if [ "$remaining" -lt "$sleep_s" ]; then
        sleep_s="$remaining"
      fi
      sleep "$sleep_s"
    fi
  done
  if [ "$ok" = "1" ]; then
    echo "bridge health ok"
    return 0
  fi
  echo "bridge health: failed (not ready within ${timeout}s)"
  return 1
}

_alphaengine_mcp_tools_list_ok() {
  local body="${1:-}"
  [ -n "$body" ] || return 1
  local pybin="python3"
  [ -x "${REPO_ROOT}/.venv/bin/python" ] && pybin="${REPO_ROOT}/.venv/bin/python"
  "$pybin" -c '
import json, sys
try:
    data = json.loads(sys.stdin.read())
except Exception:
    sys.exit(1)
if not isinstance(data, dict) or data.get("error"):
    sys.exit(1)
result = data.get("result")
if not isinstance(result, dict):
    sys.exit(1)
tools = result.get("tools")
if not isinstance(tools, list) or not tools:
    sys.exit(1)
sys.exit(0)
' <<< "$body" 2>/dev/null
}

wait_alphaengine_mcp_health() {
  local timeout="${1:-$ALPHAENGINE_MCP_WAIT_TIMEOUT}"
  local ok=0 deadline=0 now=0 remaining=0 max_time=5 sleep_s=0 body="" rc=0
  local payload='{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
  deadline=$(( $(date +%s) + timeout ))
  while :; do
    now=$(date +%s)
    remaining=$(( deadline - now ))
    if [ "$remaining" -le 0 ]; then
      break
    fi
    max_time=5
    if [ "$remaining" -lt "$max_time" ] 2>/dev/null; then
      max_time="$remaining"
    fi
    if [ "$max_time" -lt 1 ] 2>/dev/null; then
      max_time=1
    fi
    rc=0
    body=$(curl -q -sf --max-time "$max_time" --noproxy '*' \
      -H 'Content-Type: application/json' \
      -H 'Accept: application/json' \
      -X POST --data "$payload" \
      "http://127.0.0.1:${ALPHAENGINE_MCP_PORT}/mcp" 2>/dev/null) || rc=$?
    if [ "$rc" -eq 0 ] && _alphaengine_mcp_tools_list_ok "$body"; then
      ok=1
      break
    fi
    now=$(date +%s)
    remaining=$(( deadline - now ))
    if [ "$remaining" -le 0 ]; then
      break
    fi
    sleep_s="${ALPHAENGINE_MCP_POLL_INTERVAL}"
    if [ "$sleep_s" -gt 0 ] 2>/dev/null; then
      if [ "$remaining" -lt "$sleep_s" ]; then
        sleep_s="$remaining"
      fi
      sleep "$sleep_s"
    fi
  done
  if [ "$ok" = "1" ]; then
    echo "alphaengine-mcp health ok"
    return 0
  fi
  echo "alphaengine-mcp health: failed (not ready within ${timeout}s)"
  return 1
}

_validate_host_task_daemon_timeouts() {
  if ! [[ "${HOST_TASK_DAEMON_DRAIN_TIMEOUT:-}" =~ ^[1-9][0-9]*$ ]]; then
    echo "WARN: invalid HOST_TASK_DAEMON_DRAIN_TIMEOUT='${HOST_TASK_DAEMON_DRAIN_TIMEOUT:-}'; using default 60" >&2
    HOST_TASK_DAEMON_DRAIN_TIMEOUT=60
  fi
  if ! [[ "${HOST_TASK_DAEMON_WAIT_TIMEOUT:-}" =~ ^[1-9][0-9]*$ ]]; then
    echo "WARN: invalid HOST_TASK_DAEMON_WAIT_TIMEOUT='${HOST_TASK_DAEMON_WAIT_TIMEOUT:-}'; using default 30" >&2
    HOST_TASK_DAEMON_WAIT_TIMEOUT=30
  fi
  if ! [[ "${HOST_TASK_DAEMON_POLL_INTERVAL:-}" =~ ^[1-9][0-9]*$ ]]; then
    echo "WARN: invalid HOST_TASK_DAEMON_POLL_INTERVAL='${HOST_TASK_DAEMON_POLL_INTERVAL:-}'; using default 1" >&2
    HOST_TASK_DAEMON_POLL_INTERVAL=1
  fi
}

_resolve_host_task_daemon_env_file() {
  local py=""
  py=$(_resolve_deploy_python 2>/dev/null || true)
  if [ -z "$py" ]; then
    printf '%s' "${HOST_TASK_DAEMON_ENV_FILE:-${HOME:-/tmp}/.config/dalton/host-task-daemon.env}"
    return 0
  fi
  "$py" -B - "$REPO_ROOT" "$HOST_TASK_DAEMON_PLIST_FILE" "${HOST_TASK_DAEMON_ENV_FILE:-${HOME:-/tmp}/.config/dalton/host-task-daemon.env}" <<'PY'
import os
import plistlib
import sys

repo_root, plist_path, default_env_file = sys.argv[1:4]
prog_args: list[str] = []
plist_env: dict[str, str] = {}
raw_workdir = repo_root

if plist_path and os.path.isfile(plist_path):
    try:
        with open(plist_path, "rb") as fh:
            data = plistlib.load(fh)
        if isinstance(data, dict):
            prog = data.get("ProgramArguments")
            if isinstance(prog, list) and all(isinstance(x, str) for x in prog):
                prog_args = list(prog[1:])
            env_dict = data.get("EnvironmentVariables")
            if isinstance(env_dict, dict):
                for k, v in env_dict.items():
                    if isinstance(k, str) and isinstance(v, str):
                        plist_env[k] = v
            wd = data.get("WorkingDirectory")
            if isinstance(wd, str) and wd.strip():
                raw_workdir = wd.strip()
    except Exception:
        pass

effective_home = str(plist_env.get("HOME") or os.environ.get("HOME") or "").strip()

def _resolve_path(raw: str, wd: str, eff_home: str) -> str:
    p = str(raw or "").strip()
    if not p:
        return ""
    if p == "~":
        p = eff_home or os.path.expanduser("~")
    elif p.startswith("~/"):
        p = os.path.join(eff_home or os.path.expanduser("~"), p[2:])
    elif p.startswith("~"):
        p = os.path.expanduser(p)
    if not os.path.isabs(p):
        p = os.path.join(wd, p)
    return os.path.abspath(p)

workdir = _resolve_path(raw_workdir, repo_root, effective_home)

arg_env = ""
for idx, tok in enumerate(prog_args):
    if tok == "--env-file" and idx + 1 < len(prog_args):
        arg_env = prog_args[idx + 1].strip()
        break
    if tok.startswith("--env-file="):
        arg_env = tok[len("--env-file="):].strip()
        break

chosen = arg_env or default_env_file
sys.stdout.write(_resolve_path(chosen, workdir, effective_home) if chosen else default_env_file)
PY
}

_read_host_task_daemon_admin_token() {
  local _xtrace_was_on=0 rc=0 py="" resolved_env_file=""
  case "$-" in
    *x*) _xtrace_was_on=1; set +x ;;
  esac
  py=$(_resolve_deploy_python 2>/dev/null || true)
  if [ -z "$py" ]; then
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  resolved_env_file=$(_resolve_host_task_daemon_env_file)
  "$py" -B - "$resolved_env_file" <<'PY' || rc=$?
import os
import sys

env_path = os.path.expanduser(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1] else ""
vals: dict[str, str] = {}
if env_path and os.path.isfile(env_path):
    try:
        with open(env_path, "r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                if "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                    val = val[1:-1]
                elif " #" in val:
                    val = val.split(" #", 1)[0].strip()
                if key:
                    vals[key] = val
    except OSError:
        pass

token = (
    vals.get("DALTON_HOST_TASK_ADMIN_TOKEN", "").strip()
    or vals.get("DALTON_BRIDGE_ADMIN_TOKEN", "").strip()
)
if token:
    sys.stdout.write(token)
    sys.exit(0)
sys.exit(1)
PY
  if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
  return "$rc"
}

_host_task_daemon_drain_body_drained() {
  local body="${1:-}" py=""
  [ -n "$body" ] || return 1
  py=$(_resolve_deploy_python) || return 1
  "$py" -B -c '
import json, sys
try:
    data = json.loads(sys.stdin.read())
except Exception:
    sys.exit(1)
if not isinstance(data, dict):
    sys.exit(1)
active_runs = data.get("active_runs")
active_pgids = data.get("active_pgids")
runs_zero = isinstance(active_runs, int) and not isinstance(active_runs, bool) and active_runs == 0
pgids_empty = (active_pgids is None) or (isinstance(active_pgids, list) and len(active_pgids) == 0)
ok = (data.get("ok") is True) and runs_zero and pgids_empty
sys.exit(0 if ok else 1)
' <<< "$body" 2>/dev/null
}

_host_task_daemon_undrain_body_active() {
  local body="${1:-}" py=""
  [ -n "$body" ] || return 1
  py=$(_resolve_deploy_python) || return 1
  "$py" -B -c '
import json, sys
try:
    data = json.loads(sys.stdin.read())
except Exception:
    sys.exit(1)
if not isinstance(data, dict):
    sys.exit(1)
ok = (data.get("ok") is True) and (data.get("draining") is False)
sys.exit(0 if ok else 1)
' <<< "$body" 2>/dev/null
}

drain_host_task_daemon() {
  local _xtrace_was_on=0
  case "$-" in
    *x*) _xtrace_was_on=1; set +x ;;
  esac
  local timeout="${1:-$HOST_TASK_DAEMON_DRAIN_TIMEOUT}"
  if ! [[ "$timeout" =~ ^[1-9][0-9]*$ ]]; then
    timeout=60
  fi
  local token="" raw_resp="" body="" http_code="" rc=0 post_max_time=0 resolved_env_file=""
  resolved_env_file=$(_resolve_host_task_daemon_env_file)
  if ! token=$(_read_host_task_daemon_admin_token); then
    echo "ERROR: cannot read DALTON_HOST_TASK_ADMIN_TOKEN or DALTON_BRIDGE_ADMIN_TOKEN from ${resolved_env_file}" >&2
    token=""
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  HOST_TASK_DAEMON_DRAINED=1
  post_max_time=$(( timeout + 5 ))
  if [ "$post_max_time" -lt 5 ] 2>/dev/null; then
    post_max_time=5
  fi
  rc=0
  raw_resp=$(curl -q -sS --max-time "$post_max_time" --noproxy '*' -w '\n%{http_code}' -X POST -H "Content-Type: application/json" -H @- -d "{\"timeout\":${timeout}}" "http://127.0.0.1:${HOST_TASK_DAEMON_PORT}/admin/drain" <<<"Authorization: Bearer ${token}" 2>/dev/null) || rc=$?
  token=""
  if [ "$rc" -ne 0 ]; then
    echo "ERROR: host-task-daemon POST /admin/drain failed (exit=${rc})" >&2
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  _split_curl_body_and_code "$raw_resp"
  body="$CURL_RESP_BODY"
  http_code="$CURL_RESP_CODE"
  if [ "$http_code" = "401" ] || [ "$http_code" = "403" ]; then
    echo "ERROR: host-task-daemon POST /admin/drain returned HTTP ${http_code} (unauthorized)" >&2
    HOST_TASK_DAEMON_DRAINED=0
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  if [ "$http_code" = "409" ]; then
    echo "ERROR: host-task-daemon drain timed out after ${timeout}s (HTTP 409 drain_timeout)" >&2
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  if [ "$http_code" != "200" ]; then
    echo "ERROR: host-task-daemon POST /admin/drain returned HTTP ${http_code:-unknown}" >&2
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  if _host_task_daemon_drain_body_drained "$body"; then
    echo "host-task-daemon drained (active_runs=0)"
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 0
  fi
  echo "ERROR: host-task-daemon POST /admin/drain returned HTTP 200 without confirming drained state" >&2
  if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
  return 1
}

undrain_host_task_daemon() {
  local _xtrace_was_on=0
  case "$-" in
    *x*) _xtrace_was_on=1; set +x ;;
  esac
  local token="" raw_resp="" body="" http_code="" rc=0
  if ! token=$(_read_host_task_daemon_admin_token); then
    echo "WARN: cannot read admin token to undrain host-task-daemon" >&2
    token=""
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  rc=0
  raw_resp=$(curl -q -sS --max-time 5 --noproxy '*' -w '\n%{http_code}' -X POST -H "Content-Type: application/json" -H @- -d '{}' "http://127.0.0.1:${HOST_TASK_DAEMON_PORT}/admin/undrain" <<<"Authorization: Bearer ${token}" 2>/dev/null) || rc=$?
  token=""
  if [ "$rc" -ne 0 ]; then
    echo "WARN: host-task-daemon POST /admin/undrain failed (exit=${rc})" >&2
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  _split_curl_body_and_code "$raw_resp"
  body="$CURL_RESP_BODY"
  http_code="$CURL_RESP_CODE"
  if [ "$http_code" != "200" ] || ! _host_task_daemon_undrain_body_active "$body"; then
    echo "WARN: host-task-daemon POST /admin/undrain did not confirm active state (http=${http_code:-unknown})" >&2
    if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
    return 1
  fi
  HOST_TASK_DAEMON_DRAINED=0
  echo "host-task-daemon undrained and accepting requests"
  if [ "$_xtrace_was_on" = "1" ]; then set -x; fi
  return 0
}

_host_task_daemon_health_body_ok() {
  local body="${1:-}" py=""
  [ -n "$body" ] || return 1
  py=$(_resolve_deploy_python) || return 1
  "$py" -B -c '
import json, sys
try:
    data = json.loads(sys.stdin.read())
except Exception:
    sys.exit(1)
if not isinstance(data, dict):
    sys.exit(1)
ok = (
    data.get("ok") is True
    and data.get("owner_lock_held") is True
    and data.get("draining") is False
    and data.get("fence_lost") is False
)
sys.exit(0 if ok else 1)
' <<< "$body" 2>/dev/null
}

wait_host_task_daemon_health() {
  local timeout="${1:-$HOST_TASK_DAEMON_WAIT_TIMEOUT}"
  local ok=0 deadline=0 now=0 remaining=0 max_time=5 sleep_s=0 body="" rc=0
  deadline=$(( $(date +%s) + timeout ))
  while :; do
    now=$(date +%s)
    remaining=$(( deadline - now ))
    if [ "$remaining" -le 0 ]; then
      break
    fi
    max_time=5
    if [ "$remaining" -lt "$max_time" ] 2>/dev/null; then
      max_time="$remaining"
    fi
    if [ "$max_time" -lt 1 ] 2>/dev/null; then
      max_time=1
    fi
    rc=0
    body=$(curl -q -sf --max-time "$max_time" --noproxy '*' "http://127.0.0.1:${HOST_TASK_DAEMON_PORT}/healthz" 2>/dev/null) || rc=$?
    if [ "$rc" -eq 0 ] && _host_task_daemon_health_body_ok "$body"; then
      ok=1
      break
    fi
    now=$(date +%s)
    remaining=$(( deadline - now ))
    if [ "$remaining" -le 0 ]; then
      break
    fi
    sleep_s="${HOST_TASK_DAEMON_POLL_INTERVAL}"
    if [ "$sleep_s" -gt 0 ] 2>/dev/null; then
      if [ "$remaining" -lt "$sleep_s" ]; then
        sleep_s="$remaining"
      fi
      sleep "$sleep_s"
    fi
  done
  if [ "$ok" = "1" ]; then
    echo "host-task-daemon health ok"
    return 0
  fi
  echo "host-task-daemon health: failed (not ready within ${timeout}s)"
  return 1
}

_format_deploy_record() {
  local cur_head="${1:-unknown}" extra="${2:-}"
  local target_ref="${TARGET:-$cur_head}"
  local pending_restarts=""
  pending_restarts=$(_list_pending_host_restarts)
  local rec="部署记录: PRE_FF=${PRE_FF:-未知}, TARGET=${target_ref:-未知}, HEAD=${cur_head}, backend_touched=${BACKEND_TOUCHED}, crawler_touched=${CRAWLER_TOUCHED}, edge_touched=${EDGE_TOUCHED}, bridge_touched=${BRIDGE_TOUCHED}, bridge_skipped=${BRIDGE_SKIPPED:-0}, research_host_touched=${RESEARCH_HOST_TOUCHED}, research_host_skipped=${RESEARCH_HOST_SKIPPED:-0}, research_host_drained=${RESEARCH_HOST_DRAINED}, research_host_restart_initiated=${RESEARCH_HOST_RESTART_INITIATED:-0}, research_host_replaced=${RESEARCH_HOST_REPLACED:-0}, research_host_replacement_state=${RESEARCH_HOST_REPLACEMENT_STATE:-none}, research_host_restarted=${RESEARCH_HOST_RESTARTED}, alphaengine_mcp_touched=${ALPHAENGINE_MCP_TOUCHED}, host_task_daemon_touched=${HOST_TASK_DAEMON_TOUCHED}, host_task_daemon_skipped=${HOST_TASK_DAEMON_SKIPPED}, pending_host_restarts=${pending_restarts}, image_rebuilt=${IMAGE_REBUILT}, gateway_switched=${GATEWAY_SWITCHED}"
  if [ -n "$extra" ]; then
    rec="${rec}, ${extra}"
  fi
  if [ -n "${DEPLOY_BACKUP_KIND:-}" ]; then
    rec="${rec}, backup_kind=${DEPLOY_BACKUP_KIND}"
  fi
  if [ -n "${DEPLOY_BACKUP_ID:-}" ]; then
    rec="${rec}, backup_id=${DEPLOY_BACKUP_ID}"
  fi
  if [ -n "${DEPLOY_BACKUP_PATH:-}" ]; then
    rec="${rec}, backup_path=${DEPLOY_BACKUP_PATH}"
  fi
  printf '%s\n' "$rec"
}

_print_backup_restore_hint() {
  if [ "${DEPLOY_BACKUP_KIND:-}" = "incremental" ] || [ "${DEPLOY_BACKUP_KIND:-}" = "full" ]; then
    local kind_label="增量物理备份" backup_root=""
    [ "${DEPLOY_BACKUP_KIND:-}" = "full" ] && kind_label="全量物理备份"
    backup_root=$(_resolve_deploy_backup_root)
    echo "  本次部署还原点（${kind_label}，仅含 PostgreSQL 数据库）: kind=${DEPLOY_BACKUP_KIND}, id=${DEPLOY_BACKUP_ID:-未知}, path=${DEPLOY_BACKUP_PATH:-未知}"
    echo "  物理备份恢复/隔离核查用法（与 scripts/dalton/ops/prod/PG_INCREMENTAL_BACKUP_RUNBOOK.md 对齐）："
    if [ -n "${DEPLOY_BACKUP_ID:-}" ]; then
      echo "     bash scripts/dalton/ops/prod/pg_incremental_restore.sh --target ${DEPLOY_BACKUP_ID} --backup-dir \"${backup_root}\"   # 隔离合成并启动临时容器核查（核查完按末尾 Cleanup 命令清理；演练自动清理可加 --cleanup）"
    else
      echo "     （未记录部署前物理还原点 ID；请先核对备份目录 ${backup_root} 中可用的物理还原点后再执行 pg_incremental_restore.sh）"
    fi
  fi
}

_print_research_services_revert_manual_instructions() {
  local cur_head="${1:-unknown}" failed_summary="${2:-unknown}"
  local host_skipped="${3:-0}" bridge_skipped="${4:-0}" undrain_failed="${5:-0}" daemon_skipped="${6:-0}" daemon_undrain_failed="${7:-0}"
  local skipped_list=""
  if [ "$host_skipped" = "1" ]; then
    skipped_list="com.dalton.research-host"
  fi
  if [ "$bridge_skipped" = "1" ]; then
    if [ -n "$skipped_list" ]; then
      skipped_list="${skipped_list}, com.dalton.researchdata-bridge"
    else
      skipped_list="com.dalton.researchdata-bridge"
    fi
  fi
  if [ "$daemon_skipped" = "1" ]; then
    if [ -n "$skipped_list" ]; then
      skipped_list="${skipped_list}, com.dalton.host-task-daemon"
    else
      skipped_list="com.dalton.host-task-daemon"
    fi
  fi
  _format_deploy_record "$cur_head"
  echo "人工处理说明（宿主机研究服务回退存在失败步骤: ${failed_summary}；以下命令都在部署检出根目录执行: cd ${REPO_ROOT}）："
  if [ -n "$skipped_list" ]; then
    echo "已跳过的重启: ${skipped_list}（原因: 旧代码 .venv 同步失败，为避免在未恢复的依赖上启动已跳过重启）。"
  fi
  if [ "$undrain_failed" = "1" ]; then
    echo "注意: 研究宿主在重启前已发起排空，自动恢复或核验 drain=false 未确认成功（state=${RESEARCH_HOST_UNDRAIN_STATE:-unknown}），请先执行恢复接单命令并核验 :${RESEARCH_HOST_PORT}/healthz 与 /admin/drain 状态："
    echo "     DALTON_REPO_ROOT=\"${REPO_ROOT}\" DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && undrain_research_host'"
    echo "     curl -fsS -m5 http://127.0.0.1:${RESEARCH_HOST_PORT}/healthz"
  fi
  echo "1. 查看研究宿主与研究数据桥日志及 launchd 状态："
  echo "     tail -n 100 ~/Library/Logs/Dalton/dalton-research-host.err.log ~/Library/Logs/dalton-researchdata-bridge.err.log"
  echo "     launchctl list | grep -E 'com\.dalton\.(research-host|researchdata-bridge)'"
  if [ -n "$skipped_list" ]; then
    echo "2. 先恢复旧代码 .venv 依赖并确认成功："
    echo "     uv sync --frozen"
    echo "3. 依赖恢复后，按顺序手工重启并核验健康接口（先研究宿主，再研究数据桥，最后后端）："
  else
    echo "2. 按顺序手工重启或恢复接单，并核验健康接口（先研究宿主，再研究数据桥，最后后端）："
  fi
  if [ "$RESEARCH_HOST_RESTARTED" = "1" ] || [ "$host_skipped" = "1" ]; then
    echo "     launchctl kickstart -k gui/\$(id -u)/com.dalton.research-host"
    echo "     curl -fsS -m5 http://127.0.0.1:${RESEARCH_HOST_PORT}/healthz"
  elif [ "$undrain_failed" = "1" ]; then
    echo "     DALTON_REPO_ROOT=\"${REPO_ROOT}\" DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && undrain_research_host'"
    echo "     curl -fsS -m5 http://127.0.0.1:${RESEARCH_HOST_PORT}/healthz"
  fi
  if [ "$ALPHAENGINE_MCP_TOUCHED" = "1" ]; then
    echo "     launchctl kickstart -k gui/\$(id -u)/com.dalton.alphaengine-mcp"
    echo "     curl -fsS -m5 -H 'Content-Type: application/json' -d '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/list\",\"params\":{}}' http://127.0.0.1:${ALPHAENGINE_MCP_PORT}/mcp"
  fi
  if [ "$BRIDGE_TOUCHED" = "1" ] || [ "$bridge_skipped" = "1" ]; then
    echo "     launchctl kickstart -k gui/\$(id -u)/com.dalton.researchdata-bridge"
    echo "     curl -fsS -m${BRIDGE_HEALTH_REQUEST_TIMEOUT:-35} http://127.0.0.1:${BRIDGE_PORT}/healthz"
  fi
  if [ "$HOST_TASK_DAEMON_TOUCHED" = "1" ] || [ "$HOST_TASK_DAEMON_RESTARTED" = "1" ] || [ "$daemon_skipped" = "1" ] || [ "$daemon_undrain_failed" = "1" ]; then
    echo "     launchctl kickstart -k gui/\$(id -u)/com.dalton.host-task-daemon"
    echo "     curl -fsS -m5 http://127.0.0.1:${HOST_TASK_DAEMON_PORT}/healthz"
  fi
  echo "     curl -fsS -m3 http://127.0.0.1:8000/health"
}

_print_gateway_manual_restore_steps() {
  local gw_dir="" cur_head=""
  gw_dir=$(_gateway_dir)
  cur_head=$(git rev-parse HEAD 2>/dev/null || echo "unknown")
  echo "网关人工恢复步骤（在部署检出根目录执行: cd ${REPO_ROOT}）："
  echo "  # 当前网关磁盘状态: $(_describe_gateway_disk_state 0 "$cur_head")"
  echo "  # 1) 若 ${gw_dir}/.deploy-releases/ 下存在上一版完整 release（同时含 dist/index.mjs 与 node_modules），执行以下辅助函数校验导入、修复顶层链接并原子切换 .deploy-current（切勿先执行 rm -rf）："
  echo "  ls -la integrations/dalton-channel-gateway/.deploy-releases"
  echo "  DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && manual_switch_gateway_release \".deploy-releases/<上一版release目录名>\"'"
  echo "  # 2) 或在当前检出代码上使用独立 release 目录重建并原子切换（绝不在网关根目录直接跑 node build.mjs）："
  echo "  DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && manual_rebuild_gateway_release'"
  echo "  # 确认产物就绪后再重启网关："
  echo "  launchctl kickstart -k gui/\$(id -u)/com.dalton.channel-gateway"
}

_print_gateway_rollback_instructions() {
  local cur_head="$1" restore_status="$2" kickstart_status="$3" health_status="$4" disk_version="$5"
  local target_ref="${TARGET:-$cur_head}"
  echo "GATEWAY ROLLBACK — 渠道网关部署失败，仅处理网关回滚，后端与数据库保持新版未回退。"
  _format_deploy_record "$cur_head"
  echo "文件换回: ${restore_status}"
  echo "进程重启: ${kickstart_status}"
  echo "健康复查: ${health_status}"
  echo "磁盘当前版本: ${disk_version}"
  echo "注意: 后端已是新版（HEAD=${cur_head}），若网关运行上一版 dist 与 node_modules，新后端与旧网关之间可能存在接口不匹配。"
  echo "人工处理说明（以下命令都在部署检出根目录执行: cd ${REPO_ROOT}）："
  echo "1. 查看网关日志与 launchd 状态："
  echo "     tail -n 100 ~/Library/Logs/Dalton/dalton-channel-gateway.err.log ~/Library/Logs/Dalton/dalton-channel-gateway.out.log"
  echo "     launchctl list | grep com.dalton.channel-gateway"
  echo "2. 修复网关问题并推送到 origin/dalton/main 后，重新构建并重启网关："
  echo "     bash scripts/dalton/ops/prod/deploy_main.sh --gateway"
  echo "3. 如文件换回失败需手工恢复网关产物，可先检查 ${REPO_ROOT}/integrations/dalton-channel-gateway/.deploy-releases/ 中的可恢复完整 release 并调用辅助函数修复顶层链接与原子切换，或在独立目录重建："
  echo "     DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && manual_switch_gateway_release \".deploy-releases/<上一版release目录名>\"'"
  echo "     # 或在独立 release 目录重建并原子切换："
  echo "     DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && manual_rebuild_gateway_release'"
  echo "     launchctl kickstart -k gui/\$(id -u)/com.dalton.channel-gateway"
  echo "4. 如需核对后端与网关健康接口："
  echo "     curl -fsS -m3 http://127.0.0.1:8000/health"
  echo "     # 网关 /health 需携带 ${GATEWAY_ENV_FILE} 中的 INTERNAL_SERVICE_TOKEN 作为 X-Service-Token 请求 http://127.0.0.1:${GATEWAY_PORT}/health"
}

rollback_gateway_only() {
  local need_restart="${1:-1}"
  local cur_head="" restore_ok=0 kickstart_ok=0 health_ok=0
  local restore_status="" kickstart_status="" health_status="" disk_version=""
  cur_head=$(git rev-parse HEAD 2>/dev/null || echo "unknown")
  echo "$(date '+%T') rolling back channel gateway to previous dist and node_modules"
  if restore_gateway_from_prev; then
    restore_ok=1
    restore_status="成功（已将 .deploy-current 原子切换回上一版 release）"
  else
    echo "WARN: failed to restore gateway to previous release; skipping gateway kickstart" >&2
    restore_status="失败（未能将网关切换回上一版 release）"
  fi
  if [ "$need_restart" = "0" ]; then
    kickstart_status="跳过（导入校验在重启前失败，原网关进程未重启）"
    health_status="跳过（原网关进程未重启）"
  elif [ "$restore_ok" = "1" ]; then
    if launchctl kickstart -k "gui/$(id -u)/com.dalton.channel-gateway" >/dev/null 2>&1; then
      kickstart_ok=1
      kickstart_status="成功"
    else
      echo "WARN: gateway rollback kickstart failed" >&2
      kickstart_status="失败"
    fi
    if [ "$kickstart_ok" = "1" ]; then
      if wait_gateway_health; then
        health_ok=1
        health_status="成功"
      else
        echo "WARN: gateway rollback health check failed" >&2
        health_status="失败"
      fi
    else
      health_status="跳过（进程重启失败）"
    fi
  else
    kickstart_status="跳过（文件换回失败，未重启网关）"
    health_status="跳过（文件换回失败）"
  fi
  disk_version=$(_describe_gateway_disk_state "$restore_ok" "$cur_head")
  _print_gateway_rollback_instructions "$cur_head" "$restore_status" "$kickstart_status" "$health_status" "$disk_version"
  return 1
}

run_public_edge_check() {
  local expected_build="${1:-}" dist_dir="${2:-}" expected_release="${3:-}" out="" rc=0 out_file=""
  local -a check_args=()
  if [ -n "$expected_build" ]; then
    check_args+=(--expected-build "$expected_build")
  fi
  if [ -n "$expected_release" ]; then
    check_args+=(--expected-release "$expected_release")
  fi
  if [ -n "$dist_dir" ]; then
    check_args+=(--dist-dir "$dist_dir")
  elif [ -L "$(_frontend_current_link)" ]; then
    check_args+=(--dist-dir "$(_frontend_current_link)")
  fi
  out_file=$(mktemp "${TMPDIR:-/tmp}/dalton-edge-check.XXXXXX") || return 1
  ACTIVE_STEP_OUT_FILE="$out_file"
  if [ "${#check_args[@]}" -gt 0 ]; then
    _spawn_in_new_pgid "$out_file" bash scripts/dalton/check_public_edge.sh "${check_args[@]}" || rc=$?
  else
    _spawn_in_new_pgid "$out_file" bash scripts/dalton/check_public_edge.sh || rc=$?
  fi
  if [ "$rc" -eq 0 ]; then
    wait "$ACTIVE_STEP_CHILD_PID" || rc=$?
  fi
  ACTIVE_STEP_CHILD_PID=""
  ACTIVE_STEP_PGID=""
  out=$(cat "$out_file" 2>/dev/null || true)
  rm -f "$out_file"
  ACTIVE_STEP_OUT_FILE=""
  if [ "$rc" -eq 0 ]; then
    [ -n "$out" ] && printf '%s\n' "$out" | tail -1
  else
    [ -n "$out" ] && printf '%s\n' "$out"
  fi
  return "$rc"
}

PRE_FF="${PRE_FF:-}"
TARGET="${TARGET:-}"
PRE_FF_DALTON_REV="${PRE_FF_DALTON_REV:-}"
PRE_FF_UPSTREAM_REV="${PRE_FF_UPSTREAM_REV:-}"
PRE_FF_FINANCE_REV="${PRE_FF_FINANCE_REV:-}"
MIGRATING_DEPLOY="${MIGRATING_DEPLOY:-0}"
BACKEND_TOUCHED="${BACKEND_TOUCHED:-0}"
CRAWLER_TOUCHED="${CRAWLER_TOUCHED:-0}"
EDGE_TOUCHED="${EDGE_TOUCHED:-0}"
BRIDGE_TOUCHED="${BRIDGE_TOUCHED:-0}"
BRIDGE_DRAINED="${BRIDGE_DRAINED:-0}"
BRIDGE_SKIPPED="${BRIDGE_SKIPPED:-0}"
ALPHAENGINE_MCP_TOUCHED="${ALPHAENGINE_MCP_TOUCHED:-0}"
HOST_TASK_DAEMON_TOUCHED="${HOST_TASK_DAEMON_TOUCHED:-0}"
HOST_TASK_DAEMON_DRAINED="${HOST_TASK_DAEMON_DRAINED:-0}"
HOST_TASK_DAEMON_RESTARTED="${HOST_TASK_DAEMON_RESTARTED:-0}"
HOST_TASK_DAEMON_SKIPPED="${HOST_TASK_DAEMON_SKIPPED:-0}"
RESEARCH_HOST_TOUCHED="${RESEARCH_HOST_TOUCHED:-0}"
RESEARCH_HOST_SKIPPED="${RESEARCH_HOST_SKIPPED:-0}"
RESEARCH_HOST_DRAINED="${RESEARCH_HOST_DRAINED:-0}"
RESEARCH_HOST_RESTARTED="${RESEARCH_HOST_RESTARTED:-0}"
RESEARCH_HOST_POST_RESTART_PID="${RESEARCH_HOST_POST_RESTART_PID:-}"
RESEARCH_HOST_UNDRAIN_STATE="${RESEARCH_HOST_UNDRAIN_STATE:-none}"
HOST_DAEMON_UNDRAIN_FAILED="${HOST_DAEMON_UNDRAIN_FAILED:-0}"
IMAGE_REBUILD_NEEDED="${IMAGE_REBUILD_NEEDED:-0}"
IMAGE_REBUILT="${IMAGE_REBUILT:-0}"
IMAGE_PRE_BUILD_ID="${IMAGE_PRE_BUILD_ID:-}"
IMAGE_PROMOTING_REACHED="${IMAGE_PROMOTING_REACHED:-0}"
IMAGE_IMPORT_CLEANUP_UNCERTAIN="${IMAGE_IMPORT_CLEANUP_UNCERTAIN:-0}"
IMAGE_ROLLBACK_TAG="${IMAGE_ROLLBACK_TAG:-}"
IMAGE_ROLLBACK_TAG_CREATED="${IMAGE_ROLLBACK_TAG_CREATED:-0}"
GATEWAY_SWITCHED="${GATEWAY_SWITCHED:-0}"
GATEWAY_BUILD_FAILED="${GATEWAY_BUILD_FAILED:-0}"
GATEWAY_REVERT_STATE="${GATEWAY_REVERT_STATE:-not_switched}"
GATEWAY_REVERT_KICKSTART_OK="${GATEWAY_REVERT_KICKSTART_OK:-0}"
GATEWAY_REVERT_HEALTH_OK="${GATEWAY_REVERT_HEALTH_OK:-0}"
GATEWAY_SWITCH_RESTORE_FAILED="${GATEWAY_SWITCH_RESTORE_FAILED:-0}"
HAD_PREEXISTING_GATEWAY_PENDING="${HAD_PREEXISTING_GATEWAY_PENDING:-0}"
ACTUAL_RESTORED_GATEWAY_TREE="${ACTUAL_RESTORED_GATEWAY_TREE:-}"
ACTIVE_GATEWAY_STAGING_DIR="${ACTIVE_GATEWAY_STAGING_DIR:-}"
ACTIVE_GATEWAY_IMPORT_TMP="${ACTIVE_GATEWAY_IMPORT_TMP:-}"
STAGED_GATEWAY_RELEASE_ID="${STAGED_GATEWAY_RELEASE_ID:-}"
CURRENT_GATEWAY_RELEASE_REL="${CURRENT_GATEWAY_RELEASE_REL:-}"
PREV_GATEWAY_RELEASE_REL="${PREV_GATEWAY_RELEASE_REL:-}"
TARGET_GATEWAY_TREE="${TARGET_GATEWAY_TREE:-}"
PRE_FF_GATEWAY_TREE="${PRE_FF_GATEWAY_TREE:-}"
PREV_DEPLOYED_GATEWAY_TREE="${PREV_DEPLOYED_GATEWAY_TREE:-}"
FRONTEND_SWITCHED="${FRONTEND_SWITCHED:-0}"
FRONTEND_REVERT_STATE="${FRONTEND_REVERT_STATE:-not_switched}"
FRONTEND_CARRY_OVER_FAILED="${FRONTEND_CARRY_OVER_FAILED:-0}"
ACTIVE_FRONTEND_RELEASE_DIR="${ACTIVE_FRONTEND_RELEASE_DIR:-}"
NEW_FRONTEND_RELEASE_ID="${NEW_FRONTEND_RELEASE_ID:-}"
PREV_FRONTEND_RELEASE_ID="${PREV_FRONTEND_RELEASE_ID:-}"
FIRST_ROLLOUT_EDGE_TOUCHED=0
FIRST_ROLLOUT_ROLLBACK_PRE_FF=""
DEFERRED_SIGNAL=""
ROLLBACK_IN_PROGRESS=0
DEPLOY_BACKUP_STATUS="${DEPLOY_BACKUP_STATUS:-}"
DEPLOY_BACKUP_KIND="${DEPLOY_BACKUP_KIND:-}"
DEPLOY_BACKUP_ID="${DEPLOY_BACKUP_ID:-}"
DEPLOY_BACKUP_PATH="${DEPLOY_BACKUP_PATH:-}"
DEPLOY_TARGET_HEADS="${DEPLOY_TARGET_HEADS:-}"
DEPLOY_FF_DONE="${DEPLOY_FF_DONE:-0}"
REMOTE_BUILD_DONE="${REMOTE_BUILD_DONE:-0}"
DEPLOY_LOCK_OWNED=0
_ENSURED_LOCAL_LOCK=0
ACTIVE_REEXEC_CHILD_PID=""
ACTIVE_REEXEC_TMP_DIR=""
ACTIVE_STEP_CHILD_PID=""
ACTIVE_STEP_PGID=""
ACTIVE_STEP_OUT_FILE=""
ACTIVE_SLEEP_PID=""

_print_manual_revert_instructions() {
  local cur_head="$1" cur_dalton_rev="$2" cur_upstream_rev="$3" cur_finance_rev="${4:-}"
  local target_ref="${TARGET:-$cur_head}"
  local pre_ff_heads="" pre_ff_dalton="" pre_ff_upstream="" pre_ff_finance=""
  local target_heads="" target_dalton="" target_upstream="" target_finance=""
  local has_finance_chain=0 finance_cur_ok=1
  local db_readable=0 pre_ff_matches=0 target_matches=0
  local reason="" recommended_commit="" recommended_label="" reset_target=""
  local finance_downgrade_target=""
  local actual_gw_tree="" pending_note=""

  if [ -n "${PRE_FF:-}" ]; then
    if pre_ff_heads=$(target_migration_heads "$PRE_FF" 2>/dev/null); then
      IFS=' ' read -r pre_ff_dalton pre_ff_upstream <<<"$pre_ff_heads"
    fi
    pre_ff_finance=$(target_finance_migration_head "$PRE_FF" 2>/dev/null || true)
  fi
  if [ -n "$target_ref" ] && [ "$target_ref" != "unknown" ]; then
    if target_heads=$(target_migration_heads "$target_ref" 2>/dev/null); then
      IFS=' ' read -r target_dalton target_upstream <<<"$target_heads"
    fi
    target_finance=$(target_finance_migration_head "$target_ref" 2>/dev/null || true)
  fi

  if { [ -n "$pre_ff_finance" ] && [ "$pre_ff_finance" != "未建" ]; } \
    || { [ -n "$target_finance" ] && [ "$target_finance" != "未建" ]; }; then
    has_finance_chain=1
  fi
  if [ "$has_finance_chain" = "1" ] && [ -z "$cur_finance_rev" ]; then
    finance_cur_ok=0
  fi

  if [ -n "$cur_dalton_rev" ] && [ -n "$cur_upstream_rev" ] && [ "$finance_cur_ok" = "1" ]; then
    db_readable=1
    if [ -n "$pre_ff_dalton" ] && [ -n "$pre_ff_upstream" ] && [ -n "$pre_ff_finance" ] \
      && [ "$pre_ff_dalton" = "$cur_dalton_rev" ] && [ "$pre_ff_upstream" = "$cur_upstream_rev" ] \
      && { [ "$pre_ff_finance" = "$cur_finance_rev" ] || { [ "$has_finance_chain" = "0" ] && [ "$pre_ff_finance" = "未建" ] && [ -z "$cur_finance_rev" ]; }; }; then
      pre_ff_matches=1
    fi
    if [ -n "$target_dalton" ] && [ -n "$target_upstream" ] && [ -n "$target_finance" ] \
      && [ "$target_dalton" = "$cur_dalton_rev" ] && [ "$target_upstream" = "$cur_upstream_rev" ] \
      && { [ "$target_finance" = "$cur_finance_rev" ] || { [ "$has_finance_chain" = "0" ] && [ "$target_finance" = "未建" ] && [ -z "$cur_finance_rev" ]; }; }; then
      target_matches=1
    fi
  fi

  if [ -z "${PRE_FF_DALTON_REV:-}" ] || [ -z "${PRE_FF_UPSTREAM_REV:-}" ] \
    || { [ "$has_finance_chain" = "1" ] && [ -z "${PRE_FF_FINANCE_REV:-}" ]; } \
    || [ "$db_readable" = "0" ]; then
    reason="数据库迁移版本读不到（部署前或当前版本未能读取），无法确认是否存在待执行迁移；后端可能已经或将会执行迁移。"
  elif [ "$MIGRATING_DEPLOY" = "1" ]; then
    if [ "$cur_dalton_rev" != "$PRE_FF_DALTON_REV" ] || [ "$cur_upstream_rev" != "$PRE_FF_UPSTREAM_REV" ] \
      || { [ "$has_finance_chain" = "1" ] && [ "$cur_finance_rev" != "$PRE_FF_FINANCE_REV" ]; }; then
      reason="本次发布已执行数据库迁移（数据库版本从 ${PRE_FF_DALTON_REV}/${PRE_FF_UPSTREAM_REV}/${PRE_FF_FINANCE_REV:-未建} 变为 ${cur_dalton_rev}/${cur_upstream_rev}/${cur_finance_rev:-未建}）；后端可能已经或将会执行迁移。"
    elif [ -n "$target_dalton" ] && [ -n "$target_upstream" ] && [ -n "$target_finance" ] \
      && { [ "$target_dalton" != "$cur_dalton_rev" ] || [ "$target_upstream" != "$cur_upstream_rev" ] \
        || { [ "$has_finance_chain" = "1" ] && [ "$target_finance" != "$cur_finance_rev" ]; }; }; then
      reason="本次发布包含待执行数据库迁移（数据库=${cur_dalton_rev}/${cur_upstream_rev}/${cur_finance_rev:-未建}，TARGET=${target_dalton}/${target_upstream}/${target_finance}）；后端可能已经或将会执行迁移。"
    else
      reason="本次发布按含数据库迁移处理（快进后校验或迁移判定失败）；后端可能已经或将会执行迁移。"
    fi
  elif [ -z "$pre_ff_dalton" ] || [ -z "$pre_ff_upstream" ] || [ -z "$pre_ff_finance" ]; then
    reason="回退目标 PRE_FF 的迁移版本未能解析（版本读不到），无法确认回退到 PRE_FF 是否安全。"
  else
    reason="回退目标 PRE_FF 的迁移版本与数据库不一致（PRE_FF=${pre_ff_dalton}/${pre_ff_upstream}/${pre_ff_finance}，数据库=${cur_dalton_rev}/${cur_upstream_rev}/${cur_finance_rev:-未建}），直接回到 PRE_FF 会引入未执行的迁移或与数据库失配。"
  fi

  if [ "$pre_ff_matches" = "1" ] && [ "$target_matches" = "1" ]; then
    recommended_commit="$PRE_FF"
    recommended_label="PRE_FF (${PRE_FF})（PRE_FF 与 TARGET 的三条链 head 均等于当前数据库版本 ${cur_dalton_rev}/${cur_upstream_rev}/${cur_finance_rev:-未建}）"
  elif [ "$pre_ff_matches" = "1" ]; then
    recommended_commit="$PRE_FF"
    recommended_label="PRE_FF (${PRE_FF})（三条链 head 均等于当前数据库版本 ${cur_dalton_rev}/${cur_upstream_rev}/${cur_finance_rev:-未建}）"
  elif [ "$target_matches" = "1" ]; then
    recommended_commit="$target_ref"
    recommended_label="TARGET (${target_ref})（三条链 head 均等于当前数据库版本 ${cur_dalton_rev}/${cur_upstream_rev}/${cur_finance_rev:-未建}；PRE_FF 与当前数据库不一致）"
  else
    recommended_commit=""
    recommended_label="无（PRE_FF 与 TARGET 均未满足“三条链 head 都等于数据库版本”；先不要重启后端）"
  fi
  reset_target="${recommended_commit:-<已核对一致的提交>}"

  actual_gw_tree="${ACTUAL_RESTORED_GATEWAY_TREE:-$(_read_gateway_deployed_tree || true)}"
  if [ -f "$(_gateway_pending_file)" ]; then
    pending_note="pending=是"
  else
    pending_note="pending=否"
  fi

  if [ "${GATEWAY_REVERT_STATE:-not_switched}" = "reverted" ]; then
    if [ "${GATEWAY_REVERT_KICKSTART_OK:-0}" = "1" ] && [ "${GATEWAY_REVERT_HEALTH_OK:-0}" = "1" ]; then
      echo "AUTO-REVERT ABORTED — 原因：${reason}脚本不执行 git reset、不降级、不停后端与数据库服务，保持当前代码（HEAD=${cur_head}）现状（渠道网关已在回退阶段自动换回至上一版并重启且健康检查通过）。"
    elif [ "${GATEWAY_REVERT_KICKSTART_OK:-0}" = "1" ]; then
      echo "AUTO-REVERT ABORTED — 原因：${reason}脚本不执行 git reset、不降级、不停后端与数据库服务，保持当前代码（HEAD=${cur_head}）现状（渠道网关已在回退阶段自动换回至上一版并重启，但网关健康复查失败）。"
    else
      echo "AUTO-REVERT ABORTED — 原因：${reason}脚本不执行 git reset、不降级、不停后端与数据库服务，保持当前代码（HEAD=${cur_head}）现状（渠道网关已在回退阶段自动换回至上一版，但 kickstart 重启失败）。"
    fi
  elif [ "${GATEWAY_REVERT_STATE:-not_switched}" = "restore_failed" ]; then
    echo "AUTO-REVERT ABORTED — 原因：${reason}脚本不执行 git reset、不降级、不停服务，保持当前代码（HEAD=${cur_head}）现状（渠道网关在回退阶段自动换回上一版失败，需按下方步骤手工恢复）。"
  else
    echo "AUTO-REVERT ABORTED — 原因：${reason}脚本不执行 git reset、不降级、不停服务，保持当前代码（HEAD=${cur_head}）与各服务现状。"
  fi
  _format_deploy_record "$cur_head" "gateway_revert_state=${GATEWAY_REVERT_STATE:-not_switched}, gateway_revert_health_ok=${GATEWAY_REVERT_HEALTH_OK:-0}"
  _print_backup_restore_hint
  if [ "${RESEARCH_HOST_UNDRAIN_STATE:-none}" = "ok" ]; then
    echo "  研究宿主状态: 重启前已发起排空，已自动发送 drain=false 并确认 :${RESEARCH_HOST_PORT}/healthz 恢复接单。"
  elif [ "${RESEARCH_HOST_UNDRAIN_STATE:-none}" = "already_active" ]; then
    echo "  研究宿主状态: 已确认 :${RESEARCH_HOST_PORT}/admin/drain 处于接单状态 (draining=false)。"
  elif [ "${RESEARCH_HOST_UNDRAIN_STATE:-none}" = "failed" ] || [ "${RESEARCH_HOST_UNDRAIN_STATE:-none}" = "unknown" ]; then
    echo "  【重要】研究宿主在重启前已发起排空，恢复接单未确认成功（state=${RESEARCH_HOST_UNDRAIN_STATE}，failed_steps: research_host_undrain）。请先执行以下命令恢复接单并核验 /healthz："
    echo "     DALTON_REPO_ROOT=\"${REPO_ROOT}\" DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && undrain_research_host'"
    echo "     curl -fsS -m5 http://127.0.0.1:${RESEARCH_HOST_PORT}/healthz"
  fi
  echo "  Dalton 链 (alembic_version_dalton): 部署前=${PRE_FF_DALTON_REV:-未能读取}, 刚才读到=${cur_dalton_rev:-未能读取}"
  echo "  上游链   (alembic_version):        部署前=${PRE_FF_UPSTREAM_REV:-未能读取}, 刚才读到=${cur_upstream_rev:-未能读取}"
  echo "  Finance 链 (alembic_version_finance): 部署前=${PRE_FF_FINANCE_REV:-未能读取}, 刚才读到=${cur_finance_rev:-未能读取}"
  echo "  PRE_FF (${PRE_FF:-未知}) 迁移链 head: dalton=${pre_ff_dalton:-未能解析}, upstream=${pre_ff_upstream:-未能解析}, finance=${pre_ff_finance:-未能解析}"
  echo "  TARGET (${target_ref:-未知}) 迁移链 head: dalton=${target_dalton:-未能解析}, upstream=${target_upstream:-未能解析}, finance=${target_finance:-未能解析}"
  echo "  推荐复位目标: ${recommended_label}"
  if [ -z "$recommended_commit" ]; then
    echo "  【重要】PRE_FF 与 TARGET 均不满足“三条链 head 都等于当前数据库版本”：先不要重启后端！请先逐条核对数据库版本与候选提交，确认要部署哪个提交后再继续："
    echo "     docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -Atc \"SELECT version_num FROM alembic_version_dalton\""
    echo "     docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -Atc \"SELECT version_num FROM alembic_version\""
    echo "     docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -Atc \"SELECT version_num FROM alembic_version_finance\"   # 表不存在时表示未建，不属异常"
    if [ -n "${PRE_FF:-}" ]; then
      echo "     DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && target_migration_heads ${PRE_FF}'"
      echo "     DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && target_finance_migration_head ${PRE_FF}'"
    fi
    if [ -n "$target_ref" ] && [ "$target_ref" != "unknown" ]; then
      echo "     DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && target_migration_heads ${target_ref}'"
      echo "     DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && target_finance_migration_head ${target_ref}'"
    fi
    echo "     git log --oneline -n 10"
  fi
  echo "  注意：后端仍可能在运行或被看门狗重启，上面“刚才读到”的值随时可能变化，只作参考。"
  echo "以下命令都在部署检出根目录执行： cd ${REPO_ROOT}"
  echo "1. 排查（只读）："
  echo "     docker ps -a --filter name=dalton-langalpha-"
  echo "     docker logs --tail 100 dalton-langalpha-backend-1"
  if [ "${GATEWAY_REVERT_STATE:-not_switched}" = "reverted" ]; then
    if [ "${GATEWAY_REVERT_KICKSTART_OK:-0}" = "1" ] && [ "${GATEWAY_REVERT_HEALTH_OK:-0}" = "1" ]; then
      echo "2. 选择方案。方案 A（推荐）：后端能正常运行时保持后端当前版本（渠道网关已在回退阶段自动换回至上一版并重启且健康检查通过；如需让网关也更新到当前 HEAD，可在确认无误后执行 bash scripts/dalton/ops/prod/deploy_main.sh --gateway），修复问题后重新部署。方案 B：确需手工复位或恢复时，严格按 3–9 步顺序执行，任何一步不满足就停下。"
    elif [ "${GATEWAY_REVERT_KICKSTART_OK:-0}" = "1" ]; then
      echo "2. 选择方案。方案 A（推荐）：后端能正常运行时保持后端当前版本（渠道网关已在回退阶段自动换回至上一版并重启，但健康复查未通过，请先排查网关日志与状态），修复问题后重新部署。方案 B：确需手工复位或恢复时，严格按 3–9 步顺序执行，任何一步不满足就停下。"
    else
      echo "2. 选择方案。方案 A（推荐）：后端能正常运行时保持后端当前版本（渠道网关已在回退阶段自动换回至上一版，但 kickstart 失败，需先执行 launchctl kickstart -k gui/\$(id -u)/com.dalton.channel-gateway），修复问题后重新部署。方案 B：确需手工复位或恢复时，严格按 3–9 步顺序执行，任何一步不满足就停下。"
    fi
  else
    echo "2. 选择方案。方案 A（推荐）：后端能正常运行时保持当前版本，修复问题后重新部署。方案 B：确需手工复位或恢复时，严格按 3–9 步顺序执行，任何一步不满足就停下。"
  fi
  echo "3. 【方案 B】先停所有写入并暂停看门狗（docs/dalton/OPERATIONS.md §4），再确认后端已停："
  echo "     launchctl bootout gui/\$(id -u)/com.dalton.backend-watchdog"
  echo "     launchctl bootout gui/\$(id -u)/com.dalton.monitor-feeds"
  echo "     launchctl bootout gui/\$(id -u)/com.dalton.researchdata-bridge"
  echo "     launchctl bootout gui/\$(id -u)/com.dalton.research-host   # 若已加载研究宿主，先经 :${RESEARCH_HOST_PORT}/admin/drain 排空再停"
  echo "     launchctl bootout gui/\$(id -u)/com.dalton.channel-gateway"
  echo "     docker stop dalton-langalpha-edge-1 dalton-langalpha-crawler-1 dalton-langalpha-backend-1"
  echo "     docker inspect -f '{{.State.Running}}' dalton-langalpha-backend-1   # 必须输出 false"
  echo "     docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -Atc \"SELECT count(*) FROM pg_stat_activity WHERE datname='postgres' AND state <> 'idle' AND pid <> pg_backend_pid()\"   # 应为 0（原后端的迁移会话已结束）；不为 0 就等待后再查"
  echo "4. 【方案 B】核实数据库目标：生产后端使用 compose 内 postgres 服务的 postgres 库。下面输出的 DB_HOST 不是 postgres、或 DB_NAME 不是 postgres（或未显示）时，本说明的版本读取、备份与降级命令都不适用，停下来人工处理："
  echo "     docker compose config backend | grep -E 'DB_(HOST|PORT|NAME)'"
  local backup_root=""
  backup_root=$(_resolve_deploy_backup_root)
  echo "5. 【方案 B】在后端已停的状态下取停写后的当前库快照（tag=pre-revert），以本次命令退出码为 0 且标准输出里的 'ok ... verified=true' 为准并记下其 id= 值（pre-revert 是停写后的当前库快照，勿与部署前还原点混淆），再读取当前实际版本："
  echo "     bash scripts/dalton/ops/prod/pg_incremental_backup.sh --incremental --tag pre-revert   # 停写后的当前库快照（以本次标准输出 ok ... verified=true 为准并记下其 ID，退出非 0 即停止）"
  echo "     docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -Atc \"SELECT version_num FROM alembic_version_dalton\""
  echo "     docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -Atc \"SELECT version_num FROM alembic_version\""
  echo "     docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -Atc \"SELECT version_num FROM alembic_version_finance\"   # 表不存在时表示未建，不属异常"
  if [ -n "${DEPLOY_BACKUP_ID:-}" ]; then
    echo "   如需在隔离容器内核查或恢复到部署前状态，请使用部署前的 ${DEPLOY_BACKUP_ID}（用于恢复到部署前；pre-revert 是停写后的当前库快照；详见 scripts/dalton/ops/prod/PG_INCREMENTAL_BACKUP_RUNBOOK.md）："
    echo "     bash scripts/dalton/ops/prod/pg_incremental_restore.sh --target ${DEPLOY_BACKUP_ID} --backup-dir \"${backup_root}\""
    if [ -z "$PRE_FF_DALTON_REV" ] || [ -z "$PRE_FF_UPSTREAM_REV" ] || { [ "$has_finance_chain" = "1" ] && [ -z "$PRE_FF_FINANCE_REV" ]; }; then
      echo "   部署前版本未能读取：用部署前的备份 ${DEPLOY_BACKUP_ID}（上方 pg_incremental_restore.sh --target ${DEPLOY_BACKUP_ID} --backup-dir \"${backup_root}\" 启临时容器）核实三条链的版本后再决定降级目标；不要仅凭 git 文件推断。"
    fi
  else
    echo "   注意：本次部署未记录部署前物理还原点 ID（无可用的部署前物理恢复命令）；如需处理停写后的当前库快照，请按 scripts/dalton/ops/prod/PG_INCREMENTAL_BACKUP_RUNBOOK.md 使用上方 pre-revert 标准输出记录的 ID。"
    if [ -z "$PRE_FF_DALTON_REV" ] || [ -z "$PRE_FF_UPSTREAM_REV" ] || { [ "$has_finance_chain" = "1" ] && [ -z "$PRE_FF_FINANCE_REV" ]; }; then
      echo "   部署前版本未能读取且未记录部署前物理还原点 ID：请先在备份目录 ${backup_root} 中人工核实部署前的备份并启临时容器确认三条链版本后再决定降级目标；不要仅凭 git 文件推断。"
    fi
  fi
  if [ "${PRE_FF_FINANCE_REV:-}" = "未建" ] || [ "${PRE_FF_FINANCE_REV:-}" = "base" ]; then
    finance_downgrade_target="base"
  elif [ -n "${PRE_FF_FINANCE_REV:-}" ]; then
    finance_downgrade_target="$PRE_FF_FINANCE_REV"
  else
    finance_downgrade_target="<部署前Finance版本>"
  fi
  echo "6. 【方案 B】仅对读数高于部署前版本且决定回退迁移的链执行降级（在维护容器里用当前新代码的迁移文件；后端已停，不用 docker exec）。"
  echo "   降级会执行沿途每个迁移的 downgrade()，可能删除新版本已写入的表或列：先逐个阅读这些 downgrade()，需要保留的数据先导出，再执行："
  echo "     docker compose run --rm --no-deps --entrypoint \"\" backend sh -c \"cd /app && uv run alembic -c src/dalton/alembic.ini downgrade ${PRE_FF_DALTON_REV:-<部署前Dalton版本>}\""
  echo "     docker compose run --rm --no-deps --entrypoint \"\" backend sh -c \"cd /app && uv run python -m src.packs.migrate downgrade finance ${finance_downgrade_target}\""
  echo "     docker compose run --rm --no-deps --entrypoint \"\" backend sh -c \"cd /app && uv run python -m src.packs.migrate downgrade base ${PRE_FF_UPSTREAM_REV:-<部署前上游版本>}\""
  echo "   降级后再读一次三条链的版本（finance 链降到 base 后表为空属正常），三条链必须等于目标版本；不等就停下，切勿复位代码。"
  echo "   降级后，执行 RESET_SHA=<三条链 head 等于降级后数据库版本的提交>（通常是 PRE_FF），跳过 7a，只执行 7b 核对，一致后再执行第 8 步。"
  echo "7a.【方案 B】未执行第 6 步降级时，设定复位提交（执行过第 6 步的，按第 6 步末尾设定，跳过本步）："
  echo "     RESET_SHA=${reset_target}"
  echo "7b.【方案 B】打印 RESET_SHA 的三条链 head，与当前数据库版本（第 6 步降级后以降级后的读数为准，否则用第 5 步）比对一致后再继续（不等就停下，先不要重启后端）："
  echo "     DALTON_DEPLOY_LIB_ONLY=1 RESET_SHA=\"\$RESET_SHA\" bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && target_migration_heads \"\$RESET_SHA\"'"
  echo "     DALTON_DEPLOY_LIB_ONLY=1 RESET_SHA=\"\$RESET_SHA\" bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && target_finance_migration_head \"\$RESET_SHA\"'"
  if [ -n "$recommended_commit" ] && [ -n "${PRE_FF:-}" ] && [ "$recommended_commit" != "$PRE_FF" ]; then
    echo "   如第 6 步已将数据库降级回部署前版本，执行 RESET_SHA=${PRE_FF}，只执行 7b 核对，一致后再执行第 8 步。"
  elif [ -z "$recommended_commit" ]; then
    echo "   请把 RESET_SHA 设为三条链 head 均等于数据库版本的提交（替换 <已核对一致的提交>）；确认一致前先不要重启后端。"
  fi
  echo "8. 【方案 B】确认 7b 比对一致后，先将当前部署脚本备份到 /tmp/dalton_deploy_main.sh（防止复位到较早的 RESET_SHA 后工作区脚本尚无前端/网关辅助函数），再复位代码、切换或重建前端版本目录、处理渠道网关产物，并强制重建容器（后端仍处于停止状态才执行）："
  echo "     cp scripts/dalton/ops/prod/deploy_main.sh /tmp/dalton_deploy_main.sh && git reset --keep \"\$RESET_SHA\" && (cd web && pnpm install --frozen-lockfile)"
  echo "   前端版本目录状态: current=$(_read_frontend_current_release || echo 未设置), prev=${PREV_FRONTEND_RELEASE_ID:-无}, new=${NEW_FRONTEND_RELEASE_ID:-无}（目录位于 web/releases/，旧版本已保留）。"
  echo "   若 web/releases/ 中已有与 \$RESET_SHA 对应的版本目录，直接原子切换 current；否则在复位后的代码上新建版本目录并切换（若 \$RESET_SHA 仍使用旧版 web/dist 挂载，则改跑 bash scripts/dalton/build_frontend_prod.sh --require-supabase）："
  echo "     DALTON_REPO_ROOT=\"${REPO_ROOT}\" DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source /tmp/dalton_deploy_main.sh && manual_switch_frontend_release \"<版本目录名>\"'"
  echo "     # 或在复位后的代码上新建版本目录并原子切换："
  echo "     DALTON_REPO_ROOT=\"${REPO_ROOT}\" DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source /tmp/dalton_deploy_main.sh && manual_build_frontend_release'"
  if [ "${GATEWAY_REVERT_STATE:-not_switched}" = "reverted" ]; then
    echo "   渠道网关已在回退阶段自动换回至上一版 release（gateway_revert_state=reverted；实际恢复的网关树哈希=${actual_gw_tree:-未知}；${pending_note}）：请对比 git rev-parse \"\${RESET_SHA}:integrations/dalton-channel-gateway\" 与该实际恢复树哈希 (${actual_gw_tree:-未知})；仅当实际恢复树哈希已知、两者相等且无 .deploy-gateway-pending 时无需重建，否则在复位后的代码上使用独立目录重建并原子切换（加载 reset 前备份的 /tmp/dalton_deploy_main.sh）："
    echo "     DALTON_REPO_ROOT=\"${REPO_ROOT}\" DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source /tmp/dalton_deploy_main.sh && manual_rebuild_gateway_release'"
  elif [ "${GATEWAY_REVERT_STATE:-not_switched}" = "restore_failed" ]; then
    echo "   本次发布已切换渠道网关（gateway_switched=1），但自动换回上一版失败（gateway_revert_state=restore_failed；当前磁盘状态: $(_describe_gateway_disk_state 0 "$cur_head")）：在启动网关之前，先检查 integrations/dalton-channel-gateway/.deploy-releases/ 下是否存在完整且树哈希匹配 git rev-parse \"\${RESET_SHA}:integrations/dalton-channel-gateway\" 的 release；若存在可调用辅助函数修复顶层链接并原子切换（切勿先删目录；加载 reset 前备份的 /tmp/dalton_deploy_main.sh）："
    echo "     DALTON_REPO_ROOT=\"${REPO_ROOT}\" DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source /tmp/dalton_deploy_main.sh && manual_switch_gateway_release \".deploy-releases/<上一版release目录名>\"'"
    echo "   否则在复位后的代码上使用独立目录重建并原子切换："
    echo "     DALTON_REPO_ROOT=\"${REPO_ROOT}\" DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source /tmp/dalton_deploy_main.sh && manual_rebuild_gateway_release'"
  else
    echo "   在启动网关之前，请对比 git rev-parse \"\${RESET_SHA}:integrations/dalton-channel-gateway\" 与当前网关已知树哈希 (${actual_gw_tree:-未知}；${pending_note})；若未知、不相等或存在 .deploy-gateway-pending，请在复位后的代码上使用独立目录重建并原子切换（加载 reset 前备份的 /tmp/dalton_deploy_main.sh）："
    echo "     DALTON_REPO_ROOT=\"${REPO_ROOT}\" DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source /tmp/dalton_deploy_main.sh && manual_rebuild_gateway_release'"
  fi
  if [ "${IMAGE_REBUILT:-0}" = "1" ] && [ -n "${IMAGE_ROLLBACK_TAG:-}" ]; then
    echo "   本次部署已切换后端镜像（候选标签: ${IMAGE_CANDIDATE_TAG:-无}，回退标签: ${IMAGE_ROLLBACK_TAG}）；如复位到 PRE_FF，重建容器前先恢复镜像标签："
    echo "     docker tag ${IMAGE_ROLLBACK_TAG} ${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG}"
  fi
  if [ -f "$(_pending_backend_image_state_file)" ]; then
    echo "   待完成镜像状态文件保留于: $(_pending_backend_image_state_file)（再次运行 deploy_main.sh 会拒绝部署并打印人工恢复步骤；按上述步骤核对并完成镜像与容器恢复后再删除该文件）。"
  fi
  if [ -n "${ACTIVE_IMPORT_CHECK_CONTAINER:-}" ]; then
    echo "   未确认清理的导入检查容器名保留为: ${ACTIVE_IMPORT_CHECK_CONTAINER}（先确认 Docker daemon 可用并清理该容器：docker rm -f \"${ACTIVE_IMPORT_CHECK_CONTAINER}\"）。"
  fi
  echo "     docker compose -f docker-compose.yml -f docker-compose.dalton.yml up -d --no-deps --force-recreate backend crawler edge"
  echo "9. 【方案 B】恢复宿主机服务与看门狗，并验证："
  echo "     launchctl bootstrap gui/\$(id -u) ~/Library/LaunchAgents/com.dalton.monitor-feeds.plist"
  echo "     launchctl bootstrap gui/\$(id -u) ~/Library/LaunchAgents/com.dalton.research-host.plist   # 若已启用研究宿主，先拉起并确认 :${RESEARCH_HOST_PORT}/healthz"
  echo "     launchctl bootstrap gui/\$(id -u) ~/Library/LaunchAgents/com.dalton.researchdata-bridge.plist"
  echo "     launchctl kickstart -k gui/\$(id -u)/com.dalton.host-task-daemon   # 若已启用宿主数据任务守护进程，重启并确认 :${HOST_TASK_DAEMON_PORT}/healthz"
  echo "     launchctl bootstrap gui/\$(id -u) ~/Library/LaunchAgents/com.dalton.channel-gateway.plist"
  echo "     ok=0; for i in \$(seq 1 60); do curl -fsS -m3 http://127.0.0.1:8000/health >/dev/null && { ok=1; break; }; sleep 5; done; [ \$ok = 1 ] && echo backend ok || echo 'BACKEND NOT HEALTHY'"
  echo "     ok=0; for i in \$(seq 1 20); do docker exec dalton-langalpha-backend-1 sh -c 'curl -fsS -m5 http://crawler:8100/health' >/dev/null 2>&1 && { ok=1; break; }; sleep 3; done; [ \$ok = 1 ] && echo crawler ok || echo 'CRAWLER NOT HEALTHY'"
  echo "     for s in researchdata-bridge channel-gateway monitor-feeds; do launchctl list | grep -q \"com.dalton.\$s\" && echo \"\$s loaded\" || echo \"\$s NOT LOADED\"; done"
  echo "     bash scripts/dalton/check_public_edge.sh"
  echo "   以上全部通过后再恢复看门狗："
  echo "     launchctl bootstrap gui/\$(id -u) ~/Library/LaunchAgents/com.dalton.backend-watchdog.plist"
}

# Auto-revert is safe when:
# 1) backend image build or import check failed BEFORE any container or :latest was touched,
#    AND BOTH live DB migration chains are confirmed in real time still at PRE_FF's heads; OR
# 2) (non-image-pre-container path) the deploy had no pending migrations (MIGRATING_DEPLOY=0)
#    and PRE_FF's two migration heads both equal the pre-deploy DB revisions.
_can_auto_revert_to_pre_ff() {
  local pre_ff_heads="" pre_ff_dalton="" pre_ff_upstream="" pre_ff_finance="" target_finance=""
  local live_dalton="" live_upstream="" live_finance="" actual_latest_id="" has_finance_chain=0
  [ -n "${PRE_FF:-}" ] || return 1
  if [ "${IMAGE_PROMOTING_REACHED:-0}" = "1" ] && [ "${IMAGE_REBUILT:-0}" = "0" ]; then
    actual_latest_id=$(_get_docker_image_id "${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG}" || true)
    echo "WARN: auto-revert blocked after entering promoting stage (actual_latest_id=${actual_latest_id:-unknown}, pre_build_id=${IMAGE_PRE_BUILD_ID:-unknown}); preserving pending image state file" >&2
    return 1
  fi
  if [ "${IMAGE_IMPORT_CLEANUP_UNCERTAIN:-0}" = "1" ]; then
    echo "WARN: auto-revert blocked because import check container ${ACTIVE_IMPORT_CHECK_CONTAINER:-unknown} cleanup could not be confirmed; preserving pending image state file" >&2
    return 1
  fi
  if ! pre_ff_heads=$(target_migration_heads "$PRE_FF"); then
    echo "WARN: auto-revert blocked: failed to resolve migration heads for PRE_FF=${PRE_FF}" >&2
    return 1
  fi
  if ! pre_ff_finance=$(target_finance_migration_head "$PRE_FF"); then
    echo "WARN: auto-revert blocked: failed to resolve finance migration head for PRE_FF=${PRE_FF}" >&2
    return 1
  fi
  if [ "$pre_ff_finance" != "未建" ]; then
    has_finance_chain=1
  elif [ -n "${TARGET:-}" ] && target_finance=$(target_finance_migration_head "$TARGET" 2>/dev/null) && [ "$target_finance" != "未建" ]; then
    has_finance_chain=1
  fi
  IFS=' ' read -r pre_ff_dalton pre_ff_upstream <<<"$pre_ff_heads"
  if [ "${IMAGE_PRE_CONTAINER_FAILURE:-0}" = "1" ]; then
    if [ "${IMAGE_PROMOTING_REACHED:-0}" != "0" ] || [ "${IMAGE_IMPORT_CLEANUP_UNCERTAIN:-0}" != "0" ] || [ "${BACKEND_TOUCHED:-0}" != "0" ] || [ "${CRAWLER_TOUCHED:-0}" != "0" ] || [ "${EDGE_TOUCHED:-0}" != "0" ] || [ "${IMAGE_REBUILT:-0}" != "0" ]; then
      echo "WARN: auto-revert blocked after image failure: containers, promoting stage, or :latest were already touched; preserving pending image state file" >&2
      return 1
    fi
    if ! _latest_image_matches_pre_build_id; then
      actual_latest_id=$(_get_docker_image_id "${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG}" || true)
      echo "WARN: auto-revert blocked after image build/check failure: ${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG} image ID (${actual_latest_id:-unknown}) does not match pre-build ID (${IMAGE_PRE_BUILD_ID:-unknown}); preserving pending image state file" >&2
      return 1
    fi
    live_dalton=$(get_dalton_alembic_version || true)
    live_upstream=$(get_upstream_alembic_version || true)
    live_finance=$(get_finance_alembic_version || true)
    if [ -z "$live_dalton" ] || [ -z "$live_upstream" ] || { [ "$has_finance_chain" = "1" ] && [ -z "$live_finance" ]; }; then
      echo "WARN: auto-revert blocked after image build/check failure: live DB migration versions unreadable (dalton=${live_dalton:-未能读取}, upstream=${live_upstream:-未能读取}, finance=${live_finance:-未能读取}); preserving pending image state file" >&2
      return 1
    fi
    if [ "$live_dalton" != "$pre_ff_dalton" ] || [ "$live_upstream" != "$pre_ff_upstream" ] \
      || { [ "$has_finance_chain" = "1" ] && [ "$live_finance" != "$pre_ff_finance" ]; } \
      || { [ "$has_finance_chain" = "0" ] && [ -n "$live_finance" ] && [ "$live_finance" != "$pre_ff_finance" ]; }; then
      echo "WARN: auto-revert blocked after image build/check failure: live DB revisions (${live_dalton}/${live_upstream}/${live_finance:-未建}) differ from PRE_FF heads (${pre_ff_dalton}/${pre_ff_upstream}/${pre_ff_finance}); preserving pending image state file" >&2
      return 1
    fi
    if [ "$has_finance_chain" = "1" ]; then
      echo "pre-container image failure: all DB migration chains confirmed at PRE_FF (${live_dalton}/${live_upstream}/${live_finance}), :latest still matches pre-build ID, and containers untouched; reverting code to ${PRE_FF}"
    else
      echo "pre-container image failure: both DB migration chains confirmed at PRE_FF (${live_dalton}/${live_upstream}), :latest still matches pre-build ID, and containers untouched; reverting code to ${PRE_FF}"
    fi
    return 0
  fi
  if [ "$MIGRATING_DEPLOY" = "0" ]; then
    if [ -z "${PRE_FF_DALTON_REV:-}" ] || [ -z "${PRE_FF_UPSTREAM_REV:-}" ] || { [ "$has_finance_chain" = "1" ] && [ -z "${PRE_FF_FINANCE_REV:-}" ]; }; then
      echo "WARN: auto-revert blocked: pre-deploy DB version unreadable (dalton=${PRE_FF_DALTON_REV:-未能读取}, upstream=${PRE_FF_UPSTREAM_REV:-未能读取}, finance=${PRE_FF_FINANCE_REV:-未能读取})" >&2
      return 1
    fi
    if [ "$PRE_FF_DALTON_REV" != "$pre_ff_dalton" ] || [ "$PRE_FF_UPSTREAM_REV" != "$pre_ff_upstream" ] \
      || { [ "$has_finance_chain" = "1" ] && [ "$PRE_FF_FINANCE_REV" != "$pre_ff_finance" ]; } \
      || { [ "$has_finance_chain" = "0" ] && [ -n "${PRE_FF_FINANCE_REV:-}" ] && [ "$PRE_FF_FINANCE_REV" != "$pre_ff_finance" ]; }; then
      echo "WARN: auto-revert blocked: PRE_FF (${PRE_FF}) heads (${pre_ff_dalton}/${pre_ff_upstream}/${pre_ff_finance}) differ from pre-deploy DB revisions (${PRE_FF_DALTON_REV}/${PRE_FF_UPSTREAM_REV}/${PRE_FF_FINANCE_REV:-未建})" >&2
      return 1
    fi
    return 0
  fi
  return 1
}

# Put code, web dependencies and the served bundle back together, so a failed step never leaves
# a new frontend (or new code waiting for the next restart) in front of the running backend.
# Because migration directories are bind-mounted into containers, auto-revert runs only when
# MIGRATING_DEPLOY=0 and PRE_FF's migration heads match the pre-deploy DB revisions (or on
# pre-container image build/check failure when both live DB chains are confirmed still at PRE_FF);
# otherwise it aborts automatic code reset and prints manual instructions.
revert_deploy() {
  local need_post_health=0 post_ok=1 cur_head gw_dir="" rel_dir="" revert_expected_build=""
  local cur_dalton_rev="" cur_upstream_rev="" cur_finance_rev="" fe_was_switched="${FRONTEND_SWITCHED:-0}"
  local uv_sync_ok=1 research_host_restart_skipped=0 bridge_restart_skipped=0 research_host_undrain_failed=0 host_task_daemon_restart_skipped=0 host_task_daemon_undrain_failed=0
  local -a failed_steps=()

  gw_dir=$(_gateway_dir)
  rel_dir=$(_frontend_releases_dir)
  GATEWAY_REVERT_STATE="not_switched"
  GATEWAY_REVERT_KICKSTART_OK=0
  GATEWAY_REVERT_HEALTH_OK=0
  FRONTEND_REVERT_STATE="not_switched"
  RESEARCH_HOST_UNDRAIN_STATE="none"

  # Restore frontend symlink BEFORE checking _can_auto_revert_to_pre_ff and BEFORE
  # git reset --keep, so neither migration protection nor a git reset failure can leave
  # an unverified new release live or delete the previous release directory.
  if [ "$fe_was_switched" = "1" ]; then
    echo "$(date '+%T') reverting frontend web/releases/current"
    if restore_frontend_from_prev; then
      echo "frontend current atomically restored to web/releases/${PREV_FRONTEND_RELEASE_ID}"
    else
      echo "WARN: frontend restore to previous release failed (preserving web/releases/${PREV_FRONTEND_RELEASE_ID:-unknown} and web/releases/${NEW_FRONTEND_RELEASE_ID:-unknown})"
      post_ok=0
      failed_steps+=("frontend_revert")
    fi
  elif [ -n "${ACTIVE_FRONTEND_RELEASE_DIR:-}" ]; then
    if ! cleanup_frontend_staging; then
      echo "WARN: failed to remove unswitched frontend release directory"
      post_ok=0
      failed_steps+=("frontend_staging_cleanup")
    fi
  fi

  if [ "$GATEWAY_SWITCHED" = "1" ]; then
    echo "$(date '+%T') reverting channel gateway"
    if restore_gateway_from_prev; then
      GATEWAY_REVERT_STATE="reverted"
      if launchctl kickstart -k "gui/$(id -u)/com.dalton.channel-gateway" >/dev/null 2>&1; then
        GATEWAY_REVERT_KICKSTART_OK=1
      else
        echo "WARN: gateway revert kickstart failed"
        post_ok=0
        failed_steps+=("gateway_revert")
      fi
    else
      GATEWAY_REVERT_STATE="restore_failed"
      echo "WARN: gateway restore to previous release failed; skipping gateway kickstart"
      post_ok=0
      failed_steps+=("gateway_restore")
      _print_gateway_manual_restore_steps
    fi
  elif [ -n "${ACTIVE_GATEWAY_STAGING_DIR:-}" ] || [ -e "${gw_dir}/.deploy-staging" ]; then
    if ! cleanup_gateway_staging; then
      echo "WARN: failed to remove gateway staging directory"
      post_ok=0
      failed_steps+=("gateway_staging_cleanup")
    fi
  fi

  # Whenever research-host drain or restart was initiated, check tri-state drain status
  # (draining / active / unknown with bounded retry). Restore drain=false when draining=true;
  # if status stays unknown or undrain fails, record research_host_undrain in failed_steps
  # and surface manual recovery commands BEFORE migration checks.
  if [ "$RESEARCH_HOST_DRAINED" = "1" ] || [ "${RESEARCH_HOST_RESTART_INITIATED:-0}" = "1" ]; then
    if ! _ensure_research_host_not_draining; then
      research_host_undrain_failed=1
      post_ok=0
      failed_steps+=("research_host_undrain")
    fi
  fi
  if [ "${BRIDGE_DRAINED:-0}" = "1" ]; then
    if ! undrain_bridge; then
      post_ok=0
      failed_steps+=("bridge_undrain")
    fi
  fi
  if [ "${HOST_TASK_DAEMON_DRAINED:-0}" = "1" ] && [ "${HOST_TASK_DAEMON_RESTARTED:-0}" = "0" ]; then
    if ! undrain_host_task_daemon; then
      host_task_daemon_undrain_failed=1
      post_ok=0
      failed_steps+=("host_task_daemon_undrain")
    fi
  fi
  if [ "${BACKEND_DRAIN_STARTED:-0}" = "1" ]; then
    _stop_backend_drain || true
  fi

  # If the backend image was promoted to :latest before any container was touched (e.g.
  # frontend build or pre-restart check failed), restore :latest from the rollback tag before
  # migration-protection checks so :latest stays aligned with running containers.
  if [ "$IMAGE_REBUILT" = "1" ] && [ "$BACKEND_TOUCHED" = "0" ] && [ "$CRAWLER_TOUCHED" = "0" ] && [ "$IMAGE_ROLLBACK_TAG_CREATED" = "1" ]; then
    echo "$(date '+%T') restoring backend image tag ${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG} from ${IMAGE_ROLLBACK_TAG}"
    if _restore_backend_image_tag; then
      if [ -f "$(_pending_backend_image_state_file)" ] && [ -n "${IMAGE_CANDIDATE_TAG:-}" ]; then
        _write_pending_backend_image_state \
          "${PRE_FF:-}" \
          "${TARGET:-}" \
          "${IMAGE_CANDIDATE_TAG}" \
          "${IMAGE_ROLLBACK_TAG}" \
          "${IMAGE_BUILD_STARTED_AT:-}" \
          "reverted_latest_before_recreate" 2>/dev/null || true
      fi
    else
      echo "WARN: failed to restore ${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG} from ${IMAGE_ROLLBACK_TAG}"
      post_ok=0
      failed_steps+=("image_tag_revert")
    fi
  fi

  if ! _can_auto_revert_to_pre_ff; then
    # Preserve both previous and new frontend release directories (and any pending image state file)
    # for operator inspection/retry.
    if [ "$GATEWAY_SWITCHED" = "1" ] && [ "$GATEWAY_REVERT_STATE" = "reverted" ] && [ "$GATEWAY_REVERT_KICKSTART_OK" = "1" ]; then
      if wait_gateway_health; then
        GATEWAY_REVERT_HEALTH_OK=1
        echo "POST-REVERT CHECK: gateway health OK"
      else
        GATEWAY_REVERT_HEALTH_OK=0
        echo "POST-REVERT CHECK: gateway health FAILED"
      fi
    fi
    cur_head=$(git rev-parse HEAD 2>/dev/null || echo "unknown")
    cur_dalton_rev=$(get_dalton_alembic_version || true)
    cur_upstream_rev=$(get_upstream_alembic_version || true)
    cur_finance_rev=$(get_finance_alembic_version || true)
    _print_manual_revert_instructions "$cur_head" "$cur_dalton_rev" "$cur_upstream_rev" "$cur_finance_rev"
    return 1
  fi

  if [ "$BACKEND_TOUCHED" = "1" ] || [ "$CRAWLER_TOUCHED" = "1" ] || [ "$EDGE_TOUCHED" = "1" ] || [ "$GATEWAY_SWITCHED" = "1" ] || [ "$fe_was_switched" = "1" ]; then
    need_post_health=1
  fi
  git update-index -q --refresh
  if ! git reset -q --keep "$PRE_FF"; then
    cur_head=$(git rev-parse HEAD 2>/dev/null || echo "unknown")
    echo "CODE REVERT FAILED — 代码未能恢复，需人工处理 (HEAD=${cur_head}, PRE_FF=${PRE_FF}; frontend_current=$(_read_frontend_current_release || echo 未设置), prev_release=${PREV_FRONTEND_RELEASE_ID:-无}; manual: git update-index --refresh && git reset --keep $PRE_FF)"
    return 1
  fi
  cur_head=$(git rev-parse HEAD 2>/dev/null || echo "unknown")
  if [ "$cur_head" != "$PRE_FF" ]; then
    echo "CODE REVERT FAILED — 代码未能恢复，需人工处理 (HEAD=${cur_head}, PRE_FF=${PRE_FF})"
    return 1
  fi
  # Remove the pending image state file on failure ONLY when build or import check failed
  # before entering promoting stage, import check container cleanup was confirmed, :latest
  # still matches IMAGE_PRE_BUILD_ID, both live DB migration chains were confirmed still at
  # PRE_FF, and HEAD was successfully reverted to PRE_FF. All other failure cases preserve
  # the state file for operator inspection.
  if [ -f "$(_pending_backend_image_state_file)" ] \
     && [ "${IMAGE_PRE_CONTAINER_FAILURE:-0}" = "1" ] \
     && [ "${IMAGE_PROMOTING_REACHED:-0}" = "0" ] \
     && [ "${IMAGE_IMPORT_CLEANUP_UNCERTAIN:-0}" = "0" ] \
     && [ "${IMAGE_REBUILT:-0}" = "0" ] \
     && [ "${BACKEND_TOUCHED:-0}" = "0" ] \
     && [ "${CRAWLER_TOUCHED:-0}" = "0" ] \
     && [ "${EDGE_TOUCHED:-0}" = "0" ] \
     && [ "$cur_head" = "$PRE_FF" ] \
     && _latest_image_matches_pre_build_id; then
    if ! _clear_pending_backend_image_state; then
      echo "WARN: failed to clear pending backend image state file during pre-container revert" >&2
      post_ok=0
      failed_steps+=("pending_image_state_cleanup")
    fi
  fi
  if ! uv sync --frozen -q >/dev/null 2>&1; then
    echo "WARN: host venv re-sync failed"
    uv_sync_ok=0
    post_ok=0
    failed_steps+=("uv_sync")
  fi
  if ! (cd web && pnpm install --frozen-lockfile) >/dev/null 2>&1; then
    echo "WARN: pnpm install on revert failed"
    post_ok=0
    failed_steps+=("pnpm_install")
  fi
  if [ "$fe_was_switched" = "1" ]; then
    if [ "$FRONTEND_REVERT_STATE" = "reverted" ]; then
      if [ "${FRONTEND_CARRY_OVER_FAILED:-0}" = "1" ]; then
        echo "WARN: preserving web/releases/${NEW_FRONTEND_RELEASE_ID:-unknown} because carrying over outgoing assets into ${PREV_FRONTEND_RELEASE_ID} failed"
        post_ok=0
        failed_steps+=("frontend_asset_carryover")
      elif [ -n "${NEW_FRONTEND_RELEASE_ID:-}" ] && [ "${NEW_FRONTEND_RELEASE_ID}" != "${PREV_FRONTEND_RELEASE_ID:-}" ] \
         && ! _is_active_frontend_release_dir "${rel_dir}/${NEW_FRONTEND_RELEASE_ID}"; then
        rm -rf "${rel_dir}/${NEW_FRONTEND_RELEASE_ID}" 2>/dev/null || true
      fi
      echo "reverted to $(git rev-parse --short=9 HEAD), frontend current restored to web/releases/${PREV_FRONTEND_RELEASE_ID}"
    else
      echo "OLD FRONTEND RESTORE FAILED"
    fi
  else
    echo "reverted to $(git rev-parse --short=9 HEAD), previous frontend release preserved"
  fi
  if [ "${RESEARCH_HOST_REPLACED:-0}" = "1" ]; then
    if [ "$uv_sync_ok" != "1" ] && _service_uses_repo_venv "research_host"; then
      echo "WARN: skipping research-host revert restart because host .venv re-sync failed"
      post_ok=0
      research_host_restart_skipped=1
      failed_steps+=("research_host_revert_skipped_uv_sync")
    else
      local revert_rh_pre_pid="" revert_rh_post_pid="" revert_rh_pid_rc=0
      revert_rh_pre_pid=$(_get_launchd_service_pid "com.dalton.research-host" || true)
      if [ -z "$revert_rh_pre_pid" ] && [ -n "${RESEARCH_HOST_POST_RESTART_PID:-}" ]; then
        revert_rh_pre_pid="$RESEARCH_HOST_POST_RESTART_PID"
      fi
      echo "$(date '+%T') reverting research-host"
      if launchctl kickstart -k "gui/$(id -u)/com.dalton.research-host" >/dev/null 2>&1; then
        revert_rh_pid_rc=0
        revert_rh_post_pid=$(_wait_research_host_new_pid "$revert_rh_pre_pid") || revert_rh_pid_rc=$?
        if [ "$revert_rh_pid_rc" -eq 0 ] && [ -n "$revert_rh_post_pid" ]; then
          if wait_research_host_health; then
            echo "POST-REVERT CHECK: research-host health OK"
          else
            echo "POST-REVERT CHECK: research-host health FAILED"
            post_ok=0
            failed_steps+=("research_host_health")
          fi
        elif [ "$revert_rh_pid_rc" -eq 1 ]; then
          echo "WARN: research-host revert kickstart returned 0 but process PID did not change (still ${revert_rh_pre_pid}); skipping health check" >&2
          post_ok=0
          failed_steps+=("research_host_revert_pid")
        else
          echo "WARN: research-host revert kickstart returned 0 but could not confirm a new PID (pre_pid=${revert_rh_pre_pid:-unknown}, state=unknown); skipping health check" >&2
          post_ok=0
          failed_steps+=("research_host_revert_pid")
        fi
      else
        echo "WARN: research-host revert kickstart failed"
        post_ok=0
        failed_steps+=("research_host_revert")
      fi
    fi
  fi
  if [ "$ALPHAENGINE_MCP_TOUCHED" = "1" ]; then
    echo "$(date '+%T') reverting alphaengine-mcp"
    if launchctl kickstart -k "gui/$(id -u)/com.dalton.alphaengine-mcp" >/dev/null 2>&1; then
      if wait_alphaengine_mcp_health; then
        echo "POST-REVERT CHECK: alphaengine-mcp health OK"
      else
        echo "POST-REVERT CHECK: alphaengine-mcp health FAILED"
        post_ok=0
        failed_steps+=("alphaengine_mcp_health")
      fi
    else
      echo "WARN: alphaengine-mcp revert kickstart failed"
      post_ok=0
      failed_steps+=("alphaengine_mcp_revert")
    fi
  fi
  if [ "$BRIDGE_TOUCHED" = "1" ]; then
    if [ "$uv_sync_ok" != "1" ] && _service_uses_repo_venv "bridge"; then
      echo "WARN: skipping researchdata-bridge revert restart because host .venv re-sync failed"
      post_ok=0
      bridge_restart_skipped=1
      failed_steps+=("bridge_revert_skipped_uv_sync")
    else
      echo "$(date '+%T') reverting researchdata-bridge"
      if launchctl kickstart -k "gui/$(id -u)/com.dalton.researchdata-bridge" >/dev/null 2>&1; then
        if wait_bridge_health; then
          echo "POST-REVERT CHECK: bridge health OK"
        else
          echo "POST-REVERT CHECK: bridge health FAILED"
          post_ok=0
          failed_steps+=("bridge_health")
        fi
      else
        echo "WARN: bridge revert kickstart failed"
        post_ok=0
        failed_steps+=("bridge_revert")
      fi
    fi
  fi
  if [ "$HOST_TASK_DAEMON_RESTARTED" = "1" ]; then
    if [ "$uv_sync_ok" != "1" ]; then
      echo "WARN: skipping host-task-daemon revert restart because host .venv re-sync failed"
      post_ok=0
      host_task_daemon_restart_skipped=1
      failed_steps+=("host_task_daemon_revert_skipped_uv_sync")
    else
      echo "$(date '+%T') reverting host-task-daemon"
      if launchctl kickstart -k "gui/$(id -u)/com.dalton.host-task-daemon" >/dev/null 2>&1; then
        if wait_host_task_daemon_health; then
          echo "POST-REVERT CHECK: host-task-daemon health OK"
        else
          echo "POST-REVERT CHECK: host-task-daemon health FAILED"
          post_ok=0
          failed_steps+=("host_task_daemon_health")
        fi
      else
        echo "WARN: host-task-daemon revert kickstart failed"
        post_ok=0
        failed_steps+=("host_task_daemon_revert")
      fi
    fi
  fi
  if [ "$IMAGE_REBUILT" = "1" ] && { [ "$BACKEND_TOUCHED" = "1" ] || [ "$CRAWLER_TOUCHED" = "1" ]; }; then
    echo "$(date '+%T') restoring backend image tag ${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG} from ${IMAGE_ROLLBACK_TAG}"
    if _restore_backend_image_tag; then
      echo "$(date '+%T') recreating backend/crawler containers on restored image"
      if ! recreate_backend_and_crawler; then
        echo "WARN: backend/crawler revert recreate failed"
        post_ok=0
        if [ "$BACKEND_TOUCHED" = "1" ]; then
          failed_steps+=("backend_revert")
        fi
        if [ "$CRAWLER_TOUCHED" = "1" ]; then
          failed_steps+=("crawler_revert")
        fi
      fi
    else
      echo "WARN: failed to restore ${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG} from ${IMAGE_ROLLBACK_TAG}; skipping container recreate"
      post_ok=0
      failed_steps+=("image_tag_revert")
    fi
  else
    local _revert_recreate_cfg_ok=1
    if [ "$RECREATE" = "1" ] && { [ "$BACKEND_TOUCHED" = "1" ] || [ "$CRAWLER_TOUCHED" = "1" ]; }; then
      if ! _verify_backend_crawler_compose_config "${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG}"; then
        echo "WARN: compose config verification failed on reverted commit before --recreate; skipping backend/crawler container recreate" >&2
        _revert_recreate_cfg_ok=0
        post_ok=0
        failed_steps+=("compose_config_revert")
      fi
    fi
    if [ "$_revert_recreate_cfg_ok" = "1" ]; then
      if [ "$BACKEND_TOUCHED" = "1" ]; then
        echo "$(date '+%T') reverting backend"
        if ! apply_backend; then
          echo "WARN: backend revert failed"
          post_ok=0
          failed_steps+=("backend_revert")
        fi
      fi
      if [ "$CRAWLER_TOUCHED" = "1" ]; then
        echo "$(date '+%T') reverting crawler"
        if ! apply_crawler; then
          echo "WARN: crawler revert failed"
          post_ok=0
          failed_steps+=("crawler_revert")
        fi
      fi
    fi
  fi
  if [ "$EDGE_TOUCHED" = "1" ]; then
    echo "$(date '+%T') reverting edge"
    if ! recreate_edge; then
      echo "WARN: edge revert failed"
      post_ok=0
      failed_steps+=("edge_revert")
    fi
  fi
  if [ "$need_post_health" = "1" ]; then
    echo "$(date '+%T') running post-revert health checks"
    if wait_backend_health; then
      echo "POST-REVERT CHECK: backend health OK"
    else
      echo "POST-REVERT CHECK: backend health FAILED"
      post_ok=0
      failed_steps+=("backend_health")
    fi
    if [ "$GATEWAY_SWITCHED" = "1" ] && [ "$GATEWAY_REVERT_STATE" = "reverted" ] && [ "$GATEWAY_REVERT_KICKSTART_OK" = "1" ]; then
      if wait_gateway_health; then
        GATEWAY_REVERT_HEALTH_OK=1
        echo "POST-REVERT CHECK: gateway health OK"
      else
        GATEWAY_REVERT_HEALTH_OK=0
        echo "POST-REVERT CHECK: gateway health FAILED"
        post_ok=0
        failed_steps+=("gateway_health")
      fi
    fi
    if wait_crawler_health; then
      echo "POST-REVERT CHECK: crawler health OK"
    else
      echo "POST-REVERT CHECK: crawler health FAILED"
      post_ok=0
      failed_steps+=("crawler_health")
    fi
    if [ "$EDGE_TOUCHED" = "1" ]; then
      if wait_edge_ready; then
        echo "POST-REVERT CHECK: edge ready OK"
      else
        echo "POST-REVERT CHECK: edge ready FAILED"
        post_ok=0
        failed_steps+=("edge_ready")
      fi
    fi
    revert_expected_build=""
    local revert_expected_release=""
    if [ -n "${PREV_FRONTEND_RELEASE_ID:-}" ] && [ -s "${rel_dir}/${PREV_FRONTEND_RELEASE_ID}/version.json" ]; then
      revert_expected_build=$(_read_frontend_build_id "${rel_dir}/${PREV_FRONTEND_RELEASE_ID}" || true)
      revert_expected_release=$(_read_frontend_release_tag "${rel_dir}/${PREV_FRONTEND_RELEASE_ID}" || true)
    fi
    if run_public_edge_check "$revert_expected_build" "" "$revert_expected_release"; then
      echo "POST-REVERT CHECK: public edge check OK"
    else
      echo "POST-REVERT CHECK: public edge check FAILED"
      post_ok=0
      failed_steps+=("public_edge_check")
    fi
  fi
  if [ "${BACKEND_DRAIN_STARTED:-0}" = "1" ]; then
    if ! _stop_backend_drain; then
      post_ok=0
      failed_steps+=("backend_drain_stop")
    fi
  fi
  if [ "$post_ok" = "1" ]; then
    if [ -z "$PRE_FF_GATEWAY_TREE" ] && [ -n "${PRE_FF:-}" ]; then
      PRE_FF_GATEWAY_TREE=$(git rev-parse "${PRE_FF}:integrations/dalton-channel-gateway" 2>/dev/null || true)
    fi
    if [ "${HAD_PREEXISTING_GATEWAY_PENDING:-0}" = "0" ] \
       && [ "${GATEWAY:-0}" != "1" ] \
       && [ "${GATEWAY_BUILD_FAILED:-0}" != "1" ]; then
      if [ "$GATEWAY_SWITCHED" = "1" ]; then
        if [ "$GATEWAY_REVERT_STATE" = "reverted" ] && [ "$GATEWAY_REVERT_KICKSTART_OK" = "1" ] && [ "$GATEWAY_REVERT_HEALTH_OK" = "1" ] \
           && [ -n "$ACTUAL_RESTORED_GATEWAY_TREE" ] && [ -n "$PRE_FF_GATEWAY_TREE" ] \
           && [ "$ACTUAL_RESTORED_GATEWAY_TREE" = "$PRE_FF_GATEWAY_TREE" ]; then
          _clear_gateway_pending || true
        fi
      elif [ -n "$PREV_DEPLOYED_GATEWAY_TREE" ] && [ -n "$PRE_FF_GATEWAY_TREE" ] \
           && [ "$PREV_DEPLOYED_GATEWAY_TREE" = "$PRE_FF_GATEWAY_TREE" ]; then
        _clear_gateway_pending || true
      fi
    fi
    if [ "$need_post_health" = "1" ]; then
      echo "POST-REVERT HEALTH REPORT: all revert steps and post-revert checks passed"
    elif [ "${GATEWAY_BUILD_FAILED:-0}" = "1" ]; then
      echo "POST-REVERT REPORT: code reverted, old frontend preserved (网关未切换，生产目录未改动)"
    else
      echo "POST-REVERT REPORT: all revert steps passed"
    fi
    _format_deploy_record "$cur_head"
    return 0
  else
    echo "POST-REVERT REPORT: FAILED (failed steps: ${failed_steps[*]})"
    if [ "$RESEARCH_HOST_TOUCHED" = "1" ] || [ "$BRIDGE_TOUCHED" = "1" ] || [ "$ALPHAENGINE_MCP_TOUCHED" = "1" ] || [ "$HOST_TASK_DAEMON_TOUCHED" = "1" ] || [ "$HOST_TASK_DAEMON_RESTARTED" = "1" ] || [ "$research_host_restart_skipped" = "1" ] || [ "$bridge_restart_skipped" = "1" ] || [ "$research_host_undrain_failed" = "1" ] || [ "$host_task_daemon_restart_skipped" = "1" ] || [ "$host_task_daemon_undrain_failed" = "1" ]; then
      _print_research_services_revert_manual_instructions "$cur_head" "${failed_steps[*]}" "$research_host_restart_skipped" "$bridge_restart_skipped" "$research_host_undrain_failed" "$host_task_daemon_restart_skipped" "$host_task_daemon_undrain_failed"
    else
      _format_deploy_record "$cur_head"
      _print_backup_restore_hint
    fi
    return 1
  fi
}

# Print "dalton=<rev> upstream=<rev>" read from the alembic version tables inside a pg_dump
# custom-format file (streamed into the postgres container, which has pg_restore; the small
# alembic tables sort early, so this reads only the start of the file).
_dump_migration_heads() {
  local dump="$1" out="" dalton="" upstream=""
  [ -f "$dump" ] || return 1
  out=$(docker exec -i dalton-langalpha-postgres-1 sh -c 'pg_restore -a -t alembic_version_dalton -f - 2>/dev/null' < "$dump" | awk '/^COPY public\.alembic_version_dalton /{f=1;next} f&&/^\\\./{f=0;next} f&&!done{print $1;done=1}') || return 1
  dalton="$out"
  out=$(docker exec -i dalton-langalpha-postgres-1 sh -c 'pg_restore -a -t alembic_version -f - 2>/dev/null' < "$dump" | awk '/^COPY public\.alembic_version /{f=1;next} f&&/^\\\./{f=0;next} f&&!done{print $1;done=1}') || return 1
  upstream="$out"
  [ -n "$dalton" ] && [ -n "$upstream" ] || return 1
  printf 'dalton=%s upstream=%s\n' "$dalton" "$upstream"
}

_backup_line_epoch() {
  local line="$1" d="" t="" ts=""
  read -r d t _ <<<"$line"
  ts="${d} ${t}"
  date -j -f '%Y-%m-%d %H:%M:%S' "$ts" +%s 2>/dev/null || date -d "$ts" +%s 2>/dev/null
}

# Latest ' ok ' backup-log line (ignoring trailing blank, stderr, progress, or fail lines)
# at most $2 minutes old relative to $3 (epoch seconds); prints nothing and returns 1 otherwise.
# Accepts legacy ("YYYY-mm-dd HH:MM:SS ok  <size> <path>"), consistent backup-set
# ("... set=<id>"), and incremental physical backup ("... id=<id> kind=... verified=true").
recent_ok_backup() {
  local log="$1" max_min="$2" now="$3" line epoch
  [ -f "$log" ] && [ -r "$log" ] || return 1
  line=$(awk '
    {
      sub(/\r$/, "")
      sub(/^[[:space:]]+/, "")
      if ($0 ~ /^[0-9]{4}-[0-9]{2}-[0-9]{2}[[:space:]]+[0-9]{2}:[0-9]{2}:[0-9]{2}[[:space:]]+ok([[:space:]]|$)/) {
        last = $0
      }
    }
    END { if (last != "") print last }
  ' "$log" 2>/dev/null) || return 1
  [ -n "$line" ] || return 1
  epoch=$(_backup_line_epoch "$line") || return 1
  [ -n "$epoch" ] && [ "$epoch" -le "$now" ] && [ $(( now - epoch )) -le $(( max_min * 60 )) ] || return 1
  printf '%s\n' "$line"
}

# Print all ' ok ' backup-log lines within $2 minutes of $3 (epoch seconds), ordered newest first.
_recent_ok_backups_newest_first() {
  local log="$1" max_min="$2" now="$3" py=""
  [ -f "$log" ] && [ -r "$log" ] || return 1
  py=$(_resolve_deploy_python) || return 1
  "$py" - "$log" "$max_min" "$now" <<'PY'
import datetime as dt
import re
import sys

log_path, max_min_raw, now_raw = sys.argv[1:4]
max_min = int(max_min_raw)
now = int(now_raw)
pat = re.compile(r"^(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})\s+ok(?:\s|$)")
cands = []
with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
    for idx, raw in enumerate(fh):
        line = raw.rstrip("\r\n").lstrip()
        m = pat.match(line)
        if not m:
            continue
        try:
            epoch = int(dt.datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M:%S").timestamp())
        except ValueError:
            continue
        if epoch <= now and (now - epoch) <= max_min * 60:
            cands.append((epoch, idx, line))
if not cands:
    sys.exit(1)
cands.sort(key=lambda item: (item[0], item[1]), reverse=True)
for _epoch, _idx, line in cands:
    print(line)
PY
}

_record_backup_from_line() {
  local line="$1" kind_hint="${2:-incremental}" tok="" parsed_id="" parsed_kind="" parsed_path=""
  parsed_path=$(awk '{print $5}' <<<"$line")
  for tok in $line; do
    case "$tok" in
      id=*) [ -z "$parsed_id" ] && parsed_id="${tok#id=}" ;;
      set=*) [ -z "$parsed_id" ] && parsed_id="${tok#set=}" ;;
      kind=*) parsed_kind="${tok#kind=}" ;;
    esac
  done
  DEPLOY_BACKUP_KIND="${parsed_kind:-$kind_hint}"
  DEPLOY_BACKUP_ID="$parsed_id"
  DEPLOY_BACKUP_PATH="$parsed_path"
}

# Verify an incremental/full physical backup summary line emitted by pg_incremental_backup.sh:
#   "YYYY-mm-dd HH:MM:SS ok  <size> <backup_path> id=<id> kind=<full|incremental> tag=<tag> verified=true"
# Reuses pg_incremental_lib.validate_backup_chain so full root, intermediate incrementals,
# meta/<id>.json, and every manifest_sha256 in the chain are validated.
_verify_incremental_backup_artifact() {
  local line="$1" tok="" backup_id="" backup_kind="" backup_path="" verified="" base_dir="" meta_dir="" meta_file="" py="" incr_lib=""
  [ -n "$line" ] || return 1
  backup_path=$(awk '{print $5}' <<<"$line")
  for tok in $line; do
    case "$tok" in
      id=*) backup_id="${tok#id=}" ;;
      kind=*) backup_kind="${tok#kind=}" ;;
      verified=*) verified="${tok#verified=}" ;;
    esac
  done
  if [ "$verified" != "true" ]; then
    echo "backup: physical backup summary not marked verified=true" >&2
    return 1
  fi
  if [ "$backup_kind" != "incremental" ] && [ "$backup_kind" != "full" ]; then
    echo "backup: physical backup summary missing valid kind (expected full or incremental)" >&2
    return 1
  fi
  if [ -z "$backup_id" ] || [ -z "$backup_path" ]; then
    echo "backup: physical backup summary missing id or path" >&2
    return 1
  fi
  if [ ! -d "$backup_path" ] || [ -L "$backup_path" ] || [ ! -s "${backup_path}/backup_manifest" ] || [ -L "${backup_path}/backup_manifest" ]; then
    echo "backup: physical backup directory or backup_manifest missing (${backup_path})" >&2
    return 1
  fi
  base_dir="$(dirname "$backup_path")"
  meta_dir="${base_dir}/meta"
  meta_file="${meta_dir}/${backup_id}.json"
  if [ ! -d "$meta_dir" ] || [ -L "$meta_dir" ]; then
    echo "backup: physical backup metadata directory missing (${meta_dir})" >&2
    return 1
  fi
  if [ ! -f "$meta_file" ] || [ -L "$meta_file" ] || [ ! -s "$meta_file" ]; then
    echo "backup: physical backup metadata missing (${meta_file})" >&2
    return 1
  fi
  incr_lib=$(_resolve_pg_incremental_lib)
  if [ -z "$incr_lib" ] || [ ! -f "$incr_lib" ]; then
    echo "backup: pg_incremental_lib.py not found for chain verification" >&2
    return 1
  fi
  py=$(_resolve_deploy_python) || return 1
  "$py" - "$backup_id" "$backup_kind" "$backup_path" "$meta_file" "$incr_lib" <<'PY'
import importlib.util
import json
import sys
from pathlib import Path

backup_id, backup_kind, backup_path_raw, meta_file_raw, incr_lib_raw = sys.argv[1:6]
backup_path = Path(backup_path_raw)
base_dir = backup_path.parent
meta_path = Path(meta_file_raw)

if backup_path.name != backup_id:
    print(
        f"backup: physical backup directory name mismatch ({backup_path.name} != {backup_id})",
        file=sys.stderr,
    )
    sys.exit(1)

spec = importlib.util.spec_from_file_location("_deploy_pg_incremental_lib", incr_lib_raw)
if spec is None or spec.loader is None:
    print(f"backup: failed to load pg_incremental_lib from {incr_lib_raw}", file=sys.stderr)
    sys.exit(1)
lib = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = lib
spec.loader.exec_module(lib)

try:
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
except Exception as exc:
    print(f"backup: failed reading physical backup metadata {meta_path}: {exc}", file=sys.stderr)
    sys.exit(1)
if not isinstance(meta, dict):
    print(f"backup: invalid physical backup metadata structure in {meta_path}", file=sys.stderr)
    sys.exit(1)
if str(meta.get("backup_id") or "").strip() != backup_id:
    print(f"backup: physical backup_id mismatch in {meta_path}", file=sys.stderr)
    sys.exit(1)
meta_kind = str(meta.get("kind") or "").strip().lower()
if meta_kind != backup_kind:
    print(f"backup: physical backup kind mismatch in {meta_path} ({meta_kind} != {backup_kind})", file=sys.stderr)
    sys.exit(1)
if meta.get("verified") is not True:
    print(f"backup: physical backup {backup_id} is not marked verified=true in metadata", file=sys.stderr)
    sys.exit(1)
expected_sha = str(meta.get("manifest_sha256") or "").strip().lower()
if not expected_sha:
    print(f"backup: physical backup {backup_id} missing manifest_sha256 in {meta_path}", file=sys.stderr)
    sys.exit(1)
actual_sha = lib.compute_file_sha256(backup_path / "backup_manifest")
if actual_sha != expected_sha:
    print(
        f"backup: physical backup {backup_id} manifest SHA-256 mismatch "
        f"(actual={actual_sha}, expected={expected_sha})",
        file=sys.stderr,
    )
    sys.exit(1)

try:
    target = lib.BackupRecord.from_dict(meta)
    records = lib.load_backup_records(base_dir)
    lib.validate_backup_chain(records, target, base_dir=base_dir)
except Exception as exc:
    print(f"backup: physical backup {backup_id} chain verification failed: {exc}", file=sys.stderr)
    sys.exit(1)
PY
  return $?
}

# Send a best-effort ops alert through the local channel gateway's /internal/ops-alerts
# (same loopback transport and code="backup_failed" used by watchdog.sh / _common.sh).
_emit_deploy_backup_failed_alert() {
  local _xtrace_was_on=0
  case "$-" in
    *x*) _xtrace_was_on=1; set +x ;;
  esac
  local reason="${1:-unknown}" token="" alert_url="" payload="" py="" http_code="000"
  token="${INTERNAL_SERVICE_TOKEN:-}"
  if [ -z "$token" ]; then
    token=$(_read_gateway_service_token 2>/dev/null || true)
  fi
  if [ -z "$token" ]; then
    echo "WARN: backup ops-alert skipped (INTERNAL_SERVICE_TOKEN unavailable in env or ${GATEWAY_ENV_FILE})" >&2
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 1
  fi
  if [ -n "${DALTON_OPS_ALERTS_URL:-}" ]; then
    alert_url="${DALTON_OPS_ALERTS_URL}"
  elif [ -n "${DALTON_CHANNEL_GATEWAY_URL:-}" ]; then
    alert_url="${DALTON_CHANNEL_GATEWAY_URL%/}/internal/ops-alerts"
  else
    alert_url="http://127.0.0.1:${GATEWAY_PORT:-8962}/internal/ops-alerts"
  fi
  py=$(_resolve_deploy_python 2>/dev/null || true)
  if [ -n "$py" ]; then
    payload=$("$py" - "$reason" <<'PY'
import json
import re
import sys

raw = f"deploy_main: incremental backup failed - {sys.argv[1]}"
cleaned = re.sub(r"[\r\n\t]+", " ", raw)
cleaned = re.sub(r"[\x00-\x1f\x7f]", "", cleaned).strip()[:300]
print(json.dumps({"code": "backup_failed", "detail": cleaned}, ensure_ascii=False))
PY
    ) || payload=""
  fi
  if [ -z "$payload" ]; then
    payload='{"code":"backup_failed","detail":"deploy_main: incremental backup failed"}'
  fi
  if command -v curl >/dev/null 2>&1; then
    http_code=$(curl -q -sS --max-time 5 --noproxy '*' -o /dev/null -w '%{http_code}' -X POST \
      -H "Content-Type: application/json" \
      -H @- \
      -d "$payload" \
      "$alert_url" <<<"X-Service-Token: ${token}" 2>/dev/null || echo 000)
  fi
  token=""
  if [ "$http_code" = "200" ]; then
    echo "backup: ops-alert sent (code=backup_failed, http=${http_code})" >&2
    [ "$_xtrace_was_on" = "1" ] && set -x
    return 0
  fi
  echo "WARN: backup ops-alert failed (code=backup_failed, http=${http_code}, url=${alert_url})" >&2
  [ "$_xtrace_was_on" = "1" ] && set -x
  return 1
}

_run_predeploy_incremental_backup() {
  local basebackup_log="${1:-}" incr_script="" out_file="" rc=0 summary_line="" last_line="" err_line="" verify_err=""
  incr_script=$(_resolve_pg_incremental_backup_script)
  if [ -z "$incr_script" ] || [ ! -f "$incr_script" ]; then
    err_line="incremental physical backup script not found (${incr_script:-unset})"
    echo "ERROR: backup: ${err_line}; aborting deploy (production untouched)" >&2
    _emit_deploy_backup_failed_alert "$err_line" || true
    return 1
  fi
  echo "backup: taking incremental physical backup (${incr_script} --incremental --tag deploy)"
  if ! out_file=$(mktemp "${TMPDIR:-/tmp}/dalton-deploy-incr-backup.XXXXXX"); then
    err_line="failed to create temp output file for incremental physical backup"
    echo "ERROR: backup: ${err_line}; aborting deploy (production untouched)" >&2
    _emit_deploy_backup_failed_alert "$err_line" || true
    return 1
  fi
  bash "$incr_script" --incremental --tag deploy >"$out_file" 2>&1 || rc=$?
  summary_line=$(awk '
    {
      sub(/\r$/, "")
      sub(/^[[:space:]]+/, "")
      if ($0 ~ /^[0-9]{4}-[0-9]{2}-[0-9]{2}[[:space:]]+[0-9]{2}:[0-9]{2}:[0-9]{2}[[:space:]]+ok([[:space:]]|$)/) {
        last = $0
      }
    }
    END { if (last != "") print last }
  ' "$out_file" 2>/dev/null || true)
  last_line=$(awk 'NF { line = $0 } END { print line }' "$out_file" 2>/dev/null || true)
  rm -f "$out_file" 2>/dev/null || true
  if [ "$rc" -ne 0 ] || [ -z "$summary_line" ]; then
    err_line="${last_line:-rc=${rc}}"
    echo "ERROR: backup: incremental physical backup failed (${err_line}); aborting deploy (production untouched)" >&2
    _emit_deploy_backup_failed_alert "${err_line}" || true
    return 1
  fi
  if ! verify_err=$(_verify_incremental_backup_artifact "$summary_line" 2>&1); then
    err_line=$(printf '%s\n' "$verify_err" | tr '\n' ' ' | sed -e 's/[[:space:]]*$//')
    echo "ERROR: backup: incremental physical backup verification failed (${err_line:-unknown}); aborting deploy (production untouched)" >&2
    _emit_deploy_backup_failed_alert "verification failed: ${err_line:-unknown}" || true
    return 1
  fi
  DEPLOY_BACKUP_STATUS="fresh"
  _record_backup_from_line "$summary_line" "incremental"
  if [ -n "$basebackup_log" ] && { [ -z "${PYTEST_CURRENT_TEST:-}" ] || [ -n "${DALTON_PG_BASEBACKUP_LOG:-}" ]; }; then
    mkdir -p "$(dirname "$basebackup_log")" 2>/dev/null || true
    printf '%s\n' "$summary_line" >> "$basebackup_log" 2>/dev/null || true
  fi
  echo "backup: $summary_line"
  return 0
}

# Prefer repo .venv/bin/python; fall back to python3 on PATH when absent.
# Require Python >= 3.11.
_resolve_deploy_python() {
  local py="" ver=""
  if [ -x "${REPO_ROOT}/.venv/bin/python" ]; then
    py="${REPO_ROOT}/.venv/bin/python"
  elif command -v python3 >/dev/null 2>&1; then
    py=$(command -v python3)
  else
    echo "ERROR: target_migration_heads: Python >= 3.11 not found (checked ${REPO_ROOT}/.venv/bin/python and python3 on PATH)" >&2
    return 1
  fi
  if ! "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
    ver=$("$py" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo "unknown")
    echo "ERROR: target_migration_heads: Python >= 3.11 required, got ${py} (${ver})" >&2
    return 1
  fi
  printf '%s' "$py"
}

# Reject untracked, ignored (except __pycache__/ and *.pyc), modified, or staged files in any
# migration directory (upstream, Dalton, finance pack) before backup/ff and again right before backend restart.
check_clean_migration_dirs() {
  local raw="" dirty="" line="" status="" path="" unquoted="" nl=$'\n'
  if ! raw=$(git status --porcelain --untracked-files=all --ignored -- migrations/versions src/dalton/migrations/versions src/packs/finance/migrations/versions); then
    echo "ERROR: failed to inspect migration directories via git status, abort" >&2
    return 1
  fi
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    status="${line:0:2}"
    path="${line:3}"
    unquoted="${path#\"}"
    unquoted="${unquoted%\"}"
    if [ "$status" = "!!" ] || [ "$status" = "??" ]; then
      # Alembic loads only *.py, so untracked or ignored files of any other kind
      # (.DS_Store, editor backups, __pycache__/) cannot change what runs.
      case "$unquoted" in
        */__pycache__/*) continue ;;
        *.py) ;;
        *) continue ;;
      esac
    fi
    dirty="${dirty:+${dirty}${nl}}${line}"
  done <<<"$raw"
  if [ -n "$dirty" ]; then
    echo "ERROR: 迁移目录下存在未提交或被忽略的文件（未跟踪、被忽略、已修改或已暂存），先清理或提交后再部署:" >&2
    printf '%s\n' "$dirty" >&2
    return 1
  fi
  return 0
}

# Print "<dalton_head> <upstream_head>" for git commit $1 by reading revision and down_revision
# from git history via git ls-tree / git show (no container alembic, no working-tree ff required).
# Fails if $1 is invalid, a chain has no migration files, a file is missing revision/down_revision
# or duplicated, any down_revision is missing from its chain, either chain does not resolve to a
# single unique head, or walking down_revision from the head misses revisions / hits a cycle.
target_migration_heads() {
  local commit="${1:-}" py=""
  if [ -z "$commit" ]; then
    echo "ERROR: target_migration_heads requires a git commit/ref" >&2
    return 1
  fi
  if ! git rev-parse --verify "${commit}^{commit}" >/dev/null 2>&1; then
    echo "ERROR: target_migration_heads: invalid git commit '${commit}'" >&2
    return 1
  fi
  py=$(_resolve_deploy_python) || return 1
  "$py" - "$commit" <<'PY'
import ast
import subprocess
import sys

if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

commit = sys.argv[1]
chains = (
    ("dalton", "src/dalton/migrations/versions"),
    ("upstream", "migrations/versions"),
)


def _extract_rev_and_down(src: str, path: str):
    try:
        tree = ast.parse(src, filename=path)
    except SyntaxError as exc:
        raise RuntimeError(f"syntax error in {path}: {exc}") from exc

    rev = None
    down = None
    has_rev = False
    has_down = False
    for node in tree.body:
        names = []
        value_node = None
        if isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value_node = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            names = [node.target.id]
            value_node = node.value

        if "revision" in names:
            has_rev = True
            try:
                rev = ast.literal_eval(value_node)
            except Exception as exc:
                raise RuntimeError(f"cannot evaluate revision in {path}: {exc}") from exc
        if "down_revision" in names:
            has_down = True
            try:
                down = ast.literal_eval(value_node)
            except Exception as exc:
                raise RuntimeError(f"cannot evaluate down_revision in {path}: {exc}") from exc

    if not has_rev or not isinstance(rev, str) or not rev or any(ch.isspace() for ch in rev):
        raise RuntimeError(f"missing or invalid revision in {path}: {rev!r}")
    if not has_down:
        raise RuntimeError(f"missing down_revision in {path}")

    parents = []
    if down is None:
        pass
    elif isinstance(down, str):
        if not down:
            raise RuntimeError(f"empty down_revision in {path}")
        parents.append(down)
    elif isinstance(down, (tuple, list)):
        if not down:
            raise RuntimeError(f"empty down_revision in {path}")
        for item in down:
            if not isinstance(item, str) or not item:
                raise RuntimeError(f"invalid down_revision entry in {path}: {down!r}")
            parents.append(item)
    else:
        raise RuntimeError(f"invalid down_revision in {path}: {down!r}")

    return rev, parents


def _chain_head(label: str, directory: str) -> str:
    proc = subprocess.run(
        ["git", "ls-tree", "-z", commit, f"{directory}/"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git ls-tree failed for {commit}:{directory}: {proc.stderr.strip()}")

    paths = []
    for entry in proc.stdout.split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, path = entry.split("\t", 1)
        parts = meta.split()
        if len(parts) < 2 or parts[1] != "blob":
            continue
        basename = path.rsplit("/", 1)[-1]
        # Alembic's own filter (1.18): it skips __init__* and editor lock files (.#*).
        if not basename.endswith(".py") or basename.startswith(("__init__", ".#")):
            continue
        paths.append(path)

    if not paths:
        raise RuntimeError(f"{label} chain ({directory}) in {commit} has no migration files")

    revs = {}
    rev_downs = {}
    parents = set()
    for path in sorted(paths):
        try:
            show = subprocess.run(
                ["git", "show", f"{commit}:{path}"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
        except UnicodeDecodeError as exc:
            raise RuntimeError(f"cannot decode {commit}:{path} as UTF-8: {exc}") from exc
        if show.returncode != 0:
            raise RuntimeError(f"git show failed for {commit}:{path}: {show.stderr.strip()}")
        rev, down_list = _extract_rev_and_down(show.stdout, path)
        if rev in revs:
            raise RuntimeError(
                f"duplicate revision {rev!r} in {label} chain ({revs[rev]} and {path})"
            )
        revs[rev] = path
        rev_downs[rev] = down_list
        parents.update(down_list)

    missing = sorted(parents - set(revs))
    if missing:
        details = ", ".join(
            f"{m} (referenced by {', '.join(sorted(revs[r] for r, ds in rev_downs.items() if m in ds))})"
            for m in missing
        )
        raise RuntimeError(
            f"{label} chain ({directory}) in {commit} has missing down_revision(s): {details}"
        )

    heads = sorted(set(revs) - parents)
    if len(heads) != 1:
        raise RuntimeError(
            f"{label} chain ({directory}) in {commit} expected 1 head, found {len(heads)}: {', '.join(heads) or 'none'}"
        )

    head = heads[0]
    state = {}  # 1 = visiting, 2 = visited
    stack = [(head, 0)]
    while stack:
        node, idx = stack[-1]
        if idx == 0:
            state[node] = 1
        downs = rev_downs[node]
        if idx < len(downs):
            stack[-1] = (node, idx + 1)
            parent = downs[idx]
            pstate = state.get(parent, 0)
            if pstate == 1:
                raise RuntimeError(
                    f"{label} chain ({directory}) in {commit} has incomplete migration graph (图不完整): cycle involving {node} -> {parent}"
                )
            if pstate == 0:
                stack.append((parent, 0))
        else:
            state[node] = 2
            stack.pop()

    unreachable = sorted(set(revs) - set(state))
    if unreachable:
        details = ", ".join(f"{r} ({revs[r]})" for r in unreachable)
        raise RuntimeError(
            f"{label} chain ({directory}) in {commit} has incomplete migration graph (图不完整): unreachable revision(s): {details}"
        )

    roots = sorted(r for r, ds in rev_downs.items() if not ds)
    if len(roots) != 1:
        details = ", ".join(f"{r} ({revs[r]})" for r in roots) or "none"
        raise RuntimeError(
            f"{label} chain ({directory}) in {commit} expected 1 root (down_revision = None), found {len(roots)}: {details}"
        )

    return head


try:
    result = [_chain_head(label, directory) for label, directory in chains]
except RuntimeError as exc:
    print(f"ERROR: target_migration_heads: {exc}", file=sys.stderr)
    sys.exit(1)

print(f"{result[0]} {result[1]}")
PY
}

# Print the unique finance pack migration head for git commit $1 (or "未建" when $1 has no
# migration files under src/packs/finance/migrations/versions).
target_finance_migration_head() {
  local commit="${1:-}" py=""
  if [ -z "$commit" ]; then
    echo "ERROR: target_finance_migration_head requires a git commit/ref" >&2
    return 1
  fi
  if ! git rev-parse --verify "${commit}^{commit}" >/dev/null 2>&1; then
    echo "ERROR: target_finance_migration_head: invalid git commit '${commit}'" >&2
    return 1
  fi
  py=$(_resolve_deploy_python) || return 1
  "$py" - "$commit" <<'PY'
import ast
import subprocess
import sys

if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

commit = sys.argv[1]
directory = "src/packs/finance/migrations/versions"


def _extract_rev_and_down(src: str, path: str):
    try:
        tree = ast.parse(src, filename=path)
    except SyntaxError as exc:
        raise RuntimeError(f"syntax error in {path}: {exc}") from exc

    rev = None
    down = None
    has_rev = False
    has_down = False
    for node in tree.body:
        names = []
        value_node = None
        if isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value_node = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            names = [node.target.id]
            value_node = node.value

        if "revision" in names:
            has_rev = True
            try:
                rev = ast.literal_eval(value_node)
            except Exception as exc:
                raise RuntimeError(f"cannot evaluate revision in {path}: {exc}") from exc
        if "down_revision" in names:
            has_down = True
            try:
                down = ast.literal_eval(value_node)
            except Exception as exc:
                raise RuntimeError(f"cannot evaluate down_revision in {path}: {exc}") from exc

    if not has_rev or not isinstance(rev, str) or not rev or any(ch.isspace() for ch in rev):
        raise RuntimeError(f"missing or invalid revision in {path}: {rev!r}")
    if not has_down:
        raise RuntimeError(f"missing down_revision in {path}")

    parents = []
    if down is None:
        pass
    elif isinstance(down, str):
        if not down:
            raise RuntimeError(f"empty down_revision in {path}")
        parents.append(down)
    elif isinstance(down, (tuple, list)):
        if not down:
            raise RuntimeError(f"empty down_revision in {path}")
        for item in down:
            if not isinstance(item, str) or not item:
                raise RuntimeError(f"invalid down_revision entry in {path}: {down!r}")
            parents.append(item)
    else:
        raise RuntimeError(f"invalid down_revision in {path}: {down!r}")

    return rev, parents


def _finance_head() -> str:
    proc = subprocess.run(
        ["git", "ls-tree", "-z", commit, f"{directory}/"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git ls-tree failed for {commit}:{directory}: {proc.stderr.strip()}")

    paths = []
    for entry in proc.stdout.split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, path = entry.split("\t", 1)
        parts = meta.split()
        if len(parts) < 2 or parts[1] != "blob":
            continue
        basename = path.rsplit("/", 1)[-1]
        if not basename.endswith(".py") or basename.startswith(("__init__", ".#")):
            continue
        paths.append(path)

    if not paths:
        return "未建"

    revs = {}
    rev_downs = {}
    parents = set()
    for path in sorted(paths):
        try:
            show = subprocess.run(
                ["git", "show", f"{commit}:{path}"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
        except UnicodeDecodeError as exc:
            raise RuntimeError(f"cannot decode {commit}:{path} as UTF-8: {exc}") from exc
        if show.returncode != 0:
            raise RuntimeError(f"git show failed for {commit}:{path}: {show.stderr.strip()}")
        rev, down_list = _extract_rev_and_down(show.stdout, path)
        if rev in revs:
            raise RuntimeError(f"duplicate revision {rev!r} in finance chain ({revs[rev]} and {path})")
        revs[rev] = path
        rev_downs[rev] = down_list
        parents.update(down_list)

    missing = sorted(parents - set(revs))
    if missing:
        details = ", ".join(
            f"{m} (referenced by {', '.join(sorted(revs[r] for r, ds in rev_downs.items() if m in ds))})"
            for m in missing
        )
        raise RuntimeError(f"finance chain ({directory}) in {commit} has missing down_revision(s): {details}")

    heads = sorted(set(revs) - parents)
    if len(heads) != 1:
        raise RuntimeError(
            f"finance chain ({directory}) in {commit} expected 1 head, found {len(heads)}: {', '.join(heads) or 'none'}"
        )

    head = heads[0]
    state = {}
    stack = [(head, 0)]
    while stack:
        node, idx = stack[-1]
        if idx == 0:
            state[node] = 1
        downs = rev_downs[node]
        if idx < len(downs):
            stack[-1] = (node, idx + 1)
            parent = downs[idx]
            pstate = state.get(parent, 0)
            if pstate == 1:
                raise RuntimeError(
                    f"finance chain ({directory}) in {commit} has incomplete migration graph (图不完整): cycle involving {node} -> {parent}"
                )
            if pstate == 0:
                stack.append((parent, 0))
        else:
            state[node] = 2
            stack.pop()

    unreachable = sorted(set(revs) - set(state))
    if unreachable:
        details = ", ".join(f"{r} ({revs[r]})" for r in unreachable)
        raise RuntimeError(
            f"finance chain ({directory}) in {commit} has incomplete migration graph (图不完整): unreachable revision(s): {details}"
        )

    roots = sorted(r for r, ds in rev_downs.items() if not ds)
    if len(roots) != 1:
        details = ", ".join(f"{r} ({revs[r]})" for r in roots) or "none"
        raise RuntimeError(
            f"finance chain ({directory}) in {commit} expected 1 root (down_revision = None), found {len(roots)}: {details}"
        )

    return head


try:
    print(_finance_head())
except RuntimeError as exc:
    print(f"ERROR: target_finance_migration_head: {exc}", file=sys.stderr)
    sys.exit(1)
PY
}

# True when pre-deploy DB revisions for dalton, upstream, and finance chains already match
# the unique heads in $1 (absent finance migration directory in $1 maps to "未建").
# Returns 1 (pending migrations) when any required DB revision is unreadable or differs.
no_pending_migrations() {
  local commit="${1:-}" heads="" target_dalton="" target_upstream="" target_finance=""
  [ -n "$commit" ] || return 1
  heads=$(target_migration_heads "$commit") || return 1
  target_finance=$(target_finance_migration_head "$commit") || return 1
  IFS=' ' read -r target_dalton target_upstream <<<"$heads"
  if [ -z "${PRE_FF_DALTON_REV:-}" ] || [ -z "${PRE_FF_UPSTREAM_REV:-}" ] \
    || { [ "$target_finance" != "未建" ] && [ -z "${PRE_FF_FINANCE_REV:-}" ]; }; then
    echo "WARN: pre-deploy DB version unreadable (dalton=${PRE_FF_DALTON_REV:-未能读取}, upstream=${PRE_FF_UPSTREAM_REV:-未能读取}, finance=${PRE_FF_FINANCE_REV:-未能读取}); assuming pending migrations" >&2
    return 1
  fi
  if [ "$PRE_FF_DALTON_REV" != "$target_dalton" ] || [ "$PRE_FF_UPSTREAM_REV" != "$target_upstream" ]; then
    return 1
  fi
  if [ "$target_finance" != "未建" ]; then
    [ "$PRE_FF_FINANCE_REV" = "$target_finance" ]
  else
    [ -z "${PRE_FF_FINANCE_REV:-}" ] || [ "$PRE_FF_FINANCE_REV" = "未建" ]
  fi
}

# Compare pre-deploy DB revisions against HEAD (or $1) migration heads to set MIGRATING_DEPLOY.
# Unreadable DB revisions are treated as migrating (MIGRATING_DEPLOY=1).
compute_migrating_deploy() {
  local commit="${1:-HEAD}" heads="" target_dalton="" target_upstream="" target_finance=""
  if ! heads=$(target_migration_heads "$commit"); then
    MIGRATING_DEPLOY=1
    return 1
  fi
  if ! target_finance=$(target_finance_migration_head "$commit"); then
    MIGRATING_DEPLOY=1
    return 1
  fi
  IFS=' ' read -r target_dalton target_upstream <<<"$heads"
  if [ -z "${PRE_FF_DALTON_REV:-}" ] || [ -z "${PRE_FF_UPSTREAM_REV:-}" ] \
    || { [ "$target_finance" != "未建" ] && [ -z "${PRE_FF_FINANCE_REV:-}" ]; }; then
    echo "WARN: pre-deploy DB version unreadable (dalton=${PRE_FF_DALTON_REV:-未能读取}, upstream=${PRE_FF_UPSTREAM_REV:-未能读取}, finance=${PRE_FF_FINANCE_REV:-未能读取}); treating as migrating deploy" >&2
    MIGRATING_DEPLOY=1
    return 0
  fi
  if [ "$PRE_FF_DALTON_REV" != "$target_dalton" ] || [ "$PRE_FF_UPSTREAM_REV" != "$target_upstream" ] \
    || { [ "$target_finance" != "未建" ] && [ "$PRE_FF_FINANCE_REV" != "$target_finance" ]; } \
    || { [ "$target_finance" = "未建" ] && [ -n "${PRE_FF_FINANCE_REV:-}" ] && [ "$PRE_FF_FINANCE_REV" != "未建" ]; }; then
    MIGRATING_DEPLOY=1
  else
    MIGRATING_DEPLOY=0
  fi
  return 0
}

# Validate that the production .env file parses cleanly under dotenv rules BEFORE
# touching git, backups, containers, or host services. Never sources .env and never
# prints any variable values or raw line contents; on failure reports exact 1-based
# line numbers and exits non-zero.
_validate_prod_dotenv_file() {
  local env_file="${1:-${REPO_ROOT}/.env}" py=""
  if [ ! -e "$env_file" ] && [ ! -L "$env_file" ]; then
    return 0
  fi
  py=$(_resolve_deploy_python) || {
    echo "ERROR: cannot find Python to validate ${env_file}" >&2
    return 1
  }
  "$py" -B - "$env_file" <<'PY'
import io
import os
import re
import sys

env_path = sys.argv[1]
if not os.path.isfile(env_path):
    print(f"ERROR: {env_path} is not a readable regular file", file=sys.stderr)
    sys.exit(1)

try:
    with open(env_path, "rb") as fh:
        raw_bytes = fh.read()
except OSError as exc:
    print(f"ERROR: failed to read {env_path} ({type(exc).__name__})", file=sys.stderr)
    sys.exit(1)

try:
    text = raw_bytes.decode("utf-8")
except UnicodeDecodeError as exc:
    lineno = raw_bytes[: exc.start].count(b"\n") + 1
    print(f"ERROR: failed to parse {env_path}: line {lineno} (invalid UTF-8 encoding)", file=sys.stderr)
    sys.exit(1)

errors: list[tuple[int, str]] = []
try:
    from dotenv.parser import parse_stream as _parse_stream
except Exception:
    _parse_stream = None

if _parse_stream is not None:
    for binding in _parse_stream(io.StringIO(text)):
        lineno = getattr(getattr(binding, "original", None), "line", 1)
        if getattr(binding, "error", False):
            errors.append((lineno, "invalid dotenv syntax"))
        elif binding.key is not None and binding.value is None:
            errors.append((lineno, "missing '=' in assignment"))
else:
    # Pure-stdlib fallback matching dotenv grammar without printing any content/values.
    lines = text.splitlines(keepends=True)
    idx = 0
    total = len(lines)
    while idx < total:
        start_line = idx + 1
        line = lines[idx]
        idx += 1
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        work = line.lstrip()
        if work.startswith("export ") or work.startswith("export\t"):
            work = work[6:].lstrip()
        if "=" not in work:
            errors.append((start_line, "missing '=' in assignment"))
            continue
        key_part, val_part = work.split("=", 1)
        key_clean = key_part.strip()
        if not key_clean or not re.match(r"^[A-Za-z0-9_.-]+$", key_clean):
            errors.append((start_line, "invalid dotenv syntax"))
            continue
        val_lead = val_part.lstrip(" \t")
        if val_lead.startswith(('"', "'")):
            quote = val_lead[0]
            rest = val_lead[1:]
            closed = False
            while True:
                escaped = False
                pos = 0
                while pos < len(rest):
                    ch = rest[pos]
                    if quote == '"' and ch == "\\" and not escaped:
                        escaped = True
                        pos += 1
                        continue
                    if ch == quote and not escaped:
                        trailing = rest[pos + 1 :].strip()
                        if trailing and not trailing.startswith("#"):
                            errors.append((start_line, "invalid dotenv syntax"))
                        closed = True
                        break
                    escaped = False
                    pos += 1
                if closed:
                    break
                if idx >= total:
                    errors.append((start_line, "invalid dotenv syntax"))
                    break
                rest = lines[idx]
                idx += 1

if errors:
    summary = ", ".join(f"line {ln} ({reason})" for ln, reason in errors[:10])
    extra = f" (+{len(errors) - 10} more)" if len(errors) > 10 else ""
    print(
        f"ERROR: failed to parse {env_path} with dotenv rules: {summary}{extra} (values omitted)",
        file=sys.stderr,
    )
    sys.exit(1)
sys.exit(0)
PY
}

# Ensure Everflow production .env declares DALTON_HOST_PLATFORM=macos.
# When the key is missing or empty, writes DALTON_HOST_PLATFORM=macos atomically
# (preserving existing permissions) and forces RECREATE=1 so docker compose
# recreates the backend container with the updated .env snapshot (§5.2 E16).
# Rejects any explicit non-macos value because Everflow production is fixed on macOS.
ensure_everflow_host_platform_env() {
  local env_file="${1:-${REPO_ROOT}/.env}"
  local cur_val="" normalized="" tmp_file="" orig_mode=""
  [ -f "$env_file" ] || return 0
  cur_val=$(awk '
    /^[[:space:]]*(export[[:space:]]+)?DALTON_HOST_PLATFORM[[:space:]]*=/ {
      line = $0
      sub(/^[[:space:]]*(export[[:space:]]+)?DALTON_HOST_PLATFORM[[:space:]]*=[[:space:]]*/, "", line)
      if (line ~ /^"/) {
        sub(/^"/, "", line); sub(/".*$/, "", line)
      } else if (line ~ /^'\''/) {
        sub(/^'\''/, "", line); sub(/'\''.*$/, "", line)
      } else {
        sub(/[[:space:]]*#.*$/, "", line)
        sub(/[[:space:]]+$/, "", line)
      }
      val = line
    }
    END { print val }
  ' "$env_file")
  normalized=$(printf '%s' "$cur_val" | tr '[:upper:]' '[:lower:]')
  if [ "$normalized" = "macos" ]; then
    return 0
  fi
  if [ -n "$normalized" ]; then
    echo "ERROR: Everflow production requires DALTON_HOST_PLATFORM=macos in ${env_file}, got '${cur_val}'" >&2
    return 1
  fi
  orig_mode=$(stat -f '%Lp' "$env_file" 2>/dev/null || stat -c '%a' "$env_file" 2>/dev/null || echo "600")
  tmp_file=$(mktemp "$(dirname "$env_file")/.env.hostplat.XXXXXX") || return 1
  awk '
    BEGIN { replaced = 0 }
    /^[[:space:]]*(export[[:space:]]+)?DALTON_HOST_PLATFORM[[:space:]]*=/ {
      if (!replaced) {
        print "DALTON_HOST_PLATFORM=macos"
        replaced = 1
      }
      next
    }
    { print $0 }
    END {
      if (!replaced) {
        print "DALTON_HOST_PLATFORM=macos"
      }
    }
  ' "$env_file" > "$tmp_file" || { rm -f "$tmp_file"; return 1; }
  chmod "$orig_mode" "$tmp_file" 2>/dev/null || chmod 600 "$tmp_file"
  mv -f "$tmp_file" "$env_file" || { rm -f "$tmp_file"; return 1; }
  echo "env: wrote DALTON_HOST_PLATFORM=macos to ${env_file}; enabling backend recreate"
  RECREATE=1
  return 0
}

_cutover_shared_lock_file() {
  if [ -n "${DALTON_OPS_LOCK_FILE:-}" ]; then
    printf '%s' "${DALTON_OPS_LOCK_FILE}"
  else
    printf '%s' "${REPO_ROOT}/var/dalton/cutover-snapshots/research-host/.ops.lock"
  fi
}

_verify_inherited_cutover_lock_fd8() {
  local ops_lock_file="" py=""
  ops_lock_file="$(_cutover_shared_lock_file)"
  [ -n "$ops_lock_file" ] || return 1
  py=$(_resolve_deploy_python) || return 1
  "$py" - "$ops_lock_file" <<'PY'
import fcntl
import os
import sys

lock_file = sys.argv[1]
try:
    path_st = os.stat(lock_file)
    fd_st = os.fstat(8)
except OSError:
    sys.exit(1)
if (fd_st.st_dev, fd_st.st_ino) != (path_st.st_dev, path_st.st_ino):
    sys.exit(1)
probe_fd = None
try:
    probe_fd = os.open(lock_file, os.O_RDONLY)
    try:
        fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        pass
    else:
        try:
            fcntl.flock(probe_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        sys.exit(1)
except OSError:
    sys.exit(1)
finally:
    if probe_fd is not None:
        try:
            os.close(probe_fd)
        except OSError:
            pass
try:
    fcntl.flock(8, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.exit(1)
PY
}

_acquire_cutover_lock_for_deploy() {
  local ops_lock_file="" ops_lock_dir="" py=""
  ops_lock_file="$(_cutover_shared_lock_file)"
  if [ -z "$ops_lock_file" ]; then
    return 0
  fi
  if [ "${DALTON_OPS_LOCK_HELD_FD:-}" = "8" ] && _verify_inherited_cutover_lock_fd8 2>/dev/null; then
    DEPLOY_OPS_LOCK_OWNED=0
    return 0
  fi
  ops_lock_dir=$(dirname "$ops_lock_file")
  if ! mkdir -p "$ops_lock_dir" 2>/dev/null; then
    echo "ERROR: failed to create ops lock directory ${ops_lock_dir}" >&2
    return 1
  fi
  chmod 0700 "$ops_lock_dir" 2>/dev/null || true
  py=$(_resolve_deploy_python) || return 1
  if ! exec 8<>"$ops_lock_file"; then
    echo "ERROR: failed to open shared ops lock file ${ops_lock_file}" >&2
    return 1
  fi
  if ! "$py" - "$ops_lock_file" "$$" "$REPO_ROOT" <<'PY'
import datetime
import fcntl
import os
import sys

lock_file, pid_str, repo_root = sys.argv[1:4]
try:
    fcntl.flock(8, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    holder = ""
    try:
        with open(lock_file, encoding="utf-8") as fh:
            holder = fh.read().strip()
    except OSError:
        holder = ""
    detail = f" ({holder})" if holder else ""
    print(
        f"ERROR: refusing deploy because a research-host cutover/rollback holds shared ops lock {lock_file}{detail}",
        file=sys.stderr,
    )
    sys.exit(1)

os.ftruncate(8, 0)
os.lseek(8, 0, os.SEEK_SET)
ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
os.write(8, f"pid={pid_str} started={ts} repo={repo_root} caller=deploy_main\n".encode("utf-8"))
os.fsync(8)
PY
  then
    { exec 8>&-; } 2>/dev/null || true
    return 1
  fi
  DEPLOY_OPS_LOCK_OWNED=1
  export DALTON_OPS_LOCK_HELD_FD=8
  export DALTON_OPS_LOCK_FILE="$ops_lock_file"
  export DALTON_OPS_LOCK_OWNER_PID="$$"
  return 0
}

_release_cutover_lock_for_deploy() {
  if [ "${DEPLOY_OPS_LOCK_OWNED:-0}" = "1" ]; then
    { exec 8>&-; } 2>/dev/null || true
    DEPLOY_OPS_LOCK_OWNED=0
    unset DALTON_OPS_LOCK_HELD_FD
    unset DALTON_OPS_LOCK_OWNER_PID
  fi
  return 0
}

_check_connectors_cutover_guard() {
  local _rh_cutover_dir="${REPO_ROOT}/var/dalton/cutover-snapshots/research-host"
  if [ ! -f "${_rh_cutover_dir}/baseline-snapshot.json" ] && [ ! -f "${_rh_cutover_dir}/handoff-journal.json" ]; then
    return 0
  fi
  local _cutover_py="${REPO_ROOT}/.venv/bin/python"
  [ -x "$_cutover_py" ] || _cutover_py="$(command -v python3 2>/dev/null || true)"
  if [ -z "$_cutover_py" ]; then
    return 0
  fi
  local _cutover_guard_msg=""
  if ! _cutover_guard_msg="$("$_cutover_py" -B - "${_rh_cutover_dir}" <<'PY'
import json
import sys
from pathlib import Path

d = Path(sys.argv[1])
b = d / "baseline-snapshot.json"
bd = None
if b.is_file():
    try:
        bd = json.loads(b.read_text(encoding="utf-8"))
        if isinstance(bd, dict) and bd.get("pending_transition") is not None:
            print(f"baseline-snapshot.json has active pending_transition={bd.get('pending_transition')!r}")
            sys.exit(1)
    except Exception as exc:
        print(f"baseline-snapshot.json unreadable: {exc}")
        sys.exit(1)
j = d / "handoff-journal.json"
if j.is_file():
    try:
        jd = json.loads(j.read_text(encoding="utf-8"))
        if (
            isinstance(jd, dict)
            and jd.get("completed") is False
            and str(jd.get("operation") or "").strip() in ("switch_b4", "rollback_b4", "switch_b5", "rollback_b5")
        ):
            j_op = str(jd.get("operation") or "").strip()
            ab = str(bd.get("active_batch") or "").strip() if isinstance(bd, dict) else ""
            if j_op in ("switch_b4", "switch_b5") and ab in ("b4", "b5"):
                rb_script = (
                    "rollback_batch5_connectors.sh" if j_op == "switch_b5" else "rollback_batch4_connectors.sh"
                )
                print(
                    f"active_batch={ab!r} pointer updated but handoff-journal.json {j_op} is incomplete "
                    f"(completed=false, operation_id={jd.get('operation_id')!r}); "
                    f"run {rb_script} to rollback OR finish Step 10 gate reopen + journal-set completed=true first"
                )
            else:
                print(f"handoff-journal.json has incomplete operation={j_op!r}")
            sys.exit(1)
    except Exception as exc:
        print(f"handoff-journal.json unreadable: {exc}")
        sys.exit(1)
PY
)"; then
    echo "ERROR: refusing routine deploy during incomplete connectors cutover/rollback (${_cutover_guard_msg}). Complete cutover or run rollback script first." >&2
    return 1
  fi
  return 0
}

_acquire_deploy_lock() {
  local lock_file="${DEPLOY_LOCK_FILE}" lock_dir="" py=""
  if [ -z "$lock_file" ]; then
    echo "ERROR: DEPLOY_LOCK_FILE is empty" >&2
    return 1
  fi
  if [ -f "${lock_file}.rollback-failed" ]; then
    echo "ERROR: deploy blocked because previous first-releases-rollout rollback failed (${lock_file}.rollback-failed):" >&2
    cat "${lock_file}.rollback-failed" >&2 2>/dev/null || true
    echo "Resolve edge recovery manually and remove ${lock_file}.rollback-failed before re-running deploy." >&2
    return 1
  fi
  lock_dir=$(dirname "$lock_file")
  if ! mkdir -p "$lock_dir" 2>/dev/null; then
    echo "ERROR: failed to create deploy lock directory ${lock_dir}" >&2
    return 1
  fi
  py=$(_resolve_deploy_python) || return 1
  if ! exec 9<>"$lock_file"; then
    echo "ERROR: failed to open deploy lock file ${lock_file}" >&2
    return 1
  fi
  if ! "$py" - "$lock_file" "$$" "$REPO_ROOT" <<'PY'
import datetime
import fcntl
import os
import sys

lock_file, pid_str, repo_root = sys.argv[1:4]
sentinel = f"{lock_file}.rollback-failed"
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    holder = ""
    try:
        with open(lock_file, encoding="utf-8") as fh:
            holder = fh.read().strip()
    except OSError:
        holder = ""
    detail = f" ({holder})" if holder else ""
    print(f"ERROR: another deploy is already running; lock held on {lock_file}{detail}", file=sys.stderr)
    sys.exit(1)

# Re-check rollback failure state AFTER acquiring flock so a concurrent process cannot
# slip past the pre-lock check while a failed rollback is writing the failure marker.
existing = os.pread(9, 1024, 0).decode("utf-8", errors="replace")
if os.path.exists(sentinel) or "state=rollback_failed" in existing:
    print(f"ERROR: deploy blocked because previous first-releases-rollout rollback failed ({sentinel}):", file=sys.stderr)
    if os.path.exists(sentinel):
        try:
            print(open(sentinel, encoding="utf-8").read().strip(), file=sys.stderr)
        except OSError:
            pass
    elif existing.strip():
        print(existing.strip(), file=sys.stderr)
    print(f"Resolve edge recovery manually and remove {sentinel} (and clear {lock_file}) before re-running deploy.", file=sys.stderr)
    sys.exit(1)

os.ftruncate(9, 0)
os.lseek(9, 0, os.SEEK_SET)
ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
os.write(9, f"pid={pid_str} started={ts} repo={repo_root}\n".encode("utf-8"))
os.fsync(9)
PY
  then
    exec 9>&-
    return 1
  fi
  DEPLOY_LOCK_OWNED=1
  export DALTON_DEPLOY_LOCK_HELD_FD=9
  export DALTON_DEPLOY_LOCK_FILE="$lock_file"
  export DALTON_DEPLOY_LOCK_OWNER_PID="$$"
  if ! _acquire_cutover_lock_for_deploy; then
    exec 9>&-
    DEPLOY_LOCK_OWNED=0
    unset DALTON_DEPLOY_LOCK_HELD_FD
    unset DALTON_DEPLOY_LOCK_OWNER_PID
    return 1
  fi
  return 0
}

_mark_rollback_failed_lock() {
  local pre_ff_sha="${1:-unknown}" reason="${2:-rollback_failed}"
  local lock_file="${DEPLOY_LOCK_FILE}" sentinel="" rollback_dir="" ts="" py="" payload="" write_err=0
  sentinel="${lock_file}.rollback-failed"
  rollback_dir="${FIRST_ROLLOUT_ROLLBACK_DIR:-$(_first_rollout_rollbacks_root)}"
  ts="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo unknown)"
  payload=$(printf 'state=rollback_failed\ntimestamp=%s\npid=%s\nrepo=%s\npre_ff=%s\nreason=%s\nrollback_dir=%s\n' \
    "$ts" "$$" "$REPO_ROOT" "$pre_ff_sha" "$reason" "$rollback_dir")
  # Persist rollback-failed state directly into the already-open lock FD 9 first (resilient
  # even if creating a new sentinel file fails), then also write the .rollback-failed sentinel.
  py=$(_resolve_deploy_python 2>/dev/null || true)
  if [ -n "$py" ]; then
    if ! "$py" - "$payload" <<'PY'
import os, sys
data = (sys.argv[1] + "\n").encode("utf-8")
os.ftruncate(9, 0)
os.lseek(9, 0, os.SEEK_SET)
os.write(9, data)
os.fsync(9)
PY
    then
      echo "ERROR: failed to persist rollback_failed state to lock fd 9 (${lock_file})" >&2
      write_err=1
    fi
  fi
  if ! mkdir -p "$(dirname "$sentinel")" 2>/dev/null || ! printf '%s\n' "$payload" > "$sentinel"; then
    echo "ERROR: failed to write rollback failure sentinel ${sentinel}; manual recovery required before unlocking ${lock_file}" >&2
    write_err=1
  fi
  return "$write_err"
}

_print_first_rollout_manual_recovery_steps() {
  local pre_ff_sha="${1:-unknown}" rollback_dir="" sentinel="" proj="" proj_flag=""
  rollback_dir="${FIRST_ROLLOUT_ROLLBACK_DIR:-$(_first_rollout_rollbacks_root)}"
  sentinel="${DEPLOY_LOCK_FILE}.rollback-failed"
  if [ -s "${rollback_dir}/project.name" ]; then
    proj=$(cat "${rollback_dir}/project.name" 2>/dev/null || true)
  fi
  [ -n "$proj" ] && proj_flag="-p ${proj} "
  echo "FIRST-ROLLOUT ROLLBACK FAILED — 保留故障锁 (${sentinel} 与 ${DEPLOY_LOCK_FILE}) 及已解析回退快照 (${rollback_dir}/resolved-compose.yml)，请按以下步骤人工恢复："
  echo "1. 检查 edge 容器状态与日志："
  echo "     docker ps -a --filter name=dalton-langalpha-edge-1"
  echo "     docker logs --tail 100 dalton-langalpha-edge-1"
  echo "2. 在部署检出根目录 (${REPO_ROOT}) 使用冻结的解析后快照把 edge 挂回 web/dist（web/dist 保持完整）："
  echo "     cd ${REPO_ROOT}"
  echo "     docker compose ${proj_flag}--project-directory ${REPO_ROOT} -f ${rollback_dir}/resolved-compose.yml up -d --no-deps --force-recreate edge"
  echo "3. 验证旧站点 HTTP 正常后，移除故障锁标记与锁文件再继续后续部署："
  echo "     curl -fsS -m3 http://127.0.0.1:${EDGE_PORT}/ >/dev/null && echo edge-ok"
  echo "     rm -f ${sentinel} ${DEPLOY_LOCK_FILE}"
}

_verify_inherited_deploy_lock() {
  local lock_file="${DEPLOY_LOCK_FILE}" py=""
  if [ "${DALTON_DEPLOY_LOCK_HELD_FD:-}" != "9" ] || [ -z "$lock_file" ]; then
    echo "ERROR: re-executed deploy missing inherited deploy lock (DALTON_DEPLOY_LOCK_HELD_FD=${DALTON_DEPLOY_LOCK_HELD_FD:-unset})" >&2
    return 1
  fi
  if [ -z "${DALTON_DEPLOY_LOCK_OWNER_PID:-}" ]; then
    echo "ERROR: re-executed deploy missing DALTON_DEPLOY_LOCK_OWNER_PID from parent script; aborting resume — please re-run deploy_main.sh directly." >&2
    return 1
  fi
  py=$(_resolve_deploy_python) || return 1
  "$py" - "$lock_file" "${DALTON_DEPLOY_LOCK_OWNER_PID}" <<'PY'
import os
import sys

lock_file, owner_raw = sys.argv[1:3]
try:
    owner_pid = int(owner_raw)
    os.kill(owner_pid, 0)
except Exception as exc:
    print(f"ERROR: inherited DALTON_DEPLOY_LOCK_OWNER_PID={owner_raw!r} invalid: {exc}; please re-run deploy_main.sh directly.", file=sys.stderr)
    sys.exit(1)
try:
    fd_st = os.fstat(9)
    path_st = os.stat(lock_file)
except OSError as exc:
    print(f"ERROR: inherited deploy lock fd 9 invalid for {lock_file}: {exc}", file=sys.stderr)
    sys.exit(1)
if (fd_st.st_dev, fd_st.st_ino) != (path_st.st_dev, path_st.st_ino):
    print(f"ERROR: inherited deploy lock fd 9 does not match {lock_file}", file=sys.stderr)
    sys.exit(1)
content = os.pread(9, 1024, 0).decode("utf-8", errors="replace")
if f"pid={owner_pid}" not in content:
    print(f"ERROR: inherited deploy lock fd 9 does not match DALTON_DEPLOY_LOCK_OWNER_PID={owner_pid}; please re-run deploy_main.sh directly.", file=sys.stderr)
    sys.exit(1)
PY
  local rc=$?
  if [ "$rc" -ne 0 ]; then
    return "$rc"
  fi
  if [ "${DALTON_OPS_LOCK_HELD_FD:-}" = "8" ] && _verify_inherited_cutover_lock_fd8 2>/dev/null; then
    return 0
  fi
  _acquire_cutover_lock_for_deploy || return 1
}

release_deploy_lock() {
  _release_cutover_lock_for_deploy || true
  if [ "${DEPLOY_LOCK_OWNED:-0}" = "1" ]; then
    exec 9>&-
    DEPLOY_LOCK_OWNED=0
    unset DALTON_DEPLOY_LOCK_HELD_FD
    unset DALTON_DEPLOY_LOCK_OWNER_PID
  fi
  return 0
}

_ensure_deploy_lock_held() {
  _ENSURED_LOCAL_LOCK=0
  if [ "${DEPLOY_LOCK_OWNED:-0}" = "1" ]; then
    return 0
  fi
  if [ "${DALTON_DEPLOY_LOCK_HELD_FD:-}" = "9" ] && _verify_inherited_deploy_lock 2>/dev/null; then
    return 0
  fi
  _acquire_deploy_lock || return 1
  _ENSURED_LOCAL_LOCK=1
  return 0
}

_file_sha256() {
  local f="${1:-}" out="" py=""
  [ -n "$f" ] && [ -f "$f" ] && [ -r "$f" ] || return 1
  if command -v shasum >/dev/null 2>&1; then
    out=$(shasum -a 256 "$f" 2>/dev/null) || return 1
    out="${out%%[[:space:]]*}"
    [ -n "$out" ] || return 1
    printf '%s' "$out"
    return 0
  elif command -v sha256sum >/dev/null 2>&1; then
    out=$(sha256sum "$f" 2>/dev/null) || return 1
    out="${out%%[[:space:]]*}"
    [ -n "$out" ] || return 1
    printf '%s' "$out"
    return 0
  fi
  py=$(_resolve_deploy_python) || return 1
  "$py" -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest(), end="")' "$f"
}

_write_deploy_reexec_state() {
  local state_file="${1:-}"
  [ -n "$state_file" ] || return 1
  {
    printf 'DEPLOY_RESUME_PROTOCOL=%s\n' "${DEPLOY_RESUME_PROTOCOL}"
    printf 'DEPLOY_FF_DONE=%s\n' "${DEPLOY_FF_DONE:-1}"
    printf 'PRE_FF=%s\n' "${PRE_FF:-}"
    printf 'TARGET=%s\n' "${TARGET:-}"
    printf 'PRE_FF_DALTON_REV=%s\n' "${PRE_FF_DALTON_REV:-}"
    printf 'PRE_FF_UPSTREAM_REV=%s\n' "${PRE_FF_UPSTREAM_REV:-}"
    printf 'PRE_FF_FINANCE_REV=%s\n' "${PRE_FF_FINANCE_REV:-}"
    printf 'DEPLOY_TARGET_HEADS=%s\n' "${DEPLOY_TARGET_HEADS:-}"
    printf 'DEPLOY_BACKUP_STATUS=%s\n' "${DEPLOY_BACKUP_STATUS:-}"
    if [ -n "${DEPLOY_BACKUP_KIND:-}" ]; then
      printf 'DEPLOY_BACKUP_KIND=%s\n' "${DEPLOY_BACKUP_KIND}"
    fi
    if [ -n "${DEPLOY_BACKUP_ID:-}" ]; then
      printf 'DEPLOY_BACKUP_ID=%s\n' "${DEPLOY_BACKUP_ID}"
    fi
    if [ -n "${DEPLOY_BACKUP_PATH:-}" ]; then
      printf 'DEPLOY_BACKUP_PATH=%s\n' "${DEPLOY_BACKUP_PATH}"
    fi
    printf 'HAD_PREEXISTING_GATEWAY_PENDING=%s\n' "${HAD_PREEXISTING_GATEWAY_PENDING:-0}"
    printf 'PREV_DEPLOYED_GATEWAY_TREE=%s\n' "${PREV_DEPLOYED_GATEWAY_TREE:-}"
    printf 'TARGET_GATEWAY_TREE=%s\n' "${TARGET_GATEWAY_TREE:-}"
    printf 'PRE_FF_GATEWAY_TREE=%s\n' "${PRE_FF_GATEWAY_TREE:-}"
    printf 'DEPLOY_GATEWAY=%s\n' "${DEPLOY_GATEWAY:-0}"
    if [ "${REMOTE_BUILD_DONE:-0}" = "1" ]; then
      printf 'REMOTE_BUILD_DONE=1\n'
      printf 'NEW_FRONTEND_RELEASE_ID=%s\n' "${NEW_FRONTEND_RELEASE_ID:-}"
      printf 'ACTIVE_FRONTEND_RELEASE_DIR=%s\n' "${ACTIVE_FRONTEND_RELEASE_DIR:-}"
      printf 'ACTIVE_GATEWAY_STAGING_DIR=%s\n' "${ACTIVE_GATEWAY_STAGING_DIR:-}"
      printf 'STAGED_GATEWAY_RELEASE_ID=%s\n' "${STAGED_GATEWAY_RELEASE_ID:-}"
    fi
  } > "$state_file"
}

_load_deploy_reexec_state() {
  local state_file="${1:-}" line="" key="" val="" state_proto=""
  if [ -z "$state_file" ] || [ ! -f "$state_file" ] || [ ! -r "$state_file" ]; then
    echo "ERROR: re-exec state file missing or unreadable: ${state_file:-unset}" >&2
    return 1
  fi
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    [ -n "$line" ] || continue
    case "$line" in
      *=*) ;;
      *)
        echo "ERROR: malformed line in re-exec state file: ${line}" >&2
        return 1
        ;;
    esac
    key="${line%%=*}"
    val="${line#*=}"
    case "$key" in
      DEPLOY_RESUME_PROTOCOL) state_proto="$val" ;;
      DEPLOY_FF_DONE) DEPLOY_FF_DONE="$val" ;;
      PRE_FF) PRE_FF="$val" ;;
      TARGET) TARGET="$val" ;;
      PRE_FF_DALTON_REV) PRE_FF_DALTON_REV="$val" ;;
      PRE_FF_UPSTREAM_REV) PRE_FF_UPSTREAM_REV="$val" ;;
      PRE_FF_FINANCE_REV) PRE_FF_FINANCE_REV="$val" ;;
      DEPLOY_TARGET_HEADS) DEPLOY_TARGET_HEADS="$val" ;;
      DEPLOY_BACKUP_STATUS) DEPLOY_BACKUP_STATUS="$val" ;;
      DEPLOY_BACKUP_KIND) DEPLOY_BACKUP_KIND="$val" ;;
      DEPLOY_BACKUP_ID) DEPLOY_BACKUP_ID="$val" ;;
      DEPLOY_BACKUP_PATH) DEPLOY_BACKUP_PATH="$val" ;;
      HAD_PREEXISTING_GATEWAY_PENDING) HAD_PREEXISTING_GATEWAY_PENDING="$val" ;;
      PREV_DEPLOYED_GATEWAY_TREE) PREV_DEPLOYED_GATEWAY_TREE="$val" ;;
      TARGET_GATEWAY_TREE) TARGET_GATEWAY_TREE="$val" ;;
      PRE_FF_GATEWAY_TREE) PRE_FF_GATEWAY_TREE="$val" ;;
      DEPLOY_GATEWAY) DEPLOY_GATEWAY="$val" ;;
      REMOTE_BUILD_DONE) REMOTE_BUILD_DONE="$val" ;;
      NEW_FRONTEND_RELEASE_ID) NEW_FRONTEND_RELEASE_ID="$val" ;;
      ACTIVE_FRONTEND_RELEASE_DIR) ACTIVE_FRONTEND_RELEASE_DIR="$val" ;;
      ACTIVE_GATEWAY_STAGING_DIR) ACTIVE_GATEWAY_STAGING_DIR="$val" ;;
      STAGED_GATEWAY_RELEASE_ID) STAGED_GATEWAY_RELEASE_ID="$val" ;;
      *)
        echo "ERROR: unknown key in re-exec state file: ${key}" >&2
        return 1
        ;;
    esac
  done < "$state_file"
  if [ "$state_proto" != "$DEPLOY_RESUME_PROTOCOL" ]; then
    echo "ERROR: re-exec state protocol '${state_proto:-missing}' does not match expected '${DEPLOY_RESUME_PROTOCOL}'" >&2
    return 1
  fi
  if [ "${DEPLOY_FF_DONE:-0}" != "1" ] || [ -z "${PRE_FF:-}" ] || [ -z "${TARGET:-}" ] || [ -z "${DEPLOY_TARGET_HEADS:-}" ]; then
    echo "ERROR: incomplete re-exec state file ${state_file} (ff_done=${DEPLOY_FF_DONE:-0}, pre_ff=${PRE_FF:-}, target=${TARGET:-})" >&2
    return 1
  fi
  return 0
}

validate_deploy_resume_handshake() {
  local state_file="${1:-}"
  if [ -z "$state_file" ]; then
    echo "ERROR: --validate-resume requires a state file path" >&2
    return 2
  fi
  shift
  if [ "${1:-}" = "--" ]; then
    shift
  fi
  _load_deploy_reexec_state "$state_file" || return 1
  parse_deploy_args "$@" || return $?
  return 0
}

# Returns: 0 = changed (re-exec needed), 1 = unchanged (no re-exec), 2 = hash read error.
_deploy_scripts_changed_in_target() {
  local running_deploy_sha="${1:-}" wait_idle_in_script_dir="${2:-0}" running_wait_idle_sha="${3:-}"
  local repo_deploy="${REPO_ROOT}/scripts/dalton/ops/prod/deploy_main.sh"
  local repo_wait_idle="${REPO_ROOT}/scripts/dalton/ops/prod/wait_backend_idle.sh"
  local target_deploy_sha="" target_wait_idle_sha=""
  [ -f "$repo_deploy" ] || return 1
  if [ -z "$running_deploy_sha" ]; then
    echo "ERROR: missing startup sha256 for running deploy_main.sh" >&2
    return 2
  fi
  if ! target_deploy_sha=$(_file_sha256 "$repo_deploy"); then
    echo "ERROR: failed to compute sha256 for ${repo_deploy}" >&2
    return 2
  fi
  if [ "$running_deploy_sha" != "$target_deploy_sha" ]; then
    return 0
  fi
  if [ "$wait_idle_in_script_dir" = "1" ] && [ -f "$repo_wait_idle" ]; then
    if [ -z "$running_wait_idle_sha" ]; then
      echo "ERROR: missing startup sha256 for running wait_backend_idle.sh" >&2
      return 2
    fi
    if ! target_wait_idle_sha=$(_file_sha256 "$repo_wait_idle"); then
      echo "ERROR: failed to compute sha256 for ${repo_wait_idle}" >&2
      return 2
    fi
    if [ "$running_wait_idle_sha" != "$target_wait_idle_sha" ]; then
      return 0
    fi
  elif [ "$WAIT_IDLE_SCRIPT" = "${SCRIPT_DIR}/wait_backend_idle.sh" ] && [ ! -f "$WAIT_IDLE_SCRIPT" ] && [ -f "$repo_wait_idle" ]; then
    return 0
  fi
  return 1
}

_load_backend_busy_threads_sql() {
  local sql_file="" candidate=""
  for candidate in \
    "${DALTON_BACKEND_BUSY_THREADS_SQL:-}" \
    "${SCRIPT_DIR}/backend_busy_threads.sql" \
    "${REPO_ROOT}/scripts/dalton/ops/prod/backend_busy_threads.sql" \
    "$(dirname "$WAIT_IDLE_SCRIPT")/backend_busy_threads.sql"; do
    if [ -n "$candidate" ] && [ -f "$candidate" ]; then
      sql_file="$candidate"
      break
    fi
  done
  if [ -z "$sql_file" ]; then
    echo "ERROR: backend_busy_threads.sql not found" >&2
    return 1
  fi
  tr '\n' ' ' < "$sql_file" | sed 's/  */ /g; s/^ //; s/ $//'
}

_pre_restart_busy_sql() {
  local busy_threads_sql=""
  busy_threads_sql="$(_load_backend_busy_threads_sql)" || return 1
  printf "SELECT (%s) + (SELECT count(*) FROM subagent_runs WHERE status='in_progress')" "$busy_threads_sql"
}

_pre_restart_busy() {
  local total_sql=""
  total_sql="$(_pre_restart_busy_sql)" || return 0
  [ "$(docker exec "${WAIT_BACKEND_IDLE_POSTGRES_CONTAINER:-dalton-langalpha-postgres-1}" psql -U postgres -d postgres -Atc "$total_sql")" != "0" ]
}

_sanitize_drain_token() {
  local val="${1:-}" fallback="${2:-}"
  if [[ "$val" =~ ^[A-Za-z0-9_.:-]+$ ]]; then
    printf '%s' "$val"
  else
    printf '%s' "$fallback"
  fi
}

_monotonic_now_s() {
  local py=""
  if py=$(_resolve_deploy_python 2>/dev/null); then
    "$py" -B -c 'import time; print(int(time.monotonic()))' 2>/dev/null && return 0
  fi
  date +%s
}

_run_cmd_bounded_timeout() {
  local secs="${1:-15}" py=""
  shift
  if ! [[ "$secs" =~ ^[1-9][0-9]*$ ]]; then
    secs=15
  fi
  if py=$(_resolve_deploy_python 2>/dev/null); then
    "$py" -B -c '
import os
import signal
import subprocess
import sys

timeout_s = float(sys.argv[1])
cmd = sys.argv[2:]
proc = subprocess.Popen(cmd, start_new_session=True)

def _kill_pg() -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except Exception:
            pass

def _on_sig(signum, _frame) -> None:
    _kill_pg()
    sys.exit(128 + signum)

signal.signal(signal.SIGTERM, _on_sig)
signal.signal(signal.SIGINT, _on_sig)
try:
    sys.exit(proc.wait(timeout=timeout_s))
except subprocess.TimeoutExpired:
    _kill_pg()
    sys.exit(124)
' "$secs" "$@"
    return $?
  fi
  if command -v timeout >/dev/null 2>&1; then
    timeout "$secs" "$@"
    return $?
  fi
  "$@"
}

_backend_drain_cmd() {
  docker exec "${BACKEND_CONTAINER:-dalton-langalpha-backend-1}" /app/.venv/bin/python -m src.server.ops.drain "$@"
}

_backend_drain_cmd_timeout() {
  local secs="${1:-15}"
  shift
  _run_cmd_bounded_timeout "$secs" docker exec "${BACKEND_CONTAINER:-dalton-langalpha-backend-1}" /app/.venv/bin/python -m src.server.ops.drain "$@"
}

_stop_backend_drain_via_postgres() {
  local target="$1" drain_id="$2" timeout_s="${3:-10}"
  local safe_target="" safe_id="" where_clause="" sql="" out="" rc=0
  safe_target=$(_sanitize_drain_token "$target" "default")
  safe_id=$(_sanitize_drain_token "$drain_id" "")
  where_clause="target = '${safe_target}' AND draining = TRUE"
  if [ -n "$safe_id" ]; then
    where_clause="${where_clause} AND (drain_id IS NULL OR drain_id = '${safe_id}')"
  fi
  sql="BEGIN; SET LOCAL statement_timeout = '8000'; SET LOCAL lock_timeout = '5000'; SELECT pg_advisory_xact_lock(hashtext('dalton_backend_drain:${safe_target}')); UPDATE dalton_backend_drain SET draining = FALSE, drain_id = NULL, phase = 'draining', started_at = NULL, deadline_at = NULL, lease_expires_at = NULL, heartbeat_at = NULL, heartbeat_ttl_seconds = NULL, initiator = NULL, reason = NULL, updated_at = NOW() WHERE ${where_clause}; COMMIT; SELECT 'DALTON_DRAIN_STOPPED';"
  set +e
  out=$(_run_cmd_bounded_timeout "$timeout_s" docker exec "${WAIT_BACKEND_IDLE_POSTGRES_CONTAINER:-dalton-langalpha-postgres-1}" psql -U postgres -d postgres -v ON_ERROR_STOP=1 -Atc "$sql" 2>&1)
  rc=$?
  set -e
  if [ "$rc" -eq 0 ] && grep -qx 'DALTON_DRAIN_STOPPED' <<<"$out"; then
    return 0
  fi
  if grep -qiE 'relation "dalton_backend_drain" does not exist|42P01' <<<"$out"; then
    return 0
  fi
  printf '%s' "$out"
  return 1
}

_drain_id_is_active_in_postgres() {
  local target="$1" drain_id="$2" timeout_s="${3:-5}"
  local safe_target="" safe_id="" sql="" out="" rc=0
  safe_target=$(_sanitize_drain_token "$target" "default")
  safe_id=$(_sanitize_drain_token "$drain_id" "")
  [ -n "$safe_id" ] || return 1
  sql="SET statement_timeout = '3000'; SELECT 'DALTON_DRAIN_ACTIVE' FROM dalton_backend_drain WHERE target = '${safe_target}' AND draining = TRUE AND drain_id = '${safe_id}' LIMIT 1;"
  set +e
  out=$(_run_cmd_bounded_timeout "$timeout_s" docker exec "${WAIT_BACKEND_IDLE_POSTGRES_CONTAINER:-dalton-langalpha-postgres-1}" psql -U postgres -d postgres -v ON_ERROR_STOP=1 -Atc "$sql" 2>/dev/null)
  rc=$?
  set -e
  [ "$rc" -eq 0 ] && grep -qx 'DALTON_DRAIN_ACTIVE' <<<"$out"
}

_mark_backend_drain_restarting() {
  if [ "${BACKEND_DRAIN_STARTED:-0}" != "1" ]; then
    return 0
  fi
  local deadline_mono="${1:-}" now_mono=0 rem=0 pg_t=4 cli_t=4
  local target="" safe_id="" where_clause="" sql="" out="" rc=0
  if [ -n "$deadline_mono" ]; then
    now_mono=$(_monotonic_now_s)
    rem=$(( deadline_mono - now_mono ))
    if [ "$rem" -gt 0 ] && [ "$rem" -lt "$pg_t" ]; then
      pg_t="$rem"
    fi
  fi
  target=$(_sanitize_drain_token "${DRAIN_TARGET:-default}" "default")
  safe_id=$(_sanitize_drain_token "${BACKEND_DRAIN_ID:-}" "")
  where_clause="target = '${target}' AND draining = TRUE"
  if [ -n "$safe_id" ]; then
    where_clause="${where_clause} AND (drain_id IS NULL OR drain_id = '${safe_id}')"
  fi
  sql="BEGIN; SET LOCAL statement_timeout = '3000'; SET LOCAL lock_timeout = '2000'; SELECT pg_advisory_xact_lock(hashtext('dalton_backend_drain:${target}')); UPDATE dalton_backend_drain SET phase = 'restarting', heartbeat_at = NOW(), updated_at = NOW() WHERE ${where_clause}; COMMIT; SELECT 'DALTON_DRAIN_RESTARTING';"
  set +e
  out=$(_run_cmd_bounded_timeout "$pg_t" docker exec "${WAIT_BACKEND_IDLE_POSTGRES_CONTAINER:-dalton-langalpha-postgres-1}" psql -U postgres -d postgres -v ON_ERROR_STOP=1 -Atc "$sql" 2>&1)
  rc=$?
  set -e
  if [ "$rc" -eq 0 ] && grep -qx 'DALTON_DRAIN_RESTARTING' <<<"$out"; then
    return 0
  fi
  if [ -n "$deadline_mono" ]; then
    now_mono=$(_monotonic_now_s)
    rem=$(( deadline_mono - now_mono ))
    if [ "$rem" -gt 0 ] && [ "$rem" -lt "$cli_t" ]; then
      cli_t="$rem"
    fi
  fi
  local cli_inner_t=$(( cli_t > 1 ? cli_t - 1 : 1 ))
  local -a cli_args=(mark-restarting --target "$target" --timeout-seconds "$cli_inner_t")
  if [ -n "$safe_id" ]; then
    cli_args+=(--drain-id "$safe_id")
  fi
  set +e
  out=$(_backend_drain_cmd_timeout "$cli_t" "${cli_args[@]}" 2>&1)
  rc=$?
  set -e
  if [ "$rc" -ne 0 ] && [ "$rc" -ne 3 ]; then
    echo "WARN: failed to mark backend drain phase=restarting (exit=${rc}): ${out}" >&2
  fi
  return 0
}

_stop_backend_drain() {
  local target="" safe_id="" attempt=1 pg_out="" pg_rc=0 stop_out="" stop_rc=0
  target=$(_sanitize_drain_token "${DRAIN_TARGET:-default}" "default")
  safe_id=$(_sanitize_drain_token "${BACKEND_DRAIN_ID:-}" "")
  local -a cli_args=(stop --target "$target" --timeout-seconds 8)
  if [ -n "$safe_id" ]; then
    cli_args+=(--drain-id "$safe_id")
  fi

  while [ "$attempt" -le 3 ]; do
    pg_rc=0
    pg_out=$(_stop_backend_drain_via_postgres "$target" "$safe_id" 10) || pg_rc=$?
    if [ "$pg_rc" -eq 0 ]; then
      BACKEND_DRAIN_STARTED=0
      echo "$(date '+%T') backend drain stopped (target=${target}, drain_id=${safe_id:-none}, via=postgres)"
      return 0
    fi
    stop_rc=0
    set +e
    stop_out=$(_backend_drain_cmd_timeout 10 "${cli_args[@]}" 2>&1)
    stop_rc=$?
    set -e
    if [ "$stop_rc" -eq 0 ] && grep -q '"draining"' <<<"$stop_out"; then
      BACKEND_DRAIN_STARTED=0
      echo "$(date '+%T') backend drain stopped (target=${target}, drain_id=${safe_id:-none}, via=backend_cli)"
      return 0
    fi
    if [ "$stop_rc" -eq 3 ]; then
      BACKEND_DRAIN_STARTED=0
      return 0
    fi
    echo "WARN: backend drain stop attempt ${attempt}/3 failed (pg_rc=${pg_rc}: ${pg_out:-none}; cli_rc=${stop_rc}: ${stop_out:-none})" >&2
    if [ "$attempt" -lt 3 ]; then
      sleep 1
    fi
    attempt=$(( attempt + 1 ))
  done
  echo "ERROR: failed to clear backend drain mode after 3 attempts (target=${target}, drain_id=${safe_id:-none}); clear manually with: docker exec ${WAIT_BACKEND_IDLE_POSTGRES_CONTAINER:-dalton-langalpha-postgres-1} psql -U postgres -d postgres -c \"UPDATE dalton_backend_drain SET draining = FALSE, drain_id = NULL, phase = 'draining', updated_at = NOW() WHERE target = '${target}';\"" >&2
  return 1
}

_on_deploy_exit() {
  local rc=$?
  if [ -n "${ACTIVE_REEXEC_CHILD_PID:-}" ]; then
    return "$rc"
  fi
  if [ "${BACKEND_DRAIN_STARTED:-0}" = "1" ]; then
    _stop_backend_drain || true
  fi
  return "$rc"
}

_parse_backend_drain_status_stdin() {
  local py=""
  py=$(_resolve_deploy_python) || return 1
  "$py" -B -c '
import json
import sys

raw = sys.stdin.read().strip()
if not raw:
    sys.exit(1)
try:
    data = json.loads(raw)
except Exception:
    sys.exit(1)
if not isinstance(data, dict):
    sys.exit(1)
required = (
    "in_progress_conversations",
    "in_progress_subagents",
    "running_automations",
    "pending_automations",
)
if not all(k in data for k in required):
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

def clean(val) -> str:
    return str(val if val is not None else "").replace("|", "/").replace("\n", " ").replace("\r", " ").strip()

for item in data.get("in_progress_items") or []:
    if not isinstance(item, dict):
        continue
    kind = clean(item.get("kind") or "work")
    status = clean(item.get("status") or "")
    if kind == "automation" and status:
        kind = f"{kind}:{status}"
    user = clean(item.get("user") or "unknown")
    title = clean(item.get("title") or "(untitled)")
    started = clean(item.get("started_at") or "unknown")
    print(f"ITEM|{kind}|{user}|{title}|{started}")
'
}

_fallback_readonly_drain_wait() {
  local deadline_mono="$1" poll_s="$2" deadline_min="$3"
  local busy_threads_sql="" sql="" out="" rc=0 line=""
  local now_mono=0 wall_rem=0 cmd_timeout=15 sleep_s=0
  local last_counts="unknown" last_items="" cur_items="" counts_line=""
  local _tag="" conv="0" sub="0" claimed="0" running="0" outbox_n="0" total="0"
  if ! busy_threads_sql="$(_load_backend_busy_threads_sql 2>/dev/null)"; then
    busy_threads_sql="SELECT 0"
  fi
  sql="SET statement_timeout = '8000'; SELECT 'COUNTS|' || (${busy_threads_sql}) || '|' || (SELECT count(*) FROM subagent_runs WHERE status='in_progress') || '|' || (SELECT count(*) FROM automation_executions WHERE status='pending') || '|' || (SELECT count(*) FROM automation_executions WHERE status='running') || '|' || (SELECT count(*) FROM hook_outbox WHERE hook_type IN ('wakeup','market_target') AND status='claimed' AND lease_expires_at > NOW()) UNION ALL SELECT 'ITEM|conversation|' || replace(COALESCE(NULLIF(u.name,''),NULLIF(u.email,''),ct.user_id,w.user_id,'unknown'),'|','/') || '|' || replace(COALESCE(NULLIF(ct.title,''),'(untitled)'),'|','/') || '|' || COALESCE(to_char(ct.updated_at AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),'unknown') FROM conversation_threads ct LEFT JOIN workspaces w ON w.workspace_id = ct.workspace_id LEFT JOIN users u ON u.user_id = COALESCE(ct.user_id, w.user_id) WHERE ct.current_status = 'in_progress' UNION ALL SELECT 'ITEM|subagent|' || replace(COALESCE(NULLIF(u.name,''),NULLIF(u.email,''),ct.user_id,w.user_id,'unknown'),'|','/') || '|' || replace(COALESCE(NULLIF(st.description,''),NULLIF(ct.title,''),sr.task_id),'|','/') || '|' || COALESCE(to_char(sr.started_at AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),'unknown') FROM subagent_runs sr LEFT JOIN subagent_tasks st ON st.thread_id = sr.thread_id AND st.task_id = sr.task_id LEFT JOIN conversation_threads ct ON ct.conversation_thread_id = sr.thread_id LEFT JOIN workspaces w ON w.workspace_id = ct.workspace_id LEFT JOIN users u ON u.user_id = COALESCE(ct.user_id, w.user_id) WHERE sr.status = 'in_progress' UNION ALL SELECT 'ITEM|automation:' || ae.status || '|' || replace(COALESCE(NULLIF(u.name,''),NULLIF(u.email,''),a.user_id,'unknown'),'|','/') || '|' || replace(COALESCE(NULLIF(a.name,''),ae.automation_id::text),'|','/') || '|' || COALESCE(to_char(COALESCE(ae.started_at,ae.created_at) AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),'unknown') FROM automation_executions ae JOIN automations a ON a.automation_id = ae.automation_id LEFT JOIN users u ON u.user_id = a.user_id WHERE ae.status IN ('pending','running') UNION ALL SELECT 'ITEM|outbox:' || COALESCE(o.hook_type,'notification') || '|' || replace(COALESCE(NULLIF(u.name,''),NULLIF(u.email,''),ct.user_id,w.user_id,o.payload->>'user_id','unknown'),'|','/') || '|' || replace(COALESCE(NULLIF(ct.title,''),o.hook_type,'(untitled)'),'|','/') || '|' || COALESCE(to_char(o.created_at AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),'unknown') FROM hook_outbox o LEFT JOIN conversation_threads ct ON ct.conversation_thread_id = o.conversation_thread_id LEFT JOIN workspaces w ON w.workspace_id = ct.workspace_id LEFT JOIN users u ON u.user_id = COALESCE(ct.user_id, w.user_id) WHERE o.hook_type IN ('wakeup','market_target') AND o.status = 'claimed' AND o.lease_expires_at > NOW();"

  while :; do
    now_mono=$(_monotonic_now_s)
    wall_rem=$(( deadline_mono - now_mono ))
    if [ "$wall_rem" -le 0 ]; then
      echo "$(date '+%T') backend drain deadline reached (${deadline_min}m, fallback readonly mode) with work remaining (${last_counts}); proceeding with restart"
      _print_interrupted_work_items "$last_items"
      return 0
    fi
    cmd_timeout=15
    if [ "$wall_rem" -lt "$cmd_timeout" ]; then
      cmd_timeout="$wall_rem"
    fi
    set +e
    out=$(_run_cmd_bounded_timeout "$cmd_timeout" docker exec "${WAIT_BACKEND_IDLE_POSTGRES_CONTAINER:-dalton-langalpha-postgres-1}" psql -U postgres -d postgres -v ON_ERROR_STOP=1 -At -c "$sql" 2>/dev/null)
    rc=$?
    set -e
    counts_line=""
    cur_items=""
    if [ "$rc" -eq 0 ] && [ -n "$out" ]; then
      while IFS= read -r line; do
        case "$line" in
          COUNTS\|*) counts_line="$line" ;;
          ITEM\|*) cur_items="${cur_items:+${cur_items}$'\n'}${line}" ;;
        esac
      done <<<"$out"
      if [ -n "$counts_line" ] && [[ "$counts_line" =~ ^COUNTS\|[0-9]+\|[0-9]+\|[0-9]+\|[0-9]+\|[0-9]+$ ]]; then
        IFS='|' read -r _tag conv sub claimed running outbox_n <<<"$counts_line"
        total=$(( conv + sub + claimed + running + outbox_n ))
        last_counts="conversations=${conv}, subagents=${sub}, claimed_automations=${claimed}, running_automations=${running}, outbox_notifications=${outbox_n}"
        last_items="$cur_items"
        if [ "$total" -eq 0 ]; then
          echo "$(date '+%T') backend fallback idle (${last_counts}); proceeding with restart"
          return 0
        fi
      else
        local last_raw=""
        last_raw=$(printf '%s\n' "$out" | tail -1)
        if [[ "$last_raw" =~ ^[0-9]+\|[0-9]+\|[0-9]+\|[0-9]+$ ]]; then
          IFS='|' read -r conv sub claimed running <<<"$last_raw"
          total=$(( conv + sub + claimed + running ))
          last_counts="conversations=${conv}, subagents=${sub}, claimed_automations=${claimed}, running_automations=${running}"
          last_items="$cur_items"
          if [ "$total" -eq 0 ]; then
            echo "$(date '+%T') backend fallback idle (${last_counts}); proceeding with restart"
            return 0
          fi
        elif [[ "$last_raw" =~ ^[0-9]+$ ]]; then
          total="$last_raw"
          last_counts="busy_total=${total}"
          last_items="$cur_items"
          if [ "$total" -eq 0 ]; then
            echo "$(date '+%T') backend fallback idle (${last_counts}); proceeding with restart"
            return 0
          fi
        else
          echo "WARN: backend fallback readonly idle query returned invalid output; treating as busy until deadline" >&2
        fi
      fi
    else
      echo "WARN: backend fallback readonly idle query failed (rc=${rc}); treating as busy until deadline" >&2
    fi

    now_mono=$(_monotonic_now_s)
    wall_rem=$(( deadline_mono - now_mono ))
    if [ "$wall_rem" -le 0 ]; then
      echo "$(date '+%T') backend drain deadline reached (${deadline_min}m, fallback readonly mode) with work remaining (${last_counts}); proceeding with restart"
      _print_interrupted_work_items "$last_items"
      return 0
    fi

    echo "$(date '+%T') backend fallback waiting for idle: ${last_counts} (remaining=${wall_rem}s)"
    sleep_s="$poll_s"
    if [ "$sleep_s" -gt "$wall_rem" ]; then
      sleep_s="$wall_rem"
    fi
    if [ "$sleep_s" -gt 0 ]; then
      sleep "$sleep_s" &
      ACTIVE_SLEEP_PID=$!
      wait "$ACTIVE_SLEEP_PID" 2>/dev/null || true
      ACTIVE_SLEEP_PID=""
    fi
  done
}

_print_interrupted_work_items() {
  local item_lines="${1:-}" line="" _tag="" _ikind="" _iuser="" _ititle="" _istart=""
  [ -n "$item_lines" ] || return 0
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    IFS='|' read -r _tag _ikind _iuser _ititle _istart <<<"$line"
    echo "  interrupted [${_ikind}] user=${_iuser} title=${_ititle} started_at=${_istart}"
  done <<<"$item_lines"
}

# Wait while work that a restart would cut short is still running, so it can
# finish first. Read-only. ``$2`` returns one ``WAIT|<label>|<detail>`` line per
# item to wait on; only that detail (counts, minutes, short ids, never titles or
# user text) is printed. Returns when nothing is left, at the
# LONG_TASK_WAIT_MAX_MIN cap (one monotonic deadline bounds every query and
# sleep), or when the query fails; the deploy then goes on as usual.
_wait_for_running_work() {
  local what="$1" sql="$2"
  local max_min="${LONG_TASK_WAIT_MAX_MIN:-60}" poll_s="${DRAIN_POLL_S:-30}"
  local out="" rc=0 line="" n=0 detail="" rem=0 deadline_mono=0 step=0
  local _tag="" _item=""
  if [[ "$max_min" =~ ^[0-9]+$ ]]; then max_min=$(( 10#$max_min )); else max_min=60; fi
  if [[ "$poll_s" =~ ^[0-9]+$ ]] && [ "$(( 10#$poll_s ))" -gt 0 ]; then poll_s=$(( 10#$poll_s )); else poll_s=30; fi
  deadline_mono=$(( $(_monotonic_now_s) + max_min * 60 ))
  while :; do
    rem=$(( deadline_mono - $(_monotonic_now_s) ))
    if [ "$rem" -le 0 ]; then
      echo "$(date '+%T') ${what} wait reached ${max_min}m${detail:+ with ${n} still running (${detail})}; proceeding"
      return 0
    fi
    step=15
    [ "$rem" -lt "$step" ] && step="$rem"
    set +e
    out=$(_run_cmd_bounded_timeout "$step" docker exec "${WAIT_BACKEND_IDLE_POSTGRES_CONTAINER:-dalton-langalpha-postgres-1}" psql -U postgres -d postgres -v ON_ERROR_STOP=1 -At -c "$sql" 2>/dev/null)
    rc=$?
    set -e
    if [ "$rc" -ne 0 ]; then
      echo "WARN: ${what} check failed (rc=${rc}); proceeding" >&2
      return 0
    fi
    n=0
    detail=""
    while IFS= read -r line; do
      case "$line" in
        WAIT\|*)
          IFS='|' read -r _tag _item <<<"$line"
          n=$(( n + 1 ))
          detail="${detail:+${detail}, }${_item}"
          ;;
      esac
    done <<<"$out"
    if [ "$n" -eq 0 ]; then
      return 0
    fi
    rem=$(( deadline_mono - $(_monotonic_now_s) ))
    [ "$rem" -le 0 ] && continue
    echo "$(date '+%T') waiting for ${n} ${what} to finish: ${detail} (remaining=${rem}s; --no-wait-long-tasks skips)"
    step="$poll_s"
    [ "$rem" -lt "$step" ] && step="$rem"
    sleep "$step" &
    ACTIVE_SLEEP_PID=$!
    wait "$ACTIVE_SLEEP_PID" 2>/dev/null || true
    ACTIVE_SLEEP_PID=""
  done
}

# Before the backend drain: conversations whose current work started more than
# LONG_TASK_MIN minutes ago and still have subagents running. Only subagent runs
# started within the last 3 hours count, so an in_progress row left behind by a
# dead process does not hold every deploy.
_wait_long_tasks_before_drain() {
  local long_min="${LONG_TASK_MIN:-30}"
  if [[ "$long_min" =~ ^[0-9]+$ ]] && [ "$(( 10#$long_min ))" -gt 0 ]; then long_min=$(( 10#$long_min )); else long_min=30; fi
  _wait_for_running_work "long-running conversation(s)" "SET statement_timeout = '8000'; SELECT 'WAIT|' || left(sr.thread_id::text, 8) || ' ' || floor(EXTRACT(EPOCH FROM NOW() - min(cr.created_at)) / 60)::int || 'm subagents=' || count(*) FROM subagent_runs sr JOIN conversation_responses cr ON cr.conversation_response_id = sr.parent_run_id WHERE sr.status = 'in_progress' AND sr.started_at > NOW() - INTERVAL '3 hours' GROUP BY sr.thread_id HAVING min(cr.created_at) < NOW() - make_interval(mins => ${long_min}) ORDER BY min(cr.created_at);"
}

# Before research-host / bridge restarts: scheduled automation runs in progress,
# whose data calls go through those hosts. Only runs whose executor still
# heartbeats (every 60s) count, so a row left by a dead process does not wait.
_wait_running_automations_before_host_restart() {
  _wait_for_running_work "running automation(s)" "SET statement_timeout = '8000'; SELECT 'WAIT|' || left(automation_execution_id::text, 8) || ' ' || floor(EXTRACT(EPOCH FROM NOW() - COALESCE(started_at, created_at)) / 60)::int || 'm' FROM automation_executions WHERE status = 'running' AND heartbeat_at > NOW() - INTERVAL '5 minutes' ORDER BY COALESCE(started_at, created_at);"
}

_drain_backend_before_restart() {
  local backend_container="${BACKEND_CONTAINER:-dalton-langalpha-backend-1}"
  local probe_out="" probe_rc=1 probe_attempt=1
  while [ "$probe_attempt" -le 3 ]; do
    probe_rc=0
    set +e
    probe_out=$(_run_cmd_bounded_timeout 10 docker inspect -f '{{.State.Running}}' "$backend_container" 2>&1)
    probe_rc=$?
    set -e
    probe_out="${probe_out%$'\r'}"
    if [ "$probe_rc" -eq 0 ]; then
      if [ "$probe_out" = "false" ]; then
        echo "$(date '+%T') backend container ${backend_container} is not running; skipping drain and proceeding with start/recreate"
        return 0
      fi
      break
    fi
    case "$probe_out" in
      *"No such object"*|*"No such container"*|*"no such object"*|*"no such container"*)
        echo "$(date '+%T') backend container ${backend_container} does not exist; skipping drain and proceeding with start/recreate"
        return 0
        ;;
    esac
    echo "WARN: failed to query backend container state before drain (attempt ${probe_attempt}/3, exit=${probe_rc}): ${probe_out}" >&2
    if [ "$probe_attempt" -lt 3 ]; then
      sleep 1
    fi
    probe_attempt=$(( probe_attempt + 1 ))
  done
  if [ "$probe_rc" -ne 0 ]; then
    echo "ERROR: could not confirm whether backend container ${backend_container} is running after 3 attempts (last exit=${probe_rc}); aborting before restart" >&2
    return 1
  fi

  local deadline_min="${DRAIN_DEADLINE_MIN:-15}"
  local poll_s="${DRAIN_POLL_S:-30}"
  local target="" start_out="" start_rc=0 status_out="" status_rc=0 parsed="" parse_rc=0
  local summary_line="" item_lines="" last_summary="" last_items="" line=""
  local _tag="" idle="0" expired="0" draining="0" rem="-1"
  local conv="0" sub="0" claimed_auto="0" run_auto="0" due_auto="0" parked_auto="0" pend_auto="0" outbox_notif="0"
  local start_mono=0 now_mono=0 deadline_mono=0 wall_rem=0 sleep_s=0 display_rem=0 cmd_timeout=15
  local hb_ttl=120 start_attempt=1 start_ok=0 marked_restarting=0 before_mark=0 mark_elapsed=0
  local reason="deploy ${TARGET:0:12}"
  if ! [[ "$deadline_min" =~ ^[1-9][0-9]*$ ]]; then
    echo "WARN: invalid DALTON_DRAIN_DEADLINE_MIN='${deadline_min}'; falling back to 15m" >&2
    deadline_min=15
  fi
  if ! [[ "$poll_s" =~ ^[1-9][0-9]*$ ]]; then
    echo "WARN: invalid DALTON_DRAIN_POLL_S='${poll_s}'; falling back to 30s" >&2
    poll_s=30
  fi
  hb_ttl=$(( poll_s * 3 ))
  if [ "$hb_ttl" -lt 120 ]; then
    hb_ttl=120
  fi
  target=$(_sanitize_drain_token "${DRAIN_TARGET:-default}" "default")
  # Arm drain_id and cleanup flag BEFORE issuing `drain start` so timeout/SIGINT
  # after a committed write still runs id-scoped cleanup on exit/interrupt.
  BACKEND_DRAIN_ID="deploy-$(date -u +%Y%m%dT%H%M%SZ)-$$"
  BACKEND_DRAIN_STARTED=1
  start_mono=$(_monotonic_now_s)
  deadline_mono=$(( start_mono + deadline_min * 60 ))

  while [ "$start_attempt" -le 3 ]; do
    now_mono=$(_monotonic_now_s)
    wall_rem=$(( deadline_mono - now_mono ))
    if [ "$wall_rem" -le 0 ]; then
      break
    fi
    cmd_timeout=15
    if [ "$wall_rem" -lt "$cmd_timeout" ]; then
      cmd_timeout="$wall_rem"
    fi
    start_rc=0
    set +e
    start_out=$(_backend_drain_cmd_timeout "$cmd_timeout" start --target "$target" --deadline-minutes "$deadline_min" --heartbeat-ttl-seconds "$hb_ttl" --drain-id "$BACKEND_DRAIN_ID" --reason "$reason" --initiator "deploy_main.sh" --timeout-seconds "$cmd_timeout" 2>&1)
    start_rc=$?
    set -e
    if [ "$start_rc" -eq 0 ]; then
      start_ok=1
      echo "$(date '+%T') backend drain started (target=${target}, drain_id=${BACKEND_DRAIN_ID}, deadline=${deadline_min}m, poll=${poll_s}s, hb_ttl=${hb_ttl}s, reason=${reason})"
      break
    elif [ "$start_rc" -eq 3 ] || printf '%s' "$start_out" | grep -q "No module named"; then
      BACKEND_DRAIN_STARTED=0
      echo "WARN: backend drain table/module not ready yet (first rollout); falling back to bounded readonly idle wait" >&2
      _fallback_readonly_drain_wait "$deadline_mono" "$poll_s" "$deadline_min"
      return 0
    fi
    # Check if the write actually committed in Postgres before timing out
    if _drain_id_is_active_in_postgres "$target" "$BACKEND_DRAIN_ID" 4; then
      start_ok=1
      echo "$(date '+%T') backend drain confirmed active in postgres after start rc=${start_rc} (target=${target}, drain_id=${BACKEND_DRAIN_ID})"
      break
    fi
    echo "WARN: backend drain start attempt ${start_attempt}/3 failed (exit=${start_rc}): ${start_out}" >&2
    if [ "$start_attempt" -lt 3 ]; then
      sleep 1
    fi
    start_attempt=$(( start_attempt + 1 ))
  done

  if [ "$start_ok" != "1" ]; then
    echo "ERROR: failed to start backend drain mode after retries; refusing to restart without pausing claims" >&2
    _stop_backend_drain || true
    return 1
  fi

  while :; do
    now_mono=$(_monotonic_now_s)
    wall_rem=$(( deadline_mono - now_mono ))
    if [ "$wall_rem" -le 0 ]; then
      # Budget exhausted: do not issue an extra status query; use last known summary/items
      if [ -n "$last_summary" ]; then
        IFS='|' read -r _tag idle expired draining rem conv sub claimed_auto run_auto due_auto parked_auto pend_auto outbox_notif <<<"$last_summary"
        echo "$(date '+%T') backend drain deadline reached (${deadline_min}m) with in-progress work remaining (conversations=${conv}, subagents=${sub}, claimed_automations=${claimed_auto}, running_automations=${run_auto}, outbox_notifications=${outbox_notif}, due_automations=${due_auto}, parked_automations=${parked_auto}, pending_automations=${pend_auto}); proceeding with restart"
        _print_interrupted_work_items "$last_items"
      else
        echo "$(date '+%T') backend drain deadline reached (${deadline_min}m) with status unreadable; proceeding with restart"
      fi
      if [ "$marked_restarting" != "1" ]; then
        _mark_backend_drain_restarting "$deadline_mono"
        marked_restarting=1
      fi
      return 0
    fi

    cmd_timeout=15
    if [ "$wall_rem" -lt "$cmd_timeout" ]; then
      cmd_timeout="$wall_rem"
    fi

    status_rc=0
    set +e
    status_out=$(_backend_drain_cmd_timeout "$cmd_timeout" status --target "$target" --heartbeat-drain-id "$BACKEND_DRAIN_ID" --timeout-seconds "$cmd_timeout" 2>/dev/null)
    status_rc=$?
    set -e
    parse_rc=1
    parsed=""
    if [ "$status_rc" -eq 0 ] && [ -n "$status_out" ]; then
      parse_rc=0
      parsed=$(printf '%s' "$status_out" | _parse_backend_drain_status_stdin 2>/dev/null) || parse_rc=$?
    fi

    if [ "$status_rc" -ne 0 ] || [ "$parse_rc" -ne 0 ] || [ -z "$parsed" ]; then
      now_mono=$(_monotonic_now_s)
      wall_rem=$(( deadline_mono - now_mono ))
      echo "WARN: backend drain status unavailable or invalid (status_rc=${status_rc}, parse_rc=${parse_rc}); treating as busy (remaining=${wall_rem}s)" >&2
      if [ "$wall_rem" -le 0 ]; then
        if [ -n "$last_summary" ]; then
          IFS='|' read -r _tag idle expired draining rem conv sub claimed_auto run_auto due_auto parked_auto pend_auto outbox_notif <<<"$last_summary"
          echo "$(date '+%T') backend drain deadline reached (${deadline_min}m) with status unreadable on final check (last known: conversations=${conv}, subagents=${sub}, claimed_automations=${claimed_auto}, running_automations=${run_auto}, outbox_notifications=${outbox_notif}, pending_automations=${pend_auto}); proceeding with restart"
          _print_interrupted_work_items "$last_items"
        else
          echo "$(date '+%T') backend drain deadline reached (${deadline_min}m) with status unreadable; proceeding with restart"
        fi
        if [ "$marked_restarting" != "1" ]; then
          _mark_backend_drain_restarting "$deadline_mono"
          marked_restarting=1
        fi
        return 0
      fi
      sleep_s="$poll_s"
      if [ "$sleep_s" -gt "$wall_rem" ]; then
        sleep_s="$wall_rem"
      fi
      if [ "$marked_restarting" != "1" ] && [ "$wall_rem" -le "$poll_s" ]; then
        _mark_backend_drain_restarting "$deadline_mono"
        marked_restarting=1
        now_mono=$(_monotonic_now_s)
        wall_rem=$(( deadline_mono - now_mono ))
        if [ "$wall_rem" -le 0 ]; then
          sleep_s=0
        elif [ "$sleep_s" -gt "$wall_rem" ]; then
          sleep_s="$wall_rem"
        fi
      fi
      if [ "$sleep_s" -gt 0 ]; then
        sleep "$sleep_s" &
        ACTIVE_SLEEP_PID=$!
        wait "$ACTIVE_SLEEP_PID" 2>/dev/null || true
        ACTIVE_SLEEP_PID=""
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
    if [ "$idle" = "1" ]; then
      echo "$(date '+%T') backend drain idle (conversations=0, subagents=0, claimed_automations=0, running_automations=0, outbox_notifications=0, due_automations=${due_auto}, parked_automations=${parked_auto}, pending_automations=${pend_auto}); proceeding with restart"
      if [ "$marked_restarting" != "1" ]; then
        _mark_backend_drain_restarting "$deadline_mono"
        marked_restarting=1
      fi
      return 0
    fi

    now_mono=$(_monotonic_now_s)
    wall_rem=$(( deadline_mono - now_mono ))
    if [ "$expired" = "1" ] || { [ "$rem" -ge 0 ] && [ "$rem" -le 0 ]; } || [ "$wall_rem" -le 0 ]; then
      echo "$(date '+%T') backend drain deadline reached (${deadline_min}m) with in-progress work remaining (conversations=${conv}, subagents=${sub}, claimed_automations=${claimed_auto}, running_automations=${run_auto}, outbox_notifications=${outbox_notif}, due_automations=${due_auto}, parked_automations=${parked_auto}, pending_automations=${pend_auto}); proceeding with restart"
      _print_interrupted_work_items "$item_lines"
      if [ "$marked_restarting" != "1" ]; then
        _mark_backend_drain_restarting "$deadline_mono"
        marked_restarting=1
      fi
      return 0
    fi

    display_rem="$wall_rem"
    if [ "$rem" -gt 0 ] && [ "$rem" -lt "$display_rem" ]; then
      display_rem="$rem"
    fi
    echo "$(date '+%T') backend draining: conversations=${conv} subagents=${sub} claimed_automations=${claimed_auto} running_automations=${run_auto} outbox_notifications=${outbox_notif} due_automations=${due_auto} parked_automations=${parked_auto} pending_automations=${pend_auto} (remaining=${display_rem}s)"
    sleep_s="$poll_s"
    if [ "$sleep_s" -gt "$display_rem" ]; then
      sleep_s="$display_rem"
    fi
    if [ "$marked_restarting" != "1" ] && [ "$display_rem" -le "$poll_s" ]; then
      before_mark="$now_mono"
      _mark_backend_drain_restarting "$deadline_mono"
      marked_restarting=1
      now_mono=$(_monotonic_now_s)
      wall_rem=$(( deadline_mono - now_mono ))
      mark_elapsed=$(( now_mono - before_mark ))
      if [ "$mark_elapsed" -gt 0 ]; then
        sleep_s=$(( sleep_s - mark_elapsed ))
      fi
      if [ "$wall_rem" -le 0 ]; then
        sleep_s=0
      elif [ "$sleep_s" -gt "$wall_rem" ]; then
        sleep_s="$wall_rem"
      fi
    fi
    if [ "$sleep_s" -gt 0 ]; then
      sleep "$sleep_s" &
      ACTIVE_SLEEP_PID=$!
      wait "$ACTIVE_SLEEP_PID" 2>/dev/null || true
      ACTIVE_SLEEP_PID=""
    fi
  done
}

_stop_on_reexec_handshake_failure() {
  local msg="${1:-re-exec handshake failed}" cur_head="" cur_dalton_rev="" cur_upstream_rev="" cur_finance_rev=""
  echo "ERROR: ${msg}; stopping without executing target deploy_main.sh (services and frontend untouched)" >&2
  cur_head=$(git rev-parse HEAD 2>/dev/null || echo "unknown")
  cur_dalton_rev=$(get_dalton_alembic_version || true)
  cur_upstream_rev=$(get_upstream_alembic_version || true)
  cur_finance_rev=$(get_finance_alembic_version || true)
  _print_manual_revert_instructions "$cur_head" "$cur_dalton_rev" "$cur_upstream_rev" "$cur_finance_rev"
  release_deploy_lock || true
  trap - INT TERM
  return 1
}

_check_post_deploy_data_assets_drift() {
  local timeout_s="${1:-60}" py="" drift_script="${REPO_ROOT}/scripts/dalton/ops/prod/check_data_assets_drift.py"
  local drift_json="" drift_rc=0 warn_msg=""
  if [ ! -f "$drift_script" ]; then
    echo "WARN: 数据工作区漂移检查跳过：未找到 ${drift_script}" >&2
    return 0
  fi
  if ! py=$(_resolve_deploy_python 2>/dev/null); then
    echo "WARN: 数据工作区漂移检查跳过：未找到可用的 Python >= 3.11" >&2
    return 0
  fi
  drift_json=$(
    PYTHONIOENCODING=utf-8 _run_cmd_bounded_timeout "$timeout_s" \
      "$py" -B "$drift_script" \
      --repo-dir "${REPO_ROOT}/scripts/dalton/data_assets" \
      --var-dir "${REPO_ROOT}/var/dalton/openclaw-data" \
      --json 2>/dev/null
  ) || drift_rc=$?
  if [ "$drift_rc" -eq 124 ]; then
    echo "WARN: 数据工作区漂移检查超时（${timeout_s}s），不影响本次部署" >&2
    return 0
  fi
  if [ "$drift_rc" -ne 0 ] && [ "$drift_rc" -ne 1 ]; then
    echo "WARN: 数据工作区漂移检查执行失败（exit=${drift_rc}），不影响本次部署" >&2
    return 0
  fi
  if ! warn_msg=$(
    printf '%s' "$drift_json" | PYTHONIOENCODING=utf-8 "$py" -B -c '
import json, sys
data = json.load(sys.stdin)
drifted, repo_only = data["drifted"], data["repo_only"]
if not isinstance(drifted, list) or not isinstance(repo_only, list):
    sys.exit(2)
items = [f"漂移: {p}" for p in drifted] + [f"只在仓库: {p}" for p in repo_only]
if not items:
    sys.exit(0)
bar = "=" * 72
lines = [
    bar,
    f"WARNING: 数据工作区 var/dalton/openclaw-data/ 落后于仓库（drifted={len(drifted)}, repo_only={len(repo_only)}）",
    *(f"  - {p}" for p in items[:10]),
    *([f"  ... 共 {len(items)} 项（仅展示前 10 项）"] if len(items) > 10 else []),
    "下一步同步命令：",
    "  bash scripts/dalton/seed_openclaw_data.sh --dry-run",
    "  bash scripts/dalton/seed_openclaw_data.sh --apply",
    bar,
]
sys.stdout.write("\n".join(lines) + "\n")
' 2>/dev/null
  ); then
    echo "WARN: 数据工作区漂移检查输出解析失败，不影响本次部署" >&2
    return 0
  fi
  [ -n "$warn_msg" ] && printf '%s\n' "$warn_msg"
  return 0
}

run_deploy_main() {
  local LOG before after out build_rc cur reused target_heads post_ff_head pre_restart_heads gw_diff_rc gw_rev_rc gw_tree_write_ok=0
  local running_deploy_sha="" running_wait_idle_sha="" wait_idle_in_script_dir=0 scripts_changed_rc=0
  local reexec_tmp="" state_file="" reexec_rc=0 child_proto="" short_target="" expected_build="" expected_release="" rel_dir="" cur_fe_rel=""
  local -a orig_args=("$@")

  # Anti-reentry marker and state file must always be paired.
  if { [ -n "${DALTON_DEPLOY_REEXECED:-}" ] && [ -z "${DALTON_DEPLOY_STATE_FILE:-}" ]; } \
     || { [ -z "${DALTON_DEPLOY_REEXECED:-}" ] && [ -n "${DALTON_DEPLOY_STATE_FILE:-}" ]; }; then
    echo "ERROR: DALTON_DEPLOY_REEXECED and DALTON_DEPLOY_STATE_FILE must be set together (got reexeced='${DALTON_DEPLOY_REEXECED:-}', state_file='${DALTON_DEPLOY_STATE_FILE:-}')" >&2
    exit 2
  fi

  parse_deploy_args "$@" || exit $?
  cd "$REPO_ROOT" || exit 1
  ACTIVE_FRONTEND_RELEASE_DIR=""
  NEW_FRONTEND_RELEASE_ID=""
  PREV_FRONTEND_RELEASE_ID=""
  FRONTEND_SWITCHED=0
  FRONTEND_REVERT_STATE="not_switched"
  ACTIVE_GATEWAY_STAGING_DIR=""
  ACTIVE_GATEWAY_IMPORT_TMP=""
  STAGED_GATEWAY_RELEASE_ID=""
  ACTIVE_REEXEC_CHILD_PID=""
  ACTIVE_REEXEC_TMP_DIR=""
  BACKEND_DRAIN_STARTED=0
  BACKEND_DRAIN_ID=""
  DEPLOY_LOCK_OWNED=0
  REMOTE_BUILD_DONE=0
  trap '_on_deploy_exit' EXIT
  trap '_on_deploy_interrupt_signal INT' INT
  trap '_on_deploy_interrupt_signal TERM' TERM

  local BASEBACKUP_LOG="${DALTON_PG_BASEBACKUP_LOG:-$HOME/Library/Logs/dalton-pg-basebackup.log}"
  if [ -n "${DALTON_DEPLOY_REEXECED:-}" ] && [ -n "${DALTON_DEPLOY_STATE_FILE:-}" ]; then
    _verify_inherited_deploy_lock || exit 1
    _check_connectors_cutover_guard || { release_deploy_lock || true; exit 1; }
    DEPLOY_BACKUP_STATUS=""
    DEPLOY_BACKUP_KIND=""
    DEPLOY_BACKUP_ID=""
    DEPLOY_BACKUP_PATH=""
    _load_deploy_reexec_state "$DALTON_DEPLOY_STATE_FILE" || exit 1
    # A parent script from before the finance chain hands over no finance version;
    # the backend has not been touched yet, so the live read is still pre-deploy.
    if [ -z "${PRE_FF_FINANCE_REV:-}" ]; then
      PRE_FF_FINANCE_REV=$(get_finance_alembic_version || true)
      echo "pre-deploy finance migration (read after hand-off): ${PRE_FF_FINANCE_REV:-未能读取}"
    fi
    if [ "$DALTON_DEPLOY_REEXECED" != "$TARGET" ]; then
      echo "ERROR: DALTON_DEPLOY_REEXECED (${DALTON_DEPLOY_REEXECED}) does not match state TARGET (${TARGET})" >&2
      exit 1
    fi
    post_ff_head=$(git rev-parse HEAD 2>/dev/null || true)
    if [ "$post_ff_head" != "$TARGET" ]; then
      echo "ERROR: resumed HEAD (${post_ff_head:-unknown}) does not match TARGET (${TARGET})" >&2
      exit 1
    fi
    target_heads="$DEPLOY_TARGET_HEADS"
    MIGRATING_DEPLOY=1
    BACKEND_TOUCHED=0
    CRAWLER_TOUCHED=0
    EDGE_TOUCHED=0
    BRIDGE_TOUCHED=0
    BRIDGE_DRAINED=0
    BRIDGE_SKIPPED=0
    ALPHAENGINE_MCP_TOUCHED=0
    HOST_TASK_DAEMON_TOUCHED=0
    HOST_TASK_DAEMON_DRAINED=0
    HOST_TASK_DAEMON_RESTARTED=0
    HOST_TASK_DAEMON_SKIPPED=0
    RESEARCH_HOST_TOUCHED=0
    RESEARCH_HOST_SKIPPED=0
    RESEARCH_HOST_DRAINED=0
    RESEARCH_HOST_RESTART_INITIATED=0
    RESEARCH_HOST_REPLACED=0
    RESEARCH_HOST_REPLACEMENT_STATE="none"
    RESEARCH_HOST_RESTARTED=0
    RESEARCH_HOST_PRE_RESTART_PID=""
    RESEARCH_HOST_POST_RESTART_PID=""
    RESEARCH_HOST_UNDRAIN_STATE="none"
    HOST_DAEMON_UNDRAIN_FAILED=0
    EXPECTED_GUIDEPOINT_OWNER=""
    IMAGE_REBUILD_NEEDED=0
    IMAGE_REBUILT=0
    IMAGE_PRE_BUILD_ID=""
    IMAGE_PROMOTING_REACHED=0
    IMAGE_IMPORT_CLEANUP_UNCERTAIN=0
    IMAGE_CANDIDATE_TAG=""
    IMAGE_ROLLBACK_TAG=""
    IMAGE_ROLLBACK_TAG_CREATED=0
    IMAGE_PRE_CONTAINER_FAILURE=0
    IMAGE_BUILD_STARTED_AT=""
    ACTIVE_IMPORT_CHECK_CONTAINER=""
    GATEWAY_SWITCHED=0
    GATEWAY_BUILD_FAILED=0
    GATEWAY_REVERT_STATE="not_switched"
    GATEWAY_REVERT_KICKSTART_OK=0
    GATEWAY_REVERT_HEALTH_OK=0
    GATEWAY_SWITCH_RESTORE_FAILED=0
    ACTUAL_RESTORED_GATEWAY_TREE=""
    echo "$(date '+%T') resumed re-executed deploy script for ${TARGET} (protocol=${DEPLOY_RESUME_PROTOCOL}, PRE_FF=${PRE_FF}, backup=${DEPLOY_BACKUP_STATUS:-done})"
    if [ -z "${DEPLOY_BACKUP_ID:-}" ]; then
      echo "$(date '+%T') backup: resumed deploy state has no physical backup id (first-time switch from legacy script); taking pre-deploy incremental physical backup before restart/migrations"
      if ! _run_predeploy_incremental_backup "$BASEBACKUP_LOG" || [ -z "${DEPLOY_BACKUP_ID:-}" ]; then
        echo "ERROR: backup: no physical restore point ID obtained on resumed deploy; aborting before restart/migrations (production untouched)" >&2
        release_deploy_lock || true
        exit 1
      fi
    fi
  else
    _acquire_deploy_lock || exit 1
    if ! _check_connectors_cutover_guard; then
      release_deploy_lock || true
      trap - INT TERM
      exit 1
    fi
    if ! _reject_if_pending_backend_image_state_exists; then
      release_deploy_lock || true
      trap - INT TERM
      exit 1
    fi
    if ! _validate_prod_dotenv_file "${REPO_ROOT}/.env"; then
      release_deploy_lock || true
      trap - INT TERM
      exit 1
    fi
    if [ -f "$SCRIPT_FILE" ]; then
      if ! running_deploy_sha=$(_file_sha256 "$SCRIPT_FILE"); then
        echo "ERROR: failed to compute startup sha256 for ${SCRIPT_FILE}" >&2
        release_deploy_lock || true
        exit 1
      fi
    fi
    if [ -f "$WAIT_IDLE_SCRIPT" ] && [ "$(cd "$(dirname "$WAIT_IDLE_SCRIPT")" 2>/dev/null && pwd)" = "$SCRIPT_DIR" ]; then
      wait_idle_in_script_dir=1
      if ! running_wait_idle_sha=$(_file_sha256 "$WAIT_IDLE_SCRIPT"); then
        echo "ERROR: failed to compute startup sha256 for ${WAIT_IDLE_SCRIPT}" >&2
        release_deploy_lock || true
        exit 1
      fi
    fi
    cleanup_old_container_logs
    TARGET=""
    DEPLOY_BACKUP_STATUS=""
    DEPLOY_BACKUP_KIND=""
    DEPLOY_BACKUP_ID=""
    DEPLOY_BACKUP_PATH=""
    DEPLOY_TARGET_HEADS=""
    DEPLOY_FF_DONE=0
    if [ "$WAIT_FULL_IDLE" = "1" ]; then
      bash "$WAIT_IDLE_SCRIPT" || { echo "still busy, abort"; release_deploy_lock || true; exit 1; }
    fi
    PRE_FF_DALTON_REV=$(get_dalton_alembic_version || true)
    PRE_FF_UPSTREAM_REV=$(get_upstream_alembic_version || true)
    PRE_FF_FINANCE_REV=$(get_finance_alembic_version || true)
    echo "pre-deploy migrations: dalton=${PRE_FF_DALTON_REV:-未能读取}, upstream=${PRE_FF_UPSTREAM_REV:-未能读取}, finance=${PRE_FF_FINANCE_REV:-未能读取}"
    if [ -z "$PRE_FF_DALTON_REV" ] || [ -z "$PRE_FF_UPSTREAM_REV" ]; then
      echo "pre-deploy migrations: DB version unreadable; treating as migrating deploy (fresh backup required, no auto-revert)"
    fi
    git fetch -q origin || { echo "git fetch failed, abort"; release_deploy_lock || true; exit 1; }
    TARGET=$(git rev-parse --verify origin/dalton/main 2>/dev/null) || { echo "cannot resolve origin/dalton/main, abort"; release_deploy_lock || true; exit 1; }
    echo "deploy target: ${TARGET} ($(git log -1 --oneline "$TARGET" 2>/dev/null || printf '%s' "$TARGET"))"
    if ! git merge-base --is-ancestor HEAD "$TARGET" 2>/dev/null; then
      echo "ERROR: 生产检出上有不在 origin/dalton/main 里的提交，先处理再部署 (HEAD=$(git rev-parse --short=9 HEAD 2>/dev/null || echo unknown), TARGET=${TARGET})" >&2
      release_deploy_lock || true
      exit 1
    fi
    # Transitional guard BEFORE fast-forward: when running edge still mounts legacy /srv
    # while TARGET requires /srv-releases, stop cleanly with exit code 3 leaving HEAD,
    # Compose, Caddyfile, working tree, and all services untouched.
    if _edge_live_mounts_any_legacy_srv && _commit_requires_releases_mount "$TARGET"; then
      local cur_head_pre_ff="" rollout_hint="bash scripts/dalton/ops/prod/deploy_main.sh --first-releases-rollout"
      cur_head_pre_ff=$(git rev-parse HEAD 2>/dev/null || true)
      if [ -n "$cur_head_pre_ff" ] && _commit_mounts_legacy_dist "$cur_head_pre_ff"; then
        rollout_hint="${rollout_hint} --pre-ff ${cur_head_pre_ff}"
      fi
      echo "ERROR: running dalton-langalpha-edge-1 still mounts legacy web/dist on /srv while TARGET (${TARGET}) requires /srv-releases; aborting before fast-forward so HEAD (${cur_head_pre_ff:-unknown}), Compose, Caddyfile, and all services stay untouched. Fast-forward to ${TARGET} and run '${rollout_hint}' for the one-time transition." >&2
      release_deploy_lock || true
      trap - INT TERM
      exit 3
    fi
    check_clean_migration_dirs || { release_deploy_lock || true; exit 1; }
    target_heads=$(target_migration_heads "$TARGET") || { echo "ERROR: failed to resolve unique migration heads for target ${TARGET}, abort" >&2; release_deploy_lock || true; exit 1; }
    echo "target migration heads: ${target_heads}"
    reused=""
    local reused_kind=""
    local reuse_verify_failed=0
    if [ -n "$REUSE_BACKUP_MIN" ] && no_pending_migrations "$TARGET"; then
      local reuse_now="" cand_phys="" reuse_verify_err="" reuse_reason=""
      reuse_now=$(date +%s)
      while IFS= read -r cand_phys; do
        [ -n "$cand_phys" ] || continue
        if ! reuse_verify_err=$(_verify_incremental_backup_artifact "$cand_phys" 2>&1); then
          reuse_verify_failed=1
          reuse_reason=$(printf '%s\n' "$reuse_verify_err" | tr '\n' ' ' | sed -e 's/[[:space:]]*$//')
          echo "backup: cannot reuse candidate physical backup (artifact verification failed: ${reuse_reason:-unknown}); checking older candidates"
        else
          reused="$cand_phys"
          break
        fi
      done < <(_recent_ok_backups_newest_first "$BASEBACKUP_LOG" "$REUSE_BACKUP_MIN" "$reuse_now" || true)
      if [ -z "$reused" ] && [ "$reuse_verify_failed" -eq 1 ]; then
        echo "backup: no verified physical backup within ${REUSE_BACKUP_MIN} min passed verification; taking a fresh incremental physical backup"
      fi
    fi
    if [ -n "$reused" ]; then
      DEPLOY_BACKUP_STATUS="reused"
      _record_backup_from_line "$reused" "incremental"
      reused_kind="${DEPLOY_BACKUP_KIND:-incremental}"
      echo "backup: reusing (no migrations to deploy, ${reused_kind} physical backup within ${REUSE_BACKUP_MIN} min): $reused"
    else
      if [ -n "$REUSE_BACKUP_MIN" ] && [ "$reuse_verify_failed" -eq 0 ]; then
        echo "backup: cannot reuse (migrations to deploy or no verified physical backup within ${REUSE_BACKUP_MIN} min); taking a fresh incremental physical backup"
      fi
      if ! _run_predeploy_incremental_backup "$BASEBACKUP_LOG"; then
        release_deploy_lock || true
        exit 1
      fi
    fi
    # ff and staged builds only after the idle wait and backup, right before the restart, so the new
    # frontend never goes live against the old backend and running code is not swapped under a busy backend.
    PRE_FF=$(git rev-parse HEAD)
    MIGRATING_DEPLOY=1
    BACKEND_TOUCHED=0
    CRAWLER_TOUCHED=0
    EDGE_TOUCHED=0
    BRIDGE_TOUCHED=0
    BRIDGE_DRAINED=0
    BRIDGE_SKIPPED=0
    ALPHAENGINE_MCP_TOUCHED=0
    HOST_TASK_DAEMON_TOUCHED=0
    HOST_TASK_DAEMON_DRAINED=0
    HOST_TASK_DAEMON_RESTARTED=0
    HOST_TASK_DAEMON_SKIPPED=0
    RESEARCH_HOST_TOUCHED=0
    RESEARCH_HOST_SKIPPED=0
    RESEARCH_HOST_DRAINED=0
    RESEARCH_HOST_RESTART_INITIATED=0
    RESEARCH_HOST_REPLACED=0
    RESEARCH_HOST_REPLACEMENT_STATE="none"
    RESEARCH_HOST_RESTARTED=0
    RESEARCH_HOST_PRE_RESTART_PID=""
    RESEARCH_HOST_POST_RESTART_PID=""
    RESEARCH_HOST_UNDRAIN_STATE="none"
    HOST_DAEMON_UNDRAIN_FAILED=0
    EXPECTED_GUIDEPOINT_OWNER=""
    IMAGE_REBUILD_NEEDED=0
    IMAGE_REBUILT=0
    IMAGE_PRE_BUILD_ID=""
    IMAGE_PROMOTING_REACHED=0
    IMAGE_IMPORT_CLEANUP_UNCERTAIN=0
    IMAGE_CANDIDATE_TAG=""
    IMAGE_ROLLBACK_TAG=""
    IMAGE_ROLLBACK_TAG_CREATED=0
    IMAGE_PRE_CONTAINER_FAILURE=0
    IMAGE_BUILD_STARTED_AT=""
    ACTIVE_IMPORT_CHECK_CONTAINER=""
    GATEWAY_SWITCHED=0
    GATEWAY_BUILD_FAILED=0
    GATEWAY_REVERT_STATE="not_switched"
    GATEWAY_REVERT_KICKSTART_OK=0
    GATEWAY_REVERT_HEALTH_OK=0
    GATEWAY_SWITCH_RESTORE_FAILED=0
    HAD_PREEXISTING_GATEWAY_PENDING=0
    ACTUAL_RESTORED_GATEWAY_TREE=""
    TARGET_GATEWAY_TREE=""
    PRE_FF_GATEWAY_TREE=""
    PREV_DEPLOYED_GATEWAY_TREE=""
    DEPLOY_GATEWAY=0
    if [ -f "$(_gateway_pending_file)" ]; then
      HAD_PREEXISTING_GATEWAY_PENDING=1
    fi
    PREV_DEPLOYED_GATEWAY_TREE=$(_read_gateway_deployed_tree || true)
    if [ -d "$(_gateway_dir)" ] || [ -n "$PREV_DEPLOYED_GATEWAY_TREE" ] || [ "$HAD_PREEXISTING_GATEWAY_PENDING" = "1" ] || [ "$GATEWAY" = "1" ]; then
      gw_rev_rc=0
      TARGET_GATEWAY_TREE=$(git rev-parse "${TARGET}:integrations/dalton-channel-gateway" 2>/dev/null) || gw_rev_rc=$?
      if [ "$gw_rev_rc" -ne 0 ] || [ -z "$TARGET_GATEWAY_TREE" ]; then
        echo "ERROR: git rev-parse failed while checking ${TARGET}:integrations/dalton-channel-gateway (exit ${gw_rev_rc}): aborting before fast-forward (backend not restarted)" >&2
        release_deploy_lock || true
        exit 1
      fi
      gw_rev_rc=0
      PRE_FF_GATEWAY_TREE=$(git rev-parse "${PRE_FF}:integrations/dalton-channel-gateway" 2>/dev/null) || gw_rev_rc=$?
      if [ "$gw_rev_rc" -ne 0 ] || [ -z "$PRE_FF_GATEWAY_TREE" ]; then
        echo "ERROR: git rev-parse failed while checking ${PRE_FF}:integrations/dalton-channel-gateway (exit ${gw_rev_rc}): aborting before fast-forward (backend not restarted)" >&2
        release_deploy_lock || true
        exit 1
      fi
    fi
    if [ "$GATEWAY" = "1" ] || [ "$HAD_PREEXISTING_GATEWAY_PENDING" = "1" ]; then
      DEPLOY_GATEWAY=1
    else
      gw_diff_rc=0
      git diff --quiet "$PRE_FF" "$TARGET" -- integrations/dalton-channel-gateway/ 2>/dev/null || gw_diff_rc=$?
      if [ "$gw_diff_rc" -ne 0 ] && [ "$gw_diff_rc" -ne 1 ]; then
        echo "ERROR: git diff failed while checking integrations/dalton-channel-gateway/ (exit ${gw_diff_rc}): aborting before fast-forward (backend not restarted)" >&2
        release_deploy_lock || true
        exit 1
      fi
      if [ "$gw_diff_rc" -eq 1 ]; then
        DEPLOY_GATEWAY=1
      elif [ -n "$PREV_DEPLOYED_GATEWAY_TREE" ] && [ "$PREV_DEPLOYED_GATEWAY_TREE" != "$TARGET_GATEWAY_TREE" ]; then
        DEPLOY_GATEWAY=1
      fi
    fi
    # Determine whether backend image rebuild is needed BEFORE remote build and fast-forward.
    local img_diff_rc=0 _pre_ff_short="" _target_short=""
    _backend_image_inputs_changed "$PRE_FF" "$TARGET" || img_diff_rc=$?
    if [ "$img_diff_rc" -eq 2 ]; then
      echo "ERROR: git diff failed while checking backend image build inputs (exit=${img_diff_rc}): aborting before fast-forward (backend not restarted)" >&2
      release_deploy_lock || true
      exit 1
    fi
    if [ "$img_diff_rc" -eq 0 ]; then
      IMAGE_REBUILD_NEEDED=1
      _pre_ff_short="${PRE_FF:0:12}"
      _target_short="${TARGET:0:12}"
      if [ -z "$_pre_ff_short" ] || [ -z "$_target_short" ]; then
        echo "ERROR: PRE_FF or TARGET is empty; cannot compute backend image tags before fast-forward" >&2
        release_deploy_lock || true
        exit 1
      fi
      IMAGE_CANDIDATE_TAG="${BACKEND_IMAGE_REPO}:candidate-${_target_short}"
      IMAGE_ROLLBACK_TAG="${BACKEND_IMAGE_REPO}:rollback-${_pre_ff_short}"
      IMAGE_BUILD_STARTED_AT="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
    fi
    # Default path: run remote build & artifact verification for the pinned TARGET BEFORE
    # fast-forwarding the production checkout. On failure, abort directly so neither the
    # production working tree nor live services are touched.
    if [ "${LOCAL_BUILD:-0}" != "1" ]; then
      if ! _run_remote_build_and_verify "$TARGET"; then
        release_deploy_lock || true
        trap - INT TERM
        exit 1
      fi
    fi
    if [ "$DEPLOY_GATEWAY" = "1" ]; then
      if ! _write_gateway_pending "${TARGET_GATEWAY_TREE:-pending}"; then
        echo "ERROR: failed to write gateway pending marker to $(_gateway_pending_file): aborting before fast-forward (backend not restarted)" >&2
        cleanup_frontend_staging || true
        cleanup_gateway_staging || true
        release_deploy_lock || true
        exit 1
      fi
      if [ -z "$PREV_DEPLOYED_GATEWAY_TREE" ] && [ -n "$PRE_FF_GATEWAY_TREE" ] && [ "$PRE_FF_GATEWAY_TREE" != "$TARGET_GATEWAY_TREE" ]; then
        if ! _write_gateway_deployed_tree "$PRE_FF_GATEWAY_TREE"; then
          echo "ERROR: failed to write pre-deploy gateway tree hash to $(_gateway_deployed_tree_file): aborting before fast-forward (backend not restarted)" >&2
          cleanup_frontend_staging || true
          cleanup_gateway_staging || true
          release_deploy_lock || true
          exit 1
        fi
        PREV_DEPLOYED_GATEWAY_TREE="$PRE_FF_GATEWAY_TREE"
      fi
    fi
    if [ "${IMAGE_REBUILD_NEEDED:-0}" = "1" ]; then
      if ! _write_pending_backend_image_state "$PRE_FF" "$TARGET" "$IMAGE_CANDIDATE_TAG" "$IMAGE_ROLLBACK_TAG" "$IMAGE_BUILD_STARTED_AT" "pre_ff"; then
        echo "ERROR: failed to write pending backend image state file $(_pending_backend_image_state_file): aborting before fast-forward (backend not restarted)" >&2
        cleanup_frontend_staging || true
        cleanup_gateway_staging || true
        release_deploy_lock || true
        exit 1
      fi
    fi
    if ! git merge -q --ff-only "$TARGET"; then
      echo "ff failed, abort"
      cleanup_frontend_staging || true
      cleanup_gateway_staging || true
      if [ "${IMAGE_REBUILD_NEEDED:-0}" = "1" ] && [ "$(git rev-parse HEAD 2>/dev/null || true)" = "$PRE_FF" ]; then
        _clear_pending_backend_image_state || echo "WARN: failed to clear pre_ff pending image state file $(_pending_backend_image_state_file)" >&2
      fi
      release_deploy_lock || true
      exit 1
    fi
    post_ff_head=$(git rev-parse HEAD 2>/dev/null || true)
    if [ "$post_ff_head" != "$TARGET" ]; then
      echo "ERROR: post-ff HEAD (${post_ff_head:-unknown}) does not match TARGET (${TARGET}): reverting" >&2
      MIGRATING_DEPLOY=1
      revert_deploy
      release_deploy_lock || true
      exit 1
    fi
    DEPLOY_TARGET_HEADS="$target_heads"
    DEPLOY_FF_DONE=1

    # If TARGET updated deploy_main.sh or wait_backend_idle.sh, copy the new scripts to a fresh
    # temp dir, verify resume protocol + args + state compatibility handshake, and hand off
    # under the same flock fd so fixes in TARGET take effect on the same deploy.
    scripts_changed_rc=0
    _deploy_scripts_changed_in_target "$running_deploy_sha" "$wait_idle_in_script_dir" "$running_wait_idle_sha" || scripts_changed_rc=$?
    if [ "$scripts_changed_rc" -eq 2 ]; then
      _stop_on_reexec_handshake_failure "failed to hash deploy scripts after fast-forward"
      exit 1
    elif [ "$scripts_changed_rc" -eq 0 ]; then
      reexec_tmp=$(mktemp -d "${TMPDIR:-/tmp}/dalton-deploy-reexec.XXXXXX") || {
        _stop_on_reexec_handshake_failure "failed to create temp dir for deploy script re-exec"
        exit 1
      }
      if ! cp "${REPO_ROOT}/scripts/dalton/ops/prod/deploy_main.sh" "${reexec_tmp}/deploy_main.sh"; then
        rm -rf "$reexec_tmp"
        _stop_on_reexec_handshake_failure "failed to copy updated deploy_main.sh to ${reexec_tmp}"
        exit 1
      fi
      if [ -f "${REPO_ROOT}/scripts/dalton/ops/prod/wait_backend_idle.sh" ]; then
        if ! cp "${REPO_ROOT}/scripts/dalton/ops/prod/wait_backend_idle.sh" "${reexec_tmp}/wait_backend_idle.sh"; then
          rm -rf "$reexec_tmp"
          _stop_on_reexec_handshake_failure "failed to copy updated wait_backend_idle.sh to ${reexec_tmp}"
          exit 1
        fi
      fi
      if [ -f "${REPO_ROOT}/scripts/dalton/ops/prod/backend_busy_threads.sql" ]; then
        if ! cp "${REPO_ROOT}/scripts/dalton/ops/prod/backend_busy_threads.sql" "${reexec_tmp}/backend_busy_threads.sql"; then
          rm -rf "$reexec_tmp"
          _stop_on_reexec_handshake_failure "failed to copy updated backend_busy_threads.sql to ${reexec_tmp}"
          exit 1
        fi
      fi
      if ! bash -n "${reexec_tmp}/deploy_main.sh" || { [ -f "${reexec_tmp}/wait_backend_idle.sh" ] && ! bash -n "${reexec_tmp}/wait_backend_idle.sh"; }; then
        rm -rf "$reexec_tmp"
        _stop_on_reexec_handshake_failure "updated deploy scripts in ${TARGET} failed bash -n syntax check"
        exit 1
      fi
      child_proto=$(DALTON_DEPLOY_LIB_ONLY=0 DALTON_REPO_ROOT="$REPO_ROOT" bash "${reexec_tmp}/deploy_main.sh" --resume-protocol 2>/dev/null || true)
      if [ "$child_proto" != "$DEPLOY_RESUME_PROTOCOL" ]; then
        rm -rf "$reexec_tmp"
        _stop_on_reexec_handshake_failure "re-exec protocol mismatch: target deploy_main.sh reports '${child_proto:-unsupported}', expected '${DEPLOY_RESUME_PROTOCOL}'"
        exit 1
      fi
      state_file="${reexec_tmp}/deploy_state.env"
      if ! _write_deploy_reexec_state "$state_file"; then
        rm -rf "$reexec_tmp"
        _stop_on_reexec_handshake_failure "failed to write re-exec state file ${state_file}"
        exit 1
      fi
      if [ "${#orig_args[@]}" -gt 0 ]; then
        if ! DALTON_DEPLOY_LIB_ONLY=0 DALTON_REPO_ROOT="$REPO_ROOT" bash "${reexec_tmp}/deploy_main.sh" --validate-resume "$state_file" -- "${orig_args[@]}"; then
          rm -rf "$reexec_tmp"
          _stop_on_reexec_handshake_failure "target deploy_main.sh rejected state format or CLI arguments during resume handshake"
          exit 1
        fi
      else
        if ! DALTON_DEPLOY_LIB_ONLY=0 DALTON_REPO_ROOT="$REPO_ROOT" bash "${reexec_tmp}/deploy_main.sh" --validate-resume "$state_file"; then
          rm -rf "$reexec_tmp"
          _stop_on_reexec_handshake_failure "target deploy_main.sh rejected state format during resume handshake"
          exit 1
        fi
      fi
      echo "$(date '+%T') deploy script changed in ${TARGET}; handshake ok (protocol=${DEPLOY_RESUME_PROTOCOL}); re-executing updated script from ${reexec_tmp}"
      ACTIVE_REEXEC_TMP_DIR="$reexec_tmp"
      reexec_rc=0
      if [ "$wait_idle_in_script_dir" = "1" ]; then
        if [ "${#orig_args[@]}" -gt 0 ]; then
          DALTON_WAIT_IDLE_SCRIPT="" \
          DALTON_DEPLOY_REEXECED="$TARGET" \
          DALTON_DEPLOY_STATE_FILE="$state_file" \
          DALTON_DEPLOY_LIB_ONLY=0 \
          DALTON_REPO_ROOT="$REPO_ROOT" \
          bash "${reexec_tmp}/deploy_main.sh" "${orig_args[@]}" &
        else
          DALTON_WAIT_IDLE_SCRIPT="" \
          DALTON_DEPLOY_REEXECED="$TARGET" \
          DALTON_DEPLOY_STATE_FILE="$state_file" \
          DALTON_DEPLOY_LIB_ONLY=0 \
          DALTON_REPO_ROOT="$REPO_ROOT" \
          bash "${reexec_tmp}/deploy_main.sh" &
        fi
      else
        if [ "${#orig_args[@]}" -gt 0 ]; then
          DALTON_DEPLOY_REEXECED="$TARGET" \
          DALTON_DEPLOY_STATE_FILE="$state_file" \
          DALTON_DEPLOY_LIB_ONLY=0 \
          DALTON_REPO_ROOT="$REPO_ROOT" \
          bash "${reexec_tmp}/deploy_main.sh" "${orig_args[@]}" &
        else
          DALTON_DEPLOY_REEXECED="$TARGET" \
          DALTON_DEPLOY_STATE_FILE="$state_file" \
          DALTON_DEPLOY_LIB_ONLY=0 \
          DALTON_REPO_ROOT="$REPO_ROOT" \
          bash "${reexec_tmp}/deploy_main.sh" &
        fi
      fi
      ACTIVE_REEXEC_CHILD_PID=$!
      wait "$ACTIVE_REEXEC_CHILD_PID" || reexec_rc=$?
      ACTIVE_REEXEC_CHILD_PID=""
      rm -rf "$reexec_tmp"
      ACTIVE_REEXEC_TMP_DIR=""
      release_deploy_lock || true
      trap - INT TERM
      return "$reexec_rc"
    fi
  fi

  if ! compute_migrating_deploy; then
    echo "ERROR: failed to determine migrating_deploy for HEAD; treating as migrating deploy" >&2
    MIGRATING_DEPLOY=1
    revert_deploy
    release_deploy_lock || true
    exit 1
  fi
  echo "$(date '+%T') ff to $(git log --oneline -1) (migrating_deploy=${MIGRATING_DEPLOY})"
  if ! _validate_edge_standard_mounts >/dev/null; then
    echo "ERROR: aborting normal deploy due to unsupported edge mount configuration (keeping existing services untouched)" >&2
    revert_deploy
    release_deploy_lock || true
    exit 1
  fi
  if _edge_target_uses_releases && _edge_live_mounts_any_legacy_srv; then
    local rollout_hint="bash scripts/dalton/ops/prod/deploy_main.sh --first-releases-rollout"
    if [ -n "${PRE_FF:-}" ] && _commit_mounts_legacy_dist "${PRE_FF}"; then
      rollout_hint="${rollout_hint} --pre-ff ${PRE_FF}"
    fi
    echo "ERROR: running dalton-langalpha-edge-1 still mounts legacy web/dist on /srv; normal deploy leaves the fast-forwarded checkout (${TARGET}) and existing edge/services untouched. Run '${rollout_hint}' to complete the one-time transition." >&2
    release_deploy_lock || true
    trap - INT TERM
    exit 3
  fi
  RECREATE_EDGE=0
  if ! git diff --quiet "$PRE_FF" HEAD -- deploy/dalton/Caddyfile 2>/dev/null \
     || edge_compose_changed \
     || _edge_live_mount_mismatches_target; then
    RECREATE_EDGE=1
  fi
  AUTO_RESEARCH_HOST=0
  AUTO_BRIDGE=0
  AUTO_HOST_TASK_DAEMON=0
  AUTO_ALPHAENGINE_MCP=0
  local _py_daemon_diff_rc=0 _ae_mcp_diff_rc=0 _pending_restarts_pre=""
  _host_daemon_code_changed _is_python_host_daemon_affected_path "$PRE_FF" HEAD || _py_daemon_diff_rc=$?
  if [ "$_py_daemon_diff_rc" -eq 0 ]; then
    AUTO_RESEARCH_HOST=1
    AUTO_BRIDGE=1
    AUTO_HOST_TASK_DAEMON=1
  elif [ "$_py_daemon_diff_rc" -eq 2 ]; then
    echo "WARN: git diff failed while checking host daemon affected paths; treating all Python host daemons as affected" >&2
    AUTO_RESEARCH_HOST=1
    AUTO_BRIDGE=1
    AUTO_HOST_TASK_DAEMON=1
  fi
  _alphaengine_mcp_code_changed "$PRE_FF" HEAD || _ae_mcp_diff_rc=$?
  if [ "$_ae_mcp_diff_rc" -eq 0 ]; then
    AUTO_ALPHAENGINE_MCP=1
  elif [ "$_ae_mcp_diff_rc" -eq 2 ]; then
    echo "WARN: git diff failed while checking alphaengine-mcp affected paths; treating alphaengine-mcp as affected" >&2
    AUTO_ALPHAENGINE_MCP=1
  fi
  _pending_restarts_pre=$(_list_pending_host_restarts)
  if [ "$_pending_restarts_pre" != "none" ]; then
    echo "$(date '+%T') pending host daemon restarts found in $(_pending_host_restarts_file): ${_pending_restarts_pre}"
    _has_pending_host_restart "research_host" && AUTO_RESEARCH_HOST=1
    _has_pending_host_restart "bridge" && AUTO_BRIDGE=1
    _has_pending_host_restart "host_task_daemon" && AUTO_HOST_TASK_DAEMON=1
    _has_pending_host_restart "alphaengine_mcp" && AUTO_ALPHAENGINE_MCP=1
  fi
  if [ "$AUTO_RESEARCH_HOST" = "1" ] || [ "$AUTO_BRIDGE" = "1" ] || [ "$AUTO_HOST_TASK_DAEMON" = "1" ] || [ "$AUTO_ALPHAENGINE_MCP" = "1" ]; then
    echo "$(date '+%T') host daemon restart triggers (PRE_FF..HEAD + pending): research_host=${AUTO_RESEARCH_HOST}, bridge=${AUTO_BRIDGE}, host_task_daemon=${AUTO_HOST_TASK_DAEMON}, alphaengine_mcp=${AUTO_ALPHAENGINE_MCP}"
  fi
  # Initialize web/releases/current from legacy web/dist on first rollout (leaving web/dist intact).
  if ! ensure_frontend_releases_initialized; then
    echo "ERROR: failed to initialize web/releases/: reverting (backend not restarted)" >&2
    revert_deploy
    release_deploy_lock || true
    exit 1
  fi
  # Host jobs (conversation archive) and host research services run on this checkout's .venv, not
  # the container: keep it on the lockfile, and fail/revert when --bridge (with any host service loaded)
  # or self-test uses .venv.
  local uv_sync_out="" uv_sync_rc=0 research_host_loaded=0 bridge_should_restart=0 host_task_daemon_loaded=0
  uv_sync_out=$(uv sync --frozen -q 2>&1) || uv_sync_rc=$?
  if [ -n "$uv_sync_out" ]; then
    printf '%s\n' "$uv_sync_out" | tail -2
  fi
  if [ "$uv_sync_rc" -ne 0 ]; then
    if { [ "$BRIDGE" = "1" ] && { _is_bridge_loaded || _is_research_host_loaded || _is_host_task_daemon_loaded || _is_launchd_service_loaded "com.dalton.alphaengine-mcp"; }; } \
       || [ "$RESEARCH_HOST" = "1" ] \
       || { [ "$AUTO_RESEARCH_HOST" = "1" ] && _is_research_host_loaded; } \
       || { [ "$AUTO_BRIDGE" = "1" ] && _is_bridge_loaded; } \
       || { [ "$AUTO_HOST_TASK_DAEMON" = "1" ] && _is_host_task_daemon_loaded; } \
       || _self_test_uses_repo_venv; then
      echo "ERROR: host venv sync failed (exit=${uv_sync_rc}): reverting (backend not restarted)" >&2
      revert_deploy
      release_deploy_lock || true
      exit 1
    else
      echo "WARN: host venv sync failed (host jobs may break)"
    fi
  fi
  # Pre-deploy offline import & config self-test: check researchdata-bridge whenever it is loaded in
  # launchd, and check research-host / host-task-daemon when requested via flags or affected
  # by PRE_FF..HEAD changes and loaded in launchd.
  if _is_bridge_loaded; then
    if ! run_bridge_self_test; then
      echo "ERROR: researchdata-bridge pre-deploy self-test failed: reverting (backend not restarted)" >&2
      revert_deploy
      release_deploy_lock || true
      exit 1
    fi
  else
    echo "researchdata-bridge (com.dalton.researchdata-bridge) is not loaded in launchd; skipping its pre-deploy self-test"
  fi
  if [ "$BRIDGE" = "1" ] || [ "$RESEARCH_HOST" = "1" ] || [ "$AUTO_RESEARCH_HOST" = "1" ]; then
    if _is_research_host_loaded; then
      research_host_loaded=1
      if ! run_research_host_self_test; then
        echo "ERROR: research-host pre-deploy self-test failed: reverting (backend not restarted)" >&2
        revert_deploy
        release_deploy_lock || true
        exit 1
      fi
    elif [ "$RESEARCH_HOST" = "1" ]; then
      echo "ERROR: --research-host requested, but com.dalton.research-host is not loaded in launchd: reverting (backend not restarted)" >&2
      revert_deploy
      release_deploy_lock || true
      exit 1
    else
      research_host_loaded=0
      echo "research-host (com.dalton.research-host) is not loaded in launchd; skipping self-test and restart"
    fi
  fi
  if [ "$BRIDGE" = "1" ] || [ "$AUTO_BRIDGE" = "1" ]; then
    if _is_bridge_loaded; then
      bridge_should_restart=1
    else
      bridge_should_restart=0
      if [ "$BRIDGE" = "1" ]; then
        echo "NOTE: --bridge: 旧研究数据桥 com.dalton.researchdata-bridge 未在 launchd 加载（已停用），跳过它的重启；研究宿主、alphaengine-mcp、宿主任务守护进程照常处理"
      else
        echo "researchdata-bridge (com.dalton.researchdata-bridge) is not loaded in launchd; skipping restart"
      fi
    fi
  fi
  if [ "$BRIDGE" = "1" ] || [ "$AUTO_HOST_TASK_DAEMON" = "1" ]; then
    if _is_host_task_daemon_loaded; then
      host_task_daemon_loaded=1
      _validate_host_task_daemon_timeouts
      if ! run_host_task_daemon_self_test; then
        echo "ERROR: host-task-daemon pre-deploy self-test failed: reverting (backend not restarted)" >&2
        revert_deploy
        release_deploy_lock || true
        exit 1
      fi
    else
      host_task_daemon_loaded=0
      echo "host-task-daemon (com.dalton.host-task-daemon) is not loaded in launchd; skipping self-test and restart"
    fi
  fi
  rel_dir=$(_frontend_releases_dir)

  if [ "${LOCAL_BUILD:-0}" = "1" ]; then
    # Local build fallback (--local-build): rebuild backend image (if inputs changed),
    # frontend/help bundle, and channel gateway (if changed) directly on this host.
    short_target="${TARGET:0:12}"
    short_target="${short_target:-deploy}"
    NEW_FRONTEND_RELEASE_ID="${short_target}-$(date -u +%Y%m%dT%H%M%SZ)-$$"
    ACTIVE_FRONTEND_RELEASE_DIR="${rel_dir}/${NEW_FRONTEND_RELEASE_ID}"
    if [ -e "$ACTIVE_FRONTEND_RELEASE_DIR" ] || [ -L "$ACTIVE_FRONTEND_RELEASE_DIR" ]; then
      echo "ERROR: frontend release directory already exists: ${ACTIVE_FRONTEND_RELEASE_DIR}: reverting (backend not restarted)" >&2
      ACTIVE_FRONTEND_RELEASE_DIR=""
      revert_deploy
      release_deploy_lock || true
      exit 1
    fi
    if ! _rebuild_backend_image_if_needed; then
      if [ "${IMAGE_PROMOTING_REACHED:-0}" = "1" ]; then
        echo "ERROR: backend image promotion failed after entering promoting stage: preserving pending image state file" >&2
        IMAGE_PRE_CONTAINER_FAILURE=0
      elif [ "${IMAGE_IMPORT_CLEANUP_UNCERTAIN:-0}" = "1" ]; then
        echo "ERROR: backend image import check container cleanup could not be confirmed (${ACTIVE_IMPORT_CHECK_CONTAINER:-unknown}): preserving pending image state file" >&2
        IMAGE_PRE_CONTAINER_FAILURE=0
      else
        echo "ERROR: backend image rebuild or import check failed: reverting (backend not restarted)" >&2
        IMAGE_PRE_CONTAINER_FAILURE=1
      fi
      revert_deploy
      release_deploy_lock || true
      exit 1
    fi
    # The build does not install: keep web/node_modules on the lockfile (sync5 changed it).
    (cd web && pnpm install --frozen-lockfile) >/dev/null 2>&1 || { echo "pnpm install failed: reverting"; revert_deploy; release_deploy_lock || true; exit 1; }
    local build_out_file=""
    build_out_file=$(mktemp "${TMPDIR:-/tmp}/dalton-fe-build.XXXXXX") || {
      echo "ERROR: failed to create temp output file for frontend build: reverting (backend not restarted)" >&2
      cleanup_frontend_staging || true
      revert_deploy
      release_deploy_lock || true
      exit 1
    }
    ACTIVE_STEP_OUT_FILE="$build_out_file"
    build_rc=0
    if _spawn_in_new_pgid "$build_out_file" bash scripts/dalton/build_frontend_prod.sh --require-supabase --out-dir "$ACTIVE_FRONTEND_RELEASE_DIR"; then
      wait "$ACTIVE_STEP_CHILD_PID" || build_rc=$?
      ACTIVE_STEP_CHILD_PID=""
      ACTIVE_STEP_PGID=""
    else
      build_rc=1
    fi
    out=$(cat "$build_out_file" 2>/dev/null || true)
    rm -f "$build_out_file"
    ACTIVE_STEP_OUT_FILE=""
    printf '%s\n' "$out" | grep -E "VITE_DALTON_AUTH=|OK:|ERROR|OVER BUDGET" || true
    # Here-string, not a pipe: under pipefail, grep -q stopping early on a long build log
    # SIGPIPEs printf and reads as a failed build (2026-11-17, #380 deploy).
    if [ "$build_rc" -ne 0 ] || ! grep -q "OK: Production bundle" <<<"$out" \
       || ! _is_servable_frontend_release_dir "$ACTIVE_FRONTEND_RELEASE_DIR"; then
      echo "frontend build failed: cleaning staging and reverting (backend not restarted)"
      cleanup_frontend_staging || true
      revert_deploy
      release_deploy_lock || true
      exit 1
    fi
  else
    # Default path: remote build already ran & verified artifacts before fast-forward.
    # If resumed from an older pre-ff script (REMOTE_BUILD_DONE != 1), run it here as fallback.
    local prep_rc=0 eff_target=""
    _prepare_backend_image_rebuild || prep_rc=$?
    if [ "$prep_rc" -eq 1 ]; then
      echo "ERROR: backend image rebuild preparation failed: reverting (backend not restarted)" >&2
      IMAGE_PRE_CONTAINER_FAILURE=1
      cleanup_frontend_staging || true
      cleanup_gateway_staging || true
      revert_deploy
      release_deploy_lock || true
      exit 1
    fi
    if [ "${REMOTE_BUILD_DONE:-0}" != "1" ]; then
      eff_target=$(git rev-parse HEAD 2>/dev/null || printf '%s' "${TARGET:-}")
      if ! _run_remote_build_and_verify "$eff_target"; then
        [ "${IMAGE_REBUILD_NEEDED:-0}" = "1" ] && IMAGE_PRE_CONTAINER_FAILURE=1
        [ "$DEPLOY_GATEWAY" = "1" ] && GATEWAY_BUILD_FAILED=1
        cleanup_frontend_staging || true
        cleanup_gateway_staging || true
        revert_deploy
        release_deploy_lock || true
        exit 1
      fi
    fi
    if [ "${IMAGE_REBUILD_NEEDED:-0}" = "1" ]; then
      if ! _verify_and_promote_backend_candidate; then
        if [ "${IMAGE_PROMOTING_REACHED:-0}" = "1" ]; then
          echo "ERROR: backend image promotion failed after entering promoting stage: preserving pending image state file" >&2
          IMAGE_PRE_CONTAINER_FAILURE=0
        elif [ "${IMAGE_IMPORT_CLEANUP_UNCERTAIN:-0}" = "1" ]; then
          echo "ERROR: backend image import check container cleanup could not be confirmed (${ACTIVE_IMPORT_CHECK_CONTAINER:-unknown}): preserving pending image state file" >&2
          IMAGE_PRE_CONTAINER_FAILURE=0
        else
          echo "ERROR: backend image import check failed after remote build: reverting (backend not restarted)" >&2
          IMAGE_PRE_CONTAINER_FAILURE=1
        fi
        cleanup_frontend_staging || true
        cleanup_gateway_staging || true
        revert_deploy
        release_deploy_lock || true
        exit 1
      fi
    fi
  fi
  if ! _finalize_frontend_version_manifest "$ACTIVE_FRONTEND_RELEASE_DIR" "$NEW_FRONTEND_RELEASE_ID" 0; then
    echo "ERROR: failed to finalize frontend version.json manifest: reverting (backend not restarted)" >&2
    cleanup_frontend_staging || true
    revert_deploy
    release_deploy_lock || true
    exit 1
  fi
  if ! _record_own_frontend_assets "$ACTIVE_FRONTEND_RELEASE_DIR"; then
    echo "ERROR: failed to record frontend asset manifest: reverting (backend not restarted)" >&2
    cleanup_frontend_staging || true
    revert_deploy
    release_deploy_lock || true
    exit 1
  fi
  if [ -n "${PREV_FRONTEND_RELEASE_ID:-}" ] && [ -d "${rel_dir}/${PREV_FRONTEND_RELEASE_ID}" ]; then
    if ! _carry_over_hashed_assets "${rel_dir}/${PREV_FRONTEND_RELEASE_ID}" "$ACTIVE_FRONTEND_RELEASE_DIR"; then
      echo "ERROR: failed to carry over previous hashed assets: reverting (backend not restarted)" >&2
      cleanup_frontend_staging || true
      revert_deploy
      release_deploy_lock || true
      exit 1
    fi
  fi
  if [ "$DEPLOY_GATEWAY" = "1" ] && [ "${LOCAL_BUILD:-0}" = "1" ]; then
    echo "$(date '+%T') building channel gateway in staging"
    if ! build_gateway_staging; then
      GATEWAY_BUILD_FAILED=1
      echo "gateway build failed (网关未切换，生产目录未改动): cleaning staging and reverting (backend not restarted)"
      revert_deploy
      release_deploy_lock || true
      exit 1
    fi
  fi
  # Legacy --wait-full-idle mode re-checks full idle before migration/bridge checks.
  # Default backend drain mode runs after migration, env, --bridge, and compose checks,
  # immediately before backend restart so interrupted-work reporting is fresh and
  # pre-restart check failures never enter drain mode unnecessarily.
  if [ "$WAIT_FULL_IDLE" = "1" ]; then
    local pre_restart_busy_sql="" combined_busy_sql=""
    if ! pre_restart_busy_sql="$(_pre_restart_busy_sql)"; then
      echo "ERROR: failed to load backend_busy_threads.sql: reverting (backend not restarted)" >&2
      revert_deploy
      release_deploy_lock || true
      exit 1
    fi
    combined_busy_sql="SELECT (${pre_restart_busy_sql}) + (SELECT count(*) FROM subagent_runs WHERE status='in_progress')"
    busy() { [ "$(docker exec "${WAIT_BACKEND_IDLE_POSTGRES_CONTAINER:-dalton-langalpha-postgres-1}" psql -U postgres -d postgres -Atc "$combined_busy_sql")" != "0" ]; }
    while busy; do echo "$(date '+%T') work started during backup/build; waiting for idle again"; bash "$WAIT_IDLE_SCRIPT" || { echo "still busy: reverting (backend not restarted)"; revert_deploy; release_deploy_lock || true; exit 1; }; done
  fi

  if ! check_clean_migration_dirs; then
    echo "ERROR: pre-restart migration directory check failed (migration directories changed after pre-backup check): reverting (backend not restarted)" >&2
    revert_deploy
    release_deploy_lock || true
    exit 1
  fi
  if ! pre_restart_heads=$(target_migration_heads HEAD); then
    echo "ERROR: pre-restart migration head check failed for HEAD: reverting (backend not restarted)" >&2
    revert_deploy
    release_deploy_lock || true
    exit 1
  fi
  if [ "$pre_restart_heads" != "$target_heads" ]; then
    echo "ERROR: pre-restart migration heads (${pre_restart_heads}) differ from pre-backup target heads (${target_heads}): reverting (backend not restarted)" >&2
    revert_deploy
    release_deploy_lock || true
    exit 1
  fi

  if ! ensure_everflow_host_platform_env "${REPO_ROOT}/.env"; then
    echo "ERROR: DALTON_HOST_PLATFORM check failed: reverting (backend not restarted)" >&2
    revert_deploy
    release_deploy_lock || true
    exit 1
  fi

  if [ "$research_host_loaded" = "1" ] || [ "$BRIDGE" = "1" ] || [ "$bridge_should_restart" = "1" ] || [ "$host_task_daemon_loaded" = "1" ] || [ "${AUTO_ALPHAENGINE_MCP:-0}" = "1" ]; then
    if [ "$NO_WAIT_LONG_TASKS" != "1" ]; then
      _wait_running_automations_before_host_restart
    fi
    if [ "$research_host_loaded" = "1" ]; then
      if ! EXPECTED_GUIDEPOINT_OWNER=$(_resolve_expected_guidepoint_owner); then
        echo "ERROR: cannot confirm Guidepoint ownership before restarting research-host: reverting (backend not restarted)" >&2
        revert_deploy
        release_deploy_lock || true
        exit 1
      fi
      echo "$(date '+%T') draining and restarting research-host (expected_guidepoint_owner=${EXPECTED_GUIDEPOINT_OWNER})"
      RESEARCH_HOST_PRE_RESTART_PID=$(_get_launchd_service_pid "com.dalton.research-host" || true)
      local _rh_drain_rc=0
      drain_research_host || _rh_drain_rc=$?
      if [ "$_rh_drain_rc" -ne 0 ]; then
        if [ "${RESEARCH_HOST_DRAINED:-0}" = "1" ]; then
          if ! _ensure_research_host_not_draining; then
            HOST_DAEMON_UNDRAIN_FAILED=1
            echo "ERROR: research-host undrain could not be confirmed after drain failure (state=${RESEARCH_HOST_UNDRAIN_STATE:-unknown}); recorded pending restart" >&2
          fi
        fi
        _add_pending_host_restart "research_host" || echo "WARN: failed to record pending restart for research_host" >&2
        RESEARCH_HOST_TOUCHED=0
        RESEARCH_HOST_SKIPPED=1
        echo "WARN: 研究宿主排空失败或超时（rc=${_rh_drain_rc}），本次跳过重启（仍运行旧代码），已记录待重启（$(_pending_host_restarts_file)），下次部署将自动重试"
      else
        RESEARCH_HOST_RESTART_INITIATED=1
        RESEARCH_HOST_TOUCHED=1
        local _ks_rc=0 _post_ks_pid="" _pid_wait_rc=0
        launchctl kickstart -k "gui/$(id -u)/com.dalton.research-host" || _ks_rc=$?
        if [ "$_ks_rc" -ne 0 ]; then
          _post_ks_pid=$(_get_launchd_service_pid "com.dalton.research-host" || true)
          if [ -n "$RESEARCH_HOST_PRE_RESTART_PID" ] && [ -n "$_post_ks_pid" ] && [ "$_post_ks_pid" != "$RESEARCH_HOST_PRE_RESTART_PID" ]; then
            RESEARCH_HOST_REPLACED=1
            RESEARCH_HOST_REPLACEMENT_STATE="replaced"
            RESEARCH_HOST_RESTARTED=1
          elif [ -n "$RESEARCH_HOST_PRE_RESTART_PID" ] && [ "$_post_ks_pid" = "$RESEARCH_HOST_PRE_RESTART_PID" ]; then
            RESEARCH_HOST_REPLACED=0
            RESEARCH_HOST_REPLACEMENT_STATE="unchanged"
          else
            RESEARCH_HOST_REPLACED=0
            RESEARCH_HOST_REPLACEMENT_STATE="unknown"
          fi
          echo "ERROR: research-host kickstart failed (exit=${_ks_rc}, replaced=${RESEARCH_HOST_REPLACED}, state=${RESEARCH_HOST_REPLACEMENT_STATE}): reverting" >&2
          revert_deploy
          release_deploy_lock || true
          exit 1
        fi
        _pid_wait_rc=0
        _post_ks_pid=$(_wait_research_host_new_pid "$RESEARCH_HOST_PRE_RESTART_PID") || _pid_wait_rc=$?
        if [ "$_pid_wait_rc" -eq 1 ]; then
          RESEARCH_HOST_REPLACED=0
          RESEARCH_HOST_REPLACEMENT_STATE="unchanged"
          echo "ERROR: research-host kickstart returned 0 but process PID did not change (still ${RESEARCH_HOST_PRE_RESTART_PID}): reverting" >&2
          revert_deploy
          release_deploy_lock || true
          exit 1
        elif [ "$_pid_wait_rc" -ne 0 ] || [ -z "$_post_ks_pid" ]; then
          RESEARCH_HOST_REPLACED=0
          RESEARCH_HOST_REPLACEMENT_STATE="unknown"
          echo "ERROR: research-host kickstart returned 0 but could not confirm a new PID (pre_pid=${RESEARCH_HOST_PRE_RESTART_PID:-unknown}, state=unknown): reverting" >&2
          revert_deploy
          release_deploy_lock || true
          exit 1
        fi
        RESEARCH_HOST_REPLACED=1
        RESEARCH_HOST_REPLACEMENT_STATE="replaced"
        RESEARCH_HOST_RESTARTED=1
        RESEARCH_HOST_POST_RESTART_PID="$_post_ks_pid"
        RESEARCH_HOST_DRAINED=0
        if ! wait_research_host_health; then
          echo "ERROR: research-host health check failed: reverting" >&2
          revert_deploy
          release_deploy_lock || true
          exit 1
        fi
        _clear_pending_host_restart "research_host" || true
      fi
    fi
    if [ "$BRIDGE" = "1" ] || [ "${AUTO_ALPHAENGINE_MCP:-0}" = "1" ]; then
      if _is_launchd_service_loaded "com.dalton.alphaengine-mcp"; then
        echo "$(date '+%T') restarting alphaengine-mcp"
        ALPHAENGINE_MCP_TOUCHED=1
        if ! launchctl kickstart -k "gui/$(id -u)/com.dalton.alphaengine-mcp"; then
          echo "ERROR: alphaengine-mcp kickstart failed: reverting" >&2
          revert_deploy
          release_deploy_lock || true
          exit 1
        fi
        if ! wait_alphaengine_mcp_health; then
          echo "ERROR: alphaengine-mcp health check failed: reverting" >&2
          revert_deploy
          release_deploy_lock || true
          exit 1
        fi
        _clear_pending_host_restart "alphaengine_mcp" || true
        launchctl list | grep alphaengine-mcp || true
      fi
    fi
    if [ "$bridge_should_restart" = "1" ]; then
      # An automation may have started while research-host restarted.
      if [ "$NO_WAIT_LONG_TASKS" != "1" ]; then
        _wait_running_automations_before_host_restart
      fi
      echo "$(date '+%T') draining and restarting researchdata-bridge"
      local _br_pre_pid="" _br_drain_rc=0
      _br_pre_pid=$(_get_launchd_service_pid "com.dalton.researchdata-bridge" || true)
      drain_bridge || _br_drain_rc=$?
      if [ "$_br_drain_rc" -ne 0 ]; then
        if [ "${BRIDGE_DRAINED:-0}" = "1" ]; then
          if ! undrain_bridge; then
            HOST_DAEMON_UNDRAIN_FAILED=1
            echo "ERROR: researchdata-bridge undrain did not confirm active state; check :${BRIDGE_PORT}/healthz" >&2
          fi
        fi
        _add_pending_host_restart "bridge" || echo "WARN: failed to record pending restart for bridge" >&2
        BRIDGE_TOUCHED=0
        BRIDGE_SKIPPED=1
        echo "WARN: 研究数据桥排空失败或超时，本次跳过重启（仍运行旧代码），已记录待重启（$(_pending_host_restarts_file)），下次部署将自动重试"
      else
        BRIDGE_TOUCHED=1
        local _br_ks_rc=0 _br_post_pid="" _br_still_alive=0
        launchctl kickstart -k "gui/$(id -u)/com.dalton.researchdata-bridge" || _br_ks_rc=$?
        if [ "$_br_ks_rc" -ne 0 ]; then
          _br_post_pid=$(_get_launchd_service_pid "com.dalton.researchdata-bridge" || true)
          if [ -n "$_br_post_pid" ] && { [ -z "$_br_pre_pid" ] || [ "$_br_post_pid" = "$_br_pre_pid" ]; }; then
            _br_still_alive=1
          elif curl -q -sS --max-time 3 --noproxy '*' "http://127.0.0.1:${BRIDGE_PORT}/healthz" >/dev/null 2>&1; then
            _br_still_alive=1
          fi
          if [ "$_br_still_alive" = "1" ]; then
            if ! undrain_bridge; then
              echo "WARN: researchdata-bridge undrain after failed kickstart did not confirm active state" >&2
            fi
          fi
          _add_pending_host_restart "bridge" || echo "WARN: failed to record pending restart for bridge" >&2
          echo "WARN: researchdata-bridge kickstart failed (exit=${_br_ks_rc}); recorded bridge as pending restart ($(_pending_host_restarts_file))" >&2
          echo "ERROR: researchdata-bridge kickstart failed: reverting" >&2
          revert_deploy
          release_deploy_lock || true
          exit 1
        fi
        BRIDGE_DRAINED=0
        if ! wait_bridge_health; then
          echo "ERROR: researchdata-bridge health check failed: reverting" >&2
          revert_deploy
          release_deploy_lock || true
          exit 1
        fi
        _clear_pending_host_restart "bridge" || true
        launchctl list | grep researchdata-bridge || true
      fi
    fi
    if [ "$host_task_daemon_loaded" = "1" ]; then
      echo "$(date '+%T') draining and restarting host-task-daemon"
      if ! drain_host_task_daemon; then
        if [ "${HOST_TASK_DAEMON_DRAINED:-0}" = "0" ]; then
          echo "WARN: host-task-daemon drain request was not accepted; skipping undrain" >&2
        elif ! undrain_host_task_daemon; then
          HOST_DAEMON_UNDRAIN_FAILED=1
          echo "ERROR: host-task-daemon undrain did not confirm active state; check :${HOST_TASK_DAEMON_PORT}/healthz" >&2
        fi
        _add_pending_host_restart "host_task_daemon" || echo "WARN: failed to record pending restart for host_task_daemon" >&2
        HOST_TASK_DAEMON_TOUCHED=0
        HOST_TASK_DAEMON_SKIPPED=1
        echo "WARN: 宿主数据任务守护进程有任务在跑，本次不重启，仍运行旧代码（已记录待重启: $(_pending_host_restarts_file)，下次部署将自动重试）"
      else
        if ! launchctl kickstart -k "gui/$(id -u)/com.dalton.host-task-daemon"; then
          echo "ERROR: host-task-daemon kickstart failed: reverting" >&2
          revert_deploy
          release_deploy_lock || true
          exit 1
        fi
        HOST_TASK_DAEMON_TOUCHED=1
        HOST_TASK_DAEMON_RESTARTED=1
        HOST_TASK_DAEMON_DRAINED=0
        if ! wait_host_task_daemon_health; then
          echo "ERROR: host-task-daemon health check failed: reverting" >&2
          revert_deploy
          release_deploy_lock || true
          exit 1
        fi
        _clear_pending_host_restart "host_task_daemon" || true
        launchctl list | grep host-task-daemon || true
      fi
    fi
    if [ "$WAIT_FULL_IDLE" = "1" ] && { [ "$research_host_loaded" = "1" ] || [ "$BRIDGE" = "1" ] || [ "$bridge_should_restart" = "1" ] || [ "$host_task_daemon_loaded" = "1" ] || [ "${AUTO_ALPHAENGINE_MCP:-0}" = "1" ]; }; then
      # Re-check backend idle AFTER research-host & researchdata-bridge are ready and BEFORE touching backend
      # (legacy --wait-full-idle mode only; in drain mode backend drain is already active).
      while busy; do
        echo "$(date '+%T') work started during research-host/bridge restart; waiting for idle again"
        bash "$WAIT_IDLE_SCRIPT" || {
          echo "still busy after research-host/bridge restart: reverting (backend not restarted)"
          revert_deploy
          release_deploy_lock || true
          exit 1
        }
      done
    fi
  fi

  local _crawler_svc_rc=0
  if [ "$IMAGE_REBUILT" = "1" ]; then
    if ! _verify_backend_crawler_compose_config "${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG}"; then
      echo "ERROR: compose config verification failed before backend/crawler recreate: reverting (backend not restarted)" >&2
      revert_deploy
      release_deploy_lock || true
      exit 1
    fi
  else
    _compose_has_crawler_strict || _crawler_svc_rc=$?
    if [ "$_crawler_svc_rc" -eq 2 ]; then
      echo "ERROR: compose config --services failed before restarting backend/crawler: reverting (backend not restarted)" >&2
      revert_deploy
      release_deploy_lock || true
      exit 1
    fi
    if [ "$RECREATE" = "1" ]; then
      if ! _verify_backend_crawler_compose_config "${BACKEND_IMAGE_REPO}:${BACKEND_IMAGE_TAG}"; then
        echo "ERROR: compose config verification failed before --recreate: reverting (backend not restarted)" >&2
        revert_deploy
        release_deploy_lock || true
        exit 1
      fi
    fi
  fi

  # Default backend drain runs right before touching backend containers (after migration,
  # env, --bridge, and compose checks) so no new automatic work starts and the
  # interrupted-work summary reflects live state at restart time.
  if [ "$WAIT_FULL_IDLE" != "1" ]; then
    if [ "$NO_WAIT_LONG_TASKS" != "1" ]; then
      _wait_long_tasks_before_drain
    fi
    if ! _drain_backend_before_restart; then
      echo "ERROR: backend drain failed to start: reverting (backend not restarted)" >&2
      revert_deploy
      release_deploy_lock || true
      exit 1
    fi
  fi

  if [ "$IMAGE_REBUILT" = "1" ]; then
    BACKEND_TOUCHED=1
    CRAWLER_TOUCHED=1
    echo "$(date '+%T') image rebuilt; force-recreating backend and crawler containers"
    if ! recreate_backend_and_crawler; then
      echo "ERROR: backend/crawler container recreate after image rebuild failed: reverting"
      revert_deploy
      release_deploy_lock || true
      exit 1
    fi
  else
    BACKEND_TOUCHED=1
    if ! apply_backend; then
      echo "ERROR: backend restart/recreate failed: reverting"
      revert_deploy
      release_deploy_lock || true
      exit 1
    fi
    # P6b crawler service: same image as the backend, code from bind mounts, so a restart picks up the ff.
    # --recreate also re-reads its compose definition; --no-build because it never has its own build.
    if [ "$_crawler_svc_rc" -eq 0 ]; then
      CRAWLER_TOUCHED=1
      if ! apply_crawler; then
        echo "ERROR: crawler restart/recreate failed: reverting"
        revert_deploy
        release_deploy_lock || true
        exit 1
      fi
    fi
  fi
  if [ "$RECREATE_EDGE" = "1" ]; then
    local pre_rec_mount="" pre_rec_rc=0 target_rel_type="" target_rel_src="" target_rel_dst="" target_cur_link="" target_cur_id=""
    pre_rec_mount=$(_validate_edge_standard_mounts) || pre_rec_rc=$?
    if [ "$pre_rec_rc" -eq 1 ]; then
      echo "ERROR: refusing to recreate edge due to unsupported mount configuration (keeping existing edge mount): reverting" >&2
      revert_deploy
      release_deploy_lock || true
      exit 1
    fi
    if [ "$pre_rec_rc" -eq 0 ] && [ -n "$pre_rec_mount" ]; then
      IFS='|' read -r target_rel_type target_rel_src target_rel_dst <<<"$pre_rec_mount"
      if [ "$target_rel_dst" = "/srv-releases" ]; then
        target_cur_link="${target_rel_src}/current"
        target_cur_id=""
        if [ -L "$target_cur_link" ]; then
          target_cur_id=$(readlink "$target_cur_link" 2>/dev/null || true)
          _is_valid_frontend_release_id "$target_cur_id" || target_cur_id=""
        fi
        if [ -z "$target_cur_id" ] || ! _is_servable_frontend_release_dir "${target_rel_src}/${target_cur_id}"; then
          echo "ERROR: refusing to recreate edge onto /srv-releases because ${target_cur_link} is missing or unservable (keeping existing edge mount): reverting" >&2
          revert_deploy
          release_deploy_lock || true
          exit 1
        fi
      fi
    fi
    echo "$(date '+%T') edge config or live mount changed; recreating edge"
    EDGE_TOUCHED=1
    if ! recreate_edge; then
      echo "ERROR: edge recreate failed: reverting"
      revert_deploy
      release_deploy_lock || true
      exit 1
    fi
  fi

  if ! wait_backend_health; then
    echo "ERROR: backend health check failed: reverting"
    revert_deploy
    release_deploy_lock || true
    exit 1
  fi
  if [ "${BACKEND_DRAIN_STARTED:-0}" = "1" ]; then
    _stop_backend_drain || true
  fi
  cur=$(docker exec dalton-langalpha-backend-1 sh -c "cd /app && uv run alembic -c src/dalton/alembic.ini current 2>/dev/null" | tail -1 || true); echo "dalton migration: $cur"
  [ -n "$EXPECT" ] && { case "$cur" in "$EXPECT"*) echo "migration ok";; *) echo "MIGRATION MISMATCH (expected $EXPECT)";; esac; }
  if [ "$DEPLOY_GATEWAY" = "1" ]; then
    echo "$(date '+%T') switching channel gateway from staging"
    if ! switch_gateway_from_staging; then
      cleanup_frontend_staging || true
      cur_head=$(git rev-parse HEAD 2>/dev/null || echo unknown)
      if [ "${GATEWAY_SWITCH_RESTORE_FAILED:-0}" = "1" ] || [ ! -f "$(_gateway_dir)/dist/index.mjs" ] || [ ! -d "$(_gateway_dir)/node_modules" ]; then
        echo "ERROR: channel-gateway switch from staging failed and recovery left incomplete state: preserving staging and backup directories"
        _print_gateway_rollback_instructions \
          "$cur_head" \
          "失败（切换中途失败且内部恢复未完成，已保留构建与备份目录）" \
          "跳过（未重启网关）" \
          "跳过（未重启网关）" \
          "$(_describe_gateway_disk_state 0 "$cur_head")"
      else
        echo "ERROR: channel-gateway switch from staging failed (网关未切换): cleaning staging"
        cleanup_gateway_staging || true
        _print_gateway_rollback_instructions \
          "$cur_head" \
          "跳过（切换未完成，生产目录保持上一版完整状态）" \
          "跳过（未重启网关）" \
          "跳过（未重启网关）" \
          "$(_describe_gateway_disk_state 1 "$cur_head")"
      fi
      release_deploy_lock || true
      exit 1
    fi
    if ! verify_gateway_production_import; then
      cleanup_frontend_staging || true
      echo "ERROR: channel-gateway production import check failed: rolling back gateway only"
      rollback_gateway_only 0
      release_deploy_lock || true
      exit 1
    fi
    echo "$(date '+%T') restarting channel gateway"
    if ! launchctl kickstart -k "gui/$(id -u)/com.dalton.channel-gateway"; then
      cleanup_frontend_staging || true
      echo "ERROR: channel-gateway kickstart failed: rolling back gateway only"
      rollback_gateway_only 1
      release_deploy_lock || true
      exit 1
    fi
    if ! wait_gateway_health; then
      cleanup_frontend_staging || true
      echo "ERROR: channel-gateway health check failed: rolling back gateway only"
      rollback_gateway_only 1
      release_deploy_lock || true
      exit 1
    fi
    if [ -n "$TARGET_GATEWAY_TREE" ]; then
      if _write_gateway_deployed_tree "$TARGET_GATEWAY_TREE"; then
        gw_tree_write_ok=1
      else
        echo "WARN: failed to record deployed gateway tree hash in $(_gateway_deployed_tree_file); keeping $(_gateway_pending_file)" >&2
      fi
    fi
    prune_old_gateway_releases
  fi
  docker inspect dalton-langalpha-backend-1 -f 'backend mem_limit={{.HostConfig.Memory}}'
  if ! wait_crawler_health; then
    echo "ERROR: crawler health check failed: reverting"
    revert_deploy
    release_deploy_lock || true
    exit 1
  fi
  if [ "$RECREATE_EDGE" = "1" ]; then
    if ! wait_edge_ready; then
      echo "ERROR: edge not responding with '${EDGE_HEALTH_EXPECTED_BODY}' (HTTP 200) on 127.0.0.1:${EDGE_PORT}/__edge_health within ${EDGE_WAIT_TIMEOUT}s: reverting"
      revert_deploy
      release_deploy_lock || true
      exit 1
    fi
  fi
  expected_build=$(_read_frontend_build_id "$ACTIVE_FRONTEND_RELEASE_DIR" || true)
  expected_release=$(_read_frontend_release_tag "$ACTIVE_FRONTEND_RELEASE_DIR" || true)
  if [ -z "$expected_build" ] || [ -z "$expected_release" ]; then
    echo "ERROR: cannot read build/release id from ${ACTIVE_FRONTEND_RELEASE_DIR}/version.json: reverting" >&2
    cleanup_frontend_staging || true
    revert_deploy
    release_deploy_lock || true
    exit 1
  fi
  echo "$(date '+%T') atomically switching web/releases/current -> ${NEW_FRONTEND_RELEASE_ID} (build=${expected_build}, release=${expected_release})"
  if ! switch_frontend_from_staging; then
    echo "ERROR: frontend switch failed: reverting"
    cleanup_frontend_staging || true
    revert_deploy
    release_deploy_lock || true
    exit 1
  fi
  if ! run_public_edge_check "$expected_build" "$(_frontend_current_link)" "$expected_release"; then
    echo "ERROR: public edge check failed: reverting"
    revert_deploy
    release_deploy_lock || true
    exit 1
  fi
  prune_old_frontend_releases "$FRONTEND_KEEP_RELEASES" || echo "WARN: failed to prune old frontend releases" >&2
  if [ "$DEPLOY_GATEWAY" = "1" ] && [ "$gw_tree_write_ok" = "1" ]; then
    if ! _clear_gateway_pending; then
      echo "WARN: failed to remove $(_gateway_pending_file)" >&2
    fi
  fi
  local _state_cleanup_failed=0
  if [ "${IMAGE_REBUILT:-0}" = "1" ]; then
    if ! _clear_pending_backend_image_state; then
      _state_cleanup_failed=1
      echo "ERROR: 服务已发布、状态清理未完成 — 全部服务健康与公网检查均已通过，但无法确认删除状态文件 $(_pending_backend_image_state_file)；请检查目录权限后手工删除该文件再进行下次部署。" >&2
    fi
  fi
  if [ "${BACKEND_DRAIN_STARTED:-0}" = "1" ]; then
    _stop_backend_drain || true
  fi
  if [ "${RESEARCH_HOST_SKIPPED:-0}" = "1" ] || [ "${BRIDGE_SKIPPED:-0}" = "1" ] || [ "${HOST_TASK_DAEMON_SKIPPED:-0}" = "1" ]; then
    echo "WARN: 本次部署跳过部分宿主机常驻进程重启，待重启列表=$(_list_pending_host_restarts)（状态文件: $(_pending_host_restarts_file)），下次部署将自动重试"
  fi
  if [ "${HOST_DAEMON_UNDRAIN_FAILED:-0}" = "1" ]; then
    echo "ERROR: 部署未完全成功 — 至少一个宿主机常驻进程解除排空未确认，已记入待重启（$(_pending_host_restarts_file)），请立即核验 /healthz 与 /admin/drain 状态" >&2
  fi
  _format_deploy_record "$(git rev-parse HEAD 2>/dev/null || echo unknown)"
  release_deploy_lock || true
  trap - EXIT INT TERM
  if [ "$_state_cleanup_failed" = "1" ] || [ "${HOST_DAEMON_UNDRAIN_FAILED:-0}" = "1" ]; then
    exit 1
  fi
  _check_post_deploy_data_assets_drift || true
}

_resolve_first_rollout_pre_ff() {
  local explicit_sha="${1:-}" cand=""
  if [ -n "$explicit_sha" ]; then
    if ! cand=$(git rev-parse --verify "${explicit_sha}^{commit}" 2>/dev/null); then
      echo "ERROR: --pre-ff commit not found: ${explicit_sha}" >&2
      return 1
    fi
    if ! _commit_mounts_legacy_dist "$cand"; then
      echo "ERROR: --pre-ff commit ${cand} does not bind-mount this checkout's web/dist -> /srv (with deploy/dalton/Caddyfile) in docker-compose.dalton.yml" >&2
      return 1
    fi
    printf '%s' "$cand"
    return 0
  fi
  while IFS= read -r cand; do
    [ -n "$cand" ] || continue
    if _commit_mounts_legacy_dist "$cand"; then
      printf '%s' "$cand"
      return 0
    fi
  done <<EOF
$(git rev-list -n 50 HEAD~1 2>/dev/null || true)
EOF
  echo "ERROR: could not find a PRE_FF ancestor bind-mounting web/dist -> /srv (pass --pre-ff <sha>)" >&2
  return 1
}

_extract_edge_image_from_compose_yaml() {
  local edge_cfg="${1:-}" py=""
  [ -n "$edge_cfg" ] || { printf '%s' "caddy:2.9.1-alpine"; return 0; }
  py=$(_resolve_deploy_python 2>/dev/null || true)
  if [ -z "$py" ]; then
    printf '%s' "caddy:2.9.1-alpine"
    return 0
  fi
  "$py" - "$edge_cfg" <<'PY'
import re, sys
for line in sys.argv[1].splitlines():
    m = re.match(r'^\s*image:\s*["\']?([^"\'\s#]+)["\']?\s*(?:#.*)?$', line)
    if m:
        print(m.group(1), end="")
        sys.exit(0)
print("caddy:2.9.1-alpine", end="")
PY
}

_validate_caddyfile_with_edge_image() {
  local cf="${1:-}" edge_image="${2:-caddy:2.9.1-alpine}" out="" rc=0
  [ -s "$cf" ] || return 1
  out=$(docker run --rm --entrypoint caddy -v "${cf}:/etc/caddy/Caddyfile:ro" "$edge_image" validate --config /etc/caddy/Caddyfile --adapter caddyfile 2>&1) || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "ERROR: rollback Caddyfile failed 'caddy validate' with ${edge_image}: ${out}" >&2
    return 1
  fi
  return 0
}

FIRST_ROLLOUT_ROLLBACK_DIR=""

_first_rollout_rollbacks_root() {
  printf '%s/.first-rollout-rollback' "$(_frontend_releases_dir)"
}

_allocate_first_rollout_rollback_dir() {
  local rb_root="" ts="" seq=1 cand=""
  rb_root=$(_first_rollout_rollbacks_root)
  mkdir -p "$rb_root" || return 1
  ts="$(date -u +%Y%m%dT%H%M%SZ)"
  while [ "$seq" -le 999 ]; do
    cand="${rb_root}/attempt-${ts}-$$-${seq}"
    if mkdir "$cand" 2>/dev/null; then
      printf '%s' "$cand"
      return 0
    fi
    seq=$((seq + 1))
  done
  echo "ERROR: failed to allocate unique rollback snapshot directory under ${rb_root}" >&2
  return 1
}

# Returns 0 if any container (running or stopped) bind-mounts a path inside `target_dir`,
# OR if container mount inspection fails (fail-closed so active snapshots are never deleted).
# Returns 1 only when inspection succeeds and confirms NO container binds `target_dir`.
_first_rollout_rollback_dir_is_bound() {
  local target_dir="${1:-}" cids="" mounts="" py="" rc=0
  [ -n "$target_dir" ] || return 1
  cids=$(docker ps -aq 2>/dev/null) || rc=$?
  if [ "$rc" -ne 0 ]; then
    return 0
  fi
  [ -n "$cids" ] || return 1
  # shellcheck disable=SC2086
  mounts=$(docker inspect -f '{{range .Mounts}}{{.Source}}{{"\n"}}{{end}}' $cids 2>/dev/null) || rc=$?
  if [ "$rc" -ne 0 ]; then
    return 0
  fi
  [ -n "$mounts" ] || return 1
  py=$(_resolve_deploy_python 2>/dev/null || true)
  [ -n "$py" ] || return 0
  "$py" - "$target_dir" "$mounts" <<'PY'
import os
import sys

target_real = os.path.realpath(sys.argv[1])
for raw in sys.argv[2].splitlines():
    src = raw.strip()
    if not src:
        continue
    # Support mock inspect lines formatted as `type|src->dst` or `src->dst` as well as plain `src`.
    if "->" in src:
        src = src.rsplit("->", 1)[0]
        if "|" in src:
            src = src.split("|", 1)[1]
    src = src.strip()
    if not src:
        continue
    src_real = os.path.realpath(src)
    try:
        if os.path.commonpath([src_real, target_real]) == target_real:
            sys.exit(0)
    except ValueError:
        continue
sys.exit(1)
PY
}

_cleanup_unused_first_rollout_rollbacks() {
  local rb_root="" cand=""
  rb_root=$(_first_rollout_rollbacks_root)
  [ -d "$rb_root" ] || return 0
  for cand in "${rb_root}"/attempt-*; do
    [ -e "$cand" ] || continue
    if ! _first_rollout_rollback_dir_is_bound "$cand"; then
      rm -rf "$cand" 2>/dev/null || true
    fi
  done
  return 0
}

_prepare_first_rollout_rollback() {
  local pre_ff_sha="${1:-}" rollback_dir="" attempt_name="" snap_rel="" f="" py="" proj="" ext_idx=0 rel_f="" dest_f=""
  local resolved_cfg="" edge_cfg="" parsed_mounts="" explicit_cf=0 rollback_edge_image=""
  local -a pre_args=() copied_compose_files=() frozen_args=()
  _has_explicit_compose_file_setting && explicit_cf=1
  if ! rollback_dir=$(_allocate_first_rollout_rollback_dir); then
    echo "ERROR: failed to create rollback snapshot directory under $(_first_rollout_rollbacks_root)" >&2
    return 1
  fi
  FIRST_ROLLOUT_ROLLBACK_DIR="$rollback_dir"
  attempt_name=$(basename "$rollback_dir")
  snap_rel="./web/releases/.first-rollout-rollback/${attempt_name}/Caddyfile"
  if ! git show "${pre_ff_sha}:deploy/dalton/Caddyfile" > "${rollback_dir}/Caddyfile" 2>/dev/null \
     || [ ! -s "${rollback_dir}/Caddyfile" ]; then
    echo "ERROR: failed to extract ${pre_ff_sha}:deploy/dalton/Caddyfile for edge rollback" >&2
    return 1
  fi
  proj=$(_edge_compose_project_name || true)
  if [ -n "$proj" ]; then
    pre_args+=(-p "$proj")
    frozen_args+=(-p "$proj")
    printf '%s\n' "$proj" > "${rollback_dir}/project.name" || return 1
  fi
  pre_args+=(--project-directory "$REPO_ROOT")
  frozen_args+=(--project-directory "$REPO_ROOT")
  if [ -f "${REPO_ROOT}/.env" ]; then
    pre_args+=(--env-file "${REPO_ROOT}/.env")
  fi
  py=$(_resolve_deploy_python) || return 1
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    dest_f=""
    case "$f" in
      /*)
        rel_f=$("$py" - "$REPO_ROOT" "$f" <<'PY'
import os, sys
root = os.path.realpath(sys.argv[1])
path = os.path.realpath(sys.argv[2])
try:
    rel = os.path.relpath(path, root)
except ValueError:
    rel = ""
if rel and not rel.startswith("..") and not os.path.isabs(rel):
    print(rel, end="")
PY
        )
        if [ -n "$rel_f" ] && git cat-file -e "${pre_ff_sha}:${rel_f}" 2>/dev/null; then
          dest_f="${rollback_dir}/${rel_f}"
          mkdir -p "$(dirname "$dest_f")" || return 1
          git show "${pre_ff_sha}:${rel_f}" > "$dest_f" 2>/dev/null || return 1
        elif [ -f "$f" ] && [ -r "$f" ]; then
          ext_idx=$((ext_idx + 1))
          dest_f="${rollback_dir}/ext-${ext_idx}-$(basename "$f")"
          cp "$f" "$dest_f" || return 1
        else
          echo "ERROR: explicit compose file unavailable for rollback snapshot: ${f}" >&2
          return 1
        fi
        ;;
      *)
        if git cat-file -e "${pre_ff_sha}:${f}" 2>/dev/null; then
          dest_f="${rollback_dir}/${f}"
          mkdir -p "$(dirname "$dest_f")" || return 1
          git show "${pre_ff_sha}:${f}" > "$dest_f" 2>/dev/null || return 1
        elif [ "$explicit_cf" = "1" ]; then
          echo "ERROR: explicit compose file missing in PRE_FF (${pre_ff_sha}): ${f}" >&2
          return 1
        fi
        ;;
    esac
    if [ -n "$dest_f" ]; then
      [ -s "$dest_f" ] || return 1
      pre_args+=(-f "$dest_f")
      copied_compose_files+=("$dest_f")
    fi
  done <<EOF
$(_edge_compose_files_list "$pre_ff_sha")
EOF
  if [ "${#copied_compose_files[@]}" -eq 0 ]; then
    echo "ERROR: rollback snapshot has no compose files for PRE_FF=${pre_ff_sha}" >&2
    return 1
  fi
  # Rewrite BOTH short syntax and long syntax /etc/caddy/Caddyfile bind mounts across all snapshot compose files.
  "$py" - "$snap_rel" "${copied_compose_files[@]}" <<'PY' || return 1
from pathlib import Path
import re
import sys

snap_rel = sys.argv[1]

for cf_path in sys.argv[2:]:
    p = Path(cf_path)
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
    out = []
    i = 0
    while i < len(lines):
        line = lines[i]
        m_short = re.match(r'^(\s*-\s*["\']?)([^"\':\s]+Caddyfile)(:/etc/caddy/Caddyfile.*)$', line)
        if m_short:
            out.append(f"{m_short.group(1)}{snap_rel}{m_short.group(3)}\n")
            i += 1
            continue
        m_item = re.match(r'^(\s*)-\s*(.*)$', line)
        if m_item:
            item_ind = len(m_item.group(1))
            block = [line]
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                if nxt.strip() == "" or nxt.lstrip().startswith("#"):
                    block.append(nxt)
                    j += 1
                    continue
                nxt_ind = len(nxt) - len(nxt.lstrip(" "))
                if nxt_ind <= item_ind:
                    break
                block.append(nxt)
                j += 1
            block_text = "".join(block)
            if re.search(r'(?m)^\s*(?:-\s*)?target:\s*["\']?/etc/caddy/Caddyfile["\']?\s*(?:#.*)?$', block_text):
                rewritten = []
                for bl in block:
                    m_src = re.match(r'^(\s*(?:-\s*)?source:\s*["\']?)([^"\'\s#]+)(["\']?.*)$', bl)
                    if m_src:
                        nl = "\n" if bl.endswith("\n") else ""
                        rewritten.append(f"{m_src.group(1)}{snap_rel}{m_src.group(3)}{nl}")
                    else:
                        rewritten.append(bl)
                out.extend(rewritten)
            else:
                out.extend(block)
            i = j
            continue
        out.append(line)
        i += 1
    p.write_text("".join(out), encoding="utf-8")
PY
  if ! resolved_cfg=$(docker compose "${pre_args[@]}" config 2>&1); then
    echo "ERROR: pre-rollout rollback compose validation failed for PRE_FF=${pre_ff_sha}: ${resolved_cfg}" >&2
    return 1
  fi
  edge_cfg=$(printf '%s\n' "$resolved_cfg" | extract_edge_config)
  parsed_mounts=$(_parse_edge_mounts_from_compose_yaml "$edge_cfg" 2>/dev/null || true)
  if ! "$py" - "$REPO_ROOT" "${rollback_dir}/Caddyfile" "$parsed_mounts" <<'PY'
import os
import sys

repo_root, snap_caddy, mounts_raw = sys.argv[1:4]
expected_caddy = os.path.realpath(snap_caddy)
expected_dist = os.path.realpath(os.path.join(repo_root, "web/dist"))
mounts = []
for line in mounts_raw.splitlines():
    parts = line.strip().split("|")
    if len(parts) == 3:
        mounts.append((parts[0], parts[1], parts[2]))

has_snap_caddy = any(t == "bind" and dst == "/etc/caddy/Caddyfile" and os.path.realpath(src) == expected_caddy for t, src, dst in mounts)
has_legacy_dist = any(t == "bind" and dst == "/srv" and os.path.realpath(src) == expected_dist for t, src, dst in mounts)
has_releases = any(dst == "/srv-releases" for _, _, dst in mounts)
if not has_snap_caddy or not has_legacy_dist or has_releases:
    print(
        f"ERROR: resolved rollback compose mounts invalid (snap_caddy={has_snap_caddy}, legacy_dist={has_legacy_dist}, has_releases={has_releases}, mounts={mounts})",
        file=sys.stderr,
    )
    sys.exit(1)
PY
  then
    return 1
  fi
  # Validate rollback Caddyfile with the old edge image (`caddy validate`) BEFORE touching running edge.
  rollback_edge_image=$(_extract_edge_image_from_compose_yaml "$edge_cfg")
  if ! _validate_caddyfile_with_edge_image "${rollback_dir}/Caddyfile" "$rollback_edge_image"; then
    return 1
  fi
  # Freeze the resolved Compose YAML so automatic rollback and manual recovery reuse the exact
  # validated configuration without re-reading .env or recomputing project/file lists.
  printf '%s\n' "$resolved_cfg" > "${rollback_dir}/resolved-compose.yml" || return 1
  frozen_args+=(-f "${rollback_dir}/resolved-compose.yml")
  printf '%s\n' "${frozen_args[@]}" > "${rollback_dir}/compose.args" || return 1
  return 0
}

_verify_legacy_dist_http_ok() {
  local rollback_caddyfile="${1:-}" probe_out="" raw="" code="" rc=0
  if ! wait_edge_ready "$rollback_caddyfile"; then
    echo "ERROR: rolled-back edge readiness probe failed against ${rollback_caddyfile}" >&2
    return 1
  fi
  probe_out=$(mktemp "${TMPDIR:-/tmp}/dalton-legacy-http.XXXXXX") || return 1
  if _spawn_in_new_pgid "$probe_out" curl -s --max-time 3 --noproxy '*' -w $'\n%{http_code}' "http://127.0.0.1:${EDGE_PORT}/"; then
    _wait_pid_ignoring_signals "$ACTIVE_STEP_CHILD_PID" || rc=$?
    ACTIVE_STEP_CHILD_PID=""
    ACTIVE_STEP_PGID=""
  else
    rc=1
  fi
  raw=$(cat "$probe_out" 2>/dev/null || true)
  rm -f "$probe_out"
  [ "$rc" -eq 0 ] || return 1
  code="${raw##*$'\n'}"
  [ "$code" = "200" ]
}

_rollback_first_rollout_edge() {
  local pre_ff_sha="${1:-}" rollback_dir="" arg="" out="" rc=0
  local -a pre_args=()
  rollback_dir="${FIRST_ROLLOUT_ROLLBACK_DIR:-}"
  if [ -z "$rollback_dir" ] || [ ! -s "${rollback_dir}/Caddyfile" ] || [ ! -s "${rollback_dir}/compose.args" ]; then
    _prepare_first_rollout_rollback "$pre_ff_sha" || return 1
    rollback_dir="${FIRST_ROLLOUT_ROLLBACK_DIR}"
  fi
  while IFS= read -r arg; do
    [ -n "$arg" ] && pre_args+=("$arg")
  done < "${rollback_dir}/compose.args"
  [ "${#pre_args[@]}" -gt 0 ] || return 1
  save_container_logs "edge" "dalton-langalpha-edge-1"
  local up_out=""
  up_out=$(mktemp "${TMPDIR:-/tmp}/dalton-rb-up.XXXXXX") || return 1
  _run_cmd_in_pgid_with_timeout "$EDGE_COMPOSE_TIMEOUT" 1 "$up_out" docker compose "${pre_args[@]}" up -d --no-deps --force-recreate edge || rc=$?
  out=$(cat "$up_out" 2>/dev/null || true)
  rm -f "$up_out"
  [ -n "$out" ] && printf '%s\n' "$out" | tail -3
  if [ "$rc" -eq 124 ]; then
    echo "ERROR: rollback docker compose up timed out after ${EDGE_COMPOSE_TIMEOUT}s" >&2
  fi
  [ "$rc" -eq 0 ] || return "$rc"
  if ! _verify_legacy_dist_http_ok "${rollback_dir}/Caddyfile"; then
    echo "ERROR: rolled-back edge on web/dist failed HTTP 200 verification" >&2
    return 1
  fi
  return 0
}

run_first_releases_rollout() {
  local explicit_pre_ff="" rollout_pre_ff="" rel_dir="" cur_link="" legacy_dist="" legacy_id="" legacy_dir=""
  local expected_build="" expected_release="" exit_rc=1
  while [ $# -gt 0 ]; do
    case "$1" in
      --pre-ff)
        if [ $# -lt 2 ] || [ -z "${2:-}" ] || [[ "${2:-}" == -* ]]; then
          echo "ERROR: --pre-ff requires a git commit argument" >&2
          return 2
        fi
        explicit_pre_ff="$2"
        shift
        ;;
      --pre-ff=*)
        explicit_pre_ff="${1#--pre-ff=}"
        if [ -z "$explicit_pre_ff" ] || [[ "$explicit_pre_ff" == -* ]]; then
          echo "ERROR: --pre-ff requires a git commit argument" >&2
          return 2
        fi
        ;;
      *)
        echo "ERROR: unknown argument for --first-releases-rollout: $1" >&2
        return 2
        ;;
    esac
    shift
  done

  cd "$REPO_ROOT" || return 1
  DEPLOY_LOCK_OWNED=0
  FIRST_ROLLOUT_EDGE_TOUCHED=0
  FIRST_ROLLOUT_ROLLBACK_PRE_FF=""
  FIRST_ROLLOUT_ROLLBACK_DIR=""
  DEFERRED_SIGNAL=""
  ROLLBACK_IN_PROGRESS=0
  ACTIVE_FRONTEND_RELEASE_DIR=""
  ACTIVE_STEP_CHILD_PID=""
  ACTIVE_STEP_PGID=""
  ACTIVE_STEP_OUT_FILE=""
  ACTIVE_STEP_WATCHDOG_PID=""
  ACTIVE_STEP_TIMEOUT_MARKER=""
  trap '_on_deploy_interrupt_signal INT' INT
  trap '_on_deploy_interrupt_signal TERM' TERM
  _acquire_deploy_lock || return 1

  if ! _validate_edge_standard_mounts "/srv-releases" >/dev/null \
     || [ ! -f "${REPO_ROOT}/deploy/dalton/Caddyfile" ] \
     || ! grep -q '/srv-releases/current' "${REPO_ROOT}/deploy/dalton/Caddyfile" \
     || ! grep -q 'dalton-edge-ok' "${REPO_ROOT}/deploy/dalton/Caddyfile"; then
    echo "ERROR: checkout must already be fast-forwarded to the standard web/releases compose and Caddyfile before running --first-releases-rollout" >&2
    release_deploy_lock || true
    trap - INT TERM
    return 1
  fi

  if ! _edge_live_mounts_legacy_dist; then
    echo "ERROR: --first-releases-rollout requires running dalton-langalpha-edge-1 to currently bind-mount ${REPO_ROOT}/web/dist on /srv (running=$(docker inspect -f '{{.State.Running}}' dalton-langalpha-edge-1 2>/dev/null || echo unknown), mounts=$(_edge_live_mounts | tr '\n' ' '))" >&2
    release_deploy_lock || true
    trap - INT TERM
    return 1
  fi

  if ! rollout_pre_ff=$(_resolve_first_rollout_pre_ff "$explicit_pre_ff"); then
    release_deploy_lock || true
    trap - INT TERM
    return 1
  fi

  legacy_dist="${REPO_ROOT}/web/dist"
  if ! _is_servable_legacy_dist_dir "$legacy_dist"; then
    echo "ERROR: ${legacy_dist} must contain index.html, assets/, and help/index.html before --first-releases-rollout" >&2
    release_deploy_lock || true
    trap - INT TERM
    return 1
  fi

  rel_dir=$(_frontend_releases_dir)
  cur_link=$(_frontend_current_link)
  if [ -L "$rel_dir" ] || { [ -e "$rel_dir" ] && [ ! -d "$rel_dir" ]; }; then
    echo "ERROR: ${rel_dir} must be a real directory" >&2
    release_deploy_lock || true
    trap - INT TERM
    return 1
  fi
  mkdir -p "$rel_dir" || { release_deploy_lock || true; trap - INT TERM; return 1; }

  # Prepare, freeze, and validate PRE_FF rollback compose + Caddyfile in an isolated per-attempt
  # directory BEFORE touching edge, leaving any previous attempt's snapshot intact for running edge.
  if ! _prepare_first_rollout_rollback "$rollout_pre_ff"; then
    [ -n "${FIRST_ROLLOUT_ROLLBACK_DIR:-}" ] && rm -rf "${FIRST_ROLLOUT_ROLLBACK_DIR}" 2>/dev/null || true
    FIRST_ROLLOUT_ROLLBACK_DIR=""
    release_deploy_lock || true
    trap - INT TERM
    return 1
  fi

  legacy_id="legacy-$(date -u +%Y%m%dT%H%M%SZ)-$$"
  legacy_dir="${rel_dir}/${legacy_id}"
  ACTIVE_FRONTEND_RELEASE_DIR="$legacy_dir"
  if ! mkdir "$legacy_dir" || ! cp -Rp "${legacy_dist}/." "${legacy_dir}/"; then
    rm -rf "$legacy_dir" 2>/dev/null || true
    [ -n "${FIRST_ROLLOUT_ROLLBACK_DIR:-}" ] && rm -rf "${FIRST_ROLLOUT_ROLLBACK_DIR}" 2>/dev/null || true
    FIRST_ROLLOUT_ROLLBACK_DIR=""
    ACTIVE_FRONTEND_RELEASE_DIR=""
    echo "ERROR: failed to copy ${legacy_dist} into ${legacy_dir}" >&2
    release_deploy_lock || true
    trap - INT TERM
    return 1
  fi
  if ! _finalize_frontend_version_manifest "$legacy_dir" "$legacy_id" 1 \
     || ! _record_own_frontend_assets "$legacy_dir"; then
    rm -rf "$legacy_dir" 2>/dev/null || true
    [ -n "${FIRST_ROLLOUT_ROLLBACK_DIR:-}" ] && rm -rf "${FIRST_ROLLOUT_ROLLBACK_DIR}" 2>/dev/null || true
    FIRST_ROLLOUT_ROLLBACK_DIR=""
    ACTIVE_FRONTEND_RELEASE_DIR=""
    echo "ERROR: failed to finalize version.json or asset manifest for ${legacy_dir}" >&2
    release_deploy_lock || true
    trap - INT TERM
    return 1
  fi
  if ! _is_servable_frontend_release_dir "$legacy_dir"; then
    rm -rf "$legacy_dir" 2>/dev/null || true
    [ -n "${FIRST_ROLLOUT_ROLLBACK_DIR:-}" ] && rm -rf "${FIRST_ROLLOUT_ROLLBACK_DIR}" 2>/dev/null || true
    FIRST_ROLLOUT_ROLLBACK_DIR=""
    ACTIVE_FRONTEND_RELEASE_DIR=""
    echo "ERROR: migrated release ${legacy_dir} is not servable (requires index.html, version.json, assets/, help/index.html)" >&2
    release_deploy_lock || true
    trap - INT TERM
    return 1
  fi
  if ! _atomic_replace_symlink "$legacy_id" "$cur_link"; then
    rm -rf "$legacy_dir" 2>/dev/null || true
    [ -n "${FIRST_ROLLOUT_ROLLBACK_DIR:-}" ] && rm -rf "${FIRST_ROLLOUT_ROLLBACK_DIR}" 2>/dev/null || true
    FIRST_ROLLOUT_ROLLBACK_DIR=""
    ACTIVE_FRONTEND_RELEASE_DIR=""
    echo "ERROR: failed to atomically set ${cur_link} -> ${legacy_id}" >&2
    release_deploy_lock || true
    trap - INT TERM
    return 1
  fi
  ACTIVE_FRONTEND_RELEASE_DIR=""

  if ! _is_servable_frontend_release_dir "${rel_dir}/$(_read_frontend_current_release || true)"; then
    [ -n "${FIRST_ROLLOUT_ROLLBACK_DIR:-}" ] && rm -rf "${FIRST_ROLLOUT_ROLLBACK_DIR}" 2>/dev/null || true
    FIRST_ROLLOUT_ROLLBACK_DIR=""
    echo "ERROR: web/releases/current failed post-link servability check" >&2
    release_deploy_lock || true
    trap - INT TERM
    return 1
  fi

  expected_build=$(_read_frontend_build_id "$legacy_dir" || true)
  expected_release=$(_read_frontend_release_tag "$legacy_dir" || true)
  echo "$(date '+%T') first-releases-rollout: migrated web/dist -> web/releases/${legacy_id} (build=${expected_build}, release=${expected_release}; web/dist preserved)"

  FIRST_ROLLOUT_ROLLBACK_PRE_FF="$rollout_pre_ff"
  FIRST_ROLLOUT_EDGE_TOUCHED=1
  if ! recreate_edge \
     || ! wait_edge_ready \
     || ! run_public_edge_check "$expected_build" "$cur_link" "$expected_release"; then
    echo "ERROR: first-releases-rollout edge switch or verification failed; rolling edge back to web/dist using PRE_FF=${rollout_pre_ff} (web/dist preserved)" >&2
    # Defer INT/TERM from rollback start until legacy HTTP verification finishes.
    trap '_record_deferred_signal INT' INT
    trap '_record_deferred_signal TERM' TERM
    ROLLBACK_IN_PROGRESS=1
    if _rollback_first_rollout_edge "$rollout_pre_ff"; then
      FIRST_ROLLOUT_EDGE_TOUCHED=0
      ROLLBACK_IN_PROGRESS=0
      FIRST_ROLLOUT_ROLLBACK_PRE_FF=""
      echo "first-releases-rollout rollback: edge recreated onto web/dist using PRE_FF=${rollout_pre_ff}"
      release_deploy_lock || true
      trap - INT TERM
      exit_rc=1
      [ "${DEFERRED_SIGNAL:-}" = "INT" ] && exit_rc=130
      [ "${DEFERRED_SIGNAL:-}" = "TERM" ] && exit_rc=143
      return "$exit_rc"
    else
      ROLLBACK_IN_PROGRESS=0
      _mark_rollback_failed_lock "$rollout_pre_ff" "failure_rollback_failed"
      echo "ERROR: first-releases-rollout rollback failed to recreate edge onto web/dist (PRE_FF=${rollout_pre_ff}); preserving failure lock and rollback snapshot" >&2
      _print_first_rollout_manual_recovery_steps "$rollout_pre_ff"
      trap - INT TERM
      exit_rc=1
      [ "${DEFERRED_SIGNAL:-}" = "INT" ] && exit_rc=130
      [ "${DEFERRED_SIGNAL:-}" = "TERM" ] && exit_rc=143
      return "$exit_rc"
    fi
  fi

  FIRST_ROLLOUT_EDGE_TOUCHED=0
  FIRST_ROLLOUT_ROLLBACK_PRE_FF=""
  _cleanup_unused_first_rollout_rollbacks
  FIRST_ROLLOUT_ROLLBACK_DIR=""
  echo "$(date '+%T') first-releases-rollout completed: edge serving web/releases/current -> ${legacy_id} (web/dist preserved)"
  release_deploy_lock || true
  trap - INT TERM
  return 0
}

if [ "${DALTON_DEPLOY_LIB_ONLY:-0}" != "1" ]; then
  case "${1:-}" in
    --resume-protocol)
      printf '%s\n' "$DEPLOY_RESUME_PROTOCOL"
      exit 0
      ;;
    --validate-resume)
      shift
      validate_deploy_resume_handshake "$@"
      exit $?
      ;;
    --first-releases-rollout)
      shift
      run_first_releases_rollout "$@"
      exit $?
      ;;
  esac
  run_deploy_main "$@"
fi
