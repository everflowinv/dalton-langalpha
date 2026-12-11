#!/usr/bin/env python3
"""Skew snapshot.

1. CBOE SKEW (^SKEW): latest value, percentile since 2010 and over the last year,
   and S&P 500 forward 21-day median return / median drawdown / P(drawdown > 5%)
   by SKEW quintile.
2. Per ticker: Black-Scholes IV from bid-ask mid for 90%/95%/100% puts and
   100%/105%/110% calls at the latest expiry inside the DTE window, plus
   90P-ATM and 90P-110C skew in vol points (via shared options source selection).

Usage:
  python3 option_skew.py --tickers SPY,QQQ,SMH,NVDA --rate 0.039 [--dte-min 25 --dte-max 50] [--expiry YYYY-MM-DD]
"""
import argparse
import asyncio
import datetime as dt
import math

import numpy as np
import pandas as pd
import yfinance as yf
from scipy.optimize import brentq
from scipy.stats import norm


def _load_options_helpers():
    """Load the shared options source resolver and expiry picker."""
    try:
        from data_client.options_fallback import (
            resolve_options_source,
            select_latest_expiration,
        )
    except ModuleNotFoundError:
        from src.data_client.options_fallback import (
            resolve_options_source,
            select_latest_expiration,
        )
    return resolve_options_source, select_latest_expiration


def bs_price(S, K, T, v, r, kind):
    d1 = (math.log(S / K) + (r + v * v / 2) * T) / (v * math.sqrt(T))
    d2 = d1 - v * math.sqrt(T)
    if kind == "p":
        return K * math.exp(-r * T) * norm.cdf(-d2) - S * norm.cdf(-d1)
    return S * norm.cdf(d1) - K * math.exp(-r * T) * norm.cdf(d2)


def implied_vol(price, S, K, T, r, kind):
    try:
        return brentq(lambda v: bs_price(S, K, T, v, r, kind) - price, 0.01, 4)
    except Exception:
        return np.nan


def skew_index():
    h = yf.download(["^SKEW", "^GSPC"], start="2010-01-01", progress=False, auto_adjust=False)["Close"]
    s = h["^SKEW"].dropna()
    spx = h["^GSPC"].dropna()
    last = s.iloc[-1]
    print("SKEW", s.index[-1].date(), round(last, 1),
          "pct_since_2010", round((s < last).mean() * 100, 1),
          "pct_1y", round((s.iloc[-252:] < last).mean() * 100, 1))
    df = pd.DataFrame({"skew": s, "spx": spx}).dropna()
    df["fwd21"] = df.spx.shift(-21) / df.spx - 1
    df["fwdmin21"] = df.spx[::-1].rolling(21, min_periods=1).min()[::-1].shift(-1) / df.spx - 1
    df["q"] = pd.qcut(df["skew"], 5, labels=False)
    print(df.groupby("q").agg(
        skew=("skew", "mean"),
        fwd21=("fwd21", "median"),
        fwdmin=("fwdmin21", "median"),
        p_dd5=("fwdmin21", lambda x: (x < -0.05).mean()),
    ).round(3))


def _row_mid(row, snap=None):
    quote = (snap or {}).get("last_quote") or {}
    session = (snap or {}).get("session") or {}
    bid = row.get("bid") if row.get("bid") is not None else quote.get("bid")
    ask = row.get("ask") if row.get("ask") is not None else quote.get("ask")
    if bid is not None and ask is not None and bid > 0 and ask > 0:
        return (bid + ask) / 2.0
    return row.get("last_price") if row.get("last_price") is not None else session.get("close")


async def _chain_skew_async(tk, today, dmin, dmax, r, expiry=None, *, source=None, select_latest_expiration=None):
    if source is None or select_latest_expiration is None:
        resolve_options_source, select_latest_expiration = _load_options_helpers()
        if source is None:
            source = await resolve_options_source()
    if source is None:
        print(tk, "no options source available")
        return

    if expiry:
        e = expiry
    else:
        e = await select_latest_expiration(
            source,
            tk,
            expiration_date_gte=(today + dt.timedelta(days=dmin)).isoformat(),
            expiration_date_lte=(today + dt.timedelta(days=dmax)).isoformat(),
        )
        if not e:
            print(tk, "no expiry in window")
            return

    chain = await source.get_options_chain(
        tk, expiration_date_gte=e, expiration_date_lte=e, limit=1000
    )
    rows = [row for row in (chain.get("results") or []) if row.get("expiration_date") == e]
    if not rows:
        print(tk, "no expiry in window")
        return

    puts = [row for row in rows if row.get("contract_type") == "put" and row.get("strike_price") is not None]
    calls = [row for row in rows if row.get("contract_type") == "call" and row.get("strike_price") is not None]

    sample_ticker = next((row.get("ticker") for row in rows if row.get("ticker")), None)
    snaps = await source.get_options_snapshot([sample_ticker]) if sample_ticker else []
    snap_by_ticker = {s["ticker"]: s for s in snaps if s.get("ticker")}
    S = next(
        (
            (snap.get("underlying_asset") or {}).get("price")
            for snap in snaps
            if (snap.get("underlying_asset") or {}).get("price") is not None
        ),
        None,
    )
    if S is None or S <= 0:
        print(tk, e, "no underlying price")
        return

    targets = [(0.90, "p"), (0.95, "p"), (1.0, "p"), (1.0, "c"), (1.05, "c"), (1.10, "c")]
    selected = {}
    need_snapshot = []
    for m, kind in targets:
        side_rows = puts if kind == "p" else calls
        if not side_rows:
            continue
        row = min(side_rows, key=lambda item: abs(item["strike_price"] - S * m))
        selected[(m, kind)] = row
        ticker = row.get("ticker")
        if ticker and _row_mid(row, snap_by_ticker.get(ticker)) is None and ticker not in need_snapshot:
            need_snapshot.append(ticker)

    if need_snapshot:
        for snap in await source.get_options_snapshot(need_snapshot):
            if snap.get("ticker"):
                snap_by_ticker[snap["ticker"]] = snap

    T = (dt.date.fromisoformat(e) - today).days / 365
    out = {}
    for m, kind in targets:
        row = selected.get((m, kind))
        if row is None:
            out[f"{kind}{int(m * 100)}"] = np.nan
            continue
        mid = _row_mid(row, snap_by_ticker.get(row.get("ticker")))
        iv = implied_vol(mid, S, row["strike_price"], T, r, kind) if mid is not None else np.nan
        out[f"{kind}{int(m * 100)}"] = round(iv * 100, 1)
    print(tk, e, round(S, 2), out,
          "90P-ATM", round(out["p90"] - out["p100"], 1),
          "90P-110C", round(out["p90"] - out["c110"], 1))
    if note := chain.get("source_note"):
        print("Note:", note)


async def _run_tickers_async(tickers, today, dmin, dmax, r, expiry=None):
    resolve_options_source, select_latest_expiration = _load_options_helpers()
    source = await resolve_options_source()
    try:
        for tk in tickers:
            await _chain_skew_async(
                tk,
                today,
                dmin,
                dmax,
                r,
                expiry=expiry,
                source=source,
                select_latest_expiration=select_latest_expiration,
            )
    finally:
        close_fn = getattr(source, "close", None)
        if callable(close_fn):
            await close_fn()


def chain_skew(tk, today, dmin, dmax, r, expiry=None):
    asyncio.run(_run_tickers_async([tk], today, dmin, dmax, r, expiry=expiry))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", default="SPY,QQQ,SMH")
    ap.add_argument("--rate", type=float, required=True, help="short-term risk-free rate, e.g. 0.039")
    ap.add_argument("--dte-min", type=int, default=25)
    ap.add_argument("--dte-max", type=int, default=50)
    ap.add_argument("--expiry", default=None)
    ap.add_argument("--today", default=None, help="YYYY-MM-DD, defaults to today")
    a = ap.parse_args()
    today = dt.date.fromisoformat(a.today) if a.today else dt.date.today()
    skew_index()
    tickers = [x.strip() for x in a.tickers.split(",") if x.strip()]
    if tickers:
        asyncio.run(_run_tickers_async(tickers, today, a.dte_min, a.dte_max, a.rate, a.expiry))


if __name__ == "__main__":
    main()
