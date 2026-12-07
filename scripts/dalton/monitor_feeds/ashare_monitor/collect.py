#!/usr/bin/env python3
"""A-share intraday monitor collector (indices, breadth, turnover, SW3 flow, ETF radar).

Fixes vs legacy local server:
- Two-market turnover uses SH Composite (sh000001) + SZ Composite (sz399106),
  matching the sentiment dashboard (instead of 500-stock sz399001).
- Uses exchange trading calendar (XSHG) rather than weekend-only checks.
- Tracks per-source failures explicitly: retains last valid values with
  ``stale=True``, ``stale_reason``, and ``last_success_at``.
- State directory is configurable (default ``var/dalton/monitor-feeds/ashare_monitor``).
"""

from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
import json
import math
from pathlib import Path
import sqlite3
import ssl
import threading
import time
from typing import Any, Callable
import urllib.parse
import urllib.request

from scripts.dalton.monitor_feeds.common import (
    ASHARE_REQUIRED_PUBLISH_SOURCES,
    CN_TZ,
    CalendarLookupError,
    SourceStatus,
    SourceStatusStore,
    atomic_write_json,
    is_trading_day,
    load_json_safe,
    make_source_result,
    market_session_state,
    now_cn,
    previous_trading_day,
    resolve_market_trade_date,
    resolve_state_dir,
)

HERE = Path(__file__).resolve().parent
DEFAULT_SW3_MAPPING = HERE / "sw3_mapping.json"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"

DISPLAY_INDICES: tuple[tuple[str, str], ...] = (
    ("s_sh000001", "上证指数"),
    ("s_sh000852", "中证1000"),
    ("s_sh000905", "中证500"),
    ("s_sz399006", "创业板指"),
    ("s_sh000300", "沪深300"),
    ("s_sz399001", "深证成指"),
    ("s_sh000688", "科创50"),
)
TURNOVER_EXTRA_INDICES: tuple[tuple[str, str], ...] = (
    ("s_sz399106", "深证综指"),
)
ALL_FETCH_INDICES = DISPLAY_INDICES + TURNOVER_EXTRA_INDICES

ETF_GROUPS = (
    ("industry", "半导体", ("芯片", "半导体", "集成电路")),
    ("industry", "软件", ("软件", "信创", "云计算", "计算机")),
    ("industry", "人工智能", ("人工智能", "AIETF", "算力", "大数据")),
    ("industry", "传媒", ("传媒", "游戏", "动漫", "影视")),
    ("industry", "消费", ("消费", "白酒", "食品", "家电", "零售", "农业", "畜牧")),
    ("industry", "医药医疗", ("医药", "医疗", "生物", "创新药", "中药")),
    ("industry", "新能源", ("新能源", "光伏", "电池", "储能", "绿电", "风电")),
    ("industry", "军工", ("军工", "国防", "航天", "航空")),
    ("industry", "机器人装备", ("机器人", "工业母机", "高端装备")),
    ("industry", "通信电子", ("通信", "5G", "消费电子", "电子ETF")),
    ("industry", "金融地产", ("银行", "证券", "券商", "保险", "地产")),
    ("industry", "汽车", ("汽车", "智能车")),
    ("broad", "沪深300", ("沪深300",)),
    ("broad", "上证50", ("上证50",)),
    ("broad", "中证A500", ("中证A500", "A500ETF")),
    ("broad", "科创板", ("科创50", "科创100", "科创200", "科创综指", "科创板")),
    ("broad", "创业板", ("创业板", "创50", "创蓝筹", "创成长", "创科技")),
    ("broad", "中证500", ("中证500",)),
    ("broad", "中证1000", ("中证1000",)),
    ("broad", "小微盘", ("中证2000", "国证2000", "小盘", "微盘")),
    ("broad", "全市场", ("中证全指", "国证A指")),
)
ETF_DIRECTIONS = tuple((cat, direction) for cat, direction, _ in ETF_GROUPS)

# Full ETF and stock scans use batched Eastmoney ulist.np requests; fetch
# single-threaded with ~1s pause between batches, retry push2delay, and fall
# back to push2 on the last attempt.
ETF_SCAN_TTL_TRADING = 120
ETF_SCAN_TTL_CLOSED = 300
ETF_REPRESENTATIVES = 3
ETF_MIN_TURNOVER_YI = 0.05
ETF_LEADER_COUNT = 12
ETF_LEADER_POOL = 36
ETF_LEADER_MIN_TURNOVER_YI = 0.30
ETF_LEADER_MIN_FLOW_YI = 0.10
RADAR_ALERT_SCORE = 60
OFFICIAL_SHARE_TTL = 30 * 60
EASTMONEY_HOSTS = ("push2delay.eastmoney.com", "push2.eastmoney.com")
EASTMONEY_PAGE_ATTEMPTS = 3
EASTMONEY_ULIST_BATCH_SIZE = 500
EASTMONEY_BATCH_SLEEP_SEC = 1.0
EASTMONEY_REQUEST_TIMEOUT = 10.0
EASTMONEY_BATCH_MIN_COVERAGE_NUM = 4
EASTMONEY_BATCH_MIN_COVERAGE_DEN = 5
SINA_ETF_LIST_PAGE_SIZE = 500
SINA_ETF_LIST_REFERER = "https://vip.stock.finance.sina.com.cn/"


def _fetch_eastmoney_with_retry(
    fetch: Callable[..., Any],
    validate: Callable[[Any], tuple[Any, str | None]],
    *,
    deadline: float | None = None,
    timeout: float | None = None,
    score_fn: Callable[[Any], int] | None = None,
) -> tuple[Any, str | None]:
    last_err: str | None = None
    best_partial: list[Any] | None = None
    best_score = -1
    for attempt in range(EASTMONEY_PAGE_ATTEMPTS):
        req_timeout = timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                last_err = last_err or "扫描时间预算耗尽"
                break
            if req_timeout is not None:
                req_timeout = min(req_timeout, remaining)
        host = EASTMONEY_HOSTS[-1] if attempt == EASTMONEY_PAGE_ATTEMPTS - 1 else EASTMONEY_HOSTS[0]
        try:
            payload = fetch(host) if req_timeout is None else fetch(host, req_timeout)
            if deadline is not None and time.monotonic() > deadline:
                last_err = last_err or "扫描时间预算耗尽"
                break
            result, err = validate(payload)
            if not err:
                return result, None
            if isinstance(result, list) and result:
                score = score_fn(result) if score_fn is not None else len(result)
                if score > best_score:
                    best_partial = result
                    best_score = score
            last_err = err
        except Exception as exc:
            last_err = str(exc)
            if deadline is not None and time.monotonic() >= deadline:
                break
        if attempt < EASTMONEY_PAGE_ATTEMPTS - 1:
            delay = 1.0 * (attempt + 1)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(delay, remaining))
                if time.monotonic() >= deadline:
                    break
            else:
                time.sleep(delay)
    return (best_partial if best_partial else None), last_err


def _stock_secid(code: str) -> str | None:
    c = str(code or "").strip()
    if len(c) != 6 or not c.isdigit():
        return None
    if c.startswith("6"):
        return f"1.{c}"
    if c.startswith(("0", "3", "8", "9")):
        return f"0.{c}"
    return None
STOCK_SCAN_TTL_TRADING = 300
STOCK_SCAN_TTL_CLOSED = 600
STOCK_SCAN_MIN_COVERAGE = 0.95
STOCK_SCAN_TIME_BUDGET_SEC = 60.0
HISTORY_TTL = 15 * 60

_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE


def default_http_get(
    url: str,
    *,
    referer: str | None = None,
    decode: str = "utf-8",
    timeout: float = 15.0,
) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    if referer:
        req.add_header("Referer", referer)
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
        raw = resp.read()
    return raw.decode(decode, "replace")


def default_http_get_json(url: str, *, timeout: float = 15.0) -> Any:
    return json.loads(default_http_get(url, timeout=timeout))


def classify_etf(name: str) -> tuple[str, str] | None:
    n = (name or "").upper().replace(" ", "")
    if not n or "ETF" not in n:
        return None
    for category, direction, words in ETF_GROUPS:
        if any(w in n for w in words):
            return category, direction
    return None


def etf_track_key(name: str, direction: str) -> str:
    n = (name or "").upper().replace(" ", "")
    keys = {
        "沪深300": ("沪深300",),
        "上证50": ("上证50",),
        "中证A500": ("中证A500", "A500"),
        "中证500": ("中证500",),
        "中证1000": ("中证1000",),
        "小微盘": ("中证2000", "国证2000", "小盘", "微盘"),
        "创业板": ("创业板50", "创50", "创业板", "创蓝筹", "创成长", "创科技"),
        "科创板": ("科创50", "科创100", "科创200", "科创综指", "科创"),
        "半导体": ("科创芯片", "科创半导体", "半导体设备", "集成电路", "芯片", "半导体"),
    }
    for key in keys.get(direction, ()):
        if key in n:
            return {
                "中证A500": "A500",
                "中证A50": "A50",
                "创业板50": "创业板50",
                "创50": "创业板50",
            }.get(key, key)
    return direction


def _strip_jsonp(text: str) -> Any:
    start, end = text.find("("), text.rfind(")")
    if start < 0 or end <= start:
        raise ValueError("invalid JSONP")
    return json.loads(text[start + 1 : end])


class _SohuTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_td = False
        self.cell: list[str] = []
        self.row: list[str] = []
        self.rows: list[list[str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self.row = []
        elif tag == "td":
            self.in_td = True
            self.cell = []

    def handle_data(self, data: str) -> None:
        if self.in_td:
            self.cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "td":
            self.in_td = False
            self.row.append("".join(self.cell).strip())
        elif tag == "tr" and self.row:
            self.rows.append(self.row)


def trading_progress(now: datetime | None = None) -> tuple[int, int, float]:
    cur = (now or now_cn()).astimezone(CN_TZ)
    t = cur.hour * 60 + cur.minute
    am_s, am_e = 9 * 60 + 30, 11 * 60 + 30
    pm_s, pm_e = 13 * 60, 15 * 60
    elapsed = 0
    if t >= am_s:
        elapsed += min(t, am_e) - am_s
    if t >= pm_s:
        elapsed += min(t, pm_e) - pm_s
    elapsed = max(0, min(elapsed, 240))
    return elapsed, 240, (elapsed / 240.0 if elapsed else 0.0)


def _trading_minute_index(minute: str) -> int:
    h, m = map(int, minute.split(":"))
    raw = h * 60 + m
    if raw <= 11 * 60 + 30:
        return raw - (9 * 60 + 30)
    return 120 + raw - 13 * 60


def _minute_gap(a: str, b: str) -> int:
    try:
        return _trading_minute_index(b) - _trading_minute_index(a)
    except Exception:
        return 1


def _valid_session_minute(minute: str) -> bool:
    return "09:30" <= minute <= "11:30" or "13:00" <= minute <= "15:00"


def _sample_minute(now: datetime | None = None) -> str | None:
    cur = (now or now_cn()).astimezone(CN_TZ)
    st = market_session_state("cn", cur)
    if not st["is_trading_day"]:
        return None
    t = cur.hour * 60 + cur.minute
    if t < 9 * 60 + 30:
        return None
    if t <= 11 * 60 + 30:
        return cur.strftime("%H:%M")
    if t < 13 * 60:
        return "11:30"
    if t <= 15 * 60:
        return cur.strftime("%H:%M")
    return "15:00"


def _score_direction(row: dict[str, Any]) -> tuple[int, str]:
    flow = row["net_flow_yi"]
    turnover = row["turnover_yi"]
    share = abs(row["flow_share_pct"] or 0.0)
    flow_sign = 1 if flow > 0 else (-1 if flow < 0 else 0)
    score = min(22.0, share / 8.0 * 22.0)
    score += min(10.0, abs(flow) / max(3.0, turnover * 0.06) * 10.0)
    mshare = abs(row.get("delta_share_5m") or 0.0)
    score += min(10.0, mshare / 10.0 * 10.0)
    reps = row.get("representatives") or []
    if reps and flow_sign:
        rep_turnover = sum(r.get("turnover_yi", 0.0) for r in reps)
        aligned_turnover = sum(
            r.get("turnover_yi", 0.0) for r in reps if r["inflow_yi"] * flow_sign > 0
        )
        sync = aligned_turnover / rep_turnover if rep_turnover else 0.0
        score += max(0.0, (sync - 0.5) * 2.0) * 12.0
        leader_share = max(
            (
                r["inflow_yi"] * flow_sign / r["turnover_yi"] * 100.0
                for r in reps
                if r.get("turnover_yi", 0) > 0
            ),
            default=0.0,
        )
        score += min(4.0, max(0.0, leader_share) / 10.0 * 4.0)
    vr = [r.get("vratio") for r in reps if isinstance(r.get("vratio"), (int, float))]
    if vr:
        score += min(16.0, max(0.0, sum(vr) / len(vr) - 1.0) / 1.5 * 16.0)
    pctile = row.get("history_percentile")
    if isinstance(pctile, (int, float)) and row.get("history_days", 0) >= 3:
        tail = pctile if flow_sign >= 0 else 100.0 - pctile
        score += max(0.0, tail - 50.0) / 50.0 * 8.0
    price_move = abs(row.get("weighted_pct") or 0.0)
    score += min(10.0, price_move / 3.0 * 10.0)
    return_pctile = row.get("return_percentile")
    if isinstance(return_pctile, (int, float)) and row.get("return_history_days", 0) >= 3:
        score += max(0.0, return_pctile - 50.0) / 50.0 * 8.0
    final = round(min(100.0, score))
    if final < 40:
        signal = "正常"
    elif share >= 1.0 and flow_sign > 0:
        signal = "强异常流入" if final >= 75 else ("异常流入" if final >= 60 else "流入关注")
    elif share >= 1.0 and flow_sign < 0:
        signal = "强异常流出" if final >= 75 else ("异常流出" if final >= 60 else "流出关注")
    elif (row.get("weighted_pct") or 0.0) >= 0:
        signal = "放量上涨" if final >= 60 else "上涨关注"
    else:
        signal = "放量下跌" if final >= 60 else "下跌关注"
    return final, signal


def _pre_score_etf(row: dict[str, Any], direction_score: int = 0) -> float:
    turnover = row.get("turnover_yi", 0.0)
    flow = abs(row.get("inflow_yi", 0.0))
    share = abs(
        row.get("share")
        if isinstance(row.get("share"), (int, float))
        else (flow / turnover * 100.0 if turnover else 0.0)
    )
    price_move = abs(row.get("pct") or 0.0)
    return (
        min(35.0, share / 10.0 * 35.0)
        + min(25.0, flow / 5.0 * 25.0)
        + min(15.0, turnover / 2.0 * 15.0)
        + min(15.0, price_move / 3.0 * 15.0)
        + min(10.0, direction_score / 80.0 * 10.0)
    )


def _score_etf(row: dict[str, Any], direction_score: int = 0) -> tuple[int, str]:
    turnover = row.get("turnover_yi", 0.0)
    raw_flow = row.get("inflow_yi", 0.0)
    flow = abs(raw_flow)
    share = abs(
        row.get("share")
        if isinstance(row.get("share"), (int, float))
        else (raw_flow / turnover * 100.0 if turnover else 0.0)
    )
    score = min(20.0, share / 10.0 * 20.0)
    score += min(15.0, flow / 5.0 * 15.0)
    score += min(10.0, abs(row.get("delta_share_5m") or 0.0) / 10.0 * 10.0)
    score += min(10.0, direction_score / 80.0 * 10.0)
    vratio = row.get("vratio")
    if isinstance(vratio, (int, float)):
        score += min(20.0, max(0.0, vratio - 1.0) / 1.5 * 20.0)
    pctile = row.get("history_percentile")
    if isinstance(pctile, (int, float)) and row.get("history_days", 0) >= 3:
        tail = pctile if raw_flow >= 0 else 100.0 - pctile
        score += max(0.0, tail - 50.0) / 50.0 * 10.0
    score += min(10.0, abs(row.get("pct") or 0.0) / 3.0 * 10.0)
    return_pctile = row.get("return_percentile")
    if isinstance(return_pctile, (int, float)) and row.get("return_history_days", 0) >= 3:
        score += max(0.0, return_pctile - 50.0) / 50.0 * 5.0
    confidence = min(1.0, turnover / 1.0)
    final = round(min(100.0, score) * (0.75 + 0.25 * confidence))
    if final >= 70:
        signal = "强异常流入" if raw_flow >= 0 else "强异常流出"
    elif final >= 55:
        signal = "异常流入" if raw_flow >= 0 else "异常流出"
    elif final >= 40:
        signal = "流入关注" if raw_flow >= 0 else "流出关注"
    else:
        signal = "正常"
    return final, signal


class AShareCollector:
    """Stateful A-share intraday collector with SQLite minute series & stale tracking."""

    def __init__(
        self,
        *,
        state_dir: str | Path | None = None,
        mapping_path: str | Path | None = None,
        http_get: Callable[..., str] | None = None,
        http_get_json: Callable[..., Any] | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.state_dir = resolve_state_dir("ashare_monitor", state_dir)
        self.db_path = self.state_dir / "intraday.db"
        self.snapshot_cache_path = self.state_dir / "last_snapshot.json"
        if mapping_path is not None:
            self.mapping_path = Path(mapping_path)
        elif (self.state_dir / "sw3_mapping.json").is_file():
            self.mapping_path = self.state_dir / "sw3_mapping.json"
        else:
            self.mapping_path = DEFAULT_SW3_MAPPING
        self._get = http_get or default_http_get
        self._get_json = http_get_json or default_http_get_json
        self._now = now_fn or now_cn
        self._lock = threading.Lock()
        self._etf_scan_cache: dict[str, Any] = {
            "ts": 0.0,
            "rows": [],
            "total": 0,
            "error": None,
            "last_success_at": None,
        }
        self._vratio_cache: dict[str, dict[str, Any]] = {}
        self._stock_scan_cache: dict[str, Any] = {
            "ts": 0.0,
            "rows": [],
            "coverage_pct": None,
            "dropped_rows": 0,
            "error": None,
            "last_success_at": None,
        }
        self._history_cache: dict[str, Any] = {
            "ts": 0.0,
            "rows": [],
            "error": None,
            "last_success_at": None,
        }
        self._official_cache: dict[str, Any] = {
            "ts": 0.0,
            "codes": set(),
            "data": {},
            "error": None,
            "last_success_at": None,
        }
        self._sw3_mapping_cache: dict[str, Any] = {"mtime": 0.0, "data": None}
        self._bundled_sw3_count_cache: dict[str, Any] = {"path": None, "mtime": 0.0, "count": 0}
        self._status_store = SourceStatusStore(self.state_dir)
        self._alerts: deque[dict[str, Any]] = deque(maxlen=40)
        self._last_alert_key: dict[str, int] = {}
        self._last_good: dict[str, Any] = load_json_safe(self.snapshot_cache_path, {}) or {}
        self._init_db()

    def _prior_source_success(self, key: str) -> str | None:
        sources = self._status_store.load().get("sources") or {}
        ent = sources.get(key)
        return str(ent["last_success_at"]) if isinstance(ent, dict) and ent.get("last_success_at") else None

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS vol (day TEXT, ts INTEGER, minute TEXT, cum_yi REAL, PRIMARY KEY(day, minute))"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS breadth (day TEXT, ts INTEGER, minute TEXT, up INTEGER, down INTEGER, flat INTEGER, PRIMARY KEY(day, minute))"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS daily_market (day TEXT PRIMARY KEY, up INTEGER, down INTEGER, flat INTEGER, amount_yi REAL, limit_up INTEGER, limit_down INTEGER)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS etf_direction (day TEXT, ts INTEGER, minute TEXT, direction TEXT, flow_yi REAL, turnover_yi REAL, pct REAL, PRIMARY KEY(day, minute, direction))"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_etf_direction_lookup ON etf_direction(direction, minute, day)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS etf_flow (day TEXT, ts INTEGER, minute TEXT, code TEXT, flow_yi REAL, turnover_yi REAL, pct REAL, PRIMARY KEY(day, minute, code))"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_etf_flow_lookup ON etf_flow(code, minute, day)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS etf_units (trade_day TEXT, code TEXT, units_wan REAL, exchange TEXT, PRIMARY KEY(trade_day, code))"
                )
                conn.commit()
            finally:
                conn.close()

    def _load_sw3_mapping(self) -> dict[str, Any] | None:
        try:
            if not self.mapping_path.is_file():
                return None
            mtime = self.mapping_path.stat().st_mtime
            if self._sw3_mapping_cache["data"] is None or mtime != self._sw3_mapping_cache["mtime"]:
                self._sw3_mapping_cache = {
                    "mtime": mtime,
                    "data": json.loads(self.mapping_path.read_text(encoding="utf-8")),
                }
            return self._sw3_mapping_cache["data"]
        except Exception:
            return None

    def _bundled_sw3_stock_count(self) -> int:
        if self.mapping_path == DEFAULT_SW3_MAPPING:
            return 0
        try:
            if not DEFAULT_SW3_MAPPING.is_file():
                return 0
            mtime = DEFAULT_SW3_MAPPING.stat().st_mtime
            if (
                self._bundled_sw3_count_cache["path"] == DEFAULT_SW3_MAPPING
                and self._bundled_sw3_count_cache["mtime"] == mtime
            ):
                return int(self._bundled_sw3_count_cache["count"])
            data = json.loads(DEFAULT_SW3_MAPPING.read_text(encoding="utf-8"))
            stocks = data.get("stocks") if isinstance(data, dict) else None
            count = (
                len({sid.split(".", 1)[-1] for code in stocks.keys() if (sid := _stock_secid(code)) is not None})
                if isinstance(stocks, dict)
                else 0
            )
            self._bundled_sw3_count_cache = {
                "path": DEFAULT_SW3_MAPPING,
                "mtime": mtime,
                "count": count,
            }
            return count
        except Exception:
            return 0

    # ---- Source fetchers --------------------------------------------------

    def fetch_indices(self) -> tuple[list[dict[str, Any]], dict[str, dict[str, float]], str | None]:
        ids = ",".join(c for c, _ in ALL_FETCH_INDICES)
        try:
            txt = self._get(
                f"https://hq.sinajs.cn/list={ids}",
                referer="https://finance.sina.com.cn",
                decode="gbk",
                timeout=10,
            )
            by_code: dict[str, dict[str, float]] = {}
            for line in txt.splitlines():
                if "=" not in line:
                    continue
                code = line.split("=")[0].replace("var hq_str_", "").strip()
                payload = line.split('"')[1] if '"' in line else ""
                if not payload:
                    continue
                p = payload.split(",")
                try:
                    price = float(p[1])
                    change = float(p[2])
                    pct = float(p[3])
                    amount_wan = float(p[5])
                except (ValueError, IndexError):
                    continue
                if (
                    any(not math.isfinite(v) for v in (price, change, pct, amount_wan))
                    or price <= 0
                    or amount_wan < 0
                ):
                    continue
                by_code[code] = {
                    "price": price,
                    "change": change,
                    "pct": pct,
                    "amount_wan": amount_wan,
                }
            missing = [c for c, _ in ALL_FETCH_INDICES if c not in by_code]
            if missing:
                return [], by_code, f"指数行情返回不完整（缺少: {', '.join(missing)}）"
            out = [
                {"name": name, **by_code[code]}
                for code, name in DISPLAY_INDICES
            ]
            return out, by_code, None
        except Exception as exc:
            return [], {}, f"指数行情拉取失败: {exc}"

    @staticmethod
    def _parse_breadth_payload(j: Any) -> tuple[dict[str, Any] | None, str | None]:
        data = j.get("data") if isinstance(j, dict) else None
        diff = data.get("diff") if isinstance(data, dict) else None
        if not isinstance(diff, list) or not diff:
            return None, "涨跌家数接口返回空"
        if len(diff) != 3:
            return None, f"涨跌家数返回市场数不足（仅 {len(diff)}/3 个市场）"
        up = 0
        down = 0
        flat = 0
        seen_markets: set[str] = set()
        for item in diff:
            if not isinstance(item, dict):
                return None, "涨跌家数记录格式无效"
            mkt = item.get("f12")
            if mkt is not None:
                mkt_key = str(mkt).strip()
                if not mkt_key or mkt_key in seen_markets:
                    return None, f"涨跌家数存在重复或无效市场代码: {mkt!r}"
                seen_markets.add(mkt_key)
            vals: list[int] = []
            for field in ("f104", "f105", "f106"):
                raw_val = item.get(field)
                if raw_val is None or isinstance(raw_val, bool):
                    return None, f"涨跌家数缺少字段 {field}"
                if isinstance(raw_val, float) and (not math.isfinite(raw_val) or not raw_val.is_integer()):
                    return None, f"涨跌家数数值无效 {field}={raw_val!r}"
                val = int(raw_val)
                if val < 0:
                    return None, f"涨跌家数出现负值 {field}={val}"
                vals.append(val)
            up += vals[0]
            down += vals[1]
            flat += vals[2]
        if up + down + flat <= 0:
            return None, "涨跌家数合计为 0"
        ratio = round(up / down, 2) if down else 0.0
        return {"up": up, "down": down, "flat": flat, "ratio": ratio}, None

    def fetch_breadth(self) -> tuple[dict[str, Any] | None, str | None]:
        result, err = _fetch_eastmoney_with_retry(
            lambda host: self._get_json(
                f"https://{host}/api/qt/ulist.np/get"
                "?fields=f104,f105,f106&secids=1.000001,0.399001,0.899050",
                timeout=EASTMONEY_REQUEST_TIMEOUT,
            ),
            self._parse_breadth_payload,
        )
        if err:
            msg = err if err.startswith("涨跌家数") else f"涨跌家数拉取失败: {err}"
            return None, msg
        return result, None

    def _fetch_ulist_batch(
        self,
        secids: list[str],
        *,
        fields: str,
        host: str = EASTMONEY_HOSTS[0],
        timeout: float = EASTMONEY_REQUEST_TIMEOUT,
    ) -> dict[str, Any]:
        params = urllib.parse.urlencode(
            {
                "fltt": 2,
                "invt": 2,
                "fields": fields,
                "secids": ",".join(secids),
            },
            safe=",",
        )
        return self._get_json(
            f"https://{host}/api/qt/ulist.np/get?" + params,
            timeout=timeout,
        )

    @staticmethod
    def _is_valid_stock_flow_row(
        item: Any, requested_codes: frozenset[str] = frozenset()
    ) -> str | None:
        if not isinstance(item, dict):
            return None
        raw_code = str(item.get("f12") or "").strip()
        code = raw_code.zfill(6) if raw_code else ""
        if not code.isdigit():
            return None
        if requested_codes and code not in requested_codes:
            return None
        turnover = item.get("f6")
        flow = item.get("f62")
        if turnover == "-":
            is_suspended_placeholder = True
        elif (
            isinstance(turnover, (int, float))
            and not isinstance(turnover, bool)
            and math.isfinite(turnover)
            and turnover >= 0
        ):
            is_suspended_placeholder = turnover == 0
        else:
            return None
        if isinstance(flow, (int, float)) and not isinstance(flow, bool) and math.isfinite(flow):
            return code
        if flow == "-" and is_suspended_placeholder:
            return code
        return None

    @classmethod
    def _count_valid_batch_codes(
        cls,
        diff: list[Any],
        requested_codes: frozenset[str] = frozenset(),
        *,
        require_flow: bool = False,
    ) -> int:
        if require_flow:
            return len(
                {
                    code
                    for item in diff
                    if (code := cls._is_valid_stock_flow_row(item, requested_codes)) is not None
                }
            )
        return len(
            {
                str(item.get("f12") or "").strip()
                for item in diff
                if isinstance(item, dict)
                and str(item.get("f12") or "").strip()
                and (not requested_codes or str(item.get("f12") or "").strip() in requested_codes)
            }
        )

    @classmethod
    def _validate_ulist_batch(
        cls,
        payload: Any,
        *,
        batch: int,
        requested: int,
        requested_codes: frozenset[str] = frozenset(),
        keep_partial: bool = False,
        require_flow: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None]:
        if not isinstance(payload, dict):
            return [], f"第 {batch} 批响应格式无效"
        data = payload.get("data")
        if not isinstance(data, dict):
            return [], f"第 {batch} 批返回 data:null"
        diff = data.get("diff")
        if not isinstance(diff, list) or not diff:
            return [], f"第 {batch} 批返回空 diff"
        # Only rows for codes this batch asked for count toward coverage, so a
        # stray or malformed row cannot carry a short batch past the retry.
        valid_count = cls._count_valid_batch_codes(
            diff, requested_codes, require_flow=require_flow
        )
        if (
            requested > 0
            and valid_count * EASTMONEY_BATCH_MIN_COVERAGE_DEN
            < requested * EASTMONEY_BATCH_MIN_COVERAGE_NUM
        ):
            return (list(diff) if keep_partial else []), f"第 {batch} 批返回不足 ({valid_count}/{requested})"
        return list(diff), None

    def _fetch_ulist_batches(
        self,
        secids: list[str],
        *,
        fields: str,
        batch_size: int = EASTMONEY_ULIST_BATCH_SIZE,
        timeout: float = EASTMONEY_REQUEST_TIMEOUT,
        allow_partial: bool = False,
        time_budget: float | None = None,
        require_flow: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None]:
        raw: list[dict[str, Any]] = []
        batches = [secids[i : i + batch_size] for i in range(0, len(secids), batch_size)]
        deadline = (time.monotonic() + time_budget) if time_budget is not None else None
        failed_errors: list[str] = []
        budget_exhausted = False

        def _sleep_inter_batch() -> bool:
            if deadline is None:
                time.sleep(EASTMONEY_BATCH_SLEEP_SEC)
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(EASTMONEY_BATCH_SLEEP_SEC, remaining))
            return time.monotonic() < deadline

        for idx, batch in enumerate(batches, start=1):
            if deadline is not None and time.monotonic() >= deadline:
                budget_exhausted = True
                break
            if idx > 1 and not _sleep_inter_batch():
                budget_exhausted = True
                break
            codes = frozenset(sid.split(".", 1)[-1] for sid in batch)
            bdiff, berr = _fetch_eastmoney_with_retry(
                lambda host, req_timeout, _b=batch: self._fetch_ulist_batch(
                    _b, fields=fields, host=host, timeout=req_timeout
                ),
                lambda payload, _i=idx, _n=len(batch), _codes=codes: self._validate_ulist_batch(
                    payload,
                    batch=_i,
                    requested=_n,
                    requested_codes=_codes,
                    keep_partial=allow_partial,
                    require_flow=require_flow,
                ),
                deadline=deadline,
                timeout=timeout,
                score_fn=lambda rows, _codes=codes: self._count_valid_batch_codes(
                    rows, _codes, require_flow=require_flow
                ),
            )
            if berr:
                if not allow_partial:
                    return [], berr
                if bdiff:
                    raw.extend(bdiff)
                failed_errors.append(berr)
                if deadline is not None and time.monotonic() >= deadline:
                    budget_exhausted = True
                    break
                continue
            raw.extend(bdiff)

        if not failed_errors and not budget_exhausted:
            return raw, None
        if budget_exhausted and not failed_errors:
            return raw, f"扫描超出 {int(time_budget)}s 时间预算"
        summary = failed_errors[0] + (f" 等 {len(failed_errors)} 批" if len(failed_errors) > 1 else "")
        if budget_exhausted:
            summary = f"扫描超时（{summary}）"
        return raw, summary

    def _fetch_sina_etf_secids(self) -> list[str]:
        secids: list[str] = []
        seen: set[str] = set()
        for page in range(1, 21):
            url = (
                "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                "Market_Center.getHQNodeDataSimple"
                f"?page={page}&num={SINA_ETF_LIST_PAGE_SIZE}&sort=symbol&asc=1&node=etf_hq_fund"
            )
            text = self._get(url, referer=SINA_ETF_LIST_REFERER, timeout=15)
            payload = json.loads(text)
            if payload is None or payload == []:
                if page == 1:
                    raise RuntimeError("新浪 ETF 清单返回空")
                break
            if not isinstance(payload, list):
                raise RuntimeError(f"新浪 ETF 清单第 {page} 页响应格式无效")
            for item in payload:
                if not isinstance(item, dict):
                    continue
                symbol = str(item.get("symbol") or "").strip().lower()
                if symbol.startswith("sh") and len(symbol) > 2:
                    sid = f"1.{symbol[2:]}"
                elif symbol.startswith("sz") and len(symbol) > 2:
                    sid = f"0.{symbol[2:]}"
                else:
                    continue
                if sid not in seen:
                    seen.add(sid)
                    secids.append(sid)
            if len(payload) < SINA_ETF_LIST_PAGE_SIZE:
                break
        if not secids:
            raise RuntimeError("新浪 ETF 清单未解析到有效代码")
        return secids

    def fetch_etf_market(self) -> tuple[list[dict[str, Any]], int, str | None]:
        now = time.time()
        trading = market_session_state("cn", self._now())["in_trading_window"]
        base_ttl = ETF_SCAN_TTL_TRADING if trading else ETF_SCAN_TTL_CLOSED
        eff_ttl = min(base_ttl, 55.0) if self._etf_scan_cache.get("error") else base_ttl
        if self._etf_scan_cache["rows"] and now - self._etf_scan_cache["ts"] < eff_ttl:
            return (
                [dict(r) for r in self._etf_scan_cache["rows"]],
                self._etf_scan_cache["total"],
                self._etf_scan_cache.get("error"),
            )
        if self._etf_scan_cache.get("error") and now - self._etf_scan_cache["ts"] < eff_ttl:
            return [], 0, self._etf_scan_cache["error"]
        try:
            secids = self._fetch_sina_etf_secids()
            raw, batch_err = self._fetch_ulist_batches(
                secids,
                fields="f2,f3,f6,f10,f12,f13,f14,f20,f62,f184",
                batch_size=EASTMONEY_ULIST_BATCH_SIZE,
                timeout=EASTMONEY_REQUEST_TIMEOUT,
            )
            if batch_err:
                prev_ok = self._prior_source_success("etf_radar")
                err = f"ETF 扫描失败：批次不完整 ({batch_err}；上次成功：{prev_ok or '无'})"
                self._etf_scan_cache["ts"] = now
                self._etf_scan_cache["error"] = err
                return [dict(r) for r in self._etf_scan_cache["rows"]], self._etf_scan_cache["total"], err

            rows: list[dict[str, Any]] = []
            seen: set[str] = set()
            bad_rows = 0
            dups = 0
            for d in raw:
                if not isinstance(d, dict):
                    bad_rows += 1
                    continue
                code = str(d.get("f12") or "").strip()
                market = d.get("f13")
                turnover = d.get("f6")
                if not code or market not in (0, 1) or (
                    isinstance(turnover, (int, float))
                    and not isinstance(turnover, bool)
                    and not math.isfinite(turnover)
                ):
                    bad_rows += 1
                    continue
                if code in seen:
                    dups += 1
                    continue
                seen.add(code)
                name = d.get("f14") or ""
                classified = classify_etf(name)
                if not classified:
                    continue
                category, direction = classified
                flow = d.get("f62")
                price = d.get("f2")
                pct = d.get("f3")
                mcap = d.get("f20")
                raw_vratio = d.get("f10")
                vratio = (
                    round(float(raw_vratio), 2)
                    if isinstance(raw_vratio, (int, float))
                    and not isinstance(raw_vratio, bool)
                    and math.isfinite(float(raw_vratio))
                    and float(raw_vratio) >= 0
                    else None
                )
                rows.append(
                    {
                        "secid": f"{market}.{code}",
                        "code": code,
                        "name": name,
                        "category": category,
                        "direction": direction,
                        "track_key": etf_track_key(name, direction),
                        "price": price if isinstance(price, (int, float)) and not isinstance(price, bool) and math.isfinite(price) else None,
                        "pct": pct if isinstance(pct, (int, float)) and not isinstance(pct, bool) and math.isfinite(pct) else None,
                        "turnover_yi": round(turnover / 1e8, 3) if isinstance(turnover, (int, float)) and not isinstance(turnover, bool) else 0.0,
                        "inflow_yi": round(flow / 1e8, 3) if isinstance(flow, (int, float)) and not isinstance(flow, bool) and math.isfinite(flow) else 0.0,
                        "share": d.get("f184") if isinstance(d.get("f184"), (int, float)) and not isinstance(d.get("f184"), bool) and math.isfinite(d.get("f184")) else None,
                        "market_cap_yi": round(mcap / 1e8, 2) if isinstance(mcap, (int, float)) and not isinstance(mcap, bool) and math.isfinite(mcap) else None,
                        "vratio": vratio,
                    }
                )
            if bad_rows > 0 or dups > 0:
                prev_ok = self._prior_source_success("etf_radar")
                err = (
                    f"ETF 扫描失败：批次完整性异常 (唯一代码 {len(seen)}，重复 {dups}，无效 {bad_rows}"
                    f"；上次成功：{prev_ok or '无'})"
                )
                self._etf_scan_cache["ts"] = now
                self._etf_scan_cache["error"] = err
                return [dict(r) for r in self._etf_scan_cache["rows"]], self._etf_scan_cache["total"], err
            if not rows:
                raise RuntimeError("场内 ETF 扫描返回空列表")
            scanned = len(seen)
            self._etf_scan_cache = {
                "ts": now,
                "rows": rows,
                "total": scanned,
                "error": None,
            }
            return [dict(r) for r in rows], scanned, None
        except Exception as exc:
            prev_ok = self._prior_source_success("etf_radar")
            err = f"场内 ETF 扫描失败（上次成功：{prev_ok or '无'}）: {exc}"
            self._etf_scan_cache["ts"] = now
            self._etf_scan_cache["error"] = err
            return [dict(r) for r in self._etf_scan_cache["rows"]], self._etf_scan_cache["total"], err

    def _apply_representative_vratios(self, reps: list[dict[str, Any]]) -> str | None:
        prev_ok = self._prior_source_success("etf_vratio")
        errs: list[str] = []
        seen_secids: set[str] = set()
        for r in reps:
            sid = r["secid"]
            val = r.get("vratio")
            valid = (
                isinstance(val, (int, float))
                and not isinstance(val, bool)
                and math.isfinite(float(val))
                and float(val) >= 0
            )
            if valid:
                rounded = round(float(val), 2)
                r["vratio"] = rounded
                self._vratio_cache[sid] = {"val": rounded, "error": None}
            else:
                prev = self._vratio_cache.get(sid) or {}
                r["vratio"] = prev.get("val")
                if sid not in seen_secids:
                    errs.append(f"量比缺少有效 f10 ({sid})（上次成功：{prev_ok or '无'}）")
            seen_secids.add(sid)
        if errs:
            return f"ETF 量比缺失 ({len(errs)} 只，如 {errs[0]})"
        return None

    def fetch_stock_market(self) -> tuple[list[dict[str, Any]], str | None]:
        now = time.time()
        trading = market_session_state("cn", self._now())["in_trading_window"]
        base_ttl = STOCK_SCAN_TTL_TRADING if trading else STOCK_SCAN_TTL_CLOSED
        eff_ttl = min(base_ttl, 55.0) if self._stock_scan_cache.get("error") else base_ttl
        if self._stock_scan_cache["rows"] and now - self._stock_scan_cache["ts"] < eff_ttl:
            return self._stock_scan_cache["rows"], self._stock_scan_cache.get("error")
        if self._stock_scan_cache.get("error") and now - self._stock_scan_cache["ts"] < eff_ttl:
            return [], self._stock_scan_cache["error"]
        try:
            mapping = self._load_sw3_mapping()
            stocks_map = mapping.get("stocks") if isinstance(mapping, dict) else None
            if not isinstance(stocks_map, dict) or not stocks_map:
                raise RuntimeError("申万三级行业映射文件不可用")
            secids = [
                sid
                for code in sorted(stocks_map.keys())
                if (sid := _stock_secid(code)) is not None
            ]
            if not secids:
                raise RuntimeError("申万三级行业映射中无有效股票代码")
            raw, batch_err = self._fetch_ulist_batches(
                secids,
                fields="f3,f6,f12,f13,f14,f62",
                batch_size=EASTMONEY_ULIST_BATCH_SIZE,
                timeout=EASTMONEY_REQUEST_TIMEOUT,
                allow_partial=True,
                time_budget=STOCK_SCAN_TIME_BUDGET_SEC,
                require_flow=True,
            )

            expected_codes = {sid.split(".", 1)[-1] for sid in secids}
            expected_count = max(len(expected_codes), self._bundled_sw3_stock_count())
            rows: list[dict[str, Any]] = []
            seen_codes: set[str] = set()
            dropped_rows = 0
            numeric_flow_count = 0
            for item in raw:
                if not isinstance(item, dict):
                    dropped_rows += 1
                    continue
                raw_code = str(item.get("f12") or "").strip()
                code = raw_code.zfill(6) if raw_code else ""
                turnover, flow, pct = item.get("f6"), item.get("f62"), item.get("f3")
                if not code.isdigit() or code not in expected_codes:
                    dropped_rows += 1
                    continue
                if turnover == "-":
                    turnover_yi = 0.0
                    is_suspended_placeholder = True
                elif (
                    isinstance(turnover, (int, float))
                    and not isinstance(turnover, bool)
                    and math.isfinite(turnover)
                    and turnover >= 0
                ):
                    turnover_yi = turnover / 1e8
                    is_suspended_placeholder = turnover == 0
                else:
                    dropped_rows += 1
                    continue
                if isinstance(flow, (int, float)) and not isinstance(flow, bool) and math.isfinite(flow):
                    inflow_val = flow / 1e8
                    has_numeric_flow = True
                elif flow == "-" and is_suspended_placeholder:
                    inflow_val = 0.0
                    has_numeric_flow = False
                else:
                    dropped_rows += 1
                    continue
                if code in seen_codes:
                    dropped_rows += 1
                    continue
                seen_codes.add(code)
                if has_numeric_flow:
                    numeric_flow_count += 1
                pct_val = (
                    pct
                    if isinstance(pct, (int, float)) and not isinstance(pct, bool) and math.isfinite(pct)
                    else 0.0
                )
                rows.append(
                    {
                        "code": code,
                        "name": item.get("f14") or "",
                        "pct": pct_val,
                        "turnover_yi": turnover_yi,
                        "inflow_yi": inflow_val,
                    }
                )
            coverage = len(seen_codes) / expected_count if expected_count else 0.0
            coverage_pct = round(coverage * 100.0, 1)
            if not rows or numeric_flow_count == 0 or coverage < STOCK_SCAN_MIN_COVERAGE:
                prev_ok = self._prior_source_success("industry")
                detail_parts = [f"覆盖率 {coverage_pct:.1f}% ({len(seen_codes)}/{expected_count})"]
                if rows and numeric_flow_count == 0:
                    detail_parts.append("主力资金 f62 全部缺失")
                if dropped_rows > 0:
                    detail_parts.append(f"剔除 {dropped_rows} 行")
                if batch_err:
                    detail_parts.append(batch_err)
                err = f"个股资金覆盖率不足 ({'，'.join(detail_parts)}；上次成功：{prev_ok or '无'})"
                # Preserve last complete rows; do not cache incomplete rows
                self._stock_scan_cache["ts"] = now
                self._stock_scan_cache["error"] = err
                return self._stock_scan_cache["rows"], err
            self._stock_scan_cache = {
                "ts": now,
                "rows": rows,
                "coverage_pct": coverage_pct,
                "dropped_rows": dropped_rows,
                "error": None,
            }
            return rows, None
        except Exception as exc:
            prev_ok = self._prior_source_success("industry")
            err = f"个股主力资金拉取失败（上次成功：{prev_ok or '无'}）: {exc}"
            self._stock_scan_cache["ts"] = now
            self._stock_scan_cache["error"] = err
            return self._stock_scan_cache["rows"], err

    def fetch_industry_flow(self) -> tuple[dict[str, Any], str | None]:
        mapping = self._load_sw3_mapping()
        if not mapping:
            return {
                "rows": [],
                "source": "申万2021三级行业",
                "mapping_asof": None,
                "industry_count": 0,
                "coverage_pct": None,
            }, "申万三级行业映射文件不可用"
        stocks, stock_err = self.fetch_stock_market()
        if not stocks:
            return {
                "rows": [],
                "source": mapping.get("source", "申万2021三级行业"),
                "mapping_asof": mapping.get("asof"),
                "industry_count": 0,
                "coverage_pct": None,
            }, stock_err or "个股资金数据为空"

        by_stock = mapping.get("stocks") or {}
        groups: dict[str, dict[str, Any]] = {}
        covered_turnover = 0.0
        total_turnover = sum(r["turnover_yi"] for r in stocks)
        for stock in stocks:
            meta = by_stock.get(stock["code"])
            if not meta:
                continue
            covered_turnover += stock["turnover_yi"]
            code = meta["industry_code"]
            grp = groups.setdefault(
                code,
                {
                    "code": code,
                    "name": meta["industry_name"],
                    "parent": meta["parent_name"],
                    "turnover_yi": 0.0,
                    "inflow_yi": 0.0,
                    "pct_numerator": 0.0,
                    "stock_count": 0,
                },
            )
            grp["turnover_yi"] += stock["turnover_yi"]
            grp["inflow_yi"] += stock["inflow_yi"]
            grp["pct_numerator"] += stock["pct"] * stock["turnover_yi"]
            grp["stock_count"] += 1

        rows: list[dict[str, Any]] = []
        for grp in groups.values():
            turnover = grp["turnover_yi"]
            if grp["stock_count"] < 3 or turnover < 1.0:
                continue
            rows.append(
                {
                    "code": grp["code"],
                    "name": grp["name"],
                    "parent": grp["parent"],
                    "pct": round(grp["pct_numerator"] / turnover, 2) if turnover else None,
                    "inflow_yi": round(grp["inflow_yi"], 2),
                    "share": round(grp["inflow_yi"] / turnover * 100.0, 2) if turnover else None,
                    "turnover_yi": round(turnover, 1),
                    "stock_count": grp["stock_count"],
                }
            )
        rows.sort(key=lambda r: (r["inflow_yi"], r["turnover_yi"]), reverse=True)
        scan_coverage_pct = self._stock_scan_cache.get("coverage_pct")
        dropped_rows = int(self._stock_scan_cache.get("dropped_rows") or 0)
        return {
            "rows": rows,
            "source": mapping.get("source", "申万2021三级行业"),
            "mapping_asof": mapping.get("asof"),
            "industry_count": len(rows),
            "coverage_pct": (
                scan_coverage_pct
                if scan_coverage_pct is not None
                else (round(covered_turnover / total_turnover * 100.0, 1) if total_turnover else None)
            ),
            "dropped_rows": dropped_rows,
        }, stock_err

    def _target_cn_trade_date(self, cur: datetime | None = None) -> date:
        dt = (cur or self._now()).astimezone(CN_TZ)
        try:
            return resolve_market_trade_date("cn", now=dt)
        except CalendarLookupError:
            return dt.date()

    def _expected_min_history_date(self, cur: datetime) -> date:
        dt = cur.astimezone(CN_TZ)
        sess = market_session_state("cn", dt)
        if sess.get("calendar_error"):
            return self._prev_cn_trading_day(dt.date())
        target_day = resolve_market_trade_date("cn", now=dt)
        if not sess.get("is_trading_day"):
            return target_day
        hm = dt.hour * 60 + dt.minute
        am_start = int(sess["am_start"]) if sess.get("am_start") is not None else (9 * 60 + 30)
        close_hm = int(sess["close_hm"]) if sess.get("close_hm") is not None else (15 * 60)
        # Before market open (e.g. 00:25 BJT) or after post-close daily history settlement (>= close + 60m),
        # target_day itself has already closed and must appear in daily_history.
        if hm < am_start or hm >= close_hm + 60:
            return target_day
        return self._prev_cn_trading_day(target_day)

    def _validate_history_rows_freshness(
        self, rows: list[dict[str, Any]], cur: datetime
    ) -> str | None:
        if not rows:
            return "30日历史行情解析结果为空"
        latest_str = str(rows[-1].get("day") or "").strip()
        try:
            latest_day = datetime.strptime(latest_str, "%Y-%m-%d").date()
        except ValueError:
            return f"30日历史行情日期格式无效: {latest_str!r}"
        cur_day = cur.astimezone(CN_TZ).date()
        if latest_day > cur_day:
            return f"30日历史行情出现未来日期: {latest_str} > {cur_day.isoformat()}"
        expected_min = self._expected_min_history_date(cur)
        if latest_day < expected_min:
            return f"30日历史行情最新日期过期: {latest_str} < {expected_min.isoformat()}"
        return None

    def _full_date(self, mmdd: str) -> str:
        month, day = map(int, mmdd.split("/"))
        today = self._now().astimezone(CN_TZ).date()
        year = today.year - (1 if month > today.month + 1 else 0)
        return date(year, month, day).isoformat()

    def fetch_daily_history(self) -> tuple[list[dict[str, Any]], str | None]:
        now = time.time()
        cur = self._now().astimezone(CN_TZ)
        eff_ttl = min(HISTORY_TTL, 55.0) if self._history_cache.get("error") else HISTORY_TTL
        if self._history_cache["rows"] and now - self._history_cache["ts"] < eff_ttl:
            cached_err = self._history_cache.get("error")
            if cached_err is None:
                freshness_err = self._validate_history_rows_freshness(self._history_cache["rows"], cur)
                if freshness_err is None:
                    return self._history_cache["rows"], None
            else:
                return self._history_cache["rows"], cached_err
        if self._history_cache.get("error") and now - self._history_cache["ts"] < eff_ttl:
            return [], self._history_cache["error"]
        try:
            html_txt = self._get(
                "https://q.stock.sohu.com/cn/zdt.shtml",
                referer="https://q.stock.sohu.com/",
                timeout=15,
            )
            parser = _SohuTableParser()
            parser.feed(html_txt)
            rows: list[dict[str, Any]] = []
            for cells in parser.rows:
                if len(cells) < 14 or "/" not in cells[0]:
                    continue
                try:
                    nums = [int(float(x)) for x in cells[5:14]]
                    rows.append(
                        {
                            "day": self._full_date(cells[0]),
                            "up": nums[0] + nums[3] + nums[6],
                            "flat": nums[1] + nums[4] + nums[7],
                            "down": nums[2] + nums[5] + nums[8],
                            "amount_yi": round(float(cells[4]), 1),
                            "limit_up": int(float(cells[1])),
                            "limit_down": int(float(cells[2])),
                        }
                    )
                except (ValueError, IndexError):
                    continue
            rows.sort(key=lambda r: r["day"])
            rows = rows[-30:]
            if not rows:
                raise RuntimeError("30日历史行情解析结果为空")
            date_err = self._validate_history_rows_freshness(rows, cur)
            if date_err is not None:
                if "未来日期" in date_err:
                    raise RuntimeError(date_err)
                stored = self._load_daily_history()
                if stored and str(stored[-1].get("day") or "") > str(rows[-1].get("day") or ""):
                    kept = stored
                else:
                    kept = rows
                    self._store_daily_history(rows)
                prev_ok = self._prior_source_success("daily_history")
                err = f"{date_err}（上次成功：{prev_ok or '无'}）"
                self._history_cache = {
                    "ts": now,
                    "rows": kept,
                    "error": err,
                }
                return kept, err
            self._history_cache = {
                "ts": now,
                "rows": rows,
                "error": None,
            }
            self._store_daily_history(rows)
            return rows, None
        except Exception as exc:
            stored = self._load_daily_history() or self._history_cache.get("rows") or []
            prev_ok = self._prior_source_success("daily_history")
            err = f"30日历史行情拉取失败（上次成功：{prev_ok or '无'}）: {exc}"
            self._history_cache = {
                "ts": now,
                "rows": stored,
                "error": err,
            }
            return stored, err

    # ---- SQLite Persistence -----------------------------------------------

    def _store_daily_history(self, rows: list[dict[str, Any]]) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executemany(
                    "INSERT OR REPLACE INTO daily_market(day,up,down,flat,amount_yi,limit_up,limit_down) VALUES(?,?,?,?,?,?,?)",
                    [
                        (
                            r["day"],
                            r["up"],
                            r["down"],
                            r["flat"],
                            r["amount_yi"],
                            r["limit_up"],
                            r["limit_down"],
                        )
                        for r in rows
                    ],
                )
                conn.commit()
            finally:
                conn.close()

    def _load_daily_history(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT day,up,down,flat,amount_yi,limit_up,limit_down FROM daily_market ORDER BY day DESC LIMIT 30"
                ).fetchall()
            finally:
                conn.close()
        cols = ("day", "up", "down", "flat", "amount_yi", "limit_up", "limit_down")
        return [dict(zip(cols, r)) for r in reversed(rows)]

    def record_market_sample(
        self, two_market_yi: float | None, breadth: dict[str, Any] | None
    ) -> None:
        cur = self._now().astimezone(CN_TZ)
        minute = _sample_minute(cur)
        if not minute:
            return
        day = cur.date().isoformat()
        with self._lock:
            conn = self._connect()
            try:
                if two_market_yi:
                    conn.execute(
                        "INSERT OR REPLACE INTO vol(day, ts, minute, cum_yi) VALUES(?,?,?,?)",
                        (day, int(cur.timestamp()), minute, two_market_yi),
                    )
                if breadth:
                    conn.execute(
                        "INSERT OR REPLACE INTO breadth(day, ts, minute, up, down, flat) VALUES(?,?,?,?,?,?)",
                        (
                            day,
                            int(cur.timestamp()),
                            minute,
                            breadth["up"],
                            breadth["down"],
                            breadth["flat"],
                        ),
                    )
                conn.commit()
            finally:
                conn.close()

    def record_direction_samples(self, direction_rows: list[dict[str, Any]]) -> None:
        cur = self._now().astimezone(CN_TZ)
        minute = _sample_minute(cur)
        if not minute or not direction_rows:
            return
        day = cur.date().isoformat()
        with self._lock:
            conn = self._connect()
            try:
                conn.executemany(
                    "INSERT OR REPLACE INTO etf_direction(day,ts,minute,direction,flow_yi,turnover_yi,pct) VALUES(?,?,?,?,?,?,?)",
                    [
                        (
                            day,
                            int(cur.timestamp()),
                            minute,
                            r["series_key"],
                            r["net_flow_yi"],
                            r["turnover_yi"],
                            r.get("weighted_pct"),
                        )
                        for r in direction_rows
                    ],
                )
                conn.commit()
            finally:
                conn.close()

    def record_etf_samples(self, etf_rows: list[dict[str, Any]]) -> None:
        cur = self._now().astimezone(CN_TZ)
        minute = _sample_minute(cur)
        rows = [r for r in etf_rows if r.get("turnover_yi", 0) >= ETF_MIN_TURNOVER_YI]
        if not minute or not rows:
            return
        day = cur.date().isoformat()
        with self._lock:
            conn = self._connect()
            try:
                conn.executemany(
                    "INSERT OR REPLACE INTO etf_flow(day,ts,minute,code,flow_yi,turnover_yi,pct) VALUES(?,?,?,?,?,?,?)",
                    [
                        (
                            day,
                            int(cur.timestamp()),
                            minute,
                            r["code"],
                            r["inflow_yi"],
                            r["turnover_yi"],
                            r.get("pct"),
                        )
                        for r in rows
                    ],
                )
                conn.commit()
            finally:
                conn.close()

    def volume_series(self) -> dict[str, list[Any]]:
        day = self._target_cn_trade_date().isoformat()
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT minute, cum_yi FROM vol WHERE day=? ORDER BY minute",
                    (day,),
                ).fetchall()
            finally:
                conn.close()
        rows = [r for r in rows if _valid_session_minute(r[0])]
        labels, cum, rate = [], [], []
        prev_cum: float | None = None
        prev_min: str | None = None
        for minute, c in rows:
            labels.append(minute)
            cum.append(round(c, 0))
            if prev_cum is not None and prev_min is not None:
                gap = _minute_gap(prev_min, minute) or 1
                rate.append(round(max(0.0, (c - prev_cum)) / gap, 1))
            else:
                rate.append(0.0)
            prev_cum, prev_min = c, minute
        return {"labels": labels, "cum": cum, "rate": rate}

    def breadth_series(self) -> dict[str, list[Any]]:
        day = self._target_cn_trade_date().isoformat()
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT minute, up, down, flat FROM breadth WHERE day=? ORDER BY minute",
                    (day,),
                ).fetchall()
            finally:
                conn.close()
        rows = [r for r in rows if _valid_session_minute(r[0])]
        return {
            "labels": [r[0] for r in rows],
            "up": [r[1] for r in rows],
            "down": [r[2] for r in rows],
            "flat": [r[3] for r in rows],
        }

    def _momentum_query(self, table: str, key_col: str, key_val: str, current_flow: float, current_turnover: float, current_pct: float | None) -> dict[str, Any]:
        cur = self._now().astimezone(CN_TZ)
        today = cur.date().isoformat()
        minute = _sample_minute(cur)
        if not minute:
            return {
                "delta_1m": None,
                "delta_5m": None,
                "delta_15m": None,
                "delta_share_5m": None,
                "accel_5m": None,
                "history_percentile": None,
                "history_days": 0,
                "return_percentile": None,
                "return_history_days": 0,
            }
        with self._lock:
            conn = self._connect()
            try:
                day_rows = conn.execute(
                    f"SELECT minute,flow_yi,turnover_yi,pct FROM {table} WHERE day=? AND {key_col}=? ORDER BY minute",
                    (today, key_val),
                ).fetchall()
                hist = conn.execute(
                    f"SELECT flow_yi,turnover_yi,pct FROM {table} WHERE {key_col}=? AND minute=? AND day<>? ORDER BY day DESC LIMIT 20",
                    (key_val, minute, today),
                ).fetchall()
            finally:
                conn.close()
        current_idx = _trading_minute_index(minute)

        def at_or_before(target: int):
            candidates = [r for r in day_rows if _trading_minute_index(r[0]) <= target]
            return candidates[-1] if candidates else None

        deltas: dict[int, float | None] = {}
        for gap in (1, 5, 15):
            prev = at_or_before(current_idx - gap)
            deltas[gap] = round(current_flow - prev[1], 3) if prev else None
        p5 = at_or_before(current_idx - 5)
        p10 = at_or_before(current_idx - 10)
        delta_turn = current_turnover - p5[2] if p5 else None
        delta_share = (
            (deltas[5] / delta_turn * 100.0)
            if deltas[5] is not None and delta_turn and delta_turn > 0
            else None
        )
        accel = (
            (deltas[5] - (p5[1] - p10[1]))
            if deltas[5] is not None and p5 and p10
            else None
        )
        current_ratio = current_flow / current_turnover * 100.0 if current_turnover else 0.0
        hist_ratios = [f / t * 100.0 for f, t, _ in hist if t]
        percentile = None
        if hist_ratios:
            percentile = max(
                0.0,
                min(100.0, 100.0 * (sum(x <= current_ratio for x in hist_ratios) - 0.5) / len(hist_ratios)),
            )
        hist_returns = [abs(p) for _, _, p in hist if isinstance(p, (int, float))]
        return_pctile = None
        if hist_returns and isinstance(current_pct, (int, float)):
            return_pctile = max(
                0.0,
                min(100.0, 100.0 * (sum(x <= abs(current_pct) for x in hist_returns) - 0.5) / len(hist_returns)),
            )
        return {
            "delta_1m": deltas[1],
            "delta_5m": deltas[5],
            "delta_15m": deltas[15],
            "delta_share_5m": round(delta_share, 2) if delta_share is not None else None,
            "accel_5m": round(accel, 3) if accel is not None else None,
            "history_percentile": round(percentile, 1) if percentile is not None else None,
            "history_days": len(hist_ratios),
            "return_percentile": round(return_pctile, 1) if return_pctile is not None else None,
            "return_history_days": len(hist_returns),
        }

    # ---- Official Exchange ETF Shares -------------------------------------

    def _sse_share_day(self, stat_date: str = "") -> list[dict[str, Any]]:
        params = {
            "jsonCallBack": "jsonpCallback",
            "isPagination": "true",
            "pageHelp.pageSize": 1000,
            "pageHelp.pageNo": 1,
            "pageHelp.beginPage": 1,
            "pageHelp.cacheSize": 1,
            "pageHelp.endPage": 1,
            "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
            "STAT_DATE": stat_date,
        }
        url = "https://query.sse.com.cn/commonQuery.do?" + urllib.parse.urlencode(params)
        text = self._get(
            url,
            referer="https://www.sse.com.cn/market/funddata/volumn/etfvolumn/",
            timeout=20,
        )
        return _strip_jsonp(text).get("result") or []

    @staticmethod
    def _prev_cn_trading_day(day: date) -> date:
        try:
            return previous_trading_day("cn", day)
        except CalendarLookupError:
            cursor = day - timedelta(days=1)
            while cursor.weekday() >= 5:
                cursor -= timedelta(days=1)
            return cursor

    @staticmethod
    def _parse_cn_trade_date(raw_date: Any, label: str) -> date:
        text = str(raw_date or "").strip()
        try:
            return datetime.strptime(text, "%Y-%m-%d").date()
        except ValueError as exc:
            raise RuntimeError(f"{label}日期格式无效: {raw_date!r}") from exc

    def _expected_official_min_date(self, cur: datetime | None = None) -> date:
        """SSE/SZSE publish day T official ETF shares on the next trading day morning (~09:00 BJT)."""
        dt = (cur or self._now()).astimezone(CN_TZ)
        d = dt.date()
        try:
            trading_today = is_trading_day("cn", d)
        except CalendarLookupError:
            trading_today = d.weekday() < 5
        if trading_today:
            prev1 = self._prev_cn_trading_day(d)
            if (dt.hour * 60 + dt.minute) >= 9 * 60:
                return prev1
            return self._prev_cn_trading_day(prev1)
        target_cn = self._target_cn_trade_date(dt)
        return self._prev_cn_trading_day(target_cn)

    def _fetch_sse_pairs(self, codes: list[str]) -> dict[str, tuple[Any, Any]]:
        wanted = set(codes)
        if not wanted:
            return {}
        latest_rows = self._sse_share_day("")
        if not latest_rows:
            raise RuntimeError("上交所官方份额接口返回空列表")
        cur_cn = self._now().astimezone(CN_TZ)
        today_cn = cur_cn.date()
        expected_prev_today = self._expected_official_min_date(cur_cn)
        latest_day = str(latest_rows[0].get("STAT_DATE") or "").strip()
        base = self._parse_cn_trade_date(latest_day, "上交所官方份额")
        if base > today_cn:
            raise RuntimeError(
                f"上交所官方份额出现未来日期: {base.isoformat()} > {today_cn.isoformat()}"
            )
        if base < expected_prev_today:
            raise RuntimeError(
                f"上交所官方份额最新日期过期: {base.isoformat()} < {expected_prev_today.isoformat()}"
            )

        latest: dict[str, tuple[str, float]] = {}
        for r in latest_rows:
            sec = str(r.get("SEC_CODE") or "").strip()
            if sec not in wanted:
                continue
            stat_d = str(r.get("STAT_DATE") or latest_day).strip()
            row_d = self._parse_cn_trade_date(stat_d, f"上交所官方份额({sec})")
            if row_d > today_cn:
                raise RuntimeError(
                    f"上交所官方份额({sec})出现未来日期: {row_d.isoformat()} > {today_cn.isoformat()}"
                )
            if row_d != base:
                continue
            try:
                val = float(str(r.get("TOT_VOL", "")).replace(",", ""))
                if not math.isfinite(val):
                    continue
                if sec in latest:
                    raise RuntimeError(f"上交所官方份额({sec})最新日重复记录: {stat_d}")
                latest[sec] = (row_d.isoformat(), val)
            except (TypeError, ValueError):
                continue

        missing_latest = sorted(wanted - set(latest.keys()))
        if missing_latest:
            raise RuntimeError(
                f"上交所官方份额缺少代表 ETF 最新记录: {', '.join(missing_latest[:5])}"
            )

        expected_prev_base = self._prev_cn_trading_day(base)
        prev_rows = self._sse_share_day(expected_prev_base.isoformat())
        previous: dict[str, tuple[str, float]] = {}
        for r in prev_rows:
            sec = str(r.get("SEC_CODE") or "").strip()
            if sec not in wanted:
                continue
            stat_d = str(r.get("STAT_DATE") or "").strip()
            if not stat_d:
                continue
            prev_d = self._parse_cn_trade_date(stat_d, f"上交所官方份额前一期({sec})")
            if prev_d > today_cn:
                raise RuntimeError(
                    f"上交所官方份额({sec})前一期出现未来日期: {prev_d.isoformat()} > {today_cn.isoformat()}"
                )
            if prev_d >= base:
                raise RuntimeError(
                    f"上交所官方份额({sec})日期非严格递增: {prev_d.isoformat()} >= {base.isoformat()}"
                )
            if prev_d != expected_prev_base:
                continue
            try:
                val = float(str(r.get("TOT_VOL", "")).replace(",", ""))
                if not math.isfinite(val):
                    continue
                if sec in previous:
                    raise RuntimeError(f"上交所官方份额({sec})前一期重复记录: {stat_d}")
                previous[sec] = (prev_d.isoformat(), val)
            except (TypeError, ValueError):
                continue

        missing_prev = sorted(wanted - set(previous.keys()))
        if missing_prev:
            raise RuntimeError(
                f"上交所官方份额缺少前一期有效交易日({expected_prev_base.isoformat()})记录: {', '.join(missing_prev[:5])}"
            )
        return {code: (latest[code], previous[code]) for code in wanted}

    def _fetch_szse_pair(self, code: str) -> tuple[Any, Any]:
        cur_cn = self._now().astimezone(CN_TZ)
        end = cur_cn.date()
        expected_prev_today = self._expected_official_min_date(cur_cn)
        start = end - timedelta(days=14)
        params = {
            "SHOWTYPE": "JSON",
            "CATALOGID": "scsj_fund_jjgm",
            "jjlb": "ETF",
            "txtStart": start.isoformat(),
            "txtEnd": end.isoformat(),
            "txtDm": code,
            "TABKEY": "tab1",
            "PAGENO": 1,
        }
        url = "https://www.szse.cn/api/report/ShowReport/data?" + urllib.parse.urlencode(params)
        text = self._get(
            url,
            referer="https://www.szse.cn/market/fund/volume/etf/index.html",
            timeout=20,
        )
        payload = json.loads(text)
        rows = (payload[0].get("data") if isinstance(payload, list) and payload else None) or []
        if not rows:
            raise RuntimeError(f"深交所官方份额({code})返回空记录")
        by_date: dict[date, float] = {}
        for r in rows:
            if str(r.get("fund_code")) != code:
                continue
            sdate = str(r.get("size_date") or "").strip()
            parsed_d = self._parse_cn_trade_date(sdate, f"深交所官方份额({code})")
            if parsed_d > end:
                raise RuntimeError(
                    f"深交所官方份额({code})出现未来日期: {parsed_d.isoformat()} > {end.isoformat()}"
                )
            if parsed_d in by_date:
                raise RuntimeError(f"深交所官方份额({code})存在重复日期: {parsed_d.isoformat()}")
            try:
                val = float(str(r.get("current_size", "")).replace(",", ""))
            except (TypeError, ValueError):
                continue
            if math.isfinite(val):
                by_date[parsed_d] = val
        points = sorted(by_date.items(), key=lambda kv: kv[0], reverse=True)
        if not points:
            raise RuntimeError(f"深交所官方份额({code})未解析到有效日期")
        if len(points) < 2:
            raise RuntimeError(f"深交所官方份额({code})缺少前一期记录")
        latest_d, latest_val = points[0]
        prev_d, prev_val = points[1]
        if latest_d < expected_prev_today:
            raise RuntimeError(
                f"深交所官方份额({code})最新日期过期: {latest_d.isoformat()} < {expected_prev_today.isoformat()}"
            )
        expected_prev_d = self._prev_cn_trading_day(latest_d)
        if not (prev_d < latest_d) or prev_d != expected_prev_d:
            raise RuntimeError(
                f"深交所官方份额({code})前一期日期非相邻交易日: {prev_d.isoformat()} (期望 {expected_prev_d.isoformat()})"
            )
        return ((latest_d.isoformat(), latest_val), (prev_d.isoformat(), prev_val))

    def _store_unit_pairs(self, pairs: dict[str, tuple[Any, Any]]) -> None:
        values = []
        for code, item in pairs.items():
            exchange = "SSE" if code.startswith(("5", "6")) else "SZSE"
            for pt in item:
                if pt:
                    values.append((pt[0], code, pt[1], exchange))
        if not values:
            return
        with self._lock:
            conn = self._connect()
            try:
                conn.executemany(
                    "INSERT OR REPLACE INTO etf_units(trade_day,code,units_wan,exchange) VALUES(?,?,?,?)",
                    values,
                )
                conn.commit()
            finally:
                conn.close()

    def _load_unit_pair(self, code: str) -> tuple[Any, Any]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT trade_day,units_wan FROM etf_units WHERE code=? ORDER BY trade_day DESC LIMIT 2",
                    (code,),
                ).fetchall()
            finally:
                conn.close()
        return (rows[0] if rows else None, rows[1] if len(rows) > 1 else None)

    def official_share_changes(
        self, representatives: list[dict[str, Any]]
    ) -> tuple[dict[str, dict[str, Any]], str | None]:
        unique = {r["code"]: r for r in representatives}
        codes = set(unique)
        now = time.time()
        cur_cn = self._now().astimezone(CN_TZ)
        expected_min_day = self._expected_official_min_date(cur_cn).isoformat()
        eff_ttl = min(OFFICIAL_SHARE_TTL, 55.0) if self._official_cache.get("error") else OFFICIAL_SHARE_TTL
        cached_fresh = now - self._official_cache["ts"] < eff_ttl
        if cached_fresh and self._official_cache.get("error") is None:
            for c in codes:
                pair = self._official_cache["data"].get(c)
                if not pair or not pair[0] or str(pair[0][0]) < expected_min_day:
                    cached_fresh = False
                    break
        fresh = cached_fresh
        if not fresh or not codes.issubset(self._official_cache["codes"]):
            pairs: dict[str, tuple[Any, Any]] = {}
            sse_codes = [c for c in codes if c.startswith(("5", "6"))]
            szse_codes = [c for c in codes if not c.startswith(("5", "6"))]
            errs: list[str] = []
            try:
                pairs.update(self._fetch_sse_pairs(sse_codes))
            except Exception as exc:
                errs.append(f"上交所官方份额拉取失败: {exc}")
            if szse_codes:
                def _safe_szse(c: str):
                    try:
                        return self._fetch_szse_pair(c), None
                    except Exception as exc:
                        return (None, None), str(exc)

                szse_errs: list[str] = []
                with ThreadPoolExecutor(max_workers=min(10, len(szse_codes))) as ex:
                    for code, (pair, perr) in zip(szse_codes, ex.map(_safe_szse, szse_codes)):
                        if perr:
                            szse_errs.append(f"{code}:{perr}")
                        elif pair[0] and pair[1]:
                            pairs[code] = pair
                if szse_errs:
                    errs.append(f"深交所官方份额拉取失败 ({len(szse_errs)} 只，如 {szse_errs[0]})")

            stale_codes = sorted(
                c
                for c, p in pairs.items()
                if p and p[0] and str(p[0][0]) < expected_min_day
            )
            if stale_codes:
                errs.append(f"官方份额最新日期过期(< {expected_min_day}): {', '.join(stale_codes[:5])}")
            complete_pairs = {
                c: p
                for c, p in pairs.items()
                if p and p[0] and p[1] and str(p[0][0]) != str(p[1][0]) and str(p[0][0]) >= expected_min_day
            }
            missing_codes = sorted(c for c in codes if c not in complete_pairs)
            if missing_codes and not errs:
                errs.append(f"官方份额缺少完整双期数据: {', '.join(missing_codes[:5])}")

            self._store_unit_pairs(complete_pairs)
            for code in codes:
                pair = complete_pairs.get(code)
                if pair:
                    self._official_cache["data"][code] = pair
                elif code not in self._official_cache["data"]:
                    loaded = self._load_unit_pair(code)
                    if loaded and loaded[0] and loaded[1]:
                        self._official_cache["data"][code] = loaded

            prev_ok = self._prior_source_success("etf_official_shares")
            if errs:
                err_msg = "；".join(errs) + f"（上次成功：{prev_ok or '无'}）"
                self._official_cache["error"] = err_msg
                self._official_cache["ts"] = now
            else:
                self._official_cache["error"] = None
                self._official_cache["ts"] = now
                self._official_cache["codes"] = self._official_cache["codes"] | codes

        out: dict[str, dict[str, Any]] = {}
        for code, rep in unique.items():
            pair = self._official_cache["data"].get(code) or self._load_unit_pair(code)
            if not pair or not pair[0] or not pair[1]:
                continue
            latest, previous = pair
            change_wan = latest[1] - previous[1]
            price = rep.get("price")
            change_pct = change_wan / previous[1] * 100.0 if previous[1] else None
            implied_units_wan = None
            if isinstance(price, (int, float)) and price > 0 and isinstance(rep.get("market_cap_yi"), (int, float)):
                implied_units_wan = rep["market_cap_yi"] * 10000.0 / price
            unit_ratio = latest[1] / implied_units_wan if implied_units_wan else None
            quality = "ok"
            if (change_pct is not None and abs(change_pct) > 50) or (unit_ratio is not None and not 0.5 <= unit_ratio <= 2.0):
                quality = "corporate_action_suspected"
            confirmed_yi = change_wan * price / 10000.0 if isinstance(price, (int, float)) else None
            out[code] = {
                "asof": latest[0],
                "previous_day": previous[0],
                "units_change_wan": round(change_wan, 2),
                "units_change_pct": round(change_pct, 2) if change_pct is not None else None,
                "confirmed_yi": round(confirmed_yi, 2) if confirmed_yi is not None and quality == "ok" else None,
                "quality": quality,
            }
        return out, self._official_cache.get("error")

    # ---- Aggregation & Snapshot ------------------------------------------

    def build_etf_radar(self) -> tuple[dict[str, Any], str | None]:
        market_rows, scanned, etf_err = self.fetch_etf_market()
        if etf_err or not market_rows:
            return {
                "scanned": 0,
                "matched": 0,
                "direction_count": len(ETF_DIRECTIONS),
                "strong_count": 0,
                "top_direction": "暂无数据",
                "top_score": 0,
                "official_asof": None,
                "industry_directions": [],
                "broad_directions": [],
                "directions": [],
                "etf_leaders": [],
            }, etf_err

        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {key: [] for key in ETF_DIRECTIONS}
        for row in market_rows:
            grouped[(row["category"], row["direction"])].append(row)

        directions: list[dict[str, Any]] = []
        all_reps: list[dict[str, Any]] = []
        for category, direction in ETF_DIRECTIONS:
            rows = grouped[(category, direction)]
            by_track: dict[str, dict[str, Any]] = {}
            for r in sorted(rows, key=lambda x: x["turnover_yi"], reverse=True):
                if r["turnover_yi"] < ETF_MIN_TURNOVER_YI:
                    continue
                by_track.setdefault(r["track_key"], r)
            reps = list(by_track.values())[:ETF_REPRESENTATIVES]
            all_reps.extend(reps)
            turnover = sum(r["turnover_yi"] for r in rows)
            net_flow = sum(r["inflow_yi"] for r in rows)
            pct_num = sum((r["pct"] or 0.0) * r["turnover_yi"] for r in rows)
            weighted_pct = pct_num / turnover if turnover else None
            directions.append(
                {
                    "category": category,
                    "direction": direction,
                    "series_key": f"{category}:{direction}",
                    "fund_count": len(rows),
                    "turnover_yi": round(turnover, 2),
                    "net_flow_yi": round(net_flow, 2),
                    "flow_share_pct": round(net_flow / turnover * 100.0, 2) if turnover else None,
                    "weighted_pct": round(weighted_pct, 2) if weighted_pct is not None else None,
                    "representatives": reps,
                }
            )

        vratio_err1 = self._apply_representative_vratios(all_reps)
        self.record_direction_samples(directions)
        for row in directions:
            row.update(
                self._momentum_query(
                    "etf_direction",
                    "direction",
                    row["series_key"],
                    row["net_flow_yi"],
                    row["turnover_yi"],
                    row["weighted_pct"],
                )
            )
            reps = row["representatives"]
            pos = sum(1 for r in reps if r["inflow_yi"] > 0)
            neg = sum(1 for r in reps if r["inflow_yi"] < 0)
            row["sync"] = {"positive": pos, "negative": neg, "total": len(reps)}
            vrs = [r["vratio"] for r in reps if isinstance(r.get("vratio"), (int, float))]
            row["avg_vratio"] = round(sum(vrs) / len(vrs), 2) if vrs else None
            row["score"], row["signal"] = _score_direction(row)

        self.record_etf_samples(market_rows)
        direction_scores = {(r["category"], r["direction"]): r["score"] for r in directions}
        eligible = [
            r
            for r in market_rows
            if r["turnover_yi"] >= ETF_LEADER_MIN_TURNOVER_YI
            and (abs(r["inflow_yi"]) >= ETF_LEADER_MIN_FLOW_YI or abs(r.get("pct") or 0.0) >= 0.8)
        ]
        leader_pool = sorted(
            eligible,
            key=lambda r: (
                _pre_score_etf(r, direction_scores.get((r["category"], r["direction"]), 0)),
                abs(r["inflow_yi"]),
            ),
            reverse=True,
        )[:ETF_LEADER_POOL]
        vratio_err2 = self._apply_representative_vratios(leader_pool)
        vratio_err = vratio_err1 or vratio_err2
        for item in leader_pool:
            item.update(
                self._momentum_query(
                    "etf_flow",
                    "code",
                    item["code"],
                    item["inflow_yi"],
                    item["turnover_yi"],
                    item.get("pct"),
                )
            )
            item["anomaly_score"], item["signal"] = _score_etf(
                item, direction_scores.get((item["category"], item["direction"]), 0)
            )
        leaders = sorted(
            leader_pool,
            key=lambda r: (r["anomaly_score"], abs(r["inflow_yi"]), r["turnover_yi"]),
            reverse=True,
        )[:ETF_LEADER_COUNT]

        official, official_err = (
            self.official_share_changes(all_reps + leaders) if (all_reps or leaders) else ({}, None)
        )
        official_dates: list[str] = []
        current_day = self._target_cn_trade_date().isoformat()
        for row in directions:
            confirmations = []
            for rep in row["representatives"]:
                info = official.get(rep["code"])
                if info:
                    rep["official"] = info
                    confirmations.append(info)
                    official_dates.append(info["asof"])
            asof = max((x["asof"] for x in confirmations), default=None)
            same_day = [
                x
                for x in confirmations
                if x["asof"] == asof and isinstance(x.get("confirmed_yi"), (int, float))
            ]
            confirmed = sum(x["confirmed_yi"] for x in same_day) if same_day else None
            row["official_asof"] = asof
            row["confirmed_yi"] = round(confirmed, 2) if confirmed is not None else None
            prefix = "本日" if asof == current_day else "上期"
            if confirmed is None:
                row["confirmation"] = "待更新"
            elif confirmed >= 1.0:
                row["confirmation"] = f"{prefix}申购"
            elif confirmed <= -1.0:
                row["confirmation"] = f"{prefix}赎回"
            else:
                row["confirmation"] = "份额中性"

        directions.sort(key=lambda r: (r["score"], abs(r["net_flow_yi"])), reverse=True)
        industry_directions = [r for r in directions if r["category"] == "industry"]
        broad_directions = [r for r in directions if r["category"] == "broad"]
        top = directions[0] if directions else None
        return {
            "scanned": scanned,
            "matched": len(market_rows),
            "direction_count": len(directions),
            "strong_count": sum(1 for r in directions if r["score"] >= RADAR_ALERT_SCORE),
            "top_direction": top["direction"] if top and top["score"] >= 45 else "暂无明显异动",
            "top_score": top["score"] if top else 0,
            "official_asof": max(official_dates, default=None),
            "industry_directions": industry_directions,
            "broad_directions": broad_directions,
            "directions": directions,
            "etf_leaders": leaders,
            "sub_errors": {
                "etf_vratio": vratio_err,
                "etf_official_shares": official_err,
            },
        }, etf_err

    def _push_alerts(self, radar: dict[str, Any], cur: datetime) -> None:
        session = market_session_state("cn", cur)
        if not session["in_trading_window"]:
            return
        stamp = cur.strftime("%m-%d %H:%M:%S")
        for r in (radar or {}).get("directions", []):
            score = r.get("score", 0)
            if score < RADAR_ALERT_SCORE:
                continue
            key = r["series_key"]
            prev = self._last_alert_key.get(key)
            if prev is not None and abs(prev - score) < 5:
                continue
            self._last_alert_key[key] = score
            flow = r.get("net_flow_yi", 0.0)
            kind = "入" if flow >= 0 else "出"
            category = "行业ETF" if r.get("category") == "industry" else "宽基ETF"
            self._alerts.appendleft(
                {
                    "ts": stamp,
                    "text": f"{category} · {r['direction']} {r['signal']} · 异常度 {score} · 主力大单净流{kind} {abs(flow):.1f} 亿元",
                    "pos": flow >= 0,
                }
            )

    @staticmethod
    def _extract_by_source(doc: dict[str, Any] | None) -> dict[str, Any]:
        if not isinstance(doc, dict) or not doc:
            return {}
        raw = doc.get("by_source")
        if isinstance(raw, dict):
            return dict(raw)
        out: dict[str, Any] = {}
        if doc.get("indices"):
            out["indices"] = doc["indices"]
        if doc.get("two_market_yi") is not None:
            out["turnover"] = {
                "two_market_yi": doc.get("two_market_yi"),
                "projected_yi": doc.get("projected_yi"),
            }
        if doc.get("breadth"):
            out["breadth"] = doc["breadth"]
        if (doc.get("etf_radar") or {}).get("directions"):
            out["etf_radar"] = doc["etf_radar"]
        if (doc.get("industry") or {}).get("rows"):
            out["industry"] = doc["industry"]
        if doc.get("daily_history"):
            out["daily_history"] = doc["daily_history"]
        return out

    @staticmethod
    def _extract_by_source_as_of(doc: dict[str, Any] | None) -> dict[str, str]:
        if not isinstance(doc, dict) or not doc:
            return {}
        raw = doc.get("by_source_as_of")
        if isinstance(raw, dict):
            return {
                str(k): v.strip()
                for k, v in raw.items()
                if isinstance(v, str) and v.strip()
            }
        out: dict[str, str] = {}
        doc_sources = doc.get("sources")
        if isinstance(doc_sources, dict):
            for k, ent in doc_sources.items():
                if isinstance(ent, dict):
                    ts = ent.get("last_success_at") or (ent.get("as_of") if ent.get("ok") else None)
                    if isinstance(ts, str) and ts.strip():
                        out[str(k)] = ts.strip()
        top_as_of = doc.get("as_of") if isinstance(doc.get("as_of"), str) and doc.get("as_of").strip() else None
        if top_as_of:
            prev_sources = AShareCollector._extract_by_source(doc)
            for k in prev_sources:
                if k not in out and not (
                    isinstance(doc_sources, dict)
                    and isinstance(doc_sources.get(k), dict)
                    and not doc_sources[k].get("ok")
                    and not doc_sources[k].get("last_success_at")
                ):
                    out[k] = top_as_of
            if "etf_radar" in prev_sources:
                for sub_k in ("etf_vratio", "etf_official_shares"):
                    if sub_k not in out and not (
                        isinstance(doc_sources, dict)
                        and isinstance(doc_sources.get(sub_k), dict)
                        and not doc_sources[sub_k].get("ok")
                        and not doc_sources[sub_k].get("last_success_at")
                    ):
                        out[sub_k] = top_as_of
        return out

    def collect_snapshot(self, *, commit_status: bool = True) -> dict[str, Any]:
        """Collect all A-share intraday panels, computing unified SourceStatusStore evaluation."""
        cur = self._now().astimezone(CN_TZ)
        now_full = cur.strftime("%Y-%m-%d %H:%M:%S")
        session = market_session_state("cn", cur)
        prev = dict(self._last_good or {})
        prev_sources = self._extract_by_source(prev)
        prev_as_of = self._extract_by_source_as_of(prev)

        def _src_result(
            name: str,
            *,
            reason: str | None,
            label: str,
            used_fallback: bool = False,
        ) -> SourceStatus:
            if not reason:
                return make_source_result(
                    name, ok=True, stale=False, reason=None, as_of=now_full, label=label
                )
            fb_ts = prev_as_of.get(name) if used_fallback else None
            return SourceStatus(
                name=name,
                ok=False,
                stale=True,
                reason=reason,
                last_success_at=fb_ts,
                as_of=fb_ts,
                label=label,
            )

        def _call_safe(fn, fallback):
            try:
                return fn()
            except Exception as exc:
                return fallback(exc)

        with ThreadPoolExecutor(max_workers=5) as ex:
            f_idx = ex.submit(self.fetch_indices)
            f_brd = ex.submit(self.fetch_breadth)
            f_etf = ex.submit(self.build_etf_radar)
            f_ind = ex.submit(self.fetch_industry_flow)
            f_hist = ex.submit(self.fetch_daily_history)
            indices, by_code, idx_err = _call_safe(f_idx.result, lambda e: ([], {}, f"指数采集异常: {e}"))
            breadth, brd_err = _call_safe(f_brd.result, lambda e: (None, f"涨跌家数采集异常: {e}"))
            etf_radar, etf_err = _call_safe(f_etf.result, lambda e: ({}, f"ETF 雷达异常: {e}"))
            industry, ind_err = _call_safe(f_ind.result, lambda e: ({"rows": []}, f"申万行业采集异常: {e}"))
            daily_history, hist_err = _call_safe(f_hist.result, lambda e: ([], f"30日历史异常: {e}"))

        source_results = []
        required_sources = [
            "indices",
            "turnover",
            "breadth",
            "etf_radar",
            "etf_vratio",
            "etf_official_shares",
            "industry",
            "daily_history",
        ]
        if session.get("calendar_error"):
            required_sources.append("calendar")
            source_results.append(
                make_source_result(
                    "calendar",
                    ok=False,
                    stale=True,
                    reason=str(session["calendar_error"]),
                    as_of=now_full,
                    label="交易所日历",
                )
            )

        idx_fail_reason = idx_err or ("指数行情缺失" if not indices else None)
        idx_used_fb = bool((idx_fail_reason or not indices) and prev_sources.get("indices"))
        if idx_used_fb:
            indices = prev_sources["indices"]
        source_results.append(
            _src_result("indices", reason=idx_fail_reason, label="核心指数", used_fallback=idx_used_fb)
        )

        # Unified two-market turnover: SH Composite (s_sh000001) + SZ Composite (s_sz399106).
        sh = by_code.get("s_sh000001", {})
        sz_comp = by_code.get("s_sz399106", {})
        prev_turnover = prev_sources.get("turnover") if isinstance(prev_sources.get("turnover"), dict) else {}
        if sh.get("amount_wan") is not None and sz_comp.get("amount_wan") is not None:
            two_market_yi = round((sh["amount_wan"] + sz_comp["amount_wan"]) / 10000.0, 0)
            turn_reason = None
            turn_used_fb = False
        else:
            two_market_yi = prev_turnover.get("two_market_yi")
            turn_reason = idx_err or "上证综指或深证综指成交额缺失，沿用上次有效值"
            turn_used_fb = two_market_yi is not None
        source_results.append(
            _src_result("turnover", reason=turn_reason, label="两市成交额", used_fallback=turn_used_fb)
        )

        brd_reason = brd_err or ("涨跌家数缺失" if breadth is None else None)
        brd_used_fb = bool((brd_reason or breadth is None) and prev_sources.get("breadth"))
        if brd_used_fb:
            breadth = prev_sources["breadth"]
        source_results.append(
            _src_result("breadth", reason=brd_reason, label="三市涨跌家数", used_fallback=brd_used_fb)
        )

        etf_reason = etf_err or ("ETF 扫描失败" if not (etf_radar or {}).get("directions") else None)
        etf_fallback = bool(etf_err) or not (etf_radar or {}).get("directions")
        etf_used_fb = bool(etf_fallback and prev_sources.get("etf_radar"))
        if etf_used_fb:
            etf_radar = prev_sources["etf_radar"]
        source_results.append(
            _src_result("etf_radar", reason=etf_reason, label="场内ETF扫描", used_fallback=etf_used_fb)
        )

        if etf_fallback:
            vr_reason = "ETF 扫描失败"
            off_reason = "ETF 扫描失败"
        else:
            sub_errors = etf_radar.get("sub_errors") if isinstance(etf_radar, dict) else None
            vr_reason = (sub_errors or {}).get("etf_vratio") if isinstance(sub_errors, dict) else None
            off_reason = (sub_errors or {}).get("etf_official_shares") if isinstance(sub_errors, dict) else None
        source_results.append(
            _src_result("etf_vratio", reason=vr_reason, label="ETF量比", used_fallback=etf_used_fb)
        )
        source_results.append(
            _src_result("etf_official_shares", reason=off_reason, label="交易所官方份额", used_fallback=etf_used_fb)
        )

        mapping_missing = ind_err == "申万三级行业映射文件不可用"
        ind_reason = ind_err or ("申万三级行业资金缺失" if not (industry or {}).get("rows") else None)
        ind_used_fb = bool(not mapping_missing and not (industry or {}).get("rows") and prev_sources.get("industry"))
        if ind_used_fb:
            industry = prev_sources["industry"]
        source_results.append(
            _src_result("industry", reason=ind_reason, label="申万三级行业资金", used_fallback=ind_used_fb)
        )

        hist_reason = hist_err or ("30日历史行情缺失" if not daily_history else None)
        hist_used_fb = bool(not daily_history and prev_sources.get("daily_history"))
        if hist_used_fb:
            daily_history = prev_sources["daily_history"]
        source_results.append(
            _src_result("daily_history", reason=hist_reason, label="30日历史行情", used_fallback=hist_used_fb)
        )

        # Only record minute bar into SQLite when fresh values were actually fetched.
        if not idx_err and not brd_err:
            self.record_market_sample(two_market_yi, breadth)
        if not etf_err:
            self._push_alerts(etf_radar, cur)

        elapsed, total_min, frac = trading_progress(cur)
        if not turn_reason and two_market_yi is not None:
            projected_yi = round(two_market_yi / frac, 0) if frac > 0.02 else two_market_yi
        else:
            projected_yi = prev_turnover.get("projected_yi")

        # Single source of truth for per-source & board last_success_at: SourceStatusStore
        status_doc = (
            self._status_store.update_sources(
                source_results,
                required=required_sources,
                now_str=now_full,
            )
            if commit_status
            else self._status_store.preview_sources(
                source_results,
                required=required_sources,
                now_str=now_full,
            )
        )
        overall = status_doc["overall"]
        is_stale = bool(overall["stale"])
        publish_ok = all(
            bool((status_doc["sources"].get(k) or {}).get("ok"))
            and (not bool((status_doc["sources"].get(k) or {}).get("stale")))
            for k in ASHARE_REQUIRED_PUBLISH_SOURCES
        )

        target_trade_date = (
            session["trade_date"]
            if session.get("calendar_error")
            else resolve_market_trade_date("cn", now=cur).isoformat()
        )
        snapshot = {
            "as_of": now_full,
            "as_of_iso": cur.isoformat(timespec="seconds"),
            "tz": "北京时间",
            "trade_date": target_trade_date,
            "is_trading_day": session["is_trading_day"],
            "windows": session.get("windows") or [],
            "trading": session["in_trading_window"],
            "market_status": session["status"],
            "market_status_label": session["label"],
            "using_default_schedule": session.get("using_default_schedule", False),
            "session_note": session.get("session_note"),
            "stale": is_stale,
            "stale_sources": overall["stale_sources"],
            "stale_reason": overall["reason"],
            "last_success_at": overall["last_success_at"],
            "sources": status_doc["sources"],
            "overall": overall,
            "publish_ok": publish_ok,
            "_pending_source_results": [r.to_dict() for r in source_results],
            "_required_sources": required_sources,
            "turnover_basis": "上证综指（000001.SH）＋ 深证综指（399106.SZ）两市全口径",
            "indices": indices,
            "breadth": breadth,
            "breadth_series": self.breadth_series(),
            "daily_history": daily_history,
            "etf_radar": etf_radar,
            "industry": industry,
            "two_market_yi": two_market_yi,
            "projected_yi": projected_yi,
            "progress": {"elapsed": elapsed, "total": total_min, "pct": round(frac * 100)},
            "volume_series": self.volume_series(),
            "alerts": list(self._alerts)[:15],
        }
        by_source = dict(prev_sources)
        by_source_as_of = dict(prev_as_of)
        fresh_updates: dict[str, Any] = {}
        if not idx_fail_reason and indices:
            by_source["indices"] = indices
            by_source_as_of["indices"] = now_full
            fresh_updates["indices"] = indices
        if not turn_reason and two_market_yi is not None:
            by_source["turnover"] = {
                "two_market_yi": two_market_yi,
                "projected_yi": projected_yi,
            }
            by_source_as_of["turnover"] = now_full
            fresh_updates["two_market_yi"] = two_market_yi
            fresh_updates["projected_yi"] = projected_yi
        if not brd_reason and breadth is not None:
            by_source["breadth"] = breadth
            by_source_as_of["breadth"] = now_full
            fresh_updates["breadth"] = breadth
        if not etf_reason and (etf_radar or {}).get("directions"):
            by_source["etf_radar"] = etf_radar
            by_source_as_of["etf_radar"] = now_full
            fresh_updates["etf_radar"] = etf_radar
        if not vr_reason:
            by_source_as_of["etf_vratio"] = now_full
        if not off_reason:
            by_source_as_of["etf_official_shares"] = now_full
        if not ind_reason and (industry or {}).get("rows"):
            by_source["industry"] = industry
            by_source_as_of["industry"] = now_full
            fresh_updates["industry"] = industry
        if not hist_reason and daily_history:
            by_source["daily_history"] = daily_history
            by_source_as_of["daily_history"] = now_full
            fresh_updates["daily_history"] = daily_history

        if not is_stale or not prev:
            saved = dict(snapshot)
            saved["by_source"] = by_source
            saved["by_source_as_of"] = by_source_as_of
            self._last_good = saved
            atomic_write_json(self.snapshot_cache_path, saved)
        elif fresh_updates:
            saved = dict(prev)
            saved.update(fresh_updates)
            saved["by_source"] = by_source
            saved["by_source_as_of"] = by_source_as_of
            self._last_good = saved
            atomic_write_json(self.snapshot_cache_path, saved)
        return snapshot
