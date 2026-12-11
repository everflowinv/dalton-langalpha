"""Auto-merge helpers for structured execution ``data_gaps``.

Converts preflight ``degraded_sources`` and data-job evaluator ``warnings`` into
the canonical ``{item, reason, source?}`` format and merges preflight degradation
onto completed automation executions via the shared DB writer.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from psycopg.rows import dict_row

from src.dalton.automations.execution_data_gaps_types import (
    merge_data_gaps,
    normalize_data_gap_item,
)
from src.dalton.database import watch as watch_db
from src.dalton.database.execution_data_gaps import (
    merge_automation_execution_data_gaps_in_tx,
)

logger = logging.getLogger(__name__)

PREFLIGHT_DEGRADED_REASON = "数据源降级"
PREFLIGHT_DEGRADED_SOURCE = "preflight"
EVALUATOR_WARNING_SOURCE = "evaluator"
EVALUATOR_WARNING_DEFAULT_REASON = "评估器告警"


def degraded_sources_to_data_gaps(
    degraded_sources: Sequence[str],
) -> list[dict[str, str]]:
    """Convert preflight ``degraded_sources`` names into normalized ``data_gaps`` entries."""
    entries: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in degraded_sources:
        entry = normalize_data_gap_item(
            {"item": raw, "reason": PREFLIGHT_DEGRADED_REASON, "source": PREFLIGHT_DEGRADED_SOURCE}
        )
        if entry is not None and entry["item"] not in seen:
            seen.add(entry["item"])
            entries.append(entry)
    return merge_data_gaps([], entries) if entries else []


def evaluator_warnings_to_data_gaps(
    warnings: Sequence[str],
) -> list[dict[str, str]]:
    """Convert data-job evaluator ``warnings`` strings into normalized ``data_gaps`` entries."""
    raw_entries: list[dict[str, str]] = []
    for raw in warnings:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        if ":" in cleaned:
            head, tail = cleaned.split(":", 1)
            item = head.strip()
            reason = tail.strip()
            if item and reason:
                raw_entries.append(
                    {
                        "item": item,
                        "reason": reason,
                        "source": EVALUATOR_WARNING_SOURCE,
                    }
                )
                continue
        raw_entries.append(
            {
                "item": cleaned,
                "reason": EVALUATOR_WARNING_DEFAULT_REASON,
                "source": EVALUATOR_WARNING_SOURCE,
            }
        )
    if not raw_entries:
        return []
    return merge_data_gaps([], raw_entries)


async def merge_preflight_degraded_sources_in_tx(
    conn: Any,
    *,
    execution_id: str,
    outcome_status: str,
) -> list[dict[str, str]] | None:
    """Merge preflight wake ``degraded_sources`` into a completed execution's ``data_gaps``.

    Runs inside a savepoint on the settlement transaction so any lookup/merge error
    logs a warning and never aborts the settlement commit.
    """
    if outcome_status != "completed":
        return None
    try:
        async with conn.transaction():
            degraded_sources = await watch_db.get_preflight_wake_degraded_sources(
                execution_id, conn=conn
            )
            if not degraded_sources:
                return None
            incoming = degraded_sources_to_data_gaps(degraded_sources)
            if not incoming:
                return None
            async with conn.cursor(row_factory=dict_row) as cur:
                merged, _ = await merge_automation_execution_data_gaps_in_tx(
                    cur, execution_id, incoming
                )
            return merged or None
    except Exception as exc:
        logger.warning(
            "[AUTOMATION_SETTLE] Failed merging preflight degraded_sources into data_gaps: "
            "execution_id=%s error=%s",
            execution_id,
            exc,
        )
        return None


__all__ = [
    "EVALUATOR_WARNING_DEFAULT_REASON",
    "EVALUATOR_WARNING_SOURCE",
    "PREFLIGHT_DEGRADED_REASON",
    "PREFLIGHT_DEGRADED_SOURCE",
    "degraded_sources_to_data_gaps",
    "evaluator_warnings_to_data_gaps",
    "merge_preflight_degraded_sources_in_tx",
]
