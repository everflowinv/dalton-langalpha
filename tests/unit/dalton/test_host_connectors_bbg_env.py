"""Regression test: DALTON_BBG_CSV_PATH is whitelisted in host_connectors.EXTRA_HOST_ENV_KEYS."""

from __future__ import annotations

from pathlib import Path
import sys

from src.dalton.research_host.__main__ import load_shared_and_host_env

REPO_ROOT = Path(__file__).resolve().parents[3]
RESEARCH_RUNTIME_DIR = REPO_ROOT / "scripts" / "dalton" / "research_runtime"


def test_host_connectors_env_whitelist_includes_dalton_bbg_csv_path(
    tmp_path: Path,
) -> None:
    if str(RESEARCH_RUNTIME_DIR) not in sys.path:
        sys.path.insert(0, str(RESEARCH_RUNTIME_DIR))
    import host_connectors

    assert "DALTON_BBG_CSV_PATH" in host_connectors.EXTRA_HOST_ENV_KEYS

    custom_csv = tmp_path / "bbg_data_latest.csv"
    host_env_file = tmp_path / "research-host.env"
    host_env_file.write_text(
        f"DALTON_RESEARCH_HOST_EXTRA_MODULES=host_connectors\n"
        f"DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH={RESEARCH_RUNTIME_DIR}\n"
        f"DALTON_BBG_CSV_PATH={custom_csv}\n",
        encoding="utf-8",
    )

    target_env: dict[str, str] = {}
    load_shared_and_host_env(env_file=str(host_env_file), environ=target_env)
    assert target_env.get("DALTON_BBG_CSV_PATH") == str(custom_csv)
