#!/usr/bin/env python3
"""Sync WeChat Official Account articles from local AlphaEngine MCP into dalton-wechat-mp SQLite."""

from __future__ import annotations

import argparse
import calendar
import http.client
import importlib.util
import inspect
import json
import logging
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
logger = logging.getLogger(__name__)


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

DEFAULT_LOOKBACK_DAYS = 14
DEFAULT_MAX_DAILY_PER_ACCOUNT = 10
DEFAULT_MAX_DAILY_TOTAL = 40
DEFAULT_MAX_DAILY_IMAGE_DISCOVERS = 10
DEFAULT_BACKFILL_MAX_DAILY_IMAGE_DISCOVERS = 0
DEFAULT_IMAGE_DRAIN_MAX_IMAGES = 200
DEFAULT_IMAGE_DRAIN_SECONDS = 360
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


def slice_months(date_from: str, date_to: str) -> list[tuple[str, str, str]]:
    """Split [date_from, date_to] into natural calendar month windows (YYYY-MM, win_from, win_to)."""
    start_dt = datetime.strptime(date_from, "%Y-%m-%d").date()
    end_dt = datetime.strptime(date_to, "%Y-%m-%d").date()
    if start_dt > end_dt:
        return []
    slices: list[tuple[str, str, str]] = []
    year, month = start_dt.year, start_dt.month
    while (year, month) <= (end_dt.year, end_dt.month):
        last_day = calendar.monthrange(year, month)[1]
        m_start = max(start_dt, date(year, month, 1))
        m_end = min(end_dt, date(year, month, last_day))
        slices.append((f"{year:04d}-{month:02d}", m_start.strftime("%Y-%m-%d"), m_end.strftime("%Y-%m-%d")))
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
    return slices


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
        "E_QUOTA_EXCEEDED" in text
        or "额度" in text
        or "quota_exceeded" in lowered
        or "quota exhausted" in lowered
    )


def is_no_access_error(msg: str) -> bool:
    text = str(msg or "")
    if is_quota_error(text):
        return False
    return (
        "E_NO_ACCESS" in text
        or "无查看权限" in text
        or "没有查看权限" in text
        or "无权限查看" in text
        or "暂无查看权限" in text
        or "无访问权限" in text
    )


def is_unreachable_error(msg: str) -> bool:
    return "E_MCP_UNREACHABLE" in str(msg or "")


def is_module_page_error(msg: str) -> bool:
    text = str(msg or "")
    lowered = text.lower()
    return "E_MODULE_PAGE_REQUIRED" in text or "no_module_page" in lowered


_TRANSPORT_ERRORS = (http.client.HTTPException, urllib.error.URLError, TimeoutError, OSError)
_HTTP_AUTH_STATUS_RE = re.compile(
    r"(?:(?:http|status(?:[_\s-]?code)?|e_upstream_http)[_\s:=/-]*(?:401|403)\b|\b(?:401|403)\s+(?:unauthorized|forbidden)\b)",
    re.IGNORECASE,
)

ALLOWED_ERROR_CODES: frozenset[str] = frozenset(
    {
        "E_QUOTA_EXCEEDED",
        "E_NO_ACCESS",
        "E_MCP_UNREACHABLE",
        "E_AUTH_REQUIRED",
        "E_MODULE_PAGE_REQUIRED",
        "E_MCP_RPC_ERROR",
        "E_MCP_TOOL_ERROR",
        "E_MCP_INVALID_RESPONSE",
        "E_VERSION_CHANGED",
        "E_BAD_OFFSET",
        "E_TOO_LONG",
        "E_OTHER",
    }
)

ALLOWED_AUTH_STATUSES: frozenset[str] = frozenset(
    {
        "ready",
        "not_logged_in",
        "login_required",
        "token_expired",
        "cookie_expired",
        "no_module_page",
        "unreachable",
        "auth_error",
        "unknown",
    }
)


def is_auth_error(msg: str) -> bool:
    text = str(msg or "")
    lowered = text.lower()
    return (
        is_module_page_error(text)
        or "E_AUTH_REQUIRED" in text
        or text.strip() in ("401", "403")
        or bool(_HTTP_AUTH_STATUS_RE.search(text))
        or "token_expired" in lowered
        or "login_required" in lowered
        or "not_logged_in" in lowered
        or "unauthorized" in lowered
        or "cookie expired" in lowered
        or "登录失效" in text
        or "请先登录" in text
        or "未登录" in text
        or "会话已过期" in text
        or "cookie已过期" in text
    )


def classify_auth_status(raw_status: Any) -> str:
    """Return a whitelisted auth status string, mapping unknown values to 'unknown'."""
    cleaned = str(raw_status or "").strip().lower()
    return cleaned if cleaned in ALLOWED_AUTH_STATUSES else "unknown"


def classify_error_code(exc_or_msg: Any) -> str:
    """Map an exception or MCP error string to a fixed whitelisted error code (else E_OTHER)."""
    if isinstance(exc_or_msg, urllib.error.HTTPError):
        if exc_or_msg.code in (401, 403):
            return "E_AUTH_REQUIRED"
        return "E_MCP_UNREACHABLE"
    if isinstance(exc_or_msg, _TRANSPORT_ERRORS):
        return "E_MCP_UNREACHABLE"
    text = str(exc_or_msg or "").strip()
    if is_quota_error(text):
        return "E_QUOTA_EXCEEDED"
    if is_no_access_error(text):
        return "E_NO_ACCESS"
    if is_module_page_error(text):
        return "E_MODULE_PAGE_REQUIRED"
    if is_auth_error(text):
        return "E_AUTH_REQUIRED"
    if is_unreachable_error(text):
        return "E_MCP_UNREACHABLE"
    head = text.split(":", 1)[0].strip()
    if head in ALLOWED_ERROR_CODES:
        return head
    return "E_OTHER"


def _invoke_mcp(
    mcp_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
    name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    try:
        res = mcp_fn(name, arguments)
    except AlphaEngineError:
        raise
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise AlphaEngineError("E_AUTH_REQUIRED") from exc
        raise AlphaEngineError("E_MCP_UNREACHABLE") from exc
    except _TRANSPORT_ERRORS as exc:
        raise AlphaEngineError("E_MCP_UNREACHABLE") from exc
    if not isinstance(res, dict):
        raise AlphaEngineError("E_MCP_INVALID_RESPONSE")
    return res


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

    attempts = len(retry_delays) + 1
    for attempt in range(attempts):
        try:
            with opener.open(req, timeout=timeout) as resp:
                payload = json.load(resp)
            break
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise AlphaEngineError("E_AUTH_REQUIRED") from exc
            if 500 <= exc.code < 600 and attempt < len(retry_delays):
                time.sleep(retry_delays[attempt])
                continue
            raise AlphaEngineError("E_MCP_UNREACHABLE") from exc
        except _TRANSPORT_ERRORS as exc:
            if attempt < len(retry_delays):
                time.sleep(retry_delays[attempt])
                continue
            raise AlphaEngineError("E_MCP_UNREACHABLE") from exc
        except json.JSONDecodeError as exc:
            raise AlphaEngineError("E_MCP_INVALID_RESPONSE") from exc
    else:
        raise AlphaEngineError("E_MCP_UNREACHABLE")

    if not isinstance(payload, dict):
        raise AlphaEngineError("E_MCP_INVALID_RESPONSE")
    if "error" in payload:
        raise AlphaEngineError("E_MCP_RPC_ERROR")
    result = payload.get("result", {})
    if not isinstance(result, dict):
        raise AlphaEngineError("E_MCP_INVALID_RESPONSE")
    if result.get("isError"):
        content = result.get("content") or []
        text = content[0].get("text", "MCP tool error") if content and isinstance(content[0], dict) else "MCP tool error"
        raise AlphaEngineError(classify_error_code(text))
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    content = result.get("content") or []
    if content and isinstance(content[0], dict) and "text" in content[0]:
        try:
            parsed = json.loads(content[0]["text"])
        except (json.JSONDecodeError, TypeError) as exc:
            raise AlphaEngineError("E_MCP_INVALID_RESPONSE") from exc
        return parsed if isinstance(parsed, dict) else {}
    return {}


def check_auth_ready(mcp_fn: Callable[[str, dict[str, Any]], dict[str, Any]]) -> tuple[bool, str, str | None]:
    try:
        status_doc = _invoke_mcp(mcp_fn, "auth_status", {})
    except AlphaEngineError as exc:
        err_code = classify_error_code(exc)
        if err_code == "E_AUTH_REQUIRED":
            return False, "auth_error", err_code
        if err_code == "E_MODULE_PAGE_REQUIRED":
            return False, "no_module_page", err_code
        return False, "unreachable", err_code
    safe_status = classify_auth_status(status_doc.get("status"))
    if safe_status == "ready":
        return True, "ready", None
    if safe_status == "no_module_page":
        return False, safe_status, "E_MODULE_PAGE_REQUIRED"
    if safe_status in ("not_logged_in", "login_required", "token_expired", "cookie_expired", "auth_error"):
        return False, safe_status, "E_AUTH_REQUIRED"
    if safe_status == "unreachable":
        return False, safe_status, "E_MCP_UNREACHABLE"
    return False, safe_status, "E_OTHER"


def _unavail_status_for_code(err_code: str) -> str:
    if err_code == "E_MODULE_PAGE_REQUIRED":
        return "no_module_page"
    if err_code == "E_MCP_UNREACHABLE":
        return "unreachable"
    return "auth_error"


def _extract_image_drain_unavailable_error(drain_res: dict[str, Any] | None) -> str | None:
    if not isinstance(drain_res, dict):
        return None
    raw_err = drain_res.get("error")
    if not raw_err:
        return None
    err_code = classify_error_code(raw_err)
    if err_code in ("E_MCP_UNREACHABLE", "E_AUTH_REQUIRED", "E_MODULE_PAGE_REQUIRED"):
        return err_code
    return None


def _emit_alphaengine_unavailable_alert(
    store: Store,
    *,
    mode_label: str,
    auth_status: str,
    err_code: str | None,
    today: str,
    alert_sender: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    safe_status = classify_auth_status(auth_status)
    safe_code = classify_error_code(err_code) if err_code else "E_MCP_UNREACHABLE"
    if safe_status == "no_module_page" or safe_code == "E_MODULE_PAGE_REQUIRED":
        return emit_daily_ops_alert(
            store,
            alert_key="alphaengine_unavailable",
            code="alphaengine_module_page_required",
            today=today,
            alert_sender=alert_sender,
        )
    if safe_status == "unreachable" or safe_code == "E_MCP_UNREACHABLE":
        return emit_daily_ops_alert(
            store,
            alert_key="alphaengine_unavailable",
            code=_detail_alert_code(),
            detail=f"{mode_label}: AlphaEngine MCP 不可达 ({safe_code})",
            today=today,
            alert_sender=alert_sender,
        )
    return emit_daily_ops_alert(
        store,
        alert_key="alphaengine_unavailable",
        code="alphaengine_login_required",
        today=today,
        alert_sender=alert_sender,
    )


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
            res = _invoke_mcp(
                mcp_fn,
                "search_library",
                {"document_categories": ["news"], "query": name, "limit": 20},
            )
        except AlphaEngineError as exc:
            err_code = classify_error_code(exc)
            if err_code == "E_QUOTA_EXCEEDED":
                quota_hit = True
                break
            if err_code in ("E_MCP_UNREACHABLE", "E_AUTH_REQUIRED", "E_MODULE_PAGE_REQUIRED"):
                raise AlphaEngineError(err_code) from exc
            unresolved.append(
                {"name": name, "reason": "search_error", "error": err_code, "candidates": []}
            )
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
) -> dict[str, Any]:
    """Single batched search_library query across institution_ids, paging by cursor until has_more=false."""
    source_ids = list(id_to_account.keys())
    if not source_ids:
        return {"items": [], "pages_fetched": 0, "exhausted": True, "unattributed_count": 0}

    name_to_inst_ids: dict[str, list[str]] = {}
    for iid, acc in id_to_account.items():
        norm = normalize_account_name(acc.get("name", ""))
        if norm:
            name_to_inst_ids.setdefault(norm, []).append(iid)

    items: list[dict[str, Any]] = []
    seen_doc_ids: set[str] = set()
    cursor: Any = None
    seen_cursors: set[str] = set()
    pages_fetched = 0
    exhausted = False
    unattributed_count = 0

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

        res = _invoke_mcp(mcp_fn, "search_library", args)
        pages_fetched += 1
        raw_results = res.get("results") or []

        for raw_item in raw_results:
            if not isinstance(raw_item, dict):
                continue
            pub_date = extract_publish_date(raw_item)
            if pub_date and (pub_date < date_from or pub_date > date_to):
                continue

            doc_id = str(raw_item.get("doc_id") or raw_item.get("id") or "").strip()
            if not doc_id or doc_id in seen_doc_ids:
                continue

            item_inst_ids = _as_str_list(raw_item.get("institution_id"))
            matched_inst_id = next((iid for iid in item_inst_ids if iid in id_to_account), None)
            if matched_inst_id is None and not item_inst_ids:
                cand_names = _as_str_list(raw_item.get("institution_name")) + _as_str_list(raw_item.get("sources"))
                for cand in cand_names:
                    cands = name_to_inst_ids.get(normalize_account_name(cand))
                    if cands and len(cands) == 1:
                        matched_inst_id = cands[0]
                        break
            if matched_inst_id is None:
                seen_doc_ids.add(doc_id)
                unattributed_count += 1
                continue

            seen_doc_ids.add(doc_id)
            account = id_to_account[matched_inst_id]
            items.append(
                {
                    "doc_id": doc_id,
                    "institution_id": matched_inst_id,
                    "account_name": str(account["name"]),
                    "title": str(raw_item.get("title") or doc_id).strip(),
                    "publish_date": pub_date or date_to,
                    "publish_time": extract_publish_at(raw_item),
                    "raw_item": raw_item,
                }
            )

        has_more = bool(res.get("has_more"))
        next_cursor = res.get("cursor")
        if not has_more:
            exhausted = True
            break
        if not next_cursor:
            exhausted = False
            break
        cursor_sig = json.dumps(next_cursor, sort_keys=True, ensure_ascii=False)
        if cursor_sig in seen_cursors:
            exhausted = False
            break
        seen_cursors.add(cursor_sig)
        cursor = next_cursor

    return {
        "items": items,
        "pages_fetched": pages_fetched,
        "exhausted": exhausted,
        "unattributed_count": unattributed_count,
    }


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
    image_urls: list[str] | None = None

    for _ in range(MAX_DOC_PAGES):
        req_args: dict[str, Any] = {"doc_id": doc_id, "offset": offset, "max_chars": GET_DOC_MAX_CHARS}
        if offset == 0:
            req_args["include_image_urls"] = True
        res = _invoke_mcp(mcp_fn, "get_document", req_args)
        pages.append(res)
        if offset == 0 and isinstance(res.get("image_urls"), list):
            image_urls = [str(u).strip() for u in res["image_urls"] if isinstance(u, str) and str(u).strip()]
        page_sha = res.get("content_sha256")
        if sha and page_sha and page_sha != sha:
            raise AlphaEngineError("E_VERSION_CHANGED")
        if page_sha:
            sha = str(page_sha)
        if isinstance(res.get("metadata"), dict):
            last_meta = res["metadata"]
        parts.append(str(res.get("text") or ""))

        next_offset = res.get("next_offset")
        if next_offset is None or res.get("complete") is True:
            full_text = "".join(parts)
            raw_record: dict[str, Any] = {
                "doc_id": doc_id,
                "fetched_at": now_iso(),
                "content_sha256": sha,
                "content_chars": len(full_text),
                "metadata": last_meta,
                "pages": pages,
            }
            if image_urls:
                raw_record["image_urls"] = image_urls
            return full_text, last_meta, raw_record

        next_off_int = int(next_offset)
        if next_off_int <= offset:
            raise AlphaEngineError("E_BAD_OFFSET")
        offset = next_off_int

    raise AlphaEngineError("E_TOO_LONG")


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


def _default_image_drain(
    code_root: Path,
    *,
    max_jobs: int,
    max_images: int = DEFAULT_IMAGE_DRAIN_MAX_IMAGES,
    seconds: int = DEFAULT_IMAGE_DRAIN_SECONDS,
    max_discoveries: int | None = None,
    usage_date: str | None = None,
) -> dict[str, Any]:
    scripts_dir = str(code_root / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from research_images import drain

    return drain(
        SOURCE_ID,
        seconds=seconds,
        max_images=max_images,
        max_jobs=max_jobs,
        max_discoveries=max_discoveries,
        usage_date=usage_date,
    )


def _list_pending_image_jobs(root: Path, source: str = SOURCE_ID) -> list[dict[str, Any]]:
    queue_dir = Path(root) / "state" / "research-images" / "queue"
    if not queue_dir.is_dir():
        return []
    entries: list[tuple[float, str, dict[str, Any]]] = []
    for qfile in queue_dir.glob("*.json"):
        try:
            mtime = qfile.stat().st_mtime
            job = json.loads(qfile.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(job, dict):
            continue
        if job.get("source") != source:
            continue
        if job.get("status") == "complete":
            continue
        if int(job.get("attempts", 0)) >= 3:
            continue
        entries.append((mtime, qfile.name, job))
    entries.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in entries]


def _call_image_drainer(
    image_drainer: Callable[..., dict[str, Any]] | None,
    code_root: Path,
    max_jobs: int,
    *,
    max_discoveries: int | None = None,
    usage_date: str | None = None,
) -> dict[str, Any]:
    if image_drainer is None:
        return _default_image_drain(
            code_root,
            max_jobs=max_jobs,
            max_images=DEFAULT_IMAGE_DRAIN_MAX_IMAGES,
            seconds=DEFAULT_IMAGE_DRAIN_SECONDS,
            max_discoveries=max_discoveries,
            usage_date=usage_date,
        )
    params = list(inspect.signature(image_drainer).parameters.values())
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    param_names = {p.name for p in params}
    kwargs: dict[str, Any] = {}
    if has_var_kw or "max_discoveries" in param_names:
        kwargs["max_discoveries"] = max_discoveries
    if has_var_kw or "usage_date" in param_names:
        kwargs["usage_date"] = usage_date
    if kwargs:
        return image_drainer(max_jobs, **kwargs)
    if params:
        return image_drainer(max_jobs)
    return image_drainer()


def _enqueue_and_drain_images(
    store: Store,
    *,
    enqueue_images: bool,
    drain_images: bool,
    read_quota_hit: bool,
    remaining_quota: int,
    usage_date: str,
    image_enqueuer: Callable[..., dict[str, Any] | None] | None,
    image_drainer: Callable[..., dict[str, Any]] | None,
) -> tuple[dict[str, Any], dict[str, Any] | None, int]:
    """Retry pending image enqueues and trigger worker; worker owns discovery ledger charging."""
    enqueue_res: dict[str, Any] = {"enqueued": 0, "failed": 0, "remaining_pending": 0}
    if enqueue_images:
        enqueue_res = store.enqueue_pending_images(image_enqueuer=image_enqueuer)

    if not drain_images:
        return enqueue_res, None, 0

    pending_before = _list_pending_image_jobs(store.root, SOURCE_ID)
    if not pending_before:
        return enqueue_res, None, 0

    undiscovered_count = sum(1 for j in pending_before if "items" not in j)
    pre_discovered_count = len(pending_before) - undiscovered_count

    if pre_discovered_count == 0 and read_quota_hit:
        return enqueue_res, {"ok": True, "status": "pending", "reason": "upstream_quota_hit"}, 0

    discovery_budget = 0 if read_quota_hit else max(0, int(remaining_quota))
    reserved_legacy = min(discovery_budget, undiscovered_count)
    max_jobs = min(500, reserved_legacy + pre_discovered_count)
    if max_jobs <= 0:
        return enqueue_res, {"ok": True, "status": "pending", "reason": "quota_exhausted"}, 0

    before_discover = store.get_daily_usage(usage_date)["image_discover"]
    try:
        drain_res = _call_image_drainer(
            image_drainer,
            store.code_root,
            max_jobs,
            max_discoveries=reserved_legacy,
            usage_date=usage_date,
        )
    except Exception as exc:
        drain_res = {"ok": False, "status": "partial", "error": classify_error_code(exc), "discovery_reads": 0}

    after_discover = store.get_daily_usage(usage_date)["image_discover"]
    ledger_delta = max(0, after_discover - before_discover)
    reported = (
        max(0, int(drain_res.get("discovery_reads") or 0))
        if isinstance(drain_res, dict) and "discovery_reads" in drain_res
        else 0
    )
    actual_discoveries = ledger_delta if ledger_delta > 0 else reported

    if isinstance(drain_res, dict):
        drain_res = {
            **drain_res,
            "max_jobs": max_jobs,
            "max_images": DEFAULT_IMAGE_DRAIN_MAX_IMAGES,
            "discovery_reads": actual_discoveries,
        }
    return enqueue_res, drain_res, actual_discoveries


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
    max_pages: int = 50,
    mcp_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    embed_fn: Callable[[list[str]], list[list[float]]] | None = None,
    alert_sender: Callable[[dict[str, Any]], bool] | None = None,
    enqueue_images: bool = True,
    image_enqueuer: Callable[..., dict[str, Any] | None] | None = None,
    drain_images: bool = False,
    image_drainer: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run daily incremental sync across all enabled accounts."""
    mcp = mcp_fn if mcp_fn is not None else mcp_call
    today_str = shanghai_today(today)
    cfg_path, cfg = load_accounts_config(accounts_path)
    store.ensure_schema()

    with store.acquire_sync_lock(blocking=False) as locked:
        if not locked:
            return {
                "ok": True,
                "mode": "sync",
                "status": "locked",
                "reason": "sync_or_backfill_running",
            }
        return _run_sync_locked(
            store=store,
            cfg_path=cfg_path,
            cfg=cfg,
            today_str=today_str,
            date_from=date_from,
            max_per_account=max_per_account,
            max_total=max_total,
            max_pages=max_pages,
            mcp=mcp,
            embed_fn=embed_fn,
            alert_sender=alert_sender,
            enqueue_images=enqueue_images,
            image_enqueuer=image_enqueuer,
            drain_images=drain_images,
            image_drainer=image_drainer,
        )


def _run_sync_locked(
    *,
    store: Store,
    cfg_path: Path,
    cfg: dict[str, Any],
    today_str: str,
    date_from: str | None,
    max_per_account: int | None,
    max_total: int | None,
    max_pages: int,
    mcp: Callable[[str, dict[str, Any]], dict[str, Any]],
    embed_fn: Callable[[list[str]], list[list[float]]] | None,
    alert_sender: Callable[[dict[str, Any]], bool] | None,
    enqueue_images: bool,
    image_enqueuer: Callable[..., dict[str, Any] | None] | None,
    drain_images: bool,
    image_drainer: Callable[..., dict[str, Any]] | None,
) -> dict[str, Any]:
    alerts: list[dict[str, Any]] = []
    ready, auth_status, auth_err = check_auth_ready(mcp)
    if not ready:
        alerts.append(
            _emit_alphaengine_unavailable_alert(
                store,
                mode_label="公众号同步",
                auth_status=auth_status,
                err_code=auth_err,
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
    try:
        res_info = resolve_missing_accounts(cfg, cfg_path, mcp)
    except AlphaEngineError as exc:
        err_code = classify_error_code(exc)
        unavail_status = (
            "no_module_page"
            if err_code == "E_MODULE_PAGE_REQUIRED"
            else ("unreachable" if err_code == "E_MCP_UNREACHABLE" else "auth_error")
        )
        alerts.append(
            _emit_alphaengine_unavailable_alert(
                store,
                mode_label="公众号同步",
                auth_status=unavail_status,
                err_code=err_code,
                today=today_str,
                alert_sender=alert_sender,
            )
        )
        embed_res = store.index_pending(embed=embed_fn)
        return {
            "ok": False,
            "mode": "sync",
            "status": "alphaengine_unavailable",
            "error": err_code,
            "alerts": alerts,
            "embedding": embed_res,
        }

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
    per_account_default = max(
        1,
        int(max_per_account)
        if max_per_account is not None
        else int(cfg.get("max_daily_reads_per_account") or DEFAULT_MAX_DAILY_PER_ACCOUNT),
    )
    total_cap = max(
        1,
        int(max_total)
        if max_total is not None
        else int(cfg.get("max_daily_reads_total") or DEFAULT_MAX_DAILY_TOTAL),
    )

    # 2. Fixed 14-day rolling window [today - lookback_days, today]
    batch_date_from = date_from or shift_date(today_str, -lookback_days)

    # 3. Single batched search_library query across all known IDs until has_more=false
    search_quota_hit = bool(res_info["quota_hit"])
    read_quota_hit = False
    listed: list[dict[str, Any]] = []
    pages_fetched = 0
    list_exhausted = True
    unattributed_count = 0
    if not search_quota_hit and id_to_account:
        try:
            list_res = list_batched_articles(
                mcp,
                id_to_account=id_to_account,
                date_from=batch_date_from,
                date_to=today_str,
                max_pages=max_pages,
            )
            listed = list_res["items"]
            pages_fetched = list_res["pages_fetched"]
            list_exhausted = bool(list_res["exhausted"])
            unattributed_count = int(list_res.get("unattributed_count", 0))
            if unattributed_count > 0:
                logger.warning(
                    "wechat-mp sync window %s..%s had %d unattributed search results",
                    batch_date_from,
                    today_str,
                    unattributed_count,
                )
        except AlphaEngineError as exc:
            err_code = classify_error_code(exc)
            if err_code == "E_QUOTA_EXCEEDED":
                search_quota_hit = True
            elif err_code in ("E_MCP_UNREACHABLE", "E_AUTH_REQUIRED", "E_MODULE_PAGE_REQUIRED"):
                unavail_status = (
                    "no_module_page"
                    if err_code == "E_MODULE_PAGE_REQUIRED"
                    else ("unreachable" if err_code == "E_MCP_UNREACHABLE" else "auth_error")
                )
                alerts.append(
                    _emit_alphaengine_unavailable_alert(
                        store,
                        mode_label="公众号同步",
                        auth_status=unavail_status,
                        err_code=err_code,
                        today=today_str,
                        alert_sender=alert_sender,
                    )
                )
                embed_res = store.index_pending(embed=embed_fn)
                return {
                    "ok": False,
                    "mode": "sync",
                    "status": "alphaengine_unavailable",
                    "error": err_code,
                    "alerts": alerts,
                    "embedding": embed_res,
                }
            else:
                failing_names: list[str] = []
                for iid, acc in id_to_account.items():
                    fails = store.record_account_failure(
                        iid,
                        str(acc["name"]),
                        err_code,
                        failure_date=today_str,
                    )
                    if fails >= 2:
                        failing_names.append(f"{acc['name']}({fails}天:{err_code})")
                if failing_names:
                    alerts.append(
                        emit_daily_ops_alert(
                            store,
                            alert_key="consecutive_failures",
                            code=_detail_alert_code(),
                            detail=f"公众号连续失败>=2天: {'; '.join(failing_names)}",
                            today=today_str,
                            alert_sender=alert_sender,
                        )
                    )
                embed_res = store.index_pending(embed=embed_fn)
                return {
                    "ok": False,
                    "mode": "sync",
                    "status": "search_failed",
                    "error": err_code,
                    "alerts": alerts,
                    "embedding": embed_res,
                }

    # 4. Pre-dedup by alphaengine:<doc_id> before reading full text
    existing_ids = store.existing_ae_doc_ids()
    unread = [item for item in listed if item["doc_id"] not in existing_ids]
    already_known = len(listed) - len(unread)
    # Process oldest-to-newest so hitting a daily cap naturally resumes next day within 14-day window.
    unread.sort(key=lambda x: (x["publish_date"], x["publish_time"], x["doc_id"]))

    usage_today = store.get_daily_usage(today_str)
    used_total_today = max(0, int(usage_today["total"]) - int(usage_today["image_discover"]))
    used_by_account_today: dict[str, int] = dict(usage_today["accounts"])

    per_account_reads: dict[str, int] = {}
    total_reads = 0
    captured_new = 0
    body_deduped = 0
    no_body_count = 0
    no_access_count = 0
    deferred_by_account: dict[str, list[dict[str, Any]]] = {}
    account_errors: dict[str, list[dict[str, str]]] = {}
    max_read_pub_at: dict[str, str] = {}
    max_seen_pub_at: dict[str, str] = {}
    disconnected = False
    disconnect_error_code: str | None = None

    for item in listed:
        iid = item["institution_id"]
        pub = item["publish_time"]
        if pub and (iid not in max_seen_pub_at or pub > max_seen_pub_at[iid]):
            max_seen_pub_at[iid] = pub

    for idx, item in enumerate(unread):
        iid = item["institution_id"]
        acc = id_to_account[iid]
        acc_cap = max(1, int(acc.get("max_daily_reads") or per_account_default))
        if read_quota_hit or used_total_today >= total_cap or used_by_account_today.get(iid, 0) >= acc_cap:
            deferred_by_account.setdefault(iid, []).append(item)
            continue

        # Deduct quota BEFORE actually fetching full text from upstream.
        store.record_daily_read(today_str, institution_id=iid, count=1)
        total_reads += 1
        used_total_today += 1
        per_account_reads[iid] = per_account_reads.get(iid, 0) + 1
        used_by_account_today[iid] = used_by_account_today.get(iid, 0) + 1

        try:
            text, meta, raw_record = fetch_full_document(mcp, item["doc_id"])
        except AlphaEngineError as exc:
            err_code = classify_error_code(exc)
            if err_code == "E_QUOTA_EXCEEDED":
                read_quota_hit = True
                deferred_by_account.setdefault(iid, []).append(item)
                continue
            if err_code == "E_NO_ACCESS":
                strikes = store.record_doc_no_access(item["doc_id"])
                if strikes >= 2:
                    store.mark_no_access(
                        ae_doc_id=item["doc_id"],
                        institution_id=iid,
                        account_name=item["account_name"],
                        title=item["title"],
                        publish_date=item["publish_date"],
                        published_at=item["publish_time"] or None,
                        source_url=_extract_source_url({}, item["raw_item"]),
                    )
                    no_access_count += 1
                    continue
                for rem in unread[idx:]:
                    deferred_by_account.setdefault(rem["institution_id"], []).append(rem)
                break
            if err_code in ("E_MCP_UNREACHABLE", "E_AUTH_REQUIRED", "E_MODULE_PAGE_REQUIRED"):
                disconnected = True
                disconnect_error_code = err_code
                alerts.append(
                    _emit_alphaengine_unavailable_alert(
                        store,
                        mode_label="公众号同步",
                        auth_status=_unavail_status_for_code(err_code),
                        err_code=err_code,
                        today=today_str,
                        alert_sender=alert_sender,
                    )
                )
                for rem in unread[idx:]:
                    deferred_by_account.setdefault(rem["institution_id"], []).append(rem)
                break
            store.clear_doc_no_access(item["doc_id"])
            account_errors.setdefault(iid, []).append({"doc_id": item["doc_id"], "error": err_code})
            deferred_by_account.setdefault(iid, []).append(item)
            continue

        store.clear_doc_no_access(item["doc_id"])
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
            image_urls=raw_record.get("image_urls"),
            image_enqueuer=image_enqueuer,
        )
        if cap["reused"]:
            body_deduped += 1
        else:
            captured_new += 1
            if cap.get("no_body"):
                no_body_count += 1
        pub = item["publish_time"]
        if pub and (iid not in max_read_pub_at or pub > max_read_pub_at[iid]):
            max_read_pub_at[iid] = pub

    # 5. Update per-account failure_dates (adjacent Shanghai calendar days >= 2 alerts)
    quota_hit = search_quota_hit or read_quota_hit
    failing_alert_items: list[str] = []
    if not (quota_hit and not listed):
        for iid, acc in id_to_account.items():
            name = str(acc["name"])
            errs = account_errors.get(iid) or []
            deferred = deferred_by_account.get(iid) or []
            if errs:
                err_code = classify_error_code(errs[0].get("error"))
                fails = store.record_account_failure(
                    iid,
                    name,
                    err_code,
                    failure_date=today_str,
                )
                if fails >= 2:
                    failing_alert_items.append(f"{name}({fails}天:{err_code})")
            elif disconnected or deferred or quota_hit or not list_exhausted:
                store.update_sync_state(
                    iid,
                    name,
                    last_seen_publish_at=max_read_pub_at.get(iid),
                    reset_failures=False,
                )
            else:
                store.update_sync_state(
                    iid,
                    name,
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

    # 6. Stage 2: embed pending docs (always runs even if quota_hit or disconnected)
    embed_res = store.index_pending(embed=embed_fn)

    # 7. Retry pending image enqueues + drain images (worker charges daily discovery ledger under lock)
    image_enqueue_res: dict[str, Any] = {"enqueued": 0, "failed": 0, "remaining_pending": 0}
    image_drain_res: dict[str, Any] | None = None
    if not disconnected:
        remaining_image_daily = max(0, DEFAULT_MAX_DAILY_IMAGE_DISCOVERS - store.get_daily_usage(today_str)["image_discover"])
        image_enqueue_res, image_drain_res, _ = _enqueue_and_drain_images(
            store,
            enqueue_images=enqueue_images,
            drain_images=drain_images,
            read_quota_hit=read_quota_hit,
            remaining_quota=remaining_image_daily,
            usage_date=today_str,
            image_enqueuer=image_enqueuer,
            image_drainer=image_drainer,
        )
        img_unavail_err = _extract_image_drain_unavailable_error(image_drain_res)
        if img_unavail_err:
            disconnected = True
            disconnect_error_code = img_unavail_err
            alerts.append(
                _emit_alphaengine_unavailable_alert(
                    store,
                    mode_label="公众号同步",
                    auth_status=_unavail_status_for_code(img_unavail_err),
                    err_code=img_unavail_err,
                    today=today_str,
                    alert_sender=alert_sender,
                )
            )

    deferred_total = sum(len(v) for v in deferred_by_account.values())
    final_usage = store.get_daily_usage(today_str)
    summary: dict[str, Any] = {
        "ok": (not disconnected) and (not account_errors) and bool(embed_res.get("ok", True)),
        "mode": "sync",
        "status": "alphaengine_unavailable" if disconnected else "ok",
        "window": [batch_date_from, today_str],
        "pages_fetched": pages_fetched,
        "list_exhausted": list_exhausted,
        "found": len(listed),
        "unattributed_count": unattributed_count,
        "already_known": already_known,
        "reads_used": total_reads,
        "reads_by_account": per_account_reads,
        "daily_reads_total": final_usage["total"],
        "captured_new": captured_new,
        "no_body_count": no_body_count,
        "no_access_count": no_access_count,
        "body_deduped": body_deduped,
        "deferred_count": deferred_total,
        "quota_hit": quota_hit,
        "account_errors": account_errors,
        "resolution": res_info,
        "alerts": alerts,
        "embedding": embed_res,
        "image_enqueue": image_enqueue_res,
        "image_drain": image_drain_res,
    }
    if disconnect_error_code:
        summary["error"] = disconnect_error_code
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


def _remaining_backfill_image_discovers(store: Store, usage_date: str) -> int:
    backfill_discover_cap = min(
        DEFAULT_MAX_DAILY_IMAGE_DISCOVERS,
        DEFAULT_BACKFILL_MAX_DAILY_IMAGE_DISCOVERS,
    )
    return max(0, backfill_discover_cap - store.get_daily_usage(usage_date)["image_discover"])


def _pending_month_slices(
    slices: list[tuple[str, str, str]],
    known_ids: list[str],
    completed_months: dict[str, list[str]],
) -> list[tuple[str, str, str, list[str]]]:
    pending: list[tuple[str, str, str, list[str]]] = []
    for month_key, win_from, win_to in slices:
        done_set = set(completed_months.get(month_key, []))
        missing = [iid for iid in known_ids if iid not in done_set]
        if missing:
            pending.append((month_key, win_from, win_to, missing))
    return pending


def run_backfill(
    *,
    store: Store,
    accounts_path: Path | str | None = None,
    since: str | None = None,
    today: str | None = None,
    max_reads: int | None = None,
    reset: bool = False,
    max_pages: int = 200,
    mcp_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    embed_fn: Callable[[list[str]], list[list[float]]] | None = None,
    alert_sender: Callable[[dict[str, Any]], bool] | None = None,
    enqueue_images: bool = True,
    image_enqueuer: Callable[..., dict[str, Any] | None] | None = None,
    drain_images: bool = False,
    image_drainer: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resumable nightly backfill sliced by calendar month (max 6 months, max 100 reads/run incl. images)."""
    mcp = mcp_fn if mcp_fn is not None else mcp_call
    today_str = shanghai_today(today)
    cfg_path, cfg = load_accounts_config(accounts_path)
    store.ensure_schema()

    with store.acquire_sync_lock(blocking=False) as locked:
        if not locked:
            return {
                "ok": True,
                "mode": "backfill",
                "status": "locked",
                "reason": "sync_or_backfill_running",
            }
        return _run_backfill_locked(
            store=store,
            cfg_path=cfg_path,
            cfg=cfg,
            since=since,
            today_str=today_str,
            max_reads=max_reads,
            reset=reset,
            max_pages=max_pages,
            mcp=mcp,
            embed_fn=embed_fn,
            alert_sender=alert_sender,
            enqueue_images=enqueue_images,
            image_enqueuer=image_enqueuer,
            drain_images=drain_images,
            image_drainer=image_drainer,
        )


def _run_backfill_locked(
    *,
    store: Store,
    cfg_path: Path,
    cfg: dict[str, Any],
    since: str | None,
    today_str: str,
    max_reads: int | None,
    reset: bool,
    max_pages: int,
    mcp: Callable[[str, dict[str, Any]], dict[str, Any]],
    embed_fn: Callable[[list[str]], list[list[float]]] | None,
    alert_sender: Callable[[dict[str, Any]], bool] | None,
    enqueue_images: bool,
    image_enqueuer: Callable[..., dict[str, Any] | None] | None,
    drain_images: bool,
    image_drainer: Callable[..., dict[str, Any]] | None,
) -> dict[str, Any]:
    backfill_months = int(cfg.get("backfill_months") or DEFAULT_BACKFILL_MONTHS)
    raw_limit = (
        int(max_reads)
        if max_reads is not None
        else int(cfg.get("backfill_max_reads_per_run") or DEFAULT_BACKFILL_MAX_READS)
    )
    read_limit = min(DEFAULT_BACKFILL_MAX_READS, max(1, raw_limit))

    min_since = subtract_months(today_str, backfill_months)
    if since:
        datetime.strptime(since, "%Y-%m-%d")
        effective_since = max(since, min_since)
    else:
        effective_since = min_since

    month_slices = slice_months(effective_since, today_str)
    state = {} if reset else _load_backfill_state(store)
    raw_completed = state.get("completed_months") if not reset and isinstance(state.get("completed_months"), dict) else {}
    completed_months: dict[str, list[str]] = {
        str(month_key): sorted({str(iid).strip() for iid in iids if str(iid or "").strip()})
        for month_key, iids in raw_completed.items()
        if isinstance(iids, list)
    }

    known_accounts = [
        acc
        for acc in cfg.get("accounts", [])
        if acc.get("enabled", True) and str(acc.get("institution_id") or "").strip()
    ]
    id_to_account = {str(acc["institution_id"]).strip(): acc for acc in known_accounts}
    pending_slices = _pending_month_slices(month_slices, list(id_to_account.keys()), completed_months)

    # Auto-stop once every known enabled account has completed every month slice.
    if id_to_account and not pending_slices:
        embed_res = store.index_pending(embed=embed_fn)
        remaining_image_daily = _remaining_backfill_image_discovers(store, today_str)
        image_enqueue_res, image_drain_res, img_reads = _enqueue_and_drain_images(
            store,
            enqueue_images=enqueue_images,
            drain_images=drain_images,
            read_quota_hit=False,
            remaining_quota=remaining_image_daily,
            usage_date=today_str,
            image_enqueuer=image_enqueuer,
            image_drainer=image_drainer,
        )
        img_alerts: list[dict[str, Any]] = []
        img_unavail_err = _extract_image_drain_unavailable_error(image_drain_res)
        if img_unavail_err:
            img_alerts.append(
                _emit_alphaengine_unavailable_alert(
                    store,
                    mode_label="公众号补库",
                    auth_status=_unavail_status_for_code(img_unavail_err),
                    err_code=img_unavail_err,
                    today=today_str,
                    alert_sender=alert_sender,
                )
            )
            return {
                "ok": False,
                "mode": "backfill",
                "status": "alphaengine_unavailable",
                "error": img_unavail_err,
                "since": effective_since,
                "read_limit": read_limit,
                "reads_used": img_reads,
                "text_reads_used": 0,
                "image_reads_used": img_reads,
                "captured_new": 0,
                "alerts": img_alerts,
                "backfill_state": state,
                "embedding": embed_res,
                "image_enqueue": image_enqueue_res,
                "image_drain": image_drain_res,
            }
        return {
            "ok": bool(embed_res.get("ok", True)),
            "mode": "backfill",
            "status": "already_completed",
            "since": effective_since,
            "read_limit": read_limit,
            "reads_used": img_reads,
            "text_reads_used": 0,
            "image_reads_used": img_reads,
            "captured_new": 0,
            "backfill_state": state,
            "embedding": embed_res,
            "image_enqueue": image_enqueue_res,
            "image_drain": image_drain_res,
        }

    alerts: list[dict[str, Any]] = []
    ready, auth_status, auth_err = check_auth_ready(mcp)
    if not ready:
        alerts.append(
            _emit_alphaengine_unavailable_alert(
                store,
                mode_label="公众号补库",
                auth_status=auth_status,
                err_code=auth_err,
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

    try:
        res_info = resolve_missing_accounts(cfg, cfg_path, mcp)
    except AlphaEngineError as exc:
        err_code = classify_error_code(exc)
        unavail_status = (
            "no_module_page"
            if err_code == "E_MODULE_PAGE_REQUIRED"
            else ("unreachable" if err_code == "E_MCP_UNREACHABLE" else "auth_error")
        )
        alerts.append(
            _emit_alphaengine_unavailable_alert(
                store,
                mode_label="公众号补库",
                auth_status=unavail_status,
                err_code=err_code,
                today=today_str,
                alert_sender=alert_sender,
            )
        )
        embed_res = store.index_pending(embed=embed_fn)
        return {
            "ok": False,
            "mode": "backfill",
            "status": "alphaengine_unavailable",
            "error": err_code,
            "alerts": alerts,
            "embedding": embed_res,
        }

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
    pending_slices = _pending_month_slices(month_slices, list(id_to_account.keys()), completed_months)

    existing_ids = store.existing_ae_doc_ids()
    search_quota_hit = bool(res_info["quota_hit"])
    read_quota_hit = False
    reads_used = 0
    text_reads_used = 0
    image_reads_used = 0
    captured_new = 0
    body_deduped = 0
    no_body_count = 0
    no_access_count = 0
    pages_fetched = 0
    found_total = 0
    unattributed_count = 0
    all_lists_exhausted = True
    failures: list[dict[str, str]] = []
    disconnected = False
    disconnect_error_code: str | None = None
    no_access_paused = False
    months_processed: list[str] = []

    for month_key, win_from, win_to, missing_ids in pending_slices:
        if search_quota_hit or read_quota_hit or disconnected or no_access_paused or reads_used >= read_limit:
            break
        month_id_to_account = {iid: id_to_account[iid] for iid in missing_ids}
        try:
            list_res = list_batched_articles(
                mcp,
                id_to_account=month_id_to_account,
                date_from=win_from,
                date_to=win_to,
                max_pages=max_pages,
            )
        except AlphaEngineError as exc:
            err_code = classify_error_code(exc)
            if err_code == "E_QUOTA_EXCEEDED":
                search_quota_hit = True
                break
            if err_code in ("E_MCP_UNREACHABLE", "E_AUTH_REQUIRED", "E_MODULE_PAGE_REQUIRED"):
                disconnected = True
                disconnect_error_code = err_code
                alerts.append(
                    _emit_alphaengine_unavailable_alert(
                        store,
                        mode_label="公众号补库",
                        auth_status=_unavail_status_for_code(err_code),
                        err_code=err_code,
                        today=today_str,
                        alert_sender=alert_sender,
                    )
                )
                break
            failures.append({"month": month_key, "error": err_code})
            continue

        month_items = list_res["items"]
        pages_fetched += list_res["pages_fetched"]
        found_total += len(month_items)
        month_exhausted = bool(list_res["exhausted"])
        month_unattributed = int(list_res.get("unattributed_count", 0))
        unattributed_count += month_unattributed
        if month_unattributed > 0:
            logger.warning(
                "wechat-mp backfill month %s has %d unattributed search results; keeping month incomplete",
                month_key,
                month_unattributed,
            )
        if not month_exhausted:
            all_lists_exhausted = False

        unread = [item for item in month_items if item["doc_id"] not in existing_ids]
        unread.sort(key=lambda x: (x["publish_date"], x["publish_time"], x["doc_id"]))

        month_had_failure = False
        month_had_unprocessed = False
        for item in unread:
            if read_quota_hit or disconnected or no_access_paused or reads_used >= read_limit:
                month_had_unprocessed = True
                break

            # Deduct quota BEFORE actually fetching full text from upstream.
            reads_used += 1
            text_reads_used += 1
            iid = item["institution_id"]

            try:
                text, meta, raw_record = fetch_full_document(mcp, item["doc_id"])
            except AlphaEngineError as exc:
                err_code = classify_error_code(exc)
                if err_code == "E_QUOTA_EXCEEDED":
                    read_quota_hit = True
                    month_had_unprocessed = True
                    break
                if err_code == "E_NO_ACCESS":
                    strikes = store.record_doc_no_access(item["doc_id"])
                    if strikes >= 2:
                        store.mark_no_access(
                            ae_doc_id=item["doc_id"],
                            institution_id=iid,
                            account_name=item["account_name"],
                            title=item["title"],
                            publish_date=item["publish_date"],
                            published_at=item["publish_time"] or None,
                            source_url=_extract_source_url({}, item["raw_item"]),
                        )
                        existing_ids.add(item["doc_id"])
                        no_access_count += 1
                        continue
                    month_had_unprocessed = True
                    no_access_paused = True
                    break
                if err_code in ("E_MCP_UNREACHABLE", "E_AUTH_REQUIRED", "E_MODULE_PAGE_REQUIRED"):
                    disconnected = True
                    disconnect_error_code = err_code
                    alerts.append(
                        _emit_alphaengine_unavailable_alert(
                            store,
                            mode_label="公众号补库",
                            auth_status=_unavail_status_for_code(err_code),
                            err_code=err_code,
                            today=today_str,
                            alert_sender=alert_sender,
                        )
                    )
                    month_had_unprocessed = True
                    break
                store.clear_doc_no_access(item["doc_id"])
                failures.append({"doc_id": item["doc_id"], "account": item["account_name"], "error": err_code})
                month_had_failure = True
                continue

            store.clear_doc_no_access(item["doc_id"])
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
                image_urls=raw_record.get("image_urls"),
                image_enqueuer=image_enqueuer,
            )
            existing_ids.add(item["doc_id"])
            if cap["reused"]:
                body_deduped += 1
            else:
                captured_new += 1
                if cap.get("no_body"):
                    no_body_count += 1

        month_done = (
            month_exhausted
            and month_unattributed == 0
            and not (search_quota_hit or read_quota_hit)
            and not disconnected
            and not month_had_failure
            and not month_had_unprocessed
        )
        if month_done:
            prev_done = set(completed_months.get(month_key, []))
            completed_months[month_key] = sorted(prev_done | set(missing_ids))
        months_processed.append(month_key)

    all_completed = bool(id_to_account) and not _pending_month_slices(
        month_slices, list(id_to_account.keys()), completed_months
    )
    overall_status = "completed" if all_completed else "in_progress"
    ts = now_iso()
    prev_total_reads = int(state.get("total_reads", 0) if not reset else 0)
    prev_total_captured = int(state.get("total_captured", 0) if not reset else 0)
    prev_runs = int(state.get("runs", 0) if not reset else 0)

    def _build_state(total_run_reads: int) -> dict[str, Any]:
        return {
            "version": 3,
            "since": effective_since,
            "status": overall_status,
            "completed_months": completed_months,
            "total_reads": prev_total_reads + total_run_reads,
            "total_captured": prev_total_captured + captured_new,
            "runs": prev_runs + 1,
            "completed_at": ts if all_completed else None,
            "updated_at": ts,
        }

    new_state = _build_state(reads_used)
    atomic_write_json(_backfill_state_path(store), new_state)

    embed_res = store.index_pending(embed=embed_fn)

    quota_hit = search_quota_hit or read_quota_hit
    image_enqueue_res: dict[str, Any] = {"enqueued": 0, "failed": 0, "remaining_pending": 0}
    image_drain_res: dict[str, Any] | None = None
    if not disconnected:
        remaining_image_daily = _remaining_backfill_image_discovers(store, today_str)
        image_enqueue_res, image_drain_res, recorded_img = _enqueue_and_drain_images(
            store,
            enqueue_images=enqueue_images,
            drain_images=drain_images,
            read_quota_hit=read_quota_hit,
            remaining_quota=remaining_image_daily,
            usage_date=today_str,
            image_enqueuer=image_enqueuer,
            image_drainer=image_drainer,
        )
        if recorded_img > 0:
            reads_used += recorded_img
            image_reads_used += recorded_img
            new_state = _build_state(reads_used)
            atomic_write_json(_backfill_state_path(store), new_state)
        img_unavail_err = _extract_image_drain_unavailable_error(image_drain_res)
        if img_unavail_err:
            disconnected = True
            disconnect_error_code = img_unavail_err
            alerts.append(
                _emit_alphaengine_unavailable_alert(
                    store,
                    mode_label="公众号补库",
                    auth_status=_unavail_status_for_code(img_unavail_err),
                    err_code=img_unavail_err,
                    today=today_str,
                    alert_sender=alert_sender,
                )
            )

    out: dict[str, Any] = {
        "ok": (not disconnected) and (not failures) and bool(embed_res.get("ok", True)),
        "mode": "backfill",
        "status": "alphaengine_unavailable" if disconnected else overall_status,
        "since": effective_since,
        "window": [effective_since, today_str],
        "months_processed": months_processed,
        "read_limit": read_limit,
        "pages_fetched": pages_fetched,
        "list_exhausted": all_lists_exhausted,
        "found": found_total,
        "unattributed_count": unattributed_count,
        "reads_used": reads_used,
        "text_reads_used": text_reads_used,
        "image_reads_used": image_reads_used,
        "captured_new": captured_new,
        "no_body_count": no_body_count,
        "no_access_count": no_access_count,
        "body_deduped": body_deduped,
        "quota_hit": quota_hit,
        "failures": failures,
        "resolution": res_info,
        "alerts": alerts,
        "backfill_state": new_state,
        "embedding": embed_res,
        "image_enqueue": image_enqueue_res,
        "image_drain": image_drain_res,
    }
    if disconnect_error_code:
        out["error"] = disconnect_error_code
    return out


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
