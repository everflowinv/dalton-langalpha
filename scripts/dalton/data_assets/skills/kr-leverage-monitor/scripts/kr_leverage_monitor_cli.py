#!/usr/bin/env python3
"""kr-leverage-monitor: 韩国市场杠杆/拥挤度日频监控.

数据源:
  - Naver stock.naver.com API trendDeposit:
      客户预托金、信用融资余额（亿韩元），写入 naver_deposit.csv（唯一来源；
      不再向 kofia_credit.csv / kofia_funds.csv 写入 Naver 值）。
  - Naver api.finance.naver.com/siseJson.naver (KOSPI / KOSDAQ):
      指数收盘价 index_close，按日期补缺写入 kofia_kospi.csv / kofia_kosdaq.csv。
  - Naver stock.naver.com API trend/daily (KOSPI / KOSDAQ / FUT):
      日度分主体净买入（现货亿韩元，期货合约张数）。
  - Naver etfItemList.nhn + siseJson.naver:
      单股 2x + 指数杠杆/反向 ETF 快照与价格历史。
  - HKEX / Yahoo / HKEXnews:
      港股 CSOP 单股 L&I (7709/7747/7347) 行情与官方份额。
  - investing.com (curl_cffi):
      VKOSPI 日频 OHLC。

存储: research-outputs/kr-leverage/data/*.csv（按日期增量合并，只增不删）
看板: research-outputs/kr-leverage/index.html（自包含，内嵌 assets/echarts.min.js）

commands: backfill | update | dashboard | run(update+dashboard) | self-test
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Sequence
import csv
import datetime as dt
import io
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import traceback

import requests


def _resolve_workspace() -> Path:
    for var in ("DALTON_DATA_TASK_WORKSPACE", "DALTON_WORKSPACE", "OPENCLAW_WORKSPACE", "WORKDIR"):
        val = (os.environ.get(var) or "").strip()
        if val:
            return Path(val)
    return Path.cwd()


WORKSPACE = _resolve_workspace()
OUT_ROOT = WORKSPACE / "research-outputs" / "kr-leverage"
DATA_DIR = OUT_ROOT / "data"
HTML_PATH = OUT_ROOT / "index.html"
SKILL_DIR = Path(__file__).resolve().parent.parent

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}
TIMEOUT = 30
TODAY = dt.date.today()
QUIET = False
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# ---------------------------------------------------------------- CSV schemas
CREDIT_HEADER = [
    "date", "credit_loan_total", "credit_loan_kospi", "credit_loan_kosdaq",
    "stock_borrow_total", "stock_borrow_kospi", "stock_borrow_kosdaq",
    "unknown8", "collateral_loan",
]
FUNDS_HEADER = [
    "date", "investor_deposit", "deriv_deposit_unverified", "cma_or_rp_unverified",
    "unsettled_margin", "forced_sell_amt", "forced_sell_pct",
]
INDEX_HEADER = ["date", "index_close", "volume", "value", "mcap", "foreign_mcap", "foreign_pct"]
DEPOSIT_HEADER = ["date", "customer_deposit_100mw", "credit_loan_100mw"]
VKOSPI_HEADER = ["date", "close", "open", "high", "low"]


def log(msg: str) -> None:
    if not QUIET:
        print(f"[{dt.datetime.now().strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def get(url: str, *, headers: dict[str, str] | None = None, timeout: int = TIMEOUT, **kwargs) -> requests.Response:
    resp = requests.get(url, headers={**UA, **(headers or {})}, timeout=timeout, **kwargs)
    resp.raise_for_status()
    return resp


def _is_missing_value(v) -> bool:
    """Narrow missing/null test that preserves explicit finite zero (`0`, `0.0`, `'0'`)."""
    if v is None:
        return True
    if isinstance(v, float):
        return not math.isfinite(v)
    if isinstance(v, str):
        return v.strip().lower() in ("", "nan", "none", "null")
    return False


def _parse_number(v) -> float | None:
    if _is_missing_value(v):
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        val = float(v)
        return val if math.isfinite(val) else None
    s = str(v).replace(",", "").strip()
    if not s or s in ("-", "－", "―", "*"):
        return None
    try:
        val = float(s)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _format_yyyymmdd(raw) -> str | None:
    s = str(raw or "").strip()
    if not re.fullmatch(r"\d{8}", s):
        return None
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}"


# ---------------------------------------------------------------- CSV store
def load_csv(path: Path) -> dict[str, dict[str, str]]:
    """Return {date: row-dict} for a date-keyed CSV."""
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8") as f:
        return {
            str(row.get("date") or "").strip(): row
            for row in csv.DictReader(f)
            if str(row.get("date") or "").strip()
        }


def _atomic_write_csv(path: Path, header: Sequence[str], rows_by_key: dict[str, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(header))
            writer.writeheader()
            for key in sorted(rows_by_key):
                row = rows_by_key[key]
                writer.writerow({h: ("" if _is_missing_value(row.get(h)) else row.get(h, "")) for h in header})
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def merge_record_fields(
    existing: dict | None,
    incoming: dict,
    header: Sequence[str],
    *,
    overwrite_existing: bool = False,
) -> dict:
    """Merge `incoming` into `existing`; when `overwrite_existing=False`, existing non-missing values stay intact."""
    base = dict(existing) if existing else {}
    merged: dict = {}
    for col in header:
        prev_val, inc_val = base.get(col), incoming.get(col)
        if overwrite_existing:
            val = inc_val if not _is_missing_value(inc_val) else prev_val
        else:
            val = prev_val if not _is_missing_value(prev_val) else inc_val
        merged[col] = "" if _is_missing_value(val) else val
    return merged


def merge_csv(
    path: Path,
    header: Sequence[str],
    new_rows: dict[str, dict],
    *,
    overwrite_existing: bool = False,
) -> tuple[int, int]:
    """Incrementally merge date-keyed `new_rows` into CSV without duplicating dates."""
    old = load_csv(path)
    before = len(old)
    for date_key, incoming in new_rows.items():
        if not date_key:
            continue
        rec = dict(incoming)
        rec["date"] = date_key
        old[date_key] = merge_record_fields(old.get(date_key), rec, header, overwrite_existing=overwrite_existing)
    added = len(old) - before
    _atomic_write_csv(path, header, old)
    return added, len(old)


def _effective_start_date(default_start: str, csv_paths: Sequence[Path]) -> str:
    """Pull fetch start back to the earliest latest-date among existing target CSVs so gaps auto-fill."""
    earliest = default_start
    for path in csv_paths:
        valid_dates = [d for d in load_csv(path) if DATE_RE.fullmatch(d)]
        if valid_dates:
            last_date = max(valid_dates)
            if last_date < earliest:
                earliest = last_date
    return earliest


# ---------------------------------------------------------------- Naver APIs
NAVER_API = "https://stock.naver.com/api/domestic/market"
NAVER_API_HEADERS = {**UA, "Referer": "https://stock.naver.com/"}
SISE_JSON_URL = "https://api.finance.naver.com/siseJson.naver"

# investorGubun -> FLOW_HEADER column (verified against historical CSV)
FLOW_GUBUN = {
    "individual": ("8000",),
    "foreign": ("9000", "9001"),
    "inst_total": ("1000", "2000", "3000", "3100", "4000", "5000", "6000"),
    "fin_invest": ("1000",),
    "insurance": ("2000",),
    "asset_mgmt": ("3000", "3100"),
    "bank": ("4000",),
    "other_fin": ("5000",),
    "pension": ("6000",),
    "other_corp": ("7100",),
}
FLOW_HEADER = ["date", *FLOW_GUBUN]
FLOW_API_MARKET = {"kospi": "KOSPI", "kosdaq": "KOSDAQ", "futures": "FUT"}
INDEX_SYMBOLS = {"kofia_kospi": "KOSPI", "kofia_kosdaq": "KOSDAQ"}


def _naver_pages(path: str, params: dict, start_iso: str, max_pages: int = 80):
    """Yield rows newest-first, page by page (`startIdx` is 0-based page index), until `start_iso` is covered."""
    for page in range(max_pages):
        r = get(
            f"{NAVER_API}/{path}",
            params={**params, "startIdx": page, "pageSize": 100},
            headers=NAVER_API_HEADERS,
            timeout=TIMEOUT,
        )
        rows = r.json().get("content") or []
        if not rows:
            return
        yield from rows
        oldest = _format_yyyymmdd(rows[-1].get("bizdate"))
        if oldest and oldest <= start_iso:
            return
        time.sleep(0.3)


def parse_sise_json(text: str) -> list[list]:
    """Parse Naver `siseJson.naver` JS-array response into a list of rows."""
    cleaned = text.strip()
    if not cleaned:
        return []
    try:
        arr = json.loads(re.sub(r",\s*\]", "]", cleaned.replace("'", '"')))
    except Exception:
        arr = ast.literal_eval(cleaned)
    return arr if isinstance(arr, list) else []


def fetch_naver_deposit(start_iso: str, *, max_pages: int = 80) -> dict[str, dict]:
    """Fetch Naver 증시자금동향 (`trendDeposit`, 亿韩元) rows keyed by ISO date."""
    fetched: dict[str, dict] = {}
    for row in _naver_pages("trendDeposit", {}, start_iso, max_pages=max_pages):
        iso = _format_yyyymmdd(row.get("bizdate"))
        if not iso or iso < start_iso:
            continue
        dep_num = _parse_number(row.get("customerDeposit"))
        crd_num = _parse_number(row.get("creditLoan"))
        fetched[iso] = {
            "date": iso,
            "customer_deposit_100mw": "" if dep_num is None else (int(dep_num) if dep_num.is_integer() else dep_num),
            "credit_loan_100mw": "" if crd_num is None else (int(crd_num) if crd_num.is_integer() else crd_num),
        }
    return fetched


def sync_naver_deposit(start_date: str) -> tuple[int, int]:
    """Fetch Naver 증시자금동향 (`trendDeposit`, 亿韩元) and incrementally update `naver_deposit.csv` only.

    `kofia_credit.csv` and `kofia_funds.csv` are kept untouched as historical KOFIA tables.
    """
    deposit_path = DATA_DIR / "naver_deposit.csv"
    eff_start = _effective_start_date(start_date, (deposit_path,))
    fetched = fetch_naver_deposit(eff_start)
    added, total = merge_csv(deposit_path, DEPOSIT_HEADER, fetched, overwrite_existing=False)
    log(f"Naver deposit: fetched {len(fetched)} (since {eff_start}), +{added} new, total {total}")
    return added, total


def fetch_index_prices(symbol: str, start_iso: str, end_ymd: str | None = None) -> dict[str, dict]:
    """Fetch daily `index_close` for a Naver index symbol (`KOSPI` / `KOSDAQ`) from `siseJson.naver`."""
    r = get(
        SISE_JSON_URL,
        params={
            "symbol": symbol,
            "requestType": "1",
            "startTime": start_iso.replace("-", ""),
            "endTime": end_ymd or TODAY.strftime("%Y%m%d"),
            "timeframe": "day",
        },
        timeout=TIMEOUT,
    )
    arr = parse_sise_json(r.text)
    rows: dict[str, dict] = {}
    for row in arr[1:]:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        iso = _format_yyyymmdd(row[0])
        if not iso or iso < start_iso:
            continue
        close_val = _parse_number(row[4])
        if close_val is None:
            continue
        rows[iso] = {"date": iso, "index_close": round(close_val, 2)}
    return rows


def sync_index_prices(start_date: str) -> dict[str, tuple[int, int]]:
    """Fetch daily KOSPI & KOSDAQ `index_close` from Naver `siseJson.naver`.

    Only `index_close` matches KOFIA's definition and unit; `mcap`, `foreign_mcap`,
    `foreign_pct`, `volume`, and `value` stay empty for Naver-filled dates while
    preserving existing historical KOFIA rows untouched.
    """
    summary: dict[str, tuple[int, int]] = {}
    for name, symbol in INDEX_SYMBOLS.items():
        path = DATA_DIR / f"{name}.csv"
        eff_start = _effective_start_date(start_date, (path,))
        new_rows = fetch_index_prices(symbol, eff_start)
        added, total = merge_csv(path, INDEX_HEADER, new_rows, overwrite_existing=False)
        log(f"Naver index {name} ({symbol}): fetched {len(new_rows)} (since {eff_start}), +{added} new, total {total}")
        summary[name] = (added, total)
        time.sleep(0.3)
    return summary


def fetch_flows(mkt: str, start_iso: str, *, max_pages: int = 80) -> dict[str, dict]:
    """Fetch daily investor net buying for one market key in `FLOW_API_MARKET`."""
    api_mkt = FLOW_API_MARKET[mkt]
    div = 1 if mkt == "futures" else 1e8
    all_rows: dict[str, dict] = {}
    for row in _naver_pages("trend/daily", {"tradeType": "KRX", "marketType": api_mkt}, start_iso, max_pages=max_pages):
        iso = _format_yyyymmdd(row.get("bizdate"))
        if not iso or iso < start_iso:
            continue
        vals = {str(n.get("investorGubun")): float(n.get("diffValue") or 0) for n in row.get("netAmounts") or []}
        rec: dict[str, object] = {"date": iso}
        for col, codes in FLOW_GUBUN.items():
            rec[col] = int(round(sum(vals.get(c, 0.0) for c in codes) / div))
        all_rows[iso] = rec
    return all_rows


def sync_flows(start_date: str, market_keys=None) -> dict[str, tuple[int, int]]:
    """Investor net buying per day (spot in 억원 = 원/1e8, futures in contracts), Naver stock.naver.com API."""
    summary: dict[str, tuple[int, int]] = {}
    for mkt in FLOW_API_MARKET:
        if market_keys and mkt not in market_keys:
            continue
        path = DATA_DIR / f"naver_flows_{mkt}.csv"
        eff_start = _effective_start_date(start_date, (path,))
        all_rows = fetch_flows(mkt, eff_start)
        added, total = merge_csv(path, FLOW_HEADER, all_rows, overwrite_existing=True)
        log(f"Naver flows {mkt}: fetched {len(all_rows)}, +{added} new, total {total}")
        summary[mkt] = (added, total)
    return summary


# ---------------------------------------------------------------- ETF watchlist
ETF_WATCH_RE = re.compile(r"(삼성전자|하이닉스).*(레버리지)|(레버리지).*(삼성전자|하이닉스)")
# code -> (name, side) where side is "lev" (leveraged long) or "inv" (inverse); dashboard derives sets from this map.
INDEX_ETF_CODES = {
    "122630": ("KODEX 레버리지", "lev"),            # KOSPI200 2x
    "233740": ("KODEX 코스닥150레버리지", "lev"),    # KOSDAQ150 2x
    "252670": ("KODEX 200선물인버스2X", "inv"),      # KOSPI200 -2x (곱버스)
    "251340": ("KODEX 코스닥150선물인버스", "inv"),  # KOSDAQ150 -1x
    "114800": ("KODEX 인버스", "inv"),              # KOSPI200 -1x
}
ETF_SNAP_HEADER = [
    "date", "code", "name", "close", "chg_pct", "nav", "aum_100mw",
    "volume", "value_100mw", "shares_est", "group",
]
ETF_PX_HEADER = ["date", "code", "open", "high", "low", "close", "volume"]

# ---------------------------------------------------------------- HK-listed L&I (CSOP 单股, HKEX)
HK_ETP = {
    "7709": {"name": "CSOP SK海力士 2x (7709.HK)", "lev": 2},
    "7747": {"name": "CSOP 三星电子 2x (7747.HK)", "lev": 2},
    "7347": {"name": "CSOP 三星电子 -2x (7347.HK)", "lev": -2},
}
HK_SNAP_HEADER = [
    "date", "code", "name", "close", "chg_pct", "nav_usd", "nav_date",
    "aum_hkd_100m", "shares_os", "shares_date", "volume_m", "turnover_hkd_100m",
]
HK_PX_HEADER = ["date", "code", "open", "high", "low", "close", "volume"]
HK_NAV_HEADER = ["date", "code", "units_os", "nav_unit", "nav_ccy", "aum_usd", "premium_pct", "src"]
_HKEXNEWS_SID = {"7747": 1000260078}
_HKEX_TOKEN = None


def hkex_token() -> str:
    """HKEX widget API token extracted from the ETP page JS."""
    global _HKEX_TOKEN
    if _HKEX_TOKEN:
        return _HKEX_TOKEN
    for _ in range(5):
        h = get(
            "https://www.hkex.com.hk/Market-Data/Securities-Prices/Exchange-Traded-Products?sc_lang=en",
            timeout=TIMEOUT,
        ).text
        mt = re.search(r'Base64-AES-Encrypted-Token";\s*return "([^"]{30,})"', h)
        if mt:
            _HKEX_TOKEN = mt.group(1)
            return _HKEX_TOKEN
        time.sleep(2)
    raise RuntimeError("HKEX token not found; page layout may have changed")


def hkex_quote(sym: str) -> dict:
    ts = int(time.time() * 1000)
    url = (
        "https://www1.hkex.com.hk/hkexwidget/data/getequityquote"
        f"?sym={sym}&token={hkex_token()}&lang=eng&qid={ts}&callback=j&_={ts}"
    )
    txt = get(url, headers={"Referer": "https://www.hkex.com.hk/"}, timeout=TIMEOUT).text
    return json.loads(txt[txt.index("(") + 1 : txt.rindex(")")])["data"]["quote"]


def _hk_num(v) -> str:
    return "" if v in (None, "", "-") else str(v).replace(",", "")


def _load_composite_csv(path: Path) -> dict[str, dict[str, str]]:
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8") as f:
        return {f"{row['date']}|{row['code']}": row for row in csv.DictReader(f)}


def sync_hk_snapshot() -> None:
    path = DATA_DIR / "hk_etf_snapshots.csv"
    old = _load_composite_csv(path)
    before = len(old)
    iso = TODAY.isoformat()
    for code, spec in HK_ETP.items():
        try:
            q = hkex_quote(code)
        except Exception as e:
            log(f"HKEX quote fail {code}: {e}")
            continue
        aum_hkd, am_num = q.get("f_aum_hkd"), _hk_num(q.get("am"))
        old[f"{iso}|{code}"] = {
            "date": iso, "code": code, "name": spec["name"],
            "close": _hk_num(q.get("ls")), "chg_pct": _hk_num(q.get("pc")),
            "nav_usd": _hk_num(q.get("nav")), "nav_date": q.get("nav_date") or "",
            "aum_hkd_100m": round(float(aum_hkd) / 1e8, 1) if aum_hkd else "",
            "shares_os": _hk_num(q.get("amt_os")), "shares_date": q.get("shares_issued_date") or "",
            "volume_m": _hk_num(q.get("vo")),
            "turnover_hkd_100m": round(float(am_num) * 10, 1) if q.get("am_u") == "B" and am_num else am_num,
        }
        time.sleep(0.5)
    _atomic_write_csv(path, HK_SNAP_HEADER, old)
    log(f"HK ETP snapshot: +{len(old) - before}, total {len(old)}")


def sync_hk_prices(full: bool = False) -> None:
    path = DATA_DIR / "hk_etf_prices.csv"
    old = _load_composite_csv(path)
    before = len(old)
    have_codes = {k.split("|")[1] for k in old}
    for code in HK_ETP:
        rng = "2y" if (full or code not in have_codes) else "1mo"
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{code.lstrip('0')}.HK?range={rng}&interval=1d"
        try:
            res = get(url, timeout=TIMEOUT).json()["chart"]["result"][0]
            tss, qd = res.get("timestamp") or [], res["indicators"]["quote"][0]
        except Exception as e:
            log(f"HK px fail {code}: {e}")
            continue
        for i, ts in enumerate(tss):
            iso = (dt.datetime.fromtimestamp(ts, dt.timezone.utc) + dt.timedelta(hours=8)).date().isoformat()
            c = qd["close"][i]
            if c is None:
                continue
            old[f"{iso}|{code}"] = {
                "date": iso, "code": code,
                "open": round(qd["open"][i], 3) if qd["open"][i] is not None else "",
                "high": round(qd["high"][i], 3) if qd["high"][i] is not None else "",
                "low": round(qd["low"][i], 3) if qd["low"][i] is not None else "",
                "close": round(c, 3), "volume": qd["volume"][i] or 0,
            }
        time.sleep(0.5)
    _atomic_write_csv(path, HK_PX_HEADER, old)
    log(f"HK ETP prices: +{len(old) - before}, total {len(old)}")


def hkexnews_stockid(code: str = "7747") -> int:
    try:
        r = get(
            "https://www1.hkexnews.hk/search/prefix.do",
            params={"callback": "cb", "lang": "EN", "type": "A", "name": code, "market": "SEHK"},
            timeout=TIMEOUT,
        )
        d = json.loads(re.search(r"callback\((.*)\);", r.text, re.S).group(1))
        return d["stockInfo"][0]["stockId"]
    except Exception as e:
        log(f"hkexnews prefix.do fail ({e}), using cached stockId")
        return _HKEXNEWS_SID[code]


def fetch_hkexnews_xlsx_filings(from_ymd: str, *, to_ymd: str | None = None, row_range: int = 800) -> list[dict]:
    """Query HKEXnews titleSearchServlet for L&I daily trading XLSX filings."""
    sid = hkexnews_stockid()
    r = get(
        "https://www1.hkexnews.hk/search/titleSearchServlet.do",
        params={
            "sortDir": "0", "sortByOptions": "DateTime", "category": "0", "market": "SEHK",
            "stockId": str(sid), "documentType": "-1", "fromDate": from_ymd,
            "toDate": to_ymd or TODAY.strftime("%Y%m%d"), "title": "", "searchType": "1",
            "t1code": "-2", "t2Gcode": "-2", "t2code": "-2", "rowRange": str(row_range), "lang": "E",
        },
        timeout=60,
    )
    recs = json.loads(json.loads(r.text)["result"])
    return [x for x in recs if str(x.get("FILE_LINK", "")).endswith(".xlsx")]


def parse_hk_lni_xlsx(content: bytes, src: str) -> list[dict]:
    import openpyxl

    ws = openpyxl.load_workbook(io.BytesIO(content), data_only=True).worksheets[0]
    rows: dict[str, dict[int, object]] = {}
    codecols: dict[int, str] = {}
    for row in ws.iter_rows(values_only=True):
        label = str(row[0] or "").strip()
        if not label:
            continue
        cells = {ci: v for ci, v in enumerate(row) if ci > 0 and v is not None and str(v).strip() != ""}
        rows[label.lower()] = cells
        if label == "Stock Code":
            codecols = {ci: str(v).lstrip("0") or "0" for ci, v in cells.items()}
    if not codecols:
        return []

    def find(prefix: str):
        for lab, cells in rows.items():
            if lab.startswith(prefix):
                return cells
        return {}

    dates, units = find("date"), find("total units outstanding (hong kong units")
    navs, aums = find("n.a.v. per unit in trading currency"), find("asset under management (hong kong units")
    prem = find("premium / discount")
    out = []
    for ci, code in codecols.items():
        if code not in HK_ETP:
            continue
        d = dates.get(ci)
        if not hasattr(d, "date"):
            continue
        out.append({
            "date": d.date().isoformat(), "code": code,
            "units_os": units.get(ci, ""), "nav_unit": navs.get(ci, ""),
            "nav_ccy": navs.get(ci - 1, ""), "aum_usd": aums.get(ci, ""),
            "premium_pct": prem.get(ci, ""), "src": src,
        })
    return out


def sync_hk_nav(full: bool = False) -> None:
    path = DATA_DIR / "hk_nav_daily.csv"
    old = _load_composite_csv(path)
    known_src = {row.get("src", "") for row in old.values()}
    before = len(old)
    from_d = "20250520" if (full or not old) else (TODAY - dt.timedelta(days=21)).strftime("%Y%m%d")
    xlsx = [x for x in fetch_hkexnews_xlsx_filings(from_d) if x.get("FILE_LINK") not in known_src]
    log(f"HK NAV filings: {len(xlsx)} new xlsx to parse (since {from_d})")
    fails = 0
    for i, rec in enumerate(reversed(xlsx)):
        link = rec["FILE_LINK"]
        try:
            fr = get("https://www1.hkexnews.hk" + link, timeout=60)
            for row in parse_hk_lni_xlsx(fr.content, link):
                old[f"{row['date']}|{row['code']}"] = row
        except Exception as e:
            fails += 1
            log(f"HK NAV parse fail {link}: {e}")
        if i and i % 50 == 0:
            log(f"  ...{i}/{len(xlsx)}")
        time.sleep(0.35)
    _atomic_write_csv(path, HK_NAV_HEADER, old)
    log(f"HK NAV history: +{len(old) - before}, total {len(old)}, fails {fails}")


def etf_list_snapshot() -> list[dict]:
    url = "https://finance.naver.com/api/sise/etfItemList.nhn?etfType=0&targetColumn=market_sum&sortOrder=desc"
    return get(url, timeout=TIMEOUT).json()["result"]["etfItemList"]


def sync_etf_snapshot() -> list[dict]:
    items = etf_list_snapshot()
    watch = [it for it in items if ETF_WATCH_RE.search(it.get("itemname", "")) or it["itemcode"] in INDEX_ETF_CODES]
    iso = TODAY.isoformat()
    new, wl = {}, []
    for it in watch:
        code = it["itemcode"]
        group = "index" if code in INDEX_ETF_CODES else "single"
        nav, aum = it.get("nav") or 0, it.get("marketSum") or 0
        new[f"{iso}|{code}"] = {
            "date": iso, "code": code, "name": it["itemname"],
            "close": it.get("nowVal", ""), "chg_pct": it.get("changeRate", ""),
            "nav": it.get("nav", ""), "aum_100mw": it.get("marketSum", ""),
            "volume": it.get("quant", ""), "value_100mw": round((it.get("amonut") or 0) / 100, 1),
            "shares_est": round(aum * 1e8 / nav) if nav else "", "group": group,
        }
        wl.append({"code": code, "name": it["itemname"], "group": group})
    path = DATA_DIR / "etf_2x_snapshots.csv"
    old = _load_composite_csv(path)
    before = len(old)
    old.update(new)
    _atomic_write_csv(path, ETF_SNAP_HEADER, old)
    (DATA_DIR / "etf_watchlist.json").write_text(json.dumps(wl, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"ETF snapshot: {len(new)} watchlist items, snapshots +{len(old) - before}, total {len(old)}")
    return wl


def sync_etf_prices(wl: list[dict], start: str = "20260527") -> None:
    path = DATA_DIR / "etf_2x_prices.csv"
    old = _load_composite_csv(path)
    before = len(old)
    have_codes = {k.split("|")[1] for k in old}
    for item in wl:
        code = item["code"]
        eff_start = start
        if code not in have_codes:
            eff_start = "20240101" if item.get("group") == "index" else "20260527"
        r = get(
            SISE_JSON_URL,
            params={
                "symbol": code, "requestType": "1", "startTime": eff_start,
                "endTime": TODAY.strftime("%Y%m%d"), "timeframe": "day",
            },
            timeout=TIMEOUT,
        )
        try:
            arr = parse_sise_json(r.text)
        except Exception:
            log(f"ETF px parse fail {code}")
            continue
        for row in arr[1:]:
            if len(row) < 6:
                continue
            iso = _format_yyyymmdd(row[0])
            if not iso:
                continue
            old[f"{iso}|{code}"] = {
                "date": iso, "code": code, "open": row[1], "high": row[2],
                "low": row[3], "close": row[4], "volume": row[5],
            }
        time.sleep(0.3)
    _atomic_write_csv(path, ETF_PX_HEADER, old)
    log(f"ETF prices: +{len(old) - before} rows, total {len(old)}")


# ---------------------------------------------------------------- VKOSPI (investing.com)
INV_PAIR_VKOSPI = "956761"


def fetch_vkospi_rows(start_iso: str, end_iso: str | None = None) -> dict[str, dict]:
    """Fetch VKOSPI daily OHLC from investing.com via `curl_cffi`."""
    from curl_cffi import requests as cf

    r = cf.get(
        f"https://api.investing.com/api/financialdata/historical/{INV_PAIR_VKOSPI}",
        params={
            "start-date": start_iso,
            "end-date": end_iso or TODAY.isoformat(),
            "time-frame": "Daily",
            "add-missing-rows": "false",
        },
        headers={"domain-id": "www", "Referer": "https://www.investing.com/", "Accept": "application/json"},
        impersonate="chrome124",
        timeout=60,
    )
    r.raise_for_status()
    rows = {}
    for it in r.json().get("data", []):
        d = dt.datetime.fromtimestamp(int(it["rowDateRaw"]), dt.UTC).strftime("%Y-%m-%d")
        rows[d] = {
            "date": d,
            "close": round(float(it["last_closeRaw"]), 2),
            "open": round(float(it["last_openRaw"]), 2),
            "high": round(float(it["last_maxRaw"]), 2),
            "low": round(float(it["last_minRaw"]), 2),
        }
    return rows


def sync_vkospi(full: bool = False) -> None:
    """VKOSPI 日频 (2013-08 起), investing.com 历史接口 (curl_cffi impersonate)."""
    try:
        start = "2003-01-01" if full else (TODAY - dt.timedelta(days=30)).isoformat()
        rows = fetch_vkospi_rows(start)
    except ImportError:
        log("vkospi: curl_cffi missing, skip (pip install curl_cffi)")
        return
    merge_csv(DATA_DIR / "vkospi.csv", VKOSPI_HEADER, rows, overwrite_existing=True)
    log(f"vkospi: {len(rows)} rows merged (latest {max(rows) if rows else '-'})")


# ---------------------------------------------------------------- dashboard
def build_dashboard() -> dict:
    import pandas as pd

    def rd(name: str, cols: Sequence[str]) -> pd.DataFrame:
        p = DATA_DIR / f"{name}.csv"
        if not p.exists():
            return pd.DataFrame(columns=list(cols))
        df = pd.read_csv(p)
        for col in cols:
            if col not in df.columns:
                df[col] = pd.NA
        return df

    deposit = rd("naver_deposit", DEPOSIT_HEADER)
    credit_hist = rd("kofia_credit", CREDIT_HEADER)
    funds_hist = rd("kofia_funds", FUNDS_HEADER)
    kospi = rd("kofia_kospi", INDEX_HEADER)
    kosdaq = rd("kofia_kosdaq", INDEX_HEADER)
    for df in (deposit, credit_hist, funds_hist, kospi, kosdaq):
        if not df.empty:
            df.sort_values("date", inplace=True)

    vk = rd("vkospi", VKOSPI_HEADER)
    if not vk.empty:
        vk.sort_values("date", inplace=True)
        vk["close"] = pd.to_numeric(vk["close"], errors="coerce")

    # Credit balance and customer deposit come exclusively from naver_deposit.csv (亿₩);
    # KOFIA tables supply historical sub-series (split, collateral, unsettled/forced_sell, mcap) through 2026-11-25.
    m = deposit[["date", "customer_deposit_100mw", "credit_loan_100mw"]].merge(
        credit_hist[["date", "credit_loan_kospi", "credit_loan_kosdaq", "collateral_loan"]],
        on="date",
        how="outer",
    )
    m = m.merge(
        funds_hist[["date", "unsettled_margin", "forced_sell_amt", "forced_sell_pct"]],
        on="date",
        how="outer",
    )
    m = m.merge(
        kospi[["date", "index_close", "mcap", "foreign_pct"]].rename(
            columns={"index_close": "kospi", "mcap": "kospi_mcap", "foreign_pct": "kospi_foreign_pct"}
        ),
        on="date",
        how="outer",
    )
    m = m.merge(
        kosdaq[["date", "index_close", "mcap"]].rename(
            columns={"index_close": "kosdaq", "mcap": "kosdaq_mcap"}
        ),
        on="date",
        how="left",
    )
    m.sort_values("date", inplace=True)
    m.reset_index(drop=True, inplace=True)
    for c in m.columns:
        if c != "date":
            m[c] = pd.to_numeric(m[c], errors="coerce")

    m["credit_loan_m"] = m["credit_loan_100mw"] * 100  # 亿₩ -> 百万₩
    m["investor_deposit_m"] = m["customer_deposit_100mw"] * 100  # 亿₩ -> 百万₩
    m["credit_t"] = m["credit_loan_100mw"] / 10_000  # 亿₩ -> 兆₩
    m["deposit_t"] = m["customer_deposit_100mw"] / 10_000  # 亿₩ -> 兆₩
    m["credit_kospi_t"] = m["credit_loan_kospi"] / 1_000_000
    m["credit_kosdaq_t"] = m["credit_loan_kosdaq"] / 1_000_000
    m["collateral_t"] = m["collateral_loan"] / 1_000_000
    m["margin_t"] = m["unsettled_margin"] / 1_000_000
    m["fsell_bw"] = m["forced_sell_amt"] / 100  # 百万₩ -> 亿₩
    m["credit_to_deposit"] = m["credit_loan_100mw"] / m["customer_deposit_100mw"] * 100
    m["total_mcap"] = m["kospi_mcap"] + m["kosdaq_mcap"]
    m["credit_to_mcap"] = m["credit_loan_m"] / m["total_mcap"] * 100
    m["margin_to_deposit"] = m["unsettled_margin"] / m["investor_deposit_m"] * 100
    m["credit_peak_1y"] = m["credit_t"].rolling(252, min_periods=20).max()
    m["credit_drawdown"] = (m["credit_t"] / m["credit_peak_1y"] - 1) * 100

    # Single latest row anchored on naver_deposit.csv so KPIs and composite always read the same date.
    # The latest naver_deposit.csv date wins even when that row's fields are empty.
    deposit_dates = deposit["date"].dropna().astype(str)
    latest_rows = m[m["date"].astype(str) == deposit_dates.iloc[-1]] if not deposit_dates.empty else m.iloc[0:0]
    latest = latest_rows.iloc[-1] if not latest_rows.empty else None
    credit_asof = str(latest["date"]) if latest is not None else ""

    def row_val(row, col: str, digits: int):
        if row is None or pd.isna(row[col]):
            return None
        val = float(row[col])
        return round(val, digits) if math.isfinite(val) else None

    def pctile_at(row, col: str, window=None):
        """Percentile of `row[col]` within series; returns None if paused/missing on `row`."""
        if row is None or pd.isna(row[col]):
            return None
        val = float(row[col])
        if not math.isfinite(val):
            return None
        s = m[col].dropna()
        if s.empty:
            return None
        ref = s.tail(window) if window else s
        return round(float((ref <= val).mean() * 100), 1)

    def chg5_at(row, col: str):
        """5-obs change for `row[col]`; returns None if paused/missing on `row`."""
        if row is None or pd.isna(row[col]):
            return None
        s = m.loc[: row.name, col].dropna()
        if len(s) < 6:
            return None
        diff = float(s.iloc[-1] - s.iloc[-6])
        return round(diff, 2) if math.isfinite(diff) else None

    # Composite crowding gauge: mean of 3y percentiles across metrics available on `latest`
    comp_parts = {
        label: pctile_at(latest, col, 756)
        for col, label in [
            ("credit_to_deposit", "融资/预托金"),
            ("credit_to_mcap", "融资/总市值"),
            ("credit_t", "融资余额"),
            ("margin_to_deposit", "未收金/预托金"),
        ]
    }
    comp_vals = [v for v in comp_parts.values() if v is not None]
    composite = round(sum(comp_vals) / len(comp_vals), 1) if comp_vals else None

    # Investor flows (derived from FLOW_API_MARKET)
    flows = {}
    for mkt in FLOW_API_MARKET:
        f = rd(f"naver_flows_{mkt}", FLOW_HEADER)
        if f.empty:
            continue
        f.sort_values("date", inplace=True)
        for c in f.columns:
            if c != "date":
                f[c] = pd.to_numeric(f[c], errors="coerce")
        f["indiv_cum20"] = f["individual"].rolling(20, min_periods=1).sum()
        f["foreign_cum20"] = f["foreign"].rolling(20, min_periods=1).sum()
        f["inst_cum20"] = f["inst_total"].rolling(20, min_periods=1).sum()
        f["foreign_cumsum"] = f["foreign"].cumsum()
        flows[mkt] = f

    # ETF
    etf_snap = rd("etf_2x_snapshots", ETF_SNAP_HEADER)
    etf_px = rd("etf_2x_prices", ETF_PX_HEADER)
    etf_table, etf_flow_series, etf_shares_hist = [], {}, {}
    if not etf_snap.empty:
        etf_snap["group"] = etf_snap["group"].fillna("single").replace("", "single")
        last_day = etf_snap["date"].max()
        for _, r0 in etf_snap[etf_snap["date"] == last_day].iterrows():
            aum = pd.to_numeric(r0["aum_100mw"], errors="coerce")
            chg = pd.to_numeric(r0["chg_pct"], errors="coerce")
            lev = 2 if r0["group"] == "single" else None
            est_flow = round((lev - 1) * (chg / 100) * aum, 0) if lev and pd.notna(aum) and pd.notna(chg) else None
            shares = pd.to_numeric(r0.get("shares_est"), errors="coerce")
            etf_table.append({
                "code": str(r0["code"]).zfill(6), "name": r0["name"], "group": r0["group"],
                "close": r0["close"], "chg_pct": r0["chg_pct"], "aum": r0["aum_100mw"],
                "value": r0["value_100mw"], "est_rebalance": est_flow,
                "shares_mn": None if pd.isna(shares) else round(float(shares) / 1e6, 1), "date": last_day,
            })
        etf_table.sort(key=lambda x: (x["group"] != "single", -(pd.to_numeric(x["aum"], errors="coerce") or 0)))
        sh = etf_snap.copy()
        sh["shares_mn"] = pd.to_numeric(sh.get("shares_est"), errors="coerce") / 1e6
        sh = sh.dropna(subset=["shares_mn"])
        if not sh.empty:
            dates = sorted(sh["date"].unique())
            for _, gdf in sh.groupby("code"):
                by_date = dict(zip(gdf["date"], gdf["shares_mn"].round(1)))
                etf_shares_hist[gdf["name"].iloc[-1]] = [by_date.get(d) for d in dates]
            etf_shares_hist = {"dates": dates, "series": etf_shares_hist}
    idx_turnover = {}
    if not etf_px.empty:
        etf_px["value_100mw"] = (
            pd.to_numeric(etf_px["close"], errors="coerce") * pd.to_numeric(etf_px["volume"], errors="coerce") / 1e8
        )
        single_codes = {t["code"] for t in etf_table if t["group"] == "single"} or None
        etf_px["code6"] = etf_px["code"].astype(str).str.zfill(6)
        px_single = etf_px[etf_px["code6"].isin(single_codes)] if single_codes else etf_px
        agg = px_single.groupby("date")["value_100mw"].sum().round(0)
        etf_flow_series = {"dates": list(agg.index), "value": [None if pd.isna(v) else v for v in agg]}
        for label in ("lev", "inv"):
            codes = {code for code, (_, side) in INDEX_ETF_CODES.items() if side == label}
            sub = etf_px[etf_px["code6"].isin(codes)]
            if sub.empty:
                continue
            a = sub.groupby("date")["value_100mw"].sum().round(0)
            idx_turnover.setdefault("dates", sorted(set(idx_turnover.get("dates", [])) | set(a.index)))
            idx_turnover[label] = a
        if idx_turnover:
            dates = idx_turnover["dates"]
            for label in ("lev", "inv"):
                a = idx_turnover.get(label)
                idx_turnover[label] = [
                    None if a is None or d not in a.index or pd.isna(a[d]) else float(a[d]) for d in dates
                ]

    # HK-listed L&I (CSOP 单股)
    hk_snap = rd("hk_etf_snapshots", HK_SNAP_HEADER)
    hk_px = rd("hk_etf_prices", HK_PX_HEADER)
    hk_table, hk_turnover, hk_units = [], {}, {}
    if not hk_snap.empty:
        hk_snap["code"] = hk_snap["code"].astype(str).str.zfill(4)
        last_day = hk_snap["date"].max()
        for _, r0 in hk_snap[hk_snap["date"] == last_day].iterrows():
            code = r0["code"]
            lev = HK_ETP.get(code, {}).get("lev")
            aum = pd.to_numeric(r0["aum_hkd_100m"], errors="coerce")
            chg = pd.to_numeric(r0["chg_pct"], errors="coerce")
            est_flow = round((lev - 1) * (chg / 100) * aum, 0) if lev and pd.notna(aum) and pd.notna(chg) else None
            shares = pd.to_numeric(r0.get("shares_os"), errors="coerce")
            hk_table.append({
                "code": code, "name": r0["name"], "lev": lev,
                "close": r0["close"], "chg_pct": r0["chg_pct"],
                "aum": None if pd.isna(aum) else float(aum), "value": r0["turnover_hkd_100m"],
                "est_rebalance": est_flow,
                "shares_mn": None if pd.isna(shares) else round(float(shares) / 1e6, 1), "date": last_day,
            })
    if not hk_px.empty:
        hk_px["code"] = hk_px["code"].astype(str).str.zfill(4)
        hk_px["turnover_100m"] = (
            pd.to_numeric(hk_px["close"], errors="coerce") * pd.to_numeric(hk_px["volume"], errors="coerce") / 1e8
        )
        dates = sorted(hk_px["date"].unique())
        hk_turnover = {
            "dates": dates,
            "series": {
                HK_ETP.get(code, {}).get("name", code): [
                    dict(zip(gdf["date"], gdf["turnover_100m"].round(1))).get(d) for d in dates
                ]
                for code, gdf in hk_px.groupby("code")
            },
        }
    hk_nav = rd("hk_nav_daily", HK_NAV_HEADER)
    if not hk_nav.empty:
        hk_nav["code"] = hk_nav["code"].astype(str).str.lstrip("0")
        hk_nav = hk_nav[hk_nav["code"].isin(HK_ETP)]
        hk_nav["units_mn"] = pd.to_numeric(hk_nav["units_os"], errors="coerce") / 1e6
        hk_nav["nav"] = pd.to_numeric(hk_nav["nav_unit"], errors="coerce")
        hk_nav = hk_nav.dropna(subset=["units_mn"]).sort_values("date")
        dates = sorted(hk_nav["date"].unique())
        units_s, flow_s = {}, {}
        for code, gdf in hk_nav.groupby("code"):
            name = HK_ETP[code]["name"]
            by_u = dict(zip(gdf["date"], gdf["units_mn"].round(2)))
            units_s[name] = [by_u.get(d) for d in dates]
            g = gdf.set_index("date")
            fl = (g["units_mn"].diff() * 1e6 * g["nav"].shift(1) / 1e8).round(2)
            by_f = {d: (None if pd.isna(v) else float(v)) for d, v in fl.items()}
            flow_s[name] = [by_f.get(d) for d in dates]
        hk_units = {"dates": dates, "units": units_s, "flow": flow_s}

    def ser(df, col: str, r=None):
        d = df[["date", col]].dropna()
        vals = d[col].round(r) if r is not None else d[col]
        return {"dates": list(d["date"]), "values": [None if pd.isna(v) else float(v) for v in vals]}

    def aligned(df, spec: dict[str, tuple[str, int]]):
        cols = [c for c, _ in spec.values()]
        d = df[df[cols].notna().any(axis=1)]
        out = {"dates": list(d["date"])}
        for key, (col, digits) in spec.items():
            out[key] = [None if pd.isna(v) else round(float(v), digits) for v in d[col]]
        return out

    def kpi(name, val, unit, d5, pfull, p3y):
        return {"name": name, "value": val, "unit": unit, "chg5d": d5, "pct_full": pfull, "pct_3y": p3y}

    kpis = [
        kpi("信用融资余额", row_val(latest, "credit_t", 2), "兆₩", chg5_at(latest, "credit_t"),
            pctile_at(latest, "credit_t"), pctile_at(latest, "credit_t", 756)),
        kpi("融资/预托金", row_val(latest, "credit_to_deposit", 1), "%", chg5_at(latest, "credit_to_deposit"),
            pctile_at(latest, "credit_to_deposit"), pctile_at(latest, "credit_to_deposit", 756)),
        kpi("融资/总市值", row_val(latest, "credit_to_mcap", 3), "%", chg5_at(latest, "credit_to_mcap"),
            pctile_at(latest, "credit_to_mcap"), pctile_at(latest, "credit_to_mcap", 756)),
        kpi("投资者预托金", row_val(latest, "deposit_t", 1), "兆₩", chg5_at(latest, "deposit_t"),
            pctile_at(latest, "deposit_t"), pctile_at(latest, "deposit_t", 756)),
        kpi("反向卖出金额", row_val(latest, "fsell_bw", 0), "亿₩", chg5_at(latest, "fsell_bw"),
            pctile_at(latest, "fsell_bw"), pctile_at(latest, "fsell_bw", 756)),
        kpi("反向卖出/未收金", row_val(latest, "forced_sell_pct", 1), "%", chg5_at(latest, "forced_sell_pct"),
            pctile_at(latest, "forced_sell_pct"), pctile_at(latest, "forced_sell_pct", 756)),
        kpi("融资余额 vs 1年峰值", row_val(latest, "credit_drawdown", 1), "%", None, None, None),
        kpi("担保融资余额", row_val(latest, "collateral_t", 2), "兆₩", chg5_at(latest, "collateral_t"),
            pctile_at(latest, "collateral_t"), pctile_at(latest, "collateral_t", 756)),
    ]
    if not vk.empty:
        vs = vk.loc[vk["date"].astype(str) <= credit_asof, "close"].dropna() if credit_asof else vk["close"].iloc[0:0]
        if not vs.empty:
            last_vk = float(vs.iloc[-1])
            kpis.append(kpi(
                "VKOSPI 波动率指数", round(last_vk, 2), "pt",
                round(last_vk - float(vs.iloc[-6]), 2) if len(vs) > 5 else None,
                round(float((vs <= last_vk).mean() * 100), 1),
                round(float((vs.tail(756) <= last_vk).mean() * 100), 1),
            ))

    credit_df = m[m[["credit_t", "credit_kospi_t", "credit_kosdaq_t"]].notna().any(axis=1)]
    credit_chart = {
        "dates": list(credit_df["date"]),
        "total": [None if pd.isna(v) else round(float(v), 2) for v in credit_df["credit_t"]],
        "kospi": [None if pd.isna(v) else round(float(v), 2) for v in credit_df["credit_kospi_t"]],
        "kosdaq": [None if pd.isna(v) else round(float(v), 2) for v in credit_df["credit_kosdaq_t"]],
        "index": [None if pd.isna(v) else round(float(v), 1) for v in credit_df["kospi"]],
    }
    payload = {
        "generated": dt.datetime.now().strftime("%Y-%m-%d %H:%M ET"),
        "asof": {
            "credit": credit_asof,
            "flows": str(max((f["date"].max() for f in flows.values()), default="")),
            "etf": etf_table[0]["date"] if etf_table else "",
        },
        "composite": composite,
        "composite_parts": comp_parts,
        "kpis": kpis,
        "credit": credit_chart,
        "ratios": aligned(m, {"c2d": ("credit_to_deposit", 1), "c2m": ("credit_to_mcap", 3), "collateral": ("collateral_t", 2)}),
        "funds": aligned(m, {"deposit": ("deposit_t", 1), "margin": ("margin_t", 2), "fsell": ("fsell_bw", 0), "fsell_pct": ("forced_sell_pct", 1)}),
        "foreign": {"kospi_pct": ser(m, "kospi_foreign_pct", r=2)},
        "flows": {
            mkt: {
                "dates": list(f["date"]),
                "indiv20": [round(float(v), 0) if pd.notna(v) else None for v in f["indiv_cum20"]],
                "foreign20": [round(float(v), 0) if pd.notna(v) else None for v in f["foreign_cum20"]],
                "inst20": [round(float(v), 0) if pd.notna(v) else None for v in f["inst_cum20"]],
                "foreign_cumsum": [round(float(v), 0) if pd.notna(v) else None for v in f["foreign_cumsum"]],
            }
            for mkt, f in flows.items()
        },
        "etf": {"table": etf_table, "turnover": etf_flow_series, "idx_turnover": idx_turnover, "shares_hist": etf_shares_hist},
        "hk": {"table": hk_table, "turnover": hk_turnover, "units": hk_units},
        "vkospi": (
            {"dates": list(vk.dropna(subset=["close"])["date"]), "close": [round(float(v), 2) for v in vk.dropna(subset=["close"])["close"]]}
            if not vk.empty else {"dates": [], "close": []}
        ),
        "kospi_ref": ser(m, "kospi", r=1),
    }

    def _finite(o):
        if isinstance(o, float):
            return o if math.isfinite(o) else None
        if isinstance(o, dict):
            return {k: _finite(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [_finite(v) for v in o]
        return o

    html = HTML_TEMPLATE.replace("__PAYLOAD__", json.dumps(_finite(payload), ensure_ascii=False, allow_nan=False))
    echarts_js = SKILL_DIR / "assets" / "echarts.min.js"
    if echarts_js.exists():
        html = html.replace(
            '<script src="https://cdn.jsdelivr.net/npm/echarts@5.5.0/dist/echarts.min.js"></script>',
            "<script>" + echarts_js.read_text(encoding="utf-8") + "</script>",
        )
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    HTML_PATH.write_text(html, encoding="utf-8")
    log(f"dashboard written: {HTML_PATH} ({HTML_PATH.stat().st_size // 1024} KB)")
    return {"ok": True, "html": str(HTML_PATH), "asof": payload["asof"]}


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>韩国杠杆/拥挤度监控 · KR Leverage Monitor</title>
<script src="https://cdn.jsdelivr.net/npm/echarts@5.5.0/dist/echarts.min.js"></script>
<style>
:root{--bg:#f4f6f9;--card:#ffffff;--tx:#1c2733;--mut:#5a6b7b;--acc:#1565c0;--red:#d32f2f;--grn:#2e7d32;--yel:#ef6c00}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--tx);font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif}
.wrap{max-width:1280px;margin:0 auto;padding:20px}
h1{font-size:22px;margin:0 0 4px}
.sub{color:var(--mut);font-size:12px;margin-bottom:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:12px;margin-bottom:16px}
.card{background:var(--card);border-radius:10px;padding:14px 16px;border:1px solid #e3e9ef;box-shadow:0 1px 3px rgba(30,45,60,.06)}
.kpi .name{color:var(--mut);font-size:12px}
.kpi .val{font-size:24px;font-weight:600;margin:2px 0}
.kpi .meta{font-size:11px;color:var(--mut)}
.kpi .pct{display:inline-block;padding:1px 6px;border-radius:4px;font-size:11px;margin-left:6px}
.chart{height:340px}
.section{margin:22px 0 8px;font-size:15px;font-weight:600;border-left:3px solid var(--acc);padding-left:8px}
table{width:100%;border-collapse:collapse;font-size:12px}
th,td{padding:6px 8px;text-align:right;border-bottom:1px solid #d6dee6}
th:first-child,td:first-child{text-align:left}
th{color:var(--mut);font-weight:500}
.gauge{display:flex;align-items:center;gap:20px}
.gnum{font-size:44px;font-weight:700}
.note{color:var(--mut);font-size:11px;line-height:1.6;margin-top:16px}
.interp{margin-top:10px;padding:10px 12px;background:#f7f9fc;border-left:3px solid #90a4ae;color:#415466;font-size:12px;line-height:1.7}
.interp b{color:#1f3345}
.up{color:var(--red)}.dn{color:#1565c0}
</style>
</head>
<body>
<div class="wrap">
<h1>🇰🇷 韩国市场杠杆 / 拥挤度监控</h1>
<div class="sub" id="sub"></div>
<div class="sub" id="flow_notice" style="color:#b45309" hidden></div>

<div class="grid" id="kpis"></div>

<div class="card gauge">
  <div><div class="kpi name" style="color:var(--mut);font-size:12px">综合拥挤度（近3年分位均值）</div>
  <div class="gnum" id="gnum">–</div></div>
  <div id="gparts" style="font-size:12px;color:var(--mut)"></div>
</div>

<div class="section">散户信用融资余额（Naver 同源，兆韩元）</div>
<div class="card"><div id="c_credit" class="chart"></div><div class="interp"><b>怎么读：</b>信用融资余额是散户借钱买股后尚未偿还的存量，是韩国杠杆的主指标。总额统一采用 Naver 证市资金动向单一来源，避免口径拼接台阶；KOSPI/KOSDAQ 分项保留截至 2026-11-25 的历史曲线。</div></div>

<div class="section">杠杆比率</div>
<div class="card"><div id="c_ratio" class="chart"></div><div class="interp"><b>怎么读：</b>融资/预托金采用 Naver 同源计算，衡量“已借出的子弹 / 账户可用现金”。融资/总市值与担保融资保留截至 2026-11-25 的历史曲线，停更后不计入当日读数与综合分。</div></div>

<div class="section">预托金 · 未收金 · 强制反向卖出</div>
<div class="card"><div id="c_funds" class="chart"></div><div class="interp"><b>怎么读：</b>预托金采用 Naver 单一来源持续更新；未收金与强制反向卖出保留截至 2026-11-25 的历史曲线，停更后不计入当日读数。</div></div>

<div class="section">投资者资金流（Naver/KRX，亿韩元，20日滚动累计）</div>
<div class="card"><div id="c_flows" class="chart"></div><div class="interp"><b>怎么读：</b>个人在下跌时净买、外资与机构净卖，是典型“散户接盘”。20日累计用于过滤单日噪声。</div></div>

<div class="section">KOSPI200 期货 — 外资净买入累计（合约张数）</div>
<div class="card"><div id="c_fut" class="chart"></div><div class="interp"><b>怎么读：</b>外资是 KOSPI200 期货的主要方向性参与者。累计净买上升代表增加多头或回补空头，下降代表增加空头/对冲。</div></div>

<div class="section">VKOSPI — KOSPI200 隐含波动率指数（investing.com KSVKOSPI，2013 至今）</div>
<div class="card"><div id="c_vk" class="chart"></div><div class="interp"><b>怎么读：</b>VKOSPI 是 KOSPI200 期权隐含波动率指数（韩版 VIX），衡量期权市场对未来 30 天波动的定价，也是恐慌/对冲需求的直接读数。</div></div>

<div class="section">单股 2x 杠杆 ETF（KRX 上市，三星电子/SK海力士，2026-05-27 起）</div>
<div class="card"><div id="c_etf" class="chart" style="height:260px"></div>
<table id="etf_table"></table><div class="interp"><b>怎么读：</b>单股 2x 产品把三星电子/海力士日收益放大两倍。理论收盘再平衡为模型估算，不是管理人实际成交披露。</div></div>

<div class="section">指数杠杆 / 反向 ETF 成交额（KODEX 레버리지·곱버스系，亿韩元，2024 起）</div>
<div class="card"><div id="c_idx" class="chart" style="height:280px"></div><div class="interp"><b>怎么读：</b>KODEX 레버리지 是指数 2x 多头，곱버스 是 -2x。杠杆成交相对反向成交占优表示风险偏好偏多。</div></div>

<div class="section">杠杆 ETF 份额趋势（AUM/NAV 推算，百万份，快照逐日累积）</div>
<div class="card"><div id="c_shares" class="chart" style="height:280px"></div>
<table id="idx_table"></table><div class="interp"><b>怎么读：</b>发行份额增加代表一级市场有新资金创设 ETF、敞口扩张；本图以 AUM/NAV 推算并逐日积累。</div></div>

<div class="section">港股单股 L&amp;I（CSOP，7709 海力士2x / 7747 三星2x / 7347 三星-2x，HKEX 官方 AUM/份额）</div>
<div class="card"><div id="c_hk" class="chart" style="height:280px"></div>
<table id="hk_table"></table><div class="interp"><b>怎么读：</b>7709/7747/7347 是港股交易的韩国单股 L&amp;I，用于观察跨市场多头拥挤共振。</div></div>

<div class="section">港股 L&amp;I 绝对份额趋势（HKEXnews 每日公告官方值，百万份，自上市日回补）</div>
<div class="card"><div id="c_hk_shares" class="chart" style="height:300px"></div><div class="interp"><b>怎么读：</b>HKEXnews 公告的官方 Total Units Outstanding，多头 2x 份额在标的下跌时上升代表逆势加杠杆抄底。</div></div>

<div class="section">港股 L&amp;I 每日净申购(+)/净赎回(−)（份额变动 × 前日NAV，亿港元）</div>
<div class="card"><div id="c_hk_flow" class="chart" style="height:280px"></div><div class="interp"><b>怎么读：</b>净申购金额 = 当日份额变化 × 前日 NAV，正值代表创设扩张、负值代表净赎回收缩。</div></div>

<div class="section">KOSPI 外资持股比例（%市值）</div>
<div class="card"><div id="c_foreign" class="chart" style="height:280px"></div><div class="interp"><b>怎么读：</b>外资持股市值比例保留截至 2026-11-25 的历史曲线。</div></div>

<div class="note" id="note"></div>
</div>
<script type="application/json" id="payload">__PAYLOAD__</script>
<script>
const P = JSON.parse(document.getElementById('payload').textContent);
document.getElementById('sub').textContent =
  `信用/预托金截至 ${P.asof.credit || '—'} ｜ 资金流截至 ${P.asof.flows || '—'} ｜ ETF 快照 ${P.asof.etf || '—'} ｜ 生成于 ${P.generated}（每日自动更新）`;
const flowDate = Date.parse(P.asof.flows + 'T00:00:00Z');
if (!Number.isFinite(flowDate) || Date.now() - flowDate > 7 * 86400000) {
  const notice = document.getElementById('flow_notice');
  notice.hidden = false;
  notice.textContent = `资金流暂未更新，图中仅为截至 ${P.asof.flows || '未知日期'} 的历史数据；其他指标请分别看数据日期。`;
}

function pctColor(p){if(p==null)return'#555';return p>=90?'#d32f2f':p>=70?'#ef6c00':p<=20?'#2e7d32':'#5a6b7b'}
const kd=document.getElementById('kpis');
P.kpis.forEach(k=>{
  const chg=k.chg5d==null?'':`5日 ${k.chg5d>0?'+':''}${k.chg5d}`;
  const p3=k.pct_3y==null?'':`<span class="pct" style="background:${pctColor(k.pct_3y)}22;color:${pctColor(k.pct_3y)}">3年分位 ${k.pct_3y}%</span>`;
  const pf=k.pct_full==null?'':`<span class="pct" style="background:#64748b22;color:#5a6b7b">全史 ${k.pct_full}%</span>`;
  const valTxt=k.value==null?'—':(k.value.toLocaleString?.()??k.value);
  kd.insertAdjacentHTML('beforeend',
   `<div class="card kpi"><div class="name">${k.name}</div><div class="val">${valTxt} <span style="font-size:13px;color:var(--mut)">${k.unit}</span></div><div class="meta">${chg} ${p3}${pf}</div></div>`);
});
const g=document.getElementById('gnum');
if(P.composite!=null){g.textContent=P.composite+'%';g.style.color=pctColor(P.composite);}
document.getElementById('gparts').innerHTML=Object.entries(P.composite_parts)
 .map(([k,v])=>`${k}: <b style="color:${pctColor(v)}">${v==null?'–':v+'%'}</b>`).join('<br>');

const dark={backgroundColor:'transparent',textStyle:{color:'#5a6b7b'},
 legend:{textStyle:{color:'#5a6b7b'}},
 tooltip:{trigger:'axis',backgroundColor:'#ffffff',borderColor:'#d6dee6',textStyle:{color:'#1c2733'}},
 grid:{left:60,right:60,top:36,bottom:60}};
function ax(){return{axisLine:{lineStyle:{color:'#d6dee6'}},splitLine:{lineStyle:{color:'#eef2f6'}}}}
const KMAP=new Map((P.kospi_ref?.dates||[]).map((d,i)=>[d,P.kospi_ref.values[i]]));
function mk(id,opt,kdates){
 if(kdates&&kdates.length&&KMAP.size){
  if(!Array.isArray(opt.yAxis))opt.yAxis=[opt.yAxis];
  const ki=opt.yAxis.length;
  opt.yAxis.push({type:'value',scale:true,position:'right',offset:ki>=2?(ki-1)*46:0,
   axisLabel:{show:false},axisLine:{show:false},axisTick:{show:false},splitLine:{show:false}});
  opt.series.push({name:'KOSPI(虚线)',type:'line',yAxisIndex:ki,
   data:kdates.map(d=>KMAP.get(d)??null),showSymbol:false,connectNulls:true,
   lineStyle:{width:1,type:'dashed'},color:'#2e7d32',z:1});
  if(opt.legend&&opt.legend.data)opt.legend.data.push('KOSPI(虚线)');
 }
 const c=echarts.init(document.getElementById(id));c.setOption(Object.assign({},dark,opt));window.addEventListener('resize',()=>c.resize());return c}
const zoomDefault=(dates)=>{const n=dates.length;const start=n>504?(1-504/n)*100:0;return[{type:'inside',start,end:100},{type:'slider',start,end:100,height:18,bottom:8}]};

mk('c_credit',{
 legend:{data:['融资余额-总','KOSPI','KOSDAQ','KOSPI指数(右)']},
 xAxis:{type:'category',data:P.credit.dates,...ax()},
 yAxis:[{type:'value',name:'兆₩',scale:true,...ax()},{type:'value',name:'KOSPI',scale:true,splitLine:{show:false},...ax()}],
 dataZoom:zoomDefault(P.credit.dates),
 series:[
  {name:'融资余额-总',type:'line',data:P.credit.total,showSymbol:false,connectNulls:true,lineStyle:{width:2},color:'#1565c0'},
  {name:'KOSPI',type:'line',data:P.credit.kospi,showSymbol:false,lineStyle:{width:1},color:'#ef6c00'},
  {name:'KOSDAQ',type:'line',data:P.credit.kosdaq,showSymbol:false,lineStyle:{width:1},color:'#7b1fa2'},
  {name:'KOSPI指数(右)',type:'line',yAxisIndex:1,data:P.credit.index,showSymbol:false,connectNulls:true,lineStyle:{width:1,type:'dashed'},color:'#2e7d32'}]});

mk('c_ratio',{
 legend:{data:['融资/预托金 %','融资/总市值 %(右)','担保融资 兆₩(右2)']},
 xAxis:{type:'category',data:P.ratios.dates,...ax()},
 yAxis:[{type:'value',name:'%',scale:true,...ax()},
        {type:'value',name:'%',scale:true,splitLine:{show:false},...ax()},
        {type:'value',name:'兆₩',scale:true,position:'right',offset:46,splitLine:{show:false},...ax()}],
 dataZoom:zoomDefault(P.ratios.dates),
 series:[
  {name:'融资/预托金 %',type:'line',data:P.ratios.c2d,showSymbol:false,connectNulls:true,color:'#1565c0'},
  {name:'融资/总市值 %(右)',type:'line',yAxisIndex:1,data:P.ratios.c2m,showSymbol:false,connectNulls:true,color:'#d32f2f'},
  {name:'担保融资 兆₩(右2)',type:'line',yAxisIndex:2,data:P.ratios.collateral,showSymbol:false,connectNulls:true,color:'#7b1fa2'}]},
 P.ratios.dates);

mk('c_funds',{
 legend:{data:['预托金 兆₩','未收金 兆₩(右)','反向卖出 亿₩(右)','反向卖出/未收金 %(右)']},
 xAxis:{type:'category',data:P.funds.dates,...ax()},
 yAxis:[{type:'value',name:'兆₩',scale:true,...ax()},{type:'value',name:'',scale:true,splitLine:{show:false},...ax()}],
 dataZoom:zoomDefault(P.funds.dates),
 series:[
  {name:'预托金 兆₩',type:'line',data:P.funds.deposit,showSymbol:false,connectNulls:true,color:'#2e7d32'},
  {name:'未收金 兆₩(右)',type:'line',yAxisIndex:1,data:P.funds.margin,showSymbol:false,connectNulls:true,color:'#ef6c00'},
  {name:'反向卖出 亿₩(右)',type:'bar',yAxisIndex:1,data:P.funds.fsell,color:'#d32f2f55'},
  {name:'反向卖出/未收金 %(右)',type:'line',yAxisIndex:1,data:P.funds.fsell_pct,showSymbol:false,connectNulls:true,color:'#d32f2f'}]},
 P.funds.dates);

const fk=P.flows.kospi||{dates:[]};
mk('c_flows',{
 legend:{data:['个人(20日累计)','外资(20日累计)','机构(20日累计)']},
 xAxis:{type:'category',data:fk.dates,...ax()},
 yAxis:{type:'value',name:'亿₩',scale:true,...ax()},
 dataZoom:zoomDefault(fk.dates),
 series:[
  {name:'个人(20日累计)',type:'line',data:fk.indiv20,showSymbol:false,color:'#ef6c00'},
  {name:'外资(20日累计)',type:'line',data:fk.foreign20,showSymbol:false,color:'#1565c0'},
  {name:'机构(20日累计)',type:'line',data:fk.inst20,showSymbol:false,color:'#7b1fa2'}]},
 fk.dates);

const ff=P.flows.futures||{dates:[]};
mk('c_fut',{
 legend:{data:['期货外资净买入累计']},
 xAxis:{type:'category',data:ff.dates,...ax()},
 yAxis:{type:'value',name:'张',scale:true,...ax()},
 dataZoom:zoomDefault(ff.dates),
 series:[{name:'期货外资净买入累计',type:'line',data:ff.foreign_cumsum,showSymbol:false,areaStyle:{opacity:.15},color:'#1565c0'}]},
 ff.dates);

const vkq=P.vkospi||{dates:[],close:[]};
mk('c_vk',{
 legend:{data:['VKOSPI 收盘']},
 xAxis:{type:'category',data:vkq.dates,...ax()},
 yAxis:{type:'value',name:'vol pt',scale:true,...ax()},
 dataZoom:zoomDefault(vkq.dates),
 series:[{name:'VKOSPI 收盘',type:'line',data:vkq.close,showSymbol:false,lineStyle:{width:2},color:'#d32f2f',areaStyle:{opacity:.08}}]},
 vkq.dates);

const et=P.etf.turnover||{dates:[],value:[]};
mk('c_etf',{
 legend:{data:['单股2xETF合计成交额(收盘×量估算)']},
 xAxis:{type:'category',data:et.dates,...ax()},
 yAxis:{type:'value',name:'成交额 亿₩',scale:true,...ax()},
 series:[{name:'单股2xETF合计成交额(收盘×量估算)',type:'bar',data:et.value,color:'#d32f2f'}]},
 et.dates);

function etfRow(r){return `<tr><td>${r.name} <span style="color:var(--mut)">${r.code}</span></td><td>${(+r.close).toLocaleString()}</td><td class="${+r.chg_pct>=0?'up':'dn'}">${r.chg_pct}</td><td>${(+r.aum).toLocaleString()}</td><td>${(+r.value).toLocaleString()}</td><td>${r.shares_mn==null?'–':(+r.shares_mn).toLocaleString()}</td><td>${r.est_rebalance==null?'–':(+r.est_rebalance).toLocaleString()}</td></tr>`}
const etfHead='<tr><th>ETF</th><th>收盘</th><th>涨跌%</th><th>AUM(亿₩)</th><th>成交额(亿₩)</th><th>份额(百万)</th><th>估算尾盘再平衡(亿₩)</th></tr>';
document.getElementById('etf_table').innerHTML=etfHead+(P.etf.table||[]).filter(r=>r.group==='single').map(etfRow).join('');
document.getElementById('idx_table').innerHTML=etfHead+(P.etf.table||[]).filter(r=>r.group==='index').map(etfRow).join('');

const it=P.etf.idx_turnover||{};
if(it.dates){mk('c_idx',{
 legend:{data:['杠杆(2x)合计','反向(-1x/-2x)合计']},
 xAxis:{type:'category',data:it.dates,...ax()},
 yAxis:{type:'value',name:'成交额 亿₩',scale:true,...ax()},
 dataZoom:zoomDefault(it.dates),
 series:[
  {name:'杠杆(2x)合计',type:'line',data:it.lev,showSymbol:false,color:'#d32f2f'},
  {name:'反向(-1x/-2x)合计',type:'line',data:it.inv,showSymbol:false,color:'#1565c0'}]},
 it.dates);}

const shh=P.etf.shares_hist||{};
if(shh.dates){const names=Object.keys(shh.series||{});mk('c_shares',{
 legend:{type:'scroll',data:names},
 xAxis:{type:'category',data:shh.dates,...ax()},
 yAxis:{type:'value',name:'百万份',scale:true,...ax()},
 series:names.map(n=>({name:n,type:'line',data:shh.series[n],connectNulls:true}))},
 shh.dates);}

const hkt=(P.hk||{}).turnover||{};
if(hkt.dates){const names=Object.keys(hkt.series||{});mk('c_hk',{
 legend:{data:names.slice()},
 xAxis:{type:'category',data:hkt.dates,...ax()},
 yAxis:{type:'value',name:'成交额 亿HK$',scale:true,...ax()},
 dataZoom:zoomDefault(hkt.dates),
 series:names.map((n,i)=>({name:n,type:'line',data:hkt.series[n],showSymbol:false,color:['#d32f2f','#ef6c00','#1565c0'][i%3]}))},
 hkt.dates);}
const hkHead='<tr><th>产品</th><th>收盘HK$</th><th>涨跌%</th><th>AUM(亿HK$)</th><th>成交额(亿HK$)</th><th>份额(百万)</th><th>估算再平衡(亿HK$)</th></tr>';
document.getElementById('hk_table').innerHTML=hkHead+((P.hk||{}).table||[]).map(etfRow).join('');
const hku=(P.hk||{}).units||{};
if(hku.dates&&hku.dates.length){
 const names=Object.keys(hku.units||{});
 mk('c_hk_shares',{
  legend:{data:names.slice()},
  xAxis:{type:'category',data:hku.dates,...ax()},
  yAxis:{type:'value',name:'百万份',scale:true,...ax()},
  dataZoom:zoomDefault(hku.dates),
  series:names.map((n,i)=>({name:n,type:'line',data:hku.units[n],showSymbol:false,connectNulls:true,lineStyle:{width:2},color:['#d32f2f','#ef6c00','#1565c0'][i%3]}))},
  hku.dates);
 mk('c_hk_flow',{
  legend:{data:names.slice()},
  xAxis:{type:'category',data:hku.dates,...ax()},
  yAxis:{type:'value',name:'亿HK$',scale:true,...ax()},
  dataZoom:zoomDefault(hku.dates),
  series:names.map((n,i)=>({name:n,type:'bar',stack:'flow',data:hku.flow[n],color:['#d32f2f','#ef6c00','#1565c0'][i%3]}))},
  hku.dates);
}else{document.getElementById('c_hk_shares').innerHTML=
 '<div style="color:var(--mut);font-size:12px;padding:20px">HKEXnews 官方份额历史未抓到, 跑 backfill 回补。</div>';}

mk('c_foreign',{
 legend:{data:['KOSPI外资持股比例']},
 xAxis:{type:'category',data:P.foreign.kospi_pct.dates,...ax()},
 yAxis:{type:'value',name:'%',scale:true,...ax()},
 dataZoom:zoomDefault(P.foreign.kospi_pct.dates),
 series:[{name:'KOSPI外资持股比例',type:'line',data:P.foreign.kospi_pct.values,showSymbol:false,color:'#1565c0'}]},
 P.foreign.kospi_pct.dates);

document.getElementById('note').innerHTML=`
数据源：Naver Finance（증시자금동향：信用融资余额与客户预托金单一来源 naver_deposit.csv；투자자별매매동향；KOSPI/KOSDAQ 指数收盘；杠杆 ETF 快照与价格）；
1998 至 2026-11-25 历史库保留原 KOFIA 序列（KOSPI/KOSDAQ 融资拆分、两市市值、未收金、强制平仓占比与外资持股比例，仅展示历史曲线，不进入当前 KPI 与综合分）；
investing.com（VKOSPI/KSVKOSPI 日频）；港股 CSOP 单股 L&amp;I（7709.HK / 7747.HK / 7347.HK，HKEX / Yahoo / HKEXnews）。
本页由 kr-leverage-monitor 每日自动重建，历史 CSV 见同目录 data/。`;
</script>
</body>
</html>
"""


# ---------------------------------------------------------------- commands
def cmd_self_test(args) -> None:
    checks: list[dict[str, object]] = []
    short_iso = (TODAY - dt.timedelta(days=14)).isoformat()
    short_ymd = (TODAY - dt.timedelta(days=10)).strftime("%Y%m%d")

    def _run_check(name: str, fn, hint: str) -> None:
        try:
            checks.append({"name": name, "ok": True, "detail": fn()})
        except Exception as exc:
            checks.append({"name": name, "ok": False, "error": str(exc), "hint": hint})

    def _check_naver_flows() -> str:
        rows = fetch_flows("kospi", short_iso, max_pages=1)
        assert rows, "naver flows empty"
        return f"{len(rows)} rows, latest {max(rows)}"

    def _check_naver_deposit() -> str:
        dep = fetch_naver_deposit(short_iso, max_pages=1)
        assert dep, "naver deposit empty"
        return f"{len(dep)} rows, latest {max(dep)}"

    def _check_naver_index() -> str:
        rows = fetch_index_prices("KOSPI", short_iso)
        assert rows, "naver index empty"
        latest = max(rows)
        return f"{len(rows)} rows, latest {latest} close={rows[latest]['index_close']}"

    def _check_naver_etf() -> str:
        items = etf_list_snapshot()
        watch = [i["itemname"] for i in items if ETF_WATCH_RE.search(i.get("itemname", ""))]
        return f"{len(items)} ETFs, watchlist {len(watch)}"

    def _check_hkex() -> str:
        q = hkex_quote("7709")
        assert q.get("amt_os"), "no amt_os"
        return f"7709 amt_os={q['amt_os']}"

    def _check_hkexnews() -> str:
        xl = fetch_hkexnews_xlsx_filings(short_ymd, row_range=50)
        assert xl, "no xlsx filings in last 10d"
        fr = get("https://www1.hkexnews.hk" + xl[0]["FILE_LINK"], timeout=60)
        rows = parse_hk_lni_xlsx(fr.content, xl[0]["FILE_LINK"])
        assert rows, "xlsx parsed to 0 rows"
        return f"{len(xl)} filings/10d, latest {rows[0]['date']}"

    def _check_vkospi() -> str:
        rows = fetch_vkospi_rows((TODAY - dt.timedelta(days=10)).isoformat())
        assert rows, "vkospi empty"
        latest = max(rows)
        return f"{len(rows)} rows/10d, latest {latest} close={rows[latest]['close']}"

    _run_check("Naver flows", _check_naver_flows, "stock.naver.com trend/daily endpoint may have changed")
    _run_check("Naver deposit/credit", _check_naver_deposit, "stock.naver.com trendDeposit endpoint may have changed")
    _run_check("Naver index (KOSPI)", _check_naver_index, "api.finance.naver.com/siseJson.naver may have changed")
    _run_check("Naver ETF list", _check_naver_etf, "etfItemList.nhn schema may have changed")
    _run_check("HKEX", _check_hkex, "token regex or getequityquote schema may have changed")
    _run_check("HKEXnews", _check_hkexnews, "titleSearchServlet params or xlsx layout may have changed")
    _run_check("VKOSPI", _check_vkospi, "Cloudflare TLS gate — needs curl_cffi impersonate; check pair id 956761")

    ok = all(bool(item["ok"]) for item in checks)
    payload = {"ok": ok, "checks": checks, "output": str(OUT_ROOT)}
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"Self-test: {'PASS' if ok else 'FAIL'}")
        for item in checks:
            if item["ok"]:
                print(f"  [PASS] {item['name']}: {item['detail']}")
            else:
                print(f"  [FAIL] {item['name']}: {item['error']}\n    Hint: {item['hint']}")
    sys.exit(0 if ok else 1)


def _soft(step: str, fn, *a, **k):
    """Non-fatal single-source wrapper so one upstream outage does not abort the daily refresh."""
    try:
        return fn(*a, **k)
    except Exception as e:
        log(f"WARN {step} failed (non-fatal): {type(e).__name__}: {e}")
        return None


def cmd_backfill(args) -> dict:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log("backfill Naver deposit/credit since 2002-01-01...")
    sync_naver_deposit("2002-01-01")
    log("backfill Naver KOSPI/KOSDAQ index_close since 2002-01-01...")
    sync_index_prices("2002-01-01")
    log(f"backfill Naver flows since {args.flows_start}...")
    sync_flows(args.flows_start)
    wl = sync_etf_snapshot()
    sync_etf_prices(wl)
    sync_hk_snapshot()
    sync_hk_prices(full=True)
    sync_hk_nav(full=True)
    sync_vkospi(full=True)
    return build_dashboard()


def cmd_update(args) -> dict:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    start_iso = (TODAY - dt.timedelta(days=14)).isoformat()
    start_ymd = (TODAY - dt.timedelta(days=14)).strftime("%Y%m%d")
    dep = _soft("naver_deposit", sync_naver_deposit, start_iso)
    idx = _soft("naver_indices", sync_index_prices, start_iso)
    flw = _soft("naver_flows", sync_flows, start_iso)
    wl = _soft("etf_snapshot", sync_etf_snapshot)
    if wl:
        _soft("etf_prices", sync_etf_prices, wl, start=start_ymd)
    _soft("hk_snapshot", sync_hk_snapshot)
    _soft("hk_prices", sync_hk_prices)
    _soft("hk_nav", sync_hk_nav)
    _soft("vkospi", sync_vkospi)
    return {"ok": True, "naver_deposit": dep is not None, "naver_indices": idx is not None, "naver_flows": flw is not None}


def cmd_dashboard(args) -> dict:
    return build_dashboard()


def cmd_run(args) -> dict:
    u = cmd_update(args)
    d = build_dashboard()
    return {"ok": True, "update": u, "dashboard": d, "html": str(HTML_PATH)}


def main() -> None:
    global QUIET
    ap = argparse.ArgumentParser(description="KR leverage/crowding daily monitor")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--quiet", action="store_true", help="suppress progress logs on stderr")
    ap.add_argument("--verbose", action="store_true", help="include traceback on error")
    ap.add_argument("--version", action="version", version="kr-leverage-monitor 2.0")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("self-test")
    b = sub.add_parser("backfill")
    b.add_argument("--flows-start", default="2024-07-01")
    sub.add_parser("update")
    sub.add_parser("dashboard")
    sub.add_parser("run")
    args = ap.parse_args()
    QUIET = bool(args.quiet)
    try:
        result = {
            "self-test": cmd_self_test,
            "backfill": cmd_backfill,
            "update": cmd_update,
            "dashboard": cmd_dashboard,
            "run": cmd_run,
        }[args.cmd](args)
        if args.json and args.cmd != "self-test":
            print(json.dumps(result or {"ok": True, "cmd": args.cmd, "html": str(HTML_PATH)}, ensure_ascii=False))
    except Exception as exc:
        if args.verbose:
            traceback.print_exc(file=sys.stderr)
        if args.json:
            print(json.dumps({"ok": False, "cmd": args.cmd, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
