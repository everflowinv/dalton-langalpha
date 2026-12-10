"""Card push against a real database: one batch per push id, resume mode,
gateway plan and dispatch, revocation at send time, and no automatic retry.

Uses the automation report fixtures (same seeded task, groups and pool).
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import pytest
from psycopg.rows import dict_row

from src.dalton import access_tiers
from src.dalton.channels.feishu import SENDER as FEISHU_SENDER
from src.dalton.database import automation_reports as reports
from src.dalton.database import data_task_notifications as dtn
from src.dalton.notify import dispatch as notify_dispatch
from src.dalton.notify.channel_transport import post_data_task_gateway_notify
from src.dalton.services import card_push
from src.dalton.services import report_delivery as report_delivery_svc
from tests.integration.dalton import test_automation_reports_db as _reports_db
from tests.integration.dalton.test_automation_reports_db import (
    World,
    _card,
    _patch_native_db,
    _plan_kwargs,
    _status,
    _submit,
)

pytestmark = pytest.mark.integration

# The seeded task, groups and pool of the automation report tests.
report_db_pool = _reports_db.report_db_pool
world = _reports_db.world


@pytest.fixture(autouse=True)
def _admin_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sender is an admin and a member of the seeded groups (no channel API call)."""
    monkeypatch.setattr(
        report_delivery_svc,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, return_value="admin"),
    )
    monkeypatch.setattr(
        FEISHU_SENDER,
        "member_identity",
        create_autospec(FEISHU_SENDER.member_identity, return_value="ou_example_sender"),
    )
    monkeypatch.setattr(
        FEISHU_SENDER,
        "check_group_sender",
        create_autospec(FEISHU_SENDER.check_group_sender, return_value=None),
    )


def _save(world: World, push_id: str, **overrides: Any):
    args: dict[str, Any] = {
        "push_id": push_id,
        "sender_user_id": world.owner,
        "thread_id": world.thread_id,
        "targets": [world.chat_a, world.chat_b],
        "cards": [_card("Push [10-K](https://example.com/msft/10k)")],
    }
    args.update(overrides)
    return card_push.save_card_push(**args)


async def _push_rows(world: World, push_id: str) -> list[dict[str, Any]]:
    async with world.pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT execution_id, automation_id, user_id, channel, target, status,
                       attempt_count, error_code, payload_json
                FROM dalton_notify_deliveries
                WHERE execution_id = %s
                ORDER BY target
                """,
                (push_id,),
            )
            return [dict(r) for r in await cur.fetchall()]


@pytest.mark.asyncio
async def test_same_push_id_saves_one_batch_and_a_new_body_conflicts(world: World) -> None:
    push_id = card_push.card_push_id(thread_id=world.thread_id, tool_call_id="call_1")
    world.execution_ids.append(push_id)
    first, second = await asyncio.gather(_save(world, push_id), _save(world, push_id))
    assert first["ok"] is True and second["ok"] is True
    assert sorted([first["created"], second["created"]]) == [False, True]
    assert first["content_sha256"] == second["content_sha256"]
    rows = await _push_rows(world, push_id)
    assert len(rows) == 2
    assert {r["target"] for r in rows} == {world.chat_a, world.chat_b}
    payload = rows[0]["payload_json"]
    assert payload["source"] == "card_push"
    assert payload["sender_user_id"] == world.owner
    assert payload["thread_id"] == world.thread_id
    assert payload["expected_item_count"] == 1
    assert set(payload["target_snapshot"]) == {world.chat_a, world.chat_b}
    assert all(r["automation_id"] is None and r["user_id"] == world.owner for r in rows)

    changed = await _save(world, push_id, cards=[_card("Another body")])
    assert changed["ok"] is False
    assert changed["code"] == "content_conflict"
    assert len(await _push_rows(world, push_id)) == 2


@pytest.mark.asyncio
async def test_resume_returns_the_saved_report_batch_and_writes_nothing(world: World) -> None:
    saved = await _submit(world)
    assert saved["ok"] is True
    push_id = card_push.card_push_id(
        automation_id=world.automation_id, report_run_id="digest-2026-11-10"
    )
    world.execution_ids.append(push_id)
    result = await _save(
        world,
        push_id,
        origin_automation_id=world.automation_id,
        origin_report_run_id="digest-2026-11-10",
    )
    assert result["ok"] is True
    assert result["code"] == "report_already_saved"
    assert result["created"] is False
    assert result["content_sha256"] == saved["content_sha256"]
    assert await _push_rows(world, push_id) == []


@pytest.mark.asyncio
async def test_resume_without_a_saved_report_records_the_origin(world: World) -> None:
    push_id = card_push.card_push_id(automation_id=world.automation_id, report_run_id="lost-run")
    world.execution_ids.append(push_id)
    result = await _save(
        world,
        push_id,
        origin_automation_id=world.automation_id,
        origin_report_run_id="lost-run",
    )
    assert result["ok"] is True and result["created"] is True
    rows = await _push_rows(world, push_id)
    assert len(rows) == 2
    assert all(r["automation_id"] == world.automation_id for r in rows)
    assert rows[0]["payload_json"]["origin_automation_id"] == world.automation_id
    assert rows[0]["payload_json"]["origin_report_run_id"] == "lost-run"


@pytest.mark.asyncio
async def test_original_run_does_not_resend_a_report_already_pushed_from_chat(
    world: World,
) -> None:
    push_id = card_push.card_push_id(
        automation_id=world.automation_id, report_run_id="digest-2026-11-10"
    )
    world.execution_ids.append(push_id)
    pushed = await _save(
        world,
        push_id,
        origin_automation_id=world.automation_id,
        origin_report_run_id="digest-2026-11-10",
    )
    assert pushed["ok"] is True and pushed["created"] is True
    pushed_cards = (await _push_rows(world, push_id))[0]["payload_json"]["cards"]

    resumed_run = await _submit(world, cards=pushed_cards)
    assert resumed_run["ok"] is True
    assert resumed_run["code"] == "resent_in_chat"
    assert resumed_run["push_id"] == push_id
    assert resumed_run["created"] is False
    assert not resumed_run.get("execution_id")
    expected_digest = reports.automation_report_content_sha256(
        profile="market-digest-am", content_kind="cards", cards=pushed_cards, failure_text=None
    )
    assert resumed_run["content_sha256"] == expected_digest

    status = await _status(world)
    assert status["ok"] is True
    assert status["found"] is True
    assert status["code"] == "resent_in_chat"
    assert status["push_id"] == push_id
    assert status["content_kind"] == "cards"
    assert status["content_sha256"] == expected_digest
    assert status["report_run_id"] == "digest-2026-11-10"
    assert status["status"] == "pending"
    assert status["delivery_confirmed"] is False
    async with world.pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT count(*) AS n FROM dalton_notify_deliveries
                WHERE automation_id = %s
                  AND COALESCE(payload_json->>'source', '') = 'automation_report'
                """,
                (world.automation_id,),
            )
            assert (await cur.fetchone())["n"] == 0


@pytest.mark.asyncio
async def test_original_run_with_a_different_body_conflicts_with_the_chat_resend(
    world: World,
) -> None:
    push_id = card_push.card_push_id(
        automation_id=world.automation_id, report_run_id="digest-2026-11-10"
    )
    world.execution_ids.append(push_id)
    pushed = await _save(
        world,
        push_id,
        cards=[_card("Card B")],
        origin_automation_id=world.automation_id,
        origin_report_run_id="digest-2026-11-10",
    )
    assert pushed["ok"] is True

    resumed_run = await _submit(world, cards=[_card("Card A")])
    assert resumed_run["ok"] is False
    assert resumed_run["code"] == "content_conflict"
    async with world.pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT count(*) AS n FROM dalton_notify_deliveries
                WHERE automation_id = %s
                  AND COALESCE(payload_json->>'source', '') = 'automation_report'
                """,
                (world.automation_id,),
            )
            assert (await cur.fetchone())["n"] == 0


def _push_gateway(world: World, calls: list[str]):
    async def _notify(
        targets: list[str],
        text: str = "",
        card: dict[str, Any] | None = None,
        *,
        images: list[dict[str, Any]] | None = None,
        run_id: str | None = None,
        gateway_url: str | None = None,
        service_token: str | None = None,
        timeout_s: float | None = None,
        http_client: Any = None,
    ) -> dict[str, Any]:
        calls.append(targets[0])
        rows = await card_push.load_card_push_rows(str(run_id))
        row = next(item for item in rows if item["target"] == targets[0])
        payload = row["payload_json"]
        async with world.pool.connection() as conn:
            async with conn.cursor() as cur:
                for key in payload["reconcile_delivery_keys"]:
                    await cur.execute(
                        """
                        INSERT INTO dalton_channel_deliveries (
                            delivery_key, kind, user_id, thread_id, run_id, execution_id,
                            is_current, has_non_empty_text, platform, target_address,
                            status, total_chunks, sent_chunks, platform_message_ids,
                            files_status, created_at, updated_at
                        )
                        VALUES (
                            %s, 'data_task', %s, NULL, %s, %s::uuid, FALSE, TRUE, %s, %s,
                            'sent', 0, 0, '[]'::jsonb, '[]'::jsonb, NOW(), NOW()
                        )
                        ON CONFLICT (delivery_key) DO UPDATE SET status = 'sent'
                        """,
                        (
                            key,
                            row["user_id"],
                            row["execution_id"],
                            row["execution_id"],
                            payload["reconcile_platform"],
                            payload["reconcile_canonical_target"],
                        ),
                    )
        return {
            "ok": True,
            "status": "sent",
            "results": [{"target": targets[0], "ok": True, "status": "sent"}],
        }

    return create_autospec(post_data_task_gateway_notify, side_effect=_notify)


@pytest.mark.asyncio
async def test_push_is_planned_and_sent_once_per_target(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_native_db(monkeypatch)
    push_id = str(uuid4())
    world.execution_ids.append(push_id)
    saved = await _save(world, push_id)
    assert saved["ok"] is True

    plan = await dtn.authorize_data_task_notification_plan(
        run_id=push_id, target=world.chat_a, **_plan_kwargs(world)
    )
    assert plan["authorized"] is True
    assert plan["run_id"] == push_id
    assert plan["owner_user_id"] == world.owner
    assert len(plan["items"]) == 1

    calls: list[str] = []
    sent = await card_push.dispatch_card_push(push_id, notify_fn=_push_gateway(world, calls))
    assert sent["status"] == "sent"
    assert sent["delivery_confirmed"] is True
    assert sorted(calls) == sorted([world.chat_a, world.chat_b])

    again = await card_push.dispatch_card_push(push_id, notify_fn=_push_gateway(world, calls))
    assert again["delivery_confirmed"] is True
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_gateway_refuses_after_the_group_is_unbound(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_native_db(monkeypatch)
    push_id = str(uuid4())
    world.execution_ids.append(push_id)
    assert (await _save(world, push_id))["ok"] is True
    async with world.pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM dalton_channel_chat_bindings WHERE chat_address = %s",
                (world.address_a,),
            )
    plan = await dtn.authorize_data_task_notification_plan(
        run_id=push_id, target=world.chat_a, **_plan_kwargs(world)
    )
    assert plan["authorized"] is False
    assert plan["code"] == "unauthorized_group"


@pytest.mark.asyncio
async def test_retry_worker_leaves_failed_push_rows_alone(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_native_db(monkeypatch)
    push_id = str(uuid4())
    world.execution_ids.append(push_id)
    assert (await _save(world, push_id))["ok"] is True
    async with world.pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE dalton_notify_deliveries
                SET status = 'failed', attempt_count = 1, error_code = 'target_failed',
                    updated_at = NOW() - INTERVAL '1 hour'
                WHERE execution_id = %s
                """,
                (push_id,),
            )
    seen: list[str] = []

    async def _record(*args: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append(str(kwargs.get("run_id") or ""))
        return {"ok": False, "status": "failed", "results": []}

    monkeypatch.setattr(
        notify_dispatch,
        "post_automation_gateway_notify",
        create_autospec(
            notify_dispatch.post_automation_gateway_notify, side_effect=_record
        ),
    )
    await notify_dispatch.retry_failed_notify_deliveries(
        data_task_notify_fn=create_autospec(post_data_task_gateway_notify, side_effect=_record),
        resolve_enabled_fn=world.resolve_enabled,
        resolve_overrides_fn=world.resolve_overrides,
        resolve_targets_fn=world.resolve_targets,
        resolve_routes_fn=world.resolve_routes,
        is_admin_fn=world.is_admin,
        limit=50,
    )
    assert push_id not in seen
    rows = await _push_rows(world, push_id)
    assert all(r["status"] == "failed" and r["attempt_count"] == 1 for r in rows)
