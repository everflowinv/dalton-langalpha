"""The data-task manifest is read from the deployment's plugin when present, else Core's empty one."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from src.dalton.data_jobs import manifest as manifest_mod

REPO_ROOT = Path(__file__).resolve().parents[3]
DEPLOYMENT_MANIFEST = REPO_ROOT / "plugins" / "dalton_data" / "data_jobs" / "manifest.yaml"


@pytest.fixture(autouse=True)
def _fresh_manifest_cache():
    manifest_mod.load_data_task_manifest.cache_clear()
    yield
    manifest_mod.load_data_task_manifest.cache_clear()


def test_deployment_manifest_loads_every_task_when_present() -> None:
    assert manifest_mod.DEPLOYMENT_MANIFEST_PATH == DEPLOYMENT_MANIFEST
    assert manifest_mod.default_manifest_path() == DEPLOYMENT_MANIFEST
    raw_tasks = yaml.safe_load(DEPLOYMENT_MANIFEST.read_text(encoding="utf-8"))["tasks"]

    tasks = manifest_mod.load_data_task_manifest().tasks

    assert len(raw_tasks) > 0
    assert len(tasks) == len(raw_tasks)
    assert [t.job_key for t in tasks] == [str(t["job_key"]) for t in raw_tasks]


def test_core_manifest_is_empty_when_deployment_manifest_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manifest_mod, "DEPLOYMENT_MANIFEST_PATH", tmp_path / "absent" / "manifest.yaml")

    assert manifest_mod.default_manifest_path() == manifest_mod.CORE_MANIFEST_PATH
    assert manifest_mod.load_data_task_manifest().tasks == []
    assert manifest_mod.final_failure_alert_enabled("any-job") is False
