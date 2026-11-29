"""Tests for Dalton backward-compatible handling of renamed env settings in src/config/env.py."""

import json
import logging
import os
import subprocess
import sys

import pytest

from src.config.env import (
    BLANK_IS_A_VALUE,
    RENAMED_SETTINGS,
    RenamedSettingError,
    _compat_renamed,
    _refuse_renamed,
)

TEST_RENAMED = {
    "GINLIX_DATA_TEST_VAR": "LANGALPHA_DATA_TEST_VAR",
    "GINLIX_LOOPBACK_A": "SERVER_LOOPBACK_TEST_URL",
    "GINLIX_LOOPBACK_B": "SERVER_LOOPBACK_TEST_URL",
}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    all_keys = (
        *TEST_RENAMED.keys(),
        *TEST_RENAMED.values(),
        *RENAMED_SETTINGS.keys(),
        *RENAMED_SETTINGS.values(),
    )
    for key in all_keys:
        monkeypatch.delenv(key, raising=False)
    yield
    # Ensure keys written dynamically into os.environ during _compat_renamed are restored.
    for key in all_keys:
        monkeypatch.delenv(key, raising=False)


def test_former_name_only_maps_to_new_name_and_warns_keys_only(monkeypatch, caplog):
    secret_val = "http://user:s3cr3t-token@data.internal:8080"
    monkeypatch.setenv("GINLIX_DATA_TEST_VAR", secret_val)

    with caplog.at_level(logging.WARNING, logger="src.config.env"):
        _compat_renamed(TEST_RENAMED, frozenset())

    assert os.environ["LANGALPHA_DATA_TEST_VAR"] == secret_val
    assert len(caplog.records) == 1
    msg = caplog.records[0].getMessage()
    assert "GINLIX_DATA_TEST_VAR" in msg
    assert "LANGALPHA_DATA_TEST_VAR" in msg
    assert secret_val not in msg
    assert "s3cr3t-token" not in msg


def test_former_and_new_same_value_warns_keys_only_and_continues(monkeypatch, caplog):
    secret_val = "http://backend-secret:8000"
    monkeypatch.setenv("GINLIX_DATA_TEST_VAR", f" {secret_val} ")
    monkeypatch.setenv("LANGALPHA_DATA_TEST_VAR", secret_val)

    with caplog.at_level(logging.WARNING, logger="src.config.env"):
        _compat_renamed(TEST_RENAMED, frozenset())

    assert os.environ["LANGALPHA_DATA_TEST_VAR"] == secret_val
    assert len(caplog.records) == 1
    msg = caplog.records[0].getMessage()
    assert "GINLIX_DATA_TEST_VAR" in msg
    assert "LANGALPHA_DATA_TEST_VAR" in msg
    assert secret_val not in msg


def test_former_and_new_different_values_raises_without_leaking_values(monkeypatch):
    old_val = "http://old-secret-host:8000"
    new_val = "http://new-secret-host:9000"
    monkeypatch.setenv("GINLIX_DATA_TEST_VAR", old_val)
    monkeypatch.setenv("LANGALPHA_DATA_TEST_VAR", new_val)

    with pytest.raises(RenamedSettingError) as exc_info:
        _compat_renamed(TEST_RENAMED, frozenset())

    err = str(exc_info.value)
    assert "GINLIX_DATA_TEST_VAR" in err
    assert "LANGALPHA_DATA_TEST_VAR" in err
    assert "两个名字的值不一致，请删掉旧名那一行" in err
    assert old_val not in err
    assert new_val not in err


def test_multiple_former_names_same_target_conflict_raises(monkeypatch):
    val_a = "http://127.0.0.1:8001"
    val_b = "http://127.0.0.1:8002"
    monkeypatch.setenv("GINLIX_LOOPBACK_A", val_a)
    monkeypatch.setenv("GINLIX_LOOPBACK_B", val_b)

    with pytest.raises(RenamedSettingError) as exc_info:
        _compat_renamed(TEST_RENAMED, frozenset())

    err = str(exc_info.value)
    assert "GINLIX_LOOPBACK_B" in err
    assert "SERVER_LOOPBACK_TEST_URL" in err
    assert "两个名字的值不一致，请删掉旧名那一行" in err
    assert val_a not in err
    assert val_b not in err


def test_blank_is_a_value_maps_empty_string_and_checks_conflicts(monkeypatch, caplog):
    # Case 1: Only former name set to meaningful empty string -> maps "" to new name, warns keys only
    monkeypatch.setenv("GINLIX_DATA_SEC_ENABLED", "")
    with caplog.at_level(logging.WARNING, logger="src.config.env"):
        _compat_renamed(RENAMED_SETTINGS, BLANK_IS_A_VALUE)

    assert "LANGALPHA_DATA_SEC_ENABLED" in os.environ
    assert os.environ["LANGALPHA_DATA_SEC_ENABLED"] == ""
    assert len(caplog.records) == 1
    msg = caplog.records[0].getMessage()
    assert "GINLIX_DATA_SEC_ENABLED" in msg
    assert "LANGALPHA_DATA_SEC_ENABLED" in msg

    # Case 2: Both former and new set to empty string -> warns and continues
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="src.config.env"):
        _compat_renamed(RENAMED_SETTINGS, BLANK_IS_A_VALUE)
    assert len(caplog.records) == 1
    assert "GINLIX_DATA_SEC_ENABLED" in caplog.records[0].getMessage()
    assert "LANGALPHA_DATA_SEC_ENABLED" in caplog.records[0].getMessage()

    # Case 3: Former is empty string, new is "true" -> raises conflict
    monkeypatch.setenv("LANGALPHA_DATA_SEC_ENABLED", "true")
    with pytest.raises(RenamedSettingError) as exc_info:
        _compat_renamed(RENAMED_SETTINGS, BLANK_IS_A_VALUE)
    err = str(exc_info.value)
    assert "GINLIX_DATA_SEC_ENABLED" in err
    assert "LANGALPHA_DATA_SEC_ENABLED" in err
    assert "两个名字的值不一致，请删掉旧名那一行" in err
    assert "true" not in err

    # Case 4: Former is "false", new is empty string -> raises conflict
    monkeypatch.setenv("GINLIX_DATA_SEC_ENABLED", "false")
    monkeypatch.setenv("LANGALPHA_DATA_SEC_ENABLED", "")
    with pytest.raises(RenamedSettingError) as exc_info2:
        _compat_renamed(RENAMED_SETTINGS, BLANK_IS_A_VALUE)
    err2 = str(exc_info2.value)
    assert "GINLIX_DATA_SEC_ENABLED" in err2
    assert "LANGALPHA_DATA_SEC_ENABLED" in err2
    assert "两个名字的值不一致，请删掉旧名那一行" in err2
    assert "false" not in err2


def test_fresh_import_reads_legacy_sandbox_url_and_blank_sec_flag():
    """End-to-end import check in a fresh Python process: legacy EGRESS_RELAY_BASE_URL
    and blank GINLIX_DATA_SEC_ENABLED are mapped at import time so module constants
    receive their values without failing boot, and deprecation logs contain key names only.
    """
    secret_url = "http://legacy-backend-secret:8000"
    child_env = {
        k: v
        for k, v in os.environ.items()
        if k not in RENAMED_SETTINGS and k not in set(RENAMED_SETTINGS.values())
    }
    child_env["EGRESS_RELAY_BASE_URL"] = secret_url
    child_env["GINLIX_DATA_SEC_ENABLED"] = ""

    code = (
        "import json, logging\n"
        "records = []\n"
        "class _H(logging.Handler):\n"
        "    def emit(self, r): records.append(r.getMessage())\n"
        "lg = logging.getLogger('src.config.env')\n"
        "lg.setLevel(logging.WARNING)\n"
        "lg.addHandler(_H())\n"
        "import src.config.env as e\n"
        "print(json.dumps({\n"
        "    'sandbox_url': e.SERVER_SANDBOX_URL,\n"
        "    'sec_enabled': e.LANGALPHA_DATA_SEC_ENABLED,\n"
        "    'logs': records,\n"
        "}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["sandbox_url"] == secret_url
    assert payload["sec_enabled"] is False
    combined_logs = "\n".join(payload["logs"])
    assert "EGRESS_RELAY_BASE_URL" in combined_logs
    assert "SERVER_SANDBOX_URL" in combined_logs
    assert "GINLIX_DATA_SEC_ENABLED" in combined_logs
    assert "LANGALPHA_DATA_SEC_ENABLED" in combined_logs
    assert secret_url not in combined_logs


def test_upstream_refuse_renamed_remains_strict(monkeypatch):
    """Upstream _refuse_renamed keeps its original strict behavior outside the Dalton hook."""
    monkeypatch.setenv("GINLIX_DATA_TEST_VAR", "http://data.example")
    with pytest.raises(RenamedSettingError, match="GINLIX_DATA_TEST_VAR was renamed to LANGALPHA_DATA_TEST_VAR"):
        _refuse_renamed(TEST_RENAMED, frozenset())


def test_core_compose_sandbox_url_falls_back_to_former_name_before_default() -> None:
    """sync15a r5: docker-compose.core.yml injects SERVER_SANDBOX_URL; with only the former
    EGRESS_RELAY_BASE_URL in .env, the injected value must be that former value (never the
    default), or the backend sees two differing values and refuses to boot."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    compose = (root / "docker-compose.core.yml").read_text(encoding="utf-8")
    assert (
        "SERVER_SANDBOX_URL: ${SERVER_SANDBOX_URL:-${EGRESS_RELAY_BASE_URL:-http://backend:8000}}"
        in compose
    )
    init_sh = (root / "scripts/standalone/init.sh").read_text(encoding="utf-8")
    guard = init_sh.index('if [[ -z "$(get_env_value "EGRESS_RELAY_BASE_URL")" ]]; then')
    default_write = init_sh.index('set_env_if_empty "SERVER_SANDBOX_URL" "http://backend:8000"')
    assert guard < default_write
