#!/usr/bin/env python3
"""Read-only research data directory and CLI/local-MCP dispatcher.

No LLM, daemon, credentials store, implicit fan-out, or provider substitution.
"""
import argparse
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
import http.client
import urllib.request
import urllib.error
from datetime import date, datetime, timezone
from pathlib import Path

_DEFAULT_CODE_ROOT = Path(__file__).resolve().parent.parent
_LEGACY_SHARED_MOD = None


def _get_legacy_shared():
    global _LEGACY_SHARED_MOD
    if _LEGACY_SHARED_MOD is not None:
        return _LEGACY_SHARED_MOD
    candidates = [
        _DEFAULT_CODE_ROOT,
        Path(os.environ["DALTON_RESEARCH_CODE"]).expanduser().resolve()
        if os.environ.get("DALTON_RESEARCH_CODE", "").strip()
        else None,
        Path.cwd() / "scripts" / "dalton" / "research_runtime",
    ]
    for cand in candidates:
        if cand is not None and (cand / "legacy_shared.py").is_file():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            break
    try:
        from scripts.dalton.research_runtime import legacy_shared as mod
    except ImportError:
        import legacy_shared as mod  # type: ignore[no-redef]
    _LEGACY_SHARED_MOD = mod
    return mod


def _resolve_research_roots(default_code_root: Path = _DEFAULT_CODE_ROOT) -> tuple[Path, Path]:
    raw_code = os.environ.get("DALTON_RESEARCH_CODE", "").strip()
    raw_home = os.environ.get("DALTON_RESEARCH_HOME", "").strip()
    code_root = Path(raw_code).expanduser().resolve() if raw_code else default_code_root.resolve()
    home_root = (
        Path(raw_home).expanduser().resolve()
        if raw_home
        else (Path.home() / "Library" / "Application Support" / "Everflow" / "research")
    )
    return code_root, home_root


ROOT, HOME_ROOT = _resolve_research_roots()
REGISTRY = ROOT / "config/data_sources.json"
NATIVE_SOURCES = {
    "alphaengine": "http://127.0.0.1:8950/mcp",
    "guidepoint": os.environ.get("DALTON_GUIDEPOINT_MCP_URL", "").strip() or "http://127.0.0.1:8943/mcp",
}


def _read_bridge_env_fallback(key: str) -> str:
    env_file = Path(
        os.environ.get("DALTON_BRIDGE_ENV_FILE", "").strip()
        or (Path.home() / ".config" / "dalton" / "researchdata-bridge.env")
    ).expanduser()
    if not env_file.is_file():
        return ""
    try:
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export ") :].strip()
            k, v = line.split("=", 1)
            if k.strip() == key:
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                    v = v[1:-1]
                return v
    except OSError:
        return ""
    return ""


def _resolve_guidepoint_mcp_url() -> str:
    return (
        os.environ.get("DALTON_GUIDEPOINT_MCP_URL", "").strip()
        or _read_bridge_env_fallback("DALTON_GUIDEPOINT_MCP_URL")
        or NATIVE_SOURCES["guidepoint"]
    )


def _resolve_research_host_token() -> str:
    return (
        os.environ.get("DALTON_RESEARCH_HOST_TOKEN", "").strip()
        or _read_bridge_env_fallback("DALTON_RESEARCH_HOST_TOKEN")
    )


def _is_bridge_internal_call() -> bool:
    return os.environ.get("DALTON_BRIDGE_INTERNAL_CALL", "").strip() == "1"


def _is_ops_controlled_probe() -> bool:
    return os.environ.get("DALTON_OPS_CONTROLLED_PROBE", "").strip() == "1"


def _is_host_direct_paused() -> bool:
    """Return True when external host-direct Guidepoint calls are paused for maintenance (§6.4b (1) #2)."""
    if _is_bridge_internal_call() or _is_ops_controlled_probe():
        return False
    env_flag = (
        os.environ.get("DALTON_HOST_DIRECT_PAUSED", "").strip()
        or _read_bridge_env_fallback("DALTON_HOST_DIRECT_PAUSED").strip()
    )
    if env_flag.lower() in ("1", "true", "yes", "on"):
        return True
    gate_override = os.environ.get("DALTON_MAINTENANCE_ADMISSION_FILE", "").strip()
    if gate_override:
        gate_path = Path(gate_override).expanduser()
    else:
        gate_path = Path(__file__).resolve().parents[4] / "var" / "dalton" / "maintenance-admission.json"
    if gate_path.exists():
        try:
            data = json.loads(gate_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return True
            if bool(data.get("pause_host_direct", False)):
                return True
        except (OSError, ValueError):
            return True
    return False


def _effective_timeout_s(requested_timeout: float) -> float:
    """Compute remaining timeout bounded by shared `DALTON_REQUEST_DEADLINE_EPOCH_MS` if present."""
    eff = max(0.1, float(requested_timeout))
    raw_ms = os.environ.get("DALTON_REQUEST_DEADLINE_EPOCH_MS", "").strip()
    if raw_ms:
        try:
            rem = (int(raw_ms) / 1000.0) - time.time()
            eff = min(eff, max(0.1, rem))
        except ValueError:
            pass
    return max(0.1, eff)
LIBRARY_SOURCES = {"company-wiki", "sales-notes", "tmtb", "funda-ai", "all"}
CN_HK_SINGLE_DAY_DEFAULT_MAX_PAGES = 5
CN_HK_MAX_PAGES_LIMIT = 20
CN_HK_MAX_START_PAGE = 200
CN_HK_MAX_DEADLINE_S = 600.0
# AlphaEngine 业绩会 ASR 稿类型；roic.ai 自 2026-08 整站 403，已停用。
TRANSCRIPT_TYPE_ID = "IND_SECOND_5FA442AE"
CALL_TITLE = re.compile(r"(?:\b[1-4]Q|\bQ[1-4])\s*'?(?:FY)?\s*\d{2,4}|\bFY\s?'?\d{2,4}|\bearnings\b|业绩.{0,6}会|电话会|说明会", re.I)
CALLBACK_TITLE = re.compile(r"call\s?back|回访|闭门会", re.I)


def _resolve_route_skill_path(route):
    skill = route.get("skill")
    if not skill:
        return None
    p = Path(skill).expanduser()
    return p if p.is_absolute() else (ROOT / p)


def catalog(include_hidden=False):
    registry=json.loads(REGISTRY.read_text())
    if not include_hidden:
        registry['routes']=[r for r in registry['routes'] if not r.get('hidden',False)]
    return registry


def require(args, *names):
    for name in names:
        if not getattr(args, name, None):
            raise ValueError(f"需要 --{name.replace('_', '-')}")


def latest_today():
    """Today in the latest timezone the sources date by.

    AlphaEngine and the internal library stamp Beijing dates, which run a day
    ahead of this machine's for part of every day; a date that is already today
    there is not in the future.
    """
    from zoneinfo import ZoneInfo

    return max(date.today(), datetime.now(ZoneInfo("Asia/Shanghai")).date())


def date_arg(value):
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value or parsed > latest_today():
        raise argparse.ArgumentTypeError("日期须为 YYYY-MM-DD，且不能晚于今天")
    return value


def build_command(route, args):
    rid = route["id"]
    if getattr(args, "params_json", None) and rid not in set(NATIVE_SOURCES) | LIBRARY_SOURCES | {"sales-mail", "sec", "estimates", "cn-hk"}:
        raise ValueError("--params-json 仅用于研究来源的只读参数")
    accepted = {
        "sec": {"ticker", "query", "concept", "item", "document", "as_of", "form"},
        "fred": {"series", "start", "end", "vintage"},
        "treasury": {"dataset", "start", "end"},
        "cn-hk": {"ticker", "query", "start", "end"},
        "sales-mail": {"query", "start", "end", "document"},
        "transcript": {"ticker", "query", "start", "end"},
        "estimates": {"ticker"},
        "alphaengine": {"query", "start", "end"},
        "guidepoint": {"query", "start", "end"},
    }
    accepted.update({rid: {"query", "start", "end", "document"} for rid in LIBRARY_SOURCES})
    if rid in accepted:
        for key in ("ticker", "query", "series", "concept", "item", "document", "form", "dataset", "start", "end", "as_of", "vintage"):
            if getattr(args, key, None) and key not in accepted[rid]:
                raise ValueError(f"{rid} 不支持 --{key.replace('_', '-')}；参数不会被静默忽略")
    operation = args.operation or (route["operations"][0] if route["operations"] else None)
    if operation and operation not in route["operations"]:
        raise ValueError(f"{rid} 不支持 {operation}；可用：{route['operations']}")
    if args.as_of and rid != "sec":
        raise ValueError("--as-of 只支持 SEC；FRED 用 --vintage，其他源未声明历史可见版本")
    if args.vintage and rid != "fred":
        raise ValueError("--vintage 只支持 FRED/ALFRED")
    if rid in LIBRARY_SOURCES or rid == "sales-mail":
        from research_library import _enabled_library_sources, validate_request
        params = json.loads(args.params_json or "{}")
        if not isinstance(params, dict):
            raise ValueError("params-json 须为对象")
        allowed_sources = getattr(args, "allowed_sources", None)
        if allowed_sources is None and os.environ.get("DALTON_ENABLED_LIBRARY_SOURCES") is None:
            # Host-direct invocation: resolve deployment allowlist once (source names only,
            # without loading shared .env into process/child env) and pass only names.
            enabled_sources = _enabled_library_sources(None)
            allowed_sources = ",".join(enabled_sources)
        else:
            enabled_sources = _enabled_library_sources(allowed_sources)
        target = "all" if rid == "sales-mail" else rid
        if rid == "sales-mail":
            sm_valid = ("sales-notes", "tmtb")
            if "sources" in params:
                raw_sm = params["sources"]
                if (
                    not isinstance(raw_sm, list)
                    or not raw_sm
                    or any(not isinstance(s, str) or s.strip() not in sm_valid for s in raw_sm)
                ):
                    raise ValueError("sales-mail 的 sources 仅支持 sales-notes、tmtb")
                eff_sources = list(dict.fromkeys(s.strip() for s in raw_sm))
                params = {**params, "sources": eff_sources}
            elif operation in ("search", "list"):
                eff_sources = [s for s in sm_valid if s in enabled_sources] or list(sm_valid)
                params = {**params, "sources": eff_sources}
            elif operation == "read":
                doc_str = str(args.document or "").strip()
                prefix = doc_str.split(":", 1)[0].lower() if ":" in doc_str else ""
                if prefix == "tmtb":
                    eff_sources = ["tmtb"]
                elif prefix in ("mail", "digest"):
                    eff_sources = ["sales-notes"]
                elif prefix == "image":
                    eff_sources = [s for s in sm_valid if s in enabled_sources] or list(sm_valid)
                else:
                    eff_sources = list(sm_valid)
                params = {**params, "sources": eff_sources}
            if operation in ("search", "list"):
                eff_sources = params["sources"]
                default_layer = "all" if "sales-notes" in eff_sources else "raw"
                params = {"layer": default_layer, "media": "text", **params}
        validate_request(target, operation, args.query, args.document, params, allowed_sources=allowed_sources)
        if operation == "read" and (args.start or args.end):
            raise ValueError("read 不接受日期筛选")
        cmd = ["bash", str(ROOT / "scripts/research_library.sh"), target,
               "--operation=" + operation, "--limit=" + str(args.limit),
               "--params-json=" + json.dumps(params, ensure_ascii=False)]
        if allowed_sources is not None:
            cmd.append("--allowed-sources=" + str(allowed_sources))
        for field in ("query", "document", "start", "end"):
            if getattr(args, field, None):
                cmd.append("--" + field + "=" + getattr(args, field))
        return cmd
    fin = ["bash", str(ROOT / "skills/findata-analyst/run.sh"), "--json"]
    if rid == "sec":
        require(args, "ticker")
        for field, operations in {"query": {"smart-facts", "search-concepts", "search-text"},
                                  "concept": {"facts"}, "item": {"read-item"}, "document": {"attachments"}}.items():
            if getattr(args, field, None) and operation not in operations:
                raise ValueError(f"SEC {operation} 不接受 {field}；参数不会被静默忽略")
        extra = json.loads(args.params_json or "{}")
        flags = {
            "attachments": {"accession": "--accession", "document_type": "--document-type", "max_chars": "--max-chars"},
            "financials": {"statement": "--statement"},
            "read-item": {"max_chars": "--max_chars"},
            "search-text": {"window": "--window", "max_matches": "--max_matches"},
        }.get(operation, {})
        if not isinstance(extra, dict) or set(extra) - set(flags):
            raise ValueError(f"SEC {operation} params 仅支持 {list(flags)}")
        for key, value in extra.items():
            if key in ("max_chars", "window", "max_matches"):
                if type(value) is not int or not 1 <= value <= (100 if key == "max_matches" else 500000):
                    raise ValueError(f"{key} 须为范围内的正整数")
            elif not isinstance(value, str) or not value.strip():
                raise ValueError(f"{key} 须为非空字符串")
        if "accession" in extra and not re.fullmatch(r"\d{10}-\d{2}-\d{6}", extra["accession"]):
            raise ValueError("accession 须为 SEC 完整编号 XXXXXXXXXX-XX-XXXXXX")
        if extra.get("statement", "all") not in ("all", "income", "balance", "cash"):
            raise ValueError("statement 须为 all|income|balance|cash")
        if args.document and extra.get("document_type"):
            raise ValueError("document 与 document_type 不能同时使用")
        cmd = fin + [operation, "--ticker", args.ticker]
        if operation not in ("eight-k", "insider", "search-concepts"):
            cmd += ["--form", args.form or "10-Q"]
        if operation not in ("read-item", "attachments", "search-concepts"):
            cmd += ["--limit", str(args.limit)]
        if operation in ("smart-facts", "search-concepts", "search-text"):
            require(args, "query"); cmd += ["--keyword", args.query]
        if operation == "facts":
            require(args, "concept"); cmd += ["--concept", args.concept]
        if operation == "read-item":
            require(args, "item"); cmd += ["--item", args.item]
        if operation == "attachments" and args.document:
            cmd += ["--document", args.document]
        if args.as_of:
            cmd += ["--as-of", args.as_of]
        for key, value in extra.items():
            cmd.append(flags[key] + "=" + str(value))
        return cmd
    if rid == "fred":
        require(args, "series", "start", "end")
        return fin + ["macro", "--series", args.series, "--start", args.start, "--end", args.end] + (["--vintage", args.vintage] if args.vintage else [])
    if rid == "treasury":
        require(args, "dataset", "start", "end")
        return fin + ["treasury", "--dataset", args.dataset, "--start", args.start, "--end", args.end]
    if rid == "cn-hk":
        extra = json.loads(args.params_json or "{}")
        if not isinstance(extra, dict):
            raise ValueError("params-json 须为对象")
        cmd = ["bash", str(ROOT / "skills/cn-hk-findata/run.sh"), "--json"]
        if operation == "filings":
            require(args, "ticker", "start", "end")
            if args.query:
                raise ValueError("cn-hk filings 不接受 query；使用 ticker/start/end")
            allowed_filings_params = {"max_pages", "start_page", "deadline_at", "deadline_s"}
            if set(extra) - allowed_filings_params:
                raise ValueError("cn-hk filings params 仅支持 ['max_pages', 'start_page', 'deadline_at', 'deadline_s']")
            for key, max_val in (("max_pages", CN_HK_MAX_PAGES_LIMIT), ("start_page", CN_HK_MAX_START_PAGE)):
                if key in extra and extra[key] is not None:
                    val = extra[key]
                    if type(val) is not int or not 1 <= val <= max_val:
                        raise ValueError(f"{key} 须为范围内的正整数")
            deadline_at = extra.get("deadline_at")
            if deadline_at is not None:
                if (
                    isinstance(deadline_at, bool)
                    or not isinstance(deadline_at, (int, float))
                    or not math.isfinite(float(deadline_at))
                    or not 0 < float(deadline_at) < 1e11
                ):
                    raise ValueError("deadline_at 须为有效的 Unix 时间戳（秒）")
            deadline_s = extra.get("deadline_s")
            if deadline_s is not None:
                if (
                    isinstance(deadline_s, bool)
                    or not isinstance(deadline_s, (int, float))
                    or not math.isfinite(float(deadline_s))
                    or not 0 < float(deadline_s) <= CN_HK_MAX_DEADLINE_S
                ):
                    raise ValueError("deadline_s 须为范围内的正数")
            max_pages = extra.get("max_pages")
            if max_pages is None:
                if args.start == args.end:
                    max_pages = CN_HK_SINGLE_DAY_DEFAULT_MAX_PAGES
                else:
                    max_pages = max(1, (int(args.limit) + 29) // 30)
            start_page = extra.get("start_page") or 1
            filings_cmd = cmd + [
                "--ticker", args.ticker,
                "--list-filings",
                "--date-from", args.start,
                "--date-to", args.end,
                "--limit", str(args.limit),
                "--max-pages", str(max_pages),
            ]
            if start_page > 1:
                filings_cmd += ["--start-page", str(start_page)]
            if deadline_at is not None:
                eff_deadline_at = float(deadline_at)
                if getattr(args, "timeout", None):
                    eff_deadline_at = min(eff_deadline_at, time.time() + float(args.timeout))
                filings_cmd += ["--deadline-at", f"{eff_deadline_at:.3f}"]
            elif deadline_s is not None:
                eff_deadline = float(deadline_s)
                if getattr(args, "timeout", None):
                    eff_deadline = min(eff_deadline, float(args.timeout))
                filings_cmd += ["--deadline-s", f"{eff_deadline:g}"]
            return filings_cmd
        if any(v is not None for v in extra.values()):
            raise ValueError(f"cn-hk {operation} params 仅支持 []")
        if operation == "quote":
            require(args, "ticker")
            if args.query or args.start or args.end:
                raise ValueError("cn-hk quote 只接受 ticker；当前报价不接受历史日期")
            if not re.fullmatch(r"\d{5,6}", args.ticker):
                raise ValueError("cn-hk quote 使用5位港股或6位A股代码")
            return cmd + ["--fallback-quote", args.ticker]
        if args.ticker or args.start or args.end:
            raise ValueError("cn-hk ask 的公司和日期请写入 query；结构化 ticker/start/end 用 filings，当前报价用 quote+ticker")
        require(args, "query")
        return cmd + ["--backend", "akshare", "--ask", args.query, "--max-rows", str(args.limit)]
    if rid == "transcript":
        require(args, "ticker")
        return None
    if rid == "estimates":
        require(args, "ticker")
        extra = json.loads(args.params_json or "{}")
        if not isinstance(extra, dict) or set(extra) - {"shares_bn", "tax"}:
            raise ValueError("estimates params 仅支持 shares_bn 和 tax")
        for key, value in extra.items():
            if type(value) not in (int, float) or not math.isfinite(value) or not (value > 0 if key == "shares_bn" else 0 <= value < 1):
                raise ValueError("shares_bn 须为正数，tax 须为 0≤税率<1")
        return ["bash", str(ROOT / "scripts/consensus_estimates.sh"), "--ticker", args.ticker] + [
            "--" + key.replace("_", "-") + "=" + str(value) for key, value in extra.items()]
    return None


def native_request(route, args, execute_request=False):
    """Forward only registered read-only operations to existing loopback MCPs."""
    rid = route["id"]
    operation = args.operation or "search_library"
    params = json.loads(args.params_json or "{}")
    if not isinstance(params, dict):
        raise ValueError("params-json 必须是 JSON 对象")
    if operation not in route["operations"]:
        raise ValueError("未登记的只读操作")
    if operation == "search_library":
        if args.query:
            if "query" in params and params["query"] != args.query:
                raise ValueError("query 与 params-json.query 冲突")
            params["query"] = args.query
        if rid == "alphaengine":
            has_query = bool(str(params.get("query") or "").strip())
            if has_query and params.get("sort", "relevance") != "relevance":
                raise ValueError("主题检索须使用 sort=relevance")
            params.setdefault("sort", "relevance" if has_query else "newest")
            params.setdefault("limit", args.limit)
        else:
            params.setdefault("size", min(args.limit, 30))
            if type(params["size"]) is not int or not 1 <= params["size"] <= 30:
                raise ValueError("Guidepoint search_library 的 size 须为 1–30 的整数（以实时 tools/list 为准）")
            query = params.get("query")
            if not isinstance(query, str) or not query.strip() or len(query) > 1000:
                raise ValueError("Guidepoint search_library 需要 1–1000 字符的 query；keywords 不能替代 query")
            bias = params.get("recency_bias")
            if bias is not None and (type(bias) is not int or not 1 <= bias <= 100):
                raise ValueError("Guidepoint recency_bias 须为 1–100 的整数或 null")
            keywords = params.get("keywords")
            if keywords is not None and (not isinstance(keywords, list) or not 1 <= len(keywords) <= 10
                                         or any(not isinstance(k, str) or not k.strip() for k in keywords)):
                raise ValueError("Guidepoint keywords 须为 1–10 个非空字符串；无筛选时省略或传 null")
        for name, field in (("start", "date_from" if rid == "alphaengine" else "start_date"),
                            ("end", "date_to" if rid == "alphaengine" else "end_date")):
            value = getattr(args, name)
            if value:
                if field in params and params[field] != value:
                    raise ValueError("日期参数冲突")
                params[field] = value
    elif rid == "alphaengine" and operation == "list_recording_tasks":
        for name, field in (("query", "query"), ("start", "date_from"), ("end", "date_to")):
            value = getattr(args, name)
            if value:
                if field in params and params[field] != value:
                    raise ValueError(f"{name} 与 params-json.{field} 冲突")
                params[field] = value
        params.setdefault("limit", args.limit)
    elif any((args.query, args.start, args.end)):
        raise ValueError("非 search_library 操作的参数请通过 params-json 完整传入")
    result = {"operation": operation, "parameters": params}
    if not execute_request:
        return result
    if rid == "guidepoint" and _is_host_direct_paused():
        return {
            "ok": False,
            "status": "maintenance_host_direct_paused",
            "error_code": "maintenance_host_direct_paused",
            "error": "External host-direct Guidepoint calls are paused during maintenance.",
            **result,
        }
    eff_timeout_s = _effective_timeout_s(args.timeout)
    target_url = _resolve_guidepoint_mcp_url() if rid == "guidepoint" else NATIVE_SOURCES[rid]
    req_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "X-Dalton-Request-Timeout-Ms": str(max(100, int(eff_timeout_s * 1000))),
    }
    rpc_params_args = dict(params)
    if rid == "guidepoint":
        rpc_params_args["timeout"] = max(1, int(eff_timeout_s)) if eff_timeout_s >= 1.0 else eff_timeout_s
        host_token = _resolve_research_host_token()
        if host_token:
            req_headers["Authorization"] = f"Bearer {host_token}"
    request = urllib.request.Request(target_url, data=json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": operation, "arguments": rpc_params_args},
    }).encode(), headers=req_headers)
    try:
        # Local services must not be sent through an outbound HTTP proxy.
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=eff_timeout_s) as response:
            raw = response.read().decode()
        message = json.loads(raw) if raw.lstrip().startswith("{") else json.loads(
            [line[5:].strip() for line in raw.splitlines() if line.startswith("data:")][-1])
        if "error" in message:
            return {"ok": False, "status": "error", "error": message["error"], **result}
        payload = message["result"]
        if rid == "alphaengine":
            verdict = _get_legacy_shared().inspect_alphaengine_upstream_result(payload)
            if not verdict["ok"]:
                err_out = {
                    "ok": False,
                    "status": verdict["status"] or "error",
                    "error_code": verdict["error_code"],
                    "error": verdict["error_message"],
                    "data": payload,
                    **result,
                }
                if verdict.get("status_code") is not None:
                    err_out["status_code"] = verdict["status_code"]
                if verdict.get("breaker_reason"):
                    err_out["breaker_reason"] = verdict["breaker_reason"]
                return err_out
            return {"ok": True, "status": "ok", "data": payload, **result}
        ok = not payload.get("isError", False)
        return {"ok": ok, "status": "ok" if ok else "error", "data": payload, **result}
    except urllib.error.HTTPError as exc:
        if rid == "alphaengine":
            raw_err = ""
            try:
                raw_err = exc.read().decode("utf-8", errors="replace")
            except http.client.IncompleteRead as read_exc:
                partial = getattr(read_exc, "partial", b"")
                if isinstance(partial, (bytes, bytearray)) and partial:
                    raw_err = bytes(partial).decode("utf-8", errors="replace")
            except (OSError, http.client.HTTPException):
                pass
            verdict = _get_legacy_shared().inspect_alphaengine_upstream_result(
                None,
                http_status_code=exc.code,
                raw_text=raw_err,
            )
            err_http = {
                "ok": False,
                "status": verdict["status"] or "error",
                "error_code": verdict["error_code"],
                "error": verdict["error_message"],
                "status_code": exc.code,
                **result,
            }
            if verdict.get("breaker_reason"):
                err_http["breaker_reason"] = verdict["breaker_reason"]
            return err_http
        return {"ok": False, "status": "error", "error": type(exc).__name__,
                "hint": "检查原有本地 MCP 服务及登录状态；本入口未切换数据源。", **result}
    except (OSError, ValueError, KeyError, IndexError, http.client.HTTPException) as exc:
        return {"ok": False, "status": "error", "error": type(exc).__name__,
                "hint": "检查原有本地 MCP 服务及登录状态；本入口未切换数据源。", **result}


def _name_variants(name):
    """公司全称 → 去掉法律后缀的名称和核心名（Amazon.com, Inc. → Amazon.com / Amazon）。"""
    return _get_legacy_shared().name_variants(name)


def _ticker_company_name(ticker):
    """ticker → 公司名：先 yfinance（12 秒上限），再 13F 名称表；都没有返回 None。"""
    return _get_legacy_shared().ticker_company_name(ticker, code_root=ROOT)


def _page_error_text(raw):
    """Flatten a JSON error body into plain text so the bridge sees `status_code=429` and decoded Chinese."""
    if isinstance(raw, dict):
        obj = raw
    else:
        try:
            obj = json.loads(raw) if isinstance(raw, str) and raw.strip().startswith("{") else None
        except ValueError:
            obj = None
    if not isinstance(obj, dict):
        return raw
    inner = obj.get("error") if isinstance(obj.get("error"), dict) else {}
    parts = []
    for src in (obj, inner):
        for key in ("status_code", "status", "error_code", "code"):
            val = src.get(key)
            if isinstance(val, (str, int)) and not isinstance(val, bool) and str(val):
                parts.append(f"{key}={val}")
        for key in ("error", "message", "detail"):
            val = src.get(key)
            if isinstance(val, str) and val:
                parts.append(val)
    return " ".join(parts)[:300] or json.dumps(obj, ensure_ascii=False)[:300]


def fetch_transcripts(reg, args, fallback_cmd):
    """只用 AlphaEngine 业绩会稿（roic.ai 已停用）；只返回清单，正文按 doc_id 另行读取。"""
    ae_route = next(r for r in reg["routes"] if r["id"] == "alphaengine")
    # 稿件标题多写公司英文名（GOOGL 的稿叫 Alphabet Q2 2026，腾讯的叫 Tencent Q2 2026），
    # 只按 ticker 或中文名比对标题会漏掉，所以总是补上解析出的公司名（yfinance 优先、13F 兜底，默认检索词沿用 names[-1]）。
    names, search_query = _get_legacy_shared().resolve_transcript_names_and_query(
        args.ticker,
        args.query or "",
        code_root=ROOT,
        company_name_resolver=_ticker_company_name,
    )
    # 不给窗口时默认近 400 天：按相关性排序会把旧季度排在前面（GOOGL 曾只返回 2024 年的稿）。
    end = args.end or latest_today().isoformat()
    start = args.start or date.fromordinal(date.fromisoformat(end).toordinal() - 400).isoformat()
    ae_args = argparse.Namespace(operation="search_library", query=search_query,
                                 start=start, end=end, limit=50, timeout=args.timeout,
                                 params_json=json.dumps({"type_ids": [TRANSCRIPT_TYPE_ID], "include_snippets": False}))
    items, cursors, warnings, page_errors = [], set(), [], []
    pages_succeeded = 0
    cursor = None
    last_page_cursor = None
    for page in range(10):
        primary = native_request(ae_route, ae_args, True)
        if primary.get("ok") and isinstance(primary.get("data"), dict):
            verdict = _get_legacy_shared().inspect_alphaengine_upstream_result(primary["data"])
            if not verdict["ok"]:
                primary = {
                    **primary,
                    "ok": False,
                    "status": verdict["status"] or "error",
                    "error_code": verdict["error_code"],
                    "error": primary.get("error") or verdict["error_message"],
                }
                if verdict.get("status_code") is not None:
                    primary["status_code"] = verdict["status_code"]
                if verdict.get("breaker_reason"):
                    primary["breaker_reason"] = verdict["breaker_reason"]
        if not primary.get("ok"):
            last_page_cursor = None
            page_err = primary.get("error") or "".join(
                c.get("text", "") for c in (primary.get("data") or {}).get("content", [])
            )
            if not page_err and isinstance(primary.get("data"), dict):
                sc_err = primary["data"].get("structuredContent")
                if isinstance(sc_err, dict):
                    page_err = str(
                        sc_err.get("error") or sc_err.get("message") or sc_err.get("status") or ""
                    )[:300]
            # Parse the full body first; truncating before json.loads breaks long escaped errors.
            page_err = _page_error_text(page_err)
            if isinstance(page_err, str):
                page_err = page_err[:300]
            page_errors.append(
                {
                    "page": page + 1,
                    "error": str(page_err or primary.get("status") or "alphaengine_error"),
                }
            )
            if items or pages_succeeded > 0:
                warnings.append("后续检索页失败，当前结果不完整")
            break
        pages_succeeded += 1
        payload = (primary.get("data") or {}).get("structuredContent") or {}
        items.extend(payload.get("results") or [])
        nxt_cursor = payload.get("cursor")
        last_page_cursor = str(nxt_cursor) if isinstance(nxt_cursor, str) and nxt_cursor else None
        if not payload.get("has_more"):
            break
        if not nxt_cursor or nxt_cursor in cursors or page == 9:
            warnings.append("检索尚有后续页；请缩小日期窗口或通过 alphaengine cursor 继续检索")
            break
        cursors.add(nxt_cursor)
        cursor = nxt_cursor
        params = json.loads(ae_args.params_json)
        params["cursor"] = nxt_cursor
        ae_args.params_json = json.dumps(params)
    coverage = _get_legacy_shared().build_transcript_coverage(
        pages_scanned=page + 1,
        pages_succeeded=pages_succeeded,
        records_scanned=len(items),
        last_ok=bool(primary.get("ok")),
        warnings=warnings,
        page_errors=page_errors,
        query=ae_args.query,
        date_from=start,
        date_to=end,
        cursor=cursor,
        last_page_cursor=last_page_cursor,
        type_id=TRANSCRIPT_TYPE_ID,
        limit=50,
        base_continuation=json.loads(ae_args.params_json),
    )
    warnings = list(coverage.get("warnings") or [])
    # 标题须含名称；只看 companies 标签会把错标的他家电话会（如 SEA 标成 Meta）带进来。
    # 名称后紧跟季度/年份/业绩字样算紧匹配；有紧匹配就丢掉宽松匹配（Apple Hospitality REIT、Tencent Music）。
    alt = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    loose = re.compile(r"(?<![A-Za-z])(?:" + alt + r")(?![A-Za-z])", re.I)
    tight = re.compile(r"(?<![A-Za-z])(?:" + alt + r")\s*[-–:,(（]?\s*(?:[1-4]Q|Q[1-4]|FY|H[12]\b|20\d\d|\d{2}年|第|业绩|earnings)", re.I)
    candidates, seen = [], set()
    for item in items:
        title = item.get("title") or ""
        key = (title, (item.get("publish_time") or "")[:10])
        if key in seen or not CALL_TITLE.search(title) or not loose.search(title):
            continue
        seen.add(key)
        candidates.append({"doc_id": item["doc_id"], "title": title, "publish_time": item.get("publish_time"),
                           "kind": "broker_callback" if CALLBACK_TITLE.search(title) else "company_call",
                           "companies": item.get("companies"),
                           "source_attribution": (item.get("source_attribution") or {}).get("markdown"),
                           "_tight": bool(tight.search(title))})
    if any(c["_tight"] for c in candidates):
        candidates = [c for c in candidates if c["_tight"]]
    for c in candidates:
        del c["_tight"]
    candidates.sort(key=lambda x: x.get("publish_time") or "", reverse=True)
    if candidates:
        data_out = {
            "ok": True,
            "source": "alphaengine",
            "type_id": TRANSCRIPT_TYPE_ID,
            "names_matched": names,
            "coverage": coverage,
            "transcripts": candidates[:args.limit],
            "read_with": 'research(route="alphaengine", operation="get_document", params={"doc_id": "<doc_id>"})',
            "note": "ASR 稿，引用时标注转写误差，截掉末尾重复段；broker_callback 是券商回访，不是公司电话会。全文额度有限，只读需要的期次。",
        }
        if page_errors:
            data_out["page_errors"] = page_errors
        out = {"ok": True, "status": "partial" if warnings else "ok", "data": data_out}
        if page_errors:
            out["page_errors"] = page_errors
        return out
    error_text = None if primary.get("ok") else primary.get("error") or "".join(
        c.get("text", "") for c in (primary.get("data") or {}).get("content", []))[:300] or None
    # roic.ai 自 2026-08 整站 403，已停用兜底：AlphaEngine 无结果就如实返回。
    reason = "alphaengine_no_match" if primary.get("ok") else "alphaengine_error"
    data_fail = {
        "ok": False,
        "source": "alphaengine",
        "reason": reason,
        "alphaengine_error": error_text,
        "names_tried": names,
        "coverage": coverage,
    }
    if page_errors:
        data_fail["page_errors"] = page_errors
    out_fail = {
        "ok": False,
        "status": "no_match" if primary.get("ok") else "error",
        "coverage": coverage,
        "data": data_fail,
        "hint": (
            "后续检索页失败，未能扫完全量；请将 coverage.continuation_params 交给 research(route='alphaengine', operation='search_library', ...) 重试续查。"
            if (not primary.get("ok") and pages_succeeded > 0 and coverage.get("continuation_params"))
            else "AlphaEngine 无匹配：query 传公司全称或中文名（可用 | 分隔多个）重试，扩大 start/end，或改查 IR webcast / 8-K Ex-99。"
        ),
    }
    if page_errors:
        out_fail["page_errors"] = page_errors
    return out_fail


def execute(cmd, timeout, *, route_id=None, ticker=""):
    eff_timeout = _effective_timeout_s(timeout)
    internal_call = _is_bridge_internal_call()
    proc = subprocess.Popen(
        cmd,
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=not internal_call,
    )
    try:
        out, err = proc.communicate(timeout=eff_timeout)
    except subprocess.TimeoutExpired:
        if internal_call:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            proc.communicate()
        else:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.communicate()
        return {"ok": False, "status": "timeout", "error": f"超过 {eff_timeout:.1f} 秒，已停止取数进程组", "hint": "缩小窗口或按底层 skill 的 self-test 排查。"}
    if route_id in ("cn-hk", "estimates"):
        return _get_legacy_shared().normalize_financial_script_output(
            proc.returncode,
            out,
            route=route_id,
            ticker=str(ticker or ""),
        )
    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        # Do not print unparsed stderr: underlying tools may emit credential material.
        return {"ok": False, "status": "invalid_output", "exit_code": proc.returncode,
                "error": "底层工具未返回单一有效 JSON", "hint": "按底层 skill 文档排查；本入口未把日志当作数据。"}
    if not isinstance(payload, dict):
        return {"ok": False, "status": "invalid_output", "error": "底层 JSON 缺少结果对象", "hint": "直接核对底层工具输出协议。"}
    if proc.returncode or payload.get("ok") is False:
        return {"ok": False, "status": "error", "data": payload, "exit_code": proc.returncode}
    status = payload.get("status", "ok")
    out = {"ok": True, "status": status, "data": payload}
    if "pagination_complete" in payload:
        if status == "ok" and (
            payload.get("pagination_complete") is False
            or payload.get("has_more") is True
            or payload.get("truncated") is True
        ):
            out["status"] = "partial"
        for key in (
            "pagination_complete",
            "has_more",
            "truncated",
            "next_page",
            "start_page",
            "last_page",
            "pages_fetched",
            "max_pages",
            "page_size",
            "total_count",
            "page_error",
            "deadline_reached",
        ):
            if key in payload:
                out[key] = payload[key]
    return out


class _ArgumentError(ValueError):
    pass


class _JsonArgumentParser(argparse.ArgumentParser):
    """Report a bad argument as the gateway's JSON, not as usage on stderr.

    argparse exits 2 with nothing on stdout, which callers could only read as
    "no valid JSON" and filed as the upstream being down.
    """

    def error(self, message):
        raise _ArgumentError(message)


def main(argv=None):
    p = _JsonArgumentParser(description="统一研究取数入口：分类目录、路由与只读取数")
    p.add_argument("--json", action="store_true", help="兼容标志；本入口默认始终输出 JSON")
    sub = p.add_subparsers(dest="command", required=True)
    for action in ("catalog", "plan", "fetch", "self-test"):
        a = sub.add_parser(action)
        if action == "catalog":
            a.add_argument("--category")
        if action in ("plan", "fetch"):
            a.add_argument("route")
            for field in ("operation", "ticker", "query", "series", "concept", "item", "document"):
                a.add_argument("--" + field)
            a.add_argument("--form")
            a.add_argument("--params-json", help="研究来源参数；内部库支持 company/sector/tag/sender/layer/sources/search_mode/offset/max_chars")
            a.add_argument("--dataset", choices=("tga", "debt"))
            for field in ("start", "end", "as-of", "vintage"):
                a.add_argument("--" + field, type=date_arg)
            a.add_argument("--limit", type=int, default=3)
            a.add_argument("--timeout", type=int, default=180)
            a.add_argument("--allowed-sources", default=None)
    try:
        args = p.parse_args(argv)
    except _ArgumentError as exc:
        print(json.dumps({"ok": False, "status": "invalid_arguments", "error_category": "参数错误",
                          "error": f"[参数错误] {exc}", "hint": "运行 catalog 或 plan --help 核对路由与参数。"},
                         ensure_ascii=False))
        return 1
    try:
        reg = catalog(include_hidden=args.command in ('plan','fetch','self-test'))
        if args.command == "catalog":
            if args.category and args.category not in reg["categories"]:
                raise ValueError(f"分类必须为 {list(reg['categories'])}")
            result = {"ok": True, **reg, "routes": [r for r in reg["routes"] if not args.category or r["category"] == args.category]}
        elif args.command == "self-test":
            ids = [r["id"] for r in reg["routes"]]
            checks = [{"name": "unique_route_ids", "ok": len(ids) == len(set(ids))}]
            for route in reg["routes"]:
                skill_path = _resolve_route_skill_path(route)
                valid = route["category"] in reg["categories"] and (skill_path is None or skill_path.is_file())
                checks.append({"name": route["id"], "ok": valid})
            result = {"ok": all(c["ok"] for c in checks), "scope": "local_registry_only; not provider health", "checks": checks}
        else:
            route = next((r for r in reg["routes"] if r["id"] == args.route), None)
            if route is None:
                raise ValueError("未知路由；先运行 catalog")
            if not 1 <= args.limit <= 100 or not 1 <= args.timeout <= 600:
                raise ValueError("limit 须在 1–100；timeout 须在 1–600 秒")
            if args.start and args.end and args.start > args.end:
                raise ValueError("start 不能晚于 end")
            cmd = build_command(route, args)
            result = {"ok": True, "status": "planned", "executed": False, "route": route, "argv": cmd,
                      "request": {k: v for k, v in vars(args).items() if k not in ("json", "command") and v is not None}}
            if route.get('hidden'):
                result['migration']={'deprecated_route':route['id'],'engine':'research_library',
                    'result_format':'document_v1','replacement':'sales-notes / tmtb / all',
                    'note':'旧名称只作转发；返回 document_id/snippet，用 read 读取正文，不再返回旧分块 JSON。'}
            if route["id"] == "transcript":
                result["primary"] = {"source": "alphaengine", "operation": "search_library",
                                     "type_ids": [TRANSCRIPT_TYPE_ID],
                                     "query": args.query or f"{args.ticker}（检索前先解析成公司名）"}
            if args.command == "fetch" and route["id"] == "transcript":
                result.update(fetch_transcripts(reg, args, cmd), executed=True)
            elif args.command == "fetch" and cmd:
                exec_timeout = float(args.timeout)
                if route["id"] == "cn-hk" and (args.operation or "filings") == "filings" and args.params_json:
                    extra_p = json.loads(args.params_json or "{}")
                    if isinstance(extra_p, dict):
                        if extra_p.get("deadline_at") is not None:
                            rem_s = max(0.0, float(extra_p["deadline_at"]) - time.time())
                            exec_timeout = min(exec_timeout, rem_s + 5.0)
                        elif extra_p.get("deadline_s") is not None:
                            exec_timeout = min(exec_timeout, float(extra_p["deadline_s"]) + 5.0)
                result.update(
                    execute(cmd, exec_timeout, route_id=route["id"], ticker=str(args.ticker or "")),
                    executed=True,
                )
            elif route["id"] in NATIVE_SOURCES:
                result.update(native_request(route, args, args.command == "fetch"), executed=args.command == "fetch")
            elif not cmd and route["id"] != "transcript":
                result.update(status="handoff_required", hint="读取指定 skill，或由当前 agent 发现并调用列出的原生工具；尚未取回数据。")
            result["gateway_at"] = datetime.now(timezone.utc).isoformat()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1
    except (ValueError, OSError) as exc:
        print(json.dumps({"ok": False, "status": "error", "error": str(exc), "hint": "运行 catalog 或 plan --help 核对路由与参数。"}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
