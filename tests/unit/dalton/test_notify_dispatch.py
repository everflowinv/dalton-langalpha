"""Unit tests for Dalton automation notification dispatch, Feishu Card 2.0, user preferences, and bridge /notify."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
import logging
from pathlib import Path
import subprocess
import sys
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import psycopg
from psycopg_pool import AsyncConnectionPool
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DALTON = REPO_ROOT / "scripts" / "dalton"
if str(SCRIPTS_DALTON) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DALTON))

import notify_preview  # noqa: E402
import researchdata_bridge as rb  # noqa: E402
from src.dalton.database.verdicts import get_verdict_for_execution  # noqa: E402
import src.dalton.llm.model_prefs as model_prefs_mod  # noqa: E402
from src.dalton.llm.model_prefs import (  # noqa: E402
    is_valid_dalton_notify_target,
    resolve_dalton_notify_enabled,
    resolve_dalton_notify_overrides,
    resolve_dalton_notify_targets,
    validate_dalton_model_preferences,
)
import src.dalton.notify.dispatch as dispatch_mod  # noqa: E402
from src.dalton.notify.dispatch import (  # noqa: E402
    build_feishu_notify_card,
    claim_execution_notify,
    claim_target_delivery,
    classify_automation_for_notify,
    extract_card_sections,
    extract_summary_lines,
    format_notify_message,
    is_automation_notify_enabled,
    map_verdict_to_header_template,
    mark_target_delivery,
    on_automation_settled,
    populate_automation_notify_state,
    resolve_automation_notify_state,
    retry_failed_notify_deliveries,
)
from src.dalton.settings import (  # noqa: E402
    FEISHU_SEND_CARD_TIMEOUT_S,
    get_dalton_frontend_url,
    get_feishu_send_card_timeout_s,
    get_notify_http_timeout_s,
)
from src.llms.preferences import TuningError  # noqa: E402
import src.server.database.pool as pool_mod  # noqa: E402
from src.server.models.automation import AutomationResponse  # noqa: E402
from tests.fakes.notify_sender import post_notify_spec


def _make_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> rb.ResearchDataBridge:
    monkeypatch.setenv("DALTON_BRIDGE_USAGE_FILE", str(tmp_path / "usage.json"))
    monkeypatch.setenv("DALTON_BRIDGE_TEST_MODE", "0")
    empty_env = tmp_path / "bridge.env"
    empty_env.write_text("", encoding="utf-8")
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(empty_env))
    monkeypatch.setenv("OPENCLAW_GATEWAY_URL", "http://127.0.0.1:18789")
    monkeypatch.setenv("OPENCLAW_GATEWAY_TOKEN", "secret-gateway-token-xyz987")
    return rb.ResearchDataBridge(rb.BridgeConfig())


@pytest.mark.asyncio
async def test_classify_automation_four_categories_and_watch_delta_excluded() -> None:
    from src.dalton.notify.dispatch import is_excluded_automation_for_notify

    c_t0 = classify_automation_for_notify(
        {
            "name": "dalton-googl-earn-2026q1-t0",
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        }
    )
    assert c_t0 is not None
    assert c_t0.category == "earnings_t0"
    assert c_t0.label_zh == "财报 T0 快讯"
    assert c_t0.scope == "GOOGL"
    assert c_t0.requires_non_no_change_verdict is False

    c_tp1 = classify_automation_for_notify(
        {
            "name": "dalton-nvda-earn-2026q1-tp1",
            "metadata": {"dalton_kind": "earnings_tp1", "ticker": "NVDA"},
        }
    )
    assert c_tp1 is not None
    assert c_tp1.category == "earnings_tp1"
    assert c_tp1.label_zh == "财报 T+1 深度"
    assert c_tp1.scope == "NVDA"

    c_move = classify_automation_for_notify(
        {
            "name": "dalton-tsla-move-down",
            "metadata": {"dalton_kind": "price_move", "ticker": "TSLA"},
        }
    )
    assert c_move is not None
    assert c_move.category == "price_move"
    assert c_move.label_zh == "重大股价异动"
    assert c_move.scope == "TSLA"
    assert c_move.requires_non_no_change_verdict is True

    c_tm3 = classify_automation_for_notify(
        {
            "name": "dalton-msft-earn-2026q2-tm3",
            "metadata": {"dalton_kind": "earnings_tm3", "ticker": "MSFT"},
        }
    )
    assert c_tm3 is not None
    assert c_tm3.category == "earnings_tm3"
    assert c_tm3.label_zh == "财报 T-3 前瞻"
    assert c_tm3.scope == "MSFT"

    c_weekly = classify_automation_for_notify(
        {
            "name": "dalton-director-weekly",
            "metadata": {"dalton_kind": "director_weekly"},
        }
    )
    assert c_weekly is not None
    assert c_weekly.category == "director_weekly"
    assert c_weekly.label_zh == "每周复盘"
    assert c_weekly.scope == "Home"

    for cal_kind in ("calendar", "earnings_calendar"):
        c_cal = classify_automation_for_notify(
            {
                "name": "dalton-earnings-calendar",
                "metadata": {"dalton_kind": cal_kind},
            }
        )
        assert c_cal is not None
        assert c_cal.category == "earnings_calendar"
        assert c_cal.label_zh == "财报日历周报"
        assert c_cal.scope == "Home"

    for excluded_kind in (
        "company_watch",
        "weekly_delta",
        "sector_watch",
        "sector_delta",
        "director_daily",
        "data_health",
    ):
        excluded_row = {"name": "any-name", "metadata": {"dalton_kind": excluded_kind}}
        assert classify_automation_for_notify(excluded_row) is None
        assert is_excluded_automation_for_notify(excluded_row) is True

    # Untagged tasks without metadata.dalton_kind are never classified or excluded by name.
    for untagged_name in (
        "dalton-googl-earn-2026q1-t0",
        "dalton-nvda-earn-2026q1-tp1",
        "dalton-tsla-move-down",
        "dalton-msft-earn-2026q2-tm3",
        "dalton-director-weekly",
        "dalton-earnings-calendar",
        "dalton-googl-watch",
        "dalton-googl-delta",
        "dalton-director-daily",
        "dalton-data-health",
    ):
        assert classify_automation_for_notify({"name": untagged_name}) is None
        assert is_excluded_automation_for_notify({"name": untagged_name}) is False

    post_fn = create_autospec(post_notify_spec, return_value={"ok": True, "results": []})
    res = await on_automation_settled(
        automation={
            "name": "dalton-googl-watch",
            "user_id": "u-1",
            "metadata": {"dalton_kind": "company_watch", "ticker": "GOOGL"},
        },
        execution_id="exec-watch-1",
        post_notify_fn=post_fn,
    )
    assert res is False
    post_fn.assert_not_called()


@pytest.mark.asyncio
async def test_price_move_no_change_or_missing_verdict_is_not_pushed_and_verdict_only_current_run() -> None:
    assert (
        await get_verdict_for_execution(
            automation_execution_id=None,
            run_id=None,
            thread_id="thread-fixed-weekly",
        )
        is None
    )

    enabled_fn = create_autospec(resolve_dalton_notify_enabled, return_value=True)
    overrides_fn = create_autospec(resolve_dalton_notify_overrides, return_value={})
    targets_fn = create_autospec(
        resolve_dalton_notify_targets, return_value=["feishu:user:ou_analyst_a"]
    )
    verdict_no_change = create_autospec(
        get_verdict_for_execution, return_value={"word": "NO_CHANGE"}
    )
    verdict_missing = create_autospec(get_verdict_for_execution, return_value=None)
    claim_fn = create_autospec(claim_target_delivery, return_value=True)
    mark_fn = create_autospec(mark_target_delivery, return_value=None)
    post_fn = create_autospec(
        post_notify_spec,
        return_value={
            "ok": True,
            "results": [{"target": "feishu:user:ou_analyst_a", "ok": True}],
        },
    )
    url_fn = create_autospec(get_dalton_frontend_url, return_value="https://dalton.example.com")

    pushed = await on_automation_settled(
        automation={
            "name": "dalton-googl-move-up",
            "user_id": "u-1",
            "metadata": {"dalton_kind": "price_move", "ticker": "GOOGL"},
        },
        execution_id="exec-move-nochange",
        thread_id="th-1",
        final_text="今日股价波动属于大盘beta带动。基本面逻辑无变化。维持原有判断。",
        resolve_enabled_fn=enabled_fn,
        resolve_overrides_fn=overrides_fn,
        resolve_targets_fn=targets_fn,
        get_verdict_fn=verdict_no_change,
        claim_target_fn=claim_fn,
        mark_target_fn=mark_fn,
        post_notify_fn=post_fn,
        frontend_url_fn=url_fn,
    )
    assert pushed is False
    claim_fn.assert_not_called()
    post_fn.assert_not_called()

    pushed_missing = await on_automation_settled(
        automation={
            "name": "dalton-googl-move-up",
            "user_id": "u-1",
            "metadata": {"dalton_kind": "price_move", "ticker": "GOOGL"},
        },
        execution_id="exec-move-missing-verdict",
        thread_id="th-1",
        final_text="今日股价波动但无结论。",
        resolve_enabled_fn=enabled_fn,
        resolve_overrides_fn=overrides_fn,
        resolve_targets_fn=targets_fn,
        get_verdict_fn=verdict_missing,
        claim_target_fn=claim_fn,
        mark_target_fn=mark_fn,
        post_notify_fn=post_fn,
        frontend_url_fn=url_fn,
    )
    assert pushed_missing is False
    claim_fn.assert_not_called()
    post_fn.assert_not_called()

    verdict_changed = create_autospec(
        get_verdict_for_execution, return_value={"word": "THESIS_WEAKENED"}
    )
    pushed_ok = await on_automation_settled(
        automation={
            "name": "dalton-googl-move-down",
            "user_id": "u-1",
            "metadata": {"dalton_kind": "price_move", "ticker": "GOOGL"},
            "delivery_result": [{"method": "webhook", "success": True}],
        },
        execution_id="exec-move-changed",
        thread_id="th-2",
        final_text="核心大客户削减订单导致股价大跌。短期营收增速面临下修风险。建议密切跟踪后续指引。",
        resolve_enabled_fn=enabled_fn,
        resolve_overrides_fn=overrides_fn,
        resolve_targets_fn=targets_fn,
        get_verdict_fn=verdict_changed,
        claim_target_fn=claim_fn,
        mark_target_fn=mark_fn,
        post_notify_fn=post_fn,
        frontend_url_fn=url_fn,
    )
    assert pushed_ok is True
    post_fn.assert_called_once()
    mark_fn.assert_called_once_with(
        "exec-move-changed",
        "feishu",
        "feishu:user:ou_analyst_a",
        status="sent",
        error_code=None,
    )


@pytest.mark.asyncio
async def test_unconfigured_notify_targets_does_not_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enabled_fn = create_autospec(resolve_dalton_notify_enabled, return_value=True)
    overrides_fn = create_autospec(resolve_dalton_notify_overrides, return_value={})
    targets_fn = create_autospec(resolve_dalton_notify_targets, return_value=[])
    verdict_fn = create_autospec(get_verdict_for_execution, return_value={"word": "THESIS_STRENGTHENED"})
    claim_fn = create_autospec(claim_target_delivery, return_value=True)
    post_fn = create_autospec(post_notify_spec, return_value={"ok": True, "results": []})

    pushed = await on_automation_settled(
        automation={
            "name": "dalton-googl-earn-2026q1-t0",
            "user_id": "u-no-target",
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        },
        execution_id="exec-no-target",
        thread_id="th-3",
        final_text="谷歌Q1营收超预期。",
        resolve_enabled_fn=enabled_fn,
        resolve_overrides_fn=overrides_fn,
        resolve_targets_fn=targets_fn,
        get_verdict_fn=verdict_fn,
        claim_target_fn=claim_fn,
        post_notify_fn=post_fn,
    )
    assert pushed is False
    claim_fn.assert_not_called()
    post_fn.assert_not_called()

    mock_get_prefs = create_autospec(
        model_prefs_mod.get_user_preferences,
        return_value={"model_preference": {}, "other_preference": {}},
    )
    monkeypatch.setattr(model_prefs_mod, "get_user_preferences", mock_get_prefs)
    assert await resolve_dalton_notify_targets("u-no-target") == []

    bag = {"dalton_notify_targets": ["feishu:user:ou_test123", "discord:user:987654"]}
    validate_dalton_model_preferences(bag)
    assert bag["dalton_notify_targets"] == ["feishu:user:ou_test123", "discord:user:987654"]

    with pytest.raises(TuningError):
        validate_dalton_model_preferences({"dalton_notify_targets": ["discord:user:not_a_number"]})
    assert is_valid_dalton_notify_target("feishu:user:ou_abc_1") is True
    assert is_valid_dalton_notify_target("discord:user:123456") is True
    assert is_valid_dalton_notify_target("feishu:chat:oc_abc_1") is True
    # feishu:chat ids are oc_-shaped; a bare or differently-prefixed id stays invalid.
    assert is_valid_dalton_notify_target("feishu:chat:ou_123") is False


@pytest.mark.asyncio
async def test_per_target_bridge_requests_and_second_claim_failure_marks_first_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify:
    - Each target is dispatched via its own single-target bridge request (`[target]`).
    - When claiming the 2nd target raises an exception, the 1st already-claimed target is marked `failed` (never left in `pending`) and can be retried.
    """
    monkeypatch.delenv("FEISHU_SEND_CARD_TIMEOUT_S", raising=False)
    assert FEISHU_SEND_CARD_TIMEOUT_S == 15.0
    assert get_feishu_send_card_timeout_s() == 15.0
    assert get_notify_http_timeout_s() == 20.0

    enabled_fn = create_autospec(resolve_dalton_notify_enabled, return_value=True)
    overrides_fn = create_autospec(resolve_dalton_notify_overrides, return_value={})
    targets_fn = create_autospec(
        resolve_dalton_notify_targets,
        return_value=["feishu:user:ou_target_1", "discord:user:222222"],
    )
    verdict_fn = create_autospec(
        get_verdict_for_execution, return_value={"word": "THESIS_STRENGTHENED"}
    )
    url_fn = create_autospec(get_dalton_frontend_url, return_value="https://dalton.example.com")

    ledger: dict[tuple[str, str, str], str] = {}
    fail_second_claim = True

    async def _fake_claim_target(
        execution_id: str,
        channel: str,
        target: str,
        *,
        user_id: str = "",
        automation_id: str | None = None,
        payload: dict | None = None,
        stale_pending_minutes: int = 10,
        return_attempt_count: bool = False,
    ) -> bool | tuple[bool, int | None]:
        _ = (user_id, automation_id, payload, stale_pending_minutes)
        if fail_second_claim and target == "discord:user:222222":
            raise RuntimeError("db error on second target claim")
        key = (execution_id, channel, target)
        state = ledger.get(key)
        if state in ("pending", "sent"):
            return (False, None) if return_attempt_count else False
        ledger[key] = "pending"
        return (True, 1) if return_attempt_count else True

    async def _fake_mark_target(
        execution_id: str,
        channel: str,
        target: str,
        *,
        status: str,
        error_code: str | None = None,
        reason: str | None = None,
        expected_status: Any = None,
        expected_attempt_count: int | None = None,
        expected_updated_at: Any = None,
        exclude_uncertain_data_task: bool = False,
    ) -> None:
        _ = (
            error_code,
            reason,
            expected_attempt_count,
            expected_updated_at,
            exclude_uncertain_data_task,
        )
        key = (execution_id, channel, target)
        if expected_status is not None and ledger.get(key) != expected_status:
            return
        ledger[key] = status

    claim_fn = create_autospec(claim_target_delivery, side_effect=_fake_claim_target)
    mark_fn = create_autospec(mark_target_delivery, side_effect=_fake_mark_target)

    post_calls: list[list[str]] = []

    async def _fake_post_notify(
        targets: list[str],
        text: str,
        card: dict[str, Any] | None = None,
        images: list[dict[str, Any]] | None = None,
        *,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        _ = (text, card, images, run_id)
        post_calls.append(list(targets))
        return {
            "ok": True,
            "results": [{"target": t, "ok": True} for t in targets],
        }

    post_fn = create_autospec(post_notify_spec, side_effect=_fake_post_notify)

    # First run: target 1 is claimed as 'pending', target 2 claim raises -> target 1 MUST become 'failed'
    res_crash = await on_automation_settled(
        automation={
            "name": "dalton-googl-earn-2026q1-t0",
            "user_id": "u-1",
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        },
        execution_id="exec-claim-err",
        thread_id="th-claim-err",
        final_text="第一句完整结论。第二句核心数据。第三句后续展望。",
        resolve_enabled_fn=enabled_fn,
        resolve_overrides_fn=overrides_fn,
        resolve_targets_fn=targets_fn,
        get_verdict_fn=verdict_fn,
        claim_target_fn=claim_fn,
        mark_target_fn=mark_fn,
        post_notify_fn=post_fn,
        frontend_url_fn=url_fn,
    )
    assert res_crash is False
    assert ledger[("exec-claim-err", "feishu", "feishu:user:ou_target_1")] == "failed"
    assert ("exec-claim-err", "discord", "discord:user:222222") not in ledger
    assert post_calls == []

    # Second run (retry): both claims succeed and each target is sent in its own bridge request
    fail_second_claim = False
    res_retry = await on_automation_settled(
        automation={
            "name": "dalton-googl-earn-2026q1-t0",
            "user_id": "u-1",
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        },
        execution_id="exec-claim-err",
        thread_id="th-claim-err",
        final_text="第一句完整结论。第二句核心数据。第三句后续展望。",
        resolve_enabled_fn=enabled_fn,
        resolve_overrides_fn=overrides_fn,
        resolve_targets_fn=targets_fn,
        get_verdict_fn=verdict_fn,
        claim_target_fn=claim_fn,
        mark_target_fn=mark_fn,
        post_notify_fn=post_fn,
        frontend_url_fn=url_fn,
    )
    assert res_retry is True
    assert post_calls == [["feishu:user:ou_target_1"], ["discord:user:222222"]]
    assert ledger[("exec-claim-err", "feishu", "feishu:user:ou_target_1")] == "sent"
    assert ledger[("exec-claim-err", "discord", "discord:user:222222")] == "sent"

    # Third run: outer exception (2nd claim fails) AND cancelled while writing 'failed' ->
    # _shielded_mark_failed still marks target 1 'failed' and re-raises CancelledError
    fail_second_claim = True
    mark_started = asyncio.Event()
    never_mark: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    mark_call_idx = {"n": 0}

    async def _cancellable_mark_target(
        execution_id: str,
        channel: str,
        target: str,
        *,
        status: str,
        error_code: str | None = None,
        reason: str | None = None,
        expected_status: Any = None,
        expected_attempt_count: int | None = None,
        expected_updated_at: Any = None,
        exclude_uncertain_data_task: bool = False,
    ) -> None:
        mark_call_idx["n"] += 1
        if mark_call_idx["n"] == 1:
            mark_started.set()
            await never_mark
        await _fake_mark_target(
            execution_id,
            channel,
            target,
            status=status,
            error_code=error_code,
            reason=reason,
            expected_status=expected_status,
            expected_attempt_count=expected_attempt_count,
            expected_updated_at=expected_updated_at,
            exclude_uncertain_data_task=exclude_uncertain_data_task,
        )

    cancellable_mark_fn = create_autospec(
        mark_target_delivery, side_effect=_cancellable_mark_target
    )
    settled_task = asyncio.create_task(
        on_automation_settled(
            automation={
                "name": "dalton-googl-earn-2026q1-t0",
                "user_id": "u-1",
                "metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
            },
            execution_id="exec-claim-err-cancel",
            thread_id="th-claim-err",
            final_text="第一句完整结论。第二句核心数据。第三句后续展望。",
            resolve_enabled_fn=enabled_fn,
            resolve_overrides_fn=overrides_fn,
            resolve_targets_fn=targets_fn,
            get_verdict_fn=verdict_fn,
            claim_target_fn=claim_fn,
            mark_target_fn=cancellable_mark_fn,
            post_notify_fn=post_fn,
            frontend_url_fn=url_fn,
        )
    )
    await mark_started.wait()
    settled_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await settled_task
    assert (
        ledger[("exec-claim-err-cancel", "feishu", "feishu:user:ou_target_1")]
        == "failed"
    )


async def _no_reconcile(**_kwargs: Any) -> int:
    return 0


from src.dalton.database import automation_notifications as _auto_notify_db  # noqa: E402
from src.dalton.database import data_task_notifications as _data_notify_db  # noqa: E402
from src.dalton.notify import channel_transport as _transport_mod  # noqa: E402

# Real signatures, read before any test patches the module attributes.
_REAL_RECONCILE_AUTOMATION = _auto_notify_db.reconcile_uncertain_automation_notify_deliveries
_REAL_RECONCILE_DATA_ROW = _data_notify_db.reconcile_single_data_task_delivery_row


def _route_retry_through(
    monkeypatch: pytest.MonkeyPatch, post: Any
) -> dict[str, Any]:
    """Send the retry scan's gateway calls to ``post`` and stub its DB reconcilers.

    Returns the keyword arguments to pass to ``retry_failed_notify_deliveries``.
    """
    monkeypatch.setattr(
        _auto_notify_db,
        "reconcile_uncertain_automation_notify_deliveries",
        create_autospec(
            _REAL_RECONCILE_AUTOMATION,
            return_value=0,
        ),
    )
    monkeypatch.setattr(
        _data_notify_db,
        "reconcile_single_data_task_delivery_row",
        create_autospec(
            _REAL_RECONCILE_DATA_ROW,
            return_value=False,
        ),
    )

    async def _gateway(delivery_id: str, *, target: str, **_kwargs: Any) -> Any:
        _ = delivery_id
        return await post([target], "")

    async def _data_gateway(targets: list[str], **_kwargs: Any) -> Any:
        return await post(list(targets), "")

    monkeypatch.setattr(
        dispatch_mod,
        "post_automation_gateway_notify",
        create_autospec(
            _transport_mod.post_automation_gateway_notify, side_effect=_gateway
        ),
    )
    return {
        "reconcile_data_tasks_fn": _no_reconcile,
        "data_task_notify_fn": create_autospec(
            _transport_mod.post_data_task_gateway_notify, side_effect=_data_gateway
        ),
    }


@pytest.mark.asyncio
async def test_retry_failed_notify_deliveries_rechecks_toggles_targets_and_scans_stale_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Directly call ``retry_failed_notify_deliveries`` (the real function) and verify:
    1. Master toggle off -> marks row ``skipped`` with ``reason="toggle_off"``, does not send.
    2. Target removed from user config -> marks row ``skipped`` with ``reason="target_removed"``, does not send.
    3. Both ``failed`` and stale ``pending`` (>10m) rows are queried in SQL, single-row DB claim failure
       skips only that row without aborting the batch, and valid rows are retried and marked ``sent``.
    """
    executed_queries: list[str] = []
    executed_params: list[Any] = []
    candidate_rows: list[dict[str, Any]] = []
    fail_claim_for_exec_ids: set[str] = set()
    db_status_by_exec: dict[str, str] = {}
    last_mode = {"val": "", "exec_id": "", "claimed": False}

    fake_cursor = create_autospec(psycopg.AsyncCursor, instance=True)
    fake_cursor.rowcount = 1

    async def _cursor_aenter() -> Any:
        return fake_cursor

    async def _cursor_aexit(*args: object) -> None:
        _ = args

    async def _cursor_execute(sql: Any, params: Any = None, **kwargs: object) -> Any:
        _ = kwargs
        sql_str = str(sql)
        executed_queries.append(sql_str)
        executed_params.append(params)
        if "SELECT" in sql_str and "FROM dalton_notify_deliveries" in sql_str:
            last_mode["val"] = "select"
            last_mode["exec_id"] = ""
            last_mode["claimed"] = False
            for r in candidate_rows:
                eid = str(r.get("execution_id") or "")
                if eid and eid not in db_status_by_exec:
                    db_status_by_exec[eid] = str(r.get("status") or "failed")
        elif "UPDATE dalton_notify_deliveries" in sql_str:
            last_mode["val"] = "update"
            if "error_code = 'attempts_exhausted'" in sql_str:
                assert "status = 'pending'" in sql_str
                assert "attempt_count >= %s" in sql_str
                assert (
                    "updated_at <= NOW() - make_interval(mins => %s)"
                    in sql_str
                )
                exec_id_param = str(params[0]) if params else ""
                last_mode["exec_id"] = exec_id_param
                cur_db_status = db_status_by_exec.get(exec_id_param, "pending")
                if cur_db_status == "pending":
                    fake_cursor.rowcount = 1
                    db_status_by_exec[exec_id_param] = "failed"
                else:
                    fake_cursor.rowcount = 0
            elif "RETURNING attempt_count" in sql_str:
                assert "status = 'failed'" in sql_str
                assert "status = 'pending'" in sql_str
                assert (
                    "updated_at <= NOW() - make_interval(mins => %s)"
                    in sql_str
                )
                assert "attempt_count < %s" in sql_str
                exec_id_param = str(params[0]) if params else ""
                last_mode["exec_id"] = exec_id_param
                if exec_id_param in fail_claim_for_exec_ids:
                    raise RuntimeError("simulated single-row DB update error")
                cur_db_status = db_status_by_exec.get(exec_id_param, "failed")
                if cur_db_status in ("failed", "pending"):
                    fake_cursor.rowcount = 1
                    last_mode["claimed"] = True
                    db_status_by_exec[exec_id_param] = "pending"
                else:
                    fake_cursor.rowcount = 0
                    last_mode["claimed"] = False
            elif "SET status = %s" in sql_str:
                assert (
                    "AND status = %s" in sql_str
                    or "AND status IN (" in sql_str
                ), f"UPDATE missing WHERE status guard: {sql_str}"
                new_status = str(params[0])
                exec_id_param = str(params[2])
                last_mode["exec_id"] = exec_id_param
                allowed_statuses = {str(s) for s in params[5:]}
                assert allowed_statuses, (
                    f"UPDATE missing bound status params: {params}"
                )
                cur_db_status = db_status_by_exec.get(exec_id_param, "failed")
                if cur_db_status in allowed_statuses:
                    fake_cursor.rowcount = 1
                    db_status_by_exec[exec_id_param] = new_status
                else:
                    fake_cursor.rowcount = 0

    async def _cursor_fetchall() -> list[dict[str, Any]]:
        if last_mode["val"] == "select":
            # Rows saved by the gateway path carry ``transport=gateway``.
            return [
                {
                    "delivery_id": str(uuid4()),
                    **r,
                    "payload_json": {"transport": "gateway", **r["payload_json"]},
                }
                for r in candidate_rows
            ]
        return []

    async def _cursor_fetchone() -> dict[str, Any] | None:
        if last_mode["val"] == "update":
            if not last_mode["claimed"]:
                return None
            return {"attempt_count": 2}
        return None

    fake_cursor.__aenter__.side_effect = _cursor_aenter
    fake_cursor.__aexit__.side_effect = _cursor_aexit
    fake_cursor.execute.side_effect = _cursor_execute
    fake_cursor.fetchall.side_effect = _cursor_fetchall
    fake_cursor.fetchone.side_effect = _cursor_fetchone

    fake_conn = create_autospec(psycopg.AsyncConnection, instance=True)
    fake_conn.cursor.return_value = fake_cursor

    @asynccontextmanager
    async def _fake_get_db_connection(conn: Any = None):
        _ = conn
        yield fake_conn

    get_db_conn_spy = create_autospec(
        pool_mod.get_db_connection, side_effect=_fake_get_db_connection
    )
    monkeypatch.setattr(dispatch_mod, "get_db_connection", get_db_conn_spy)

    recorded_marks: list[tuple[str, str, str, str, str | None]] = []
    recorded_expected_statuses: list[Any] = []

    async def _fake_mark(
        execution_id: str,
        channel: str,
        target: str,
        *,
        status: str,
        error_code: str | None = None,
        reason: str | None = None,
        expected_status: Any = None,
        expected_attempt_count: int | None = None,
        expected_updated_at: Any = None,
        exclude_uncertain_data_task: bool = False,
    ) -> bool:
        _ = (
            expected_attempt_count,
            expected_updated_at,
            exclude_uncertain_data_task,
        )
        if reason != "attempts_exhausted":
            updated = await mark_target_delivery(
                execution_id,
                channel,
                target,
                status=status,
                error_code=error_code,
                reason=reason,
                expected_status=expected_status,
            )
            if not updated:
                return False
        recorded_marks.append(
            (execution_id, channel, target, status, reason or error_code)
        )
        recorded_expected_statuses.append(expected_status)
        return True

    mark_fn = create_autospec(mark_target_delivery, side_effect=_fake_mark)
    post_fn = create_autospec(
        post_notify_spec,
        return_value={
            "ok": True,
            "results": [{"target": "feishu:user:ou_keep", "ok": True}],
        },
    )

    # Case 1: Master switch turned OFF -> row marked skipped(reason='toggle_off'), post_fn not called
    candidate_rows = [
        {
            "execution_id": "exec-toggle-off",
            "automation_id": "auto-1",
            "user_id": "u-off",
            "channel": "feishu",
            "target": "feishu:user:ou_keep",
            "payload_json": {
                "text": "GOOGL · 财报 T0 快讯",
                "automation_name": "dalton-googl-earn-2026q1-t0",
            },
            "automation_name": "dalton-googl-earn-2026q1-t0",
            "automation_metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        }
    ]
    enabled_off_fn = create_autospec(resolve_dalton_notify_enabled, return_value=False)
    overrides_fn = create_autospec(resolve_dalton_notify_overrides, return_value={})
    targets_fn = create_autospec(
        resolve_dalton_notify_targets, return_value=["feishu:user:ou_keep"]
    )

    sent_1 = await retry_failed_notify_deliveries(
        **_route_retry_through(monkeypatch, post_fn),
        mark_delivery_fn=mark_fn,
        resolve_enabled_fn=enabled_off_fn,
        resolve_overrides_fn=overrides_fn,
        resolve_targets_fn=targets_fn,
        limit=5,
    )
    assert sent_1 == 0
    post_fn.assert_not_called()
    assert recorded_marks == [
        ("exec-toggle-off", "feishu", "feishu:user:ou_keep", "skipped", "toggle_off")
    ]
    # Verify SQL scans both 'failed' and stale 'pending' rows (>10 minutes)
    assert any(
        "d.status = 'failed'" in q and "d.status = 'pending'" in q
        for q in executed_queries
    )

    # Case 2: Target removed from user config -> row marked skipped(reason='target_removed'), post_fn not called
    recorded_marks.clear()
    candidate_rows = [
        {
            "execution_id": "exec-target-removed",
            "automation_id": "auto-1",
            "user_id": "u-removed",
            "channel": "feishu",
            "target": "feishu:user:ou_old_removed",
            "payload_json": {
                "text": "GOOGL · 财报 T0 快讯",
                "automation_name": "dalton-googl-earn-2026q1-t0",
            },
            "automation_name": "dalton-googl-earn-2026q1-t0",
            "automation_metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        }
    ]
    enabled_on_fn = create_autospec(resolve_dalton_notify_enabled, return_value=True)
    sent_2 = await retry_failed_notify_deliveries(
        **_route_retry_through(monkeypatch, post_fn),
        mark_delivery_fn=mark_fn,
        resolve_enabled_fn=enabled_on_fn,
        resolve_overrides_fn=overrides_fn,
        resolve_targets_fn=targets_fn,
        limit=5,
    )
    assert sent_2 == 0
    post_fn.assert_not_called()
    assert recorded_marks == [
        (
            "exec-target-removed",
            "feishu",
            "feishu:user:ou_old_removed",
            "skipped",
            "target_removed",
        )
    ]

    # Case 3: Batch with row 1 failing DB claim and row 2 (stale pending >10m) succeeding -> batch continues!
    recorded_marks.clear()
    fail_claim_for_exec_ids.add("exec-claim-db-err")
    candidate_rows = [
        {
            "execution_id": "exec-claim-db-err",
            "automation_id": "auto-1",
            "user_id": "u-1",
            "channel": "feishu",
            "target": "feishu:user:ou_keep",
            "payload_json": {
                "text": "GOOGL · 财报 T0 快讯",
                "automation_name": "dalton-googl-earn-2026q1-t0",
            },
            "automation_name": "dalton-googl-earn-2026q1-t0",
            "automation_metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        },
        {
            "execution_id": "exec-stale-pending-ok",
            "automation_id": "auto-1",
            "user_id": "u-1",
            "channel": "feishu",
            "target": "feishu:user:ou_keep",
            "payload_json": {
                "text": "GOOGL · 财报 T0 快讯",
                "automation_name": "dalton-googl-earn-2026q1-t0",
            },
            "automation_name": "dalton-googl-earn-2026q1-t0",
            "automation_metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        },
    ]
    sent_3 = await retry_failed_notify_deliveries(
        **_route_retry_through(monkeypatch, post_fn),
        mark_delivery_fn=mark_fn,
        resolve_enabled_fn=enabled_on_fn,
        resolve_overrides_fn=overrides_fn,
        resolve_targets_fn=targets_fn,
        limit=5,
    )
    assert sent_3 == 1
    post_fn.assert_called_once()
    assert recorded_marks == [
        ("exec-stale-pending-ok", "feishu", "feishu:user:ou_keep", "sent", None)
    ]

    # Case 4: Stale pending row that already reached attempt_count >= 3 -> marked failed(reason='attempts_exhausted')
    recorded_marks.clear()
    post_fn.reset_mock()
    candidate_rows = [
        {
            "execution_id": "exec-stale-pending-exhausted",
            "automation_id": "auto-1",
            "user_id": "u-1",
            "channel": "feishu",
            "target": "feishu:user:ou_keep",
            "status": "pending",
            "attempt_count": 3,
            "payload_json": {
                "text": "GOOGL · 财报 T0 快讯",
                "automation_name": "dalton-googl-earn-2026q1-t0",
            },
            "automation_name": "dalton-googl-earn-2026q1-t0",
            "automation_metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        }
    ]
    sent_4 = await retry_failed_notify_deliveries(
        **_route_retry_through(monkeypatch, post_fn),
        mark_delivery_fn=mark_fn,
        resolve_enabled_fn=enabled_on_fn,
        resolve_overrides_fn=overrides_fn,
        resolve_targets_fn=targets_fn,
        limit=5,
    )
    assert sent_4 == 0
    post_fn.assert_not_called()
    assert recorded_marks == [
        (
            "exec-stale-pending-exhausted",
            "feishu",
            "feishu:user:ou_keep",
            "failed",
            "attempts_exhausted",
        )
    ]

    # Case 5: Cancellation while the gateway send is in flight -> row stays 'pending' as delivery_uncertain
    recorded_marks.clear()
    recorded_expected_statuses.clear()
    candidate_rows = [
        {
            "execution_id": "exec-cancelled-after-claim",
            "automation_id": "auto-1",
            "user_id": "u-1",
            "channel": "feishu",
            "target": "feishu:user:ou_keep",
            "status": "failed",
            "attempt_count": 1,
            "payload_json": {
                "text": "GOOGL · 财报 T0 快讯",
                "automation_name": "dalton-googl-earn-2026q1-t0",
            },
            "automation_name": "dalton-googl-earn-2026q1-t0",
            "automation_metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        }
    ]

    post_started = asyncio.Event()
    never_done: asyncio.Future[dict[str, Any]] = (
        asyncio.get_running_loop().create_future()
    )

    async def _blocking_post_notify(
        targets: list[str],
        text: str,
        card: dict[str, Any] | None = None,
        images: list[dict[str, Any]] | None = None,
        *,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        _ = (targets, text, card, images, run_id)
        post_started.set()
        return await never_done

    blocking_post_fn = create_autospec(
        post_notify_spec, side_effect=_blocking_post_notify
    )
    retry_task = asyncio.create_task(
        retry_failed_notify_deliveries(
            **_route_retry_through(monkeypatch, blocking_post_fn),
            mark_delivery_fn=mark_fn,
            resolve_enabled_fn=enabled_on_fn,
            resolve_overrides_fn=overrides_fn,
            resolve_targets_fn=targets_fn,
            limit=5,
        )
    )
    await post_started.wait()
    retry_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await retry_task
    # The gateway request may already be out, so the row stays pending as uncertain.
    assert recorded_marks == [
        (
            "exec-cancelled-after-claim",
            "feishu",
            "feishu:user:ou_keep",
            "pending",
            "delivery_uncertain",
        )
    ]
    assert recorded_expected_statuses == ["pending"]

    # Case 6: Send raises normal exception, and while writing 'failed' in except Exception,
    # outer cancellation arrives -> _shielded_mark_failed still marks row 'failed' and re-raises CancelledError
    recorded_marks.clear()
    recorded_expected_statuses.clear()
    candidate_rows = [
        {
            "execution_id": "exec-cancel-during-err-mark",
            "automation_id": "auto-1",
            "user_id": "u-1",
            "channel": "feishu",
            "target": "feishu:user:ou_keep",
            "status": "failed",
            "attempt_count": 1,
            "payload_json": {
                "text": "GOOGL · 财报 T0 快讯",
                "automation_name": "dalton-googl-earn-2026q1-t0",
            },
            "automation_name": "dalton-googl-earn-2026q1-t0",
            "automation_metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        }
    ]
    err_post_fn = create_autospec(
        post_notify_spec, side_effect=RuntimeError("bridge network boom")
    )
    mark_entered = asyncio.Event()
    never_mark_done: asyncio.Future[None] = (
        asyncio.get_running_loop().create_future()
    )
    mark_attempts = {"count": 0}

    async def _cancel_on_first_mark(
        execution_id: str,
        channel: str,
        target: str,
        *,
        status: str,
        error_code: str | None = None,
        reason: str | None = None,
        expected_status: Any = None,
        expected_attempt_count: int | None = None,
        expected_updated_at: Any = None,
        exclude_uncertain_data_task: bool = False,
    ) -> None:
        _ = (
            expected_attempt_count,
            expected_updated_at,
            exclude_uncertain_data_task,
        )
        mark_attempts["count"] += 1
        if mark_attempts["count"] == 1:
            mark_entered.set()
            await never_mark_done
        recorded_marks.append(
            (execution_id, channel, target, status, reason or error_code)
        )
        recorded_expected_statuses.append(expected_status)

    cancellable_mark_fn = create_autospec(
        mark_target_delivery, side_effect=_cancel_on_first_mark
    )
    err_cancel_task = asyncio.create_task(
        retry_failed_notify_deliveries(
            **_route_retry_through(monkeypatch, err_post_fn),
            mark_delivery_fn=cancellable_mark_fn,
            resolve_enabled_fn=enabled_on_fn,
            resolve_overrides_fn=overrides_fn,
            resolve_targets_fn=targets_fn,
            limit=5,
        )
    )
    await mark_entered.wait()
    err_cancel_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await err_cancel_task
    assert recorded_marks == [
        (
            "exec-cancel-during-err-mark",
            "feishu",
            "feishu:user:ou_keep",
            "failed",
            "RuntimeError",
        )
    ]
    assert recorded_expected_statuses == ["pending"]

    # Case 7: Concurrency regression — Worker A already marked the row 'sent', while Worker B's
    # scan snapshot still shows old 'pending' (both attempt_count < 3 and attempt_count >= 3).
    # Worker B must NOT overwrite 'sent' or modify the row.
    recorded_marks.clear()
    recorded_expected_statuses.clear()
    executed_queries.clear()
    executed_params.clear()
    post_fn.reset_mock()
    db_status_by_exec["exec-concurrent-sent-1"] = "sent"
    db_status_by_exec["exec-concurrent-sent-exhausted"] = "sent"
    candidate_rows = [
        {
            "execution_id": "exec-concurrent-sent-1",
            "automation_id": "auto-1",
            "user_id": "u-1",
            "channel": "feishu",
            "target": "feishu:user:ou_keep",
            "status": "pending",
            "attempt_count": 1,
            "payload_json": {
                "text": "GOOGL · 财报 T0 快讯",
                "automation_name": "dalton-googl-earn-2026q1-t0",
            },
            "automation_name": "dalton-googl-earn-2026q1-t0",
            "automation_metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        },
        {
            "execution_id": "exec-concurrent-sent-exhausted",
            "automation_id": "auto-1",
            "user_id": "u-1",
            "channel": "feishu",
            "target": "feishu:user:ou_keep",
            "status": "pending",
            "attempt_count": 3,
            "payload_json": {
                "text": "GOOGL · 财报 T0 快讯",
                "automation_name": "dalton-googl-earn-2026q1-t0",
            },
            "automation_name": "dalton-googl-earn-2026q1-t0",
            "automation_metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        },
    ]
    sent_7 = await retry_failed_notify_deliveries(
        **_route_retry_through(monkeypatch, post_fn),
        mark_delivery_fn=mark_fn,
        resolve_enabled_fn=enabled_on_fn,
        resolve_overrides_fn=overrides_fn,
        resolve_targets_fn=targets_fn,
        limit=5,
    )
    assert sent_7 == 0
    post_fn.assert_not_called()
    assert recorded_marks == []
    assert db_status_by_exec["exec-concurrent-sent-1"] == "sent"
    assert db_status_by_exec["exec-concurrent-sent-exhausted"] == "sent"
    exhausted_updates = [
        q for q in executed_queries if "error_code = 'attempts_exhausted'" in q
    ]
    assert len(exhausted_updates) == 1
    assert "status = 'pending'" in exhausted_updates[0]
    assert "attempt_count >= %s" in exhausted_updates[0]
    assert (
        "updated_at <= NOW() - make_interval(mins => %s)"
        in exhausted_updates[0]
    )

    # Case 8: Concurrency regression on skip branch — Worker A already marked the row 'sent',
    # while Worker B holds an old 'pending' snapshot and reads master toggle OFF.
    # Worker B's skipped UPDATE includes 'AND status IN (%s, %s)' with ('failed', 'pending')
    # and does NOT modify the 'sent' row.
    recorded_marks.clear()
    recorded_expected_statuses.clear()
    executed_queries.clear()
    executed_params.clear()
    post_fn.reset_mock()
    db_status_by_exec["exec-concurrent-sent-toggle-off"] = "sent"
    candidate_rows = [
        {
            "execution_id": "exec-concurrent-sent-toggle-off",
            "automation_id": "auto-1",
            "user_id": "u-off",
            "channel": "feishu",
            "target": "feishu:user:ou_keep",
            "status": "pending",
            "attempt_count": 1,
            "payload_json": {
                "text": "GOOGL · 财报 T0 快讯",
                "automation_name": "dalton-googl-earn-2026q1-t0",
            },
            "automation_name": "dalton-googl-earn-2026q1-t0",
            "automation_metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        },
    ]
    sent_8 = await retry_failed_notify_deliveries(
        **_route_retry_through(monkeypatch, post_fn),
        mark_delivery_fn=mark_fn,
        resolve_enabled_fn=enabled_off_fn,
        resolve_overrides_fn=overrides_fn,
        resolve_targets_fn=targets_fn,
        limit=5,
    )
    assert sent_8 == 0
    post_fn.assert_not_called()
    assert recorded_marks == []
    assert db_status_by_exec["exec-concurrent-sent-toggle-off"] == "sent"
    skip_updates = [
        (q, p)
        for q, p in zip(executed_queries, executed_params, strict=False)
        if "UPDATE dalton_notify_deliveries" in q and "SET status = %s" in q
    ]
    assert len(skip_updates) == 1
    assert "AND status IN (%s, %s)" in skip_updates[0][0]
    assert tuple(skip_updates[0][1][-2:]) == ("failed", "pending")

    # Verify mark_target_delivery with expected_status='pending' includes 'AND status = %s'
    executed_queries.clear()
    executed_params.clear()
    updated_sent_row = await mark_target_delivery(
        "exec-concurrent-sent-1",
        "feishu",
        "feishu:user:ou_keep",
        status="failed",
        error_code="CancelledError",
        expected_status="pending",
    )
    assert updated_sent_row is False
    assert len(executed_queries) == 1
    assert "AND status = %s" in executed_queries[0]
    assert executed_params[0][-1] == "pending"


def test_format_notify_message_and_frontend_url_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DALTON_FRONTEND_URL", raising=False)
    monkeypatch.delenv("PUBLIC_APP_URL", raising=False)
    monkeypatch.delenv("FRONTEND_URL", raising=False)
    monkeypatch.setenv("SERVER_BASE_URL", "http://localhost:8000")
    assert get_dalton_frontend_url() == ""

    monkeypatch.setenv("PUBLIC_APP_URL", "http://localhost:8000/")
    assert get_dalton_frontend_url() == ""

    monkeypatch.setenv("PUBLIC_APP_URL", "https://dalton.example.com/")
    assert get_dalton_frontend_url() == "https://dalton.example.com"

    classification = classify_automation_for_notify(
        {
            "name": "dalton-googl-earn-2026q1-t0",
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        }
    )
    assert classification is not None

    long_reply = (
        "谷歌 Q1 营收同比增长 15.2%，超出市场一致预期。"
        "云业务营业利润率提升至 18.4%，AI 算力需求维持高景气。"
        "搜索广告业务受 AI Overviews 带动实现稳健增长。"
        "管理层上调全年资本开支指引并宣布新一轮回购计划。"
        "这是一段超出字数限制或在结尾处没有标点符号的半句话内容将被完整截断在上一句句号处"
    )
    summary = extract_summary_lines(long_reply, max_chars=120)
    assert 3 <= len(summary) <= 6
    for line in summary:
        assert line.endswith("。")
        assert "半句话内容" not in line

    # Decimals, domains and link targets are not sentence ends.
    assert extract_summary_lines("净利润同比增长 10.5%。详见 [报告](https://example.com/report)。") == [
        "净利润同比增长 10.5%。",
        "详见 [报告](https://example.com/report)。",
    ]
    assert extract_summary_lines("营收增长。\n- 净利润同比增长 10.5%") == [
        "营收增长。",
        "- 净利润同比增长 10.5%",
    ]
    assert extract_summary_lines("营收超预期？！利润增长。") == ["营收超预期？！", "利润增长。"]

    msg_with_link = format_notify_message(
        classification,
        verdict_word="THESIS_STRENGTHENED",
        final_text=long_reply,
        thread_id="thread-789",
        frontend_base_url="https://dalton.example.com/",
        max_summary_chars=120,
    )
    lines_with_link = msg_with_link.splitlines()
    assert lines_with_link[0] == "GOOGL · 财报 T0 快讯"
    assert lines_with_link[1] == "结论：原看法增强"
    assert lines_with_link[-1] == "https://dalton.example.com/chat/t/thread-789"

    msg_without_link = format_notify_message(
        classification,
        verdict_word="THESIS_STRENGTHENED",
        final_text=long_reply,
        thread_id="thread-789",
        frontend_base_url="",
        max_summary_chars=120,
    )
    lines_without_link = msg_without_link.splitlines()
    assert not any("/chat/t/" in ln for ln in lines_without_link)


@pytest.mark.asyncio
async def test_retry_skips_a_deleted_parent_and_does_not_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retry re-reads deleted_at and marks the row skipped. It does not send."""
    import src.dalton.database.automation_recycle as recycle_mod

    class _State:
        mode = ""
        deleted_at: Any = None
        missing = False

    state = _State()
    queries: list[str] = []
    candidates: list[dict[str, Any]] = []

    fake_cursor = create_autospec(psycopg.AsyncCursor, instance=True)

    async def _execute(sql: Any, params: Any = None, **_kwargs: object) -> None:
        text = " ".join(str(sql).split())
        queries.append(text)
        if "FROM dalton_notify_deliveries" in text and "SELECT" in text:
            state.mode = "scan"
        elif "FROM dalton_data_task_defs" in text:
            state.mode = "defs"
        else:
            state.mode = "other"

    async def _fetchall() -> list[dict[str, Any]]:
        if state.mode == "scan":
            return list(candidates)
        return []

    async def _fetchone() -> dict[str, Any] | None:
        if state.mode != "defs" or state.missing:
            return None
        return {"deleted_at": state.deleted_at}

    async def _enter() -> Any:
        return fake_cursor

    async def _exit(*_args: object) -> None:
        return None

    fake_cursor.execute.side_effect = _execute
    fake_cursor.fetchall.side_effect = _fetchall
    fake_cursor.fetchone.side_effect = _fetchone
    fake_cursor.__aenter__.side_effect = _enter
    fake_cursor.__aexit__.side_effect = _exit
    fake_conn = create_autospec(psycopg.AsyncConnection, instance=True)
    fake_conn.cursor.return_value = fake_cursor

    @asynccontextmanager
    async def _db(_conn: Any = None):
        yield fake_conn

    monkeypatch.setattr(
        dispatch_mod,
        "get_db_connection",
        create_autospec(pool_mod.get_db_connection, side_effect=_db),
    )

    assert await dispatch_mod._retry_parent_is_deleted(
        {"automation_id": "auto-1", "payload_json": {}}
    ) is False
    assert not any("dalton_data_task_defs" in query for query in queries)

    state.missing = True
    assert await dispatch_mod._retry_parent_is_deleted(
        {"automation_id": "data:cn-leverage-daily", "payload_json": {}}
    ) is False
    state.missing = False
    state.deleted_at = datetime(2026, 11, 1, tzinfo=UTC)
    assert await dispatch_mod._retry_parent_is_deleted(
        {"automation_id": "data:cn-leverage-daily", "payload_json": {}}
    ) is True

    auto_id = str(uuid4())
    monkeypatch.setattr(
        recycle_mod,
        "automation_is_soft_deleted",
        create_autospec(recycle_mod.automation_is_soft_deleted, return_value=True),
    )
    candidates.extend(
        [
            {
                "execution_id": "exec-deleted-auto",
                "automation_id": auto_id,
                "user_id": "u-1",
                "channel": "feishu",
                "target": "feishu:user:ou_keep",
                "status": "failed",
                "attempt_count": 1,
                "payload_json": {"text": "report"},
            },
            {
                "execution_id": "exec-deleted-data",
                "automation_id": "data:cn-leverage-daily",
                "user_id": "u-1",
                "channel": "feishu",
                "target": "feishu:user:ou_keep",
                "status": "pending",
                "attempt_count": 1,
                "payload_json": {"route_key": "data:cn-leverage-daily", "text": "report"},
            },
        ]
    )
    marks: list[tuple[Any, ...]] = []

    async def _mark(execution_id, channel, target, **kwargs):
        marks.append((execution_id, kwargs.get("status"), kwargs.get("reason")))
        return True

    mark = create_autospec(mark_target_delivery, side_effect=_mark)
    post = create_autospec(
        post_notify_spec,
        return_value={"ok": True, "results": []},
    )
    sent = await retry_failed_notify_deliveries(
        **_route_retry_through(monkeypatch, post),
        mark_delivery_fn=mark,
        limit=5,
    )
    assert sent == 0
    post.assert_not_called()
    assert marks == [
        ("exec-deleted-auto", "skipped", "task_deleted"),
        ("exec-deleted-data", "skipped", "task_deleted"),
    ]


@pytest.mark.asyncio
async def test_retry_claim_fails_when_the_parent_is_deleted_after_the_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delete after the early check fails the claim, so the row is not sent."""
    import src.dalton.database.automation_recycle as recycle_mod

    auto_id = str(uuid4())
    job_key = "cn-leverage-daily"
    auto_target = "feishu:user:ou_auto"
    data_target = "feishu:user:ou_data"
    queries: list[str] = []
    claim_sqls: list[str] = []

    class _State:
        mode = ""
        sql = ""
        params: Any = None

    state = _State()
    candidates = [
        {
            "execution_id": "exec-raced-auto",
            "automation_id": auto_id,
            "user_id": "u-claim",
            "channel": "feishu",
            "target": auto_target,
            "status": "failed",
            "attempt_count": 1,
            "payload_json": {"text": "still due"},
            "automation_name": "Morning",
            "automation_metadata": {},
        },
        {
            "execution_id": "exec-live-data",
            "automation_id": f"data:{job_key}",
            "user_id": "u-claim",
            "channel": "feishu",
            "target": data_target,
            "status": "failed",
            "attempt_count": 1,
            "payload_json": {"route_key": f"data:{job_key}", "text": "still due"},
            "data_task_enabled": True,
            "data_task_notify_enabled": True,
        },
    ]

    fake_cursor = create_autospec(psycopg.AsyncCursor, instance=True)

    async def _execute(sql: Any, params: Any = None, **_kwargs: object) -> None:
        text = " ".join(str(sql).split())
        queries.append(text)
        state.sql = text
        state.params = params
        if "RETURNING attempt_count" in text and "UPDATE" in text:
            state.mode = "claim"
            claim_sqls.append(text)
        elif "data_task_enabled" in text and "dalton_notify_deliveries" in text:
            state.mode = "scan"
        elif (
            "SELECT" in text
            and "deleted_at" in text
            and "dalton_data_task_defs" in text
            and "UPDATE" not in text
        ):
            state.mode = "defs"
        else:
            state.mode = "other"

    async def _fetchall() -> list[dict[str, Any]]:
        if state.mode == "scan":
            # Rows saved by the gateway path carry ``transport=gateway``.
            return [
                {
                    "delivery_id": str(uuid4()),
                    **r,
                    "payload_json": {"transport": "gateway", **r["payload_json"]},
                }
                for r in candidates
            ]
        return []

    async def _fetchone() -> dict[str, Any] | None:
        if state.mode == "defs":
            return {"deleted_at": None}
        if state.mode != "claim":
            return None
        exec_id = str(state.params[0]) if state.params else ""
        guards_parent = (
            "deleted_at IS NULL" in state.sql
            and "automations" in state.sql
            and "dalton_data_task_defs" in state.sql
        )
        if not guards_parent:
            return {"attempt_count": 2, "payload_json": {"text": "still due"}}
        if exec_id == "exec-raced-auto":
            return None
        if exec_id == "exec-live-data":
            return {
                "attempt_count": 2,
                "payload_json": {
                    "route_key": f"data:{job_key}",
                    "text": "still due",
                },
            }
        return None

    async def _enter() -> Any:
        return fake_cursor

    async def _exit(*_args: object) -> None:
        return None

    fake_cursor.execute.side_effect = _execute
    fake_cursor.fetchall.side_effect = _fetchall
    fake_cursor.fetchone.side_effect = _fetchone
    fake_cursor.__aenter__.side_effect = _enter
    fake_cursor.__aexit__.side_effect = _exit
    fake_conn = create_autospec(psycopg.AsyncConnection, instance=True)
    fake_conn.cursor.return_value = fake_cursor

    @asynccontextmanager
    async def _db(_conn: Any = None):
        yield fake_conn

    monkeypatch.setattr(
        dispatch_mod,
        "get_db_connection",
        create_autospec(pool_mod.get_db_connection, side_effect=_db),
    )
    parent_deleted = create_autospec(
        recycle_mod.automation_is_soft_deleted,
        return_value=False,
    )
    monkeypatch.setattr(
        recycle_mod,
        "automation_is_soft_deleted",
        parent_deleted,
    )

    async def _post(targets, text, card=None, **_kwargs):
        return {
            "ok": True,
            "results": [{"target": target, "ok": True} for target in targets],
        }

    async def _mark(*_args, **_kwargs):
        return True

    async def _admin(_user_id: str | None = None) -> bool:
        return True

    post = create_autospec(post_notify_spec, side_effect=_post)
    mark = create_autospec(mark_target_delivery, side_effect=_mark)
    sent = await retry_failed_notify_deliveries(
        **_route_retry_through(monkeypatch, post),
        mark_delivery_fn=mark,
        resolve_enabled_fn=create_autospec(
            resolve_dalton_notify_enabled,
            return_value=True,
        ),
        resolve_overrides_fn=create_autospec(
            resolve_dalton_notify_overrides,
            return_value={},
        ),
        resolve_targets_fn=create_autospec(
            resolve_dalton_notify_targets,
            return_value=[auto_target, data_target],
        ),
        resolve_routes_fn=create_autospec(
            model_prefs_mod.resolve_dalton_notify_routes,
            return_value={
                f"automation:{auto_id}": [auto_target],
                f"data:{job_key}": [data_target],
            },
        ),
        is_admin_fn=create_autospec(_admin, return_value=True),
        limit=5,
    )

    assert parent_deleted.await_count == 1
    assert parent_deleted.await_args.args[0] == auto_id
    assert any(
        "UPDATE" not in query
        and "dalton_data_task_defs" in query
        and "deleted_at" in query
        for query in queries
    )
    assert claim_sqls
    for claim_sql in claim_sqls:
        assert "deleted_at IS NULL" in claim_sql
        assert "automations" in claim_sql
        assert "dalton_data_task_defs" in claim_sql
    assert sent == 1
    assert post.await_count == 1
    assert post.await_args.args[0] == [data_target]


def test_feishu_card_schema_2_0_real_sentences_truncation_and_behaviors_button() -> None:
    """Verify:
    - Verdict template color mapping.
    - Structured `##` sections are each truncated to <=320 chars and total body <=3000 chars.
    - Unstructured text NEVER fabricates fallback sentences or sources; missing sections are omitted;
      empty text produces only header + button.
    - Button uses Card 2.0 `behaviors: [{"type": "open_url", "default_url": ...}]` without top-level `url`.
    """
    assert map_verdict_to_header_template("THESIS_STRENGTHENED") == "green"
    assert map_verdict_to_header_template("THESIS_WEAKENED") == "red"
    assert map_verdict_to_header_template("THESIS_BROKEN") == "red"
    assert map_verdict_to_header_template("NO_CHANGE") == "blue"
    assert map_verdict_to_header_template("NEW_THESIS") == "purple"
    assert map_verdict_to_header_template(None) == "indigo"
    assert map_verdict_to_header_template("") == "indigo"

    c_earn = classify_automation_for_notify(
        {
            "name": "dalton-googl-earn-2026q1-t0",
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        }
    )
    assert c_earn is not None

    long_sec = "这是一句超过限制的详细财务分析结论。" * 30  # > 500 chars
    long_bullets = "\n".join(["- 这是一句超过限制的详细财务分析结论。"] * 30)
    structured_md = (
        f"## 结论\n{long_sec}\n\n"
        f"## 要点\n{long_bullets}\n\n"
        f"## 下一步验证\n{long_sec}\n\n"
        "## 来源\nAlphabet 2026Q1 10-Q 原始披露。"
    )

    sections = extract_card_sections(structured_md, classification=c_earn)
    assert [s[0] for s in sections] == ["结论", "要点", "下一步验证", "来源"]
    for _, sec_body in sections:
        assert len(sec_body) <= 320
    assert sum(len(s[1]) for s in sections) <= 3000
    assert sections[-1][1] == "Alphabet 2026Q1 10-Q 原始披露。"

    card_with_btn = build_feishu_notify_card(
        c_earn,
        verdict_word="THESIS_STRENGTHENED",
        final_text=structured_md,
        thread_id="th-card-1",
        frontend_base_url="https://dalton.example.com/",
        timestamp_str="2026-10-24 14:30",
    )
    assert card_with_btn["schema"] == "2.0"
    elements = card_with_btn["body"]["elements"]
    markdown_contents = [
        el["content"] for el in elements if el.get("tag") == "markdown"
    ]
    assert any(c.startswith("**下一步关注**\n") for c in markdown_contents)
    assert not any(c.startswith("**下一步验证**\n") for c in markdown_contents)
    btn_el = elements[-1]
    assert "url" not in btn_el
    assert btn_el == {
        "tag": "button",
        "text": {"tag": "plain_text", "content": "查看完整内容"},
        "type": "primary",
        "behaviors": [
            {
                "type": "open_url",
                "default_url": "https://dalton.example.com/chat/t/th-card-1",
            }
        ],
    }

    # Unstructured text with only 1 sentence: only "结论" appears; no fabricated "下一步验证" or "来源"
    one_sent_sections = extract_card_sections(
        "本季核心广告营收增速超市场一致预期。",
        classification=c_earn,
    )
    assert one_sent_sections == [("结论", "本季核心广告营收增速超市场一致预期。")]
    assert "跟踪" not in str(one_sent_sections)
    assert "Dalton 自动任务" not in str(one_sent_sections)

    # Unstructured text without headings: kept as a single "结论" section; no fabricated sections
    two_sent_sections = extract_card_sections(
        "本季核心广告营收增速超市场一致预期。云业务营业利润率创历史新高。",
        classification=c_earn,
    )
    assert two_sent_sections == [
        ("结论", "本季核心广告营收增速超市场一致预期。云业务营业利润率创历史新高。")
    ]

    # Empty text with frontend URL -> card has ONLY header and button (no markdown body elements)
    card_only_header_and_btn = build_feishu_notify_card(
        c_earn,
        verdict_word="THESIS_STRENGTHENED",
        final_text="",
        thread_id="th-empty-body",
        frontend_base_url="https://dalton.example.com",
        timestamp_str="2026-10-24 18:00",
    )
    assert card_only_header_and_btn["body"]["elements"] == [
        {
            "tag": "button",
            "text": {"tag": "plain_text", "content": "查看完整内容"},
            "type": "primary",
            "behaviors": [
                {
                    "type": "open_url",
                    "default_url": "https://dalton.example.com/chat/t/th-empty-body",
                }
            ],
        }
    ]


@pytest.mark.asyncio
async def test_bridge_feishu_card_and_discord_log_hygiene_never_logs_body_or_exception_string(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bridge = _make_bridge(tmp_path, monkeypatch)
    subprocess_secret = "feishu-app-secret-never-log-me-999"
    sensitive_message_body = "机密研报正文：GOOGL 核心客户未公开谈判细节绝不写进日志。"

    c_earn = classify_automation_for_notify(
        {
            "name": "dalton-googl-earn-2026q1-t0",
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        }
    )
    assert c_earn is not None
    card = build_feishu_notify_card(
        c_earn,
        verdict_word="THESIS_STRENGTHENED",
        final_text=sensitive_message_body,
        thread_id="th-1",
        frontend_base_url="https://dalton.example.com",
    )

    def _fake_subprocess_run(
        cmd: list[str],
        *,
        env: Any = None,
        capture_output: bool = True,
        text: bool = True,
        timeout: float = 15.0,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        _ = (env, capture_output, text, timeout, check)
        chat_id_idx = cmd.index("--chat-id")
        open_id = cmd[chat_id_idx + 1]
        if open_id == "ou_fail_card":
            return subprocess.CompletedProcess(
                cmd,
                returncode=1,
                stdout=f"stdout leak {subprocess_secret}",
                stderr=f"stderr leak {subprocess_secret}",
            )
        return subprocess.CompletedProcess(
            cmd,
            returncode=0,
            stdout=f'{{"status": "ok", "secret": "{subprocess_secret}"}}',
            stderr="",
        )

    run_spy = create_autospec(subprocess.run, side_effect=_fake_subprocess_run)
    monkeypatch.setattr(rb.subprocess, "run", run_spy)

    with caplog.at_level(logging.INFO):
        code, resp = await bridge.handle_notify(
            {
                "targets": [
                    "feishu:user:ou_ok_card",
                    "feishu:user:ou_fail_card",
                    "discord:user:11223344",
                ],
                "text": sensitive_message_body,
                "card": card,
            }
        )

    assert code == 200
    assert resp["ok"] is False
    assert resp["results"] == [
        {"target": "feishu:user:ou_ok_card", "channel": "feishu", "ok": True},
        {
            "target": "feishu:user:ou_fail_card",
            "channel": "feishu",
            "ok": False,
            "error": "exit_code=1",
        },
        {
            "target": "discord:user:11223344",
            "channel": "discord",
            "ok": False,
            "error": "unsupported_notify_channel",
        },
    ]

    # Assert message body and subprocess stdout/stderr secrets NEVER appear in logs
    assert sensitive_message_body not in caplog.text
    assert subprocess_secret not in caplog.text


def test_notify_preview_loads_real_result_excerpt_and_fails_without_sample(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify ``notify_preview.py``:
    - Opens and closes the backend pool via ``get_or_create_pool()`` + ``await pool.open()`` / ``await pool.close()``.
    - Queries ``result_excerpt`` (not ``excerpt``).
    - Exits non-zero (1) and prints the reason when the execution is missing and ``--sample`` is not passed.
    - Uses fixed sample only when ``--sample`` is explicitly passed, and prints the backend card JSON.
    """
    fake_pool = create_autospec(AsyncConnectionPool, instance=True)
    executed_sql: list[str] = []
    db_row: dict[str, Any] | None = {
        "conversation_thread_id": "th-db-real",
        "result_excerpt": "## 结论\n真实数据库行里的研报摘要。\n\n## 来源\nSEC 10-Q。",
    }

    fake_cursor = create_autospec(psycopg.AsyncCursor, instance=True)

    async def _cursor_aenter() -> Any:
        return fake_cursor

    async def _cursor_aexit(*args: object) -> None:
        _ = args

    async def _cursor_execute(sql: Any, params: Any = None, **kwargs: object) -> Any:
        _ = (params, kwargs)
        executed_sql.append(str(sql))

    async def _cursor_fetchone() -> dict[str, Any] | None:
        return db_row

    fake_cursor.__aenter__.side_effect = _cursor_aenter
    fake_cursor.__aexit__.side_effect = _cursor_aexit
    fake_cursor.execute.side_effect = _cursor_execute
    fake_cursor.fetchone.side_effect = _cursor_fetchone

    fake_conn = create_autospec(psycopg.AsyncConnection, instance=True)
    fake_conn.cursor.return_value = fake_cursor

    @asynccontextmanager
    async def _fake_get_db_conn(conn: Any = None):
        _ = conn
        yield fake_conn

    get_pool_spy = create_autospec(pool_mod.get_or_create_pool, return_value=fake_pool)
    get_db_conn_spy = create_autospec(
        pool_mod.get_db_connection, side_effect=_fake_get_db_conn
    )
    monkeypatch.setattr(pool_mod, "get_or_create_pool", get_pool_spy)
    monkeypatch.setattr(pool_mod, "get_db_connection", get_db_conn_spy)

    import src.dalton.database.verdicts as verdicts_mod
    from src.server import runtime as runtime_mod
    from src.server.services.automation_excerpt import RunAnswer, read_run_answer
    import src.server.utils.checkpointer as cp_mod

    verdict_spy = create_autospec(
        verdicts_mod.get_verdict_for_execution,
        return_value={"word": "THESIS_STRENGTHENED"},
    )
    monkeypatch.setattr(verdicts_mod, "get_verdict_for_execution", verdict_spy)

    fake_checkpointer = object()
    seen_checkpointers: list[Any] = []
    get_cp_spy = create_autospec(
        cp_mod.get_checkpointer, return_value=fake_checkpointer
    )
    open_cp_spy = create_autospec(
        cp_mod.open_checkpointer_pool, return_value=None
    )
    close_cp_spy = create_autospec(
        cp_mod.close_checkpointer_pool, return_value=None
    )
    monkeypatch.setattr(notify_preview, "get_checkpointer", get_cp_spy)
    monkeypatch.setattr(notify_preview, "open_checkpointer_pool", open_cp_spy)
    monkeypatch.setattr(notify_preview, "close_checkpointer_pool", close_cp_spy)

    # 0. Omitting --kind fails argparse validation even when --sample is set
    with pytest.raises(SystemExit) as missing_kind_exc:
        notify_preview.main(
            [
                "--automation",
                "dalton-googl-earn-2026q1-t0",
                "--execution",
                "exec-no-kind",
                "--sample",
            ]
        )
    assert missing_kind_exc.value.code == 2
    capsys.readouterr()

    # 1. Real DB execution record
    rc_ok = notify_preview.main(
        [
            "--automation",
            "dalton-googl-earn-2026q1-t0",
            "--kind",
            "earnings_t0",
            "--ticker",
            "GOOGL",
            "--execution",
            "exec-real-db-1",
            "--frontend-url",
            "https://dalton.example.com",
        ]
    )
    assert rc_ok == 0
    fake_pool.open.assert_awaited_once()
    fake_pool.close.assert_awaited_once()
    assert any("result_excerpt" in s for s in executed_sql)
    out_ok = capsys.readouterr().out
    assert '"schema": "2.0"' in out_ok
    assert "真实数据库行里的研报摘要。" in out_ok

    # 2. Missing execution record without --sample -> returns non-zero (1) and prints reason to stderr
    db_row = None
    rc_missing = notify_preview.main(
        [
            "--automation",
            "dalton-googl-earn-2026q1-t0",
            "--kind",
            "earnings_t0",
            "--ticker",
            "GOOGL",
            "--execution",
            "exec-missing-999",
        ]
    )
    assert rc_missing != 0
    err_missing = capsys.readouterr().err
    assert "exec-missing-999" in err_missing

    # 3. Explicit --sample -> uses sample text without querying DB and prints the card JSON
    rc_sample = notify_preview.main(
        [
            "--automation",
            "dalton-googl-earn-2026q1-t0",
            "--kind",
            "earnings_t0",
            "--ticker",
            "GOOGL",
            "--execution",
            "exec-sample-1",
            "--sample",
        ]
    )
    assert rc_sample == 0
    sample_out = capsys.readouterr().out
    assert '"schema": "2.0"' in sample_out

    # 4. Initializes checkpointer via get_checkpointer + open_checkpointer_pool, prefers full run answer
    #    via read_run_answer, closes checkpointer via close_checkpointer_pool, and on fallback prints
    #    "使用的是截断摘要，正文可能不完整" at the top of output.
    get_cp_spy.reset_mock()
    open_cp_spy.reset_mock()
    close_cp_spy.reset_mock()

    db_row = {
        "conversation_thread_id": "th-db-full",
        "conversation_response_id": "run-db-full",
        "result_excerpt": "## 结论\n截断摘要句。\n\n## 下一步验证\n1. 新确认（均为盘后发布",
    }
    full_reply_md = (
        "## 结论\n"
        "下周共有 6 家持仓公司发布财报，重点关注云与 AI 资本开支指引。\n\n"
        "## 下一步验证\n"
        "1. 新确认（均为盘后发布；盘后立即核对 8-K 与电话会纪要）。"
    )

    async def _fake_read_answer_ok(thread_id: str, run_id: str) -> RunAnswer:
        _ = (thread_id, run_id)
        seen_checkpointers.append(runtime_mod.checkpointer)
        return RunAnswer(text=full_reply_md, sent=None)

    read_answer_ok = create_autospec(
        read_run_answer,
        side_effect=_fake_read_answer_ok,
    )
    monkeypatch.setattr(notify_preview, "read_run_answer", read_answer_ok)

    rc_full = notify_preview.main(
        [
            "--automation",
            "dalton-earnings-calendar",
            "--kind",
            "calendar",
            "--execution",
            "657975ef-full",
            "--frontend-url",
            "https://dalton.example.com",
        ]
    )
    assert rc_full == 0
    get_cp_spy.assert_called_once()
    open_cp_spy.assert_awaited_once_with(fake_checkpointer)
    close_cp_spy.assert_awaited_once_with(fake_checkpointer)
    assert seen_checkpointers == [fake_checkpointer]
    read_answer_ok.assert_awaited_once_with("th-db-full", "run-db-full")
    captured_full = capsys.readouterr()
    assert "盘后立即核对 8-K 与电话会纪要" in captured_full.out
    assert "截断摘要句" not in captured_full.out
    assert "使用的是截断摘要" not in captured_full.out
    assert "使用的是截断摘要" not in captured_full.err

    # Fallback to result_excerpt when read_run_answer returns empty RunAnswer
    read_answer_empty = create_autospec(
        read_run_answer,
        return_value=RunAnswer(text=None, sent=None),
    )
    monkeypatch.setattr(notify_preview, "read_run_answer", read_answer_empty)

    rc_fallback = notify_preview.main(
        [
            "--automation",
            "dalton-earnings-calendar",
            "--kind",
            "calendar",
            "--execution",
            "657975ef-fallback",
            "--frontend-url",
            "https://dalton.example.com",
        ]
    )
    assert rc_fallback == 0
    read_answer_empty.assert_awaited_once_with("th-db-full", "run-db-full")
    captured_fallback = capsys.readouterr()
    assert "截断摘要句。" in captured_fallback.out
    assert "新确认（均为盘后发布" not in captured_fallback.out
    assert captured_fallback.out.splitlines()[0] == "使用的是截断摘要，正文可能不完整"

    # When conversation_response_id is empty, read_run_answer is NOT called and it falls back to result_excerpt
    read_answer_not_called = create_autospec(
        read_run_answer,
        return_value=RunAnswer(text=full_reply_md, sent=None),
    )
    monkeypatch.setattr(notify_preview, "read_run_answer", read_answer_not_called)
    db_row = {
        "conversation_thread_id": "th-db-no-run-id",
        "conversation_response_id": "",
        "result_excerpt": "## 结论\n无 run_id 的截断摘要句。\n\n## 下一步验证\n1. 未完待续",
    }
    rc_no_run_id = notify_preview.main(
        [
            "--automation",
            "dalton-earnings-calendar",
            "--kind",
            "calendar",
            "--execution",
            "657975ef-no-run-id",
            "--frontend-url",
            "https://dalton.example.com",
        ]
    )
    assert rc_no_run_id == 0
    read_answer_not_called.assert_not_called()
    captured_no_run_id = capsys.readouterr()
    assert "无 run_id 的截断摘要句。" in captured_no_run_id.out
    assert "未完待续" not in captured_no_run_id.out
    assert captured_no_run_id.out.splitlines()[0] == "使用的是截断摘要，正文可能不完整"


def test_card_section_sentence_boundary_truncation_and_half_sentence_omission() -> None:
    """Verify the simplified 5-rule line-based card extraction logic and all regression cases:
    1. Line-based: preserves headings, ordered/unordered lists, plain paragraphs, and inline bold (**...**).
    2. Section-based: splits by `## 结论` / `## 要点` / `## 下一步`(/`## 下一步验证`) / `## 来源`;
       when no headings exist, the entire text becomes the `结论` section.
    3. Length cap: adds lines in order; when a line does not fit, truncates that line at the last
       sentence-end punctuation (`。！？；.!?;`) within budget and appends `…`; if nothing remains after
       truncation, omits that line and ends the section.
    4. Truncated excerpt (`is_excerpt=True`): only drops the very last line unless it ends with
       sentence-end punctuation, right bracket, right quote, or `**`. Full reply (`is_excerpt=False`)
       always keeps the last line.
    5. Link handling: converts local/relative links to plain text and preserves `http(s)` links.
    """
    c_cal = classify_automation_for_notify(
        {
            "name": "dalton-earnings-calendar",
            "metadata": {"dalton_kind": "calendar"},
        }
    )
    assert c_cal is not None

    # Regression 1: `**营收增长。**`, `- **利润率**改善。`, `**营收增长。利润率改善。**` all preserved
    for line_case in ("**营收增长。**", "- **利润率**改善。", "**营收增长。利润率改善。**"):
        assert extract_card_sections(line_case, is_excerpt=False) == [("结论", line_case)]
        assert extract_card_sections(line_case, is_excerpt=True) == [("结论", line_case)]

    bold_md = (
        "## 结论\n"
        "**营收增长。**\n"
        "**营收增长。利润率改善。**\n\n"
        "## 要点\n"
        "- **利润率**改善。"
    )
    assert dict(extract_card_sections(bold_md, classification=c_cal, is_excerpt=False)) == {
        "结论": "**营收增长。**\n**营收增长。利润率改善。**",
        "要点": "- **利润率**改善。",
    }

    # Regression 2: Full reply containing only `- 净利润同比增长 10%` -> preserved
    assert extract_card_sections("- 净利润同比增长 10%", is_excerpt=False) == [
        ("结论", "- 净利润同比增长 10%")
    ]
    assert extract_card_sections("## 要点\n- 净利润同比增长 10%", is_excerpt=False) == [
        ("要点", "- 净利润同比增长 10%")
    ]

    # Regression 3: Full reply ending with `- 净利润同比增长 10%` -> preserved
    full_reply_trailing_lists_md = (
        "## 结论\n"
        "公司业绩稳健增长。\n\n"
        "## 要点\n"
        "1. 营业收入同比增长 15%\n"
        "- 净利润同比增长 10%"
    )
    assert dict(
        extract_card_sections(
            full_reply_trailing_lists_md,
            classification=c_cal,
            is_excerpt=False,
        )
    ) == {
        "结论": "公司业绩稳健增长。",
        "要点": "1. 营业收入同比增长 15%\n- 净利润同比增长 10%",
    }

    # Regression 4: `1. 营收增长。` -> preserved as ordered list item
    assert extract_card_sections("1. 营收增长。", is_excerpt=False) == [
        ("结论", "1. 营收增长。")
    ]
    assert extract_card_sections("## 要点\n1. 营收增长。", is_excerpt=False) == [
        ("要点", "1. 营收增长。")
    ]

    # Regression 5: Truncated excerpt ending with `- 广告变现效率环比改善，但二线平台单次点击成本仍在` -> dropped
    truncated_excerpt_md = (
        "## 结论\n"
        "下周重点跟踪科技股财报季表现。\n\n"
        "## 要点\n"
        "- 大型云厂商资本开支维持高景气度\n"
        "- 广告变现效率环比改善，但二线平台单次点击成本仍在"
    )
    assert dict(
        extract_card_sections(
            truncated_excerpt_md,
            classification=c_cal,
            is_excerpt=True,
        )
    ) == {
        "结论": "下周重点跟踪科技股财报季表现。",
        "要点": "- 大型云厂商资本开支维持高景气度",
    }
    assert (
        extract_card_sections(
            "- 广告变现效率环比改善，但二线平台单次点击成本仍在",
            is_excerpt=True,
        )
        == []
    )

    # Regression 6: Truncated excerpt `营收增长。**利润率仍在`:
    # - When it IS the last line: dropped as a whole line by Rule 4
    # - When it is NOT the last line: preserved verbatim
    assert extract_card_sections("营收增长。**利润率仍在", is_excerpt=True) == []
    assert extract_card_sections(
        "第一行完整结论。\n营收增长。**利润率仍在",
        is_excerpt=True,
    ) == [("结论", "第一行完整结论。")]
    assert extract_card_sections(
        "营收增长。**利润率仍在\n最后一行完整结论。",
        is_excerpt=True,
    ) == [("结论", "营收增长。**利润率仍在\n最后一行完整结论。")]
    assert extract_card_sections(
        "营收增长。**利润率仍在",
        is_excerpt=False,
    ) == [("结论", "营收增长。**利润率仍在")]

    # Regression 7: Real fixture from lead — both bullet points in `## 要点` MUST be preserved
    lead_real_fixture = (
        "## 结论\n"
        "财报日历周度刷新（2026-W43）已完成。\n\n"
        "## 要点\n"
        "- **GOOGL、MSFT 的前瞻改为周六补跑。** 标准的 T-3 时点是 10/23 08:00，排期时已经过了，周六跑完周一开盘前就能拿到前瞻。\n"
        "- **MSFT 快讯推迟到 20:00。** 默认是发布后 2.5 小时（18:30），会落在 17:30 开始的电话会中途，所以在 coverage.yaml 里把这个间隔改成 4 小时。"
    )
    assert dict(
        extract_card_sections(
            lead_real_fixture,
            classification=c_cal,
            is_excerpt=False,
        )
    ) == {
        "结论": "财报日历周度刷新（2026-W43）已完成。",
        "要点": (
            "- **GOOGL、MSFT 的前瞻改为周六补跑。** 标准的 T-3 时点是 10/23 08:00，排期时已经过了，周六跑完周一开盘前就能拿到前瞻。\n"
            "- **MSFT 快讯推迟到 20:00。** 默认是发布后 2.5 小时（18:30），会落在 17:30 开始的电话会中途，所以在 coverage.yaml 里把这个间隔改成 4 小时。"
        ),
    }

    # Regression 8: Over-length line truncated at the last sentence-end punctuation (`。！？；.!?;`) + `…`;
    # if nothing remains after truncation, the line is omitted and the section ends.
    overlong_md = (
        "## 结论\n"
        "第一句核心结论非常明确。第二句提出关键问题？第三句表达强烈确认！第四句补充并列分句说明；"
        "第五句是专门用来超过五十个字符上限的超长尾部完整句子内容所以一定会被截断在第四句分号之后。\n\n"
        "## 要点\n"
        "- 第一条完整的列表项内容（含括号说明）\n"
        "- 第二条完整的列表项内容（同比 +25%）\n"
        "- 第三条超长列表项内容会导致整节超出字数限制从而在上一条完整列表项边界处结束。\n\n"
        "## 下一步验证\n"
        "这是一整段没有任何标点符号而且长度超过五十个字符上限的超长行因为截完一个字都不剩所以整行都不放进卡片里"
    )
    sections = extract_card_sections(
        overlong_md,
        classification=c_cal,
        max_summary_chars=50,
    )
    sec_map = dict(sections)
    assert list(sec_map.keys()) == ["结论", "要点"]
    assert "下一步验证" not in sec_map

    concl = sec_map["结论"]
    assert len(concl) <= 50
    assert concl == (
        "第一句核心结论非常明确。第二句提出关键问题？第三句表达强烈确认！第四句补充并列分句说明；…"
    )
    assert "第五句" not in concl

    pts = sec_map["要点"]
    assert len(pts) <= 50
    assert pts == (
        "- 第一条完整的列表项内容（含括号说明）\n"
        "- 第二条完整的列表项内容（同比 +25%）"
    )
    assert "第三条超长列表项" not in pts

    # Regression 9: Real answer fixture from production execution 657975ef (inline constant, never read from .agy/)
    real_answer_w43_fixture = (
        "**财报日历周度刷新（2026-W43）已完成。** 覆盖池 4 家 Core 公司里，有 3 家会在未来 21 天内发布财报，日期都已由公司官方确认，9 条 T-3 / T0 / T+1 任务全部排好。日历在 [earnings_calendar.md](/home/workspace/Home/dalton/earnings_calendar.md)，台账在 [earnings-calendar.json](/home/workspace/Home/dalton/earnings-calendar.json)。\n"
        "\n"
        "**1. 新确认**（均为盘后发布；新闻稿没写到分钟的发布时点，按规则默认 16:00 ET）\n"
        "\n"
        "| 公司 | 财季 | 发布日 | 电话会 (ET) | 官方来源 |\n"
        "|---|---|---|---|---|\n"
        "| GOOGL | FY26Q3 | 10/28（周三） | 16:30 | [abc.xyz](https://abc.xyz/investor/news/news-details/2026/Alphabet-Announces-Date-of-Third-Quarter-2026-Financial-Results-Conference-Call-2026-8tpGZsLS6v/default.aspx) |\n"
        "| MSFT | FY27Q1 | 10/28（周三） | 17:30* | [microsoft.com](https://www.microsoft.com/en-us/investor/events/fy-2027/earnings-fy-2027-q1) |\n"
        "| AMZN | FY26Q3 | 10/29（周四） | 17:00 | [businesswire.com](https://www.businesswire.com/news/home/20261015676873/en/Amazon.com-to-Webcast-Third-Quarter-2026-Financial-Results-Conference-Call) |\n"
        "\n"
        '\\* 微软官方页面只写了日期。"盘后发布、17:30 电话会"来自检索摘要，与微软惯例一致。\n'
        "\n"
        "**任务时间表（美东时间，都在各公司工作区里运行）**\n"
        "\n"
        "| 任务 | GOOGL | MSFT | AMZN |\n"
        "|---|---|---|---|\n"
        "| T-3 前瞻 | 10/24（周六）10:00 | 10/24（周六）10:30 | 10/26（周一）08:00 |\n"
        "| T0 快讯 | 10/28 18:30 | 10/28 20:00 | 10/29 18:30 |\n"
        "| T+1 深度 | 10/29 20:00 | 10/29 20:00 | 10/30 20:00 |\n"
        "\n"
        "有两处没按默认规则排：\n"
        "- **GOOGL、MSFT 的前瞻改为周六补跑。** 标准的 T-3 时点是 10/23 08:00，排期时已经过了，周六跑完周一开盘前就能拿到前瞻。\n"
        "- **MSFT 快讯推迟到 20:00。** 默认是发布后 2.5 小时（18:30），会落在 17:30 开始的电话会中途，所以在 [coverage.yaml](/home/workspace/Home/dalton/coverage.yaml) 里把这个间隔改成 4 小时。\n"
        "\n"
        "**2. 未落库：无。** 扫描结果和台账一致，没有遗漏或日期不符。9 个任务文件逐个读回核对：都是一次性任务、状态正常、归属正确的公司工作区，换算成美东时间后的日期和时点也都对得上。\n"
        "\n"
        "**3. 解析失败行：无。**\n"
        "\n"
        '**4. 改期：无。** 不过 GOOGL、MSFT、AMZN 的议程原来写的是 Yahoo/MarketBeat 给的"待确认"日期，这次已按官方来源改为已确认。\n'
        "\n"
        "**5. 本周已发布、仍待官宣与缺工作区**\n"
        "- **本周已发布：** META FY26Q3 已于 10/21 盘后发布，台账已归档。\n"
        "- **仍待官宣：** 1 家，META FY26Q4，官方没有公布日期，也没有第三方给出的候选日期，所以不建任务、不按往年外推。\n"
        "- **缺工作区：** 无。\n"
        "\n"
        "**6. 扫描失败：无。**\n"
        "\n"
        "**运行中的假设和缺口**\n"
        "- **覆盖名单是重建的。** 原来的覆盖名单和台账文件都不存在，这次用覆盖看板（剔除 HOME 这个非公司条目）重建了 [coverage.yaml](/home/workspace/Home/dalton/coverage.yaml)，并新建了台账。\n"
        '- **议程同步方式和要求不一样。** 议程同步工具只能把事件追加为待验证问题，没法直接写进各公司议程的"财报事件"栏（watch.events）。\n'
        "- **五词结论没能记录。** Home 里没有 `knowledge_append_verdict` 工具，所以本轮的五词结论没写，信号 `weekly:2026-W43` 还没闭环。要么在 Home 开通这个工具，要么由公司工作区代为记录，才能关闭信号。\n"
        "\n"
        "下次刷新是 10/31 09:00（上海时间），届时会归档这三家的已发布财季，并复查 META FY26Q4 有没有官宣。\n"
    )
    w43_sections = extract_card_sections(
        real_answer_w43_fixture,
        classification=c_cal,
        is_excerpt=False,
    )
    expected_w43_first_para = (
        "**财报日历周度刷新（2026-W43）已完成。** 覆盖池 4 家 Core 公司里，有 3 家会在未来 21 天内发布财报，"
        "日期都已由公司官方确认，9 条 T-3 / T0 / T+1 任务全部排好。日历在 earnings_calendar.md，台账在 earnings-calendar.json。"
    )
    assert w43_sections == [("结论", expected_w43_first_para)]
    assert "|" not in w43_sections[0][1]
    assert "**1. 新确认**" not in w43_sections[0][1]

    # Regression 10: Lead-in line (`有两处没按默认规则排：`) + 2 list items:
    # - When all 3 fit: all 3 lines are present
    # - When budget only fits the lead-in line: all 3 lines are absent
    lead_in_and_list_md = (
        "有两处没按默认规则排：\n"
        "- 第一条调整说明。\n"
        "- 第二条调整说明。"
    )
    assert extract_card_sections(lead_in_and_list_md, max_summary_chars=100) == [
        ("结论", "有两处没按默认规则排：\n- 第一条调整说明。\n- 第二条调整说明。")
    ]
    assert extract_card_sections(lead_in_and_list_md, max_summary_chars=12) == []

    # Regression 11: Table block that does not fit -> NO `|` lines appear in the section
    table_over_budget_md = (
        "首段简短结论。\n\n"
        "| 公司 | 财季 | 发布日 | 电话会 (ET) |\n"
        "|---|---|---|---|\n"
        "| GOOGL | FY26Q3 | 10/28（周三） | 16:30 |"
    )
    table_sec = extract_card_sections(table_over_budget_md, max_summary_chars=40)
    assert table_sec == [("结论", "首段简短结论。")]
    assert "|" not in table_sec[0][1]

    # Regression 12: `abc.xyz`, `2.5 小时`, `[x](https://a.b/c.d)` are NOT treated as sentence-end
    # truncation points, while `。` in `增长。后面` IS a truncation point.
    punct_edge_md = (
        "增长。后面包含域名 abc.xyz 以及耗时 2.5 小时和链接 [x](https://a.b/c.d) 但直到超长结尾都没有句号"
    )
    assert extract_card_sections(punct_edge_md, max_summary_chars=55) == [
        ("结论", "增长。…")
    ]
    no_cjk_punct_md = (
        "这段文字只有域名 abc.xyz 以及耗时 2.5 小时和链接 [x](https://a.b/c.d) 没有任何句末标点符号所以超长时不会截在点上"
    )
    assert extract_card_sections(no_cjk_punct_md, max_summary_chars=55) == []

    # Regression 13 (Round 7 Item 1): Standalone bold subheading detection & never popping truncated blocks
    assert dispatch_mod._is_standalone_bold_subheading(
        "**1. 新确认**（均为盘后发布；…默认 16:00 ET）"
    ) is True
    assert dispatch_mod._is_standalone_bold_subheading(
        "**任务时间表（美东时间，都在各公司工作区里运行）**"
    ) is True
    assert dispatch_mod._is_standalone_bold_subheading(
        "**营收增长。** **利润率改善。**"
    ) is False
    assert dispatch_mod._is_standalone_bold_subheading(
        "**结论** 营收增长。"
    ) is False

    truncated_bold_lead_1 = extract_card_sections(
        "**核心结论。** " + "后续内容很长。" * 60
    )
    assert len(truncated_bold_lead_1) == 1
    assert truncated_bold_lead_1[0][1].startswith("**核心结论。** 后续内容很长。")
    assert truncated_bold_lead_1[0][1].endswith("…")

    assert extract_card_sections("**结论** 营收增长。" + "后续说明" * 100) == [
        ("结论", "**结论** 营收增长。…")
    ]
    assert extract_card_sections("**营收增长。** **利润率改善。**") == [
        ("结论", "**营收增长。** **利润率改善。**")
    ]

    # Regression 14 (Round 7 Item 2): Unclosed bold after truncation closes `**` before `…`
    long_bold_wrapped = "**" + "营收增长。" * 80 + "**"
    bold_trunc_sections = extract_card_sections(long_bold_wrapped)
    assert len(bold_trunc_sections) == 1
    bold_trunc_body = bold_trunc_sections[0][1]
    assert len(bold_trunc_body) <= 320
    assert bold_trunc_body.startswith("**营收增长。")
    assert bold_trunc_body.endswith("营收增长。**…")
    assert bold_trunc_body.count("**") == 2

    # Regression 15 (Round 7 Item 3): Nested brackets inside markdown link label
    assert extract_card_sections("详见 [报告[修订版]](/home/x.md)。") == [
        ("结论", "详见 报告[修订版]。")
    ]
    nested_link_overlong = (
        "前缀说明。[报告[修订版]。完整内容](https://example.com) " + "后续无标点超长文字" * 20
    )
    assert extract_card_sections(nested_link_overlong, max_summary_chars=30) == [
        ("结论", "前缀说明。…")
    ]
    assert extract_card_sections(
        "[报告[修订版]。完整内容](https://example.com) " + "后续无标点超长文字" * 20,
        max_summary_chars=30,
    ) == []


def test_calendar_excerpt_fixture_and_local_markdown_link_stripping() -> None:
    """Verify:
    - Sandbox paths (`/home/workspace/...`) and relative/local Markdown links are converted to plain text
      (keeping only link text), while `http(s)` links are preserved.
    - Unstructured excerpt without headings is placed in the `结论` section and respects Rule 3 & Rule 4.
    """
    c_cal = classify_automation_for_notify(
        {
            "name": "dalton-earnings-calendar",
            "metadata": {"dalton_kind": "calendar"},
        }
    )
    assert c_cal is not None

    calendar_excerpt = (
        "财报日历周度刷新（2026-W43）已完成。 "
        "覆盖池 4 家 Core 公司里，有 3 家会在未来 21 天内发布财报，日期都已由公司官方确认，"
        "9 条 T-3 / T0 / T+1 任务全部排好。"
        "日历在 [earnings_calendar.md](/home/workspace/Home/dalton/earnings_calendar.md)，"
        "台账在 [earnings-calendar.json](/home/workspace/Home/dalton/earnings-calendar.json)。\n"
        "1. 新确认（均为盘后发布；新闻稿没写到分钟的发布时点"
    )

    card = build_feishu_notify_card(
        c_cal,
        verdict_word="THESIS_INTACT",
        final_text=calendar_excerpt,
        thread_id="51c74434-70b9-4e11-885b-4bd6866a7852",
        frontend_base_url="https://dalton.example.com",
        is_excerpt=True,
    )
    md_elements = [
        el["content"]
        for el in card["body"]["elements"]
        if el.get("tag") == "markdown"
    ]
    assert len(md_elements) == 1
    assert md_elements[0].startswith("**结论**\n")
    assert "/home/workspace/" not in md_elements[0]
    assert "earnings_calendar.md" in md_elements[0]
    assert "earnings-calendar.json" in md_elements[0]
    assert "新确认（均为盘后发布" not in md_elements[0]

    # Verify full-answer text containing local and http(s) links
    answer_with_links_and_footnote = (
        "## 结论\n"
        "下周四家公司均在 [2026-04-29](/home/workspace/Home/dalton/2026-04-29.md) 盘后至 04-30 盘后集中披露，"
        "已写入 [earnings_calendar.md](/home/workspace/Home/dalton/earnings_calendar.md) 与 [本地相对路径](./notes/cal.md)。\n\n"
        "## 要点\n"
        "- 微软与 Meta 同日盘后披露，详见 [SEC 8-K](https://www.sec.gov/edgar/searchedgar/companysearch) 及 [IR 页面](http://ir.example.com/msft)。\n"
        '\\* 微软官方页面只写了日期。"盘后发布、17:30 电话会"来自检索摘要，与微软惯例一致。\n'
    )
    card_links = build_feishu_notify_card(
        c_cal,
        verdict_word="THESIS_INTACT",
        final_text=answer_with_links_and_footnote,
        thread_id="51c74434-70b9-4e11-885b-4bd6866a7852",
        frontend_base_url="https://dalton.example.com",
    )
    links_md = "\n".join(
        el["content"]
        for el in card_links["body"]["elements"]
        if el.get("tag") == "markdown"
    )
    assert "/home/workspace/" not in links_md
    assert "./notes/cal.md" not in links_md
    assert "earnings_calendar.md" in links_md
    assert "2026-04-29" in links_md
    assert "本地相对路径" in links_md
    assert "[SEC 8-K](https://www.sec.gov/edgar/searchedgar/companysearch)" in links_md
    assert "[IR 页面](http://ir.example.com/msft)" in links_md
    assert '\\* 微软官方页面只写了日期。"盘后发布、17:30 电话会"来自检索摘要，与微软惯例一致。' in links_md


@pytest.mark.asyncio
async def test_master_switch_default_false_and_error_log_hygiene(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_get_prefs = create_autospec(
        model_prefs_mod.get_user_preferences,
        return_value={"model_preference": {}, "other_preference": {}},
    )
    monkeypatch.setattr(model_prefs_mod, "get_user_preferences", mock_get_prefs)

    assert await resolve_dalton_notify_enabled("u-default") is False

    enabled_off_fn = create_autospec(resolve_dalton_notify_enabled, return_value=False)
    overrides_fn = create_autospec(resolve_dalton_notify_overrides, return_value={})
    targets_fn = create_autospec(
        resolve_dalton_notify_targets, return_value=["feishu:user:ou_analyst_a"]
    )
    claim_fn = create_autospec(claim_target_delivery, return_value=True)
    post_fn = create_autospec(post_notify_spec, return_value={"ok": True, "results": []})

    pushed = await on_automation_settled(
        automation={
            "name": "dalton-googl-earn-2026q1-t0",
            "user_id": "u-default",
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        },
        execution_id="exec-master-off",
        thread_id="th-master-off",
        final_text="谷歌 Q1 营收超预期。",
        resolve_enabled_fn=enabled_off_fn,
        resolve_overrides_fn=overrides_fn,
        resolve_targets_fn=targets_fn,
        claim_target_fn=claim_fn,
        post_notify_fn=post_fn,
    )
    assert pushed is False
    overrides_fn.assert_not_called()
    targets_fn.assert_not_called()
    claim_fn.assert_not_called()
    post_fn.assert_not_called()

    sensitive_body = "bridge-secret-token-leak-body-12345"
    enabled_on_fn = create_autospec(resolve_dalton_notify_enabled, return_value=True)
    verdict_fn = create_autospec(get_verdict_for_execution, return_value={"word": "THESIS_STRENGTHENED"})
    mark_fn = create_autospec(mark_target_delivery, return_value=None)
    post_err_fn = create_autospec(
        post_notify_spec,
        side_effect=RuntimeError(f"HTTP 500 body={sensitive_body}"),
    )
    with caplog.at_level(logging.ERROR):
        res_err = await on_automation_settled(
            automation={
                "name": "dalton-googl-earn-2026q1-t0",
                "user_id": "u-1",
                "metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
            },
            execution_id="exec-err-log",
            thread_id="th-err",
            final_text="谷歌 Q1 营收超预期。",
            resolve_enabled_fn=enabled_on_fn,
            resolve_overrides_fn=overrides_fn,
            resolve_targets_fn=targets_fn,
            get_verdict_fn=verdict_fn,
            claim_target_fn=claim_fn,
            mark_target_fn=mark_fn,
            post_notify_fn=post_err_fn,
        )
    assert res_err is False
    assert "RuntimeError" in caplog.text
    assert sensitive_body not in caplog.text


@pytest.mark.asyncio
async def test_per_task_overrides_and_shared_notify_state() -> None:
    for pushable_name, pushable_kind in (
        ("dalton-googl-earn-2026q1-t0", "earnings_t0"),
        ("dalton-nvda-earn-2026q1-tp1", "earnings_tp1"),
        ("dalton-tsla-move-down", "price_move"),
        ("dalton-msft-earn-2026q2-tm3", "earnings_tm3"),
        ("dalton-director-weekly", "director_weekly"),
        ("dalton-earnings-calendar", "calendar"),
    ):
        assert (
            is_automation_notify_enabled(
                {"name": pushable_name, "metadata": {"dalton_kind": pushable_kind}}, {}
            )
            is True
        )
    for non_pushable_name, non_pushable_kind in (
        ("dalton-googl-watch", "company_watch"),
        ("dalton-googl-delta", "weekly_delta"),
    ):
        assert (
            is_automation_notify_enabled(
                {
                    "name": non_pushable_name,
                    "metadata": {"dalton_kind": non_pushable_kind},
                },
                {},
            )
            is False
        )

    overrides = {
        "dalton-googl-earn-2026q1-t0": False,
        "category:price_move": False,
        "dalton-tsla-move-up": True,
    }
    assert resolve_automation_notify_state(
        {
            "name": "DALTON-GOOGL-EARN-2026Q1-T0",
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        },
        overrides,
    ) == ("earnings_t0", False, "task")
    assert resolve_automation_notify_state(
        {
            "name": "dalton-tsla-move-down",
            "metadata": {"dalton_kind": "price_move", "ticker": "TSLA"},
        },
        overrides,
    ) == ("price_move", False, "category")
    assert resolve_automation_notify_state(
        {
            "name": "dalton-tsla-move-up",
            "metadata": {"dalton_kind": "price_move", "ticker": "TSLA"},
        },
        overrides,
    ) == ("price_move", True, "task")

    now = datetime.now(UTC)
    base_fields = {
        "automation_id": uuid4(),
        "user_id": "u-1",
        "trigger_type": "cron",
        "cron_expression": "0 9 * * 1-5",
        "timezone": "America/New_York",
        "instruction": "Run check.",
        "thread_strategy": "new",
        "status": "active",
        "max_failures": 3,
        "failure_count": 0,
        "created_at": now,
        "updated_at": now,
    }
    resp_pushable = AutomationResponse.model_validate(
        {
            **base_fields,
            "name": "dalton-googl-earn-2026q1-t0",
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        }
    )
    assert resp_pushable.dalton_notify_category == "earnings_t0"
    assert resp_pushable.dalton_notify_effective is True
    assert resp_pushable.dalton_notify_source == "default"

    overrides_fn = create_autospec(
        resolve_dalton_notify_overrides,
        return_value={"dalton-googl-earn-2026q1-t0": False},
    )
    await populate_automation_notify_state(
        "u-1", [resp_pushable], resolve_overrides_fn=overrides_fn
    )
    assert resp_pushable.dalton_notify_effective is False
    assert resp_pushable.dalton_notify_source == "task"

    resp_non_pushable = AutomationResponse.model_validate(
        {
            **base_fields,
            "name": "dalton-googl-watch",
            "metadata": {"dalton_kind": "company_watch", "ticker": "GOOGL"},
        }
    )
    assert resp_non_pushable.dalton_notify_category is None
    assert resp_non_pushable.dalton_notify_effective is None
    assert resp_non_pushable.dalton_notify_source is None
    assert callable(claim_execution_notify)


@pytest.mark.asyncio
async def test_resolve_and_populate_automation_notify_state_custom_routed_and_business_tag() -> None:
    """Round 3 #3 & #4: custom automations with an explicit non-empty
    automation:<id> route return category='custom' and respect
    overrides['automation:<id>']; custom category maps to ('定时任务', 'indigo')."""
    from src.dalton.notify.dispatch import (
        NotifyClassification,
        build_feishu_notify_card,
        evaluate_user_notify_eligibility,
        map_category_to_business_tag,
        resolve_dalton_notify_routes,
    )

    assert map_category_to_business_tag("custom") == ("定时任务", "indigo")
    custom_card = build_feishu_notify_card(
        NotifyClassification(
            category="custom",
            label_zh="定时任务",
            scope="Morning Macro Digest",
        ),
        verdict_word=None,
        final_text="## 结论\n早报结论。",
        thread_id="th-custom",
        frontend_base_url="https://dalton.example.com",
    )
    assert (
        custom_card["header"]["text_tag_list"][0]["text"]["content"] == "定时任务"
    )

    custom_id = str(uuid4())
    custom_auto = {"automation_id": custom_id, "name": "Morning Macro Digest"}

    # Unrouted personal custom task defaults to ("custom", False, "default") so detail pane shows the toggle off;
    # explicit empty route [] -> ("custom", True, "default")
    assert resolve_automation_notify_state(custom_auto, {}, {}) == (
        "custom",
        False,
        "default",
    )
    assert resolve_automation_notify_state(
        custom_auto, {f"automation:{custom_id}": True}, {}
    ) == ("custom", True, "task")
    assert resolve_automation_notify_state(
        custom_auto, {}, {f"automation:{custom_id}": []}
    ) == ("custom", True, "default")
    assert resolve_automation_notify_state(
        custom_auto,
        {f"automation:{custom_id}": False},
        {f"automation:{custom_id}": []},
    ) == ("custom", False, "task")

    # Explicit non-empty route under automation:<id> -> ("custom", True, "default")
    routes = {f"automation:{custom_id}": ["feishu:chat:oc_macro"]}
    assert resolve_automation_notify_state(
        custom_auto,
        {"Morning Macro Digest": False},
        routes,
    ) == ("custom", True, "default")

    # Override under automation:<id> controls the switch
    assert resolve_automation_notify_state(
        custom_auto,
        {f"automation:{custom_id}": False},
        routes,
    ) == ("custom", False, "task")

    now = datetime.now(UTC)
    resp_custom = AutomationResponse.model_validate(
        {
            "automation_id": custom_id,
            "user_id": "u-1",
            "name": "Morning Macro Digest",
            "trigger_type": "cron",
            "cron_expression": "0 8 * * 1-5",
            "timezone": "Asia/Shanghai",
            "instruction": "Run morning macro digest.",
            "thread_strategy": "new",
            "status": "active",
            "max_failures": 3,
            "failure_count": 0,
            "created_at": now,
            "updated_at": now,
        }
    )
    overrides_fn = create_autospec(
        resolve_dalton_notify_overrides,
        return_value={f"automation:{custom_id}": False},
    )
    routes_fn = create_autospec(
        resolve_dalton_notify_routes,
        return_value=routes,
    )
    await populate_automation_notify_state(
        "u-1",
        [resp_custom],
        resolve_overrides_fn=overrides_fn,
        resolve_routes_fn=routes_fn,
    )
    assert resp_custom.dalton_notify_category == "custom"
    assert resp_custom.dalton_notify_effective is False
    assert resp_custom.dalton_notify_source == "task"
    assert resp_custom.dalton_notify_route_targets == ["feishu:chat:oc_macro"]

    # Empty route [] on custom task still populates category='custom' and route_targets=[], while delivery remains suppressed
    empty_routes_fn = create_autospec(
        resolve_dalton_notify_routes,
        return_value={f"automation:{custom_id}": []},
    )
    await populate_automation_notify_state(
        "u-1",
        [resp_custom],
        resolve_overrides_fn=create_autospec(
            resolve_dalton_notify_overrides, return_value={}
        ),
        resolve_routes_fn=empty_routes_fn,
    )
    assert resp_custom.dalton_notify_category == "custom"
    assert resp_custom.dalton_notify_effective is True
    assert resp_custom.dalton_notify_source == "default"
    assert resp_custom.dalton_notify_route_targets == []
    allowed_empty, reason_empty, targets_empty = (
        await evaluate_user_notify_eligibility(
            "u-1",
            custom_auto,
            resolve_enabled_fn=create_autospec(
                resolve_dalton_notify_enabled, return_value=True
            ),
            resolve_overrides_fn=create_autospec(
                resolve_dalton_notify_overrides, return_value={}
            ),
            resolve_targets_fn=create_autospec(
                resolve_dalton_notify_targets,
                return_value=["feishu:user:ou_me_1"],
            ),
            resolve_routes_fn=empty_routes_fn,
            is_admin_fn=create_autospec(
                resolve_dalton_notify_enabled, return_value=True
            ),
        )
    )
    assert (allowed_empty, reason_empty, targets_empty) == (
        False,
        "target_removed",
        [],
    )


@pytest.mark.asyncio
async def test_unrouted_personal_custom_task_populates_custom_default_off_and_excludes_patrols() -> None:
    """New personal custom tasks without routes return category='custom', effective=False,
    while the 4 background patrol patterns stay excluded (None, False, None)."""
    from src.dalton.notify.dispatch import (
        evaluate_user_notify_eligibility,
        resolve_dalton_notify_routes,
    )

    for patrol_name, patrol_kind in (
        ("dalton-nvda-watch", "company_watch"),
        ("dalton-nvda-delta", "weekly_delta"),
        ("dalton-director-daily", "director_daily"),
        ("dalton-data-health", "data_health"),
    ):
        assert resolve_automation_notify_state(
            {
                "automation_id": str(uuid4()),
                "name": patrol_name,
                "metadata": {"dalton_kind": patrol_kind},
            },
            {},
            {},
        ) == (None, False, None)

    now = datetime.now(UTC)
    new_custom_id = str(uuid4())
    resp_new = AutomationResponse.model_validate(
        {
            "automation_id": new_custom_id,
            "user_id": "u-1",
            "name": "My Daily Portfolio Check",
            "trigger_type": "cron",
            "cron_expression": "0 8 * * 1-5",
            "timezone": "Asia/Shanghai",
            "instruction": "Summarize portfolio moves.",
            "thread_strategy": "new",
            "status": "active",
            "max_failures": 3,
            "failure_count": 0,
            "created_at": now,
            "updated_at": now,
        }
    )
    await populate_automation_notify_state(
        "u-1",
        [resp_new],
        resolve_overrides_fn=create_autospec(
            resolve_dalton_notify_overrides, return_value={}
        ),
        resolve_routes_fn=create_autospec(
            resolve_dalton_notify_routes, return_value={}
        ),
    )
    assert resp_new.dalton_notify_category == "custom"
    assert resp_new.dalton_notify_effective is False
    assert resp_new.dalton_notify_source == "default"
    assert resp_new.dalton_notify_route_targets == []

    # Even if toggled on without a route, delivery stays gated until a route is saved.
    allowed, reason, targets = await evaluate_user_notify_eligibility(
        "u-1",
        {"automation_id": new_custom_id, "name": "My Daily Portfolio Check"},
        resolve_enabled_fn=create_autospec(
            resolve_dalton_notify_enabled, return_value=True
        ),
        resolve_overrides_fn=create_autospec(
            resolve_dalton_notify_overrides,
            return_value={f"automation:{new_custom_id}": True},
        ),
        resolve_targets_fn=create_autospec(
            resolve_dalton_notify_targets,
            return_value=["feishu:user:ou_me_1"],
        ),
        resolve_routes_fn=create_autospec(
            resolve_dalton_notify_routes, return_value={}
        ),
        is_admin_fn=create_autospec(
            resolve_dalton_notify_enabled, return_value=False
        ),
    )
    assert (allowed, reason, targets) == (False, "toggle_off", [])


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_body", [None, "", "   \n\t  "])
async def test_on_automation_settled_skips_empty_body_and_marks_skipped(
    empty_body: str | None,
) -> None:
    """When a completed run produces no body text, skip push and record skipped/empty_content."""
    from src.dalton.notify.dispatch import resolve_dalton_notify_routes

    claim_fn = create_autospec(claim_target_delivery, return_value=True)
    mark_fn = create_autospec(mark_target_delivery, return_value=True)
    post_fn = create_autospec(
        post_notify_spec,
        return_value={"ok": True, "results": [{"target": "feishu:user:ou_1", "ok": True}]},
    )

    pushed = await on_automation_settled(
        automation={
            "automation_id": str(uuid4()),
            "name": "dalton-googl-earn-2026q1-t0",
            "user_id": "u-1",
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "GOOGL"},
        },
        execution_id="exec-empty-body",
        thread_id="th-empty-body",
        final_text=empty_body,
        resolve_enabled_fn=create_autospec(
            resolve_dalton_notify_enabled, return_value=True
        ),
        resolve_overrides_fn=create_autospec(
            resolve_dalton_notify_overrides, return_value={}
        ),
        resolve_targets_fn=create_autospec(
            resolve_dalton_notify_targets, return_value=["feishu:user:ou_1"]
        ),
        resolve_routes_fn=create_autospec(
            resolve_dalton_notify_routes, return_value={}
        ),
        is_admin_fn=create_autospec(
            resolve_dalton_notify_enabled, return_value=False
        ),
        get_verdict_fn=create_autospec(get_verdict_for_execution, return_value=None),
        claim_target_fn=claim_fn,
        mark_target_fn=mark_fn,
        post_notify_fn=post_fn,
        frontend_url_fn=create_autospec(
            get_dalton_frontend_url, return_value="https://dalton.example.com"
        ),
    )

    assert pushed is False
    post_fn.assert_not_called()
    claim_fn.assert_awaited_once()
    mark_fn.assert_awaited_once()
    assert mark_fn.await_args.kwargs["status"] == "skipped"
    assert mark_fn.await_args.kwargs["error_code"] == "empty_content"
    assert mark_fn.await_args.kwargs["reason"] == "empty_content"
    assert mark_fn.await_args.kwargs["expected_status"] == "pending"



# DALTON-HOOK(company-automations): a saved report of a deleted automation is never claimed.
@pytest.mark.parametrize("source", ["automation_report", "automation_report_failure_alert"])
def test_saved_report_claim_requires_live_parent(monkeypatch, source):
    import contextlib

    from src.dalton.notify import dispatch as dispatch_mod

    executed: list[str] = []

    class _Cursor:
        async def execute(self, sql, params=None):
            executed.append(sql)

        async def fetchone(self):
            return None

    class _Conn:
        def cursor(self, row_factory=None):
            @contextlib.asynccontextmanager
            async def _cm():
                yield _Cursor()

            return _cm()

    @contextlib.asynccontextmanager
    async def _fake_connection(conn=None):
        yield _Conn()

    monkeypatch.setattr(dispatch_mod, "get_db_connection", _fake_connection)
    claimed, attempts = asyncio.run(
        dispatch_mod._claim_saved_delivery_source(
            "exec-1", "feishu", "chat:oc_x", source=source
        )
    )
    assert (claimed, attempts) == (False, None)
    sql = executed[0]
    assert "FROM automations AS a" in sql and "a.deleted_at IS NULL" in sql
    assert "[0-9a-f]{8}-[0-9a-f]{4}-" in sql


@pytest.mark.asyncio
async def test_card_limit_not_allowed_stops_retrying_and_records_execution_undelivered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import contextlib
    from unittest.mock import create_autospec

    from src.dalton.database import automation_reports as ar_mod
    from src.dalton.notify import dispatch as dispatch_mod
    from src.server.database import automation_executions as exec_db

    exec_uuid = "b8042763-1111-4222-8333-444455556666"
    target = "feishu:user:ou_richard"
    row_state: dict[str, Any] = {
        "execution_id": exec_uuid,
        "automation_id": "auto-digest",
        "channel": "feishu",
        "target": target,
        "status": "pending",
        "error_code": None,
        "attempt_count": 0,
        "payload_json": {
            "source": "automation_report",
            "content_kind": "cards",
            "cards": [{"schema": "2.0"}],
            "content_sha256": "0" * 64,
            "expected_item_count": 1,
            "failure_target_snapshot": [target],
        },
    }

    async def _fake_load_rows(_exec_id: str, **_kwargs: Any):
        return [dict(row_state)]

    async def _fake_auth(**_kwargs: Any):
        return {"authorized": True, "items": [{"existing_status": None}]}

    async def _fake_claim(_exec_id: str, _ch: str, _tgt: str, **_kwargs: Any):
        row_state["attempt_count"] += 1
        row_state["status"] = "pending"
        return True, row_state["attempt_count"]

    async def _fake_mark(
        _exec_id: str,
        _ch: str,
        _tgt: str,
        *,
        status: str,
        error_code: str | None = None,
        **_kwargs: Any,
    ) -> bool:
        row_state["status"] = status
        row_state["error_code"] = error_code
        return True

    async def _fake_reconcile(*_args: Any, **_kwargs: Any) -> bool:
        return False

    recorded_deliveries: list[tuple[str, list[dict[str, Any]]]] = []
    excerpt_updates: list[str] = []

    async def _fake_record_delivery(execution_id: str, delivery_result: list, *, conn=None) -> None:
        _ = conn
        recorded_deliveries.append((execution_id, list(delivery_result)))

    monkeypatch.setattr(
        exec_db,
        "record_delivery",
        create_autospec(exec_db.record_delivery, side_effect=_fake_record_delivery),
    )

    class _ExecCur:
        async def execute(self, sql, params=None):
            if "UPDATE automation_executions" in sql and params:
                excerpt_updates.append(str(params[0]))

        async def fetchone(self):
            return {"status": "completed"}

        async def fetchall(self):
            return []

    class _ExecConn:
        def cursor(self, row_factory=None):
            _ = row_factory

            @contextlib.asynccontextmanager
            async def _cm():
                yield _ExecCur()

            return _cm()

    @contextlib.asynccontextmanager
    async def _fake_exec_conn(conn=None):
        _ = conn
        yield _ExecConn()

    monkeypatch.setattr(dispatch_mod, "get_db_connection", _fake_exec_conn)

    gateway_calls: list[list[str]] = []

    async def _gateway_card_limit_refusal(targets, **_kwargs: Any):
        gateway_calls.append(list(targets))
        return {
            "ok": False,
            "status": "failed",
            "uncertain": False,
            "status_code": 400,
            "error_code": "not_allowed",
            "error_message": "Feishu outbound card exceeds 30720 byte card limit (35221 bytes)",
            "results": [
                {
                    "target": target,
                    "ok": False,
                    "status": "failed",
                    "error": "not_allowed",
                    "error_code": "not_allowed",
                    "error_message": "Feishu outbound card exceeds 30720 byte card limit (35221 bytes)",
                }
            ],
        }

    # First attempt: gateway rejects with not_allowed card limit -> marked card_limit_exceeded & execution updated
    res1 = await dispatch_mod.dispatch_automation_report(
        exec_uuid,
        load_rows_fn=_fake_load_rows,
        authorize_fn=_fake_auth,
        claim_fn=_fake_claim,
        mark_fn=_fake_mark,
        reconcile_row_fn=_fake_reconcile,
        notify_fn=_gateway_card_limit_refusal,
    )
    assert len(gateway_calls) == 1
    assert row_state["status"] == "failed"
    assert row_state["error_code"] == dispatch_mod.CARD_LIMIT_EXCEEDED_ERROR_CODE
    assert ar_mod.card_delivery_is_terminal(row_state, max_attempts=3) is True
    assert res1["delivery_confirmed"] is False
    assert recorded_deliveries and recorded_deliveries[-1][0] == exec_uuid
    assert recorded_deliveries[-1][1][0]["success"] is False
    assert "已生成但未送达" in recorded_deliveries[-1][1][0]["error"]
    assert excerpt_updates and "已生成但未送达" in excerpt_updates[-1]

    # Second attempt: card_limit_exceeded must NOT be retried even when attempt_count < max_attempts
    gateway_calls.clear()
    await dispatch_mod.dispatch_automation_report(
        exec_uuid,
        load_rows_fn=_fake_load_rows,
        authorize_fn=_fake_auth,
        claim_fn=_fake_claim,
        mark_fn=_fake_mark,
        reconcile_row_fn=_fake_reconcile,
        notify_fn=_gateway_card_limit_refusal,
    )
    assert gateway_calls == []
    assert row_state["attempt_count"] == 1

    # retry_failed_notify_deliveries SQL query must also exclude card_limit_exceeded rows
    retry_sql_log: list[tuple[str, Any]] = []

    class _RetryCur:
        async def execute(self, sql, params=None):
            retry_sql_log.append((str(sql), params))

        async def fetchall(self):
            return []

    class _RetryConn:
        def cursor(self, row_factory=None):
            _ = row_factory

            @contextlib.asynccontextmanager
            async def _cm():
                yield _RetryCur()

            return _cm()

    @contextlib.asynccontextmanager
    async def _fake_retry_conn(conn=None):
        _ = conn
        yield _RetryConn()

    monkeypatch.setattr(dispatch_mod, "get_db_connection", _fake_retry_conn)
    from src.dalton.database.data_task_notifications import (
        reconcile_uncertain_data_task_deliveries,
    )

    reconciler_stub = create_autospec(
        reconcile_uncertain_data_task_deliveries,
        return_value=0,
    )
    await dispatch_mod.retry_failed_notify_deliveries(
        reconcile_data_tasks_fn=reconciler_stub,
    )
    main_scan_calls = [
        (sql, params) for sql, params in retry_sql_log if "FROM dalton_notify_deliveries d" in sql
    ]
    assert main_scan_calls
    scan_sql, _scan_params = main_scan_calls[0]
    assert "COALESCE(d.error_code, '') NOT IN ('attempts_exhausted', 'card_limit_exceeded')" in scan_sql


@pytest.mark.asyncio
async def test_sync_terminal_undelivered_execution_queries_valid_d014_columns_and_logs_warning_on_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Real SQL path (rows=None) references only d014 columns and logs exception type on SQL error."""
    import contextlib
    import logging
    import re
    from pathlib import Path
    from unittest.mock import create_autospec

    import psycopg
    from src.dalton.notify import dispatch as dispatch_mod
    from src.server.database import automation_executions as exec_db

    # Parse column names directly from d014_notify_deliveries.py CREATE TABLE
    d014_path = (
        Path(__file__).resolve().parents[3]
        / "src/dalton/migrations/versions/d014_notify_deliveries.py"
    )
    d014_sql = d014_path.read_text(encoding="utf-8")
    table_match = re.search(
        r"CREATE TABLE IF NOT EXISTS dalton_notify_deliveries\s*\((.*?)\n\s*\)",
        d014_sql,
        re.DOTALL,
    )
    assert table_match is not None
    d014_columns: set[str] = set()
    for raw_line in table_match.group(1).splitlines():
        line = raw_line.strip()
        if not line or line.upper().startswith(("CHECK", "UNIQUE", "PRIMARY", "CONSTRAINT")):
            continue
        col = line.split()[0].strip(",")
        if col.isidentifier():
            d014_columns.add(col)
    assert {"delivery_id", "execution_id", "created_at", "status", "error_code", "payload_json"} <= d014_columns
    assert "id" not in d014_columns

    exec_uuid = "b8042763-1111-4222-8333-444455556666"
    captured_sql: list[tuple[str, Any]] = []
    recorded_deliveries: list[tuple[str, list[dict[str, Any]]]] = []

    cursor_double = create_autospec(psycopg.AsyncCursor, instance=True)

    async def _fake_execute(sql: Any, params: Any = None) -> None:
        captured_sql.append((" ".join(str(sql).split()), params))

    cursor_double.execute.side_effect = _fake_execute
    cursor_double.fetchone.return_value = {"status": "completed"}
    cursor_double.fetchall.return_value = [
        {
            "channel": "feishu",
            "target": "feishu:user:ou_richard",
            "status": "failed",
            "error_code": "card_limit_exceeded",
            "attempt_count": 1,
            "payload_json": {"source": "automation_report"},
        }
    ]

    conn_double = create_autospec(psycopg.AsyncConnection, instance=True)

    @contextlib.asynccontextmanager
    async def _cur_cm(*_a: Any, **_kw: Any):
        yield cursor_double

    conn_double.cursor.side_effect = _cur_cm

    @contextlib.asynccontextmanager
    async def _fake_conn(_conn: Any = None):
        yield conn_double

    monkeypatch.setattr(dispatch_mod, "get_db_connection", _fake_conn)

    async def _fake_record(eid: str, entries: list[dict[str, Any]], *, conn: Any = None) -> None:
        _ = conn
        recorded_deliveries.append((eid, entries))

    monkeypatch.setattr(
        exec_db,
        "record_delivery",
        create_autospec(exec_db.record_delivery, side_effect=_fake_record),
    )

    ok = await dispatch_mod.sync_terminal_undelivered_execution(exec_uuid)
    assert ok is True
    assert recorded_deliveries and recorded_deliveries[0][0] == exec_uuid
    select_sqls = [s for s, _p in captured_sql if "FROM dalton_notify_deliveries" in s]
    assert len(select_sqls) == 1
    sel = select_sqls[0]
    assert "ORDER BY created_at ASC, delivery_id ASC" in sel
    assert "ORDER BY created_at ASC, id" not in sel

    # Verify every bare column identifier referenced in SELECT/WHERE/ORDER BY exists in d014
    select_part = re.search(r"SELECT\s+(.*?)\s+FROM\s+dalton_notify_deliveries", sel, re.IGNORECASE)
    assert select_part is not None
    for col in [c.strip() for c in select_part.group(1).split(",")]:
        assert col in d014_columns, f"unknown column in SELECT: {col}"
    order_part = re.search(r"ORDER BY\s+(.*)$", sel, re.IGNORECASE)
    assert order_part is not None
    for term in [t.strip() for t in order_part.group(1).split(",")]:
        col = term.split()[0]
        assert col in d014_columns, f"unknown column in ORDER BY: {col}"
    for where_col in ("execution_id", "payload_json"):
        assert where_col in d014_columns

    # SQL error must not be swallowed silently: logs warning with exception type and returns False
    cursor_double.execute.side_effect = RuntimeError("column does not exist")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=dispatch_mod.logger.name):
        ok_err = await dispatch_mod.sync_terminal_undelivered_execution(exec_uuid)
    assert ok_err is False
    assert any(
        rec.levelno == logging.WARNING and "RuntimeError" in rec.getMessage()
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_completion_notify_card_strips_numeric_and_ticker_inline_code_but_keeps_snake_case() -> None:
    from src.dalton.notify.dispatch import resolve_dalton_notify_routes

    enabled_fn = create_autospec(resolve_dalton_notify_enabled, return_value=True)
    overrides_fn = create_autospec(resolve_dalton_notify_overrides, return_value={})
    targets_fn = create_autospec(
        resolve_dalton_notify_targets, return_value=["feishu:user:ou_analyst_inline"]
    )
    routes_fn = create_autospec(resolve_dalton_notify_routes, return_value={})
    verdict_fn = create_autospec(get_verdict_for_execution, return_value=None)
    claim_fn = create_autospec(claim_target_delivery, return_value=True)
    mark_fn = create_autospec(mark_target_delivery, return_value=None)
    post_fn = create_autospec(
        post_notify_spec,
        return_value={
            "ok": True,
            "results": [{"target": "feishu:user:ou_analyst_inline", "ok": True}],
        },
    )

    pushed = await on_automation_settled(
        automation={
            "name": "dalton-ant-earn-2026q3-t0",
            "user_id": "u-inline",
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "ANT"},
        },
        execution_id="exec-inline-1",
        thread_id="th-inline-1",
        final_text=(
            "## 结论\n"
            "`ANT` 季度收入同比 `+46.7%`，指标字段 `revenue_yoy_pct` 维持高位。\n"
            "## 要点\n"
            "- 核心收入 `16,956.0`，指引区间 `15%~18%`，口径见 `revenue_yoy_pct`。"
        ),
        resolve_enabled_fn=enabled_fn,
        resolve_overrides_fn=overrides_fn,
        resolve_targets_fn=targets_fn,
        resolve_routes_fn=routes_fn,
        get_verdict_fn=verdict_fn,
        claim_target_fn=claim_fn,
        mark_target_fn=mark_fn,
        post_notify_fn=post_fn,
        frontend_url_fn=lambda: "https://dalton.example.com",
    )
    assert pushed is True
    claim_payload = claim_fn.await_args.kwargs["payload"]
    card = claim_payload["card"]
    markdown_texts = [
        el["content"]
        for el in card["body"]["elements"]
        if el.get("tag") == "markdown" and isinstance(el.get("content"), str)
    ]
    joined = "\n".join(markdown_texts)
    assert "`+46.7%`" not in joined
    assert "`ANT`" not in joined
    assert "+46.7%" in joined
    assert "ANT" in joined
    assert "15%至18%" in joined
    assert "`revenue_yoy_pct`" in joined
    # Bridge send receives the exact normalized card as well.
    sent_card = (
        post_fn.await_args.kwargs["card"]
        if "card" in post_fn.await_args.kwargs
        else post_fn.await_args.args[2]
    )
    assert sent_card == card


def test_display_scope_only_maps_home_for_portfolio_review_categories() -> None:
    """Only portfolio-wide review tasks display Home as 全组合; custom and single-stock keep original."""
    from src.dalton.notify.dispatch import NotifyClassification

    weekly = NotifyClassification("director_weekly", "每周复盘", "Home")
    calendar = NotifyClassification("earnings_calendar", "财报日历周报", "Home")
    custom_home = NotifyClassification("custom", "定时任务", "Home")
    single_fallback = NotifyClassification("earnings_t0", "财报快讯", "Home")
    single_ticker = NotifyClassification("earnings_t0", "财报快讯", "TME")

    assert build_feishu_notify_card(weekly)["header"]["title"]["content"] == "全组合 · 每周复盘"
    assert (
        build_feishu_notify_card(calendar)["header"]["title"]["content"]
        == "全组合 · 财报日历周报"
    )
    assert (
        build_feishu_notify_card(custom_home)["header"]["title"]["content"]
        == "Home · 定时任务"
    )
    assert (
        build_feishu_notify_card(single_fallback)["header"]["title"]["content"]
        == "Home · 财报快讯"
    )
    assert (
        build_feishu_notify_card(single_ticker)["header"]["title"]["content"]
        == "TME · 财报快讯"
    )
    assert format_notify_message(weekly).splitlines()[0] == "全组合 · 每周复盘"
    assert format_notify_message(custom_home).splitlines()[0] == "Home · 定时任务"


def test_section_parsing_preserves_original_aliases_and_only_renames_card_display() -> None:
    """No new input heading aliases (e.g. 接下来看什么 stays in previous section); card displays 下一步关注."""
    md = (
        "## 结论\n核心结论。\n\n"
        "## 接下来看什么\n继续留在结论正文中。\n\n"
        "## 下一步验证\n关注下季财报指引。\n"
    )
    sections = extract_card_sections(md)
    assert [s[0] for s in sections] == ["结论", "下一步验证"]
    assert "## 接下来看什么" in sections[0][1]
    assert "继续留在结论正文中。" in sections[0][1]

    c_move = classify_automation_for_notify(
        {
            "name": "dalton-tme-move-up",
            "metadata": {"dalton_kind": "price_move", "ticker": "TME"},
        }
    )
    assert c_move is not None
    card = build_feishu_notify_card(c_move, verdict_word="NO_CHANGE", final_text=md)
    md_blocks = [
        el["content"]
        for el in card["body"]["elements"]
        if el.get("tag") == "markdown"
    ]
    assert any(b.startswith("**下一步关注**\n关注下季财报指引。") for b in md_blocks)
    assert not any(b.startswith("**下一步验证**\n") for b in md_blocks)


def test_classify_automation_strictly_uses_dalton_kind_and_metadata_ticker() -> None:
    """Classification and exclusion read only metadata.dalton_kind; task names never guess categories or tickers."""
    from src.dalton.autonomy.schedule import infer_dalton_kind_from_name
    from src.dalton.notify.dispatch import is_excluded_automation_for_notify

    # Renamed task with explicit metadata.dalton_kind classifies via dalton_kind (no name guess).
    c_renamed = classify_automation_for_notify(
        {
            "name": "custom-nvda-q3-flash",
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "NVDA"},
        }
    )
    assert c_renamed is not None
    assert c_renamed.category == "earnings_t0"
    assert c_renamed.label_zh == "财报 T0 快讯"
    assert c_renamed.scope == "NVDA"

    # When metadata.dalton_kind disagrees with task name, dalton_kind wins.
    c_override = classify_automation_for_notify(
        {
            "name": "dalton-googl-earn-2026q1-t0",
            "metadata": {"dalton_kind": "earnings_tp1", "ticker": "GOOGL"},
        }
    )
    assert c_override is not None
    assert c_override.category == "earnings_tp1"
    assert c_override.label_zh == "财报 T+1 深度"
    assert c_override.scope == "GOOGL"

    # Tagged automation is classified by dalton_kind even if its name looks like a watch task.
    c_tagged_watch_name = classify_automation_for_notify(
        {
            "name": "dalton-nvda-watch",
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "NVDA"},
        }
    )
    assert c_tagged_watch_name is not None
    assert c_tagged_watch_name.category == "earnings_t0"
    assert c_tagged_watch_name.scope == "NVDA"
    assert (
        is_excluded_automation_for_notify(
            {
                "name": "dalton-nvda-watch",
                "metadata": {"dalton_kind": "earnings_t0", "ticker": "NVDA"},
            }
        )
        is False
    )

    # Untagged tasks without metadata.dalton_kind are neither classified nor excluded by name.
    for untagged_name in (
        "dalton-nvda-watch",
        "dalton-nvda-delta",
        "dalton-director-daily",
        "dalton-data-health",
        "dalton-director-weekly",
        "dalton-earnings-calendar",
        "dalton-googl-earn-2026q1-t0",
        "dalton-tsla-move-up",
    ):
        assert classify_automation_for_notify({"name": untagged_name, "metadata": {}}) is None
        assert is_excluded_automation_for_notify({"name": untagged_name, "metadata": {}}) is False

    # Excluded or unrecognized dalton_kind never falls through to task name.
    assert (
        classify_automation_for_notify(
            {
                "name": "dalton-googl-earn-2026q1-t0",
                "metadata": {"dalton_kind": "company_watch"},
            }
        )
        is None
    )
    assert (
        is_excluded_automation_for_notify(
            {
                "name": "renamed-watch-task",
                "metadata": {"dalton_kind": "company_watch"},
            }
        )
        is True
    )
    assert (
        classify_automation_for_notify(
            {
                "name": "dalton-googl-earn-2026q1-t0",
                "metadata": {"dalton_kind": "unrecognized_kind"},
            }
        )
        is None
    )

    # Ticker is read only from metadata.ticker / task ticker field, never parsed from task name.
    c_no_ticker = classify_automation_for_notify(
        {
            "name": "dalton-tsla-move-up",
            "metadata": {"dalton_kind": "price_move"},
        }
    )
    assert c_no_ticker is not None
    assert c_no_ticker.category == "price_move"
    assert c_no_ticker.scope == "HOME"

    c_brk_b = classify_automation_for_notify(
        {
            "name": "custom-name",
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "brk-b"},
        }
    )
    assert c_brk_b is not None
    assert c_brk_b.category == "earnings_t0"
    assert c_brk_b.scope == "BRK-B"

    # Schedule-side inference stamps canonical dalton_kind for unambiguous managed dalton-* tasks only.
    assert infer_dalton_kind_from_name("dalton-nvda-earn-26q3-tm3") == "earnings_tm3"
    assert infer_dalton_kind_from_name("dalton-nvda-earn-26q3-t0") == "earnings_t0"
    assert infer_dalton_kind_from_name("dalton-nvda-earn-26q3-tp1") == "earnings_tp1"
    assert infer_dalton_kind_from_name("dalton-brk-b-earn-fy26q3-t0") == "earnings_t0"
    assert infer_dalton_kind_from_name("dalton-brk-b-move-up") == "price_move"
    assert infer_dalton_kind_from_name("dalton-tsla-move-up") == "price_move"
    assert infer_dalton_kind_from_name("dalton-earnings-calendar") == "calendar"
    assert infer_dalton_kind_from_name("dalton-director-weekly") == "director_weekly"
    assert infer_dalton_kind_from_name("dalton-sector-ai-agenda") == "sector_watch"
    assert infer_dalton_kind_from_name("dalton-sector-ai-delta") == "sector_delta"
    assert infer_dalton_kind_from_name("dalton-my-portfolio-watch") is None
    assert infer_dalton_kind_from_name("dalton-nvda-watch") is None
    assert infer_dalton_kind_from_name("dalton-nvda-delta") is None


@pytest.mark.asyncio
async def test_mark_target_delivery_preserves_rejection_details_on_retry_without_new_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later failed retry without new platform/message details (e.g. ConnectError) must keep
    the previously saved 200621 rejection details, while new details replace them."""
    from contextlib import asynccontextmanager

    from src.dalton.database import automation_reports as reports
    from src.dalton.notify import dispatch as notify_dispatch

    target = "feishu:chat:oc_preserve_200621"
    row: dict[str, Any] = {
        "execution_id": "exec-preserve-1",
        "channel": "feishu",
        "target": target,
        "status": "pending",
        "error_code": None,
        "attempt_count": 1,
        "payload_json": {
            "source": "automation_report",
            "report_run_id": "20261203-0800",
        },
    }
    executed_sqls: list[str] = []

    class _FakeCur:
        def __init__(self) -> None:
            self.rowcount = 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def execute(self, sql: str, params: tuple[Any, ...]) -> None:
            executed_sqls.append(sql)
            row["status"] = params[0]
            row["error_code"] = params[1]
            if "payload_json =" in sql:
                payload = dict(row.get("payload_json") or {})
                if "- 'last_platform_error_code'" in sql:
                    payload.pop("last_platform_error_code", None)
                if "- 'last_error_message'" in sql:
                    payload.pop("last_error_message", None)
                if "|| %s::jsonb" in sql:
                    patch_obj = getattr(params[2], "obj", params[2])
                    payload.update(patch_obj)
                row["payload_json"] = payload

    class _FakeConn:
        def cursor(self, **_kw):
            return _FakeCur()

    @asynccontextmanager
    async def _fake_get_db():
        yield _FakeConn()

    monkeypatch.setattr(notify_dispatch, "get_db_connection", _fake_get_db)

    # 1st attempt: rejected by Feishu 200621
    ok1 = await mark_target_delivery(
        "exec-preserve-1",
        "feishu",
        target,
        status="failed",
        error_code="unavailable",
        platform_error_code="200621",
        error_message="ErrCode: 200621; ErrMsg: parse card json err",
    )
    assert ok1 is True
    assert row["payload_json"]["last_platform_error_code"] == "200621"
    assert "parse card json err" in row["payload_json"]["last_error_message"]

    # 2nd attempt: ConnectError carries no new platform_error_code / error_message -> keep 200621
    ok2 = await mark_target_delivery(
        "exec-preserve-1",
        "feishu",
        target,
        status="failed",
        error_code="ConnectError",
    )
    assert ok2 is True
    assert "payload_json =" not in executed_sqls[-1]
    assert row["error_code"] == "ConnectError"
    assert row["payload_json"]["last_platform_error_code"] == "200621"
    entry = reports._target_status_entry(row)
    assert entry["platform_error_code"] == "200621"
    assert entry["error_message"] == "ErrCode: 200621; ErrMsg: parse card json err"

    # 3rd attempt: explicit new platform error replaces the old pair
    ok3 = await mark_target_delivery(
        "exec-preserve-1",
        "feishu",
        target,
        status="failed",
        error_code="invalid_request",
        platform_error_code="230001",
        error_message="ErrCode: 230001; ErrMsg: no permission",
    )
    assert ok3 is True
    assert "payload_json =" in executed_sqls[-1]
    entry3 = reports._target_status_entry(row)
    assert entry3["platform_error_code"] == "230001"
    assert entry3["error_message"] == "ErrCode: 230001; ErrMsg: no permission"
