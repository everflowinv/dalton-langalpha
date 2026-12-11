"""Unit tests for deploy_main.sh post-deploy data_assets drift check."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEPLOY_SCRIPT = _REPO_ROOT / "scripts/dalton/ops/prod/deploy_main.sh"
_DRIFT_SCRIPT = _REPO_ROOT / "scripts/dalton/ops/prod/check_data_assets_drift.py"


def _install_real_drift_script(repo_root: Path) -> Path:
    dest = repo_root / "scripts/dalton/ops/prod/check_data_assets_drift.py"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_DRIFT_SCRIPT, dest)
    return dest


def _run_drift_check(
    repo_root: Path,
    *,
    timeout_arg: str = "",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    call = f"_check_post_deploy_data_assets_drift {timeout_arg}".strip()
    script = f'set -uo pipefail\nsource "{_DEPLOY_SCRIPT}"\n{call}\n'
    return subprocess.run(
        ["bash", "-c", script],
        env={
            **os.environ,
            "DALTON_DEPLOY_LIB_ONLY": "1",
            "DALTON_REPO_ROOT": str(repo_root),
            **(extra_env or {}),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_warns_with_first_ten_files_and_seed_commands_without_writing(tmp_path: Path) -> None:
    _install_real_drift_script(tmp_path)
    repo_assets = tmp_path / "scripts/dalton/data_assets/scripts"
    var_assets = tmp_path / "var/dalton/openclaw-data/scripts"
    repo_assets.mkdir(parents=True)
    var_assets.mkdir(parents=True)

    for i in range(1, 8):
        (repo_assets / f"drift_{i:02d}.py").write_text(f"v = 'new-{i}'\n", encoding="utf-8")
        (var_assets / f"drift_{i:02d}.py").write_text(f"v = 'old-{i}'\n", encoding="utf-8")
    for i in range(1, 7):
        (repo_assets / f"repo_only_{i:02d}.py").write_text(f"v = 'only-{i}'\n", encoding="utf-8")

    before_var = {
        p.relative_to(var_assets).as_posix(): p.read_bytes()
        for p in sorted(var_assets.rglob("*"))
        if p.is_file()
    }

    res = _run_drift_check(tmp_path, extra_env={"PYTHONIOENCODING": "ascii"})
    assert res.returncode == 0, res.stdout + res.stderr
    assert res.stderr == ""
    assert "drifted=7, repo_only=6" in res.stdout
    assert "scripts/drift_01.py" in res.stdout
    assert "scripts/drift_07.py" in res.stdout
    assert "scripts/repo_only_01.py" in res.stdout
    assert "scripts/repo_only_03.py" in res.stdout
    assert "scripts/repo_only_04.py" not in res.stdout
    assert "共 13 项" in res.stdout
    assert "bash scripts/dalton/seed_openclaw_data.sh --dry-run" in res.stdout
    assert "bash scripts/dalton/seed_openclaw_data.sh --apply" in res.stdout

    after_var = {
        p.relative_to(var_assets).as_posix(): p.read_bytes()
        for p in sorted(var_assets.rglob("*"))
        if p.is_file()
    }
    assert after_var == before_var


def test_silent_when_matched_or_only_var_only_differs(tmp_path: Path) -> None:
    _install_real_drift_script(tmp_path)
    repo_assets = tmp_path / "scripts/dalton/data_assets/scripts"
    var_assets = tmp_path / "var/dalton/openclaw-data/scripts"
    repo_assets.mkdir(parents=True)
    var_assets.mkdir(parents=True)

    (repo_assets / "ok.py").write_text("print('same')\n", encoding="utf-8")
    (var_assets / "ok.py").write_text("print('same')\n", encoding="utf-8")

    res_clean = _run_drift_check(tmp_path)
    assert res_clean.returncode == 0, res_clean.stdout + res_clean.stderr
    assert res_clean.stdout == ""
    assert res_clean.stderr == ""

    (var_assets / "prod_extra.py").write_text("print('extra')\n", encoding="utf-8")
    res_var_only = _run_drift_check(tmp_path)
    assert res_var_only.returncode == 0, res_var_only.stdout + res_var_only.stderr
    assert res_var_only.stdout == ""
    assert res_var_only.stderr == ""


def test_script_missing_failure_invalid_json_or_timeout_prints_one_line_warn(tmp_path: Path) -> None:
    # 1. Missing check_data_assets_drift.py under REPO_ROOT (no SCRIPT_DIR fallback)
    res_no_script = _run_drift_check(tmp_path)
    assert res_no_script.returncode == 0
    assert res_no_script.stdout == ""
    no_script_lines = [line for line in res_no_script.stderr.splitlines() if line.strip()]
    assert len(no_script_lines) == 1
    assert no_script_lines[0].startswith("WARN:")

    # 2. Real script present, missing var/dalton/openclaw-data -> exits 2
    script_path = _install_real_drift_script(tmp_path)
    res_missing = _run_drift_check(tmp_path)
    assert res_missing.returncode == 0
    assert res_missing.stdout == ""
    err_lines = [line for line in res_missing.stderr.splitlines() if line.strip()]
    assert len(err_lines) == 1
    assert err_lines[0].startswith("WARN:")

    # 3. Broken check script printing invalid JSON with exit 0
    script_path.write_text("print('not-json')\n", encoding="utf-8")
    res_bad_json = _run_drift_check(tmp_path)
    assert res_bad_json.returncode == 0
    assert res_bad_json.stdout == ""
    bad_lines = [line for line in res_bad_json.stderr.splitlines() if line.strip()]
    assert len(bad_lines) == 1
    assert bad_lines[0].startswith("WARN:")

    # 4. Hanging check script hits timeout -> single-line timeout WARN, exit 0
    script_path.write_text("import time\ntime.sleep(10)\n", encoding="utf-8")
    res_timeout = _run_drift_check(tmp_path, timeout_arg="1")
    assert res_timeout.returncode == 0
    assert res_timeout.stdout == ""
    timeout_lines = [line for line in res_timeout.stderr.splitlines() if line.strip()]
    assert len(timeout_lines) == 1
    assert timeout_lines[0].startswith("WARN:")
    assert "超时" in timeout_lines[0]
