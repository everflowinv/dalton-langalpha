"""Unit tests for Stage 1 remote build (`remote_build.sh`) and `deploy_main.sh` default vs `--local-build` branches.

Covers:
- `remote_build.sh` with fake `ssh`, `rsync`, `docker`, `zstd`, `pnpm`, `node`:
  - happy path for backend image + frontend/help + channel gateway, including `rsync --partial`,
    SHA-256 + image ID verification, `docker load`, offline container import check, and strict
    `VITE_*` public whitelist filtering (production secrets never sent to builder)
  - remote host unreachable (`ssh` fails) -> aborts cleanly without `docker load`, hints `--local-build`
  - archive SHA-256 mismatch -> aborts BEFORE `docker load` (never invokes `docker load`)
  - loaded Docker image ID mismatch -> aborts after `docker load` and skips import check
  - missing required env vars -> fails cleanly with no hardcoded host/dir defaults
- `deploy_main.sh`:
  - default path calls `remote_build.sh` only for artifacts that need building (skips `--backend-tag`
    when image inputs are unchanged; passes `--backend-tag` when `pyproject.toml` changes)
  - default path aborts on remote build failure without touching live services and prints
    `可用 --local-build 在本机构建`
  - `--local-build` skips `remote_build.sh` and runs the existing local build path
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from tests.unit.dalton.test_deploy_main_image_rebuild import (
    _deploy_env_dict,
    _setup_image_deploy_env,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_REMOTE_BUILD_SCRIPT = _REPO_ROOT / "scripts/dalton/ops/prod/remote_build.sh"
_VITE_WHITELIST_FILE = _REPO_ROOT / "scripts/dalton/ops/prod/remote_build_vite_whitelist.txt"
_DOCKER_BUILD_SCRIPT = _REPO_ROOT / "scripts/dalton/docker_build_backend.sh"


def _setup_remote_build_harness(
    tmp_path: Path,
    *,
    ssh_unreachable: bool = False,
    corrupt_backend_archive: bool = False,
    wrong_loaded_image_id: bool = False,
    remote_docker_info_platform: str = "linux/aarch64",
    remote_image_platform: str = "linux/arm64",
    extra_dotenv_lines: list[str] | None = None,
) -> dict[str, Path | str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)

    (repo / "scripts/dalton/ops/prod").mkdir(parents=True)
    (repo / "web").mkdir(parents=True)
    (repo / "integrations/dalton-channel-gateway/src").mkdir(parents=True)
    (repo / "docker-compose.yml").write_text("services:\n  backend:\n    build: .\n")
    (repo / "docker-compose.dalton.yml").write_text("services:\n  backend:\n    image: dalton-langalpha-backend\n")
    (repo / "web/package.json").write_text('{"name":"web"}\n')
    (repo / "integrations/dalton-channel-gateway/package.json").write_text('{"name":"gw"}\n')
    (repo / "integrations/dalton-channel-gateway/pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (repo / "integrations/dalton-channel-gateway/tsconfig.json").write_text("{}\n")
    (repo / "integrations/dalton-channel-gateway/build.mjs").write_text("console.log('gw');\n")
    (repo / "integrations/dalton-channel-gateway/src/index.ts").write_text("export const ok = true;\n")

    captured_remote_env = tmp_path / "captured_remote_frontend.env"
    remote_docker_log = tmp_path / "remote_docker.jsonl"
    local_docker_log = tmp_path / "local_docker.jsonl"
    rsync_log = tmp_path / "rsync.jsonl"
    ssh_log = tmp_path / "ssh.jsonl"
    expected_image_id = "sha256:" + ("a" * 64)
    loaded_image_id = ("sha256:" + ("b" * 64)) if wrong_loaded_image_id else expected_image_id

    shutil.copy2(_DOCKER_BUILD_SCRIPT, repo / "scripts/dalton/docker_build_backend.sh")
    shutil.copy2(_REMOTE_BUILD_SCRIPT, repo / "scripts/dalton/ops/prod/remote_build.sh")
    shutil.copy2(_VITE_WHITELIST_FILE, repo / "scripts/dalton/ops/prod/remote_build_vite_whitelist.txt")

    (repo / "scripts/dalton/build_frontend_prod.sh").write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
out_dir="web/dist"
while [ $# -gt 0 ]; do
  case "$1" in
    --require-supabase) ;;
    --out-dir) out_dir="$2"; shift ;;
    --out-dir=*) out_dir="${{1#--out-dir=}}" ;;
  esac
  shift
done
if [ -n "${{DALTON_ENV_FILE:-}}" ] && [ -f "$DALTON_ENV_FILE" ]; then
  cp "$DALTON_ENV_FILE" "{captured_remote_env}"
fi
mkdir -p "${{out_dir}}/assets" "${{out_dir}}/help"
echo '<!doctype html><html></html>' > "${{out_dir}}/index.html"
echo '{{"build":"index-remote.js"}}' > "${{out_dir}}/version.json"
echo 'console.log("ok");' > "${{out_dir}}/assets/index-remote.js"
echo '<h1>Help</h1>' > "${{out_dir}}/help/index.html"
echo 'OK: Production bundle'
""",
        encoding="utf-8",
    )
    (repo / "scripts/dalton/build_frontend_prod.sh").chmod(0o755)

    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial"], check=True)
    head_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    # Production .env with public VITE_* vars (including ones not named in the non-VITE whitelist),
    # whitelisted non-VITE vars, and server secrets (including a server-side ${...} interpolation).
    dotenv_lines = [
        "APP_ENV=dalton",
        "BRAND_NAME=Everflow",
        "VITE_DALTON_AUTH=supabase",
        "SUPABASE_URL=https://example.supabase.co",
        "SUPABASE_PUBLISHABLE_KEY=sb_publishable_public_123",
        "DOCS_SITE_ORIGIN=https://everflow.example.com",
        "VITE_SENTRY_DSN=https://pub@sentry.example.com/1",
        "VITE_DALTON_MODE=prod",
        "VITE_PLATFORM_URL=https://platform.example.com",
        "VITE_APP_ENTRY_PATH=/app",
        "VITE_AUTH_USER_ID=public-user-hint",
        "SENTRY_AUTH_TOKEN=secret_sentry_token_must_not_leak",
        "SUPABASE_SECRET_KEY=secret_supabase_service_role_must_not_leak",
        "INTERNAL_SERVICE_TOKEN=secret_internal_token_must_not_leak",
        "BYOK_ENCRYPTION_KEY=secret_byok_key_must_not_leak",
        "DB_PASSWORD=secret_db_password_must_not_leak",
        "REDIS_URL=redis://:${DB_PASSWORD}@redis:6379/0",
    ]
    if extra_dotenv_lines:
        dotenv_lines.extend(extra_dotenv_lines)
    (repo / ".env").write_text("\n".join(dotenv_lines) + "\n", encoding="utf-8")

    remote_home = tmp_path / "remote_home"
    remote_home.mkdir()
    remote_bin = tmp_path / "remote_bin"
    remote_bin.mkdir()
    local_bin = tmp_path / "local_bin"
    local_bin.mkdir()
    staging_dir = tmp_path / "ssd_staging"
    staging_dir.mkdir()

    # Fake zstd (identity passthrough using gzip or raw copy so test does not depend on host zstd).
    fake_zstd_code = """#!/usr/bin/env python3
import sys
args = sys.argv[1:]
if "-dc" in args:
    path = [a for a in args if not a.startswith("-")][-1]
    with open(path, "rb") as fh:
        sys.stdout.buffer.write(fh.read())
    sys.exit(0)
if "-o" in args:
    out_path = args[args.index("-o") + 1]
    data = sys.stdin.buffer.read()
    with open(out_path, "wb") as fh:
        fh.write(data)
    sys.exit(0)
sys.exit(1)
"""
    for bindir in (remote_bin, local_bin):
        p = bindir / "zstd"
        p.write_text(fake_zstd_code, encoding="utf-8")
        p.chmod(0o755)

    # Fake remote pnpm & node for frontend & gateway build.
    (remote_bin / "pnpm").write_text("#!/usr/bin/env bash\nmkdir -p node_modules\nexit 0\n", encoding="utf-8")
    (remote_bin / "pnpm").chmod(0o755)
    (remote_bin / "node").write_text(
        "#!/usr/bin/env bash\nmkdir -p dist\necho 'export const ok = true;' > dist/index.mjs\nexit 0\n",
        encoding="utf-8",
    )
    (remote_bin / "node").chmod(0o755)

    # Fake remote docker: records compose build env/args, serves platform/id, writes tar payload on save.
    (remote_bin / "docker").write_text(
        f"""#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
with open({str(remote_docker_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "argv": argv,
        "env": {{
            k: os.environ.get(k)
            for k in (
                "BUILD_GIT_SHA",
                "BUILD_GIT_DIRTY",
                "DOCKER_DEFAULT_PLATFORM",
                "DALTON_PYPI_MIRROR",
                "INSTALL_FULL_CHROMIUM",
                "INSTALL_OBSERVABILITY",
                "OTEL_EXPORTER_OTLP_ENDPOINT",
            )
        }},
    }}) + "\\n")
if argv[:1] == ["info"]:
    print({remote_docker_info_platform!r})
    sys.exit(0)
if argv[:2] == ["image", "inspect"]:
    fmt = argv[argv.index("--format") + 1] if "--format" in argv else ""
    if "Architecture" in fmt:
        print({remote_image_platform!r})
    else:
        print({expected_image_id!r})
    sys.exit(0)
if argv[:1] == ["save"]:
    sys.stdout.buffer.write(b"FAKE_DOCKER_IMAGE_ARCHIVE_PAYLOAD_V1")
    sys.exit(0)
sys.exit(0)
""",
        encoding="utf-8",
    )
    (remote_bin / "docker").chmod(0o755)

    # Fake local docker: records load/inspect/run calls.
    (local_bin / "docker").write_text(
        f"""#!/usr/bin/env python3
import json, sys
argv = sys.argv[1:]
with open({str(local_docker_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": argv}}) + "\\n")
if argv[:1] == ["load"]:
    _ = sys.stdin.buffer.read()
    print("Loaded image: candidate")
    sys.exit(0)
if argv[:2] == ["image", "inspect"]:
    print({loaded_image_id!r})
    sys.exit(0)
if argv[:1] == ["run"]:
    sys.exit(0)
sys.exit(0)
""",
        encoding="utf-8",
    )
    (local_bin / "docker").chmod(0o755)

    # Fake ssh: executes remote command locally under remote_home + remote_bin, or fails if unreachable.
    (local_bin / "ssh").write_text(
        f"""#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
with open({str(ssh_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": args}}) + "\\n")
if {ssh_unreachable!r}:
    sys.stderr.write("ssh: connect to host builder port 22: Connection refused\\n")
    sys.exit(255)
# Strip -o <opt> pairs to find host and remote command.
i = 0
while i < len(args) and args[i].startswith("-"):
    if args[i] == "-o":
        i += 2
    else:
        i += 1
host = args[i]
remote_cmd = " ".join(args[i + 1:])
env = os.environ.copy()
env["HOME"] = {str(remote_home)!r}
env["PATH"] = {str(remote_bin)!r} + ":" + env.get("PATH", "/usr/bin:/bin")
proc = subprocess.run(["/bin/bash", "-c", remote_cmd], env=env)
sys.exit(proc.returncode)
""",
        encoding="utf-8",
    )
    (local_bin / "ssh").chmod(0o755)

    # Fake rsync: copies between local paths and host:path; optionally corrupts backend.tar.zst on pull.
    (local_bin / "rsync").write_text(
        f"""#!/usr/bin/env python3
import json, os, shutil, sys
from pathlib import Path
args = sys.argv[1:]
with open({str(rsync_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": args}}) + "\\n")
positional = []
i = 0
while i < len(args):
    a = args[i]
    if a == "-e":
        i += 2
        continue
    if a.startswith("-"):
        i += 1
        continue
    positional.append(a)
    i += 1
src_raw, dst_raw = positional[-2], positional[-1]
src = src_raw.split(":", 1)[1] if ":" in src_raw else src_raw
dst = dst_raw.split(":", 1)[1] if ":" in dst_raw else dst_raw
src_p, dst_p = Path(src), Path(dst)
if src_raw.endswith("/") and src_p.is_dir():
    dst_p.mkdir(parents=True, exist_ok=True)
    for item in src_p.iterdir():
        target = dst_p / item.name
        if item.is_dir():
            shutil.copytree(item, target, dirs_exist_ok=True)
        else:
            shutil.copy2(item, target)
    if {corrupt_backend_archive!r} and (dst_p / "backend.tar.zst").is_file():
        (dst_p / "backend.tar.zst").write_bytes(b"TAMPERED_ARCHIVE_BYTES")
else:
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_p, dst_p)
sys.exit(0)
""",
        encoding="utf-8",
    )
    (local_bin / "rsync").chmod(0o755)

    # Ensure python3 is reachable in minimal PATH.
    (local_bin / "python3").symlink_to(sys.executable)
    (remote_bin / "python3").symlink_to(sys.executable)

    return {
        "repo": repo,
        "head_sha": head_sha,
        "local_bin": local_bin,
        "remote_home": remote_home,
        "staging_dir": staging_dir,
        "captured_remote_env": captured_remote_env,
        "remote_docker_log": remote_docker_log,
        "local_docker_log": local_docker_log,
        "rsync_log": rsync_log,
        "ssh_log": ssh_log,
        "expected_image_id": expected_image_id,
    }


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_remote_build_happy_path_backend_frontend_gateway_and_vite_whitelist(tmp_path: Path) -> None:
    # Daemon reports linux/aarch64 (Colima on Apple Silicon) while built image reports linux/arm64.
    ctx = _setup_remote_build_harness(
        tmp_path,
        remote_docker_info_platform="linux/aarch64",
        remote_image_platform="linux/arm64",
    )
    repo = Path(ctx["repo"])
    head_sha = str(ctx["head_sha"])
    fe_out = repo / "web/releases/rel-remote-1"
    gw_out = repo / "integrations/dalton-channel-gateway/.deploy-releases/gw-remote-1"
    tag = f"dalton-langalpha-backend:candidate-{head_sha[:12]}"
    remote_build_dir = str(Path(ctx["remote_home"]) / "dalton-remote-build")

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{ctx['local_bin']}:/usr/bin:/bin",
            "DALTON_REPO_ROOT": str(repo),
            "DALTON_REMOTE_BUILD_HOST": "fake-m4-builder",
            "DALTON_REMOTE_BUILD_DIR": remote_build_dir,
            "DALTON_REMOTE_STAGING_DIR": str(ctx["staging_dir"]),
        }
    )

    res = subprocess.run(
        [
            "bash",
            str(repo / "scripts/dalton/ops/prod/remote_build.sh"),
            "--commit",
            head_sha,
            "--backend-tag",
            tag,
            "--frontend-out-dir",
            str(fe_out),
            "--gateway-out-dir",
            str(gw_out),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr

    # Remote docker build received clean git SHA + DIRTY=false + linux/arm64 + INSTALL_OBSERVABILITY=false.
    remote_docker = _read_jsonl(Path(ctx["remote_docker_log"]))
    compose_builds = [c for c in remote_docker if c["argv"][:1] == ["compose"]]
    assert len(compose_builds) == 1
    build_env = compose_builds[0]["env"]
    assert build_env["BUILD_GIT_SHA"] == head_sha[:8]
    assert build_env["BUILD_GIT_DIRTY"] == "false"
    assert build_env["DOCKER_DEFAULT_PLATFORM"] == "linux/arm64"
    assert build_env["INSTALL_OBSERVABILITY"] == "false"

    # rsync used --partial.
    rsync_calls = _read_jsonl(Path(ctx["rsync_log"]))
    assert len(rsync_calls) >= 2
    assert all("--partial" in c["argv"] for c in rsync_calls)

    # Local docker executed load -> image inspect -> run import check.
    local_docker = _read_jsonl(Path(ctx["local_docker_log"]))
    verbs = [c["argv"][0] for c in local_docker]
    assert verbs == ["load", "image", "run"]
    assert tag in local_docker[2]["argv"]
    assert "PYTHONPATH=/app/src" in local_docker[2]["argv"]

    # Frontend & gateway artifacts extracted and complete.
    assert (fe_out / "index.html").is_file()
    assert (fe_out / "version.json").is_file()
    assert (fe_out / "help/index.html").is_file()
    assert (gw_out / "dist/index.mjs").is_file()
    assert (gw_out / "node_modules").is_dir()

    # All VITE_* vars and whitelisted non-VITE vars reached the remote builder; secrets stayed on prod.
    sent_env = Path(ctx["captured_remote_env"]).read_text(encoding="utf-8")
    for expected_key in (
        "APP_ENV='dalton'",
        "BRAND_NAME='Everflow'",
        "VITE_DALTON_AUTH='supabase'",
        "SUPABASE_URL='https://example.supabase.co'",
        "SUPABASE_PUBLISHABLE_KEY='sb_publishable_public_123'",
        "DOCS_SITE_ORIGIN='https://everflow.example.com'",
        "VITE_SENTRY_DSN='https://pub@sentry.example.com/1'",
        "VITE_DALTON_MODE='prod'",
        "VITE_PLATFORM_URL='https://platform.example.com'",
        "VITE_APP_ENTRY_PATH='/app'",
        "VITE_AUTH_USER_ID='public-user-hint'",
    ):
        assert expected_key in sent_env
    for secret in (
        "SENTRY_AUTH_TOKEN",
        "secret_sentry_token",
        "SUPABASE_SECRET_KEY",
        "secret_supabase_service_role",
        "INTERNAL_SERVICE_TOKEN",
        "secret_internal_token",
        "BYOK_ENCRYPTION_KEY",
        "DB_PASSWORD",
        "REDIS_URL",
    ):
        assert secret not in sent_env


def test_remote_build_rejects_daemon_platform_mismatch(tmp_path: Path) -> None:
    ctx = _setup_remote_build_harness(
        tmp_path,
        remote_docker_info_platform="linux/x86_64",
        remote_image_platform="linux/arm64",
    )
    repo = Path(ctx["repo"])
    head_sha = str(ctx["head_sha"])
    tag = f"dalton-langalpha-backend:candidate-{head_sha[:12]}"

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{ctx['local_bin']}:/usr/bin:/bin",
            "DALTON_REPO_ROOT": str(repo),
            "DALTON_REMOTE_BUILD_HOST": "fake-x86-builder",
            "DALTON_REMOTE_BUILD_DIR": str(Path(ctx["remote_home"]) / "dalton-remote-build"),
            "DALTON_REMOTE_STAGING_DIR": str(ctx["staging_dir"]),
        }
    )

    res = subprocess.run(
        [
            "bash",
            str(repo / "scripts/dalton/ops/prod/remote_build.sh"),
            "--commit",
            head_sha,
            "--backend-tag",
            tag,
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert "Docker 平台不匹配" in res.stderr
    assert "可用 --local-build 在本机构建" in res.stderr
    assert _read_jsonl(Path(ctx["rsync_log"])) == []
    assert _read_jsonl(Path(ctx["local_docker_log"])) == []


def test_remote_build_rejects_tilde_or_relative_remote_build_dir(tmp_path: Path) -> None:
    ctx = _setup_remote_build_harness(tmp_path)
    repo = Path(ctx["repo"])
    head_sha = str(ctx["head_sha"])
    tag = f"dalton-langalpha-backend:candidate-{head_sha[:12]}"

    for bad_dir in ("~/dalton-remote-build", "dalton-remote-build"):
        env = os.environ.copy()
        env.update(
            {
                "PATH": f"{ctx['local_bin']}:/usr/bin:/bin",
                "DALTON_REPO_ROOT": str(repo),
                "DALTON_REMOTE_BUILD_HOST": "fake-m4-builder",
                "DALTON_REMOTE_BUILD_DIR": bad_dir,
                "DALTON_REMOTE_STAGING_DIR": str(ctx["staging_dir"]),
            }
        )
        res = subprocess.run(
            [
                "bash",
                str(repo / "scripts/dalton/ops/prod/remote_build.sh"),
                "--commit",
                head_sha,
                "--backend-tag",
                tag,
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0, bad_dir
        assert "绝对路径" in res.stderr
        assert "可用 --local-build 在本机构建" in res.stderr
    assert _read_jsonl(Path(ctx["ssh_log"])) == []


def test_remote_build_rejects_env_var_expansion_and_never_sends_secret(tmp_path: Path) -> None:
    fake_secret = "FAKE_SECRET_MUST_NEVER_BE_SENT_998877"
    for label, bad_line in (
        ("vite_braced_ref", "VITE_API_BASE_URL=${FAKE_PROD_SECRET}"),
        ("whitelisted_braced_ref", 'DOCS_SITE_ORIGIN="https://${FAKE_PROD_SECRET}.example.com"'),
        ("cmd_substitution", "VITE_CUSTOM_TAG=$(echo leaked)"),
    ):
        case_dir = tmp_path / label
        case_dir.mkdir()
        ctx = _setup_remote_build_harness(
            case_dir,
            extra_dotenv_lines=[f"FAKE_PROD_SECRET={fake_secret}", bad_line],
        )
        repo = Path(ctx["repo"])
        head_sha = str(ctx["head_sha"])
        fe_out = repo / "web/releases/rel-reject"

        env = os.environ.copy()
        env.update(
            {
                "PATH": f"{ctx['local_bin']}:/usr/bin:/bin",
                "DALTON_REPO_ROOT": str(repo),
                "DALTON_REMOTE_BUILD_HOST": "fake-m4-builder",
                "DALTON_REMOTE_BUILD_DIR": str(Path(ctx["remote_home"]) / "dalton-remote-build"),
                "DALTON_REMOTE_STAGING_DIR": str(ctx["staging_dir"]),
            }
        )

        res = subprocess.run(
            [
                "bash",
                str(repo / "scripts/dalton/ops/prod/remote_build.sh"),
                "--commit",
                head_sha,
                "--frontend-out-dir",
                str(fe_out),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0, label
        assert "不支持变量展开" in res.stderr
        assert fake_secret not in res.stdout
        assert fake_secret not in res.stderr
        assert not Path(ctx["captured_remote_env"]).exists()
        assert _read_jsonl(Path(ctx["ssh_log"])) == []


def test_remote_build_resolves_install_observability_boolean_on_prod(tmp_path: Path) -> None:
    secret_otel_endpoint = "http://otel-internal-secret.prod.local:4318"
    cases = [
        ("otel_enables_observability", [f"OTEL_EXPORTER_OTLP_ENDPOINT={secret_otel_endpoint}"], "true"),
        (
            "explicit_false_overrides_otel",
            ["INSTALL_OBSERVABILITY=false", f"OTEL_EXPORTER_OTLP_ENDPOINT={secret_otel_endpoint}"],
            "false",
        ),
        ("explicit_true", ["INSTALL_OBSERVABILITY=true"], "true"),
        ("default_false", [], "false"),
    ]
    for label, extra_lines, expected_bool in cases:
        case_dir = tmp_path / label
        case_dir.mkdir()
        ctx = _setup_remote_build_harness(case_dir, extra_dotenv_lines=extra_lines)
        repo = Path(ctx["repo"])
        head_sha = str(ctx["head_sha"])
        tag = f"dalton-langalpha-backend:candidate-{head_sha[:12]}"

        env = os.environ.copy()
        env.pop("INSTALL_OBSERVABILITY", None)
        env.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
        env.update(
            {
                "PATH": f"{ctx['local_bin']}:/usr/bin:/bin",
                "DALTON_REPO_ROOT": str(repo),
                "DALTON_REMOTE_BUILD_HOST": "fake-m4-builder",
                "DALTON_REMOTE_BUILD_DIR": str(Path(ctx["remote_home"]) / "dalton-remote-build"),
                "DALTON_REMOTE_STAGING_DIR": str(ctx["staging_dir"]),
            }
        )

        res = subprocess.run(
            [
                "bash",
                str(repo / "scripts/dalton/ops/prod/remote_build.sh"),
                "--commit",
                head_sha,
                "--backend-tag",
                tag,
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"{label}: {res.stdout}\n{res.stderr}"
        remote_docker = _read_jsonl(Path(ctx["remote_docker_log"]))
        compose_builds = [c for c in remote_docker if c["argv"][:1] == ["compose"]]
        assert len(compose_builds) == 1, label
        argv = compose_builds[0]["argv"]
        build_env = compose_builds[0]["env"]
        assert build_env["INSTALL_OBSERVABILITY"] == expected_bool, label
        assert build_env["OTEL_EXPORTER_OTLP_ENDPOINT"] is None, label
        assert any(
            argv[i] == "--build-arg" and argv[i + 1] == f"INSTALL_OBSERVABILITY={expected_bool}"
            for i in range(len(argv) - 1)
        ), f"{label}: {argv}"
        assert secret_otel_endpoint not in json.dumps(compose_builds[0]), label


def test_remote_build_aborts_when_remote_host_unreachable(tmp_path: Path) -> None:
    ctx = _setup_remote_build_harness(tmp_path, ssh_unreachable=True)
    repo = Path(ctx["repo"])
    head_sha = str(ctx["head_sha"])
    fe_out = repo / "web/releases/rel-unreachable"
    tag = f"dalton-langalpha-backend:candidate-{head_sha[:12]}"

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{ctx['local_bin']}:/usr/bin:/bin",
            "DALTON_REPO_ROOT": str(repo),
            "DALTON_REMOTE_BUILD_HOST": "unreachable-builder",
            "DALTON_REMOTE_BUILD_DIR": str(Path(ctx["remote_home"]) / "dalton-remote-build"),
            "DALTON_REMOTE_STAGING_DIR": str(ctx["staging_dir"]),
        }
    )

    res = subprocess.run(
        [
            "bash",
            str(repo / "scripts/dalton/ops/prod/remote_build.sh"),
            "--commit",
            head_sha,
            "--backend-tag",
            tag,
            "--frontend-out-dir",
            str(fe_out),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert "可用 --local-build 在本机构建" in res.stderr
    assert _read_jsonl(Path(ctx["rsync_log"])) == []
    assert _read_jsonl(Path(ctx["local_docker_log"])) == []
    assert not fe_out.exists()


def test_remote_build_aborts_without_docker_load_on_sha256_mismatch(tmp_path: Path) -> None:
    ctx = _setup_remote_build_harness(tmp_path, corrupt_backend_archive=True)
    repo = Path(ctx["repo"])
    head_sha = str(ctx["head_sha"])
    tag = f"dalton-langalpha-backend:candidate-{head_sha[:12]}"

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{ctx['local_bin']}:/usr/bin:/bin",
            "DALTON_REPO_ROOT": str(repo),
            "DALTON_REMOTE_BUILD_HOST": "fake-m4-builder",
            "DALTON_REMOTE_BUILD_DIR": str(Path(ctx["remote_home"]) / "dalton-remote-build"),
            "DALTON_REMOTE_STAGING_DIR": str(ctx["staging_dir"]),
        }
    )

    res = subprocess.run(
        [
            "bash",
            str(repo / "scripts/dalton/ops/prod/remote_build.sh"),
            "--commit",
            head_sha,
            "--backend-tag",
            tag,
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert "SHA-256 校验不一致" in res.stderr
    assert "拒绝执行 docker load" in res.stderr
    assert _read_jsonl(Path(ctx["local_docker_log"])) == []


def test_remote_build_aborts_on_image_id_mismatch_and_skips_import_check(tmp_path: Path) -> None:
    ctx = _setup_remote_build_harness(tmp_path, wrong_loaded_image_id=True)
    repo = Path(ctx["repo"])
    head_sha = str(ctx["head_sha"])
    tag = f"dalton-langalpha-backend:candidate-{head_sha[:12]}"

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{ctx['local_bin']}:/usr/bin:/bin",
            "DALTON_REPO_ROOT": str(repo),
            "DALTON_REMOTE_BUILD_HOST": "fake-m4-builder",
            "DALTON_REMOTE_BUILD_DIR": str(Path(ctx["remote_home"]) / "dalton-remote-build"),
            "DALTON_REMOTE_STAGING_DIR": str(ctx["staging_dir"]),
        }
    )

    res = subprocess.run(
        [
            "bash",
            str(repo / "scripts/dalton/ops/prod/remote_build.sh"),
            "--commit",
            head_sha,
            "--backend-tag",
            tag,
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert "镜像 ID 不一致" in res.stderr
    local_docker = _read_jsonl(Path(ctx["local_docker_log"]))
    assert [c["argv"][0] for c in local_docker] == ["load", "image"]


def test_remote_build_requires_env_vars_without_hardcoded_defaults(tmp_path: Path) -> None:
    ctx = _setup_remote_build_harness(tmp_path)
    repo = Path(ctx["repo"])
    head_sha = str(ctx["head_sha"])

    env = {
        "PATH": f"{ctx['local_bin']}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "DALTON_REPO_ROOT": str(repo),
    }

    res = subprocess.run(
        [
            "bash",
            str(repo / "scripts/dalton/ops/prod/remote_build.sh"),
            "--commit",
            head_sha,
            "--backend-tag",
            "dalton-langalpha-backend:candidate-test",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    for var in ("DALTON_REMOTE_BUILD_HOST", "DALTON_REMOTE_BUILD_DIR", "DALTON_REMOTE_STAGING_DIR"):
        assert var in res.stderr
    assert "可用 --local-build 在本机构建" in res.stderr
    assert _read_jsonl(Path(ctx["ssh_log"])) == []


def _write_fake_remote_build_script(
    path: Path,
    *,
    calls_file: Path,
    images_file: Path,
    fail: bool = False,
    head_record_file: Path | None = None,
    sleep_seconds: float = 0.0,
) -> None:
    head_snippet = ""
    if head_record_file is not None:
        head_snippet = f'git -C "${{DALTON_REPO_ROOT:-.}}" rev-parse HEAD >> "{head_record_file}"\n'
    sleep_snippet = f"/bin/sleep {sleep_seconds}\n" if sleep_seconds > 0 else ""
    path.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "{calls_file}"
{head_snippet}{sleep_snippet}if [ "{1 if fail else 0}" = "1" ]; then
  echo "ERROR: simulated remote builder unreachable" >&2
  exit 1
fi
backend_tag=""
fe_out=""
gw_out=""
while [ $# -gt 0 ]; do
  case "$1" in
    --backend-tag) backend_tag="$2"; shift ;;
    --frontend-out-dir) fe_out="$2"; shift ;;
    --gateway-out-dir) gw_out="$2"; shift ;;
    --commit|--project-name|--frontend-release-id) shift ;;
  esac
  shift
done
if [ -n "$backend_tag" ]; then
  echo "${{backend_tag}}=sha256:remotebuilt0001" >> "{images_file}"
fi
if [ -n "$fe_out" ]; then
  mkdir -p "${{fe_out}}/assets" "${{fe_out}}/help"
  echo '<!doctype html><div id="root">remote</div><script type="module" src="/assets/index-remote.js"></script>' > "${{fe_out}}/index.html"
  echo '{{"build":"index-remote.js"}}' > "${{fe_out}}/version.json"
  echo 'console.log("remote");' > "${{fe_out}}/assets/index-remote.js"
  echo '<h1>Help</h1>' > "${{fe_out}}/help/index.html"
  echo "[remote_build] OK: Production bundle synced to ${{fe_out}}"
fi
if [ -n "$gw_out" ]; then
  mkdir -p "${{gw_out}}/dist" "${{gw_out}}/node_modules"
  echo 'export const ok = true;' > "${{gw_out}}/dist/index.mjs"
fi
exit 0
""",
        encoding="utf-8",
    )
    path.chmod(0o755)


def test_deploy_main_default_uses_remote_build_only_for_needed_artifacts(tmp_path: Path) -> None:
    # Case A: regular app change (no backend image rebuild inputs changed).
    case_a = tmp_path / "case_a"
    case_a.mkdir()
    ctx_a = _setup_image_deploy_env(case_a, change_files={"web/src/App.tsx": "export const x = 2;\n"})
    calls_a = case_a / "remote_calls.txt"
    head_during_remote_a = case_a / "head_during_remote.txt"
    fake_remote_a = case_a / "fake_remote_build.sh"
    _write_fake_remote_build_script(
        fake_remote_a,
        calls_file=calls_a,
        images_file=case_a / "docker_images.list",
        head_record_file=head_during_remote_a,
    )
    res_a = subprocess.run(
        ["bash", str(Path(ctx_a["repo"]) / "scripts/dalton/ops/prod/deploy_main.sh")],
        env=_deploy_env_dict(ctx_a, case_a, {"DALTON_REMOTE_BUILD_SCRIPT": str(fake_remote_a)}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_a.returncode == 0, res_a.stdout + res_a.stderr
    assert "image_rebuilt=0" in res_a.stdout
    # Remote build executed BEFORE fast-forwarding production checkout!
    assert head_during_remote_a.read_text(encoding="utf-8").strip() == ctx_a["v1"]
    recorded_a = calls_a.read_text(encoding="utf-8")
    assert f"--commit {ctx_a['v2']}" in recorded_a
    assert "--frontend-out-dir" in recorded_a
    assert "--backend-tag" not in recorded_a
    assert "--gateway-out-dir" not in recorded_a
    events_a = Path(ctx_a["events_trace"]).read_text(encoding="utf-8").splitlines()
    assert "frontend_build:start" not in events_a
    assert not any(e.startswith("docker:compose_build:") for e in events_a)

    # Case B: pyproject.toml changed -> backend image rebuild needed via remote_build.sh.
    case_b = tmp_path / "case_b"
    case_b.mkdir()
    ctx_b = _setup_image_deploy_env(
        case_b,
        change_files={"pyproject.toml": '[project]\nname = "dalton"\nversion = "1.2.0"\n'},
    )
    calls_b = case_b / "remote_calls.txt"
    head_during_remote_b = case_b / "head_during_remote.txt"
    fake_remote_b = case_b / "fake_remote_build.sh"
    _write_fake_remote_build_script(
        fake_remote_b,
        calls_file=calls_b,
        images_file=case_b / "docker_images.list",
        head_record_file=head_during_remote_b,
    )
    res_b = subprocess.run(
        ["bash", str(Path(ctx_b["repo"]) / "scripts/dalton/ops/prod/deploy_main.sh")],
        env=_deploy_env_dict(ctx_b, case_b, {"DALTON_REMOTE_BUILD_SCRIPT": str(fake_remote_b)}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_b.returncode == 0, res_b.stdout + res_b.stderr
    assert "image_rebuilt=1" in res_b.stdout
    assert head_during_remote_b.read_text(encoding="utf-8").strip() == ctx_b["v1"]
    recorded_b = calls_b.read_text(encoding="utf-8")
    assert f"--commit {ctx_b['v2']}" in recorded_b
    assert "--backend-tag" in recorded_b
    assert "--skip-import-check" in recorded_b
    assert "--frontend-out-dir" in recorded_b
    events_b = Path(ctx_b["events_trace"]).read_text(encoding="utf-8").splitlines()
    assert "frontend_build:start" not in events_b
    assert not any(e.startswith("docker:compose_build:") for e in events_b)
    assert any(e.startswith("docker:compose_run:") for e in events_b)


def test_deploy_main_default_aborts_before_ff_on_remote_build_failure_and_hints_local_build(
    tmp_path: Path,
) -> None:
    # Case 1: image rebuild inputs changed + remote build fails before fast-forward.
    case_img = tmp_path / "fail_image"
    case_img.mkdir()
    ctx = _setup_image_deploy_env(
        case_img,
        change_files={"pyproject.toml": '[project]\nname = "dalton"\nversion = "1.3.0"\n'},
    )
    calls_file = case_img / "remote_calls.txt"
    head_record = case_img / "head_during_remote.txt"
    fake_remote = case_img / "fake_remote_fail.sh"
    _write_fake_remote_build_script(
        fake_remote,
        calls_file=calls_file,
        images_file=case_img / "docker_images.list",
        fail=True,
        head_record_file=head_record,
    )

    repo = Path(ctx["repo"])
    res = subprocess.run(
        ["bash", str(repo / "scripts/dalton/ops/prod/deploy_main.sh")],
        env=_deploy_env_dict(ctx, case_img, {"DALTON_REMOTE_BUILD_SCRIPT": str(fake_remote)}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert "可用 --local-build 在本机构建" in res.stderr
    assert head_record.read_text(encoding="utf-8").strip() == ctx["v1"]
    assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == ctx["v1"]
    assert "AUTO-REVERT ABORTED" not in res.stdout
    assert os.readlink(repo / "web/releases/current") == "v1-initial"
    assert not Path(ctx["pending_state_file"]).exists()
    events = Path(ctx["events_trace"]).read_text(encoding="utf-8").splitlines()
    assert not any(e.startswith("docker:restart:") or e.startswith("docker:compose_up:") for e in events)
    assert not any(e.startswith("docker:compose_build:") for e in events)

    # Case 2: migrating deploy WITHOUT image rebuild + remote build fails -> checkout STILL stays at v1
    # (never fast-forwarded, so migration protection never leaves working tree stranded at TARGET).
    case_mig = tmp_path / "fail_migrating"
    case_mig.mkdir()
    ctx_m = _setup_image_deploy_env(
        case_mig,
        change_files={"web/src/App.tsx": "export const y = 3;\n"},
        with_migration_change=True,
    )
    calls_m = case_mig / "remote_calls.txt"
    head_m = case_mig / "head_during_remote.txt"
    fake_remote_m = case_mig / "fake_remote_fail_mig.sh"
    _write_fake_remote_build_script(
        fake_remote_m,
        calls_file=calls_m,
        images_file=case_mig / "docker_images.list",
        fail=True,
        head_record_file=head_m,
    )
    repo_m = Path(ctx_m["repo"])
    res_m = subprocess.run(
        ["bash", str(repo_m / "scripts/dalton/ops/prod/deploy_main.sh")],
        env=_deploy_env_dict(ctx_m, case_mig, {"DALTON_REMOTE_BUILD_SCRIPT": str(fake_remote_m)}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_m.returncode != 0
    assert "可用 --local-build 在本机构建" in res_m.stderr
    assert head_m.read_text(encoding="utf-8").strip() == ctx_m["v1"]
    assert subprocess.check_output(["git", "-C", str(repo_m), "rev-parse", "HEAD"], text=True).strip() == ctx_m["v1"]
    assert "AUTO-REVERT ABORTED" not in res_m.stdout
    assert os.readlink(repo_m / "web/releases/current") == "v1-initial"
    events_m = Path(ctx_m["events_trace"]).read_text(encoding="utf-8").splitlines()
    assert not any(e.startswith("docker:restart:") or e.startswith("docker:compose_up:") for e in events_m)


def test_deploy_main_remote_build_uses_dedicated_timeout(tmp_path: Path) -> None:
    # Case A: DALTON_BACKEND_IMAGE_BUILD_TIMEOUT=1 does NOT cut off a 2s remote build when
    # DALTON_REMOTE_BUILD_TIMEOUT=30.
    case_ok = tmp_path / "timeout_independent"
    case_ok.mkdir()
    ctx_ok = _setup_image_deploy_env(case_ok, change_files={"web/src/App.tsx": "export const z = 1;\n"})
    fake_ok = case_ok / "fake_remote_slow_ok.sh"
    _write_fake_remote_build_script(
        fake_ok,
        calls_file=case_ok / "remote_calls.txt",
        images_file=case_ok / "docker_images.list",
        sleep_seconds=2.0,
    )
    res_ok = subprocess.run(
        ["bash", str(Path(ctx_ok["repo"]) / "scripts/dalton/ops/prod/deploy_main.sh")],
        env=_deploy_env_dict(
            ctx_ok,
            case_ok,
            {
                "DALTON_REMOTE_BUILD_SCRIPT": str(fake_ok),
                "DALTON_BACKEND_IMAGE_BUILD_TIMEOUT": "1",
                "DALTON_REMOTE_BUILD_TIMEOUT": "30",
            },
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr

    # Case B: DALTON_REMOTE_BUILD_TIMEOUT=1 times out a stuck remote build before fast-forward.
    case_to = tmp_path / "timeout_exceeded"
    case_to.mkdir()
    ctx_to = _setup_image_deploy_env(case_to, change_files={"web/src/App.tsx": "export const z = 2;\n"})
    fake_to = case_to / "fake_remote_hang.sh"
    _write_fake_remote_build_script(
        fake_to,
        calls_file=case_to / "remote_calls.txt",
        images_file=case_to / "docker_images.list",
        sleep_seconds=10.0,
    )
    repo_to = Path(ctx_to["repo"])
    res_to = subprocess.run(
        ["bash", str(repo_to / "scripts/dalton/ops/prod/deploy_main.sh")],
        env=_deploy_env_dict(
            ctx_to,
            case_to,
            {
                "DALTON_REMOTE_BUILD_SCRIPT": str(fake_to),
                "DALTON_REMOTE_BUILD_TIMEOUT": "1",
            },
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_to.returncode != 0
    assert "远程构建超时 (1s)" in res_to.stderr
    assert "可用 --local-build 在本机构建" in res_to.stderr
    assert subprocess.check_output(["git", "-C", str(repo_to), "rev-parse", "HEAD"], text=True).strip() == ctx_to["v1"]


def test_deploy_main_local_build_flag_uses_local_path_and_skips_remote_build(tmp_path: Path) -> None:
    ctx = _setup_image_deploy_env(
        tmp_path,
        change_files={"pyproject.toml": '[project]\nname = "dalton"\nversion = "1.4.0"\n'},
    )
    calls_file = tmp_path / "remote_calls.txt"
    fake_remote = tmp_path / "fake_remote_should_not_run.sh"
    _write_fake_remote_build_script(
        fake_remote,
        calls_file=calls_file,
        images_file=tmp_path / "docker_images.list",
        fail=True,
    )

    repo = Path(ctx["repo"])
    res = subprocess.run(
        ["bash", str(repo / "scripts/dalton/ops/prod/deploy_main.sh"), "--local-build"],
        env=_deploy_env_dict(ctx, tmp_path, {"DALTON_REMOTE_BUILD_SCRIPT": str(fake_remote)}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "image_rebuilt=1" in res.stdout
    assert not calls_file.exists(), "remote_build.sh must not run when --local-build is passed"
    events = Path(ctx["events_trace"]).read_text(encoding="utf-8").splitlines()
    assert "frontend_build:start" in events
    assert any(e.startswith("docker:compose_build:") for e in events)
