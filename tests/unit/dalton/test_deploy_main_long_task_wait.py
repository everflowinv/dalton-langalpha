"""deploy_main.sh waits for running research work before it restarts things.

``_wait_long_tasks_before_drain`` (before the backend drain) and
``_wait_running_automations_before_host_restart`` (before research-host /
bridge restarts) poll a read-only query, print counts, durations and short
ids only, and return once nothing is left, at the ``LONG_TASK_WAIT_MAX_MIN``
cap (one monotonic deadline bounds every query and sleep), or when the query
fails. Numbers are read as decimal. ``--no-wait-long-tasks`` skips both.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEPLOY_SCRIPT = _REPO_ROOT / "scripts/dalton/ops/prod/deploy_main.sh"


def _fake_docker(tmp_path: Path, responses: list[str], *, rc: int = 0) -> Path:
    """A docker that answers the n-th psql call with ``responses[n]`` (the last repeats)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for idx, body in enumerate(responses, start=1):
        (tmp_path / f"resp_{idx}.txt").write_text(body)
    (tmp_path / "calls").write_text("0\n")
    docker = bin_dir / "docker"
    docker.write_text(
        f"""#!/bin/bash
n=$(( $(cat "{tmp_path}/calls") + 1 ))
echo "$n" > "{tmp_path}/calls"
echo "$*" >> "{tmp_path}/argv.log"
[ "{rc}" = "0" ] || exit {rc}
i=$n; [ "$i" -gt {len(responses)} ] && i={len(responses)}
cat "{tmp_path}/resp_$i.txt"
"""
    )
    docker.chmod(0o755)
    return bin_dir


def _run(tmp_path: Path, bin_dir: Path, body: str, **env: str) -> subprocess.CompletedProcess[str]:
    script = f'set -uo pipefail\nsource "{_DEPLOY_SCRIPT}"\n{body}\n'
    return subprocess.run(
        ["bash", "-c", script],
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "DALTON_DEPLOY_LIB_ONLY": "1",
            "DALTON_REPO_ROOT": str(_REPO_ROOT),
            "DALTON_DRAIN_POLL_S": "1",
            **env,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def _calls(tmp_path: Path) -> int:
    return int((tmp_path / "calls").read_text().strip())


def _argv(tmp_path: Path) -> str:
    return (tmp_path / "argv.log").read_text()


def test_waits_while_a_long_conversation_has_active_subagents_then_proceeds(tmp_path: Path) -> None:
    bin_dir = _fake_docker(tmp_path, ["WAIT|a1b2c3d4 42m subagents=3\n", ""])
    res = _run(tmp_path, bin_dir, "_wait_long_tasks_before_drain; echo rc=$?")
    assert "rc=0" in res.stdout, res.stderr
    assert "waiting for 1 long-running conversation(s) to finish: a1b2c3d4 42m subagents=3" in res.stdout
    assert _calls(tmp_path) == 2
    argv = _argv(tmp_path)
    assert "make_interval(mins => 30)" in argv
    assert "status = 'in_progress'" in argv
    # A subagent still running counts however long ago it started, up to the
    # 3-hour cap that leaves out rows a dead process left in_progress.
    assert "sr.status = 'in_progress' AND sr.started_at > NOW() - INTERVAL '3 hours'" in argv
    assert "GREATEST" not in argv and "finalized_at" not in argv
    assert "title" not in argv


def test_numbers_are_read_as_decimal(tmp_path: Path) -> None:
    bin_dir = _fake_docker(tmp_path, [""])
    res = _run(
        tmp_path, bin_dir, "_wait_long_tasks_before_drain; echo rc=$?",
        DALTON_DRAIN_LONG_TASK_MIN="08", DALTON_DRAIN_LONG_TASK_WAIT_MAX_MIN="09",
        DALTON_DRAIN_POLL_S="08",
    )
    assert "rc=0" in res.stdout, res.stderr
    assert "value too great for base" not in res.stderr
    assert "make_interval(mins => 8)" in _argv(tmp_path)
    assert "waiting" not in res.stdout


def test_a_zero_cap_proceeds_without_querying(tmp_path: Path) -> None:
    bin_dir = _fake_docker(tmp_path, ["WAIT|a1b2c3d4 90m subagents=2\n"])
    res = _run(
        tmp_path, bin_dir, "_wait_long_tasks_before_drain; echo rc=$?",
        DALTON_DRAIN_LONG_TASK_WAIT_MAX_MIN="0",
    )
    assert "rc=0" in res.stdout
    assert "long-running conversation(s) wait reached 0m; proceeding" in res.stdout
    assert _calls(tmp_path) == 0


def test_sleeps_never_run_past_the_deadline(tmp_path: Path) -> None:
    bin_dir = _fake_docker(tmp_path, ["WAIT|a1b2c3d4 90m subagents=2\n"])
    started = time.monotonic()
    res = _run(
        tmp_path, bin_dir, "_wait_long_tasks_before_drain; echo rc=$?",
        DALTON_DRAIN_LONG_TASK_WAIT_MAX_MIN="1", DALTON_DRAIN_POLL_S="600",
    )
    elapsed = time.monotonic() - started
    assert "rc=0" in res.stdout
    assert "wait reached 1m with 1 still running (a1b2c3d4 90m subagents=2)" in res.stdout
    assert elapsed < 90, elapsed
    # One query, a sleep cut to the deadline, then no query past it.
    assert _calls(tmp_path) == 1


def test_an_unreadable_query_proceeds(tmp_path: Path) -> None:
    bin_dir = _fake_docker(tmp_path, [""], rc=1)
    res = _run(tmp_path, bin_dir, "_wait_long_tasks_before_drain; echo rc=$?")
    assert "rc=0" in res.stdout
    assert "long-running conversation(s) check failed" in res.stderr


def test_host_restart_waits_for_running_automations(tmp_path: Path) -> None:
    bin_dir = _fake_docker(tmp_path, ["WAIT|9f8e7d6c 3m\n", ""])
    res = _run(tmp_path, bin_dir, "_wait_running_automations_before_host_restart; echo rc=$?")
    assert "rc=0" in res.stdout, res.stderr
    assert "waiting for 1 running automation(s) to finish: 9f8e7d6c 3m" in res.stdout
    argv = _argv(tmp_path)
    assert "status = 'running'" in argv
    assert "heartbeat_at > NOW() - INTERVAL '5 minutes'" in argv
    assert _calls(tmp_path) == 2


def test_no_wait_long_tasks_flag_parses(tmp_path: Path) -> None:
    bin_dir = _fake_docker(tmp_path, [""])
    res = _run(
        tmp_path, bin_dir,
        'echo before=$NO_WAIT_LONG_TASKS; parse_deploy_args --no-wait-long-tasks; echo after=$NO_WAIT_LONG_TASKS',
    )
    assert "before=0" in res.stdout and "after=1" in res.stdout, res.stderr


def test_host_restart_waits_run_in_every_mode_and_again_before_the_bridge() -> None:
    """Only --no-wait-long-tasks skips the automation wait (not --wait-full-idle),
    and the bridge restart checks again after research-host restarted."""
    text = _DEPLOY_SCRIPT.read_text()
    guard = 'if [ "$NO_WAIT_LONG_TASKS" != "1" ]; then\n        _wait_running_automations_before_host_restart'
    assert text.count("_wait_running_automations_before_host_restart\n") == 2
    assert 'WAIT_FULL_IDLE" != "1" ]; then\n      _wait_running_automations_before_host_restart' not in text
    bridge = text.index('echo "$(date \'+%T\') draining and restarting researchdata-bridge"')
    assert guard in text[bridge - 300 : bridge]
