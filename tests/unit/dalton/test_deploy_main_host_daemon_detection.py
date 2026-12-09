"""Unit tests for deploy_main.sh automatic host-daemon restart detection, bridge drain,
pending-restart retry state, and AlphaEngine error-log path sanitization.

Covers Round-2 review items:
1. Broad detection: any non-doc, non-test file under src/ or scripts/dalton/ (plus
   pyproject.toml / uv.lock) marks research-host, researchdata-bridge, and
   host-task-daemon affected; docs/ / web/ / *.md / tests/ do not; NUL-delimited
   --no-renames git diff catches non-ASCII paths and `git mv` out of scope.
2. AlphaEngine MCP (`com.dalton.alphaengine-mcp`) auto-restarts when
   scripts/dalton/research_runtime/scripts/alphaengine-mcp/ changes (excluding
   periodic desktop-watchdog.sh).
3. researchdata-bridge drains via :8960/admin/drain before kickstart and undrains on
   drain failure/timeout.
4. Drain timeout skips that daemon without reverting the deploy, records it in the
   pending-restart state file, and the next deploy (even with only frontend changes)
   retries and clears it on success; unconfirmed undrain records pending-restart and
   exits non-zero instead of reporting full success.
5. AlphaEngineConnector logs errno + sanitized path for OSError (preserving filenames,
   keeping first 8 hex chars of long hash filenames, redacting tokens/emails/queries)
   and ONLY exc_type for non-OSError exceptions (never logging user queries);
   AlphaEngineSearchCache._warn_degraded & AlphaEngineTeamQueryLogger.log_sync also
   log sanitized paths.
"""

from __future__ import annotations

import json
import logging
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEPLOY_SCRIPT = _REPO_ROOT / "scripts/dalton/ops/prod/deploy_main.sh"
_RUNTIME_DIR = str(_REPO_ROOT / "scripts/dalton/research_runtime")
_SCRIPTS_DALTON_DIR = str(_REPO_ROOT / "scripts/dalton")
for _p in (_RUNTIME_DIR, _SCRIPTS_DALTON_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import alphaengine_search_cache as _ae_cache  # noqa: E402
import log_redaction as _log_redaction  # noqa: E402
from host_connectors.alphaengine import AlphaEngineConnector  # noqa: E402
from src.dalton.capabilities import CapabilityId  # noqa: E402

_TEST_RH_ADMIN_TOKEN = "rh-detect-admin-token-11223344"
_TEST_BR_ADMIN_TOKEN = "br-detect-admin-token-99887766"
_TEST_HTD_ADMIN_TOKEN = "htd-detect-admin-token-55667788"


def _write_plist(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        plistlib.dump(payload, fh)


def _eval_detectors(repo: Path, base: str, head: str) -> tuple[bool, bool, bool, bool]:
    cmd = (
        f'source "{_DEPLOY_SCRIPT}"; '
        f'rh=0; _research_host_code_changed "{base}" "{head}" && rh=1; '
        f'br=0; _bridge_code_changed "{base}" "{head}" && br=1; '
        f'htd=0; _host_task_daemon_code_changed "{base}" "{head}" && htd=1; '
        f'ae=0; _alphaengine_mcp_code_changed "{base}" "{head}" && ae=1; '
        f'printf "%s %s %s %s\\n" "$rh" "$br" "$htd" "$ae"'
    )
    res = subprocess.run(
        ["bash", "-c", cmd],
        cwd=str(repo),
        env={**dict(os.environ), "DALTON_DEPLOY_LIB_ONLY": "1", "DALTON_REPO_ROOT": str(repo)},
        capture_output=True,
        text=True,
        check=True,
    )
    parts = res.stdout.strip().split()
    assert len(parts) == 4, res.stdout + res.stderr
    return parts[0] == "1", parts[1] == "1", parts[2] == "1", parts[3] == "1"


def _init_git_commit_pair(tmp_path: Path, changed_files: dict[str, str]) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "README.md").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "v1"], check=True)
    base = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    for rel_path, content in changed_files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "v2"], check=True)
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    return repo, base, head


@pytest.mark.parametrize(
    "changed_files,expected",
    [
        # src/ or scripts/dalton/ non-doc files -> all 3 Python daemons affected
        ({"src/dalton/capabilities.py": "x = 2\n"}, (True, True, True, False)),
        ({"src/dalton/data_jobs/manifest.yaml": "jobs: []\n"}, (True, True, True, False)),
        ({"plugins/dalton_data/data_jobs/manifest.yaml": "tasks: []\n"}, (True, True, True, False)),
        ({"scripts/dalton/research_runtime/host_connectors/alphaengine.py": "# v2\n"}, (True, True, True, False)),
        ({"scripts/dalton/researchdata_bridge.py": "# v2\n"}, (True, True, True, False)),
        ({"scripts/dalton/ops/prod/host_task_daemon.py": "# v2\n"}, (True, True, True, False)),
        # Non-ASCII filename under src/ -> still detected with NUL diff
        ({"src/dalton/配置说明.json": '{"a": 1}\n'}, (True, True, True, False)),
        # alphaengine-mcp server change -> also triggers alphaengine-mcp
        (
            {"scripts/dalton/research_runtime/scripts/alphaengine-mcp/server.mjs": "console.log(2);\n"},
            (True, True, True, True),
        ),
        # periodic desktop-watchdog.sh -> does NOT trigger alphaengine-mcp restart
        (
            {"scripts/dalton/research_runtime/scripts/alphaengine-mcp/desktop-watchdog.sh": "#!/bin/bash\n"},
            (True, True, True, False),
        ),
        # pyproject.toml / uv.lock -> all 3 Python daemons affected
        ({"uv.lock": "version = 2\n"}, (True, True, True, False)),
        ({"pyproject.toml": "[project]\nname='x'\n"}, (True, True, True, False)),
        # docs / web / *.md / test files -> none affected; migrations ARE affected
        ({"web/src/App.tsx": "export const App = () => null;\n"}, (False, False, False, False)),
        ({"docs/runbook.md": "updated\n"}, (False, False, False, False)),
        ({"scripts/dalton/ops/prod/README.md": "updated\n"}, (False, False, False, False)),
        ({"src/dalton/docs/notes.txt": "updated\n"}, (False, False, False, False)),
        ({"src/dalton/test_helper.py": "def test_x(): pass\n"}, (False, False, False, False)),
        ({"src/dalton/migrations/versions/d099_test.py": "revision = 'd099'\n"}, (True, True, True, False)),
    ],
)
def test_deploy_main_host_daemon_path_detectors(
    tmp_path: Path,
    changed_files: dict[str, str],
    expected: tuple[bool, bool, bool, bool],
) -> None:
    repo, base, head = _init_git_commit_pair(tmp_path, changed_files)
    assert _eval_detectors(repo, base, head) == expected


def test_deploy_main_missing_base_ref_returns_2(tmp_path: Path) -> None:
    """When base_ref / PRE_FF is empty, host-daemon change detectors return 2 (cannot list changes)."""
    repo, _base, head = _init_git_commit_pair(tmp_path, {"src/dalton/capabilities.py": "x = 2\n"})
    cmd = (
        f'source "{_DEPLOY_SCRIPT}"; '
        f'PRE_FF=""; '
        f'_research_host_code_changed "" "{head}"; rc_rh=$?; '
        f'_alphaengine_mcp_code_changed "" "{head}"; rc_ae=$?; '
        f'printf "%s %s\\n" "$rc_rh" "$rc_ae"'
    )
    res = subprocess.run(
        ["bash", "-c", cmd],
        cwd=str(repo),
        env={**dict(os.environ), "DALTON_DEPLOY_LIB_ONLY": "1", "DALTON_REPO_ROOT": str(repo)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.stdout.strip() == "2 2", res.stdout + res.stderr


def test_deploy_main_git_mv_out_of_scope_still_matches(tmp_path: Path) -> None:
    """`git mv` moving a file out of src/ into docs/ must still match via --no-renames."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "src/dalton").mkdir(parents=True)
    (repo / "src/dalton/old_module.py").write_text("VALUE = 12345\n" * 10, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "v1"], check=True)
    base = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    (repo / "docs").mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "mv", "src/dalton/old_module.py", "docs/old_module.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "mv out"], check=True)
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    assert _eval_detectors(repo, base, head) == (True, True, True, False)


def _setup_auto_detect_deploy_env(
    tmp_path: Path,
    *,
    v2_files: dict[str, str],
    research_host_loaded: bool = True,
    bridge_loaded: bool = True,
    host_task_daemon_loaded: bool = True,
    alphaengine_mcp_loaded: bool = False,
    rh_drain_timeout_file: Path | None = None,
    rh_drain_401_file: Path | None = None,
    rh_drain_500_file: Path | None = None,
    rh_drain_started_marker: Path | None = None,
    rh_undrain_fail_file: Path | None = None,
    br_drain_timeout_file: Path | None = None,
    br_kickstart_fail_file: Path | None = None,
    real_sleep: bool = False,
) -> dict[str, Any]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)

    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.name", "Test"], check=True)

    (seed / "src/dalton/migrations/versions").mkdir(parents=True)
    (seed / "migrations/versions").mkdir(parents=True)
    (seed / "src/dalton/migrations/versions/d040_base.py").write_text(
        "revision = 'd040'\ndown_revision = None\n", encoding="utf-8"
    )
    (seed / "migrations/versions/146_base.py").write_text(
        "revision = '146'\ndown_revision = None\n", encoding="utf-8"
    )
    (seed / "scripts/dalton/ops/prod").mkdir(parents=True)
    (seed / "scripts/dalton/research_runtime/scripts/alphaengine-mcp").mkdir(parents=True)
    (seed / "scripts/dalton/research_runtime/scripts/alphaengine-mcp/server.mjs").write_text(
        "console.log('v1');\n", encoding="utf-8"
    )
    (seed / "src/dalton/research_host").mkdir(parents=True)
    (seed / "src/dalton/__init__.py").write_text("", encoding="utf-8")
    (seed / "src/dalton/capabilities.py").write_text("CAP = 1\n", encoding="utf-8")
    (seed / "src/dalton/research_host/__init__.py").write_text("", encoding="utf-8")
    (seed / "web/src").mkdir(parents=True)
    (seed / "web/src/App.tsx").write_text("export const v = 1;\n", encoding="utf-8")
    (seed / "docs").mkdir(parents=True)
    (seed / "docs/guide.md").write_text("v1\n", encoding="utf-8")
    (seed / "deploy/dalton").mkdir(parents=True)
    (seed / "deploy/dalton/Caddyfile").write_text(
        ':8088 {\n  handle /__edge_health {\n    respond "dalton-edge-ok releases-v1" 200\n  }\n}\n',
        encoding="utf-8",
    )
    (seed / "docker-compose.yml").write_text("services:\n  backend:\n    image: test\n", encoding="utf-8")
    (seed / "docker-compose.dalton.yml").write_text(
        "services:\n  edge:\n    volumes:\n      - ./web/releases:/srv-releases:ro\n",
        encoding="utf-8",
    )

    events_trace = tmp_path / "events.trace"
    shutil.copy2(_DEPLOY_SCRIPT, seed / "scripts/dalton/ops/prod/deploy_main.sh")
    shutil.copy2(
        _REPO_ROOT / "scripts/dalton/ops/prod/backend_busy_threads.sql",
        seed / "scripts/dalton/ops/prod/backend_busy_threads.sql",
    )
    (seed / "scripts/standalone").mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        _REPO_ROOT / "scripts/standalone/pg_incremental_lib.py",
        seed / "scripts/standalone/pg_incremental_lib.py",
    )
    wait_idle = seed / "scripts/dalton/ops/prod/wait_backend_idle.sh"
    wait_idle.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    wait_idle.chmod(0o755)
    (seed / "scripts/dalton/build_frontend_prod.sh").write_text(
        """#!/bin/bash
set -euo pipefail
out_dir="web/dist"
while [ $# -gt 0 ]; do
  case "$1" in
    --require-supabase) ;;
    --out-dir) out_dir="$2"; shift ;;
    --out-dir=*) out_dir="${1#--out-dir=}" ;;
  esac
  shift
done
mkdir -p "${out_dir}/assets" "${out_dir}/help"
echo '<!doctype html><div id="root">v2</div><script type="module" src="/assets/index-v2.js"></script>' > "${out_dir}/index.html"
echo '{"build":"index-v2.js"}' > "${out_dir}/version.json"
echo 'console.log("v2");' > "${out_dir}/assets/index-v2.js"
echo '<h1>Help</h1>' > "${out_dir}/help/index.html"
echo 'OK: Production bundle'
exit 0
""",
        encoding="utf-8",
    )
    (seed / "scripts/dalton/check_public_edge.sh").write_text("#!/bin/bash\necho 'edge ok'\nexit 0\n", encoding="utf-8")

    (seed / "scripts/dalton/researchdata_bridge.py").write_text(
        f"import sys\n"
        f"with open({str(events_trace)!r}, 'a', encoding='utf-8') as fh:\n"
        f"    fh.write('self_test:bridge\\n')\n"
        f"if '--self-test' in sys.argv:\n"
        f"    print('bridge ok')\n"
        f"    sys.exit(0)\n",
        encoding="utf-8",
    )
    (seed / "src/dalton/research_host/__main__.py").write_text(
        f"import sys\n"
        f"with open({str(events_trace)!r}, 'a', encoding='utf-8') as fh:\n"
        f"    fh.write('self_test:research_host\\n')\n"
        f"if '--self-test' in sys.argv:\n"
        f"    print('research-host ok')\n"
        f"    sys.exit(0)\n",
        encoding="utf-8",
    )
    (seed / "scripts/dalton/ops/prod/host_task_daemon.py").write_text(
        f"import sys\n"
        f"with open({str(events_trace)!r}, 'a', encoding='utf-8') as fh:\n"
        f"    fh.write('self_test:host_task_daemon\\n')\n"
        f"if '--self-test' in sys.argv:\n"
        f"    print('host-task-daemon ok')\n"
        f"    sys.exit(0)\n",
        encoding="utf-8",
    )

    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "v1"], check=True)
    subprocess.run(["git", "-C", str(seed), "branch", "-M", "dalton/main"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "-u", "origin", "dalton/main"], check=True)

    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "-q", "-b", "dalton/main", str(origin), str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)

    rel_v1 = repo / "web/releases/v1-initial"
    (rel_v1 / "assets").mkdir(parents=True)
    (rel_v1 / "help").mkdir(parents=True)
    (rel_v1 / "index.html").write_text(
        '<!doctype html><div id="root">v1</div><script type="module" src="/assets/index-v1.js"></script>\n',
        encoding="utf-8",
    )
    (rel_v1 / "version.json").write_text('{"build":"index-v1.js"}\n', encoding="utf-8")
    (rel_v1 / "assets/index-v1.js").write_text('console.log("v1");\n', encoding="utf-8")
    (rel_v1 / "help/index.html").write_text("<h1>Help</h1>\n", encoding="utf-8")
    (rel_v1 / ".deploy-own-assets").write_text("index-v1.js\n", encoding="utf-8")
    os.symlink("v1-initial", repo / "web/releases/current")

    (repo / ".venv/bin").mkdir(parents=True, exist_ok=True)
    (repo / ".venv/bin/python").symlink_to(sys.executable)
    (repo / ".env").write_text("DALTON_HOST_PLATFORM=macos\n", encoding="utf-8")

    cfg_dir = tmp_path / ".config/dalton"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    rh_env_file = cfg_dir / "research-host.env"
    rh_env_file.write_text(f'DALTON_RESEARCH_ADMIN_TOKEN="{_TEST_RH_ADMIN_TOKEN}"\n', encoding="utf-8")
    br_env_file = cfg_dir / "researchdata-bridge.env"
    br_env_file.write_text(f'DALTON_BRIDGE_ADMIN_TOKEN="{_TEST_BR_ADMIN_TOKEN}"\n', encoding="utf-8")
    htd_env_file = cfg_dir / "host-task-daemon.env"
    htd_env_file.write_text(f'DALTON_HOST_TASK_ADMIN_TOKEN="{_TEST_HTD_ADMIN_TOKEN}"\n', encoding="utf-8")

    launch_agents_dir = tmp_path / "Library/LaunchAgents"
    _write_plist(
        launch_agents_dir / "com.dalton.research-host.plist",
        {
            "Label": "com.dalton.research-host",
            "ProgramArguments": [str(repo / ".venv/bin/python"), "-m", "src.dalton.research_host"],
            "WorkingDirectory": str(repo),
            "EnvironmentVariables": {"DALTON_RESEARCH_HOST_ENV_FILE": str(rh_env_file)},
        },
    )
    _write_plist(
        launch_agents_dir / "com.dalton.researchdata-bridge.plist",
        {
            "Label": "com.dalton.researchdata-bridge",
            "ProgramArguments": [str(repo / ".venv/bin/python"), str(repo / "scripts/dalton/researchdata_bridge.py")],
            "WorkingDirectory": str(repo / "scripts/dalton/research_runtime"),
            "EnvironmentVariables": {"DALTON_BRIDGE_ENV_FILE": str(br_env_file)},
        },
    )
    _write_plist(
        launch_agents_dir / "com.dalton.host-task-daemon.plist",
        {
            "Label": "com.dalton.host-task-daemon",
            "ProgramArguments": [
                str(repo / ".venv/bin/python"),
                str(repo / "scripts/dalton/ops/prod/host_task_daemon.py"),
                "--env-file",
                str(htd_env_file),
            ],
            "WorkingDirectory": str(repo),
            "EnvironmentVariables": {"DALTON_HOST_TASK_DAEMON_ENV_FILE": str(htd_env_file)},
        },
    )

    for rel_path, content in v2_files.items():
        p = seed / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "v2"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)
    v2 = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    rh_pid_file = tmp_path / "rh.pid"
    rh_pid_file.write_text("5001\n", encoding="utf-8")
    dalton_rev_file = tmp_path / "dalton_alembic.rev"
    dalton_rev_file.write_text("d040\n", encoding="utf-8")
    rh_to_flag = str(rh_drain_timeout_file) if rh_drain_timeout_file else str(tmp_path / "no_rh_to")
    rh_401_flag = str(rh_drain_401_file) if rh_drain_401_file else str(tmp_path / "no_rh_401")
    rh_500_flag = str(rh_drain_500_file) if rh_drain_500_file else str(tmp_path / "no_rh_500")
    rh_started_marker = str(rh_drain_started_marker) if rh_drain_started_marker else ""
    rh_undrain_fail_flag = str(rh_undrain_fail_file) if rh_undrain_fail_file else str(tmp_path / "no_rh_uf")
    br_to_flag = str(br_drain_timeout_file) if br_drain_timeout_file else str(tmp_path / "no_br_to")
    br_ks_fail_flag = str(br_kickstart_fail_file) if br_kickstart_fail_file else str(tmp_path / "no_br_ks_fail")

    (fake_bin / "launchctl").write_text(
        f"""#!/bin/bash
set -euo pipefail
case "${{1:-}}" in
  print)
    if [[ "$*" == *"com.dalton.research-host"* ]]; then
      [ "{1 if research_host_loaded else 0}" = "1" ] && {{ echo "state = running"; echo "pid = $(cat "{rh_pid_file}")"; exit 0; }}
      exit 113
    fi
    if [[ "$*" == *"com.dalton.researchdata-bridge"* ]]; then
      [ "{1 if bridge_loaded else 0}" = "1" ] && {{ echo "state = running"; echo "pid = 6001"; exit 0; }}
      exit 113
    fi
    if [[ "$*" == *"com.dalton.host-task-daemon"* ]]; then
      [ "{1 if host_task_daemon_loaded else 0}" = "1" ] && {{ echo "state = running"; echo "pid = 7001"; exit 0; }}
      exit 113
    fi
    if [[ "$*" == *"com.dalton.alphaengine-mcp"* ]]; then
      [ "{1 if alphaengine_mcp_loaded else 0}" = "1" ] && {{ echo "state = running"; echo "pid = 8001"; exit 0; }}
      exit 113
    fi
    exit 113
    ;;
  kickstart)
    if [[ "$*" == *"com.dalton.research-host"* ]]; then
      echo "$(( $(cat "{rh_pid_file}") + 1 ))" > "{rh_pid_file}"
      echo "kickstart:research-host" >> "{events_trace}"
      exit 0
    elif [[ "$*" == *"com.dalton.researchdata-bridge"* ]]; then
      echo "kickstart:bridge" >> "{events_trace}"
      if [ -f "{br_ks_fail_flag}" ]; then
        exit 1
      fi
      exit 0
    elif [[ "$*" == *"com.dalton.host-task-daemon"* ]]; then
      echo "kickstart:host-task-daemon" >> "{events_trace}"
      exit 0
    elif [[ "$*" == *"com.dalton.alphaengine-mcp"* ]]; then
      echo "kickstart:alphaengine-mcp" >> "{events_trace}"
      exit 0
    fi
    exit 0
    ;;
  list)
    echo "$(cat "{rh_pid_file}") 0 com.dalton.research-host"
    echo "6001 0 com.dalton.researchdata-bridge"
    echo "7001 0 com.dalton.host-task-daemon"
    echo "8001 0 com.dalton.alphaengine-mcp"
    exit 0
    ;;
esac
exit 0
""",
        encoding="utf-8",
    )

    (fake_bin / "docker").write_text(
        f"""#!/bin/bash
set -euo pipefail
if [ "${{1:-}}" = "exec" ]; then
  if [[ "$*" == *"alembic -c src/dalton/alembic.ini upgrade head"* ]]; then
    if [ -f "{repo}/src/dalton/migrations/versions/d041_next.py" ]; then
      echo "d041" > "{dalton_rev_file}"
    fi
    echo "Running upgrade"
    exit 0
  fi
  if [[ "$*" == *"alembic_version_dalton"* ]]; then cat "{dalton_rev_file}"; exit 0; fi
  if [[ "$*" == *"alembic_version_finance"* ]]; then echo ""; exit 0; fi
  if [[ "$*" == *"alembic_version"* ]]; then echo "146"; exit 0; fi
  if [[ "$*" == *"alembic -c src/dalton/alembic.ini current"* ]]; then echo "$(cat "{dalton_rev_file}") (head)"; exit 0; fi
  echo "0"
  exit 0
fi
if [ "${{1:-}}" = "compose" ]; then
  if [[ "$*" == *"config --services"* ]]; then echo "backend"; echo "crawler"; echo "edge"; exit 0; fi
  if [[ "$*" == *"config"* ]]; then
    printf 'services:\\n  edge:\\n    volumes:\\n      - %s/web/releases:/srv-releases:ro\\n' "{repo}"
    exit 0
  fi
  exit 0
fi
if [ "${{1:-}}" = "inspect" ]; then
  if [[ "$*" == *".Mounts"* ]]; then
    printf 'bind|%s/web/releases->/srv-releases\\n' "{repo}"
    exit 0
  fi
  echo "backend mem_limit=4294967296"
  exit 0
fi
if [ "${{1:-}}" = "restart" ]; then
  echo "docker:restart:${{2:-}}" >> "{events_trace}"
  exit 0
fi
exit 0
""",
        encoding="utf-8",
    )

    (fake_bin / "curl").write_text(
        f"""#!/bin/bash
set -euo pipefail
url=""
for arg in "$@"; do
  case "$arg" in
    http://*|https://*) url="$arg" ;;
  esac
done
case "$url" in
  *":8951/admin/drain"*)
    if [[ "$*" == *'"drain":false'* ]]; then
      echo "undrain:research-host" >> "{events_trace}"
      if [ -f "{rh_undrain_fail_flag}" ]; then
        printf '{{"ok": false, "draining": true}}\\n500'
        exit 0
      fi
      printf '{{"ok": true, "draining": false, "in_flight": 0}}\\n200'
      exit 0
    fi
    if [[ "$*" == *"-X POST"* ]]; then
      echo "drain:research-host" >> "{events_trace}"
      if [ -n "{rh_started_marker}" ]; then
        echo "started" > "{rh_started_marker}"
      fi
      if [ -f "{rh_401_flag}" ]; then
        printf '{{"ok": false, "error": "unauthorized"}}\\n401'
        exit 0
      fi
      if [ -f "{rh_500_flag}" ]; then
        printf '{{"ok": false, "error": "internal"}}\\n500'
        exit 0
      fi
    fi
    if [ -f "{rh_to_flag}" ]; then
      printf '{{"ok": true, "draining": true, "in_flight": 2}}\\n200'
      exit 0
    fi
    printf '{{"ok": true, "draining": true, "in_flight": 0}}\\n200'
    exit 0
    ;;
  *":8951/admin/health"*|*":8951/healthz"*)
    printf '{{"ok": true, "draining": false, "guidepoint": {{"owner_lock_held": false, "standby": true}}}}'
    exit 0
    ;;
  *":8950/mcp"*)
    printf '{{"jsonrpc":"2.0","id":1,"result":{{"tools":[{{"name":"search"}}]}} }}'
    exit 0
    ;;
  *":8960/admin/drain"*)
    hdr="$(cat)"
    if [ "$hdr" != "Authorization: Bearer {_TEST_BR_ADMIN_TOKEN}" ]; then
      printf '{{"ok": false, "error": "Unauthorized"}}\\n401'
      exit 0
    fi
    if [[ "$*" == *'"drain":false'* ]]; then
      echo "undrain:bridge" >> "{events_trace}"
      printf '{{"ok": true, "draining": false, "inflight": 0, "queued": 0, "ingest_inflight": 0}}\\n200'
      exit 0
    fi
    if [[ "$*" == *"-X POST"* ]]; then
      echo "drain:bridge" >> "{events_trace}"
    fi
    if [ -f "{br_to_flag}" ]; then
      printf '{{"ok": true, "draining": true, "inflight": 1, "queued": 0, "ingest_inflight": 1}}\\n200'
      exit 0
    fi
    printf '{{"ok": true, "draining": true, "inflight": 0, "queued": 0, "ingest_inflight": 0}}\\n200'
    exit 0
    ;;
  *":8960/healthz"*)
    printf '{{"ok": true, "draining": false, "server_version": "1.5.0"}}'
    exit 0
    ;;
  *":8952/admin/drain"*)
    echo "drain:host-task-daemon" >> "{events_trace}"
    printf '{{"ok": true, "draining": true, "ready_to_release_lock": true, "active_runs": 0}}\\n200'
    exit 0
    ;;
  *":8952/healthz"*)
    printf '{{"ok": true, "owner_lock_held": true, "draining": false, "fence_lost": false}}'
    exit 0
    ;;
  *":8000/health"*)
    printf '200'
    exit 0
    ;;
  *":8088/__edge_health"*)
    printf 'dalton-edge-ok releases-v1\\n200'
    exit 0
    ;;
esac
printf '{{}}\\n200'
exit 0
""",
        encoding="utf-8",
    )
    (fake_bin / "uv").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    (fake_bin / "pnpm").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    if real_sleep:
        (fake_bin / "sleep").write_text('#!/bin/bash\nexec /bin/sleep "$@"\n', encoding="utf-8")
    else:
        (fake_bin / "sleep").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    for name in ("launchctl", "docker", "curl", "uv", "pnpm", "sleep"):
        (fake_bin / name).chmod(0o755)

    logs_dir = tmp_path / "Library/Logs/Dalton"
    logs_dir.mkdir(parents=True, exist_ok=True)
    basebackup_log = logs_dir / "pg-basebackup.log"
    incr_script = tmp_path / "fake_incr_backup.sh"
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    backup_root = tmp_path / "pg-base"
    full_dir = backup_root / "full-detect-root"
    incr_dir = backup_root / "incr-detect-deploy"
    incr_meta = backup_root / "meta"
    incr_script.write_text(
        f"""#!/bin/bash
set -euo pipefail
mkdir -p "{full_dir}" "{incr_dir}" "{incr_meta}"
printf '{{"PostgreSQL-Backup-Manifest-Version":2}}\\n' > "{full_dir}/backup_manifest"
_fsha="$(shasum -a 256 "{full_dir}/backup_manifest" | awk '{{print $1}}')"
printf '{{"backup_id":"full-detect-root","kind":"full","tag":"weekly","chain_full_id":"full-detect-root","parent_id":null,"verified":true,"manifest_sha256":"%s"}}\\n' "$_fsha" > "{incr_meta}/full-detect-root.json"
printf '{{"PostgreSQL-Backup-Manifest-Version":2}}\\n' > "{incr_dir}/backup_manifest"
_msha="$(shasum -a 256 "{incr_dir}/backup_manifest" | awk '{{print $1}}')"
printf '{{"backup_id":"incr-detect-deploy","kind":"incremental","tag":"deploy","chain_full_id":"full-detect-root","parent_id":"full-detect-root","verified":true,"manifest_sha256":"%s"}}\\n' "$_msha" > "{incr_meta}/incr-detect-deploy.json"
echo "{now_str} ok  32.0M {incr_dir} id=incr-detect-deploy kind=incremental tag=deploy verified=true"
""",
        encoding="utf-8",
    )
    incr_script.chmod(0o755)

    return {
        "seed": seed,
        "repo": repo,
        "v2": v2,
        "fake_bin": fake_bin,
        "events_trace": events_trace,
        "launch_agents_dir": launch_agents_dir,
        "rh_env_file": rh_env_file,
        "br_env_file": br_env_file,
        "htd_env_file": htd_env_file,
        "incr_script": incr_script,
        "backup_root": backup_root,
        "basebackup_log": basebackup_log,
        "pending_file": tmp_path / "deploy_pending_host_restarts.state",
    }


def _build_auto_detect_deploy_env(
    ctx: dict[str, Any],
    tmp_path: Path,
    extra_env: dict[str, str] | None = None,
) -> dict[str, str]:
    env = {
        **dict(os.environ),
        "HOME": str(tmp_path),
        "PATH": f"{ctx['fake_bin']}:{os.environ.get('PATH', '')}",
        "DALTON_REPO_ROOT": str(ctx["repo"]),
        "DALTON_LOCAL_BUILD": "1",
        "DALTON_LAUNCH_AGENTS_DIR": str(ctx["launch_agents_dir"]),
        "DALTON_RESEARCH_HOST_ENV_FILE": str(ctx["rh_env_file"]),
        "DALTON_BRIDGE_ENV_FILE": str(ctx["br_env_file"]),
        "DALTON_HOST_TASK_DAEMON_ENV_FILE": str(ctx["htd_env_file"]),
        "DALTON_PENDING_HOST_RESTARTS_FILE": str(ctx["pending_file"]),
        "DALTON_PG_BASEBACKUP_LOG": str(ctx["basebackup_log"]),
        "DALTON_PG_BASEBACKUP_DETAIL_LOG": str(tmp_path / "pg-basebackup-detail.log"),
        "DALTON_PG_INCREMENTAL_BACKUP_SCRIPT": str(ctx["incr_script"]),
        "DALTON_PG_BASE_BACKUP_DIR": str(ctx["backup_root"]),
        "DALTON_DEPLOY_LOCK_FILE": str(tmp_path / "deploy.lock"),
        "DALTON_ALEMBIC_QUERY_RETRY_DELAY_S": "0",
        "DALTON_RESEARCH_HOST_DRAIN_TIMEOUT": "1",
        "DALTON_RESEARCH_HOST_WAIT_TIMEOUT": "3",
        "DALTON_RESEARCH_HOST_POLL_INTERVAL": "0",
        "DALTON_BRIDGE_DRAIN_TIMEOUT": "1",
        "DALTON_BRIDGE_WAIT_TIMEOUT": "5",
        "DALTON_BRIDGE_POLL_INTERVAL": "0",
        "DALTON_HOST_TASK_DAEMON_DRAIN_TIMEOUT": "2",
        "DALTON_HOST_TASK_DAEMON_WAIT_TIMEOUT": "3",
        "DALTON_HOST_TASK_DAEMON_POLL_INTERVAL": "1",
    }
    if extra_env:
        env.update(extra_env)
    return env


def _run_auto_detect_deploy(
    ctx: dict[str, Any],
    tmp_path: Path,
    args: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = _build_auto_detect_deploy_env(ctx, tmp_path, extra_env=extra_env)
    return subprocess.run(
        ["bash", str(Path(ctx["repo"]) / "scripts/dalton/ops/prod/deploy_main.sh"), *(args or [])],
        cwd=str(ctx["repo"]),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_deploy_main_only_src_dalton_py_restarts_all_three_host_daemons_with_bridge_drain(tmp_path: Path) -> None:
    """Modifying only src/dalton/capabilities.py automatically drains and restarts all three
    Python host daemons (research-host, researchdata-bridge, host-task-daemon)."""
    ctx = _setup_auto_detect_deploy_env(
        tmp_path,
        v2_files={"src/dalton/capabilities.py": "CAP = 2\n"},
    )
    res = _run_auto_detect_deploy(ctx, tmp_path, args=["--wait-full-idle"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "research_host_touched=1" in res.stdout
    assert "research_host_restarted=1" in res.stdout
    assert "bridge_touched=1" in res.stdout
    assert "host_task_daemon_touched=1" in res.stdout
    assert "pending_host_restarts=none" in res.stdout
    assert _TEST_BR_ADMIN_TOKEN not in (res.stdout + res.stderr)

    events = Path(ctx["events_trace"]).read_text(encoding="utf-8").splitlines()
    assert events.index("drain:research-host") < events.index("kickstart:research-host")
    assert events.index("drain:bridge") < events.index("kickstart:bridge")
    assert events.index("drain:host-task-daemon") < events.index("kickstart:host-task-daemon")
    assert events.index("kickstart:host-task-daemon") < events.index("docker:restart:dalton-langalpha-backend-1")


def test_deploy_main_only_docs_and_web_does_not_restart_host_daemons(tmp_path: Path) -> None:
    """Modifying only docs/ and web/ restarts none of the host daemons."""
    ctx = _setup_auto_detect_deploy_env(
        tmp_path,
        v2_files={
            "web/src/App.tsx": "export const v = 2;\n",
            "docs/guide.md": "v2\n",
        },
        alphaengine_mcp_loaded=True,
    )
    res = _run_auto_detect_deploy(ctx, tmp_path, args=["--wait-full-idle"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "research_host_touched=0" in res.stdout
    assert "bridge_touched=0" in res.stdout
    assert "host_task_daemon_touched=0" in res.stdout
    assert "alphaengine_mcp_touched=0" in res.stdout
    events = Path(ctx["events_trace"]).read_text(encoding="utf-8").splitlines()
    assert not any(ev.startswith("kickstart:") for ev in events), events


def test_deploy_main_alphaengine_mcp_change_auto_restarts_node_service(tmp_path: Path) -> None:
    """Modifying scripts/dalton/research_runtime/scripts/alphaengine-mcp/server.mjs restarts
    com.dalton.alphaengine-mcp automatically when loaded."""
    ctx = _setup_auto_detect_deploy_env(
        tmp_path,
        v2_files={"scripts/dalton/research_runtime/scripts/alphaengine-mcp/server.mjs": "console.log('v2');\n"},
        alphaengine_mcp_loaded=True,
    )
    res = _run_auto_detect_deploy(ctx, tmp_path, args=["--wait-full-idle"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "alphaengine_mcp_touched=1" in res.stdout
    events = Path(ctx["events_trace"]).read_text(encoding="utf-8").splitlines()
    assert "kickstart:alphaengine-mcp" in events


def test_deploy_main_drain_timeout_records_pending_does_not_revert_and_retries_next_deploy(
    tmp_path: Path,
) -> None:
    """Drain timeout on research-host and bridge:
    1) First deploy undrains them, skips kickstart, records pending_host_restarts without
       reverting the deploy (HEAD advances to v2);
    2) Second deploy (touching only web/src/App.tsx) reads the pending state file, retries
       restarting both daemons, and clears the state file on success."""
    rh_to = tmp_path / "rh_drain_timeout.flag"
    br_to = tmp_path / "br_drain_timeout.flag"
    rh_to.write_text("1", encoding="utf-8")
    br_to.write_text("1", encoding="utf-8")

    ctx = _setup_auto_detect_deploy_env(
        tmp_path,
        v2_files={"src/dalton/capabilities.py": "CAP = 2\n"},
        rh_drain_timeout_file=rh_to,
        br_drain_timeout_file=br_to,
    )
    # Deploy 1: drain timeout on research-host & bridge -> skip, undrain, record pending, NO revert
    res1 = _run_auto_detect_deploy(ctx, tmp_path, args=["--wait-full-idle"])
    assert res1.returncode == 0, res1.stdout + res1.stderr
    assert "research_host_skipped=1" in res1.stdout
    assert "bridge_skipped=1" in res1.stdout
    assert "pending_host_restarts=bridge,research_host" in res1.stdout
    assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v2"]
    assert ctx["pending_file"].is_file()
    assert sorted(ctx["pending_file"].read_text(encoding="utf-8").splitlines()) == ["bridge", "research_host"]

    events1 = Path(ctx["events_trace"]).read_text(encoding="utf-8").splitlines()
    assert "undrain:research-host" in events1
    assert "undrain:bridge" in events1
    assert "kickstart:research-host" not in events1
    assert "kickstart:bridge" not in events1
    assert "kickstart:host-task-daemon" in events1

    # Clear timeout flags & push a frontend-only v3 commit (no src/ or scripts/dalton/ changes)
    rh_to.unlink()
    br_to.unlink()
    Path(ctx["events_trace"]).write_text("", encoding="utf-8")
    seed = Path(ctx["seed"])
    (seed / "web/src/App.tsx").write_text("export const v = 3;\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "v3 frontend only"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)

    # Deploy 2: retries pending restarts & clears state file
    res2 = _run_auto_detect_deploy(ctx, tmp_path, args=["--wait-full-idle"])
    assert res2.returncode == 0, res2.stdout + res2.stderr
    assert "research_host_touched=1" in res2.stdout
    assert "bridge_touched=1" in res2.stdout
    assert "host_task_daemon_touched=0" in res2.stdout
    assert "pending_host_restarts=none" in res2.stdout
    assert not ctx["pending_file"].exists()

    events2 = Path(ctx["events_trace"]).read_text(encoding="utf-8").splitlines()
    assert "kickstart:research-host" in events2
    assert "kickstart:bridge" in events2
    assert "kickstart:host-task-daemon" not in events2


def test_deploy_main_unconfirmed_undrain_records_pending_and_exits_nonzero_without_revert(
    tmp_path: Path,
) -> None:
    """When research-host undrain fails after drain timeout, deploy still keeps backend at v2
    (no revert), records pending restart, alerts, and exits non-zero (not full success)."""
    rh_to = tmp_path / "rh_drain_timeout.flag"
    rh_uf = tmp_path / "rh_undrain_fail.flag"
    rh_to.write_text("1", encoding="utf-8")
    rh_uf.write_text("1", encoding="utf-8")

    ctx = _setup_auto_detect_deploy_env(
        tmp_path,
        v2_files={"src/dalton/capabilities.py": "CAP = 2\n"},
        rh_drain_timeout_file=rh_to,
        rh_undrain_fail_file=rh_uf,
    )
    res = _run_auto_detect_deploy(ctx, tmp_path, args=["--wait-full-idle"])
    assert res.returncode != 0
    assert "部署未完全成功" in res.stderr
    assert "pending_host_restarts=research_host" in res.stdout
    assert ctx["pending_file"].is_file()
    assert "research_host" in ctx["pending_file"].read_text(encoding="utf-8").splitlines()
    # Backend/repo stayed at v2 (no revert)
    assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v2"]


def test_deploy_main_only_migration_file_restarts_all_three_host_daemons(tmp_path: Path) -> None:
    """Modifying only src/dalton/migrations/versions/*.py still triggers all 3 Python host daemons."""
    ctx = _setup_auto_detect_deploy_env(
        tmp_path,
        v2_files={
            "src/dalton/migrations/versions/d041_next.py": "revision = 'd041'\ndown_revision = 'd040'\n",
        },
    )
    res = _run_auto_detect_deploy(ctx, tmp_path, args=["--wait-full-idle"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "research_host_touched=1" in res.stdout
    assert "bridge_touched=1" in res.stdout
    assert "host_task_daemon_touched=1" in res.stdout
    events = Path(ctx["events_trace"]).read_text(encoding="utf-8").splitlines()
    assert "kickstart:research-host" in events
    assert "kickstart:bridge" in events
    assert "kickstart:host-task-daemon" in events


def test_deploy_main_research_host_drain_rc1_records_pending_without_revert(tmp_path: Path) -> None:
    """When drain_research_host returns 1 (e.g. HTTP 500), deploy undrains, skips kickstart,
    records research_host pending restart, and succeeds without reverting."""
    rh_500 = tmp_path / "rh_500.flag"
    rh_500.write_text("1", encoding="utf-8")
    ctx = _setup_auto_detect_deploy_env(
        tmp_path,
        v2_files={"src/dalton/capabilities.py": "CAP = 2\n"},
        rh_drain_500_file=rh_500,
    )
    res = _run_auto_detect_deploy(ctx, tmp_path, args=["--wait-full-idle"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "research_host_skipped=1" in res.stdout
    assert "pending_host_restarts=research_host" in res.stdout
    assert "rc=1" in res.stdout
    assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v2"]
    assert "research_host" in ctx["pending_file"].read_text(encoding="utf-8").splitlines()
    events = Path(ctx["events_trace"]).read_text(encoding="utf-8").splitlines()
    assert "undrain:research-host" in events
    assert "kickstart:research-host" not in events


def test_deploy_main_stale_pending_with_drain_401_succeeds_without_revert(tmp_path: Path) -> None:
    """A pre-existing pending restart record + HTTP 401 on the next deploy must NOT revert the deploy."""
    rh_401 = tmp_path / "rh_401.flag"
    rh_401.write_text("1", encoding="utf-8")
    ctx = _setup_auto_detect_deploy_env(
        tmp_path,
        v2_files={"web/src/App.tsx": "export const v = 2;\n"},
        rh_drain_401_file=rh_401,
    )
    ctx["pending_file"].write_text("research_host\n", encoding="utf-8")
    res = _run_auto_detect_deploy(ctx, tmp_path, args=["--wait-full-idle"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "research_host_skipped=1" in res.stdout
    assert "pending_host_restarts=research_host" in res.stdout
    assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v2"]
    assert "research_host" in ctx["pending_file"].read_text(encoding="utf-8").splitlines()
    events = Path(ctx["events_trace"]).read_text(encoding="utf-8").splitlines()
    assert "kickstart:research-host" not in events


def test_deploy_main_bridge_kickstart_failure_undrains_live_old_process_and_records_pending(
    tmp_path: Path,
) -> None:
    """When researchdata-bridge kickstart fails while old pid is still running, deploy undrains
    the bridge and records bridge in the pending restart state file."""
    br_ks_fail = tmp_path / "br_ks_fail.flag"
    br_ks_fail.write_text("1", encoding="utf-8")
    ctx = _setup_auto_detect_deploy_env(
        tmp_path,
        v2_files={"src/dalton/capabilities.py": "CAP = 2\n"},
        br_kickstart_fail_file=br_ks_fail,
    )
    res = _run_auto_detect_deploy(ctx, tmp_path, args=["--wait-full-idle"])
    assert res.returncode != 0
    assert "recorded bridge as pending restart" in res.stderr
    assert ctx["pending_file"].is_file()
    assert "bridge" in ctx["pending_file"].read_text(encoding="utf-8").splitlines()
    events = Path(ctx["events_trace"]).read_text(encoding="utf-8").splitlines()
    assert "drain:bridge" in events
    assert "kickstart:bridge" in events
    assert "undrain:bridge" in events


def test_deploy_main_sigint_during_drain_undrains_and_records_pending(tmp_path: Path) -> None:
    """Sending SIGINT while research-host is draining restores drain=false AND records pending restart."""
    rh_to = tmp_path / "rh_drain_timeout.flag"
    rh_to.write_text("1", encoding="utf-8")
    marker = tmp_path / "rh_drain_started.marker"
    ctx = _setup_auto_detect_deploy_env(
        tmp_path,
        v2_files={"src/dalton/capabilities.py": "CAP = 2\n"},
        rh_drain_timeout_file=rh_to,
        rh_drain_started_marker=marker,
        real_sleep=True,
    )
    env = _build_auto_detect_deploy_env(
        ctx,
        tmp_path,
        extra_env={
            "DALTON_RESEARCH_HOST_DRAIN_TIMEOUT": "20",
            "DALTON_RESEARCH_HOST_POLL_INTERVAL": "2",
        },
    )
    proc = subprocess.Popen(
        ["bash", str(Path(ctx["repo"]) / "scripts/dalton/ops/prod/deploy_main.sh"), "--wait-full-idle"],
        cwd=str(ctx["repo"]),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if marker.is_file():
                break
            assert proc.poll() is None, f"deploy exited early: {proc.communicate()}"
            time.sleep(0.05)
        assert marker.is_file(), "research-host drain never started"
        time.sleep(0.2)
        proc.send_signal(signal.SIGINT)
        out, err = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=5)
    assert proc.returncode != 0, out + err
    events = Path(ctx["events_trace"]).read_text(encoding="utf-8").splitlines()
    assert "drain:research-host" in events
    assert "undrain:research-host" in events
    assert "kickstart:research-host" not in events
    assert ctx["pending_file"].is_file()
    assert "research_host" in ctx["pending_file"].read_text(encoding="utf-8").splitlines()


def test_sanitize_log_path_redacts_mobile_phone_numbers() -> None:
    """sanitize_log_path must redact mobile phone numbers in path segments while keeping filenames."""
    raw = "/Users/ops/cache/13812345678/report_cache.sqlite3"
    redacted = _log_redaction.sanitize_log_path(raw)
    assert "13812345678" not in redacted
    assert "[REDACTED]" in redacted
    assert "report_cache.sqlite3" in redacted


@pytest.mark.parametrize("prefix", ["+86", "86"])
def test_sanitize_log_path_redacts_phone_with_country_code(prefix: str) -> None:
    redacted = _log_redaction.sanitize_log_path(f"/cache/{prefix}13812345678/report.sqlite3")
    assert redacted == "/cache/[REDACTED]/report.sqlite3"


@pytest.mark.asyncio
async def test_research_host_alphaengine_call_tool_error_logging_rules(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """1) OSError logs errno + path-sanitized filename (keeping ordinary filenames and first 8 hex
       chars of long hash filenames while redacting tokens, emails, and query strings).
    2) Non-OSError exceptions containing user query text log ONLY exc_type (never the message/query).
    3) AlphaEngineSearchCache._warn_degraded and AlphaEngineTeamQueryLogger.log_sync log sanitized paths."""
    own = tmp_path / "ownership.json"
    own.write_text(json.dumps({"alphaengine_target_owner": "research_host_8951"}), encoding="utf-8")

    long_sha = "abcdef1234567890abcdef1234567890abcdef12"
    missing_path = f"/Users/testuser/dalton/cache/analyst@example.com/{long_sha}.sqlite3?api_key=leak999"
    user_query_in_exc = "SECRET_USER_QUERY_NVDA_GUIDANCE_2026"

    err_to_raise: list[BaseException] = [
        FileNotFoundError(2, "No such file or directory", missing_path),
    ]

    mock_client = create_autospec(httpx.AsyncClient, instance=True)
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = None

    async def _post_side_effect(*args: Any, **kwargs: Any) -> httpx.Response:
        raise err_to_raise[0]

    mock_client.post.side_effect = _post_side_effect

    ae = AlphaEngineConnector(
        cache_db=tmp_path / "cache.sqlite",
        usage_file=tmp_path / "usage.json",
        alphaengine_usage_file=tmp_path / "usage.jsonl",
        query_log_dir=tmp_path / "qlog",
        ownership_file=own,
        http_client_factory=lambda **kw: mock_client,
    )
    ae.initialize_from_ownership()
    try:
        # Case 1: FileNotFoundError -> logs errno + sanitized path (hash first 8 chars, email/query redacted)
        with caplog.at_level(logging.WARNING, logger="dalton-research-host.alphaengine"):
            res1 = await ae.call_tool(
                "list_recording_tasks",
                {"query": user_query_in_exc},
                active_caps=frozenset({CapabilityId.ALPHAENGINE}),
            )
            assert res1["ok"] is False
            msgs1 = [rec.message for rec in caplog.records]
            assert any(
                "AlphaEngine call_tool error" in m
                and "exc_type=FileNotFoundError" in m
                and "errno=2" in m
                and "abcdef12….sqlite3" in m
                for m in msgs1
            ), msgs1
            joined1 = "\n".join(msgs1)
            assert "analyst@example.com" not in joined1
            assert "leak999" not in joined1
            assert long_sha not in joined1
            assert user_query_in_exc not in joined1

            # Case 2: non-OSError whose message contains user query -> ONLY exc_type logged, no query/msg
            caplog.clear()
            err_to_raise[0] = RuntimeError(f"upstream parse failed for query={user_query_in_exc}")
            res2 = await ae.call_tool(
                "list_recording_tasks",
                {"query": user_query_in_exc},
                active_caps=frozenset({CapabilityId.ALPHAENGINE}),
            )
            assert res2["ok"] is False
            msgs2 = [rec.message for rec in caplog.records]
            assert any(
                m == "AlphaEngine call_tool error op=list_recording_tasks exc_type=RuntimeError"
                for m in msgs2
            ), msgs2
            assert all(user_query_in_exc not in m for m in msgs2)
    finally:
        await ae.shutdown()

    # Case 3: alphaengine_search_cache._warn_degraded & AlphaEngineTeamQueryLogger.log_sync log sanitized paths
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="researchdata_bridge"):
        cache_obj = _ae_cache.AlphaEngineSearchCache(tmp_path / f"{long_sha}.sqlite3")
        cache_obj._warn_degraded("open", FileNotFoundError(2, "No such file or directory", str(cache_obj.db_path)))
        assert any(
            "AlphaEngine search cache degraded to passthrough" in rec.message
            and "errno=2" in rec.message
            and "abcdef12….sqlite3" in rec.message
            and long_sha not in rec.message
            for rec in caplog.records
        ), [rec.message for rec in caplog.records]

        caplog.clear()
        bad_dir = tmp_path / "blocked_file"
        bad_dir.write_text("not a dir", encoding="utf-8")
        qlogger = _ae_cache.AlphaEngineTeamQueryLogger(bad_dir)
        assert qlogger.log_sync({"day": "2026-12-09", "query": user_query_in_exc}) is False
        assert any(
            "Failed to write alphaengine query log:" in rec.message
            and "path=" in rec.message
            and "blocked_file" in rec.message
            and user_query_in_exc not in rec.message
            for rec in caplog.records
        ), [rec.message for rec in caplog.records]
