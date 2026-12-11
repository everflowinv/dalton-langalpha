#!/usr/bin/env python3
"""Deterministic CLI for `dalton-ai-chain-daily` (plan, ingest, render, check)."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

SKILL_ROOT = Path(__file__).resolve().parents[1]
ET_TZ = ZoneInfo("America/New_York")
SCHEDULED_TIME_ET = time(8, 50)
EVENTS_REL = Path("state/ai-chain/events.jsonl")
HEALTH_REL = Path("state/ai-chain/source_health.json")
EARNINGS_REL = Path("state/ai-chain/upcoming_earnings.json")
REPORTS_DIR_REL = Path("reports/ai-chain")

VALID_SEVERITIES = ("high", "medium", "low")
PRIORITY_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
SEVERITY_ZH = {"high": "高优先级", "medium": "中优先级", "low": "低优先级（记账）"}
EXPECTED_SOURCES = ("sec", "research_all", "x", "web_news", "price")
SOURCE_ZH = {
    "sec": "美股公告（dalton_sec）",
    "research_all": "内部研报与纪要（dalton_research_all）",
    "x": "X 动态（x-timeline / x_search）",
    "web_news": "公开新闻（WebSearch）",
    "price": "行情异动与财报日历",
}
PRICE_ANOMALY_GATE: dict[str, Any] = {
    "lookback_trading_days": 90, "history_period": "6mo",
    "abs_1d_pct": 4.0, "abs_zscore_90d": 3.0, "abs_1d_pct_override": 10.0,
    "cooldown_trading_days": 5, "severity": "low",
}
STALE_ZERO_DAYS_THRESHOLD = 3

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*(?:\n|$)", re.DOTALL)
_REPORT_PROFILES_RE = re.compile(r"""^["']?report_profiles["']?:\s*\[([^\]]*)\]""", re.MULTILINE)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]*)\)")
_FORBIDDEN_PATTERNS = (
    ("feishu_chat_id", re.compile(r"(?<![A-Za-z0-9_])oc_[0-9a-f]{10,}", re.IGNORECASE)),
    ("feishu_user_id", re.compile(r"(?<![A-Za-z0-9_])ou_[0-9a-f]{10,}", re.IGNORECASE)),
    ("discord_target", re.compile(r"discord:(?:channel|user):[0-9]{15,}", re.IGNORECASE)),
    ("local_home_path", re.compile(r"/Users/[A-Za-z0-9._-]+/")),
)
_PLACEHOLDER_HOSTS = frozenset({"example.com", "example.org", "example.net", "localhost", "127.0.0.1"})
_WEEKDAY_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_TRADING_DAY_FN: Any = None


class CliError(Exception):
    def __init__(self, message: str, *, code: str = "error") -> None:
        super().__init__(message)
        self.code = code


def _s(mapping: dict[str, Any], key: str, default: str = "") -> str:
    return str(mapping.get(key) or default).strip()


def _read_report_profile() -> str:
    skill_md = SKILL_ROOT / "SKILL.md"
    m = _FRONTMATTER_RE.match(skill_md.read_text(encoding="utf-8")) if skill_md.is_file() else None
    p = _REPORT_PROFILES_RE.search(m.group(1)) if m else None
    profiles = [x.strip().strip("\"'") for x in p.group(1).split(",") if x.strip()] if p else []
    if not profiles:
        raise CliError("report_profiles missing from SKILL.md frontmatter.", code="missing_report_profile")
    return profiles[0]

def _resolve_workspace(raw: str | None) -> Path:
    if not raw or not raw.strip():
        raise CliError("Missing required --workspace-dir.", code="missing_workspace_dir")
    ws = Path(raw).expanduser().resolve()
    if ws.exists() and not ws.is_dir():
        raise CliError(f"Workspace path is not a directory: {ws}", code="invalid_workspace_dir")
    return ws

def _resolve_in_workspace(workspace: Path, raw: str | Path) -> Path:
    cand = Path(raw)
    resolved = cand.resolve() if cand.is_absolute() else (workspace / cand).resolve()
    if not resolved.is_relative_to(workspace):
        raise CliError(f"Path escapes workspace boundary: {raw}", code="path_escape")
    return resolved


def _parse_date(raw: str) -> date:
    text = raw.strip()
    try:
        if not _DATE_RE.match(text):
            raise ValueError
        return date.fromisoformat(text)
    except ValueError as exc:
        raise CliError(f"Invalid YYYY-MM-DD date: {raw!r}", code="invalid_date") from exc


def _parse_iso_dt(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        return dt.replace(tzinfo=ET_TZ) if dt.tzinfo is None else dt.astimezone(ET_TZ)
    except ValueError:
        return None


def _window_bounds(report_day: date) -> tuple[datetime, datetime, int]:
    lookback = 3 if report_day.weekday() == 0 else 1
    end_dt = datetime.combine(report_day, SCHEDULED_TIME_ET, tzinfo=ET_TZ)
    return datetime.combine(report_day - timedelta(days=lookback), SCHEDULED_TIME_ET, tzinfo=ET_TZ), end_dt, lookback


def _load_universe_and_index() -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    upath = SKILL_ROOT / "references" / "universe.json"
    if not upath.is_file():
        raise CliError(f"Universe file not found: {upath}", code="missing_universe")
    universe = json.loads(upath.read_text(encoding="utf-8"))
    index: dict[str, dict[str, Any]] = {}
    for sec in universe.get("sectors", []):
        sector, sector_zh = _s(sec, "sector"), _s(sec, "label_zh") or _s(sec, "sector")
        for item in sec.get("companies", []):
            rec = {"company_id": _s(item, "company_id"), "ticker": _s(item, "ticker"), "name": _s(item, "name"), "cn_name": _s(item, "cn_name"), "sector": sector, "sector_zh": sector_zh, "priority": _s(item, "priority", "P3")}
            if rec["company_id"]:
                index[rec["company_id"].upper()] = rec
            if rec["ticker"]:
                index.setdefault(rec["ticker"].upper(), rec)
    return universe, index

def _get_trading_day_fn():
    global _TRADING_DAY_FN
    if _TRADING_DAY_FN is not None:
        return _TRADING_DAY_FN
    for parent in Path(__file__).resolve().parents:
        if (parent / "src" / "dalton" / "market_calendar.py").is_file() and str(parent) not in sys.path:
            sys.path.insert(0, str(parent))
            break
    try:
        from src.dalton.market_calendar import is_market_trading_day
        _TRADING_DAY_FN = is_market_trading_day
        return _TRADING_DAY_FN
    except Exception:
        sibling = SKILL_ROOT.parent / "dalton-earnings-calendar" / "scripts" / "trading_days.py"
        spec = importlib.util.spec_from_file_location("_ai_chain_trading_days", sibling) if sibling.is_file() else None
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            def _fallback(m: str, d: date) -> bool:
                return bool(mod.is_trading_day_stdlib(d, {"us": "XNYS", "hk": "XHKG", "cn": "XSHG"}.get(m, "XNYS")))
            _TRADING_DAY_FN = _fallback
            return _TRADING_DAY_FN
        raise CliError("Shared trading-day calendar unavailable.", code="missing_calendar")


def _trading_days_between(start_day: date, end_day: date, market: str | None, *, inclusive_end: bool = True) -> int:
    if end_day <= start_day:
        return 0
    span = (end_day - start_day).days
    end_offset = span + (1 if inclusive_end else 0)
    if market is None:
        return sum(1 for i in range(1, end_offset) if (start_day + timedelta(days=i)).weekday() < 5)
    fn = _get_trading_day_fn()
    return sum(1 for i in range(1, end_offset) if fn(market, start_day + timedelta(days=i)))


def _is_valid_http_url(raw: str) -> tuple[bool, str | None]:
    url = raw.strip()
    if not url or any(ch.isspace() for ch in url) or "TODO" in url.upper() or "TBD" in url.upper():
        return False, f"invalid or placeholder URL: {url!r}"
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() not in ("http", "https"):
        return False, f"non-http(s) URL scheme: {url!r}"
    if not host or "." not in host or host in _PLACEHOLDER_HOSTS:
        return False, f"invalid or placeholder host in URL: {url!r}"
    return True, None


def _check_text_safety(text: str, label: str, errors: list[str]) -> int:
    errors.extend(f"{label} matched forbidden pattern: {n}" for n, pat in _FORBIDDEN_PATTERNS if pat.search(text))
    matches = list(_MD_LINK_RE.finditer(text))
    for match in matches:
        ok, reason = _is_valid_http_url(match.group(2))
        if not ok:
            errors.append(f"{label} invalid link [{match.group(1)}]: {reason}")
    return len(matches)


def _read_json(workspace: Path, rel: Path) -> dict[str, Any]:
    path = _resolve_in_workspace(workspace, rel)
    data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    return data if isinstance(data, dict) else {}


def _write_json(workspace: Path, rel: Path, payload: dict[str, Any]) -> None:
    path = _resolve_in_workspace(workspace, rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _read_ledger(workspace: Path) -> list[dict[str, Any]]:
    path = _resolve_in_workspace(workspace, EVENTS_REL)
    if not path.is_file():
        return []
    return [obj for line in path.read_text(encoding="utf-8").splitlines() if line.strip() and isinstance((obj := json.loads(line)), dict)]


def _compute_stale_sources(health: dict[str, dict[str, Any]], *, as_of_date: str) -> list[dict[str, Any]]:
    stale: list[dict[str, Any]] = []
    for source in sorted(health):
        day_map = health.get(source)
        if not isinstance(day_map, dict):
            continue
        streak, streak_start, prev_day = 0, as_of_date, None
        for d_str in reversed(sorted(d for d in day_map if _DATE_RE.match(d) and d <= as_of_date)):
            entry = day_map.get(d_str)
            if not isinstance(entry, dict) or _s(entry, "status").lower() in ("disabled", "skipped") or type(entry.get("scanned")) is not int or entry["scanned"] != 0:
                break
            cur_day = date.fromisoformat(d_str)
            if prev_day is not None and _trading_days_between(cur_day, prev_day, "us", inclusive_end=False) > 0:
                break
            streak, streak_start, prev_day = streak + 1, d_str, cur_day
        if streak >= STALE_ZERO_DAYS_THRESHOLD:
            stale.append({"source": source, "label_zh": SOURCE_ZH.get(source, source), "consecutive_zero_days": streak, "since": streak_start, "reason": f"连续 {streak} 个运行交易日扫描 0 条原始记录（自 {streak_start} 起）"})
    return stale


def cmd_plan(args: argparse.Namespace) -> dict[str, Any]:
    workspace = _resolve_workspace(args.workspace_dir)
    profile = _read_report_profile()
    universe, u_index = _load_universe_and_index()

    report_day = _parse_date(args.date) if args.date else datetime.now(ET_TZ).date()
    start_dt, end_dt, lookback = _window_bounds(report_day)
    report_date, start_date = report_day.isoformat(), start_dt.date().isoformat()
    start_utc = start_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_utc = end_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    window_note = f"覆盖上周五 08:50 至本日 08:50（美东 {start_date} 至 {report_date}）" if lookback == 3 else f"覆盖过去 24 小时（美东 {start_date} 08:50 至 {report_date} 08:50）"

    hsc_tickers = [u_index[cid.upper()]["ticker"] for cid in universe.get("hyperscaler_capex_watch", []) if cid.upper() in u_index]
    all_comps = [c for sec in universe.get("sectors", []) for c in sec.get("companies", [])]
    priority_counts = {p: sum(1 for c in all_comps if c.get("priority") == p) for p in ("P0", "P1", "P2", "P3")}
    p0_p1 = sorted((c for c in all_comps if c.get("priority") in ("P0", "P1")), key=lambda c: (PRIORITY_ORDER[c["priority"]], c["company_id"]))
    sec_tickers = list(dict.fromkeys([*hsc_tickers, *(c["ticker"] for c in p0_p1 if str(c["company_id"]).endswith("-US"))]))
    price_tickers = list(dict.fromkeys([*hsc_tickers, *(c["ticker"] for c in p0_p1)]))
    us_p0 = list(dict.fromkeys(c["ticker"] for c in p0_p1 if c["priority"] == "P0" and str(c["company_id"]).endswith("-US") and c["ticker"] not in hsc_tickers))

    return {
        "ok": True, "command": "plan", "workspace_dir": str(workspace), "report_profile": profile, "report_run_id": f"{profile}-{report_date}",
        "window": {"tz": "America/New_York", "report_date": report_date, "weekday": _WEEKDAY_ZH[report_day.weekday()], "lookback_days": lookback, "start_date": start_date, "end_date": report_date, "start_iso": start_dt.isoformat(), "end_iso": end_dt.isoformat(), "start_time_utc": start_utc, "end_time_utc": end_utc, "window_note": window_note},
        "paths": {"events_ledger": str(EVENTS_REL), "source_health": str(HEALTH_REL), "upcoming_earnings": str(EARNINGS_REL), "input_bundle": f"state/ai-chain/runs/{report_date}-input.json", "report_md": str(REPORTS_DIR_REL / f"{report_date}.md"), "highlights_md": str(REPORTS_DIR_REL / f"{report_date}-highlights.md")},
        "queries": {
            "sec": {"plugin": "dalton_sec", "tool": "dalton_sec.list_filings", "forms": "8-K,6-K,10-Q,10-K,20-F", "limit": 10, "start_date": start_date, "end_date": report_date, "tickers": sec_tickers},
            "research_all": {"plugin": "dalton_research_all", "tool": "dalton_research_all.search", "read_tool": "dalton_research_all.read", "start": start_date, "end": report_date, "limit": 20, "queries": ["AI supply chain CoWoS HBM4 packaging capacity", "hyperscaler AI capex data center buildout GPU allocation", "AI optical transceiver 1.6T CPO switch networking", "AI server PCB substrate ABF power cooling", "semicap WFE EUV lithography foundry expansion"]},
            "x": {
                "primary": {
                    "since": start_date,
                    # X search `until:` is exclusive of that UTC calendar day; `ingest` filters exact `window` bounds when `published_at` is present.
                    "until": (report_day + timedelta(days=1)).isoformat(),
                    "count": 50,
                },
                "supplement": {"tool": "x_search", "from_date": start_date, "to_date": report_date},
                "queries": ["(CoWoS OR HBM3e OR HBM4 OR GB200 OR GB300 OR Rubin) (capacity OR yield OR delay OR order)", f"({' OR '.join(us_p0[:10])}) (capex OR supply OR guidance OR shipment)", f"({' OR '.join(hsc_tickers)}) AI capex data center MW"],
            },
            "web_news": {"tool": "WebSearch", "search_type": "news", "start_date": start_date, "end_date": report_date, "queries": ["AI supply chain semiconductor CoWoS HBM capacity expansion OR cut", "hyperscaler AI data center capex power cooling announcement", f"{' '.join(us_p0[:6])} AI chip supply guidance", "AI optical transceiver 1.6T PCB substrate server ODM order"]},
            "price": {"tool": "yf_price.get_multiple_stocks_history", "history_period": PRICE_ANOMALY_GATE["history_period"], "history_start_date": (report_day - timedelta(days=150)).isoformat(), "end_date": report_date, "tickers": price_tickers, "earnings_calendar": {"tool": "yf_market.get_earnings_calendar", "start": report_date, "end": (report_day + timedelta(days=7)).isoformat()}, "anomaly_gate": dict(PRICE_ANOMALY_GATE)},
        },
        "universe_summary": {"total_companies": int(universe.get("total_companies", len(all_comps))), "sector_count": len(universe.get("sectors", [])), "priority_counts": priority_counts, "sec_ticker_count": len(sec_tickers), "price_ticker_count": len(price_tickers)},
    }


def _validate_ingest_payload(raw_events: list[dict[str, Any]], raw_earnings: list[dict[str, Any]], u_index: dict[str, dict[str, Any]]) -> tuple[list[str], list[dict[str, Any]]]:
    errors: list[str] = []
    for idx, raw in enumerate(raw_events):
        src, sid, title = _s(raw, "source").lower(), _s(raw, "source_id"), _s(raw, "title")
        if not (src and sid and title):
            errors.append(f"events[{idx}] missing required source, source_id, or title")
            continue
        if (url := _s(raw, "url")):
            ok, reason = _is_valid_http_url(url)
            if not ok:
                errors.append(f"events[{idx}].url: {reason}")
        for field in ("title", "summary", "quantified_delta", "impact", "company_name", "cn_name", "ticker", "company_id", "sector", "sector_zh", "priority", "source", "source_id"):
            if raw.get(field):
                _check_text_safety(str(raw[field]), f"events[{idx}].{field}", errors)
        if (pub_raw := _s(raw, "published_at")) and _parse_iso_dt(pub_raw) is None:
            errors.append(f"events[{idx}].published_at invalid ISO timestamp: {pub_raw!r}")
        if src == "price" or _s(raw, "kind", src).lower() == "price_move":
            tday = _s(raw, "trading_date") or _s(raw, "event_date")
            if not _DATE_RE.match(tday):
                errors.append(f"events[{idx}] price_move requires trading_date/event_date YYYY-MM-DD")
            elif tday not in sid:
                errors.append(f"events[{idx}] price_move source_id {sid!r} must include trading_date {tday!r}")

    cleaned_earnings: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_earnings):
        edate, cid_raw, tick_raw = _s(item, "earnings_date") or _s(item, "date"), _s(item, "company_id"), _s(item, "ticker")
        if not (cid_raw or tick_raw) or not _DATE_RE.match(edate):
            errors.append(f"upcoming_earnings[{idx}] requires company_id/ticker and YYYY-MM-DD date")
            continue
        for field in ("company_id", "ticker", "cn_name", "name", "session"):
            if item.get(field):
                _check_text_safety(str(item[field]), f"upcoming_earnings[{idx}].{field}", errors)
        m = u_index.get(cid_raw.upper()) or u_index.get(tick_raw.upper())
        cleaned_earnings.append({
            "company_id": m["company_id"] if m else (cid_raw or tick_raw), "ticker": m["ticker"] if m else (tick_raw or cid_raw),
            "cn_name": m["cn_name"] if m else _s(item, "cn_name"), "name": m["name"] if m else _s(item, "name"),
            "priority": m["priority"] if m else "P3", "earnings_date": edate, "session": _s(item, "session"),
        })
    return errors, cleaned_earnings


def cmd_ingest(args: argparse.Namespace) -> dict[str, Any]:
    workspace = _resolve_workspace(args.workspace_dir)
    input_path = _resolve_in_workspace(workspace, args.input)
    if not input_path.is_file():
        raise CliError(f"Input file not found: {input_path}", code="missing_input")
    try:
        payload = json.loads(input_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CliError(f"Invalid JSON input: {exc}", code="invalid_input") from exc
    raw_events = payload.get("events") if isinstance(payload, dict) else None
    raw_earnings = payload.get("upcoming_earnings") if isinstance(payload, dict) else None
    source_status = payload.get("source_status") if isinstance(payload, dict) else None
    if not isinstance(payload, dict) or (raw_events is not None and (not isinstance(raw_events, list) or not all(isinstance(e, dict) for e in raw_events))):
        raise CliError("Input JSON must be an object with 'events' list.", code="invalid_input")
    if raw_earnings is not None and (not isinstance(raw_earnings, list) or not all(isinstance(e, dict) for e in raw_earnings)):
        raise CliError("'upcoming_earnings' must be a list of objects.", code="invalid_input")
    if source_status is not None and not isinstance(source_status, dict):
        raise CliError("'source_status' must be an object.", code="invalid_input")
    raw_events = raw_events or []

    report_date = args.date or _s(payload, "report_date") or datetime.now(ET_TZ).date().isoformat()
    start_dt, end_dt, _ = _window_bounds(_parse_date(report_date))
    _, u_index = _load_universe_and_index()
    errors, cleaned_earnings = _validate_ingest_payload(raw_events, raw_earnings or [], u_index)
    # Gap reasons in source_status also reach the report body, so check them before anything is written.
    stack: list[tuple[str, Any]] = [("source_status", source_status or {})]
    while stack:
        path, node = stack.pop()
        if isinstance(node, dict):
            stack.extend((f"{path}.{k}", v) for k, v in node.items())
        elif isinstance(node, list):
            stack.extend((f"{path}[{i}]", v) for i, v in enumerate(node))
        elif isinstance(node, str) and node:
            _check_text_safety(node, path, errors)
    if errors:
        return {"ok": False, "command": "ingest", "code": "validation_failed", "report_date": report_date, "ingested": 0, "errors": errors}

    ledger_path, existing = _resolve_in_workspace(workspace, EVENTS_REL), _read_ledger(workspace)
    seen_keys = {_s(r, "dedupe_key") for r in existing if r.get("dedupe_key")}
    latest_price_day: dict[str, date] = {}
    for rec in existing:
        if (rec.get("source") == "price" or rec.get("kind") == "price_move") and (cid := _s(rec, "company_id").upper()) and _DATE_RE.match(ed := _s(rec, "event_date")):
            if cid not in latest_price_day or date.fromisoformat(ed) > latest_price_day[cid]:
                latest_price_day[cid] = date.fromisoformat(ed)
    ingested = []
    dups = cooldown_skipped = oow_skipped = forced_low = downgraded = 0
    by_sev = {"high": 0, "medium": 0, "low": 0}
    now_iso, cooldown_days = datetime.now(ET_TZ).isoformat(), int(PRICE_ANOMALY_GATE["cooldown_trading_days"])

    for raw in raw_events:
        source, source_id = _s(raw, "source").lower(), _s(raw, "source_id")
        dk = f"{source}::{source_id}"
        if dk in seen_keys:
            dups += 1
            continue
        pub_dt = _parse_iso_dt(_s(raw, "published_at"))
        if pub_dt is not None and not (start_dt <= pub_dt <= end_dt):
            oow_skipped += 1
            continue

        kind, cid_raw, tick_raw = _s(raw, "kind", source).lower(), _s(raw, "company_id"), _s(raw, "ticker")
        m = u_index.get(cid_raw.upper()) or u_index.get(tick_raw.upper())
        company_id, ticker = (m["company_id"], m["ticker"]) if m else (cid_raw or tick_raw, tick_raw or cid_raw)
        is_price = source == "price" or kind == "price_move"

        if is_price:
            tday_str = _s(raw, "trading_date") or _s(raw, "event_date")
            tday, prev = date.fromisoformat(tday_str), latest_price_day.get(company_id.upper())
            upper_cid = company_id.upper()
            mkt = "cn" if upper_cid.endswith("-CH") else ("hk" if upper_cid.endswith("-HK") else ("us" if (upper_cid.endswith("-US") or "-" not in upper_cid) else None))
            if prev is not None and (tday <= prev or _trading_days_between(prev, tday, mkt) < cooldown_days):
                cooldown_skipped += 1
                continue
            latest_price_day[company_id.upper()], event_date = tday, tday_str
        else:
            ev_d = _s(raw, "event_date", report_date)
            event_date = ev_d if _DATE_RE.match(ev_d) else report_date

        seen_keys.add(dk)
        req_sev = _s(raw, "severity", "low").lower()
        req_sev = req_sev if req_sev in VALID_SEVERITIES else "low"
        qdelta = _s(raw, "quantified_delta")
        if is_price:
            forced_low += int(req_sev != "low")
            severity, sev_note = "low", "price_move_ledger_only"
        elif req_sev in ("high", "medium") and not qdelta:
            downgraded += 1
            severity, sev_note = "low", "downgraded_missing_quantified_delta"
        else:
            severity, sev_note = req_sev, None

        rec: dict[str, Any] = {
            "id": hashlib.sha256(dk.encode("utf-8")).hexdigest()[:16], "dedupe_key": dk, "report_date": report_date, "event_date": event_date,
            "ingested_at": now_iso, "source": source, "source_id": source_id, "kind": kind, "severity": severity, "company_id": company_id, "ticker": ticker,
            "company_name": _s(raw, "company_name") or (m["name"] if m else ""), "cn_name": _s(raw, "cn_name") or (m["cn_name"] if m else ""),
            "sector": _s(raw, "sector") or (m["sector"] if m else ""), "sector_zh": _s(raw, "sector_zh") or (m["sector_zh"] if m else ""),
            "priority": _s(raw, "priority") or (m["priority"] if m else "P3"), "title": _s(raw, "title"), "summary": _s(raw, "summary"),
            "quantified_delta": qdelta, "impact": _s(raw, "impact"), "url": _s(raw, "url"),
        }
        if sev_note:
            rec["severity_note"] = sev_note
        ingested.append(rec)
        by_sev[severity] += 1

    if ingested:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in ingested)

    health = _read_json(workspace, HEALTH_REL)
    if source_status:
        for src_name, info in source_status.items():
            if (src_key := str(src_name).strip().lower()) and isinstance(info, dict):
                entry: dict[str, Any] = {"ok": bool(info.get("ok", True)), "status": _s(info, "status") or ("ok" if info.get("ok", True) else "error"), "scanned": info.get("scanned"), "reason": _s(info, "reason")}
                if isinstance(info.get("failed_subsources"), list) and info["failed_subsources"]:
                    entry["failed_subsources"] = info["failed_subsources"]
                health.setdefault(src_key, {})[report_date] = entry
        _write_json(workspace, HEALTH_REL, health)
    if raw_earnings is not None:
        store = _read_json(workspace, EARNINGS_REL)
        store[report_date] = cleaned_earnings
        _write_json(workspace, EARNINGS_REL, store)

    return {
        "ok": True, "command": "ingest", "report_date": report_date, "ledger_path": str(EVENTS_REL),
        "received": len(raw_events), "ingested": len(ingested), "duplicates_skipped": dups,
        "cooldown_skipped": cooldown_skipped, "out_of_window_skipped": oow_skipped,
        "forced_low_price": forced_low, "downgraded_unquantified": downgraded, "by_severity": by_sev,
        "upcoming_earnings_saved": len(cleaned_earnings), "stale_sources": _compute_stale_sources(health, as_of_date=report_date),
    }


def _format_company(ev: dict[str, Any]) -> str:
    display = _s(ev, "cn_name") or _s(ev, "company_name") or _s(ev, "ticker") or _s(ev, "company_id") or "行业"
    ticker = _s(ev, "ticker") or _s(ev, "company_id")
    return f"{display}（{ticker}）" if ticker and ticker not in display else display


def _format_source_ref(ev: dict[str, Any]) -> str:
    label = SOURCE_ZH.get(_s(ev, "source"), _s(ev, "source"))
    sid, url = _s(ev, "source_id"), _s(ev, "url")
    return f"[{label}]({url})（{sid}）" if url else f"{label}（{sid}）"


def _collect_data_gaps(health: dict[str, dict[str, Any]], report_date: str, stale: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    day_status: dict[str, dict[str, Any]] = {}
    gaps: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for src in list(EXPECTED_SOURCES) + [s for s in sorted(health) if s not in EXPECTED_SOURCES]:
        entry = (health.get(src) or {}).get(report_date)
        if not isinstance(entry, dict):
            continue
        day_status[src] = entry
        status, subs = _s(entry, "status").lower(), entry.get("failed_subsources")
        pairs = (
            [(f"{SOURCE_ZH.get(src, src)} / {_s(sub, 'source', src)}", _s(sub, "source", src), _s(sub, "reason", "子来源异常")) for sub in subs if isinstance(sub, dict)]
            if status == "partial" and isinstance(subs, list) and subs
            else ([(SOURCE_ZH.get(src, src), src, _s(entry, "reason") or status or "取数异常")] if not entry.get("ok", True) or status in ("error", "disabled", "partial") else [])
        )
        for item, source, reason in pairs:
            if (source, reason) not in seen:
                seen.add((source, reason))
                gaps.append({"item": item, "source": source, "reason": reason})
    for s in stale:
        if (s["source"], s["reason"]) not in seen:
            seen.add((s["source"], s["reason"]))
            gaps.append({"item": s["label_zh"], "source": s["source"], "reason": s["reason"]})
    return day_status, gaps


def cmd_render(args: argparse.Namespace) -> dict[str, Any]:
    workspace = _resolve_workspace(args.workspace_dir)
    profile = _read_report_profile()
    report_date = args.date or datetime.now(ET_TZ).date().isoformat()
    _parse_date(report_date)

    sev_rank = {"high": 0, "medium": 1, "low": 2}
    day_records = sorted(
        (r for r in _read_ledger(workspace) if (_s(r, "report_date") or _s(r, "event_date")) == report_date),
        key=lambda e: (sev_rank.get(_s(e, "severity"), 3), PRIORITY_ORDER.get(_s(e, "priority"), 9), _s(e, "company_id")),
    )
    high = [e for e in day_records if e.get("severity") == "high"]
    medium = [e for e in day_records if e.get("severity") == "medium"]
    low = [e for e in day_records if e.get("severity") == "low"]
    price_moves = [e for e in low if e.get("source") == "price" or e.get("kind") == "price_move"]
    other_low = [e for e in low if e not in price_moves]
    material_events, is_quiet = high + medium, not (high or medium)

    health = _read_json(workspace, HEALTH_REL)
    stale = _compute_stale_sources(health, as_of_date=report_date)
    day_status, data_gaps = _collect_data_gaps(health, report_date, stale)
    raw_earn = _read_json(workspace, EARNINGS_REL).get(report_date)
    upcoming = sorted(raw_earn if isinstance(raw_earn, list) else [], key=lambda x: (_s(x, "earnings_date"), PRIORITY_ORDER.get(_s(x, "priority"), 9)))
    earnings_lines = [
        f"- {i['earnings_date']}：{i.get('cn_name') or i.get('name') or i.get('ticker')}（{i.get('ticker') or i.get('company_id')}）"
        + (f"（{i['session']}）" if i.get("session") else "")
        for i in upcoming
    ]

    md: list[str] = [f"# AI 产业链日报｜{report_date}", ""]
    if data_gaps:
        md += ["## 数据源异常", "", *(f"- 🟡 **{g['source']}**：{g['reason']}" for g in data_gaps), ""]
    verdict = "- 判定结果：平静日（无重要事件，提交 material=no）" if is_quiet else f"- 判定结果：有重要事件（重要事件 {len(material_events)} 条）"
    md += [
        "## 运行汇总", "", f"- 报告日期（美东）：{report_date}", verdict,
        f"- 入账统计：合计 {len(day_records)} 条（高优先级 {len(high)} 条，中优先级 {len(medium)} 条，低优先级记账 {len(low)} 条，其中价格异动 {len(price_moves)} 条）",
        "", "## 重要事件", "",
    ]
    hl_blocks: list[str] = []
    if is_quiet:
        md += ["- 当日无可量化重要事件。", ""]
    else:
        for idx, ev in enumerate(material_events, start=1):
            sector = _s(ev, "sector_zh") or _s(ev, "sector") or "未分类"
            meta = f"{sector} · {ev['priority']}" if ev.get("priority") else sector
            blk = [f"### {idx}. [{SEVERITY_ZH.get(_s(ev, 'severity'), '重要')}] {_format_company(ev)}｜{_s(ev, 'title')}", "", f"- 环节与优先级：{meta}", f"- 量化变化：{_s(ev, 'quantified_delta', '无')}"]
            if ev.get("summary"):
                blk.append(f"- 事实摘要：{ev['summary']}")
            if ev.get("impact"):
                blk.append(f"- 产业链传导：{ev['impact']}")
            blk += [f"- 来源：{_format_source_ref(ev)}", ""]
            md.extend(blk)
            hl_blocks.append("\n".join(blk).strip())

    md += ["## 即将公布财报", "", *(earnings_lines if earnings_lines else ["- 未来 7 日覆盖池无待披露财报。"]), "", "## 记账事件", ""]
    if not low:
        md += ["- 当日无新增低优先级记账事件。", ""]
    else:
        if price_moves:
            md += ["### 价格异动（永久只记账）", "", *(f"- {_s(e, 'event_date')} {_format_company(e)}：{_s(e, 'quantified_delta') or _s(e, 'summary') or _s(e, 'title')}（{_format_source_ref(e)}）" for e in price_moves), ""]
        if other_low:
            md += ["### 其他动态（只记账）", "", *(f"- {_format_company(e)}｜{_s(e, 'title')}（{_format_source_ref(e)}）" for e in other_low), ""]

    md += ["## 接入明细", ""]
    counts_by_src = Counter(_s(ev, "source", "unknown") for ev in day_records)
    for src in list(EXPECTED_SOURCES) + [s for s in sorted(set(counts_by_src) | set(day_status)) if s not in EXPECTED_SOURCES]:
        info = day_status.get(src)
        st = ("正常" if info.get("ok", True) and info.get("status") != "partial" else (_s(info, "reason") or _s(info, "status") or "异常")) if info else "未上报"
        sc_part = f"，扫描 {info['scanned'] if info.get('scanned') is not None else '未记录'} 条" if info else ""
        md.append(f"- **{SOURCE_ZH.get(src, src)}**：状态={st}{sc_part}，入账 {counts_by_src.get(src, 0)} 条")
    md.append("")

    report_path = _resolve_in_workspace(workspace, REPORTS_DIR_REL / f"{report_date}.md")
    hl_path = _resolve_in_workspace(workspace, REPORTS_DIR_REL / f"{report_date}-highlights.md")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(md), encoding="utf-8")
    if is_quiet:
        hl_path.unlink(missing_ok=True)
        hl_rel: str | None = None
    else:
        hl_lines = [f"# AI 产业链日报｜{report_date}", "", f"高优先级 {len(high)} 条，中优先级 {len(medium)} 条，低优先级记账 {len(low)} 条（含价格异动 {len(price_moves)} 条）。", ""]
        if data_gaps:
            hl_lines += ["🟡 数据源异常：" + "；".join(f"{g['source']}：{g['reason']}" for g in data_gaps), ""]
        hl_lines.append("\n\n".join(hl_blocks))
        if earnings_lines:
            hl_lines += ["", "## 即将公布财报", "", *earnings_lines]
        hl_path.write_text("\n".join(hl_lines) + "\n", encoding="utf-8")
        hl_rel = str(hl_path.relative_to(workspace))

    return {
        "ok": True, "command": "render", "report_date": report_date, "report_run_id": f"{profile}-{report_date}",
        "is_quiet": is_quiet, "material": "no" if is_quiet else "yes",
        "report_path": str(report_path.relative_to(workspace)), "highlights_path": hl_rel,
        "counts": {"total": len(day_records), "high": len(high), "medium": len(medium), "low": len(low), "price_move": len(price_moves)},
        "upcoming_earnings_count": len(upcoming), "data_gaps": data_gaps, "stale_sources": stale,
    }


def cmd_check(args: argparse.Namespace) -> dict[str, Any]:
    workspace = _resolve_workspace(args.workspace_dir)
    report_date = args.date or datetime.now(ET_TZ).date().isoformat()
    _parse_date(report_date)
    report_path = _resolve_in_workspace(workspace, REPORTS_DIR_REL / f"{report_date}.md")
    hl_path = _resolve_in_workspace(workspace, REPORTS_DIR_REL / f"{report_date}-highlights.md")
    errors, links_checked, report_text = [], 0, ""

    if not report_path.is_file():
        errors.append(f"Report markdown missing: {report_path.relative_to(workspace)}")
    elif not (report_text := report_path.read_text(encoding="utf-8")).strip():
        errors.append("Report markdown is empty.")
    else:
        errors.extend(f"Missing required heading: {h}" for h in ("# AI 产业链日报｜", "## 运行汇总", "## 重要事件", "## 即将公布财报", "## 接入明细") if h not in report_text)
        links_checked += _check_text_safety(report_text, "report", errors)

    is_quiet = "- 判定结果：平静日" in report_text
    if report_text:
        if is_quiet and hl_path.exists():
            errors.append("Quiet-day report must not have a highlights file.")
        elif not is_quiet and not hl_path.is_file():
            errors.append(f"Non-quiet report missing highlights file: {hl_path.relative_to(workspace)}")
        elif not is_quiet and not (hl_text := hl_path.read_text(encoding="utf-8")).strip():
            errors.append("Highlights markdown is empty.")
        elif not is_quiet:
            links_checked += _check_text_safety(hl_text, "highlights", errors)

    return {
        "ok": not errors, "command": "check", "report_date": report_date, "report_path": str(report_path.relative_to(workspace)),
        "highlights_path": str(hl_path.relative_to(workspace)) if hl_path.is_file() else None, "is_quiet": is_quiet, "links_checked": links_checked, "errors": errors,
    }


def _build_parser() -> argparse.ArgumentParser:
    top, sub_c = argparse.ArgumentParser(add_help=False), argparse.ArgumentParser(add_help=False)
    top.add_argument("--workspace-dir", default=None)
    top.add_argument("--json", action="store_true", default=False)
    sub_c.add_argument("--workspace-dir", default=argparse.SUPPRESS)
    sub_c.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    parser = argparse.ArgumentParser(prog="ai_chain_cli.py", parents=[top])
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("plan", "ET 08:50 window & queries"), ("ingest", "Validate, dedupe & append"), ("render", "Render daily report"), ("check", "Check report & links")):
        sp = sub.add_parser(name, parents=[sub_c], help=help_text)
        sp.add_argument("--date", default=None)
        if name == "ingest":
            sp.add_argument("--input", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        ns = _build_parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    dispatch = {"plan": cmd_plan, "ingest": cmd_ingest, "render": cmd_render, "check": cmd_check}
    try:
        result = dispatch[ns.command](ns)
    except CliError as exc:
        result = {"ok": False, "command": ns.command, "code": exc.code, "error": str(exc)}
    print(json.dumps(result, ensure_ascii=False) if ns.json else json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
