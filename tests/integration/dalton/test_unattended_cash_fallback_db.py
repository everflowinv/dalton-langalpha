"""Real PostgreSQL integration tests for unattended cash fallback (lane 148).

Covers:
1. 10 concurrent synchronous ``LOCAL_PORT.acquire(..., is_unattended_fallback=True)``
   calls against PostgreSQL advisory lock never exceed ``unattended_cash_daily_cap_usd``.
2. Duplicate submission protection (``uq_responses_request_key``) and repeated
   reconciliation (``reconcile_reservations_sql``) charge an unattended cash fallback
   run strictly once.
3. Primary-admin daily DM reminder deduplication via
   ``dalton_channel_deliveries.delivery_key`` primary key.

Run against a temporary *_test PostgreSQL database:
  TEST_DB_NAME=langalpha_test uv run pytest -m integration \
      tests/integration/dalton/test_unattended_cash_fallback_db.py -v
"""

from __future__ import annotations

import asyncio
import importlib
import pkgutil
import sys
import uuid
from contextlib import ExitStack, asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, create_autospec, patch

import httpx
import psycopg
import pytest
import pytest_asyncio
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

import src.dalton.budget.port as budget_port_mod
import src.dalton.budget.service as budget_service_mod
import src.dalton.database.budget as budget_db_mod
import src.dalton.llm.unattended_cash_fallback as ucash_mod
import src.server.database as _database_pkg
from src.config.env import USD_TO_CREDITS_RATE
from src.dalton.budget.port import LOCAL_PORT
from src.dalton.budget.service import (
    _local_day_bounds,
    get_run_charge_usd,
    reconcile_and_summarize_day,
    save_budget_settings,
)
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database.budget import reconcile_reservations_sql
from src.dalton.llm.unattended_cash_fallback import (
    build_daily_admin_notice_delivery_key,
    maybe_send_daily_admin_cash_fallback_notice,
)
from src.server.database import pool as pool_mod
from src.server.database.conversation import create_thread
from src.server.database.conversation.usage import create_usage_record
from src.server.database.user import create_user
from src.server.database.workspace import create_workspace

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def ucash_live_pool(
    dalton_schema,
    cleanup_dalton_tables,
    test_db_uri: str,
):
    """Open an AsyncConnectionPool on the test's live event loop for real multi-connection concurrency."""
    for _info in pkgutil.walk_packages(
        _database_pkg.__path__, prefix="src.server.database."
    ):
        importlib.import_module(_info.name)

    local_pool = AsyncConnectionPool(
        conninfo=test_db_uri,
        min_size=2,
        max_size=12,
        configure=pool_mod._configure_postgres_connection,
        check=AsyncConnectionPool.check_connection,
        kwargs=dict(pool_mod._CONNECTION_KWARGS),
        open=False,
    )
    await local_pool.open()
    await local_pool.wait()

    @asynccontextmanager
    async def _live_get_db_connection(conn=None):
        if conn is not None:
            yield conn
            return
        async with local_pool.connection(timeout=15) as owned:
            yield owned

    orig_gdc = pool_mod.get_db_connection
    holders = {
        pool_mod,
        budget_port_mod,
        budget_service_mod,
        budget_db_mod,
        ucash_mod,
        *(
            module
            for name, module in list(sys.modules.items())
            if name.startswith(("src.", "ptc_agent."))
            and getattr(module, "get_db_connection", None) is orig_gdc
        ),
    }

    with ExitStack() as stack:
        stack.enter_context(
            patch.object(pool_mod, "get_db_connection_string", lambda: test_db_uri)
        )
        stack.enter_context(
            patch.object(pool_mod, "get_or_create_pool", lambda: local_pool)
        )
        for module in holders:
            stack.enter_context(
                patch.object(module, "get_db_connection", _live_get_db_connection)
            )
        yield local_pool

    await local_pool.close()


async def test_concurrent_unattended_fallback_acquire_never_exceeds_daily_cap(
    ucash_live_pool,
):
    """10 concurrent synchronous LOCAL_PORT.acquire(..., is_unattended_fallback=True) calls
    under advisory lock strictly bound total reserved USD <= unattended_cash_daily_cap_usd ($2.00)."""
    user_id = f"ucash-conc-{uuid.uuid4().hex[:10]}"
    await create_user(user_id=user_id, email=f"{user_id}@test.local", name="Conc User")
    await save_budget_settings(
        user_id,
        daily_cap_usd=Decimal("100.00"),
        default_task_cap_usd=None,
        timezone_str="Asia/Shanghai",
        unattended_cash_daily_cap_usd=Decimal("2.00"),
    )

    run_refs = [str(uuid.uuid4()) for _ in range(10)]
    verdicts = await asyncio.gather(
        *(
            LOCAL_PORT.acquire(
                user_id,
                ref,
                0.0,
                1.0,
                False,
                is_unattended_fallback=True,
            )
            for ref in run_refs
        )
    )

    granted = [v for v in verdicts if v is not None and v.granted]
    denied = [v for v in verdicts if v is not None and not v.granted]
    assert len(granted) == 2
    assert len(denied) == 8
    assert all((v.quota or {}).get("type") == "dalton_daily_budget" for v in denied)

    async with pool_mod.get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT COUNT(*) AS cnt, COALESCE(SUM(reserved_usd), 0) AS total_reserved
                FROM dalton_budget_reservations
                WHERE user_id = %s AND is_unattended_fallback = TRUE
                """,
                (user_id,),
            )
            row = await cur.fetchone()
            assert row is not None
            assert int(row["cnt"]) == 2
            assert Decimal(str(row["total_reserved"])) <= Decimal("2.000000")
            assert Decimal(str(row["total_reserved"])) == Decimal("2.000000")


async def test_duplicate_submission_and_reconcile_charge_strictly_once(
    ucash_live_pool,
):
    """Duplicate request_key is rejected by uq_responses_request_key and repeated reconcile charges $0.06 once."""
    user_id = f"ucash-once-{uuid.uuid4().hex[:10]}"
    await create_user(user_id=user_id, email=f"{user_id}@test.local", name="Once User")
    ws = await create_workspace(user_id=user_id, name="Once WS")
    ws_id = str(ws["workspace_id"])
    thread_id = str(uuid.uuid4())
    await create_thread(
        conversation_thread_id=thread_id,
        workspace_id=ws_id,
        current_status="in_progress",
        msg_type="ptc",
    )
    await save_budget_settings(
        user_id,
        daily_cap_usd=Decimal("100.00"),
        default_task_cap_usd=None,
        timezone_str="Asia/Shanghai",
        unattended_cash_daily_cap_usd=Decimal("2.00"),
    )

    run_ref = str(uuid.uuid4())
    req_key = str(uuid.uuid4())

    # 1) Pre-dispatch synchronous reservation
    verdict = await LOCAL_PORT.acquire(
        user_id, run_ref, 0.0, 1.0, False, is_unattended_fallback=True
    )
    assert verdict is not None and verdict.granted is True

    # 2) Persist response with UUID request_key (born 'in_progress' per lifecycle guard,
    #    then transitioned to 'completed' so the thread's in_progress slot is clear);
    #    duplicate submission with same request_key fails uq_responses_request_key.
    async with pool_mod.get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO conversation_responses (
                    conversation_response_id,
                    conversation_thread_id,
                    turn_index,
                    status,
                    user_id,
                    request_key,
                    created_at
                )
                VALUES (%s, %s, 0, 'in_progress', %s, %s, NOW())
                """,
                (run_ref, thread_id, user_id, req_key),
            )
            await cur.execute(
                """
                UPDATE conversation_responses
                SET status = 'completed'
                WHERE conversation_response_id = %s
                """,
                (run_ref,),
            )
        await conn.commit()

    with pytest.raises(psycopg.errors.UniqueViolation) as exc_info:
        async with pool_mod.get_db_connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO conversation_responses (
                        conversation_response_id,
                        conversation_thread_id,
                        turn_index,
                        status,
                        user_id,
                        request_key,
                        created_at
                    )
                    VALUES (%s, %s, 1, 'in_progress', %s, %s, NOW())
                    """,
                    (str(uuid.uuid4()), thread_id, user_id, req_key),
                )
    assert exc_info.value.diag.constraint_name == "uq_responses_request_key"

    # 3) Record $0.06 deepseek-flash usage and stamp usage_settled_at
    async with pool_mod.get_db_connection() as conn:
        await create_usage_record(
            {
                "conversation_usage_id": str(uuid.uuid4()),
                "conversation_response_id": run_ref,
                "user_id": user_id,
                "conversation_thread_id": thread_id,
                "workspace_id": ws_id,
                "msg_type": "ptc",
                "status": "completed",
                "token_usage": {
                    "by_model": {
                        "deepseek-flash": {
                            "input_tokens": 5000,
                            "output_tokens": 1000,
                            "total_cost": 0.06,
                            "rates": [{"billing_type": "byok"}],
                        }
                    },
                    "per_call_costs": [
                        {
                            "model_name": "deepseek-flash",
                            "billing_type": "byok",
                            "cost": "0.06",
                            "input_tokens": 5000,
                            "output_tokens": 1000,
                        }
                    ],
                },
                "infrastructure_usage": {},
                "token_credits": 0.0,
                "infrastructure_credits": 0.0,
                "total_credits": 0.0,
                "is_byok": True,
                "created_at": datetime.now(UTC),
            },
            conn=conn,
        )
        async with conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE conversation_responses
                SET usage_settled_at = NOW(),
                    metadata = COALESCE(metadata, '{}'::jsonb) || jsonb_build_object(
                        'dalton_finalized_at',
                        to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')
                    )
                WHERE conversation_response_id = %s
                """,
                (run_ref,),
            )
        await conn.commit()

    # 4) Run reconcile twice and verify single exact $0.06 charge (never double-counted)
    rate = Decimal(str(USD_TO_CREDITS_RATE))
    for _ in range(2):
        async with pool_mod.get_db_connection() as conn:
            async with conn.transaction():
                await reconcile_reservations_sql(conn, user_id, rate)
                summary = await reconcile_and_summarize_day(conn, user_id)
                assert summary["_decimals"]["settled_usd"] == Decimal("0.060000")
                assert summary["_decimals"]["unreserved_usage_usd"] == Decimal("0")
                assert summary["_decimals"]["unattended_fallback_spent_usd"] == Decimal("0.060000")
                assert summary["_decimals"]["unattended_cash_remaining_usd"] == Decimal("1.940000")

    charge = await get_run_charge_usd(run_ref)
    assert charge == Decimal("0.060000")


async def test_daily_admin_notice_deduplicates_on_channel_deliveries_pk(
    ucash_live_pool,
):
    """Once delivery_key exists in dalton_channel_deliveries, subsequent triggers on the same day do not resend."""
    b_day, _, _, _ = _local_day_bounds("Asia/Shanghai")
    delivery_key = build_daily_admin_notice_delivery_key(
        b_day.isoformat(), COMPANY_SYSTEM_USER_ID
    )

    async with pool_mod.get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO dalton_channel_deliveries (
                    delivery_key, kind, user_id, platform, target_address, status
                )
                VALUES (%s, 'notice', 'admin-1', 'feishu', 'feishu:@me', 'sent')
                ON CONFLICT (delivery_key) DO NOTHING
                """,
                (delivery_key,),
            )
        await conn.commit()

    mock_http = create_autospec(httpx.AsyncClient, instance=True)
    mock_http.post = AsyncMock()
    with patch("src.dalton.llm.unattended_cash_fallback.has_capability", return_value=True):
        res = await maybe_send_daily_admin_cash_fallback_notice(
            subject_id=COMPANY_SYSTEM_USER_ID,
            task_label="美股盘前异动扫描",
            http_client=mock_http,
        )

    assert res["sent"] is False
    assert res["duplicate"] is True
    assert res["delivery_key"] == delivery_key
    mock_http.post.assert_not_awaited()
