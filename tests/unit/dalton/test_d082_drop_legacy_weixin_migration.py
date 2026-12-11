"""Unit tests for Dalton migration d082 and its read-only prod verification script."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import subprocess
import sys

import pytest

from src.dalton.migrations.versions import (
    d082_drop_legacy_weixin_single_account as d082,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
CHECK_SCRIPT = REPO_ROOT / "scripts/dalton/ops/prod/check_d082_legacy_weixin_readonly.py"


def _load_check_module():
    spec = importlib.util.spec_from_file_location("check_d082_legacy_weixin_readonly", CHECK_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_d082_offline_upgrade_sql_order_keys_and_inflight_guard() -> None:
    """Offline Alembic SQL for d081:d082 sets lock_timeout before scrubbing inbound rows and DDL."""
    env = {**os.environ, "PYTHON_DOTENV_DISABLED": "1"}
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            "src/dalton/alembic.ini",
            "upgrade",
            "d081:d082",
            "--sql",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    sql = proc.stdout

    pos_update = sql.index("UPDATE dalton_channel_inbound_events")
    pos_lock = sql.index("SET LOCAL lock_timeout = '5s'")
    pos_drop_state = sql.index("DROP TABLE IF EXISTS dalton_channel_weixin_state")
    pos_drop_ctx = sql.index("DROP TABLE IF EXISTS dalton_channel_weixin_context_tokens")
    pos_del_ident = sql.index("DELETE FROM dalton_channel_identities WHERE platform = 'weixin'")
    pos_del_bind = sql.index("DELETE FROM dalton_channel_bind_codes WHERE platform = 'weixin'")
    pos_alter_ident = sql.index("ALTER TABLE dalton_channel_identities")

    assert pos_lock < pos_update < pos_drop_state < pos_drop_ctx
    assert pos_drop_ctx < pos_del_ident < pos_del_bind < pos_alter_ident
    assert "hitl_claimed" in d082.INFLIGHT_INBOUND_STATUSES

    for key in d082.RAW_PAYLOAD_TOP_LEVEL_DROP_KEYS:
        assert f"'{key}'" in sql
    for key in d082.RAW_PAYLOAD_MEDIA_DROP_KEYS:
        assert f"'{key}'" in sql
    for col in d082.LEGACY_IDENTITY_DROP_COLUMNS:
        assert f"DROP COLUMN IF EXISTS {col}" in sql
    for status in d082.INFLIGHT_INBOUND_STATUSES:
        assert f"'{status}'" in sql
    assert "fallback_pending" in sql
    assert "command_reply_pending" in sql
    assert "command_effect_status IS NOT DISTINCT FROM 'pending_cancel'" in sql
    assert "encrypted_weixin_media_meta IS NULL" in sql


def test_d082_downgrade_raises_runtime_error() -> None:
    with pytest.raises(
        RuntimeError,
        match=r"Legacy single-account WeChat tables and rows were permanently removed; "
        r"downgrading past this revision is unsupported\.",
    ):
        d082.downgrade()


def test_d082_readonly_check_script_print_sql_and_gates() -> None:
    assert CHECK_SCRIPT.exists()
    assert CHECK_SCRIPT.stat().st_mode & 0o111

    env = {**os.environ, "PYTHON_DOTENV_DISABLED": "1"}
    for phase in ("pre", "post"):
        proc = subprocess.run(
            [sys.executable, str(CHECK_SCRIPT), "--phase", phase, "--print-sql"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"phase={phase}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        out = proc.stdout
        assert "BEGIN TRANSACTION READ ONLY;" in out
        assert "SET LOCAL lock_timeout = '5s';" in out
        for forbidden in ("DELETE ", "UPDATE ", "DROP ", "ALTER ", "INSERT "):
            assert forbidden not in out
        for key in d082.RAW_PAYLOAD_TOP_LEVEL_DROP_KEYS:
            assert f"'{key}'" in out
        for key in d082.RAW_PAYLOAD_MEDIA_DROP_KEYS:
            assert f"'{key}'" in out
        assert "'hitl_claimed'" in out

    mod = _load_check_module()
    assert not hasattr(mod, "_sql_text_array")
    ok, failures = mod.evaluate_gates(
        "pre",
        {
            "legacy_singleton_uncovered": 0,
            "active_accounts_missing_token": 0,
            "inflight_unencrypted_secret_rows": 0,
        },
    )
    assert ok is True and failures == []

    ok, failures = mod.evaluate_gates(
        "pre",
        {
            "legacy_singleton_uncovered": 1,
            "active_accounts_missing_token": 2,
            "inflight_unencrypted_secret_rows": 1,
        },
    )
    assert ok is False and len(failures) == 3

    ok, failures = mod.evaluate_gates(
        "post",
        {
            "dropped_tables_remaining": 0,
            "dropped_identity_columns_remaining": 0,
            "weixin_identities": 0,
            "weixin_bind_codes": 0,
            "inbound_scrub_eligible_remaining": 0,
        },
    )
    assert ok is True and failures == []

    ok, failures = mod.evaluate_gates(
        "post",
        {
            "dropped_tables_remaining": 1,
            "dropped_identity_columns_remaining": 0,
            "weixin_identities": 0,
            "weixin_bind_codes": 2,
            "inbound_scrub_eligible_remaining": 1,
        },
    )
    assert ok is False and len(failures) == 3


def test_d082_readonly_check_script_connection_failure_hides_dsn() -> None:
    """CLI reports a fixed message + exception type on connect errors without echoing DSN/secrets."""
    env = {**os.environ, "PYTHON_DOTENV_DISABLED": "1"}
    proc = subprocess.run(
        [
            sys.executable,
            str(CHECK_SCRIPT),
            "--phase",
            "pre",
            "--dsn",
            "host=127.0.0.1 password=secret_tok_987 unquoted_secret_frag",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert proc.stdout == ""
    assert "database connection failed (ProgrammingError)" in proc.stderr
    assert "secret_tok_987" not in proc.stderr
    assert "unquoted_secret_frag" not in proc.stderr
    assert "127.0.0.1" not in proc.stderr
