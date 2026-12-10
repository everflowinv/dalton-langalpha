"""Pure data types and normalization helpers for execution ``data_gaps``.

Kept free of database, report-delivery, and channel dependencies so upstream
response models can import ``OptionalExecutionDataGaps`` without loading any
delivery or channel modules.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Optional

from pydantic import BaseModel, BeforeValidator

MAX_DATA_GAPS = 20
MAX_DATA_GAP_FIELD_CHARS = 200


class ExecutionDataGap(BaseModel):
    """One missing or degraded data item reported during an execution."""

    item: str
    reason: str
    source: Optional[str] = None


def normalize_data_gap_item(raw: Any) -> dict[str, str] | None:
    """Validate and truncate one ``{item, reason, source?}`` entry."""
    if isinstance(raw, ExecutionDataGap):
        raw = raw.model_dump(exclude_none=True)
    if not isinstance(raw, Mapping):
        return None
    raw_item = raw.get("item")
    raw_reason = raw.get("reason")
    if not isinstance(raw_item, str) or not isinstance(raw_reason, str):
        return None
    item = raw_item.strip()[:MAX_DATA_GAP_FIELD_CHARS]
    reason = raw_reason.strip()[:MAX_DATA_GAP_FIELD_CHARS]
    if not item or not reason:
        return None
    entry: dict[str, str] = {"item": item, "reason": reason}
    raw_source = raw.get("source")
    if raw_source is not None:
        if not isinstance(raw_source, str):
            return None
        source = raw_source.strip()[:MAX_DATA_GAP_FIELD_CHARS]
        if source:
            entry["source"] = source
    return entry


def validate_data_gaps_input(
    raw_gaps: Any,
) -> tuple[list[dict[str, str]] | None, str | None]:
    """Validate a caller-supplied ``gaps`` list; returns ``(entries, error_code)``."""
    if not isinstance(raw_gaps, list) or not raw_gaps:
        return None, "invalid_gaps"
    entries: list[dict[str, str]] = []
    for raw in raw_gaps:
        normalized = normalize_data_gap_item(raw)
        if normalized is None:
            return None, "invalid_gaps"
        entries.append(normalized)
    return entries, None


def parse_stored_data_gaps(raw: Any) -> list[dict[str, str]]:
    """Tolerantly parse a stored JSONB ``data_gaps`` value into normalized entries."""
    if raw is None:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if not isinstance(raw, list):
        return []
    entries: list[dict[str, str]] = []
    for item in raw:
        if len(entries) >= MAX_DATA_GAPS:
            break
        normalized = normalize_data_gap_item(item)
        if normalized is not None:
            entries.append(normalized)
    return entries


def parse_optional_data_gaps(raw: Any) -> list[dict[str, str]] | None:
    """Single read-path parser for both agent and script execution response models."""
    parsed = parse_stored_data_gaps(raw)
    return parsed or None


OptionalExecutionDataGaps = Annotated[
    Optional[list[ExecutionDataGap]],
    BeforeValidator(parse_optional_data_gaps),
]


def merge_data_gaps(
    existing: Any,
    incoming: Sequence[Mapping[str, Any]],
) -> list[dict[str, str]]:
    """Append ``incoming`` gaps onto ``existing``, capped at ``MAX_DATA_GAPS``."""
    merged = parse_stored_data_gaps(existing)
    for raw in incoming:
        if len(merged) >= MAX_DATA_GAPS:
            break
        normalized = normalize_data_gap_item(raw)
        if normalized is not None:
            merged.append(normalized)
    return merged


__all__ = [
    "ExecutionDataGap",
    "MAX_DATA_GAPS",
    "MAX_DATA_GAP_FIELD_CHARS",
    "OptionalExecutionDataGaps",
    "merge_data_gaps",
    "normalize_data_gap_item",
    "parse_optional_data_gaps",
    "parse_stored_data_gaps",
    "validate_data_gaps_input",
]
