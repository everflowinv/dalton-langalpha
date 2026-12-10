"""Coverage board ``companies[].model`` (model-anchored coverage step 5).

Each company entry carries ``{has_model, version, actuals_through, lagging, age_days}``
read from the ``models`` knowledge doc; the latest disclosed quarter comes from the
earnings-calendar mirror. An unreadable registry gives ``model: null`` and the board
still builds.
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec
from zoneinfo import ZoneInfo

import pytest

from src.dalton.autonomy.board import build_coverage_board
from src.dalton.autonomy.model_freshness import (
    company_model_status,
    latest_disclosed_by_ticker,
)

ET = ZoneInfo("America/New_York")
REPO_ROOT = Path(__file__).resolve().parents[3]
TEN_DAYS_AGO = (datetime.now(UTC) - timedelta(days=10)).isoformat()


def _registry(period: str | None, created_at: str = TEN_DAYS_AGO) -> dict[str, Any]:
    version: dict[str, Any] = {
        "id": "v02",
        "path": "model/m.xlsx",
        "created_at": created_at,
        "reason": "update",
    }
    if period is not None:
        version["actuals_through"] = {"period": period}
    return {
        "schema_version": 1,
        "current": "v02",
        "versions": [
            {"id": "v01", "path": "model/m0.xlsx", "created_at": "2026-08-01", "reason": "init"},
            version,
        ],
    }


# ---------------------------------------------------------------------------
# The rule (same as dalton-model/scripts/model_status.py)
# ---------------------------------------------------------------------------


def test_lagging_when_actuals_trail_latest_disclosed() -> None:
    status = company_model_status(_registry("2Q26"), "FY26Q3")
    assert status == {
        "has_model": True,
        "version": "v02",
        "actuals_through": {"period": "2Q26"},
        "lagging": True,
        "age_days": 10,
    }


def test_not_lagging_when_actuals_match() -> None:
    status = company_model_status(_registry("3Q26"), "FY2026Q3")
    assert status is not None and status["lagging"] is False


def test_calendar_quarter_labels_compare_with_model_periods() -> None:
    assert company_model_status(_registry("3Q26"), "Q3 2026")["lagging"] is False
    assert company_model_status(_registry("2Q26"), "FQ3 2026")["lagging"] is True


def test_lagging_unknown_without_either_period() -> None:
    assert company_model_status(_registry(None), "3Q26")["lagging"] is None
    assert company_model_status(_registry("3Q26"), None)["lagging"] is None


def test_no_model_and_unreadable_registry() -> None:
    none_status = company_model_status(None, "3Q26")
    assert none_status == {
        "has_model": False,
        "version": None,
        "actuals_through": None,
        "lagging": None,
        "age_days": None,
    }
    missing_current = _registry("3Q26")
    missing_current["current"] = "v09"
    assert company_model_status(missing_current, "3Q26")["has_model"] is False
    assert company_model_status(["not", "a", "registry"], "3Q26") is None
    assert company_model_status({"versions": "broken"}, "3Q26") is None


def test_latest_disclosed_takes_the_newest_reported_quarter() -> None:
    ledgers = [
        {
            "reported": [
                {"ticker": "abcd", "quarter": "FY26Q2", "date": "2026-08-01"},
                {"ticker": "ABCD", "quarter": "FY26Q3", "date": "2026-11-01"},
                {"ticker": "WXYZ", "quarter": "not-a-quarter"},
            ]
        },
        {"reported": [{"ticker": "ABCD", "quarter": "FY26Q1"}]},
        None,
        {"reported": "broken"},
    ]
    assert latest_disclosed_by_ticker(ledgers) == {"ABCD": "3Q26"}


# ---------------------------------------------------------------------------
# Board wiring
# ---------------------------------------------------------------------------


class _CursorProto:
    async def __aenter__(self) -> Any: ...  # noqa: E704
    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Any: ...  # noqa: E704
    async def execute(self, query: Any, params: Any = None) -> Any: ...  # noqa: E704
    async def fetchone(self) -> Any: ...  # noqa: E704
    async def fetchall(self) -> Any: ...  # noqa: E704


class _TxProto:
    async def __aenter__(self) -> Any: ...  # noqa: E704
    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Any: ...  # noqa: E704


class _ConnProto:
    async def __aenter__(self) -> Any: ...  # noqa: E704
    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Any: ...  # noqa: E704
    def cursor(self, *args: Any, **kwargs: Any) -> Any: ...  # noqa: E704
    def transaction(self) -> Any: ...  # noqa: E704


class _FixedDateTime(datetime):
    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:
        fixed = datetime(2026, 12, 10, 12, 0, tzinfo=ET)
        return fixed if tz is not None else fixed.replace(tzinfo=None)


def _ws(ws_id: str, owner: str = "u1") -> dict[str, Any]:
    return {
        "workspace_id": ws_id,
        "user_id": owner,
        "name": ws_id,
        "description": "",
        "status": "active",
        "updated_at": None,
    }


def _kv(ws_id: str, doc_key: str, content: Any) -> dict[str, Any]:
    return {
        "workspace_id": ws_id,
        "doc_key": doc_key,
        "version_no": 1,
        "content": content,
        "created_at": None,
    }


async def _board(
    monkeypatch: pytest.MonkeyPatch,
    *,
    kv_rows: list[dict[str, Any]],
    ws_ids: list[str],
    mirror: Any,
    owners: dict[str, str] | None = None,
    user_id: str | None = "u1",
) -> dict[str, Any]:
    from src.dalton.autonomy import board as board_mod

    cur = create_autospec(_CursorProto, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = None
    last_sql: dict[str, str] = {"sql": ""}

    async def _exec(sql: str, params: Any = None) -> None:
        last_sql["sql"] = " ".join(str(sql).split())
        if "dalton_earnings_calendar_mirror" in last_sql["sql"] and isinstance(mirror, Exception):
            raise mirror

    cur.execute.side_effect = _exec

    def _fetchall() -> list[dict[str, Any]]:
        sql = last_sql["sql"]
        if "FROM workspaces" in sql:
            return [_ws(w, (owners or {}).get(w, "u1")) for w in ws_ids]
        if "dalton_knowledge_versions" in sql:
            return kv_rows
        if "dalton_earnings_calendar_mirror" in sql:
            return mirror
        return []

    cur.fetchall.side_effect = _fetchall
    cur.fetchone.return_value = {"cnt": 0}
    conn = create_autospec(_ConnProto, instance=True)
    conn.__aenter__.return_value = conn
    conn.__aexit__.return_value = None
    tx = create_autospec(_TxProto, instance=True)
    tx.__aenter__.return_value = tx
    tx.__aexit__.return_value = None
    conn.transaction.return_value = tx
    conn.cursor.return_value = cur

    mock_budget = create_autospec(board_mod.get_budget_today)
    mock_budget.return_value = {"cap_usd": 10.0, "spent_usd": 1.0, "open_reserved_usd": 0.0}
    monkeypatch.setattr(board_mod, "get_budget_today", mock_budget)
    monkeypatch.setattr(board_mod, "get_db_connection", lambda: conn)
    mock_coverage = create_autospec(board_mod.get_user_coverage)
    mock_coverage.return_value = {}
    monkeypatch.setattr(board_mod, "get_user_coverage", mock_coverage)
    monkeypatch.setattr(board_mod, "datetime", _FixedDateTime)
    return await build_coverage_board(user_id=user_id)


def _company(ticker: str) -> dict[str, Any]:
    return {"ticker": ticker, "exchange": "NASDAQ"}


@pytest.mark.asyncio
async def test_board_company_entries_carry_model_status(monkeypatch: pytest.MonkeyPatch) -> None:
    kv_rows = [
        _kv("ws-a", "company", _company("ABCD")),
        _kv("ws-a", "models", _registry("2Q26")),
        _kv("ws-b", "company", _company("EFGH")),
        _kv("ws-b", "models", _registry("3Q26")),
        _kv("ws-c", "company", _company("IJKL")),
        _kv("ws-d", "company", _company("MNOP")),
        _kv("ws-d", "models", ["unreadable"]),
    ]
    mirror = [
        {
            "user_id": "u1",
            "ledger": {
                "reported": [
                    {"ticker": "ABCD", "quarter": "FY26Q3"},
                    {"ticker": "EFGH", "quarter": "Q3 2026"},
                ]
            },
        }
    ]
    board = await _board(
        monkeypatch,
        kv_rows=kv_rows,
        ws_ids=["ws-a", "ws-b", "ws-c", "ws-d"],
        mirror=mirror,
    )
    by_ticker = {c["ticker"]: c["model"] for c in board["companies"]}
    assert set(by_ticker) == {"ABCD", "EFGH", "IJKL", "MNOP"}
    assert by_ticker["ABCD"]["has_model"] is True
    assert by_ticker["ABCD"]["lagging"] is True
    assert by_ticker["ABCD"]["age_days"] == 10
    assert by_ticker["EFGH"]["lagging"] is False
    assert by_ticker["IJKL"] == {
        "has_model": False,
        "version": None,
        "actuals_through": None,
        "lagging": None,
        "age_days": None,
    }
    assert by_ticker["MNOP"] is None


@pytest.mark.asyncio
async def test_board_survives_calendar_lookup_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    kv_rows = [
        _kv("ws-a", "company", _company("ABCD")),
        _kv("ws-a", "models", _registry("2Q26")),
    ]
    board = await _board(
        monkeypatch, kv_rows=kv_rows, ws_ids=["ws-a"], mirror=RuntimeError("db down")
    )
    [company] = board["companies"]
    assert company["model"]["has_model"] is True
    assert company["model"]["lagging"] is None


@pytest.mark.asyncio
async def test_board_reads_each_owners_own_calendar(monkeypatch: pytest.MonkeyPatch) -> None:
    """Owner A's calendar says FY26Q2, owner B's says FY26Q3 for the same ticker:
    A's model (actuals 2Q26) is not lagging; B's is."""
    kv_rows = [
        _kv("ws-a", "company", _company("ABCD")),
        _kv("ws-a", "models", _registry("2Q26")),
        _kv("ws-b", "company", _company("ABCD")),
        _kv("ws-b", "models", _registry("2Q26")),
    ]
    mirror = [
        {"user_id": "owner-a", "ledger": {"reported": [{"ticker": "ABCD", "quarter": "FY26Q2"}]}},
        {"user_id": "owner-b", "ledger": {"reported": [{"ticker": "ABCD", "quarter": "FY26Q3"}]}},
    ]
    board = await _board(
        monkeypatch,
        kv_rows=kv_rows,
        ws_ids=["ws-a", "ws-b"],
        mirror=mirror,
        owners={"ws-a": "owner-a", "ws-b": "owner-b"},
        user_id=None,
    )
    by_ws = {c["workspace_id"]: c["model"] for c in board["companies"]}
    assert by_ws["ws-a"]["lagging"] is False
    assert by_ws["ws-b"]["lagging"] is True



@pytest.mark.asyncio
async def test_board_falls_back_to_the_callers_calendar(monkeypatch: pytest.MonkeyPatch) -> None:
    """The workspace owner has no calendar; the caller (lead) has one."""
    kv_rows = [
        _kv("ws-a", "company", _company("ABCD")),
        _kv("ws-a", "models", _registry("2Q26")),
    ]
    mirror = [{"user_id": "lead", "ledger": {"reported": [{"ticker": "ABCD", "quarter": "FY26Q3"}]}}]
    board = await _board(
        monkeypatch,
        kv_rows=kv_rows,
        ws_ids=["ws-a"],
        mirror=mirror,
        owners={"ws-a": "analyst"},
        user_id="lead",
    )
    [company] = board["companies"]
    assert company["model"]["lagging"] is True


@pytest.mark.asyncio
async def test_board_matches_hk_tickers_across_notations(monkeypatch: pytest.MonkeyPatch) -> None:
    """Calendar `1234.HK` and workspace `01234.HK` are the same company."""
    kv_rows = [
        _kv("ws-h", "company", {"ticker": "01234.HK", "exchange": "HKEX"}),
        _kv("ws-h", "models", _registry("2Q26")),
    ]
    mirror = [{"user_id": "u1", "ledger": {"reported": [{"ticker": "1234.HK", "quarter": "FY26Q3"}]}}]
    board = await _board(monkeypatch, kv_rows=kv_rows, ws_ids=["ws-h"], mirror=mirror)
    [company] = board["companies"]
    assert company["model"]["lagging"] is True

def _load_renderer() -> Any:
    path = (
        REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-research-director"
        / "scripts" / "render_coverage.py"
    )
    spec = importlib.util.spec_from_file_location("render_coverage_under_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_coverage_html_shows_model_status() -> None:
    render = _load_renderer().render_coverage_html

    def _html(model: Any) -> str:
        return render(
            {"date": "2026-12-10", "companies": [{"ticker": "ABCD", "tier": "core", "model": model}]}
        )

    lagging = _html(
        {"has_model": True, "version": "v02", "actuals_through": {"period": "2Q26"}, "lagging": True}
    )
    assert "模型 v02" in lagging and "实际值到 2Q26" in lagging and "落后" in lagging
    current = _html(
        {"has_model": True, "version": "v03", "actuals_through": {"period": "3Q26"}, "lagging": False}
    )
    assert "模型 v03" in current and "未落后" in current and ">落后<" not in current
    unknown = _html({"has_model": True, "version": "v04", "lagging": None})
    assert "待判断" in unknown
    assert "无模型" in _html({"has_model": False})
    blank = _html(None)
    assert "模型" not in blank and "无模型" not in blank
