"""Monitor panels, message builders and targets that moved from Core's per-task tables into the
task manifest (``monitor_panels``, ``message_builder``, ``message_target``,
``monitor_failure_state_dir``).

``EXPECTED_PANELS`` and ``EXPECTED_MESSAGES`` were recorded from the old Core tables
(``data_job_registry.MONITOR_DATA_JOB_REGISTRY`` literals and ``batch3_messages`` name
branches) before they were removed; the manifest must give the same answer. The manifest is
read by file presence, not by profile, so this holds under both profiles.
"""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

import pytest

from src.dalton.data_jobs.batch3_messages import (
    MESSAGE_BUILDERS,
    SUPPRESS_OUTBOX,
    adjust_batch3_payload,
    fde_weekly_failure_text,
)
from src.dalton.data_jobs.manifest import (
    CORE_MANIFEST_PATH,
    MessageBuilderName,
    load_data_task_manifest,
)
from src.dalton.monitors import data_job_registry
from src.dalton.monitors import service as monitor_service

_SHARED = "research-outputs/sentiment-dashboard/panels/_shared"
_PM_STATUS = "state/monitor-feeds/pm_cockpit/status.json"

# (job_key, slug, title, category, visibility, rel_dir, entry_file, data_keys, sort_order,
#  shared_rel_dir, approved_by_admin_user_id, dependencies_only, status_rel_path,
#  required_status_sources, source_health_check)
EXPECTED_PANELS = [
    ("monitor-live-demo", "live-demo", "实时数据监控示例", "overview", "company", "research-outputs/monitor-demo", "index.html", ("metrics",), None, None, None, False, None, (), None),
    ("sentiment-dashboard-refresh", "market-overview", "市场情绪总览", "overview", "company", "research-outputs/sentiment-dashboard/panels/market-overview", "index.html", (), 10, _SHARED, None, False, None, (), None),
    ("sentiment-dashboard-refresh", "us-market", "美股市场情绪与监控", "us", "company", "research-outputs/sentiment-dashboard/panels/us-market", "index.html", (), 20, _SHARED, None, False, None, (), None),
    ("sentiment-dashboard-refresh", "cn-market", "A股情绪、资金流与拥挤度", "cn", "company", "research-outputs/sentiment-dashboard/panels/cn-market", "index.html", (), 30, _SHARED, None, False, None, (), None),
    ("sentiment-dashboard-refresh", "hk-market", "港股AH溢价与板块强弱", "hk", "company", "research-outputs/sentiment-dashboard/panels/hk-market", "index.html", (), 40, _SHARED, None, False, None, (), None),
    ("sentiment-dashboard-refresh", "asia-leverage", "日韩台融资杠杆", "asia", "company", "research-outputs/sentiment-dashboard/panels/asia-leverage", "index.html", (), 50, _SHARED, None, False, None, (), None),
    ("sentiment-dashboard-refresh", "stocks", "美股与中国个股监控", "stocks", "company", "research-outputs/sentiment-dashboard/panels/stocks", "index.html", (), 60, _SHARED, None, False, None, (), None),
    ("richard-relative-dashboard-refresh", "relative-strength", "相对强弱看板（中概 / 美股金融 / ETF）", "stocks", "company", "research-outputs/kweb-dashboard", "index.html", (), 65, None, None, True, None, (), None),
    ("pm-market-state", "pm-market-state", "市场状态与板块强弱", "us", "company", "research-outputs/pm-market-state/pm-market-state", "index.html", (), 25, None, None, False, _PM_STATUS, ("us",), None),
    ("pm-market-state", "cn-sector-rotation", "A股申万行业强弱与估值", "cn", "company", "research-outputs/pm-market-state/cn-sector-rotation", "index.html", (), 35, None, None, False, _PM_STATUS, ("cn", "cn_valuation"), None),
    ("cn-intraday", "cn-intraday", "A股盘中监测", "cn", "company", "research-outputs/cn-intraday", "index.html", ("snapshot",), 32, None, None, False, None, (), None),
    ("hk-momentum", "hk-momentum", "港股动量指数", "hk", "company", "research-outputs/hk-momentum", "index.html", ("intraday",), 45, None, None, False, None, (), None),
]  # fmt: skip

_TARGETS = {
    "DALTON_DATA_TASK_DISCORD_DEV_CHANNEL": "channel:1",
    "DALTON_DATA_TASK_DISCORD_SEMI_BOTTOM_CHANNEL": "channel:2",
    "DALTON_DATA_TASK_DISCORD_DM_TARGET": "user:3",
    "DALTON_DATA_TASK_FEISHU_A_SHARE_DM_TARGET": "user:ou_x",
}
_FAIL_TEXT = fde_weekly_failure_text("2026-11-10", "boom\n")

# job_key: (channel, target, route_target or None, notify_on_failure for plain text,
#           NO_REPLY suppressed, failure sentence sets notify_on_failure)
EXPECTED_MESSAGES = {
    "fde-hiring-weekly-report": ("discord", "channel:1", None, False, False, True),
    "semi-bottom-checklist-1030et": ("discord", "channel:2", None, False, True, False),
    "e-watch-intraday": ("discord", "user:3", "discord:user:3", True, True, True),
    "a-share-bottom-volume-watch": ("feishu", "user:ou_x", "feishu:user:ou_x", True, True, True),
}


def test_monitor_panels_match_old_registry() -> None:
    got = [
        tuple(
            tuple(v) if isinstance(v, tuple) else v
            for v in dataclasses.astuple(binding)
        )
        for job_key in data_job_registry.MONITOR_DATA_JOB_REGISTRY
        for binding in data_job_registry.get_registered_monitor_bindings(job_key)
    ]
    assert got == EXPECTED_PANELS


def test_message_builders_declared_for_the_same_tasks() -> None:
    declared = {
        t.job_key: t.message_builder for t in load_data_task_manifest().tasks if t.message_builder
    }
    assert declared == {
        "semi-rescue-alert-am": "semi_rescue",
        "semi-rescue-alert-pm": "semi_rescue",
        "semi-bottom-checklist-1030et": "plain_text",
        "fde-hiring-weekly-report": "fde_weekly",
        "e-watch-intraday": "announce_stdout",
        "a-share-bottom-volume-watch": "announce_stdout",
    }
    assert set(MESSAGE_BUILDERS) == set(MessageBuilderName.__args__)


@pytest.mark.parametrize("job_key", sorted(EXPECTED_MESSAGES))
def test_messages_and_targets_match_old_branches(
    job_key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in _TARGETS.items():
        monkeypatch.setenv(key, value)
    channel, target, route, notify_plain, suppress_no_reply, notify_fail = EXPECTED_MESSAGES[job_key]

    def run(text: str):
        return adjust_batch3_payload(
            job_key=job_key, payload={"x": 1}, stdout_text=text, workspace_dir=tmp_path
        )

    expected = {
        "x": 1,
        "job_key": job_key,
        "format": "text",
        "channel": channel,
        "target": target,
        "text": "hello\n",
        "feishu_message": "hello\n",
        "preserve_exact_text": True,
    }
    if route:
        expected["route_target"] = route
    if notify_plain:
        expected["notify_on_failure"] = True
    assert run("hello\n") == expected
    assert run("") is SUPPRESS_OUTBOX
    no_reply = run("NO_REPLY\n")
    if suppress_no_reply:
        assert no_reply is SUPPRESS_OUTBOX
    else:
        assert isinstance(no_reply, dict) and no_reply["text"] == "NO_REPLY\n"
    failed = run(_FAIL_TEXT)
    assert isinstance(failed, dict)
    assert failed.get("notify_on_failure", False) is notify_fail


def test_task_codes_resolve_like_job_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in _TARGETS.items():
        monkeypatch.setenv(key, value)
    for code, job_key in (("T2", "e-watch-intraday"), ("T38", "a-share-bottom-volume-watch")):
        out = adjust_batch3_payload(job_key=code, payload=None, stdout_text="hi\n")
        assert isinstance(out, dict) and out["job_key"] == job_key


def test_task_without_builder_keeps_payload() -> None:
    assert adjust_batch3_payload(job_key="ai-chain-daily", payload={"x": 1}, stdout_text="hi") is None
    assert adjust_batch3_payload(job_key="not-a-task", payload={"x": 1}, stdout_text="hi") is None


def test_failure_detail_reads_declared_state_dir(tmp_path: Path) -> None:
    state = tmp_path / "state" / "monitor-feeds" / "hk_momentum"
    state.mkdir(parents=True)
    (state / "index_meta.json").write_text('{"failure_summary": "成分缺价"}', encoding="utf-8")
    msg = monitor_service._enrich_monitor_publish_failure_message(
        job_key="hk-momentum", terminal_status="failed", failure_reason="exit_code_1", data_root=tmp_path
    )
    assert msg == "成分缺价"
    other = monitor_service._enrich_monitor_publish_failure_message(
        job_key="cn-intraday", terminal_status="failed", failure_reason="exit_code_1", data_root=tmp_path
    )
    assert other == "exit_code_1"


def test_core_manifest_declares_nothing() -> None:
    assert load_data_task_manifest(CORE_MANIFEST_PATH).tasks == []


_BAD_PANEL_MANIFEST = """
tasks:
  - task_code: "T1"
    job_key: "job-a"
    title: "a"
    batch_no: 1
    cron: "0 1 * * *"
    timezone: "UTC"
    command: "true"
    command_argv: ["true"]
    monitor_panels:
      - slug: "panel-a"
        title: "A"
        category: "not-a-category"
        rel_dir: "research-outputs/a"
"""


@pytest.mark.parametrize("text", [_BAD_PANEL_MANIFEST, "tasks: [unclosed\n"])
def test_bad_manifest_keeps_core_panels_and_module_importable(
    text: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util

    from src.dalton.data_jobs import manifest as manifest_mod

    bad = tmp_path / "manifest.yaml"
    bad.write_text(text, encoding="utf-8")
    monkeypatch.setattr(manifest_mod, "DEPLOYMENT_MANIFEST_PATH", bad)
    manifest_mod.load_data_task_manifest.cache_clear()
    try:
        spec = importlib.util.spec_from_file_location(
            "_data_job_registry_bad_manifest", data_job_registry.__file__
        )
        assert spec is not None and spec.loader is not None
        fresh = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, fresh)  # dataclasses look the module up
        spec.loader.exec_module(fresh)
    finally:
        manifest_mod.load_data_task_manifest.cache_clear()
    assert list(fresh.MONITOR_DATA_JOB_REGISTRY) == ["monitor-live-demo"]
