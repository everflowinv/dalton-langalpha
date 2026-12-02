#!/usr/bin/env python3
"""Sync WeChat Official Account articles from local AlphaEngine MCP into dalton-wechat-mp SQLite."""

from __future__ import annotations

import argparse
import calendar
import importlib.util
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_PLUGIN_DIR = Path(__file__).resolve().parent


def _load_store_module() -> Any:
    store_path = _PLUGIN_DIR / "store.py"
    spec = importlib.util.spec_from_file_location("dalton_wechat_mp_store", store_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load store module from {store_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_store_mod = _load_store_module()
Store = _store_mod.Store
SOURCE_ID = _store_mod.SOURCE_ID
atomic_write_json = _store_mod.atomic_write_json
now_iso = _store_mod.now_iso
resolve_research_roots = _store_mod.resolve_research_roots

TEMPLATE_ACCOUNTS_PATH = _PLUGIN_DIR / "config" / "accounts.json"
DEFAULT_HOST_ACCOUNTS_PATH = Path.home() / ".config" / "dalton" / "wechat-mp-accounts.json"
DEFAULT_MCP_URL = "http://127.0.0.1:8950/mcp"
DEFAULT_OPS_ALERTS_URL = "http://127.0.0.1:8962/internal/ops-alerts"
DEFAULT_GATEWAY_ENV_FILE = Path.home() / ".config" / "dalton" / "channel-gateway.env"

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

DEFAULT_LOOKBACK_DAYS = 7
DEFAULT_OVERLAP_DAYS = 2
DEFAULT_MAX_DAILY_PER_ACCOUNT = 10
DEFAULT_MAX_DAILY_TOTAL = 40
DEFAULT_BACKFILL_MONTHS = 6
DEFAULT_BACKFILL_MAX_READS = 100
GET_DOC_MAX_CHARS = 30000
MAX_DOC_PAGES = 20
SEARCH_PAGE_LIMIT = 50


class AlphaEngineError(Exception):
    pass


def normalize_account_name(name: str) -> str:
    return re.sub(r"\s+", "", str(name or "")).casefold()


def shanghai_today(today: str | None = None) -> str:
    if today:
        datetime.strptime(today, "%Y-%m-%d")
        return today
    return datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")


def subtract_months(date_str: str, months: int) -> str:
    dt = datetime.strptime(date_str, "%Y-%m-%d").date()
    total_months = dt.year * 12 + (dt.month - 1) - months
    year = total_months // 12
    month = total_months % 12 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return date(year, month, day).strftime("%Y-%m-%d")


def shift_date(date_str: str, days: int) -> str:
    dt = datetime.strptime(date_str, "%Y-%m-%d").date()
    return (dt + timedelta(days=days)).strftime("%Y-%m-%d")


def resolve_mcp_url() -> str:
    raw = os.environ.get("ALPHAENGINE_MCP_URL", "").strip()
    if not raw:
        return DEFAULT_MCP_URL
    cleaned = raw.rstrip("/")
    return cleaned if cleaned.endswith("/mcp") else f"{cleaned}/mcp"


def resolve_accounts_path(explicit: Path | str | None = None) -> Path:
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    env_val = os.environ.get("DALTON_WECHAT_MP_ACCOUNTS_FILE", "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    return DEFAULT_HOST_ACCOUNTS_PATH


def load_accounts_config(
    accounts_path: Path | str | None = None,
    *,
    template_path: Path = TEMPLATE_ACCOUNTS_PATH,
) -> tuple[Path, dict[str, Any]]:
    path = resolve_accounts_path(accounts_path)
    if not path.exists():
        template_data = json.loads(Path(template_path).read_text(encoding="utf-8"))
        atomic_write_json(path, template_data)
        return path, template_data
    return path, json.loads(path.read_text(encoding="utf-8"))


def save_accounts_config(path: Path, cfg: dict[str, Any]) -> None:
    atomic_write_json(path, cfg)


# ---------------------------------------------------------------------------
# AlphaEngine MCP (local HTTP JSON-RPC)
# ---------------------------------------------------------------------------
def is_quota_error(msg: str) -> bool:
    text = str(msg or "")
    lowered = text.lower()
    return (
        "额度" in text
        or "无查看权限" in text
        or "quota_exceeded" in lowered
        or "quota exhausted" in lowered
    )


def is_unreachable_error(msg: str) -> bool:
    return "E_MCP_UNREACHABLE" in str(msg or "")


def mcp_call(
    name: str,
    arguments: dict[str, Any],
    *,
    timeout: int = 180,
    mcp_url: str | None = None,
    retry_delays: tuple[float, ...] = (2.0, 5.0),
) -> dict[str, Any]:
    url = mcp_url or resolve_mcp_url()
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    ).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    last_exc: Exception | None = None
    attempts = len(retry_delays) + 1
    for attempt in range(attempts):
        try:
            with opener.open(req, timeout=timeout) as resp:
                payload = json.load(resp)
            break
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if 500 <= exc.code < 600 and attempt < len(retry_delays):
                time.sleep(retry_delays[attempt])
                continue
            raise AlphaEngineError(f"E_MCP_UNREACHABLE: HTTP {exc.code}: {exc.reason}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt < len(retry_delays):
                time.sleep(retry_delays[attempt])
                continue
            raise AlphaEngineError(f"E_MCP_UNREACHABLE: {exc}") from exc
    else:
        raise AlphaEngineError(f"E_MCP_UNREACHABLE: {last_exc}")

    if "error" in payload:
        raise AlphaEngineError(f"E_MCP_RPC: {payload['error']}")
    result = payload.get("result", {})
    if result.get("isError"):
        content = result.get("content") or []
        text = content[0].get("text", "MCP tool error") if content and isinstance(content[0], dict) else "MCP tool error"
        raise AlphaEngineError(str(text))
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    content = result.get("content") or []
    if content and isinstance(content[0], dict) and "text" in content[0]:
        return json.loads(content[0]["text"])
    return {}


def check_auth_ready(mcp_fn: Callable[[str, dict[str, Any]], dict[str, Any]]) -> tuple[bool, str, str | None]:
    try:
        status_doc = mcp_fn("auth_status", {})
    except AlphaEngineError as exc:
        return False, "unreachable", str(exc)
    status = str(status_doc.get("status") or "unknown").strip()
    return status == "ready", status, None if status == "ready" else f"auth_status={status}"


# ---------------------------------------------------------------------------
# Ops alerts (GATEWAY_OPS_ALERTS_URL with per-day dedup)
# ---------------------------------------------------------------------------
def _read_gateway_service_token(env_file: Path | None = None) -> str:
    direct = os.environ.get("INTERNAL_SERVICE_TOKEN", "").strip()
    if direct:
        return direct
    path = env_file
    if path is None:
        raw_path = os.environ.get("DALTON_CHANNEL_GATEWAY_ENV_FILE", "").strip()
        path = Path(raw_path).expanduser() if raw_path else DEFAULT_GATEWAY_ENV_FILE
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            trimmed = line.strip()
            if not trimmed or trimmed.startswith("#"):
                continue
            if trimmed.startswith("INTERNAL_SERVICE_TOKEN="):
                return trimmed.split("=", 1)[1].strip().strip("\"'")
    except OSError:
        return ""
    return ""


def _default_send_ops_alert(payload: dict[str, Any]) -> bool:
    url = (
        os.environ.get("GATEWAY_OPS_ALERTS_URL", "").strip()
        or os.environ.get("DALTON_OPS_ALERTS_URL", "").strip()
        or DEFAULT_OPS_ALERTS_URL
    )
    token = _read_gateway_service_token()
    if not token:
        return False
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "X-Service-Token": token},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as exc:
        try:
            err_payload = json.loads(exc.read().decode("utf-8", errors="replace"))
            if err_payload.get("any_succeeded") is True:
                return True
        except Exception:
            pass
        return False
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _sanitize_detail(detail: str, max_chars: int = 280) -> str:
    cleaned = re.sub(r"[\r\n\t]+", " ", str(detail or "")).strip()
    return cleaned[:max_chars]


def emit_daily_ops_alert(
    store: Store,
    *,
    alert_key: str,
    code: str,
    detail: str | None = None,
    today: str,
    alert_sender: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Emit an ops alert at most once per alert_key per calendar day."""
    state_file = store.home / "last_alert.json"
    state: dict[str, Any] = {}
    if state_file.exists():
        try:
            loaded = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = loaded
        except (OSError, json.JSONDecodeError):
            state = {}

    if state.get(alert_key) == today:
        return {"alert_key": alert_key, "code": code, "sent": False, "deduped": True}

    payload: dict[str, Any] = {"code": code}
    if detail is not None:
        payload["detail"] = _sanitize_detail(detail)

    sender = alert_sender if alert_sender is not None else _default_send_ops_alert
    sent = bool(sender(payload))
    if sent:
        state[alert_key] = today
        atomic_write_json(state_file, state)
    return {"alert_key": alert_key, "code": code, "sent": sent, "deduped": False, "detail": payload.get("detail")}


def _detail_alert_code() -> str:
    return os.environ.get("DALTON_WECHAT_MP_OPS_ALERT_CODE", "").strip() or "backup_failed"


# ---------------------------------------------------------------------------
# Institution extraction, account resolution, batched search & document fetch
# ---------------------------------------------------------------------------
def _as_str_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, (list, tuple)):
        return [str(v).strip() for v in val if str(v or "").strip()]
    cleaned = str(val).strip()
    return [cleaned] if cleaned else []


def extract_institution_pairs(item: dict[str, Any]) -> list[tuple[str, str]]:
    """Extract (institution_id, institution_name) pairs from a search_library result item."""
    ids = _as_str_list(item.get("institution_id"))
    names = _as_str_list(item.get("institution_name")) or _as_str_list(item.get("sources"))
    if not ids:
        return []
    if len(ids) == len(names):
        return list(zip(ids, names))
    if len(ids) == 1 and names:
        return [(ids[0], names[0])]
    if len(names) == 1 and ids:
        return [(iid, names[0]) for iid in ids]
    pairs: list[tuple[str, str]] = []
    for idx, iid in enumerate(ids):
        iname = names[idx] if idx < len(names) else ""
        pairs.append((iid, iname))
    return pairs


def extract_publish_date(item: dict[str, Any]) -> str:
    for key in ("publish_date", "publish_time", "rank_date"):
        val = str(item.get(key) or "").strip()
        if len(val) >= 10 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", val[:10]):
            return val[:10]
    return ""


def extract_publish_at(item: dict[str, Any]) -> str:
    for key in ("publish_time", "rank_date", "publish_date"):
        val = str(item.get(key) or "").strip()
        if val:
            return val
    return ""


def resolve_missing_accounts(
    cfg: dict[str, Any],
    accounts_path: Path,
    mcp_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Resolve missing institution_id via search_library(document_categories=['news'], query=<name>)."""
    resolved: list[dict[str, str]] = []
    unresolved: list[dict[str, Any]] = []
    dirty = False
    quota_hit = False

    for acc in cfg.get("accounts", []):
        if not acc.get("enabled", True):
            continue
        if str(acc.get("institution_id") or "").strip():
            continue
        name = str(acc.get("name") or "").strip()
        if not name:
            continue
        if quota_hit:
            break

        try:
            res = mcp_fn(
                "search_library",
                {"document_categories": ["news"], "query": name, "limit": 20},
            )
        except AlphaEngineError as exc:
            if is_quota_error(str(exc)):
                quota_hit = True
                break
            unresolved.append({"name": name, "reason": "search_error", "error": str(exc)[:200], "candidates": []})
            continue

        target_norm = normalize_account_name(name)
        exact_matches: dict[str, str] = {}
        all_candidates: dict[str, str] = {}
        for item in res.get("results", []):
            if not isinstance(item, dict):
                continue
            for iid, iname in extract_institution_pairs(item):
                all_candidates.setdefault(iid, iname)
                if iname and normalize_account_name(iname) == target_norm:
                    exact_matches.setdefault(iid, iname)

        if len(exact_matches) == 1:
            matched_id, matched_name = next(iter(exact_matches.items()))
            acc["institution_id"] = matched_id
            dirty = True
            resolved.append({"name": name, "institution_id": matched_id, "institution_name": matched_name})
        elif len(exact_matches) > 1:
            unresolved.append(
                {
                    "name": name,
                    "reason": "ambiguous",
                    "candidates": [
                        {"institution_id": iid, "institution_name": iname}
                        for iid, iname in exact_matches.items()
                    ],
                }
            )
        else:
            unresolved.append(
                {
                    "name": name,
                    "reason": "not_found",
                    "candidates": [
                        {"institution_id": iid, "institution_name": iname}
                        for iid, iname in list(all_candidates.items())[:10]
                    ],
                }
            )

    if dirty:
        save_accounts_config(accounts_path, cfg)

    return {
        "resolved": resolved,
        "unresolved": unresolved,
        "quota_hit": quota_hit,
        "updated_file": str(accounts_path) if dirty else None,
    }


def list_batched_articles(
    mcp_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
    *,
    id_to_account: dict[str, dict[str, Any]],
    date_from: str,
    date_to: str,
    max_pages: int = 50,
    existing_ids: set[str] | None = None,
    stop_after_unread: int | None = None,
) -> dict[str, Any]:
    """Single batched search_library query across all known institution_ids with cursor pagination."""
    source_ids = list(id_to_account.keys())
    if not source_ids:
        return {"items": [], "pages_fetched": 0, "exhausted": True}

    items: list[dict[str, Any]] = []
    seen_doc_ids: set[str] = set()
    unread_count = 0
    cursor: Any = None
    seen_cursors: set[str] = set()
    pages_fetched = 0
    exhausted = False

    for _ in range(max_pages):
        args: dict[str, Any] = {
            "document_categories": ["news"],
            "source_ids": source_ids,
            "date_from": date_from,
            "date_to": date_to,
            "limit": SEARCH_PAGE_LIMIT,
            "sort": "newest",
        }
        if cursor is not None:
            args["cursor"] = cursor

        res = mcp_fn("search_library", args)
        pages_fetched += 1
        raw_results = res.get("results") or []
        if not raw_results:
            exhausted = True
            break

        reached_before_window = False
        for raw_item in raw_results:
            if not isinstance(raw_item, dict):
                continue
            pub_date = extract_publish_date(raw_item)
            if pub_date and pub_date < date_from:
                reached_before_window = True
                continue
            if pub_date and pub_date > date_to:
                continue

            doc_id = str(raw_item.get("doc_id") or raw_item.get("id") or "").strip()
            if not doc_id or doc_id in seen_doc_ids:
                continue

            item_inst_ids = _as_str_list(raw_item.get("institution_id"))
            matched_inst_id = next((iid for iid in item_inst_ids if iid in id_to_account), None)
            if matched_inst_id is None:
                continue

            seen_doc_ids.add(doc_id)
            account = id_to_account[matched_inst_id]
            attributed = {
                "doc_id": doc_id,
                "institution_id": matched_inst_id,
                "account_name": str(account["name"]),
                "title": str(raw_item.get("title") or doc_id).strip(),
                "publish_date": pub_date or date_to,
                "publish_time": extract_publish_at(raw_item),
                "raw_item": raw_item,
            }
            items.append(attributed)
            if existing_ids is None or doc_id not in existing_ids:
                unread_count += 1

        if reached_before_window:
            exhausted = True
            break
        if stop_after_unread is not None and unread_count >= stop_after_unread:
            exhausted = False
            break

        has_more = bool(res.get("has_more"))
        next_cursor = res.get("cursor")
        if not has_more or not next_cursor:
            exhausted = True
            break
        cursor_sig = json.dumps(next_cursor, sort_keys=True, ensure_ascii=False)
        if cursor_sig in seen_cursors:
            exhausted = False
            break
        seen_cursors.add(cursor_sig)
        cursor = next_cursor

    return {"items": items, "pages_fetched": pages_fetched, "exhausted": exhausted}


def fetch_full_document(
    mcp_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
    doc_id: str,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Fetch complete plain-text body via get_document(doc_id, max_chars=30000) paging by next_offset."""
    parts: list[str] = []
    pages: list[dict[str, Any]] = []
    offset = 0
    sha: str | None = None
    last_meta: dict[str, Any] = {}

    for _ in range(MAX_DOC_PAGES):
        res = mcp_fn("get_document", {"doc_id": doc_id, "offset": offset, "max_chars": GET_DOC_MAX_CHARS})
        pages.append(res)
        page_sha = res.get("content_sha256")
        if sha and page_sha and page_sha != sha:
            raise AlphaEngineError("E_VERSION_CHANGED: document changed between pages")
        if page_sha:
            sha = str(page_sha)
        if isinstance(res.get("metadata"), dict):
            last_meta = res["metadata"]
        parts.append(str(res.get("text") or ""))

        next_offset = res.get("next_offset")
        if next_offset is None or res.get("complete") is True:
            full_text = "".join(parts)
            raw_record = {
                "doc_id": doc_id,
                "fetched_at": now_iso(),
                "content_sha256": sha,
                "content_chars": len(full_text),
                "metadata": last_meta,
                "pages": pages,
            }
            return full_text, last_meta, raw_record

        next_off_int = int(next_offset)
        if next_off_int <= offset:
            raise AlphaEngineError("E_BAD_OFFSET: next_offset did not advance")
        offset = next_off_int

    raise AlphaEngineError("E_TOO_LONG: exceeded max document pages")


def _extract_source_url(meta: dict[str, Any], raw_item: dict[str, Any]) -> str | None:
    for container in (meta, raw_item):
        for key in ("source_url", "original_url", "url", "link"):
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        attr = container.get("source_attribution")
        if isinstance(attr, dict):
            val = attr.get("url")
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _default_image_drain(code_root: Path) -> dict[str, Any]:
    scripts_dir = str(code_root / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from research_images import drain

    return drain(SOURCE_ID)


def _format_unresolved_detail(unresolved: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for item in unresolved:
        name = item.get("name", "?")
        reason = item.get("reason", "unresolved")
        cands = item.get("candidates") or []
        cand_text = ", ".join(
            f"{c.get('institution_name', '?')}({c.get('institution_id', '?')})" for c in cands[:3]
        )
        if cand_text:
            parts.append(f"{name}[{reason}: {cand_text}]")
        else:
            parts.append(f"{name}[{reason}]")
    return "公众号 ID 解析失败: " + "; ".join(parts)


# ---------------------------------------------------------------------------
# Daily Incremental Sync
# ---------------------------------------------------------------------------
def run_sync(
    *,
    store: Store,
    accounts_path: Path | str | None = None,
    today: str | None = None,
    date_from: str | None = None,
    max_per_account: int | None = None,
    max_total: int | None = None,
    mcp_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    embed_fn: Callable[[list[str]], list[list[float]]] | None = None,
    alert_sender: Callable[[dict[str, Any]], bool] | None = None,
    enqueue_images: bool = True,
    image_enqueuer: Callable[..., dict[str, Any] | None] | None = None,
    drain_images: bool = False,
    image_drainer: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run daily incremental sync across all enabled accounts."""
    mcp = mcp_fn if mcp_fn is not None else mcp_call
    today_str = shanghai_today(today)
    cfg_path, cfg = load_accounts_config(accounts_path)
    store.ensure_schema()

    alerts: list[dict[str, Any]] = []
    ready, auth_status, auth_err = check_auth_ready(mcp)
    if not ready:
        if auth_status == "no_module_page":
            alerts.append(
                emit_daily_ops_alert(
                    store,
                    alert_key="alphaengine_unavailable",
                    code="alphaengine_module_page_required",
                    today=today_str,
                    alert_sender=alert_sender,
                )
            )
        elif auth_status == "unreachable":
            alerts.append(
                emit_daily_ops_alert(
                    store,
                    alert_key="alphaengine_unavailable",
                    code=_detail_alert_code(),
                    detail=f"公众号同步: AlphaEngine MCP 不可达 ({auth_err})",
                    today=today_str,
                    alert_sender=alert_sender,
                )
            )
        else:
            alerts.append(
                emit_daily_ops_alert(
                    store,
                    alert_key="alphaengine_unavailable",
                    code="alphaengine_login_required",
                    today=today_str,
                    alert_sender=alert_sender,
                )
            )
        embed_res = store.index_pending(embed=embed_fn)
        return {
            "ok": False,
            "mode": "sync",
            "status": "alphaengine_unavailable",
            "auth_status": auth_status,
            "error": auth_err,
            "alerts": alerts,
            "embedding": embed_res,
        }

    # 1. Resolve any accounts missing institution_id
    res_info = resolve_missing_accounts(cfg, cfg_path, mcp)
    if res_info["unresolved"]:
        alerts.append(
            emit_daily_ops_alert(
                store,
                alert_key="unresolved_accounts",
                code=_detail_alert_code(),
                detail=_format_unresolved_detail(res_info["unresolved"]),
                today=today_str,
                alert_sender=alert_sender,
            )
        )

    known_accounts = [
        acc
        for acc in cfg.get("accounts", [])
        if acc.get("enabled", True) and str(acc.get("institution_id") or "").strip()
    ]
    id_to_account = {str(acc["institution_id"]).strip(): acc for acc in known_accounts}

    lookback_days = int(cfg.get("lookback_days") or DEFAULT_LOOKBACK_DAYS)
    overlap_days = int(cfg.get("overlap_days") or DEFAULT_OVERLAP_DAYS)
    per_account_default = (
        int(max_per_account)
        if max_per_account is not None
        else int(cfg.get("max_daily_reads_per_account") or DEFAULT_MAX_DAILY_PER_ACCOUNT)
    )
    total_cap = (
        int(max_total)
        if max_total is not None
        else int(cfg.get("max_daily_reads_total") or DEFAULT_MAX_DAILY_TOTAL)
    )

    # 2. Compute batched window [batch_date_from, today_str]
    sync_states = store.get_sync_states()
    if date_from:
        batch_date_from = date_from
    else:
        starts: list[str] = []
        default_start = shift_date(today_str, -lookback_days)
        for iid in id_to_account:
            st = sync_states.get(iid)
            if st and st.get("last_covered_date"):
                starts.append(shift_date(str(st["last_covered_date"]), -overlap_days))
            else:
                starts.append(default_start)
        batch_date_from = min(starts) if starts else default_start

    # 3. Single batched search_library query
    quota_hit = bool(res_info["quota_hit"])
    listed: list[dict[str, Any]] = []
    pages_fetched = 0
    if not quota_hit and id_to_account:
        try:
            list_res = list_batched_articles(
                mcp,
                id_to_account=id_to_account,
                date_from=batch_date_from,
                date_to=today_str,
            )
            listed = list_res["items"]
            pages_fetched = list_res["pages_fetched"]
        except AlphaEngineError as exc:
            msg = str(exc)
            if is_quota_error(msg):
                quota_hit = True
            elif is_unreachable_error(msg):
                alerts.append(
                    emit_daily_ops_alert(
                        store,
                        alert_key="alphaengine_unavailable",
                        code=_detail_alert_code(),
                        detail=f"公众号同步: AlphaEngine MCP 列表查询不可达 ({msg})",
                        today=today_str,
                        alert_sender=alert_sender,
                    )
                )
                embed_res = store.index_pending(embed=embed_fn)
                return {
                    "ok": False,
                    "mode": "sync",
                    "status": "alphaengine_unavailable",
                    "error": msg[:300],
                    "alerts": alerts,
                    "embedding": embed_res,
                }
            else:
                failing_names: list[str] = []
                for iid, acc in id_to_account.items():
                    fails = store.record_account_failure(iid, str(acc["name"]), msg)
                    if fails >= 2:
                        failing_names.append(str(acc["name"]))
                if failing_names:
                    alerts.append(
                        emit_daily_ops_alert(
                            store,
                            alert_key="consecutive_failures",
                            code=_detail_alert_code(),
                            detail=f"公众号连续失败>=2次: {', '.join(failing_names)} ({msg[:120]})",
                            today=today_str,
                            alert_sender=alert_sender,
                        )
                    )
                embed_res = store.index_pending(embed=embed_fn)
                return {
                    "ok": False,
                    "mode": "sync",
                    "status": "search_failed",
                    "error": msg[:300],
                    "alerts": alerts,
                    "embedding": embed_res,
                }

    # 4. Pre-dedup by alphaengine:<doc_id> before reading full text
    existing_ids = store.existing_ae_doc_ids()
    unread = [item for item in listed if item["doc_id"] not in existing_ids]
    already_known = len(listed) - len(unread)
    # Process oldest-to-newest so hitting a daily cap never skips older articles.
    unread.sort(key=lambda x: (x["publish_date"], x["publish_time"], x["doc_id"]))

    per_account_reads: dict[str, int] = {}
    total_reads = 0
    captured_new = 0
    body_deduped = 0
    deferred_by_account: dict[str, list[dict[str, Any]]] = {}
    account_errors: dict[str, list[str]] = {}
    max_read_pub_at: dict[str, str] = {}
    max_seen_pub_at: dict[str, str] = {}

    for item in listed:
        iid = item["institution_id"]
        pub = item["publish_time"]
        if pub and (iid not in max_seen_pub_at or pub > max_seen_pub_at[iid]):
            max_seen_pub_at[iid] = pub

    for item in unread:
        iid = item["institution_id"]
        acc = id_to_account[iid]
        acc_cap = int(acc.get("max_daily_reads") or per_account_default)
        if quota_hit or total_reads >= total_cap or per_account_reads.get(iid, 0) >= acc_cap:
            deferred_by_account.setdefault(iid, []).append(item)
            continue

        try:
            text, meta, raw_record = fetch_full_document(mcp, item["doc_id"])
        except AlphaEngineError as exc:
            msg = str(exc)
            if is_quota_error(msg):
                quota_hit = True
            else:
                account_errors.setdefault(iid, []).append(f"{item['doc_id']}: {msg[:200]}")
            deferred_by_account.setdefault(iid, []).append(item)
            continue

        total_reads += 1
        per_account_reads[iid] = per_account_reads.get(iid, 0) + 1
        if not text.strip():
            account_errors.setdefault(iid, []).append(f"{item['doc_id']}: empty_text")
            continue

        raw_record["search_item"] = item["raw_item"]
        cap = store.capture(
            ae_doc_id=item["doc_id"],
            institution_id=iid,
            account_name=item["account_name"],
            title=item["title"],
            body=text,
            publish_date=item["publish_date"],
            published_at=item["publish_time"] or None,
            source_url=_extract_source_url(meta, item["raw_item"]),
            raw_payload=raw_record,
            enqueue_images=enqueue_images,
            image_enqueuer=image_enqueuer,
        )
        if cap["reused"]:
            body_deduped += 1
        else:
            captured_new += 1
        pub = item["publish_time"]
        if pub and (iid not in max_read_pub_at or pub > max_read_pub_at[iid]):
            max_read_pub_at[iid] = pub

    # 5. Update sync_state per account & check consecutive failures >= 2
    failing_alert_items: list[str] = []
    if not (quota_hit and not listed):
        for iid, acc in id_to_account.items():
            name = str(acc["name"])
            errs = account_errors.get(iid) or []
            deferred = deferred_by_account.get(iid) or []
            if errs:
                fails = store.record_account_failure(iid, name, errs[0])
                if fails >= 2:
                    failing_alert_items.append(f"{name}({fails}次: {errs[0][:80]})")
            elif deferred:
                earliest_deferred = min(d["publish_date"] for d in deferred)
                safe_covered = shift_date(earliest_deferred, -1) if per_account_reads.get(iid, 0) > 0 else None
                store.update_sync_state(
                    iid,
                    name,
                    last_covered_date=safe_covered,
                    last_seen_publish_at=max_read_pub_at.get(iid),
                    reset_failures=True,
                )
            else:
                store.update_sync_state(
                    iid,
                    name,
                    last_covered_date=today_str,
                    last_seen_publish_at=max_seen_pub_at.get(iid),
                    reset_failures=True,
                )

    if failing_alert_items:
        alerts.append(
            emit_daily_ops_alert(
                store,
                alert_key="consecutive_failures",
                code=_detail_alert_code(),
                detail="公众号连续失败>=2天: " + "; ".join(failing_alert_items),
                today=today_str,
                alert_sender=alert_sender,
            )
        )

    # 6. Stage 2: embed pending docs (always runs even if quota_hit)
    embed_res = store.index_pending(embed=embed_fn)

    # 7. Optional image drain
    image_drain_res: dict[str, Any] | None = None
    if drain_images and captured_new > 0:
        if quota_hit:
            image_drain_res = {"ok": True, "status": "pending", "reason": "upstream_quota_hit"}
        else:
            try:
                image_drain_res = image_drainer() if image_drainer is not None else _default_image_drain(store.code_root)
            except Exception as exc:
                image_drain_res = {"ok": False, "status": "partial", "error": type(exc).__name__}

    deferred_total = sum(len(v) for v in deferred_by_account.values())
    summary: dict[str, Any] = {
        "ok": not account_errors and bool(embed_res.get("ok", True)),
        "mode": "sync",
        "window": [batch_date_from, today_str],
        "pages_fetched": pages_fetched,
        "found": len(listed),
        "already_known": already_known,
        "reads_used": total_reads,
        "reads_by_account": per_account_reads,
        "captured_new": captured_new,
        "body_deduped": body_deduped,
        "deferred_count": deferred_total,
        "quota_hit": quota_hit,
        "account_errors": account_errors,
        "resolution": res_info,
        "alerts": alerts,
        "embedding": embed_res,
        "image_drain": image_drain_res,
    }
    atomic_write_json(store.home / "last_sync.json", {**summary, "updated_at": now_iso()})
    return summary


# ---------------------------------------------------------------------------
# Nightly Backfill (max 6 months, max 100 reads/run, resumable, auto-stop)
# ---------------------------------------------------------------------------
def _backfill_state_path(store: Store) -> Path:
    return store.home / "backfill_state.json"


def _load_backfill_state(store: Store) -> dict[str, Any]:
    path = _backfill_state_path(store)
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def run_backfill(
    *,
    store: Store,
    accounts_path: Path | str | None = None,
    since: str | None = None,
    today: str | None = None,
    max_reads: int | None = None,
    reset: bool = False,
    mcp_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    embed_fn: Callable[[list[str]], list[list[float]]] | None = None,
    alert_sender: Callable[[dict[str, Any]], bool] | None = None,
    enqueue_images: bool = True,
    image_enqueuer: Callable[..., dict[str, Any] | None] | None = None,
    drain_images: bool = False,
    image_drainer: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resumable nightly backfill bounded to last 6 months and 100 reads/run; auto-stops when complete."""
    mcp = mcp_fn if mcp_fn is not None else mcp_call
    today_str = shanghai_today(today)
    cfg_path, cfg = load_accounts_config(accounts_path)
    store.ensure_schema()

    backfill_months = int(cfg.get("backfill_months") or DEFAULT_BACKFILL_MONTHS)
    read_limit = (
        int(max_reads)
        if max_reads is not None
        else int(cfg.get("backfill_max_reads_per_run") or DEFAULT_BACKFILL_MAX_READS)
    )
    min_since = subtract_months(today_str, backfill_months)
    if since:
        datetime.strptime(since, "%Y-%m-%d")
        effective_since = max(since, min_since)
    else:
        effective_since = min_since

    state = {} if reset else _load_backfill_state(store)
    # Auto-stop once backfill covering effective_since is completed.
    if (
        state.get("status") == "completed"
        and state.get("since")
        and str(state["since"]) <= effective_since
    ):
        embed_res = store.index_pending(embed=embed_fn)
        return {
            "ok": bool(embed_res.get("ok", True)),
            "mode": "backfill",
            "status": "already_completed",
            "since": effective_since,
            "reads_used": 0,
            "captured_new": 0,
            "backfill_state": state,
            "embedding": embed_res,
        }

    alerts: list[dict[str, Any]] = []
    ready, auth_status, auth_err = check_auth_ready(mcp)
    if not ready:
        if auth_status == "no_module_page":
            alerts.append(
                emit_daily_ops_alert(
                    store,
                    alert_key="alphaengine_unavailable",
                    code="alphaengine_module_page_required",
                    today=today_str,
                    alert_sender=alert_sender,
                )
            )
        elif auth_status == "unreachable":
            alerts.append(
                emit_daily_ops_alert(
                    store,
                    alert_key="alphaengine_unavailable",
                    code=_detail_alert_code(),
                    detail=f"公众号补库: AlphaEngine MCP 不可达 ({auth_err})",
                    today=today_str,
                    alert_sender=alert_sender,
                )
            )
        else:
            alerts.append(
                emit_daily_ops_alert(
                    store,
                    alert_key="alphaengine_unavailable",
                    code="alphaengine_login_required",
                    today=today_str,
                    alert_sender=alert_sender,
                )
            )
        embed_res = store.index_pending(embed=embed_fn)
        return {
            "ok": False,
            "mode": "backfill",
            "status": "alphaengine_unavailable",
            "auth_status": auth_status,
            "error": auth_err,
            "alerts": alerts,
            "embedding": embed_res,
        }

    res_info = resolve_missing_accounts(cfg, cfg_path, mcp)
    if res_info["unresolved"]:
        alerts.append(
            emit_daily_ops_alert(
                store,
                alert_key="unresolved_accounts",
                code=_detail_alert_code(),
                detail=_format_unresolved_detail(res_info["unresolved"]),
                today=today_str,
                alert_sender=alert_sender,
            )
        )

    known_accounts = [
        acc
        for acc in cfg.get("accounts", [])
        if acc.get("enabled", True) and str(acc.get("institution_id") or "").strip()
    ]
    id_to_account = {str(acc["institution_id"]).strip(): acc for acc in known_accounts}

    resuming = (
        state.get("status") == "in_progress"
        and state.get("since") == effective_since
        and bool(state.get("cursor_date_to"))
    )
    window_to = str(state["cursor_date_to"]) if resuming else today_str
    initial_date_to = str(state.get("initial_date_to") or today_str) if resuming else today_str

    existing_ids = store.existing_ae_doc_ids()
    quota_hit = bool(res_info["quota_hit"])
    listed: list[dict[str, Any]] = []
    pages_fetched = 0
    list_exhausted = False

    if not quota_hit and id_to_account:
        try:
            list_res = list_batched_articles(
                mcp,
                id_to_account=id_to_account,
                date_from=effective_since,
                date_to=window_to,
                max_pages=200,
                existing_ids=existing_ids,
                stop_after_unread=read_limit + 1,
            )
            listed = list_res["items"]
            pages_fetched = list_res["pages_fetched"]
            list_exhausted = bool(list_res["exhausted"])
        except AlphaEngineError as exc:
            msg = str(exc)
            if is_quota_error(msg):
                quota_hit = True
            else:
                if is_unreachable_error(msg):
                    alerts.append(
                        emit_daily_ops_alert(
                            store,
                            alert_key="alphaengine_unavailable",
                            code=_detail_alert_code(),
                            detail=f"公众号补库: AlphaEngine MCP 不可达 ({msg})",
                            today=today_str,
                            alert_sender=alert_sender,
                        )
                    )
                embed_res = store.index_pending(embed=embed_fn)
                return {
                    "ok": False,
                    "mode": "backfill",
                    "status": "search_failed",
                    "error": msg[:300],
                    "alerts": alerts,
                    "embedding": embed_res,
                }

    unread = [item for item in listed if item["doc_id"] not in existing_ids]
    batch = unread[:read_limit]
    has_more_unread = len(unread) > read_limit or (not list_exhausted)

    reads_used = 0
    captured_new = 0
    body_deduped = 0
    failures: list[dict[str, str]] = []
    last_processed_date: str | None = None
    first_unprocessed_date: str | None = None

    for item in batch:
        if quota_hit:
            if first_unprocessed_date is None:
                first_unprocessed_date = item["publish_date"]
            break

        try:
            text, meta, raw_record = fetch_full_document(mcp, item["doc_id"])
        except AlphaEngineError as exc:
            msg = str(exc)
            if is_quota_error(msg):
                quota_hit = True
                if first_unprocessed_date is None:
                    first_unprocessed_date = item["publish_date"]
                break
            failures.append({"doc_id": item["doc_id"], "account": item["account_name"], "error": msg[:200]})
            if first_unprocessed_date is None:
                first_unprocessed_date = item["publish_date"]
            continue

        reads_used += 1
        if not text.strip():
            failures.append({"doc_id": item["doc_id"], "account": item["account_name"], "error": "empty_text"})
            if first_unprocessed_date is None:
                first_unprocessed_date = item["publish_date"]
            continue

        raw_record["search_item"] = item["raw_item"]
        cap = store.capture(
            ae_doc_id=item["doc_id"],
            institution_id=item["institution_id"],
            account_name=item["account_name"],
            title=item["title"],
            body=text,
            publish_date=item["publish_date"],
            published_at=item["publish_time"] or None,
            source_url=_extract_source_url(meta, item["raw_item"]),
            raw_payload=raw_record,
            enqueue_images=enqueue_images,
            image_enqueuer=image_enqueuer,
        )
        if cap["reused"]:
            body_deduped += 1
        else:
            captured_new += 1
        last_processed_date = item["publish_date"]

    completed = (not quota_hit) and (not failures) and (not has_more_unread)
    if completed:
        next_cursor_date = effective_since
        new_status = "completed"
        for iid, acc in id_to_account.items():
            store.update_sync_state(
                iid,
                str(acc["name"]),
                last_covered_date=initial_date_to,
                reset_failures=True,
            )
    else:
        # Never advance cursor past the first failed/unprocessed date so next run retries it cleanly.
        if first_unprocessed_date is not None:
            next_cursor_date = first_unprocessed_date
        elif last_processed_date is not None:
            next_cursor_date = last_processed_date
        else:
            next_cursor_date = window_to
        new_status = "in_progress"

    new_state = {
        "since": effective_since,
        "initial_date_to": initial_date_to,
        "status": new_status,
        "cursor_date_to": next_cursor_date,
        "total_reads": int(state.get("total_reads", 0) if resuming else 0) + reads_used,
        "total_captured": int(state.get("total_captured", 0) if resuming else 0) + captured_new,
        "runs": int(state.get("runs", 0) if resuming else 0) + 1,
        "completed_at": now_iso() if completed else None,
        "updated_at": now_iso(),
    }
    atomic_write_json(_backfill_state_path(store), new_state)

    embed_res = store.index_pending(embed=embed_fn)

    image_drain_res: dict[str, Any] | None = None
    if drain_images and captured_new > 0:
        if quota_hit:
            image_drain_res = {"ok": True, "status": "pending", "reason": "upstream_quota_hit"}
        else:
            try:
                image_drain_res = image_drainer() if image_drainer is not None else _default_image_drain(store.code_root)
            except Exception as exc:
                image_drain_res = {"ok": False, "status": "partial", "error": type(exc).__name__}

    return {
        "ok": not failures and bool(embed_res.get("ok", True)),
        "mode": "backfill",
        "status": new_status,
        "since": effective_since,
        "window": [effective_since, window_to],
        "pages_fetched": pages_fetched,
        "found": len(listed),
        "reads_used": reads_used,
        "captured_new": captured_new,
        "body_deduped": body_deduped,
        "quota_hit": quota_hit,
        "failures": failures,
        "resolution": res_info,
        "alerts": alerts,
        "backfill_state": new_state,
        "embedding": embed_res,
        "image_drain": image_drain_res,
    }


def _emit(payload: dict[str, Any], *, json_mode: bool) -> int:
    if json_mode:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for k, v in payload.items():
            if k in ("resolution", "backfill_state", "embedding"):
                print(f"{k}: {json.dumps(v, ensure_ascii=False)}")
            else:
                print(f"{k}: {v}")
    return 0 if payload.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync WeChat Official Account articles via local AlphaEngine MCP.")
    parser.add_argument("--json", action="store_true", help="Print JSON output.")
    parser.add_argument("--accounts-file", default=None, help="Override runtime accounts.json path.")
    parser.add_argument("--data-root", default=None, help="Override DALTON_RESEARCH_HOME root.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser("sync", help="Run daily incremental sync.")
    p_sync.add_argument("--today", default=None, help="Override today YYYY-MM-DD (Asia/Shanghai).")
    p_sync.add_argument("--date-from", default=None, help="Override window start YYYY-MM-DD.")
    p_sync.add_argument("--max-per-account", type=int, default=None)
    p_sync.add_argument("--max-total", type=int, default=None)
    p_sync.add_argument("--no-images", action="store_true", help="Skip enqueueing image jobs.")
    p_sync.add_argument("--drain-images", action="store_true", help="Run image worker after sync.")

    p_back = sub.add_parser("backfill", help="Run resumable nightly backfill (max 6 months, 100 reads/run).")
    p_back.add_argument("--since", default=None, help="Earliest date YYYY-MM-DD (clamped to last 6 months).")
    p_back.add_argument("--today", default=None, help="Override today YYYY-MM-DD (Asia/Shanghai).")
    p_back.add_argument("--max-reads", type=int, default=None)
    p_back.add_argument("--reset", action="store_true", help="Reset existing backfill checkpoint.")
    p_back.add_argument("--no-images", action="store_true", help="Skip enqueueing image jobs.")
    p_back.add_argument("--drain-images", action="store_true", help="Run image worker after backfill.")

    sub.add_parser("resolve-accounts", help="Resolve missing institution_id entries in accounts config.")

    p_index = sub.add_parser("index", help="Embed pending_embed documents.")
    p_index.add_argument("--max-docs", type=int, default=500)

    sub.add_parser("status", help="Show SQLite archive and backfill status.")

    args = parser.parse_args(argv)
    store = Store(root=args.data_root)

    if args.command == "sync":
        result = run_sync(
            store=store,
            accounts_path=args.accounts_file,
            today=args.today,
            date_from=args.date_from,
            max_per_account=args.max_per_account,
            max_total=args.max_total,
            enqueue_images=not args.no_images,
            drain_images=bool(args.drain_images),
        )
        return _emit(result, json_mode=args.json)

    if args.command == "backfill":
        result = run_backfill(
            store=store,
            accounts_path=args.accounts_file,
            since=args.since,
            today=args.today,
            max_reads=args.max_reads,
            reset=bool(args.reset),
            enqueue_images=not args.no_images,
            drain_images=bool(args.drain_images),
        )
        return _emit(result, json_mode=args.json)

    if args.command == "resolve-accounts":
        cfg_path, cfg = load_accounts_config(args.accounts_file)
        ready, auth_status, auth_err = check_auth_ready(mcp_call)
        if not ready:
            return _emit(
                {"ok": False, "status": "alphaengine_unavailable", "auth_status": auth_status, "error": auth_err},
                json_mode=args.json,
            )
        res = resolve_missing_accounts(cfg, cfg_path, mcp_call)
        return _emit({"ok": not res["unresolved"], **res}, json_mode=args.json)

    if args.command == "index":
        res = store.index_pending(max_docs=args.max_docs)
        return _emit(res, json_mode=args.json)

    result = {
        "ok": True,
        **store.status(),
        "sync_states": store.get_sync_states(),
        "backfill_state": _load_backfill_state(store),
    }
    return _emit(result, json_mode=args.json)


if __name__ == "__main__":
    sys.exit(main())
