"""Tests for Dalton migration d077 (fill metadata.dalton_kind on older earnings tasks, undo on rollback)."""

from __future__ import annotations

import re
from unittest.mock import create_autospec

from alembic.operations import Operations

from src.dalton.autonomy import schedule as schedule_mod
from src.dalton.migrations.versions import d077_backfill_earnings_dalton_kind as d077


def test_d077_revision_chain_and_upgrade_sql(monkeypatch) -> None:
    assert d077.revision == "d077"
    assert d077.down_revision == "d076"

    executed: list[str] = []
    op_mock = create_autospec(Operations, instance=True)
    op_mock.execute.side_effect = lambda sql: executed.append(str(sql))
    monkeypatch.setattr(d077, "op", op_mock)

    d077.upgrade()
    assert any("SET LOCAL lock_timeout = '5s'" in s for s in executed)
    sql = "\n".join(executed)
    assert "UPDATE automations" in sql
    assert "'dalton_kind'" in sql
    assert "'earnings_' || substring(LOWER(BTRIM(name)) FROM" in sql
    assert f"LOWER(BTRIM(name)) ~ '{d077.EARN_NAME_PATTERN}'" in sql
    # Rows that already declare a kind are left alone.
    assert "COALESCE(BTRIM(metadata->>'dalton_kind'), '') = ''" in sql
    assert "'{}'::jsonb" in sql
    # Filled rows are marked so a rollback can undo exactly them.
    assert "'dalton_kind_backfilled'" in sql
    assert "true" in sql.split("'dalton_kind_backfilled'", 1)[1].split(")", 1)[0]

    executed.clear()
    d077.downgrade()
    assert any("SET LOCAL lock_timeout = '5s'" in s for s in executed)
    down = "\n".join(executed)
    assert "UPDATE automations" in down
    assert "metadata - 'dalton_kind' - 'dalton_kind_backfilled'" in down
    # Only rows this migration filled; rows with an earlier explicit kind are untouched.
    assert "metadata->>'dalton_kind_backfilled' = 'true'" in down


def test_d077_name_pattern_matches_creation_inference() -> None:
    """The SQL pattern fills the same kind creation writes for the same name."""
    pattern = re.compile(d077.EARN_NAME_PATTERN)
    cases = {
        "dalton-zqx-earn-fy27q1-tm3": "earnings_tm3",
        "dalton-zqx-earn-fy27q1-t0": "earnings_t0",
        "dalton-zqx-earn-fy27q1-tp1": "earnings_tp1",
        "dalton-zq-b-earn-fy27q1-t0": "earnings_t0",
    }
    for name, kind in cases.items():
        m = pattern.match(name)
        assert m is not None, name
        assert f"earnings_{m.group(1)}" == kind
        assert schedule_mod.infer_dalton_kind_from_name(name) == kind

    for name in (
        "dalton-zqx-earn-fy27q1-recheck",
        "dalton-zqx-watch",
        "dalton-earnings-calendar",
        "zqx-earn-fy27q1-t0",
    ):
        assert pattern.match(name) is None, name
        assert not str(schedule_mod.infer_dalton_kind_from_name(name) or "").startswith("earnings_")
