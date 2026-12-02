#!/usr/bin/env bash
# Remote build helper for Dalton production deployments (Stage 1: remote build).
#
# Builds requested artifacts (backend Docker image, frontend + docs-site release
# bundle, and/or channel gateway bundle) on a remote Apple Silicon build host for
# a pinned git commit, transfers compressed artifacts back to the production
# staging directory via `rsync --partial`, verifies SHA-256 checksums and Docker
# image ID before/after `docker load`, and runs the offline backend import check.
#
# Required environment variables (can also be defined in repo .env; defaults are
# documented in docs/dalton/OPERATIONS.md and intentionally not hardcoded here):
#   DALTON_REMOTE_BUILD_HOST     SSH target for the remote builder
#   DALTON_REMOTE_BUILD_DIR      Absolute working root directory on the remote builder
#   DALTON_REMOTE_STAGING_DIR    Local staging directory on production external SSD
#
# Optional environment variables (shell environment only; not read from .env):
#   DALTON_REMOTE_BUILD_PLATFORM Expected Docker platform (default: linux/arm64)
#   DALTON_PYPI_MIRROR           Forwarded to docker_build_backend.sh
#   INSTALL_FULL_CHROMIUM        Forwarded to docker_build_backend.sh when set (default true in Dockerfile; set false for --only-shell)
#   DALTON_ENV_FILE              Production .env path (default: <repo>/.env)
#   DALTON_REMOTE_BUILD_VITE_WHITELIST
#                                Whitelist file of allowed non-VITE_ public frontend vars
#                                (all VITE_* vars from .env are forwarded automatically)
#   DALTON_REMOTE_RSYNC_RETRIES  rsync retry attempts on disconnect (default: 3)
#   DALTON_REMOTE_SSH_CONNECT_TIMEOUT
#                                SSH connect timeout in seconds (default: 15)
#   DALTON_BACKEND_IMAGE_IMPORT_CHECK_CODE
#                                Python import check snippet for backend image
#   DALTON_REMOTE_BUILD_KEEP_STAGING
#                                Set to 1 to retain local staging archives
#
# Usage:
#   remote_build.sh [--commit <sha>] \
#     [--backend-tag <image:tag>] [--project-name <name>] [--skip-import-check] \
#     [--frontend-out-dir <path>] [--frontend-release-id <id>] [--no-require-supabase] \
#     [--gateway-out-dir <path>]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${DALTON_REPO_ROOT:-$(cd "${SCRIPT_DIR}/../../../.." && pwd)}"
ENV_FILE="${DALTON_ENV_FILE:-${REPO_ROOT}/.env}"
VITE_WHITELIST_FILE="${DALTON_REMOTE_BUILD_VITE_WHITELIST:-${SCRIPT_DIR}/remote_build_vite_whitelist.txt}"
REMOTE_PLATFORM="${DALTON_REMOTE_BUILD_PLATFORM:-linux/arm64}"
RSYNC_RETRIES="${DALTON_REMOTE_RSYNC_RETRIES:-3}"
SSH_CONNECT_TIMEOUT="${DALTON_REMOTE_SSH_CONNECT_TIMEOUT:-15}"
BACKEND_IMAGE_IMPORT_CHECK_CODE="${DALTON_BACKEND_IMAGE_IMPORT_CHECK_CODE:-import uvloop, uvicorn, src.dalton.crawl_service, src.dalton.crawl_service.__main__, src.dalton.download_ticket, src.server.http_protocol, src.server.app}"

COMMIT_REF="HEAD"
BACKEND_TAG=""
PROJECT_NAME="${COMPOSE_PROJECT_NAME:-}"
SKIP_IMPORT_CHECK=0
FRONTEND_OUT_DIR=""
FRONTEND_RELEASE_ID=""
REQUIRE_SUPABASE=1
GATEWAY_OUT_DIR=""

usage() {
  sed -n '2,35p' "${BASH_SOURCE[0]}"
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --commit)
      [ "$#" -ge 2 ] && [ -n "${2:-}" ] || { echo "ERROR: --commit requires a git commit or ref" >&2; exit 2; }
      COMMIT_REF="$2"
      shift 2
      ;;
    --commit=*)
      COMMIT_REF="${1#--commit=}"
      [ -n "$COMMIT_REF" ] || { echo "ERROR: --commit requires a non-empty value" >&2; exit 2; }
      shift
      ;;
    --backend-tag)
      [ "$#" -ge 2 ] && [ -n "${2:-}" ] || { echo "ERROR: --backend-tag requires an image:tag reference" >&2; exit 2; }
      BACKEND_TAG="$2"
      shift 2
      ;;
    --backend-tag=*)
      BACKEND_TAG="${1#--backend-tag=}"
      [ -n "$BACKEND_TAG" ] || { echo "ERROR: --backend-tag requires a non-empty value" >&2; exit 2; }
      shift
      ;;
    -p|--project-name)
      [ "$#" -ge 2 ] && [ -n "${2:-}" ] || { echo "ERROR: $1 requires a project name" >&2; exit 2; }
      PROJECT_NAME="$2"
      shift 2
      ;;
    --project-name=*)
      PROJECT_NAME="${1#--project-name=}"
      [ -n "$PROJECT_NAME" ] || { echo "ERROR: --project-name requires a non-empty value" >&2; exit 2; }
      shift
      ;;
    --skip-import-check)
      SKIP_IMPORT_CHECK=1
      shift
      ;;
    --frontend-out-dir)
      [ "$#" -ge 2 ] && [ -n "${2:-}" ] || { echo "ERROR: --frontend-out-dir requires a directory path" >&2; exit 2; }
      FRONTEND_OUT_DIR="$2"
      shift 2
      ;;
    --frontend-out-dir=*)
      FRONTEND_OUT_DIR="${1#--frontend-out-dir=}"
      [ -n "$FRONTEND_OUT_DIR" ] || { echo "ERROR: --frontend-out-dir requires a non-empty value" >&2; exit 2; }
      shift
      ;;
    --frontend-release-id)
      [ "$#" -ge 2 ] && [ -n "${2:-}" ] || { echo "ERROR: --frontend-release-id requires an identifier" >&2; exit 2; }
      FRONTEND_RELEASE_ID="$2"
      shift 2
      ;;
    --frontend-release-id=*)
      FRONTEND_RELEASE_ID="${1#--frontend-release-id=}"
      [ -n "$FRONTEND_RELEASE_ID" ] || { echo "ERROR: --frontend-release-id requires a non-empty value" >&2; exit 2; }
      shift
      ;;
    --no-require-supabase)
      REQUIRE_SUPABASE=0
      shift
      ;;
    --gateway-out-dir)
      [ "$#" -ge 2 ] && [ -n "${2:-}" ] || { echo "ERROR: --gateway-out-dir requires a directory path" >&2; exit 2; }
      GATEWAY_OUT_DIR="$2"
      shift 2
      ;;
    --gateway-out-dir=*)
      GATEWAY_OUT_DIR="${1#--gateway-out-dir=}"
      [ -n "$GATEWAY_OUT_DIR" ] || { echo "ERROR: --gateway-out-dir requires a non-empty value" >&2; exit 2; }
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

NEED_BACKEND=0
NEED_FRONTEND=0
NEED_GATEWAY=0
[ -n "$BACKEND_TAG" ] && NEED_BACKEND=1
[ -n "$FRONTEND_OUT_DIR" ] && NEED_FRONTEND=1
[ -n "$GATEWAY_OUT_DIR" ] && NEED_GATEWAY=1

if [ "$NEED_BACKEND" -eq 0 ] && [ "$NEED_FRONTEND" -eq 0 ] && [ "$NEED_GATEWAY" -eq 0 ]; then
  echo "ERROR: specify at least one of --backend-tag, --frontend-out-dir, or --gateway-out-dir" >&2
  usage >&2
  exit 2
fi

_resolve_python() {
  if [ -x "${REPO_ROOT}/.venv/bin/python" ]; then
    printf '%s' "${REPO_ROOT}/.venv/bin/python"
  elif command -v python3 >/dev/null 2>&1; then
    command -v python3
  else
    return 1
  fi
}

PYTHON_BIN="$(_resolve_python)" || {
  echo "ERROR: python3 is required by remote_build.sh" >&2
  exit 1
}

# Allow non-secret remote build settings to be defined in .env when not already
# exported in the shell environment (still no hardcoded host/dir defaults).
_read_dotenv_var() {
  local key="$1" file="$2"
  [ -f "$file" ] || return 0
  "$PYTHON_BIN" -B - "$key" "$file" <<'PY'
import sys
key, path = sys.argv[1], sys.argv[2]
try:
    from dotenv import dotenv_values
    val = dotenv_values(path, interpolate=False).get(key)
    if val:
        sys.stdout.write(val)
    sys.exit(0)
except Exception:
    pass

with open(path, encoding="utf-8") as fh:
    found = ""
    for raw in fh:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() != key:
            continue
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        elif " #" in v:
            v = v.split(" #", 1)[0].rstrip()
        found = v
    if found:
        sys.stdout.write(found)
PY
}

REMOTE_HOST="${DALTON_REMOTE_BUILD_HOST:-$(_read_dotenv_var DALTON_REMOTE_BUILD_HOST "$ENV_FILE")}"
REMOTE_BUILD_DIR="${DALTON_REMOTE_BUILD_DIR:-$(_read_dotenv_var DALTON_REMOTE_BUILD_DIR "$ENV_FILE")}"
STAGING_DIR="${DALTON_REMOTE_STAGING_DIR:-$(_read_dotenv_var DALTON_REMOTE_STAGING_DIR "$ENV_FILE")}"

_missing_cfg=()
[ -n "$REMOTE_HOST" ] || _missing_cfg+=("DALTON_REMOTE_BUILD_HOST")
[ -n "$REMOTE_BUILD_DIR" ] || _missing_cfg+=("DALTON_REMOTE_BUILD_DIR")
[ -n "$STAGING_DIR" ] || _missing_cfg+=("DALTON_REMOTE_STAGING_DIR")
if [ "${#_missing_cfg[@]}" -gt 0 ]; then
  echo "ERROR: 缺少远程构建环境变量: ${_missing_cfg[*]}（默认值与配置说明见 docs/dalton/OPERATIONS.md；可用 --local-build 在本机构建）" >&2
  exit 1
fi

if [[ "$REMOTE_BUILD_DIR" != /* ]]; then
  echo "ERROR: DALTON_REMOTE_BUILD_DIR 必须是远程构建机的绝对路径（不能依赖 ~ 展开，当前值: ${REMOTE_BUILD_DIR}）；可用 --local-build 在本机构建" >&2
  exit 1
fi

if ! [[ "$RSYNC_RETRIES" =~ ^[1-9][0-9]*$ ]]; then
  RSYNC_RETRIES=3
fi
if ! [[ "$SSH_CONNECT_TIMEOUT" =~ ^[1-9][0-9]*$ ]]; then
  SSH_CONNECT_TIMEOUT=15
fi

TARGET_SHA="$(git -C "$REPO_ROOT" rev-parse --verify "${COMMIT_REF}^{commit}" 2>/dev/null)" || {
  echo "ERROR: 无法解析目标提交: ${COMMIT_REF}" >&2
  exit 1
}
SHORT_SHA="${TARGET_SHA:0:12}"

if [ "$NEED_FRONTEND" -eq 1 ]; then
  if [ -e "$FRONTEND_OUT_DIR" ] || [ -L "$FRONTEND_OUT_DIR" ]; then
    echo "ERROR: --frontend-out-dir 已存在: ${FRONTEND_OUT_DIR}" >&2
    exit 2
  fi
  if [ ! -f "$VITE_WHITELIST_FILE" ]; then
    echo "ERROR: 缺少前端公开配置白名单文件: ${VITE_WHITELIST_FILE}" >&2
    exit 1
  fi
  if [ -z "$FRONTEND_RELEASE_ID" ]; then
    FRONTEND_RELEASE_ID="$(basename "$FRONTEND_OUT_DIR")"
  fi
fi

if [ "$NEED_GATEWAY" -eq 1 ]; then
  if [ -e "$GATEWAY_OUT_DIR" ] || [ -L "$GATEWAY_OUT_DIR" ]; then
    echo "ERROR: --gateway-out-dir 已存在: ${GATEWAY_OUT_DIR}" >&2
    exit 2
  fi
fi

_sha256_file() {
  local path="$1"
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$path" | awk '{print $1}'
  elif command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$path" | awk '{print $1}'
  else
    "$PYTHON_BIN" -B - "$path" <<'PY'
import hashlib, sys
h = hashlib.sha256()
with open(sys.argv[1], "rb") as fh:
    for chunk in iter(lambda: fh.read(1024 * 1024), b""):
        h.update(chunk)
print(h.hexdigest())
PY
  fi
}

_verify_sha256_file() {
  local target_file="$1" sha_file="$2" expected="" actual=""
  if [ ! -f "$target_file" ] || [ ! -s "$sha_file" ]; then
    echo "ERROR: 缺少产物或 SHA-256 校验文件: ${target_file} / ${sha_file}" >&2
    return 1
  fi
  expected="$(awk 'NR==1 {print $1}' "$sha_file" | tr '[:upper:]' '[:lower:]')"
  if ! [[ "$expected" =~ ^[0-9a-f]{64}$ ]]; then
    echo "ERROR: SHA-256 校验文件格式非法: ${sha_file} (got '${expected}')" >&2
    return 1
  fi
  actual="$(_sha256_file "$target_file" | tr '[:upper:]' '[:lower:]')" || return 1
  if [ "$actual" != "$expected" ]; then
    echo "ERROR: SHA-256 校验不一致 (${target_file}): expected=${expected}, actual=${actual}" >&2
    return 1
  fi
  return 0
}

_normalize_docker_platform() {
  local plat="${1:-}"
  case "$plat" in
    */aarch64) printf '%s/arm64' "${plat%/aarch64}" ;;
    *) printf '%s' "$plat" ;;
  esac
}

_resolve_install_observability() {
  local env_file="$1"
  if [ -n "$env_file" ] && [[ "$env_file" != /* ]]; then
    env_file="$(pwd)/${env_file}"
  fi

  local -a compose_args=()
  if [ -n "$PROJECT_NAME" ]; then
    compose_args+=(-p "$PROJECT_NAME")
  fi
  if [ -n "$env_file" ] && [ -f "$env_file" ]; then
    compose_args+=(--env-file "$env_file")
  fi
  compose_args+=(-f docker-compose.yml -f docker-compose.dalton.yml)

  local rc_file="" compose_rc=0 py_rc=0 resolved=""
  rc_file="$(mktemp "${TMPDIR:-/tmp}/dalton-obs-cfg-rc.XXXXXX")" || return 1
  resolved="$(
    {
      _c_rc=0
      (cd "$REPO_ROOT" && docker compose "${compose_args[@]}" config --format json 2>/dev/null) || _c_rc=$?
      printf '%s\n' "$_c_rc" > "$rc_file"
    } | "$PYTHON_BIN" -B -c '
import json
import sys

raw = sys.stdin.read()
if not raw.strip():
    sys.exit(2)
try:
    cfg = json.loads(raw)
except Exception:
    sys.exit(3)

services = cfg.get("services") if isinstance(cfg, dict) else None
backend = services.get("backend") if isinstance(services, dict) else None
build = backend.get("build") if isinstance(backend, dict) else None
args = build.get("args") if isinstance(build, dict) else None
val = None
if isinstance(args, dict):
    val = args.get("INSTALL_OBSERVABILITY")
elif isinstance(args, list):
    for item in args:
        if isinstance(item, str) and item.startswith("INSTALL_OBSERVABILITY="):
            val = item.split("=", 1)[1]

if val is True or (isinstance(val, str) and val.strip() == "true"):
    sys.stdout.write("true")
else:
    sys.stdout.write("false")
'
  )" || py_rc=$?
  compose_rc="$(tr -d '[:space:]' < "$rc_file" 2>/dev/null || echo 1)"
  rm -f "$rc_file"
  if ! [[ "$compose_rc" =~ ^[0-9]+$ ]]; then
    compose_rc=1
  fi
  if [ "$compose_rc" -ne 0 ]; then
    echo "ERROR: docker compose config 解析 INSTALL_OBSERVABILITY 失败 (exit=${compose_rc})，已中止部署；可用 --local-build 在本机构建" >&2
    return 1
  fi
  if [ "$py_rc" -ne 0 ] || { [ "$resolved" != "true" ] && [ "$resolved" != "false" ]; }; then
    echo "ERROR: 无法从 docker compose config JSON 解析 backend.build.args.INSTALL_OBSERVABILITY，已中止部署；可用 --local-build 在本机构建" >&2
    return 1
  fi
  printf '%s' "$resolved"
}

_verify_backend_archive_metadata() {
  local archive_file="$1" expected_tag="$2" expected_id="$3"
  local py_code=""
  py_code="$(cat <<'PY'
import hashlib
import json
import re
import sys
import tarfile

expected_tag_raw, expected_id_raw = sys.argv[1], sys.argv[2]
expected_id = expected_id_raw.strip().lower()

def strip_dotslash(path: str) -> str:
    s = path.strip()
    while s.startswith("./"):
        s = s[2:]
    return s

def norm_tag(ref: str) -> str:
    s = ref.strip()
    if "/" in s:
        first, rest = s.split("/", 1)
        if first in ("docker.io", "index.docker.io"):
            s = rest
        if s.startswith("library/") and "/" not in s[len("library/"):]:
            s = s[len("library/"):]
    last_part = s.rsplit("/", 1)[-1]
    if ":" not in last_part and "@" not in last_part:
        s = f"{s}:latest"
    return s

expected_tag = norm_tag(expected_tag_raw)
root_json_files: dict[str, tuple[str, bytes]] = {}
small_json_blobs: dict[str, tuple[str, bytes]] = {}
MAX_META_BYTES = 4 * 1024 * 1024

try:
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as tf:
        for member in tf:
            if not member.isfile():
                continue
            name = strip_dotslash(member.name)
            is_root_json = ("/" not in name) and name.endswith(".json")
            is_blob = name.startswith("blobs/sha256/")
            if (is_root_json or is_blob) and member.size <= MAX_META_BYTES:
                extracted = tf.extractfile(member)
                if extracted is None:
                    continue
                data = extracted.read()
                digest = hashlib.sha256(data).hexdigest()
                if is_root_json:
                    root_json_files[name] = (digest, data)
                elif data.lstrip()[:1] in (b"{", b"["):
                    small_json_blobs[name] = (digest, data)
    # Drain any trailing tar padding bytes so upstream zstd -dc never hits SIGPIPE.
    while sys.stdin.buffer.read(65536):
        pass
except Exception as exc:
    print(f"ERROR: 无法读取后端镜像归档元数据: {exc}", file=sys.stderr)
    sys.exit(1)

if "manifest.json" not in root_json_files:
    print("ERROR: 后端镜像归档缺少 manifest.json", file=sys.stderr)
    sys.exit(1)

try:
    manifest = json.loads(root_json_files["manifest.json"][1].decode("utf-8"))
except Exception as exc:
    print(f"ERROR: 后端镜像归档 manifest.json 解析失败: {exc}", file=sys.stderr)
    sys.exit(1)

if not isinstance(manifest, list) or len(manifest) != 1 or not isinstance(manifest[0], dict):
    print(
        f"ERROR: 后端镜像归档 manifest.json 必须仅包含单个候选镜像条目 (got {len(manifest) if isinstance(manifest, list) else type(manifest).__name__})",
        file=sys.stderr,
    )
    sys.exit(1)

entry = manifest[0]
repo_tags = entry.get("RepoTags")
if not isinstance(repo_tags, list) or len(repo_tags) != 1 or not isinstance(repo_tags[0], str):
    print(f"ERROR: 后端镜像归档候选标签非法: RepoTags={repo_tags!r}", file=sys.stderr)
    sys.exit(1)

actual_tag = norm_tag(repo_tags[0])
if actual_tag != expected_tag:
    print(
        f"ERROR: 后端镜像归档候选标签不一致: expected={expected_tag}, actual={actual_tag}",
        file=sys.stderr,
    )
    sys.exit(1)

config_ref = entry.get("Config")
if not isinstance(config_ref, str) or not config_ref.strip():
    print("ERROR: 后端镜像归档 manifest.json 缺少 Config 字段", file=sys.stderr)
    sys.exit(1)

config_path = strip_dotslash(config_ref)
config_item = root_json_files.get(config_path) or small_json_blobs.get(config_path)
if config_item is None:
    print(f"ERROR: 后端镜像归档缺少配置对象: {config_path}", file=sys.stderr)
    sys.exit(1)

config_sha256, config_bytes = config_item
try:
    config_obj = json.loads(config_bytes.decode("utf-8"))
    if not isinstance(config_obj, dict):
        raise ValueError("config JSON is not an object")
except Exception as exc:
    print(f"ERROR: 后端镜像归档配置 JSON 非法 ({config_path}): {exc}", file=sys.stderr)
    sys.exit(1)

# If Config filename encodes a sha256 hex digest, verify it matches the actual file content hash.
m_classic = re.fullmatch(r"([0-9a-fA-F]{64})\.json", config_path)
m_oci = re.fullmatch(r"blobs/sha256/([0-9a-fA-F]{64})", config_path)
named_hex = (m_classic.group(1) if m_classic else (m_oci.group(1) if m_oci else "")).lower()
if named_hex and named_hex != config_sha256:
    print(
        f"ERROR: 后端镜像归档配置哈希与文件名不一致 ({config_path}): expected={named_hex}, actual={config_sha256}",
        file=sys.stderr,
    )
    sys.exit(1)

actual_config_id = f"sha256:{config_sha256}"
valid_ids = {actual_config_id}

# Support Docker 25+ OCI/containerd save archives where `docker image inspect {{.Id}}`
# may equal the verified OCI index/manifest digest referencing the exact same config digest.
def verify_oci_manifest_blob(digest_str: str) -> bool:
    if not isinstance(digest_str, str) or not digest_str.startswith("sha256:"):
        return False
    hex_part = digest_str[len("sha256:"):].lower()
    blob_item = small_json_blobs.get(f"blobs/sha256/{hex_part}")
    if blob_item is None or blob_item[0] != hex_part:
        return False
    try:
        doc = json.loads(blob_item[1].decode("utf-8"))
    except Exception:
        return False
    if not isinstance(doc, dict):
        return False
    cfg_desc = doc.get("config")
    if isinstance(cfg_desc, dict) and str(cfg_desc.get("digest", "")).lower() == actual_config_id:
        valid_ids.add(f"sha256:{hex_part}")
        return True
    sub_manifests = doc.get("manifests")
    if isinstance(sub_manifests, list):
        matched_child = False
        for sub in sub_manifests:
            if isinstance(sub, dict) and verify_oci_manifest_blob(str(sub.get("digest", ""))):
                matched_child = True
        if matched_child:
            valid_ids.add(f"sha256:{hex_part}")
            return True
    return False

if "index.json" in root_json_files:
    try:
        idx_doc = json.loads(root_json_files["index.json"][1].decode("utf-8"))
        idx_manifests = idx_doc.get("manifests") if isinstance(idx_doc, dict) else None
        if isinstance(idx_manifests, list) and len(idx_manifests) == 1 and isinstance(idx_manifests[0], dict):
            verify_oci_manifest_blob(str(idx_manifests[0].get("digest", "")))
    except Exception:
        pass

if expected_id not in valid_ids:
    print(
        f"ERROR: 后端镜像归档内镜像 ID 不一致 ({expected_tag}): expected={expected_id}, archive={sorted(valid_ids)}",
        file=sys.stderr,
    )
    sys.exit(1)
PY
  )"
  zstd -dc "$archive_file" | "$PYTHON_BIN" -B -c "$py_code" "$expected_tag" "$expected_id"
}

_extract_whitelisted_env() {
  local whitelist_file="$1" env_file="$2"
  "$PYTHON_BIN" -B - "$whitelist_file" "$env_file" <<'PY'
import os
import re
import sys

whitelist_path, env_path = sys.argv[1], sys.argv[2]
allowed_non_vite: set[str] = set()
with open(whitelist_path, encoding="utf-8") as fh:
    for raw in fh:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        allowed_non_vite.add(line)

def is_forwarded(key: str) -> bool:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        return False
    return key.startswith("VITE_") or key in allowed_non_vite

values: dict[str, str] = {}
if os.path.isfile(env_path):
    parsed = None
    try:
        from dotenv import dotenv_values
        parsed = dotenv_values(env_path, interpolate=False)
    except Exception:
        parsed = None

    if parsed is not None:
        for k, v in parsed.items():
            if k is not None and is_forwarded(k) and v is not None:
                values[k] = str(v)
    else:
        with open(env_path, encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:].lstrip()
                m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
                if not m:
                    continue
                k, v = m.group(1), m.group(2).strip()
                if not is_forwarded(k):
                    continue
                qm = re.match(r'^"([^"]*)"(?:\s*#.*)?$', v) or re.match(r"^'([^']*)'(?:\s*#.*)?$", v)
                if qm:
                    v = qm.group(1)
                elif v.startswith("#"):
                    v = ""
                else:
                    v = re.split(r"\s#", v, maxsplit=1)[0].rstrip()
                values[k] = v

for key, val in values.items():
    if "${" in val or "$(" in val:
        print(f"ERROR: 不支持变量展开，请在 .env 里写字面值 ({key})", file=sys.stderr)
        sys.exit(1)
    if "\n" in val or "\r" in val:
        print(f"ERROR: forwarded env var {key} contains newline", file=sys.stderr)
        sys.exit(1)
    if "'" not in val:
        sys.stdout.write(f"{key}='{val}'\n")
    elif '"' not in val and not re.search(r"[$`\\]", val):
        sys.stdout.write(f'{key}="{val}"\n')
    else:
        print(f"ERROR: forwarded env var {key} contains unsupported quote characters", file=sys.stderr)
        sys.exit(1)
PY
}

_create_git_bundle_for_commit() {
  local target_sha="$1" out_bundle="$2" head_sha="" tmp_clone=""
  head_sha="$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || true)"
  if [ -n "$head_sha" ] && [ "$head_sha" = "$target_sha" ]; then
    git -C "$REPO_ROOT" bundle create "$out_bundle" HEAD >/dev/null
    return $?
  fi
  tmp_clone="$(mktemp -d "${TMPDIR:-/tmp}/dalton-bundle-src.XXXXXX")" || return 1
  if git clone --quiet --local --no-checkout "$REPO_ROOT" "$tmp_clone" \
     && git -C "$tmp_clone" update-ref refs/heads/remote-build-target "$target_sha" \
     && git -C "$tmp_clone" bundle create "$out_bundle" refs/heads/remote-build-target >/dev/null; then
    rm -rf "$tmp_clone"
    return 0
  fi
  rm -rf "$tmp_clone"
  return 1
}

_rsync_with_retries() {
  local src="$1" dst="$2" attempt=1 rc=0
  local ssh_cmd="ssh -o BatchMode=yes -o ConnectTimeout=${SSH_CONNECT_TIMEOUT} -o ServerAliveInterval=15"
  while [ "$attempt" -le "$RSYNC_RETRIES" ]; do
    rc=0
    rsync -r --partial --inplace --timeout=60 -e "$ssh_cmd" "$src" "$dst" || rc=$?
    if [ "$rc" -eq 0 ]; then
      return 0
    fi
    if [ "$attempt" -lt "$RSYNC_RETRIES" ]; then
      echo "[remote_build] WARN: rsync failed (attempt ${attempt}/${RSYNC_RETRIES}, exit=${rc}); retrying with partial resume..." >&2
      sleep 2
    fi
    attempt=$((attempt + 1))
  done
  return "$rc"
}

SSH_OPTS=(
  -o BatchMode=yes
  -o "ConnectTimeout=${SSH_CONNECT_TIMEOUT}"
  -o ServerAliveInterval=15
)

RUN_ID="${SHORT_SHA}-$(date -u +%Y%m%dT%H%M%SZ)-$$"
LOCAL_RUN_DIR="${STAGING_DIR}/${RUN_ID}"
LOCAL_ART_DIR="${LOCAL_RUN_DIR}/artifacts"
mkdir -p "$LOCAL_ART_DIR"

REMOTE_RUN_ABS=""
cleanup() {
  if [ "${DALTON_REMOTE_BUILD_KEEP_STAGING:-0}" != "1" ] && [ -n "${LOCAL_RUN_DIR:-}" ] && [ -d "$LOCAL_RUN_DIR" ]; then
    rm -rf "$LOCAL_RUN_DIR" 2>/dev/null || true
  fi
  if [ -n "${REMOTE_RUN_ABS:-}" ]; then
    ssh "${SSH_OPTS[@]}" "$REMOTE_HOST" "rm -rf $(printf '%q' "$REMOTE_RUN_ABS")" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

# 0. Extract & validate public frontend env vars locally BEFORE touching SSH/rsync
#    so any disallowed variable expansion aborts immediately without sending anything.
PUBLIC_ENV_FILE="${LOCAL_RUN_DIR}/frontend_public.env"
: > "$PUBLIC_ENV_FILE"
chmod 0600 "$PUBLIC_ENV_FILE"
if [ "$NEED_FRONTEND" -eq 1 ]; then
  _extract_whitelisted_env "$VITE_WHITELIST_FILE" "$ENV_FILE" > "$PUBLIC_ENV_FILE"
fi

# 1. Pre-check SSH reachability, create remote run directory, and verify Docker platform.
echo "[remote_build] Pre-checking remote builder ${REMOTE_HOST} (commit=${SHORT_SHA}, backend=${NEED_BACKEND}, frontend=${NEED_FRONTEND}, gateway=${NEED_GATEWAY})"
REMOTE_BUILD_ROOT="${REMOTE_BUILD_DIR%/}"
REMOTE_RUN_TARGET="${REMOTE_BUILD_ROOT}/runs/${RUN_ID}"
PRECHECK_OUT=""
PRECHECK_RC=0
PRECHECK_OUT="$(
  ssh "${SSH_OPTS[@]}" "$REMOTE_HOST" \
    "RUN_DIR=$(printf '%q' "$REMOTE_RUN_TARGET"); mkdir -p \"\$RUN_DIR/artifacts\" && printf 'REMOTE_RUN_DIR=%s\n' \"\$RUN_DIR\" && if [ '${NEED_BACKEND}' = '1' ]; then printf 'REMOTE_DOCKER_PLATFORM=%s\n' \"\$(docker info --format '{{.OSType}}/{{.Architecture}}')\"; fi" \
    2>&1
)" || PRECHECK_RC=$?

if [ "$PRECHECK_RC" -ne 0 ]; then
  echo "ERROR: 无法连接远程构建机 ${REMOTE_HOST} (exit=${PRECHECK_RC})，已中止部署（线上服务未改动）；可用 --local-build 在本机构建" >&2
  [ -n "$PRECHECK_OUT" ] && printf '%s\n' "$PRECHECK_OUT" | tail -10 >&2
  exit 1
fi

REMOTE_RUN_ABS="$(printf '%s\n' "$PRECHECK_OUT" | awk -F= '$1=="REMOTE_RUN_DIR"{print substr($0, index($0,"=")+1); exit}')"
REMOTE_DOCKER_PLATFORM="$(printf '%s\n' "$PRECHECK_OUT" | awk -F= '$1=="REMOTE_DOCKER_PLATFORM"{print substr($0, index($0,"=")+1); exit}')"

if [ -z "$REMOTE_RUN_ABS" ]; then
  echo "ERROR: 远程构建机预检未返回工作目录，已中止部署；可用 --local-build 在本机构建" >&2
  [ -n "$PRECHECK_OUT" ] && printf '%s\n' "$PRECHECK_OUT" | tail -10 >&2
  exit 1
fi

REMOTE_DOCKER_PLATFORM_NORM="$(_normalize_docker_platform "$REMOTE_DOCKER_PLATFORM")"
if [ "$NEED_BACKEND" -eq 1 ] && [ "$REMOTE_DOCKER_PLATFORM_NORM" != "$REMOTE_PLATFORM" ]; then
  echo "ERROR: 远程构建机 Docker 平台不匹配: expected=${REMOTE_PLATFORM}, actual=${REMOTE_DOCKER_PLATFORM:-unknown}；已中止部署，可用 --local-build 在本机构建" >&2
  exit 1
fi

# 2. Resolve effective backend build toggles on production via `docker compose config`
#    (matches Compose .env interpolation rules; only boolean INSTALL_OBSERVABILITY is sent).
PYPI_MIRROR_VAL="${DALTON_PYPI_MIRROR-https://pypi.tuna.tsinghua.edu.cn/simple}"
FULL_CHROMIUM_VAL="${INSTALL_FULL_CHROMIUM:-}"
INSTALL_OBSERVABILITY_VAL="false"
if [ "$NEED_BACKEND" -eq 1 ]; then
  INSTALL_OBSERVABILITY_VAL="$(_resolve_install_observability "$ENV_FILE")" || exit 1
fi

# 3. Sync clean git tree for TARGET_SHA to remote builder via git bundle (no remote git credentials needed).
BUNDLE_FILE="${LOCAL_RUN_DIR}/repo.bundle"
echo "[remote_build] Creating git bundle for ${SHORT_SHA}"
_create_git_bundle_for_commit "$TARGET_SHA" "$BUNDLE_FILE" || {
  echo "ERROR: 生成目标提交 ${TARGET_SHA} 的 git bundle 失败" >&2
  exit 1
}

echo "[remote_build] Uploading git bundle to ${REMOTE_HOST}:${REMOTE_RUN_ABS}/repo.bundle"
if ! _rsync_with_retries "$BUNDLE_FILE" "${REMOTE_HOST}:${REMOTE_RUN_ABS}/repo.bundle"; then
  echo "ERROR: 推送代码 bundle 到远程构建机失败，已中止部署；可用 --local-build 在本机构建" >&2
  exit 1
fi
rm -f "$BUNDLE_FILE"

REMOTE_SCRIPT="$(cat <<EOF
set -euo pipefail
RUN_DIR=$(printf '%q' "$REMOTE_RUN_ABS")
SRC_DIR="\${RUN_DIR}/src"
ART_DIR="\${RUN_DIR}/artifacts"
ENV_TMP="\${RUN_DIR}/frontend_public.env"
trap 'rm -f "\$ENV_TMP"' EXIT

cat > "\$ENV_TMP"
chmod 0600 "\$ENV_TMP"

sha256_file() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "\$1" | awk '{print \$1}'
  else
    sha256sum "\$1" | awk '{print \$1}'
  fi
}

git clone --quiet --no-checkout "\${RUN_DIR}/repo.bundle" "\$SRC_DIR"
git -C "\$SRC_DIR" checkout --quiet --detach $(printf '%q' "$TARGET_SHA")
rm -f "\${RUN_DIR}/repo.bundle"

if [ "\$(git -C "\$SRC_DIR" rev-parse HEAD)" != $(printf '%q' "$TARGET_SHA") ]; then
  echo "ERROR: remote checkout HEAD mismatch" >&2
  exit 1
fi
if [ -n "\$(git -C "\$SRC_DIR" status --porcelain)" ]; then
  echo "ERROR: remote checkout tree is unexpectedly dirty" >&2
  exit 1
fi

cd "\$SRC_DIR"

if [ '${NEED_BACKEND}' = '1' ]; then
  BACKEND_TAG=$(printf '%q' "$BACKEND_TAG")
  PROJECT_NAME=$(printf '%q' "$PROJECT_NAME")
  EXPECTED_PLATFORM=$(printf '%q' "$REMOTE_PLATFORM")
  BUILD_ARGS=(--build-only --tag "\$BACKEND_TAG")
  if [ -n "\$PROJECT_NAME" ]; then
    BUILD_ARGS+=(--project-name "\$PROJECT_NAME")
  fi
  DOCKER_DEFAULT_PLATFORM="\$EXPECTED_PLATFORM" \
    DALTON_PYPI_MIRROR=$(printf '%q' "$PYPI_MIRROR_VAL") \
    INSTALL_FULL_CHROMIUM=$(printf '%q' "$FULL_CHROMIUM_VAL") \
    INSTALL_OBSERVABILITY=$(printf '%q' "$INSTALL_OBSERVABILITY_VAL") \
    bash scripts/dalton/docker_build_backend.sh "\${BUILD_ARGS[@]}"

  IMG_PLAT="\$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "\$BACKEND_TAG")"
  if [ "\$IMG_PLAT" != "\$EXPECTED_PLATFORM" ]; then
    echo "ERROR: built image platform mismatch: expected=\${EXPECTED_PLATFORM}, actual=\${IMG_PLAT}" >&2
    exit 1
  fi
  IMG_ID="\$(docker image inspect --format '{{.Id}}' "\$BACKEND_TAG")"
  if [ -z "\$IMG_ID" ]; then
    echo "ERROR: empty image ID for \${BACKEND_TAG}" >&2
    exit 1
  fi
  printf '%s\n' "\$IMG_ID" > "\${ART_DIR}/backend.image_id"
  docker save "\$BACKEND_TAG" | zstd -T0 -3 -f -o "\${ART_DIR}/backend.tar.zst"
  printf '%s  %s\n' "\$(sha256_file "\${ART_DIR}/backend.tar.zst")" "backend.tar.zst" > "\${ART_DIR}/backend.tar.zst.sha256"
fi

if [ '${NEED_FRONTEND}' = '1' ]; then
  FE_REL_ID=$(printf '%q' "$FRONTEND_RELEASE_ID")
  (cd web && pnpm install --frozen-lockfile)
  FE_ARGS=(--out-dir "web/releases/\${FE_REL_ID}")
  if [ '${REQUIRE_SUPABASE}' = '1' ]; then
    FE_ARGS=(--require-supabase "\${FE_ARGS[@]}")
  fi
  DALTON_ENV_FILE="\$ENV_TMP" \
    DALTON_DEPLOY_LOCK_FILE="\${RUN_DIR}/frontend_build.lock" \
    bash scripts/dalton/build_frontend_prod.sh "\${FE_ARGS[@]}"
  rm -f "\$ENV_TMP"
  tar -cf - -C "web/releases/\${FE_REL_ID}" . | zstd -T0 -3 -f -o "\${ART_DIR}/frontend.tar.zst"
  printf '%s  %s\n' "\$(sha256_file "\${ART_DIR}/frontend.tar.zst")" "frontend.tar.zst" > "\${ART_DIR}/frontend.tar.zst.sha256"
fi

if [ '${NEED_GATEWAY}' = '1' ]; then
  GW_SRC="\$SRC_DIR/integrations/dalton-channel-gateway"
  GW_STAGING="\${RUN_DIR}/gateway-staging"
  mkdir -p "\$GW_STAGING"
  for item in package.json pnpm-lock.yaml pnpm-workspace.yaml build.mjs tsconfig.json src; do
    if [ "\$item" = "pnpm-workspace.yaml" ] && [ ! -e "\${GW_SRC}/\${item}" ]; then
      printf 'allowBuilds:\n  esbuild: true\n  protobufjs: false\n' > "\${GW_STAGING}/\${item}"
      continue
    fi
    cp -Rp "\${GW_SRC}/\${item}" "\${GW_STAGING}/\${item}"
  done
  (cd "\$GW_STAGING" && pnpm install --frozen-lockfile && node build.mjs)
  if [ ! -f "\${GW_STAGING}/dist/index.mjs" ] || [ ! -d "\${GW_STAGING}/node_modules" ]; then
    echo "ERROR: remote gateway build missing dist/index.mjs or node_modules/" >&2
    exit 1
  fi
  tar -cf - -C "\$GW_STAGING" . | zstd -T0 -3 -f -o "\${ART_DIR}/gateway.tar.zst"
  printf '%s  %s\n' "\$(sha256_file "\${ART_DIR}/gateway.tar.zst")" "gateway.tar.zst" > "\${ART_DIR}/gateway.tar.zst.sha256"
fi
EOF
)"

echo "[remote_build] Running remote build on ${REMOTE_HOST} for ${SHORT_SHA}"
BUILD_RC=0
ssh "${SSH_OPTS[@]}" "$REMOTE_HOST" "bash -c $(printf '%q' "$REMOTE_SCRIPT")" < "$PUBLIC_ENV_FILE" || BUILD_RC=$?
rm -f "$PUBLIC_ENV_FILE"
if [ "$BUILD_RC" -ne 0 ]; then
  echo "ERROR: 远程构建失败 (host=${REMOTE_HOST}, exit=${BUILD_RC})，已中止部署（线上服务未改动）；可用 --local-build 在本机构建" >&2
  exit 1
fi

# 5. Pull compressed artifacts and checksums to production staging directory via rsync --partial.
echo "[remote_build] Pulling artifacts via rsync --partial to ${LOCAL_ART_DIR}"
if ! _rsync_with_retries "${REMOTE_HOST}:${REMOTE_RUN_ABS}/artifacts/" "${LOCAL_ART_DIR}/"; then
  echo "ERROR: 从远程构建机拉取产物失败，已中止部署（线上服务未改动）；可用 --local-build 在本机构建" >&2
  exit 1
fi

# 6. Verify checksums, load backend image & verify image ID, run import check, extract frontend/gateway.
if [ "$NEED_BACKEND" -eq 1 ]; then
  BACKEND_ARCHIVE="${LOCAL_ART_DIR}/backend.tar.zst"
  BACKEND_SHA_FILE="${LOCAL_ART_DIR}/backend.tar.zst.sha256"
  BACKEND_ID_FILE="${LOCAL_ART_DIR}/backend.image_id"

  echo "[remote_build] Verifying SHA-256 for ${BACKEND_ARCHIVE}"
  if ! _verify_sha256_file "$BACKEND_ARCHIVE" "$BACKEND_SHA_FILE"; then
    echo "ERROR: 后端镜像归档校验不一致，拒绝执行 docker load；已中止部署，可用 --local-build 在本机构建" >&2
    exit 1
  fi

  if [ ! -s "$BACKEND_ID_FILE" ]; then
    echo "ERROR: 缺少镜像 ID 文件 ${BACKEND_ID_FILE}，拒绝执行 docker load；可用 --local-build 在本机构建" >&2
    exit 1
  fi
  EXPECTED_IMAGE_ID="$(tr -d '[:space:]' < "$BACKEND_ID_FILE")"
  if ! [[ "$EXPECTED_IMAGE_ID" =~ ^sha256:[0-9a-fA-F]{12,}$ ]]; then
    echo "ERROR: 镜像 ID 格式非法 (${EXPECTED_IMAGE_ID})，拒绝执行 docker load；可用 --local-build 在本机构建" >&2
    exit 1
  fi

  echo "[remote_build] Verifying archive candidate tag & image ID before docker load (${BACKEND_TAG})"
  if ! _verify_backend_archive_metadata "$BACKEND_ARCHIVE" "$BACKEND_TAG" "$EXPECTED_IMAGE_ID"; then
    echo "ERROR: 后端镜像归档候选标签或镜像 ID 核对未通过，拒绝执行 docker load；已中止部署，可用 --local-build 在本机构建" >&2
    exit 1
  fi

  echo "[remote_build] Loading backend image ${BACKEND_TAG} via zstd -dc | docker load"
  zstd -dc "$BACKEND_ARCHIVE" | docker load

  ACTUAL_IMAGE_ID="$(docker image inspect --format '{{.Id}}' "$BACKEND_TAG" 2>/dev/null | tr -d '[:space:]')" || ACTUAL_IMAGE_ID=""
  if [ "$ACTUAL_IMAGE_ID" != "$EXPECTED_IMAGE_ID" ]; then
    echo "ERROR: 加载后的后端镜像 ID 不一致 (${BACKEND_TAG}): expected=${EXPECTED_IMAGE_ID}, actual=${ACTUAL_IMAGE_ID:-missing}；已中止部署，可用 --local-build 在本机构建" >&2
    exit 1
  fi
  echo "[remote_build] Backend image verified: ${BACKEND_TAG} (${ACTUAL_IMAGE_ID})"

  if [ "$SKIP_IMPORT_CHECK" -eq 0 ]; then
    echo "[remote_build] Running offline Python import check inside ${BACKEND_TAG}"
    docker run --rm --entrypoint "" -e PYTHONPATH=/app/src "$BACKEND_TAG" \
      /app/.venv/bin/python -B -c "$BACKEND_IMAGE_IMPORT_CHECK_CODE"
    echo "[remote_build] Backend image import check ok"
  fi
fi

if [ "$NEED_FRONTEND" -eq 1 ]; then
  FE_ARCHIVE="${LOCAL_ART_DIR}/frontend.tar.zst"
  FE_SHA_FILE="${LOCAL_ART_DIR}/frontend.tar.zst.sha256"

  echo "[remote_build] Verifying SHA-256 for ${FE_ARCHIVE}"
  if ! _verify_sha256_file "$FE_ARCHIVE" "$FE_SHA_FILE"; then
    echo "ERROR: 前端静态包校验不一致，已中止部署；可用 --local-build 在本机构建" >&2
    exit 1
  fi

  mkdir -p "$(dirname "$FRONTEND_OUT_DIR")"
  if ! mkdir "$FRONTEND_OUT_DIR"; then
    echo "ERROR: 创建前端输出目录失败: ${FRONTEND_OUT_DIR}" >&2
    exit 1
  fi
  if ! zstd -dc "$FE_ARCHIVE" | tar -xf - -C "$FRONTEND_OUT_DIR"; then
    rm -rf "$FRONTEND_OUT_DIR" 2>/dev/null || true
    echo "ERROR: 解压前端静态包失败: ${FRONTEND_OUT_DIR}" >&2
    exit 1
  fi
  if [ ! -s "${FRONTEND_OUT_DIR}/index.html" ] || [ ! -s "${FRONTEND_OUT_DIR}/version.json" ] \
     || [ ! -d "${FRONTEND_OUT_DIR}/assets" ] || [ ! -s "${FRONTEND_OUT_DIR}/help/index.html" ]; then
    rm -rf "$FRONTEND_OUT_DIR" 2>/dev/null || true
    echo "ERROR: 前端静态包缺少必要产物 (index.html/version.json/assets/help/index.html)" >&2
    exit 1
  fi
  echo "[remote_build] OK: Production bundle synced to ${FRONTEND_OUT_DIR}"
fi

if [ "$NEED_GATEWAY" -eq 1 ]; then
  GW_ARCHIVE="${LOCAL_ART_DIR}/gateway.tar.zst"
  GW_SHA_FILE="${LOCAL_ART_DIR}/gateway.tar.zst.sha256"

  echo "[remote_build] Verifying SHA-256 for ${GW_ARCHIVE}"
  if ! _verify_sha256_file "$GW_ARCHIVE" "$GW_SHA_FILE"; then
    echo "ERROR: 渠道网关产物校验不一致，已中止部署；可用 --local-build 在本机构建" >&2
    exit 1
  fi

  mkdir -p "$(dirname "$GATEWAY_OUT_DIR")"
  if ! mkdir "$GATEWAY_OUT_DIR"; then
    echo "ERROR: 创建渠道网关输出目录失败: ${GATEWAY_OUT_DIR}" >&2
    exit 1
  fi
  if ! zstd -dc "$GW_ARCHIVE" | tar -xf - -C "$GATEWAY_OUT_DIR"; then
    rm -rf "$GATEWAY_OUT_DIR" 2>/dev/null || true
    echo "ERROR: 解压渠道网关产物失败: ${GATEWAY_OUT_DIR}" >&2
    exit 1
  fi
  if [ ! -f "${GATEWAY_OUT_DIR}/dist/index.mjs" ] || [ ! -d "${GATEWAY_OUT_DIR}/node_modules" ]; then
    rm -rf "$GATEWAY_OUT_DIR" 2>/dev/null || true
    echo "ERROR: 渠道网关产物缺少 dist/index.mjs 或 node_modules/" >&2
    exit 1
  fi
  echo "[remote_build] OK: Gateway bundle synced to ${GATEWAY_OUT_DIR}"
fi

echo "[remote_build] Remote build completed for ${SHORT_SHA}"
