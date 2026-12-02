"""Static and behavioral tests for backend Docker image build compatibility and mirror installs (lane 126 r7):
- Both deploy/Dockerfile.dev and scripts/dalton/Dockerfile.dalton avoid BuildKit `RUN --mount` /
  `--mount=type=cache` so hosts without Docker Buildx (classic builder fallback) build cleanly.
- deploy/Dockerfile.dev tags every upstream edit with DALTON-HOOK(backend-build-speed) registered
  in scripts/dalton/check_hooks.sh, and defaults DALTON_PYPI_MIRROR="" to preserve exact upstream
  `uv sync --frozen --no-dev $extras` against official PyPI.
- When DALTON_PYPI_MIRROR is non-empty, both Dockerfiles filter uv.lock for platform-compatible
  wheels, install only hash-verified wheels from the mirror with
  `--require-hashes --only-binary :all: --no-deps`, and finish any remaining sdist/local editable
  packages (and their PEP 517 build dependencies) via `uv sync --frozen --no-dev $extras` against
  official PyPI.
- Browser install layers (patchright / playwright / scrapling) keep exact upstream `uv run`
  commands (no `--no-sync`, so `[dependency-groups] dev` is synced at build time rather than
  container startup) wrapped in bounded 3-attempt retries with incremental backoff and no cache
  mounts.
- .dockerignore keeps var/ and web/releases/ out of the build context.
- scripts/dalton/docker_build_backend.sh and scripts/dalton/ops/prod/deploy_main.sh clear all six
  proxy env vars, pass empty proxy --build-arg flags, and pass Everflow's default mirror while
  supporting explicit empty override to fall back to official PyPI.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DOCKERFILE_BACKEND = _REPO_ROOT / "deploy/Dockerfile.backend"
_DOCKERFILE_DEV = _REPO_ROOT / "deploy/Dockerfile.dev"
_DOCKERFILE_DALTON = _REPO_ROOT / "scripts/dalton/Dockerfile.dalton"
_DOCKERIGNORE = _REPO_ROOT / ".dockerignore"
_CHECK_HOOKS = _REPO_ROOT / "scripts/dalton/check_hooks.sh"
_COMPOSE_DALTON = _REPO_ROOT / "docker-compose.dalton.yml"
_COMPOSE_CORE = _REPO_ROOT / "docker-compose.core.yml"
_BUILD_SCRIPT = _REPO_ROOT / "scripts/dalton/docker_build_backend.sh"
_DEPLOY_SCRIPT = _REPO_ROOT / "scripts/dalton/ops/prod/deploy_main.sh"
_UV_LOCK = _REPO_ROOT / "uv.lock"

_PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
)
_TUNA_MIRROR = "https://pypi.tuna.tsinghua.edu.cn/simple"


def _extract_run_blocks(dockerfile_text: str) -> list[str]:
    """Join Dockerfile `\\`-continued lines and return the shell body of every `RUN ` block."""
    blocks: list[str] = []
    lines = dockerfile_text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("RUN "):
            parts = [line[4:]]
            while parts[-1].endswith("\\") and i + 1 < len(lines):
                parts[-1] = parts[-1][:-1]
                i += 1
                parts.append(lines[i])
            blocks.append("".join(parts))
        i += 1
    return blocks


def _extract_wheel_filter_script(dockerfile_text: str) -> str:
    """Extract the inline wheel-filter Python script by executing its `printf '%s\\n' ...` segment."""
    run_blocks = _extract_run_blocks(dockerfile_text)
    dep_blocks = [b for b in run_blocks if "requirements.wheels.txt" in b]
    assert len(dep_blocks) == 1, "Expected exactly one Python dependency RUN block"
    m = re.search(
        r"(printf '%s\\n'.*?)\s*\|\s*/app/\.venv/bin/python -",
        dep_blocks[0],
        re.DOTALL,
    )
    assert m, "Could not locate printf wheel-filter pipeline in Dockerfile RUN block"
    proc = subprocess.run(
        ["/bin/sh", "-c", m.group(1)],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def test_dockerfile_dev_classic_builder_compat_hash_verified_wheels_and_retries() -> None:
    text = _DOCKERFILE_DEV.read_text(encoding="utf-8")
    check_hooks_text = _CHECK_HOOKS.read_text(encoding="utf-8")

    # No BuildKit cache mounts (or RUN --mount) so classic builder works everywhere.
    assert "--mount=type=cache" not in text
    assert not re.search(r"^\s*RUN\s+--mount=", text, re.MULTILINE)
    assert "UV_LINK_MODE=copy" not in text
    assert "playwright-cache" not in text

    # Every modified upstream region carries a registered DALTON-HOOK(backend-build-speed).
    assert text.count("# DALTON-HOOK(backend-build-speed):") >= 3
    assert '"backend-build-speed"' in check_hooks_text

    # Plain pnpm install without cache mount.
    assert "RUN pnpm install --frozen-lockfile\n" in text

    # Default empty DALTON_PYPI_MIRROR branch preserves exact upstream uv sync command;
    # non-empty mirror branch installs ONLY hash-verified wheels from the mirror and finishes
    # remaining sdist / local editable packages (and build deps) against official PyPI.
    assert 'ARG DALTON_PYPI_MIRROR=""' in text
    assert re.search(
        r'if \[ -n "\$DALTON_PYPI_MIRROR" \]; then.*?'
        r"uv export --frozen --no-dev \$extras --no-emit-workspace --no-emit-local.*?"
        r'uv pip install --python /app/\.venv/bin/python --require-hashes --only-binary :all: --no-deps --default-index "\$DALTON_PYPI_MIRROR" -r /tmp/requirements\.wheels\.txt.*?'
        r"rm -f /tmp/requirements\.lock\.txt /tmp/requirements\.wheels\.txt.*?"
        r"&& uv sync --frozen --no-dev \$extras;\s*\\\s*"
        r"else\s*\\\s*"
        r"uv sync --frozen --no-dev \$extras;\s*\\\s*"
        r"fi",
        text,
        re.DOTALL,
    ), "deploy/Dockerfile.dev mirror/default uv sync branches did not match expected structure"

    # Second-stage uv sync must NEVER receive --default-index "$DALTON_PYPI_MIRROR".
    assert 'uv sync --frozen --no-dev $extras --default-index' not in text

    # Browser downloads keep exact upstream `uv run ...` commands (no --no-sync) with bounded 3-attempt retries.
    assert "uv run --no-sync" not in text
    assert "retry uv run patchright install --with-deps chromium;" in text
    assert "retry uv run playwright install --only-shell chromium;" in text
    assert "retry uv run scrapling install" in text
    assert '[ "$attempt" -ge 3 ]' in text


def test_dockerfile_dalton_compose_and_dockerignore_configs() -> None:
    dalton_df = _DOCKERFILE_DALTON.read_text(encoding="utf-8")
    compose_dalton = _COMPOSE_DALTON.read_text(encoding="utf-8")
    compose_core = _COMPOSE_CORE.read_text(encoding="utf-8")
    dockerignore = _DOCKERIGNORE.read_text(encoding="utf-8")

    # Classic builder compatible: zero RUN --mount / --mount=type=cache.
    assert "--mount=type=cache" not in dalton_df
    assert not re.search(r"^\s*RUN\s+--mount=", dalton_df, re.MULTILINE)
    assert "UV_LINK_MODE=copy" not in dalton_df
    assert "playwright-cache" not in dalton_df

    assert "RUN pnpm install --frozen-lockfile\n" in dalton_df
    assert 'ARG DALTON_PYPI_MIRROR=""' in dalton_df
    assert re.search(
        r'if \[ -n "\$DALTON_PYPI_MIRROR" \]; then.*?'
        r"uv export --frozen --no-dev \$extras --no-emit-workspace --no-emit-local.*?"
        r'uv pip install --no-cache --python /app/\.venv/bin/python --require-hashes --only-binary :all: --no-deps --default-index "\$DALTON_PYPI_MIRROR" -r /tmp/requirements\.wheels\.txt.*?'
        r"rm -f /tmp/requirements\.lock\.txt /tmp/requirements\.wheels\.txt.*?"
        r"&& uv sync --no-cache --frozen --no-dev \$extras;\s*\\\s*"
        r"else\s*\\\s*"
        r"uv sync --no-cache --frozen --no-dev \$extras;\s*\\\s*"
        r"fi",
        dalton_df,
        re.DOTALL,
    ), "scripts/dalton/Dockerfile.dalton mirror/default uv sync branches did not match expected structure"
    assert "uv sync --no-cache --frozen --no-dev $extras --default-index" not in dalton_df
    assert "rm -rf /root/.cache/uv" in dalton_df

    assert "uv run --no-sync" not in dalton_df
    assert "ARG INSTALL_FULL_CHROMIUM=true" in dalton_df
    assert "retry uv run --no-cache patchright install --with-deps --only-shell chromium;" in dalton_df
    assert "retry uv run --no-cache playwright install --with-deps --only-shell chromium;" in dalton_df
    assert "retry uv run --no-cache patchright install --with-deps chromium;" in dalton_df
    assert "retry uv run --no-cache scrapling install;" in dalton_df
    assert "rm -rf /var/lib/apt/lists/* /root/.cache/uv;" in dalton_df
    assert '[ "$attempt" -ge 3 ]' in dalton_df

    # Everflow compose overlay blanks all six proxy build args and forwards DALTON_PYPI_MIRROR.
    for proxy_var in _PROXY_VARS:
        assert f'{proxy_var}: ""' in compose_dalton
    assert "DALTON_PYPI_MIRROR: ${DALTON_PYPI_MIRROR:-}" in compose_dalton

    # Standalone core stays on official PyPI (never hardcodes Everflow mirror).
    assert "DALTON_PYPI_MIRROR" not in compose_core
    assert "pypi.tuna.tsinghua.edu.cn" not in compose_core

    # .dockerignore keeps large runtime/release directories out of Docker build contexts.
    assert "# DALTON-HOOK(backend-build-speed):" in dockerignore
    assert "\nvar/\n" in f"\n{dockerignore}\n"
    assert "\nweb/releases/\n" in f"\n{dockerignore}\n"


def test_browser_install_layer_matches_upstream_without_no_sync() -> None:
    """Lock browser install commands against upstream deploy/Dockerfile.backend (no --no-sync)."""
    backend_blocks = [
        b for b in _extract_run_blocks(_DOCKERFILE_BACKEND.read_text(encoding="utf-8"))
        if "patchright install" in b
    ]
    dev_blocks = [
        b for b in _extract_run_blocks(_DOCKERFILE_DEV.read_text(encoding="utf-8"))
        if "patchright install" in b
    ]
    dalton_blocks = [
        b for b in _extract_run_blocks(_DOCKERFILE_DALTON.read_text(encoding="utf-8"))
        if "patchright install" in b
    ]
    assert len(backend_blocks) == 1
    assert len(dev_blocks) == 1
    assert len(dalton_blocks) == 1

    upstream_cmds = [
        " ".join(part.split())
        for part in backend_blocks[0].split("&&")
        if "uv run " in part
    ]
    assert upstream_cmds == [
        "uv run patchright install --with-deps chromium",
        "uv run playwright install --only-shell chromium",
        "uv run scrapling install",
    ]

    dev_cmds = [
        " ".join(m.group(1).split())
        for m in re.finditer(r"retry\s+(uv run [^;\n]+)", dev_blocks[0])
    ]
    assert dev_cmds == upstream_cmds
    assert "--no-sync" not in dev_blocks[0]

    dalton_cmds = [
        " ".join(m.group(1).split())
        for m in re.finditer(r"retry\s+(uv run [^;\n]+)", dalton_blocks[0])
    ]
    assert dalton_cmds == [
        "uv run --no-cache patchright install --with-deps --only-shell chromium",
        "uv run --no-cache playwright install --with-deps --only-shell chromium",
        "uv run --no-cache patchright install --with-deps chromium",
        "uv run --no-cache scrapling install",
    ]
    assert "--no-sync" not in dalton_blocks[0]
    assert "rm -rf /var/lib/apt/lists/* /root/.cache/uv" in dalton_blocks[0]


def test_dockerfile_run_blocks_pass_posix_sh_syntax_check() -> None:
    for df_path in (_DOCKERFILE_DEV, _DOCKERFILE_DALTON):
        run_blocks = _extract_run_blocks(df_path.read_text(encoding="utf-8"))
        target_blocks = [
            b for b in run_blocks if "DALTON_PYPI_MIRROR" in b or "patchright install" in b
        ]
        assert len(target_blocks) == 2, f"Expected 2 target RUN blocks in {df_path}"
        for block in target_blocks:
            proc = subprocess.run(
                ["/bin/sh", "-n"],
                input=block,
                capture_output=True,
                text=True,
            )
            assert proc.returncode == 0, f"{df_path} RUN syntax error: {proc.stderr}\n{block}"


def test_inline_wheel_filter_excludes_sdist_and_mismatched_arch_packages(tmp_path: Path) -> None:
    dev_script = _extract_wheel_filter_script(_DOCKERFILE_DEV.read_text(encoding="utf-8"))
    dalton_script = _extract_wheel_filter_script(_DOCKERFILE_DALTON.read_text(encoding="utf-8"))
    assert dev_script == dalton_script, "Wheel-filter script drifted between Dockerfile.dev and Dockerfile.dalton"

    # Build a representative requirements input covering:
    # - pure wheel (aiodocker), CPython 3.13 platform wheel (aiohttp),
    # - sdist-only package in uv.lock (jsonpath),
    # - x86_64-only wheel in uv.lock (py-mini-racer),
    # - entry missing --hash= (must never pass into --require-hashes install).
    sample_reqs = (
        "aiodocker==0.26.0 \\\n"
        "    --hash=sha256:7e4ee40c6f98e6d1cf95d712f15aef3853087c0475bc7ea5ec499c2d485ba7ec \\\n"
        "    --hash=sha256:f450acf0b402a03c6a6f1517d06bdff739c404e62578b332182ca272fde6e986\n"
        "aiohttp==3.14.3 \\\n"
        "    --hash=sha256:11fb37ef075669eee52ab1928fbf6e1741fada40409fa309ebde9607a962aebf\n"
        "jsonpath==0.82.2 \\\n"
        "    --hash=sha256:d87ef2bcbcded68ee96bc34c1809b69457ecec9b0c4dd471658a12bd391002d1\n"
        "py-mini-racer==0.6.0 ; sys_platform == 'linux' \\\n"
        "    --hash=sha256:f71e36b643d947ba698c57cd9bd2232c83ca997b0802fc2f7f79582377040c11\n"
        "aiodocker==0.26.0\n"
    )
    req_in = tmp_path / "requirements.lock.txt"
    req_in.write_text(sample_reqs, encoding="utf-8")

    def _run_for_platform(arch: str) -> str:
        req_out = tmp_path / f"requirements.wheels.{arch}.txt"
        harness = (
            "import platform, sys\n"
            "sys.platform = 'linux'\n"
            "sys.version_info = (3, 13, 3, 'final', 0)\n"
            "class _V(tuple):\n"
            "    major = 3\n"
            "    minor = 13\n"
            "sys.version_info = _V((3, 13, 3, 'final', 0))\n"
            f"platform.machine = lambda: {arch!r}\n"
            "platform.libc_ver = lambda: ('glibc', '2.36')\n"
            + dev_script
        )
        subprocess.run(
            [sys.executable, "-c", harness, str(_UV_LOCK), str(req_in), str(req_out)],
            check=True,
            capture_output=True,
            text=True,
        )
        return req_out.read_text(encoding="utf-8")

    arm64_out = _run_for_platform("aarch64")
    assert "aiodocker==0.26.0 \\" in arm64_out
    assert "--hash=sha256:7e4ee40c6f98e6d1cf95d712f15aef3853087c0475bc7ea5ec499c2d485ba7ec" in arm64_out
    assert "aiohttp==3.14.3 \\" in arm64_out
    assert "jsonpath==0.82.2" not in arm64_out
    assert "py-mini-racer==0.6.0" not in arm64_out
    # Unhashed duplicate entry must be dropped.
    assert arm64_out.count("aiodocker==0.26.0") == 1

    amd64_out = _run_for_platform("x86_64")
    assert "aiodocker==0.26.0 \\" in amd64_out
    assert "aiohttp==3.14.3 \\" in amd64_out
    assert "jsonpath==0.82.2" not in amd64_out
    assert "py-mini-racer==0.6.0" in amd64_out


def test_dockerfile_browser_retry_helper_retries_and_caps_at_three(tmp_path: Path) -> None:
    run_blocks = _extract_run_blocks(_DOCKERFILE_DALTON.read_text(encoding="utf-8"))
    browser_blocks = [b for b in run_blocks if "patchright install" in b]
    assert len(browser_blocks) == 1
    m = re.search(r"(retry\(\)\s*\{.*?\};)", browser_blocks[0], re.DOTALL)
    assert m, "Could not locate retry() shell helper in Dockerfile.dalton"
    # Replace `sleep "$delay"` with a fast echo stub for deterministic unit testing.
    retry_def = m.group(1).replace('sleep "$delay"', 'echo "SLEEP:$delay" >&2')

    counter_file = tmp_path / "attempts.txt"
    flaky_cmd = tmp_path / "flaky.sh"
    flaky_cmd.write_text(
        f"""#!/bin/sh
n=0
if [ -f "{counter_file}" ]; then n=$(cat "{counter_file}"); fi
n=$((n + 1))
printf '%s' "$n" > "{counter_file}"
if [ "$n" -lt "$FAIL_UNTIL" ]; then exit 1; fi
exit 0
""",
        encoding="utf-8",
    )
    flaky_cmd.chmod(0o755)

    # Succeeds on 2nd attempt after 5s backoff.
    proc_ok = subprocess.run(
        ["/bin/sh", "-c", f"set -e; {retry_def} retry {flaky_cmd}"],
        env={**os.environ, "FAIL_UNTIL": "2"},
        capture_output=True,
        text=True,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    assert counter_file.read_text(encoding="utf-8") == "2"
    assert "SLEEP:5" in proc_ok.stderr
    assert "SLEEP:10" not in proc_ok.stderr

    # Fails after 3 attempts with 5s and 10s backoffs.
    counter_file.unlink()
    proc_fail = subprocess.run(
        ["/bin/sh", "-c", f"set -e; {retry_def} retry {flaky_cmd}"],
        env={**os.environ, "FAIL_UNTIL": "99"},
        capture_output=True,
        text=True,
    )
    assert proc_fail.returncode != 0
    assert counter_file.read_text(encoding="utf-8") == "3"
    assert "SLEEP:5" in proc_fail.stderr
    assert "SLEEP:10" in proc_fail.stderr
    assert "SLEEP:15" not in proc_fail.stderr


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
    # Simulate a host shell with every proxy variable set and no BuildKit env overrides.
    for proxy_var in _PROXY_VARS:
        env[proxy_var] = "http://127.0.0.1:7890"
    env.pop("DALTON_PYPI_MIRROR", None)
    env.pop("DOCKER_BUILDKIT", None)
    env.pop("COMPOSE_DOCKER_CLI_BUILD", None)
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

    # Do not force BuildKit env vars so classic builder hosts work without buildx.
    assert env["DOCKER_BUILDKIT"] is None
    assert env["COMPOSE_DOCKER_CLI_BUILD"] is None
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


def test_docker_build_backend_forwards_install_full_chromium_and_observability_when_set(tmp_path: Path) -> None:
    proc, calls = _run_build_script_with_stub_docker(
        tmp_path,
        ["--build-only"],
        extra_env={"INSTALL_FULL_CHROMIUM": "false", "INSTALL_OBSERVABILITY": "true"},
    )
    assert proc.returncode == 0, proc.stderr
    assert len(calls) == 1
    argv = calls[0]["argv"]
    assert isinstance(argv, list)
    assert any(
        argv[i] == "--build-arg" and argv[i + 1] == "INSTALL_FULL_CHROMIUM=false"
        for i in range(len(argv) - 1)
    )
    assert any(
        argv[i] == "--build-arg" and argv[i + 1] == "INSTALL_OBSERVABILITY=true"
        for i in range(len(argv) - 1)
    )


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
