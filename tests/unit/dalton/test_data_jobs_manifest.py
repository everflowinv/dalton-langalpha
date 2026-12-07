"""Regression test for data_jobs manifest secret declarations on channel-gateway tasks."""

from __future__ import annotations

from src.dalton.data_jobs.manifest import load_data_task_manifest
from src.dalton.data_jobs.runner_wrapper import resolve_task_payload_source


def test_data_jobs_manifest_outbox_feishu_tasks_omit_unused_feishu_vault_secrets() -> None:
    """softbank-nav-monitor (T52) and tsmc-adr-premium (T54) stage cards to outbox for the
    channel gateway (DALTON_NO_DIRECT_SEND=1) and do not read FEISHU_APP_ID / FEISHU_APP_SECRET."""
    manifest = load_data_task_manifest()
    by_key = manifest.by_job_key()

    for job_key in ("softbank-nav-monitor", "tsmc-adr-premium"):
        entry = by_key[job_key]
        assert entry.runner == "container"
        assert resolve_task_payload_source(job_key) == "outbox_file"
        assert entry.secret_names == []
