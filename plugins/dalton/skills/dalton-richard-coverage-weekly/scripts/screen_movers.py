#!/usr/bin/env python3
"""
screen_movers.py — weekly price/volume screen for Richard's coverage list.

Reads the task owner's personal watchlist (Core / Watch / Radar) from the per-run
isolated input file passed via ``--coverage-file <path>`` inside ``--workspace-dir``
(provided by the turn wake note) and merges it with the static 219-company external
peer benchmark table (``references/peer_benchmarks.json``). Never reads shared
company Home.

For every covered name: window return vs peer-group median, daily excess return vs peers,
z-score of daily excess (60-day history), and volume ratio vs the prior 20-day average.
Core names (deep tier) are always reported in full; Watch names are flagged when they move
unusually versus peers.
"""

from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import sys
import warnings
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

warnings.filterwarnings("ignore")

HERE = Path(__file__).resolve().parent
SKILL_ROOT = HERE.parent
PEER_BENCHMARKS_PATH = SKILL_ROOT / "references" / "peer_benchmarks.json"


def _load_richard_cov_io() -> Any:
    cached = sys.modules.get("richard_cov_io")
    if cached is not None:
        return cached
    target = Path(__file__).resolve().with_name("richard_cov_io.py")
    spec = importlib.util.spec_from_file_location("richard_cov_io", target)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {target}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["richard_cov_io"] = mod
    spec.loader.exec_module(mod)
    return mod


_io = _load_richard_cov_io()
workspace_file = _io.workspace_file
resolve_workspace_target = _io.resolve_workspace_target
write_target_text = _io.write_target_text

# Sheet rows with no market data that are companies, not section headers.
PRIVATE_ROWS = {"OpenAI"}

# Extra peers / ETFs anchoring a group (tickers; may overlap with other groups)
EXTRA_PEERS: dict[str, list[str]] = {
    "space": ["NASA", "UFO"],
    "homebuilder": ["XHB", "ITB"],
    "ai_construction": ["PAVE", "VRT"],
    "bnpl": ["PYPL", "XYZ", "UPST"],
    "online_travel": ["TCOM", "TRIP"],
    "app_software": ["IGV"],
    "infra_software": ["IGV"],
    "cn_mega": ["KWEB"],
    "cn_ecom_vertical": ["BABA", "PDD", "JD"],
    "cn_travel_local": ["KWEB"],
    "cn_internet_small": ["KWEB"],
    "cn_content": ["KWEB"],
    "cn_games": ["NTES", "0700.HK"],
    "cn_brokers_exch": ["HOOD", "IBKR"],
    "cn_logistics": ["KWEB"],
    "cn_health": ["KWEB"],
}
BENCH = ["SPY", "QQQ", "KWEB", "XLF", "XLY", "IWM", "IGV", "^HSI"]
DEEP_TIERS = {"Core"}
TIERS = ("Core", "Watch", "Radar")
_TIER_MAP = {"core": "Core", "watch": "Watch", "radar": "Radar"}

# Flag thresholds for Watch names
WK_EXCESS_PP = 0.06
WK_Z = 2.0
DAY_EXCESS_PP = 0.05
DAY_Z = 3.0
VOL_RATIO = 2.5


class WatchlistOwnerSkippedError(RuntimeError):
    """Raised when the isolated input file marks the task owner as unbound or inactive."""

    def __init__(self, status: str, reason: str | None = None) -> None:
        self.status = status
        self.reason = reason
        detail = f" ({reason})" if reason else ""
        super().__init__(f"Personal watchlist skipped: {status}{detail}")


def load_peer_benchmarks(path: Path | None = None) -> dict[str, tuple[str, str, str, str]]:
    """Load the static external peer benchmarks table (all tier == '')."""
    target = path or PEER_BENCHMARKS_PATH
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"peer_benchmarks.json must be a list: {target}")
    peers: dict[str, tuple[str, str, str, str]] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        ticker = str(item.get("ticker") or "").strip()
        group = str(item.get("group") or "default").strip() or "default"
        section = str(item.get("section") or "").strip()
        if name and ticker:
            peers[name] = (ticker, group, section, "")
    return peers


def _parse_yaml_or_json(text: str) -> Any:
    try:
        import yaml  # type: ignore

        return yaml.safe_load(text)
    except Exception:
        return json.loads(text)


def load_coverage_input(
    coverage_path: str | Path,
) -> tuple[dict[str, tuple[str, str, str, str]], dict[str, list[str]], dict[str, set[str]]]:
    """Load covered companies (Core/Watch/Radar) from a per-run isolated input YAML file.

    Returns ``(covered_entries, search_names_by_ticker, extra_group_peers)``.
    """
    path = Path(coverage_path)
    if path.is_symlink():
        raise ValueError("refusing symlink coverage file")
    if not path.is_file():
        raise FileNotFoundError(f"coverage input file not found: {path}")
    data = _parse_yaml_or_json(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"invalid coverage input payload in {path}")
    owner_status = str(data.get("watchlist_owner_status") or "").strip()
    if owner_status in ("owner_unbound", "owner_inactive"):
        raise WatchlistOwnerSkippedError(
            owner_status,
            str(data.get("watchlist_owner_reason") or "").strip() or None,
        )

    companies = data.get("companies")
    if not isinstance(companies, list):
        raise ValueError(f"coverage input missing 'companies' list: {path}")

    entries: dict[str, tuple[str, str, str, str]] = {}
    search_names_by_ticker: dict[str, list[str]] = {}
    extra_group_peers: dict[str, set[str]] = {}
    seen_tickers: set[str] = set()

    for row in companies:
        if not isinstance(row, dict):
            continue
        ticker = str(row.get("ticker") or "").strip()
        if not ticker:
            continue
        tk_key = ticker.upper()
        if tk_key in seen_tickers:
            continue
        raw_tier = str(row.get("tier") or "").strip().lower()
        tier = _TIER_MAP.get(raw_tier, "")
        if not tier:
            continue
        seen_tickers.add(tk_key)
        name = str(row.get("name") or ticker).strip() or ticker
        group = str(row.get("peer_group") or "default").strip() or "default"
        section = str(row.get("sheet_section") or "").strip() or tier
        if name in entries:
            name = f"{name} ({ticker})"
        entries[name] = (ticker, group, section, tier)

        aliases = row.get("aliases") if isinstance(row.get("aliases"), dict) else {}
        raw_sn = aliases.get("search_names") if isinstance(aliases, dict) else None
        sn_list: list[str] = []
        if isinstance(raw_sn, list):
            for item in raw_sn:
                s = str(item or "").strip()
                if s and s not in sn_list:
                    sn_list.append(s)
        if not sn_list:
            sn_list = [name, ticker] if name != ticker else [ticker]
        search_names_by_ticker[ticker] = sn_list

        peers = row.get("peers") if isinstance(row.get("peers"), list) else []
        etfs = row.get("etfs") if isinstance(row.get("etfs"), list) else []
        for p in (*peers, *etfs):
            ps = str(p or "").strip()
            if ps:
                extra_group_peers.setdefault(group, set()).add(ps)

    return entries, search_names_by_ticker, extra_group_peers


def parse_sheet(path: str | Path) -> dict[str, tuple[str | None, str]]:
    """Return {name: (section, tier)} for rows tagged Core/Watch/Radar, in sheet order."""
    with open(path, encoding="utf-8-sig") as handle:
        rows = list(csv.reader(handle))
    section: str | None = None
    out: dict[str, tuple[str | None, str]] = {}
    for row in rows[2:]:
        if not row or not any(cell.strip() for cell in row):
            continue
        name = row[0].strip()
        cov = row[1].strip().capitalize() if len(row) > 1 else ""
        if name and not cov and not any(cell.strip() for cell in row[2:6]):
            if name not in PRIVATE_ROWS:
                section = name
            continue
        if cov in TIERS and name not in out:
            out[name] = (section, cov)
    return out


def build_universe(
    sheet: str | Path | None = None,
    *,
    coverage_file: str | Path | None = None,
) -> tuple[dict[str, tuple[str, str, str, str]], list[dict[str, Any]]]:
    """Return ``(universe, unmapped)``.

    ``universe`` maps ``name -> (ticker, group, section, tier)`` where ``tier == ''``
    denotes an uncovered external peer benchmark loaded from ``references/peer_benchmarks.json``.
    Covered companies (Core / Watch / Radar) are loaded strictly from ``coverage_file``
    (never hardcoded, never read from shared company Home).
    """
    uni: dict[str, tuple[str, str, str, str]] = dict(load_peer_benchmarks())
    unmapped: list[dict[str, Any]] = []

    if coverage_file is not None:
        cov_entries, _, _ = load_coverage_input(coverage_file)
        # Drop any peer benchmark entry whose ticker is now covered, avoiding duplicate tickers.
        covered_tickers = {v[0].upper() for v in cov_entries.values()}
        uni = {k: v for k, v in uni.items() if v[0].upper() not in covered_tickers}
        uni.update(cov_entries)
    elif not sheet:
        raise FileNotFoundError(
            "Missing isolated watchlist input file: pass --coverage-file <path> "
            "from the turn wake note (or --sheet in interactive mode)."
        )

    if sheet and not (coverage_file is not None and Path(sheet).name == "universe.csv"):
        tagged = parse_sheet(sheet)
        known = dict(uni)
        uni = {name: (ticker, group, sec, "") for name, (ticker, group, sec, _) in known.items()}
        for name, (sec, tier) in tagged.items():
            if name in known:
                ticker, group, orig_sec, _ = known[name]
                uni[name] = (ticker, group, sec or orig_sec, tier)
            else:
                unmapped.append({"name": name, "section": sec, "tier": tier})

    return uni, unmapped


def covered(
    uni: dict[str, tuple[str, str, str, str]], tier: str | None = None
) -> dict[str, tuple[str, str, str, str]]:
    return {name: val for name, val in uni.items() if val[3] and (tier is None or val[3] == tier)}


def _default_download(tickers: list[str], start: str, end: str) -> Any:
    import yfinance as yf

    return yf.download(
        tickers,
        start=start,
        end=end,
        auto_adjust=False,
        group_by="ticker",
        progress=False,
        threads=True,
    )


def latest_completed_trading_day(
    cutoff_date: date,
    *,
    include_cutoff: bool = True,
    benchmark: str = "SPY",
    lookback_days: int = 21,
    downloader: Callable[[list[str], str, str], Any] | None = None,
) -> date:
    """Return latest completed US trading bar date on or before cutoff using benchmark daily bars."""
    import pandas as pd

    max_date = cutoff_date if include_cutoff else cutoff_date - timedelta(days=1)
    start_str = (max_date - timedelta(days=lookback_days)).isoformat()
    end_str = (max_date + timedelta(days=2)).isoformat()
    fetch = downloader or _default_download
    raw = fetch([benchmark], start_str, end_str)

    series = None
    if isinstance(raw, pd.Series):
        series = raw
    elif isinstance(raw, pd.DataFrame) and not raw.empty:
        if isinstance(raw.columns, pd.MultiIndex):
            if benchmark in raw.columns.get_level_values(0):
                sub = raw[benchmark]
                for col in ("Adj Close", "Close"):
                    if col in sub.columns:
                        series = sub[col]
                        break
            else:
                for col in ("Adj Close", "Close"):
                    if (col, benchmark) in raw.columns:
                        series = raw[(col, benchmark)]
                        break
        else:
            for col in ("Adj Close", "Close"):
                if col in raw.columns:
                    series = raw[col]
                    break
    if series is None:
        raise RuntimeError(f"failed to fetch {benchmark} daily bars")
    series = series.dropna()
    if series.empty:
        raise RuntimeError(f"no {benchmark} daily bars available up to {max_date.isoformat()}")
    eligible = [pd.Timestamp(idx).date() for idx in series.index if pd.Timestamp(idx).date() <= max_date]
    if not eligible:
        raise RuntimeError(f"no completed {benchmark} trading bar on or before {max_date.isoformat()}")
    return max(eligible)


def run_screen(
    uni: dict[str, tuple[str, str, str, str]],
    base: str,
    end: str,
    history_start: str,
    *,
    downloader: Callable[[list[str], str, str], Any] | None = None,
    extra_group_peers: dict[str, set[str]] | None = None,
    search_names_by_ticker: dict[str, list[str]] | None = None,
) -> tuple[list[dict[str, Any]], list[str], dict[str, float | None]]:
    import numpy as np
    import pandas as pd

    base_ts, end_ts = pd.Timestamp(base), pd.Timestamp(end)
    groups: dict[str, set[str]] = {}
    for _, (ticker, group, _, _) in uni.items():
        groups.setdefault(group, set()).add(ticker)
    for group, extra in EXTRA_PEERS.items():
        if group in groups:
            groups[group].update(extra)
    if extra_group_peers:
        for group, extra in extra_group_peers.items():
            if group in groups:
                groups[group].update(extra)
    tickers = sorted({ticker for vals in groups.values() for ticker in vals} | set(BENCH))

    fetch = downloader or _default_download
    dl_end = (end_ts + pd.Timedelta(days=2)).strftime("%Y-%m-%d")
    raw = fetch(tickers, history_start, dl_end)

    def series(ticker: str, field: str) -> pd.Series:
        try:
            sub = raw[ticker]
            s = sub[field].dropna()
        except (KeyError, TypeError):
            return pd.Series(dtype=float)
        return s[s.index <= end_ts]

    adj = {t: series(t, "Adj Close") for t in tickers}
    vol = {t: series(t, "Volume") for t in tickers}
    rets = {t: s.pct_change() for t, s in adj.items() if len(s)}

    def last_on_or_before(s: pd.Series, d: pd.Timestamp) -> tuple[pd.Timestamp | None, float | None]:
        sub = s[s.index <= d]
        return (sub.index[-1], float(sub.iloc[-1])) if len(sub) else (None, None)

    def window_ret(ticker: str) -> float | None:
        s = adj.get(ticker)
        if s is None or s.empty:
            return None
        d0, p0 = last_on_or_before(s, base_ts)
        d1, p1 = last_on_or_before(s, end_ts)
        if p0 is None or d0 is None or d1 is None:
            return None
        if d1 <= d0:
            return 0.0  # no trading in window (holiday)
        return p1 / p0 - 1

    out: list[dict[str, Any]] = []
    missing: list[str] = []
    sn_map = search_names_by_ticker or {}
    for name, (ticker, group, sec, tier) in uni.items():
        if not tier:
            continue  # peer only
        s = adj.get(ticker)
        if s is None or s.empty:
            missing.append(f"{name} ({ticker})")
            continue
        peers = sorted(groups[group] - {ticker})
        w = window_ret(ticker)
        pw = [x for x in (window_ret(p) for p in peers) if x is not None]
        peer_med = float(np.median(pw)) if pw else None
        r = rets[ticker]
        peer_df = pd.DataFrame({p: rets[p] for p in peers if p in rets})
        peer_daily = peer_df.median(axis=1) if not peer_df.empty else pd.Series(dtype=float)
        exc = (r - peer_daily.reindex(r.index)).dropna()
        hist = exc[exc.index <= base_ts].tail(60)
        sd = float(hist.std()) if len(hist) > 20 else None
        v = vol[ticker]
        vhist = v[v.index <= base_ts].tail(20)
        vavg = float(vhist.mean()) if len(vhist) else None
        days: list[dict[str, Any]] = []
        for d in r.index[(r.index > base_ts) & (r.index <= end_ts)]:
            de = float(exc.loc[d]) if d in exc.index else None
            days.append(
                {
                    "date": str(d.date()),
                    "ret": float(r.loc[d]),
                    "peer": (
                        float(peer_daily.loc[d])
                        if d in peer_daily.index and not pd.isna(peer_daily.loc[d])
                        else None
                    ),
                    "excess": de,
                    "z": (de / sd) if (de is not None and sd) else None,
                    "vol_ratio": (float(v.loc[d]) / vavg) if (vavg and d in v.index) else None,
                }
            )
        wk_exc = (w - peer_med) if (w is not None and peer_med is not None) else None
        wk_z = (wk_exc / (sd * float(np.sqrt(max(len(days), 1))))) if (wk_exc is not None and sd) else None
        flags: list[dict[str, Any]] = []
        if tier not in DEEP_TIERS:
            if wk_exc is not None and (
                abs(wk_exc) >= WK_EXCESS_PP or (wk_z is not None and abs(wk_z) >= WK_Z)
            ):
                flags.append({"type": "window", "excess": wk_exc, "z": wk_z})
            for x in days:
                if x["excess"] is not None and (
                    abs(x["excess"]) >= DAY_EXCESS_PP or (x["z"] is not None and abs(x["z"]) >= DAY_Z)
                ):
                    flags.append({"type": "day", **x})
                elif x["vol_ratio"] is not None and x["vol_ratio"] >= VOL_RATIO:
                    flags.append({"type": "volume", **x})
        last_d, _ = last_on_or_before(s, end_ts)
        row_entry: dict[str, Any] = {
            "name": name,
            "ticker": ticker,
            "group": group,
            "section": sec,
            "tier": tier,
            "deep": tier in DEEP_TIERS,
            "last_date": str(last_d.date()) if last_d is not None else None,
            "peers": peers,
            "window_ret": w,
            "peer_median": peer_med,
            "window_excess": wk_exc,
            "window_z": wk_z,
            "days": days,
            "flags": flags,
        }
        if ticker in sn_map:
            row_entry["search_names"] = list(sn_map[ticker])
        out.append(row_entry)
    bench = {b: window_ret(b) for b in BENCH}
    return out, missing, bench


def build_screen_result(
    rows: list[dict[str, Any]],
    missing: list[str],
    bench: dict[str, float | None],
    unmapped: list[dict[str, Any]],
    base: str,
    end: str,
) -> dict[str, Any]:
    # Yahoo sometimes drops the current day's bar for hours after the close (returns NaN).
    # US names ending before --end mean the window silently ended a day early: warn loudly.
    us_rows = [r for r in rows if "." not in r["ticker"]]
    stale = [r["ticker"] for r in us_rows if r["last_date"] and r["last_date"] < end]
    warning = None
    if us_rows and len(stale) > len(us_rows) / 2:
        warning = (
            f"{len(stale)}/{len(us_rows)} US tickers have no bar for {end}; yfinance is missing the latest "
            f"daily bar. Rerun later or pass --end to the last complete date; do NOT report these as {end} numbers."
        )
    flagged = [r for r in rows if r["flags"]]
    flagged.sort(
        key=lambda r: -(
            abs(r["window_z"] or 0)
            + max([abs(f.get("z") or 0) for f in r["flags"]] + [0]) / 2
            + max([(f.get("vol_ratio") or 0) for f in r["flags"]] + [0]) / 2
        )
    )
    return {
        "ok": warning is None,
        "warning": warning,
        "stale_us_tickers": stale[:20],
        "base": base,
        "end": end,
        "count": len(rows),
        "core_count": sum(1 for r in rows if r["deep"]),
        "watch_count": sum(1 for r in rows if r.get("tier") == "Watch"),
        "radar_count": sum(1 for r in rows if r.get("tier") == "Radar"),
        "missing": missing,
        "unmapped": unmapped,
        "bench": bench,
        "deep": [r for r in rows if r["deep"]],
        "flagged": flagged,
        "rows": rows,
    }


def _resolve_sheet_path(
    sheet_arg: str | None,
    workspace_dir: str | None,
    *,
    coverage_file: str | Path | None = None,
) -> Path | None:
    ws = Path(workspace_dir) if workspace_dir else Path.cwd()
    if coverage_file is not None:
        if sheet_arg:
            target = resolve_workspace_target(ws, sheet_arg)
            if target.name == "universe.csv":
                return None
            return target
        return None
    if sheet_arg:
        return resolve_workspace_target(ws, sheet_arg)
    candidate = workspace_file(ws, "state/richard-coverage-weekly/universe.csv")
    if candidate.is_file():
        return candidate
    return None


def _resolve_coverage_file_path(coverage_arg: str | None, workspace_dir: str | None) -> Path | None:
    ws = Path(workspace_dir) if workspace_dir else Path.cwd()
    if coverage_arg:
        return resolve_workspace_target(ws, coverage_arg)
    return None


def main() -> None:
    ap = argparse.ArgumentParser(description="Weekly price/volume screen for Richard coverage")
    ap.add_argument("command", nargs="?", default="screen", choices=["screen", "self-test"])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--base", help="Base close date (YYYY-MM-DD); default end - 8 days")
    ap.add_argument("--end", help="End close date (YYYY-MM-DD); default today")
    ap.add_argument("--sheet", help="Weekly Risk Reward CSV export (optional)")
    ap.add_argument(
        "--coverage-file",
        default=None,
        help="Required per-run isolated owner watchlist YAML path from <watchlist_input>",
    )
    ap.add_argument("--out", help="Write full JSON result to this file")
    ap.add_argument("--workspace-dir", default=None, help="Optional workspace root for relative paths")
    args = ap.parse_args()

    if args.command == "self-test":
        checks: dict[str, Any] = {}
        try:
            import numpy  # noqa: F401
            import pandas  # noqa: F401
            import yfinance  # noqa: F401

            checks["imports"] = {"ok": True}
        except Exception as exc:  # noqa: BLE001
            checks["imports"] = {"ok": False, "error": str(exc), "hint": "needs yfinance/pandas/numpy in python"}
        peers = load_peer_benchmarks()
        peer_tickers = [v[0] for v in peers.values()]
        checks["peer_benchmarks"] = {
            "ok": all(len(v) == 4 and v[3] == "" for v in peers.values())
            and len(set(peer_tickers)) == len(peer_tickers)
            and len(peers) == 219,
            "count": len(peers),
        }
        cov_path = _resolve_coverage_file_path(args.coverage_file, args.workspace_dir)
        if cov_path is not None:
            try:
                cov_entries, _, _ = load_coverage_input(cov_path)
                checks["coverage_file"] = {
                    "ok": len(cov_entries) > 0,
                    "path": str(cov_path),
                    "covered": len(cov_entries),
                    "core": len(covered(cov_entries, "Core")),
                    "watch": len(covered(cov_entries, "Watch")),
                    "radar": len(covered(cov_entries, "Radar")),
                }
            except Exception as exc:  # noqa: BLE001
                checks["coverage_file"] = {"ok": False, "error": str(exc)}
        ok = all(c["ok"] for c in checks.values())
        print(json.dumps({"ok": ok, "checks": checks}, ensure_ascii=False))
        sys.exit(0 if ok else 1)

    end = args.end or date.today().isoformat()
    base = args.base or (date.fromisoformat(end) - timedelta(days=8)).isoformat()
    hist_start = (date.fromisoformat(base) - timedelta(days=140)).isoformat()
    cov_path = _resolve_coverage_file_path(args.coverage_file, args.workspace_dir)
    sheet_path = _resolve_sheet_path(
        args.sheet,
        args.workspace_dir,
        coverage_file=args.coverage_file or cov_path,
    )
    search_names_map: dict[str, list[str]] = {}
    extra_group_peers: dict[str, set[str]] = {}
    try:
        if cov_path is not None:
            _, search_names_map, extra_group_peers = load_coverage_input(cov_path)
        uni, unmapped = build_universe(
            str(sheet_path) if sheet_path else None,
            coverage_file=str(cov_path) if cov_path else None,
        )
    except WatchlistOwnerSkippedError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "skipped": True,
                    "status": exc.status,
                    "reason": exc.reason,
                    "error": str(exc),
                },
                ensure_ascii=False,
            )
        )
        sys.exit(2)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        sys.exit(1)

    try:
        rows, missing, bench = run_screen(
            uni,
            base,
            end,
            hist_start,
            extra_group_peers=extra_group_peers,
            search_names_by_ticker=search_names_map,
        )
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc), "hint": "check network / yfinance; retry once"}))
        sys.exit(1)

    result = build_screen_result(rows, missing, bench, unmapped, base, end)
    if args.out:
        out_text = json.dumps(result, ensure_ascii=False, indent=1, default=float) + "\n"
        write_target_text(Path(args.workspace_dir) if args.workspace_dir else None, args.out, out_text)
    if args.json:
        slim = {k: v for k, v in result.items() if k != "rows"}
        print(json.dumps(slim, ensure_ascii=False, default=float))
    else:
        def _pct(val: float | None) -> str:
            return "n/a" if val is None else f"{val * 100:+.1f}%"

        if result["warning"]:
            print("WARNING:", result["warning"])
        print(f"window {base} -> {end}; {len(rows)} names; missing {missing}; unmapped {[u['name'] for u in unmapped]}")
        print("CORE:")
        for r in result["deep"]:
            print(f"  {r['name']} {r['ticker']} {_pct(r['window_ret'])} vs peers {_pct(r['peer_median'])}")
        print(f"WATCH FLAGGED ({len(result['flagged'])}/{result['watch_count']}):")
        for r in result["flagged"]:
            print(f"  {r['name']} {r['ticker']} {_pct(r['window_ret'])} vs peers {_pct(r['peer_median'])} flags={len(r['flags'])}")


if __name__ == "__main__":
    main()
