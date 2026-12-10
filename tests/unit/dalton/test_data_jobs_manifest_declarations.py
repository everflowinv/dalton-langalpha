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

from src.dalton.data_jobs import batch3_messages
from src.dalton.data_jobs.batch3_messages import (
    DELIVERY_WRITEBACKS,
    DEPLOYMENT_BUILDERS,
    MESSAGE_BUILDERS,
    SUPPRESS_OUTBOX,
    adjust_batch3_payload,
)
from src.dalton.data_jobs.manifest import (
    CORE_MANIFEST_PATH,
    DataTaskManifestEntry,
    discord_mirror_enabled,
    load_data_task_manifest,
    manifest_forwarded_env_keys,
    manifest_required_env_specs,
)
from src.dalton.data_jobs.notification_payloads import build_data_task_delivery_plan
from src.dalton.data_jobs.task_config import (
    CONTAINER_FORWARDED_DATA_TASK_ENV_KEYS,
    collect_container_data_task_env,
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
_FAIL_TEXT = DEPLOYMENT_BUILDERS.fde_weekly_failure_text("2026-11-10", "boom\n")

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
    assert set(MESSAGE_BUILDERS) == {"plain_text", "announce_stdout", "fde_weekly", "semi_rescue"}
    assert set(DELIVERY_WRITEBACKS) == {"etf_discord_mirror", "ai_chain_daily_push", "semi_rescue_alert"}
    # The two Everflow builders and writebacks come from the deployment's builders.py.
    assert {MESSAGE_BUILDERS[n].__module__ for n in ("fde_weekly", "semi_rescue")} == {DEPLOYMENT_BUILDERS.__name__}
    assert {
        fn.__module__ for kind in ("ai_chain_daily_push", "semi_rescue_alert") for fn in DELIVERY_WRITEBACKS[kind]
    } == {DEPLOYMENT_BUILDERS.__name__}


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


def test_only_the_etf_task_declares_discord_mirror() -> None:
    declared = [t.job_key for t in load_data_task_manifest().tasks if t.discord_mirror]
    assert declared == ["us-etf-monthly-flows"]
    assert discord_mirror_enabled("us-etf-monthly-flows") is True
    assert discord_mirror_enabled("ai-chain-daily") is False
    assert discord_mirror_enabled("not-a-task") is False


def test_old_etf_run_without_writeback_kind_still_plans_its_mirror(tmp_path: Path) -> None:
    """A run recorded before ``delivery_writeback.kind`` existed has only the snapshot file."""
    import json
    import uuid

    run_dir = tmp_path / "run"
    (run_dir / "writeback").mkdir(parents=True)
    (run_dir / "writeback" / "etf_mirror.json").write_text(
        json.dumps({"skipped": False, "messages": ["镜像正文"], "targets": ["discord:user:1"], "images": []}),
        encoding="utf-8",
    )
    outbox = {"text": "飞书正文"}
    run_id = str(uuid.uuid4())

    def plan(job_key: str):
        return build_data_task_delivery_plan(
            run_id=run_id,
            job_key=job_key,
            raw_outbox=outbox,
            run_artifacts_dir=run_dir,
            delivery_platform="discord",
            delivery_target="discord:user:1",
        )

    assert [item.text for item in plan("us-etf-monthly-flows").items] == ["镜像正文"]
    assert "镜像正文" not in [item.text for item in plan("ai-chain-daily").items]


# Every setting Core forwarded into task containers before the task-named ones moved to the
# manifest (``task_config.REQUIRED_EVERFLOW_KEY_SPECS`` + ``OPTIONAL_DATA_TASK_KEY_SPECS``).
_OLD_FORWARDED_ENV_KEYS = {
    "DALTON_DATA_TASK_BBG_HOST", "DALTON_BBG_HOST",
    "DALTON_DATA_TASK_BBG_CSV_REMOTE", "DALTON_BBG_CSV_REMOTE",
    "DALTON_DATA_TASK_BBG_XLSX_REMOTE", "DALTON_BBG_XLSX_REMOTE",
    "DALTON_DATA_TASK_BBG_REFRESH_CMD", "DALTON_BBG_REFRESH_CMD",
    "DALTON_DATA_TASK_FEISHU_TRACKING_CHAT_ID", "DALTON_FEISHU_TRACKING_CHAT_ID",
    "DALTON_DATA_TASK_FEISHU_SEMI_CHAT_ID", "DALTON_FEISHU_SEMI_CHAT_ID",
    "DALTON_DATA_TASK_FEISHU_ASIA_TARGET", "DALTON_FEISHU_ASIA_TARGET",
    "DALTON_DATA_TASK_FEISHU_MEGACAP_TARGET", "DALTON_MEGACAP_FEISHU_TARGET",
    "DALTON_DATA_TASK_FEISHU_SENTIMENT_CHAT_ID", "DALTON_SENTIMENT_DIGEST_CHAT_ID", "SENTIMENT_DIGEST_CHAT_ID",
    "DALTON_DATA_TASK_FEISHU_A_SHARE_DM_TARGET",
    "DALTON_DATA_TASK_DISCORD_DM_TARGET",
    "DALTON_DATA_TASK_DISCORD_DEV_CHANNEL",
    "DALTON_DATA_TASK_DISCORD_SEMI_BOTTOM_CHANNEL",
    "DALTON_SEC_USER_AGENT", "DALTON_DATA_TASK_SEC_USER_AGENT", "SEC_USER_AGENT",
    "DALTON_DATA_TASK_GS_PB_PYTHON",
    "DALTON_DATA_TASKS_CONFIG",
    "DALTON_DATA_TASK_LEGACY_WORKSPACE_PREFIX",
    "DALTON_DATA_TASK_OPENCLAW_CONFIG", "DALTON_OPENCLAW_CONFIG",
    "DALTON_DATA_TASK_CHINA_2C_UNIVERSE_DIR",
}  # fmt: skip


def test_container_forwards_the_same_settings_as_before() -> None:
    assert set(CONTAINER_FORWARDED_DATA_TASK_ENV_KEYS) | set(manifest_forwarded_env_keys()) == _OLD_FORWARDED_ENV_KEYS
    assert not any("DISCORD" in k or "FEISHU" in k or "BBG" in k for k in CONTAINER_FORWARDED_DATA_TASK_ENV_KEYS)
    source = {key: f"v-{key}" for key in _OLD_FORWARDED_ENV_KEYS}
    forwarded = collect_container_data_task_env(source)
    for key in _OLD_FORWARDED_ENV_KEYS - {"DALTON_SEC_USER_AGENT", "DALTON_DATA_TASK_SEC_USER_AGENT", "SEC_USER_AGENT"}:
        assert forwarded[key] == f"v-{key}"


@pytest.fixture
def load_batch3_with_data_jobs_dir(monkeypatch: pytest.MonkeyPatch):
    """Load a fresh ``batch3_messages`` whose deployment data-jobs folder is ``data_jobs_dir``."""
    import importlib.util

    from src.dalton.data_jobs import manifest as manifest_mod
    from src.dalton.data_jobs import task_config

    def load(data_jobs_dir: Path):
        monkeypatch.setattr(task_config, "DEPLOYMENT_DATA_JOBS_DIR", data_jobs_dir)
        monkeypatch.setattr(manifest_mod, "DEPLOYMENT_MANIFEST_PATH", data_jobs_dir / "manifest.yaml")
        manifest_mod.load_data_task_manifest.cache_clear()
        spec = importlib.util.spec_from_file_location("_batch3_messages_fresh", batch3_messages.__file__)
        assert spec is not None and spec.loader is not None
        fresh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fresh)
        return fresh

    yield load
    manifest_mod.load_data_task_manifest.cache_clear()


def _core_check(fresh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert fresh.DEPLOYMENT_BUILDERS is None
    assert set(fresh.MESSAGE_BUILDERS) == {"plain_text", "announce_stdout"}
    assert fresh.DELIVERY_WRITEBACKS == {}
    assert fresh.adjust_batch3_payload(job_key="fde-hiring-weekly-report", payload={"x": 1}, stdout_text="hi") is None
    monkeypatch.setenv("CORE_SIM_TARGET", "channel:9")
    entry = DataTaskManifestEntry.model_validate(
        {
            "task_code": "T1", "job_key": "job-a", "title": "a", "batch_no": 1, "cron": "0 1 * * *",
            "timezone": "UTC", "command": "true", "command_argv": ["true"],
            "message_builder": "plain_text", "message_target": {"channel": "discord", "env": "CORE_SIM_TARGET"},
        }
    )  # fmt: skip
    out = fresh.MESSAGE_BUILDERS["plain_text"](entry, None, "hello\n", config_workspace_dir=tmp_path)
    assert out["target"] == "channel:9" and out["text"] == "hello\n"
    with pytest.raises(ValueError, match="未知写回类型"):
        fresh.capture_delivery_writeback_snapshot(
            {"delivery_writeback": {"kind": "semi_rescue_alert", "dir": "x"}},
            workspace=tmp_path,
            run_dir=tmp_path / "run",
        )
    assert manifest_forwarded_env_keys() == ()
    assert manifest_required_env_specs() == ()
    forwarded = collect_container_data_task_env({"DALTON_DATA_TASK_BBG_HOST": "h", "DALTON_DATA_TASKS_CONFIG": "c"})
    assert "DALTON_DATA_TASK_BBG_HOST" not in forwarded and forwarded["DALTON_DATA_TASKS_CONFIG"] == "c"


def test_core_without_data_plugin_keeps_only_core_builders(
    load_batch3_with_data_jobs_dir, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fresh = load_batch3_with_data_jobs_dir(tmp_path / "no-plugin")
    _core_check(fresh, tmp_path, monkeypatch)


def test_broken_builders_file_is_logged_and_core_builders_still_work(
    load_batch3_with_data_jobs_dir, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "builders.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    fresh = load_batch3_with_data_jobs_dir(broken)
    assert any("failed to load" in r.message and "builders.py" in r.message for r in caplog.records)
    _core_check(fresh, tmp_path, monkeypatch)


@pytest.mark.asyncio
async def test_writeback_kind_without_a_handler_is_failed_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the deployment's builders.py did not load, a pending writeback stays retryable."""
    from src.dalton.data_jobs import scheduler
    from src.dalton.data_jobs.container_runner import build_path_map

    monkeypatch.delitem(DELIVERY_WRITEBACKS, "semi_rescue_alert")
    path_map = build_path_map(host_var_dir=tmp_path / "h", backend_var_dir=tmp_path / "b")
    path_map.backend_data_root.mkdir(parents=True, exist_ok=True)
    outbox = {"delivery_writeback": {"kind": "semi_rescue_alert", "dir": "x"}, "writeback_status": "pending"}
    with pytest.raises(ValueError, match="未知写回类型"):
        batch3_messages.apply_confirmed_delivery_writeback(
            outbox, path_map.backend_data_root, "dispatched", run_artifacts_dir=tmp_path / "run"
        )
    status = await scheduler._complete_confirmed_delivery_writeback(
        None,
        run_id="00000000-0000-0000-0000-000000000001",
        job_key="semi-rescue-alert-am",
        db_outbox_payload=outbox,
        path_map=path_map,
    )
    assert status == "failed"


def test_bad_manifest_does_not_block_a_feishu_text_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import uuid

    from src.dalton.data_jobs import manifest as manifest_mod

    bad = tmp_path / "manifest.yaml"
    bad.write_text("tasks: [unclosed\n", encoding="utf-8")
    monkeypatch.setattr(manifest_mod, "DEPLOYMENT_MANIFEST_PATH", bad)
    manifest_mod.load_data_task_manifest.cache_clear()
    try:
        plan = build_data_task_delivery_plan(
            run_id=str(uuid.uuid4()),
            job_key="us-etf-monthly-flows",
            raw_outbox={"text": "飞书正文"},
            run_artifacts_dir=tmp_path / "run",
            delivery_platform="feishu",
            delivery_target="feishu:chat:oc_x",
        )
    finally:
        manifest_mod.load_data_task_manifest.cache_clear()
    assert [item.text for item in plan.items] == ["飞书正文"]


# The seed preflight's required keys before they moved into the manifest
# (``EVERFLOW_REQUIRED_KEY_SPECS`` in scripts/dalton/seed_openclaw_data.sh).
_OLD_SEED_REQUIRED_KEY_SPECS = {
    ("DALTON_DATA_TASK_BBG_HOST", "DALTON_BBG_HOST"),
    ("DALTON_DATA_TASK_BBG_CSV_REMOTE", "DALTON_BBG_CSV_REMOTE"),
    ("DALTON_DATA_TASK_BBG_XLSX_REMOTE", "DALTON_BBG_XLSX_REMOTE"),
    ("DALTON_DATA_TASK_BBG_REFRESH_CMD", "DALTON_BBG_REFRESH_CMD"),
    ("DALTON_DATA_TASK_FEISHU_TRACKING_CHAT_ID", "DALTON_FEISHU_TRACKING_CHAT_ID"),
    ("DALTON_DATA_TASK_FEISHU_SEMI_CHAT_ID", "DALTON_FEISHU_SEMI_CHAT_ID"),
    ("DALTON_DATA_TASK_FEISHU_ASIA_TARGET", "DALTON_FEISHU_ASIA_TARGET"),
    ("DALTON_DATA_TASK_FEISHU_MEGACAP_TARGET", "DALTON_MEGACAP_FEISHU_TARGET"),
    ("DALTON_DATA_TASK_FEISHU_SENTIMENT_CHAT_ID", "DALTON_SENTIMENT_DIGEST_CHAT_ID", "SENTIMENT_DIGEST_CHAT_ID"),
    ("DALTON_DATA_TASK_FEISHU_A_SHARE_DM_TARGET",),
    ("DALTON_DATA_TASK_DISCORD_DM_TARGET",),
    ("DALTON_DATA_TASK_DISCORD_DEV_CHANNEL",),
    ("DALTON_DATA_TASK_DISCORD_SEMI_BOTTOM_CHANNEL",),
    ("DALTON_SEC_USER_AGENT", "DALTON_DATA_TASK_SEC_USER_AGENT", "SEC_USER_AGENT"),
    ("DALTON_DATA_TASK_GS_PB_PYTHON",),
}  # fmt: skip


def test_seed_required_keys_come_from_the_manifest() -> None:
    specs = manifest_required_env_specs()
    assert len(specs) == len(set(specs))
    assert set(specs) == _OLD_SEED_REQUIRED_KEY_SPECS
    # Forwarded but not required: the script has its own default.
    assert "DALTON_DATA_TASK_CHINA_2C_UNIVERSE_DIR" in manifest_forwarded_env_keys()
    assert not any("DALTON_DATA_TASK_CHINA_2C_UNIVERSE_DIR" in spec for spec in specs)


@pytest.fixture
def load_evaluators_with_data_jobs_dir(monkeypatch: pytest.MonkeyPatch):
    """Load a fresh ``evaluators`` whose deployment data-jobs folder is ``data_jobs_dir``."""
    import importlib.util

    from src.dalton.data_jobs import evaluators as evaluators_mod
    from src.dalton.data_jobs import task_config

    def load(data_jobs_dir: Path):
        monkeypatch.setattr(task_config, "DEPLOYMENT_DATA_JOBS_DIR", data_jobs_dir)
        spec = importlib.util.spec_from_file_location("_evaluators_fresh", evaluators_mod.__file__)
        assert spec is not None and spec.loader is not None
        fresh = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, fresh)  # dataclasses look the module up
        spec.loader.exec_module(fresh)
        return fresh

    return load


def test_bloomberg_evaluator_comes_from_the_data_plugin() -> None:
    from src.dalton.data_jobs.evaluators import DEPLOYMENT_EVALUATORS, EVALUATOR_REGISTRY

    assert DEPLOYMENT_EVALUATORS is not None
    assert EVALUATOR_REGISTRY["bbg_data_pull"].__module__ == DEPLOYMENT_EVALUATORS.__name__
    assert {t.task_code for t in load_data_task_manifest().tasks if t.exit_failure_markers} == {"T1", "T29"}


def test_core_without_data_plugin_has_only_core_evaluators(load_evaluators_with_data_jobs_dir, tmp_path: Path) -> None:
    fresh = load_evaluators_with_data_jobs_dir(tmp_path / "no-plugin")
    assert fresh.DEPLOYMENT_EVALUATORS is None
    assert set(fresh.EVALUATOR_REGISTRY) == {"cn_leverage", "megacap_relative_signal", "sentiment_dashboard"}


def test_broken_evaluators_file_is_logged_and_core_evaluators_still_work(
    load_evaluators_with_data_jobs_dir, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "evaluators.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    fresh = load_evaluators_with_data_jobs_dir(broken)
    assert any("failed to load" in r.message and "evaluators.py" in r.message for r in caplog.records)
    assert fresh.DEPLOYMENT_EVALUATORS is None
    assert "bbg_data_pull" not in fresh.EVALUATOR_REGISTRY
    assert "cn_leverage" in fresh.EVALUATOR_REGISTRY


def test_etf_mirror_writeback_comes_from_the_data_plugin() -> None:
    assert DELIVERY_WRITEBACKS["etf_discord_mirror"][0].__module__ == DEPLOYMENT_BUILDERS.__name__
    assert not hasattr(batch3_messages, "_load_eve_tracking_mirror")


def test_named_evaluator_that_is_not_registered_fails_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """If the deployment's evaluators.py did not load, a task naming its evaluator must not pass."""
    from src.dalton.data_jobs import evaluators as evaluators_mod

    monkeypatch.delitem(evaluators_mod.EVALUATOR_REGISTRY, "bbg_data_pull")
    result = evaluators_mod.evaluate_task_run(
        evaluators_mod.TaskEvaluationContext(job_key="T1", exit_code=0, stdout='{"ok": true, "lines": 251}')
    )
    assert result.ok is False
    assert result.status == "failed"
    assert result.failure_reason == result.failure_code == "evaluator_unavailable:bbg_data_pull"
    # A task without an evaluator still succeeds on exit code 0.
    plain = evaluators_mod.evaluate_task_run(
        evaluators_mod.TaskEvaluationContext(job_key="jp-leverage-daily", exit_code=0, stdout="")
    )
    assert plain.ok is True


def test_discord_copy_follows_the_manifest_declaration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Core finds a task's Discord copy only through ``discord_mirror``, whatever the writeback kind."""
    import json
    import uuid

    from src.dalton.data_jobs import manifest as manifest_mod
    from src.dalton.database.data_task_notifications import (
        _requested_target_is_snapshotted_discord_mirror,
        discord_mirror_plan_target,
    )

    base = load_data_task_manifest().tasks[0]
    declared = base.model_copy(update={"job_key": "copy-task", "discord_mirror": "writeback/copy.json"})
    plain = base.model_copy(update={"job_key": "plain-task", "discord_mirror": None})
    fake = manifest_mod.DataTaskManifest(tasks=[declared, plain])
    monkeypatch.setattr(manifest_mod, "load_data_task_manifest", lambda path=None: fake)

    from src.dalton.data_jobs.container_runner import build_path_map

    path_map = build_path_map(host_var_dir=tmp_path / "h", backend_var_dir=tmp_path / "b")
    run_id = str(uuid.uuid4())
    run_dir = path_map.backend_run_artifacts_dir(run_id)
    (run_dir / "writeback").mkdir(parents=True)
    (run_dir / "writeback" / "copy.json").write_text(
        json.dumps({"skipped": False, "messages": ["副本正文"], "targets": ["discord:user:7"], "images": []}),
        encoding="utf-8",
    )
    outbox = {
        "text": "主消息",
        "delivery_writeback": {"kind": "any_plugin_copy", "mirror_skipped": False, "targets": ["discord:user:7"]},
    }

    def plan(job_key: str):
        return build_data_task_delivery_plan(
            run_id=run_id,
            job_key=job_key,
            raw_outbox=outbox,
            run_artifacts_dir=run_dir,
            delivery_platform="discord",
            delivery_target="discord:user:7",
        )

    assert [item.text for item in plan("copy-task").items] == ["副本正文"]
    assert "副本正文" not in [item.text for item in plan("plain-task").items]
    assert discord_mirror_plan_target("copy-task", outbox, run_dir) == "discord:user:7"
    assert discord_mirror_plan_target("plain-task", outbox, run_dir) is None
    row = {"outbox_payload": json.dumps(outbox)}

    def authorised(job_key: str) -> bool:
        return _requested_target_is_snapshotted_discord_mirror(
            row, run_id, job_key, "discord", "discord:user:7", path_map
        )

    assert authorised("copy-task") is True
    assert authorised("plain-task") is False
