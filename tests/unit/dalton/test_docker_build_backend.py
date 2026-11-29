"""Static and behavioral tests for backend Docker image rebuild speedup (lane 126 r6):
- deploy/Dockerfile.dev carries BuildKit uv/Playwright cache mounts, UV_LINK_MODE=copy,
  DALTON-HOOK(backend-build-speed) annotations registered in check_hooks.sh, and an
  optional DALTON_PYPI_MIRROR build arg that defaults to empty (upstream PyPI behavior).
- scripts/dalton/Dockerfile.dalton carries matching BuildKit cache mounts and
  DALTON_PYPI_MIRROR support, while standalone core (docker-compose.core.yml) keeps
  DALTON_PYPI_MIRROR unset.
- scripts/dalton/docker_build_backend.sh and scripts/dalton/ops/prod/deploy_main.sh clear
  all six proxy env vars, pass empty proxy --build-arg flags for direct builds, and pass
  DALTON_PYPI_MIRROR=https://pypi.tuna.tsinghua.edu.cn/simple by default for Everflow
  production builds (with explicit empty override supported to fall back to official PyPI).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DOCKERFILE_DEV = _REPO_ROOT / "deploy/Dockerfile.dev"
_DOCKERFILE_DALTON = _REPO_ROOT / "scripts/dalton/Dockerfile.dalton"
_CHECK_HOOKS = _REPO_ROOT / "scripts/dalton/check_hooks.sh"
_COMPOSE_DALTON = _REPO_ROOT / "docker-compose.dalton.yml"
_COMPOSE_CORE = _REPO_ROOT / "docker-compose.core.yml"
_BUILD_SCRIPT = _REPO_ROOT / "scripts/dalton/docker_build_backend.sh"
_DEPLOY_SCRIPT = _REPO_ROOT / "scripts/dalton/ops/prod/deploy_main.sh"

_PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
)
_TUNA_MIRROR = "https://pypi.tuna.tsinghua.edu.cn/simple"


def test_dockerfile_dev_has_buildkit_caches_hook_markers_and_empty_default_mirror() -> None:
    text = _DOCKERFILE_DEV.read_text(encoding="utf-8")
    check_hooks_text = _CHECK_HOOKS.read_text(encoding="utf-8")

    # Upstream file modifications must be tagged and registered.
    assert text.count("# DALTON-HOOK(backend-build-speed):") >= 2
    assert '"backend-build-speed"' in check_hooks_text

    # BuildKit uv cache + UV_LINK_MODE=copy + optional mirror defaulting to empty.
    assert 'ARG DALTON_PYPI_MIRROR=""' in text
    assert "--mount=type=cache,id=dalton-uv-cache,target=/root/.cache/uv" in text
    assert "UV_LINK_MODE=copy" in text

    # Default empty DALTON_PYPI_MIRROR branch preserves exact upstream uv sync command;
    # non-empty mirror branch preserves uv.lock (--frozen) and verifies SHA-256 hashes.
    assert re.search(
        r'if \[ -n "\$DALTON_PYPI_MIRROR" \]; then.*?'
        r"uv export --frozen --no-dev \$extras --no-emit-workspace --no-emit-local.*?"
        r'uv pip install --python /app/\.venv/bin/python --require-hashes --no-deps --default-index "\$DALTON_PYPI_MIRROR".*?'
        r'uv sync --frozen --no-dev \$extras --default-index "\$DALTON_PYPI_MIRROR";\s*\\\s*'
        r"else\s*\\\s*"
        r"uv sync --frozen --no-dev \$extras;\s*\\\s*"
        r"fi",
        text,
        re.DOTALL,
    ), "deploy/Dockerfile.dev mirror/default uv sync branches did not match expected structure"

    # BuildKit Playwright/Patchright/Scrapling browser cache mount copies back to runtime dir.
    assert "--mount=type=cache,id=dalton-playwright-cache,target=/tmp/playwright-cache" in text
    assert "PLAYWRIGHT_BROWSERS_PATH=/tmp/playwright-cache uv run --no-sync patchright install --with-deps chromium" in text
    assert "PLAYWRIGHT_BROWSERS_PATH=/tmp/playwright-cache uv run --no-sync playwright install --only-shell chromium" in text
    assert "PLAYWRIGHT_BROWSERS_PATH=/tmp/playwright-cache uv run --no-sync scrapling install" in text
    assert "cp -a /tmp/playwright-cache/. /root/.cache/ms-playwright/" in text


def test_dockerfile_dalton_and_compose_configs_preserve_core_default_and_everflow_direct_build() -> None:
    dalton_df = _DOCKERFILE_DALTON.read_text(encoding="utf-8")
    compose_dalton = _COMPOSE_DALTON.read_text(encoding="utf-8")
    compose_core = _COMPOSE_CORE.read_text(encoding="utf-8")

    # Dockerfile.dalton mirrors the same BuildKit cache mounts and optional PyPI mirror.
    assert "--mount=type=cache,id=langalpha-web-pnpm-store,target=/pnpm-store" in dalton_df
    assert 'ARG DALTON_PYPI_MIRROR=""' in dalton_df
    assert "--mount=type=cache,id=dalton-uv-cache,target=/root/.cache/uv" in dalton_df
    assert "UV_LINK_MODE=copy" in dalton_df
    assert "--require-hashes" in dalton_df
    assert "else \\\n        uv sync --frozen --no-dev $extras;" in dalton_df
    assert "--mount=type=cache,id=dalton-playwright-cache,target=/tmp/playwright-cache" in dalton_df
    assert "cp -a /tmp/playwright-cache/. /root/.cache/ms-playwright/" in dalton_df

    # Everflow compose overlay blanks all six proxy build args and forwards DALTON_PYPI_MIRROR.
    for proxy_var in _PROXY_VARS:
        assert f'{proxy_var}: ""' in compose_dalton
    assert "DALTON_PYPI_MIRROR: ${DALTON_PYPI_MIRROR:-}" in compose_dalton

    # Standalone core stays on official PyPI (never hardcodes Everflow mirror).
    assert "DALTON_PYPI_MIRROR" not in compose_core
    assert "pypi.tuna.tsinghua.edu.cn" not in compose_core


def _run_build_script_with_stub_docker(
    tmp_path: Path,
    args: list[str],
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, object]]]:
    calls_file = tmp_path / "docker_calls.jsonl"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    stub = fake_bin / "docker"
    stub.write_text(
        f"""#!/usr/bin/env python3
import json, os, sys
record = {{
    "argv": sys.argv[1:],
    "env": {{
        k: os.environ.get(k)
        for k in (
            "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
            "ALL_PROXY", "all_proxy",
            "DOCKER_BUILDKIT", "COMPOSE_DOCKER_CLI_BUILD", "DALTON_PYPI_MIRROR",
            "BUILD_GIT_SHA", "BUILD_GIT_DIRTY",
        )
    }},
}}
with open({str(calls_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(record) + "\\n")
""",
        encoding="utf-8",
    )
    stub.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    # Simulate a host shell with every proxy variable set.
    for proxy_var in _PROXY_VARS:
        env[proxy_var] = "http://127.0.0.1:7890"
    env.pop("DALTON_PYPI_MIRROR", None)
    if extra_env:
        env.update(extra_env)

    proc = subprocess.run(
        ["bash", str(_BUILD_SCRIPT), *args],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    calls = [
        json.loads(line)
        for line in calls_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return proc, calls


def test_docker_build_backend_clears_proxies_and_passes_everflow_mirror(tmp_path: Path) -> None:
    proc, calls = _run_build_script_with_stub_docker(tmp_path, ["--build-only"])
    assert proc.returncode == 0, proc.stderr
    assert len(calls) == 1

    argv = calls[0]["argv"]
    env = calls[0]["env"]
    assert isinstance(argv, list)
    assert isinstance(env, dict)

    assert argv[:6] == ["compose", "-f", "docker-compose.yml", "-f", "docker-compose.dalton.yml", "build"]
    assert argv[-1] == "backend"

    # All 6 proxy vars must be unset in the build process environment AND passed empty as --build-arg.
    for proxy_var in _PROXY_VARS:
        assert env[proxy_var] is None, f"{proxy_var} leaked into docker compose build env"
        idx_matches = [
            i
            for i in range(len(argv) - 1)
            if argv[i] == "--build-arg" and argv[i + 1] == f"{proxy_var}="
        ]
        assert idx_matches, f"Missing --build-arg {proxy_var}= in {argv}"

    assert env["DOCKER_BUILDKIT"] == "1"
    assert env["COMPOSE_DOCKER_CLI_BUILD"] == "1"
    assert env["DALTON_PYPI_MIRROR"] == _TUNA_MIRROR
    assert any(
        argv[i] == "--build-arg" and argv[i + 1] == f"DALTON_PYPI_MIRROR={_TUNA_MIRROR}"
        for i in range(len(argv) - 1)
    )


def test_docker_build_backend_supports_empty_mirror_override_and_up_mode(tmp_path: Path) -> None:
    proc, calls = _run_build_script_with_stub_docker(
        tmp_path,
        [],
        extra_env={"DALTON_PYPI_MIRROR": ""},
    )
    assert proc.returncode == 0, proc.stderr
    assert len(calls) == 2

    build_argv = calls[0]["argv"]
    up_argv = calls[1]["argv"]
    assert isinstance(build_argv, list)
    assert isinstance(up_argv, list)

    assert any(
        build_argv[i] == "--build-arg" and build_argv[i + 1] == "DALTON_PYPI_MIRROR="
        for i in range(len(build_argv) - 1)
    )
    assert up_argv == [
        "compose",
        "-f",
        "docker-compose.yml",
        "-f",
        "docker-compose.dalton.yml",
        "up",
        "-d",
        "--no-build",
        "backend",
    ]


def test_deploy_main_invokes_backend_build_without_proxies_and_with_everflow_mirror() -> None:
    text = _DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assert (
        "env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy -u ALL_PROXY -u all_proxy"
        in text
    )
    assert (
        'DALTON_PYPI_MIRROR="${DALTON_PYPI_MIRROR-https://pypi.tuna.tsinghua.edu.cn/simple}"'
        in text
    )
