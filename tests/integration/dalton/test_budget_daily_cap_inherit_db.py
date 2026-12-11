"""Real PostgreSQL: a member with no saved daily cap follows the team default (d079).

Run against a *_test database (TEST_DB_* or DALTON_TEST_PG_DSN), e.g.
  TEST_DB_NAME=lane469_test uv run pytest -m integration \
      tests/integration/dalton/test_budget_daily_cap_inherit_db.py -v
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from psycopg.rows import dict_row

import src.dalton.budget.service as budget_service
import src.dalton.budget.team_defaults as team_defaults

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _alembic_cfg(test_db_uri: str) -> Config:
    root = Path(__file__).resolve().parents[3]
    cfg = Config(str(root / "src" / "dalton" / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "src" / "dalton" / "migrations"))
    sa_url = test_db_uri.replace("postgresql://", "postgresql+psycopg://", 1)
    cfg.set_main_option("sqlalchemy.url", sa_url.replace("%", "%%"))
    return cfg


async def _stored_row(get_conn, user_id: str) -> dict | None:
    async with get_conn() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT daily_cap_usd, default_task_cap_usd FROM dalton_budget_config WHERE user_id = %s",
                (user_id,),
            )
            return await cur.fetchone()


async def _effective_daily_cap(get_conn, user_id: str) -> Decimal:
    async with get_conn() as conn:
        cfg = await budget_service.resolve_user_budget_config(conn, user_id)
    return cfg["daily_cap_usd"]


async def test_member_without_daily_cap_follows_team_default_and_downgrade_fills_it(
    patched_get_db_connection,
    test_db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-budget-inherit-encryption-key-32b")
    get_conn = patched_get_db_connection
    inherits = f"inherit-{uuid.uuid4().hex[:8]}"
    pinned = f"pinned-{uuid.uuid4().hex[:8]}"
    admin = f"admin-{uuid.uuid4().hex[:8]}"

    try:
        await team_defaults.write_team_new_member_daily_cap(Decimal("40"), actor_user_id=admin)

        # Only the single-task cap is saved: the daily cap stays empty.
        await budget_service.save_budget_settings(inherits, default_task_cap_usd=Decimal("3"))
        row = await _stored_row(get_conn, inherits)
        assert row is not None
        assert row["daily_cap_usd"] is None
        assert Decimal(str(row["default_task_cap_usd"])) == Decimal("3")
        # Saving the cash fallback cap alone keeps it empty too.
        await budget_service.save_budget_settings(
            inherits, unattended_cash_daily_cap_usd=Decimal("1")
        )
        assert (await _stored_row(get_conn, inherits))["daily_cap_usd"] is None

        await budget_service.save_budget_settings(pinned, daily_cap_usd=Decimal("5"))
        # A later save of only the single-task cap leaves the daily cap at 5.
        await budget_service.save_budget_settings(pinned, default_task_cap_usd=Decimal("2"))
        row = await _stored_row(get_conn, pinned)
        assert Decimal(str(row["daily_cap_usd"])) == Decimal("5")
        assert Decimal(str(row["default_task_cap_usd"])) == Decimal("2")
        await budget_service.save_budget_settings(pinned, daily_cap_usd=Decimal("25"))
        # The cash fallback cap alone also leaves both other fields as saved.
        await budget_service.update_unattended_cash_daily_cap(pinned, Decimal("1.5"))
        row = await _stored_row(get_conn, pinned)
        assert Decimal(str(row["daily_cap_usd"])) == Decimal("25")
        assert Decimal(str(row["default_task_cap_usd"])) == Decimal("2")

        assert await _effective_daily_cap(get_conn, inherits) == Decimal("40")
        assert await _effective_daily_cap(get_conn, pinned) == Decimal("25")

        # The admin changes the team default: only the inheriting member follows.
        await team_defaults.write_team_new_member_daily_cap(Decimal("55"), actor_user_id=admin)
        assert await _effective_daily_cap(get_conn, inherits) == Decimal("55")
        assert await _effective_daily_cap(get_conn, pinned) == Decimal("25")

        settings = await budget_service.get_budget_settings(inherits)
        assert settings["daily_cap_usd"] == 55.0
        assert settings["configured"] is True

        # Downgrade fills empty caps with the team default in effect, then restores NOT NULL.
        cfg = _alembic_cfg(test_db_uri)
        command.downgrade(cfg, "d078")
        row = await _stored_row(get_conn, inherits)
        assert Decimal(str(row["daily_cap_usd"])) == Decimal("55")
        assert Decimal(str((await _stored_row(get_conn, pinned))["daily_cap_usd"])) == Decimal("25")
        async with get_conn() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT is_nullable FROM information_schema.columns
                    WHERE table_name = 'dalton_budget_config' AND column_name = 'daily_cap_usd'
                    """
                )
                assert (await cur.fetchone())["is_nullable"] == "NO"
        command.upgrade(cfg, "head")
        async with get_conn() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT is_nullable FROM information_schema.columns
                    WHERE table_name = 'dalton_budget_config' AND column_name = 'daily_cap_usd'
                    """
                )
                assert (await cur.fetchone())["is_nullable"] == "YES"
    finally:
        command.upgrade(_alembic_cfg(test_db_uri), "head")
        async with get_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM deployment_settings WHERE name = %s",
                    (team_defaults.NEW_MEMBER_DAILY_CAP_SETTING_KEY,),
                )
