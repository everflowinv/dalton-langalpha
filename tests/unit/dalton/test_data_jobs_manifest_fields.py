"""Manifest fields that replaced Core's per-task-name tables (payload source, text attachments,
evaluator, host command).

``EXPECTED`` was computed from the old name tables (``runner_wrapper.TASK_NOTIFY_PAYLOAD_SOURCES``,
``notification_payloads._TEXT_ARTIFACT_SUFFIXES_BY_JOB``, ``evaluators.EVALUATOR_REGISTRY`` keyed by
job key, ``scheduler._BBG_HOST_JOB_KEYS``) before they were removed; the manifest must give the same
answer for every task. A task code now resolves like its job key (the old code aliases covered only
some tasks, e.g. ``T1`` fell through to ``outbox_file``).
"""

from __future__ import annotations

from pydantic import ValidationError
import pytest

from src.dalton.data_jobs.evaluators import EVALUATOR_REGISTRY, get_evaluator
from src.dalton.data_jobs.manifest import (
    DataTaskManifestEntry,
    OutboxContractDecl,
    load_data_task_manifest,
)
from src.dalton.data_jobs.notification_payloads import _text_artifact_suffixes
from src.dalton.data_jobs.runner_wrapper import resolve_task_payload_source

# job_key: (payload_source, text attachment suffixes, evaluator function name, bridge-picked host command)
EXPECTED: dict[str, tuple[str, tuple[str, ...], str | None, bool]] = {
    "bbg-data-pull-asia": ("none", (), "evaluate_t1_t29_bbg_data_pull", True),
    "cn-leverage-daily": ("none", (), "evaluate_t5_cn_leverage_daily", False),
    "jp-leverage-daily": ("none", (), None, False),
    "kr-leverage-daily": ("none", (), None, False),
    "index-crowding-html-daily": ("none", (), None, False),
    "sentiment-dashboard-digest": ("outbox_file", (), None, False),
    "megacap-relative-signal-monitor": ("stdout_json", (), "evaluate_t18_megacap_relative_signal_monitor", False),
    "us-bottom-monitor": ("stdout_json", (), None, False),
    "us-top-monitor": ("stdout_json", (), None, False),
    "sentiment-dashboard-refresh": ("none", (), "evaluate_sentiment_dashboard_refresh", False),
    "us-topbottom-dm-v23": ("outbox_file", (), None, False),
    "asia-leverage-crossview-daily": ("stdout_markdown", (), None, False),
    "tw-leverage-daily": ("none", (), None, False),
    "bbg-data-pull-us": ("none", (), "evaluate_t1_t29_bbg_data_pull", True),
    "quantum-ew-monitor": ("stdout_text", (), None, False),
    "ah-premium-am": ("stdout_json", (), None, False),
    "ah-premium-pm": ("stdout_json", (), None, False),
    "softbank-nav-monitor": ("outbox_file", (), None, False),
    "tsmc-adr-premium": ("outbox_file", (), None, False),
    "us-etf-monthly-flows": ("outbox_file", (), None, False),
    "vol-surface-daily-snapshot": ("none", (), None, False),
    "gs-pb-weekly-rundown": ("none", (), None, False),
    "fde-hiring-snapshot-daily": ("none", (), None, False),
    "fde-hiring-weekly-report": ("stdout_text", (), None, False),
    "semi-rescue-alert-am": ("stdout_json", (), None, False),
    "semi-rescue-alert-pm": ("stdout_json", (), None, False),
    "semi-bottom-checklist-1030et": ("stdout_text", (), None, False),
    "e-watch-daily": ("outbox_file", (".txt",), None, False),
    "e-watch-intraday": ("stdout_text", (), None, False),
    "pt-watchlist-asia": ("outbox_file", (), None, False),
    "pt-watchlist-us": ("outbox_file", (), None, False),
    "china-2c-hk-monitor": ("outbox_file", (), None, False),
    "china-2c-us-monitor": ("outbox_file", (), None, False),
    "a-share-bottom-volume-watch": ("stdout_text", (), None, False),
    "richard-relative-dashboard-refresh": ("none", (), None, False),
    "podcast-weekly-pipeline": ("none", (), None, False),
    "weekly-token-usage": ("outbox_file", (), None, False),
    "pm-market-state": ("none", (), None, False),
    "cn-intraday": ("none", (), None, False),
    "hk-momentum": ("none", (), None, False),
    "model-availability-watch": ("none", (), None, False),
}


def test_manifest_fields_match_the_removed_name_tables() -> None:
    tasks = load_data_task_manifest().tasks
    assert len(tasks) == 41
    assert {t.job_key for t in tasks} == set(EXPECTED)
    for task in tasks:
        payload_source, suffixes, evaluator_fn, bridge_command = EXPECTED[task.job_key]
        for key in (task.job_key, task.task_code):
            assert resolve_task_payload_source(key) == payload_source, key
            assert _text_artifact_suffixes(key) == frozenset(suffixes), key
            evaluator = get_evaluator(key)
            assert (evaluator.__name__ if evaluator else None) == evaluator_fn, key
        assert (task.host_command == "bridge") is bridge_command, task.job_key


def test_unlisted_job_gets_the_defaults() -> None:
    assert resolve_task_payload_source("not-a-task") == "outbox_file"
    assert _text_artifact_suffixes("not-a-task") == frozenset()
    assert get_evaluator("not-a-task") is None


def test_every_evaluator_name_is_registered() -> None:
    named = {t.evaluator for t in load_data_task_manifest().tasks if t.evaluator}
    assert named <= set(EVALUATOR_REGISTRY)


_MINIMAL_ENTRY = {
    "task_code": "T999",
    "job_key": "sample-task",
    "title": "sample",
    "batch_no": 1,
    "cron": "0 1 * * *",
    "timezone": "UTC",
    "command": "true",
    "command_argv": ["true"],
}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("payload_source", "stdout_html"),
        ("text_attachments", [".pdf"]),
        ("host_command", "ssh"),
        ("outbox_contract", {"format": "plain_text"}),
    ],
)
def test_unknown_field_values_are_manifest_errors(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        DataTaskManifestEntry.model_validate({**_MINIMAL_ENTRY, field: value})


def test_field_defaults() -> None:
    entry = DataTaskManifestEntry.model_validate(_MINIMAL_ENTRY)
    assert entry.payload_source == "outbox_file"
    assert entry.text_attachments == []
    assert entry.evaluator is None
    assert entry.host_command == "manifest"
    assert entry.outbox_contract is None


def test_manifest_outbox_contract_declarations() -> None:
    by_key = load_data_task_manifest().by_job_key()
    assert by_key["us-topbottom-dm-v23"].outbox_contract == OutboxContractDecl(
        format="items",
        item_count=2,
        items_need_text_and_media=True,
    )
    assert by_key[
        "asia-leverage-crossview-daily"
    ].outbox_contract == OutboxContractDecl(
        format="feishu_cards",
    )
