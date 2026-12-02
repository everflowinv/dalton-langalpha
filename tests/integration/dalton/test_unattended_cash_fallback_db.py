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
from datetime import UTC, datetime, timedelta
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
import src.dalton.database.channel_gateway as channel_gateway_db_mod
import src.dalton.llm.unattended_cash_fallback as ucash_mod
import src.dalton.services.automation_subscription_fallback as auto_fb_mod
import src.server.database as _database_pkg
import src.server.database.runs.lifecycle as lifecycle_mod
from src.config.env import USD_TO_CREDITS_RATE
from src.dalton.budget.port import LOCAL_PORT
from src.dalton.budget.service import (
    _local_day_bounds,
    get_run_actual_cash_usd,
    get_run_charge_usd,
    reconcile_and_summarize_day,
    save_budget_settings,
)
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database.budget import reconcile_reservations_sql
from src.dalton.database.channel_gateway import authorize_and_claim_delivery
from src.dalton.llm.unattended_cash_fallback import (
    DAILY_ADMIN_NOTICE_KEY_PREFIX,
    build_daily_admin_notice_delivery_key,
    maybe_send_daily_admin_cash_fallback_notice,
)
from src.dalton.services.automation_subscription_fallback import (
    get_execution_fallback_notice,
)
from src.dalton.settings import get_dalton_config
from src.server.database import pool as pool_mod
from src.server.database.conversation import create_thread
from src.server.database.conversation.usage import create_usage_record
from src.server.database.runs.lifecycle import DuplicateRequestError, start_run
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
        channel_gateway_db_mod,
        auto_fb_mod,
        lifecycle_mod,
        ucash_mod,
        *(
            module
            for name, module in list(sys.modules.items())
            if name.startswith(("src.", "ptc_agent."))
            and getattr(module, "get_db_connection", None) is orig_gdc
        ),
    }

    async def _cleanup_ucash_channel_rows() -> None:
        async with (
            local_pool.connection(timeout=15) as cleanup_conn,
            cleanup_conn.transaction(),
            cleanup_conn.cursor() as cur,
        ):
            await cur.execute(
                "DELETE FROM dalton_channel_deliveries WHERE delivery_key LIKE %s",
                (f"{DAILY_ADMIN_NOTICE_KEY_PREFIX}%",),
            )
            await cur.execute(
                "DELETE FROM dalton_channel_identities WHERE user_id LIKE 'ucash-%'"
            )

    await _cleanup_ucash_channel_rows()

    try:
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(pool_mod, "get_db_connection_string", lambda: test_db_uri)
            )
            stack.enter_context(
                patch.object(pool_mod, "get_or_create_pool", lambda: local_pool)
            )
            for module in holders:
                if not hasattr(module, "get_db_connection"):
                    continue  # reads pool.get_db_connection at call time; covered by pool_mod
                stack.enter_context(
                    patch.object(module, "get_db_connection", _live_get_db_connection)
                )
            yield local_pool
    finally:
        await _cleanup_ucash_channel_rows()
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


async def test_shared_run_ref_conversion_checks_whole_reservation_and_keeps_flag_clean_on_denial(
    ucash_live_pool,
):
    """Item 3 (Codex High 2 / Grok High 1): converting a normal shared reservation to cash fallback
    checks the ENTIRE resulting reservation against the cash cap and never writes is_unattended_fallback on denial."""
    user_id = f"ucash-conv-{uuid.uuid4().hex[:10]}"
    await create_user(user_id=user_id, email=f"{user_id}@test.local", name="Conv User")

    # Case A: cash cap = $0.00, parent already holds a $1.00 normal reservation
    await save_budget_settings(
        user_id,
        daily_cap_usd=Decimal("100.00"),
        default_task_cap_usd=None,
        timezone_str="Asia/Shanghai",
        unattended_cash_daily_cap_usd=Decimal("0.00"),
    )
    parent_run = str(uuid.uuid4())
    v_normal = await LOCAL_PORT.acquire(
        user_id, parent_run, 0.0, 1.0, False, is_unattended_fallback=False
    )
    assert v_normal is not None and v_normal.granted is True

    v_conv_zero = await LOCAL_PORT.acquire(
        user_id, parent_run, 0.0, 1.0, False, is_unattended_fallback=True
    )
    assert v_conv_zero is not None and v_conv_zero.granted is False
    assert (v_conv_zero.quota or {}).get("is_unattended_fallback") is True

    async with pool_mod.get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT reserved_usd, is_unattended_fallback FROM dalton_budget_reservations WHERE run_ref = %s",
                (parent_run,),
            )
            row = await cur.fetchone()
            assert row is not None
            assert Decimal(str(row["reserved_usd"])) == Decimal("1.000000")
            assert row["is_unattended_fallback"] is False

    # Case B: cash cap = $0.20 (less than the existing $1.00 normal reservation) -> still denied, flag stays FALSE
    await save_budget_settings(
        user_id,
        daily_cap_usd=Decimal("100.00"),
        default_task_cap_usd=None,
        timezone_str="Asia/Shanghai",
        unattended_cash_daily_cap_usd=Decimal("0.20"),
    )
    v_conv_partial = await LOCAL_PORT.acquire(
        user_id, parent_run, 0.0, 1.0, False, is_unattended_fallback=True
    )
    assert v_conv_partial is not None and v_conv_partial.granted is False

    async with pool_mod.get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT is_unattended_fallback FROM dalton_budget_reservations WHERE run_ref = %s",
                (parent_run,),
            )
            row2 = await cur.fetchone()
            assert row2 is not None and row2["is_unattended_fallback"] is False

    # Case C: cash cap = $2.00 -> entire $1.00 reservation fits -> approved and stamped TRUE
    await save_budget_settings(
        user_id,
        daily_cap_usd=Decimal("100.00"),
        default_task_cap_usd=None,
        timezone_str="Asia/Shanghai",
        unattended_cash_daily_cap_usd=Decimal("2.00"),
    )
    v_conv_ok = await LOCAL_PORT.acquire(
        user_id, parent_run, 0.0, 1.0, False, is_unattended_fallback=True
    )
    assert v_conv_ok is not None and v_conv_ok.granted is True

    async with pool_mod.get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT reserved_usd, is_unattended_fallback FROM dalton_budget_reservations WHERE run_ref = %s",
                (parent_run,),
            )
            row3 = await cur.fetchone()
            assert row3 is not None
            assert Decimal(str(row3["reserved_usd"])) == Decimal("1.000000")
            assert row3["is_unattended_fallback"] is True


async def test_subagent_release_clears_unattended_fallback_flag_in_db(
    ucash_live_pool,
):
    """Item 4 (Grok High 2): releasing a failed subagent cash admission clears is_unattended_fallback in DB and frees cap."""
    user_id = f"ucash-subrel-{uuid.uuid4().hex[:10]}"
    await create_user(user_id=user_id, email=f"{user_id}@test.local", name="SubRel User")
    await save_budget_settings(
        user_id,
        daily_cap_usd=Decimal("100.00"),
        default_task_cap_usd=None,
        timezone_str="Asia/Shanghai",
        unattended_cash_daily_cap_usd=Decimal("1.00"),
    )

    run_ref = str(uuid.uuid4())
    v = await LOCAL_PORT.acquire(
        user_id, run_ref, 0.0, 1.0, False, is_unattended_fallback=True
    )
    assert v is not None and v.granted is True

    await LOCAL_PORT.release(
        user_id, run_ref, v.generation, clear_unattended_fallback=True
    )

    async with pool_mod.get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT state, is_unattended_fallback, settled_usd FROM dalton_budget_reservations WHERE run_ref = %s",
                (run_ref,),
            )
            row = await cur.fetchone()
            assert row is not None
            assert row["is_unattended_fallback"] is False
            assert row["state"] == "settled"
            assert Decimal(str(row["settled_usd"])) == Decimal("0")

    # Full $1.00 daily cash cap is still available for another run
    v_next = await LOCAL_PORT.acquire(
        user_id, str(uuid.uuid4()), 0.0, 1.0, False, is_unattended_fallback=True
    )
    assert v_next is not None and v_next.granted is True


async def test_cross_day_renewal_uses_original_budget_day_and_isolates_new_day(
    ucash_live_pool,
):
    """Item 5 (Codex High 4): renewing a reservation created yesterday locks/sums/writes on yesterday,
    never borrowing today's cap or racing with today's new runs."""
    user_id = f"ucash-xday-{uuid.uuid4().hex[:10]}"
    await create_user(user_id=user_id, email=f"{user_id}@test.local", name="XDay User")
    await save_budget_settings(
        user_id,
        daily_cap_usd=Decimal("100.00"),
        default_task_cap_usd=None,
        timezone_str="Asia/Shanghai",
        unattended_cash_daily_cap_usd=Decimal("2.00"),
    )
    today, _, _, _ = _local_day_bounds("Asia/Shanghai")
    yesterday = today - timedelta(days=1)
    y_run_live = str(uuid.uuid4())
    y_run_done = str(uuid.uuid4())

    # Seed yesterday with $2.00 already used ($1.00 settled + $1.00 open) -> yesterday cap ($2.00) is full
    async with pool_mod.get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO dalton_budget_reservations (
                    user_id, budget_day, run_ref, reserved_usd, observed_usd,
                    settled_usd, state, generation, expires_at, is_unattended_fallback
                )
                VALUES
                    (%s, %s, %s, 1.00, 1.00, 1.00, 'settled', 2, NOW() + INTERVAL '1 hour', TRUE),
                    (%s, %s, %s, 1.00, 0.80, NULL, 'open', 1, NOW() + INTERVAL '1 hour', TRUE)
                """,
                (user_id, yesterday, y_run_done, user_id, yesterday, y_run_live),
            )
        await conn.commit()

    # Renewing yesterday's run at spent=$1.00 must be evaluated against yesterday ($2.00/$2.00 -> DENIED),
    # NOT against today's empty $2.00 bucket!
    rate = float(USD_TO_CREDITS_RATE)
    v_renew = await LOCAL_PORT.acquire(
        user_id, y_run_live, 1.00 * rate, 1.0, False, is_unattended_fallback=True
    )
    assert v_renew is not None and v_renew.granted is False

    # Meanwhile, two new runs starting today each get $1.00 (full $2.00 cap on today)
    t_run1 = str(uuid.uuid4())
    t_run2 = str(uuid.uuid4())
    v_t1, v_t2 = await asyncio.gather(
        LOCAL_PORT.acquire(user_id, t_run1, 0.0, 1.0, False, is_unattended_fallback=True),
        LOCAL_PORT.acquire(user_id, t_run2, 0.0, 1.0, False, is_unattended_fallback=True),
    )
    assert v_t1 is not None and v_t1.granted is True
    assert v_t2 is not None and v_t2.granted is True

    async with pool_mod.get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT budget_day, reserved_usd FROM dalton_budget_reservations WHERE run_ref = %s",
                (y_run_live,),
            )
            y_row = await cur.fetchone()
            assert y_row is not None
            assert y_row["budget_day"] == yesterday
            assert Decimal(str(y_row["reserved_usd"])) == Decimal("1.000000")


async def test_start_txn_binds_reservation_and_released_orphan_counts_zero(
    ucash_live_pool,
):
    """Item 6 (Codex High 5): binding reservation into START txn prevents duplicate-request orphan reservations,
    and any released rowless reservation settles to $0.00 actual usage."""
    user_id = f"ucash-orphan-{uuid.uuid4().hex[:10]}"
    await create_user(user_id=user_id, email=f"{user_id}@test.local", name="Orphan User")
    ws = await create_workspace(user_id=user_id, name="Orphan WS")
    ws_id = str(ws["workspace_id"])
    thread_id = str(uuid.uuid4())
    await create_thread(
        conversation_thread_id=thread_id,
        workspace_id=ws_id,
        current_status="completed",
        msg_type="ptc",
    )
    await save_budget_settings(
        user_id,
        daily_cap_usd=Decimal("100.00"),
        default_task_cap_usd=None,
        timezone_str="Asia/Shanghai",
        unattended_cash_daily_cap_usd=Decimal("2.00"),
    )

    req_key = str(uuid.uuid4())
    run1 = str(uuid.uuid4())
    run2 = str(uuid.uuid4())

    async def _reserve_in_start(run_id_arg: str):
        async def _hook(conn):
            v = await LOCAL_PORT.acquire(
                user_id,
                run_id_arg,
                0.0,
                1.0,
                False,
                is_unattended_fallback=True,
                conn=conn,
            )
            assert v is not None and v.granted is True
        return _hook

    # 1) First START wins and atomically commits response + reservation
    await start_run(
        run_id=run1,
        thread_id=thread_id,
        request_key=req_key,
        user_id=user_id,
        before_commit=await _reserve_in_start(run1),
    )

    # 2) Duplicate request with same request_key loses START -> DuplicateRequestError, ZERO reservation for run2
    with pytest.raises(DuplicateRequestError):
        await start_run(
            run_id=run2,
            thread_id=thread_id,
            request_key=req_key,
            user_id=user_id,
            before_commit=await _reserve_in_start(run2),
        )

    async with pool_mod.get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT run_ref FROM dalton_budget_reservations WHERE user_id = %s",
                (user_id,),
            )
            refs = [str(r["run_ref"]) for r in await cur.fetchall()]
            assert refs == [run1]

    # 3) Separately, a released reservation with NO conversation_responses row settles to $0.00
    orphan_ref = str(uuid.uuid4())
    v_orphan = await LOCAL_PORT.acquire(
        user_id, orphan_ref, 0.0, 1.0, False, is_unattended_fallback=True
    )
    assert v_orphan is not None and v_orphan.granted is True
    await LOCAL_PORT.release(user_id, orphan_ref, v_orphan.generation)

    async with pool_mod.get_db_connection() as conn:
        async with conn.transaction():
            summary = await reconcile_and_summarize_day(conn, user_id)
            # Only run1 ($1.00) counts; released orphan settled to $0.00
            assert summary["_decimals"]["unattended_fallback_spent_usd"] == Decimal("1.000000")
            assert summary["_decimals"]["unattended_cash_remaining_usd"] == Decimal("1.000000")


async def test_daily_admin_notice_proactive_dm_authorizes_without_source_conversation(
    ucash_live_pool,
):
    """Item 8 (Codex Medium 1): daily admin notice authorizes through existing proactive DM path
    (kind='agent_send', target='feishu:@me') for company/cross-user tasks without any source conversation,
    and deduplicates on delivery_key."""
    admin_uid = f"ucash-admin-{uuid.uuid4().hex[:10]}"
    await create_user(user_id=admin_uid, email=f"{admin_uid}@test.local", name="Admin")
    async with pool_mod.get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO dalton_channel_identities (user_id, platform, platform_user_id)
                VALUES (%s, 'feishu', %s)
                """,
                (admin_uid, f"ou_{admin_uid}"),
            )
        await conn.commit()

    b_day, _, _, _ = _local_day_bounds("Asia/Shanghai")
    delivery_key = build_daily_admin_notice_delivery_key(
        b_day.isoformat(), COMPANY_SYSTEM_USER_ID
    )

    first = await authorize_and_claim_delivery(
        delivery_key=delivery_key,
        kind="agent_send",
        user_id=admin_uid,
        thread_id=None,
        run_id=None,
        platform="feishu",
        target="feishu:@me",
        has_non_empty_text=True,
        total_chunks=1,
        activity_origin="notification",
    )
    assert first["claim_status"] == "claimed", first
    assert first["platform"] == "feishu"
    assert first["target_address"] == "feishu:@me"
    assert first["recipient_id"] == f"ou_{admin_uid}"

    # Second claim with same delivery_key is deduplicated
    second = await authorize_and_claim_delivery(
        delivery_key=delivery_key,
        kind="agent_send",
        user_id=admin_uid,
        thread_id=None,
        run_id=None,
        platform="feishu",
        target="feishu:@me",
        has_non_empty_text=True,
        total_chunks=1,
        activity_origin="notification",
    )
    assert second["claim_status"] in ("in_flight_or_unknown", "duplicate"), second


async def test_summary_uses_actual_usage_not_reserved_and_detects_subagent_only_cash_fallback(
    ucash_live_pool,
    monkeypatch: pytest.MonkeyPatch,
):
    """Item 9 (Codex Medium 2 / Grok Medium 2): summary identifies subagent-only cash fallback
    from persisted reservations and reports settled actual usage ($0.06), never the $1.00 reservation."""
    monkeypatch.setenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", "1")
    get_dalton_config.cache_clear()
    try:
        user_id = f"ucash-sum-{uuid.uuid4().hex[:10]}"
        await create_user(user_id=user_id, email=f"{user_id}@test.local", name="Sum User")
        ws = await create_workspace(user_id=user_id, name="Sum WS")
        ws_id = str(ws["workspace_id"])
        thread_id = str(uuid.uuid4())
        await create_thread(
            conversation_thread_id=thread_id,
            workspace_id=ws_id,
            current_status="completed",
            msg_type="ptc",
        )
        await save_budget_settings(
            user_id,
            daily_cap_usd=Decimal("100.00"),
            default_task_cap_usd=None,
            timezone_str="Asia/Shanghai",
            unattended_cash_daily_cap_usd=Decimal("2.00"),
        )

        exec_id = str(uuid.uuid4())
        run_ref = str(uuid.uuid4())
        req_key = str(uuid.uuid4())

        # Main run has NO subscription_fallback metadata (subagent-only cash fallback)
        async with pool_mod.get_db_connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO conversation_responses (
                        conversation_response_id,
                        conversation_thread_id,
                        turn_index,
                        status,
                        metadata,
                        user_id,
                        request_key,
                        created_at
                    )
                    VALUES (%s, %s, 0, 'in_progress', %s::jsonb, %s, %s, NOW())
                    """,
                    (
                        run_ref,
                        thread_id,
                        f'{{"automation_execution_id": "{exec_id}"}}',
                        user_id,
                        req_key,
                    ),
                )
            await conn.commit()

        # Subagent acquired $1.00 open cash fallback reservation on parent run_ref
        v = await LOCAL_PORT.acquire(
            user_id, run_ref, 0.0, 1.0, False, is_unattended_fallback=True
        )
        assert v is not None and v.granted is True

        # Actual usage is $0.06 and run finalized, while reservation is still 'open' ($1.00)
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
                        "per_call_costs": [
                            {
                                "model_name": "deepseek-flash",
                                "billing_type": "platform",
                                "cost": "0.06",
                                "input_tokens": 2000,
                                "output_tokens": 500,
                            }
                        ]
                    },
                    "infrastructure_usage": {},
                    "token_credits": 60.0,
                    "infrastructure_credits": 0.0,
                    "total_credits": 60.0,
                    "is_byok": False,
                    "created_at": datetime.now(UTC),
                },
                conn=conn,
            )
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE conversation_responses
                    SET status = 'completed', usage_settled_at = NOW()
                    WHERE conversation_response_id = %s
                    """,
                    (run_ref,),
                )
            await conn.commit()

        # Summary must detect subagent cash fallback and show $0.06 (settling the $1.00 reservation), NEVER $1.00
        notice = await get_execution_fallback_notice(
            exec_id,
            thread_id=thread_id,
            run={"conversation_response_id": run_ref, "metadata": {"automation_execution_id": exec_id}},
            exec_row={"automation_execution_id": exec_id, "delivery": {}},
        )
        assert notice is not None
        # Subagent-only fallback records no turn-level selected model; the notice names the class, not a guessed model.
        assert "按量模型完成" in notice
        assert "$0.06" in notice
        assert "$1.00" not in notice

        actual = await get_run_actual_cash_usd(run_ref)
        assert actual == Decimal("0.060000")
    finally:
        get_dalton_config.cache_clear()
