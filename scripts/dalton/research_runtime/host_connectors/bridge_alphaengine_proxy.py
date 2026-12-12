"""AlphaEngine federated parameter allowlist and usage ledger reader (Everflow host-only, excluded from Core)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ALPHAENGINE_ALLOWED_PARAMS: frozenset[str] = frozenset(
    {"search_in", "fresh", "sort", "meeting_scope"}
)


def read_alphaengine_usage_today(usage_file: Path | None) -> dict[str, Any]:
    """Read today's AlphaEngine document-read usage counter from `bridge-usage.json` (5 fields + `today_reads`)."""
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    zero = {
        "configured": usage_file is not None,
        "date": today_str,
        "today_reads": 0,
        "calls": 0,
        "first_open_calls": 0,
        "repeat_calls": 0,
        "total_calls": 0,
        "chars": 0,
    }
    if usage_file is None or not usage_file.is_file():
        return zero
    try:
        data = json.loads(usage_file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            # Canonical bridge-usage.json format: { "YYYY-MM-DD": { calls, first_open_calls, repeat_calls, total_calls, chars } }
            day_entry = data.get(today_str)
            if isinstance(day_entry, dict):
                calls = int(day_entry.get("calls", 0) or 0)
                first_open = int(
                    day_entry.get("first_open_calls", calls)
                    if day_entry.get("first_open_calls") is not None
                    else calls
                )
                repeat_calls = int(day_entry.get("repeat_calls", 0) or 0)
                total_calls = int(
                    day_entry.get("total_calls", calls + repeat_calls)
                    if day_entry.get("total_calls") is not None
                    else (calls + repeat_calls)
                )
                chars = int(day_entry.get("chars", 0) or 0)
                return {
                    "configured": True,
                    "date": today_str,
                    "today_reads": calls,
                    "calls": calls,
                    "first_open_calls": first_open,
                    "repeat_calls": repeat_calls,
                    "total_calls": total_calls,
                    "chars": chars,
                }
            # Backwards-compatible legacy test shapes (`days[today].reads` or `{date, reads}`)
            if isinstance(data.get("days"), dict) and today_str in data["days"]:
                entry = data["days"][today_str]
                reads = int(entry.get("reads", 0)) if isinstance(entry, dict) else int(entry or 0)
                return {**zero, "configured": True, "today_reads": reads, "calls": reads, "first_open_calls": reads, "total_calls": reads}
            if data.get("date") == today_str:
                reads = int(data.get("reads", 0))
                return {**zero, "configured": True, "today_reads": reads, "calls": reads, "first_open_calls": reads, "total_calls": reads}
        return {**zero, "configured": True}
    except Exception as exc:
        return {"configured": True, "error": type(exc).__name__}
