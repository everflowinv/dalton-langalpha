"""Unit tests for Firecrawl key pool resolution, env lock, and agent_config.core.yaml (§2.2, §2.3)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from src.dalton.deployment_credentials import catalog as dc_catalog
from src.dalton.deployment_credentials import snapshot as dc_snapshot
from src.server.services.setup_settings import environment as setup_env
from src.tools.web.providers import firecrawl as fc_mod

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _clean_firecrawl_state(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in list(fc_mod.os.environ):
        if dc_catalog.is_firecrawl_pool_key(k):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(setup_env, "_at_start", {})
    monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 2)
    dc_snapshot.reset_active_snapshot_for_test()
    yield
    dc_snapshot.reset_active_snapshot_for_test()


def test_blank_env_placeholder_does_not_lock_and_falls_back_to_saved_db_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(setup_env, "_at_start", {"FIRECRAWL_API_KEY": "   ", "FIRECRAWL_API_KEY_2": ""})
    dc_snapshot.set_active_snapshot(
        dc_snapshot.build_snapshot(
            1,
            {
                "FIRECRAWL_API_KEY": "fc-db-primary-0001",
                "FIRECRAWL_API_KEY_2": "fc-db-backup-0002",
            },
        )
    )
    pool = dc_snapshot.resolve_firecrawl_key_pool()
    assert pool.source == "saved"
    assert pool.readonly is False
    assert pool.warning is None
    assert pool.keys == ("fc-db-primary-0001", "fc-db-backup-0002")
    assert fc_mod.load_firecrawl_api_keys() == ["fc-db-primary-0001", "fc-db-backup-0002"]


def test_env_pool_locks_whole_pool_and_preserves_more_than_16_contiguous_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_map = {"FIRECRAWL_API_KEY": "fc-env-slot-01"}
    for idx in range(2, 19):
        env_map[f"FIRECRAWL_API_KEY_{idx}"] = f"fc-env-slot-{idx:02d}"
    monkeypatch.setattr(setup_env, "_at_start", env_map)
    dc_snapshot.set_active_snapshot(
        dc_snapshot.build_snapshot(2, {"FIRECRAWL_API_KEY": "fc-db-shadowed-0001"})
    )

    pool = dc_snapshot.resolve_firecrawl_key_pool()
    assert pool.source == "env"
    assert pool.readonly is True
    assert pool.env_exceeds_web_limit is True
    assert len(pool.keys) == 18
    assert pool.keys[0] == "fc-env-slot-01"
    assert pool.keys[17] == "fc-env-slot-18"
    assert fc_mod.load_firecrawl_api_keys() == list(pool.keys)


def test_env_backup_without_primary_locks_pool_with_warning_and_returns_empty_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        setup_env,
        "_at_start",
        {"FIRECRAWL_API_KEY": "", "FIRECRAWL_API_KEY_2": "fc-env-orphan-0002"},
    )
    dc_snapshot.set_active_snapshot(
        dc_snapshot.build_snapshot(3, {"FIRECRAWL_API_KEY": "fc-db-ignored-0003"})
    )

    pool = dc_snapshot.resolve_firecrawl_key_pool()
    assert pool.source == "env"
    assert pool.readonly is True
    assert pool.warning == "env_backup_without_primary"
    assert pool.keys == ()
    assert fc_mod.load_firecrawl_api_keys() == []


def test_agent_config_core_yaml_fetch_chain_includes_firecrawl() -> None:
    parsed = yaml.safe_load((REPO_ROOT / "agent_config.core.yaml").read_text(encoding="utf-8"))
    assert parsed["fetch_chain"] == ["inhouse", "firecrawl"]


def test_non_dalton_reads_upstream_exported_runtime_env_including_firecrawl_backups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Dalton is disabled, upstream wizard exports to os.environ and .env Firecrawl backups both work."""
    monkeypatch.setenv("DALTON_ENABLED", "false")
    # Simulate upstream setup_settings.take_snapshot() initialized _at_start with empty keys
    # while upstream wizard later exported FMP_API_KEY + FIRECRAWL_API_KEY to os.environ
    # alongside .env backup slots FIRECRAWL_API_KEY_2/3.
    monkeypatch.setattr(setup_env, "_at_start", {})
    monkeypatch.setenv("FMP_API_KEY", "fmp-upstream-wizard-0001")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-upstream-wizard-0001")
    monkeypatch.setenv("FIRECRAWL_API_KEY_2", "fc-env-backup-0002")
    monkeypatch.setenv("FIRECRAWL_API_KEY_3", "fc-env-backup-0003")
    monkeypatch.setenv("PLUGIN_MARKETPLACE_URL", "https://github.com/acme/upstream-catalog")

    assert dc_snapshot.resolve_fmp_api_key() == "fmp-upstream-wizard-0001"
    pool = dc_snapshot.resolve_firecrawl_key_pool()
    assert pool.source == "env"
    assert pool.keys == (
        "fc-upstream-wizard-0001",
        "fc-env-backup-0002",
        "fc-env-backup-0003",
    )
    assert fc_mod.load_firecrawl_api_keys() == [
        "fc-upstream-wizard-0001",
        "fc-env-backup-0002",
        "fc-env-backup-0003",
    ]
    mp = dc_snapshot.get_marketplace_credentials()
    assert mp.url == "https://github.com/acme/upstream-catalog"


def test_dalton_enabled_reads_snapshot_and_collects_firecrawl_env_backups_at_boot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Dalton is enabled, startup snapshot collects Firecrawl backups and ignores later os.environ drift."""
    monkeypatch.setenv("DALTON_ENABLED", "true")
    monkeypatch.setattr(setup_env, "_at_start", None)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-boot-primary-0001")
    monkeypatch.setenv("FIRECRAWL_API_KEY_2", "fc-boot-backup-0002")
    monkeypatch.setenv("FMP_API_KEY", "fmp-boot-0001")

    setup_env.take_snapshot()
    # Mutate os.environ after snapshot: Dalton path must stick to frozen _at_start / committed snapshot.
    monkeypatch.setenv("FIRECRAWL_API_KEY_2", "fc-runtime-drift-9999")
    monkeypatch.setenv("FMP_API_KEY", "fmp-runtime-drift-9999")

    assert dc_snapshot.resolve_fmp_api_key() == "fmp-boot-0001"
    pool = dc_snapshot.resolve_firecrawl_key_pool()
    assert pool.source == "env"
    assert pool.keys == ("fc-boot-primary-0001", "fc-boot-backup-0002")
