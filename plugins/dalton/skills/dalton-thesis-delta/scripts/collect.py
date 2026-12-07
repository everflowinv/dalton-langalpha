#!/usr/bin/env python3
"""
collect.py — 每晚 thesis 增量包采集与状态提交脚本（PS.11）

纯确定性代码，不调用大语言模型。
子命令：
  1. collect --ticker <TICKER> --workspace-dir <DIR> [--since YYYY-MM-DD] [--no-ae] [--no-web]
     - 读取覆盖阈值（优先 <workspace_dir>/research/tracker/thresholds.json，回退 config/default-thresholds.json）
     - 拉取一致预期快照并写入 <workspace_dir>/data/consensus/<YYYY-MM-DD_HHMM>.json
     - 与上一份一致预期快照比对（若 fetched_at 相同则跳过对比），生成 deltas 与 auto_flags；
       跨快照比较先按真实财报期间（period_end）对齐，期间滚动/缺期间信息不算修正，
       对齐结果见 deltas["period_alignment"] 并在 packet.md 披露
     - 检索未在 seen.json 中的六个内部来源（company-wiki, guidepoint, funda-ai, sales-notes, tmtb, alphaengine）与 SEC filing（前推2天）；
       AlphaEngine 按包含式覆盖边界（ae_covered_until）采集：待扫起点为
       covered_until + 1 天，待扫距 until 超 AE_MAX_BACKLOG_DAYS（5）天先跳至
       until - AE_LOOKBACK_DAYS（3）天；先用最多 MAX_CURSOR_PAGES - 1 次请求试整段
       （含 3 天回看），未扫完或上游总量超限时按自然日从旧到新切分推进，[P-3, P] 超限时
       改为单日 [P, P] 重扫并在请求预算（MAX_AE_REQUESTS_PER_QUERY=40）内连续推进多天，
       跨轮只记日期边界，不跨轮保存 cursor
     - 写入 <workspace_dir>/research/tracker/<run_id>/packet.json 与 packet.md
     - 注意：collect 阶段绝不修改 seen.json

  2. commit --workspace-dir <DIR> --run-id <RUN_ID> --material yes|no --summary "..."
     - 读取 <workspace_dir>/research/tracker/<run_id>/packet.json
     - 将本轮所有新文档/公告/帖子 ID 并入 <workspace_dir>/research/tracker/seen.json
     - 更新 <workspace_dir>/research/tracker/last_run.json，含 AlphaEngine 状态：
       ae_covered_until（包含式已扫完日期边界，按整段或逐日推进，与全局 until 解耦；
       本轮未运行或无进展时保留原边界；跨轮续采不再保存 cursor，ae_resume 固定为 null）
     - 追加一行记录到 <workspace_dir>/research/tracker/updates.log

  3. status --workspace-dir <DIR> [--ticker <TICKER>]
  4. self-test
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import sys
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
SKILL_DIR = Path(__file__).resolve().parent.parent
DEFAULT_THRESHOLDS_PATH = SKILL_DIR / "config" / "default-thresholds.json"

DEFAULT_SEC_FORMS = [
    "8-K",
    "10-Q",
    "10-K",
    "6-K",
    "20-F",
    "S-3ASR",
    "424B2",
    "424B5",
    "FWP",
    "4",
    "SC 13D",
    "SC 13G",
]

INTERNAL_ROUTES = ["company-wiki", "guidepoint", "funda-ai", "sales-notes", "tmtb"]
OPTIONAL_INTERNAL_ROUTES: tuple[str, ...] = ("wechat-mp",)
OPTIONAL_INTERNAL_ROUTE_SET: frozenset[str] = frozenset(OPTIONAL_INTERNAL_ROUTES)
ALL_INTERNAL_SOURCES = [*INTERNAL_ROUTES, "alphaengine"]
MIGRATED_ROUTE_TO_SERVER: dict[str, str] = {
    "company-wiki": "dalton_company_wiki",
    "guidepoint": "dalton_guidepoint",
    "funda-ai": "dalton_funda_ai",
    "sales-notes": "dalton_sales_notes",
    "tmtb": "dalton_tmtb",
    "wechat-mp": "dalton_wechat_mp",
    "all": "dalton_research_all",
}
OPTIONAL_SEARCH_TOOL_PARAMS: tuple[str, ...] = ("query", "start", "end", "limit", "params")
_GP_LIBRARY_TS_RE = re.compile(r"library_ts:([A-Za-z0-9-]+)")

# 一致预期快照里可比对的四个相对期间键。同名键在不同快照里可能指向不同真实期间
# （0q 从 3Q26 滚到 4Q26），跨快照比较必须先按 period_end 对齐，见
# compute_consensus_deltas。
_PERIOD_KEYS = ("0q", "+1q", "0y", "+1y")


def _period_end_of(row: dict[str, Any]) -> str | None:
    """从一行预期数据里取真实期间结束日（Yahoo 的 endDate，YYYY-MM-DD）。

    快照行由 fetch_consensus_snapshot 写入 ``period_end``；也接受
    ``endDate``/``periodEndDate`` 拼写，取不到一律 None——调用方把 None 当
    "无期间信息"，绝不按同名相对键猜测对齐。"""
    for key in ("period_end", "endDate", "periodEndDate"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:10]
    return None


def _period_granularity(per: str) -> str | None:
    """相对期间键的粒度：``0q/+1q`` 是季度、``0y/+1y`` 是年度，其他 None。

    跨快照配对只在同粒度内进行：Q4 与财年常共用一个结束日，只按结束日配对
    会把全年 EPS 配到旧季度上（codex r1 #1：+317% 级假修正）。"""
    if per.endswith("q"):
        return "q"
    if per.endswith("y"):
        return "y"
    return None


def _extract_period_end_dates(ticker_obj: Any) -> dict[str, str]:
    """从 yfinance 缓存的原始 earningsTrend 取每个相对期间的真实结束日（1.7 是列表，1.8.0 是按 EPS 口径分组的字典）。

    Yahoo 的 earningsTrend 每个期间都带 endDate；yfinance 的公开 DataFrame
    （earnings_estimate / revenue_estimate）在构造时把它丢掉了，所以这里从
    Analysis 对象缓存的原始数据读回。属性是 yfinance 的内部缓存，版本漂移或
    结构变化时返回空 dict——下游按"无期间信息"处理，不算修正。"""
    try:
        analysis = getattr(ticker_obj, "_analysis", None)
        trend = getattr(analysis, "_earnings_trend", None)
    except Exception:  # noqa: BLE001 - 内部属性读取失败即无期间信息
        return {}
    out: dict[str, str] = {}
    # yfinance 1.7 caches the raw list; 1.8.0 caches the whole module per EPS
    # methodology ({None: {"trend": [...], ...}}), None being the default one
    # earnings_estimate / revenue_estimate are built from.
    if isinstance(trend, dict):
        module = trend.get(None)
        if not isinstance(module, dict):
            module = next(
                (m for m in trend.values() if isinstance(m, dict) and "trend" in m), None
            )
        trend = module.get("trend") if isinstance(module, dict) else None
    if isinstance(trend, list):
        for item in trend:
            if not isinstance(item, dict):
                continue
            per = item.get("period")
            end = item.get("endDate")
            if isinstance(per, str) and per and isinstance(end, str) and end.strip():
                out[per] = end.strip()[:10]
    return out


def now_et() -> datetime:
    return datetime.now(ET)


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def dump_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")


def clean_val(x: Any) -> Any:
    if isinstance(x, dict):
        return {str(k): clean_val(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [clean_val(v) for v in x]
    if hasattr(x, "item"):
        try:
            x = x.item()
        except Exception:
            pass
    if isinstance(x, float) and (math.isnan(x) or math.isinf(x)):
        return None
    if isinstance(x, (datetime, date)):
        return x.isoformat()
    return x


def tracker_paths(workspace_dir: Path) -> dict[str, Path]:
    ws = workspace_dir.resolve()
    tr = ws / "research" / "tracker"
    return {
        "workspace": ws,
        "tracker": tr,
        "thresholds": tr / "thresholds.json",
        "seen": tr / "seen.json",
        "last_run": tr / "last_run.json",
        "bullbear_last_run": tr / "bullbear_last_run.json",
        "log": tr / "updates.log",
        "consensus": ws / "data" / "consensus",
        "company_json": ws / "data" / "company.json",
    }


DEFAULT_AE_SEARCH_IN = "title"


def _load_skill_default_thresholds() -> dict[str, Any]:
    raw = load_json(DEFAULT_THRESHOLDS_PATH, {})
    return raw if isinstance(raw, dict) else {}


def _alphaengine_capability_enabled(skill_cfg: dict[str, Any] | None = None) -> bool:
    """Whether the deployment's ``alphaengine`` capability is on for this skill.

    Read from the backend-assembled ``config/default-thresholds.json``
    (neutral flag ``_skip_sellside_library``), mirroring
    ``dalton-bullbear-tracker``'s backend-assembled config channel while
    keeping Core-visible config free of proprietary source names.
    """
    cfg = _load_skill_default_thresholds() if skill_cfg is None else skill_cfg
    if isinstance(cfg, dict) and cfg.get("_skip_sellside_library") is True:
        return False
    return True


def _enabled_internal_routes(skill_cfg: dict[str, Any] | None = None) -> list[str]:
    """Return internal routes enabled by deployment capabilities.

    Reads the backend-assembled allowlist ``_enabled_internal_routes`` (and
    optional ``_skip_internal_routes``) from ``config/default-thresholds.json``.
    """
    cfg = _load_skill_default_thresholds() if skill_cfg is None else skill_cfg
    routes = list(INTERNAL_ROUTES)
    if isinstance(cfg, dict):
        raw_enabled = cfg.get("_enabled_internal_routes")
        if isinstance(raw_enabled, list):
            allowed = {str(r).strip() for r in raw_enabled if str(r).strip()}
            routes = [r for r in routes if r in allowed]
        raw_skipped = cfg.get("_skip_internal_routes")
        if isinstance(raw_skipped, list):
            skipped = {str(r).strip() for r in raw_skipped if str(r).strip()}
            routes = [r for r in routes if r not in skipped]
    return routes


def _resolve_optional_internal_routes(skill_cfg: dict[str, Any] | None = None) -> list[str]:
    """Return optional internal routes (e.g. ``wechat-mp``) only when mounted and usable."""
    cfg = _load_skill_default_thresholds() if skill_cfg is None else skill_cfg
    skipped: set[str] = set()
    if isinstance(cfg, dict) and isinstance(cfg.get("_skip_internal_routes"), list):
        skipped = {str(r).strip() for r in cfg["_skip_internal_routes"] if str(r).strip()}
    ct = _load_connector_transport_helper()
    servers_cfg: dict[str, Any] | None = None
    if ct is not None and hasattr(ct, "load_mcp_servers_config"):
        servers_cfg, _ = ct.load_mcp_servers_config()
    can_check = ct is not None and hasattr(ct, "server_supports_tool") and servers_cfg is not None
    active: list[str] = []
    for route in OPTIONAL_INTERNAL_ROUTES:
        if route in skipped:
            continue
        srv = MIGRATED_ROUTE_TO_SERVER.get(route)
        if not srv or not can_check:
            continue
        if ct.server_supports_tool(
            srv,
            "search",
            required_params=OPTIONAL_SEARCH_TOOL_PARAMS,
            servers_cfg=servers_cfg,
        ):
            active.append(route)
    return active


def _extract_ae_doc_id_from_doc(doc_id: str, item: dict[str, Any] | None = None) -> str | None:
    """Extract canonical AlphaEngine doc_id shared across ``alphaengine:<id>`` and ``wxmp:<id>``."""
    if isinstance(item, dict):
        for key in ("original_document_id", "doc_id"):
            val = str(item.get(key) or "").strip()
            if val:
                for pref in ("alphaengine:", "wxmp:"):
                    if val.startswith(pref):
                        val = val[len(pref) :].strip()
                if val:
                    return val
        canon = str(item.get("canonical_id") or "").strip()
        if canon.startswith("alphaengine:") and canon[len("alphaengine:") :].strip():
            return canon[len("alphaengine:") :].strip()
    s = str(doc_id or "").strip()
    for pref in ("wxmp:", "alphaengine:"):
        if s.startswith(pref) and s[len(pref) :].strip():
            return s[len(pref) :].strip()
    return None


def _collect_seen_ae_doc_ids(seen: set[str]) -> set[str]:
    """Collect normalized AlphaEngine doc_ids already present in ``seen`` (only ``alphaengine:`` entries)."""
    out: set[str] = set()
    for raw in seen:
        s = str(raw or "").strip()
        if s.startswith("alphaengine:") and s[len("alphaengine:") :].strip():
            out.add(s[len("alphaengine:") :].strip())
    return out


def load_thresholds(workspace_dir: Path) -> dict[str, Any]:
    raw_base = load_json(DEFAULT_THRESHOLDS_PATH, {
        "eps_fy1_vs_last_pct": 1.0,
        "eps_fy1_vs_7d_pct": 2.0,
        "rev_fy1_or_q1_vs_last_pct": 0.7,
        "target_price_vs_last_pct": 2.0,
        "down_revisions_7d_min": 5,
        "price_1d_pct": 4.0,
        "price_5d_pct": 8.0,
        "any_new_sec_filing": True,
    })
    base = (
        {k: v for k, v in raw_base.items() if not str(k).startswith("_")}
        if isinstance(raw_base, dict)
        else {}
    )
    override_p = tracker_paths(workspace_dir)["thresholds"]
    override = load_json(override_p, {})
    if isinstance(override, dict):
        base.update(override)
    return base


def resolve_company_meta(ticker: str, workspace_dir: Path) -> dict[str, Any]:
    """从工作区 data/company.json 或 ../Home/dalton/coverage.yaml 获取别名与基准 ETF。"""
    t = ticker.upper().strip()
    meta: dict[str, Any] = {
        "ticker": t,
        "name": t,
        "aliases": [t],
        "benchmark": "QQQ",
        "sec_forms": list(DEFAULT_SEC_FORMS),
        "ae_search_in": DEFAULT_AE_SEARCH_IN,
    }
    comp_json = load_json(tracker_paths(workspace_dir)["company_json"], {})
    if isinstance(comp_json, dict):
        if comp_json.get("name"):
            meta["name"] = str(comp_json["name"])
        if isinstance(comp_json.get("benchmarks"), list) and comp_json["benchmarks"]:
            meta["benchmark"] = str(comp_json["benchmarks"][0])
        if isinstance(comp_json.get("aliases"), list) and comp_json["aliases"]:
            meta["aliases"] = [str(a) for a in comp_json["aliases"]]
        if "ae_search_in" in comp_json:
            meta["ae_search_in"] = str(comp_json.get("ae_search_in") or "").strip()
        elif "search_in" in comp_json:
            meta["ae_search_in"] = str(comp_json.get("search_in") or "").strip()

    # 尝试从 coverage.yaml 补充
    cov_candidates = [
        workspace_dir / "../Home/dalton/coverage.yaml",
        workspace_dir / "dalton/coverage.yaml",
        Path("config/dalton/coverage.yaml"),
    ]
    for cp in cov_candidates:
        if cp.exists():
            try:
                import yaml  # type: ignore
                cov = yaml.safe_load(cp.read_text(encoding="utf-8")) or {}
                for c in cov.get("companies") or []:
                    if str(c.get("ticker", "")).upper() == t:
                        meta["name"] = c.get("name") or meta["name"]
                        if isinstance(c.get("etfs"), list) and c["etfs"]:
                            meta["benchmark"] = str(c["etfs"][0])
                        als = (c.get("aliases") or {}).get("search_names") or []
                        if als:
                            meta["aliases"] = list(dict.fromkeys([t, meta["name"], *als]))
                        break
            except Exception:
                pass
            break

    if meta["name"] not in meta["aliases"]:
        meta["aliases"].append(meta["name"])
    return meta


def _compute_consensus_status(cons: dict[str, Any]) -> dict[str, Any]:
    """计算一致预期快照的原始 `currency`、`field_status`、`status`（ok|partial|error）与 `ok`。

    核心前四项（earnings_estimate, revenue_estimate, eps_trend, eps_revisions）全空或全错时
    `ok=False, status='error'`；核心项至少有一项 `ok`，但任一字段缺失/报错或 `implied_model`
    有告警/错误（如非 USD 币种跳过美元隐含模型）时 `ok=True, status='partial'`。
    """
    core_fields = ("earnings_estimate", "revenue_estimate", "eps_trend", "eps_revisions")
    base_fields = (*core_fields, "price_targets", "price")
    extra_fields = tuple(
        k for k in ("recommendations", "earnings_dates") if k in cons
    )
    all_fields = (*base_fields, *extra_fields)

    existing_fs = cons.get("field_status") if isinstance(cons.get("field_status"), dict) else {}
    field_status: dict[str, str] = {}
    for k in all_fields:
        if k in existing_fs and existing_fs[k] in ("ok", "empty", "error"):
            field_status[k] = str(existing_fs[k])
            continue
        val = cons.get(k)
        if isinstance(val, dict) and "error" in val:
            field_status[k] = "error"
        elif val:
            field_status[k] = "ok"
        else:
            field_status[k] = "empty"
    for k, v in existing_fs.items():
        if k not in field_status and isinstance(v, str):
            field_status[k] = v

    raw_currency = cons.get("currency")
    if not raw_currency:
        currencies_found: list[str] = []
        for tbl_name in ("earnings_estimate", "revenue_estimate"):
            tbl = cons.get(tbl_name)
            if isinstance(tbl, dict):
                for row in tbl.values():
                    if isinstance(row, dict) and row.get("currency"):
                        c_str = str(row["currency"]).strip()
                        if c_str and c_str not in currencies_found:
                            currencies_found.append(c_str)
        pt = cons.get("price_targets")
        if not currencies_found and isinstance(pt, dict) and pt.get("currency"):
            c_str = str(pt["currency"]).strip()
            if c_str:
                currencies_found.append(c_str)
        if len(currencies_found) == 1:
            raw_currency = currencies_found[0]
        elif len(currencies_found) > 1:
            raw_currency = "/".join(currencies_found)

    top_err = _extract_non_empty_error(cons)
    core_ok = any(field_status.get(k) == "ok" for k in core_fields) and not top_err
    model = cons.get("implied_model") if isinstance(cons.get("implied_model"), dict) else {}
    complete = (
        core_ok
        and all(v == "ok" for v in field_status.values())
        and not model.get("error")
        and not model.get("warnings")
    )

    explicit_status = str(cons.get("status") or "").strip().lower()
    if cons.get("ok") is False or explicit_status == "error" or not core_ok:
        ok = False
        status = "error"
    elif explicit_status in ("partial", "incomplete") or not complete:
        ok = True
        status = "partial"
    else:
        ok = True
        status = "ok"

    cons["currency"] = raw_currency
    cons["field_status"] = field_status
    cons["status"] = status
    cons["ok"] = ok
    if isinstance(cons.get("_meta"), dict):
        cons["_meta"]["currency"] = raw_currency
        cons["_meta"]["field_status"] = field_status
        cons["_meta"]["status"] = status
    return cons


def fetch_consensus_snapshot(ticker: str, benchmark: str = "QQQ") -> dict[str, Any]:
    """获取一致预期与价格位置快照（带 _meta、原始 currency、field_status 与 status）。"""
    fetched_at = now_et().isoformat()
    out: dict[str, Any] = {
        "_meta": {
            "route": "estimates",
            "fetched_at": fetched_at,
            "source": "Yahoo Finance via yfinance",
        },
        "ticker": ticker,
        "fetched_at": fetched_at,
        "source": "Yahoo Finance via yfinance",
        "currency": None,
        "earnings_estimate": {},
        "revenue_estimate": {},
        "eps_trend": {},
        "eps_revisions": {},
        "price_targets": {},
        "price": {},
    }
    try:
        import yfinance as yf  # type: ignore

        t = yf.Ticker(ticker)
        for field in ("earnings_estimate", "revenue_estimate", "eps_trend", "eps_revisions"):
            try:
                df = getattr(t, field, None)
                if df is not None and not getattr(df, "empty", True):
                    out[field] = clean_val(df.to_dict(orient="index"))
            except Exception as e:
                out[field] = {"error": str(e)[:200]}

        # 跨快照的预期修正要按真实期间对齐（同名 0q 可能已滚动到下一季度），
        # 把 Yahoo 原始 trend 里的 endDate 盖章进两张预期表；取不到就不盖，
        # compute_consensus_deltas 按"无期间信息"拒绝比较。
        period_ends = _extract_period_end_dates(t)
        for field in ("earnings_estimate", "revenue_estimate"):
            table = out.get(field)
            if isinstance(table, dict) and period_ends:
                for per, row in table.items():
                    if isinstance(row, dict) and period_ends.get(per):
                        row["period_end"] = period_ends[per]

        try:
            out["price_targets"] = clean_val(dict(t.analyst_price_targets or {}))
        except Exception as e:
            out["price_targets"] = {"error": str(e)[:200]}

        try:
            syms = list(dict.fromkeys([ticker, benchmark]))
            h = yf.download(syms, period="3mo", auto_adjust=False, progress=False)["Close"].dropna(how="all")
            if h is not None and len(h) >= 2:
                t_s = h[ticker].dropna() if hasattr(h, "columns") and ticker in h.columns else h.dropna()
                b_s = h[benchmark].dropna() if hasattr(h, "columns") and benchmark in h.columns else t_s
                last_p, prev_p = float(t_s.iloc[-1]), float(t_s.iloc[-2])
                five_p = float(t_s.iloc[-6]) if len(t_s) >= 6 else float(t_s.iloc[0])
                b_last, b_prev = float(b_s.iloc[-1]), float(b_s.iloc[-2])
                b_five = float(b_s.iloc[-6]) if len(b_s) >= 6 else float(b_s.iloc[0])
                high_3m = float(t_s.max())
                out["price"] = {
                    "as_of": t_s.index[-1].date().isoformat(),
                    "close": round(last_p, 2),
                    "chg_1d_pct": round((last_p / prev_p - 1.0) * 100.0, 2) if prev_p else None,
                    "chg_5d_pct": round((last_p / five_p - 1.0) * 100.0, 2) if five_p else None,
                    "benchmark": benchmark,
                    "bench_chg_1d_pct": round((b_last / b_prev - 1.0) * 100.0, 2) if b_prev else None,
                    "bench_chg_5d_pct": round((b_last / b_five - 1.0) * 100.0, 2) if b_five else None,
                    "high_3m": round(high_3m, 2),
                    "drawdown_from_3m_high_pct": round((last_p / high_3m - 1.0) * 100.0, 2) if high_3m else None,
                }
        except Exception as e:
            out["price"] = {"error": str(e)[:200]}
    except Exception as e:
        out["error"] = str(e)[:300]
    return _compute_consensus_status(out)


def compute_consensus_deltas(
    cur: dict[str, Any],
    prev: dict[str, Any] | None,
    thr: dict[str, Any],
    sec_new_count: int = 0,
) -> tuple[dict[str, Any], list[str]]:
    """计算一致预期变化百分比与自动提示（auto_flags）。"""
    deltas: dict[str, Any] = {}
    flags: list[str] = []

    def pct_diff(a: Any, b: Any) -> float | None:
        try:
            fa, fb = float(a), float(b)
            if fb == 0 or math.isnan(fa) or math.isnan(fb):
                return None
            return round((fa / fb - 1.0) * 100.0, 2)
        except (TypeError, ValueError):
            return None

    trend = cur.get("eps_trend") if isinstance(cur.get("eps_trend"), dict) else {}
    for per in ("0q", "+1q", "0y", "+1y"):
        row = trend.get(per) if isinstance(trend.get(per), dict) else {}
        deltas[f"eps_{per}_vs_7d_pct"] = pct_diff(row.get("current"), row.get("7daysAgo"))
        deltas[f"eps_{per}_vs_30d_pct"] = pct_diff(row.get("current"), row.get("30daysAgo"))

    revs = cur.get("eps_revisions") if isinstance(cur.get("eps_revisions"), dict) else {}
    rev_1y = revs.get("+1y") if isinstance(revs.get("+1y"), dict) else {}
    deltas["fy1_revisions_7d"] = {
        "up": rev_1y.get("upLast7days"),
        "down": rev_1y.get("downLast7Days"),
    }

    # 若 prev 存在且 fetched_at 与 cur 不同（排除周末/节假日未更新快照），计算对上次运行的变化。
    # 跨快照比较先按真实财报期间（period_end）对齐：同名 0q/+1q 在两份快照里可能已是
    # 不同季度（0q 从 3Q26 滚到 4Q26），同名直减会把期间滚动误报成预期上修/下修。
    # 对不齐（滚动、任一侧无期间信息）的期间不算 vs_last，对齐结果记入
    # deltas["period_alignment"] 供 packet 披露。
    if prev and prev.get("fetched_at") != cur.get("fetched_at"):
        top_cur_ccy = str(cur.get("currency") or "").strip().upper()
        top_prev_ccy = str(prev.get("currency") or "").strip().upper()
        period_alignment: dict[str, Any] = {}
        for table_key, prefix in (("earnings_estimate", "eps"), ("revenue_estimate", "rev")):
            cur_tbl = cur.get(table_key) if isinstance(cur.get(table_key), dict) else {}
            prev_tbl = prev.get(table_key) if isinstance(prev.get(table_key), dict) else {}
            alignment: dict[str, Any] = {}
            period_alignment[table_key] = alignment
            # 期间身份 =（粒度, 结束日）：Q4 与财年常共用一个结束日，跨粒度配对
            # 会把全年预期配到旧季度上，产生百分之几百的假修正。
            prev_by_period: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
            for prev_key, prev_row in prev_tbl.items():
                if not isinstance(prev_row, dict):
                    continue
                prev_end = _period_end_of(prev_row)
                prev_gran = _period_granularity(str(prev_key))
                if prev_end and prev_gran and (prev_gran, prev_end) not in prev_by_period:
                    prev_by_period[(prev_gran, prev_end)] = (str(prev_key), prev_row)
            for per in _PERIOD_KEYS:
                cur_row = cur_tbl.get(per) if isinstance(cur_tbl.get(per), dict) else {}
                cur_end = _period_end_of(cur_row)
                cur_gran = _period_granularity(per)
                delta_key = f"{prefix}_{per}_vs_last_pct"
                if cur_end is None or cur_gran is None:
                    alignment[per] = {"compare": "no_period_info", "side": "current"}
                    deltas[delta_key] = None
                    continue
                if not prev_by_period:
                    alignment[per] = {"compare": "no_period_info", "side": "previous"}
                    deltas[delta_key] = None
                    continue
                if (cur_gran, cur_end) not in prev_by_period:
                    # 期间滚动：本次 0q 的真实期间在上一份快照的任何键下都不存在
                    # （上一份是更早的季度/年度），不算修正，只标注。
                    rolled: dict[str, Any] = {"compare": "rolled", "cur_period_end": cur_end}
                    prev_same_key_row = (
                        prev_tbl.get(per) if isinstance(prev_tbl.get(per), dict) else {}
                    )
                    prev_same_end = _period_end_of(prev_same_key_row)
                    if prev_same_end:
                        rolled["prev_same_key_period_end"] = prev_same_end
                    alignment[per] = rolled
                    deltas[delta_key] = None
                    continue
                # 同粒度下同一真实期间在上一份里可能挂在别的相对键下（上一份的
                # +1q 就是本次滚动后的 0q）——对齐后比较才是真正的预期修正。
                matched_key, prev_row = prev_by_period[(cur_gran, cur_end)]
                matched: dict[str, Any] = {"compare": "matched", "period_end": cur_end}
                if matched_key != per:
                    matched["prev_key"] = matched_key
                alignment[per] = matched
                cur_ccy = str(cur_row.get("currency") or top_cur_ccy).strip().upper()
                prev_ccy = str(prev_row.get("currency") or top_prev_ccy).strip().upper()
                if cur_ccy and prev_ccy and cur_ccy != prev_ccy:
                    deltas[delta_key] = None
                    deltas["currency_mismatch"] = True
                else:
                    deltas[delta_key] = pct_diff(cur_row.get("avg"), prev_row.get("avg"))
        deltas["period_alignment"] = period_alignment

        cur_pt = (cur.get("price_targets") or {}).get("mean") if isinstance(cur.get("price_targets"), dict) else None
        prev_pt = (prev.get("price_targets") or {}).get("mean") if isinstance(prev.get("price_targets"), dict) else None
        deltas["target_price_vs_last_pct"] = pct_diff(cur_pt, prev_pt)
        deltas["last_run_snapshot_at"] = prev.get("fetched_at")
    elif prev and prev.get("fetched_at") == cur.get("fetched_at"):
        deltas["skipped_same_fetched_at"] = True

    def check_threshold(delta_key: str, thr_val: float, label: str) -> None:
        val = deltas.get(delta_key)
        if val is not None and abs(float(val)) >= float(thr_val):
            flags.append(f"{label} {float(val):+.2f}%（阈值 ±{thr_val}%）")

    eps_last_thr = float(thr.get("eps_fy1_vs_last_pct", 1.0))
    eps_7d_thr = float(thr.get("eps_fy1_vs_7d_pct", 2.0))
    rev_last_thr = float(thr.get("rev_fy1_or_q1_vs_last_pct", 0.7))
    pt_last_thr = float(thr.get("target_price_vs_last_pct", 2.0))
    down_min = int(thr.get("down_revisions_7d_min", 5))
    p1d_thr = float(thr.get("price_1d_pct", 4.0))
    p5d_thr = float(thr.get("price_5d_pct", 8.0))
    sec_flag_enabled = bool(thr.get("any_new_sec_filing", True))

    check_threshold("eps_+1y_vs_last_pct", eps_last_thr, "下一财年(+1y) EPS 较上次运行")
    check_threshold("eps_0y_vs_last_pct", eps_last_thr, "本财年(0y) EPS 较上次运行")
    check_threshold("eps_+1y_vs_7d_pct", eps_7d_thr, "下一财年(+1y) EPS 较 7 天前")
    check_threshold("rev_+1y_vs_last_pct", rev_last_thr, "下一财年(+1y) 收入较上次运行")
    check_threshold("rev_+1q_vs_last_pct", rev_last_thr, "下一季度(+1q) 收入较上次运行")
    check_threshold("target_price_vs_last_pct", pt_last_thr, "目标价均值较上次运行")

    down_cnt = (deltas.get("fy1_revisions_7d") or {}).get("down") or 0
    if isinstance(down_cnt, (int, float)) and down_cnt >= down_min:
        flags.append(f"下一财年 EPS 近 7 天下调 {int(down_cnt)} 家（阈值 >={down_min} 家）")

    p_info = cur.get("price") if isinstance(cur.get("price"), dict) else {}
    bench_sym = p_info.get("benchmark", "QQQ")
    c1d = p_info.get("chg_1d_pct")
    if c1d is not None and abs(float(c1d)) >= p1d_thr:
        b1d = p_info.get("bench_chg_1d_pct")
        b_str = f"（{bench_sym} {float(b1d):+.2f}%）" if b1d is not None else ""
        flags.append(f"股价 1 日涨跌 {float(c1d):+.2f}%{b_str}（阈值 ±{p1d_thr}%）")

    c5d = p_info.get("chg_5d_pct")
    if c5d is not None and abs(float(c5d)) >= p5d_thr:
        b5d = p_info.get("bench_chg_5d_pct")
        b_str = f"（{bench_sym} {float(b5d):+.2f}%）" if b5d is not None else ""
        flags.append(f"股价 5 日涨跌 {float(c5d):+.2f}%{b_str}（阈值 ±{p5d_thr}%）")

    if sec_flag_enabled and sec_new_count > 0:
        flags.append(f"发现 {sec_new_count} 份新 SEC filing")

    return deltas, flags


RESEARCHDATA_SERVER = "researchdata"
# researchdata 的两条调用路：HTTP 桥（DALTON_RESEARCHDATA_URL，显式覆盖）与沙箱内
# PTC 生成的包装模块 tools.researchdata（ExecuteCode 调 researchdata 的同一模块；
# Bash 工具在运行本脚本前会 export PYTHONPATH 与 PTC_WORKSPACE_CONFIG，所以这里
# 的 import 与代码单元里一样成立）。两条都不可用是配置错误，collect 启动时应报
# 一次 researchdata_transport_unconfigured，而不是让每个来源各失败一次。
RESEARCHDATA_TRANSPORT_UNCONFIGURED = "researchdata_transport_unconfigured"


def resolve_researchdata_transport() -> dict[str, Any]:
    """选定采集传输路：工作区已挂载专用连接器时直接就绪，否则回退至 DALTON_RESEARCHDATA_URL 或 legacy tools.researchdata。

    Returns:
        {"mode": "dedicated"|"bridge"|"wrapper"|None, "call": url或callable, "error": 不可用原因}。
    """
    config_path = os.environ.get(
        "PTC_WORKSPACE_CONFIG", ".agents/tools/mcp_client_config.json"
    )
    dedicated_servers = {
        "dalton_alphaengine",
        "dalton_company_wiki",
        "dalton_guidepoint",
        "dalton_sales_notes",
        "dalton_tmtb",
        "dalton_funda_ai",
        "dalton_sec",
        "dalton_macro",
        "dalton_estimates",
        "dalton_cnhk",
        "dalton_market_regime",
        "dalton_community",
        "dalton_office",
    }
    if _enabled_internal_routes():
        dedicated_servers.add("dalton_research_all")
    try:
        import mcp_client as mcp_client_module  # type: ignore
    except Exception:  # noqa: BLE001
        mcp_client_module = None
    flagged = (
        getattr(mcp_client_module, "call_mcp_tool_with_error_flag", None)
        if mcp_client_module is not None
        else None
    )
    try:
        with open(config_path, encoding="utf-8") as fh:
            cfg_probe = json.load(fh)
        if (
            isinstance(cfg_probe, dict)
            and isinstance(cfg_probe.get("servers"), dict)
            and RESEARCHDATA_SERVER not in cfg_probe["servers"]
            and (set(cfg_probe["servers"].keys()) & dedicated_servers)
            and callable(flagged)
        ):
            return {"mode": "dedicated", "call": flagged, "error": ""}
    except (OSError, ValueError):
        pass

    bridge_url = os.environ.get("DALTON_RESEARCHDATA_URL", "").strip()
    if bridge_url:
        return {"mode": "bridge", "call": bridge_url, "error": ""}

    try:
        from tools import researchdata as wrapper  # type: ignore
    except Exception as e:  # noqa: BLE001 - import 失败的任何形态都是"包装模块不可用"
        return {
            "mode": None,
            "call": None,
            "error": f"无法导入沙箱包装模块 tools.{RESEARCHDATA_SERVER}（{str(e)[:200]}）",
        }
    if mcp_client_module is None:
        return {
            "mode": None,
            "call": None,
            "error": "沙箱缺少 mcp_client 运行时，包装模块无法调用 MCP",
        }
    # 配置读不到时不能认为包装模块可用：没有它，启用集合未知、每次调用都会
    # 在运行时里失败——启动即报配置错误，而不是 7 个来源各失败一次。
    try:
        with open(config_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except OSError as e:
        return {
            "mode": None,
            "call": None,
            "error": f"无法读取工作区 MCP 配置（{config_path}）：{str(e)[:160]}",
        }
    except ValueError as e:
        return {
            "mode": None,
            "call": None,
            "error": f"工作区 MCP 配置不可解析（{config_path}）：{str(e)[:160]}",
        }
    # 合法 JSON 但结构不对（顶层非对象、servers 显式给了非对象）同样是配置错误：
    # 不能让 AttributeError 冒出来，也不能继续认为包装模块可用。
    if not isinstance(cfg, dict) or ("servers" in cfg and not isinstance(cfg["servers"], dict)):
        return {
            "mode": None,
            "call": None,
            "error": (
                f"工作区 MCP 配置结构不对（{config_path}）："
                "顶层须为 JSON 对象、servers 须为对象映射"
            ),
        }
    enabled = set((cfg.get("servers") or {}).keys())
    if RESEARCHDATA_SERVER not in enabled:
        return {
            "mode": None,
            "call": None,
            "error": f"工作区未启用 {RESEARCHDATA_SERVER} MCP 服务器（{config_path}）",
        }
    # 优先用保留 MCP isError 标志的入口（运行时随本仓库发布）；旧运行时里没有
    # 它时退回 _call_mcp_tool（值里看不到错误标志，只能靠 error 字段判错）。
    flagged = getattr(mcp_client_module, "call_mcp_tool_with_error_flag", None)
    if callable(flagged):
        return {"mode": "wrapper", "call": flagged, "error": ""}
    call_fn = getattr(wrapper, "_call_mcp_tool", None)
    if not callable(call_fn):
        return {
            "mode": None,
            "call": None,
            "error": f"tools.{RESEARCHDATA_SERVER} 模块缺少 _call_mcp_tool",
        }
    return {"mode": "wrapper", "call": call_fn, "error": ""}


def _extract_non_empty_error(obj: dict[str, Any]) -> str | None:
    """提取字典中非空的 error 字段文本；空串、None、False 不算错误。"""
    raw_err = obj.get("error")
    if raw_err is None or raw_err is False:
        return None
    if isinstance(raw_err, str):
        stripped = raw_err.strip()
        return stripped or None
    if isinstance(raw_err, (dict, list)):
        return json.dumps(raw_err, ensure_ascii=False) if raw_err else None
    text = str(raw_err).strip()
    return text or None


def _extract_mcp_content_error_text(obj: dict[str, Any]) -> str | None:
    """当 MCP 原始包返回 content 文本块时提取其中的错误文本。"""
    content = obj.get("content")
    if not isinstance(content, list):
        return None
    for item in content:
        if isinstance(item, dict):
            text = str(item.get("text") or "").strip()
            if text:
                return text
    return None


def _normalize_dict_result(
    value: dict[str, Any],
    *,
    outer_is_error: bool = False,
    default_error: str = "wrapper_call_failed",
) -> dict[str, Any]:
    structured = (
        value.get("structuredContent")
        if isinstance(value.get("structuredContent"), dict)
        else None
    )
    err_from_value = _extract_non_empty_error(value) or (
        _extract_non_empty_error(structured) if structured else None
    )
    mcp_error = bool(
        outer_is_error
        or value.get("isError") is True
        or value.get("is_error") is True
        or (
            structured
            and (
                structured.get("isError") is True
                or structured.get("is_error") is True
            )
        )
    )
    payload_ok = (
        value.get("ok")
        if "ok" in value
        else (structured.get("ok") if structured else None)
    )
    raw_status = value.get("status") or (
        structured.get("status") if structured else None
    )
    status_str = str(raw_status or "").strip()
    is_ok = (
        not mcp_error
        and err_from_value is None
        and payload_ok is not False
        and status_str not in ("error", "failed")
    )
    if is_ok:
        err_msg = None
        final_status = status_str or "ok"
    else:
        reason = value.get("reason") or (
            structured.get("reason") if structured else None
        )
        message = value.get("message") or (
            structured.get("message") if structured else None
        )
        content_err = _extract_mcp_content_error_text(value)
        err_msg = str(
            err_from_value
            or reason
            or message
            or content_err
            or (status_str if status_str and status_str != "ok" else "")
            or default_error
        )
        final_status = (
            status_str if status_str and status_str != "ok" else "error"
        )
    return {
        "ok": is_ok,
        "status": final_status,
        "error": err_msg,
        "data": value,
    }


def _call_wrapper(call_fn: Any, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """经包装模块调用一个 researchdata 工具，返回与 HTTP 桥路径同构的结果。

    call_fn 是运行时的 call_mcp_tool_with_error_flag 时返回 (is_error, value)：
    MCP isError=true 的应答解包后值里没有错误标志（如 {"message": "unauthorized"}），
    is_error 是唯一判据，为真即失败并保留值里的错误文本。"""
    try:
        result = call_fn(RESEARCHDATA_SERVER, tool_name, arguments)
    except Exception as e:  # noqa: BLE001 - MCP 调用失败按来源失败记录，不让脚本崩溃
        return {"ok": False, "status": "exception", "error": str(e)[:300]}
    is_error = False
    value = result
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], bool):
        is_error, value = result
    if isinstance(value, str):
        raw_text = value.strip()
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {
                "ok": False,
                "status": "empty_bridge_content",
                "error": raw_text[:300] if raw_text else "wrapper returned non-JSON text",
            }
    if isinstance(value, dict):
        return _normalize_dict_result(
            value, outer_is_error=is_error, default_error="wrapper_call_failed"
        )
    return {
        "ok": False,
        "status": "invalid_format",
        "error": f"wrapper returned non-dict result ({type(value).__name__}): {str(value)[:200]}",
        "data": clean_val(value),
    }


def _call_bridge_http(
    bridge_url: str,
    tool_name: str,
    arguments: dict[str, Any],
    timeout: int,
) -> dict[str, Any]:
    """经 DALTON_RESEARCHDATA_URL 指向的 HTTP 桥调用 researchdata 工具。"""
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": tool_name,
            "arguments": arguments,
        },
    }
    req = urllib.request.Request(
        bridge_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8", "replace"))
        if isinstance(raw, dict) and raw.get("error"):
            return {"ok": False, "status": "rpc_error", "error": str(raw.get("error"))}
        res = raw.get("result") or {}
        content = res.get("content") or []
        if content and isinstance(content[0], dict) and content[0].get("text"):
            data = json.loads(content[0]["text"])
            if isinstance(data, dict):
                return _normalize_dict_result(
                    data,
                    outer_is_error=bool(res.get("isError", False)),
                    default_error="bridge_call_failed",
                )
            return {
                "ok": False,
                "status": "invalid_format",
                "error": f"bridge returned non-dict result ({type(data).__name__})",
                "data": clean_val(data),
            }
        if isinstance(res, dict) and (
            res.get("isError") is True
            or isinstance(res.get("structuredContent"), dict)
            or _extract_non_empty_error(res)
        ):
            return _normalize_dict_result(
                res,
                outer_is_error=bool(res.get("isError", False)),
                default_error="bridge_call_failed",
            )
        return {"ok": False, "status": "empty_bridge_content", "error": str(raw.get("error") or "empty_bridge_content")}
    except Exception as e:
        return {"ok": False, "status": "exception", "error": str(e)[:300]}


def _load_connector_transport_helper() -> Any | None:
    import importlib.util

    helper_path = (
        Path(__file__).resolve().parents[2]
        / "dalton-conventions"
        / "scripts"
        / "connector_transport.py"
    )
    if not helper_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("_dalton_connector_transport", helper_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _resolve_dedicated_server_for_call(
    tool_name: str,
    arguments: dict[str, Any],
) -> tuple[str | None, str | None, dict[str, Any]]:
    """Map a legacy (tool_name, arguments) call to a Batch 3 dedicated MCP server when its tool & params are available."""
    ct = _load_connector_transport_helper()
    if ct is None:
        return None, None, {}
    return ct.resolve_dedicated_for_legacy_call(tool_name, arguments)


def _try_dedicated_connector_call(
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any] | None:
    """Invoke a mounted Batch 3 dedicated MCP connector when it exposes the required tool and parameters."""
    server, mapped_tool, mapped_args = _resolve_dedicated_server_for_call(tool_name, arguments)
    if not server or not mapped_tool:
        return None
    try:
        import mcp_client as mcp_client_module  # type: ignore
    except Exception:  # noqa: BLE001
        return None
    call_fn = getattr(mcp_client_module, "call_mcp_tool_with_error_flag", None)
    if not callable(call_fn):
        return None
    try:
        result = call_fn(server, mapped_tool, mapped_args)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": "exception", "error": str(exc)[:300]}
    is_error = False
    value = result
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], bool):
        is_error, value = result
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {
                "ok": False,
                "status": "empty_bridge_content",
                "error": value.strip()[:300] or "wrapper returned non-JSON text",
            }
    if isinstance(value, dict):
        return _normalize_dict_result(
            value, outer_is_error=is_error, default_error="wrapper_call_failed"
        )
    return {
        "ok": False,
        "status": "invalid_format",
        "error": f"wrapper returned non-dict result ({type(value).__name__}): {str(value)[:200]}",
        "data": clean_val(value),
    }


def _call_dedicated_connector(
    server_name: str,
    mcp_tool: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """直接调用独立 MCP 连接器（不回退到 legacy researchdata）。"""
    ct = _load_connector_transport_helper()
    if ct is not None and hasattr(ct, "call_dedicated_connector"):
        return ct.call_dedicated_connector(server_name, mcp_tool, arguments)
    try:
        import mcp_client as mcp_client_module  # type: ignore
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "status": RESEARCHDATA_TRANSPORT_UNCONFIGURED,
            "error": f"沙箱缺少 mcp_client 运行时（{str(exc)[:200]}）",
        }
    call_fn = getattr(mcp_client_module, "call_mcp_tool_with_error_flag", None)
    if not callable(call_fn):
        return {
            "ok": False,
            "status": RESEARCHDATA_TRANSPORT_UNCONFIGURED,
            "error": f"mcp_client 缺少 call_mcp_tool_with_error_flag，无法调用 {server_name}.{mcp_tool}",
        }
    try:
        result = call_fn(server_name, mcp_tool, arguments)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": "exception", "error": str(exc)[:300]}
    is_error = False
    value = result
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], bool):
        is_error, value = result
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {
                "ok": False,
                "status": "empty_bridge_content",
                "error": value.strip()[:300] or "wrapper returned non-JSON text",
            }
    if isinstance(value, dict):
        return _normalize_dict_result(
            value, outer_is_error=is_error, default_error="wrapper_call_failed"
        )
    return {
        "ok": False,
        "status": "invalid_format",
        "error": f"wrapper returned non-dict result ({type(value).__name__}): {str(value)[:200]}",
        "data": clean_val(value),
    }


def call_bridge_jsonrpc(tool_name: str, arguments: dict[str, Any], timeout: int = 120) -> dict[str, Any]:
    """按来源选择实际入口：专用连接器最高优先（`<server>.<tool>` 或 `connector_transport` 映射），仅在专用连接器缺席时回退至 `DALTON_RESEARCHDATA_URL` 或 legacy `researchdata`。"""
    if "." in tool_name:
        server_name, mcp_tool = tool_name.split(".", 1)
        return _call_dedicated_connector(server_name, mcp_tool, arguments)
    dedicated_res = _try_dedicated_connector_call(tool_name, arguments)
    if dedicated_res is not None:
        return dedicated_res
    if os.environ.get("DALTON_RESEARCHDATA_URL", "").strip():
        return _call_bridge_http(
            os.environ["DALTON_RESEARCHDATA_URL"].strip(), tool_name, arguments, timeout
        )
    transport = resolve_researchdata_transport()
    if transport["mode"] == "bridge":
        return _call_bridge_http(transport["call"], tool_name, arguments, timeout)
    if transport["mode"] == "wrapper":
        return _call_wrapper(transport["call"], tool_name, arguments)
    return {
        "ok": False,
        "status": RESEARCHDATA_TRANSPORT_UNCONFIGURED,
        "error": transport["error"] or RESEARCHDATA_TRANSPORT_UNCONFIGURED,
    }


def build_guidepoint_query(meta: dict[str, Any]) -> str:
    """构造 Guidepoint 检索词：合并公司名与 ticker（去重）。"""
    ticker = str(meta.get("ticker") or "").strip()
    name = str(meta.get("name") or "").strip()
    parts = [p for p in dict.fromkeys([ticker, name]) if p]
    return " ".join(parts) or ticker


# 预算单位：MAX_CURSOR_PAGES 是单窗口翻页请求数上限，MAX_AE_REQUESTS_PER_QUERY 是单查询
# 每轮向 bridge 发出的总检索请求数上限；每次请求 limit 固定为 AE_PAGE_LIMIT（20）。
# 一次 bridge 请求在 MCP 侧通常对应一页上游请求，去重过滤后可能多翻。
MAX_CURSOR_PAGES = 5
MAX_AE_REQUESTS_PER_QUERY = 40
AE_PAGE_LIMIT = 20
AE_LOOKBACK_DAYS = 3
AE_MAX_BACKLOG_DAYS = 5
MAX_AE_BACKLOG_DAYS = AE_MAX_BACKLOG_DAYS


def _normalize_ae_search_in(raw: Any) -> str | None:
    val = str(raw or "").strip()
    return val or None


def _format_ae_backlog_note(
    skip_since: str,
    skip_until: str,
    max_backlog_days: int = AE_MAX_BACKLOG_DAYS,
) -> str:
    return (
        f"AlphaEngine 积压超过 {max_backlog_days} 天，"
        f"已跳过 {skip_since} 至 {skip_until}，"
        "未逐日采集；需要时可按标题检索补看"
    )


def build_internal_route_request(
    route: str,
    meta: dict[str, Any],
    since: str,
    until: str,
) -> tuple[str, dict[str, Any]]:
    """构造六个研究来源的请求参数：已迁移的 5 个来源直接指向独立连接器，alphaengine 保持 researchdata。"""
    aliases = meta.get("aliases") or [meta.get("ticker") or "", meta.get("name") or ""]
    query_str = " ".join(str(a) for a in aliases if a).strip() or str(meta.get("ticker") or "")

    if route == "company-wiki":
        return (
            "dalton_company_wiki.list",
            {
                "limit": 50,
                "params": {"indexed_since": since, "media": "text"},
            },
        )
    if route == "guidepoint":
        return (
            "dalton_guidepoint.search_library",
            {
                "query": build_guidepoint_query(meta),
                "start": since,
                "end": until,
                "limit": 20,
            },
        )
    if route == "alphaengine":
        ae_start = (date.fromisoformat(since) - timedelta(days=AE_LOOKBACK_DAYS)).isoformat()
        ae_params: dict[str, Any] = {"sort": "relevance"}
        if "ae_search_in" in meta:
            search_in = _normalize_ae_search_in(meta.get("ae_search_in"))
        elif "search_in" in meta:
            search_in = _normalize_ae_search_in(meta.get("search_in"))
        else:
            search_in = DEFAULT_AE_SEARCH_IN
        if search_in:
            ae_params["search_in"] = search_in
        return (
            "research",
            {
                "route": "alphaengine",
                "operation": "search_library",
                "query": str(meta.get("name") or meta.get("ticker") or ""),
                "start": ae_start,
                "end": until,
                "limit": AE_PAGE_LIMIT,
                "params": ae_params,
            },
        )
    if route in ("sales-notes", "tmtb", "funda-ai", "wechat-mp"):
        server_name = MIGRATED_ROUTE_TO_SERVER[route]
        return (
            f"{server_name}.search",
            {
                "query": query_str,
                "start": since,
                "end": until,
                "limit": 40,
                "params": {"media": "text", "search_mode": "keyword"},
            },
        )
    raise ValueError(f"Unsupported internal route: {route}")


def build_sec_filing_request(ticker: str, form: str, limit: int = 5) -> tuple[str, dict[str, Any]]:
    """构造 SEC list-filings 请求的 (tool_name, arguments)。"""
    return (
        "finance",
        {
            "route": "sec",
            "operation": "list-filings",
            "ticker": ticker,
            "form": form,
            "limit": limit,
        },
    )


def _extract_route_page_info(data: Any) -> dict[str, Any]:
    """从 bridge 响应（含 MCP 代理 structuredContent / data 嵌套层）提取分页元数据（cursor / has_more / total_upstream / returned）。"""
    default_info: dict[str, Any] = {
        "cursor": None,
        "has_more": False,
        "total_upstream": None,
        "returned": None,
    }
    if not isinstance(data, dict):
        return default_info

    def _pick_from_dict(d: dict[str, Any]) -> dict[str, Any] | None:
        if any(k in d for k in ("has_more", "cursor", "total_upstream", "returned", "results")):
            raw_cur = d.get("cursor")
            cur_str = str(raw_cur).strip() if raw_cur is not None and str(raw_cur).strip() else None
            return {
                "cursor": cur_str,
                "has_more": bool(d.get("has_more")) if "has_more" in d else False,
                "total_upstream": d.get("total_upstream"),
                "returned": d.get("returned"),
            }
        return None

    sc = data.get("structuredContent")
    if isinstance(sc, dict):
        picked = _pick_from_dict(sc)
        if picked is not None:
            return picked

    inner = data.get("data")
    if isinstance(inner, dict):
        inner_sc = inner.get("structuredContent")
        if isinstance(inner_sc, dict):
            picked = _pick_from_dict(inner_sc)
            if picked is not None:
                return picked
        content = inner.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    try:
                        parsed = json.loads(block["text"])
                        if isinstance(parsed, dict):
                            nested_info = _extract_route_page_info(parsed)
                            if (
                                nested_info.get("has_more")
                                or nested_info.get("cursor") is not None
                                or nested_info.get("total_upstream") is not None
                            ):
                                return nested_info
                    except Exception:
                        continue
        picked = _pick_from_dict(inner)
        if picked is not None:
            return picked

    picked = _pick_from_dict(data)
    return picked if picked is not None else default_info


def _extract_route_items_with_page_info(
    data: Any,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """同时返回条目列表与分页元数据 `(items, page_info)`。"""
    return _extract_route_items(data), _extract_route_page_info(data)


def _extract_route_items(
    data: Any, *, include_page_info: bool = False
) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], dict[str, Any]]:
    """从 bridge 响应（含 MCP 代理 structuredContent / data 嵌套层）提取条目列表；当 `include_page_info=True` 时同时返回分页元数据。"""
    items: list[dict[str, Any]] = []
    if isinstance(data, list):
        items = [x for x in data if isinstance(x, dict)]
        return (items, _extract_route_page_info(data)) if include_page_info else items
    if not isinstance(data, dict):
        return ([], _extract_route_page_info(data)) if include_page_info else []
    for key in ("results", "items", "documents", "rows"):
        val = data.get(key)
        if isinstance(val, list):
            items = [x for x in val if isinstance(x, dict)]
            return (items, _extract_route_page_info(data)) if include_page_info else items
    sc = data.get("structuredContent")
    if isinstance(sc, dict):
        for key in ("results", "data", "items", "documents"):
            val = sc.get(key)
            if isinstance(val, list):
                items = [x for x in val if isinstance(x, dict)]
                return (items, _extract_route_page_info(data)) if include_page_info else items
    inner = data.get("data")
    if isinstance(inner, list):
        items = [x for x in inner if isinstance(x, dict)]
        return (items, _extract_route_page_info(data)) if include_page_info else items
    if isinstance(inner, dict):
        nested_items = _extract_route_items(inner)
        if isinstance(nested_items, list) and nested_items:
            return (nested_items, _extract_route_page_info(data)) if include_page_info else nested_items
        content = inner.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    try:
                        parsed = json.loads(block["text"])
                        nested = _extract_route_items(parsed)
                        if isinstance(nested, list) and nested:
                            return (nested, _extract_route_page_info(data)) if include_page_info else nested
                    except Exception:
                        continue
    return ([], _extract_route_page_info(data)) if include_page_info else []


def _is_bridge_no_match(res: dict[str, Any], data: dict[str, Any]) -> bool:
    """桥接已分类的"没有匹配"：error_category 标"没有匹配"，或 error 文本带
    "[没有匹配]" 前缀（桥接 _apply_error_and_empty_contract 的两类标记之一）。
    这是上游答了的空结果，不是取数失败；超时/权限/解析错误不在其中。"""
    if str(data.get("error_category") or "").strip() == "没有匹配":
        return True
    return str(res.get("error") or "").lstrip().startswith("[没有匹配]")


def _extract_route_warnings_and_status(
    res: dict[str, Any], data: dict[str, Any]
) -> tuple[Any, list[str]]:
    """从桥接响应（含 MCP 代理 structuredContent / data 嵌套层）提取真实 `status` 与 `warnings`。"""
    status_val: Any = None
    warnings: list[str] = []

    def _visit(d: Any) -> None:
        nonlocal status_val
        if not isinstance(d, dict):
            return
        st = d.get("status")
        if isinstance(st, str) and st.strip() and (
            st.strip().lower() in ("partial", "incomplete", "error") or status_val is None
        ):
            status_val = st.strip()
        raw_w = d.get("warnings")
        if isinstance(raw_w, list):
            for w in raw_w:
                if w is not None and str(w).strip() and str(w).strip() not in warnings:
                    warnings.append(str(w).strip())

    _visit(res)
    _visit(data)
    if isinstance(data, dict):
        _visit(data.get("structuredContent"))
        inner = data.get("data")
        if isinstance(inner, dict):
            _visit(inner)
            _visit(inner.get("structuredContent"))
            content = inner.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and isinstance(block.get("text"), str):
                        try:
                            parsed = json.loads(block["text"])
                            if isinstance(parsed, dict):
                                _visit(parsed)
                        except Exception:
                            continue
    return status_val, warnings


def _normalize_guidepoint_doc_id(r: dict[str, Any]) -> str | None:
    """将 Guidepoint 文档 ID 规范化为与 seen.json 一致的 `guidepoint:<id>`。"""
    raw = str(
        r.get("document_id")
        or r.get("id")
        or r.get("transcript_id")
        or r.get("doc_id")
        or ""
    ).strip()
    if not raw:
        for field in ("snippet", "summary", "title", "transcript_name"):
            m = _GP_LIBRARY_TS_RE.search(str(r.get(field) or ""))
            if m:
                raw = m.group(1)
                break
    if not raw:
        return None
    m = _GP_LIBRARY_TS_RE.search(raw)
    if m:
        raw = m.group(1)
    if raw.startswith("guidepoint:"):
        return raw
    return f"guidepoint:{raw}"


def _is_source_status_incomplete(st: dict[str, Any]) -> bool:
    """判断单个来源的状态记录是否处于“未完成”（如翻满页上限仍有 has_more、翻页中断或显式标记 incomplete）。"""
    if bool(st.get("incomplete")):
        return True
    if st.get("completed") is False:
        return True
    if bool(st.get("has_more")):
        return True
    st_val = str(st.get("status") or "").strip().lower()
    return st_val in ("incomplete", "未完成", "partial")


def summarize_source_failures(
    internal_data: dict[str, Any],
    ae_data: dict[str, Any] | None = None,
    sec_data: dict[str, Any] | None = None,
    consensus_data: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """汇总所有 ok=False 或未完成（incomplete / partial）的取数来源及原因，供短路门禁与 packet/汇总输出使用。"""
    failures: list[dict[str, str]] = []
    seen_sources: set[str] = set()
    int_status = (internal_data or {}).get("status") or {}
    if isinstance(int_status, dict):
        for route, st in int_status.items():
            if not isinstance(st, dict):
                continue
            if str(route) in OPTIONAL_INTERNAL_ROUTE_SET or st.get("optional") is True:
                continue
            if not st.get("ok", False) or _is_source_status_incomplete(st):
                reason = str(
                    st.get("error")
                    or st.get("incomplete_reason")
                    or ("未完成" if _is_source_status_incomplete(st) else "")
                    or st.get("status")
                    or "unknown_error"
                )
                failures.append({"source": str(route), "error": reason})
                seen_sources.add(str(route))

    ae_status = (ae_data or {}).get("status") or []
    if isinstance(ae_status, list) and "alphaengine" not in seen_sources:
        for st in ae_status:
            if not isinstance(st, dict) or st.get("skipped"):
                continue
            if not st.get("ok", False) or _is_source_status_incomplete(st):
                reason = str(
                    st.get("error")
                    or st.get("incomplete_reason")
                    or ("未完成" if _is_source_status_incomplete(st) else "")
                    or st.get("status")
                    or "unknown_error"
                )
                failures.append({"source": "alphaengine", "error": reason})
                seen_sources.add("alphaengine")
                break

    sec_status = (sec_data or {}).get("status") or []
    if isinstance(sec_status, list):
        failed_forms = [
            f"{st.get('form')}:{st.get('error') or st.get('incomplete_reason') or st.get('status') or 'failed'}"
            for st in sec_status
            if isinstance(st, dict) and (not st.get("ok", False) or _is_source_status_incomplete(st))
        ]
        if failed_forms:
            failures.append({"source": "sec", "error": "; ".join(failed_forms)})

    if isinstance(consensus_data, dict):
        cons_eval = _compute_consensus_status(dict(consensus_data))
        cons_ok = bool(cons_eval.get("ok", False))
        cons_status = str(cons_eval.get("status") or "").strip().lower()
        if not cons_ok or cons_status in ("error", "partial", "incomplete"):
            fs = cons_eval.get("field_status") if isinstance(cons_eval.get("field_status"), dict) else {}
            non_ok_fields = [f"{k}={v}" for k, v in fs.items() if v != "ok"]
            model = cons_eval.get("implied_model") if isinstance(cons_eval.get("implied_model"), dict) else {}
            model_warns = model.get("warnings") if isinstance(model.get("warnings"), list) else []
            detail_parts = []
            if cons_eval.get("error"):
                detail_parts.append(str(cons_eval["error"]))
            if non_ok_fields:
                detail_parts.append(f"field_status({', '.join(non_ok_fields)})")
            if model.get("error"):
                detail_parts.append(f"implied_model.error={model['error']}")
            if model_warns:
                detail_parts.append(f"implied_model.warnings={'; '.join(str(w) for w in model_warns)}")
            detail_str = "; ".join(detail_parts) or cons_status or "incomplete"
            failures.append({"source": "estimates", "error": f"{cons_status}: {detail_str}"})

    return failures


def summarize_optional_source_warnings(
    internal_data: dict[str, Any] | None,
) -> list[dict[str, str]]:
    """汇总可选来源（如 wechat-mp）的失败或未完成警告，不计入 failed_sources。"""
    warnings: list[dict[str, str]] = []
    int_status = (internal_data or {}).get("status") or {}
    if not isinstance(int_status, dict):
        return warnings
    for route, st in int_status.items():
        if not isinstance(st, dict):
            continue
        if str(route) not in OPTIONAL_INTERNAL_ROUTE_SET and st.get("optional") is not True:
            continue
        if not st.get("ok", False) or _is_source_status_incomplete(st):
            reason = str(
                st.get("error")
                or st.get("incomplete_reason")
                or ("未完成" if _is_source_status_incomplete(st) else "")
                or st.get("status")
                or "unknown_error"
            )
            warnings.append({"source": str(route), "warning": reason})
    return warnings


def _has_ae_skipped_backlog(
    internal_data: dict[str, Any] | None,
    ae_data: dict[str, Any] | None,
) -> bool:
    """判断本轮 AlphaEngine 是否发生积压跳跃（须披露跳过日期段，不走静默短路）。"""
    int_status = (internal_data or {}).get("status") or {}
    if isinstance(int_status, dict):
        ae_st = int_status.get("alphaengine")
        if isinstance(ae_st, dict):
            if isinstance(ae_st.get("skipped_backlog"), dict):
                return True
            st_state = ae_st.get("ae_state")
            if isinstance(st_state, dict) and isinstance(st_state.get("skipped_backlog"), dict):
                return True
    ae_status = (ae_data or {}).get("status") or []
    if isinstance(ae_status, list):
        for st in ae_status:
            if not isinstance(st, dict):
                continue
            if isinstance(st.get("skipped_backlog"), dict):
                return True
            st_state = st.get("ae_state")
            if isinstance(st_state, dict) and isinstance(st_state.get("skipped_backlog"), dict):
                return True
    return False


def can_short_circuit(
    *,
    auto_flags: list[str],
    internal_data: dict[str, Any],
    ae_data: dict[str, Any],
    sec_data: dict[str, Any],
    consensus_data: dict[str, Any] | None = None,
) -> bool:
    """短路判断：要求所有来源（含一致预期）都 ok:true 且完整、未跳过积压，auto_flags 为空，且所有来源都是 0 新增。"""
    if summarize_source_failures(internal_data, ae_data, sec_data, consensus_data):
        return False
    if _has_ae_skipped_backlog(internal_data, ae_data):
        return False
    if auto_flags:
        return False
    core_internal_new = sum(
        1
        for did, info in ((internal_data or {}).get("new") or {}).items()
        if not (
            str(did).startswith("wxmp:")
            or (isinstance(info, dict) and str(info.get("route") or "") in OPTIONAL_INTERNAL_ROUTE_SET)
        )
    )
    total_new = (
        core_internal_new
        + len((ae_data or {}).get("new") or {})
        + len((sec_data or {}).get("new") or {})
    )
    return total_new == 0


def _is_cursor_invalid_error(res: dict[str, Any], data: dict[str, Any]) -> bool:
    """游标不可复用的两类错误（researchdata_bridge 的既有分类）：
    e_cursor_expired（已失效或过期）与 e_cursor_filter_mismatch（翻页筛选条件
    与签发时不一致——日期窗口、查询词任一变化都会触发，生产契约见
    dalton-conventions/references/evidence-and-sources.md §15）。两者都要求
    丢弃 cursor 从窗口起点重查、禁止重复提交旧 cursor。"""
    code = str(data.get("error_code") or "").strip().lower()
    text = str(res.get("error") or data.get("error") or "").strip().lower()
    for token in ("e_cursor_expired", "e_cursor_filter_mismatch"):
        if token in code or token in text:
            return True
    return "已失效或过期" in text or "保持与上一页完全相同的" in text


def _coerce_iso_day(raw: Any) -> str | None:
    """将日期值规范化为 YYYY-MM-DD；非法值返回 None。"""
    if not isinstance(raw, str):
        return None
    s = raw.strip()[:10]
    if not s:
        return None
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        return None


def _day_shift(day_str: str, delta_days: int) -> str:
    """对 YYYY-MM-DD 日期字符串增减天数。"""
    return (date.fromisoformat(day_str) + timedelta(days=delta_days)).isoformat()


def _migrate_ae_covered_until(
    ae_covered_until: Any,
    ae_resume: Any,
) -> str | None:
    """统一迁移覆盖边界（包含式：这一天及之前都已扫完）。

    旧格式状态含 ``resume.window.since``（尚未扫过的包含式起点）时，先换算为
    ``since - 1 天`` 再与现有 ``ae_covered_until`` 取较早者，旧 cursor 一律丢弃。"""
    candidates: list[str] = []
    cov = _coerce_iso_day(ae_covered_until)
    if cov:
        candidates.append(cov)
    if isinstance(ae_resume, dict):
        rwin = ae_resume.get("window")
        if isinstance(rwin, dict):
            rsince = _coerce_iso_day(rwin.get("since"))
            if rsince:
                candidates.append(_day_shift(rsince, -1))
    return min(candidates) if candidates else None


def _normalize_ae_boundary(
    ae_covered_until: str | None,
    ae_resume: dict[str, Any] | None,
    fallback_inclusive_since: str,
) -> str:
    """解析 AlphaEngine 包含式覆盖边界 ``covered_until``。

    ``ae_covered_until`` 与旧 ``ae_resume.window.since - 1 天`` 取较早者；
    首次运行无上述状态时，将包含式起点 ``fallback_inclusive_since`` 换算为
    ``since - 1 天``，使后续统一按 ``start = covered_until + 1 天`` 处理。"""
    migrated = _migrate_ae_covered_until(ae_covered_until, ae_resume)
    if migrated:
        return migrated
    since_day = _coerce_iso_day(fallback_inclusive_since)
    if since_day:
        return _day_shift(since_day, -1)
    return str(fallback_inclusive_since)


def _iter_ae_subwindows(start: str, until: str) -> list[tuple[str, str, int]]:
    """生成按日扫描的子窗口列表 ``(sub_since, sub_until, lookback_days)``。

    第一个子窗口为 ``[start - AE_LOOKBACK_DAYS, start]``（把 3 天回看并进来），
    之后每个子窗口为单个自然日 ``[d, d]``（``lookback_days=0``），从旧到新到 ``until``。"""
    start_d = date.fromisoformat(start)
    end_d = date.fromisoformat(until)
    if start_d > end_d:
        return []
    span = (end_d - start_d).days
    out: list[tuple[str, str, int]] = [(start, start, AE_LOOKBACK_DAYS)]
    for offset in range(1, span + 1):
        d = (start_d + timedelta(days=offset)).isoformat()
        out.append((d, d, 0))
    return out


def _extract_stale_or_cursor_unavailable(
    res: dict[str, Any],
    data: dict[str, Any],
) -> str | None:
    """检测 bridge 旧缓存兜底（``stale: true`` / ``cursor_unavailable``），返回原因串或 None。"""

    def _visit(obj: Any) -> str | None:
        if isinstance(obj, dict):
            if obj.get("stale") is True:
                return "stale"
            cur_unavail = obj.get("cursor_unavailable")
            if cur_unavail not in (None, False, ""):
                return f"cursor_unavailable={cur_unavail}"
            bc = obj.get("_bridge_cache")
            if isinstance(bc, dict) and (
                bc.get("stale") is True
                or str(bc.get("status") or "").strip().lower() == "stale"
            ):
                return "stale"
            sc = obj.get("structuredContent")
            found = _visit(sc)
            if found:
                return found
            inner = obj.get("data")
            found = _visit(inner)
            if found:
                return found
            content = obj.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and isinstance(block.get("text"), str):
                        try:
                            parsed = json.loads(block["text"])
                        except (ValueError, TypeError):
                            continue
                        found = _visit(parsed)
                        if found:
                            return found
        elif isinstance(obj, list):
            for item in obj:
                found = _visit(item)
                if found:
                    return found
        return None

    return _visit(res) or _visit(data)


def _ae_item_doc_id(item: dict[str, Any]) -> str | None:
    raw = item.get("doc_id") or item.get("document_id") or item.get("id")
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    return s if s.startswith("alphaengine:") else f"alphaengine:{s}"


_AE_STALE_KEY = "_ae_from_stale_cache"


def _dedupe_ae_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按规范化 doc_id 去重 AlphaEngine 返回条目：位置取首次出现处，内容取最后一次正常取得的版本
    （重扫或后续子窗口取得的条目更新，例如补齐了摘要）。过期缓存里的条目（带 ``_AE_STALE_KEY``）
    只补充尚未取得的文档，不覆盖正常取得的版本。返回前去掉该标记。"""
    deduped: list[dict[str, Any]] = []
    index_by_id: dict[str, int] = {}
    for item in items:
        did = _ae_item_doc_id(item)
        if did is None:
            deduped.append(item)
            continue
        if did in index_by_id:
            idx = index_by_id[did]
            if item.get(_AE_STALE_KEY) and not deduped[idx].get(_AE_STALE_KEY):
                continue
            deduped[idx] = item
            continue
        index_by_id[did] = len(deduped)
        deduped.append(item)
    return [
        {k: v for k, v in it.items() if k != _AE_STALE_KEY} if isinstance(it, dict) and _AE_STALE_KEY in it else it
        for it in deduped
    ]


def _scan_alphaengine_pages(
    meta: dict[str, Any],
    since: str,
    until: str,
    *,
    budget: int = MAX_CURSOR_PAGES,
    lookback_days: int = 3,
    early_exit_total_limit: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """在同一轮内执行 AlphaEngine 游标翻页，返回 (items, scan)。

    每个首页请求都带 ``params.fresh=True``：采集要的就是最新结果，而 bridge 的缓存
    可能用更大 ``limit`` 截取出 ``has_more=true`` 却没有 cursor 的首页，使翻页无法继续。
    本轮内任何一次游标失效都记入 ``scan["cursor_error"]``（与是否重扫无关）。

    cursor 仅在本轮连续翻页内使用，不跨轮复用。``lookback_days=3`` 保留
    ``build_internal_route_request`` 的 3 天回看；单日子窗口传 ``lookback_days=0``。
    以 bridge 返回的 ``ok`` 为准：``ok: false`` 一律视为失败（不含同轮游标失效处理）；
    真正的空结果应为 ``ok: true`` 加空列表。
    同一轮翻页中若游标失效（e_cursor_expired / e_cursor_filter_mismatch）：
    尚未重扫且预算有余则带 ``params.fresh=True`` 穿透 bridge 缓存从第 1 页重扫；
    预算已尽或重扫后再次游标失效则保留已取结果、绝不写入 ``scan["error"]``，
    仅把具体失效原因写进 ``incomplete_reason``；凡发生过游标失效重扫的窗口，
    ``budget_exhausted`` 恒为 False（不视为因正常预算耗尽而越过）。
    响应带 ``stale: true`` 或 ``cursor_unavailable`` 视为取数失败：保留已取条目入包，
    不视为扫完。若指定 ``early_exit_total_limit`` 且首页 ``total_upstream`` 超出该上限
    且仍有更多页，立即停止整段扫描并保留第 1 页结果。"""
    budget = max(0, min(int(budget), MAX_CURSOR_PAGES))
    base_tool_name, base_req_args = build_internal_route_request("alphaengine", meta, since, until)
    if lookback_days != AE_LOOKBACK_DAYS:
        base_req_args["start"] = (date.fromisoformat(since) - timedelta(days=lookback_days)).isoformat()
    win_start = str(base_req_args.get("start") or since)
    win_end = str(base_req_args.get("end") or until)
    items: list[dict[str, Any]] = []
    cursor: str | None = None
    pages_fetched = 0
    ok = True
    err_msg: str | None = None
    status_val: Any = "ok"
    incomplete = False
    incomplete_reason: str | None = None
    last_has_more = False
    total_upstream: Any = None
    cursor_invalid_restart = False
    cursor_invalid_detail: str | None = None
    cursor_error: str | None = None
    stale_hit = False
    stale_reason_val: str | None = None
    early_exit = False
    budget_exhausted = False

    while pages_fetched < budget:
        req_args = json.loads(json.dumps(base_req_args))
        sent_cursor = cursor
        if sent_cursor:
            req_args.setdefault("params", {})["cursor"] = sent_cursor
        else:
            req_args.setdefault("params", {})["fresh"] = True
        res = call_bridge_jsonrpc(base_tool_name, req_args)
        pages_fetched += 1
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        page_items, page_info = _extract_route_items_with_page_info(data)
        page_ok = bool(res.get("ok", False))
        page_err = res.get("error") or data.get("error")
        page_status = data.get("status") or res.get("status")
        page_has_more = bool(page_info.get("has_more"))
        page_cursor = page_info.get("cursor")
        if page_info.get("total_upstream") is not None:
            total_upstream = page_info.get("total_upstream")

        if not page_ok:
            if sent_cursor and _is_cursor_invalid_error(res, data):
                expiry_detail = str(page_err or page_status or "cursor_invalid")
                cursor_error = expiry_detail
                if not cursor_invalid_restart and pages_fetched < budget:
                    # 尚未重扫且预算尚有余量：丢弃失效 cursor，带 fresh=True 从第 1 页重扫
                    cursor_invalid_restart = True
                    cursor_invalid_detail = expiry_detail
                    # 已取条目保留（调用方按 doc_id 去重），边界仍按重扫结果决定
                    cursor = None
                    last_has_more = False
                    ok = True
                    err_msg = None
                    status_val = "ok"
                    incomplete = False
                    incomplete_reason = None
                    continue
                # 末页游标失效，或重扫后再次游标失效：任何情况下都不写入 scan["error"]
                ok = True
                err_msg = None
                status_val = "incomplete"
                incomplete = True
                cursor = None
                if cursor_invalid_restart:
                    incomplete_reason = (
                        f"游标失效重扫后第 {pages_fetched} 页再次游标失效（{expiry_detail}）"
                    )
                else:
                    incomplete_reason = (
                        f"第 {pages_fetched} 页游标失效（{expiry_detail}），翻页预算已用完"
                    )
                break
            ok = False
            err_msg = str(page_err or page_status or "unknown_error")
            status_val = page_status or "error"
            incomplete = True
            incomplete_reason = f"未完成: 第 {pages_fetched} 页取数失败（{err_msg}）"
            break

        stale_flag = _extract_stale_or_cursor_unavailable(res, data)
        if stale_flag is not None:
            page_items = [
                {**it, _AE_STALE_KEY: True} if isinstance(it, dict) else it for it in page_items
            ]
        items.extend(page_items)
        last_has_more = page_has_more
        cursor = page_cursor

        if stale_flag is not None:
            ok = False
            stale_hit = True
            stale_reason_val = stale_flag
            err_msg = f"返回过期缓存数据（{stale_flag}）"
            status_val = "incomplete"
            incomplete = True
            incomplete_reason = (
                f"未完成: 第 {pages_fetched} 页返回过期缓存数据（{stale_flag}），不推进覆盖边界"
            )
            break

        status_val = page_status or "ok"

        if not page_has_more:
            break

        if not page_cursor:
            incomplete = True
            incomplete_reason = "上游返回 has_more=true 但缺少下一页游标（cursor）"
            status_val = "incomplete"
            break

        if (
            early_exit_total_limit is not None
            and isinstance(total_upstream, (int, float))
            and total_upstream > early_exit_total_limit
        ):
            early_exit = True
            incomplete = True
            incomplete_reason = (
                f"{win_start}–{win_end} 窗口共 {int(total_upstream)} 条，超出单轮翻页上限"
            )
            status_val = "incomplete"
            break

        if pages_fetched >= budget:
            # 发生过游标失效重扫的窗口不算“因正常翻页预算用完而扫不完”
            budget_exhausted = cursor_error is None
            incomplete = True
            if cursor_invalid_restart:
                incomplete_reason = (
                    f"游标失效重扫（{cursor_invalid_detail}）后已用完翻页预算（{budget} 页），"
                    "仍有下一页（has_more=true）"
                )
            elif win_start < win_end:
                incomplete_reason = (
                    f"{win_start}–{win_end} 窗口超过 {budget * AE_PAGE_LIMIT} 条"
                    f"（已用完翻页预算 {budget} 页），仍有下一页（has_more=true）"
                )
            else:
                incomplete_reason = (
                    f"{win_end} 当天已用完翻页预算（{budget} 页），仍有下一页（has_more=true）"
                )
            status_val = "incomplete"
            break

    scan = {
        "ok": ok,
        "completed": bool(ok and not incomplete),
        "incomplete": incomplete,
        "pages": pages_fetched,
        "has_more": last_has_more,
        "cursor": cursor,
        "status": "incomplete" if incomplete else status_val,
        "error": err_msg,
        "stale": stale_hit,
        "early_exit": early_exit,
        "budget_exhausted": budget_exhausted,
        "window": (win_start, win_end),
    }
    if stale_reason_val:
        scan["stale_reason"] = stale_reason_val
    if cursor_invalid_restart:
        scan["cursor_invalid_restart"] = True
    if cursor_error:
        scan["cursor_error"] = cursor_error
    if total_upstream is not None:
        scan["total_upstream"] = total_upstream
    if incomplete_reason:
        scan["incomplete_reason"] = incomplete_reason
    return items, scan


def _collect_alphaengine_window(
    meta: dict[str, Any],
    since: str,
    until: str,
    ae_covered_until: str | None = None,
    ae_resume: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """按包含式覆盖边界与两步按日切分策略采集 AlphaEngine，返回 (items, ae_status_entry)。

    1. 统一日期语义：``covered_until`` 表示“这一天及之前都已扫完”；本轮待扫起点
       ``start = covered_until + 1 天``（首次运行的 ``since`` 与旧 ``resume.window.since``
       先换算为 ``起点 - 1 天``）。
    2. 积压跳跃：若 ``(until - start).days > AE_MAX_BACKLOG_DAYS``（默认 5 天），跳至
       ``until - AE_LOOKBACK_DAYS``（默认 3 天），``skipped_backlog = {since: 原 start, until: 新 start - 1 天}``，
       仅在本轮确有进展（``ran=True``）时写入状态与 packet。
    3. 已追平 ``until`` 的同日重跑（``covered_until >= until``）：只做整段回看
       ``[until - 3, until]``（预算 ``MAX_CURSOR_PAGES - 1``，保留首页总数判断），
       扫不完如实标未完成、边界不动。
    4. 第一步整段扫描 ``[start - 3, until]`` 预算为 ``MAX_CURSOR_PAGES - 1``（4）；
       若首页 ``total_upstream > MAX_CURSOR_PAGES * AE_PAGE_LIMIT`` 立即转第二步。
       仅 1 个待扫日（``start == until``）时直接给满单窗口预算 ``MAX_CURSOR_PAGES``。
    5. 第二步按日从旧到新扫描：首子窗口 ``[start - 3, start]``，后续 ``[d, d]``。
       ``[P - 3, P]`` 用完单窗口预算时改为对 ``[P, P]`` 单日窗口重扫；单日窗口用完预算时
       记入 ``partial_days`` 并把边界推进至 ``P`` 后继续扫下一天，直到全部完成或用完
       ``MAX_AE_REQUESTS_PER_QUERY``（40）总请求预算。"""
    orig_covered = _normalize_ae_boundary(ae_covered_until, ae_resume, since)
    is_same_day_rerun = orig_covered >= until
    page_limit = max(1, int(MAX_CURSOR_PAGES))
    round_cap = max(1, int(MAX_AE_REQUESTS_PER_QUERY))
    single_day_cap = min(page_limit, round_cap)
    max_backlog_days = max(1, int(AE_MAX_BACKLOG_DAYS))
    full_window_budget = max(1, min(page_limit - 1, round_cap))
    cap_items = page_limit * AE_PAGE_LIMIT

    items: list[dict[str, Any]] = []
    scans: list[tuple[tuple[str, str], dict[str, Any]]] = []
    pages_total = 0

    if is_same_day_rerun:
        # 已追平 until 的同日重跑：只做回看扫描，预算不超过 min(MAX_CURSOR_PAGES - 1, round_cap) 且保留首页总数判断
        full_items, full_scan = _scan_alphaengine_pages(
            meta,
            until,
            until,
            budget=full_window_budget,
            lookback_days=AE_LOOKBACK_DAYS,
            early_exit_total_limit=full_window_budget * AE_PAGE_LIMIT,
        )
        items.extend(full_items)
        pages_total += int(full_scan.get("pages") or 0)
        scans.append(((until, until), full_scan))

        items = _dedupe_ae_items(items)
        ok = bool(full_scan["ok"])
        incomplete = bool(full_scan["incomplete"])
        err_msg = full_scan.get("error")
        if ok and incomplete:
            lookback_start = _day_shift(until, -AE_LOOKBACK_DAYS)
            same_day_cap_items = full_window_budget * AE_PAGE_LIMIT
            detail = str(full_scan.get("incomplete_reason") or f"已用完翻页预算（{full_window_budget} 页）")
            if full_scan.get("early_exit") or full_scan.get("budget_exhausted"):
                incomplete_reason: str | None = (
                    f"未完成: {lookback_start}–{until} 窗口超过 {full_window_budget} 页（{same_day_cap_items} 条）上限"
                    f"（同日重跑 {AE_LOOKBACK_DAYS} 天回看窗口未扫完：{detail}），"
                    f"覆盖边界维持 {orig_covered}"
                )
            else:
                incomplete_reason = (
                    f"未完成: 同日重跑的 {AE_LOOKBACK_DAYS} 天回看窗口 {lookback_start} 至 {until} 未扫完（{detail}），"
                    f"覆盖边界维持 {orig_covered}"
                )
        else:
            incomplete_reason = full_scan.get("incomplete_reason") or (
                f"未完成: 取数失败（{err_msg}）" if (not ok and err_msg) else None
            )
        same_day_cursor_error = full_scan.get("cursor_error")
        if same_day_cursor_error:
            note = f"游标失效（{same_day_cursor_error}）"
            if incomplete_reason and note not in incomplete_reason:
                incomplete_reason = f"{incomplete_reason}；本轮发生过{note}"
            if err_msg and note not in err_msg:
                err_msg = f"{err_msg}；本轮发生过{note}"

        ran = bool(ok)
        ae_state: dict[str, Any] = {
            "ran": ran,
            "covered_until": orig_covered,
            "resume": None,
        }
        status_val = "incomplete" if incomplete else (full_scan.get("status") or "ok")
        ae_status_entry: dict[str, Any] = {
            "query": meta["name"],
            "ok": ok,
            "completed": bool(ok and not incomplete),
            "incomplete": incomplete,
            "pages": pages_total,
            "has_more": bool(full_scan.get("has_more")),
            "cursor": full_scan.get("cursor"),
            "returned": len(items),
            "status": status_val,
            "error": err_msg,
            "ae_state": ae_state,
        }
        if full_scan.get("cursor_invalid_restart"):
            ae_status_entry["cursor_invalid_restart"] = True
        if full_scan.get("total_upstream") is not None:
            ae_status_entry["total_upstream"] = full_scan["total_upstream"]
        if incomplete_reason:
            ae_status_entry["incomplete_reason"] = incomplete_reason
        return items, ae_status_entry

    orig_start = _day_shift(orig_covered, 1)
    skipped_backlog: dict[str, str] | None = None
    start = orig_start
    if orig_start < until:
        backlog_span = (date.fromisoformat(until) - date.fromisoformat(orig_start)).days
        if backlog_span > max_backlog_days:
            jumped_start = _day_shift(until, -AE_LOOKBACK_DAYS)
            if jumped_start > orig_start:
                start = jumped_start
                skipped_backlog = {"since": orig_start, "until": _day_shift(start, -1)}
    boundary = _day_shift(start, -1)

    covered = boundary
    partial_days: list[tuple[str, int]] = []
    failed_day: tuple[str, str] | None = None
    stopped_day: tuple[str, str] | None = None
    round_cap_hit = False
    round_cap_resume_day: str | None = None
    overflowed_window: tuple[str, str] | None = None

    # 预算极紧（总请求上限 <= 2）时跳过整段扫描与 3 天回看，把全部预算直接投入逐日推进，
    # 保证只要有 >= 1 次预算就至少推进一天且不因回看挤占而漏文档或卡死。
    tight_budget = round_cap <= 2
    need_lookback_and_single = page_limit + single_day_cap
    single_day_skip_lookback = (start == until) and (round_cap < need_lookback_and_single)
    full_scan: dict[str, Any] | None = None
    full_items: list[dict[str, Any]] = []

    if not tight_budget:
        # 第一步：整段扫描 [start - 3 天, until]。
        # 待扫不止 1 天时预算为 min(MAX_CURSOR_PAGES - 1, round_cap - 1)，确保按日阶段至少留 1 次请求；
        # 首页 total_upstream 超出 step1_budget * AE_PAGE_LIMIT（整段预算绝不可能扫完）即立即转第二步。
        # 待扫仅 1 天（start == until）时，仅当本轮预算足以兼顾「回看窗口 + 单日重扫」才带回看，
        # 否则直接扫单日 [start, start]，保证只有单日扫描能推进或记录 partial_days。
        if start < until:
            step1_budget = max(1, min(page_limit - 1, round_cap - 1))
            step1_lookback = AE_LOOKBACK_DAYS
            early_limit: int | None = step1_budget * AE_PAGE_LIMIT
        else:
            step1_budget = single_day_cap
            step1_lookback = 0 if single_day_skip_lookback else AE_LOOKBACK_DAYS
            early_limit = None
        full_items, full_scan = _scan_alphaengine_pages(
            meta,
            start,
            until,
            budget=step1_budget,
            lookback_days=step1_lookback,
            early_exit_total_limit=early_limit,
        )
        items.extend(full_items)
        pages_total += int(full_scan.get("pages") or 0)
        scans.append(((start, until), full_scan))

    def _rescan_single_day(target_day: str, outer_window: tuple[str, str]) -> bool:
        """[target_day - 3, target_day] 翻页用尽后对 [target_day, target_day] 单日重扫。"""
        nonlocal pages_total, covered, failed_day, stopped_day
        nonlocal round_cap_hit, round_cap_resume_day, overflowed_window
        remaining = round_cap - pages_total
        if remaining <= 0:
            round_cap_hit = True
            round_cap_resume_day = target_day
            overflowed_window = outer_window
            return False
        day_budget = min(page_limit, remaining)
        s_items, s_scan = _scan_alphaengine_pages(
            meta,
            target_day,
            target_day,
            budget=day_budget,
            lookback_days=0,
        )
        items.extend(s_items)
        pages_total += int(s_scan.get("pages") or 0)
        scans.append(((target_day, target_day), s_scan))
        if not s_scan["ok"] or s_scan["stale"]:
            failed_day = (
                target_day,
                str(s_scan.get("error") or s_scan.get("incomplete_reason") or s_scan.get("status") or "unknown_error"),
            )
            return False
        if s_scan["completed"]:
            covered = max(covered, target_day)
            return True
        if s_scan["budget_exhausted"] and (day_budget >= single_day_cap or covered == boundary):
            covered = max(covered, target_day)
            partial_days.append((target_day, len(_dedupe_ae_items(s_items))))
            return True
        if s_scan["budget_exhausted"] and day_budget < single_day_cap:
            round_cap_hit = True
            round_cap_resume_day = target_day
            overflowed_window = outer_window
            return False
        stopped_day = (
            target_day,
            str(s_scan.get("incomplete_reason") or f"单日 {target_day} 未扫完"),
        )
        return False

    if full_scan is not None and full_scan["completed"]:
        covered = until
    elif full_scan is None or (full_scan["ok"] and not full_scan["stale"]):
        if not tight_budget and full_scan is not None and start == until:
            if full_scan["budget_exhausted"]:
                if not single_day_skip_lookback:
                    # 多日回看窗口 [start - 3, start] 绝不推进或记 partial_days，必须由 [start, start] 单日重扫决定
                    _rescan_single_day(start, (_day_shift(start, -AE_LOOKBACK_DAYS), start))
                else:
                    covered = start
                    partial_days.append((start, len(_dedupe_ae_items(full_items))))
            else:
                detail = str(full_scan.get("incomplete_reason") or "未用完翻页预算即停止")
                stopped_day = (start, detail)
        elif pages_total >= round_cap:
            if not (full_scan and full_scan.get("cursor_error")):
                round_cap_hit = True
                round_cap_resume_day = start
        else:
            # 第二步：按日扫描，从旧到新，在一轮请求预算（MAX_AE_REQUESTS_PER_QUERY）内连续推进多天
            round_had_full_cursor_err = bool(full_scan and full_scan.get("cursor_error"))
            for sub_since, sub_until, sub_lookback in _iter_ae_subwindows(start, until):
                remaining = round_cap - pages_total
                if remaining <= 0:
                    round_cap_hit = True
                    round_cap_resume_day = sub_until
                    break
                # 仅当剩余预算足够「回看窗口 + 单日重扫」时才扫 [P-3, P]，否则跳过回看直接扫单日 [P, P]，
                # 确保只有单日扫描能推进 P 或记录 P 的 partial_days。
                use_lookback = (
                    sub_lookback > 0
                    and not tight_budget
                    and remaining >= need_lookback_and_single
                )
                eff_lookback = sub_lookback if use_lookback else 0
                day_budget = page_limit if use_lookback else min(page_limit, remaining)
                d_items, d_scan = _scan_alphaengine_pages(
                    meta,
                    sub_since,
                    sub_until,
                    budget=day_budget,
                    lookback_days=eff_lookback,
                )
                items.extend(d_items)
                pages_total += int(d_scan.get("pages") or 0)
                scans.append(((sub_since, sub_until), d_scan))
                if not d_scan["ok"] or d_scan["stale"]:
                    failed_day = (
                        sub_until,
                        str(d_scan.get("error") or d_scan.get("incomplete_reason") or d_scan.get("status") or "unknown_error"),
                    )
                    break
                if d_scan["completed"]:
                    covered = max(covered, sub_until)
                    continue
                if eff_lookback > 0:
                    # 多日回看窗口 [P-3, P] 未扫完时绝不推进 P 或记 partial_days；
                    # 用完预算后改为单日 [P, P] 重扫，其余异常停在 P 之前。
                    if d_scan["budget_exhausted"]:
                        outer_win = (_day_shift(sub_since, -eff_lookback), sub_until)
                        if _rescan_single_day(sub_until, outer_win):
                            continue
                        break
                    detail = str(
                        d_scan.get("incomplete_reason")
                        or f"回看窗口 {_day_shift(sub_since, -eff_lookback)}–{sub_until} 未扫完"
                    )
                    stopped_day = (sub_until, detail)
                    break
                if d_scan["budget_exhausted"] and day_budget < single_day_cap:
                    if round_had_full_cursor_err:
                        detail = str(d_scan.get("incomplete_reason") or f"单日 {sub_until} 未扫完")
                        stopped_day = (sub_until, detail)
                    elif covered == boundary:
                        # 本轮尚未推进任何一天、无游标异常且单日扫描用尽本轮剩余全部预算：推进该日防止跨轮卡死
                        covered = max(covered, sub_until)
                        partial_days.append((sub_until, len(_dedupe_ae_items(d_items))))
                        continue
                    else:
                        round_cap_hit = True
                        round_cap_resume_day = sub_until
                    break
                if d_scan["budget_exhausted"] and day_budget >= single_day_cap:
                    covered = max(covered, sub_until)
                    partial_days.append((sub_until, len(_dedupe_ae_items(d_items))))
                    continue
                detail = str(d_scan.get("incomplete_reason") or f"单日 {sub_until} 未扫完")
                stopped_day = (sub_until, detail)
                break

    items = _dedupe_ae_items(items)
    ok = all(bool(s.get("ok")) for _, s in scans)
    err_msg = next((s.get("error") for _, s in reversed(scans) if s.get("error")), None)

    # 仅在确实推进了至少一天（covered > boundary）时视为本轮有进展（ran=True）；
    # 毫无进展的失败/旧缓存/未推进轮维持原边界 orig_covered，不写入 skipped_backlog。
    ran = covered > boundary
    effective_covered = covered if ran else orig_covered
    effective_skipped_backlog = skipped_backlog if (ran and skipped_backlog is not None) else None
    backlog_note = (
        _format_ae_backlog_note(
            effective_skipped_backlog["since"],
            effective_skipped_backlog["until"],
            max_backlog_days,
        )
        if effective_skipped_backlog is not None
        else None
    )

    cursor_note = next(
        (f"游标失效（{s['cursor_error']}）" for _, s in scans if s.get("cursor_error")),
        None,
    )

    partial_part = (
        "；".join(f"{day_str} 当天超过翻页上限，只取了前 {cnt} 条" for day_str, cnt in partial_days)
        if partial_days
        else None
    )

    stop_part: str | None = None
    if failed_day is not None:
        f_day, f_err = failed_day
        stop_part = f"单日 {f_day} 取数失败（{f_err}）"
    elif stopped_day is not None:
        s_day, s_detail = stopped_day
        stop_part = f"单日 {s_day} 未扫完（{s_detail}）"
    elif round_cap_hit:
        resume_day = round_cap_resume_day or _day_shift(effective_covered, 1)
        if overflowed_window is not None:
            ow_s, ow_e = overflowed_window
            stop_part = f"{ow_s}–{ow_e} 窗口超过 {cap_items} 条，本轮请求次数已用完，{resume_day} 起留待下一轮"
        else:
            stop_part = f"本轮请求次数已用完，{resume_day} 起留待下一轮"
    elif ok and covered < until:
        if ran:
            stop_part = (
                f"已用完本轮翻页预算（{round_cap} 次；其间发生过{cursor_note}）"
                if cursor_note
                else f"已用完本轮翻页预算（{round_cap} 次）"
            )
        else:
            detail = (
                cursor_note
                or (full_scan.get("incomplete_reason") if full_scan else None)
                or f"已用完本轮翻页预算（{round_cap} 次）"
            )
            stop_part = f"{_day_shift(start, -AE_LOOKBACK_DAYS)}–{until} 窗口未扫完（{detail}）"
    elif not ok:
        stop_part = (full_scan.get("incomplete_reason") if full_scan else None) or (
            f"取数失败（{err_msg}）" if err_msg else None
        )

    incomplete_reason: str | None = None
    if partial_part and stop_part:
        next_start = _day_shift(effective_covered, 1)
        if effective_covered < until:
            incomplete_reason = (
                f"未完成: {partial_part}；{stop_part}，"
                f"覆盖边界已越过推进至 {effective_covered}，"
                f"未扫日期 {next_start} 至 {until} 留待下一轮续采"
            )
        else:
            incomplete_reason = (
                f"未完成: {partial_part}；{stop_part}，"
                f"覆盖边界已越过推进至 {effective_covered}"
            )
    elif partial_part:
        if effective_covered < until:
            next_start = _day_shift(effective_covered, 1)
            incomplete_reason = (
                f"未完成: {partial_part}，"
                f"保留已取结果，并将覆盖边界越过推进至 {effective_covered}"
                "（该日剩余文档只可能在之后的 3 天回看中再次查到），"
                f"未扫日期 {next_start} 至 {until} 留待下一轮续采"
            )
        else:
            incomplete_reason = (
                f"未完成: {partial_part}，"
                f"保留已取结果，并将覆盖边界越过推进至 {effective_covered}"
                "（该日剩余文档只可能在之后的 3 天回看中再次查到）"
            )
    elif stop_part:
        if not ok and failed_day is None:
            incomplete_reason = stop_part if stop_part.startswith("未完成:") else f"未完成: {stop_part}"
        elif ran and effective_covered < until:
            next_start = _day_shift(effective_covered, 1)
            incomplete_reason = (
                f"未完成: {stop_part}，"
                f"覆盖边界已推进至 {effective_covered}，未扫日期 {next_start} 至 {until} 留待下一轮续采"
            )
        else:
            incomplete_reason = f"未完成: {stop_part}，覆盖边界维持 {effective_covered}"

    if cursor_note and incomplete_reason and cursor_note not in incomplete_reason:
        incomplete_reason = f"{incomplete_reason}；本轮发生过{cursor_note}"
    if cursor_note and err_msg and cursor_note not in err_msg:
        err_msg = f"{err_msg}；本轮发生过{cursor_note}"

    incomplete = bool(
        partial_days
        or failed_day is not None
        or stopped_day is not None
        or round_cap_hit
        or (ok and covered < until)
        or (not ok and ((full_scan.get("incomplete") if full_scan else False) or bool(incomplete_reason)))
    )
    status_val = "incomplete" if incomplete else next(
        (s.get("status") for _, s in reversed(scans) if s.get("status")), "ok"
    )
    total_upstream = next(
        (s.get("total_upstream") for _, s in reversed(scans) if s.get("total_upstream") is not None),
        None,
    )
    last_scan = scans[-1][1] if scans else {}

    ae_state = {
        "ran": ran,
        "covered_until": effective_covered,
        "resume": None,
    }
    if partial_days:
        ae_state["partial_days"] = [d for d, _ in partial_days]
    if effective_skipped_backlog is not None:
        ae_state["skipped_backlog"] = effective_skipped_backlog

    ae_status_entry = {
        "query": meta["name"],
        "ok": ok,
        "completed": bool(ok and not incomplete),
        "incomplete": incomplete,
        "pages": pages_total,
        "has_more": bool(last_scan.get("has_more")),
        "cursor": last_scan.get("cursor"),
        "returned": len(items),
        "status": status_val,
        "error": err_msg,
        "ae_state": ae_state,
    }
    if partial_days:
        ae_status_entry["partial_days"] = [d for d, _ in partial_days]
    if any(s.get("cursor_invalid_restart") for _, s in scans):
        ae_status_entry["cursor_invalid_restart"] = True
    if effective_skipped_backlog is not None:
        ae_status_entry["skipped_backlog"] = effective_skipped_backlog
        ae_status_entry["note"] = backlog_note
    if total_upstream is not None:
        ae_status_entry["total_upstream"] = total_upstream
    if incomplete_reason:
        ae_status_entry["incomplete_reason"] = incomplete_reason
    return items, ae_status_entry


def collect_optional_wechat_mp(
    meta: dict[str, Any],
    since: str,
    until: str,
    seen: set[str],
    *,
    internal_data: dict[str, Any],
    ae_data: dict[str, Any] | None = None,
) -> None:
    """在全部原有来源之后按需检索可选来源（wechat-mp），同轮去重并保留 AlphaEngine。"""
    if not _enabled_internal_routes():
        return
    opt_routes = _resolve_optional_internal_routes()
    if not opt_routes:
        return

    internal_status = internal_data.setdefault("status", {})
    internal_new = internal_data.setdefault("new", {})
    seen_ae_ids = _collect_seen_ae_doc_ids(seen)
    ae_new_map = (ae_data or {}).get("new") if isinstance(ae_data, dict) else {}
    ae_new_ids = {
        ae_id
        for did, info in (ae_new_map or {}).items()
        if (ae_id := _extract_ae_doc_id_from_doc(str(did), info if isinstance(info, dict) else None))
    }
    collected_wxmp_ae_ids: set[str] = set()

    for route in opt_routes:
        tool_name, req_args = build_internal_route_request(route, meta, since, until)
        res = call_bridge_jsonrpc(tool_name, req_args)
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        items = _extract_route_items(data)
        ok = bool(res.get("ok", False))
        err_msg = res.get("error") or data.get("error")
        status_val, _route_warnings = _extract_route_warnings_and_status(res, data)
        st_entry: dict[str, Any] = {
            "ok": ok,
            "returned": len(items),
            "status": status_val,
            "optional": True,
            **({"error": err_msg} if err_msg else {}),
        }
        if not ok:
            st_entry["warning"] = f"可选来源 {route} 取数失败：{err_msg or status_val or 'unknown_error'}"
        internal_status[route] = st_entry
        if not ok:
            continue
        for r in items:
            did = r.get("document_id")
            if not did or str(did).startswith("image:") or did in seen or did in internal_new:
                continue
            ae_raw = _extract_ae_doc_id_from_doc(str(did), r)
            if ae_raw and (ae_raw in seen_ae_ids or ae_raw in ae_new_ids or ae_raw in collected_wxmp_ae_ids):
                continue
            doc_entry: dict[str, Any] = {
                "route": route,
                "title": r.get("title"),
                "date": r.get("date"),
                "from": r.get("original_source"),
                "snippet": (r.get("snippet") or "")[:600],
            }
            if ae_raw:
                doc_entry["canonical_id"] = f"alphaengine:{ae_raw}"
                collected_wxmp_ae_ids.add(ae_raw)
            internal_new[did] = doc_entry


def collect_internal_and_ae(
    meta: dict[str, Any],
    since: str,
    until: str,
    seen: set[str],
    skip_ae: bool = False,
    ae_covered_until: str | None = None,
    ae_resume: dict[str, Any] | None = None,
    *,
    run_optional: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """采集六个内部研究来源（company-wiki, guidepoint, funda-ai, sales-notes, tmtb, alphaengine）新增文档。

    AlphaEngine 按包含式覆盖边界与两步按日切分模型运行：待扫起点 =
    ``ae_covered_until + 1 天``（首次运行的 ``since`` 与旧 ``ae_resume.window.since``
    先换算为 ``起点 - 1 天``，忽略旧 cursor；待扫距 until 超 AE_MAX_BACKLOG_DAYS（5）天
    跳至 ``until - AE_LOOKBACK_DAYS``（3）），先试整段（含 3 天回看，seen 去重），总量
    超限时按自然日从旧到新连续推进；跨轮仅持久化包含式日期边界 ``covered_until``。"""
    internal_new: dict[str, Any] = {}
    internal_status: dict[str, Any] = {}
    ae_new: dict[str, Any] = {}
    ae_status: list[dict[str, Any]] = []

    pat = re.compile("|".join(re.escape(a) for a in meta["aliases"] if a), re.IGNORECASE)

    for route in _enabled_internal_routes():
        tool_name, req_args = build_internal_route_request(route, meta, since, until)
        res = call_bridge_jsonrpc(tool_name, req_args)
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        items = _extract_route_items(data)
        ok = bool(res.get("ok", False))
        err_msg = res.get("error") or data.get("error")
        status_val, route_warnings = _extract_route_warnings_and_status(res, data)

        if route == "company-wiki":
            wiki_truncated = bool(
                ok
                and (
                    str(status_val or "").strip().lower() == "partial"
                    or any(
                        tok in w
                        for w in route_warnings
                        for tok in ("列表有更多文档", "更多文档", "缩小筛选", "提高 limit")
                    )
                )
            )
            wiki_incomplete_reason = (
                f"未完成: company-wiki 列表被截断或覆盖不完整（{'; '.join(route_warnings) or 'status=partial'}）"
                if wiki_truncated
                else None
            )
            internal_status[route] = {
                "ok": ok,
                "completed": bool(ok and not wiki_truncated),
                "incomplete": wiki_truncated,
                "listed": len(items),
                "status": "incomplete" if wiki_truncated else status_val,
                **({"warnings": route_warnings} if route_warnings else {}),
                **({"incomplete_reason": wiki_incomplete_reason} if wiki_incomplete_reason else {}),
                **({"error": err_msg} if err_msg else {}),
            }
            for r in items:
                did = r.get("document_id")
                if not did or did in seen:
                    continue
                is_own = str(r.get("company") or "").upper() == meta["ticker"]
                snippet_text = f"{r.get('title') or ''} {r.get('snippet') or ''}"
                hits = len(pat.findall(snippet_text))
                if is_own or hits >= 2:
                    internal_new[did] = {
                        "route": "company-wiki",
                        "title": r.get("title"),
                        "date": r.get("date"),
                        "indexed_at": r.get("indexed_at"),
                        "from": r.get("original_source"),
                        "location": r.get("location"),
                    }
        elif route == "guidepoint":
            internal_status[route] = {
                "ok": ok,
                "returned": len(items),
                "status": status_val,
                "scope": "摘录检索，非全量",
                **({"error": err_msg} if err_msg else {}),
            }
            for r in items:
                did = _normalize_guidepoint_doc_id(r)
                if not did or did in seen:
                    continue
                item_date = str(
                    r.get("date")
                    or r.get("published_at")
                    or r.get("publish_date")
                    or r.get("created_at")
                    or ""
                ).strip()
                date_prefix = item_date[:10]
                if re.match(r"^\d{4}-\d{2}-\d{2}$", date_prefix):
                    if date_prefix < since or date_prefix > until:
                        continue
                # 检索项是问答对（question/answer/context）：Guidepoint 只有问答检索、
                # 没有全文读取，正文不随包保留就永久丢失。同一访谈的多条问答聚合在
                # 同一访谈条目的 qa 列表，并保留每条的原始 id 与引用
                # （search_library 的链接字段是 reference_url，来源声明读同一字段）。
                entry = internal_new.get(did)
                if entry is None:
                    entry = internal_new[did] = {
                        "route": "guidepoint",
                        "title": r.get("transcript_name") or r.get("title") or r.get("headline"),
                        "date": date_prefix or item_date or None,
                        "from": r.get("original_source") or r.get("source") or "Guidepoint",
                        "snippet": str(r.get("snippet") or r.get("summary") or "")[:600],
                        "qa": [],
                    }
                qa_pair: dict[str, Any] = {
                    k: r[k] for k in ("question", "answer", "context") if r.get(k) not in (None, "")
                }
                raw_id = str(r.get("id") or r.get("transcript_id") or r.get("document_id") or "").strip()
                if raw_id:
                    qa_pair["id"] = raw_id
                citation = next(
                    (r[k] for k in ("reference_url", "citation", "reference", "url") if r.get(k)),
                    None,
                )
                if citation:
                    qa_pair["citation"] = citation
                if qa_pair:
                    entry["qa"].append(qa_pair)
        else:
            internal_status[route] = {
                "ok": ok,
                "returned": len(items),
                "status": status_val,
                **({"error": err_msg} if err_msg else {}),
            }
            for r in items:
                did = r.get("document_id")
                if not did or str(did).startswith("image:") or did in seen:
                    continue
                internal_new[did] = {
                    "route": route,
                    "title": r.get("title"),
                    "date": r.get("date"),
                    "from": r.get("original_source"),
                    "snippet": (r.get("snippet") or "")[:600],
                }

    if skip_ae or not _alphaengine_capability_enabled():
        # 本轮没跑 AE（--no-ae 或部署关闭了 alphaengine 能力）：把归一化后的覆盖边界原样带回 commit，
        # 旧 cursor 一律丢弃（旧格式状态首次迁移时固化由旧 until 或 resume.window.since 推出的边界，不得写 null）。
        skip_reason = "--no-ae" if skip_ae else "capability_disabled"
        skipped_state = {
            "ran": False,
            "covered_until": _normalize_ae_boundary(ae_covered_until, ae_resume, since),
            "resume": None,
        }
        ae_status.append({"skipped": skip_reason, "ok": True, "ae_state": skipped_state})
        internal_status["alphaengine"] = {
            "ok": True,
            "skipped": skip_reason,
            "status": "skipped",
            "ae_state": skipped_state,
        }
    else:
        items, ae_status_entry = _collect_alphaengine_window(
            meta,
            since,
            until,
            ae_covered_until=ae_covered_until,
            ae_resume=ae_resume,
        )
        ae_status.append(ae_status_entry)
        internal_status["alphaengine"] = dict(ae_status_entry)

        for r in items:
            doc_id = r.get("doc_id") or r.get("document_id") or r.get("id")
            if not doc_id:
                continue
            did = f"alphaengine:{doc_id}" if not str(doc_id).startswith("alphaengine:") else str(doc_id)
            if did in seen:
                continue
            ae_new[did] = {
                "title": r.get("title"),
                "title_cn": r.get("title_cn"),
                "publish_time": r.get("publish_time") or r.get("date"),
                "rank_date": r.get("rank_date"),
                "sources": r.get("sources"),
                "document_code": r.get("document_code"),
                "type_show_name": r.get("type_show_name"),
                "institution_meeting_flag": r.get("institution_meeting_flag"),
                "personal_meeting_flag": r.get("personal_meeting_flag"),
                "snippet": (r.get("snippet") or "")[:800],
            }

    internal_data = {"status": internal_status, "new": internal_new}
    ae_data = {"status": ae_status, "new": ae_new}
    if run_optional:
        collect_optional_wechat_mp(
            meta,
            since,
            until,
            seen,
            internal_data=internal_data,
            ae_data=ae_data,
        )
    return internal_data, ae_data


def collect_sec_filings(meta: dict[str, Any], since: str, seen: set[str]) -> dict[str, Any]:
    """采集窗口起点前推 2 天以来的 SEC 新 filing。"""
    floor = (date.fromisoformat(since) - timedelta(days=2)).isoformat()
    found: dict[str, Any] = {}
    status: list[dict[str, Any]] = []
    for form in meta["sec_forms"]:
        tool_name, req_args = build_sec_filing_request(meta["ticker"], form, limit=5)
        res = call_bridge_jsonrpc(tool_name, req_args)
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        # 桥接响应把公告嵌在 data.rows（MCP 服务器 payload 层），res["data"]["rows"]
        # 读不到——统一走 _extract_route_items 的递归提取，与内部来源同一解包。
        rows = _extract_route_items(data)
        ok = bool(res.get("ok", False))
        err_msg = res.get("error") or data.get("error")
        empty_reason = str(data.get("empty_reason") or "").strip() or None
        if not ok and _is_bridge_no_match(res, data):
            # 列表查询的"没有匹配"是成功的空结果（上游答了、无匹配），不是数据缺口；
            # 真实的超时/权限/解析错误仍是 ok=false 并进 failed_sources。
            ok = True
            err_msg = None
            empty_reason = empty_reason or "没有匹配"
        status.append({
            "form": form,
            "ok": ok,
            "count": len(rows),
            **({"error": err_msg} if err_msg else {}),
            **({"empty_reason": empty_reason} if empty_reason else {}),
        })
        for r in rows:
            acc_raw = r.get("accession_no") or r.get("accession")
            if not acc_raw:
                continue
            acc = f"sec:{acc_raw}" if not str(acc_raw).startswith("sec:") else str(acc_raw)
            f_date = str(r.get("filing_date") or "")
            if acc not in seen and f_date >= floor:
                found[acc] = {
                    "form": r.get("form") or form,
                    "filing_date": f_date,
                    "report_date": r.get("report_date"),
                    "accession": acc_raw,
                }
    return {"status": status, "new": found}


def render_packet_md(pk: dict[str, Any]) -> str:
    """将 packet.json 渲染为结构化 packet.md 供分析师审阅。"""
    internal_obj = pk.get("internal") or {}
    ae_obj = pk.get("alphaengine") or {}
    sec_obj = pk.get("sec") or {}
    failures = pk.get("failed_sources")
    if not isinstance(failures, list):
        failures = summarize_source_failures(internal_obj, ae_obj, sec_obj)
    all_ok = len(failures) == 0

    lines = [
        f"# {pk['ticker']} 每晚增量数据包（{pk['run_id']}）",
        "",
        f"- **窗口**：{pk['since']} 至 {pk['until']}（美东）",
        f"- **上次成功提交**：{pk.get('last_committed_at') or '首次运行'}",
        f"- **一致预期快照文件**：`{pk.get('snapshot_file')}`",
        f"- **全量来源取数状态（`all_sources_ok`）**：`{str(all_ok).lower()}`",
        f"- **是否允许短路结束（`short_circuit_eligible`）**：`{str(bool(pk.get('short_circuit_eligible', False))).lower()}`",
    ]
    if failures:
        lines.append("- **取数失败来源（严禁当成“本轮无新文档”，严禁走短路分支）**：")
        for f_item in failures:
            lines.append(f"  - ⚠️ `{f_item.get('source')}` 本轮取数失败（{f_item.get('error')}）")
    lines.extend([
        "",
        "## 一、自动触发提示（`auto_flags`，是否重要需按 `materiality.md` 判断）",
    ])
    if pk.get("auto_flags"):
        for f in pk["auto_flags"]:
            lines.append(f"- {f}")
    else:
        lines.append("- 无")

    c = pk.get("consensus") or {}
    p = c.get("price") or {}
    lines.extend(["", "## 二、股价与一致预期快照"])
    if "close" in p:
        bench = p.get("benchmark", "QQQ")
        lines.append(
            f"- **收盘（{p.get('as_of')}）**：{p.get('close')} 美元｜"
            f"1 日 {p.get('chg_1d_pct')}%（{bench} {p.get('bench_chg_1d_pct')}%）｜"
            f"5 日 {p.get('chg_5d_pct')}%（{bench} {p.get('bench_chg_5d_pct')}%）｜"
            f"距 3 个月高点 {p.get('drawdown_from_3m_high_pct')}%"
        )

    ee = c.get("earnings_estimate") if isinstance(c.get("earnings_estimate"), dict) else {}
    re_ = c.get("revenue_estimate") if isinstance(c.get("revenue_estimate"), dict) else {}
    et = c.get("eps_trend") if isinstance(c.get("eps_trend"), dict) else {}
    er = c.get("eps_revisions") if isinstance(c.get("eps_revisions"), dict) else {}
    for per in ("0q", "+1q", "0y", "+1y"):
        e_row = ee.get(per) if isinstance(ee.get(per), dict) else {}
        r_row = re_.get(per) if isinstance(re_.get(per), dict) else {}
        t_row = et.get(per) if isinstance(et.get(per), dict) else {}
        v_row = er.get(per) if isinstance(er.get(per), dict) else {}
        if not e_row and not r_row:
            continue
        rev_bn = round(float(r_row["avg"]) / 1e9, 2) if r_row.get("avg") is not None else None
        rev_ccy = str(r_row.get("currency") or e_row.get("currency") or c.get("currency") or "").strip()
        rev_unit = "十亿美元" if rev_ccy == "USD" else (f"十亿 {rev_ccy}" if rev_ccy else "十亿（币种未提供）")
        lines.append(
            f"- **{per}**：EPS 均值 {e_row.get('avg')}（区间 {e_row.get('low')} 至 {e_row.get('high')}，{e_row.get('numberOfAnalysts')} 家）｜"
            f"收入均值 {rev_bn} {rev_unit}｜"
            f"EPS 7/30 天前：{t_row.get('7daysAgo')} / {t_row.get('30daysAgo')}｜"
            f"近 7 天上调 {v_row.get('upLast7days')} / 下调 {v_row.get('downLast7Days')}"
        )

    pt = c.get("price_targets") if isinstance(c.get("price_targets"), dict) else {}
    if pt:
        lines.append(f"- **目标价**：均值 {pt.get('mean')}｜中位数 {pt.get('median')}｜区间 {pt.get('low')} 至 {pt.get('high')}")
    lines.append(f"- **修正差值（deltas）**：`{json.dumps(pk.get('deltas') or {}, ensure_ascii=False)}`")

    # 与上一份快照比较时的期间对齐披露：滚动与无期间信息都不算修正，必须让
    # 分析师看见"为什么没有 vs_last 数字"，而不是当成数据缺失去补采。
    pa = pk.get("deltas", {}).get("period_alignment") if isinstance(pk.get("deltas"), dict) else None
    if isinstance(pa, dict) and pa:
        lines.append("- **期间对齐（较上次运行的变化先按真实财报期间匹配）**：")
        for table, align in pa.items():
            if not isinstance(align, dict):
                continue
            for per, info in align.items():
                if not isinstance(info, dict):
                    continue
                if info.get("compare") == "rolled":
                    old_end = info.get("prev_same_key_period_end") or "未知"
                    lines.append(
                        f"  - 期间滚动：{table} {per} 由截至 {old_end} 滚动到截至 "
                        f"{info.get('cur_period_end')}，是统计窗口前移，不算预期修正，未计算较上次变化"
                    )
                elif info.get("compare") == "no_period_info":
                    side = "旧快照" if info.get("side") == "previous" else "本次快照"
                    lines.append(
                        f"  - {side}无期间信息，{table} {per} 无法按真实期间比较，未计算较上次变化"
                    )
                elif info.get("compare") == "matched" and info.get("prev_key"):
                    lines.append(
                        f"  - {table} {per} 与上一份快照的 {info['prev_key']} 是同一期间"
                        f"（截至 {info.get('period_end')}），较上次变化即对该期间计算"
                    )

    lines.extend(["", "## 三、内部库新文档（company-wiki / guidepoint / funda-ai / sales-notes / tmtb）"])
    int_status = internal_obj.get("status") if isinstance(internal_obj.get("status"), dict) else {}
    if int_status:
        lines.append(f"- **内部来源状态（`internal_status`）**：`{json.dumps(int_status, ensure_ascii=False)}`")
        for r_name in INTERNAL_ROUTES:
            st = int_status.get(r_name)
            if isinstance(st, dict) and not st.get("ok", False):
                lines.append(f"- ⚠️ **{r_name} 本轮取数失败（{st.get('error') or st.get('status') or 'unknown_error'}）**")
        for r_name in OPTIONAL_INTERNAL_ROUTES:
            st = int_status.get(r_name)
            if isinstance(st, dict) and not st.get("ok", False):
                lines.append(
                    f"- ⚠️ **可选来源 {r_name} 本轮取数失败（{st.get('error') or st.get('status') or 'unknown_error'}），仅作警告**"
                )
        gp_st = int_status.get("guidepoint")
        if isinstance(gp_st, dict) and gp_st.get("ok", False) and gp_st.get("returned", 0) == 0:
            lines.append("- **Guidepoint（摘录检索，非全量）**：本轮检索未命中")
    int_new = internal_obj.get("new") or {}
    if int_new:
        for did, info in int_new.items():
            lines.append(f"- `{did}`｜{info.get('date')}｜{info.get('route')}｜{info.get('title')}｜{info.get('from') or ''}")
            if info.get("snippet"):
                lines.append(f"  - 摘要：{info['snippet']}")
            # Guidepoint 问答正文：没有全文读取可回溯，随包原样给出
            for i, qa in enumerate(info.get("qa") or [], 1):
                if qa.get("question"):
                    lines.append(f"  - Q{i}：{qa['question']}")
                if qa.get("answer"):
                    lines.append(f"    A{i}：{qa['answer']}")
                if qa.get("context"):
                    lines.append(f"    （{qa['context']}）")
                if qa.get("citation"):
                    lines.append(f"    引用：{qa['citation']}")
    elif any(
        isinstance(int_status.get(r_name), dict) and not int_status[r_name].get("ok", False)
        for r_name in INTERNAL_ROUTES
    ):
        lines.append("- 本节存在取数失败来源（见上方告警），不可视为“本轮无新文档”")
    else:
        lines.append("- 无")

    lines.extend(["", "## 四、AlphaEngine 新研报与点评"])
    ae_st_entry = int_status.get("alphaengine")
    if isinstance(ae_st_entry, dict) and not ae_st_entry.get("ok", False):
        lines.append(f"- ⚠️ **alphaengine 本轮取数失败（{ae_st_entry.get('error') or ae_st_entry.get('status') or 'unknown_error'}）**")
    ae_state = ae_st_entry.get("ae_state") if isinstance(ae_st_entry, dict) else None
    skipped_backlog = (
        ae_st_entry.get("skipped_backlog")
        if isinstance(ae_st_entry, dict) and isinstance(ae_st_entry.get("skipped_backlog"), dict)
        else None
    )
    if skipped_backlog and skipped_backlog.get("since") and skipped_backlog.get("until"):
        until_skip = _coerce_iso_day(skipped_backlog.get("until"))
        actual_start = _day_shift(until_skip, 1) if until_skip else skipped_backlog["until"]
        backlog_note = str(
            ae_st_entry.get("note")
            or _format_ae_backlog_note(
                str(skipped_backlog["since"]),
                str(skipped_backlog["until"]),
                AE_MAX_BACKLOG_DAYS,
            )
        )
        lines.append(
            f"- **更早的积压已跳过**：{backlog_note}（逐日采集起点：{actual_start}）"
        )
    if isinstance(ae_st_entry, dict) and _is_source_status_incomplete(ae_st_entry):
        covered_str = (
            ae_state.get("covered_until") if isinstance(ae_state, dict) and ae_state.get("covered_until") else "?"
        )
        reason_str = (
            ae_st_entry.get("incomplete_reason")
            or (f"取数失败（{ae_st_entry.get('error')}）" if ae_st_entry.get("error") else None)
            or "未完成"
        )
        lines.append(
            f"- ⚠️ **alphaengine 本轮未扫完**：{reason_str}；"
            f"当前覆盖边界为 {covered_str}，下一轮从覆盖边界继续；"
            "本轮报告必须披露该来源不完整，不得当作“本轮无新文档”"
        )
    ae_new = ae_obj.get("new") or {}
    if ae_new:
        for did, info in ae_new.items():
            lines.append(f"- `{did}`｜{info.get('publish_time')}｜{info.get('title')}")
            if info.get("snippet"):
                lines.append(f"  - 摘要：{info['snippet']}")
    elif isinstance(ae_st_entry, dict) and not ae_st_entry.get("ok", False):
        lines.append("- alphaengine 本轮取数失败，不可视为“本轮无新文档”")
    else:
        lines.append("- 无")

    lines.extend(["", "## 五、SEC 新公告"])
    sec_status = sec_obj.get("status") if isinstance(sec_obj.get("status"), list) else []
    failed_sec = [st for st in sec_status if isinstance(st, dict) and not st.get("ok", False)]
    for st in failed_sec:
        lines.append(f"- ⚠️ **sec ({st.get('form')}) 本轮取数失败（{st.get('error') or 'failed'}）**")
    sec_new = sec_obj.get("new") or {}
    if sec_new:
        for acc, info in sec_new.items():
            lines.append(f"- `{acc}`｜{info.get('form')}｜提交日 {info.get('filing_date')}｜报告期 {info.get('report_date') or ''}")
    elif failed_sec:
        lines.append("- SEC 本轮取数失败，不可视为“本轮无新公告”")
    else:
        lines.append("- 无")

    return "\n".join(lines) + "\n"


def latest_previous_snapshot(consensus_dir: Path, current_file: Path, last_run_hint: str | None, ws_dir: Path) -> dict[str, Any] | None:
    if last_run_hint:
        hint_p = ws_dir / last_run_hint
        if hint_p.exists() and hint_p.resolve() != current_file.resolve():
            loaded = load_json(hint_p, None)
            if isinstance(loaded, dict):
                return loaded
    files = sorted(f for f in consensus_dir.glob("*.json") if f.resolve() != current_file.resolve())
    if not files:
        return None
    return load_json(files[-1], None)


def _has_legacy_bullbear_ae_state(last_run: Any) -> bool:
    """Return True when ``last_run`` carries per-query bullbear ``<ticker>_ae_state``."""
    if not isinstance(last_run, dict):
        return False
    for key, value in last_run.items():
        if (
            isinstance(key, str)
            and key.endswith("_ae_state")
            and isinstance(value, dict)
            and isinstance(value.get("queries"), list)
        ):
            return True
    return False


def _legacy_bullbear_covered_until(last_run: Any) -> str | None:
    """Extract the conservative earliest ``covered_until`` from a legacy bullbear ``last_run.json``."""
    if not isinstance(last_run, dict):
        return None
    days: list[str] = []
    for key, value in last_run.items():
        if not (isinstance(key, str) and key.endswith("_ae_state") and isinstance(value, dict)):
            continue
        queries = value.get("queries")
        if not isinstance(queries, list):
            continue
        for row in queries:
            if not isinstance(row, dict):
                continue
            day = _coerce_iso_day(row.get("covered_until"))
            if day:
                days.append(day)
    return min(days) if days else None


def _legacy_bullbear_lock_ticker(prev_last_run: Any, fallback_ticker: str | None = None) -> str | None:
    """Resolve the lowercase ticker matching bullbear's ``.<ticker>-collect.lock`` file."""
    if isinstance(prev_last_run, dict):
        for key, value in prev_last_run.items():
            if (
                isinstance(key, str)
                and key.endswith("_ae_state")
                and isinstance(value, dict)
                and isinstance(value.get("queries"), list)
            ):
                prefix = key[: -len("_ae_state")].strip().lower()
                if prefix:
                    return prefix
        raw_ticker = str(prev_last_run.get("ticker") or "").strip().lower()
        if raw_ticker:
            return raw_ticker
    fb = str(fallback_ticker or "").strip().lower()
    return fb or None


def _write_json_exclusive(path: Path, obj: Any) -> bool:
    """Create ``path`` exclusively; return False without overwriting if it already exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(obj, ensure_ascii=False, indent=2, default=str) + "\n").encode("utf-8")
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return False
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except BaseException:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return True


def _tracker_lock_path(tracker_dir: Path, prev_last_run: Any = None, fallback_ticker: str | None = None) -> Path:
    lock_ticker = _legacy_bullbear_lock_ticker(prev_last_run, fallback_ticker=fallback_ticker)
    return tracker_dir / (f".{lock_ticker}-collect.lock" if lock_ticker else ".collect.lock")


@contextlib.contextmanager
def _tracker_state_lock(tracker_dir: Path, prev_last_run: Any = None, *, ticker: str | None = None):
    """Acquire the same ``.<ticker>-collect.lock`` used by bullbear so shared tracker files never interleave."""
    tracker_dir.mkdir(parents=True, exist_ok=True)
    lock_path = _tracker_lock_path(tracker_dir, prev_last_run, fallback_ticker=ticker)
    try:
        import fcntl
    except ImportError:
        fcntl = None  # type: ignore[assignment]
    with lock_path.open("a+") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _preserve_legacy_bullbear_last_run(
    paths: dict[str, Path],
    prev_last_run: Any,
    *,
    ticker: str | None = None,
    already_locked: bool = False,
) -> None:
    """Migrate a legacy bullbear ``last_run.json`` once to ``bullbear_last_run.json`` under bullbear's lock."""
    bb_path = paths.get("bullbear_last_run")
    if bb_path is None or not _has_legacy_bullbear_ae_state(prev_last_run):
        return

    def _do_migrate() -> None:
        if bb_path.exists():
            return
        _write_json_exclusive(bb_path, prev_last_run)

    if already_locked:
        _do_migrate()
        return
    with _tracker_state_lock(paths["tracker"], prev_last_run, ticker=ticker):
        _do_migrate()


def _ae_state_of(last_run: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """读 last_run.json 里 AlphaEngine 的（包含式覆盖边界, None）。

    覆盖边界 ``ae_covered_until`` 表示这一天及之前都已扫完；旧状态文件含
    ``ae_resume.window.since``（包含式未扫起点）时先换算为 ``since - 1 天`` 再与
    ``ae_covered_until`` 取较早者，并一律丢弃 cursor。若旧文件为多空跟踪逐查询
    格式，兼容提取各查询最早的 ``covered_until``。两者均无时返回 (None, None)。"""
    covered = _migrate_ae_covered_until(
        last_run.get("ae_covered_until"),
        last_run.get("ae_resume"),
    )
    if not covered:
        covered = _legacy_bullbear_covered_until(last_run)
    return covered, None


def cmd_collect(args: argparse.Namespace) -> int:
    ws_dir = Path(args.workspace_dir).resolve()
    P = tracker_paths(ws_dir)
    ticker = args.ticker.upper().strip()

    # 启动即核 researchdata 调用路；两条都不可用是配置错误，一次性返回，不逐来源失败。
    transport = resolve_researchdata_transport()
    if transport["mode"] is None:
        print(
            json.dumps(
                {
                    "ok": False,
                    "status": RESEARCHDATA_TRANSPORT_UNCONFIGURED,
                    "ticker": ticker,
                    "error": transport["error"],
                    "hint": (
                        "沙箱内应经 PTC 包装模块（tools.researchdata）调用，或设 "
                        "DALTON_RESEARCHDATA_URL 走 HTTP 桥；两者皆不可用，本轮未采集任何来源，"
                        "按取数失败如实汇报，不要当成“本轮无新文档”"
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2

    thr = load_thresholds(ws_dir)
    meta = resolve_company_meta(ticker, ws_dir)

    last_run = load_json(P["last_run"], {})
    seen = set(load_json(P["seen"], []))

    now = now_et()
    until = now.date().isoformat()
    if args.since:
        since = args.since
    elif last_run.get("until"):
        since = (date.fromisoformat(str(last_run["until"])) - timedelta(days=1)).isoformat()
    else:
        since = (now.date() - timedelta(days=3)).isoformat()

    run_id = args.run_id or now.strftime("%Y%m%d-%H%M")
    run_dir = P["tracker"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    # 1. 拉取并保存一致预期快照到 data/consensus/<YYYY-MM-DD_HHMM>.json
    cons = fetch_consensus_snapshot(ticker, benchmark=meta["benchmark"])
    snap_name = f"{now.strftime('%Y-%m-%d_%H%M')}.json"
    snap_path = P["consensus"] / snap_name
    dump_json(snap_path, cons)

    prev_snap = latest_previous_snapshot(P["consensus"], snap_path, last_run.get("snapshot_file"), ws_dir)

    # 2. 检索内部库、AlphaEngine、SEC；AlphaEngine 按包含式覆盖边界采集：
    #    有旧状态时优先用迁移后的 ae_covered_until（无则以旧 last_run.until 兜底），
    #    首次运行传 None，由 _normalize_ae_boundary 将包含式 since 换算为 since - 1 天。
    ae_covered_until, ae_resume_prev = _ae_state_of(last_run)
    if not ae_covered_until:
        ae_covered_until = _coerce_iso_day(last_run.get("until"))
    internal_data, ae_data = collect_internal_and_ae(
        meta,
        since,
        until,
        seen,
        skip_ae=args.no_ae,
        ae_covered_until=ae_covered_until,
        ae_resume=ae_resume_prev,
        run_optional=False,
    )
    sec_data = collect_sec_filings(meta, since, seen)
    collect_optional_wechat_mp(
        meta,
        since,
        until,
        seen,
        internal_data=internal_data,
        ae_data=ae_data,
    )

    # 3. 计算一致预期变化与自动触发提示
    deltas, auto_flags = compute_consensus_deltas(
        cur=cons,
        prev=prev_snap,
        thr=thr,
        sec_new_count=len(sec_data["new"]),
    )

    failed_sources = summarize_source_failures(internal_data, ae_data, sec_data, cons)
    optional_warnings = summarize_optional_source_warnings(internal_data)
    all_sources_ok = len(failed_sources) == 0
    short_circuit_eligible = can_short_circuit(
        auto_flags=auto_flags,
        internal_data=internal_data,
        ae_data=ae_data,
        sec_data=sec_data,
        consensus_data=cons,
    )

    rel_snap = str(snap_path.relative_to(ws_dir))
    ae_status_now = internal_data["status"].get("alphaengine")
    ae_state = (
        ae_status_now.get("ae_state")
        if isinstance(ae_status_now, dict) and isinstance(ae_status_now.get("ae_state"), dict)
        else {"ran": False}
    )
    packet = {
        "ticker": ticker,
        "run_id": run_id,
        "since": since,
        "until": until,
        "last_committed_at": last_run.get("committed_at"),
        "snapshot_file": rel_snap,
        "thresholds": thr,
        "consensus": cons,
        "deltas": deltas,
        "auto_flags": auto_flags,
        "all_sources_ok": all_sources_ok,
        "failed_sources": failed_sources,
        **({"warnings": optional_warnings} if optional_warnings else {}),
        "short_circuit_eligible": short_circuit_eligible,
        # AE 覆盖边界状态：ran=false（--no-ae / 未推进任何日期的失败或旧缓存轮）时
        # ae_state 带回迁移后的原覆盖边界（不写入跳过积压、不存 cursor），由 commit
        # 固化到 last_run.json；未扫完时代理须按 packet.md 披露该来源不完整。
        "ae_state": ae_state,
        "internal_status": internal_data["status"],
        "internal": internal_data,
        "alphaengine": ae_data,
        "sec": sec_data,
        "x": {"status": [], "new": {}, "note": "X 由分析师在需要时用 WebSearch / x_api.search_posts 补充"},
    }

    pkt_json_path = run_dir / "packet.json"
    pkt_md_path = run_dir / "packet.md"
    dump_json(pkt_json_path, packet)
    pkt_md_path.write_text(render_packet_md(packet), encoding="utf-8")

    summary = {
        "ok": all_sources_ok,
        "all_sources_ok": all_sources_ok,
        "failed_sources": failed_sources,
        **({"warnings": optional_warnings} if optional_warnings else {}),
        "short_circuit_eligible": short_circuit_eligible,
        "ticker": ticker,
        "run_id": run_id,
        "since": since,
        "until": until,
        "packet_json": str(pkt_json_path.relative_to(ws_dir)),
        "packet_md": str(pkt_md_path.relative_to(ws_dir)),
        "snapshot_file": rel_snap,
        "auto_flags": auto_flags,
        "internal_status": internal_data["status"],
        "alphaengine_status": ae_data["status"],
        "sec_status": sec_data["status"],
        "ae_state": ae_state,
        "counts": {
            "internal": len(internal_data["new"]),
            "alphaengine": len(ae_data["new"]),
            "sec": len(sec_data["new"]),
            "x": 0,
        },
        "next": (
            f"python3 .agents/skills/dalton-thesis-delta/scripts/collect.py commit "
            f"--workspace-dir {ws_dir} --run-id {run_id} --material yes|no --summary '...'"
        ),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _validate_ae_state(
    pk: dict[str, Any],
    prev_last_run: dict[str, Any] | None = None,
) -> str | None:
    """校验 commit 前的 AlphaEngine 状态，放行多日推进（含 partial_days）与积压跳跃，
    拒绝日期关系矛盾或凭 has_more=false 把未完成窗口推进到终点的数据包；保留旧格式兼容。

    返回合法性错误字符串，或 None 表示通过。
    """
    raw_ae_state = pk.get("ae_state")
    if raw_ae_state is None:
        return None
    if not isinstance(raw_ae_state, dict):
        return "packet.ae_state 必须是对象"
    pk_until = _coerce_iso_day(pk.get("until"))
    if not pk_until:
        return None
    pk_since = _coerce_iso_day(pk.get("since"))
    covered = _migrate_ae_covered_until(
        raw_ae_state.get("covered_until"),
        raw_ae_state.get("resume"),
    )
    prev_covered, _ = _ae_state_of(prev_last_run or {})
    if covered and covered > pk_until and (not prev_covered or covered > prev_covered):
        return f"ae_state.covered_until（{covered}）晚于数据包窗口终点（{pk_until}）"

    int_status = pk.get("internal_status") if isinstance(pk.get("internal_status"), dict) else {}
    ae_st = int_status.get("alphaengine") if isinstance(int_status.get("alphaengine"), dict) else {}

    skipped_backlog = raw_ae_state.get("skipped_backlog")
    if skipped_backlog is None:
        skipped_backlog = ae_st.get("skipped_backlog")
    skip_until: str | None = None
    if skipped_backlog is not None:
        if not isinstance(skipped_backlog, dict):
            return "ae_state.skipped_backlog 必须是对象"
        skip_since = _coerce_iso_day(skipped_backlog.get("since"))
        skip_until = _coerce_iso_day(skipped_backlog.get("until"))
        if not skip_since or not skip_until or skip_since > skip_until or skip_until >= pk_until:
            return f"ae_state.skipped_backlog 日期区间非法：{skipped_backlog!r}"
        if raw_ae_state.get("ran") is False:
            return "未推进覆盖边界（ran=false）的 AE 状态不能包含 skipped_backlog"
        if not covered or skip_until >= covered:
            return f"ae_state.skipped_backlog 终点（{skip_until}）必须早于 covered_until（{covered}）"

    # 待采窗口下界：有积压跳跃时为 skip_until + 1；否则取 prev_covered + 1 与 pk_since 的较早者（兼容回看/补采）
    lower_candidates: list[str] = []
    if skip_until is not None:
        lower_candidates.append(_day_shift(skip_until, 1))
    else:
        if prev_covered:
            lower_candidates.append(_day_shift(prev_covered, 1))
        if pk_since:
            lower_candidates.append(pk_since)
    lower_bound = min(lower_candidates) if lower_candidates else None

    raw_partial = raw_ae_state.get("partial_days")
    if raw_partial is None and "partial_days" in ae_st:
        raw_partial = ae_st.get("partial_days")
    partial_days: list[str] = []
    if raw_partial is not None:
        if not isinstance(raw_partial, list):
            return "ae_state.partial_days 必须是列表"
        for item in raw_partial:
            day = _coerce_iso_day(item)
            if not day or day > pk_until:
                return f"ae_state.partial_days 包含非法日期：{item!r}"
            if not covered or day > covered:
                return f"ae_state.partial_days（{day}）不能晚于 covered_until（{covered}）"
            if skip_until is not None and day <= skip_until:
                return f"ae_state.partial_days（{day}）不能落在 skipped_backlog 区间内"
            if lower_bound is not None and day < lower_bound:
                return f"ae_state.partial_days（{day}）早于本轮窗口起点（{lower_bound}）"
            partial_days.append(day)

    # 校验未完成窗口不得非正常推进至 pk_until（保留对不含 internal_status.alphaengine 的旧格式包兼容）
    if ae_st and not ae_st.get("skipped"):
        st_incomplete = (
            ae_st.get("ok") is False
            or ae_st.get("completed") is False
            or ae_st.get("incomplete") is True
        )
        if not st_incomplete and partial_days:
            return "完成的 AE 状态不能包含 partial_days"
        if st_incomplete and covered == pk_until and (not prev_covered or covered > prev_covered):
            reason = str(ae_st.get("incomplete_reason") or "")
            stop_markers = (
                "未扫日期",
                "留待下一轮",
                "取数失败",
                "窗口未扫完",
                "过期缓存",
                "游标失效重扫后",
            )
            no_stop_markers = not any(m in reason for m in stop_markers)
            clean_ok = (
                ae_st.get("ok") is True
                and not ae_st.get("error")
                and not ae_st.get("stale")
                and no_stop_markers
            )
            has_partial_field = ("partial_days" in raw_ae_state) or ("partial_days" in ae_st)
            allow_partial_advance = clean_ok and (
                (
                    bool(partial_days)
                    and "当天超过翻页上限，只取了前" in reason
                    and (pk_until in partial_days or ae_st.get("has_more") is False)
                )
                or (
                    not has_partial_field
                    and "超过翻页上限" in reason
                )
            )
            if not allow_partial_advance:
                return "未完成的 AE 查询不能把 covered_until 推进到数据包窗口终点"
    return None


def cmd_commit(args: argparse.Namespace) -> int:
    ws_dir = Path(args.workspace_dir).resolve()
    P = tracker_paths(ws_dir)
    pkt_path = P["tracker"] / args.run_id / "packet.json"
    pk = load_json(pkt_path, None)
    if not isinstance(pk, dict):
        print(json.dumps({"ok": False, "error": f"找不到数据包: {pkt_path}"}, ensure_ascii=False))
        return 2

    commit_ticker = pk.get("ticker") or args.ticker
    with _tracker_state_lock(P["tracker"], ticker=commit_ticker):
        prev_last_run = load_json(P["last_run"], {})
        ae_err = _validate_ae_state(pk, prev_last_run)
        if ae_err:
            print(json.dumps({"ok": False, "status": "bad_ae_state", "error": ae_err}, ensure_ascii=False))
            return 2

        seen = set(load_json(P["seen"], []))
        new_ids = (
            set((pk.get("internal") or {}).get("new") or {})
            | set((pk.get("alphaengine") or {}).get("new") or {})
            | set((pk.get("sec") or {}).get("new") or {})
            | set((pk.get("x") or {}).get("new") or {})
        )
        seen |= new_ids
        dump_json(P["seen"], sorted(seen))

        committed_at = now_et().isoformat()
        # AE 状态：统一按迁移规则从 packet.ae_state 解析包含式覆盖边界（兼容升级前生成
        # 的带 resume.window.since/cursor 的旧 packet.json：取 covered_until 与
        # resume.window.since - 1 天 较早者并丢弃 cursor）；若旧 packet 缺失 ae_state，
        # 回退从上一份 last_run.json 迁移。ae_resume 固定写 None。
        ae_state = pk.get("ae_state") if isinstance(pk.get("ae_state"), dict) else {}
        ae_covered_until = _migrate_ae_covered_until(
            ae_state.get("covered_until"),
            ae_state.get("resume"),
        )
        if not ae_covered_until:
            ae_covered_until, _ = _ae_state_of(prev_last_run)
        last_run_obj = {
            "ticker": commit_ticker,
            "run_id": args.run_id,
            "committed_at": committed_at,
            "since": pk.get("since"),
            "until": pk.get("until"),
            "snapshot_file": pk.get("snapshot_file"),
            "material": args.material,
            "summary": args.summary.strip(),
            # AlphaEngine 覆盖边界（按整段或逐日推进，与全局 until 解耦）；跨轮续采
            # 不再保存 cursor，ae_resume 固定为 None。
            "ae_covered_until": ae_covered_until,
            "ae_resume": None,
        }
        _preserve_legacy_bullbear_last_run(P, prev_last_run, ticker=commit_ticker, already_locked=True)
        dump_json(P["last_run"], last_run_obj)

        P["log"].parent.mkdir(parents=True, exist_ok=True)
        with P["log"].open("a", encoding="utf-8") as f:
            f.write(f"{now_et().strftime('%Y-%m-%d %H:%M')} | {args.run_id} | material={args.material} | {args.summary.strip()}\n")

    res = {
        "ok": True,
        "committed": args.run_id,
        "material": args.material,
        "new_ids_marked_seen": len(new_ids),
        "seen_total": len(seen),
        "last_run_file": str(P["last_run"].relative_to(ws_dir)),
        "updates_log": str(P["log"].relative_to(ws_dir)),
    }
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    ws_dir = Path(args.workspace_dir).resolve()
    P = tracker_paths(ws_dir)
    recent_log = P["log"].read_text(encoding="utf-8").splitlines()[-10:] if P["log"].exists() else []
    snaps = sorted(P["consensus"].glob("*.json")) if P["consensus"].exists() else []
    res = {
        "ok": True,
        "workspace_dir": str(ws_dir),
        "last_run": load_json(P["last_run"], {}),
        "seen_count": len(load_json(P["seen"], [])),
        "snapshots_count": len(snaps),
        "latest_snapshot": str(snaps[-1].relative_to(ws_dir)) if snaps else None,
        "recent_log": recent_log,
    }
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_self_test() -> int:
    thr = load_json(DEFAULT_THRESHOLDS_PATH, {})
    required_keys = {
        "eps_fy1_vs_last_pct": 1.0,
        "eps_fy1_vs_7d_pct": 2.0,
        "rev_fy1_or_q1_vs_last_pct": 0.7,
        "target_price_vs_last_pct": 2.0,
        "down_revisions_7d_min": 5,
        "price_1d_pct": 4.0,
        "price_5d_pct": 8.0,
        "any_new_sec_filing": True,
    }
    thr_ok = all(thr.get(k) == v for k, v in required_keys.items())

    prev = {
        "fetched_at": "2026-10-17T21:00:00-04:00",
        "earnings_estimate": {"+1y": {"avg": 30.0, "period_end": "2027-12-31"}},
        "revenue_estimate": {"+1y": {"avg": 200e9, "period_end": "2027-12-31"}},
        "price_targets": {"mean": 600.0},
    }
    cur = {
        "fetched_at": "2026-10-18T21:00:00-04:00",
        "earnings_estimate": {
            "+1y": {"avg": 30.6, "period_end": "2027-12-31"},  # +2.0% vs last
            # 0q 滚动：上一份 0q 截至 2026-09-30，本次 0q 截至 2026-12-31，
            # 同名直减会得到 +3.39% 的假上修，必须拒绝。
            "0q": {"avg": 1.03, "period_end": "2026-12-31"},
        },
        "revenue_estimate": {
            "+1y": {"avg": 202e9, "period_end": "2027-12-31"},  # +1.0% vs last
            "0q": {"avg": 2.07e9, "period_end": "2026-12-31"},
        },
        "eps_trend": {"+1y": {"current": 30.6, "7daysAgo": 29.8}},  # +2.68% vs 7d
        "eps_revisions": {"+1y": {"upLast7days": 8, "downLast7Days": 6}},
        "price_targets": {"mean": 618.0},  # +3.0% vs last
        "price": {"chg_1d_pct": -4.5, "chg_5d_pct": -8.2, "benchmark": "QQQ", "bench_chg_1d_pct": -0.8, "bench_chg_5d_pct": -1.5},
    }
    prev_rolled = {
        "fetched_at": "2026-10-16T21:00:00-04:00",
        "earnings_estimate": {"0q": {"avg": 0.996, "period_end": "2026-09-30"}},
        "revenue_estimate": {"0q": {"avg": 2.002e9, "period_end": "2026-09-30"}},
    }
    deltas, flags = compute_consensus_deltas(cur, prev, thr, sec_new_count=1)
    deltas_roll, flags_roll = compute_consensus_deltas(cur, prev_rolled, thr, sec_new_count=0)
    checks = {
        "default_thresholds_exact": thr_ok,
        "eps_fy1_delta_2pct": deltas.get("eps_+1y_vs_last_pct") == 2.0,
        "rev_fy1_delta_1pct": deltas.get("rev_+1y_vs_last_pct") == 1.0,
        "pt_delta_3pct": deltas.get("target_price_vs_last_pct") == 3.0,
        "flags_triggered": len(flags) == 8,
        # 旧 0q(截至 09-30) 与新 0q(截至 12-31) 期间不同：不算修正、不触发阈值。
        "period_roll_not_a_revision": (
            deltas_roll.get("eps_0q_vs_last_pct") is None
            and deltas_roll.get("rev_0q_vs_last_pct") is None
            and (deltas_roll.get("period_alignment") or {}).get("earnings_estimate", {}).get("0q", {}).get("compare") == "rolled"
            and not any("0q" in f for f in flags_roll)
        ),
    }
    ok = all(checks.values())
    print(json.dumps({"ok": ok, "checks": checks, "sample_flags": flags}, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Dalton 每晚 thesis 增量采集与状态提交工具 (PS.11)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_col = sub.add_parser("collect", help="采集一致预期快照与增量包，写入 research/tracker/<run_id>/")
    p_col.add_argument("--ticker", required=True, help="目标股票代码，如 META")
    p_col.add_argument("--workspace-dir", default=".", help="公司工作区目录路径（默认当前目录）")
    p_col.add_argument("--since", help="检索窗口起始日期 YYYY-MM-DD（默认上次 until - 1 天，首次回看 3 天）")
    p_col.add_argument("--run-id", help="指定 run_id（默认按美东时间 YYYYMMDD-HHMM 生成）")
    p_col.add_argument("--no-ae", action="store_true", help="跳过 AlphaEngine 检索")
    p_col.add_argument("--no-web", action="store_true", help="跳过公开网页/X 检索")
    p_col.add_argument("--json", action="store_true", help="输出 JSON 格式")

    p_com = sub.add_parser("commit", help="提交本轮增量结果，更新 seen.json、last_run.json 与 updates.log")
    p_com.add_argument("--workspace-dir", default=".", help="公司工作区目录路径（默认当前目录）")
    p_com.add_argument("--ticker", help="目标股票代码（可选，默认从 packet.json 读取）")
    p_com.add_argument("--run-id", required=True, help="要提交的 run_id")
    p_com.add_argument("--material", choices=["yes", "no"], required=True, help="本轮是否有重要变化")
    p_com.add_argument("--summary", required=True, help="本轮一句话结论摘要")

    p_st = sub.add_parser("status", help="查看工作区增量跟踪状态")
    p_st.add_argument("--workspace-dir", default=".", help="公司工作区目录路径（默认当前目录）")
    p_st.add_argument("--ticker", help="股票代码")

    sub.add_parser("self-test", help="验证默认阈值与一致预期差值计算")

    args = parser.parse_args()
    if args.cmd == "collect":
        return cmd_collect(args)
    if args.cmd == "commit":
        return cmd_commit(args)
    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "self-test":
        return cmd_self_test()
    return 1


if __name__ == "__main__":
    sys.exit(main())
