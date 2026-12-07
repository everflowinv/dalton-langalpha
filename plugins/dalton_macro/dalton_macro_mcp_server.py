#!/usr/bin/env python3
"""Dalton public US macro MCP server (`dalton_macro`).

Self-contained stdio MCP server providing keyless access to official:
- FRED / ALFRED macro time series (`get_fred_series`, including historical `vintage`)
- US Treasury Fiscal Data (`get_treasury_data`, `dataset="tga" | "debt"`)
- Common FRED series catalog (`list_macro_catalog`)

Matches the legacy `macro(route="fred")` and `macro(route="treasury")` payload
contracts and emits top-level `_sources` provenance compatible with
`src.dalton.provenance.declared_sources.expand_declared_sources`.
"""

from __future__ import annotations

import csv
import http.client
import io
import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlencode

try:
    from _bootstrap import MCPServer
except ModuleNotFoundError:
    from mcp_servers._bootstrap import MCPServer

from mcp_servers._envelope import make_error, make_response
from mcp_servers._schemas import OBJECT, RECORDS, envelope_schema, output_model

mcp = MCPServer("dalton_macro")

_MacroOut = output_model("DaltonMacroSeriesOutput", envelope_schema(RECORDS))
_CatalogOut = output_model("DaltonMacroCatalogOutput", envelope_schema(OBJECT))

CATALOG: dict[str, str] = {
    "DGS10": "美国十年期国债收益率",
    "DGS2": "美国两年期国债收益率",
    "DFII10": "美国十年期实际收益率",
    "T10Y2Y": "美国十年期减两年期国债利差",
    "BAMLH0A0HYM2": "美国高收益债期权调整利差",
    "CPIAUCSL": "美国 CPI（季调）",
    "PCEPI": "美国 PCE 价格指数",
    "UNRATE": "美国失业率",
    "PAYEMS": "美国非农就业人数",
    "GDPC1": "美国实际 GDP",
    "WALCL": "美联储总资产",
    "RRPONTSYD": "隔夜逆回购余额",
    "WTREGEN": "财政部一般账户周度余额",
}

TREASURY_BASE = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/"
TREASURY_DATASETS: dict[str, tuple[str, str]] = {
    "tga": (
        "v1/accounting/dts/operating_cash_balance",
        "https://fiscaldata.treasury.gov/datasets/daily-treasury-statement/operating-cash-balance",
    ),
    "debt": (
        "v2/accounting/od/debt_to_penny",
        "https://fiscaldata.treasury.gov/datasets/debt-to-the-penny/debt-to-the-penny",
    ),
}

_SERIES_ID_RE = re.compile(r"^[A-Za-z0-9_]{1,80}$")
_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_DEFAULT_MAX_TREASURY_PAGES = 20


def validate_iso_date(value: str, *, allow_future: bool = False) -> str:
    """Validate strict `YYYY-MM-DD` date string (default: not after today)."""
    cleaned = str(value or "").strip()
    try:
        parsed = date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError("日期须为 YYYY-MM-DD 格式") from exc
    if parsed.isoformat() != cleaned or (not allow_future and parsed > date.today()):
        raise ValueError("日期须为 YYYY-MM-DD，且不能晚于今天")
    return cleaned


def _decimal_value(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if text in ("", ".", "null", "None"):
        return None
    try:
        number = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Non-numeric value in provider response: {text!r}") from exc
    if not number.is_finite():
        raise ValueError("Non-finite numeric value in provider response")
    return str(number)


_HTTP_READ_CHUNK_BYTES = 65536
_CHUNKED_MAX_LINE_BYTES = 65536
_CHUNKED_MAX_TRAILERS = 100


def _read_chunked_with_deadline(
    resp: Any,
    fp: Any,
    *,
    deadline: float,
    max_bytes: int = _MAX_RESPONSE_BYTES,
    chunk_size: int = _HTTP_READ_CHUNK_BYTES,
) -> bytes:
    """Decode HTTP/1.1 chunked framing via ``fp.read1`` while enforcing ``deadline`` and ``max_bytes``."""
    read1 = fp.read1
    buf = bytearray()
    pos = 0
    chunks: list[bytes] = []
    total = 0

    def _fill() -> bool:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("Official endpoint response read exceeded deadline")
        _set_response_socket_timeout(resp, rem)
        raw = read1(chunk_size)
        if deadline - time.monotonic() <= 0:
            raise TimeoutError("Official endpoint response read exceeded deadline")
        if not raw:
            return False
        buf.extend(raw)
        return True

    def _compact() -> None:
        nonlocal pos
        if pos == len(buf):
            buf.clear()
            pos = 0
        elif pos >= chunk_size:
            del buf[:pos]
            pos = 0

    def _read_line() -> bytes:
        nonlocal pos
        while True:
            nl = buf.find(b"\n", pos)
            if nl != -1:
                line = bytes(buf[pos : nl + 1])
                if len(line) > _CHUNKED_MAX_LINE_BYTES:
                    raise http.client.LineTooLong("chunked line")
                pos = nl + 1
                _compact()
                return line
            if len(buf) - pos > _CHUNKED_MAX_LINE_BYTES:
                raise http.client.LineTooLong("chunked line")
            if not _fill():
                if pos < len(buf):
                    line = bytes(buf[pos:])
                    buf.clear()
                    pos = 0
                    return line
                return b""

    def _discard_crlf() -> None:
        nonlocal pos
        need = 2
        while len(buf) - pos < need:
            if not _fill():
                raise http.client.IncompleteRead(b"".join(chunks))
        pos += need
        _compact()

    while True:
        size_line = _read_line()
        if not size_line:
            raise http.client.IncompleteRead(b"".join(chunks))
        size_token = size_line.split(b";", 1)[0].strip()
        try:
            chunk_left = int(size_token, 16)
        except ValueError as exc:
            raise http.client.IncompleteRead(b"".join(chunks)) from exc
        if chunk_left < 0:
            raise http.client.IncompleteRead(b"".join(chunks))
        if chunk_left == 0:
            trailers = 0
            while True:
                tline = _read_line()
                if not tline or tline in (b"\r\n", b"\n"):
                    break
                trailers += 1
                if trailers > _CHUNKED_MAX_TRAILERS:
                    raise http.client.HTTPException(
                        f"got more than {_CHUNKED_MAX_TRAILERS} trailers"
                    )
            close_conn = getattr(resp, "_close_conn", None)
            if callable(close_conn):
                try:
                    close_conn()
                except Exception:
                    pass
            return b"".join(chunks)

        while chunk_left > 0:
            if pos >= len(buf):
                if not _fill():
                    raise http.client.IncompleteRead(b"".join(chunks), chunk_left)
            take = min(chunk_left, len(buf) - pos)
            total += take
            if total > max_bytes:
                raise ValueError("Official endpoint response exceeded maximum allowed size")
            chunks.append(bytes(buf[pos : pos + take]))
            pos += take
            chunk_left -= take
            _compact()
        _discard_crlf()


def _set_response_socket_timeout(resp: Any, remaining: float) -> None:
    fp = getattr(resp, "fp", None)
    raw = getattr(fp, "raw", None)
    sock = getattr(raw, "_sock", None) or getattr(fp, "_sock", None)
    if sock is not None and hasattr(sock, "settimeout"):
        try:
            sock.settimeout(remaining)
        except Exception:
            pass


def _read_response_with_deadline(
    resp: Any,
    *,
    deadline: float,
    max_bytes: int = _MAX_RESPONSE_BYTES,
    chunk_size: int = _HTTP_READ_CHUNK_BYTES,
) -> bytes:
    if (
        getattr(resp, "chunked", False) is True
        and getattr(resp, "chunk_left", None) is None
    ):
        fp = getattr(resp, "fp", None)
        if fp is not None and callable(getattr(fp, "read1", None)):
            return _read_chunked_with_deadline(
                resp,
                fp,
                deadline=deadline,
                max_bytes=max_bytes,
                chunk_size=chunk_size,
            )
    chunks: list[bytes] = []
    total = 0
    read_chunk = getattr(resp, "read1", None)
    use_read1 = callable(read_chunk)
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("Official endpoint response read exceeded deadline")
        _set_response_socket_timeout(resp, rem)
        to_read = min(chunk_size, (max_bytes + 1) - total)
        chunk = read_chunk(to_read) if use_read1 else resp.read(to_read)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("Official endpoint response exceeded maximum allowed size")
        if deadline - time.monotonic() <= 0:
            raise TimeoutError("Official endpoint response read exceeded deadline")
    return b"".join(chunks)


def _http_get_text(
    url: str,
    *,
    timeout: float | None = 25.0,
    deadline: float | None = None,
) -> str:
    if not url.startswith("https://"):
        raise ValueError("Only HTTPS official endpoints are permitted")
    if deadline is not None:
        abs_deadline = float(deadline)
        if timeout is not None:
            abs_deadline = min(abs_deadline, time.monotonic() + float(timeout))
    else:
        eff_timeout = 25.0 if timeout is None else float(timeout)
        abs_deadline = time.monotonic() + eff_timeout
    rem = abs_deadline - time.monotonic()
    if rem <= 0:
        raise TimeoutError("Official endpoint request deadline exceeded")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "DaltonMacro/0.1 (public macro data client)",
            "Accept": "text/csv, application/json, */*",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=rem) as resp:
        raw = _read_response_with_deadline(
            resp,
            deadline=abs_deadline,
            max_bytes=_MAX_RESPONSE_BYTES,
        )
    return raw.decode("utf-8-sig")


def parse_fred_csv(
    content: str,
    series: str,
    start: str,
    end: str,
    vintage: str | None = None,
) -> list[dict[str, Any]]:
    """Parse FRED/ALFRED CSV into sorted `{observation_date, value}` rows."""
    reader = csv.DictReader(io.StringIO(content))
    expected_col = series + ("_" + vintage.replace("-", "") if vintage else "")
    if reader.fieldnames != ["observation_date", expected_col]:
        raise ValueError(
            f"Unexpected CSV columns; expected observation_date,{expected_col}. "
            "Historical requests never fall back to current data."
        )
    rows: list[dict[str, Any]] = []
    for row in reader:
        observed = validate_iso_date(str(row.get("observation_date") or ""))
        if start <= observed <= end and (not vintage or observed <= vintage):
            rows.append(
                {
                    "observation_date": observed,
                    "value": _decimal_value(row.get(expected_col)),
                }
            )
    dates = [r["observation_date"] for r in rows]
    if len(dates) != len(set(dates)):
        raise ValueError("Duplicate observation dates in provider response")
    return sorted(rows, key=lambda r: r["observation_date"])


def _make_macro_source(
    *,
    identifier: str,
    route: str,
    publisher: str,
    title: str,
    as_of: str,
    url: str,
) -> dict[str, Any]:
    return {
        "document_id": identifier[:200],
        "identifier": identifier[:200],
        "route": route,
        "source_type": "data_api",
        "identity": "official_data",
        "detail": "official_data",
        "tier": 1,
        "publisher": publisher,
        "provider": f"dalton_macro:{publisher}",
        "title": title[:300],
        "as_of": as_of[:10],
        "as_of_basis": "observation_date",
        "url": url,
        "private": False,
        "independent": True,
    }


def fetch_fred_series(
    series: str,
    start: str,
    end: str,
    vintage: str | None = None,
    *,
    limit: int | None = None,
    fetch: Callable[[str], str] = _http_get_text,
    timeout: float | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Fetch a FRED or ALFRED macro series (pure/testable with injectable `fetch`)."""
    cleaned_series = str(series or "").strip()
    if not _SERIES_ID_RE.fullmatch(cleaned_series):
        raise ValueError("Use a FRED series ID, for example DGS10; not a URL")
    start_iso = validate_iso_date(start)
    end_iso = validate_iso_date(end)
    if start_iso > end_iso:
        raise ValueError("start must not be later than end")

    vintage_iso: str | None = None
    if vintage is not None and str(vintage).strip():
        vintage_iso = validate_iso_date(str(vintage).strip())
        if start_iso > vintage_iso:
            raise ValueError("start must not be later than vintage")
        end_iso = min(end_iso, vintage_iso)

    params: dict[str, str] = {"id": cleaned_series, "cosd": start_iso, "coed": end_iso}
    if vintage_iso:
        params["vintage_date"] = vintage_iso
    base_url = (
        "https://alfred.stlouisfed.org/graph/alfredgraph.csv"
        if vintage_iso
        else "https://fred.stlouisfed.org/graph/fredgraph.csv"
    )
    url = f"{base_url}?{urlencode(params)}"
    if deadline is not None or timeout is not None:
        if deadline is not None:
            eff_deadline = float(deadline)
            if timeout is not None:
                eff_deadline = min(eff_deadline, time.monotonic() + float(timeout))
        else:
            eff_deadline = time.monotonic() + float(timeout)  # type: ignore[arg-type]
        eff_timeout = eff_deadline - time.monotonic()
        if eff_timeout <= 0:
            raise TimeoutError("FRED request deadline exceeded")
        raw_csv = (
            _http_get_text(url, timeout=min(25.0, eff_timeout), deadline=eff_deadline)
            if fetch is _http_get_text
            else fetch(url)
        )
    else:
        raw_csv = fetch(url)
    rows = parse_fred_csv(raw_csv, cleaned_series, start_iso, end_iso, vintage_iso)
    if limit is not None:
        capped = max(1, int(limit))
        rows = rows[-capped:]

    valid = [r for r in rows if r["value"] is not None]
    source_name = "alfred" if vintage_iso else "fred"
    as_of = rows[-1]["observation_date"] if rows else (vintage_iso or end_iso)
    series_url = f"https://alfred.stlouisfed.org/series?seid={cleaned_series}"
    sources = [
        _make_macro_source(
            identifier=f"fred:{cleaned_series}:{vintage_iso or end_iso}",
            route="fred",
            publisher="FRED/ALFRED" if vintage_iso else "FRED",
            title=f"FRED {cleaned_series}" + (f" (vintage {vintage_iso})" if vintage_iso else ""),
            as_of=as_of,
            url=series_url,
        )
    ]
    return {
        "_sources": sources,
        "ok": True,
        "status": "ok" if valid else "empty",
        "source": source_name,
        "source_url": url,
        "series_url": series_url,
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
        "cache": {"hit": False},
        "published_at": None,
        "series": cleaned_series,
        "start": start_iso,
        "end": end_iso,
        "vintage": vintage_iso,
        "point_in_time": "alfred_vintage_daily" if vintage_iso else "current_revised_series",
        "unit": None,
        "metadata_status": (
            "CSV does not supply units/frequency; verify series notes for the requested vintage, "
            "especially rebased GDP"
        ),
        "missing_count": len(rows) - len(valid),
        "count": len(rows),
        "rows": rows,
    }


def parse_treasury_payload(
    payload: dict[str, Any],
    dataset: str,
    start: str,
    end: str,
) -> list[dict[str, Any]]:
    """Parse US Treasury Fiscal Data JSON into normalized daily rows."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("Treasury response has no data array")
    records = payload["data"]
    rows: list[dict[str, Any]] = []
    for row in records:
        if not isinstance(row, dict):
            continue
        observed = validate_iso_date(str(row.get("record_date") or ""))
        if not start <= observed <= end:
            raise ValueError("Treasury returned an observation outside the requested window")
        if dataset == "tga":
            acct = row.get("account_type")
            if acct == "Treasury General Account (TGA) Closing Balance":
                value, field = row.get("open_today_bal"), "open_today_bal"
            elif (
                acct == "Treasury General Account (TGA)"
                and _decimal_value(row.get("close_today_bal")) is not None
            ):
                value, field = row["close_today_bal"], "close_today_bal"
            else:
                continue
            rows.append(
                {
                    "observation_date": observed,
                    "value": _decimal_value(value),
                    "unit": "USD million",
                    "account_type": acct,
                    "value_field": field,
                }
            )
        else:
            fields = ("debt_held_public_amt", "intragov_hold_amt", "tot_pub_debt_out_amt")
            values = {key: _decimal_value(row.get(key)) for key in fields}
            if all(values[key] is not None for key in fields):
                if (
                    abs(
                        Decimal(str(values[fields[0]]))
                        + Decimal(str(values[fields[1]]))
                        - Decimal(str(values[fields[2]]))
                    )
                    > Decimal("0.01")
                ):
                    raise ValueError("Treasury debt components do not reconcile")
            rows.append({"observation_date": observed, "unit": "USD", **values})
    if records and not rows:
        raise ValueError(
            "Treasury returned records but no recognized closing balance; "
            "inspect raw schema instead of reporting no data"
        )
    dates = [r["observation_date"] for r in rows]
    if len(dates) != len(set(dates)):
        raise ValueError("Multiple selected Treasury observations for a date; inspect dimensions")
    return sorted(rows, key=lambda r: r["observation_date"])


def fetch_treasury_data(
    dataset: str,
    start: str,
    end: str,
    *,
    limit: int | None = None,
    max_pages: int = _DEFAULT_MAX_TREASURY_PAGES,
    fetch: Callable[[str], str] = _http_get_text,
    deadline: float | None = None,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """Fetch official US Treasury Fiscal Data (`tga` or `debt`)."""
    ds_key = str(dataset or "").strip().lower()
    if ds_key not in TREASURY_DATASETS:
        raise ValueError(f"dataset must be one of {sorted(TREASURY_DATASETS)}, got {dataset!r}")
    start_iso = validate_iso_date(start)
    end_iso = validate_iso_date(end)
    if start_iso > end_iso:
        raise ValueError("start must not be later than end")

    eff_deadline: float | None
    if deadline is not None:
        eff_deadline = float(deadline)
        if timeout_s is not None:
            eff_deadline = min(eff_deadline, time.monotonic() + float(timeout_s))
    elif timeout_s is not None:
        eff_deadline = time.monotonic() + float(timeout_s)
    elif fetch is _http_get_text:
        eff_deadline = time.monotonic() + 25.0
    else:
        eff_deadline = None

    path, source_url = TREASURY_DATASETS[ds_key]
    merged: list[dict[str, Any]] = []
    request_urls: list[str] = []
    meta: dict[str, Any] = {}
    complete = True
    capped_pages = max(1, int(max_pages))
    for page_num in range(1, capped_pages + 1):
        page_timeout: float | None = None
        if eff_deadline is not None:
            remaining = eff_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Treasury data pagination exceeded deadline")
            page_timeout = min(25.0, remaining)
        query = {
            "filter": f"record_date:gte:{start_iso},record_date:lte:{end_iso}",
            "sort": "record_date",
            "page[size]": 1000,
            "page[number]": page_num,
        }
        url = TREASURY_BASE + path + "?" + urlencode(query)
        request_urls.append(url)
        raw_page = (
            _http_get_text(url, timeout=page_timeout, deadline=eff_deadline)
            if fetch is _http_get_text and eff_deadline is not None
            else fetch(url)
        )
        payload = json.loads(raw_page)
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise ValueError("Invalid Treasury data response")
        merged.extend(payload["data"])
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        pages = meta.get("total-pages")
        if pages is None:
            raise ValueError("Treasury response missing pagination metadata")
        if page_num >= int(pages):
            break
    else:
        complete = False

    rows = parse_treasury_payload({"data": merged}, ds_key, start_iso, end_iso)
    if limit is not None:
        capped = max(1, int(limit))
        rows = rows[-capped:]

    as_of = rows[-1]["observation_date"] if rows else end_iso
    sources = [
        _make_macro_source(
            identifier=f"treasury:{ds_key}:{start_iso}:{end_iso}",
            route="treasury",
            publisher="US Treasury Fiscal Data",
            title=f"US Treasury {ds_key.upper()} ({start_iso}..{end_iso})",
            as_of=as_of,
            url=source_url,
        )
    ]
    return {
        "_sources": sources,
        "ok": True,
        "status": ("ok" if rows else "empty") if complete else "partial",
        "complete": complete,
        "source": "us_treasury_fiscaldata",
        "source_url": source_url,
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
        "cache": {"hit": False},
        "published_at": None,
        "dataset": ds_key,
        "start": start_iso,
        "end": end_iso,
        "point_in_time": "not_available",
        "date_semantics": (
            "record_date bounds observations only; this endpoint does not supply historical release vintages"
        ),
        "count": len(rows),
        "rows": rows,
        "request_urls": request_urls,
        "provider_metadata": meta,
        "warnings": [] if complete else [f"Pagination capped at {capped_pages} pages; narrow the date range"],
    }


@mcp.tool()
def get_fred_series(
    series: str,
    start: str,
    end: str,
    vintage: str | None = None,
    limit: int | None = None,
) -> _MacroOut:
    """Fetch official FRED or ALFRED macro time series observations.

    Supports point-in-time historical vintages via `vintage` (ALFRED CSV endpoint)
    without falling back to current revised data.

    Args:
        series: FRED series ID (e.g. 'DGS10', 'SOFR', 'CPIAUCSL', 'WALCL').
        start: Window start date YYYY-MM-DD.
        end: Window end date YYYY-MM-DD.
        vintage: Optional ALFRED vintage date YYYY-MM-DD for historical as-known values.
        limit: Optional maximum number of most recent observations to return.

    Returns:
        dict: Observation rows (`observation_date`, `value`), metadata, and `_sources`.
    """
    try:
        res = fetch_fred_series(series=series, start=start, end=end, vintage=vintage, limit=limit)
        env = make_response(
            data=res["rows"],
            source=res["source"],
            symbol=res["series"],
            count=res["count"],
        )
        return {**res, **env}
    except Exception as exc:
        return {
            "ok": False,
            "status": "error",
            "source": "alfred" if vintage else "fred",
            **make_error("upstream_error", str(exc), symbol=series),
        }


@mcp.tool()
def get_treasury_data(
    dataset: str,
    start: str,
    end: str,
    limit: int | None = None,
) -> _MacroOut:
    """Fetch US Treasury Fiscal Data (`tga` daily closing balance or `debt` to the penny).

    Args:
        dataset: Treasury dataset name: 'tga' (Treasury General Account closing balance)
            or 'debt' (Debt to the Penny).
        start: Window start date YYYY-MM-DD.
        end: Window end date YYYY-MM-DD.
        limit: Optional maximum number of most recent observations to return.

    Returns:
        dict: Daily Treasury rows, completeness metadata, warnings, and `_sources`.
    """
    try:
        res = fetch_treasury_data(dataset=dataset, start=start, end=end, limit=limit)
        env = make_response(
            data=res["rows"],
            source=res["source"],
            symbol=res["dataset"],
            count=res["count"],
            incomplete=not bool(res.get("complete", True)),
        )
        return {**res, **env}
    except Exception as exc:
        return {
            "ok": False,
            "status": "error",
            "source": "us_treasury_fiscaldata",
            **make_error("upstream_error", str(exc), symbol=dataset),
        }


@mcp.tool()
def list_macro_catalog() -> _CatalogOut:
    """Return a starter catalog of common FRED series IDs and descriptions.

    Any valid FRED series ID may be queried via `get_fred_series`; this catalog
    lists frequently used rates, inflation, employment, GDP, and liquidity series.
    """
    env = make_response(
        data={"series": dict(CATALOG)},
        source="dalton_macro",
        count=len(CATALOG),
    )
    return {
        "ok": True,
        "status": "ok",
        "series": dict(CATALOG),
        **env,
    }


if __name__ == "__main__":
    mcp.run()
