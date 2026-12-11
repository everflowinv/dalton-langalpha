"""Database writer for structured execution ``data_gaps`` records.

Both ``automation_executions`` and ``dalton_data_task_runs`` carry a nullable
``data_gaps`` JSONB column storing up to 20 ``{item, reason, source?}`` entries
(each field capped at 200 characters). ``NULL`` means no data gaps were reported.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from psycopg.rows import dict_row

from src.dalton.automations.execution_data_gaps_types import (
    merge_data_gaps,
    parse_stored_data_gaps,
    validate_data_gaps_input,
)
from src.dalton.database.automation_reports import (
    _clean_identity,
    _early_identity_code,
    check_execution_identity,
    lock_report_execution,
)
from src.server.database.pool import get_db_connection


async def merge_automation_execution_data_gaps_in_tx(
    cur: Any,
    execution_id: str,
    incoming: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, str]], int]:
    """Read, merge, and persist ``data_gaps`` on an already-locked execution row.

    Returns ``(merged_gaps, added_count)``. Leaves the column untouched when
    ``incoming`` adds nothing.
    """
    await cur.execute(
        """
        SELECT data_gaps
        FROM automation_executions
        WHERE automation_execution_id = %s::uuid
        """,
        (execution_id,),
    )
    gap_row = await cur.fetchone()
    existing_raw = (
        gap_row.get("data_gaps") if isinstance(gap_row, Mapping) else None
    )
    existing = parse_stored_data_gaps(existing_raw)
    merged = merge_data_gaps(existing, incoming)
    added = len(merged) - len(existing)
    if added > 0:
        await cur.execute(
            """
            UPDATE automation_executions
            SET data_gaps = %s::jsonb
            WHERE automation_execution_id = %s::uuid
            """,
            (json.dumps(merged, ensure_ascii=False), execution_id),
        )
    return merged, added


async def append_automation_execution_data_gaps(
    *,
    user_id: str,
    workspace_id: str,
    thread_id: str,
    run_id: str,
    automation_id: str,
    execution_id: str,
    gaps: list[dict[str, Any]] | None,
    conn: Any = None,
) -> dict[str, Any]:
    """Append validated ``data_gaps`` onto the locked running ``automation_executions`` row.

    Locks the task row then the execution row via ``lock_report_execution`` so lock
    ordering matches ``settle_execution`` and ``submit_automation_report``.
    Unlike report delivery, ``gaps`` never bypasses the ``running`` status check via
    continuation identity: settled executions are immutable and retries write only to
    their own running execution.
    """
    action = "gaps"
    identity = _clean_identity(
        user_id=user_id,
        workspace_id=workspace_id,
        thread_id=thread_id,
        run_id=run_id,
        automation_id=automation_id,
        execution_id=execution_id,
    )
    early = _early_identity_code(identity)
    if early:
        return {
            "ok": False,
            "action": action,
            "code": early,
            "error": "Server run identity does not match a running automation execution.",
        }
    normalized_incoming, gap_err = validate_data_gaps_input(gaps)
    if gap_err or not normalized_incoming:
        return {
            "ok": False,
            "action": action,
            "code": gap_err or "invalid_gaps",
            "error": "gaps must be a non-empty list of {item, reason, source?} objects.",
        }

    async with get_db_connection(conn) as owned:
        async with owned.transaction():
            async with owned.cursor(row_factory=dict_row) as cur:
                row = await lock_report_execution(
                    cur, identity["execution_id"], for_update=True
                )
                code = check_execution_identity(row, identity)
                if code:
                    return {
                        "ok": False,
                        "action": action,
                        "code": code,
                        "error": "Server run identity does not match a running automation execution.",
                    }
                merged, added = await merge_automation_execution_data_gaps_in_tx(
                    cur, identity["execution_id"], normalized_incoming
                )
                truncated = len(normalized_incoming) - added
                return {
                    "ok": True,
                    "action": action,
                    "execution_id": identity["execution_id"],
                    "count": len(merged),
                    "added": added,
                    "truncated": truncated,
                    "data_gaps": merged,
                }
