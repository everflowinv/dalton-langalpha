"""Migration 158 kind-registry coverage for Dalton writes.

Upstream migration 158 replaced fixed CHECK lists on ``automations.trigger_type``,
``wakeups.kind``, and ``conversation_queries.type`` with a lowercase-identifier
shape check (``^[a-z][a-z0-9_]*$``) and enforced allowed values in code at write
time. This test pins every value Dalton writes or propagates across all three
tables against the upstream registries and write-time validators.
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, create_autospec

import pytest

from src.packs import stored_name_problem
from src.server.contracts.turn_kinds import KNOWN_QUERY_TYPES
from src.server.database.conversation import queries as queries_db
from src.server.database.wakeups import arm as wakeups_arm
from src.server.database.wakeups.arm import WakeupSpec
from src.server.models.automation import SCHEDULE_FIELD
from src.server.services.automations import lifecycle as auto_lifecycle
from src.tools.wakeups import kinds as wakeup_kinds
from tests.unit.packs.deployment import runs

_M158_SHAPE = re.compile(r"^[a-z][a-z0-9_]*$")

# Complete inventory of values Dalton writes / propagates into each table.
# ``price`` and ``order`` are the finance pack's, offered only where it runs.
_FINANCE = runs("finance")
DALTON_AUTOMATION_TRIGGER_TYPES = ("cron", "once") + (("price",) if _FINANCE else ())
DALTON_WAKEUP_KINDS = ("at", "cron") + (("price", "order") if _FINANCE else ())
DALTON_QUERY_TYPES = (
    "initial",
    "follow_up",
    "resume_feedback",
    "regenerate",
    "steering",
    "system",
    "market_target",
    "wakeup",
)


@pytest.mark.parametrize("profile", ["everflow", "core"])
def test_dalton_automation_trigger_types_registered_and_accepted(
    monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    """All automation trigger_type values written by Dalton pass lifecycle & model checks."""
    monkeypatch.setenv("DALTON_PROFILE", profile)
    monkeypatch.setenv("APP_ENV", "dalton" if profile == "everflow" else "core")

    registered = set(auto_lifecycle.trigger_types())
    for trigger_type in DALTON_AUTOMATION_TRIGGER_TYPES:
        assert _M158_SHAPE.fullmatch(trigger_type), trigger_type
        assert stored_name_problem(trigger_type, auto_lifecycle.TRIGGER_TYPE_WIDTH) is None
        assert trigger_type in registered, f"{trigger_type!r} missing from trigger_types()"
        assert trigger_type in SCHEDULE_FIELD, f"{trigger_type!r} missing from SCHEDULE_FIELD"
        assert auto_lifecycle.trigger_refusal(trigger_type) is None

    assert auto_lifecycle.trigger_refusal("unregistered_kind") is not None


@pytest.mark.asyncio
async def test_dalton_wakeup_kinds_registered_and_pass_arm_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All wakeup.kind values used by Dalton are offered and pass arm_wakeups validation."""
    offered = set(wakeup_kinds.offered())
    for kind in DALTON_WAKEUP_KINDS:
        assert _M158_SHAPE.fullmatch(kind), kind
        assert stored_name_problem(kind, wakeup_kinds.KIND_WIDTH) is None
        assert kind in offered, f"{kind!r} missing from wakeup_kinds.offered()"

    db_entered: list[str] = []

    class _StopAtDb(RuntimeError):
        pass

    @asynccontextmanager
    async def _stop_db():
        db_entered.append("reached")
        raise _StopAtDb("passed kind validation")
        yield  # pragma: no cover

    monkeypatch.setattr(wakeups_arm, "get_db_connection", _stop_db)

    for kind in DALTON_WAKEUP_KINDS:
        db_entered.clear()
        with pytest.raises(_StopAtDb):
            await wakeups_arm.arm_wakeups("thread-1", "user-1", [WakeupSpec(kind=kind)])
        assert db_entered == ["reached"], f"{kind!r} failed before DB write"

    db_entered.clear()
    with pytest.raises(ValueError, match="not fired on this server"):
        await wakeups_arm.arm_wakeups(
            "thread-1", "user-1", [WakeupSpec(kind="unregistered_kind")]  # type: ignore[arg-type]
        )
    assert db_entered == []


@pytest.mark.asyncio
async def test_dalton_query_types_registered_and_pass_create_query_validation() -> None:
    """All conversation_queries.type values used by Dalton pass create_query validation."""
    for query_type in DALTON_QUERY_TYPES:
        assert _M158_SHAPE.fullmatch(query_type), query_type
        assert query_type in KNOWN_QUERY_TYPES, f"{query_type!r} missing from KNOWN_QUERY_TYPES"

    # Build a minimal autospecced cursor/connection so create_query executes past validation.
    class _CursorProto:
        async def execute(self, sql: str, params: tuple) -> None: ...
        async def fetchone(self) -> dict: ...

    class _ConnProto:
        def cursor(self, **kwargs): ...

    for query_type in DALTON_QUERY_TYPES:
        cur = create_autospec(_CursorProto, instance=True)
        cur.execute = AsyncMock(return_value=None)
        cur.fetchone = AsyncMock(
            return_value={
                "conversation_query_id": "q-1",
                "conversation_thread_id": "t-1",
                "turn_index": 0,
                "content": "hello",
                "type": query_type,
                "feedback_action": None,
                "metadata": {},
                "created_at": None,
            }
        )

        @asynccontextmanager
        async def _cursor_ctx(**_kwargs):
            yield cur

        conn = create_autospec(_ConnProto, instance=True)
        conn.cursor.side_effect = _cursor_ctx

        row = await queries_db.create_query(
            conversation_query_id="q-1",
            conversation_thread_id="t-1",
            turn_index=0,
            content="hello",
            query_type=query_type,
            conn=conn,
        )
        assert row["type"] == query_type
        cur.execute.assert_awaited_once()

    with pytest.raises(ValueError, match="is not one this server writes"):
        await queries_db.create_query(
            conversation_query_id="q-bad",
            conversation_thread_id="t-1",
            turn_index=0,
            content="hello",
            query_type="unregistered_query_type",
        )
