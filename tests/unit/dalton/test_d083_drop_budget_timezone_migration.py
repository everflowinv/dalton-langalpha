"""Migration d083 drops the unread budget timezone column and adds it back on downgrade."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[3]


def _alembic_sql(*args: str) -> str:
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "src/dalton/alembic.ini", *args, "--sql"],
        cwd=str(REPO_ROOT),
        env={**os.environ, "PYTHON_DOTENV_DISABLED": "1"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc.stdout


def test_d083_budget_timezone_migration_drops_and_restores_column() -> None:
    up = _alembic_sql("upgrade", "d082:d083")
    assert "ALTER TABLE dalton_budget_config DROP COLUMN IF EXISTS timezone" in up

    down = _alembic_sql("downgrade", "d083:d082")
    assert (
        "ALTER TABLE dalton_budget_config ADD COLUMN IF NOT EXISTS timezone TEXT DEFAULT 'Asia/Shanghai'"
        in down
    )
