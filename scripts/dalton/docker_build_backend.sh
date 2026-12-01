#!/usr/bin/env bash
# Build and optionally restart the Dalton backend container with host BUILD_GIT_SHA and BUILD_GIT_DIRTY injected (P0J Round-4 Must-Fix #7, Review Item 8).
# Usage:
#   ./scripts/dalton/docker_build_backend.sh [--project-name <name>] [--tag <image:tag>] [--build-only]
#     --build-only             Build backend image without restarting containers.
#     --tag <image:tag>        Build and tag only the specified candidate image via a temporary Compose override
#                              file (keeps dalton-langalpha-backend:latest intact until promoted).
#     --project-name <name>    Explicit Docker Compose project name (same as -p).
# Environment:
#   DALTON_PYPI_MIRROR         PyPI mirror URL for Everflow production builds (defaults to
#                              https://pypi.tuna.tsinghua.edu.cn/simple; pass empty string to use official PyPI).
#   Proxy variables (HTTP_PROXY/HTTPS_PROXY/http_proxy/https_proxy/ALL_PROXY/all_proxy) are cleared and passed
#   as empty build args so image builds connect directly.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_ROOT"

BUILD_ONLY=0
TAG_OVERRIDE=""
PROJECT_NAME="${COMPOSE_PROJECT_NAME:-}"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --build-only)
      BUILD_ONLY=1
      shift
      ;;
    --tag)
      if [ "$#" -lt 2 ] || [ -z "${2:-}" ]; then
        echo "ERROR: --tag requires an image reference (e.g. dalton-langalpha-backend:candidate-<sha>)" >&2
        exit 2
      fi
      TAG_OVERRIDE="$2"
      shift 2
      ;;
    --tag=*)
      TAG_OVERRIDE="${1#--tag=}"
      if [ -z "$TAG_OVERRIDE" ]; then
        echo "ERROR: --tag requires a non-empty image reference" >&2
        exit 2
      fi
      shift
      ;;
    -p|--project-name)
      if [ "$#" -lt 2 ] || [ -z "${2:-}" ]; then
        echo "ERROR: $1 requires a project name" >&2
        exit 2
      fi
      PROJECT_NAME="$2"
      shift 2
      ;;
    --project-name=*)
      PROJECT_NAME="${1#--project-name=}"
      if [ -z "$PROJECT_NAME" ]; then
        echo "ERROR: --project-name requires a non-empty value" >&2
        exit 2
      fi
      shift
      ;;
    *)
      echo "ERROR: unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

BUILD_GIT_SHA="$(git rev-parse --short=8 HEAD)"
if [[ -n "$(git status --porcelain)" ]]; then
  BUILD_GIT_DIRTY="true"
else
  BUILD_GIT_DIRTY="false"
fi

export BUILD_GIT_SHA
export BUILD_GIT_DIRTY

DALTON_PYPI_MIRROR="${DALTON_PYPI_MIRROR-https://pypi.tuna.tsinghua.edu.cn/simple}"
export DALTON_PYPI_MIRROR

BUILD_ARG_FLAGS=(
  --build-arg "HTTP_PROXY="
  --build-arg "HTTPS_PROXY="
  --build-arg "http_proxy="
  --build-arg "https_proxy="
  --build-arg "ALL_PROXY="
  --build-arg "all_proxy="
  --build-arg "DALTON_PYPI_MIRROR=${DALTON_PYPI_MIRROR}"
)
if [ -n "${INSTALL_FULL_CHROMIUM:-}" ]; then
  BUILD_ARG_FLAGS+=(--build-arg "INSTALL_FULL_CHROMIUM=${INSTALL_FULL_CHROMIUM}")
fi
if [ -n "${INSTALL_OBSERVABILITY:-}" ]; then
  BUILD_ARG_FLAGS+=(--build-arg "INSTALL_OBSERVABILITY=${INSTALL_OBSERVABILITY}")
fi

COMPOSE_ARGS=()
if [ -n "$PROJECT_NAME" ]; then
  COMPOSE_ARGS+=(-p "$PROJECT_NAME")
fi
COMPOSE_ARGS+=(-f docker-compose.yml -f docker-compose.dalton.yml)

TMP_TAG_OVERRIDE=""
cleanup_tmp_override() {
  if [ -n "${TMP_TAG_OVERRIDE:-}" ] && [ -f "$TMP_TAG_OVERRIDE" ]; then
    rm -f "$TMP_TAG_OVERRIDE" 2>/dev/null || true
  fi
}
trap cleanup_tmp_override EXIT

if [ -n "$TAG_OVERRIDE" ]; then
  if [ "$BUILD_ONLY" != "1" ]; then
    echo "ERROR: --tag can only be used together with --build-only" >&2
    exit 2
  fi
  TMP_TAG_OVERRIDE="$(mktemp "${TMPDIR:-/tmp}/dalton-build-tag.XXXXXX")"
  printf 'services:\n  backend:\n    image: "%s"\n' "$TAG_OVERRIDE" > "$TMP_TAG_OVERRIDE"
  COMPOSE_ARGS+=(-f "$TMP_TAG_OVERRIDE")
  echo "[docker_build_backend] Building backend candidate ${TAG_OVERRIDE} with BUILD_GIT_SHA=${BUILD_GIT_SHA} BUILD_GIT_DIRTY=${BUILD_GIT_DIRTY} DALTON_PYPI_MIRROR=${DALTON_PYPI_MIRROR:-<pypi>}"
else
  echo "[docker_build_backend] Building backend with BUILD_GIT_SHA=${BUILD_GIT_SHA} BUILD_GIT_DIRTY=${BUILD_GIT_DIRTY} DALTON_PYPI_MIRROR=${DALTON_PYPI_MIRROR:-<pypi>}"
fi

env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy -u ALL_PROXY -u all_proxy \
  docker compose "${COMPOSE_ARGS[@]}" build "${BUILD_ARG_FLAGS[@]}" backend
if [ "$BUILD_ONLY" != "1" ]; then
  docker compose "${COMPOSE_ARGS[@]}" up -d --no-build backend
fi
