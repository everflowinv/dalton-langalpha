#!/usr/bin/env python3
"""
calendar_state.py — Atomic ledger management CLI for Dalton earnings calendar (PS.7).

Subcommands:
  list    : Read coverage.yaml and earnings-calendar.json, print unique counts and entries.
  check   : Check a ticker's status and date against the ledger (`--ticker --date`).
  mark    : Atomically update a company's ledger entry (confirmed or pending/estimated), recording history on date changes.
  roll    : Roll confirmed entries whose release date (`date`) is strictly before `--today` into `reported`, and re-register as `pending` for the next quarter.
  diff    : Reconcile scan JSONL file(s) (`--scan <jsonl>`) against the ledger and optionally verify automation JSON files.
  publish : Validate and publish earnings-calendar.json to PUT /api/v1/dalton/earnings/calendar/mirror (max 1 MB).
            Requires an explicit backend URL (--api-url or DALTON_API_URL/LANGALPHA_API_URL/API_BASE_URL);
            without one it exits with no_api_url — inside a sandbox use the dalton_publish_earnings_calendar tool instead.
"""

import argparse
from datetime import date, datetime, timezone
import glob
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo


MAX_MIRROR_BYTES = 1_048_576  # 1 MB


CHAIN_BY_TIER = {
    "core": ["tm3", "t0", "tp1"],
    "watch": ["t0"],
    "radar": [],
}
DEFAULT_EARNINGS_CALENDAR_BY_TIER = {
    "core": True,
    "watch": True,
    "radar": False,
}
VALID_STAGES = ("tm3", "t0", "tp1")
EMPTY_SCAN_STATUS = "empty_scan"


def _default_scan_path(state_path: Path, today_str: str | None = None) -> Path:
    day = today_str or date.today().isoformat()
    return state_path.parent / "research" / f"earnings-scan-{day}.jsonl"


def _write_empty_scan_file(scan_path: Path, *, as_of: str) -> Path:
    scan_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "status": EMPTY_SCAN_STATUS,
        "eligible_count": 0,
        "as_of": as_of,
        "notes": "本轮符合财报日历条件的覆盖公司为 0 家",
    }
    scan_path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
    return scan_path


def _is_empty_scan_record(rec: Any) -> bool:
    return (
        isinstance(rec, dict)
        and not str(rec.get("ticker") or "").strip()
        and str(rec.get("status") or "").strip().lower() == EMPTY_SCAN_STATUS
    )


def _default_state_path() -> Path:
    env_path = os.environ.get("DALTON_EARNINGS_CALENDAR_PATH")
    if env_path:
        return Path(env_path)
    local = Path("dalton/earnings-calendar.json")
    via_home = Path("Home/dalton/earnings-calendar.json")
    # The Research Director's working directory IS the Home workspace root;
    # from there the old Home-first guess made `mark` create
    # Home/Home/dalton/earnings-calendar.json on first write. `Home/dalton/...`
    # stays a candidate only when a Home/ subdirectory actually exists.
    if Path.cwd().name == "Home":
        # The server tool and the completion contract read exactly this path,
        # so from Home it is the only answer. A ledger an older run left at
        # Home/dalton/... is moved here once rather than written to forever.
        if not local.exists() and via_home.exists():
            local.parent.mkdir(parents=True, exist_ok=True)
            via_home.replace(local)
        return local
    if not Path("Home").is_dir():
        candidates = [local, Path("../Home/dalton/earnings-calendar.json")]
    else:
        candidates = [via_home, local, Path("../Home/dalton/earnings-calendar.json")]
    for c in candidates:
        if c.exists():
            return c
    return candidates[0]


def _default_coverage_path() -> Path | None:
    env_path = os.environ.get("DALTON_COVERAGE_PATH")
    if env_path and Path(env_path).exists():
        return Path(env_path)
    candidates = [
        Path("Home/dalton/coverage.yaml"),
        Path("dalton/coverage.yaml"),
        Path("../Home/dalton/coverage.yaml"),
        Path("config/dalton/coverage.yaml"),
    ]
    for c in candidates:
        if c.exists():
            return c
    return None


def _load_yaml_or_json(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore
    except ImportError:
        yaml = None
    if yaml is not None:
        data = yaml.safe_load(text)
        if not isinstance(data, dict):
            raise ValueError(f"Coverage file must decode to a mapping: {path}")
        return data
    try:
        data = json.loads(text)
    except Exception:
        return _minimal_coverage_yaml_parse(text)
    if not isinstance(data, dict):
        raise ValueError(f"Coverage file must decode to a JSON object: {path}")
    return data


def _minimal_coverage_yaml_parse(text: str) -> dict:
    """Stdlib fallback parser for `companies:` list in coverage.yaml if PyYAML is unavailable."""
    companies: list[dict] = []
    cur: dict | None = None
    in_companies = False
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if line.startswith("companies:"):
            in_companies = True
            continue
        if not in_companies:
            continue
        if re.match(r"^\S", line):
            break
        m_item = re.match(r"^\s*-\s+ticker:\s*(.+)$", line)
        if m_item:
            if cur:
                companies.append(cur)
            cur = {"ticker": m_item.group(1).strip().strip("\"'")}
            continue
        if cur is not None:
            m_kv = re.match(r"^\s+([a-zA-Z0-9_]+):\s*(.+)$", line)
            if m_kv:
                k, v = m_kv.group(1), m_kv.group(2).strip()
                if k in ("name", "tier", "market", "note", "coverage_stage"):
                    cur[k] = None if v == "null" else v.strip("\"'")
                elif k == "workspace" and "status:" in v:
                    m_ws = re.search(r"status:\s*([a-zA-Z0-9_]+)", v)
                    cur["workspace"] = {"status": m_ws.group(1) if m_ws else "unknown"}
                elif k == "earnings" and "group:" in v:
                    m_gr = re.search(r"group:\s*([A-Za-z0-9]+)", v)
                    m_ir = re.search(r"ir_url:\s*([^\s,}]+)", v)
                    cur["earnings"] = {
                        "group": m_gr.group(1).strip("\"'") if m_gr else None,
                        "ir_url": m_ir.group(1).strip("\"'") if m_ir else None,
                    }
    if cur:
        companies.append(cur)
    return {"companies": companies}


def load_coverage_doc(
    coverage_path: Path | None = None,
    *,
    required: bool = False,
) -> tuple[dict[str, dict], dict[str, dict]]:
    """Return ``(companies_by_ticker, tier_policies_by_tier)`` from ``coverage.yaml``."""
    p = coverage_path if coverage_path is not None else _default_coverage_path()
    if not p or not p.exists():
        if required:
            raise FileNotFoundError(
                f"Coverage file not found: {p}" if p else "Coverage file not found"
            )
        return {}, {}
    raw = _load_yaml_or_json(p)
    raw_companies = raw.get("companies")
    if raw_companies is not None and not isinstance(raw_companies, list):
        raise ValueError(f"Coverage file 'companies' must be a list: {p}")
    result: dict[str, dict] = {}
    for item in raw_companies or []:
        if isinstance(item, dict) and item.get("ticker"):
            t = str(item["ticker"]).upper()
            result[t] = item
    raw_policies = raw.get("tier_policies")
    policies: dict[str, dict] = {}
    if isinstance(raw_policies, dict):
        for tier_k, pol in raw_policies.items():
            if isinstance(pol, dict):
                policies[str(tier_k).strip().lower()] = pol
    return result, policies


def load_coverage(coverage_path: Path | None = None) -> dict[str, dict]:
    companies, _ = load_coverage_doc(coverage_path)
    return companies


def load_ledger(state_path: Path, create: bool = False) -> dict:
    if not state_path.exists():
        st = {
            "updated": date.today().isoformat(),
            "entries": {},
            "reported": [],
        }
        if create:
            save_ledger_atomic(state_path, st)
        return st
    with state_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if "entries" not in data or not isinstance(data["entries"], dict):
        data["entries"] = {}
    if "reported" not in data or not isinstance(data["reported"], list):
        data["reported"] = []
    return data


def save_ledger_atomic(state_path: Path, ledger: dict) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(state_path.suffix + f".{os.getpid()}.tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(ledger, f, ensure_ascii=False, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, state_path)


def advance_quarter_label(q_label: str | None) -> str | None:
    """Advance quarter label to next sequential period (e.g. FY26Q3 -> FY26Q4, FY26Q4 -> FY27Q1)."""
    if not q_label:
        return None
    s = q_label.strip()
    # Pattern 1: FY26Q3 or FY2026Q3
    m = re.match(r"^(FY\d{2,4})Q([1-4])$", s, re.IGNORECASE)
    if m:
        fy_prefix, q_num = m.group(1), int(m.group(2))
        if q_num < 4:
            return f"{fy_prefix.upper()}Q{q_num + 1}"
        yr_str = fy_prefix[2:]
        next_yr = int(yr_str) + 1
        fmt = f"{next_yr:02d}" if len(yr_str) == 2 else f"{next_yr:04d}"
        return f"FY{fmt}Q1"
    # Pattern 2: Q2 2026 or FQ4 2026
    m2 = re.match(r"^(F?Q)([1-4])\s+(\d{4})$", s, re.IGNORECASE)
    if m2:
        prefix, q_num, yr = m2.group(1).upper(), int(m2.group(2)), int(m2.group(3))
        if q_num < 4:
            return f"{prefix}{q_num + 1} {yr}"
        return f"{prefix}1 {yr + 1}"
    # Pattern 3: FY26H1 / FY26H2
    m3 = re.match(r"^(FY\d{2,4})H([12])$", s, re.IGNORECASE)
    if m3:
        fy_prefix, h_num = m3.group(1), int(m3.group(2))
        if h_num == 1:
            return f"{fy_prefix.upper()}H2"
        yr_str = fy_prefix[2:]
        next_yr = int(yr_str) + 1
        fmt = f"{next_yr:02d}" if len(yr_str) == 2 else f"{next_yr:04d}"
        return f"FY{fmt}H1"
    return s


def slug_ticker(ticker: str) -> str:
    return ticker.strip().lower().replace(".", "-")


def resolve_earnings_calendar_enabled(
    tier: str | None,
    *,
    tier_policies: dict[str, dict] | None = None,
    task_overrides: dict | None = None,
) -> bool:
    """Resolve whether ``tier`` (with optional company override) is included in the earnings calendar.

    Order of precedence: per-company ``task_overrides.earnings_calendar`` ->
    user ``tier_policies[tier].earnings_calendar`` -> ``DEFAULT_EARNINGS_CALENDAR_BY_TIER``
    (``core`` / ``watch`` default True; ``radar`` and unknown tiers default False).
    """
    if isinstance(task_overrides, dict) and isinstance(task_overrides.get("earnings_calendar"), bool):
        return task_overrides["earnings_calendar"]
    tier_key = str(tier or "").strip().lower()
    if isinstance(tier_policies, dict):
        pol = tier_policies.get(tier_key)
        if isinstance(pol, dict) and isinstance(pol.get("earnings_calendar"), bool):
            return pol["earnings_calendar"]
    return bool(DEFAULT_EARNINGS_CALENDAR_BY_TIER.get(tier_key, False))


def _is_calendar_enabled_for_ticker(
    ticker: str,
    *,
    coverage: dict[str, dict[str, Any]],
    tier_policies: dict[str, dict[str, Any]] | None,
    entry: dict[str, Any] | None = None,
) -> bool:
    """Return True when ``ticker`` should be included in the earnings calendar under live policies."""
    sym = str(ticker or "").strip().upper()
    cov = coverage.get(sym) if isinstance(coverage, dict) else None
    if isinstance(cov, dict):
        raw_tier = str(
            cov.get("tier") or (entry.get("tier") if isinstance(entry, dict) else "") or ""
        ).strip().lower()
        if not raw_tier:
            # Ticker-only shared Home coverage entry has no tier metadata; keep eligible
            return True
        return resolve_earnings_calendar_enabled(
            raw_tier,
            tier_policies=tier_policies,
            task_overrides=cov.get("task_overrides") if isinstance(cov.get("task_overrides"), dict) else None,
        )
    if isinstance(entry, dict):
        raw_tier = str(entry.get("tier") or "").strip().lower()
        if raw_tier:
            return resolve_earnings_calendar_enabled(raw_tier, tier_policies=tier_policies)
    return True


def resolve_earnings_stages(
    tier: str | None,
    *,
    tier_policies: dict[str, dict] | None = None,
    task_overrides: dict | None = None,
) -> list[str]:
    """Resolve ordered earnings automation stages for ``tier``.

    Order of precedence: per-company ``task_overrides.earnings_stages`` ->
    user ``tier_policies[tier].earnings_stages`` -> ``CHAIN_BY_TIER``.
    ``radar`` and any unknown tier default to the empty list ``[]``.
    """
    if isinstance(task_overrides, dict) and isinstance(task_overrides.get("earnings_stages"), list):
        ov_set = {str(s or "").strip().lower() for s in task_overrides["earnings_stages"]}
        return [s for s in VALID_STAGES if s in ov_set]
    tier_key = str(tier or "").strip().lower()
    if isinstance(tier_policies, dict):
        pol = tier_policies.get(tier_key)
        if isinstance(pol, dict) and isinstance(pol.get("earnings_stages"), list):
            p_set = {str(s or "").strip().lower() for s in pol["earnings_stages"]}
            return [s for s in VALID_STAGES if s in p_set]
    return list(CHAIN_BY_TIER.get(tier_key, []))


def default_automations_for_stages(
    ticker: str,
    quarter: str,
    stages: list[str],
) -> dict[str, str]:
    if not stages:
        return {}
    t_slug = slug_ticker(ticker)
    q_slug = quarter.strip().lower().replace(" ", "")
    return {k: f"dalton-{t_slug}-earn-{q_slug}-{k}.json" for k in stages}


def default_automations_for(
    ticker: str,
    quarter: str,
    tier: str = "Core",
    *,
    workspace_id: str | None = "present",
    tier_policies: dict[str, dict] | None = None,
    task_overrides: dict | None = None,
) -> dict[str, str]:
    if not workspace_id:
        return {}
    keys = resolve_earnings_stages(
        tier,
        tier_policies=tier_policies,
        task_overrides=task_overrides,
    )
    return default_automations_for_stages(ticker, quarter, keys)


def _eligible_calendar_tickers(
    *,
    coverage: dict[str, dict[str, Any]],
    tier_policies: dict[str, dict[str, Any]] | None,
    entries: dict[str, dict[str, Any]],
) -> list[str]:
    """Return ordered tickers eligible for the earnings calendar under live coverage & ledger."""
    eligible: list[str] = []
    all_tickers = list(dict.fromkeys(list(coverage.keys()) + list(entries.keys())))
    for t in all_tickers:
        cov = coverage.get(t, {})
        ent = entries.get(t, {})
        if cov.get("is_private") and not ent:
            continue
        if not _is_calendar_enabled_for_ticker(
            t, coverage=coverage, tier_policies=tier_policies, entry=ent or None
        ):
            continue
        eligible.append(t)
    return eligible


def cmd_list(args: argparse.Namespace) -> int:
    state_path = Path(args.state) if args.state else _default_state_path()
    cov_path = Path(args.coverage) if args.coverage else _default_coverage_path()
    coverage, tier_policies = load_coverage_doc(cov_path, required=True)
    ledger = load_ledger(state_path, create=False)
    entries = ledger.get("entries", {})

    eligible_tickers = _eligible_calendar_tickers(
        coverage=coverage,
        tier_policies=tier_policies,
        entries=entries,
    )
    merged: list[dict] = []
    for t in eligible_tickers:
        cov = coverage.get(t, {})
        ent = entries.get(t, {})
        tier = str(cov.get("tier") or ent.get("tier") or "Watch").capitalize()
        grp = (cov.get("earnings") or {}).get("group") if isinstance(cov.get("earnings"), dict) else None
        status = ent.get("status", "pending")
        date_status = ent.get("date_status", "unannounced")
        ws_obj = cov.get("workspace") if isinstance(cov.get("workspace"), dict) else {}
        ws_status = (
            ws_obj.get("status")
            if ws_obj.get("status")
            else ("active" if (ent.get("workspace_id") or ws_obj.get("workspace_id")) else "none")
        )
        ws_id = ent.get("workspace_id") or ws_obj.get("workspace_id")
        row = {
            "ticker": t,
            "name": ent.get("name") or cov.get("name") or t,
            "tier": tier,
            "group": grp,
            "workspace_status": ws_status,
            "workspace_id": ws_id,
            "has_workspace": bool(ws_id),
            "status": status,
            "date_status": date_status,
            "quarter": ent.get("quarter"),
            "date": ent.get("date") or ent.get("tentative_date"),
            "timing": ent.get("timing"),
            "fiscal_note": ent.get("fiscal_note") or cov.get("note"),
        }
        if args.tier and row["tier"].lower() != args.tier.lower():
            continue
        if args.group and (row["group"] or "").upper() != args.group.upper():
            continue
        if args.status and row["status"].lower() != args.status.lower():
            continue
        merged.append(row)

    counts = {
        "total": len(merged),
        "confirmed": sum(1 for r in merged if r["status"] == "confirmed"),
        "pending": sum(1 for r in merged if r["status"] == "pending"),
        "estimated_pending": sum(1 for r in merged if r["date_status"] == "estimated"),
        "reported_history_count": len(ledger.get("reported", [])),
    }

    empty_scan_path: Path | None = None
    if len(eligible_tickers) == 0 and len(merged) == 0 and not (args.tier or args.group or args.status):
        today_str = getattr(args, "today", None) or date.today().isoformat()
        empty_scan_path = _write_empty_scan_file(
            _default_scan_path(state_path, today_str),
            as_of=today_str,
        )

    if args.json:
        payload: dict[str, Any] = {
            "ok": True,
            "state_path": str(state_path),
            "coverage_path": str(cov_path) if cov_path else None,
            "updated": ledger.get("updated"),
            "counts": counts,
            "companies": merged,
        }
        if empty_scan_path is not None:
            payload["empty_scan_file"] = str(empty_scan_path)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"Ledger: {state_path} (updated {ledger.get('updated')}) | "
            f"total={counts['total']} confirmed={counts['confirmed']} "
            f"pending={counts['pending']} (待确认={counts['estimated_pending']}) "
            f"reported={counts['reported_history_count']}"
        )
        if empty_scan_path is not None:
            print(f"Empty scan written: {empty_scan_path}")
        for r in merged:
            d_str = r["date"] or "-"
            if r["date_status"] == "estimated" and r["date"]:
                d_str = f"{r['date']}(待确认)"
            print(
                f"  [{r['tier']:5s}] {r['ticker']:8s} {r['status']:9s} {r['quarter'] or '-':8s} "
                f"{d_str:18s} {r['timing'] or '-':7s} {r['name']}"
            )
    return 0


def _resolve_live_stage_scope(
    ticker: str,
    *,
    coverage: dict[str, dict[str, Any]],
    tier_policies: dict[str, dict[str, Any]] | None,
    workspace_id: str | None,
) -> tuple[str | None, list[str]]:
    """Single source of truth for ``check`` / ``mark`` / ``diff``: live coverage ONLY.

    - Removed ticker (not in ``coverage``): returns ``(None, [])`` — never falls back to stale ledger tier.
    - Shared Home ticker-only entry (in ``coverage`` without ``tier``): returns ``(None, [])``.
    - Private company or missing ``workspace_id``: returns ``(live_tier, [])``.
    """
    sym = str(ticker or "").strip().upper()
    if sym not in coverage:
        return None, []
    cov = coverage[sym]
    live_tier_raw = str(cov.get("tier") or "").strip().lower()
    live_tier = live_tier_raw or None
    if not live_tier or bool(cov.get("is_private")) or not workspace_id:
        return live_tier, []
    task_overrides = cov.get("task_overrides") if isinstance(cov, dict) else None
    if not resolve_earnings_calendar_enabled(
        live_tier,
        tier_policies=tier_policies,
        task_overrides=task_overrides,
    ):
        return live_tier, []
    stages = resolve_earnings_stages(
        live_tier,
        tier_policies=tier_policies,
        task_overrides=task_overrides,
    )
    return live_tier, stages


def _normalize_workspace_id(ws_id: Any) -> str | None:
    clean = str(ws_id or "").strip()
    return clean or None


def _entry_automations_for_workspace(
    entry: dict[str, Any] | None,
    workspace_id: str | None,
) -> dict[str, str]:
    """Return ledger automations ONLY when ``entry`` matches the live ``workspace_id``.

    Automations recorded under an older/different workspace never count as created for a new workspace.
    """
    if not isinstance(entry, dict):
        return {}
    live_ws = _normalize_workspace_id(workspace_id)
    entry_ws = _normalize_workspace_id(entry.get("workspace_id"))
    if not live_ws or entry_ws != live_ws:
        return {}
    raw_autos = entry.get("automations")
    if not isinstance(raw_autos, dict):
        return {}
    return {
        str(k).strip().lower(): str(v)
        for k, v in raw_autos.items()
        if str(k).strip() and v
    }


def _resolve_live_workspace_id(
    ticker: str,
    *,
    coverage: dict[str, dict[str, Any]],
    entry: dict[str, Any] | None = None,
    explicit_workspace_id: str | None = None,
) -> str | None:
    """Resolve the active workspace_id for ``check`` / ``mark`` / ``diff`` strictly from explicit arg or live coverage.

    Never resurrects a stale ``entry.workspace_id`` from the ledger when live coverage has unbound
    the workspace (``status: none|planned|deleted|unbound`` or missing ``workspace_id``) or removed the ticker.
    """
    _ = entry
    if explicit_workspace_id is not None:
        return _normalize_workspace_id(explicit_workspace_id)
    sym = str(ticker or "").strip().upper()
    cov = coverage.get(sym)
    if not isinstance(cov, dict):
        return None
    ws_obj = cov.get("workspace")
    if not isinstance(ws_obj, dict):
        return None
    ws_status = str(ws_obj.get("status") or "").strip().lower()
    if ws_status in ("none", "planned", "deleted", "unbound"):
        return None
    return _normalize_workspace_id(ws_obj.get("workspace_id"))


def _resolve_live_workspace_and_stages(
    ticker: str,
    *,
    coverage: dict[str, dict[str, Any]],
    tier_policies: dict[str, dict[str, Any]] | None,
    entry: dict[str, Any] | None = None,
    explicit_workspace_id: str | None = None,
) -> tuple[str | None, str | None, list[str]]:
    """Shared live-workspace + live-stage resolver for ``check``, ``mark``, and ``diff``."""
    ws_id = _resolve_live_workspace_id(
        ticker,
        coverage=coverage,
        entry=entry,
        explicit_workspace_id=explicit_workspace_id,
    )
    live_tier, allowed_stages = _resolve_live_stage_scope(
        ticker,
        coverage=coverage,
        tier_policies=tier_policies,
        workspace_id=ws_id,
    )
    return ws_id, live_tier, allowed_stages


def cmd_check(args: argparse.Namespace) -> int:
    state_path = Path(args.state) if args.state else _default_state_path()
    cov_path = Path(getattr(args, "coverage", None)) if getattr(args, "coverage", None) else _default_coverage_path()
    coverage, tier_policies = load_coverage_doc(cov_path)
    ledger = load_ledger(state_path, create=False)
    ticker = args.ticker.upper()
    entry = ledger.get("entries", {}).get(ticker)

    is_confirmed = bool(entry and entry.get("status") == "confirmed" and entry.get("date_status") == "confirmed")
    old_date = entry.get("date") if entry else None
    same_date = bool(is_confirmed and old_date == args.date)
    effective_ws_id, tier_val, expected_stages = _resolve_live_workspace_and_stages(
        ticker,
        coverage=coverage,
        tier_policies=tier_policies,
        entry=entry,
    )
    calendar_enabled = _is_calendar_enabled_for_ticker(
        ticker,
        coverage=coverage,
        tier_policies=tier_policies,
        entry=entry,
    )
    if not calendar_enabled:
        payload = {
            "ok": True,
            "ticker": ticker,
            "tier": tier_val,
            "workspace_id": effective_ws_id,
            "earnings_calendar": False,
            "allowed_stages": [],
            "query_date": args.date,
            "recorded": False,
            "date_changed": False,
            "old_date": old_date,
            "action": "skip",
            "skipped_reason": "earnings_calendar_disabled",
            "entry": entry,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    existing_autos = _entry_automations_for_workspace(entry, effective_ws_id)
    has_autos = (not expected_stages) or all(stage in existing_autos for stage in expected_stages)
    recorded = bool(same_date and has_autos)
    date_changed = bool(is_confirmed and old_date and old_date != args.date)

    action_hint = "skip" if recorded else ("reschedule_in_place" if date_changed else "create_and_mark")
    payload = {
        "ok": True,
        "ticker": ticker,
        "tier": tier_val,
        "workspace_id": effective_ws_id,
        "earnings_calendar": True,
        "allowed_stages": expected_stages,
        "query_date": args.date,
        "recorded": recorded,
        "date_changed": date_changed,
        "old_date": old_date,
        "action": action_hint,
        "entry": entry,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def cmd_mark(args: argparse.Namespace) -> int:
    state_path = Path(args.state) if args.state else _default_state_path()
    cov_path = Path(args.coverage) if args.coverage else _default_coverage_path()
    coverage, tier_policies = load_coverage_doc(cov_path)
    ledger = load_ledger(state_path, create=True)

    ticker = args.ticker.upper()
    cov = coverage.get(ticker, {})
    existing = ledger["entries"].get(ticker, {})
    calendar_enabled = _is_calendar_enabled_for_ticker(
        ticker,
        coverage=coverage,
        tier_policies=tier_policies,
        entry=existing or None,
    )
    if not calendar_enabled:
        removed_from_ledger = ticker in ledger["entries"]
        if removed_from_ledger:
            ledger["entries"].pop(ticker, None)
            ledger["updated"] = date.today().isoformat()
            save_ledger_atomic(state_path, ledger)
        print(
            json.dumps(
                {
                    "ok": True,
                    "ticker": ticker,
                    "skipped": True,
                    "reason": "earnings_calendar_disabled",
                    "earnings_calendar": False,
                    "removed_from_ledger": removed_from_ledger,
                    "filtered_out_stages": [],
                    "state_path": str(state_path),
                    "entry": None,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    name = args.name or existing.get("name") or cov.get("name") or ticker
    # r5/r6: workspace and allowed stages ALWAYS follow the shared live-coverage resolver
    workspace_id, live_tier, allowed_stages = _resolve_live_workspace_and_stages(
        ticker,
        coverage=coverage,
        tier_policies=tier_policies,
        entry=existing,
        explicit_workspace_id=args.workspace_id,
    )
    tier = (live_tier or args.tier or existing.get("tier") or "radar").capitalize()
    fiscal_note = args.fiscal_note or existing.get("fiscal_note") or cov.get("note") or "FY=CY"
    history = list(existing.get("history") or [])

    status = args.status.lower()
    filtered_out_stages: list[str] = []
    if status == "confirmed":
        if not args.date:
            raise ValueError("--date is required when --status=confirmed")
        if not args.quarter:
            raise ValueError("--quarter is required when --status=confirmed")
        old_date = existing.get("date")
        if old_date and old_date != args.date:
            history.append(
                {
                    "at": now_iso,
                    "from": {"date": old_date, "timing": existing.get("timing")},
                    "to": {"date": args.date, "timing": args.timing or existing.get("timing")},
                    "reason": args.reason or "公司改期或更新披露日期",
                }
            )
        allowed_stage_set = set(allowed_stages)

        if args.automations_json:
            raw_autos = json.loads(args.automations_json)
            if not isinstance(raw_autos, dict):
                raise ValueError("--automations-json must decode to a JSON object")
            automations = {}
            for k, v in raw_autos.items():
                sk = str(k).strip().lower()
                if sk in allowed_stage_set:
                    automations[sk] = v
                else:
                    filtered_out_stages.append(sk)
        elif any([args.tm3, args.t0, args.tp1]):
            raw_cli = {}
            if args.tm3:
                raw_cli["tm3"] = args.tm3
            if args.t0:
                raw_cli["t0"] = args.t0
            if args.tp1:
                raw_cli["tp1"] = args.tp1
            automations = {}
            for sk, v in raw_cli.items():
                if sk in allowed_stage_set:
                    automations[sk] = v
                else:
                    filtered_out_stages.append(sk)
        elif (
            existing.get("quarter") == args.quarter
            and (reusable_autos := _entry_automations_for_workspace(existing, workspace_id))
        ):
            # r6/r7: reuse ledger automations ONLY when workspace_id matches live workspace_id
            expected_defaults = default_automations_for_stages(
                ticker,
                args.quarter,
                allowed_stages,
            )
            automations = {
                stage: reusable_autos.get(stage) or default_fname
                for stage, default_fname in expected_defaults.items()
            }
        else:
            # r6/r7: derive default filenames strictly from live allowed_stages (empty -> {})
            automations = default_automations_for_stages(
                ticker,
                args.quarter,
                allowed_stages,
            )

        new_entry = {
            "name": name,
            "tier": tier,
            "workspace_id": workspace_id,
            "fiscal_note": fiscal_note,
            "status": "confirmed",
            "date_status": "confirmed",
            "quarter": args.quarter,
            "date": args.date,
            "timing": args.timing or existing.get("timing") or "unknown",
            "release_time_et": args.release_time_et or existing.get("release_time_et"),
            "call_time_et": args.call_time_et or existing.get("call_time_et"),
            "confidence": args.confidence or "high",
            "source_url": args.source_url or existing.get("source_url"),
            "source_type": args.source_type or existing.get("source_type") or "company_ir",
            "automations": automations,
            "checked_at": now_iso,
            "history": history,
        }
    elif status == "pending":
        tentative_date = args.tentative_date or args.date
        date_status = "estimated" if tentative_date else "unannounced"
        tentative_sources = (
            [s.strip() for s in args.tentative_sources.split(",") if s.strip()]
            if args.tentative_sources
            else existing.get("tentative_sources", [])
        )
        new_entry = {
            "name": name,
            "tier": tier,
            "workspace_id": workspace_id,
            "fiscal_note": fiscal_note,
            "status": "pending",
            "date_status": date_status,
            "quarter": args.quarter or existing.get("quarter"),
            "date": None,
            "tentative_date": tentative_date,
            "tentative_sources": tentative_sources,
            "timing": args.timing or existing.get("timing") or "unknown",
            "confidence": args.confidence or ("low" if tentative_date else None),
            "source_url": args.source_url,
            "source_type": args.source_type or ("aggregator" if tentative_date else None),
            "automations": {},
            "checked_at": now_iso,
            "history": history,
        }
        if args.recheck_automation:
            new_entry["recheck_automation"] = args.recheck_automation
    else:
        raise ValueError(f"Unsupported --status '{args.status}'; must be 'confirmed' or 'pending'")

    ledger["entries"][ticker] = new_entry
    ledger["updated"] = date.today().isoformat()
    save_ledger_atomic(state_path, ledger)

    print(
        json.dumps(
            {
                "ok": True,
                "ticker": ticker,
                "status": new_entry["status"],
                "date_status": new_entry["date_status"],
                "date": new_entry.get("date") or new_entry.get("tentative_date"),
                "filtered_out_stages": filtered_out_stages,
                "state_path": str(state_path),
                "entry": new_entry,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_roll(args: argparse.Namespace) -> int:
    state_path = Path(args.state) if args.state else _default_state_path()
    cov_path = Path(args.coverage) if getattr(args, "coverage", None) else _default_coverage_path()
    coverage, tier_policies = load_coverage_doc(cov_path) if cov_path else ({}, {})
    today_d = date.fromisoformat(args.today) if args.today else date.today()
    ledger = load_ledger(state_path, create=True)

    rolled: list[dict] = []
    pruned: list[dict] = []
    entries = ledger.get("entries", {})
    reported = ledger.get("reported", [])
    existing_reported_keys = {(r.get("ticker"), r.get("quarter"), r.get("date")) for r in reported}

    for ticker, ent in list(entries.items()):
        calendar_disabled = bool(
            coverage
            and ticker in coverage
            and not _is_calendar_enabled_for_ticker(
                ticker,
                coverage=coverage,
                tier_policies=tier_policies,
                entry=ent,
            )
        )
        past_confirmed = False
        if ent.get("status") == "confirmed" and ent.get("date"):
            try:
                rel_d = date.fromisoformat(ent["date"])
                past_confirmed = rel_d < today_d
            except ValueError:
                past_confirmed = False

        # Roll only when earnings release date (not call date) has strictly passed
        if past_confirmed:
            rep_item = {
                "ticker": ticker,
                "quarter": ent.get("quarter"),
                "date": ent.get("date"),
                "timing": ent.get("timing"),
                "automations": ent.get("automations", {}),
            }
            rep_key = (rep_item["ticker"], rep_item["quarter"], rep_item["date"])
            if rep_key not in existing_reported_keys:
                reported.append(rep_item)
                existing_reported_keys.add(rep_key)

            if calendar_disabled:
                entries.pop(ticker, None)
                pruned.append(
                    {
                        "ticker": ticker,
                        "tier": str(coverage[ticker].get("tier") or ent.get("tier") or "").capitalize(),
                        "reason": "earnings_calendar_disabled",
                    }
                )
                continue

            next_q = advance_quarter_label(ent.get("quarter"))
            rolled.append(
                {
                    "ticker": ticker,
                    "reported_quarter": ent.get("quarter"),
                    "reported_date": ent.get("date"),
                    "next_quarter": next_q,
                }
            )
            entries[ticker] = {
                "name": ent.get("name", ticker),
                "tier": ent.get("tier", "Core"),
                "workspace_id": ent.get("workspace_id"),
                "fiscal_note": ent.get("fiscal_note", "FY=CY"),
                "status": "pending",
                "date_status": "unannounced",
                "quarter": next_q,
                "date": None,
                "timing": "unknown",
                "release_time_et": None,
                "call_time_et": None,
                "confidence": None,
                "source_url": None,
                "source_type": None,
                "automations": {},
                "checked_at": ent.get("checked_at"),
                "history": ent.get("history", []),
            }
        elif calendar_disabled:
            entries.pop(ticker, None)
            pruned.append(
                {
                    "ticker": ticker,
                    "tier": str(coverage[ticker].get("tier") or ent.get("tier") or "").capitalize(),
                    "reason": "earnings_calendar_disabled",
                }
            )

    ledger["updated"] = today_d.isoformat()
    save_ledger_atomic(state_path, ledger)

    print(
        json.dumps(
            {
                "ok": True,
                "today": today_d.isoformat(),
                "rolled_count": len(rolled),
                "rolled": rolled,
                "pruned_count": len(pruned),
                "pruned": pruned,
                "state_path": str(state_path),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _verify_automation_file(
    auto_path: Path,
    expected_date: str,
    expected_tz: str = "America/New_York",
    expected_workspace_id: str | None = None,
) -> dict:
    """Read back an automation JSON file and verify active status, workspace_id & timezone-converted date."""
    if not auto_path.exists():
        return {"ok": False, "reason": "file_missing", "path": str(auto_path)}
    try:
        data = json.loads(auto_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "reason": f"json_parse_error: {exc}", "path": str(auto_path)}

    file_ws = _normalize_workspace_id(data.get("workspace_id"))
    exp_ws = _normalize_workspace_id(expected_workspace_id)
    if exp_ws and file_ws and file_ws != exp_ws:
        return {
            "ok": False,
            "reason": f"workspace_id_mismatch: expected {exp_ws}, got {file_ws}",
            "path": str(auto_path),
        }

    status = data.get("status")
    state_block = data.get("state") or {}
    raw_next = state_block.get("next_run_at") or data.get("next_run_at")
    file_tz = data.get("timezone")

    if status != "active":
        return {"ok": False, "reason": f"status_not_active ({status})", "path": str(auto_path)}
    if not raw_next:
        return {"ok": False, "reason": "missing_next_run_at", "path": str(auto_path)}

    try:
        dt = datetime.fromisoformat(str(raw_next).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            if not file_tz:
                return {
                    "ok": False,
                    "reason": "待人工核对（next_run_at 无 UTC 偏移且无 timezone 字段）",
                    "path": str(auto_path),
                }
            dt = dt.replace(tzinfo=ZoneInfo(file_tz))
        market_dt = dt.astimezone(ZoneInfo(expected_tz))
        market_date_str = market_dt.date().isoformat()
    except Exception as exc:
        return {"ok": False, "reason": f"timezone_parse_error: {exc}", "path": str(auto_path)}

    if expected_date and market_date_str != expected_date:
        return {
            "ok": False,
            "reason": f"market_date_mismatch: expected {expected_date}, got {market_date_str} ({raw_next})",
            "path": str(auto_path),
        }
    return {
        "ok": True,
        "path": str(auto_path),
        "next_run_at": raw_next,
        "market_date": market_date_str,
        "market_time": market_dt.strftime("%H:%M"),
    }


def cmd_diff(args: argparse.Namespace) -> int:
    state_path = Path(args.state) if args.state else _default_state_path()
    ledger = load_ledger(state_path, create=False)
    entries = ledger.get("entries", {})

    scan_files = sorted(glob.glob(args.scan))
    if not scan_files and Path(args.scan).exists():
        scan_files = [args.scan]

    if not scan_files:
        payload = {
            "ok": False,
            "error": f"No scan JSONL files matched '{args.scan}'",
            "hint": "Provide a valid --scan path or glob pattern.",
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 1

    records: list[dict] = []
    bad_lines: list[dict] = []
    empty_scan_markers = 0
    for sf in scan_files:
        with open(sf, "r", encoding="utf-8") as f:
            for line_no, raw in enumerate(f, 1):
                s = raw.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                    if _is_empty_scan_record(rec):
                        empty_scan_markers += 1
                        continue
                    if not isinstance(rec, dict) or not rec.get("ticker"):
                        raise ValueError("Missing 'ticker' key in JSON object")
                    records.append(rec)
                except Exception as exc:
                    bad_lines.append(
                        {
                            "file": sf,
                            "line": line_no,
                            "error": str(exc)[:120],
                            "raw": s[:240],
                        }
                    )

    confirmed_scans: list[dict] = []
    pending_estimated_scans: list[dict] = []
    scan_failed_list: list[dict] = []

    for r in records:
        st = str(r.get("status") or "").lower()
        if st in ("confirmed", "announced+high", "announced"):
            # Only official sources count as confirmed in Dalton PS.7
            conf = str(r.get("confidence") or "").lower()
            if st == "confirmed" or conf == "high":
                confirmed_scans.append(r)
            else:
                pending_estimated_scans.append(r)
        elif st in ("pending", "estimated", "announced+medium", "tentative"):
            pending_estimated_scans.append(r)
        elif st == "scan_failed":
            scan_failed_list.append(
                {
                    "ticker": str(r.get("ticker")).upper(),
                    "name": r.get("name"),
                    "notes": r.get("notes") or r.get("evidence") or "scan_failed",
                }
            )

    missing: list[dict] = []
    date_mismatch: list[dict] = []
    automation_issues: list[dict] = []

    cov_path = Path(getattr(args, "coverage", None)) if getattr(args, "coverage", None) else _default_coverage_path()
    coverage, tier_policies = load_coverage_doc(cov_path, required=empty_scan_markers > 0)

    if empty_scan_markers > 0:
        eligible_tickers = _eligible_calendar_tickers(
            coverage=coverage,
            tier_policies=tier_policies,
            entries=entries,
        )
        if eligible_tickers:
            payload = {
                "ok": False,
                "reconciled": False,
                "empty_scan": False,
                "error": (
                    f"Empty scan record is invalid: {len(eligible_tickers)} eligible "
                    f"company/companies require scanning ({', '.join(eligible_tickers[:10])})"
                ),
                "eligible_count": len(eligible_tickers),
                "eligible_tickers": eligible_tickers,
                "scan_files": scan_files,
                "hint": "Run scan for eligible companies and regenerate the scan JSONL file.",
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 1

    for r in confirmed_scans:
        t = str(r["ticker"]).upper()
        if t in coverage and not _is_calendar_enabled_for_ticker(
            t,
            coverage=coverage,
            tier_policies=tier_policies,
            entry=entries.get(t),
        ):
            continue
        scan_date = r.get("earnings_date")
        ent = entries.get(t)
        if not ent or ent.get("status") != "confirmed" or ent.get("date_status") != "confirmed":
            missing.append(
                {
                    "ticker": t,
                    "scan_date": scan_date,
                    "ledger_status": ent.get("status") if ent else "absent",
                    "reason": "not_confirmed_in_ledger",
                }
            )
            continue
        if ent.get("date") != scan_date:
            date_mismatch.append(
                {
                    "ticker": t,
                    "scan_date": scan_date,
                    "ledger_date": ent.get("date"),
                    "reason": "date_mismatch",
                }
            )
            continue

        # Check automations presence using live coverage workspace + allowed stages
        # (automations recorded under an older/different workspace never satisfy the live workspace)
        effective_ws_id, _live_tier_diff, expected_keys = _resolve_live_workspace_and_stages(
            t,
            coverage=coverage,
            tier_policies=tier_policies,
            entry=ent,
        )
        if effective_ws_id:
            autos = _entry_automations_for_workspace(ent, effective_ws_id)
            missing_keys = [k for k in expected_keys if not autos.get(k)]
            if missing_keys:
                missing.append(
                    {
                        "ticker": t,
                        "scan_date": scan_date,
                        "missing_automations": missing_keys,
                        "reason": "missing_automation_entries_in_ledger",
                    }
                )
            elif args.automations_dir:
                for k in expected_keys:
                    auto_file = Path(args.automations_dir) / autos[k]
                    # Only t0 is guaranteed to have the same market date as scan_date
                    exp_d = scan_date if k == "t0" else ""
                    v_res = _verify_automation_file(
                        auto_file,
                        expected_date=exp_d,
                        expected_workspace_id=effective_ws_id,
                    )
                    if not v_res["ok"]:
                        automation_issues.append({"ticker": t, "window": k, **v_res})

    reconciled = (
        len(missing) == 0
        and len(date_mismatch) == 0
        and len(bad_lines) == 0
        and len(automation_issues) == 0
    )

    out = {
        "ok": reconciled,
        "reconciled": reconciled,
        "empty_scan": bool(empty_scan_markers > 0 and len(records) == 0),
        "scan_files": scan_files,
        "total_parsed_records": len(records),
        "confirmed_in_scan": len(confirmed_scans),
        "pending_estimated_in_scan": len(pending_estimated_scans),
        "missing": missing,
        "date_mismatch": date_mismatch,
        "automation_issues": automation_issues,
        "bad_lines": bad_lines,
        "scan_failed": scan_failed_list,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if reconciled else 2


def validate_ledger_for_publish(ledger: dict) -> bytes:
    """Validate ledger structure and 1 MB size limit before publishing to the server mirror."""
    if not isinstance(ledger, dict):
        raise ValueError("ledger must be a JSON object")
    entries = ledger.get("entries")
    if not isinstance(entries, dict):
        raise ValueError("ledger.entries must be a JSON object keyed by ticker")
    for ticker, ent in entries.items():
        if not isinstance(ent, dict):
            raise ValueError(f"ledger.entries[{ticker!r}] must be an object")
        st = str(ent.get("status") or "pending").lower()
        if st not in ("confirmed", "pending", "reported"):
            raise ValueError(f"ledger.entries[{ticker!r}].status invalid: {st!r}")
    reported = ledger.get("reported")
    if reported is not None and not isinstance(reported, list):
        raise ValueError("ledger.reported must be a JSON array")

    encoded = json.dumps({"ledger": ledger}, ensure_ascii=False).encode("utf-8")
    raw_ledger_bytes = len(json.dumps(ledger, ensure_ascii=False).encode("utf-8"))
    if raw_ledger_bytes > MAX_MIRROR_BYTES:
        raise ValueError(f"ledger exceeds 1 MB limit ({raw_ledger_bytes} > {MAX_MIRROR_BYTES} bytes)")
    return encoded


def _build_publish_headers(args: argparse.Namespace) -> dict[str, str]:
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    token = (
        getattr(args, "token", None)
        or os.environ.get("DALTON_AUTH_TOKEN")
        or os.environ.get("SUPABASE_ACCESS_TOKEN")
        or os.environ.get("AUTH_TOKEN")
    )
    service_token = getattr(args, "service_token", None) or os.environ.get("INTERNAL_SERVICE_TOKEN")
    user_id = (
        getattr(args, "user_id", None)
        or os.environ.get("DALTON_USER_ID")
        or os.environ.get("X_USER_ID")
        or os.environ.get("AUTH_USER_ID")
    )
    if token:
        tok_str = str(token).strip()
        if not tok_str.lower().startswith("bearer "):
            tok_str = f"Bearer {tok_str}"
        headers["Authorization"] = tok_str
    if service_token:
        headers["X-Service-Token"] = str(service_token).strip()
    if user_id:
        headers["X-User-Id"] = str(user_id).strip()
    return headers


def cmd_publish(args: argparse.Namespace) -> int:
    state_path = Path(args.state) if args.state else _default_state_path()
    if not state_path.exists():
        raise FileNotFoundError(f"Ledger file not found at {state_path}")
    ledger = load_ledger(state_path, create=False)
    body_bytes = validate_ledger_for_publish(ledger)

    # No 127.0.0.1 fallback: inside a sandbox that address is the sandbox
    # itself, never the backend (the 10-31 mirror publish failures). Without
    # an explicitly configured backend URL the HTTP path cannot work, so fail
    # fast and point at the server-side tool instead of dialing anything.
    api_base = (
        getattr(args, "api_url", None)
        or os.environ.get("DALTON_API_URL")
        or os.environ.get("LANGALPHA_API_URL")
        or os.environ.get("API_BASE_URL")
    )
    if not api_base or not api_base.strip():
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "no_api_url",
                    "message": (
                        "未配置后端地址（--api-url 或环境变量 DALTON_API_URL/LANGALPHA_API_URL/API_BASE_URL），"
                        "沙箱内该 HTTP 路径连不上后端，不再回退 127.0.0.1:8000。"
                        "改用服务端工具 dalton_publish_earnings_calendar 发布财报日历镜像。"
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2
    api_base = api_base.strip().rstrip("/")
    endpoint = f"{api_base}/api/v1/dalton/earnings/calendar/mirror"
    headers = _build_publish_headers(args)

    req = urllib.request.Request(endpoint, data=body_bytes, headers=headers, method="PUT")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp_raw = resp.read().decode("utf-8")
            resp_data = json.loads(resp_raw) if resp_raw.strip() else {}
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        print(
            json.dumps(
                {
                    "ok": False,
                    "status_code": exc.code,
                    "error": f"HTTP {exc.code}: {err_body or exc.reason}",
                    "endpoint": endpoint,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1
    except urllib.error.URLError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"Connection failed to {endpoint}: {exc.reason}",
                    "endpoint": endpoint,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1

    out = {
        "ok": True,
        "state_path": str(state_path),
        "endpoint": endpoint,
        "entries_count": len(ledger.get("entries") or {}),
        "reported_count": len(ledger.get("reported") or []),
        "response": resp_data,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Dalton earnings calendar ledger CLI (PS.7)")
    p.add_argument("--json", action="store_true", help="Output JSON format")
    p.add_argument("--state", default=None, help="Path to earnings-calendar.json")
    p.add_argument("--coverage", default=None, help="Path to coverage.yaml")

    sub = p.add_subparsers(dest="cmd", required=True)

    sp_list = sub.add_parser("list", help="List coverage and ledger status")
    sp_list.add_argument("--tier", choices=["core", "watch", "radar", "Core", "Watch", "Radar"], default=None)
    sp_list.add_argument("--group", default=None)
    sp_list.add_argument("--status", choices=["pending", "confirmed", "reported"], default=None)
    sp_list.add_argument("--today", default=None, help="Scan date YYYY-MM-DD for empty scan output (default: today)")
    sp_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    sp_list.set_defaults(fn=cmd_list)

    sp_check = sub.add_parser("check", help="Check if ticker + date is already recorded in ledger")
    sp_check.add_argument("--ticker", required=True)
    sp_check.add_argument("--date", required=True, help="YYYY-MM-DD")
    sp_check.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    sp_check.set_defaults(fn=cmd_check)

    sp_mark = sub.add_parser("mark", help="Atomically update a ticker entry in the ledger")
    sp_mark.add_argument("--ticker", required=True)
    sp_mark.add_argument("--status", default="confirmed", choices=["confirmed", "pending"])
    sp_mark.add_argument("--quarter", default=None, help="e.g. FY26Q3")
    sp_mark.add_argument("--date", default=None, help="Official earnings release date YYYY-MM-DD")
    sp_mark.add_argument("--tentative-date", default=None, help="Aggregator tentative date YYYY-MM-DD (for pending)")
    sp_mark.add_argument("--tentative-sources", default=None, help="Comma-separated aggregator sources")
    sp_mark.add_argument("--timing", default=None, help="BMO | AMC | unknown")
    sp_mark.add_argument("--release-time-et", default=None, help="e.g. 16:05")
    sp_mark.add_argument("--call-time-et", default=None, help="e.g. 16:30")
    sp_mark.add_argument("--confidence", default=None, help="high | medium | low")
    sp_mark.add_argument("--source-url", default=None)
    sp_mark.add_argument("--source-type", default=None, help="company_ir | ir_events | sec_filing | aggregator")
    sp_mark.add_argument("--name", default=None)
    sp_mark.add_argument("--tier", default=None)
    sp_mark.add_argument("--workspace-id", default=None)
    sp_mark.add_argument("--fiscal-note", default=None)
    sp_mark.add_argument("--tm3", default=None)
    sp_mark.add_argument("--t0", default=None)
    sp_mark.add_argument("--tp1", default=None)
    sp_mark.add_argument("--automations-json", default=None)
    sp_mark.add_argument("--recheck-automation", default=None)
    sp_mark.add_argument("--reason", default=None, help="Reason for date change (recorded in history)")
    sp_mark.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    sp_mark.set_defaults(fn=cmd_mark)

    sp_roll = sub.add_parser("roll", help="Roll past confirmed entries into reported and reset to pending")
    sp_roll.add_argument("--today", default=None, help="Current date YYYY-MM-DD (default: today)")
    sp_roll.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    sp_roll.set_defaults(fn=cmd_roll)

    sp_diff = sub.add_parser("diff", help="Reconcile scan JSONL file(s) against ledger")
    sp_diff.add_argument("--scan", required=True, help="Path or glob to earnings-scan-*.jsonl")
    sp_diff.add_argument("--automations-dir", default=None, help="Optional directory to read back automation JSON files")
    sp_diff.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    sp_diff.set_defaults(fn=cmd_diff)

    sp_pub = sub.add_parser("publish", help="Publish earnings-calendar.json to server mirror (needs --api-url; inside a sandbox prefer the dalton_publish_earnings_calendar tool)")
    sp_pub.add_argument("--api-url", default=None, help="Server base URL (required unless DALTON_API_URL/LANGALPHA_API_URL/API_BASE_URL is set; no default)")
    sp_pub.add_argument("--token", default=None, help="Bearer token for Authorization header")
    sp_pub.add_argument("--service-token", default=None, help="Internal service token (X-Service-Token)")
    sp_pub.add_argument("--user-id", default=None, help="Target user_id header (X-User-Id)")
    sp_pub.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    sp_pub.set_defaults(fn=cmd_publish)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.fn(args)
    except Exception as exc:
        print(
            json.dumps({"ok": False, "error": str(exc), "hint": "Run with --help to check arguments."}, ensure_ascii=False),
            file=sys.stdout,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
