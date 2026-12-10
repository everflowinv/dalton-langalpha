"""House-model status for the coverage board (``companies[].model``).

The rule is the one in ``plugins/dalton/skills/dalton-model/scripts/model_status.py``
(``parse_period`` and the ``lagging`` step in ``_finish``): a model lags when its
``actuals_through`` period is earlier than the latest disclosed quarter, and stays
``None`` (unknown) when either side is missing. That script runs in the workspace
and the server does not import plugin scripts, so the small rule is repeated here;
change both together.

The board reads the ``models`` knowledge doc only. Whether the model file opens is
checked by ``model_status.py`` when an analyst run reads the numbers.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from src.dalton.coverage.identity import normalize_ticker_key

_Q_PATTERNS = (
    re.compile(r"^([1-4])Q(\d{2}|\d{4})$"),  # 3Q26
    re.compile(r"^FY(\d{2}|\d{4})Q([1-4])$"),  # FY2026Q3
    re.compile(r"^([1-4])QFY(\d{2}|\d{4})$"),  # 3QFY26
    re.compile(r"^(\d{4})Q([1-4])$"),  # 2026Q3
    re.compile(r"^Q([1-4])FY(\d{2}|\d{4})$"),  # Q3 FY2026
    re.compile(r"^F?Q([1-4])(\d{4})$"),  # Q3 2026 / FQ3 2026 (earnings calendar)
)
_FY_PATTERN = re.compile(r"^(?:FY)?(\d{4}|(?<=FY)\d{2})$")


def _year(text: str) -> int:
    y = int(text)
    return y + 2000 if y < 100 else y


def parse_period(raw: Any) -> tuple[int, int, bool] | None:
    """Return ``(fiscal_year, quarter, is_annual)``; same parsing as ``model_status.py``."""
    s = re.sub(r"\s+", "", str(raw or "")).upper()
    s = re.sub(r"(?<=\d)[EA]$", "", s)
    if not s:
        return None
    for idx, pat in enumerate(_Q_PATTERNS):
        m = pat.match(s)
        if not m:
            continue
        a, b = m.group(1), m.group(2)
        if idx in (0, 2, 4, 5):
            return _year(b), int(a), False
        return _year(a), int(b), False
    m = _FY_PATTERN.match(s)
    if m:
        return _year(m.group(1)), 4, True
    return None


def _label(key: tuple[int, int, bool]) -> str:
    fy, q, annual = key
    return f"FY{fy}" if annual else f"{q}Q{fy % 100:02d}"


def latest_disclosed_by_ticker(ledgers: Iterable[Any]) -> dict[str, str]:
    """Latest reported quarter per ticker from earnings-calendar ledgers (``reported`` items).

    Keys are ``normalize_ticker_key`` values, so a ``.HK`` code and its zero-padded form meet.
    """
    best: dict[str, tuple[int, int, bool]] = {}
    for ledger in ledgers:
        if not isinstance(ledger, dict):
            continue
        reported = ledger.get("reported")
        for item in reported if isinstance(reported, list) else []:
            if not isinstance(item, dict):
                continue
            ticker = normalize_ticker_key(item.get("ticker"))
            key = parse_period(item.get("quarter"))
            if not ticker or key is None or key[2]:
                continue
            if ticker not in best or key[:2] > best[ticker][:2]:
                best[ticker] = key
    return {t: _label(k) for t, k in best.items()}


def _age_days(created_at: Any) -> int | None:
    try:
        dt = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    # Today in UTC, as in model_status.py.
    return (datetime.now(timezone.utc).date() - dt.astimezone(timezone.utc).date()).days


def company_model_status(
    registry: Any, latest_disclosed: str | None
) -> dict[str, Any] | None:
    """``{has_model, version, actuals_through, lagging, age_days}``; ``None`` when the registry is unreadable.

    *registry* is the ``models`` doc content, or ``None`` when the workspace has none.
    """
    empty = {
        "has_model": False,
        "version": None,
        "actuals_through": None,
        "lagging": None,
        "age_days": None,
    }
    if registry is None:
        return empty
    versions = registry.get("versions") if isinstance(registry, dict) else None
    if not isinstance(versions, list):
        return None
    cur_id = str(registry.get("current") or "")
    version = next(
        (v for v in versions if isinstance(v, dict) and v.get("id") == cur_id), None
    )
    if version is None:
        return empty
    at = version.get("actuals_through")
    at_key = parse_period(at.get("period")) if isinstance(at, dict) else None
    latest_key = parse_period(latest_disclosed)
    lagging = (
        None
        if at_key is None or latest_key is None
        else (at_key[0], at_key[1]) < (latest_key[0], latest_key[1])
    )
    return {
        "has_model": True,
        "version": version.get("id"),
        "actuals_through": at if isinstance(at, dict) else None,
        "lagging": lagging,
        "age_days": _age_days(version.get("created_at")),
    }
